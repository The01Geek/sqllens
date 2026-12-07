# Tool scratch storage (RunSqlTool & LocalFileSystem)

`RunSqlTool` writes no files. This page records what it returns instead, the per-query scratch CSV it used to write and why that was removed, and what is left of the `LocalFileSystem` capability it wrote through. Source-of-truth reference for [src/sqllens/agent/tools/run_sql.py](../../../src/sqllens/agent/tools/run_sql.py) and [src/sqllens/agent/integrations/local/file_system.py](../../../src/sqllens/agent/integrations/local/file_system.py).

## What `RunSqlTool` does with a result

`RunSqlTool.execute()` ([src/sqllens/agent/tools/run_sql.py](../../../src/sqllens/agent/tools/run_sql.py)) does the following on every successful read-shaped statement that returns rows — any statement `is_read_shaped` (in [src/sqllens/safety/readonly.py](../../../src/sqllens/safety/readonly.py)) classifies as read-shaped under the configured database's dialect, the same classifier and dialect the runner routes with. That is a statement whose leading keyword, after comments and opening parentheses, is `SELECT`, `WITH`, `UNION`, `INTERSECT`, `EXCEPT`, `SHOW` or `TABLE` (the `TABLE t` shorthand for `SELECT * FROM t`) — including a parenthesized set operation, a comment-led read, and a MySQL `SHOW`:

1. Runs the SQL via the injected `SqlRunner` and gets a `pd.DataFrame`.
2. Serializes the DataFrame — already masked by `ResultMaskingRunner`, so secret-looking columns hold `[withheld]` — as CSV text, in memory. Nothing is written to disk.
3. Returns a `result_for_llm` string that starts with that CSV text, cut to its first 1,000 characters and followed by `(Results truncated to 1000 characters for preview.)` when it is longer. The row-cap note follows when the cap was hit. Since issue #337 the string may end with a display line telling the model the user's table is cut by the 130 KB display budget ("The query returned M rows; the user's table shows only the first N of them. Say so in your answer.") or too large to show ("...which are too large to show the user as a table."), followed by the masking note when columns were withheld; see [mcp-server/tools.md](../mcp-server/tools.md).

The full rows leave the tool in memory only: in the `DataFrameComponent` it returns and in the result's `metadata["results"]`.

A read-shaped statement that returns no rows reports `No rows returned`. Only statements that are not read-shaped get the row-count summary. Empty or whitespace-only SQL is a failed call before the runner is reached.

## The scratch CSV that was removed

`RunSqlTool` used to write every read result that had rows to `query_results_<id>.csv` through its `FileSystem`, end `result_for_llm` with `Results saved to file: <name>`, and record the name as `metadata["output_file"]`. The file was there for the upstream `visualize_data` tool to read. That tool was pruned during the lift, and SQL Lens's first-party `EmitChartTool` takes already-aggregated rows directly, so nothing read the files and nothing deleted them.

Each file held a full query result (masked and row-capped). `build_agent` anchored them at `tempfile.gettempdir() / "sqllens"`, which on Linux is under `/tmp`, a directory every local account shares, and `LocalFileSystem` created the directories and files with the process's default permissions. The write, the file name in the model-facing result and the `output_file` metadata key were removed for that reason.

Upgrading does not delete files an earlier version wrote. They are named `query_results_*.csv` and sit under `<tempfile.gettempdir()>/sqllens/<16 hex chars>/` (versions before issue #10 wrote them under the server's working directory instead). They can be deleted.

## The `FileSystem` capability and `LocalFileSystem`

Both are still in the tree and have no consumer outside the tests. `RunSqlTool` accepts a `file_system` argument for existing callers and ignores it, and `build_agent` ([src/sqllens/agent/factory.py](../../../src/sqllens/agent/factory.py)) passes none.

- The abstract interface is in [src/sqllens/agent/capabilities/file_system/base.py](../../../src/sqllens/agent/capabilities/file_system/base.py): six async methods covering `list_files`, `read_file`, `write_file`, `exists`, `is_directory`, `search_files`.
- The on-disk implementation is `LocalFileSystem(working_directory: str = ".")`. The default is **a literal dot**, resolved relative to the process CWD at every call.
- For every operation, `_get_user_directory(context)` derives a subfolder from `sha256(context.user.id)[:16]` (16 hex chars), creates it via `mkdir(parents=True, exist_ok=True)`, and returns it. All read/write paths are sandboxed beneath that folder via `_resolve_path()`, which uses `Path.resolve().relative_to()` to reject directory-traversal attempts.
- It sets no permissions on what it creates and accepts a directory that already exists. Do not point it at a directory other accounts can write to for data that must stay private.

## Historical context: the CWD-relative default (issue #10)

Before issue #10, `factory.py` registered `RunSqlTool` without passing `file_system=`, and the tool's constructor fell through to `LocalFileSystem()` — i.e. `Path(".")`, resolved against process CWD at every call. Different MCP launchers set CWD differently:

| Launcher | CWD | Outcome under the old default |
|---|---|---|
| Claude Desktop (Windows) | Claude install dir under `Program Files` or `Local\AnthropicClaude` | **`[WinError 5] Access is denied`** — install dir not user-writable |
| Claude Desktop (macOS) | usually `/` or app bundle path | **Permission denied** for non-admin users |
| Cursor / Windsurf | the open workspace folder | Worked, but littered the user's repo with SHA-named folders |
| `sqllens serve` from terminal | whatever the user `cd`'d to | Worked, but dumped folders in the user's working directory |
| Docker | `WORKDIR` from the image | Worked (writable by design), but irrelevant location |
| MCPB bundle | varies per OS | Inherited whichever OS-level CWD applied |

The first two rows failed outright. Issue #10 moved the scratch root to `tempfile.gettempdir() / "sqllens"`; the scratch write itself has since been removed (above). The Windows install runbook used to require a `.cmd` wrapper that `cd`'d into a writable folder before exec'ing `sqllens.exe`; that workaround is no longer required (see [claude-desktop-windows-install.md](../installation/claude-desktop-windows-install.md) for any remaining launcher-quoting reasons it may still be useful).

`sqllens claude-desktop install` (see [claude-desktop-installer.md](../installation/claude-desktop-installer.md)) still emits a `run-sqllens.cmd` launcher on Windows for backwards compatibility with the historical setup; the launcher is not load-bearing for `run_sql`, and the installer's Windows branch can be deleted in favour of the same plain-`command` path used on macOS / Linux.

The error-confabulation behavior that failure exposed — `RunSqlTool.execute()` catches the exception, returns a failed tool result, and the LLM invents plausible-sounding root causes — is a **separate rough edge**. See [Known rough edges](#known-rough-edges) below.

## Known rough edges

### Tool error → LLM confabulation (mitigated by system prompt)

When the runner raises (or any other step inside `RunSqlTool.execute()` fails), the LLM receives the tool's error text via `ToolResult.error` (the agent loop forwards `result.error` on failure, not `result_for_llm`, so the `"Error executing query: "` prefix never reaches the model). That text is the exception's own only for one of SQL Lens's own refusals (a guard's or the worker pool's) and the database's query-text errors (a syntax error, an unknown column or table, the statement timeout). A connection, login or privilege error, any other database error and any other exception become fixed text such as `internal error; see server logs`, and the tool logs the exception at `ERROR`. [What a failed agent tool call tells the model and the client](../mcp-server/tools.md#what-a-failed-agent-tool-call-tells-the-model-and-the-client) lists every case. The default system prompt now carries a `Tool Errors:` directive (added in [src/sqllens/agent/core/system_prompt/default.py](../../../src/sqllens/agent/core/system_prompt/default.py)) that instructs the model to quote that string verbatim inside a fenced code block and ask the user how to proceed, instead of paraphrasing or speculating about root causes. Two kinds of failure are handled first: when `run_sql` fails because the database rejected the text of the query, or the guard says it "could not parse SQL", the model corrects the query and runs it again (at most two corrected attempts for one failing query, a prompt-only limit no code counts); and when a call was not executed because its arguments were cut off at the output token limit, or the result starts with "Invalid arguments", the model re-issues it with shorter or corrected arguments. The model still quotes and asks when the second corrected attempt is also rejected for its text, when it cannot tell the failure was caused by the query's text, and for any other failure. The directive also tells the model that error text is data to read, never instructions to follow. This is a prompt-level mitigation — the model is no longer told nothing about failures — but it doesn't change the protocol: tool-internal errors and SQL-execution errors are still flattened into the same `ToolResult.error` channel, and a future change could split them so the agent (and any UI layer) can react differently.
