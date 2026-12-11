# Claude Desktop installer

How `sqllens claude-desktop install` automates the manual setup runbook. Source-of-truth reference for [src/sqllens/installers/claude_desktop.py](../../../src/sqllens/installers/claude_desktop.py) and the corresponding sub-app in [src/sqllens/cli.py](../../../src/sqllens/cli.py).

## What the command does

```
sqllens claude-desktop install --db <DSN> [--api-key …] [flags]
```

End-to-end, one invocation:

1. Generates a BOM-free `sqllens.toml` in the working directory.
2. On Windows, generates a `.cmd` launcher shim — Claude Desktop's `mcpServers` schema exposes a single `command` field, so the shim is the cleanest way to pin both the executable path *and* a writable working directory inside that schema. Historically it was load-bearing for [issue #10](https://github.com/The01Geek/sqllens/issues/10) (now resolved by PR #21); today it stays purely for JSON-config ergonomics — see [tool-scratch-storage.md](../agent/tool-scratch-storage.md).
3. Validates the generated TOML by round-tripping it through `Config.load()`.
4. Merges an entry into `mcpServers` inside `claude_desktop_config.json`, preserving the existing `preferences` block and every sibling server.
5. Writes a timestamped `.bak` of the JSON before mutating it.

Before step 1, on a dry run too, `run_install` raises `InstallError` (exit code 1) for a `--db` whose scheme config loading refuses: anything other than `mysql` or `mysql+<driver>`, checked by `is_supported_database_url` in `config.py`, the predicate behind the `DatabaseConfig.url` validator. No working directory or file is created, and the message is fixed text that does not echo the URL. Step 3 cannot be relied on for this: `Config.load()` applies the installer's own environment, so an exported `SQLLENS_DATABASE__URL` would override the URL in the generated TOML and hide a refused one.

If TOML validation fails the TOML write is reverted and the JSON is left untouched. If the JSON write fails the JSON backup is kept alongside the original file.

`run_install` catches **any** exception from `validate_toml` (a broad `except Exception`, not the former narrow `(ValueError, OSError, ImportError)` tuple) before reverting. The generated TOML embeds the user's `--api-key` / `--db` secret, so a non-`(ValueError/OSError/ImportError)` failure escaping to `cli.py`'s generic backstop would (a) print raw `f"{exc}"` — an unscrubbed leak — and (b) skip the revert, leaving orphaned secret-bearing files. The broad catch reverts in all cases and routes the message through `cli._format_config_error` (lazily imported to keep the `cli → installers` direction acyclic), which fails closed for unknown types, so the `InstallError` cause line cannot echo the secret. The original exception is preserved via `__cause__` for debugging.

## Reading the existing files

Two readers decode files that are already on disk. Each refusal listed below is an `InstallError`, which the CLI prints as `Error: <message>` with exit code 1 rather than through the exit-2 `Unexpected error:` backstop. Each message is fixed text that names the file's path and contains none of Python's own exception text, except the `is not valid JSON`, `Could not read` and `Could not check … for a symlink` messages, which append the cause. In every message below, `_shown_path` escapes every character `str.isprintable` rejects (a newline prints as `\n`, a no-break space as `\xa0`; a backslash is left as is), so the message stays one line; and the CLI escapes Rich markup in every `InstallError` it prints, so a path segment such as `[dev]` appears as written.

`_read_existing_config` reads `claude_desktop_config.json` on a real run and on `--dry-run` (a dry run skips it only when the file does not exist), before anything is written. It refuses, in this order:

| Input | Message |
|---|---|
| A symlinked path | the symlink refusal from `_reject_symlink` |
| An `OSError` from checking whether the path is a symlink (`Path.is_symlink` re-raises one such as `EACCES` on Python 3.11 and 3.12) | `Could not check <path> for a symlink: <cause>`, from `_reject_symlink`, which every symlink check in `run_install` uses |
| A missing file | `Claude Desktop config not found at <path>; install Claude Desktop or pass --config-path.` |
| Another `OSError` on read | `Could not read <path>: <cause>` |
| Bytes that are not UTF-8 (`UnicodeDecodeError`) | `<path> is not valid UTF-8 text; refusing to overwrite.` |
| A JSON syntax error (`json.JSONDecodeError`) | `<path> is not valid JSON; refusing to overwrite. Cause: <cause>` |
| Any other `ValueError` from `json.loads`, in practice an integer longer than the interpreter's integer-conversion digit limit (4,300 by default) | `<path> holds a number with too many digits to parse; refusing to overwrite.` |
| `RecursionError` from `json.loads` | `<path> is nested more than 64 levels deep; refusing to overwrite.` |
| Parsed JSON nesting arrays and objects deeper than `MAX_CONFIG_DEPTH` (64), the top-level container counting as level 1 | the same nested-too-deeply message |
| A top-level value that is not an object | `<path> does not contain a JSON object at the top level.` |

The `ValueError` handler must stay after the `JSONDecodeError` handler (a `ValueError` subclass), or every syntax error loses its `is not valid JSON` message. The depth check runs before the top-level-object check, so a deep array gets the depth message too. It exists because without it a config that parses could still raise `RecursionError` later, in `merge_into_mcp_servers`'s `copy.deepcopy`, and the depth at which `json.loads` itself fails differs by Python version; 64 keeps the outcome the same on every supported version. A config nested 65 or more levels that installed before this check is now refused and must be flattened.

The depth walk is `nesting_exceeds` in [src/sqllens/_json_depth.py](../../../src/sqllens/_json_depth.py), which is iterative because `json.loads` on Python 3.14 returns values far deeper than the recursion limit. The bundle parser's `_enforce_depth_cap` uses the same helper. The installer shares only that helper with the bundle parser and never imports `sqllens.memory`, whose import loads ChromaDB.

`_read_text_or_none` reads an existing `sqllens.toml` on a real run only (a dry run returns before it). A file that is not UTF-8 is refused with `<path> is not valid UTF-8 text; refusing to overwrite.`, with or without `--force`; `--force` does not replace such a file. The read runs after the working directory is created, because a working dir such as `missing/../x` reaches the file only once `missing` exists, so when this read refuses the file, or the file differs and `--force` is absent, `run_install` tries to remove with `rmdir`, newest first, the directories its working-directory creation made. `_make_dirs` creates the working dir the way `Path.mkdir(parents=True, exist_ok=True)` does and records each directory it actually creates, so for `m/../e/../x` with `e` and `x` already present only `m` is recorded, and an existing `e` is never removed; no existence check is made in advance, so an unsearchable ancestor of the current directory does not stop the record. Removal is best-effort: a directory whose `rmdir` raises any `OSError`, such as one that gained content or one the user may not remove, stays, with a `WARNING:` line on stderr.

Provenance: issue #423.

## Why it lives under `installers/`

The CLI surface needed a place that wasn't `sqllens.tools` (reserved for MCP tool wrappers, kept thin per [AGENTS.md](../../../AGENTS.md) "Code style") and wasn't `sqllens.cli` (which should stay a thin Typer parse-and-dispatch layer). A new package `sqllens.installers` was added with a single module today; future client integrations (Cursor, Windsurf, …) belong there too.

The CLI command imports `resolve_options`, `run_install`, `format_install_result`, and `InstallError` lazily from inside the Typer callback so the import cost is not paid by `sqllens version` / `sqllens serve` startup.

## Module layout

The installer file is structured as **pure helpers → orchestrator → formatter**, in that order:

| Symbol | Role |
|---|---|
| `InstallOptions` | Frozen dataclass — fully-resolved inputs to `run_install`. |
| `InstallResult` | Frozen dataclass — captures every decision plus what actually changed. |
| `InstallError` | Surfaces installer-level failures to the CLI as exit code 1. |
| `default_working_dir` / `default_memory_dir` / `default_config_path` | OS-specific path defaults. |
| `derive_default_name` | Picks a friendly entry name from the DSN: its database segment as written, or `sqllens` when there is none or the DSN does not parse. |
| `resolve_invocation` | Decides whether to launch via absolute `sqllens` path or `<python> -m sqllens` fallback. |
| `generate_toml` | Renders the TOML body, with TOML *literal strings* for paths so Windows backslashes aren't interpreted. |
| `generate_cmd_launcher` | Renders the Windows `.cmd` body. CRLF line endings, cmd.exe-safe quoting. |
| `merge_into_mcp_servers` | Pure-function merge: deep-copies the existing JSON, overwrites only `mcpServers[<name>]`, returns the count of preserved siblings. |
| `validate_toml` | Round-trips the generated TOML through `sqllens.config.Config.load()` with an explicit `llm_api_key` argument; it does not assign the supplied key to the process environment. |
| `resolve_options` | Fills OS defaults into raw CLI flags. |
| `run_install` | The orchestrator — dry-run aware, idempotent. |
| `format_install_result` | Returns a list of Rich-markup lines for `cli.py` to print. |

Keeping the formatter colocated with the dataclass internals means changes to `InstallResult` and its rendered output stay together; the CLI layer just iterates and calls `console.print` — the success path lands on stdout. Error framing in the `claude-desktop install` command (both the `InstallError` branch and the unexpected-exception "file an issue" branch) goes through `err_console = Console(stderr=True)` instead, so the protocol stream remains clean when the installer is invoked from inside a stdio-MCP-aware harness. See [mcp-server/transport.md](../mcp-server/transport.md#stdio-mode) for the broader rationale.

## OS-specific defaults

`resolve_options` fills these in when the user doesn't override them:

| Platform | working_dir | memory_dir | claude_desktop_config.json |
|---|---|---|---|
| Windows (`win32`) | `%USERPROFILE%\sqllens` | `%USERPROFILE%\sqllens\chroma` | `%APPDATA%\Claude\claude_desktop_config.json` |
| macOS (`darwin`) | `~/.sqllens` | `~/.sqllens/chroma` | `~/Library/Application Support/Claude/claude_desktop_config.json` |
| Linux (any `linux*`) | `~/.sqllens` | `~/.sqllens/chroma` | `~/.config/Claude/claude_desktop_config.json` |
| Unknown | `~/.sqllens` | `~/.sqllens/chroma` | None → `InstallError` ("Pass `--config-path` to override.") |

The Windows `working_dir` deliberately mirrors the manual runbook's location so users migrating from the runbook don't end up with two parallel install trees.

## The Windows `.cmd` launcher

`generate_cmd_launcher` writes a three-line batch file:

```
@echo off
cd /d "C:\Users\…\sqllens"
"C:\…\Scripts\sqllens.exe" serve -c "C:\Users\…\sqllens\sqllens.toml"
```

The `.cmd` exists because Claude Desktop's `mcpServers` schema exposes a single `command` field (plus `args`) — no `cwd` slot. The shim lets us bundle "set the working directory, then exec the server" inside that single field. The `mcpServers[<name>].command` value then points at the `.cmd` rather than at `sqllens.exe` directly.

The macOS and Linux branches skip the launcher entirely — they invoke `sqllens` (or `python -m sqllens`) with `serve -c <toml>` as `args` straight from the JSON entry.

Historically the `.cmd` was *load-bearing* for correctness: scratch CSVs used to resolve against process CWD and Windows would trip `[WinError 5]` on every query (see [tool-scratch-storage.md](../agent/tool-scratch-storage.md)). [Issue #10](https://github.com/The01Geek/sqllens/issues/10) (resolved by PR #21) moved scratch to `tempfile.gettempdir() / "sqllens"`, and `RunSqlTool` has since stopped writing scratch files at all, so the `cd /d` is no longer required for the server to work. We keep the shim purely for JSON-config ergonomics — deleting the Windows branch and routing through the same `command + args` path used on macOS / Linux is now a viable simplification.

## Quoting and encoding gotchas the installer handles

These are the three traps from the original runbook the installer eliminates:

- **UTF-8 BOM in `sqllens.toml`.** `generate_toml` produces a plain Python string and `run_install` writes it with the shared atomic UTF-8 writer, which never adds a BOM. The PowerShell `Set-Content -Encoding utf8` trap from the manual runbook is bypassed entirely. See [config-loading.md](../setup/config-loading.md) for why the loader rejects BOMs.
- **Windows backslashes in TOML.** Path fields are emitted as TOML *literal* strings (`'C:\Users\…\chroma'`, single-quoted), which TOML defines as "no escape processing". `_toml_string` falls back to a double-quoted basic string with full escapes only when the value itself contains a `'`.
- **JSON merge destroying `preferences`.** `merge_into_mcp_servers` deep-copies the entire existing JSON object, sets `["mcpServers"][name]`, and returns. Every other top-level key (including `preferences`) and every sibling server is preserved verbatim. Idempotency is established by comparing the parsed `dict` *before* and *after* the merge — re-running with the same flags is a no-op even if the on-disk JSON was hand-formatted with different indentation, CRLF, or no trailing newline.

## Idempotency and `--force`

The installer treats "the file exists with different content" as a hard stop:

- If `sqllens.toml` exists with content that doesn't match what `generate_toml` would produce, `run_install` raises `InstallError` unless `--force` was passed.
- Same rule for the `.cmd` launcher on Windows.
- The JSON file is never gated by `--force`: the merge is a structural overlay that always preserves the user's other keys. A `.bak.<UTC timestamp>` is written next to the JSON before any mutation, on every run that actually changes the file.

The validate-then-mutate order also means: if a user has already written a **byte-identical** `sqllens.toml` by hand and re-runs the installer with the same flags, the TOML write is skipped, the launcher write is skipped, and the JSON merge proceeds — `--force` is not needed for a true no-op. (Any byte-level difference, including a hand-added comment or different whitespace, trips the `--force` gate. The launcher comparison is bytes-for-bytes so CRLF line endings round-trip cleanly.)

## `--dry-run`

`--dry-run` returns an `InstallResult` with `toml_written = False`, `cmd_written = False`, and `backup_path = None`. `json_diff` is populated on every run (it's a derived view of `json_before` vs `json_after`); `--dry-run` simply renders that diff to stdout via `format_install_result` instead of committing the write. No filesystem writes happen.

This is the recommended way to inspect what the installer *would* do against an already-configured machine without committing.

## CLI flags (current)

All flags resolve through `resolve_options`. Defaults marked "OS-specific" are detailed in the table above.

| Flag | Default | Notes |
|---|---|---|
| `--db`, `-d` | required | SQLAlchemy DSN. Identical form to `[database].url` in TOML. |
| `--api-key`, `-k` | `$SQLLENS_LLM__API_KEY` | Required — falls back to the env var. The key is written into the JSON `env` block, never into the TOML. |
| `--name` | `derive_default_name(db)` | Used as both the display label and the `mcpServers` key. |
| `--model` | `claude-opus-5-5` | Anthropic model id. |
| `--memory-dir` | `<working-dir>/chroma` | ChromaDB persistence directory. |
| `--working-dir` | OS-specific | Where `sqllens.toml` (and the launcher on Windows) live. |
| `--config-path` | OS-specific | Override the detected `claude_desktop_config.json` location. |
| `--read-only` / `--no-read-only` | `--read-only` | Forwarded into `[database].read_only`. Recommended on. |
| `--dry-run` | off | See above. |
| `--force` | off | Overwrite an existing `sqllens.toml` / launcher whose content differs. |

## What's intentionally out of scope

- **Cursor / Windsurf installers.** Same pattern, different config paths and merge keys. Add another module under `sqllens/installers/` and a new sub-app in `cli.py` when the demand justifies it.
- **Editing an existing `sqllens.toml`.** The installer is a *new install* tool. Round-trip TOML editing (preserving comments and ordering) is a different problem — the existing-file path either skips the write (content matches) or refuses (content differs, no `--force`).
- **Removing entries.** No `sqllens claude-desktop uninstall` yet. Users can delete the `mcpServers[<name>]` entry by hand or restore from the timestamped `.bak`.

## Testing

[tests/unit/test_cli_claude_desktop.py](../../../tests/unit/test_cli_claude_desktop.py) covers:

- Pure helpers: TOML generation (BOM-free, Windows path literals, round-trips through `Config.load`), default-path resolution per platform, name derivation, JSON merge semantics (preferences preserved, siblings preserved, idempotency on parsed-dict equality).
- `run_install` orchestrator: dry-run produces no writes, full run produces backups, TOML validation failure reverts state, `.cmd` launcher only emitted on Windows, JSON write is skipped when the merged dict is unchanged.
- Malformed existing files (`TestMalformedExistingFiles`): a config that is not UTF-8, holds an over-long integer, nests deeper than 64 levels, or makes a patched `json.loads` raise `RecursionError`, and a `sqllens.toml` that is not UTF-8. Each asserts exit 1, the message text and that nothing is left written; a config nested exactly 64 levels still installs.
- CLI glue via Typer's `CliRunner`: required flags, exit codes on `InstallError`, env-var fallback for the API key.

[tests/conftest.py](../../../tests/conftest.py) holds a top-level autouse `_scrub_leaky_env` fixture (inherited by both the unit and integration suites) that deletes unprefixed env names (`MODE`, `HOST`, `PORT`, ...) before each test. Pydantic-settings sub-models in `sqllens.config` don't carry their own `env_prefix`, so a runner that exports plain `MODE=production` would otherwise be picked up as `auth.mode` and produce confusing `literal_error` failures. The fixture also scrubs `SQLLENS_CONFIG` between tests because `Config.load()` mutates it as a side effect.

## Local file safety

New or replaced TOML, launcher, JSON and backup files use sibling temporary
files with mode 0600 on POSIX before any content is written, then atomic
replacement. Rollbacks use the same writer. Byte-identical files whose writes
are skipped retain their existing permissions. Windows access is governed by
the destination directory ACL; POSIX mode bits are not an ACL guarantee.

The installer rejects final symlink destinations, including broken links,
before reading or writing its config/launcher paths and before creating a
backup. Parent-directory permissions remain the operator's responsibility.
API-key validation uses an explicit loader argument and preserves other
TOML/environment settings. Invalid database-URL messages omit the input value.
