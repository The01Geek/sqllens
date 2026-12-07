# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""Verify RLS query relations using the connection that will execute them."""

from __future__ import annotations

import itertools
import logging
from typing import Any, Literal, NamedTuple

import sqlglot
from sqlglot import expressions as exp
from sqlglot.optimizer.scope import traverse_scope
from sqlglot.tokens import TokenType

from sqllens.safety.rls import RlsError

logger = logging.getLogger(__name__)

# Metadata-only system views the agent's schema introspection relies on. They
# describe structure, not stored rows. Statistics views that expose sampled
# column values (MySQL ``COLUMN_STATISTICS``) are deliberately absent and stay
# blocked like any other view.
_METADATA_VIEWS: dict[str, frozenset[tuple[str, str]]] = {
    "mysql": frozenset(
        ("information_schema", name) for name in (
            "schemata", "tables", "columns", "views", "statistics", "table_constraints",
            "key_column_usage", "referential_constraints", "check_constraints",
        )
    ),
}

# Relation kinds in MySQL's ``information_schema.TABLES.TABLE_TYPE``
# vocabulary. A kind in neither the view set nor the base-table set is refused.
_VIEW_KINDS: dict[str, frozenset[str]] = {
    "mysql": frozenset({"VIEW", "SYSTEM VIEW"}),
}
_BASE_TABLE_KINDS: dict[str, frozenset[str]] = {
    "mysql": frozenset({"BASE TABLE"}),
}

# MySQL error numbers a role gets when it may not read
# ``performance_schema.user_defined_functions``: ER_TABLEACCESS_DENIED_ERROR
# (no SELECT privilege that covers the table) and ER_COLUMNACCESS_DENIED_ERROR
# (a column-level grant on the table that leaves out ``UDF_NAME``).
LOADABLE_CATALOG_DENIED_ERRNOS = frozenset({1142, 1143})

# How the refusal of a loadable-function call starts. The rule-set redactor
# (``safety/rule_sets.py``) recognizes that refusal by this text.
LOADABLE_FUNCTION_REFUSAL = (
    "loadable functions installed on the database server are not supported while "
    "row-level security is active"
)

# Reasons the per-query loadable-function check has already logged at WARNING
# in this process; a repeat is logged at DEBUG. No lookup result is kept.
# Process-wide on purpose: one process serves one database, and the startup
# check (``loadable_function_check_warning``) is the operator's main signal.
_loadable_check_warned: set[str] = set()


def _relations(sql: str, dialect: str) -> list[exp.Table]:
    tree = sqlglot.parse_one(sql, dialect=dialect)
    sources: dict[str, exp.Table] = {}
    accounted: set[int] = set()
    for scope in traverse_scope(tree):
        for source in scope.sources.values():
            if isinstance(source, exp.Table):
                if not isinstance(source.this, exp.Identifier):
                    raise RlsError("row-level security cannot verify this relation shape")
                relation = exp.Table(**{
                    key: source.args[key].copy()
                    for key in ("this", "db", "catalog") if source.args.get(key) is not None
                })
                sources[relation.sql(dialect=dialect)] = relation
        # Scope analysis resolves CTE/derived aliases without treating them as
        # database objects. Reject any table outside its accounted query scopes.
        accounted.update(id(table) for table in scope.tables)
    if any(id(table) not in accounted for table in tree.find_all(exp.Table)):
        raise RlsError("row-level security cannot verify this relation shape")
    return list(sources.values())


def _called_names(sql: str, dialect: str) -> list[str]:
    """Names written in call position (``name(`` or ``schema.name(``) in ``sql``.

    Read from tokens rather than typed function nodes: sqlglot renames many
    built-ins (``locate`` parses to ``StrPosition``), and a keyword such as
    ``replace`` is a call name too. Keyword and type names before ``(``
    (``IN (``, ``DECIMAL(``) are collected as well. Each name is returned as
    written, lower-cased and ASCII-lower-cased.
    """
    parser_dialect = sqlglot.Dialect.get_or_raise(dialect)
    keywords = type(parser_dialect).tokenizer_class.KEYWORDS
    tokens = parser_dialect.tokenize(sql)
    names: set[str] = set()
    for token, following in itertools.pairwise(tokens):
        if following.token_type != TokenType.L_PAREN or not token.text:
            continue
        if token.token_type in (TokenType.VAR, TokenType.IDENTIFIER) or (
            token.text.upper() in keywords
        ):
            text = token.text
            ascii_lower = "".join(ch.lower() if ch.isascii() else ch for ch in text)
            names.update((text, text.lower(), ascii_lower))
    return sorted(names)


def verify_base_tables(connection: Any, sql: str, *, dialect: str) -> None:
    """Refuse views, database routines and failed lookups under RLS.

    The caller supplies its live execution connection. No catalog result is
    cached across queries; CTE names are resolved by SQL scope analysis.
    Metadata-only system views in ``_METADATA_VIEWS`` remain readable so
    schema introspection keeps working; every other view is refused. Under
    dialect ``mysql`` a name in call position that matches, ignoring case, a
    MySQL stored function is refused, whether or not the statement references
    a relation, and so is one that matches a MySQL loadable function when the
    connection's role can read the server's list of them. That second lookup
    is the one that does not fail closed in every case: see
    ``_refuse_loadable_functions``. A dialect with no entry here refuses, for
    example, any statement that references a relation, before querying the
    connection.
    """
    try:
        relations = _relations(sql, dialect)
        called = _called_names(sql, dialect) if dialect == "mysql" else []
        if not relations and not called:
            return
        cursor = connection.cursor()
        try:
            if relations:
                _verify_relations(cursor, relations, dialect)
            if called:
                _refuse_database_routines(cursor, called)
                _refuse_loadable_functions(cursor, called)
        finally:
            cursor.close()
    except RlsError:
        raise
    except Exception as exc:
        # The client sees only the sanitized message; log the cause so a guard
        # bug, a revoked catalog grant and a lost connection stay distinguishable.
        checked = "relation types or function calls" if dialect == "mysql" else "relation types"
        logger.warning(
            "row-level-security check of %s raised an unexpected %s; failing closed",
            checked,
            type(exc).__name__,
            exc_info=True,
        )
        raise RlsError(
            f"row-level security could not verify {checked}; query blocked"
        ) from exc


def _verify_relations(cursor: Any, relations: list[exp.Table], dialect: str) -> None:
    """Raise ``RlsError`` for a relation that is not a verified base table.

    A lookup that raises propagates as another exception, which the caller,
    ``verify_base_tables``, logs before refusing the query.
    """
    mysql_fold = False
    if dialect == "mysql":
        cursor.execute("SELECT @@lower_case_table_names")
        mode = cursor.fetchone()
        if mode is None or mode[0] not in (0, 1, 2):
            raise RlsError("row-level security could not verify identifier matching")
        mysql_fold = mode[0] != 0
    for relation in relations:
        if relation.catalog:
            raise RlsError("row-level security cannot verify catalog-qualified relations")
        if dialect == "mysql":
            # information_schema cannot hold user objects and its names
            # are case-insensitive, so a qualified name identifies it.
            if (
                (relation.db or "").lower(), relation.name.lower()
            ) in _METADATA_VIEWS["mysql"]:
                continue
            schema, name = "TABLE_SCHEMA", "TABLE_NAME"
            schema_arg, name_arg = "COALESCE(%s, DATABASE())", "%s"
            if mysql_fold:
                schema, name = f"LOWER({schema})", f"LOWER({name})"
                schema_arg, name_arg = f"LOWER({schema_arg})", f"LOWER({name_arg})"
            cursor.execute(
                "SELECT TABLE_TYPE FROM information_schema.TABLES "
                f"WHERE BINARY {schema} = BINARY {schema_arg} "
                f"AND BINARY {name} = BINARY {name_arg}",
                (relation.db or None, relation.name),
            )
            row = cursor.fetchone()
            kind = row[0] if row else None
        else:
            raise RlsError("row-level security cannot verify this database dialect")
        if kind in _VIEW_KINDS[dialect]:
            raise RlsError(
                "database views are not supported while row-level security is active"
            )
        if kind not in _BASE_TABLE_KINDS[dialect]:
            raise RlsError(
                "row-level security could not verify a base table; query blocked"
            )


def _refuse_database_routines(cursor: Any, names: list[str]) -> None:
    """Refuse a call whose name matches a MySQL stored function.

    MySQL only: the caller runs it only under dialect ``mysql``. Checks stored
    functions in ``information_schema.ROUTINES``. Matching is by
    name alone across schemas, so a built-in call is refused too when such a
    routine shares its name.
    """
    placeholders = ", ".join(["%s"] * len(names))
    cursor.execute(
        "SELECT ROUTINE_NAME FROM information_schema.ROUTINES "
        "WHERE ROUTINE_TYPE = 'FUNCTION' "
        f"AND LOWER(ROUTINE_NAME) IN ({placeholders}) LIMIT 1",
        tuple(names),
    )
    row = cursor.fetchone()
    if row is not None:
        raise RlsError(
            "functions defined in the database are not supported while "
            "row-level security is active; a call in this query matches the database "
            f"function {str(row[0])!r} (names are compared ignoring case)"
        )


class _LoadableCheckSkip(NamedTuple):
    """Why the loadable-function check could not run on a connection."""

    reason: Literal["denied", "disabled"]
    """The key the per-query log level is kept under."""
    detail: str
    remedy: str


def _look_up_loadable_function(
    cursor: Any, names: list[str]
) -> tuple[str | None, _LoadableCheckSkip | None]:
    """Look ``names`` up among the server's loadable functions.

    One statement reads ``@@performance_schema`` and the first row of
    ``performance_schema.user_defined_functions`` whose name matches one of
    ``names`` ignoring case. Returns the matched name as registered (or
    ``None``) and, when the lookup could not tell whether one matches, why:
    the role may not read the table (``_denied_error_number``), or nothing
    matched while the server runs with the Performance Schema off, where,
    going by MySQL 8.0's source, the table reads as empty. Any other error, a
    missing row and a ``@@performance_schema`` value other than ``0`` or ``1``
    raise.
    """
    placeholders = ", ".join(["%s"] * len(names))
    try:
        cursor.execute(
            "SELECT @@performance_schema, (SELECT UDF_NAME FROM "
            "performance_schema.user_defined_functions "
            f"WHERE LOWER(UDF_NAME) IN ({placeholders}) LIMIT 1)",
            tuple(names),
        )
    except Exception as exc:
        number = _denied_error_number(exc)
        if number is None:
            raise
        return None, _LoadableCheckSkip(
            "denied",
            "the database role may not read performance_schema.user_defined_functions "
            f"(MySQL error {number})",
            "grant the role SELECT on that table",
        )
    row = cursor.fetchone()
    if row is None:
        raise RuntimeError("the loadable-function lookup returned no row")
    enabled, matched = row[0], row[1]
    if matched is not None:
        return str(matched), None
    if enabled == 1:
        return None, None
    if enabled != 0:
        raise RuntimeError("the loadable-function lookup returned an unexpected server setting")
    return None, _LoadableCheckSkip(
        "disabled",
        "the server runs with performance_schema off, so "
        "performance_schema.user_defined_functions is expected to read as empty",
        "start the server with performance_schema on",
    )


def _refuse_loadable_functions(cursor: Any, names: list[str]) -> None:
    """Refuse a call whose name matches a MySQL loadable function.

    MySQL only, run after ``_refuse_database_routines`` with the same names.
    Loadable functions (installed with ``CREATE FUNCTION ... SONAME`` or
    registered by the server, a plugin or a component) are not in
    ``information_schema.ROUTINES``; ``_look_up_loadable_function`` reads them
    from ``performance_schema.user_defined_functions``. Matching is by name
    alone, ignoring case.

    When that lookup reports it could not run (see there for the two cases),
    the statement goes through unchecked and ``_report_loadable_check_skipped``
    logs it. An exception from the lookup propagates to the caller,
    ``verify_base_tables``, which logs it before refusing the query.
    """
    matched, skip = _look_up_loadable_function(cursor, names)
    if matched is not None:
        raise RlsError(
            f"{LOADABLE_FUNCTION_REFUSAL}; a call in this query matches the loadable "
            f"function {matched!r} (names are compared ignoring case)"
        )
    if skip is not None:
        _report_loadable_check_skipped(skip)


def _is_driver_error(exc: BaseException) -> bool:
    """Whether ``exc`` is a PyMySQL error (``pymysql.MySQLError``).

    ``False`` for every exception when PyMySQL cannot be imported.
    """
    try:
        import pymysql
    except ImportError:
        return False
    return isinstance(exc, pymysql.MySQLError)


def _driver_error_number(exc: BaseException) -> int | None:
    """The MySQL error number a PyMySQL error carries, else ``None``.

    PyMySQL puts the server's error number first in ``args``; it is read only
    when it is an integer. The message text is never read.
    """
    if not _is_driver_error(exc):
        return None
    first = exc.args[0] if exc.args else None
    if isinstance(first, bool) or not isinstance(first, int):
        return None
    return first


def _denied_error_number(exc: Exception) -> int | None:
    """The error number of a "may not read this table" PyMySQL error, else ``None``.

    ``exc`` must be a ``pymysql.MySQLError`` whose error number is in
    ``LOADABLE_CATALOG_DENIED_ERRNOS``. Any other exception carrying one of
    those numbers is not a privilege error.
    """
    number = _driver_error_number(exc)
    return number if number in LOADABLE_CATALOG_DENIED_ERRNOS else None


def _report_loadable_check_skipped(skip: _LoadableCheckSkip) -> None:
    """Log that the loadable-function check did not run and the query continues.

    WARNING the first time each ``skip.reason`` is seen in this process, DEBUG
    after that, so a role without the privilege does not add a warning to every
    query. Two statements at once can both log the first WARNING.
    """
    level = logging.DEBUG if skip.reason in _loadable_check_warned else logging.WARNING
    _loadable_check_warned.add(skip.reason)
    logger.log(
        level,
        "row-level-security check of MySQL loadable functions did not run: %s. A call to "
        "a loadable function is not refused. To have it refused, %s; otherwise make sure "
        "no loadable function on the server returns protected data. Each reason is logged "
        "at WARNING the first time it is seen in this process and at DEBUG after that.",
        skip.detail,
        skip.remedy,
    )


def loadable_function_check_warning(connection: Any) -> str | None:
    """Say why the loadable-function check cannot run on ``connection``, or ``None``.

    For startup (``sqllens.preflight.probe_database``): runs the lookup
    ``verify_base_tables`` runs per statement, once, with a name no function
    has, so an operator learns before the first query that calls to loadable
    functions are not refused. It does not touch the per-query log state.

    Returns text, and does not raise, in two cases: the lookup reports it could
    not run (the role may not read the table, or the Performance Schema is
    off), or the lookup raises any other PyMySQL error, which is also logged
    with its traceback. Every other exception propagates: one that is not a
    PyMySQL error (a bug here, or an answer the lookup cannot read) and one
    from opening or closing the cursor. The caller decides what that means for
    startup; it is never reported as a check that ran.
    """
    cursor = connection.cursor()
    try:
        try:
            _matched, skip = _look_up_loadable_function(cursor, [""])
        except Exception as exc:
            if not _is_driver_error(exc):
                raise
            logger.warning(
                "row-level-security startup lookup of MySQL loadable functions raised %s; "
                "reporting it as a startup warning",
                type(exc).__name__,
                exc_info=True,
            )
            number = _driver_error_number(exc)
            shown = type(exc).__name__ + (f", MySQL error {number}" if number is not None else "")
            return (
                "row-level security could not check at startup whether it can refuse calls "
                f"to MySQL loadable functions: the lookup failed ({shown}). Each query runs "
                "the same lookup; a query that calls a function is refused if the lookup "
                "fails for it too."
            )
    finally:
        cursor.close()
    if skip is None:
        return None
    return (
        "row-level security cannot refuse calls to MySQL loadable functions: "
        f"{skip.detail}. Queries still run. To have those calls refused, {skip.remedy}; "
        "otherwise make sure no loadable function on the server returns protected data."
    )
