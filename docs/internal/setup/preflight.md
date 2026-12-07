# Eager preflight on `sqllens serve`

<!-- verified-against: caaa838 2026-11-12 -->

Source-of-truth reference for [src/sqllens/preflight.py](../../../src/sqllens/preflight.py) and its integration into the [CLI](../../../src/sqllens/cli.py). Tracks production-readiness item **S-4** in [production-readiness-v0.1.0.md](../operations/production-readiness-v0.1.0.md).

## Why preflight exists

Before this module, infrastructure misconfiguration (bad DSN, missing API key, unwritable Chroma persist dir, bearer mode with no token) was deferred until the first `query_database` MCP call. There it landed inside the agent's blanket exception handler, which collapses every internal error into a generic "Please try again" message in the MCP client. Operators had no startup signal to fail fast on, and the real driver error sat only in stderr.

`run_preflight(cfg)` runs four probes immediately after `Config.load()` in `sqllens serve` and exits with code 2 and a single-line `Preflight failed: <subsystem>: <detail>` message if any of them fails. That puts the fail-fast guard before the transport binds the port — operators see a clear, actionable error before any MCP client connects.

## Public surface

```python
from sqllens.preflight import (
    PreflightError,
    probe_database,
    probe_llm,
    probe_memory,
    probe_auth,
    run_preflight,
)
```

`PreflightError(subsystem, detail)` exposes `.subsystem` (`Literal["database", "llm", "memory", "auth"]`) and `.detail` (the client-facing diagnostic). Its `__str__` is `f"{subsystem}: {detail}"`, which the CLI prefixes with `Preflight failed:` for the user-facing line.

Each `probe_*` accepts a fully-loaded `Config` and raises `PreflightError` on failure. On success `probe_database` returns a list of warnings (empty when there are none) and the other three return `None`. A warning is a condition the operator should see that does not stop the server from starting; today the only one is the loadable-function check described under `probe_database`. The originating driver exception is chained via `__cause__` so callers that re-raise (or `pytest -s` runs) still see the full traceback.

### Exception-narrowing contract

Connection probes catch the driver / SDK exception base for the subsystem they validate and re-label it as a `PreflightError`. MySQL URL parsing separately catches `ValueError` before calling the driver. Anything else — `TypeError`, `AttributeError`, an `ImportError` from a missing transitive dep, or any other programmer error — propagates as itself. The point is to avoid masking bugs by re-labelling them as "database failure" or "llm failure"; a `TypeError` from preflight should surface as a `TypeError`, not as `database: TypeError: ...`.

| Probe | Caught (re-labelled as `PreflightError`) | Propagated as-is |
|---|---|---|
| `probe_database` (sqlite) | `sqlite3.Error`, `ValueError` (URL rejected by `sqlite_path_from_url`, or raised while opening) | everything else |
| `probe_database` (mysql) | `pymysql.MySQLError`; URL-parser `ValueError` before connecting | everything else (the explicit `ImportError` branch above this catch reports a broken install: PyMySQL is a core dependency, so its absence raises a `PreflightError` asking to reinstall `sqllens`) |
| `probe_llm` | `anthropic.AnthropicError` | everything else, including `ImportError` from `import anthropic` or `from sqllens.agent.integrations import AnthropicLlmService` — these imports are deliberately kept **outside** the `try` block so a packaging breakage doesn't masquerade as an "llm" subsystem failure |
| `probe_auth` | `ValueError` (and a residual `Exception` catch for parity with `build_authenticator`'s historic surface) | n/a |

`run_preflight(cfg)` runs the four probes in a fixed order — `database → llm → memory → auth` — and short-circuits at the first failure. When every probe passes it returns the warnings they reported. Ordering is most-likely-to-fail first: DSN typos and missing API keys are the common operator mistakes; the Chroma persist dir and auth mode rarely change.

## What each probe does (and doesn't do)

### `probe_database`

Opens and immediately closes a connection to `cfg.database.url`. **Runs no query of its own** (except the SQLite read-only schema-header read described below and, on MySQL, the rule-set catalog check with `[rule_sets] file` set and one loadable-function lookup with `[[rls]]` rules or `[rule_sets] file` set; on MySQL the driver's connect still sends its own session setup statements, such as `SET NAMES`) — that would burn a round-trip and could trigger permission errors unrelated to reachability.

Scheme handling:

| URL prefix | Driver | Timeout |
|---|---|---|
| `sqlite://`, `sqlite+...://` | `connect_sqlite(path, read_only=cfg.database.read_only, timeout=5)` — the same open the query runner uses, with the path from `sqlite_path_from_url` (three slashes relative to the working directory, four absolute; a URL with query parameters or a host/user/password/port fails with the helper's message). With `read_only = true` the file opens through the `mode=ro` URI and the probe reads `PRAGMA schema_version`, so a missing file, a directory or a non-empty non-database file fails with `could not open SQLite database <path> (resolved to <absolute path>)` instead of being created (a zero-byte file opens as an empty database). With `read_only = false` it is a plain open, which creates a missing file. | `timeout` is lock-wait, **not** connect-timeout. The `open()` call is the only blocking step and is effectively instant for local files. |
| `mysql://`, `mysql+...://` | `pymysql.connect(connect_timeout=5)` | `mysql_connect_kwargs` in `src/sqllens/rule_sets.py` parses the URL with `urllib.parse.urlparse` into `host/port/user/password/database`. A missing user or host, or a non-numeric port, raises a `PreflightError` with the fixed text `invalid MySQL URL; it must name a user and host and a numeric port` before connecting. `urllib.parse.unquote` is applied to the username and password, matching SQLAlchemy's `make_url` — so a password containing `/` written as `%2F` authenticates correctly. With a rule-set file configured, `_check_rule_set_catalog` runs `check_catalog`, the rule-set existence check, on the open connection: a mismatch raises `PreflightError` with the mismatch list, a catalog read that fails raises one asking to check the user's privileges, and a pass marks the catalog confirmed so requests skip the check (see [database-connectors/rule-sets.md](../database-connectors/rule-sets.md)). |

A URL with no `://` separator fails fast with `database.url is missing the '://' separator`, and a scheme that starts with neither `sqlite` nor `mysql` with `unsupported database scheme (expected sqlite/mysql)`, rather than reaching the driver. Any scheme starting with `mysql`, `mysqlx` included, goes to the MySQL branch. Config loading refuses all of these except `mysql`/`mysql+…` and `sqlite…` first (see [config-loading.md](config-loading.md)), so the probe meets the others only from a programmatic caller that built the config without validation.

The 5-second connect timeout (`_DB_CONNECT_TIMEOUT_SECONDS`) bounds how long a wedged host can extend startup. SQLite gets the same value passed for completeness even though it doesn't apply — the file open is unbounded on a wedged remote mount, but operators using SQLite over NFS already know what they signed up for.

**Loadable-function check (warning only).** With `[[rls]]` rules or a rule-set file configured on MySQL, the probe then calls `loadable_function_check_warning` (`src/sqllens/safety/relations.py`) on the same connection: the lookup the relation check runs per statement, run once. If the role may not read `performance_schema.user_defined_functions` (MySQL error 1142 or 1143 on a PyMySQL error) or the server runs with `performance_schema` off, calls to MySQL loadable functions are not refused under row rules, and the probe returns one warning naming the reason and the remedy. The probe still passes. That function never raises, so a lookup that fails any other way is a warning as well, not a `PreflightError`. Why this is a warning and not a failure is in [row-level-security.md](../database-connectors/row-level-security.md#database-relation-checks).

### `probe_llm`

Constructs `AnthropicLlmService(model=cfg.llm.model, api_key=cfg.llm.api_key.get_secret_value())`. Goes through the service class rather than the SDK client directly so the `ANTHROPIC_BASE_URL` / `ANTHROPIC_API_KEY` / `ANTHROPIC_MODEL` env-var fallback and the model-default behavior match what [`build_agent`](../agent/factory.md) will instantiate at serve time.

**No network round-trip.** A real `messages.create` would cost a billed token and slow restarts. Construction alone checks only that the service and its SDK client can be built. It does not check the key: an empty key is not forwarded to the SDK, and neither an empty nor a wrong key fails until the first model request.

If `cfg.llm.api_key is None`, the probe raises `PreflightError("llm", API_KEY_MISSING_MESSAGE)` — same message the CLI's earlier `cfg.llm.api_key is None` gate uses. The earlier gate stays in place because it runs whether or not preflight is enabled.

### `probe_memory`

Creates `cfg.memory.persist_dir` (with parents) and confirms writability by touching and removing a sentinel file (`.sqllens-preflight`). Uses an actual touch rather than `os.access` because `os.access` gives wrong answers under EUID/ACL setups and races with the real write.

**Does not open a Chroma collection.** That would trigger the ~80 MB embedding-model download on first run (see [agent/memory.md](../agent/memory.md)), which by design stays lazy — the first `query_database` call already pays that cost and we don't want to repeat it on every restart.

The sentinel-removal is wrapped in `contextlib.suppress(OSError)` so a permission flip between `touch` and `unlink` can't shadow the real probe result. If the touch succeeded, the directory is writable; cleanup noise is irrelevant.

**Existing store file check.** After the sentinel check, the probe opens `persist_dir / "chroma.sqlite3"` with `open(path, "r+b")` and closes it without writing, so the file's bytes are unchanged. A writable directory can still hold a store file this process cannot write (for example a root-owned file left in a bind mount by a root container), and Chroma (observed on 1.5.9) then cannot open the store at all, even to read it. Outcomes:

- `FileNotFoundError` (no store yet): the probe passes.
- `PermissionError` or `errno.EROFS`: `PreflightError("memory", "memory store file <path> is not writable by this process: <strerror>")`.
- Any other `OSError` (for example the path is a directory): `PreflightError("memory", "cannot open memory store file <path> for writing: <strerror>")`.

The open is a real `r+b` open, not `os.access`, for the same EUID/ACL reason as the sentinel. It is not a SQLite `mode=rw` connection either: SQLite silently falls back to read-only on a mode 0444 file, so that check passes on the exact store this one exists to catch. Only `chroma.sqlite3` is checked; nothing inside the store's segment directories is opened.

**Ordering constraint.** `probe_memory` must run before this process opens the store. On unix, closing any descriptor on `chroma.sqlite3` drops every SQLite (POSIX advisory) lock the same process holds on that file, so opening and closing it while a Chroma connection is live in-process could corrupt the store. Both callers satisfy this: `sqllens serve` calls `run_preflight(cfg)` before `run(cfg)`, and `sqllens validate` opens no store.

The check tests the access of the process that runs it, so `sqllens validate --check-memory` reflects the server's access only when run as the server's user. A process running as root normally bypasses file permission bits and passes. Windows behavior of the `r+b` check is not established.

### `probe_auth`

Calls `build_authenticator(cfg.auth)`. The function raises `ValueError` with an actionable message (e.g. `auth.mode='bearer' requires auth.bearer_token to be set`) when its preconditions aren't met. The probe catches `ValueError` specifically and passes the message through unmodified — prefixing it with `ValueError:` would make a config oversight read like an internal bug.

For stdio mode this is the only place the auth config is exercised before the first request. A `mode = "bearer"` config with no token (silent footgun in stdio today) now fails at startup instead of going undetected.

## CLI integration

### `sqllens serve`

Runs `run_preflight(cfg)` after `Config.load` and the `cfg.llm.api_key is None` gate, before `run(cfg)`. Each warning it returns is logged at WARNING on the `sqllens.preflight` logger, and the server starts. On `PreflightError`:

```
Preflight failed: <subsystem>: <detail>
```

Exit code 2.

`--no-preflight` (or `SQLLENS_NO_PREFLIGHT=1`) skips all four probes. The skip is announced in yellow:

```
Preflight skipped (--no-preflight).
```

This is intentional UX — operators in container orchestrators where dependencies come up after the server (init-container patterns, sidecars, late-binding DSN) need the escape hatch, but losing the safety net silently is worse than the orchestration friction it removes.

### `sqllens validate`

Schema validation is always run. Four opt-in flags select preflight probes:

| Flag | Runs |
|---|---|
| `--check-db` | `probe_database` |
| `--check-llm` | `probe_llm` |
| `--check-memory` | `probe_memory` |
| `--check-auth` | `probe_auth` |

Each selected probe prints `<label> OK` in green on success, after one `Warning: <text>` line on stderr for each warning it returned (the exit code stays 0), or `Preflight failed: <subsystem>: <detail>` and exits 2 on failure. The probes run in the order the flags appear in the source (db → llm → memory → auth) — same as `run_preflight`.

`validate` without any `--check-*` flag remains structural-only, preserving its existing CI-friendly contract (no DB, no LLM, no Chroma I/O).

## Error message format

All preflight failures share the format:

```
Preflight failed: <subsystem>: <detail>
```

Where `<subsystem>` is one of `database | llm | memory | auth` and `<detail>` is either:

- A driver exception class and fixed connection-failure guidance (database probe); URL-format errors also omit supplied values.
- The constructor exception rendered the same way (llm probe).
- A short cause string for filesystem failures, naming the directory or store file (memory probe).
- The raw `ValueError.args[0]` from `build_authenticator` (auth probe).

Database driver messages are withheld from the printed diagnostic because they may include connection details. The original exception remains available through `__cause__` to in-process callers. This sanitization is scoped to database URL/driver failures.

## What preflight is *not*

- **Not a query check.** It verifies reachability and config validity, not that the role can `SELECT` anything specific. A connection-OK database with zero table grants will still surface `permission denied` from the agent at query time.
- **Not a port-binding check.** The transport binds the port after preflight passes. A port collision still surfaces as a uvicorn error a moment later — separate failure surface.
- **Not a replacement for the agent's blanket exception handler.** That handler still wraps tool execution; preflight only addresses the *startup* surface. Replacing the handler is tracked separately (see S-4's "Out of scope" note in the issue).

## Adding a new probe

1. Write a `probe_<thing>(cfg: Config) -> None` function in `preflight.py` following the existing pattern: do the bounded check, raise `PreflightError("<thing>", detail)` on failure with `from exc`. **Catch only the driver/SDK exception base** for the subsystem (see the exception-narrowing contract above) — let `TypeError`/`AttributeError`/`ImportError` propagate so programmer errors don't get re-labelled as subsystem failures. If the subsystem's driver is an optional dependency, do the `import` in its own `try`/`except ImportError` block *before* the connectivity-check `try` block, so a missing-driver case surfaces with an actionable "install hint" message rather than as a generic propagated `ImportError`.
2. Add the new subsystem name to the `Subsystem` `Literal`.
3. Append the probe to the `_PROBES` tuple in the order it should run (cheapest / most-likely-to-fail first).
4. Add a `--check-<thing>` flag on `validate` in [cli.py](../../../src/sqllens/cli.py).
5. Cover the success path, the failure path, and the chained-exception path in [tests/unit/test_preflight.py](../../../tests/unit/test_preflight.py), and the CLI integration in [tests/unit/test_cli.py](../../../tests/unit/test_cli.py).
