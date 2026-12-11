# Getting Started With SQL Lens

This guide walks you through installing SQL Lens, starting the Chinook MySQL demo database in Docker, and asking your first question. Expect the first run to take a few minutes: Docker pulls the `mysql:8.0` image and loads the Chinook sample data before the database is ready. Later starts take seconds.

## Prerequisites

- **Python 3.11 or newer** on your PATH. Verify with `python --version`.
- **An Anthropic API key**. Generate one at [console.anthropic.com](https://console.anthropic.com/).
- **Docker with Compose** for the demo database (Docker Desktop on Windows and macOS). Verify with `docker compose version`.
- **An MCP-aware assistant**. Examples include Claude Desktop, Cursor, and Windsurf.

## 1. Install the CLI

Install SQL Lens. The MySQL driver is included:

```bash
pip install sqllens
```

Confirm the install:

```bash
sqllens --version
```

## 2. Run the Chinook MySQL demo

The repository ships a Docker Compose file that starts MySQL 8.0 loaded with the Chinook sample music store, and a configuration that connects to it read-only. Clone the repository, start the database, and start the server:

```bash
git clone https://github.com/The01Geek/sqllens.git
cd sqllens
docker compose -f examples/mysql-demo/compose.yaml up -d --wait
export SQLLENS_LLM__API_KEY=sk-ant-...
sqllens serve -c examples/mysql-demo/sqllens.toml
```

`--wait` returns once the database answers queries. The demo configuration connects through `mysql+pymysql://chinook_reader:chinook_reader@127.0.0.1:3306/Chinook`, a demo user whose only privilege is `SELECT` on the `Chinook` database. The server starts on standard input and output and waits for an MCP client to connect.

To stop the database, what to do when it does not become healthy, how to change its port when 3306 is taken, and more sample questions, see `examples/mysql-demo/README.md`.

## 3. Wire up your assistant

Pick the configuration snippet that matches your tool. Each example points your assistant at the SQL Lens process you just started.

- **Cursor**: `~/.cursor/mcp.json` — see `examples/mcp-clients/cursor.json` in the repository.
- **Claude Desktop** (macOS and Windows only): `~/Library/Application Support/Claude/claude_desktop_config.json` on macOS, `%APPDATA%\Claude\claude_desktop_config.json` on Windows. For a one-command setup on any platform, use `sqllens claude-desktop install --db <url>`, which generates the configuration file and merges the SQL Lens entry into Claude Desktop's settings while preserving any existing servers. To configure by hand instead: on macOS, stdio is recommended (simpler than HTTP, no port management) — see `examples/mcp-clients/claude_desktop_stdio.json`; HTTP variant: `examples/mcp-clients/claude_desktop_http.json`. On Windows, follow the dedicated [Claude Desktop Windows install guide](install-claude-desktop-windows.md) rather than copying the stdio example verbatim — it wraps `sqllens` in a `.cmd` launcher to work around a non-writable working-directory issue.
- **Windsurf**: See `examples/mcp-clients/windsurf.json`.

Restart your assistant after editing its configuration file. The SQL Lens entry should now appear in the assistant's MCP indicator with two tools: `query_database` and `list_data_sources`.

## 4. Ask your first question

In a new conversation, try a natural-language question. For the Chinook demo:

> Using sqllens, how many albums did AC/DC release?

When prompted, approve the tool call. The expected answer is 2 albums.

The first query that searches memory downloads roughly 80 MB of embedding model weights from `chroma-onnx-models.s3.amazonaws.com` into your home cache directory (`~/.cache/chroma/onnx_models`), unless that directory already holds them, so that first answer can take 30 to 60 seconds. This happens in both stdio mode (the recommended setup for Claude Desktop on macOS) and HTTP mode. Over HTTP, `sqllens serve` builds the agent and opens the memory store while starting up, but it does not download the model then. Subsequent queries are fast.

Note: A slow first query does not stop the server from accepting other requests. Over HTTP, the server starts accepting requests once the warm-up finishes. If the warm-up fails (for example, the memory store cannot be opened), SQL Lens still starts and retries the next time you ask a question.

Note: A question that is waiting on the AI service or on your database does not stop the server from accepting other requests. A request can still wait in two cases. A second question in the same conversation waits until the first one has been answered. And while the optional `import_memory` tool or one of the memory-administration tools runs (see [Managing memory](managing-memory.md)), other requests can briefly wait.

Note: SQL Lens may run more than one query to answer a single question. When its first attempt does not match your database, for example because a column or table name is not what it expected, or because the database rejected syntax it does not support, it checks the schema, corrects the query, and tries again. The agent is instructed to make up to two corrected attempts; this is guidance to the agent rather than a hard limit, and the overall number of steps per question is capped by the `max_tool_iterations` setting. This is most common on a brand-new database, after memory has been cleared, or when column names are unusual. As long as a corrected attempt succeeds, you receive the answer. Earlier versions could report a "SQL execution error" in this case even though the agent had already found the right answer on its retry; that recovered answer now reaches you.

Expected answer: 2 albums.

On Claude Desktop or claude.ai, each `query_database` answer is also shown as an interactive widget alongside the same plain-text answer. The widget renders the answer as an ordered list of blocks — interactive tables you can sort, filter, page through, and export to CSV; interactive Apache ECharts charts (bar, line, area, scatter, pie, or heatmap) that follow the assistant's theme and resize responsively; and Markdown text the agent wrote to introduce or summarize the result. A result with a single row and at most four columns, such as a count or a total, is shown (unless the row is too large to display) as compact text rather than an interactive table: a bold column name followed by its value for a single column, or a simple one-row table for two to four columns. Each table has its own independent controls — sorting one table never affects another in the same answer. Column headers and chart axis titles are shown as readable labels — a database name like `customer_id` is displayed as "Customer ID", and an axis on `total_amount_usd` reads "Total Amount USD" — while a name you already made reader-friendly (a SQL alias, or an axis label the assistant set on purpose) is shown exactly as written; this is display-only and applies to the plain-text answer too, so every assistant sees the same headers. A single answer can include any combination of blocks in any order. The widget reports its own size, so on hosts that support this a small result fits its frame with no surrounding empty space and no extra scrollbar, while larger results get the full height they need. Other assistants display a Markdown rendering of the same blocks. No setup is required either way.

A very large result can be shortened for display. Each table is limited in size, so when a result is too large SQL Lens shows only its first rows, and the widget says so above the table: "Showing the first N of M rows. The other K rows were left out to fit the display size limit." When the query stopped at the configured row limit (`max_rows`), the widget adds "The query stopped at the 10,000-row limit; more rows exist." (with your limit). The Markdown answer carries the same notes under the table and lists at most 500 rows. Export CSV exports only the rows shown and warns you when the table was shortened. If the rows are too large to show as a table at all, the answer says how many rows could not be displayed. The assistant is told when its table is shortened and is instructed to say so.

### Asking for a chart

To get an interactive chart, phrase the question so the result is aggregated or temporal. For example, against the Chinook demo:

> Using sqllens, chart total invoice revenue per billing country.

The assistant calls `query_database`, runs the underlying SQL, and returns the chart inline — no separate tool call is needed. Plain lookups (for example, "What was Mary's last order?") are answered as a table or text, not forced into a chart.

A single answer can also include more than one chart, or interleave charts with tables and prose captions, when the question warrants it — for example, asking for revenue by region as a chart **with** a supporting per-region breakdown will return the chart, a one-line summary, and the supporting table in one answer.

### Multi-turn Conversations

SQL Lens can carry context across several turns of a conversation, so a question can build on what came before.

When a question can be read more than one way and the readings count different records, a different period, or a different measure, and nothing settles which one you mean, the agent is instructed to ask one short clarifying question instead of guessing. For example, if you ask "Show me revenue by month for last year" and some orders are only partially paid, the agent might reply "Should partially paid orders count toward revenue?" It is told not to ask when the question is clear or when the readings differ only in presentation, such as sort order or chart type. The question is returned to your assistant as plain text, and the tool description tells your assistant to ask you, unless you already answered earlier in the chat, and pass your answer back. Until you pick a reading or ask to see several, each follow-up that depends on the choice is meant to get the question again, with the readings offered as choices and no numbers built on either reading.

To keep context across turns, each answer includes a conversation ID, both as structured data for assistants that support it and as a short note at the end of the text answer. Your assistant passes that ID back on the next question so the agent remembers the earlier turn, for instance to use your answer to its clarifying question. `query_database` works this way. You do not need to manage the ID yourself; assistants that support multi-turn conversations handle it automatically. The operator can turn off the note in the text with the `show_conversation_footer` setting (see the [Configuration reference](configuration.md#section-agent)); the ID is then returned only as structured data.

Note: Conversations are kept in memory only and are cleared when the server restarts. The number held at once is capped by the `max_conversations` setting (see the [Configuration reference](configuration.md#section-agent)); the default of 1000 is generous for a single database.

## 5. Switch to your own database

SQL Lens needs a MySQL 8.0+ server. Edit `sqllens.toml` and replace the value of `database.url` with your own connection string. Quit and relaunch your assistant.

Keep `read_only = true` unless you specifically need to allow writes.

| Dialect | URL format |
|---|---|
| MySQL 8.0+ | `mysql+pymysql://user:password@host:3306/dbname` (or `mysql://...`) |

[Database URL formats](configuration.md#database-url-formats) lists every URL scheme SQL Lens accepts; any other fails at config load.

## Switching to HTTP transport

The stdio transport is the simplest setup. If you would rather run SQL Lens as a long-lived service, change the `[server]` block in `sqllens.toml`:

```toml
[server]
transport = "http"
host = "127.0.0.1"
port = 8765
```

Start the server with `sqllens serve` and point your client at `http://127.0.0.1:8765/mcp/`. Both `/mcp` and `/mcp/` are accepted; the root path redirects to the canonical form.

**Warning:** If you change `host` to anything other than a loopback address (for example, when running in a container that binds `0.0.0.0`), SQL Lens refuses to start with `auth.mode = "none"`. Switch to bearer auth by setting `SQLLENS_AUTH__MODE=bearer` and `SQLLENS_AUTH__BEARER_TOKEN=$(openssl rand -hex 32)`, or set `SQLLENS_AUTH__INSECURE=1` for closed-network deployments. See [Configuration: Non-loopback safety guard](configuration.md#non-loopback-safety-guard).

### Health and Readiness Endpoints

When running over HTTP, SQL Lens exposes two unauthenticated probe endpoints. Neither requires an `Authorization` header, even when bearer authentication is enabled, so orchestrator probes work without a token. Both probes are still subject to the host allowlist described in [Host Header Validation](#host-header-validation) below — a probe whose request `Host` header is not on the allowlist is rejected with HTTP 400 before either endpoint replies, so a DNS-rebound page in a victim browser cannot fingerprint a SQL Lens server's liveness or readiness from outside.

**Liveness: `GET /healthz`.** Returns HTTP 200 with the body `{"status":"ok"}` while the server process is up and serving requests.

```bash
curl http://127.0.0.1:8765/healthz
# {"status":"ok"}
```

Use this endpoint for container and orchestrator liveness checks (Docker, Kubernetes liveness probes, load balancers). The published Docker image already uses `/healthz` for its built-in `HEALTHCHECK`, so a container that stops serving is correctly reported as unhealthy.

**Note:** `/healthz` is a liveness check only. It confirms the server process is running, not that startup has finished or that the database, vector memory store, or language model are reachable. A successful response does not guarantee that a query will succeed.

**Readiness: `GET /readyz`.** Returns HTTP 200 with the body `{"status":"ready"}` once startup, including the warm-up attempt (building the agent and opening the memory store), has finished. `sqllens serve` does not accept connections until then, so a probe sent during startup fails to connect. The endpoint answers HTTP 503 with the body `{"status":"not ready"}` only to a request that reaches it before startup finishes. A ready response does not mean the warm-up succeeded or that the embedding model is on disk: on a host without a cached model, the first query that searches memory still downloads roughly 80 MB.

```bash
curl -i http://127.0.0.1:8765/readyz
# curl: (7) Failed to connect ...              (during startup)
# HTTP/1.1 200 ...   {"status":"ready"}       (once the warm-up attempt finished)
```

Use `/readyz` for Kubernetes readiness probes or load-balancer gating so traffic is held back until the server has finished starting up. `/healthz` is intentionally independent of readiness, so a slow start does not make a live container look dead.

### Host Header Validation

When the server binds a specific host, only requests whose `Host` header matches the configured host or a loopback name (`127.0.0.1`, `localhost`, `::1`) are accepted; any other host is rejected with HTTP 400. This is a built-in defense against DNS-rebinding attacks. If you bind all interfaces with `0.0.0.0` (or `::`), any `Host` is accepted, because binding every interface is treated as an explicit choice to do so. If you front SQL Lens with a reverse proxy under a custom domain, set `server.host` to that domain so the proxied requests are accepted.

The host allowlist also covers `/healthz` and `/readyz` (since May 2026), so probes sent with an unexpected `Host` header are now rejected with HTTP 400 rather than answered with HTTP 200.

**Kubernetes probe note:** kubelet's default `httpGet` liveness and readiness probes send the pod's IP address as the `Host` header, which is not on the allowlist when you set `server.host` to a concrete hostname (anything other than `0.0.0.0` / `::`). On Kubernetes, either:

- bind all interfaces with `server.host = "0.0.0.0"` (the allowlist becomes `["*"]`, accepting any `Host`); or
- set `httpGet.host: 127.0.0.1` in the probe manifest so kubelet sends a loopback `Host` header that the allowlist accepts; or
- set `httpGet.httpHeaders` to override `Host` to your configured `server.host`.

A bind to `0.0.0.0` paired with bearer authentication is the simplest setup that satisfies both the non-loopback safety guard and the kubelet probe path.

### Plain-HTTP Credential Warning

SQL Lens does not terminate TLS itself — run it behind a reverse proxy for HTTPS. If you enable bearer authentication while binding a non-loopback host, SQL Lens logs a warning at startup that bearer credentials would travel in cleartext on the connection it listens on. The server still starts; terminate TLS in front of SQL Lens (or bind a loopback interface) to clear the warning.

## See also

- **[Configuration reference](configuration.md)** for every available field.
- **[Install on Claude Desktop (Windows)](install-claude-desktop-windows.md)** if you are setting up on Windows.
- **[Release notes](release-notes.md)** for what changed in each version.
