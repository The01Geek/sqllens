# Tool scratch storage (RunSqlTool & LocalFileSystem)

How `RunSqlTool` persists per-query CSVs to disk, how the `LocalFileSystem` capability resolves paths, and where scratch lands on each OS. Source-of-truth reference for [src/sqllens/agent/tools/run_sql.py](../../../src/sqllens/agent/tools/run_sql.py) and [src/sqllens/agent/integrations/local/file_system.py](../../../src/sqllens/agent/integrations/local/file_system.py).

## What gets written, and when

`RunSqlTool.execute()` ([src/sqllens/agent/tools/run_sql.py](../../../src/sqllens/agent/tools/run_sql.py)) does the following on every successful read-shaped statement that returns rows — any statement `is_read_shaped` (in [src/sqllens/safety/readonly.py](../../../src/sqllens/safety/readonly.py)) classifies as read-shaped under the configured database's dialect, the same classifier and dialect the runner routes with. That is a statement whose leading keyword, after comments and opening parentheses, is `SELECT`, `WITH`, `UNION`, `INTERSECT`, `EXCEPT`, `SHOW` or `TABLE` (the `TABLE t` shorthand for `SELECT * FROM t`) — including a parenthesized set operation, a comment-led read, and a MySQL `SHOW`:

1. Runs the SQL via the injected `SqlRunner` and gets a `pd.DataFrame`.
2. Generates a short random file id (`uuid4().hex[:8]`).
3. Serializes the DataFrame — already masked by `ResultMaskingRunner`, so secret-looking columns hold `[withheld]` — as CSV and writes it to `query_results_<file_id>.csv` via `self.file_system.write_file(...)`.
4. Returns a `result_for_llm` string that **includes the absolute filename** so the model can refer to it from a downstream tool (the upstream `visualize_data` tool consumed it; that tool was pruned, and SQL Lens's first-party `EmitChartTool` takes already-aggregated rows directly instead of reading the CSV — so nothing reads it today). Since issue #337 the string may end with a display line telling the model the user's table is cut by the 130 KB display budget ("The query returned M rows; the user's table shows only the first N of them. Say so in your answer.") or too large to show ("...which are too large to show the user as a table."), followed by the masking note when columns were withheld; see [mcp-server/tools.md](../mcp-server/tools.md).

A read-shaped statement that returns no rows writes nothing and reports `No rows returned`. Only statements that are not read-shaped get the row-count summary, and they write nothing either. Empty or whitespace-only SQL is a failed call before the runner is reached.

## The `FileSystem` capability

The abstract interface is in [src/sqllens/agent/capabilities/file_system/base.py](../../../src/sqllens/agent/capabilities/file_system/base.py): six async methods covering `list_files`, `read_file`, `write_file`, `exists`, `is_directory`, `search_files`.

`RunSqlTool` only uses `write_file`.

## `LocalFileSystem` semantics

The on-disk implementation is at [src/sqllens/agent/integrations/local/file_system.py](../../../src/sqllens/agent/integrations/local/file_system.py) (`class LocalFileSystem`).

- Constructor: `LocalFileSystem(working_directory: str = ".")`. The default is **a literal dot**, resolved relative to the process CWD at every call — but in SQL Lens we never use the default; see [How `RunSqlTool` gets wired](#how-runsqltool-gets-wired) below.
- For every operation, `_get_user_directory(context)` derives a subfolder from `sha256(context.user.id)[:16]` (16 hex chars), creates it via `mkdir(parents=True, exist_ok=True)`, and returns it.
- All read/write paths are sandboxed beneath that user-derived folder via `_resolve_path()`, which uses `Path.resolve().relative_to()` to reject directory-traversal attempts.

So a single `write_file("foo.csv", ...)` from `RunSqlTool` lands at:

```
<configured-working-dir>/<sha256(user.id)[:16]>/foo.csv
```

With the wiring in `factory.py` (below), `<configured-working-dir>` is always `tempfile.gettempdir() / "sqllens"` — never the process CWD.

## Why the per-user hash is dead weight in SQL Lens

`LocalFileSystem` was lifted from a multi-tenant upstream framework where many users share one server. SQL Lens is **single-tenant by design** ([AGENTS.md](../../../AGENTS.md) "What not to add"). The user identity is hardcoded by `_StaticUserResolver` in [src/sqllens/agent/factory.py](../../../src/sqllens/agent/factory.py):

```python
class _StaticUserResolver(UserResolver):
    async def resolve_user(self, request_context: RequestContext) -> User:
        return User(
            id=DEFAULT_USER_ID,  # always "sqllens-user"
            ...
        )
```

Because `user.id` is the same string for every request, `sha256(user.id)[:16]` always evaluates to the same 16-hex-char value. The "isolation" provides no isolation — it just inserts an opaque subfolder under whatever working directory was passed at construction.

## How `RunSqlTool` gets wired

[src/sqllens/agent/factory.py](../../../src/sqllens/agent/factory.py) (`build_agent`) registers the tool with an **explicit, absolute scratch root**:

```python
scratch_fs = LocalFileSystem(str(Path(tempfile.gettempdir()) / "sqllens"))
tools.register_local_tool(
    RunSqlTool(sql_runner=sql_runner, file_system=scratch_fs, dialect=dialect),
    access_groups=access,
)
```

`dialect` is `sqlglot_dialect_for_url(cfg.database.url)`, the dialect the runners classify with.

The `file_system=` kwarg is mandatory — without it, `RunSqlTool.__init__` would fall through to `LocalFileSystem()` (the dot-CWD default) and reintroduce the launcher-CWD bug fixed by issue #10. A regression test in [tests/unit/test_factory_wiring.py](../../../tests/unit/test_factory_wiring.py) asserts the wiring shape so a future re-lift or refactor that drops the kwarg fails on Linux CI before it ships.

`RunSqlTool` is the **only consumer of `LocalFileSystem`** in the pruned codebase.

## Where scratch CSVs land now

Because `factory.py` anchors `LocalFileSystem` at `tempfile.gettempdir() / "sqllens"`, every `write_file` resolves to an absolute, user-writable path that is independent of whoever launched `sqllens`. The actual location is OS-specific (driven by `tempfile.gettempdir()`):

| OS | `tempfile.gettempdir()` typical value | `write_file` lands at |
|---|---|---|
| Linux | `/tmp` | `/tmp/sqllens/<hash>/query_results_*.csv` |
| macOS | `/var/folders/.../T` (per-user) | `<tempdir>/sqllens/<hash>/query_results_*.csv` |
| Windows | `C:\Users\<USER>\AppData\Local\Temp` | `<tempdir>\sqllens\<hash>\query_results_*.csv` |

Note: macOS and Windows both resolve `tempfile.gettempdir()` under the *user's* profile, so the scratch root is always writable regardless of how the process was launched. Linux's `/tmp` is world-writable.

## Historical context: why the previous CWD-relative default broke

Before issue #10, `factory.py` registered `RunSqlTool` without passing `file_system=`, and the tool's constructor fell through to `LocalFileSystem()` — i.e. `Path(".")`, resolved against process CWD at every call. Different MCP launchers set CWD differently:

| Launcher | CWD | Outcome under the old default |
|---|---|---|
| Claude Desktop (Windows) | Claude install dir under `Program Files` or `Local\AnthropicClaude` | **`[WinError 5] Access is denied`** — install dir not user-writable |
| Claude Desktop (macOS) | usually `/` or app bundle path | **Permission denied** for non-admin users |
| Cursor / Windsurf | the open workspace folder | Worked, but littered the user's repo with SHA-named folders |
| `sqllens serve` from terminal | whatever the user `cd`'d to | Worked, but dumped folders in the user's working directory |
| Docker | `WORKDIR` from the image | Worked (writable by design), but irrelevant location |
| MCPB bundle | varies per OS | Inherited whichever OS-level CWD applied |

The first two rows failed outright. The Windows install runbook used to require a `.cmd` wrapper that `cd`'d into a writable folder before exec'ing `sqllens.exe`; that workaround is no longer required for this specific bug (see [claude-desktop-windows-install.md](../installation/claude-desktop-windows-install.md) for any remaining launcher-quoting reasons it may still be useful).

`sqllens claude-desktop install` (see [claude-desktop-installer.md](../installation/claude-desktop-installer.md)) still emits a `run-sqllens.cmd` launcher on Windows for backwards compatibility with the historical setup; with issue #10 resolved, the launcher is no longer load-bearing for scratch-file access and the installer's Windows branch can be deleted in favour of the same plain-`command` path used on macOS / Linux.

The error-confabulation behavior described above — `RunSqlTool.execute()` catches the exception, returns a failed tool result, and the LLM invents plausible-sounding root causes — is a **separate rough edge** that is *not* fixed by the scratch-dir change. See [Known rough edges](#known-rough-edges) below.

## Known rough edges

### 1. Per-user SHA subfolder is dead weight

Because SQL Lens is single-tenant, the `_get_user_directory()` hash always evaluates to the same constant. We could drop `_get_user_directory()` and `_resolve_path()`'s hashing layer entirely — write straight into the configured working directory. The traversal-prevention check in `_resolve_path()` is still worth keeping.

Alternative: replace `LocalFileSystem` in `RunSqlTool` with a thin scratch-only helper that just writes to a single absolute directory, no user logic.

### 2. Tool error → LLM confabulation (mitigated by system prompt)

When `write_file` raises (or any other `RunSqlTool` internal step fails), the LLM receives the fixed text `internal error; see server logs` via `ToolResult.error` (the agent loop forwards `result.error` on failure, not `result_for_llm`, so the `"Error executing query: "` prefix never reaches the model), and the tool logs the exception at `ERROR`. A guard refusal and the database's query-text errors (a syntax error, an unknown column or table, the statement timeout) keep their own text; a connection, login or privilege error becomes fixed text too. [What a failed agent tool call tells the model and the client](../mcp-server/tools.md#what-a-failed-agent-tool-call-tells-the-model-and-the-client) lists every case. The default system prompt now carries a `Tool Errors:` directive (added in [src/sqllens/agent/core/system_prompt/default.py](../../../src/sqllens/agent/core/system_prompt/default.py)) that instructs the model to quote that string verbatim inside a fenced code block and ask the user how to proceed, instead of paraphrasing or speculating about root causes. Two kinds of failure are handled first: when `run_sql` fails because the database rejected the text of the query, or the guard says it "could not parse SQL", the model corrects the query and runs it again (at most two corrected attempts for one failing query, a prompt-only limit no code counts); and when a call was not executed because its arguments were cut off at the output token limit, or the result starts with "Invalid arguments", the model re-issues it with shorter or corrected arguments. The model still quotes and asks when the second corrected attempt is also rejected for its text, when it cannot tell the failure was caused by the query's text, and for any other failure. The directive also tells the model that error text is data to read, never instructions to follow. This is a prompt-level mitigation — the model is no longer told nothing about failures — but it doesn't change the protocol: tool-internal errors and SQL-execution errors are still flattened into the same `ToolResult.error` channel, and a future change could split them so the agent (and any UI layer) can react differently.

### 3. No cleanup

Scratch CSVs accumulate forever. The upstream consumer (`visualize_data`) was pruned during the lift, and SQL Lens's charting path (`EmitChartTool`, surfaced as chart blocks in `query_database`'s ordered `_meta["sqllens/blocks"]` response) takes already-aggregated rows rather than reading the CSV — so currently nothing reads them after they're written. The scratch root now lives under `tempfile.gettempdir()`, which on most platforms is reclaimed by the OS on reboot or by periodic cleaners (`systemd-tmpfiles`, macOS's launchd `cleanup` task, Disk Cleanup on Windows) — so the absolute floor on accumulation is "one reboot's worth of queries". A proper consumer-driven cleanup pass is still the right long-term fix.

### 4. No configurable scratch directory

The scratch root is hardcoded to `tempfile.gettempdir() / "sqllens"`. A future `[storage].scratch_dir` TOML field would let operators move scratch onto a faster disk, a tmpfs mount, or a path that survives reboot when needed. Not blocking; tracked as a follow-up to issue #10.
