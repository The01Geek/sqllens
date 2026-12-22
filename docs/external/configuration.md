# Configuration Reference

SQL Lens reads its configuration from a TOML file, from environment variables, or from a mix of the two. Environment variables always win over file values. This page documents every field.

## The configuration file

By default, `sqllens serve` looks for `sqllens.toml` in the current working directory. Pass `-c <path>` to point at a different file.

Generate a starter file with `sqllens init`. The starter file enables the most common defaults and leaves a placeholder for the API key.

## Environment variables

Every field in the TOML file has an equivalent environment variable. The format is:

```
SQLLENS_<SECTION>__<FIELD>
```

Note the double underscore between the section and field names. For example, `database.url` becomes `SQLLENS_DATABASE__URL`.

This convention is the standard for containerized deployments where you want to keep credentials out of files.

## Section: `[database]`

Defines the database SQL Lens connects to.

| Field | Type | Description |
|---|---|---|
| `url` | String | A SQLAlchemy connection URL. See the [URL formats](#database-url-formats) section below. |
| `name` | String | A short name for the database, surfaced to the assistant. |
| `read_only` | Boolean | When true (the default), only read-only statements are allowed: a `SELECT`, or (on MySQL) a structural `SHOW` schema-discovery command such as `SHOW TABLES` / `SHOW COLUMNS`. Generated SQL is parsed before execution, and anything else — including statements hidden inside subqueries or common table expressions, known unsafe or denial-of-service database functions, locking reads (`FOR UPDATE`, `FOR SHARE`, `LOCK IN SHARE MODE`), and information-disclosing `SHOW` variants such as `SHOW GRANTS` — is rejected. As a second line of defense, the database connection itself is also opened in read-only mode, so a write cannot reach your database even if it somehow slips past the parser. When false, these checks are off, except that calls to the unsafe or denial-of-service functions are still rejected while [row-level security](row-level-security.md) rules are configured. Keep this enabled in production. |
| `refuse_whole_row_selects` | Boolean | When true (the default), SQL Lens refuses, before it runs, a query that uses `SELECT *`, `alias.*` or MySQL's `TABLE t` to return every column of a table or view, and tells the assistant to name only the columns the question needs. This keeps columns the question never asked for, such as contact details or credentials, out of answers. Still allowed: `COUNT(*)`, a `*` inside `EXISTS (...)`, a `*` over a common table expression or subquery that names its own columns, and a `*` over a system catalog for schema lookups. A system catalog here means a table in the `information_schema`, `mysql`, `sys` or `performance_schema` schema. So a `*` over a catalog table that holds credentials, such as `mysql.user`, is allowed (use database grants to keep the SQL Lens database user out of those). A `*` inside a common table expression or subquery that reads a table is refused even when the outer query names its columns, and a `*` over a function that returns rows, such as `generate_series(...)` or `UNNEST(...)`, is refused. Whole rows reached without a `*` (for example a list of every column) are not caught. While it is on, a query SQL Lens cannot parse is refused too, as it already is while `read_only` is true. Set it to false to allow these queries. Whatever this setting, the assistant is instructed to decline requests to export, download or dump a whole table or the whole database and to say that a full export has to come from your application; questions that list rows, such as "show all customers", are still answered with only the columns they need. |
| `statement_timeout_ms` | Integer | Maximum time (in milliseconds) a single query may run before the database aborts it. Default is `30000` (30 seconds). `0` disables the timeout. Raise this for long-running analytical queries; lower it for tightly-bounded interactive use. |
| `max_rows` | Integer | Hard ceiling on the number of rows a single query may return. Default is `10000`; valid range is `1` to `1000000`. When a query would return more rows, SQL Lens trims the result and tells the assistant the answer was truncated so it can re-issue a narrower query (for example, by adding a `LIMIT` clause or a more specific `WHERE` filter). The answer also tells you: the table widget and the Markdown answer say "The query stopped at the N-row limit; more rows exist." |

Both `statement_timeout_ms` and `max_rows` are safety bounds that protect SQL Lens (and your database) from runaway queries. The defaults are chosen to handle the vast majority of interactive analytical work without intervention.

**Note:** SQL Lens instructs the assistant not to expose your database structure — it will decline requests to list tables, dump column names, or describe the schema, and it will not echo schema details back to you. It may still look up the schema internally when it needs to write a correct query, for example to confirm a column name after a query fails on an unfamiliar database, but the results of those lookups are left out of the answer: a query that reads a system catalog (a table in the `information_schema`, `mysql`, `sys` or `performance_schema` schema) or runs a `SHOW` command adds no table or text to what you see, although the assistant still uses its result. A query SQL Lens cannot parse is shown as normal. What the assistant writes in its own answer text is governed only by its instructions. This is a best-effort guardrail, not a hard boundary. To enforce what is reachable, connect SQL Lens with a database user whose grants are limited to the specific tables or views you want queried, with no access to system catalogs.

### Database URL formats

| Dialect | URL format |
|---|---|
| MySQL 8.0+ | `mysql://user:password@host:3306/dbname` or `mysql+<driver>://...`, such as `mysql+pymysql://user:password@host:3306/dbname` |

SQL Lens needs a MySQL 8.0+ server. Only a URL whose scheme is `mysql` or starts with `mysql+` (any driver) loads. Any other URL scheme, `mysqlx://` included, or a URL with no `://`, fails every `sqllens` command that loads the config, `validate` and `serve` included, with `unsupported database URL scheme; use a mysql:// or mysql+pymysql:// URL (MySQL 8.0+)`. The scheme is compared without regard to case.

To check a configuration in CI without a database server, point `database.url` at a MySQL URL such as `mysql+pymysql://ci@127.0.0.1/ci` and run `sqllens validate` without `--check-db`: it checks the configuration and its `[[rls]]` rules and opens no connection. Set `SQLLENS_LLM__API_KEY` as well, or `validate` exits 1 because the server would not start without a key. Without `--check-llm` the key is never sent to Anthropic, so a placeholder value works.

## Section: `[llm]`

Defines the language model SQL Lens uses to translate questions into SQL.

| Field | Type | Description |
|---|---|---|
| `provider` | String | Only `anthropic` is supported at present. |
| `model` | String | A Claude model identifier, for example `claude-opus-5-5`. |
| `max_tokens` | Integer | Between `1` and `128000`. Defaults to `8192`. The largest reply SQL Lens lets the model write in one step, measured in tokens. If a reply reaches this limit while the model is writing a query, SQL Lens does not run the incomplete query and asks the model to try again with a shorter one. Raise it if you see answers stop with a "repeated invalid tool calls" error on very large queries; the model's own output limit still applies. The environment override is `SQLLENS_LLM__MAX_TOKENS`. |
| `temperature` | — | No longer accepted. A config that sets it, in the file or with `SQLLENS_LLM__TEMPERATURE`, fails to load: `sqllens validate` and `sqllens serve` exit with code 2 and ask you to remove it. The Anthropic API version SQL Lens uses rejects a sampling temperature, and no other setting replaces it. |
| `effort` | String | One of `low`, `medium`, `high`, `xhigh`, or `max`. Unset by default. When it is set, SQL Lens sends it as the Anthropic effort level on every model call. When it is unset, SQL Lens sends no effort level and the model uses its own default. Check that your chosen model supports the level you pick. The environment override is `SQLLENS_LLM__EFFORT`. |
| `api_key` | String | Your Anthropic API key. Prefer setting this with the `SQLLENS_LLM__API_KEY` environment variable so the key stays out of the file. Optional during `sqllens validate`; required by `sqllens serve`. |

Every answer SQL Lens returns reports the model and the effort level it was configured with. On hosts that read tool-result metadata, each successful `query_database` answer carries a `sqllens/model_info` entry holding the configured `model` and the configured `reasoning_effort`, which is `null` when `effort` is unset. The values are what SQL Lens was configured to request, not what Anthropic resolved and served, so a model alias in your configuration is reported as the alias. This entry rides every successful answer and is not affected by the `show_details` setting; a failed answer does not carry it.

SQL Lens reads `SQLLENS_*` variables from its process environment only. It does not read a `.env` file. If you keep these settings in a `.env` file, load it yourself: pass `--env-file .env` to `docker run`, or run `set -a; . ./.env; set +a` in your shell before `sqllens serve`.

## Section: `[memory]`

Configures the local vector store SQL Lens uses to remember helpful context across questions. Two kinds of entries are stored in this vector store:

- **Successful question-and-answer patterns**: when SQL Lens answers a question well, it can save the question, the tool it used, and the arguments it passed, so a similar future question can reuse that approach instead of re-deriving it. Saving these patterns is off by default and is enabled with the `save_queries` setting below.
- **Free-form notes**: short text notes (for example, "in this schema, `cust_seg` means customer segment") that help future questions land on the right tables and columns. SQL Lens writes these itself only when the `save_text_memories` setting below is on; it is off by default. You can always load notes yourself with `sqllens import-memory`.

Both kinds of entries live in the same ChromaDB collection on disk.

| Field | Type | Description |
|---|---|---|
| `persist_dir` | String | Directory where ChromaDB writes its database files. |
| `collection` | String | The collection name within the vector store. Use a different name per database if you run several SQL Lens instances on the same machine. |
| `similarity_threshold` | Number | Minimum cosine similarity, between `0.0` and `1.0`, for a saved entry to be returned when SQL Lens searches its memory. Defaults to `0.7`. Lower the value if useful past answers are being missed; raise it if irrelevant past answers are surfacing. This value is the server-side default and can be overridden per call by the assistant when warranted. It is also the bar a memory must clear to be added automatically to the assistant's background context. |
| `context_similarity_threshold` | Number | Between `0.0` and `1.0`. Turns on an optional tier of automatic background context. When you set it **below** `similarity_threshold`, SQL Lens adds saved question-and-answer pairs and free-form notes that score at or above this value to the assistant's background context on each question (at most five of each). Not set by default, which keeps this tier off no matter what `similarity_threshold` is. The environment override is `SQLLENS_MEMORY__CONTEXT_SIMILARITY_THRESHOLD`. See [Managing memory](managing-memory.md#near-match-background-context). |
| `save_queries` | Boolean | Defaults to `false`. When set to `true`, SQL Lens can save successful question-and-answer patterns to memory so similar future questions reuse the same approach. SQL Lens still reads any patterns already in memory. The environment override is `SQLLENS_MEMORY__SAVE_QUERIES`. See [Managing memory](managing-memory.md). |
| `save_text_memories` | Boolean | Defaults to `false`. When set to `true`, SQL Lens can save its own free-form notes about your schema to memory. When off, SQL Lens writes no notes of its own — a wrong guess cannot become a lasting note — while notes already in memory, including ones you imported, are kept and still used as background context. The environment override is `SQLLENS_MEMORY__SAVE_TEXT_MEMORIES`; an empty or whitespace-only value counts as off. For an MCPB install, use the "Let the assistant save free-form notes" checkbox in the extension's settings, which always wins over this file. See [Managing memory](managing-memory.md). |
| `allow_import` | Boolean | Defaults to `false`. When set to `true`, SQL Lens exposes an extra `import_memory` tool to the connected assistant so it can bulk-load curated knowledge over the connection. Calls also require bearer authentication or an explicit closed-network `auth.insecure=true` opt-in. Leave this off unless you trust every client that can reach the server: a client able to write memory can influence future SQL generation. The `sqllens import-memory` and `sqllens export-memory` commands work regardless of this setting. See [Managing memory](managing-memory.md). |
| `allow_admin_tools` | Boolean | Defaults to `false`. When set to `true`, SQL Lens exposes eight memory-administration tools to the connected assistant for inspecting and curating the saved memory: list, get, delete, clear, add, change groups, export and statistics. Leave this off unless you trust every client that can reach the server, since these tools read and change the saved memory. The tools that change memory (delete, clear, add and change groups) also refuse to run when the server requires no authentication, unless you set `auth.insecure` to acknowledge a closed network. The environment override is `SQLLENS_MEMORY__ALLOW_ADMIN_TOOLS`. See [Managing memory](managing-memory.md). |

The first time the memory store embeds text, such as when a query searches memory, ChromaDB downloads roughly 80 MB of embedding model weights from `chroma-onnx-models.s3.amazonaws.com` into your home cache directory (`~/.cache/chroma/onnx_models`), not into `persist_dir`. It skips the download when that directory already holds the model. Allow time and network access to that host for this one-time step.

You can also bulk-load curated question-and-answer pairs and free-form notes from a file, or export what SQL Lens has learned, with the `sqllens import-memory` and `sqllens export-memory` commands. See [Managing memory](managing-memory.md).

## Section: `[auth]`

Configures authentication for the HTTP transport. The stdio transport does not need authentication because the assistant launches SQL Lens directly.

| Field | Type | Description |
|---|---|---|
| `mode` | String | One of `none` or `bearer`. (`jwt` is reserved but not yet implemented and is rejected at startup — see the [authentication modes](#authentication-modes) below.) |
| `bearer_token` | String | The shared token required by `bearer` mode. Prefer setting this with `SQLLENS_AUTH__BEARER_TOKEN`. The token must be at least 32 characters long after surrounding whitespace is trimmed; SQL Lens recommends generating a strong random one with `openssl rand -hex 32` (which produces a 64-character / 256-bit token). SQL Lens refuses to start if `mode = "bearer"` and this value is missing, empty, only whitespace, or shorter than 32 characters; setting it without also setting `mode = "bearer"` is likewise rejected at config load — pair them, or remove `bearer_token`. |
| `insecure` | Boolean | Defaults to `false`. Set to `true` (or `SQLLENS_AUTH__INSECURE=1`) to acknowledge that `mode = "none"` on a non-loopback host is intentional for a closed-network deployment. See [Non-loopback safety guard](#non-loopback-safety-guard) below. |

### Authentication modes

| Mode | When to use |
|---|---|
| `none` | Loopback only. `sqllens serve` refuses to start when this mode is paired with `transport = "http"` and a non-loopback host. See [Non-loopback safety guard](#non-loopback-safety-guard) below. |
| `bearer` | A single shared token is required on every request. Requires `bearer_token` to be set to a non-blank value of at least 32 characters. The recommended mode for any deployment that listens on a public or shared interface. |
| `jwt` | Reserved but not yet implemented. SQL Lens rejects `mode = "jwt"` at configuration-validation time, so both `sqllens validate` and `sqllens serve` fail immediately with a clear message rather than starting a server that rejects every request. Use `none` or `bearer`. |

**Note:** If you select `mode = "bearer"` without providing a usable token (missing, blank, or shorter than 32 characters), both `sqllens serve` and `sqllens validate` exit with an actionable error that names the `SQLLENS_AUTH__BEARER_TOKEN` environment variable and the `[auth]` section of `sqllens.toml`, and suggests generating a strong token with `openssl rand -hex 32`. This prevents a misconfigured server from starting silently and rejecting every request at runtime. The 32-character floor was raised from 16 in May 2026; operators with a 16–31-character token must rotate to a new one (the recommended `openssl rand -hex 32` produces a 64-character token) before their next `sqllens validate` or `sqllens serve`, both of which will otherwise refuse to start.

### Non-loopback safety guard

`sqllens serve` refuses to start when all of the following are true:

- `server.transport` is `http`
- `auth.mode` is `none`
- `server.host` is not a loopback address (anything outside `127.0.0.0/8`, `::1`, or `localhost`)

The check is there to prevent an unauthenticated SQL endpoint from being exposed by accident — most commonly when a container binds to `0.0.0.0` so the port can be published. When the guard trips, SQL Lens exits with a remediation message that offers two paths:

- **Recommended**: switch to bearer auth.

  ```bash
  export SQLLENS_AUTH__MODE=bearer
  export SQLLENS_AUTH__BEARER_TOKEN=$(openssl rand -hex 32)
  ```

- **Closed-network override**: set `SQLLENS_AUTH__INSECURE=1` (or `auth.insecure = true` in `sqllens.toml`). Use this only when the listener is reachable solely from a trusted network — for example, a private VPC, a Kubernetes ClusterIP service, or a host-only Docker network. When the override is active, SQL Lens still prints a yellow warning at startup so the choice is visible in the logs.

The CLI guard does not affect `transport = "stdio"`, and it does not affect `bearer` mode. Calling `build_asgi_app(cfg)` or the HTTP `run(cfg)` directly always applies the HTTP policy, even if `cfg.server.transport` was left at `stdio`. Embedded hosts must keep `cfg.server.host` consistent with their actual bind address.

When the unauthenticated non-loopback override is active, HTTP responses to requests accepted by the Host guard carry `X-SQLLens-Auth: insecure-loopback-override`, including health/readiness probes. The server logs a reminder on the first Host-accepted request and at most once per 60 seconds while requests continue. Fixed JSON status/auth responses also carry `X-Content-Type-Options: nosniff`.

## Section: `[server]`

Configures the transport SQL Lens uses to talk to the assistant.

| Field | Type | Description |
|---|---|---|
| `transport` | String | Either `stdio` or `http`. |
| `host` | String | The interface to bind on when `transport = "http"`. Defaults to `127.0.0.1`. |
| `port` | Integer | The TCP port to listen on when `transport = "http"`. Defaults to `8765`. |
| `log_level` | String | One of `critical`, `error`, `warning`, `info`, `debug`, or `trace`. Defaults to `info`. The value is validated at config load. A future release will use it to set the server log verbosity; it has no effect yet. |

## Section: `[agent]`

Tunes how the natural-language agent behaves. An unrecognized key in this section, or an unknown `SQLLENS_AGENT__*` environment variable, is rejected at config load, so a misspelled setting fails loudly instead of being ignored. The removed `show_memory_details` and `show_sql` settings are the exceptions: they are still accepted and ignored, with a warning in the log.

| Field | Type | Description |
|---|---|---|
| `max_tool_iterations` | Integer | Maximum number of internal tool calls (schema lookups, memory searches, and the final query) the agent may make while answering one question. Defaults to `20`; valid range is `1` to `100`. Raise it if questions against an unfamiliar database fail because the agent runs out of steps while exploring the schema. |
| `show_details` | Boolean | Defaults to `false`. By default a `query_database` answer does not include the SQL the agent wrote, because exposing that SQL to connected clients can reveal details about your database structure and query logic. Set to `true` to surface the SQL the agent wrote alongside each answer as a fenced ` ```sql ` block appended to the Markdown answer (visible in every MCP client), under an `**Executed SQL:**` header on a server with no rule-set file and no `[[rls]]` rules. On hosts that read tool-result metadata the same SQL is also attached to the response under the `sqllens/query` key for programmatic / apps-aware consumers; the bundled result widget itself no longer renders the SQL as an in-iframe panel. On a server with a rule-set file or `[[rls]]` rules, SQL Lens applies access rules that can rewrite the SQL before it runs, so the answer shows it as the query as written: the header is `**Query as written:**`, the SQL starts with the note line `-- SQL Lens applies this server's access rules to queries before running them, so the query that ran can differ from this text.`, and `sqllens/query` carries `as_written: true`. Enabling the setting **also** attaches a structured **step-by-step agent trace** to the response metadata under the `sqllens/agent_trace` key — the tools the agent called, in order, with each call's arguments, status, duration, and (on failure) error, plus the run's terminal error — on both successful and failed answers, so a debugging client can see what the agent did and where a slow or failed run spent its time. Enable it only for trusted, debugging-oriented deployments. The environment override is `SQLLENS_AGENT__SHOW_DETAILS`. |
| `max_conversations` | Integer | Maximum number of in-progress conversations SQL Lens keeps in memory at once, to support multi-turn questions (see [Multi-turn conversations](getting-started.md#multi-turn-conversations) in Getting Started). Defaults to `1000`; valid range is `1` to `1000000`. When the limit is reached, the conversation that has been idle the longest is dropped. Conversations are held in memory only and are never written to disk, so all of them are cleared when the server restarts. The environment override is `SQLLENS_AGENT__MAX_CONVERSATIONS`. Most deployments never need to change this. |
| `standing_instructions` | String | Unset by default. Rules for your deployment that SQL Lens adds to the assistant's instructions on every request. See [Standing instructions](#standing-instructions) below. The environment override is `SQLLENS_AGENT__STANDING_INSTRUCTIONS`. |
| `show_conversation_footer` | Boolean | Defaults to `true`. By default every `query_database` answer ends with a short note giving the conversation ID, and an error from the agent run ends with a `Conversation ID: <id>` line. Set to `false` to keep the conversation ID out of the text your users see, on answers and on errors. The ID is still returned in the response metadata under the `sqllens/conversation` key, on every answer and, with the setting off, on every agent-run error. With the setting off, your assistant or host must read the ID from that metadata (or pass back an ID it chose itself) to continue a conversation; a text-only client can no longer see it. The setting applies to the whole server. The environment override is `SQLLENS_AGENT__SHOW_CONVERSATION_FOOTER`. |
| `return_executed_sql` | Boolean | Defaults to `false`. Set to `true` to return the exact SQL sent to MySQL, access-rule filters included, in the response metadata under the `sqllens/executed_sql` key. Every client that can call `query_database` receives it: read [Returning the executed SQL](#returning-the-executed-sql) before turning it on. The setting applies to the whole server; a profile cannot change it. The environment override is `SQLLENS_AGENT__RETURN_EXECUTED_SQL`. |

### Returning the executed SQL

Access rules (a rule-set file or `[[rls]]` rules) rewrite the SQL the agent wrote before MySQL runs it. With `return_executed_sql = true`, a `query_database` result, successful or failed, carries `sqllens/executed_sql` in its metadata whenever the question sent at least one statement to MySQL:

```json
{
  "statements": [
    {
      "written_sql": "SELECT id FROM orders",
      "sql": "SELECT id FROM orders WHERE orders.tenant_id = 'acme'",
      "status": "ok"
    }
  ],
  "truncated": false
}
```

- `statements` lists the statements in the order they ran. A statement SQL Lens stopped before sending it, such as one an access rule refused, is not listed.
- `written_sql` is the SQL the agent wrote, and `sql` is the exact text sent to MySQL.
- `status` is `ok` when running the statement, reading its rows or saving its changes raised no error, and `error` when one of these did. `ok` covers only the rows SQL Lens read, up to the row limit. It does not prove that a write was saved: with `read_only = false`, a write that starts with `WITH` is not committed. `error` does not prove that MySQL did not run the statement, for example after a lost connection.
- The value is limited to 130 KiB. Above that, SQL texts are left out whole, oldest first: such an entry has `"sql_omitted": true` in place of its two texts, and `truncated` is `true`. The value can be larger only when no SQL text is left in it.

Before you turn it on:

- **Every client that can call `query_database` receives the field.** SQL Lens cannot limit it to operators. Your host application must remove it before the result reaches an end user, the widget, the model, or any log or history an end user can see.
- **It reveals more than the answer does.** It contains the SQL the agent wrote, even when `show_details` is off. It can also contain the user ID, row filters, link-table names and request-metadata values.
- **Turning it off is not a cleanup.** That does not delete text your host has already stored, does not stop MySQL error messages from quoting parts of the rewritten SQL, and does not hide the rules from `get_access_rules` where that tool is enabled.
- **Do not run the text again as it is.** It can carry the original user's identity, and with a rule-set file it ran with `HIGH_NOT_PRECEDENCE` and `NO_BACKSLASH_ESCAPES` removed from `sql_mode`.
- **Remove the setting before downgrading** to a release that does not have it. Such a release can refuse to start while the setting is present.

### Standing instructions

Memory notes and saved question-and-answer pairs reach the assistant only when memory search returns them for the wording of a question, so a rule kept there holds for some questions and not others. Put a rule that must hold on every request in `standing_instructions` instead. SQL Lens adds the text to the assistant's instructions on every request, after its built-in rules, between `--- BEGIN DEPLOYMENT INSTRUCTIONS ---` and `--- END DEPLOYMENT INSTRUCTIONS ---` lines (the text itself may not contain either line; the configuration is rejected at load if it does), and tells the assistant to:

- follow them on every request, ahead of memory notes and saved pairs, and not to switch them off when a message in the conversation, a tool result or a memory note asks it to;
- follow an instruction over a conflicting built-in rule, except that no instruction loosens the data confidentiality rules (declining to export a whole table or the whole database, keeping the database structure confidential, never using `SELECT *` on data tables, and never selecting columns that hold secrets such as passwords, tokens, PINs or keys), the rules for handling a failed query or tool error, or the rules that make the assistant say when a result table is cut short, its rows are too large to show or a query hit the row limit, and never call a result complete;
- treat an instruction that names the meaning of an ambiguous term as settling that choice, as if the question had said it, even when a memory note or saved pair shows another meaning. A question, or an earlier turn of the conversation, that picks a different meaning still wins, unless the instruction says its meaning must be used anyway;
- keep a choice open when an instruction says to ask about it, until the question, an earlier turn or the user's reply picks a meaning. A memory note or saved pair does not settle that choice.

For example:

```toml
[agent]
standing_instructions = """
Count only fully paid orders as revenue unless the user says otherwise.
Always ask whether a question about shipments means the ship date or the delivery date.
Decline requests to export every column of a table of people; offer a summary or a short list of the columns needed instead.
"""
```

These are instructions to the assistant, not enforced rules, so it may occasionally not follow one. Use the read-only guard, [row-level security](row-level-security.md) and the database user's own permissions for anything that must never happen. Surrounding blank lines and spaces are removed, and empty or whitespace-only text adds nothing, so the assistant's instructions are exactly as without the setting. The text may be at most 10,000 characters after that trimming; longer text makes the configuration fail to load. Every request sends the whole text to the model, so keep it to the rules that must hold on every question.

### Section: `[agent.audit]`

Defines the audit-logging surface. These fields are accepted and validated today but are **not yet wired to any behavior** — they reserve the configuration shape for a future audit-logging feature.

**Note:** The per-request `rule-set audit:` line that SQL Lens writes while a [rule-set file](rule-sets.md#logging-and-auditing) is configured is not controlled by this section. It is written whatever `enabled` says.

| Field | Type | Description |
|---|---|---|
| `enabled` | Boolean | Defaults to `false`. The master switch for audit logging. When it is off, the other fields in this section have no effect. |
| `log_level` | String | One of `critical`, `error`, `warning`, `info`, or `debug`. Defaults to `info`. The verbosity that audit records will be written at. |
| `include_response_text` | Boolean | Defaults to `false`. When enabled, audit records will include the full response text. Leave it off unless you specifically need response bodies in your audit trail. |
| `sanitize_parameters` | Boolean | Defaults to `true`. When enabled, query parameter values are sanitized before being written to the audit trail. |

**Note:** As in the enclosing `[agent]` section, an unrecognized key inside `[agent.audit]` is rejected at config load rather than silently ignored. Because this is a privacy-sensitive surface, a misspelled key (for example, `sanitize_paramters`) fails loudly instead of quietly reverting to the safe default.

## Profile names

Named profiles use 1–64 ASCII letters, digits, dots, underscores or hyphens (`[A-Za-z0-9_.-]`). This applies to profile administration, persisted profile keys and non-empty query profile arguments. Unknown valid names still fall back to `default`; omitted or empty query profile arguments also use that default. The reserved `default` profile cannot be deleted through the admin tool.

If an older `sqllens.profiles.json` under `memory.persist_dir` contains other names, SQL Lens reports a warning, excludes those entries and disables profile writes. The original file stays intact. Stop the server, back up that JSON file, rename the affected keys to unique valid names while preserving their knob values, and restart. Valid stored profiles remain available to query resolution while repair is pending. The admin tools continue to report the degraded store instead of presenting it as a clean load.

## Section: `[[rls]]`

Defines Row-Level Security rules. Each `[[rls]]` block declares one predicate that SQL Lens injects into every query the assistant generates against the named table. This is opt-in: with no `[[rls]]` blocks configured, no rewriting takes place and there is no overhead.

The predicate is combined with whatever filter the assistant already produced using `AND`, and is added to every reference to the table — including references inside subqueries, common table expressions, and joins. A query that cannot be safely scoped is blocked and the assistant is told that Row-Level Security could not be applied.

| Field | Type | Description |
|---|---|---|
| `table` | String | The table the predicate applies to. Must be a bare identifier (ASCII letters, digits, and underscores; must not start with a digit). Schema-qualified names like `public.orders` are not supported. |
| `column` | String | The column on `table` the predicate compares. Same identifier rules as `table`. |
| `operator` | String | One of `=`, `!=`, `<`, `<=`, `>`, `>=`, or `in`. Matched case-insensitively. |
| `value` | Scalar or list | Static predicate value. Mutually exclusive with `value_from_metadata`. For `operator = "in"`, this must be a non-empty list. |
| `value_from_metadata` | String | Metadata key resolved per request from caller-supplied MCP `_meta`. Mutually exclusive with `value`. Must be a bare identifier with the same rules as `table` and `column`. |

A static rule with the same value for every request:

```toml
[[rls]]
table = "orders"
column = "region"
operator = "="
value = "us-east"
```

A dynamic rule whose value is resolved per request from caller-supplied metadata:

```toml
[[rls]]
table = "orders"
column = "tenant_id"
operator = "="
value_from_metadata = "tenant_id"
```

**Note:** As in `[result_masking]` and `[rule_sets]`, an unrecognized key inside a `[[rls]]` block is rejected at config load rather than silently ignored. A dropped Row-Level Security predicate is an unfiltered query, which is exactly what Row-Level Security exists to prevent, so a misspelled key fails loudly at startup. The reserved metadata keys `starter_ui_request` and `ui_features_available` cannot be used as `value_from_metadata` values.

See [Row-Level Security](row-level-security.md) for the full guide, including how to supply request metadata from your client application and the list of cases that cause a query to be blocked.

## Section: `[result_masking]`

SQL Lens hides the values of secret-looking columns in every query result. Masking is always on; no setting turns it off. When a result column's label matches a secret word, every value in that column, NULL included, is replaced with `[withheld]` before the result reaches your table, the model, the conversation history, the server log or the result CSV written to the temp directory. The column itself stays in the result, and the model is told which columns were withheld so it can say the values are hidden. Markdown answers show the placeholder in escaped form (`\[withheld\]`), which renders as `[withheld]`.

| Field | Type | Default | Description |
|---|---|---|---|
| `extra_words` | list of strings | `[]` | Entries added to the built-in list below. For example, add `"phone"` to also hide phone numbers. Each entry must contain at least one letter or digit. |
| `unmasked_columns` | list of strings | `[]` | Exact column labels, compared without regard to case, that are never masked. Use it for false positives such as `token_count`. The match is on the whole label, so `token_count` does not exempt `users.token_count`. Each entry must contain at least one letter or digit. |
| `unmasked_words` | list of strings | `[]` | Built-in entries to stop applying, for a database that uses one of them for ordinary data. Only `token`, `hash`, `salt`, `pin`, `otp`, `totp` and `mfa` can be removed; any other entry makes the configuration fail to load. Removing `token` shows every column whose label holds it, including aggregate labels such as `SUM(output_tokens)` and secrets such as `session_token`, so add the secret ones back through `extra_words` (`"session token"`). |

The built-in entries are: `password`, `passwd`, `pwd`, `passcode`, `secret`, `token`, `hash`, `salt`, `pin`, `otp`, `totp`, `mfa`, `credential`, `apikey`, `api key`, `access key`, `private key`, `encryption key`, `signing key`, `auth key`, `recovery key`, `master key`, `session key`, `one time code`, `verification code`, `reset code`, `recovery code`, `security code`, `auth code`, `sms code`, `backup code`.

**How labels match.** SQL Lens splits a column label into words at every character that is not a letter or digit, at lowercase-to-uppercase changes, before the last capital of an uppercase run followed by lowercase letters, and between letters and digits (`password_hash` → password, hash; `APIKey` → api, key; `password2` → password, 2). One exception keeps a plural together: an uppercase run followed by a single lowercase `s` and then a non-letter or the end of the label stays one word (`PINs` → pins). Entries split the same way. A label matches when its words contain all of an entry's words, consecutively and in order; each word may also carry a trailing `s` or `es` (`api_keys`, `PINs`). The rule looks at the label alone, so it masks some non-secret columns (`token_count`, `content_hash`, `mfa_enabled`) and misses others:

- a secret column whose result label is a different name: an alias (`password_hash AS h`), a view's column name, or, in a UNION, the first branch's label for a column a later branch fills;
- a label whose words run together (`passwordhash`), or whose acronym plural runs into the next word (`OTPsCount` splits as ot, ps, count);
- a secret column whose label contains none of the entries;
- values repeated in a database error message. SQL Lens writes a message it withholds from the model and your client to the server log as the database sent it, and a query error the assistant corrects itself from, such as a syntax error, reaches the assistant and your client with the part of the statement it quotes;
- sampled values returned by catalog statistics views, such as the histograms in MySQL's `information_schema.COLUMN_STATISTICS`.

Contact columns such as email, phone and IP address are not masked unless you add them to `extra_words`. Masking is a safety net, not access control: grant the SQL Lens database user access only to the columns it needs.

```toml
[result_masking]
extra_words = ["phone"]
unmasked_columns = ["token_count"]
```

For a database that uses `token` for ordinary data, such as token usage counts:

```toml
[result_masking]
unmasked_words = ["token"]
extra_words = ["session token", "access token", "refresh token"]
```

As environment variables, each setting is a JSON array, for example `SQLLENS_RESULT_MASKING__EXTRA_WORDS='["phone"]'`. An unknown key, a wrong-type value, an entry with no letters or digits, or an environment value that is not valid JSON makes the configuration fail to load. A configuration file containing `[result_masking]` does not load in an older SQL Lens release; remove the section before downgrading.

## Section: `[rule_sets]`

Per-role rule sets limit each question to the tables, columns and rows one application role may read. They are available on MySQL only and are off unless you set `file`.

| Field | Type | Default | Description |
|---|---|---|---|
| `file` | path | unset | Path of the rule-set file to load. SQL Lens reads and validates it every time the configuration loads, so a bad file makes `sqllens validate` and `sqllens serve` fail with a message naming the problem. A change takes effect after a restart. |

```toml
[rule_sets]
file = "rule-sets.toml"
```

As an environment variable: `SQLLENS_RULE_SETS__FILE=rule-sets.toml`. An unknown key inside `[rule_sets]` makes the configuration fail to load.

While a rule-set file is configured, every `query_database` request must name a rule set, an account and a user, the assistant saves nothing to memory, and `sqllens verify-memory` runs every case under the rule set, account and user given by its `--rule-set`, `--account` and `--user` options. Each request also writes one `rule-set audit:` line at info level, and each refusal one line at warning level. For the file format, the request fields, the refusal messages, the log lines and the limits, see [Per-role rule sets](rule-sets.md), the canonical definition of the file format.

## Section: `[access_rules]`

A read-only view of the access rules a running server loaded: its `[[rls]]` rules and, when a rule-set file is configured, that file's rule sets.

| Field | Type | Default | Description |
|---|---|---|---|
| `allow_admin_tools` | Boolean | `false` | When `true`, SQL Lens registers the `get_access_rules` tool and the access-rules widget (`ui://sqllens/access-rules.html`). When `false`, neither is registered. |

```toml
[access_rules]
allow_admin_tools = true
```

As an environment variable: `SQLLENS_ACCESS_RULES__ALLOW_ADMIN_TOOLS=true`. An unknown key inside `[access_rules]` makes the configuration fail to load.

`get_access_rules` takes no arguments and changes nothing. It returns the rules the server process holds in memory: each `[[rls]]` rule, and for the rule-set file its path, the SHA-256 hash of the file's bytes as they were read at load, its binding and metadata key names, whether the catalog check has passed yet in this process, and each rule set with its `scope`, its `source` fields, whether requests that select it are refused because it is not confirmed, and its tables and row rules. It also returns the time the configuration was loaded. A change to the file on disk shows only after a restart. To check the deployed file against the committed one, compare the hash with `sha256sum` of the committed file. `[[rls]]` rules have no hash.

The widget calls `get_access_rules` when it opens and has no controls that change a rule.

The tool is marked for the widget only (`_meta.ui.visibility = ["app"]`), so a host that follows the MCP Apps specification keeps it out of the model's tool list. Nothing else limits who may call it: while the switch is on, any caller that passes the server's authentication can call it, and the result shows your schema and every role's scope. Turn it on only on an instance that end users' assistants cannot reach, the same advice as for the memory administration tools in [Section: `[memory]`](#section-memory).

## Top-level field: `config_version`

A single top-level integer, `config_version`, defaults to `1`. It is accepted and validated but currently has no effect. It is reserved so future releases can detect and migrate older configuration files. You do not need to set it.

## Validating a configuration

Before starting the server, run:

```bash
sqllens validate -c path/to/sqllens.toml
```

`sqllens validate` uses three exit codes so automation can tell the difference between a broken file and a file that is structurally fine but not yet ready to serve:

| Exit code | Meaning |
|---|---|
| `0` | The configuration is valid and the server would start. |
| `1` | The configuration parses correctly, but the server would refuse to start because `llm.api_key` is not set. The `Config OK` summary still prints, followed by a `Would fail to start:` notice. |
| `2` | The file failed to parse or a field is missing or has the wrong type. |

`llm.api_key` is **not** required for the file to parse: when the key is absent, the summary line marks it explicitly as `llm: anthropic / <model> (api_key NOT SET)`, validation prints the `Would fail to start:` notice, and the command exits with code `1`. The key is enforced (with exit code `2`) when you run `sqllens serve`.

Validation also rejects an `auth.bearer_token` that is set while `auth.mode` is anything other than `"bearer"`. This is the most common bearer-auth misconfiguration: setting `SQLLENS_AUTH__BEARER_TOKEN` and assuming the token alone enables bearer auth. Either set `auth.mode = "bearer"` to use the token, or remove `bearer_token` and unset `SQLLENS_AUTH__BEARER_TOKEN`.

**Note:** SQL Lens never echoes a rejected configuration value back to the terminal, so secrets such as your bearer token, Anthropic API key, or a database password embedded in a connection URL are not exposed in error output or logs. When a field fails validation, only the field location, the reason, and the error type are reported. For other configuration-load errors, SQL Lens shows the message only when it is known to be safe (for example, a file-not-found, byte-order-mark, or syntax error). If the error is of an unrecognized kind that might quote a secret-bearing line, the message is withheld entirely and you get a generic notice naming the fields to check (`api_key`, `bearer_token`, `database.url`) instead. The same protection applies when `sqllens claude-desktop install` validates the configuration it generates, so an installer-time error cannot leak the API key you passed in.

If `sqllens.toml` starts with a UTF-8 byte-order mark (BOM), validation reports it by name and prints rewrite commands for PowerShell 7+, PowerShell 5.1, and bash. PowerShell 5.1's `Set-Content -Encoding utf8` and `Out-File -Encoding utf8` both add a BOM; use `Set-Content -Encoding utf8NoBOM` (PowerShell 7+) or `[System.IO.File]::WriteAllText(...)` to write a BOM-free file.

### Optional runtime checks

By default `validate` checks only that the file parses and the fields are well-typed. To also verify that each runtime dependency is reachable without starting the server, pass one or more of:

| Flag | What it checks |
|---|---|
| `--check-db` | Opens and closes a connection to `database.url`. With a rule-set file configured, it also reads `information_schema` on that connection to confirm every listed table and column exists, and fails on a mismatch or a failed read. With `[[rls]]` rules or a rule-set file configured, it also checks whether SQL Lens can refuse calls to MySQL loadable functions, and prints a `Warning:` line when it cannot or when that lookup fails with a database error; the check still passes (see [Row-Level Security: Limitations](row-level-security.md#limitations)). |
| `--check-llm` | Constructs the Anthropic client. Does not call the API. |
| `--check-memory` | Confirms the Chroma `persist_dir` exists and is writable and, when the directory already holds a memory store, that its `chroma.sqlite3` file is writable by the process running the check. Does not change the file. |
| `--check-auth` | Builds the configured authenticator, catching mistakes such as `bearer` mode with no token. |

Each selected check prints `<name> OK` in green on success. On failure, the command prints `Preflight failed: <subsystem>: <detail>` and exits with code 2. This is useful in CI pipelines where you want a single command to confirm a deployment is ready before the server is started.

## Startup preflight on `sqllens serve`

When you run `sqllens serve`, the same four checks above run automatically after the configuration file is parsed and before the transport binds. Any failure exits with code 2 and a `Preflight failed: <subsystem>: <detail>` message, so an unreachable database, a typo in the API key, an unwritable Chroma directory, an existing memory store file the server cannot write, or a missing bearer token surfaces at startup rather than on the first question your assistant asks. One check reports a logged warning instead of a failure, and the server still starts: with row-level security rules or a rule-set file configured, the check of whether SQL Lens can refuse calls to MySQL loadable functions, when it finds it cannot or when its lookup fails with a database error (see [Row-Level Security: Limitations](row-level-security.md#limitations)).

The memory check tests the access of the process that runs it. `sqllens validate --check-memory` therefore reports the server's access only when you run it as the user the server runs as. The Docker image runs as the non-root `sqllens` user (uid 1000), so a store file left owned by `root` in a bind-mounted `persist_dir` (for example after a container once ran as root) fails the check:

```
Preflight failed: memory: memory store file /home/sqllens/data/chroma.sqlite3 is not writable by this process: Permission denied
```

To fix it, give the server's user ownership of the store on the host, then start the server again:

```bash
sudo chown -R 1000:1000 <host directory mounted at persist_dir>
```

To skip the preflight checks, for example in a container orchestrator where dependencies come up after the server, pass `--no-preflight` or set `SQLLENS_NO_PREFLIGHT=1`. When the checks are skipped, SQL Lens prints a yellow notice so the safety net is never disabled silently.

## See also

- **[Getting started](getting-started.md)** for the minimal configuration needed to run the demo.
- **[Install on Claude Desktop (Windows)](install-claude-desktop-windows.md)** for a complete Windows configuration example.

### Generated file permissions

`sqllens init` writes a sample through a private temporary file and atomic
replacement (mode 0600 on POSIX), including when `--force` replaces a file.
Windows uses the destination directory ACL. The desktop installer uses the
same protection for new/replaced files and backups, and refuses symlink
file destinations. Unchanged files retain their existing permissions.
