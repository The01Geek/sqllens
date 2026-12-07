# MySQL Chinook demo

A ready-to-run MySQL 8.0 database loaded with the
[Chinook](https://github.com/lerocha/chinook-database) sample music store
(release v1.4.5), plus a SQL Lens config that connects to it read-only.

You need Docker with Compose (Docker Desktop on Windows and macOS) and an
Anthropic API key.

## Start the database

From the repository root:

```bash
docker compose -f examples/mysql-demo/compose.yaml up -d --wait
```

The first start pulls the `mysql:8.0` image and loads the Chinook data, which
takes a minute or two; `--wait` returns once the database answers queries.
Later starts reuse the loaded data and take a few seconds. If the command does
not report the database as healthy, see
[The start does not become healthy](#the-start-does-not-become-healthy).

The container publishes MySQL on `127.0.0.1:3306` only, with a demo user
`chinook_reader` (password `chinook_reader`) whose only privilege is `SELECT`
on the `Chinook` database. Like every MySQL account, it can still read the
metadata MySQL shows every user, such as `information_schema`. These
credentials are for the demo only.

## Run SQL Lens against it

Also from the repository root, as are the commands further down: the `-c`
path and the config's `memory.persist_dir` (`./examples/mysql-demo/chroma`)
are relative to the directory you start `sqllens` in.

```bash
pip install sqllens            # or, from a checkout: pip install -e ".[dev,all]"
export SQLLENS_LLM__API_KEY=sk-ant-...
sqllens validate --check-db -c examples/mysql-demo/sqllens.toml
sqllens serve -c examples/mysql-demo/sqllens.toml
```

Then connect your MCP client to the resulting stdio process. Sample questions
that should work without prior training:

- "How many albums did AC/DC release?" (expected answer: 2)
- "Which 5 customers spent the most money?"
- "What's the most popular genre by track count?"

The first question wires up the agent and creates
`./examples/mysql-demo/chroma/` for ChromaDB memory; later questions reuse
both.

## Stop it

```bash
docker compose -f examples/mysql-demo/compose.yaml down       # keep the loaded data
docker compose -f examples/mysql-demo/compose.yaml down -v    # also delete the data volume
```

## The start does not become healthy

If the start command does not report the database as healthy, read the
container log:

```bash
docker compose -f examples/mysql-demo/compose.yaml logs mysql
```

When the database does not answer, the start command gives up after about two
and a half minutes with `container mysql-demo-mysql-1 is unhealthy`. The
container keeps running.

The MySQL image loads the Chinook data and creates the demo user only on the
first start of a new data volume. If that first start fails or is interrupted,
for example because the container stopped while the data was loading, later
starts do not load the data again, and the database never becomes healthy.
Delete the data volume and start again:

```bash
docker compose -f examples/mysql-demo/compose.yaml down -v
docker compose -f examples/mysql-demo/compose.yaml up -d --wait
```

On a slow machine the data can still be loading when the start command gives
up. The last `[Entrypoint]` line in the log then ends with
`running /docker-entrypoint-initdb.d/01-chinook.sql`. Do not delete the volume
in that case. Wait until the log shows
`MySQL init process done. Ready for start up.`, then run the start command
again a few seconds later.

## Port 3306 already in use

The start command can report the database as healthy while another program
still holds port 3306; `sqllens validate --check-db` then fails or hangs. To
see what is listening on the port on macOS:

```bash
lsof -nP -iTCP:3306 -sTCP:LISTEN
```

If something else on your machine listens on port 3306, change the host side
of the port mapping in `compose.yaml`, for example to 3307:

```yaml
    ports:
      - "127.0.0.1:3307:3306"
```

and make the same change to the URL in `sqllens.toml`:

```toml
url = "mysql+pymysql://chinook_reader:chinook_reader@127.0.0.1:3307/Chinook"
```
