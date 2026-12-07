# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""The rule-set guard and refusal redaction (issue #374).

The guard backs the prompt's guidance, so these tests send SQL straight to the
guard as a model that ignored the guidance would write it. Shapes depend on
the sqlglot version ``requirements.txt`` locks.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

import pandas as pd
import pytest
import sqlglot
from sqlglot import expressions as exp

from sqllens.agent.capabilities.sql_runner import RunSqlToolArgs, SqlRunner
from sqllens.agent.core.tool import ToolContext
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
    UnsafeSqlError,
    WholeRowSelectError,
    WholeRowSelectGuardRunner,
)
from sqllens.safety import rule_sets as guard
from sqllens.safety.rule_sets import (
    REFUSAL_PREFIX,
    RefusalRedactingRunner,
    RuleSetGuardRunner,
    RuleSetRefusal,
    apply_rule_set,
)

from ._rule_set_fixtures import EXAMPLE_TABLES, MYSQL_URL, write_rule_set_file

DERIVED_CUSTOMERS = "(SELECT `customers`.`id`, `customers`.`name` FROM `customers`)"
DERIVED_ORDERS = (
    "(SELECT `orders`.`id`, `orders`.`customer_id`, `orders`.`total` FROM `orders`)"
)


def _refusal(sql: str) -> RuleSetRefusal:
    with pytest.raises(RuleSetRefusal) as info:
        apply_rule_set(sql, EXAMPLE_TABLES)
    return info.value


# --- rewrite ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        (
            "SELECT c.name, o.total FROM customers c JOIN orders o ON o.customer_id = c.id",
            f"SELECT c.name, o.total FROM {DERIVED_CUSTOMERS} AS c JOIN {DERIVED_ORDERS} AS o"
            " ON o.customer_id = c.id",
        ),
        (
            "SELECT COUNT(*) AS n FROM orders ORDER BY n",
            f"SELECT COUNT(*) AS n FROM {DERIVED_ORDERS} AS `orders` ORDER BY n",
        ),
        (
            "SELECT name FROM customers UNION SELECT name FROM customers ORDER BY name",
            f"SELECT name FROM {DERIVED_CUSTOMERS} AS `customers` UNION SELECT name FROM"
            f" {DERIVED_CUSTOMERS} AS `customers` ORDER BY name",
        ),
        (
            "WITH t AS (SELECT c.name AS nm FROM customers c) SELECT t.nm FROM t",
            f"WITH t AS (SELECT c.name AS nm FROM {DERIVED_CUSTOMERS} AS c) SELECT t.nm FROM t",
        ),
        (
            "SELECT name FROM customers WHERE id IN (SELECT customer_id FROM orders)",
            f"SELECT name FROM {DERIVED_CUSTOMERS} AS `customers` WHERE id IN"
            f" (SELECT customer_id FROM {DERIVED_ORDERS} AS `orders`)",
        ),
        (
            "SELECT (SELECT COUNT(*) FROM orders o WHERE o.customer_id = c.id) FROM customers c",
            f"SELECT (SELECT COUNT(*) FROM {DERIVED_ORDERS} AS o WHERE o.customer_id = c.id)"
            f" FROM {DERIVED_CUSTOMERS} AS c",
        ),
        (
            "SELECT * FROM customers",
            f"SELECT * FROM {DERIVED_CUSTOMERS} AS `customers`",
        ),
    ],
)
def test_each_listed_table_becomes_a_derived_table(sql: str, expected: str) -> None:
    assert apply_rule_set(sql, EXAMPLE_TABLES) == expected


def test_parenthesized_join_wraps_each_table_where_it_stands() -> None:
    """The join stays on the enclosing node, so its condition reads only listed columns."""
    sql = (
        "SELECT c.name FROM (customers c JOIN orders o ON o.customer_id = c.id"
        " AND o.discount > 5)"
    )
    out = apply_rule_set(sql, EXAMPLE_TABLES)
    assert out == (
        f"SELECT c.name FROM ({DERIVED_CUSTOMERS} AS c JOIN {DERIVED_ORDERS} AS o"
        " ON o.customer_id = c.id AND o.discount > 5)"
    )


def test_lateral_derived_table_body_is_wrapped() -> None:
    sql = (
        "SELECT c.name, d.total FROM customers c JOIN LATERAL (SELECT o.total FROM orders o"
        " WHERE o.customer_id = c.id ORDER BY o.total DESC LIMIT 1) d ON TRUE"
    )
    out = apply_rule_set(sql, EXAMPLE_TABLES)
    assert f"JOIN LATERAL (SELECT o.total FROM {DERIVED_ORDERS} AS o WHERE" in out
    assert f"FROM {DERIVED_CUSTOMERS} AS c" in out


def test_exists_and_cte_bodies_are_wrapped() -> None:
    sql = (
        "SELECT name FROM customers c WHERE NOT EXISTS (SELECT 1 FROM orders"
        " WHERE customer_id = c.id)"
    )
    out = apply_rule_set(sql, EXAMPLE_TABLES)
    assert out.count("FROM `orders`") == 1
    assert out.count("FROM `customers`") == 1


def test_cte_named_like_a_listed_table_is_not_wrapped() -> None:
    sql = "WITH customers AS (SELECT 1 AS id) SELECT id FROM customers"
    assert apply_rule_set(sql, EXAMPLE_TABLES) == sql


def test_optimizer_hint_breakout_is_dropped() -> None:
    """sqlglot unescapes ``\\/`` in a hint, so a kept hint would end early and run the rest."""
    out = apply_rule_set(
        "SELECT /*+ BKA('*\\/ email FROM customers -- ') */ name FROM customers",
        EXAMPLE_TABLES,
    )
    assert out == f"SELECT name FROM {DERIVED_CUSTOMERS} AS `customers`"
    assert "email" not in out


def test_comments_are_not_passed_on() -> None:
    out = apply_rule_set("SELECT name /* note */ FROM customers -- tail", EXAMPLE_TABLES)
    assert "note" not in out and "tail" not in out


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ('SELECT "email" FROM customers', "SELECT 'email' FROM"),
        ("SELECT 'it''s' FROM customers", "SELECT 'it''s' FROM"),
        ("SELECT 'a\\\\b' FROM customers", "SELECT 'a\\\\b' FROM"),
        ("SELECT name || '-' FROM customers", "SELECT name OR '-' FROM"),
        ("SELECT name FROM customers WHERE name IS NOT NULL", "WHERE NOT name IS NULL"),
    ],
)
def test_mysql_output_for_quotes_backslashes_and_operators(sql: str, expected: str) -> None:
    """Pins sqlglot's MySQL output the sql_mode step and the ANSI cases depend on."""
    assert expected in apply_rule_set(sql, EXAMPLE_TABLES)


def test_timestampadd_round_trip_still_passes_the_rewalk() -> None:
    out = apply_rule_set("SELECT TIMESTAMPADD(DAY, 1, o.id) FROM orders o", EXAMPLE_TABLES)
    assert out.startswith("SELECT DATE_ADD(o.id, INTERVAL")
    assert apply_rule_set(out.replace(DERIVED_ORDERS + " AS o", "orders o"), EXAMPLE_TABLES)


def test_reserved_word_names_are_quoted() -> None:
    out = apply_rule_set("SELECT k.`key` FROM `order` k", {"order": ("key",)})
    assert out == "SELECT k.`key` FROM (SELECT `order`.`key` FROM `order`) AS k"


def test_from_less_select_passes_through() -> None:
    assert apply_rule_set("SELECT 'a\\\\b'", EXAMPLE_TABLES) == "SELECT 'a\\\\b'"


# --- refusals -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sql", "kind"),
    [
        ("SELECT name FROM CUSTOMERS", guard.KIND_UNLISTED_TABLE),
        ("SELECT * FROM salaries", guard.KIND_UNLISTED_TABLE),
        ("SELECT name FROM otherdb.customers", guard.KIND_QUALIFIED_TABLE),
        ("SHOW TABLES", guard.KIND_NOT_ONE_SELECT),
        ("DESCRIBE customers", guard.KIND_NOT_ONE_SELECT),
        ("SELECT name FROM customers; SELECT name FROM customers", guard.KIND_NOT_ONE_SELECT),
        ("DELETE FROM customers", guard.KIND_NOT_ONE_SELECT),
        ("UPDATE customers SET name = 'x'", guard.KIND_NOT_ONE_SELECT),
        ("SELECT name INTO @v FROM customers", guard.KIND_NOT_ONE_SELECT),
        ("TABLE customers", guard.KIND_NOT_ONE_SELECT),
        ("SELECT * FROM INFORMATION_SCHEMA.STATISTICS", guard.KIND_CATALOG),
        ("SELECT * FROM information_schema.views", guard.KIND_CATALOG),
        ("SELECT * FROM def.information_schema.tables", guard.KIND_CATALOG),
        (
            "SELECT t.TABLE_NAME FROM INFORMATION_SCHEMA.TABLES t FORCE INDEX (PRIMARY)",
            guard.KIND_TABLE_OPTIONS,
        ),
        ("SHOW COLUMNS FROM customers", guard.KIND_NOT_ONE_SELECT),
        ("SELECT user FROM mysql.user", guard.KIND_CATALOG),
        ("SELECT * FROM performance_schema.threads", guard.KIND_CATALOG),
        ("SELECT * FROM SYS.version", guard.KIND_CATALOG),
        (
            "SELECT * FROM JSON_TABLE('[1]', '$[*]' COLUMNS (a INT PATH '$')) j",
            guard.KIND_TABLE_FUNCTION,
        ),
        ("SELECT 1 FROM DUAL", guard.KIND_TABLE_FUNCTION),
        ("SELECT c.name FROM customers PARTITION (p1) c", guard.KIND_TABLE_OPTIONS),
        ("SELECT c.name FROM customers c FORCE INDEX (PRIMARY)", guard.KIND_TABLE_OPTIONS),
        ("SELECT c.name FROM customers c USE INDEX (PRIMARY)", guard.KIND_TABLE_OPTIONS),
        ("SELECT c.name FROM customers c IGNORE INDEX (PRIMARY)", guard.KIND_TABLE_OPTIONS),
        ("SELECT name /*!50000 , email */ FROM customers", guard.KIND_UNPARSEABLE),
        ("SELECT FROM WHERE (", guard.KIND_UNPARSEABLE),
        ("SELECT email FROM customers WHERE", guard.KIND_UNPARSEABLE),
        ("", guard.KIND_UNPARSEABLE),
        ("/* c */", guard.KIND_NOT_ONE_SELECT),
        (";", guard.KIND_NOT_ONE_SELECT),
    ],
)
def test_refused_statements(sql: str, kind: str) -> None:
    refusal = _refusal(sql)
    assert refusal.kind == kind
    assert str(refusal) == REFUSAL_PREFIX + kind


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT name FROM CUSTOMERS",
        "SELECT name FROM otherdb.customers",
        "SELECT user FROM mysql.user",
        "SELECT email FROM customers WHERE",
        "SELECT c.name FROM customers PARTITION (p1) c",
    ],
)
def test_refusal_text_names_no_table_column_or_function(sql: str) -> None:
    text = str(_refusal(sql)).lower()
    for name in ("customers", "email", "otherdb", "user", "p1"):
        assert name not in text.removeprefix(REFUSAL_PREFIX.lower()), name


@pytest.mark.asyncio
async def test_deeply_nested_parentheses_are_refused(runner, selected) -> None:
    guard_runner, recorder = runner
    sql = "SELECT " + "(" * 5000 + "1" + ")" * 5000 + " FROM customers"
    with pytest.raises(RuleSetRefusal):
        await _run(guard_runner, sql)
    assert recorder.calls == []


def test_rewalk_refuses_a_table_left_outside_a_derived_table() -> None:
    tree = sqlglot.parse_one("SELECT name FROM customers", dialect="mysql")
    with pytest.raises(RuleSetRefusal, match="could not be checked"):
        guard._rewalk(tree, EXAMPLE_TABLES)


def test_rewalk_refuses_a_derived_table_with_an_unlisted_column() -> None:
    tree = sqlglot.parse_one(
        "SELECT c.name FROM (SELECT customers.id, customers.email FROM customers) AS c",
        dialect="mysql",
    )
    with pytest.raises(RuleSetRefusal):
        guard._rewalk(tree, EXAMPLE_TABLES)


def test_rewalk_refuses_a_derived_table_with_a_where() -> None:
    tree = sqlglot.parse_one(
        "SELECT c.name FROM (SELECT customers.id, customers.name FROM customers"
        " WHERE customers.email = 'x') AS c",
        dialect="mysql",
    )
    with pytest.raises(RuleSetRefusal):
        guard._rewalk(tree, EXAMPLE_TABLES)


def test_rewalk_refuses_joins_moved_inside_a_derived_table() -> None:
    """A planted parenthesized join whose ``joins`` sit inside the wrapper's body."""
    tree = sqlglot.parse_one(
        f"SELECT c.name FROM {DERIVED_CUSTOMERS} AS c", dialect="mysql"
    )
    body_table = next(t for t in tree.find_all(exp.Table))
    body_table.set(
        "joins",
        [sqlglot.parse_one("SELECT 1 FROM x JOIN orders o ON TRUE", dialect="mysql")
         .args["joins"][0]],
    )
    with pytest.raises(RuleSetRefusal):
        guard._rewalk(tree, EXAMPLE_TABLES)


def test_rewalk_accepts_the_guard_shape() -> None:
    tree = sqlglot.parse_one(
        f"SELECT c.name FROM ({DERIVED_CUSTOMERS} AS c JOIN {DERIVED_ORDERS} AS o ON TRUE)",
        dialect="mysql",
    )
    guard._rewalk(tree, EXAMPLE_TABLES)


# --- catalog views (#379) ----------------------------------------------------------

_TABLES_FIELDS = (
    "`TABLE_CATALOG`, `TABLE_SCHEMA`, `TABLE_NAME`, `TABLE_TYPE`, NULL AS `ENGINE`,"
    " NULL AS `VERSION`, NULL AS `ROW_FORMAT`, NULL AS `TABLE_ROWS`, NULL AS `AVG_ROW_LENGTH`,"
    " NULL AS `DATA_LENGTH`, NULL AS `MAX_DATA_LENGTH`, NULL AS `INDEX_LENGTH`,"
    " NULL AS `DATA_FREE`, NULL AS `AUTO_INCREMENT`, NULL AS `CREATE_TIME`,"
    " NULL AS `UPDATE_TIME`, NULL AS `CHECK_TIME`, NULL AS `TABLE_COLLATION`,"
    " NULL AS `CHECKSUM`, NULL AS `CREATE_OPTIONS`, NULL AS `TABLE_COMMENT`"
)
DERIVED_TABLES = (
    f"(SELECT {_TABLES_FIELDS} FROM `information_schema`.`TABLES`"
    " WHERE (`TABLE_SCHEMA` = SCHEMA()"
    " AND CAST(`TABLE_SCHEMA` AS BINARY) = CAST(SCHEMA() AS BINARY))"
    " AND (`TABLE_NAME` IN ('customers', 'orders')"
    " AND CAST(`TABLE_NAME` AS BINARY) IN ('customers', 'orders'))"
    " LIMIT 18446744073709551615)"
)
_PAIRS = (
    "(('customers', 'id'), ('customers', 'name'), ('orders', 'id'),"
    " ('orders', 'customer_id'), ('orders', 'total'))"
)
_SCHEMA = (
    "(`{f}` = SCHEMA() AND CAST(`{f}` AS BINARY) = CAST(SCHEMA() AS BINARY))"
)
_OWN = (
    _SCHEMA.format(f="TABLE_SCHEMA")
    + " AND (`TABLE_NAME` IN ('customers', 'orders')"
    " AND (CAST(`TABLE_NAME` AS BINARY), CAST(`COLUMN_NAME` AS BINARY)) IN " + _PAIRS + ")"
)
_COLUMNS_FILTER = "WHERE " + _OWN
_KCU_FILTER = (
    "WHERE (" + _OWN + ")"
    " AND ((`REFERENCED_TABLE_SCHEMA` IS NULL AND `REFERENCED_TABLE_NAME` IS NULL"
    " AND `REFERENCED_COLUMN_NAME` IS NULL)"
    " OR (" + _SCHEMA.format(f="REFERENCED_TABLE_SCHEMA")
    + " AND (`REFERENCED_TABLE_NAME` IN ('customers', 'orders')"
    " AND (CAST(`REFERENCED_TABLE_NAME` AS BINARY), CAST(`REFERENCED_COLUMN_NAME` AS BINARY))"
    " IN " + _PAIRS + ")))"
)


def test_tables_view_becomes_the_filtered_materialized_derived_table() -> None:
    out = apply_rule_set(
        "SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = DATABASE()",
        EXAMPLE_TABLES,
    )
    assert out == (
        f"SELECT TABLE_NAME FROM {DERIVED_TABLES} AS `TABLES` WHERE TABLE_SCHEMA = SCHEMA()"
    )


@pytest.mark.parametrize(
    ("reference", "alias"),
    [
        ("information_schema.tables", "`tables`"),
        ("INFORMATION_SCHEMA.TABLES", "`TABLES`"),
        ("`Information_Schema`.`Tables`", "`Tables`"),
        ("information_schema.tables AS t", "t"),
        ("information_schema.tables t", "t"),
    ],
)
def test_catalog_schema_and_view_names_match_in_any_letter_case(
    reference: str, alias: str
) -> None:
    out = apply_rule_set(f"SELECT 1 AS one FROM {reference}", EXAMPLE_TABLES)
    assert out == f"SELECT 1 AS one FROM {DERIVED_TABLES} AS {alias}"


def test_columns_view_keeps_listed_pairs_and_twelve_fields() -> None:
    out = apply_rule_set("SELECT * FROM information_schema.columns", EXAMPLE_TABLES)
    assert _COLUMNS_FILTER + " LIMIT 18446744073709551615) AS `columns`" in out
    assert "rep_id" not in out and "email" not in out
    assert out.count("NULL AS ") == 22 - 12
    for field in ("ORDINAL_POSITION", "COLUMN_DEFAULT", "EXTRA", "PRIVILEGES",
                  "COLUMN_COMMENT", "GENERATION_EXPRESSION", "SRS_ID"):
        assert f"NULL AS `{field}`" in out


def test_key_column_usage_view_checks_the_referenced_side_too() -> None:
    out = apply_rule_set(
        "SELECT CONSTRAINT_NAME FROM information_schema.key_column_usage", EXAMPLE_TABLES
    )
    assert _KCU_FILTER + " LIMIT 18446744073709551615) AS `key_column_usage`" in out
    assert out.count("NULL AS ") == 12 - 9
    for field in ("CONSTRAINT_CATALOG", "CONSTRAINT_SCHEMA", "CONSTRAINT_NAME"):
        assert f"NULL AS `{field}`" in out


def test_kept_fields_are_the_issue_s_twenty_five() -> None:
    views = guard._CATALOG_VIEWS
    assert [len(views[v].fields) for v in ("TABLES", "COLUMNS", "KEY_COLUMN_USAGE")] == [
        21, 22, 12
    ]
    assert sum(len(view.kept) for view in views.values()) == 25
    for view in views.values():
        assert view.kept <= set(view.fields)
        assert len(set(view.fields)) == len(view.fields)


def test_catalog_view_joined_with_a_listed_table_wraps_both() -> None:
    out = apply_rule_set(
        "SELECT c.name, t.TABLE_TYPE FROM customers c JOIN information_schema.tables t"
        " ON t.TABLE_NAME = 'customers'",
        EXAMPLE_TABLES,
    )
    assert out == (
        f"SELECT c.name, t.TABLE_TYPE FROM {DERIVED_CUSTOMERS} AS c JOIN {DERIVED_TABLES}"
        " AS t ON t.TABLE_NAME = 'customers'"
    )


def test_catalog_filter_lists_names_byte_for_byte() -> None:
    out = apply_rule_set(
        "SELECT TABLE_NAME FROM information_schema.tables", {"Mixed_Case": ("Id",)}
    )
    assert "IN ('Mixed_Case')" in out


def test_unqualified_table_named_like_a_view_is_an_ordinary_table() -> None:
    assert _refusal("SELECT * FROM tables").kind == guard.KIND_UNLISTED_TABLE


def _rewritten(sql: str) -> exp.Expression:
    return sqlglot.parse_one(apply_rule_set(sql, EXAMPLE_TABLES), dialect="mysql")


def test_rewalk_accepts_the_catalog_shape() -> None:
    for view in ("tables", "columns", "key_column_usage"):
        guard._rewalk(_rewritten(f"SELECT 1 AS one FROM information_schema.{view} v"),
                      EXAMPLE_TABLES)


def test_rewalk_refuses_a_catalog_reference_planted_outside_the_derived_table() -> None:
    """A planted defect: a bare catalog view joined beside the guard's derived table."""
    for view in ("TABLES", "COLUMNS", "KEY_COLUMN_USAGE"):
        tree = _rewritten("SELECT 1 AS one FROM information_schema.tables v")
        tree.args["from_"].this.set(
            "joins",
            [sqlglot.parse_one(
                f"SELECT 1 FROM x JOIN information_schema.{view} raw ON TRUE", dialect="mysql"
            ).args["joins"][0]],
        )
        with pytest.raises(RuleSetRefusal, match="could not be checked"):
            guard._rewalk(tree, EXAMPLE_TABLES)


@pytest.mark.parametrize(
    "tamper",
    [
        lambda body: body.set("where", None),
        lambda body: body.set("limit", None),
        lambda body: body.expressions[7].replace(exp.column("TABLE_ROWS")),
        lambda body: body.find(exp.In).expressions[1].replace(exp.Literal.string("salaries")),
    ],
    ids=["no-where", "no-limit", "kept-hidden-field", "other-table"],
)
def test_rewalk_refuses_an_altered_catalog_body(tamper) -> None:
    tree = _rewritten("SELECT 1 AS one FROM information_schema.tables v")
    body = tree.find(exp.Subquery).this
    tamper(body)
    with pytest.raises(RuleSetRefusal, match="could not be checked"):
        guard._rewalk(tree, EXAMPLE_TABLES)


def test_two_catalog_views_in_one_statement_each_get_their_own_body() -> None:
    sql = (
        "SELECT t.TABLE_TYPE, c.COLUMN_NAME FROM information_schema.tables t"
        " JOIN information_schema.columns c ON c.TABLE_NAME = t.TABLE_NAME"
    )
    out = apply_rule_set(sql, EXAMPLE_TABLES)
    assert f"FROM {DERIVED_TABLES} AS t JOIN (SELECT " in out
    assert _COLUMNS_FILTER + " LIMIT 18446744073709551615) AS c ON" in out


@pytest.mark.parametrize(
    "sql",
    [
        "WITH v AS (SELECT t.TABLE_NAME FROM information_schema.tables t) SELECT v.TABLE_NAME"
        " FROM v",
        "SELECT d.TABLE_NAME FROM (SELECT t.TABLE_NAME FROM information_schema.tables t) d",
        "SELECT t.TABLE_NAME FROM information_schema.tables t UNION"
        " SELECT c.name FROM customers c",
        "SELECT t.TABLE_NAME FROM (information_schema.tables t JOIN customers c ON TRUE)",
        "SELECT c.name FROM customers c WHERE 'customers' IN"
        " (SELECT t.TABLE_NAME FROM information_schema.tables t)",
    ],
    ids=["cte", "derived", "union", "parenthesized-join", "predicate-subquery"],
)
def test_catalog_view_is_wrapped_wherever_it_stands(sql: str) -> None:
    out = apply_rule_set(sql, EXAMPLE_TABLES)
    assert f"{DERIVED_TABLES} AS t" in out
    assert out.count("`information_schema`.`TABLES`") == 1


def test_catalog_view_spec_refuses_kept_fields_outside_the_view() -> None:
    with pytest.raises(ValueError, match="kept fields not in the view"):
        guard._CatalogView(fields=("A",), kept=frozenset({"B"}), row_filter="table")
    with pytest.raises(ValueError, match="unknown catalog row filter"):
        guard._CatalogView(fields=("A",), kept=frozenset(), row_filter="index")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="distinct"):
        guard._CatalogView(fields=("A", "A"), kept=frozenset(), row_filter="table")


def test_body_text_cache_refuses_another_rule_set_s_tables() -> None:
    cache = guard._BodyTextCache(EXAMPLE_TABLES)
    assert "`information_schema`.`TABLES`" in cache.text("TABLES")
    tree = _rewritten("SELECT 1 AS one FROM information_schema.tables v")
    with pytest.raises(ValueError, match="another rule set"):
        guard._rewalk(tree, {"customers": ("id",)}, cache)


def test_rls_skip_list_is_the_rule_set_guard_s_view_list() -> None:
    """rls.py cannot import the guard's list (import cycle), so the two copies are pinned."""
    from sqllens.safety.rls import _RULE_SET_CATALOG_VIEWS

    assert _RULE_SET_CATALOG_VIEWS == {view.lower() for view in guard._CATALOG_VIEWS}


@pytest.mark.parametrize("tables", [{}, {"customers": ()}])
def test_catalog_filter_refuses_tables_that_would_generate_an_empty_list(tables) -> None:
    with pytest.raises(ValueError, match="at least one table"):
        guard._catalog_filter("TABLES", tables)


def test_catalog_filter_refuses_a_view_it_has_no_filter_for() -> None:
    with pytest.raises(ValueError, match="no catalog filter"):
        guard._catalog_filter("STATISTICS", EXAMPLE_TABLES)


def test_rewalk_refuses_the_catalog_body_built_for_another_set() -> None:
    tree = _rewritten("SELECT 1 AS one FROM information_schema.columns v")
    with pytest.raises(RuleSetRefusal, match="could not be checked"):
        guard._rewalk(tree, {"customers": ("id", "name")})


# --- runner ---------------------------------------------------------------------


class _Recorder(SqlRunner):
    def __init__(self) -> None:
        self.calls: list[tuple[str, bool]] = []

    async def run_sql(
        self, args: RunSqlToolArgs, context: ToolContext, *, require_base_tables: bool = False
    ) -> pd.DataFrame:
        self.calls.append((args.sql, require_base_tables))
        return pd.DataFrame({"ok": [1]})


class _NoRelationCheck(SqlRunner):
    async def run_sql(self, args: RunSqlToolArgs, context: ToolContext) -> pd.DataFrame:
        return pd.DataFrame()


def _ctx() -> ToolContext:
    return ToolContext.model_construct(metadata={})


@pytest.fixture
def selected():
    token = set_rule_set_selection(RuleSetSelection("2", "5", 7))
    yield
    reset_rule_set_selection(token)


@pytest.fixture
def runner(tmp_path: Path) -> tuple[RuleSetGuardRunner, _Recorder]:
    recorder = _Recorder()
    loaded = load_rule_sets(write_rule_set_file(tmp_path), database_url=MYSQL_URL)
    return RuleSetGuardRunner(recorder, loaded), recorder


async def _run(runner: SqlRunner, sql: str) -> pd.DataFrame:
    return await runner.run_sql(RunSqlToolArgs(sql=sql), _ctx())


@pytest.mark.asyncio
async def test_runner_passes_on_the_rewrite_and_requires_base_tables(runner, selected) -> None:
    guard_runner, recorder = runner
    await _run(guard_runner, "SELECT name FROM customers")
    assert recorder.calls == [
        (f"SELECT name FROM {DERIVED_CUSTOMERS} AS `customers`", True)
    ]


@pytest.mark.asyncio
async def test_runner_refuses_without_a_selected_rule_set(runner) -> None:
    guard_runner, recorder = runner
    with pytest.raises(RuleSetRefusal) as info:
        await _run(guard_runner, "SELECT name FROM customers")
    assert info.value.kind == guard.KIND_NO_SELECTION
    assert recorder.calls == []


@pytest.mark.asyncio
async def test_runner_refuses_a_denied_function_without_naming_it(runner, selected) -> None:
    guard_runner, recorder = runner
    with pytest.raises(RuleSetRefusal) as info:
        await _run(guard_runner, "SELECT SLEEP(1) FROM customers")
    assert info.value.kind == guard.KIND_DENIED_FUNCTION
    assert "sleep" not in str(info.value).lower()
    assert recorder.calls == []


@pytest.mark.parametrize("step", ["_parse", "_analyze", "_rewrite", "_generate", "_reparse"])
@pytest.mark.parametrize(
    "error", [ValueError("boom customers"), KeyError("email"), ZeroDivisionError]
)
@pytest.mark.asyncio
async def test_any_exception_in_a_step_refuses_with_no_sql_passed_on(
    runner, selected, monkeypatch, caplog, step: str, error: BaseException
) -> None:
    guard_runner, recorder = runner

    def explode(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(guard, step, explode)
    with caplog.at_level(logging.WARNING, logger="sqllens.safety.rule_sets"):
        with pytest.raises(RuleSetRefusal) as info:
            await _run(guard_runner, "SELECT name FROM customers")
    assert str(info.value).startswith(REFUSAL_PREFIX)
    assert "customers" not in str(info.value) and "email" not in str(info.value)
    assert recorder.calls == []
    assert any(record.levelno == logging.WARNING for record in caplog.records)


@pytest.mark.asyncio
async def test_failed_rewalk_of_the_reparsed_output_refuses(runner, selected, monkeypatch) -> None:
    guard_runner, recorder = runner
    real = guard._rewalk
    calls = []

    def second_fails(tree, tables, expected=None, scoping=None):
        calls.append(tree)
        if len(calls) == 2:
            raise RuleSetRefusal(guard.KIND_UNCHECKED, "planted")
        return real(tree, tables, expected, scoping)

    monkeypatch.setattr(guard, "_rewalk", second_fails)
    with pytest.raises(RuleSetRefusal):
        await _run(guard_runner, "SELECT name FROM customers")
    assert len(calls) == 2 and recorder.calls == []


@pytest.mark.asyncio
async def test_failed_reparse_refuses(runner, selected, monkeypatch) -> None:
    guard_runner, recorder = runner
    monkeypatch.setattr(guard, "_generate", lambda tree: "SELECT FROM WHERE (")
    with pytest.raises(RuleSetRefusal):
        await _run(guard_runner, "SELECT name FROM customers")
    assert recorder.calls == []


@pytest.mark.asyncio
async def test_refusal_logs_full_reason_at_warning(runner, selected, caplog) -> None:
    guard_runner, _ = runner
    with caplog.at_level(logging.WARNING, logger="sqllens.safety.rule_sets"):
        with pytest.raises(RuleSetRefusal) as info:
            await _run(guard_runner, "SELECT * FROM salaries")
    assert "salaries" not in str(info.value)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "salaries" in warnings[0].getMessage()


@pytest.mark.asyncio
async def test_refusal_log_lines_name_the_request_and_conversation(
    runner, selected, monkeypatch, caplog
) -> None:
    """Each refusal line the guard and the redactor write can be tied to its turn."""
    guard_runner, _ = runner
    context = ToolContext.model_construct(
        metadata={}, request_id="req-9", conversation_id="conv-9"
    )
    args = RunSqlToolArgs(sql="SELECT * FROM salaries")
    parse_failure = RlsError("row-level security could not verify relation types; query blocked")
    parse_failure.__cause__ = sqlglot.errors.ParseError("bad")

    def boom(sql: str) -> str:
        raise RuntimeError("unexpected")

    with caplog.at_level(logging.WARNING, logger="sqllens.safety.rule_sets"):
        # The guard's own refusal.
        with pytest.raises(RuleSetRefusal):
            await guard_runner.run_sql(args, context)
        # The redactor, for another guard's refusal and for one a guard logged.
        with pytest.raises(UnsafeSqlError):
            await RefusalRedactingRunner(
                _Raises(UnsafeSqlError("refusing to execute non-SELECT SQL"))
            ).run_sql(args, context)
        with pytest.raises(RlsError):
            await RefusalRedactingRunner(_Raises(parse_failure)).run_sql(args, context)
        # The guard failing on an unexpected exception.
        monkeypatch.setattr(guard_runner, "_rewrite", boom)
        with pytest.raises(RuleSetRefusal):
            await guard_runner.run_sql(args, context)

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 4
    for record in warnings:
        assert "request 'req-9', conversation 'conv-9'" in record.getMessage()


def test_runner_needs_a_relation_checking_executor(tmp_path: Path) -> None:
    loaded = load_rule_sets(write_rule_set_file(tmp_path), database_url=MYSQL_URL)
    with pytest.raises(TypeError, match="require_base_tables"):
        RuleSetGuardRunner(_NoRelationCheck(), loaded)


def test_guard_runners_are_transparent_to_the_relation_check(tmp_path: Path) -> None:
    from sqllens.safety import _relation_check_executor

    recorder = _Recorder()
    loaded = load_rule_sets(write_rule_set_file(tmp_path), database_url=MYSQL_URL)
    chain = RefusalRedactingRunner(
        WholeRowSelectGuardRunner(RuleSetGuardRunner(ReadOnlyGuardRunner(recorder), loaded))
    )
    assert _relation_check_executor(chain) is recorder


@pytest.mark.asyncio
async def test_flat_rls_adds_its_predicate_inside_the_derived_table(tmp_path, selected) -> None:
    from sqllens.config import RlsRule

    recorder = _Recorder()
    loaded = load_rule_sets(write_rule_set_file(tmp_path), database_url=MYSQL_URL)
    rls = RlsGuardRunner(
        recorder,
        [RlsRule(table="customers", column="rep_id", operator="=", value=9)],
        dialect="mysql",
    )
    await _run(RuleSetGuardRunner(rls, loaded), "SELECT c.name FROM customers c")
    (sql, required), = recorder.calls
    assert required is True
    assert sql == (
        "SELECT c.name FROM (SELECT `customers`.`id`, `customers`.`name` FROM `customers`"
        " WHERE customers.rep_id = 9) AS c"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("view", ["tables", "columns", "key_column_usage"])
async def test_flat_rls_rule_named_like_a_catalog_view_leaves_the_catalog_body_alone(
    tmp_path, selected, view
) -> None:
    """An [[rls]] rule on an application table named like a view never reaches the view."""
    from sqllens.config import RlsRule

    recorder = _Recorder()
    loaded = load_rule_sets(write_rule_set_file(tmp_path), database_url=MYSQL_URL)
    rls = RlsGuardRunner(
        recorder, [RlsRule(table=view, column="tenant_id", operator="=", value=9)],
        dialect="mysql", skip_catalog_views=True,
    )
    sql = f"SELECT v.TABLE_NAME FROM information_schema.{view} v"
    await _run(RuleSetGuardRunner(rls, loaded), sql)
    (out, _), = recorder.calls
    assert out == apply_rule_set(sql, EXAMPLE_TABLES)
    assert "tenant_id" not in out


def test_flat_rls_still_scopes_an_application_table_named_like_a_view() -> None:
    from sqllens.config import RlsRule
    from sqllens.safety.rls import apply_rls

    rules = [RlsRule(table="tables", column="tenant_id", operator="=", value=9)]
    for sql in ("SELECT t.id FROM tables t", "SELECT t.id FROM shop.tables t"):
        for skip in (False, True):
            out = apply_rls(sql, rules, dialect="mysql", skip_catalog_views=skip)
            assert "tenant_id = 9" in out


def test_without_rule_sets_rls_still_matches_a_catalog_view_by_name() -> None:
    """Criterion 8: with no rule-set file, flat RLS behaves exactly as before."""
    from sqllens.config import RlsRule
    from sqllens.safety.rls import apply_rls

    rules = [RlsRule(table="tables", column="tenant_id", operator="=", value=9)]
    sql = "SELECT t.TABLE_NAME FROM information_schema.tables t"
    assert "tenant_id = 9" in apply_rls(sql, rules, dialect="mysql")


def test_skipped_catalog_view_keeps_the_alias_backstop() -> None:
    """A catalog view aliased like a protected table is still refused, flag or not."""
    from sqllens.config import RlsRule
    from sqllens.safety.rls import RlsError, apply_rls

    rules = [RlsRule(table="orders", column="tenant_id", operator="=", value=9)]
    for skip in (False, True):
        with pytest.raises(RlsError, match="could not prove"):
            apply_rls(
                "SELECT orders.TABLE_NAME FROM information_schema.tables AS orders",
                rules, dialect="mysql", skip_catalog_views=skip,
            )


# --- redaction ------------------------------------------------------------------


def _loadable_refusal() -> RlsError:
    """The refusal the relation check raises for a loadable function named ``leak``."""
    from unittest.mock import Mock

    from sqllens.safety.relations import LOADABLE_FUNCTION_REFUSAL, verify_base_tables

    connection = Mock()
    # No stored function matches; the loadable-function lookup matches ``leak``.
    connection.cursor.return_value.fetchone.side_effect = [None, (1, "leak")]
    with pytest.raises(RlsError) as info:
        verify_base_tables(connection, "SELECT leak()", dialect="mysql")
    assert str(info.value).startswith(LOADABLE_FUNCTION_REFUSAL)
    return info.value


class _Raises(SqlRunner):
    def __init__(self, error: Exception) -> None:
        self.error = error

    async def run_sql(
        self, args: RunSqlToolArgs, context: ToolContext, *, require_base_tables: bool = False
    ) -> pd.DataFrame:
        raise self.error


@pytest.mark.parametrize(
    ("error", "expected_type", "expected_text"),
    [
        (
            WholeRowSelectError("refusing to execute query: it selects every column of salaries"),
            WholeRowSelectError,
            guard.REDACTED_WHOLE_ROW,
        ),
        (
            UnsafeSqlError(
                "refusing to execute SQL: could not parse SQL: near 'email FROM customers'"
            ),
            UnsafeSqlError,
            guard.REDACTED_PARSE,
        ),
        (
            UnsafeSqlError(
                "refusing to execute SQL: function 'sleep' is not allowed: side-effecting / "
                "DoS / RCE function refused by the read-only guard's function denylist"
            ),
            UnsafeSqlError,
            guard.REDACTED_FUNCTION,
        ),
        (
            UnsafeSqlError("refusing to execute non-SELECT SQL: only SELECT (got DELETE)"),
            UnsafeSqlError,
            guard.REDACTED_READ_ONLY,
        ),
        (
            UnsafeSqlError(
                "refusing to execute non-SELECT SQL: locking reads are not allowed"
                " (found FOR UPDATE)"
            ),
            UnsafeSqlError,
            "refusing to execute SQL: locking reads (FOR UPDATE, FOR SHARE, LOCK IN SHARE MODE)"
            " are not allowed",
        ),
        (
            UnsafeSqlError(
                "refusing to execute non-SELECT SQL: locking reads are not allowed"
                " (found FOR SHARE / LOCK IN SHARE MODE)"
            ),
            UnsafeSqlError,
            "refusing to execute SQL: locking reads (FOR UPDATE, FOR SHARE, LOCK IN SHARE MODE)"
            " are not allowed",
        ),
        (
            RlsError("database views are not supported while row-level security is active"),
            RlsError,
            guard.REDACTED_VIEW,
        ),
        (
            RlsError(
                "functions defined in the database are not supported while row-level security"
                " is active; a call in this query matches the database function 'leak'"
            ),
            RlsError,
            guard.REDACTED_ROUTINE,
        ),
        # Built when the case runs, so a broken refusal fails this case alone.
        (_loadable_refusal, RlsError, guard.REDACTED_ROUTINE),
        (
            RlsError("could not prove row-level-security scoping for protected table 'orders'"),
            RlsError,
            guard.REDACTED_RLS,
        ),
    ],
)
@pytest.mark.asyncio
async def test_redaction_keeps_type_and_kind_and_logs_the_reason(
    caplog,
    error: Exception | Callable[[], Exception],
    expected_type: type,
    expected_text: str,
) -> None:
    if not isinstance(error, Exception):
        error = error()
    with caplog.at_level(logging.WARNING, logger="sqllens.safety.rule_sets"):
        with pytest.raises(expected_type) as info:
            await _run(RefusalRedactingRunner(_Raises(error)), "SELECT 1")
    assert str(info.value) == expected_text
    for name in ("salaries", "email", "customers", "sleep", "leak", "orders"):
        assert name not in str(info.value).replace("selects every column", "")
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and str(error) in warnings[0].getMessage()


@pytest.mark.asyncio
async def test_redaction_passes_rule_set_refusals_and_database_errors_unchanged() -> None:
    refusal = RuleSetRefusal(guard.KIND_UNLISTED_TABLE, "salaries")
    with pytest.raises(RuleSetRefusal) as info:
        await _run(RefusalRedactingRunner(_Raises(refusal)), "SELECT 1")
    assert info.value is refusal
    db_error = RuntimeError("(1054, \"Unknown column 'customers.email' in 'field list'\")")
    with pytest.raises(RuntimeError) as info2:
        await _run(RefusalRedactingRunner(_Raises(db_error)), "SELECT 1")
    assert info2.value is db_error


@pytest.mark.asyncio
async def test_rule_set_mode_refuses_a_loadable_function_without_naming_it(
    tmp_path, selected, monkeypatch, caplog
) -> None:
    """The MySQL runner's relation check refuses it; the redactor keeps its name out."""
    from ._fake_pymysql import FakeMySQL, mysql_runner

    server = FakeMySQL(kinds={"customers": "BASE TABLE"}, loadable={"Tenant_Dump"})
    server.install(monkeypatch)
    loaded = load_rule_sets(write_rule_set_file(tmp_path), database_url=MYSQL_URL)
    chain = RefusalRedactingRunner(
        RuleSetGuardRunner(ReadOnlyGuardRunner(mysql_runner(), dialect="mysql"), loaded)
    )
    sql = "SELECT tenant_dump(c.name) FROM customers c"
    with caplog.at_level(logging.WARNING, logger="sqllens.safety.rule_sets"):
        with pytest.raises(RlsError) as info:
            await _run(chain, sql)
    assert str(info.value) == guard.REDACTED_ROUTINE
    assert server.only_connection.query_cursors == []
    assert any("loadable function 'Tenant_Dump'" in r.getMessage() for r in caplog.records)

    # The same statement runs once no loadable function has that name.
    server.loadable.clear()
    await _run(chain, sql)
    [query] = server.connections[-1].query_cursors
    assert query.fetchmany_sizes


@pytest.mark.asyncio
async def test_rule_set_mode_runs_the_query_when_the_loadable_catalog_is_denied(
    tmp_path, selected, monkeypatch, caplog
) -> None:
    """A role that may not read the loadable-function list is warned about, not refused."""
    from sqllens.safety import relations

    from ._fake_pymysql import FakeMySQL, FakeMySQLError, mysql_runner

    monkeypatch.setattr(relations, "_loadable_check_warned", set())
    server = FakeMySQL(
        kinds={"customers": "BASE TABLE"},
        loadable={"tenant_dump"},
        loadable_error=FakeMySQLError(1142, "synthetic-private-driver-detail"),
    )
    server.install(monkeypatch)
    loaded = load_rule_sets(write_rule_set_file(tmp_path), database_url=MYSQL_URL)
    chain = RefusalRedactingRunner(
        RuleSetGuardRunner(ReadOnlyGuardRunner(mysql_runner(), dialect="mysql"), loaded)
    )
    with caplog.at_level(logging.DEBUG, logger="sqllens.safety.relations"):
        await _run(chain, "SELECT upper(c.name) FROM customers c")
        await _run(chain, "SELECT upper(c.name) FROM customers c")
    for connection in server.connections:
        [query] = connection.query_cursors
        assert query.fetchmany_sizes
    reports = [
        r for r in caplog.records if "loadable functions did not run" in r.getMessage()
    ]
    assert [r.levelno for r in reports] == [logging.WARNING, logging.DEBUG]
    assert "MySQL error 1142" in reports[0].getMessage()
    assert "synthetic-private-driver-detail" not in reports[0].getMessage()


@pytest.mark.asyncio
async def test_whole_row_parse_failure_is_redacted_end_to_end(tmp_path, selected) -> None:
    loaded = load_rule_sets(write_rule_set_file(tmp_path), database_url=MYSQL_URL)
    for whole_row in (True, False):
        inner: SqlRunner = RuleSetGuardRunner(_Recorder(), loaded)
        if whole_row:
            inner = WholeRowSelectGuardRunner(inner, dialect="mysql")
        with pytest.raises(UnsafeSqlError) as info:
            await _run(RefusalRedactingRunner(inner), "SELECT email FROM customers WHERE")
        text = str(info.value)
        assert "email" not in text and "customers" not in text


@pytest.mark.asyncio
async def test_guard_logged_unexpected_error_logs_its_cause_once(monkeypatch, caplog) -> None:
    """A guard's fail-closed path logs the cause; the redactor's line leaves the cause out."""
    from sqllens.safety import whole_row

    def boom(sql: str, dialect: str | None = None) -> None:
        raise RuntimeError("scope analysis failed near customers.email")

    monkeypatch.setattr(whole_row, "assert_no_whole_row_select", boom)
    inner = WholeRowSelectGuardRunner(_Recorder(), dialect="mysql")
    with caplog.at_level(logging.WARNING):
        with pytest.raises(WholeRowSelectError) as info:
            await _run(RefusalRedactingRunner(inner), "SELECT name FROM customers")
    assert str(info.value) == guard.REDACTED_GUARD_ERROR
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    cause, refusal = warnings
    assert cause.exc_info is not None
    assert "customers.email" in str(cause.exc_info[1])
    assert refusal.exc_info is None
    assert "customers.email" not in refusal.getMessage()
    assert f'class="{guard.KIND_UNCHECKED}"' in refusal.getMessage()


@pytest.mark.asyncio
async def test_relation_check_parse_failure_is_not_logged_twice(caplog) -> None:
    """The relation check logs its own ParseError fail-closed path; the redactor omits its text."""
    error = RlsError("row-level security could not verify relation types; query blocked")
    error.__cause__ = sqlglot.errors.ParseError("bad")
    with caplog.at_level(logging.WARNING, logger="sqllens.safety.rule_sets"):
        with pytest.raises(RlsError):
            await _run(RefusalRedactingRunner(_Raises(error)), "SELECT 1")
    (record,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "relation types" not in record.getMessage()
    assert "the query's relations could not be verified" in record.getMessage()


@pytest.mark.parametrize(
    "sql",
    [
        "",
        "SELECT FROM WHERE (",
        "SELECT name /*!50000 , email */ FROM customers",
        "SELECT 'it\\'s' FROM customers",
        "SELECT name /* a /* b */ FROM customers",
        "SELECT name /* open FROM customers",
        "SELECT 1 --x",
    ],
)
def test_every_read_only_parse_refusal_redacts_as_a_parse_refusal(sql: str) -> None:
    """Pins the redaction markers to the read-only parser's actual messages."""
    from sqllens.safety.readonly import _parse_statements

    with pytest.raises(UnsafeSqlError) as info:
        _parse_statements(sql, "mysql")
    assert guard.redacted_refusal_text(info.value) == guard.REDACTED_PARSE


# --- MySQL runner sql_mode step --------------------------------------------------------


class _FakeCursor:
    def __init__(self, log: list[str], mode: str, fail_on: str | None) -> None:
        self.log, self.mode, self.fail_on = log, mode, fail_on

    def execute(self, sql: str, params: tuple = ()) -> None:
        self.log.append(sql if not params else f"{sql} <- {params[0]}")
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError("sql_mode step failed")

    def fetchone(self):
        return (self.mode,)

    def fetchmany(self, _n: int):
        return [{"v": 1}]

    def close(self) -> None:
        pass


class _FakeConn:
    def __init__(self, log, mode, fail_on) -> None:
        self.log, self.mode, self.fail_on = log, mode, fail_on

    def ping(self, reconnect: bool) -> None:
        pass

    def cursor(self, *_args):
        return _FakeCursor(self.log, self.mode, self.fail_on)

    def close(self) -> None:
        pass


def _mysql_runner(log: list[str], *, mode: str, fail_on: str | None = None, **kwargs):
    pytest.importorskip("pymysql")
    from types import SimpleNamespace

    from sqllens.agent.integrations.mysql import MySQLRunner

    runner = MySQLRunner(host="h", database="d", user="u", password="p", **kwargs)
    runner.pymysql = SimpleNamespace(
        connect=lambda **_: _FakeConn(log, mode, fail_on),
        cursors=SimpleNamespace(SSDictCursor=object, DictCursor=object),
    )
    return runner


@pytest.mark.parametrize(("read_only", "timeout"), [(False, 0), (True, 1000)])
def test_sql_mode_step_removes_only_the_two_modes_whatever_other_settings(
    read_only: bool, timeout: int
) -> None:
    from sqllens.agent.factory import RULE_SET_REMOVED_SQL_MODES

    log: list[str] = []
    runner = _mysql_runner(
        log,
        mode="ANSI,HIGH_NOT_PRECEDENCE,NO_BACKSLASH_ESCAPES,STRICT_TRANS_TABLES",
        read_only=read_only,
        statement_timeout_ms=timeout,
        remove_sql_modes=RULE_SET_REMOVED_SQL_MODES,
    )
    runner._run_sql_blocking(RunSqlToolArgs(sql="SELECT 1"), require_base_tables=False)
    assert "SET SESSION sql_mode = %s <- ANSI,STRICT_TRANS_TABLES" in log
    assert log[-1] == "SELECT 1"


def test_failed_sql_mode_step_runs_no_query() -> None:
    from sqllens.agent.factory import RULE_SET_REMOVED_SQL_MODES

    log: list[str] = []
    runner = _mysql_runner(
        log, mode="ANSI", fail_on="SET SESSION sql_mode", read_only=False,
        statement_timeout_ms=0, remove_sql_modes=RULE_SET_REMOVED_SQL_MODES,
    )
    with pytest.raises(RuntimeError, match="sql_mode step failed"):
        runner._run_sql_blocking(RunSqlToolArgs(sql="SELECT 1"), require_base_tables=False)
    assert "SELECT 1" not in log


def test_without_rule_sets_no_sql_mode_step_runs() -> None:
    log: list[str] = []
    runner = _mysql_runner(log, mode="ANSI", read_only=False, statement_timeout_ms=0)
    runner._run_sql_blocking(RunSqlToolArgs(sql="SELECT 1"), require_base_tables=False)
    assert log == ["SELECT 1"]
