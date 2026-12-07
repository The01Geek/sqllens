# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""The loadable-function check under row rules, against a real MySQL 8.0+ server.

Needs ``SQLLENS_TEST_MYSQL_URL`` (its host, port and database are used) and
``SQLLENS_TEST_MYSQL_ADMIN_URL``, a user on the same server that can create
users and grant privileges, ``performance_schema`` included; a test fails when
either is missing. The module creates one table and three roles, each with
``SELECT`` on the test database, and drops them afterwards:

- ``reader`` also has ``SELECT`` on ``performance_schema.user_defined_functions``;
- ``restricted`` has nothing more, like most application roles;
- ``column_only`` also has ``SELECT`` on one other column of that table.

No loadable function is installed. The refusal tests call one the server
registers itself (InnoDB, replication and X Plugin register several) and are
refused before the statement runs.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import pymysql
import pytest
from _settings import MYSQL_ADMIN_URL, MYSQL_URL, require_setting

from sqllens.agent.capabilities.sql_runner import RunSqlToolArgs, SqlRunner
from sqllens.agent.core.tool import ToolContext
from sqllens.agent.factory import build_sql_runner
from sqllens.config import RlsRule
from sqllens.rule_sets import (
    RuleSetSelection,
    load_rule_sets,
    reset_rule_set_selection,
    set_rule_set_selection,
)
from sqllens.safety import (
    ReadOnlyGuardRunner,
    RlsError,
    RlsGuardRunner,
    RowCapRunner,
    relations,
)
from sqllens.safety.relations import LOADABLE_CATALOG_DENIED_ERRNOS, verify_base_tables
from sqllens.safety.rule_sets import REDACTED_ROUTINE
from tests.connectors.test_rule_sets_mysql import _chain, _rule_set_toml

pytestmark = pytest.mark.asyncio

_CATALOG = "performance_schema.user_defined_functions"
_SKIPPED = "loadable functions did not run"


@dataclass(frozen=True)
class _Server:
    host: str
    port: int
    database: str
    table: str
    function: str
    """A loadable function the server registers itself, as registered."""
    passwords: dict[str, tuple[str, str]]
    """Role name to its user name and password."""

    def url(self, role: str) -> str:
        user, password = self.passwords[role]
        return f"mysql+pymysql://{user}:{password}@{self.host}:{self.port}/{self.database}"

    def connect(self, role: str) -> Any:
        user, password = self.passwords[role]
        return pymysql.connect(
            host=self.host, port=self.port, user=user, password=password,
            database=self.database, autocommit=True,
        )


@pytest.fixture(scope="module")
def server() -> Iterator[_Server]:
    target = urlparse(require_setting(MYSQL_URL))
    admin_url = urlparse(require_setting(MYSQL_ADMIN_URL))
    host, port = target.hostname or "", target.port or 3306
    database = target.path.lstrip("/")
    suffix = uuid.uuid4().hex[:12]
    table = f"lf_orders_{suffix}"
    passwords = {
        role: (f"lf_{role[:6]}_{suffix}", uuid.uuid4().hex)
        for role in ("reader", "restricted", "column_only")
    }
    extra_grants = {
        "reader": f"GRANT SELECT ON {_CATALOG} TO {{user}}",
        "column_only": f"GRANT SELECT (UDF_TYPE) ON {_CATALOG} TO {{user}}",
    }
    admin = pymysql.connect(
        host=host, port=port, user=unquote(admin_url.username or ""),
        password=unquote(admin_url.password or ""), autocommit=True,
    )
    cursor = admin.cursor()
    try:
        cursor.execute(f"SELECT UDF_NAME FROM {_CATALOG} ORDER BY UDF_NAME LIMIT 1")
        row = cursor.fetchone()
        if row is None:
            pytest.fail(
                "the server registers no loadable function, which the refusal tests need",
                pytrace=False,
            )
        cursor.execute(
            f"CREATE TABLE `{database}`.{table}"
            " (id INT PRIMARY KEY, tenant_id VARCHAR(16), name VARCHAR(20))"
        )
        cursor.execute(
            f"INSERT INTO `{database}`.{table} VALUES (1, 'alpha', 'Ada'), (2, 'beta', 'Bo')"
        )
        for role, (user, password) in passwords.items():
            account = f"'{user}'@'%'"
            cursor.execute(f"CREATE USER {account} IDENTIFIED BY '{password}'")
            cursor.execute(f"GRANT SELECT ON `{database}`.* TO {account}")
            if role in extra_grants:
                cursor.execute(extra_grants[role].format(user=account))
        yield _Server(host, port, database, table, str(row[0]), passwords)
    finally:
        # One statement at a time, so a failed DROP does not skip the rest; a
        # failure then fails the run, because the server is shared.
        failed: list[str] = []
        for statement in [
            *(f"DROP USER IF EXISTS '{user}'@'%'" for user, _ in passwords.values()),
            f"DROP TABLE IF EXISTS `{database}`.{table}",
        ]:
            try:
                cursor.execute(statement)
            except pymysql.err.MySQLError as cleanup_error:
                failed.append(f"{statement}: {type(cleanup_error).__name__} "
                              f"{cleanup_error.args[:1]}")
        admin.close()
        if failed:
            raise RuntimeError(
                "loadable-function fixture cleanup left objects on the server: "
                + "; ".join(failed)
            )


@pytest.fixture(autouse=True)
def first_warning(monkeypatch) -> None:
    """Each test sees the check's first report in this process, logged at WARNING."""
    monkeypatch.setattr(relations, "_loadable_check_warned", set())


@pytest.fixture
def selected() -> Iterator[None]:
    token = set_rule_set_selection(RuleSetSelection("2", "5", 7))
    yield
    reset_rule_set_selection(token)


def _skip_reports(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if _SKIPPED in r.getMessage()]


def _flat_rls(server: _Server, role: str) -> SqlRunner:
    return RlsGuardRunner(
        ReadOnlyGuardRunner(
            RowCapRunner(build_sql_runner(server.url(role)), max_rows=10), dialect="mysql"
        ),
        [RlsRule(table=server.table, column="tenant_id", value="alpha")],
        dialect="mysql",
    )


def _rule_set(server: _Server, role: str, tmp_path: Path) -> SqlRunner:
    path = tmp_path / "rules.toml"
    path.write_text(_rule_set_toml(server.database, {server.table: ("id", "name")}))
    return _chain(server.url(role), load_rule_sets(path, database_url=server.url(role)))


async def _run(runner: SqlRunner, sql: str) -> list[list[Any]]:
    frame = await runner.run_sql(
        RunSqlToolArgs(sql=sql), ToolContext.model_construct(metadata={})
    )
    return frame.values.tolist()


# --- a role that can read the loadable-function list ---------------------------------


async def test_lookup_runs_on_the_server_and_matches_ignoring_case(server, caplog) -> None:
    conn = server.connect("reader")
    try:
        with caplog.at_level(logging.DEBUG, logger="sqllens.safety.relations"):
            verify_base_tables(conn, "SELECT upper('a'), no_such_function_here(1)", dialect="mysql")
            for call in (server.function, server.function.upper(), f"`{server.function}` "):
                with pytest.raises(RlsError, match=f"loadable function '{server.function}'"):
                    verify_base_tables(conn, f"SELECT {call}()", dialect="mysql")
        assert not _skip_reports(caplog)
    finally:
        conn.close()


async def test_flat_rls_refuses_a_loadable_function_call(server, caplog) -> None:
    guard = _flat_rls(server, "reader")
    with caplog.at_level(logging.DEBUG, logger="sqllens.safety.relations"):
        with pytest.raises(RlsError, match=f"loadable function '{server.function}'"):
            await _run(guard, f"SELECT {server.function.upper()}() FROM {server.table}")
        rows = await _run(guard, f"SELECT upper(name) AS name FROM {server.table}")
    assert rows == [["ADA"]]
    assert not _skip_reports(caplog)


async def test_rule_set_mode_refuses_a_loadable_function_call(
    server, tmp_path, selected, caplog
) -> None:
    chain = _rule_set(server, "reader", tmp_path)
    with caplog.at_level(logging.DEBUG, logger="sqllens.safety.relations"):
        with pytest.raises(RlsError) as refusal:
            await _run(chain, f"SELECT {server.function.upper()}() FROM {server.table} t")
        rows = await _run(chain, f"SELECT upper(t.name) AS name FROM {server.table} t")
    assert str(refusal.value) == REDACTED_ROUTINE
    assert sorted(rows) == [["ADA"], ["BO"]]
    assert not _skip_reports(caplog)


# --- roles that may not read it -------------------------------------------------------


@pytest.mark.parametrize(("role", "number"), [("restricted", 1142), ("column_only", 1143)])
async def test_role_without_the_grant_gets_a_classified_error_and_is_allowed(
    server, caplog, role: str, number: int
) -> None:
    conn = server.connect(role)
    try:
        cursor = conn.cursor()
        with pytest.raises(pymysql.err.MySQLError) as denied:
            cursor.execute(f"SELECT UDF_NAME FROM {_CATALOG} LIMIT 1")
        assert denied.value.args[0] == number
        assert number in LOADABLE_CATALOG_DENIED_ERRNOS

        with caplog.at_level(logging.DEBUG, logger="sqllens.safety.relations"):
            verify_base_tables(conn, f"SELECT upper(name) FROM {server.table}", dialect="mysql")
            verify_base_tables(conn, f"SELECT upper(name) FROM {server.table}", dialect="mysql")
        first, second = _skip_reports(caplog)
        assert (first.levelno, second.levelno) == (logging.WARNING, logging.DEBUG)
        assert f"MySQL error {number}" in first.getMessage()
        # The refused lookup leaves the connection usable for the query itself.
        cursor.execute(f"SELECT COUNT(*) FROM {server.table}")
        assert cursor.fetchone() == (2,)
    finally:
        conn.close()


async def test_flat_rls_still_runs_queries_for_a_restricted_role(server, caplog) -> None:
    guard = _flat_rls(server, "restricted")
    with caplog.at_level(logging.WARNING, logger="sqllens.safety.relations"):
        rows = await _run(guard, f"SELECT upper(name) AS name FROM {server.table}")
        await _run(guard, f"SELECT count(*) AS n FROM {server.table}")
    assert rows == [["ADA"]]
    [report] = _skip_reports(caplog)
    assert "MySQL error 1142" in report.getMessage()


async def test_rule_set_mode_still_runs_queries_for_a_restricted_role(
    server, tmp_path, selected, caplog
) -> None:
    chain = _rule_set(server, "restricted", tmp_path)
    with caplog.at_level(logging.WARNING, logger="sqllens.safety.relations"):
        rows = await _run(chain, f"SELECT upper(t.name) AS name FROM {server.table} t")
    assert sorted(rows) == [["ADA"], ["BO"]]
    [report] = _skip_reports(caplog)
    assert "MySQL error 1142" in report.getMessage()


# --- the startup check ------------------------------------------------------------------


def _startup_warnings(server: _Server, role: str, tmp_path: Path) -> list[str]:
    """What ``sqllens serve`` preflight reports for ``role`` with one ``[[rls]]`` rule."""
    from sqllens.config import Config, DatabaseConfig, LLMConfig, MemoryConfig
    from sqllens.preflight import probe_database

    return probe_database(Config(
        database=DatabaseConfig(url=server.url(role)),
        llm=LLMConfig(),
        memory=MemoryConfig(persist_dir=tmp_path / "chroma"),
        rls=[RlsRule(table=server.table, column="tenant_id", value="alpha")],
    ))


async def test_preflight_reports_nothing_for_a_role_with_the_grant(server, tmp_path) -> None:
    assert _startup_warnings(server, "reader", tmp_path) == []


@pytest.mark.parametrize(("role", "number"), [("restricted", 1142), ("column_only", 1143)])
async def test_preflight_passes_with_a_warning_for_a_role_without_the_grant(
    server, tmp_path, role: str, number: int
) -> None:
    [warning] = _startup_warnings(server, role, tmp_path)
    assert "cannot refuse calls to MySQL loadable functions" in warning
    assert f"MySQL error {number}" in warning
    assert "grant the role SELECT on that table" in warning
    # The account name the server's own message would carry is not repeated.
    assert server.passwords[role][0] not in warning
