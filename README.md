# SQL Lens

Natural-language SQL analytics over [MCP](https://modelcontextprotocol.io/). Connect any MCP-aware AI assistant — Cursor, Claude Desktop, Windsurf, custom client — to a database and ask questions in plain English.

> **Status:** Pre-alpha. APIs and config will change before `0.1.0`.

## What it does

A standalone MCP server that wraps a natural-language SQL agent + a vector memory store. It exposes two tools (plus opt-in memory and profile admin tools, and a read-only access-rules admin tool, that an operator must enable):

| Tool | What it does |
|---|---|
| `query_database(question)` | Translates the question to SQL, runs it, returns a Markdown answer. On hosts that render app widgets, the answer also shows as an interactive table, or an Apache-ECharts chart when the result is chart-shaped. |
| `list_data_sources()` | Describes the configured database (name, dialect, read-only state). |

One database per running instance. Read-only by default — generated SQL is parsed with [sqlglot](https://github.com/tobymao/sqlglot) and rejected if it isn't a `SELECT`. ChromaDB stores per-question memory locally so the agent learns from corrections.

## Quick start (with the Chinook MySQL demo)

You need Python 3.11+, Docker with Compose (Docker Desktop on Windows and macOS) and an Anthropic API key. The first run takes a few minutes: Docker pulls the `mysql:8.0` image and loads the Chinook sample data before the database is ready.

```bash
git clone https://github.com/The01Geek/sqllens.git
cd sqllens
pip install -e ".[all]"
docker compose -f examples/mysql-demo/compose.yaml up -d --wait
export SQLLENS_LLM__API_KEY=sk-ant-...
sqllens serve -c examples/mysql-demo/sqllens.toml
```

The demo config connects read-only through `mysql+pymysql://chinook_reader:chinook_reader@127.0.0.1:3306/Chinook`. The server is now live on **stdio**. Point an MCP client at the process and ask: *"How many albums did AC/DC release?"* The answer is 2. More sample questions, and how to stop the container, change its port or reset a start that does not become healthy, are in [`examples/mysql-demo/README.md`](examples/mysql-demo/README.md).

To use your own database instead, point `database.url` at a MySQL 8.0+ server.

Prefer HTTP? Edit the config:

```toml
[server]
transport = "http"
host = "127.0.0.1"
port = 8765
```

`sqllens serve` starts uvicorn at `http://127.0.0.1:8765/mcp/`. Both `/mcp` and `/mcp/` work; `/` redirects to the canonical form.

## Configure

`sqllens init` writes a starter `sqllens.toml`. Every field can be overridden by environment variables — nested fields use double-underscore:

```bash
export SQLLENS_DATABASE__URL="mysql+pymysql://user:pw@host:3306/db"
export SQLLENS_LLM__API_KEY="sk-ant-..."
export SQLLENS_AUTH__MODE="bearer"
export SQLLENS_AUTH__BEARER_TOKEN="abc-123"
```

Env vars beat TOML — the convention containerized deploys expect.

### Database URLs

| Dialect | Example |
|---|---|
| MySQL 8.0+ | `mysql+pymysql://user:pw@host:3306/dbname` (or `mysql://...`) |

SQL Lens supports MySQL 8.0+ only. Only a URL whose scheme is `mysql` or starts with `mysql+` (any driver) loads. Any other URL scheme, or a URL with no `://`, fails every `sqllens` command that loads the config, `validate` and `serve` included.

### Auth modes

| Mode | When to use |
|---|---|
| `none` | Loopback only. `sqllens serve` refuses to start with `auth.mode=none` and `server.transport=http` bound to a non-loopback host unless `SQLLENS_AUTH__INSECURE=1` is set (closed-network override). The default for `sqllens init`. |
| `bearer` | Single shared token. Set `auth.bearer_token` in TOML or `SQLLENS_AUTH__BEARER_TOKEN` in env. |
| `jwt` | **Scaffolded — not implemented yet.** The verifier interface is locked; the implementation lands in a follow-up. Don't deploy with this mode. |

## Wire up an IDE

Drop one of these into the appropriate config file:

- **Cursor** (`~/.cursor/mcp.json`) — see [`examples/mcp-clients/cursor.json`](examples/mcp-clients/cursor.json)
- **Claude Desktop** (`~/Library/Application Support/Claude/claude_desktop_config.json` on macOS, `%APPDATA%\Claude\claude_desktop_config.json` on Windows). **Windows users:** do not copy the stdio example verbatim — follow [`docs/internal/installation/claude-desktop-windows-install.md`](docs/internal/installation/claude-desktop-windows-install.md), which wraps `sqllens` in a `.cmd` launcher to work around the non-writable working-directory issue tracked in #10. On macOS, stdio is recommended (simpler than HTTP, no port management): [`examples/mcp-clients/claude_desktop_stdio.json`](examples/mcp-clients/claude_desktop_stdio.json). HTTP variant: [`examples/mcp-clients/claude_desktop_http.json`](examples/mcp-clients/claude_desktop_http.json).
- **Windsurf** — see [`examples/mcp-clients/windsurf.json`](examples/mcp-clients/windsurf.json)
- **stdio variant for other IDEs** (no HTTP server, IDE launches the process) — see [`examples/mcp-clients/stdio-cursor.json`](examples/mcp-clients/stdio-cursor.json)

For interactive testing, use the [official MCP Inspector](https://github.com/modelcontextprotocol/inspector):

```bash
npx @modelcontextprotocol/inspector
```

Set transport to **Streamable HTTP**, URL to `http://localhost:8765/mcp/`, add an `Authorization: Bearer …` header if you've enabled bearer auth, click **Connect**.

## Local development

```bash
git clone https://github.com/The01Geek/sqllens.git
cd sqllens
pip install -e ".[dev,all]"
ruff check .
pytest -q
```

The integration test suite spins up a real uvicorn server and exercises the full Streamable HTTP wire protocol end-to-end. No real LLM calls are made: where a test runs `query_database` through the model path, it points the Anthropic SDK at a local stand-in for the Messages API.

## Project structure

```
sqllens/
├── src/sqllens/
│   ├── cli.py              # Typer entrypoint: version | init | validate | serve
│   ├── config.py           # pydantic-settings: TOML + SQLLENS_ env vars
│   ├── server.py           # Dispatch to stdio or HTTP transport
│   ├── transport/http.py   # Streamable HTTP + auth middleware + path normalizer
│   ├── tools/              # MCP tool implementations
│   ├── agent/              # NL-to-SQL agent + framework
│   ├── connectors/         # Reserved for SQLAlchemy-backed adapters (Phase 3)
│   ├── auth/               # none | bearer | jwt
│   └── safety/             # Read-only SQL guard
├── examples/
│   ├── mysql-demo/         # Docker Compose Chinook MySQL database + working config
│   └── mcp-clients/        # Drop-in config snippets per IDE
└── tests/
    ├── unit/               # Config, auth, safety
    └── integration/        # Live HTTP transport with mcp SDK client
```

## Install

Three install paths, all produced by the same release pipeline:

| Path | Command | Use when |
|---|---|---|
| **PyPI** | `pip install sqllens[all]` then `sqllens serve` | You're a Python user or running on a server. |
| **Docker** | `docker run -p 8765:8765 -e SQLLENS_LLM__API_KEY=… -e SQLLENS_DATABASE__URL=… -e SQLLENS_AUTH__MODE=bearer -e SQLLENS_AUTH__BEARER_TOKEN=$(openssl rand -hex 32) ghcr.io/the01geek/sqllens:latest` | You don't want a Python install on the host. Multi-arch (amd64 + arm64), signed with cosign, SBOM attached. ⚠ The image binds `0.0.0.0` inside the container — anything that can reach the published host port can reach the MCP endpoint. Use bearer auth (above) or set `SQLLENS_AUTH__INSECURE=1` to opt out of the loopback safety check for closed-network deployments. |
| **MCPB** | Drag the `.mcpb` for your platform onto Claude Desktop. | You only use Claude Desktop and want a one-click install. See [`mcpb/README.md`](mcpb/README.md). |

## Roadmap

- [x] Phase 1 — Spike: agent lifted, scaffold in place, SQLite Chinook demo runs locally.
- [x] Phase 2 — Auth (none + bearer), SQL safety guard, Streamable HTTP transport, integration tests.
- [x] Phase 3 — Distribution: PyPI workflow, multi-arch Docker image, MCPB bundle, real-DB connector tests.
- [ ] Phase 4 — JWT verifier (JWKS + shared-secret), permission scopes.

## Contributing

Open from day 1. See [CONTRIBUTING.md](CONTRIBUTING.md). Bug reports and feature requests via the issue templates.

## License

[Apache 2.0](LICENSE). See [`NOTICE`](NOTICE) for copyright and [`LICENSES/`](LICENSES/) for third-party attributions.

