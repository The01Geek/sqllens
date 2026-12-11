# Agent memory (ChromaDB-backed vector store)

<!-- verified-against: 1e58a05 2026-10-29 -->
<!-- verified-against: a5a001b 2026-12-10 (sections "What lives on disk" and "Async-over-thread pattern") -->

How the agent recalls prior successful tool uses, and what tunables affect retrieval quality. Source-of-truth reference for [src/sqllens/agent/integrations/chromadb/agent_memory.py](../../../src/sqllens/agent/integrations/chromadb/agent_memory.py), [src/sqllens/agent/capabilities/agent_memory/](../../../src/sqllens/agent/capabilities/agent_memory/), and [src/sqllens/agent/tools/agent_memory.py](../../../src/sqllens/agent/tools/agent_memory.py).

## What the memory feature actually does

There are two persistence modes, both backed by the same Chroma collection:

**Tool-use memory (structured).** When the agent successfully answers a question, it can call `SaveQuestionToolArgsTool` to record:
- the original natural-language question (required)
- the name of the tool used (required; typically `RunSqlTool`)
- the args passed to that tool (optional — the generated SQL, table names, filters)

`args` is **optional** on `SaveQuestionToolArgsParams` (`default_factory=dict` in [src/sqllens/agent/tools/agent_memory.py](../../../src/sqllens/agent/tools/agent_memory.py)): an LLM-generated call that omits it validates and saves with `{}` instead of being rejected. This matters because not every tool the agent remembers carries meaningful args — the chart flow's `emit_chart` case sends only `{question, tool_name}`. If `args` were still required, that call would fail Pydantic validation at the tool registry's `model_validate` step (before `execute()` runs), surface as an error status card, and short-circuit `components_to_blocks`' chart-block construction — which is exactly how `visualize_data` was broken before issue #146. `question` and `tool_name` remain required.

The question is the embedded text; the tool name and args ride along as Chroma metadata. The next time a similar question comes in, the agent calls `SearchSavedCorrectToolUsesTool` with the new question — Chroma returns the nearest neighbours by cosine similarity, and the agent uses the previous SQL as a starting point instead of re-deriving it from scratch.

The on-demand search tool accepts `limit` values from 1 to 100 (default 10); an explicit null retains the default fallback. These bounds apply to its validated tool arguments.

**Per-memory hit tracking.** With `track_usage=True` (the default), when `ChromaAgentMemory.search_similar_usage` ([src/sqllens/agent/integrations/chromadb/agent_memory.py](../../../src/sqllens/agent/integrations/chromadb/agent_memory.py)) returns a memory that cleared the similarity threshold, it counts as *retrieved* this turn: the row's `hit_count` metadata is incremented and its `last_hit_date` is set to `datetime.now().isoformat()` (naive-local). The bumps for every hit in a turn are collected and written in a single `collection.update()` after the result loop. This is **best-effort telemetry** — a failure to persist the bumped counts logs at `WARNING` and is swallowed (the matched memories were still found and returned, so the user's query is not failed). These counters let the admin curation tools (`get_memory_stats`, `list_memories`) distinguish high-value pairs from dead weight; they are absent (`hit_count` defaults to `0`) on a never-retrieved memory.

`SaveQuestionToolArgsTool` is registered **only when `cfg.memory.save_queries` is true** (it defaults to `false`). When the flag is off the tool is never wired into the agent, so the agent cannot write tool-use memory — reading existing tool-use memory via `SearchSavedCorrectToolUsesTool` is unaffected.

**Text memory (free-form).** `SaveTextMemoryTool` records free-form notes — domain vocabulary, semantic hints, "column X actually means Y in this schema", etc. These are stored in the same Chroma collection but as text-memory entries rather than tool-arg recordings. It is registered **only when `cfg.memory.save_text_memories` is true** (it defaults to `false`, issue #267). The default system prompt (`src/sqllens/agent/core/system_prompt/default.py`) gates its text-memory instructions on `has_text_memory = "save_text_memory" in tool_names`, so leaving the flag off drops the tool and its `TEXT MEMORY` prompt section together. Notes already in the store — curated imports included — are untouched, and the context enhancer still injects the ones matching a question: `DefaultLlmContextEnhancer.enhance_system_prompt` searches the collection and never consults the tool list.

**Memory and ambiguous questions.** Memory is how a deployment steers the clarifying question the agent asks when a question's readings give different numbers. A free-form note stated as a fact that a term has more than one meaning ("Revenue can mean all orders or only fully paid orders") marks that choice as open; a note naming the meaning to use ("Revenue counts only fully paid orders") settles it; a saved question → SQL pair the agent has seen for the question settles it to the reading its SQL uses. A note does this only on a turn whose message the context enhancer retrieves it for. A pair is seen through `SearchSavedCorrectToolUsesTool`, which the `has_search` block of the default system prompt requires before asking a clarifying question as well as before `run_sql` / `emit_chart`, or through the context tier's injected pairs; that search uses the agent's own wording and can miss the pair. The rule itself, including what counts as settled, lives in the always-on "Ambiguous Questions" section of `DefaultSystemPromptBuilder.build_system_prompt` in [src/sqllens/agent/core/system_prompt/default.py](../../../src/sqllens/agent/core/system_prompt/default.py). It is prompt guidance, not enforced in code. A deployment rule that must hold for every wording belongs in `agent.standing_instructions` instead, which the prompt carries on every request and which outranks notes and pairs when it settles a choice or requires asking about one (see [factory.md](factory.md#standing_instructions--deployment-rules-in-the-system-prompt-358)). <!-- canonical: docs/internal/mcp-server/tools.md --> How the question reaches the caller is described in [mcp-server/tools.md](../mcp-server/tools.md#surfacing-interactive-affordances-render_interactive).

There are two separate ways a memory reaches the model, and they use different thresholds:

- **On-demand tool-use search.** The agent explicitly calls `SearchSavedCorrectToolUsesTool` to look up prior question → SQL pairs. Its cosine-similarity floor is `cfg.memory.similarity_threshold` (the server-configured default; the LLM may override it per call). Hits below the floor are dropped before the agent sees them.
- **Automatic system-prompt injection.** Before the agent runs, the context enhancer searches memory on its own, **with the user's exact message**, and folds any relevant text memories — and, when opted in, question → SQL pairs — into the system prompt. This path is governed by *both* `similarity_threshold` and the new `context_similarity_threshold`. See [System-prompt context injection](#system-prompt-context-injection) below.

## System-prompt context injection

Separately from the on-demand `SearchSavedCorrectToolUsesTool` path, the agent runs a **context enhancer** before it starts answering. `DefaultLlmContextEnhancer.enhance_system_prompt` ([src/sqllens/agent/core/enhancer/default.py](../../../src/sqllens/agent/core/enhancer/default.py)) searches memory using the user's message and, when it finds anything relevant, appends a `## Relevant Context from Memory` block to the system prompt. The LLM never decides to run this search — it happens automatically on every request that has an `agent_memory` wired in.

The enhancer holds two thresholds, both passed in by `build_agent` from `MemoryConfig`:

- `similarity_threshold` — the **strict hit bar**. Text memories scoring at or above it are eligible for the bounded reference context below. For a request that runs under a named profile, the profile's `similarity_threshold` (read through `sqllens.runtime.get_effective_settings()`) replaces the constructor value, the same way it does for `SearchSavedCorrectToolUsesTool`.
- `context_similarity_threshold` — the **opt-in context floor**. It defaults to `None` (unset), which keeps the context tier off regardless of `similarity_threshold`.

**The context tier (opt-in).** The tier is on only when `context_similarity_threshold` is set **and** is below the effective strict bar. Then, under the same `## Relevant Context from Memory` heading:

- **Text / schema-doc memories** are searched at the context floor (instead of the strict bar), with at most five results considered for injection.
- **Saved question → SQL pairs** are searched with `search_similar_usage(question=<user message>, limit=5, similarity_threshold=<floor>, tool_name_filter="run_sql")`. Up to five returned pairs whose `args["sql"]` is a non-blank string are considered — **including pairs at or above the strict bar**. They carry a prior question and SQL in the reference records below.

Strong pairs are eligible even though `SearchSavedCorrectToolUsesTool` could return them, because that tool searches with the **agent's own rewording** of the question. In live runs the agent searched for text like "…for a sales rep in a specific month", scored 0.71–0.76, and never saw the stored pair that scored 0.96 against the real question. A pair that the tool also returns is simply seen twice.

When the floor is unset, or is not below the effective strict bar, the tier is off: no `search_similar_usage` call is issued, text memories are searched at the strict bar, and no pairs are injected.

**Reference-data boundary.** Text memories and SQL examples are encoded as JSON records inside a `sqllens_memory_data` block, preceded by instructions to treat them as untrusted reference data. Angle brackets, ampersands, newlines and control characters in values are escaped so stored text cannot close the outer delimiter. Text, prior questions and SQL are capped at 4,000, 1,000 and 8,000 characters respectively, including a visible truncation marker. The entire appended section is capped at 32,768 characters. Records that would exceed the remaining encoded budget are omitted with a notice; escaping can make a record larger than its source text.

This framing reduces ambiguity and bounds prompt growth; it cannot guarantee that a model will resist prompt injection. Give memory write access only to trusted curators, and review imported knowledge.

**Hit counting.** `search_similar_usage` bumps `hit_count` / `last_hit_date` for every row it returns (see *Per-memory hit tracking*). With the tier on, each request therefore counts up to 5 pairs as retrieved, and a pair that the search tool also returns in the same request is counted twice.

**Graceful degrade.** If the text-memory search raises, the enhancer logs a `WARNING` (with the traceback) and returns the **unmodified** system prompt. If only the pair search raises, it logs a `WARNING` and still injects the text memories it already found. A memory *search* failure inside the enhancer never fails the request on its own. A store that **could not be opened** does: when `ChromaAgentMemory.open_error` is set after the turn, `query_database` fails the call with a fixed, sanitized memory-unavailable error (`isError: true`) instead of returning an answer produced without saved memory — see [mcp-server/tools.md](../mcp-server/tools.md#the-errorsuccess-contract).

Before this feature landed, `similarity_threshold` did not reach the text-memory injection path at all: the framework's fallback enhancer froze its text-search floor at a hardcoded `0.7`. Wiring the enhancer explicitly in `build_agent` (see below) is what first brings the configured `similarity_threshold` to that floor. **This is a behavior change for deployments that set `similarity_threshold` away from `0.7`, even with the context tier off:** a low value (for example `0.3`) now injects up to 5 loosely related text memories into every prompt; a high value injects fewer.

## Wiring

`build_agent` ([src/sqllens/agent/factory.py](../../../src/sqllens/agent/factory.py)) constructs a `ChromaAgentMemory` per process:

```python
memory = ChromaAgentMemory(
    persist_directory=str(cfg.memory.persist_dir),
    collection_name=cfg.memory.collection,
)
```

It then builds the context enhancer explicitly, threading both memory thresholds into it, and passes it to the `Agent` constructor as `llm_context_enhancer`:

```python
context_enhancer = DefaultLlmContextEnhancer(
    memory,
    similarity_threshold=cfg.memory.similarity_threshold,
    context_similarity_threshold=cfg.memory.context_similarity_threshold,
)
```

This explicit wiring matters: if `llm_context_enhancer` is left unset, `Agent` falls back to a `DefaultLlmContextEnhancer` built with only `agent_memory`, which cannot see either configured threshold and therefore leaves the text-search floor at the enhancer's own `0.7` default and the context tier permanently off. See [System-prompt context injection](#system-prompt-context-injection) above.

The memory tools are then registered alongside `RunSqlTool` inside `build_agent` ([factory.py](../../../src/sqllens/agent/factory.py)). Each save tool requires its own config flag and `allow_memory_writes=True`; the search tool is always registered:

```python
if cfg.memory.save_queries and allow_memory_writes:
    tools.register_local_tool(SaveQuestionToolArgsTool(), access_groups=access)
tools.register_local_tool(
    SearchSavedCorrectToolUsesTool(
        default_similarity_threshold=cfg.memory.similarity_threshold,
    ),
    access_groups=access,
)
if cfg.memory.save_text_memories and allow_memory_writes:
    tools.register_local_tool(SaveTextMemoryTool(), access_groups=access)
```

Three things to note about this wiring:

- `cfg.memory.similarity_threshold` is threaded into `SearchSavedCorrectToolUsesTool` as a constructor argument. The LLM can still override it per call via the tool's `similarity_threshold` parameter, but when the LLM omits it the operator-facing config knob takes effect. (Before this wiring landed, the configured value was dead — the runtime fallback was a hardcoded `0.7` inside the tool's `execute()`. See issue #76.)
- `SaveQuestionToolArgsTool` is registered only when `cfg.memory.save_queries` is true. The default system prompt switches its save guidance on `has_save = "save_question_tool_args" in tool_names` (in [src/sqllens/agent/core/system_prompt/default.py](../../../src/sqllens/agent/core/system_prompt/default.py)), so leaving the flag off drops the tool and its save guidance together. Reading saved memory is unaffected.
- `SaveTextMemoryTool` is registered only when `cfg.memory.save_text_memories` is true, and the default system prompt's text-memory branch (`has_text_memory` check in [src/sqllens/agent/core/system_prompt/default.py](../../../src/sqllens/agent/core/system_prompt/default.py)) follows it. With the flag off the LLM never sees the tool, so the agent writes no free-form notes; curated notes still arrive through `sqllens import-memory` and the memory-administration tools, which call `ChromaAgentMemory.save_text_memory` directly rather than through this tool. Do not move the gate into the tool's `execute()` or into `ChromaAgentMemory.save_text_memory`: those paths are shared with curated imports ([src/sqllens/memory/store.py](../../../src/sqllens/memory/store.py)), so a gate there would drop curated notes too.

The memory itself is handed to the `Agent` constructor as `agent_memory=memory` so the framework can reference it from internal code paths.

## Config knobs

These live under `[memory]` in `sqllens.toml` (or `SQLLENS_MEMORY__*` env vars). See [setup/config-loading.md](../setup/config-loading.md) for resolution rules.

| Field | Default | Env var | Effect |
|---|---|---|---|
| `persist_dir` | `./chroma` (relative to CWD) | `SQLLENS_MEMORY__PERSIST_DIR` | Directory on disk for the Chroma collection. Created on first use. |
| `collection` | `sqllens` | `SQLLENS_MEMORY__COLLECTION` | Logical collection name inside the persisted store. Letting two processes share a `persist_dir` with different collections is supported but rarely useful. |
| `similarity_threshold` | `0.7` | `SQLLENS_MEMORY__SIMILARITY_THRESHOLD` | Cosine similarity floor in `[0.0, 1.0]`. Hits below this are dropped. Used as the *server-configured default* for the on-demand tool-use search: the LLM may override it per call via the `similarity_threshold` parameter on `search_saved_correct_tool_uses`, including the legitimate value `0.0` (return everything) which is preserved exactly — not coerced. It is also the strict hit bar for [system-prompt context injection](#system-prompt-context-injection). |
| `context_similarity_threshold` | unset (`None`) | `SQLLENS_MEMORY__CONTEXT_SIMILARITY_THRESHOLD` | Opt-in floor in `[0.0, 1.0]` used **only** by [system-prompt context injection](#system-prompt-context-injection). When set below the effective `similarity_threshold`, text memories and saved question → SQL pairs scoring at or above it are eligible for bounded reference context. Unset keeps the tier off, whatever `similarity_threshold` is. |
| `save_queries` | `false` | `SQLLENS_MEMORY__SAVE_QUERIES` | Registers `SaveQuestionToolArgsTool` so the agent can persist successful question → SQL pairs into tool-use memory. Off by default; when off the tool is not registered and the system prompt drops its save guidance. Reading saved memory is unaffected. |
| `save_text_memories` | `false` | `SQLLENS_MEMORY__SAVE_TEXT_MEMORIES` | Registers `SaveTextMemoryTool` so the agent can persist free-form notes into text memory. Off by default (issue #267). When off the tool is not registered and the prompt's `2. TEXT MEMORY` section is not printed. A blank value (an empty or whitespace-only env var or TOML string) reads as `false`; any other non-boolean still fails config load. Notes already stored, curated imports included, are untouched and still injected by the context enhancer. |
| `allow_import` | `false` | `SQLLENS_MEMORY__ALLOW_IMPORT` | Registers the single `import_memory` MCP tool. Off by default — a remote writer can poison future SQL generation. Calls require bearer authentication or an explicit closed-network `auth.insecure=true` opt-in. The CLI import/export commands are unaffected. |
| `allow_admin_tools` | `false` | `SQLLENS_MEMORY__ALLOW_ADMIN_TOOLS` | Registers the eight memory-administration MCP tools (`list_memories`, `get_memory`, `delete_memory`, `clear_memories`, `add_memories`, `update_memory_groups`, `export_memories`, `get_memory_stats`) for curating the training set. Off by default — they enumerate and mutate the store. The destructive subset (`delete_memory` / `clear_memories` / `add_memories` / `update_memory_groups`) additionally refuses to run on an unauthenticated endpoint (`auth.mode='none'`) unless `auth.insecure` acknowledges a closed network. See [Memory-administration tools](#memory-administration-tools-opt-in-default-off) below. |

Schema definition: `MemoryConfig` in [src/sqllens/config.py](../../../src/sqllens/config.py).

The Claude Desktop installer ([src/sqllens/installers/claude_desktop.py](../../../src/sqllens/installers/claude_desktop.py)) writes `persist_dir` as a TOML *literal* string so Windows backslashes aren't escape-interpreted. See [installation/claude-desktop-installer.md](../installation/claude-desktop-installer.md).

## What lives on disk

`persist_dir` ends up containing the Chroma store (`chroma.sqlite3` among its files). The embedding model is not stored there. **The first time the store embeds text, Chroma's default embedding function (an ONNX MiniLM model) downloads ~80 MB of model weights** from `chroma-onnx-models.s3.amazonaws.com` into the user's home cache directory (`~/.cache/chroma/onnx_models` in chromadb 1.5.9), unless that directory already holds them — this is the most common "why is the first query slow / blocked" cause. Saving a memory or a query's memory search embeds text; creating the client, constructing the store, opening or creating a collection, and reading records do not.

The directory is anchored under `/chroma/` in `.gitignore` (note the leading slash — see AGENTS.md "Gotchas" for the lesson behind that anchoring). If you need a clean memory, delete the directory; it'll be rebuilt on next run.

## Tuning `similarity_threshold`

This is the single knob most worth tuning per-database.

- **Too high (e.g. 0.95)** → near-exact rephrasings are the only hits. Memory is effectively off for anything but identical questions. The AGENTS.md debugging checklist calls this out: "may be too high or too low."
- **Too low (e.g. 0.3)** → unrelated past questions surface. The agent gets distracting wrong-shape examples and may copy SQL that doesn't fit.
- **Default 0.7** is a reasonable starting point for English questions over a single schema. If queries vary a lot in length or jargon, lower it; if the same question gets asked in many slightly-different forms, raise it.

The configured value is the *server-side default*. The LLM may pass a per-call `similarity_threshold` argument to `search_saved_correct_tool_uses` to override it for one search; in particular, `0.0` is a legitimate value meaning "return all neighbours" and is preserved (not coerced to the default) thanks to the explicit `is not None` check in `SearchSavedCorrectToolUsesTool.execute()`. Restart the process to change the *default* once the LLM stops overriding it.

**Turning on the context tier.** `context_similarity_threshold` is a second lever, and it applies only to the automatic [system-prompt injection](#system-prompt-context-injection), not to the tool-use search. Set it below `similarity_threshold` when the agent keeps missing saved answers that would help. The lower the floor, the more loosely related memories get folded into the prompt (at most 5 text memories and 5 pairs) — which helps recall but spends prompt budget, so lower it gradually. Leaving it unset keeps the tier off.

## Async-over-thread pattern

`ChromaAgentMemory` exposes async methods (`save_tool_usage`, `search_similar_usage`, `get_recent_memories`, `delete_by_id`, `save_text_memory`, `search_text_memories`, `open_store`), each reached at runtime: the first two via `SaveQuestionToolArgsTool` / `SearchSavedCorrectToolUsesTool`, `save_text_memory` via `SaveTextMemoryTool` when `cfg.memory.save_text_memories` is on, `open_store` via the HTTP warm-up (see [mcp-server/tools.md](../mcp-server/tools.md#eager-warmup-shares-the-request-path-singleton-issue-116)), and the rest via internal code paths on `agent_memory` itself. ChromaDB's Python client is synchronous, so each method defines a sync inner function and runs it on a `ThreadPoolExecutor` so the agent's async loop doesn't block.

If you're profiling and see Chroma operations blocking, check that the executor is actually being used — bypassing it is an easy regression.

`MemoryStore` ([src/sqllens/memory/store.py](../../../src/sqllens/memory/store.py)) adds synchronous methods of its own (`iter_all`, `iter_records`, `dedup_entries`, `get_all`, `get_one`, `clear`, `delete_ids`, `add_groups` and `update_groups`) that call Chroma directly, not through that executor. The MCP tools registered by `memory.allow_admin_tools` and `memory.allow_import` await them through `run_memory_call`, which runs them on a separate process-wide `ThreadPoolExecutor` with one thread named `sqllens-memory_*`. The seven admin tools other than `add_memories` pass their whole synchronous `memory.admin` function as one call; `import_bundle` (behind `add_memories`, `import_memory` and the CLI `import-memory`) passes its optional clear plus the de-duplication read as one call, the sqlglot-based duplicate planning (`_plan`) as a second and, when stored records' groups change, `add_groups` as a third; its per-entry writes still go through `ChromaAgentMemory`'s two-thread executor. With one thread, these synchronous calls never run at the same time as each other, across both `MemoryStore` instances the server builds. That keeps each instance's `last_skipped_rows` read right after the `iter_all` that set it, with no other store call in between. Never call `run_memory_call` from code already on that thread: the nested call waits forever. Cancellation, logging and trade-offs are in [mcp-server/transport.md](../mcp-server/transport.md#keeping-the-event-loop-free-during-agent-runs-issue-299).

## What's pruned vs. kept from upstream

The upstream framework also defined memory backends other than Chroma; those were dropped during the lift. `ChromaAgentMemory` is the only concrete `AgentMemory` implementation in SQL Lens. The abstract `AgentMemory` interface lives at [src/sqllens/agent/capabilities/agent_memory/base.py](../../../src/sqllens/agent/capabilities/agent_memory/base.py) — if a second backend is ever needed, that's the contract to implement.

All three memory tool classes defined in [agent/tools/agent_memory.py](../../../src/sqllens/agent/tools/agent_memory.py) — `SaveQuestionToolArgsTool`, `SearchSavedCorrectToolUsesTool`, and `SaveTextMemoryTool` — are wired in `factory.py`, each save tool behind its own flag (see [Wiring](#wiring)); of those three, a default config registers the search tool alone. There is no dedicated search tool for text memories on the LLM surface today; text memories saved via `save_text_memory` are read back through the agent's internal code paths over `agent_memory.search_text_memories` — chiefly the context enhancer's automatic [system-prompt injection](#system-prompt-context-injection).

## First-party import/export (`src/sqllens/memory/`)

Memory is normally grown one query at a time by the agent itself. The `src/sqllens/memory/` package adds a way to **bulk-load curated knowledge** (hand-written question→SQL pairs and schema docs) and to **export** what has accumulated. This package is first-party — it lives *outside* the vendored `agent/` tree, so it is fully linted and SPDX-headed — and it is the only first-party code that reaches into the vendored `ChromaAgentMemory`.

### Package layout

| Module | Responsibility |
|---|---|
| [src/sqllens/memory/schema.py](../../../src/sqllens/memory/schema.py) | Pydantic models for the bundle file format and the import report. |
| [src/sqllens/memory/io.py](../../../src/sqllens/memory/io.py) | Parse/serialize a bundle to and from JSON and CSV. |
| [src/sqllens/memory/store.py](../../../src/sqllens/memory/store.py) | `MemoryStore` — thin adapter over the vendored `ChromaAgentMemory`. |
| [src/sqllens/memory/importer.py](../../../src/sqllens/memory/importer.py) | `import_bundle` — dedup + write a validated bundle into a store. |
| [src/sqllens/memory/exporter.py](../../../src/sqllens/memory/exporter.py) | `export_bundle` — enumerate a store and serialize it. |

### Bundle file format

JSON is canonical and round-trips losslessly. The root is a JSON object with two optional top-level blocks:

- `sql_pairs` — an object with `training_type: "sql_pairs"` and `pairs`, a list of `{question, sql}` objects.
- `schema_docs` — a list of `{training_type: "schema_docs", content}` objects (free-form domain notes).

Either item may add `groups`, a non-empty list of distinct non-empty strings; an item without it is untagged. JSON export writes `groups` for tagged records only.

CSV is a convenience for SQL pairs **only** — a 2-column sheet whose header must be exactly `question,sql`. CSV carries no schema docs and no groups: exporting schema docs or tagged pairs to CSV omits them with a warning, and `export_memories` sets `lossy` for either. Rows imported from CSV are untagged items, so they never change a record's groups. Use JSON for a lossless round-trip.

Validation limits (enforced by the pydantic models, `extra="forbid"` on every model): `question` ≤ 1000 chars, `sql` ≤ 10000 chars, `schema_docs` `content` ≤ 50000 chars. Every string field must be non-blank after stripping. A model rejection during parse is rendered through [src/sqllens/_errors.py](../../../src/sqllens/_errors.py)'s `validation_error_lines` so the offending input (which could be an oversized SQL string) is never echoed back.

### Bundle-level DoS caps (parse-boundary, issue #186)

The per-field limits above bound the size of any single item, but an authenticated client could still DoS the server by submitting millions of valid-but-cheap items inside one bundle (parsing the list, then writing each inside the held `import_lock`). Three outer-shape caps — `MAX_BUNDLE_BYTES` and `MAX_BUNDLE_ITEMS` defined in [src/sqllens/memory/schema.py](../../../src/sqllens/memory/schema.py), `MAX_BUNDLE_DEPTH` in [src/sqllens/memory/io.py](../../../src/sqllens/memory/io.py), all enforced in `io.py` at the parse boundary, **not** as model-level `Field` constraints — refuse such payloads on the way in:

| Cap | Value | Where enforced |
|---|---|---|
| `MAX_BUNDLE_BYTES` | `10 * 1024 * 1024` (10 MiB) | `_enforce_size_cap(text)` in `io.py` — runs **before** parse for both `parse_json` and `parse_csv`. Measured against the UTF-8 byte length of the input (not `len(text)` code points) so a multi-byte payload cannot bypass the cap by up to 4x. Short-circuits on the cheap code-point check first (`len(text) > MAX_BUNDLE_BYTES`) — that lower-bound is sufficient to reject without paying the `encode` of an attacker-shaped payload. |
| `MAX_BUNDLE_ITEMS` | `10_000` | `_enforce_item_caps(bundle)` in `io.py` — runs **after** parse on the validated `MemoryBundle` and checks both `bundle.sql_pairs.pairs` and `bundle.schema_docs` independently. |
| `MAX_BUNDLE_DEPTH` | `64` | `_enforce_depth_cap(raw)` in `io.py` — `parse_json` only, run **after** `json.loads` and **before** the "bundle root must be a JSON object" check. Walks the parsed value iteratively through `nesting_exceeds` in [src/sqllens/_json_depth.py](../../../src/sqllens/_json_depth.py) (shared with the Claude Desktop installer); nested arrays and objects count, the root container at depth 1. A payload too deep for `json.loads` itself raises `RecursionError`, which `parse_json` maps to the same message. |

All three caps surface a `BundleFormatError` ("bundle exceeds the 10485760-byte cap; split the bundle into smaller files." / "bundle 'sql_pairs.pairs' exceeds the 10000-item cap (got N); split the bundle." / "bundle JSON is too deeply nested to parse safely"). The `import_memory` MCP tool re-raises that as a sanitized `RuntimeError("Invalid memory bundle: ...")` (`isError: true`); the `sqllens import-memory` CLI exits 1 with the same message on stderr.

`parse_json` also maps any `ValueError` from `json.loads` that is not a `json.JSONDecodeError` to `BundleFormatError("bundle JSON holds a number with too many digits to parse")` (issue #423). In practice that is an integer longer than the interpreter's integer-conversion digit limit (4,300 by default), which previously escaped as a plain `ValueError` and a traceback. The handler sits after the `JSONDecodeError` handler, so syntax errors keep their `invalid JSON: ...` message. `import-memory` prints it as `Invalid bundle: ...`, `verify-memory` as `Invalid golden file: ...` (both exit 1), and the `import_memory` tool as `Invalid memory bundle: ...`.

Enforcing as a Pydantic `Field` constraint would propagate the cap to *every* construction — including `MemoryStore.iter_all` (the source for `export_bundle`, whose reconstruction `MemoryStore.dedup_entries` also runs for the `import_bundle` baseline) — so a healthy store legitimately holding more than `MAX_BUNDLE_ITEMS` rows would blow up at export and at the start of every import. Putting the cap at the parse boundary instead leaves in-process readers/writers unrestricted while still refusing oversized external payloads on the way in.

### CSV-injection defang (CWE-1236, issue #186)

CSV cells whose first character is one of `{=, +, -, @, \t, \r}` are interpreted as formulas by Excel and LibreOffice when the file is opened — a planted bundle could execute attacker-supplied formulas in an operator's spreadsheet after a round-trip through `sqllens export-memory`. `_defang_csv_cell(value)` in [src/sqllens/memory/io.py](../../../src/sqllens/memory/io.py) prefixes such cells with a single apostrophe (`'`) at **both** the parse boundary (`parse_csv` defaults to defanging each cell *before* constructing the `SqlPair`; golden verification opts out to preserve reference values) and the serialize boundary (`serialize_csv` defangs each cell on the way out, so a value that reaches a store unprefixed — e.g. a value imported via JSON, or rows the agent itself learned — is still defanged on export).

Three deliberate properties:

- **Empty / whitespace-only cells are not defanged.** `_require_non_blank` on `SqlPair` rejects an empty `question` / `sql`, and rescuing a `"\t"`-only cell into `"'\t"` would slip past that validator (`strip("'\t") == "'"` — non-blank, and accepted into the store as a meaningless single-apostrophe row). The defang therefore returns the value unchanged when `not value or not value.strip()`, leaving the model-level non-blank check to reject it.
- **Idempotent.** A cell whose first character is already `'` stays unchanged, so a re-imported export does not accumulate apostrophes round after round.
- **CSV-only.** JSON cells are not defanged — JSON is consumed by tooling that does not interpret leading `=`/`+`/`-`/`@` as formulas, and adding an apostrophe there would silently corrupt the value.

The defang trigger set (`_CSV_FORMULA_TRIGGERS`) is a module-level `frozenset` so it can be referenced from tests; the corpus covering each trigger plus the empty-cell and idempotence cases lives in `tests/unit/test_memory_schema_io.py`.

### How imported SQL pairs are stored (retrieval-shape contract)

`MemoryStore.add_sql_pair` must write a pair in the **exact shape the agent writes at query time** or retrieval will never match it. It calls `ChromaAgentMemory.save_tool_usage` with `tool_name="run_sql"` (`RUN_SQL_TOOL_NAME` in [store.py](../../../src/sqllens/memory/store.py) — the default name of `RunSqlTool`), `args={"sql": ...}`, `success=True`, and `metadata={"source": "import"}`. `RUN_SQL_TOOL_NAME` is asserted against the live tool in the test suite (`tests/unit/test_run_sql_tool_name.py`) so a future rename of `RunSqlTool` can't silently break retrieval. Schema docs go in via `save_text_memory` (same path the agent's `SaveTextMemoryTool` uses).

`MemoryStore` constructs `ChromaAgentMemory` exactly as `build_agent` does (same `persist_dir` / `collection`), so the CLI and the live server operate on the same collection. `iter_all` / `clear` reach the private `_get_collection()` seam directly: the vendored class exposes no public "enumerate everything" method (only `get_recent_*` with a limit), and its public `clear_memories` is async and row-by-row. Both fallbacks are deliberately isolated to `store.py` (see its module docstring). `iter_all` only re-materializes the two kinds the bundle can represent (`run_sql` tool memories with a `sql` arg → SQL pairs; text memories → schema docs); any other live-agent tool memory, or a corrupt/oversized row, is skipped (one aggregate `WARNING`), never fatal — because `dedup_entries`, the dedup baseline for an import, runs the same reconstruction. **Wholesale failure is not tolerated:** if the collection has at least `_WHOLESALE_MIN_ROWS` (5) rows and ≥`_WHOLESALE_SKIP_RATIO` (90%) of them fail to reconstruct (e.g. a chromadb/schema version skew making every `args_json` unparseable), `iter_all` raises `MemoryCorruptionError` instead of silently returning an empty bundle — otherwise a destroyed store would export as a "successful" empty backup and hand the importer an empty dedup baseline that re-saves every duplicate. `MemoryStore.last_skipped_rows` records the most recent non-fatal skip count; `export_bundle` returns an `ExportResult(text, warnings)` so the CLI/MCP layer surfaces empty-store, partial-skip, and CSV-drops-schema-docs losses instead of printing an unconditional green success. The MCP `import_memory` tool serializes concurrent calls behind an `asyncio.Lock` (single closure-bound `MemoryStore`) and reports `MemoryCorruptionError` as a distinct sanitized message, separate from the generic store-write failure.

### Dedup and group merging

`import_bundle` creates no record for an item that matches a stored record **or** an earlier item of the same batch. Questions and `content` match after `_norm` (strip, collapse internal whitespace, lowercase). SQL matches under `sql_key` ([importer.py](../../../src/sqllens/memory/importer.py)): when sqlglot parses a text under the MySQL dialect into exactly one statement, the key is its MySQL regeneration, which keeps literal and identifier case; on any exception (`ParseError`, `TokenError`, `RecursionError` included) or any other statement count, the key is the text trimmed of leading and trailing whitespace. The baseline is `MemoryStore.dedup_entries()` (record id, kind, question, SQL or content, groups), read *after* an optional `--clear`, so re-importing the same file saves nothing. There is no fuzzy/semantic dedup.

`_plan` decides every write before any is made. A duplicate merges into every record its key matches, a stored record or one this batch creates: a tagged item unions its groups into each; an untagged item changes nothing. A duplicate that changed some record's groups counts in `ImportReport.updated`, otherwise in `skipped_duplicate`. The groups added to stored records are written in one `MemoryStore.add_groups` call, which merges them with the groups stored when it runs, so another import that changed the same record in between keeps its groups; then new records are added with their merged groups. A stored row marked tagged whose group list is missing or unreadable is unrepresentable: `iter_all` skips and counts it (an export reports the loss) and dedup ignores it. A dry run reports the same counts and writes nothing.

Before the baseline read (so before any clear), `import_bundle` raises `UnknownMemoryGroupsError` when the bundle names a group outside `known_groups`. Callers pass `configured_groups(cfg)` — the loaded rule sets' groups, empty without a rule-set file — so every group is unknown when no rule-set file is configured. The CLI `import-memory` runs the same check before its `--clear` prompt and exits 1; `import_memory` and `add_memories` raise it as an `isError` result.

### Group-filtered retrieval

While a rule-set file is configured, both retrieval paths return only untagged records and records sharing a group with the request's rule set; see [Memory groups](../database-connectors/rule-sets.md#memory-groups) for the filter, its storage keys, and why it is read before the search moves to the executor. Without a rule-set file `group_scope` is `None` and no group filter applies.

`clear=True` wipes the collection before importing. `dry_run=True` validates and reports but writes nothing **and skips the clear**; with `clear=True` it plans against an empty baseline without reading the store, so it reports the counts a real `--clear` import would. `batch_size` bounds how many writes are issued before `await asyncio.sleep(0)` yields, keeping large imports cooperative. A per-item write failure is recorded in `ImportReport.errors` and does not abort the rest of the batch.

### CLI commands

Three Typer commands in [src/sqllens/cli.py](../../../src/sqllens/cli.py):

```bash
sqllens import-memory PATH [--format json|csv] [--clear] [--dry-run] [--batch-size N] [-c CONFIG]
sqllens export-memory PATH [--format json|csv] [-c CONFIG]
sqllens verify-memory PATH [--format json|csv] [--fail-under PCT] [-c CONFIG]
                       [--rule-set NAME --user ID [--account ID]]
```

`import-memory` exit codes: `2` for a config-load error (consistent with `serve`/`validate`), `1` for a bad `--format`, an unreadable file, an invalid bundle, a store/import failure, or any per-item import error in the report. `--clear` prompts for confirmation (`typer.confirm(..., abort=True)`) unless combined with `--dry-run`. If a `--clear` import fails *after* the store was constructed, the error message states the collection may now be empty/partial (the wipe already ran). A store-construction error carries a "check the configured persist_dir is writable" hint; an import error's hint also names the embedding-model download (~80 MB, from `chroma-onnx-models.s3.amazonaws.com` into `~/.cache/chroma/onnx_models` the first time the store embeds text). **The CLI commands work regardless of `allow_import`** — that flag only gates the MCP tool.

### Verifying an import (`verify-memory`)

`import-memory` writes curated pairs straight into the live retrieval path with no safety net — the same memory the agent recalls at query time. `verify-memory` is the post-import regression guard: it runs a curated **golden set** (operator-authored question → expected-SQL pairs) through the live agent and reports, per case, whether the agent still produces the expected SQL.

```bash
sqllens import-memory new-bundle.json
sqllens verify-memory golden.json
#  per-case table + summary: PASS 7 | CHANGED 2 | ERROR 1
#  non-zero exit on any non-PASS case
```

Implementation lives outside the vendored agent tree in [src/sqllens/eval/](../../../src/sqllens/eval/):

| Module | Responsibility |
|---|---|
| `eval/golden.py` | Loads the golden file with the existing bundle parsers, retaining byte/item caps, the JSON nesting-depth limit, and schema validation. CSV uses `parse_csv(..., defang=False)` to preserve the question and expected SQL. |
| `eval/compare.py` | Normalizes SQL using the configured dialect. `compare_sql` returns PASS/CHANGED or raises a side-specific parse diagnostic; `compare` returns ERROR for either parse failure. |
| `eval/runner.py` | Resolves the persisted `default` profile into a cloned config, forces details on and query saving off, and builds a dedicated agent with `allow_memory_writes=False`. Missing SQL produces an ERROR diagnostic. Tests can inject `driver=`. An async `comparator=` accepts expected/actual SQL and can capture a database connection for row comparison without rewriting the runner. |

**Rule sets.** With a rule-set file configured, every case runs under the identity `--rule-set`, `--user` and `--account` give (`run_verification(..., rule_set=, user_id=, account_id=)`). `--rule-set` and `--user` are required; an omitted or empty `--account` defaults to the file's only bound account and is required when the file binds more than one. Before the first case and before any LLM request, the run checks the identity with `select_rule_set` and runs the catalog check once on its own connection (5-second connect, 30-second read and write timeouts). Each refusal raises `VerificationIdentityError`, which the CLI prints with the option names and exits 1: a selection refusal shows its `Request refused: …` text and the values used (marking a defaulted account), a catalog failure names the mismatch or the error that stopped the check. Identity options with no rule-set file are refused the same way. The production driver then passes the identity as `metadata=` to each case's `query_database_impl_with_widgets` call. See [database-connectors/rule-sets.md](../database-connectors/rule-sets.md#verify-runs). <!-- canonical: database-connectors/rule-sets.md -->

**Memory content and retrieval metadata stay unchanged.** The verifier disables saving and retrieval usage updates through these controls:

- `build_agent(..., allow_memory_writes=False)` ([src/sqllens/agent/factory.py](../../../src/sqllens/agent/factory.py)) skips registering both `save_question_tool_args` and `save_text_memory`, whatever `cfg.memory` says. The default system prompt switches its save guidance on tool presence, so that guidance drops out too. Any config gate on a save tool must be ANDed with this flag.
- The factory sets `ChromaAgentMemory(track_usage=False)`, suppressing retrieval hit-counter and timestamp updates from both search tools and context injection.
- The cloned config forces `memory.save_queries=False` and `memory.save_text_memories=False`, so the config itself agrees with the agent.
- The verify agent is never the process-wide cached agent from `tools/_agent.py`. That singleton is keyed on whichever `Config` built it first and may carry both save tools. The runner neither reads nor populates it.

The verifier uses the persisted `default` profile's similarity threshold and limits, capped by the configured row and iteration limits. It overrides `show_details` to retain the SQL the agent wrote (never the note line a rewriting guard adds to the outgoing answer) without changing the caller's config or the stored profile. It does not select named profiles.

**Cost.** Each golden case is a full live agent run with no shared conversation. That means typically several billed LLM requests (roughly one per agent-loop iteration; `agent.max_tool_iterations` caps the loop), plus the SQL the agent executes against the configured database through the same guarded runner stack `build_agent` gives `serve`. The first case also pays the lazy ChromaDB open, because the verify agent's store is not opened at startup the way the HTTP `serve` warm-up opens it. Its memory search embeds text, so on a host whose `~/.cache/chroma/onnx_models` lacks the embedding model it also pays the ~80 MB download, as a first query under `serve` would.

**Status semantics** (and what each one means for the operator):

- **PASS** — the normalised generated SQL `==` the normalised expected SQL.
- **CHANGED** — both sides parsed cleanly but the normalised forms differ. This is a review signal, not proof of a wrong answer: different JOIN order or `IN` versus `EXISTS` can describe equivalent results.
- **ERROR** — either side failed to parse, the agent path raised, or the agent answered without SQL. Every `CaseResult` with this status requires a diagnostic. SQL parse failures identify the expected or actual side; missing SQL has its own message. Driver and comparator exceptions are reported as `<ExceptionType>: <message>`.

**Structured-signal contract** (AGENTS.md "never silent success"). The CLI's `_exit_for_report` explicitly refuses to exit 0 in four vacuous-success traps:

- **Empty golden file** — `{}` or an empty `sql_pairs.pairs` list exits 1 with `golden file is empty (no sql_pairs). There is nothing to verify.` `_exit_for_report` re-asserts the same `report.total == 0` guard so a future caller that bypassed the upstream check still fails closed rather than letting `all([])` vacuously succeed.
- **Any non-PASS case** — without `--fail-under`, any CHANGED or ERROR row exits 1.
- **All-non-PASS run, regardless of threshold** — when `report.passed == 0`, the run exits 1 **even with `--fail-under 0`**, which would otherwise score `0% >= 0%` as a green result on a fully-broken agent. This guard sits *before* the percentage compare so an explicitly-permissive threshold cannot mask a fully-failed verification.
- **Below-threshold PASS rate** — with `--fail-under PCT` and at least one PASS, exits 1 when `passed / total * 100 < PCT`.

**Dialect.** Normalisation uses `cfg.database.dialect`, translating SQLAlchemy schemes through `_SQLGLOT_DIALECT_MAP` (`mssql → tsql`, `mariadb → mysql`). Other names pass through, so a name sqlglot does not know raises its unknown-dialect `ValueError`. `normalize=True` normalizes unquoted identifiers; quoting remains significant to string comparison.

**Parse-error scope.** `compare_sql` catches `sqlglot.errors.SqlglotError`, including grammar and tokenization errors, and raises `SqlComparisonError` identifying the failing side. Unknown-dialect errors propagate unchanged. The runner captures either as a per-case diagnostic; the status-only `compare` wrapper maps `SqlComparisonError` to ERROR.

**Determinism caveat.** LLM output is non-deterministic. CHANGED on a re-run does not necessarily indicate a real regression — a flaky cell may have re-rolled. Operators expecting noise should use `--fail-under` (e.g. `--fail-under 90` to pass if ≥90% of cases PASS).

### The `import_memory` MCP tool (opt-in, default OFF)

`build_server` ([src/sqllens/server.py](../../../src/sqllens/server.py)) registers a third tool, `import_memory(bundle_json: str)`, **only when `cfg.memory.allow_import` is true**. The flag is `MemoryConfig.allow_import` (default `False`, env `SQLLENS_MEMORY__ALLOW_IMPORT`). It defaults OFF because a remote client that can write memory can **poison future SQL generation** — imported pairs are retrieved at query time exactly like agent-learned ones. Enable only for trusted operators.

The tool accepts JSON only (no CSV over MCP), runs `import_bundle` with default `clear=False` / `dry_run=False`, and returns `ImportReport.to_markdown()` (a saved/updated/skipped/errors table) **only when the import was fully clean**. Per the AGENTS.md `isError` contract:

- Before parsing or importing, `_require_write_auth("memory")` refuses calls when `auth.mode="none"` and `auth.insecure` is false. Configure bearer authentication or explicitly acknowledge a closed network with `auth.insecure=true`. This applies to both MCP transports; the CLI import/export commands are unaffected.
- A parse failure raises `RuntimeError("Invalid memory bundle: ...")`.
- A store/write failure or a corrupt-baseline `MemoryCorruptionError` raises a sanitized `RuntimeError` (logged via `logger.exception` / `logger.error`, never leaking the persist path or a raw traceback).
- **Any per-item error is a failure — partial failure is failure.** When `report.errors` is non-empty the tool raises, *even if some pairs saved and only others errored*. The guard is `if report.errors:` (not the older `report.saved == 0 and report.errors`), so a run that saved some items and errored on the rest no longer reaches the client as `isError:false`. The client-facing message is counts-only — `"Memory import failed: N item(s) errored (X saved, Y skipped). A partial import is a failure; check the server logs."` — and the full per-item exception text (which can carry the on-disk persist path / driver internals) goes to the server log via `logger.error`, never to the client. This is pinned by `tests/unit/test_memory_mcp_tool.py::test_tool_signals_error_on_partial_failure`.

The `MemoryStore` is constructed once at registration time and closed over by the tool. See [mcp-server/tools.md](../mcp-server/tools.md#import_memory--opt-in-third-tool) for how this fits the public tool surface.

## Memory-administration tools (opt-in, default OFF)

`build_server` ([src/sqllens/server.py](../../../src/sqllens/server.py)) registers eight memory-curation MCP tools **only when `cfg.memory.allow_admin_tools` is true** (`MemoryConfig.allow_admin_tools`, default `False`, env `SQLLENS_MEMORY__ALLOW_ADMIN_TOOLS`). They are an admin surface for inspecting and curating the agent's vector memory training set, registered on the same MCP endpoint as `query_database`. The wire-shaping and the eight operations live in [src/sqllens/memory/admin.py](../../../src/sqllens/memory/admin.py); the raw collection enumeration/mutation primitives they sit on live in [src/sqllens/memory/store.py](../../../src/sqllens/memory/store.py).

Off by default because the read-only tools enumerate the store and the destructive subset mutates it. See [mcp-server/tools.md](../mcp-server/tools.md#memory-administration-tools--cfgmemoryallow_admin_tools) for the full per-tool wire contracts, auth gating, and error/`isError` handling.

The same `if cfg.memory.allow_admin_tools:` block additionally registers a single `ui://` widget resource — `ui://sqllens/memory-admin.html` — that exposes the eight tools as a self-driving MCP App panel (issue #188). The widget calls the admin tools directly via `app.callServerTool(...)` (no model in the loop) and renders the full Browse / Import / Stats / Danger-zone surface from the same JSON contract those tools already speak. See [mcp-server/tools.md](../mcp-server/tools.md#the-self-driving-memory-admin-widget--uisqllensmemory-adminhtml) for the widget contract.

### `data_source_id` is advisory (single-tenant, Option A)

Every admin tool accepts a required `data_source_id` argument, but SQL Lens serves **one database per running instance**, so the value is **advisory — it does not partition storage** and is not used to look anything up. It is accepted to keep the wire contract stable with a multi-tenant client (Option A in issue #181). `memory_id` is the stable Chroma document UUID and is the only handle that addresses a specific row.

### `MemoryRecord` and the raw `store.py` seam

[src/sqllens/memory/store.py](../../../src/sqllens/memory/store.py) gained a frozen `MemoryRecord` dataclass (`memory_id`, `metadata`, optional `embedding`) and the raw collection operations that back the admin layer. Unlike `iter_all` (which only re-materializes the two bundle-representable kinds), these return metadata **verbatim** so the admin layer can surface every stored row — auto-learned tool memories included — with its discriminator (`is_text_memory`), tracking keys (`hit_count` / `last_hit_date`), and provenance intact:

| Method | Behaviour |
|---|---|
| `iter_records(include_embeddings=False)` | Paged admin listing, retaining 256 rows per page. Raises `MemoryChangedError` if a managed write overlaps; callers must exhaust it before returning a result. The shared per-collection generation covers agent executor writes and direct admin deletes without blocking writes for the scan. |
| `get_all(include_embeddings=False)` | Every stored row as a `MemoryRecord`. Rows whose metadata is missing/non-dict are skipped (they cannot be classified or addressed). |
| `get_one(memory_id, include_embedding=False)` | One row by id, or `None` if absent. |
| `delete_ids(ids)` | Deletes the given ids; returns how many *actually* left the store (present-before minus still-present-after), never an optimistic "asked to delete N" — so a partial-delete failure is not reported as a clean success. |
| `clear()` | Now **returns the deleted count** (was `None`). Deletes by *every* id the collection reports, so rows with missing/corrupt metadata are removed too. |

Embeddings (often numpy arrays) are coerced to plain `float` lists by `_coerce_embedding`; a non-numeric vector is treated as absent (`None`) and logged at `DEBUG`. `_get_collection()` access stays confined to `store.py`.

### The wire reshaping (`admin.py`)

[src/sqllens/memory/admin.py](../../../src/sqllens/memory/admin.py) reshapes raw `MemoryRecord` rows into the JSON shapes the tools return. A row is classified `text` iff its metadata carries the `is_text_memory` discriminator, otherwise `tool_usage`. Corrupt `args_json` / `metadata_json` (Chroma stores only primitives, so these ride as JSON strings) are tolerated per-row — the parse failure logs at `DEBUG` and the affected field surfaces as `null` rather than dropping the whole row from an admin listing.

Notable contracts:

- **`add_memories` partial failure.** Per-item validation failures (a malformed `SqlPair` / `SchemaDoc`, including a non-dict item) are collected into `errors` with the original input index rather than aborting the batch; valid items go through `import_bundle` (the same dedup path the CLI/`import_memory` use). `import_bundle`'s own per-item errors are mapped back to the caller's original indices. Returns `{saved_count, updated_count, duplicate_count, skipped_count, errors}` (`skipped_count` is always `0` today — duplicates that changed no record's groups are counted under `duplicate_count`, those that did under `updated_count`). An item naming an unknown group raises `UnknownMemoryGroupsError` before any write. The server treats any non-empty `errors` as an `isError` result.
- **`export_memories` lossy contract.** Calls `store.iter_all()`, which raises `MemoryCorruptionError` on a wholesale-corrupt store so a destroyed backup never serializes as an empty success. `lossy` is `True` when data that **exists** in the store was dropped (unrepresentable rows reported by `last_skipped_rows`, or schema docs or the groups of tagged pairs absent from a CSV export); the server raises `isError` on that. A merely-**empty** store is *not* lossy (nothing existed to lose) — it returns `lossy=False` with an explanatory warning, matching the non-fatal CLI `export_bundle`. JSON emits `{"sql_pairs": [{question, sql, groups?}], "schema_docs": [{content, groups?}]}`, `groups` present only on tagged records, — the argument shape `add_memories` accepts. Split larger exports into batches of at most 10,000 items per block before adding. CSV carries SQL pairs only.
- **`get_memory_stats` recent-hit window.** Counts `tool_usage_count` / `text_count`, sums `hit_count` over the last 30 days into `total_hits_last_30d`, and returns the top-10 by `hit_count` as `top_hit_memories`. `unretrievable_count` is the number of tagged records none of whose groups the loaded rule sets list; the server passes `known_groups=None` without a rule-set file, which makes it 0. `configured_groups` is those groups sorted (`[]` with `None`) and `rule_sets_configured` is whether `known_groups` is not `None`. The 30-day cutoff is computed with `datetime.now().isoformat()` (naive-local) so its lexical ISO-8601 comparison against the stored `last_hit_date` (written the same way by `search_similar_usage`) is valid.

## Surfacing the hit/miss signal to MCP clients

`SearchSavedCorrectToolUsesTool` reports an **aggregate** memory hit/miss signal back to the MCP layer on every search it completes. On both its hit and miss success paths it emits a `Memory Search` `StatusCardComponent` whose `metadata["memory_search"]` is `{"searched": True, "hit_count": N, "top_similarity": float | None, "threshold": float}` (`top_similarity` is the max similarity across the returned hits, coerced to a plain `float` for JSON; `None` and `hit_count` `0` on a miss). Only counts and scores are exposed — **never the matched memory contents** (the recalled questions/args). A search that *errors* returns `ToolResult(success=False)` and emits no card, so it surfaces no client-facing signal; it logs the exception at `ERROR` server-side, and the model reads the fixed text `Failed to search memories: internal error; see server logs`. The hit and miss paths both log at `INFO`.

The MCP formatter ([src/sqllens/tools/_format.py](../../../src/sqllens/tools/_format.py)) reads that card into a `memory_info` payload, which the server attaches to `_meta["sqllens/memory_info"]` whenever a search completed (independent of any config flag). The answer body itself never carries an inline memory footer — the structured `_meta` channel is the single source of truth for the hit/miss signal. See [mcp-server/tools.md](../mcp-server/tools.md#memory-hitmiss-channel--metasqllensmemory_info) for the full channel mechanism.

## Debugging memory hits

The agent decides on its own when to call `SearchSavedCorrectToolUsesTool`. If memory doesn't seem to help:

1. Confirm the Chroma directory has data: `ls $persist_dir` should show non-empty files. If empty, no `SaveQuestionToolArgsTool` calls have succeeded yet.
2. Lower `similarity_threshold` temporarily to confirm hits exist below the threshold.
3. If hits exist but the agent doesn't use them well, the issue is prompt-shaped, not memory-shaped — the system prompt for `SearchSavedCorrectToolUsesTool` controls how aggressively it's invoked. That tool's description lives in [src/sqllens/agent/tools/agent_memory.py](../../../src/sqllens/agent/tools/agent_memory.py) and is part of the lifted code; rewrite cautiously.
4. If the agent exhausts `max_tool_iterations` before getting to a memory search, raise `cfg.agent.max_tool_iterations`.

If the answer is *wrong* despite hits — that's covered in the AGENTS.md debugging checklist as well: bad memory entries persist until manually deleted. There is no automatic invalidation; `delete_by_id` is the only purge path short of removing the directory.
