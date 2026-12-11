# Transport layer (stdio + Streamable HTTP)

<!-- verified-against: 64ad0cd 2026-10-30 (section "Keeping the event loop free during agent runs") -->
<!-- verified-against: a5a001b 2026-12-10 (sections "Readiness probe: `GET /readyz`" and "Eager agent warmup (`on_startup` hook, issue #116)") -->

How requests reach `build_server` from the outside world, and the two footguns the HTTP transport defends against. Source-of-truth reference for [src/sqllens/server.py](../../../src/sqllens/server.py) and [src/sqllens/transport/http.py](../../../src/sqllens/transport/http.py).

## Dispatch

`run` in [src/sqllens/server.py](../../../src/sqllens/server.py) picks the transport based on `cfg.server.transport`:

```python
def run(cfg: Config) -> None:
    if cfg.server.transport == "stdio":
        mcp = build_server(cfg)
        mcp.run()
    elif cfg.server.transport == "http":
        # Imported lazily so stdio mode doesn't pay for uvicorn at startup.
        from sqllens.transport.http import run as run_http
        run_http(cfg)
    else:
        raise ValueError(f"unknown transport: {cfg.server.transport}")
```

The lazy import matters: stdio is the common case for IDE installations (Claude Desktop, Cursor) and adding uvicorn + starlette to its import cost is wasteful.

## stdio mode

The MCP SDK's `MCPServer` (mcp 2.x, `mcp.server.mcpserver`) handles everything — framing, request/response cycle, lifecycle. Auth is not applicable (the parent process owns the pipe), so `_AuthMiddleware` is not in the picture. If you set `auth.mode = "bearer"` and `transport = "stdio"`, the auth config is silently unused.

### stdout is the JSON-RPC channel — operator messages go to stderr

Under stdio transport, MCPServer reads/writes JSON-RPC frames on the same stdout the CLI inherits from its parent. Anything else written to stdout — a Rich-rendered `Config error: …` line, a Python traceback, a stray `print` — is interleaved into the protocol stream and surfaces on the client side as a parse error.

The CLI defends against this by routing every operator-facing error through a dedicated `err_console = Console(stderr=True)` defined at module scope in [src/sqllens/cli.py](../../../src/sqllens/cli.py). All error paths that fire *before* `run(cfg)` — i.e. before MCPServer has taken over stdout — use `err_console`:

- `sqllens init` "already exists" failure.
- `sqllens serve` `Config.load` exception and the `cfg.llm.api_key is None` precondition failure (both labelled `Config error:`), the non-loopback/insecure refusal (labelled `Refusing to start:`), the `SQLLENS_AUTH__INSECURE=1` and `--no-preflight` warnings, and the `Preflight failed:` error.
- `sqllens validate` `Config.load` exception and the non-loopback/insecure refusal (both labelled `Invalid:`), plus any `Preflight failed:` from a `--check-*` probe.
- `sqllens claude-desktop install` `InstallError` (labelled `Error:`) and the unexpected-exception framing (labelled `Unexpected error:` with a "file an issue" line).

Success/data output stays on stdout — `sqllens version`, `Wrote <path>` from `init`, `Config OK` + the validate summary, and the installer's `format_install_result` table. None of those belong to `serve`: the commands that write them (`init`, `validate`, `version`, `claude-desktop install`) never start MCPServer, so their stdout writes can't collide with the JSON-RPC frame stream. `serve` itself emits *no* success output to stdout — every operator message before `run(cfg)` goes to `err_console`, and once `run(cfg)` is reached MCPServer owns stdout.

Tests pin the contract from both sides: the expected error substring lands on stderr **and** stdout is asserted to be empty for the same invocation (`tests/unit/test_cli.py::test_config_load_failure_goes_to_stderr`, `test_init_already_exists_error_goes_to_stderr`; matching stderr-side assertions in `tests/unit/test_cli_claude_desktop.py` and `tests/unit/test_config_smoke.py`). When adding a new operator-error site in `cli.py`, use `err_console.print(...)` rather than `console.print(...)`.

## HTTP mode — the middleware stack

`build_asgi_app(cfg)` in [src/sqllens/transport/http.py](../../../src/sqllens/transport/http.py) builds the full stack around MCPServer's Streamable HTTP app and returns the **mount-ready** ASGI app:

```
ASGI host (uvicorn, FastAPI mount, Starlette, …)
  ↓
_SessionManagerLifespan   — starts/stops MCPServer's session manager via ASGI
                             lifespan; also runs the best-effort eager-agent
                             warmup hook (readiness latches after the attempt)
  ↓
TrustedHostMiddleware      — rejects a disallowed Host with 400 (DNS-rebinding
                             defense); allowlist derived from server.host.
                             Fronts everything below, including the /healthz
                             and /readyz short-circuits (issue #186 S-13).
  ↓
_InsecureAuthMarker        — optional, for the explicit unauthenticated
                             non-loopback override; see "HTTP construction
                             policy and posture" below
  ↓
_PathNormalizer            — fixes "/" and "/mcp/" path mismatches; serves
                             /healthz and /readyz (post-host-check, pre-auth)
  ↓
_AuthMiddleware            — runs the configured Authenticator
  ↓
mcp.streamable_http_app()  — MCPServer's Streamable HTTP handler
```

`run(cfg)` is a thin uvicorn launcher that delegates to `build_asgi_app(cfg)` — there is no longer a duplicated middleware-stack assembly in `run`.

`build_asgi_app` also calls `_warn_if_plaintext_credentials(cfg)` at build time — see "Plain-HTTP credential warning" below.

### `build_asgi_app` vs `_build_asgi_app_bare`

- `build_asgi_app(cfg) -> ASGIApp` is the **only** supported public entry point. The returned app includes the lifespan adapter, so callers mounting it under FastAPI/Starlette/uvicorn get a working session manager without having to wire lifespan themselves. It also wires the best-effort eager-agent warmup hook into the adapter (see *Eager agent warmup* below), so the agent cold-start is paid at server boot for any host that drives lifespan.
- `_build_asgi_app_bare(cfg, readiness) -> tuple[ASGIApp, MCPServer]` is a private helper that returns the path-normalized + host-validated + authenticated app **without** the lifespan adapter, plus the underlying `MCPServer` instance. It takes the shared `_Readiness` holder so `_PathNormalizer` can answer `/readyz`. It exists for two reasons: (1) so `build_asgi_app` itself can wrap the bare app with the lifespan adapter at a single, guarded SDK-access site, and (2) so the unit suite can assert the inner stack composition without bringing up a session manager. Out-of-tree code should not depend on it.

The integration test fixture (`tests/integration/conftest.py`) calls `build_asgi_app(cfg)` directly and hands the result to a real `uvicorn.Server` with `lifespan="on"` — there is no longer a hand-rolled `_AuthMiddleware` + `_PathNormalizer` + `_SessionManagerLifespan` stack in the fixture.

## Footgun 1: trailing slash

MCPServer registers its endpoint at the **bare** path `/mcp`. Every MCP client we care about (Cursor, Claude Desktop, MCP Inspector) configures URLs ending in `/mcp/` (with trailing slash). Without intervention, `POST /mcp/` would 404.

`_PathNormalizer` (in [src/sqllens/transport/http.py](../../../src/sqllens/transport/http.py)) bridges the gap:

| Incoming path | Action |
|---|---|
| `/` | 307 redirect to `/mcp/` — browser-friendly so opening the URL in a tab doesn't 404. |
| `/mcp/` | **Rewrite** `scope["path"]` to `/mcp` and pass through. No redirect, because POST clients that don't follow 307 redirects would lose their request body otherwise. |
| `/mcp` | Pass through unchanged. |
| `/healthz` | **Short-circuit**: emit a 200 liveness JSON and return, *before* `_AuthMiddleware` (no `Authorization` required) but *after* `TrustedHostMiddleware` (a disallowed `Host` is rejected upstream — issue #186 S-13). See "Liveness probe" below. |
| `/readyz` | **Short-circuit**: emit a 200/503 readiness JSON and return, with the same pre-auth / post-host-check ordering as `/healthz`. See "Readiness probe" below. |
| Anything else | Pass through to `_AuthMiddleware`; MCPServer will 404 if the path is unrecognized. `TrustedHostMiddleware` has already validated `Host` upstream. |

See the `build_asgi_app` docstring in [src/sqllens/transport/http.py](../../../src/sqllens/transport/http.py) for why this uses middleware instead of a Starlette `Mount`.

## Liveness probe: `GET /healthz`

`HEALTHZ_PATH = "/healthz"` (module constant in [src/sqllens/transport/http.py](../../../src/sqllens/transport/http.py)) is an **unauthenticated** liveness endpoint. `_PathNormalizer.__call__` checks `path == HEALTHZ_PATH` before any other branch and calls `_send_health(send)`, which writes HTTP 200 with the body **exactly** `{"status":"ok"}` (15 bytes — `json.dumps(..., separators=(",", ":"))`, no spaces) and `content-type: application/json`.

Two properties are deliberate and pinned by tests:

- **Post-host-check, pre-auth (issue #186 S-13).** The short-circuit lives in `_PathNormalizer`, which sits **behind** `TrustedHostMiddleware` and **ahead** of `_AuthMiddleware`. A probe to `/healthz` therefore needs no `Authorization` header even when `auth.mode = "bearer"`, but a request whose `Host` is not on the allowlist is rejected with HTTP 400 before reaching the short-circuit — denying drive-by fingerprinting from a DNS-rebound page in a victim browser. Loopback and the configured `server.host` are in the default allowlist (so an orchestrator probing the bind address needs no extra config), and a wildcard bind (`0.0.0.0` / `::`) opts out by design (`_allowed_hosts` returns `["*"]`). Covered by `tests/integration/test_http_transport.py::TestHealthz::test_healthz_no_auth` and `::test_healthz_bypasses_bearer_auth`.
- **Liveness only, not readiness.** It asserts solely that the ASGI process is up and the event loop is serving requests. It does **not** check database, ChromaDB, or LLM reachability, and is **never gated on agent-warmup readiness** — a server that answers `/healthz` 200 may still be warming up the agent or fail a `query_database` call. Use `GET /readyz` (below) for warmup-aware gating.

`_send_health` shares the response writer with `_send_401` via the `_send_json(send, status, body, *, extra_headers=())` helper; only `_send_401` passes the `WWW-Authenticate` header through `extra_headers`.

### Keeping the event loop free during agent runs (issue #299)

`run(cfg)` starts one uvicorn process with one event loop, and `/healthz`, `/readyz`, every MCP session and every tool call share it. `/healthz` does no work of its own, so a slow or failing `/healthz` means something is holding that loop. Code on the `query_database` request path must therefore never make a blocking call directly inside a coroutine:

- **Model calls.** `AnthropicLlmService` ([src/sqllens/agent/integrations/anthropic/llm.py](../../../src/sqllens/agent/integrations/anthropic/llm.py)) builds `anthropic.AsyncAnthropic` and awaits `messages.create` and the streamed `messages.stream` response. It previously used the synchronous `anthropic.Anthropic` client inside its `async` methods, so each model call, which can stream for several seconds, stalled every other request; health checks and `list_data_sources` calls from other clients timed out whenever an agent run was in flight.
- **SQL execution.** The MySQL runner's `run_sql` coroutine hands its synchronous driver work (`connect`, the row-level-security relation check that `require_base_tables` asks for, `execute`, `fetchmany`, `close`) to `run_blocking_sql` ([src/sqllens/agent/integrations/sql_threads.py](../../../src/sqllens/agent/integrations/sql_threads.py)). It runs them on a standard `concurrent.futures.ThreadPoolExecutor` of `SQL_WORKER_THREADS` (8) threads named `sqllens-sql_*`, shared by every runner in the process and kept apart from the loop's default executor. An `asyncio.Semaphore` of the same size, one per event loop, admits at most eight calls at once. A slot is released when the driver call returns, not when the caller stops waiting, so a query whose caller was cancelled still counts against the limit. A call that finds every slot taken logs a `WARNING`, at most once every `SATURATION_WARNING_INTERVAL_S` (60) seconds, so queued queries can be told apart from a slow database, and waits. If no slot frees within `WORKER_WAIT_TIMEOUT_S` (60 s), it fails with `SqlWorkersBusyError` ("All database workers are busy; try again shortly.") and never runs; `RunSqlTool` returns that as a query error. Each such rejection logs its own `WARNING`, which the 60-second interval does not limit, and the record carries no SQL, arguments or exception message. The limit covers only the wait for a slot, not the query's own run time. The slot limit, the wait limit and the saturation warning assume every SQL call runs on one event loop at a time, as the server does. Calls from a second loop running at the same time get their own slots, so together the loops can admit more calls than the executor has threads; the extra calls wait in the shared executor's queue, where neither the wait limit nor the warning applies. Context variables are copied to the worker, so a profile's narrower row cap still applies.
  - **Cancellation limit.** Cancelling the caller drops a call that is still waiting for a slot, but not one that has started: its thread and connection stay busy until the driver returns. `database.statement_timeout_ms` ends a started query early only where the runner applies it, and `0` disables it. MySQL's `MAX_EXECUTION_TIME` covers only `SELECT`, so a write with `read_only = false` is not bounded. When a started query finishes after its caller was cancelled, a log line records it: `INFO` if it succeeded, since a write may have been committed, or `WARNING` with the exception type if it failed. Neither line carries the SQL, the data or the exception message.
  - **Process exit.** The executor's threads are not daemon threads, and Python joins them at interpreter exit. A query still running at shutdown therefore delays process exit until it returns or its statement timeout fires, or until a container's stop grace period ends and the process is killed. This is accepted in exchange for using the standard executor rather than a custom pool.
- **Vector memory.** `ChromaAgentMemory` already runs its ChromaDB calls on its own two-thread executor (see [agent/memory.md](../agent/memory.md)).
- **Memory store calls (issue #303).** The tools registered by `memory.allow_admin_tools` and `memory.allow_import` reach the store through synchronous `MemoryStore` reads, deletes and group updates. They await those calls through `run_memory_call` ([src/sqllens/memory/store.py](../../../src/sqllens/memory/store.py)), which runs them on a process-wide `ThreadPoolExecutor` with **one** thread named `sqllens-memory_*`. The seven tools other than `add_memories` and `import_memory` pass their whole synchronous `memory.admin` function, so every page fetch of a listing and the `last_skipped_rows` read after an export's `iter_all` happen in one call. `import_bundle` (used by `add_memories`, `import_memory` and the CLI `import-memory`) passes its optional clear plus the de-duplication read as one call, the duplicate planning (`_plan`, which parses SQL with sqlglot) as a second and, when stored records' groups change, `add_groups` as a third; its per-entry writes stay on `ChromaAgentMemory`'s executor. The handlers' own input checks (MCPServer's argument validation, the memory-type and export-format checks, `add_memories`' per-item validation and unknown-group check), bundle parsing and the final `json.dumps` stay on the loop. Checks inside a `memory.admin` function move with it: `list_memories`' own `limit` range check runs on the worker thread. One thread, rather than `asyncio.to_thread` or `ChromaAgentMemory`'s two-thread executor, keeps these calls from running at the same time as each other, as running them all on the loop did: each `MemoryStore` instance's `last_skipped_rows` is shared by every caller of that instance.
  - **Cancellation.** A call cancelled while it waits in the queue usually never runs. asyncio cancels the executor future one loop tick after the caller is cancelled, so if the worker picks the call up within that tick, it still runs, and is handled like a started call. A call that has started runs to completion, and calls submitted after it wait behind it, even though the `asyncio.Lock`s the handlers hold (`admin_write_lock`, `import_lock`) are released as soon as the cancelled task unwinds. Because the handler has already unwound, its own error logging does not see the outcome; `run_memory_call` logs it instead, at `INFO` naming the store function if the call succeeded, since a delete or clear may have taken effect, or at `WARNING` with the exception and its traceback if it failed.
  - **Trade-offs.** A store call that hangs now stalls later memory tool calls instead of the whole server. Because the loop keeps running during a listing, writes submitted meanwhile can start mid-listing, so `list_memories` fails with its retryable "changed during listing" error more often under concurrent imports; it still never returns a partial result. The thread is not a daemon thread, so a store call still running at shutdown, including a CLI `import-memory` interrupted during its baseline read or `--clear`, delays process exit until it returns.

Regression coverage: `tests/integration/test_slow_agent_run_responsiveness.py` runs once with one and once with two `query_database` model calls, each from its own conversation, held open against a local stand-in for the Messages API and requires `/healthz` and `list_data_sources` on another session to answer within 2 s while they are held, and both runs to return a non-error result once released; `tests/unit/test_sql_runner_event_loop.py` checks that a slow driver call in each runner leaves the loop free, and that the SQL pool runs at most `SQL_WORKER_THREADS` calls at once, warns (rate-limited) when every slot is taken, fails a call that waits too long for a slot without running it and logs one warning per such rejection, keeps a slot taken until an abandoned call returns, never runs a call cancelled while waiting (including one cancelled in the tick its slot is granted), logs how an abandoned call ended, stays silent when a slot's release fails because its loop is closed and logs an `ERROR` when the release fails on an open loop, and returns the slot when submitting to the executor fails; `tests/unit/test_mysql_runner.py` checks that `MySQLRunner` applies a profile's row cap and the `require_base_tables` relation check on a `sqllens-sql` thread. For the memory tools, `tests/integration/test_memory_tool_responsiveness.py` holds `import_memory`'s de-duplication read open and requires `/healthz` to answer within 2 s; `tests/unit/test_memory_event_loop.py` checks that each of the eight memory tools makes its synchronous store calls off the loop thread while a heartbeat keeps ticking, that the store calls of three concurrent read-only tool calls (`export_memories`, `list_memories`, `get_memory_stats`) never overlap, that a listing started after a cancelled delete reads only once the delete's store call returns, and that validation, bundle parsing, the per-item de-duplication check and the final `json.dumps` run on the loop thread, and that a started store call whose caller was cancelled logs its outcome.

## Readiness probe: `GET /readyz`

`READYZ_PATH = "/readyz"` (module constant in [src/sqllens/transport/http.py](../../../src/sqllens/transport/http.py)) is an **unauthenticated** readiness endpoint, added in issue #107 (O-5) and refined by issue #116. Where `/healthz` answers "is the process up", `/readyz` answers "has the startup sequence — session manager up plus the best-effort eager-warmup *attempt* — finished, so the server can serve". A ready answer does not mean the memory store opened, and it does not mean the embedding model is on disk (see *Eager agent warmup* below). `_PathNormalizer.__call__` checks `path == READYZ_PATH` (immediately after the `/healthz` branch) and calls `_send_readiness(send, self._readiness.ready)`:

- **Not ready** → HTTP `503` with body exactly `{"status":"not ready"}` (compact `json.dumps(..., separators=(",", ":"))`, no spaces). Under `sqllens serve` a client never sees this during startup: uvicorn awaits lifespan startup (and so the warmup) before it binds the listening socket, so a probe sent then fails to connect.
- **Ready** → HTTP `200` with body exactly `{"status":"ready"}`.

The flag flips exactly once. A shared `_Readiness` holder object (a `__slots__` class wrapping a single `ready: bool`, **not** a bare bool — so writer and reader share it by reference) is created in `build_asgi_app`, threaded through `_build_asgi_app_bare` into `_PathNormalizer`, and also handed to `_SessionManagerLifespan`. At lifespan startup, after the MCPServer session-manager CM is entered **and** the best-effort eager-warmup hook has been attempted (whether it succeeded or failed — see "Eager agent warmup (`on_startup` hook, issue #116)" below), `_SessionManagerLifespan` calls `readiness.mark_ready()` (the write-once latch; `ready` is a read-only property) and then sends `lifespan.startup.complete`. This is single-threaded (one startup, pre-request) so no lock is used. A failed warmup does **not** keep `/readyz` at 503: the server can still serve (the request path retries on the first query), so readiness reflects "startup finished", not "warmup succeeded".

Deliberate, test-pinned properties:

- **Post-host-check, pre-auth (issue #186 S-13).** Same `_PathNormalizer` short-circuit as `/healthz` — no `Authorization` header required even under `auth.mode = "bearer"`, but `TrustedHostMiddleware` first rejects a disallowed `Host` with HTTP 400 (loopback and the configured `server.host` are in the default allowlist; wildcard binds opt out via `["*"]`).
- **Warmup is best-effort and runs *after* the startup `try`.** The eager warmup is the `on_startup` hook, awaited after `__aenter__` succeeds (`_started` is `True`). A warmup `Exception` is logged and startup still acks `lifespan.startup.complete`; readiness still latches. Only a *session-manager* `__aenter__` failure surfaces `lifespan.startup.failed` and keeps readiness at 503. See "Eager agent warmup (`on_startup` hook, issue #116)" below.
- **The first query reuses the warmed agent (issue #116).** The warmup primes the *same* request-path `_AGENT_STATE` singleton via `prime_agent` (not a throwaway agent), so a successful warmup means the first real `query_database` call reuses the already-built agent and its already-open memory store. It does not remove the embedding-model download: the first query that searches memory still pays it when the model is not cached (the singleton lives in [`tools/_agent.py`](../../../src/sqllens/tools/_agent.py); see [mcp-server/tools.md](./tools.md#shared-agent-singleton-tools_agentpy)).

Regression coverage: `tests/integration/test_http_transport.py` exercises the live `/readyz` path; `tests/unit/test_transport_http.py` covers `_send_readiness` and the readiness wiring.

### Docker `HEALTHCHECK` consumes it

[docker/Dockerfile](../../../docker/Dockerfile)'s `HEALTHCHECK` probes `GET http://127.0.0.1:8765/healthz` (previously it `urlopen`'d the POST-only `/mcp/` endpoint). The old command swallowed all failures with a trailing `2>/dev/null || exit 0`, so a dead or broken container always reported *healthy*; that escape hatch was removed. The probe now exits non-zero — and the container reports **unhealthy** to the orchestrator — whenever the server is not serving. The body bytes are not asserted by the Dockerfile (it only checks `urllib.request.urlopen` does not raise), but the integration test pins the literal `{"status":"ok"}` so external probes can byte-match if they choose.

## Host-header validation: `TrustedHostMiddleware` (S-8)

SQL Lens wraps the auth/MCP stack in Starlette's `TrustedHostMiddleware` (added in issue #107, S-8) as a DNS-rebinding defense. A request whose `Host` is not on the allowlist is rejected with **HTTP 400** before it can reach `_PathNormalizer`, `_AuthMiddleware`, or the MCP handler. **Issue #186 S-13** repositioned `TrustedHostMiddleware` to front `_PathNormalizer` so the `/healthz` and `/readyz` short-circuits also inherit the host allowlist — a DNS-rebound page in a victim browser can no longer fingerprint a SQL Lens server's liveness or readiness state. Loopback and the configured `server.host` are in the default allowlist so orchestrator probes that target the bind address need no extra configuration; wildcard binds (`0.0.0.0` / `::`) opt out by design (see the table below).

The allowlist comes from `_allowed_hosts(cfg)`:

| `cfg.server.host` | `allowed_hosts` |
|---|---|
| Bind-all wildcard (`0.0.0.0` or `::`) | `["*"]` — binding every interface is an explicit operator choice to accept any `Host`. |
| Any concrete host (e.g. `127.0.0.1`, `example.com`) | The configured host plus the loopback names `127.0.0.1`, `localhost`, `::1`, order-preserving deduped (a host already equal to `127.0.0.1` is not listed twice). |

`_allowed_hosts` assumes `cfg.server.host` is a bare host with **no embedded port**: `TrustedHostMiddleware` strips the port from the inbound `Host` header before matching but **not** from the allowlist entries, so an entry like `example.com:8443` would never match a port-stripped header.

### MCPServer's own Host-header check (footgun)

Separately, the SDK rejects non-loopback `Host` headers with HTTP 421 ("Misdirected Request") — its own DNS-rebinding defense, which bites when running SQL Lens in a container and connecting from a host process. `_build_asgi_app_bare` calls `MCPServer.streamable_http_app()` with no `host=` or `transport_security=` argument, so the SDK keeps its `host="127.0.0.1"` default and, with `transport_security` left `None`, turns on DNS-rebinding protection for that loopback host. AGENTS.md "Gotchas" covers the specifics — short version: connect from the same network namespace so `127.0.0.1` resolves locally, or configure the SDK's transport security explicitly when exposing remotely. SQL Lens does not currently expose a knob for relaxing this; it inherits the SDK default. Note this is a *distinct* layer from our `TrustedHostMiddleware`: a disallowed host hits our 400 first; an allowed-but-non-loopback host (for example any host on a `0.0.0.0` bind, where our allowlist is `*`) passes our allowlist and auth and then gets the SDK's 421. `tests/integration/test_http_transport.py::TestTrustedHost::test_wildcard_bind_non_loopback_host_gets_sdk_421` pins this.

### Large widget reads from a Python 2.x client

The mcp 2.x Python client's `streamable_http_client` refuses a single SSE event over `max_sse_event_size` (1 MiB by default). The query-results and memory-admin widgets inline their JavaScript and are each larger than that, so a Python 2.x client reading them over Streamable HTTP must pass a larger `max_sse_event_size`, as `tests/integration/test_http_transport.py::TestNoAuth::test_widget_resource_read_through_auth` does. The server's response is unchanged; this is a client-side limit.

## HTTP construction policy and posture

The CLI and transport share the loopback predicate in `auth.policy`. For the explicit unauthenticated non-loopback override, `_InsecureAuthMarker` sits inside the host guard and stamps HTTP responses to Host-accepted requests with `X-SQLLens-Auth: insecure-loopback-override`. It logs on the first Host-accepted HTTP request and at most once per 60 seconds thereafter; non-HTTP scopes pass through. The shared JSON response writer adds `X-Content-Type-Options: nosniff` to status and authentication error responses. Wildcard probe Host acceptance remains as documented above.

## Plain-HTTP credential warning (S-9)

At build time, `build_asgi_app` calls `_warn_if_plaintext_credentials(cfg)`. When `auth.mode` is `bearer` or `jwt` **and** `cfg.server.host` is non-loopback (per the shared `auth.policy.is_loopback_host`: full `127.0.0.0/8`, `::1`, IPv4-mapped IPv6 loopback, and the literal `localhost`, no DNS), it emits a single `logger.warning` advising that SQL Lens delegates TLS to a fronting proxy, so bearer/JWT credentials would cross this hop in cleartext. The credential warning is advisory. A separate guard in `_build_asgi_app_bare` rejects unauthenticated non-loopback binds unless `auth.insecure` is true, including calls through `build_asgi_app` and HTTP `run` when the configuration still selects stdio. No warning fires for `auth.mode = "none"` or a loopback host. `jwt` is included for forward-compat with the Phase-4 scaffold, but a validated `Config` cannot carry `mode == "jwt"` today, so in practice this fires only for `bearer`.

## Footgun 3 (Docker Desktop / WSL2): `--network=host`

AGENTS.md "Gotchas" again: `--network=host` on Docker Desktop puts the container in Docker Desktop's internal WSL distro — a different network namespace than the user's WSL. Native processes in user-WSL (curl, MCP Inspector, IDEs) can't reach `127.0.0.1:<port>` on the container. **Always use port mapping** (`-p HOST:CONTAINER`) for local dev unless you specifically need host-shared networking. This isn't a transport-layer bug — it's an environment quirk — but the transport layer is where you'll first notice it as "the port doesn't answer."

## `_AuthMiddleware` — auth runs per-request

Even though MCPServer multiplexes sessions, the auth check runs per HTTP request, not per MCP session. The `Authenticator` is built once in `build_asgi_app` in [transport/http.py](../../../src/sqllens/transport/http.py); each request's headers are passed to `authenticator.authenticate(headers)`.

On success, the resulting `AuthContext` is stashed on `scope["state"]["auth"]` so downstream handlers can read it. Today nothing reads it — the tools are single-user closures over `cfg` — but the seam exists for future per-principal logic.

On failure, `AuthError` becomes HTTP 401 with a JSON body `{"error": "unauthorized", "reason": <short>}` and a `WWW-Authenticate: Bearer realm="sqllens"` header. The reason is `e.reason` from the `AuthError`; the underlying credential is never echoed back. See [authentication/overview.md](../authentication/overview.md).

Lifespan and websocket scopes bypass both `_AuthMiddleware` and `_PathNormalizer` — they only act on `scope["type"] == "http"`. `GET /healthz` and `GET /readyz` are also never seen by `_AuthMiddleware`: `_PathNormalizer` short-circuits them one layer earlier (see "Liveness probe" / "Readiness probe" above), so the auth check never runs for those paths. Probes still pass through `TrustedHostMiddleware` upstream, so a disallowed `Host` is rejected with HTTP 400 before the short-circuit fires (issue #186 S-13).

### Header decoding: UTF-8 first, latin-1 fallback (C-6)

`_decode_headers` runs every raw header byte pair through `_try_decode`, which decodes **UTF-8 first and falls back to latin-1** only on `UnicodeDecodeError` (issue #107, C-6). The ASGI spec under-specifies header byte encoding and HTTP/2 HPACK can carry arbitrary octets, so a bearer token whose non-ASCII bytes are valid UTF-8 now round-trips instead of being mojibake'd by the prior hard latin-1 decode. ASCII is a subset of both encodings, so existing ASCII/latin-1 tokens are unaffected; latin-1 maps all 256 byte values, so the fallback never raises.

## `_SessionManagerLifespan` — why this exists

MCPServer exposes a session manager that must be active while requests are served — it owns per-session state. The ASGI host (uvicorn, FastAPI mount, custom Starlette app) drives lifespan startup/shutdown events; `_SessionManagerLifespan` intercepts them to call `session_manager.run().__aenter__()` on startup and `__aexit__` on shutdown.

### Eager agent warmup at startup (O-5, superseded by issue #116)

The original O-5 design called `build_agent(self._cfg)` inline inside the startup `try`, making a warmup failure fatal (`lifespan.startup.failed`) and building a *throwaway* agent that did not seed the request-path cache. Issue #116 replaced this: the warmup now runs through the best-effort `on_startup` hook (next section), priming the *same* `get_agent` singleton the request path serves (now defined in [`tools/_agent.py`](../../../src/sqllens/tools/_agent.py) and used by `query_database`), and a warmup failure no longer blocks boot. Readiness still latches once per startup — now after the warmup *attempt*, success or failure — and is what `GET /readyz` reports (see "Readiness probe" above). The O-5 issue number is retained for the readiness endpoint itself; the warmup mechanism is documented in the next section.

If the lifespan adapter is missing, requests reach the routing layer but then fail inside MCPServer with an opaque SDK assertion (`"Task group is not initialized. Make sure to use run()."`) on the first call. Issue #39 was exactly this: `build_asgi_app` used to return a bare app without the lifespan wrapper, so any external mount silently skipped session-manager startup. The fix in PR #43 moved the wrapper inside `build_asgi_app`, and `tests/unit/test_transport_http.py::test_build_asgi_app_returns_lifespan_wrapped` pins the contract at construction time.

### Single-shot instance semantics (issue #60)

`_SessionManagerLifespan` is a **single-shot adapter**: one instance handles exactly one lifecycle. The instance finalizes — refuses any further `lifespan.startup` — once any of:

- `lifespan.shutdown` completed (the CM exited via `__aexit__`), or
- `lifespan.shutdown` raised in `__aexit__` (the CM raised on exit; reusing it is unsafe). This covers **both** the `except Exception` arm — reported to the host as `lifespan.shutdown.failed` — **and** the `except BaseException` arm: an `asyncio.CancelledError` (task cancellation interrupting the close), `KeyboardInterrupt`, or `SystemExit` finalizes the instance and is **re-raised with no protocol message sent**, so cancellation propagates cooperatively instead of being acked `shutdown.complete`. Both arms set `_shutdown_done`, or
- `lifespan.startup` raised in `__aenter__` (the partially-acquired CM reference is dropped *without* calling `__aexit__` — PEP 343 makes `__aexit__` on a never-entered CM undefined). An `Exception` is reported to the host as `lifespan.startup.failed`; a `BaseException` (most relevantly `asyncio.CancelledError`, plus `KeyboardInterrupt` / `SystemExit` / `GeneratorExit`) interrupting startup finalizes the instance with **no** protocol message sent and is re-raised, so cancellation propagates cooperatively instead of being acked complete, or
- `lifespan.shutdown` arrived with **no prior `lifespan.startup`** — a misbehaving host. The instance is finalized and that shutdown is answered `shutdown.failed`, not `shutdown.complete` (see *Lifespan failure-path contract* below).

After finalization the CM reference is gone (`self._cm = None`) and the `self._shutdown_done` flag is set. A subsequent `lifespan.shutdown` is acknowledged with `shutdown.complete` **without** re-entering `__aexit__` (except the shutdown-without-startup path above, whose *own* shutdown is answered `shutdown.failed`), so the exactly-once enter/exit pair that MCPServer's session manager expects is preserved. A subsequent `lifespan.startup` on a new scope is rejected with `lifespan.startup.failed` and the message `"single-shot instance already shut down"` — distinct from the `"duplicate lifespan.startup"` rejection raised when two startups arrive within the same not-yet-shut-down instance. Hosts that drive more than one lifespan scope against the same app (uncommon outside test harnesses) should mount a fresh adapter via `build_asgi_app` per scope.

Implementation notes: the shutdown path captures `cm = self._cm` and clears `self._cm = None` **before** awaiting `__aexit__`, so even a refactor that inserted another `__aexit__` site before the `_shutdown_done` assignment could not double-exit the same CM. The startup-failure branch also clears `self._cm` and sets `self._shutdown_done = True`, so a partially-acquired CM is never reachable from any later message. There are two startup-failure arms: an `except Exception` arm (logs, drops `_cm`, sends `lifespan.startup.failed`, returns) and an `except BaseException` arm (logs via `logger.exception(...)`, drops `_cm`, sets `_shutdown_done = True`, sends **no** protocol message, and re-raises with a bare `raise` so the *same* exception instance — not a wrapped/chained substitute — propagates). Both apply identical state finalization; only the host-facing signalling differs. Both failure messages on the `Exception` arm are formatted as `f"{type(exc).__name__}: {exc}"` (e.g. `"RuntimeError: boom"`) so hosts logging the wire message can distinguish exception types, not just values.

Regression coverage in `tests/unit/test_transport_http.py`:

- `test_lifespan_duplicate_startup_is_rejected` — two startups within one instance → second one fails with `"duplicate"` in the message.
- `test_lifespan_post_shutdown_startup_is_rejected` — startup after a clean shutdown → fails with `"shut down"` in the message; `run()` / `__aenter__` are not re-invoked on the session manager.
- `test_lifespan_post_shutdown_shutdown_is_idempotent` — a second `lifespan.shutdown` returns `shutdown.complete` without a second `__aexit__` call.
- `test_lifespan_shutdown_failure_still_finalizes_instance` — a shutdown that raised an `Exception` in `__aexit__` still finalizes; a subsequent startup gets single-shot rejection and a subsequent shutdown is idempotent.
- `test_lifespan_shutdown_base_exception_finalizes_and_propagates` — parametrized over `CancelledError` / `KeyboardInterrupt` / `SystemExit`: a `BaseException` interrupting `__aexit__` finalizes the instance, sends **neither** `shutdown.complete` **nor** `shutdown.failed`, and re-raises so cancellation propagates cooperatively; a follow-up startup gets single-shot rejection and a follow-up shutdown is idempotent (no second `__aexit__`).
- `test_lifespan_startup_failure_finalizes_instance` — a startup that raised in `__aenter__` finalizes the instance; a follow-up shutdown does **not** call `__aexit__` (no PEP-343 violation), and a follow-up startup gets single-shot rejection. Also pins the `RuntimeError: boom` message format on the failure path.
- `test_lifespan_startup_base_exception_finalizes_and_propagates` — parametrized over `asyncio.CancelledError`, `KeyboardInterrupt`, and `SystemExit`: a `BaseException` interrupting `__aenter__` re-raises the *same* instance with **no** protocol message sent, finalizes the instance (`_cm = None`, `_shutdown_done = True`, `_started` stays `False`, `__aexit__` never called), and leaves a follow-up shutdown an idempotent no-op and a follow-up startup a single-shot rejection. (`GeneratorExit` is in the contract but omitted from the parametrization — it cannot be driven through `asyncio.run`.)
- `test_lifespan_startup_named_baseexception_propagates_uncaught` — parametrized over `asyncio.CancelledError` and `SystemExit`: pins that the startup `except Exception` arm does **not** catch these named types — no ERROR log emitted, no protocol message fabricated, and `__aexit__` never called on the mid-entry CM. The injected sentinel propagates unconverted. Complements `test_lifespan_startup_base_exception_finalizes_and_propagates` by asserting the absence of `except Exception` side-effects.
- `test_lifespan_shutdown_named_baseexception_propagates_uncaught` — symmetric twin for shutdown: parametrized over `asyncio.CancelledError` and `SystemExit`, pins that the shutdown `except Exception` arm does **not** catch these named types — no ERROR log, no `lifespan.shutdown.failed` fabricated, sentinel propagates unconverted.
- `test_lifespan_startup_plain_exception_emits_error_log` — positive control for the two named-BaseException absence tests above: proves the caplog / `sqllens.transport.http` logger wiring is live by asserting that a plain `RuntimeError` **does** produce an ERROR record and a `lifespan.startup.failed` message. If log propagation is severed (e.g. a `NullHandler` + `propagate=False`), this test fails, flagging that the absence assertions in the named-type tests have gone vacuous.
- `test_lifespan_shutdown_without_startup_surfaces_failed` — a `lifespan.shutdown` with no prior `lifespan.startup` is answered `lifespan.shutdown.failed` (message contains `"without prior startup"`), `run()`/`__aenter__`/`__aexit__` are never invoked, and the instance is finalized so a follow-up startup gets single-shot rejection.

The `_FakeSessionManager` test fake counts `run_calls`, `aenter_calls`, and `aexit_calls` so these tests can pin **both** halves of the exactly-once contract (no double-exit AND no double-enter) rather than only the wire-message shape.

### Eager agent warmup (`on_startup` hook, issue #116)

`_SessionManagerLifespan.__init__(inner, session_manager, readiness, on_startup=None)` takes an optional fourth argument, `on_startup: Callable[[], Awaitable[None]] | None`, stored on `self.on_startup` (the third argument, `readiness`, is the shared `_Readiness` latch). When set, the adapter awaits it **once** during `lifespan.startup` — *after* `session_manager.run().__aenter__()` has succeeded (`self._started` is `True`) and *before* `readiness.mark_ready()` + `send({"type": "lifespan.startup.complete"})`. The agent is therefore primed before the host begins routing requests, and readiness latches whether or not the warmup succeeded.

`build_asgi_app(cfg)` wires this hook to a `_warmup` closure that calls `prime_agent(cfg)` (defined in [src/sqllens/tools/_agent.py](../../../src/sqllens/tools/_agent.py) and re-exported from [src/sqllens/tools/query_database.py](../../../src/sqllens/tools/query_database.py) so existing imports — including `transport/http.py`'s — still resolve; see [mcp-server/tools.md](./tools.md#eager-warmup-shares-the-request-path-singleton-issue-116)). `prime_agent` delegates to the same `get_agent` double-checked-lock singleton the request path serves, so the agent object graph is built **exactly once** and shared between boot and the first `query_database` call — *and then runs `_warm_memory` to open the otherwise-lazy memory store* (`build_agent` alone only wires objects; see [mcp-server/tools.md](./tools.md#eager-warmup-shares-the-request-path-singleton-issue-116)). The agent build and the ChromaDB open are therefore paid at server boot. The embedding-model download is not: it happens the first time the store embeds text, such as a query's memory search. The `_warmup` closure binds `cfg` into the zero-arg `on_startup` signature; the closed-over `cfg` is the same `Config` object identity `get_agent`'s mismatch warning expects, so warmup does not false-trigger that warning (pinned by `tests/unit/test_transport_http.py::test_build_asgi_app_warmup_primes_singleton_with_closed_over_cfg`).

The hook is **best-effort: a warmup failure never blocks boot** (a warmup that is slow or hangs does delay it, since startup awaits the hook):

- A failed warmup raising an `Exception` (an agent build error or a ChromaDB open error) is caught and logged in full via `logger.exception`, with the exception type and message on the summary line (`eager agent warmup failed (<Type>: <msg>); the server started degraded …`) so the degraded-boot signal is greppable without expanding the traceback — `/healthz` still returns 200, so this log is the only operator signal that the server booted degraded. Startup still acks `lifespan.startup.complete` — **not** `startup.failed`. The request path rebuilds (or re-attempts the lazy store open) on the first query. A build failure or a Chroma client-open failure that persists surfaces there as a clean MCP error; a collection open or read that fails after the client opened sets no `open_error`, so the memory search failure is logged and the turn answers without saved memory. No CM finalization runs in this arm: the session manager is already fully entered (`_started` is `True`), so there is no partially-acquired resource to drop — only the propagation outcome mirrors the session-manager startup path. Covered by `tests/unit/test_transport_http.py::test_lifespan_startup_hook_failure_does_not_block_boot`.
- A `BaseException` from the hook (`asyncio.CancelledError` on lifespan-task cancellation, `KeyboardInterrupt`, `SystemExit`) is deliberately **not** caught — the `except Exception` arm lets it propagate uncaught to unwind the host, never swallowed into a spurious `startup.complete`. Symmetric with the session-manager startup `Exception`/`BaseException` split. Covered by `tests/unit/test_transport_http.py::test_lifespan_startup_hook_baseexception_propagates_uncaught`.
- The hook is gated behind `self._started = True`: if `session_manager.run().__aenter__()` itself fails, the adapter acks `lifespan.startup.failed` and the warmup **never runs** against a half-initialized host. Covered by `tests/unit/test_transport_http.py::test_lifespan_startup_hook_not_run_when_session_manager_fails`.

`on_startup` defaults to `None`, so a `_SessionManagerLifespan` constructed directly (e.g. by older tests) is unchanged. `tests/unit/test_transport_http.py::test_build_asgi_app_wires_eager_warmup` pins that `build_asgi_app` always attaches a callable hook, and `::test_lifespan_startup_runs_on_startup_hook_then_acks_complete` pins the hook-then-ack ordering.

### Unknown lifespan messages

If `__call__` receives a `lifespan` message whose `type` is neither `lifespan.startup` nor `lifespan.shutdown`, the adapter logs a warning (`"unknown lifespan message type: %s"`) and continues the receive loop. The ASGI spec is open-ended about lifespan message types; logging-and-continuing is preferred over exiting the loop (which would leave any subsequent valid startup/shutdown unhandled) or raising (which would crash the host).

### SDK-attribute access — `mcp.session_manager`

`_SessionManagerLifespan` needs a handle to MCPServer's session manager. We read the documented public `session_manager` property on `MCPServer` (not the private `_session_manager` attribute) so that a future `mcp` SDK rename/removal is a build-time failure, not a request-time `AttributeError`. The access is guarded with `try/except AttributeError` inside `build_asgi_app`; on miss it raises `RuntimeError("MCPServer no longer exposes a session_manager attribute; the mcp SDK likely renamed or removed it. …")` naming this file as the place to update. The guard is exercised by `tests/unit/test_transport_http.py::test_build_asgi_app_raises_runtimeerror_when_session_manager_missing`.

### Lifespan failure-path contract

The adapter pins a symmetric contract for both lifespan failure paths — startup and shutdown — and the unit suite locks both ends in:

- **Startup failure (`Exception`)**: if `session_manager.run().__aenter__()` raises an `Exception`, the adapter logs the traceback via `logger.exception(...)`, drops its `_cm` reference to `None`, sends `{"type": "lifespan.startup.failed", "message": str(exc)}`, and returns. Pinning the `failed` message (not `complete`) is what stops a broken startup from being misreported as a healthy one. Covered by `tests/unit/test_transport_http.py::test_lifespan_startup_failure_sends_failed_not_complete`.
- **Startup interruption (`BaseException`)**: if `__aenter__` is interrupted by a `BaseException` that `except Exception` does not catch — most relevantly `asyncio.CancelledError` (task cancellation), plus `KeyboardInterrupt` / `SystemExit` / `GeneratorExit` — the adapter logs via `logger.exception(...)`, drops `_cm` to `None`, sets `_shutdown_done = True`, sends **no** ASGI protocol message at all, and re-raises with a bare `raise` so the same exception instance propagates cooperatively (never swallowed into a spurious `lifespan.startup.complete`). This is the symmetric twin of the startup `Exception` arm: identical state finalization, but the host driving a follow-up lifespan scope gets the single-shot rejection / idempotent ack rather than `run()` being re-driven against a session manager in an unknown state. Covered by `tests/unit/test_transport_http.py::test_lifespan_startup_base_exception_finalizes_and_propagates`.
- **Shutdown failure (`Exception`)**: if `__aexit__` raises an `Exception`, the adapter logs the traceback via `logger.exception(...)`, sends `{"type": "lifespan.shutdown.failed", "message": str(exc)}`, and returns — never `lifespan.shutdown.complete`. Covered by `tests/unit/test_transport_http.py::test_lifespan_shutdown_failure_sends_failed_not_complete`.
- **Shutdown interrupted (`BaseException`)**: a direct `BaseException` subclass that `except Exception` does not catch — most relevantly `asyncio.CancelledError` from task cancellation during the close, plus `KeyboardInterrupt` / `SystemExit` — finalizes the instance (`_shutdown_done = True`, symmetric with the `Exception` arm so a follow-up scope gets the single-shot rejection / idempotent ack rather than re-entering `__aexit__` on a half-closed CM), logs the interrupting exception **type** via `logger.exception(...)`, sends **no protocol message at all**, and **re-raises**. This is deliberate: a `CancelledError` must propagate cooperatively and must never be swallowed into a spurious `lifespan.shutdown.complete`. Covered by `tests/unit/test_transport_http.py::test_lifespan_shutdown_base_exception_finalizes_and_propagates` (parametrized over the three subtypes; `GeneratorExit` is omitted because it cannot be driven through `asyncio.run` in the harness). This closed the deferred review finding from issue #88 (carried from #75).
- **Shutdown without prior startup** (behaviour change, issue #75): if `lifespan.shutdown` arrives when startup was never attempted (`_cm is None and not _started`, and `_shutdown_done` is *not* already set so the failed-startup-then-shutdown idempotent branch did not fire), the adapter now logs a warning (`"lifespan.shutdown received without prior lifespan.startup"`) and replies `{"type": "lifespan.shutdown.failed", "message": "shutdown without prior startup"}`. Previously this silently emitted `lifespan.shutdown.complete`, masking a misbehaving ASGI host. The instance is finalized (`_shutdown_done = True`). Covered by `tests/unit/test_transport_http.py::test_lifespan_shutdown_without_startup_surfaces_failed`.

The startup `__aenter__` `except Exception` block is **deliberately scoped to `Exception`, never `BaseException` or a bare `except`**: `BaseException`-only subclasses — `asyncio.CancelledError`, `KeyboardInterrupt`, `SystemExit` — propagate so structured-concurrency cancellation and interpreter teardown unwind the host cleanly instead of being swallowed and misreported as a `startup.failed` ack (locked by `tests/unit/test_transport_http.py::test_lifespan_startup_baseexception_propagates_not_caught`). The shutdown `__aexit__` path differs by design (issue #88): its `except BaseException` arm finalizes the instance and **re-raises** without fabricating any ack — so cancellation still propagates cooperatively, but a follow-up scope sees a finalized single-shot instance rather than a half-closed CM. The shutdown-side propagation-without-ack contract is locked by `::test_lifespan_shutdown_baseexception_propagates_not_caught` and `::test_lifespan_shutdown_base_exception_finalizes_and_propagates`. The `_FakeSessionManager` test fake accepts `BaseException` for its `startup_exc`/`shutdown_exc` injection points so these signals can be exercised.

Three incidental defensive properties round out the contract:

- **Drop the CM on failed startup.** After a failed `__aenter__`, `_cm` is reset to `None`. A subsequent `lifespan.shutdown` therefore takes the no-op path (the `if self._cm is not None` guard short-circuits) and replies `lifespan.shutdown.complete` directly. Without this, a generator-based `@asynccontextmanager` would raise `RuntimeError("generator didn't yield")` from `__aexit__` and we would surface the original startup failure as a shutdown failure — hiding the real cause. Covered end-to-end by `tests/unit/test_transport_http.py::test_lifespan_shutdown_after_failed_startup_is_clean_noop`.
- **Unknown / missing message types are logged and skipped.** An unrecognized lifespan `type` is logged (`unknown lifespan message type: %s`) and the receive loop continues to wait for a recognized message rather than exiting (which would leave a subsequent valid startup/shutdown unhandled) or raising (which would crash the host) — see the *Unknown lifespan messages* section above. A malformed message with no `"type"` key falls through to the same branch instead of raising `KeyError`. Covered by `tests/unit/test_transport_http.py::test_lifespan_unknown_message_type_is_logged_and_loop_continues` and `::test_lifespan_missing_message_type_is_logged_and_loop_continues`.
- **Duplicate `lifespan.startup` is rejected.** If a host sends `lifespan.startup` twice, the adapter logs an error and replies `lifespan.startup.failed` with message `"duplicate lifespan.startup"` rather than leaking the original session-manager context by re-entering it. Covered by `tests/unit/test_transport_http.py::test_lifespan_duplicate_startup_is_rejected`.

## What does **not** sit on the HTTP transport

- **Logging middleware.** Logging is configured globally; the per-request log line comes from MCPServer, not our wrapper.
- **Rate limiting.** None. Add it externally if you need it (reverse proxy, cloud LB).
- **CORS.** None. The MCP protocol is request/response over POST and isn't browser-driven, so CORS isn't a concern for our use case.
- **TLS.** Run behind a reverse proxy. uvicorn could do it, but baking certs into the server is out of scope for v1.
