# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""RLS must not delegate database views that hide protected relations."""

import logging
import sqlite3
from unittest.mock import MagicMock, Mock

import pymysql
import pytest

from sqllens.agent.capabilities.sql_runner import RunSqlToolArgs
from sqllens.agent.core.tool import ToolContext
from sqllens.agent.integrations.sqlite.sql_runner import SqliteRunner
from sqllens.config import RlsRule
from sqllens.safety import (
    ReadOnlyGuardRunner,
    RlsError,
    RlsGuardRunner,
    RowCapRunner,
    UnsafeSqlError,
    relations,
)
from sqllens.safety.relations import verify_base_tables
from sqllens.safety.rls import apply_rls

from ._fake_pymysql import FakeMySQL, FakeMySQLError, install_fake_pymysql, mysql_runner

_RULE = RlsRule(table="orders", column="tenant_id", value="alpha")


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "test.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(
            "CREATE TABLE orders(id INTEGER, tenant_id TEXT);"
            "INSERT INTO orders VALUES (1, 'alpha'), (2, 'beta');"
            "CREATE TABLE public_values(id INTEGER);"
            "INSERT INTO public_values VALUES (1), (2);"
            "CREATE VIEW all_orders AS SELECT * FROM orders;"
            "CREATE VIEW nested_orders AS SELECT * FROM all_orders;"
            'CREATE VIEW "all orders" AS SELECT * FROM orders;'
        )
    return path


def _guard(database, *, read_only=True):
    runner = RowCapRunner(SqliteRunner(str(database), read_only=read_only), max_rows=10)
    if read_only:
        runner = ReadOnlyGuardRunner(runner, dialect="sqlite")
    return RlsGuardRunner(
        runner, [RlsRule(table="orders", column="tenant_id", value="alpha")], dialect="sqlite"
    )


# The objects of ``database`` as a MySQL server reports them. The upper-case
# names are separate entries: with lower_case_table_names = 0, MySQL looks a
# name up as written, so these rows pin what the guard does with the type the
# catalog reports, not how MySQL resolves letter case.
_MYSQL_KINDS = {
    "orders": "BASE TABLE",
    "ORDERS": "BASE TABLE",
    "public_values": "BASE TABLE",
    "PUBLIC_VALUES": "BASE TABLE",
    "all_orders": "VIEW",
    "ALL_ORDERS": "VIEW",
    "nested_orders": "VIEW",
    "all orders": "VIEW",
}


def _mysql_server(monkeypatch, **kwargs) -> FakeMySQL:
    server = FakeMySQL(kinds=dict(_MYSQL_KINDS), **kwargs)
    server.install(monkeypatch)
    return server


def _mysql_guard(*, read_only=True):
    runner = RowCapRunner(mysql_runner(read_only=read_only), max_rows=10)
    if read_only:
        runner = ReadOnlyGuardRunner(runner, dialect="mysql")
    return RlsGuardRunner(runner, [_RULE], dialect="mysql")


def _user_statements(server: FakeMySQL) -> list[str]:
    """The statements each connection ran on its query cursor, in order."""
    return [
        e.sql for conn in server.connections for e in conn.executed if e.cursor != "catalog"
    ]


@pytest.mark.parametrize("sql", [
    "SELECT id FROM all_orders",
    "SELECT id FROM nested_orders",
    "SELECT id FROM `all orders`",
    "WITH q AS (SELECT * FROM all_orders) SELECT id FROM q",
    "SELECT v.id FROM shop.all_orders v JOIN public_values p ON v.id=p.id",
    "SELECT id FROM ALL_ORDERS",
    "SELECT (SELECT max(id) FROM all_orders) AS id FROM public_values",
    "SELECT id FROM public_values WHERE id IN (SELECT id FROM all_orders)",
])
async def test_views_blocked_when_rls_is_active(monkeypatch, sql) -> None:
    server = _mysql_server(monkeypatch)
    with pytest.raises(RlsError, match="database views are not supported"):
        await _mysql_guard().run_sql(RunSqlToolArgs(sql=sql), ToolContext.model_construct())
    assert _user_statements(server) == []


async def test_base_tables_remain_scoped_and_unprotected_tables_readable(monkeypatch) -> None:
    server = _mysql_server(monkeypatch)
    guard = _mysql_guard()
    context = ToolContext.model_construct()
    await guard.run_sql(RunSqlToolArgs(sql="SELECT id FROM orders"), context)
    await guard.run_sql(RunSqlToolArgs(sql="SELECT id FROM public_values"), context)
    await guard.run_sql(
        RunSqlToolArgs(sql="WITH orders AS (SELECT 3 AS id) SELECT id FROM orders"), context
    )
    assert _user_statements(server) == [
        "SELECT id FROM orders WHERE orders.tenant_id = 'alpha'",
        "SELECT id FROM public_values",
        "WITH orders AS (SELECT 3 AS id) SELECT id FROM orders",
    ]


@pytest.mark.parametrize(("sql", "executed"), [
    ("SELECT id FROM PUBLIC_VALUES", "SELECT id FROM PUBLIC_VALUES"),
    (
        "SELECT id FROM public_values WHERE id IN (SELECT id FROM orders)",
        "SELECT id FROM public_values WHERE id IN "
        "(SELECT id FROM orders WHERE orders.tenant_id = 'alpha')",
    ),
    (
        "SELECT (SELECT max(id) FROM orders) AS id FROM public_values",
        "SELECT (SELECT MAX(id) FROM orders WHERE orders.tenant_id = 'alpha') AS id "
        "FROM public_values",
    ),
    ("SELECT id FROM ORDERS", "SELECT id FROM ORDERS WHERE ORDERS.tenant_id = 'alpha'"),
])
async def test_base_table_subquery_and_case_shapes_pass(monkeypatch, sql, executed) -> None:
    server = _mysql_server(monkeypatch)
    await _mysql_guard().run_sql(RunSqlToolArgs(sql=sql), ToolContext.model_construct())
    assert _user_statements(server) == [executed]


async def test_view_reads_without_rls_are_unchanged(monkeypatch) -> None:
    server = _mysql_server(monkeypatch)
    await mysql_runner().run_sql(
        RunSqlToolArgs(sql="SELECT id FROM all_orders"), ToolContext.model_construct()
    )
    assert server.only_connection.statements() == [
        ("SET SESSION TRANSACTION READ ONLY", None),
        ("SELECT id FROM all_orders", None),
    ]


async def test_view_check_is_independent_of_read_only_setting(monkeypatch) -> None:
    server = _mysql_server(monkeypatch)
    with pytest.raises(RlsError, match="database views are not supported"):
        await _mysql_guard(read_only=False).run_sql(
            RunSqlToolArgs(sql="SELECT * FROM all_orders"), ToolContext.model_construct()
        )
    assert _user_statements(server) == []


async def test_catalog_results_are_not_cached_between_queries(monkeypatch) -> None:
    server = _mysql_server(monkeypatch)
    guard = _mysql_guard()
    context = ToolContext.model_construct()
    await guard.run_sql(RunSqlToolArgs(sql="SELECT id FROM public_values"), context)
    server.kinds["public_values"] = "VIEW"
    with pytest.raises(RlsError, match="database views are not supported"):
        await guard.run_sql(RunSqlToolArgs(sql="SELECT id FROM public_values"), context)
    assert _user_statements(server) == ["SELECT id FROM public_values"]
    # The second query looked the relation up again rather than reusing the first answer.
    lookups = [
        e.params for conn in server.connections for e in conn.executed
        if e.params == (None, "public_values")
    ]
    assert lookups == [(None, "public_values"), (None, "public_values")]


@pytest.mark.parametrize(
    ("row", "match"),
    [
        (("VIEW",), "view"),
        (("SYSTEM VIEW",), "view"),
        (("SEQUENCE",), "could not verify a base table"),
        (None, "could not verify a base table"),
    ],
)
def test_mysql_views_and_unverified_relations_are_blocked(row, match) -> None:
    cursor = Mock()
    cursor.fetchone.side_effect = [(0,), row]
    connection = Mock()
    connection.cursor.return_value = cursor
    with pytest.raises(RlsError, match=match):
        verify_base_tables(connection, "SELECT * FROM shop.`Orders`", dialect="mysql")
    assert cursor.execute.call_args.args[1] == ("shop", "Orders")
    cursor.close.assert_called_once()


def test_postgres_dialect_relation_is_refused_without_querying() -> None:
    """Dialect ``postgres`` has no entry: a query naming a table is refused
    with ``RlsError`` and nothing is executed on the connection's cursor."""
    cursor = Mock()
    connection = Mock()
    connection.cursor.return_value = cursor
    with pytest.raises(RlsError, match="cannot verify this database dialect"):
        verify_base_tables(connection, "SELECT id FROM orders", dialect="postgres")
    cursor.execute.assert_not_called()


def test_postgres_dialect_function_only_query_runs_no_lookup() -> None:
    """Dialect ``postgres`` runs no routine lookup: a query naming no table but
    calling a function returns without touching the connection."""
    connection = Mock()
    verify_base_tables(connection, "SELECT pg_sleep(1)", dialect="postgres")
    connection.cursor.assert_not_called()


@pytest.mark.parametrize("mode", [0, 1, 2])
def test_mysql_view_rejected_with_each_identifier_case_policy(mode) -> None:
    cursor = Mock()
    cursor.fetchone.side_effect = [(mode,), ("VIEW",)]
    connection = Mock()
    connection.cursor.return_value = cursor
    with pytest.raises(RlsError, match="view"):
        verify_base_tables(connection, "SELECT * FROM catalog.Orders", dialect="mysql")
    assert cursor.execute.call_args.args[1] == ("catalog", "Orders")
    cursor.close.assert_called_once()


def test_catalog_failure_is_closed_and_does_not_echo_driver_detail() -> None:
    connection = Mock()
    connection.cursor.side_effect = RuntimeError("synthetic-private-driver-detail")
    with pytest.raises(RlsError, match="could not verify relation types") as error:
        verify_base_tables(connection, "SELECT * FROM orders", dialect="mysql")
    assert "synthetic-private-driver-detail" not in str(error.value)


class _LegacyRunner:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def run_sql(self, args, context):
        self.calls.append(args.sql)
        return None


class _KwargsRunner:
    async def run_sql(self, args, context, **kwargs):
        raise AssertionError("must not run")


@pytest.mark.parametrize("make_inner", [
    lambda: _LegacyRunner(),
    lambda: _KwargsRunner(),
    lambda: ReadOnlyGuardRunner(RowCapRunner(_LegacyRunner(), max_rows=10), dialect="mysql"),
    lambda: RowCapRunner(_KwargsRunner(), max_rows=10),
])
def test_runner_without_declared_relation_check_is_rejected_at_construction(
    make_inner,
) -> None:
    # The shipped wrappers only forward the flag, so the check must reach the
    # runner beneath them; ``**kwargs`` alone does not show the check is done.
    with pytest.raises(TypeError, match=r"(_LegacyRunner|_KwargsRunner)\.run_sql must declare"):
        RlsGuardRunner(make_inner(), [_RULE], dialect="mysql")


def test_wrapper_subclass_is_checked_rather_than_looked_past() -> None:
    # The subclass drops the keyword even though the runner beneath it declares
    # it, so only checking the subclass itself catches the gap.
    class CustomCap(RowCapRunner):
        async def run_sql(self, args, context):
            return await self._inner.run_sql(args, context)

    with pytest.raises(TypeError, match=r"^CustomCap\.run_sql must declare"):
        RlsGuardRunner(
            CustomCap(mysql_runner(), max_rows=10), [_RULE], dialect="mysql"
        )


async def test_rules_appended_after_construction_are_not_applied() -> None:
    rules: list[RlsRule] = []
    inner = _LegacyRunner()
    guard = RlsGuardRunner(inner, rules, dialect="mysql")
    rules.append(_RULE)
    await guard.run_sql(RunSqlToolArgs(sql="SELECT id FROM orders"), ToolContext.model_construct())
    # The guard keeps its own copy, so the unchecked runner never receives a
    # relation-check requirement it cannot honor.
    assert inner.calls == ["SELECT id FROM orders"]


async def test_execution_type_errors_are_not_relabelled_as_rls_failures() -> None:
    class FailingRunner:
        async def run_sql(self, args, context, *, require_base_tables=False):
            raise TypeError("synthetic execution failure")

    guard = RlsGuardRunner(
        FailingRunner(), [RlsRule(table="orders", column="tenant_id", value="alpha")],
        dialect="mysql",
    )
    with pytest.raises(TypeError, match="synthetic execution failure"):
        await guard.run_sql(
            RunSqlToolArgs(sql="SELECT * FROM orders"), ToolContext.model_construct()
        )


async def test_sqlite_virtual_tables_cannot_hide_protected_content(database) -> None:
    with sqlite3.connect(database) as conn:
        if not conn.execute("SELECT sqlite_compileoption_used('ENABLE_FTS5')").fetchone()[0]:
            pytest.skip("SQLite build does not include FTS5")
        conn.execute(
            "CREATE VIRTUAL TABLE searchable_orders USING fts5(tenant_id, content='orders')"
        )
    with pytest.raises(RlsError, match="base table"):
        await _guard(database).run_sql(
            RunSqlToolArgs(sql="SELECT * FROM searchable_orders"), ToolContext.model_construct()
        )


def test_postgres_dialect_apply_rls_does_not_fold_unquoted_identifiers() -> None:
    """Dialect ``postgres`` has no identifier folding: the unquoted ``ORDERS``
    resolves to the quoted CTE ``"ORDERS"`` as written, so no base-table
    predicate is added (with folding it would read base table ``orders``)."""
    sql = 'WITH "ORDERS" AS (SELECT 1) SELECT * FROM ORDERS'
    rewritten = apply_rls(sql, [_RULE], dialect="postgres")
    assert "tenant_id" not in rewritten
    assert "FROM ORDERS" in rewritten


def test_postgres_dialect_apply_rls_accepts_unquoted_non_ascii_identifier() -> None:
    """Dialect ``postgres`` no longer refuses an unquoted non-ASCII name."""
    rewritten = apply_rls('WITH "Ä" AS (SELECT 1) SELECT * FROM Ä', [_RULE], dialect="postgres")
    assert "FROM Ä" in rewritten


def test_unexpected_catalog_failure_is_logged(caplog) -> None:
    connection = Mock()
    connection.cursor.side_effect = RuntimeError("synthetic-private-driver-detail")
    with caplog.at_level(logging.WARNING, logger="sqllens.safety.relations"):
        with pytest.raises(RlsError, match="could not verify relation types"):
            verify_base_tables(connection, "SELECT * FROM orders", dialect="mysql")
    record = caplog.records[-1]
    assert "RuntimeError" in record.getMessage()
    assert record.exc_info is not None


@pytest.mark.parametrize(("sql", "dialect", "message"), [
    ("SELECT * FROM generate_series(1, 3)", "mysql", "relation shape"),
    ("UPDATE orders SET tenant_id = 'beta'", "mysql", "relation shape"),
    ("SELECT * FROM orders", "duckdb", "dialect"),
])
def test_unverifiable_relations_fail_closed(sql, dialect, message) -> None:
    connection = Mock()
    with pytest.raises(RlsError, match=message):
        verify_base_tables(connection, sql, dialect=dialect)
    if message == "relation shape":
        connection.cursor.assert_not_called()


async def test_sqlite_transaction_failure_is_sanitized(monkeypatch) -> None:
    connection = MagicMock()
    connection.execute.side_effect = sqlite3.OperationalError("synthetic-begin-failure")
    monkeypatch.setattr(sqlite3, "connect", lambda *_a, **_k: connection)
    runner = SqliteRunner("unused.db", read_only=False)
    with pytest.raises(RlsError, match="read transaction") as error:
        await runner.run_sql(
            RunSqlToolArgs(sql="SELECT 1"), ToolContext.model_construct(),
            require_base_tables=True,
        )
    assert "synthetic-begin-failure" not in str(error.value)
    connection.cursor.return_value.execute.assert_not_called()


def _fresh_connections():
    # A new connection per connect() call, so a check run on a second
    # connection would not match the one the query executes on.
    conns: list[MagicMock] = []

    def connect(*_a, **_k):
        conn = MagicMock()
        conn.cursor.return_value.fetchmany.return_value = []
        conns.append(conn)
        return conn

    return conns, connect


def _refusing_check(calls):
    def check(connection, sql, *, dialect):
        calls.append((connection, sql, dialect))
        raise RlsError("synthetic relation refusal")

    return check


@pytest.mark.parametrize("require", [True, False])
async def test_mysql_runner_checks_relations_on_its_connection(monkeypatch, require) -> None:
    conns, connect = _fresh_connections()
    install_fake_pymysql(monkeypatch, connect)
    from sqllens.agent.integrations.mysql import sql_runner

    calls: list = []
    monkeypatch.setattr(sql_runner, "verify_base_tables", _refusing_check(calls))
    runner = sql_runner.MySQLRunner(host="h", database="d", user="u", password="p")
    run = runner.run_sql(
        RunSqlToolArgs(sql="SELECT id FROM orders"), MagicMock(), require_base_tables=require
    )
    if require:
        with pytest.raises(RlsError, match="synthetic relation refusal"):
            await run
        [conn] = conns
        assert calls == [(conn, "SELECT id FROM orders", "mysql")]
        assert not any(
            call.args == ("SELECT id FROM orders",)
            for call in conn.cursor.return_value.execute.call_args_list
        )
    else:
        await run
        assert calls == []


def test_sqlite_missing_table_list_capability_blocks_execution() -> None:
    connection = Mock()
    cursor = connection.cursor.return_value
    cursor.execute.side_effect = sqlite3.OperationalError("no such table: pragma_table_list")
    with pytest.raises(RlsError, match="could not verify relation types"):
        verify_base_tables(connection, "SELECT * FROM main.orders", dialect="sqlite")


@pytest.mark.parametrize("sql", [
    "SELECT column_name FROM information_schema.columns",
    "SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES",
])
def test_mysql_metadata_views_remain_readable(sql) -> None:
    cursor = Mock()
    cursor.fetchone.return_value = (0,)
    connection = Mock()
    connection.cursor.return_value = cursor
    verify_base_tables(connection, sql, dialect="mysql")
    # Only the identifier-case probe runs; no relation-type lookup is needed.
    cursor.execute.assert_called_once_with("SELECT @@lower_case_table_names")


@pytest.mark.parametrize("sql", [
    "SELECT * FROM information_schema.COLUMN_STATISTICS",
    "SELECT * FROM columns",
])
def test_mysql_value_bearing_or_unqualified_views_stay_blocked(sql) -> None:
    cursor = Mock()
    cursor.fetchone.side_effect = [(0,), ("SYSTEM VIEW",)]
    connection = Mock()
    connection.cursor.return_value = cursor
    with pytest.raises(RlsError, match="view"):
        verify_base_tables(connection, sql, dialect="mysql")


class _FakeCatalog:
    """Fake MySQL cursor answering the relation, routine and loadable-function lookups.

    Every relation is a base table; ``routines`` holds stored-function names as
    stored and ``loadable`` loadable-function names as registered, each matched
    against its lookup's parameters ignoring case, as the lookup's SQL does. A
    match returns the stored name. The loadable-function lookup raises
    ``loadable_error`` when one is given, and otherwise answers
    ``loadable_row`` when that is not ``...`` (``None`` for no row), else
    ``(performance_schema, matched name or None)``.
    """

    def __init__(
        self, routines=(), *, fail_on=None, loadable=(), performance_schema=1,
        loadable_error=None, loadable_row=...,
    ) -> None:
        self.routines = set(routines)
        self.fail_on = fail_on
        self.loadable = set(loadable)
        self.performance_schema = performance_schema
        self.loadable_error = loadable_error
        self.loadable_row = loadable_row
        self.queries: list[tuple[str, tuple]] = []
        self._row = None
        self.closed = False

    def execute(self, sql, params=()):
        self.queries.append((sql, params))
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError("synthetic-private-driver-detail")
        if sql.startswith("SET "):
            self._row = None
        elif "@@lower_case_table_names" in sql:
            self._row = (0,)
        elif "information_schema.TABLES" in sql:
            self._row = ("BASE TABLE",)
        elif "ROUTINES" in sql:
            called = {n.lower() for n in params}
            matched = sorted(r for r in self.routines if r.lower() in called)
            self._row = (matched[0],) if matched else None
        elif "performance_schema.user_defined_functions" in sql:
            if self.loadable_error is not None:
                raise self.loadable_error
            called = {n.lower() for n in params}
            matched = sorted(f for f in self.loadable if f.lower() in called)
            self._row = (
                (self.performance_schema, matched[0] if matched else None)
                if self.loadable_row is ... else self.loadable_row
            )
        else:
            raise AssertionError(f"unexpected catalog query: {sql}")

    def fetchone(self):
        return self._row

    def close(self) -> None:
        self.closed = True


def _catalog_connection(cursor: _FakeCatalog) -> Mock:
    connection = Mock()
    connection.cursor.return_value = cursor
    return connection


@pytest.mark.parametrize("sql", [
    "SELECT ALL_ORDERS()",
    "SELECT all_orders()",
    "SELECT reports.All_Orders(1)",
    "SELECT `ALL_ORDERS`()",
    "SELECT id FROM orders WHERE all_orders(id) > 0",
    "SELECT all_orders(id) FROM orders GROUP BY id",
    "SELECT all_orders(id) OVER (PARTITION BY id) FROM orders",
    "SELECT o.id FROM orders o JOIN orders p ON all_orders(o.id) = p.id",
    "SELECT REPLACE(tenant_id, 'a', 'b') FROM orders",
])
def test_database_routine_calls_are_refused(sql) -> None:
    cursor = _FakeCatalog(routines={"all_orders", "replace"})
    with pytest.raises(RlsError, match="functions defined in the database"):
        verify_base_tables(_catalog_connection(cursor), sql, dialect="mysql")
    routine_sql, _params = cursor.queries[-1]
    assert "ROUTINES" in routine_sql
    assert cursor.closed


def test_routine_lookup_is_parameterized_and_scoped() -> None:
    # The refusal names the matched routine as stored (not as called) so the
    # agent knows which call to drop.
    cursor = _FakeCatalog(routines={"All_Orders"})
    with pytest.raises(RlsError, match="database function 'All_Orders'"):
        verify_base_tables(_catalog_connection(cursor), "SELECT ALL_ORDERS()", dialect="mysql")
    [(sql, params)] = cursor.queries
    assert "ROUTINE_TYPE = 'FUNCTION'" in sql
    assert "all_orders" in params and "all_orders" not in sql.lower()


def test_tokenizer_reads_replace_as_a_keyword() -> None:
    # The routine check must not rely on VAR tokens alone: this pins the token
    # shape the keyword branch exists for.
    import sqlglot
    from sqlglot.tokens import TokenType

    tokens = sqlglot.Dialect.get_or_raise("mysql").tokenize("SELECT REPLACE(x, 'a', 'b')")
    assert tokens[1].token_type not in (TokenType.VAR, TokenType.IDENTIFIER)


@pytest.mark.parametrize("sql", [
    "SELECT count(*) FROM orders",
    "SELECT upper(tenant_id) FROM orders",
    "SELECT ALL_ORDERS()",
])
def test_calls_matching_no_database_routine_are_allowed(sql) -> None:
    cursor = _FakeCatalog()
    verify_base_tables(_catalog_connection(cursor), sql, dialect="mysql")
    assert any("ROUTINES" in q for q, _ in cursor.queries)


def test_typed_builtin_with_renamed_canonical_form_is_allowed() -> None:
    rewritten = apply_rls(
        "SELECT locate('a', tenant_id) FROM orders", [_RULE], dialect="mysql"
    )
    cursor = _FakeCatalog()
    verify_base_tables(_catalog_connection(cursor), rewritten, dialect="mysql")
    # The executed name is what is looked up, not sqlglot's node name.
    _sql, params = cursor.queries[-1]
    assert {"locate", "instr", "position"} & set(params)
    assert "str_position" not in params


def test_quoted_database_routine_is_refused_after_rewrite() -> None:
    rewritten = apply_rls("SELECT `MyFunc`(name) FROM orders", [_RULE], dialect="mysql")
    cursor = _FakeCatalog(routines={"myfunc"})
    with pytest.raises(RlsError, match="functions defined in the database"):
        verify_base_tables(_catalog_connection(cursor), rewritten, dialect="mysql")


@pytest.mark.parametrize("fail_on", [
    "information_schema.TABLES", "ROUTINES", "performance_schema.user_defined_functions",
])
def test_raising_relation_or_routine_lookup_fails_closed(fail_on, caplog) -> None:
    cursor = _FakeCatalog(fail_on=fail_on)
    with caplog.at_level(logging.WARNING, logger="sqllens.safety.relations"):
        # The message names both checks, since either lookup may be the one that failed.
        with pytest.raises(
            RlsError, match="could not verify relation types or function calls"
        ) as error:
            verify_base_tables(
                _catalog_connection(cursor), "SELECT upper(tenant_id) FROM orders",
                dialect="mysql",
            )
    assert "synthetic-private-driver-detail" not in str(error.value)
    assert caplog.records[-1].exc_info is not None
    assert cursor.closed


@pytest.mark.parametrize("sql", ["SELECT f('unterminated", "SELECT f(1"])
def test_untokenizable_or_unparsable_sql_fails_closed(sql) -> None:
    connection = Mock()
    with pytest.raises(RlsError, match="could not verify relation types"):
        verify_base_tables(connection, sql, dialect="mysql")
    connection.cursor.assert_not_called()


def test_sqlite_lookup_failure_names_relation_types_only() -> None:
    # SQLite runs no function-call check, so its refusal does not name one.
    connection = Mock()
    connection.cursor.side_effect = sqlite3.OperationalError("synthetic")
    with pytest.raises(RlsError, match=r"could not verify relation types; query blocked$"):
        verify_base_tables(connection, "SELECT * FROM orders", dialect="sqlite")


def test_sqlite_runs_no_routine_lookup(database) -> None:
    connection = Mock(wraps=sqlite3.connect(database))
    verify_base_tables(connection, "SELECT upper('a'), count(*)", dialect="sqlite")
    connection.cursor.assert_not_called()


def _catalog_connections(catalog: _FakeCatalog):
    # Each connection returns the fake catalog for unnamed cursors and a
    # recording cursor for the query itself.
    conns: list[MagicMock] = []

    def connect(*_a, **_k):
        conn = MagicMock()
        query_cursor = MagicMock()
        query_cursor.fetchmany.return_value = []

        def cursor(*args, **kwargs):
            return query_cursor if args or kwargs else catalog

        conn.cursor.side_effect = cursor
        conn.query_cursor = query_cursor
        conns.append(conn)
        return conn

    return conns, connect


async def test_mysql_runner_refuses_database_routine_before_executing(monkeypatch) -> None:
    catalog = _FakeCatalog(routines={"all_orders"})
    conns, connect = _catalog_connections(catalog)
    install_fake_pymysql(monkeypatch, connect)
    from sqllens.agent.integrations.mysql import sql_runner

    runner = sql_runner.MySQLRunner(
        host="h", database="d", user="u", password="p", statement_timeout_ms=0
    )
    with pytest.raises(RlsError, match="functions defined in the database"):
        await runner.run_sql(
            RunSqlToolArgs(sql="SELECT ALL_ORDERS()"), MagicMock(), require_base_tables=True
        )
    [conn] = conns
    conn.query_cursor.execute.assert_not_called()

    catalog.routines.clear()
    await runner.run_sql(
        RunSqlToolArgs(sql="SELECT count(*) FROM orders"), MagicMock(), require_base_tables=True
    )
    conns[-1].query_cursor.execute.assert_called_once_with("SELECT count(*) FROM orders")


# ───────────────────────── MySQL loadable functions ─────────────────────────

_LOADABLE_TABLE = "performance_schema.user_defined_functions"
_LOADABLE_REFUSAL = "loadable functions installed on the database server"
_FAILED_LOOKUP = "could not verify relation types or function calls"


class _DriverError(pymysql.MySQLError):
    """A PyMySQL error: ``args`` is ``(error number, message)``."""


class _NotADriverError(Exception):
    """Carries a number the same way, but is not a PyMySQL error."""


@pytest.fixture
def loadable_warnings(monkeypatch):
    """Start each test with no loadable-function warning logged yet in this process."""
    warned: set[str] = set()
    monkeypatch.setattr(relations, "_loadable_check_warned", warned)
    return warned


def _loadable_records(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if "loadable functions did not run" in r.getMessage()]


@pytest.mark.parametrize("sql", [
    "SELECT tenant_dump()",
    "SELECT TENANT_DUMP()",
    "SELECT `Tenant_Dump` (1)",
    "SELECT id FROM orders WHERE tenant_dump(id) > 0",
    "SELECT count(*) FROM orders GROUP BY tenant_dump(id)",
])
def test_loadable_function_calls_are_refused_ignoring_case(sql) -> None:
    cursor = _FakeCatalog(loadable={"Tenant_Dump"})
    with pytest.raises(RlsError, match=_LOADABLE_REFUSAL) as error:
        verify_base_tables(_catalog_connection(cursor), sql, dialect="mysql")
    # The refusal names the function as registered, not as called.
    assert "loadable function 'Tenant_Dump'" in str(error.value)
    assert cursor.closed


def test_loadable_function_lookup_is_one_parameterized_statement(loadable_warnings) -> None:
    cursor = _FakeCatalog(loadable={"tenant_dump"})
    verify_base_tables(
        _catalog_connection(cursor), "SELECT upper(tenant_id) FROM orders", dialect="mysql"
    )
    lookups = [(sql, params) for sql, params in cursor.queries if _LOADABLE_TABLE in sql]
    [(sql, params)] = lookups
    assert "@@performance_schema" in sql
    assert "upper" in params and "upper" not in sql.lower()
    # It follows the stored-function lookup and takes the same names.
    routine_sql, routine_params = cursor.queries[-2]
    assert "ROUTINES" in routine_sql and routine_params == params
    assert not loadable_warnings


def test_statement_without_a_call_runs_no_loadable_function_lookup() -> None:
    cursor = _FakeCatalog(loadable={"tenant_dump"})
    verify_base_tables(_catalog_connection(cursor), "SELECT id FROM orders", dialect="mysql")
    assert not any(_LOADABLE_TABLE in sql or "ROUTINES" in sql for sql, _ in cursor.queries)


def test_stored_function_match_is_refused_before_the_loadable_lookup() -> None:
    cursor = _FakeCatalog(routines={"tenant_dump"}, loadable={"tenant_dump"})
    with pytest.raises(RlsError, match="functions defined in the database"):
        verify_base_tables(_catalog_connection(cursor), "SELECT tenant_dump()", dialect="mysql")
    assert not any(_LOADABLE_TABLE in sql for sql, _ in cursor.queries)


@pytest.mark.parametrize("number", sorted(relations.LOADABLE_CATALOG_DENIED_ERRNOS))
def test_role_that_may_not_read_the_loadable_catalog_is_allowed_with_one_warning(
    number, caplog, loadable_warnings
) -> None:
    def check() -> _FakeCatalog:
        cursor = _FakeCatalog(
            loadable={"tenant_dump"},
            loadable_error=_DriverError(number, "synthetic-private-driver-detail"),
        )
        verify_base_tables(_catalog_connection(cursor), "SELECT tenant_dump()", dialect="mysql")
        return cursor

    with caplog.at_level(logging.DEBUG, logger="sqllens.safety.relations"):
        assert check().closed
        check()
    first, second = _loadable_records(caplog)
    assert (first.levelno, second.levelno) == (logging.WARNING, logging.DEBUG)
    message = first.getMessage()
    assert f"MySQL error {number}" in message
    assert "grant the role SELECT" in message and _LOADABLE_TABLE in message
    assert "synthetic-private-driver-detail" not in message
    assert first.exc_info is None


@pytest.mark.parametrize("error", [
    # ER_NO_SUCH_TABLE, and a lost connection.
    _DriverError(1146, "synthetic-private-driver-detail"),
    _DriverError(2013, "synthetic-private-driver-detail"),
    # A privilege error is recognized by its number alone: neither its message
    # text, a number given as text, a later argument nor ``True`` counts.
    _DriverError(1045, "SELECT command denied to user; synthetic-private-driver-detail"),
    _DriverError("1142", "synthetic-private-driver-detail"),
    _DriverError("synthetic-private-driver-detail", 1142),
    _DriverError(True, "synthetic-private-driver-detail"),
    _DriverError(),
    # Nor does a privilege number on an exception that is not a PyMySQL error.
    _NotADriverError(1142, "synthetic-private-driver-detail"),
    RuntimeError(1143, "synthetic-private-driver-detail"),
    OSError(1142, "synthetic-private-driver-detail"),
])
def test_any_other_loadable_lookup_error_fails_closed(error, caplog, loadable_warnings) -> None:
    cursor = _FakeCatalog(loadable_error=error)
    with caplog.at_level(logging.DEBUG, logger="sqllens.safety.relations"):
        with pytest.raises(RlsError, match=_FAILED_LOOKUP) as refusal:
            verify_base_tables(
                _catalog_connection(cursor), "SELECT upper(tenant_id) FROM orders",
                dialect="mysql",
            )
    assert "synthetic-private-driver-detail" not in str(refusal.value)
    assert caplog.records[-1].exc_info is not None
    assert not _loadable_records(caplog) and not loadable_warnings
    assert cursor.closed


def test_performance_schema_off_is_allowed_with_one_warning(caplog, loadable_warnings) -> None:
    # With the Performance Schema off the table reads as empty, so "no match"
    # does not mean "no such function".
    with caplog.at_level(logging.DEBUG, logger="sqllens.safety.relations"):
        for _ in range(2):
            cursor = _FakeCatalog(performance_schema=0)
            verify_base_tables(
                _catalog_connection(cursor), "SELECT tenant_dump()", dialect="mysql"
            )
    first, second = _loadable_records(caplog)
    assert (first.levelno, second.levelno) == (logging.WARNING, logging.DEBUG)
    assert "performance_schema off" in first.getMessage()
    assert "start the server with performance_schema on" in first.getMessage()


def test_each_skip_reason_gets_its_own_warning(caplog, loadable_warnings) -> None:
    denied = _FakeCatalog(loadable_error=_DriverError(1142, "synthetic"))
    disabled = _FakeCatalog(performance_schema=0)
    with caplog.at_level(logging.WARNING, logger="sqllens.safety.relations"):
        for cursor in (denied, disabled, denied, disabled):
            verify_base_tables(_catalog_connection(cursor), "SELECT upper('a')", dialect="mysql")
    assert len(_loadable_records(caplog)) == 2
    assert loadable_warnings == {"denied", "disabled"}


def test_loadable_match_is_refused_even_with_performance_schema_off(loadable_warnings) -> None:
    cursor = _FakeCatalog(loadable={"tenant_dump"}, performance_schema=0)
    with pytest.raises(RlsError, match=_LOADABLE_REFUSAL):
        verify_base_tables(_catalog_connection(cursor), "SELECT tenant_dump()", dialect="mysql")
    assert not loadable_warnings


@pytest.mark.parametrize("row", [None, (None, None), ("ON", None), (2, None)])
def test_unreadable_loadable_lookup_answer_fails_closed(row, caplog, loadable_warnings) -> None:
    cursor = _FakeCatalog(loadable_row=row)
    with caplog.at_level(logging.WARNING, logger="sqllens.safety.relations"):
        with pytest.raises(RlsError, match=_FAILED_LOOKUP):
            verify_base_tables(
                _catalog_connection(cursor), "SELECT upper('a')", dialect="mysql"
            )
    assert caplog.records[-1].exc_info is not None
    assert not loadable_warnings


async def test_flat_rls_refuses_a_loadable_function_before_executing(monkeypatch) -> None:
    server = FakeMySQL(kinds={"orders": "BASE TABLE"}, loadable={"Tenant_Dump"})
    server.install(monkeypatch)
    guard = RlsGuardRunner(
        ReadOnlyGuardRunner(RowCapRunner(mysql_runner(), max_rows=10), dialect="mysql"),
        [_RULE],
        dialect="mysql",
    )
    with pytest.raises(RlsError, match="loadable function 'Tenant_Dump'"):
        await guard.run_sql(
            RunSqlToolArgs(sql="SELECT tenant_dump(id) FROM orders"),
            ToolContext.model_construct(metadata={}),
        )
    assert server.only_connection.query_cursors == []

    server.loadable.clear()
    await guard.run_sql(
        RunSqlToolArgs(sql="SELECT tenant_dump(id) FROM orders"),
        ToolContext.model_construct(metadata={}),
    )
    [query] = server.connections[-1].query_cursors
    assert query.fetchmany_sizes


async def test_flat_rls_runs_the_query_when_the_loadable_catalog_is_denied(
    monkeypatch, caplog, loadable_warnings
) -> None:
    # The installed fake stands in for PyMySQL, so its error class is the driver's.
    server = FakeMySQL(
        kinds={"orders": "BASE TABLE"},
        loadable={"tenant_dump"},
        loadable_error=FakeMySQLError(1142, "synthetic-private-driver-detail"),
    )
    server.install(monkeypatch)
    guard = RlsGuardRunner(
        ReadOnlyGuardRunner(RowCapRunner(mysql_runner(), max_rows=10), dialect="mysql"),
        [_RULE],
        dialect="mysql",
    )
    with caplog.at_level(logging.WARNING, logger="sqllens.safety.relations"):
        await guard.run_sql(
            RunSqlToolArgs(sql="SELECT upper(tenant_id) FROM orders"),
            ToolContext.model_construct(metadata={}),
        )
    [query] = server.only_connection.query_cursors
    assert query.fetchmany_sizes
    [record] = _loadable_records(caplog)
    assert record.levelno == logging.WARNING


async def test_real_driver_error_is_not_a_privilege_error_under_another_driver(
    monkeypatch, caplog, loadable_warnings
) -> None:
    # With the fake installed as ``pymysql``, a real PyMySQL error is some other
    # library's exception: its number alone does not switch the check off.
    server = FakeMySQL(
        kinds={"orders": "BASE TABLE"},
        loadable_error=_DriverError(1142, "synthetic-private-driver-detail"),
    )
    server.install(monkeypatch)
    with pytest.raises(RlsError, match=_FAILED_LOOKUP):
        await mysql_runner().run_sql(
            RunSqlToolArgs(sql="SELECT upper(tenant_id) FROM orders"),
            MagicMock(),
            require_base_tables=True,
        )
    assert server.only_connection.query_cursors == []
    assert not loadable_warnings


# ── startup check ──


def test_startup_check_reports_nothing_when_the_lookup_works(loadable_warnings) -> None:
    cursor = _FakeCatalog(loadable={"tenant_dump"})
    assert relations.loadable_function_check_warning(_catalog_connection(cursor)) is None
    [(sql, params)] = cursor.queries
    assert _LOADABLE_TABLE in sql and params == ("",)
    assert cursor.closed and not loadable_warnings


@pytest.mark.parametrize(("catalog", "expected"), [
    (
        {"loadable_error": _DriverError(1142, "synthetic-private-driver-detail")},
        ("MySQL error 1142", "grant the role SELECT on that table"),
    ),
    (
        {"loadable_error": _DriverError(1143, "synthetic-private-driver-detail")},
        ("MySQL error 1143", "grant the role SELECT on that table"),
    ),
    (
        {"performance_schema": 0},
        ("performance_schema off", "start the server with performance_schema on"),
    ),
])
def test_startup_check_says_why_the_check_cannot_run_and_the_remedy(
    catalog, expected, caplog, loadable_warnings
) -> None:
    cursor = _FakeCatalog(**catalog)
    with caplog.at_level(logging.DEBUG, logger="sqllens.safety.relations"):
        warning = relations.loadable_function_check_warning(_catalog_connection(cursor))
    assert warning is not None
    assert warning.startswith("row-level security cannot refuse calls to MySQL loadable")
    for text in (*expected, _LOADABLE_TABLE, "Queries still run"):
        assert text in warning
    assert "synthetic-private-driver-detail" not in warning
    # It returns its text and leaves the per-query log state alone.
    assert not caplog.records and not loadable_warnings
    assert cursor.closed


@pytest.mark.parametrize("catalog", [
    {"loadable_error": _DriverError(1146, "synthetic-private-driver-detail")},
    {"loadable_error": _NotADriverError(1142, "synthetic-private-driver-detail")},
    {"loadable_row": None},
    {"loadable_row": (2, None)},
])
def test_startup_check_reports_any_other_failure_without_raising(catalog) -> None:
    cursor = _FakeCatalog(**catalog)
    warning = relations.loadable_function_check_warning(_catalog_connection(cursor))
    assert warning is not None
    assert "could not look up MySQL loadable functions at startup" in warning
    assert "every query that calls a function is refused" in warning
    assert "synthetic-private-driver-detail" not in warning
    assert cursor.closed


def test_startup_check_reports_a_connection_that_gives_no_cursor() -> None:
    connection = Mock()
    connection.cursor.side_effect = _DriverError(2013, "synthetic-private-driver-detail")
    warning = relations.loadable_function_check_warning(connection)
    assert warning is not None and "_DriverError" in warning
    assert "synthetic-private-driver-detail" not in warning


# ─────────────────── function denylist while rules are active ───────────────


class _RecordingRunner:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def run_sql(self, args, context, *, require_base_tables=False):
        self.calls.append(args.sql)


@pytest.mark.parametrize(("dialect", "sql"), [
    ("mysql", "SELECT SLEEP(1) FROM orders"),
    ("mysql", "SELECT `sleep`(1) FROM orders"),
    ("mysql", "SELECT * FROM public_values WHERE id IN (SELECT generate_series(1, 3))"),
    ("mysql", "SELECT SLEEP(1)"),
    ("sqlite", "SELECT load_extension('x')"),
])
async def test_denylisted_function_refused_under_rules_with_read_only_off(dialect, sql) -> None:
    inner = _RecordingRunner()
    guard = RlsGuardRunner(inner, [_RULE], dialect=dialect)
    with pytest.raises(UnsafeSqlError, match="refused by the read-only guard"):
        await guard.run_sql(RunSqlToolArgs(sql=sql), ToolContext.model_construct())
    assert inner.calls == []


async def test_denylist_under_rules_reaches_a_real_read_write_runner(database) -> None:
    with pytest.raises(UnsafeSqlError, match="load_extension"):
        await _guard(database, read_only=False).run_sql(
            RunSqlToolArgs(sql="SELECT load_extension('x') FROM public_values"),
            ToolContext.model_construct(),
        )


async def test_denylisted_function_refused_under_rules_with_read_only_on(database) -> None:
    with pytest.raises(UnsafeSqlError, match="load_extension"):
        await _guard(database).run_sql(
            RunSqlToolArgs(sql="SELECT load_extension('x') FROM public_values"),
            ToolContext.model_construct(),
        )


@pytest.mark.parametrize("read_only", [False, True])
async def test_mysql_denylist_under_rules_refuses_before_a_real_runner(
    monkeypatch, read_only
) -> None:
    server = _mysql_server(monkeypatch)
    with pytest.raises(UnsafeSqlError, match="function 'sleep' is not allowed"):
        await _mysql_guard(read_only=read_only).run_sql(
            RunSqlToolArgs(sql="SELECT sleep(1) FROM public_values"),
            ToolContext.model_construct(),
        )
    assert server.connections == []


async def test_denylist_check_adds_no_select_only_checks() -> None:
    # The rewrite accepts a data-modifying CTE on an unprotected table; the
    # SELECT-only checks would refuse it, the denylist check must not.
    inner = _RecordingRunner()
    guard = RlsGuardRunner(inner, [_RULE], dialect="mysql")
    sql = "WITH d AS (DELETE FROM public_values RETURNING id) SELECT id FROM d"
    await guard.run_sql(RunSqlToolArgs(sql=sql), ToolContext.model_construct())
    assert inner.calls == [sql]


async def test_denylisted_function_not_refused_without_rules() -> None:
    inner = _RecordingRunner()
    guard = RlsGuardRunner(inner, [], dialect="mysql")
    await guard.run_sql(RunSqlToolArgs(sql="SELECT SLEEP(1)"), ToolContext.model_construct())
    assert inner.calls == ["SELECT SLEEP(1)"]


async def test_unexpected_denylist_error_fails_closed(monkeypatch) -> None:
    import sqllens.safety as safety

    def boom(*_a, **_k):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(safety, "assert_no_denied_functions", boom)
    inner = _RecordingRunner()
    guard = RlsGuardRunner(inner, [_RULE], dialect="mysql")
    with pytest.raises(UnsafeSqlError, match="denylist check errored"):
        await guard.run_sql(RunSqlToolArgs(sql="SELECT 1"), ToolContext.model_construct())
    assert inner.calls == []


@pytest.mark.parametrize("sql", [
    "SELECT id FROM all_orders",
    "SELECT id FROM nested_orders",
    'SELECT id FROM "all orders"',
    "WITH q AS (SELECT * FROM all_orders) SELECT id FROM q",
    "SELECT v.id FROM main.all_orders v JOIN public_values p ON v.id=p.id",
    "SELECT id FROM ALL_ORDERS",
    "SELECT (SELECT max(id) FROM all_orders) AS id FROM public_values",
    "SELECT id FROM public_values WHERE id IN (SELECT id FROM all_orders)",
])
async def test_views_blocked_when_rls_is_active_on_sqlite(database, sql) -> None:
    with pytest.raises(RlsError, match="view"):
        await _guard(database).run_sql(RunSqlToolArgs(sql=sql), ToolContext.model_construct())


async def test_base_tables_remain_scoped_and_unprotected_tables_readable_on_sqlite(
    database,
) -> None:
    guard = _guard(database)
    context = ToolContext.model_construct()
    protected = await guard.run_sql(RunSqlToolArgs(sql="SELECT id FROM orders"), context)
    public = await guard.run_sql(RunSqlToolArgs(sql="SELECT id FROM public_values"), context)
    shadow = await guard.run_sql(
        RunSqlToolArgs(sql="WITH orders AS (SELECT 3 AS id) SELECT id FROM orders"), context
    )
    assert protected["id"].tolist() == [1]
    assert public["id"].tolist() == [1, 2]
    assert shadow["id"].tolist() == [3]


@pytest.mark.parametrize(("sql", "expected"), [
    ("SELECT id FROM PUBLIC_VALUES", [1, 2]),
    ("SELECT id FROM public_values WHERE id IN (SELECT id FROM orders)", [1]),
    ("SELECT (SELECT max(id) FROM orders) AS id FROM public_values", [1, 1]),
])
async def test_base_table_subquery_and_case_shapes_pass_on_sqlite(database, sql, expected) -> None:
    result = await _guard(database).run_sql(RunSqlToolArgs(sql=sql), ToolContext.model_construct())
    assert result["id"].tolist() == expected


async def test_view_reads_without_rls_are_unchanged_on_sqlite(database) -> None:
    result = await SqliteRunner(str(database)).run_sql(
        RunSqlToolArgs(sql="SELECT id FROM all_orders"), ToolContext.model_construct()
    )
    assert result["id"].tolist() == [1, 2]


async def test_view_check_is_independent_of_read_only_setting_on_sqlite(database) -> None:
    with pytest.raises(RlsError, match="view"):
        await _guard(database, read_only=False).run_sql(
            RunSqlToolArgs(sql="SELECT * FROM all_orders"), ToolContext.model_construct()
        )


async def test_catalog_results_are_not_cached_between_queries_on_sqlite(database) -> None:
    guard = _guard(database)
    context = ToolContext.model_construct()
    await guard.run_sql(RunSqlToolArgs(sql="SELECT id FROM public_values"), context)
    with sqlite3.connect(database) as conn:
        conn.executescript(
            "DROP TABLE public_values; CREATE VIEW public_values AS SELECT * FROM orders;"
        )
    with pytest.raises(RlsError, match="view"):
        await guard.run_sql(RunSqlToolArgs(sql="SELECT id FROM public_values"), context)
