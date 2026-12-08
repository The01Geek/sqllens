"""Shared error text policy for first-party agent tools.

``ToolResult.error`` is not a private field. On a failed call the agent loop
sends it to the model as the ``tool_result`` content and copies it into the
tool's status card (``Tool failed: ...``), which ``query_database`` returns to
the MCP client when no later query in the turn succeeds. So on a failed call
every tool in this package (``RunSqlTool``, ``EmitChartTool``, ``EmitTextTool``
and the three memory tools) puts only text that is safe for the model and the
client in ``error``, ``result_for_llm`` and its ``ui_component``: fixed text, a
refusal SQL Lens wrote itself (which can quote sqlglot's parse error for the
statement), or one of the listed database errors about the text of the query.
Any other exception's text goes to the server log and nowhere else.

These helpers keep the producers on one policy:

- :func:`error_tool_result` builds every failed ``ToolResult`` in this package
  from text the caller has already made safe.
- :func:`structured_tool_error` builds it for the broad ``except`` of
  ``EmitChartTool``, ``EmitTextTool`` and the memory tools: the caller's fixed
  text fills ``error`` and ``result_for_llm`` (and the notification, unless the
  caller passes its own component), and the exception is logged.
- :func:`run_sql_error_text` chooses the text for a ``RunSqlTool`` failure. It
  classifies by exception type and MySQL error number, never by message text,
  and returns the exception's own text only for SQL Lens's own refusals and
  the listed query-text errors the model corrects itself from. Everything
  else, including any exception type it does not recognize, becomes fixed
  text; for a PyMySQL error that text ends with the MySQL error number, the
  one part of the error the model is still told.
"""

from __future__ import annotations

from logging import Logger
from typing import NamedTuple

import pymysql.err

from sqllens._error_text import INTERNAL_ERROR_TEXT
from sqllens.agent.components import (
    ComponentType,
    NotificationComponent,
    SimpleTextComponent,
    UiComponent,
)
from sqllens.agent.core.rich_component import RichComponent
from sqllens.agent.core.tool import ToolContext, ToolResult
from sqllens.agent.integrations.sql_threads import SqlWorkersBusyError
from sqllens.safety.masking import ResultMaskingError
from sqllens.safety.readonly import UnsafeSqlError
from sqllens.safety.rls import RlsError

CONNECTION_ERROR_TEXT = "the database could not be reached; see server logs"
ACCESS_ERROR_TEXT = "the database denied access; see server logs"
DATABASE_ERROR_TEXT = "the database reported an error; see server logs"

# MySQL server errors about the text of the statement, which the model needs
# to correct its query. Each message is fixed text, or repeats only a name or
# fragment of the statement the server ran (some qualify a column, table or
# function with the database name), a collation's name or a count. None names
# a host, a user or a client address, and none repeats a value read from a
# row. The comment beside each number gives the shape of its MySQL 8.0
# message. Add a number only after reading its message on a server for the
# same properties. The message MySQL publishes for a number is not enough to
# go by: the server sends some numbers with other text. It publishes 1105 as
# "Unknown error" and sends it with, for one, an XPATH function's error, which
# repeats the function's argument (the session user, or a value from a row);
# it publishes 1140 as fixed text and sends the message below.
QUERY_TEXT_ERROR_NUMBERS: frozenset[int] = frozenset(
    {
        1051,  # ER_BAD_TABLE_ERROR: Unknown table '<alias>'
        1052,  # ER_NON_UNIQ_ERROR: Column '<name>' in <clause> is ambiguous
        1054,  # ER_BAD_FIELD_ERROR: Unknown column '<name>' in '<clause>'
        1055,  # ER_WRONG_FIELD_WITH_GROUP: SELECT list ... nonaggregated column '<db.table.column>'
        1056,  # ER_WRONG_GROUP_FIELD: Can't group on '<name>'
        1060,  # ER_DUP_FIELDNAME: Duplicate column name '<name>'
        1064,  # ER_PARSE_ERROR: syntax error near '<statement text>' at line <n>
        1066,  # ER_NONUNIQ_TABLE: Not unique table/alias: '<alias>'
        1111,  # ER_INVALID_GROUP_FUNC_USE: Invalid use of group function
        1115,  # ER_UNKNOWN_CHARACTER_SET: Unknown character set: '<name>'
        1140,  # ER_MIX_OF_GROUP_FUNC_AND_FIELDS: ... nonaggregated column '<db.table.column>'
        1146,  # ER_NO_SUCH_TABLE: Table '<db.table>' doesn't exist
        1191,  # ER_FT_MATCHING_KEY_NOT_FOUND: Can't find FULLTEXT index matching the column list
        1222,  # ER_WRONG_NUMBER_OF_COLUMNS_IN_SELECT: different number of columns
        1235,  # ER_NOT_SUPPORTED_YET: This version of MySQL doesn't yet support '<feature>'
        1241,  # ER_OPERAND_COLUMNS: Operand should contain <n> column(s)
        1242,  # ER_SUBQUERY_NO_1_ROW: Subquery returns more than 1 row
        1248,  # ER_DERIVED_MUST_HAVE_ALIAS: Every derived table must have its own alias
        1267,  # ER_CANT_AGGREGATE_2COLLATIONS: Illegal mix of collations (<collation>,<derivation>) ...
        1271,  # ER_CANT_AGGREGATE_NCOLLATIONS: Illegal mix of collations for operation '<operator>'
        1273,  # ER_UNKNOWN_COLLATION: Unknown collation: '<name>'
        1305,  # ER_SP_DOES_NOT_EXIST: FUNCTION <db.name> does not exist
        1582,  # ER_WRONG_PARAMCOUNT_TO_NATIVE_FCT: Incorrect parameter count ... '<function>'
        1630,  # ER_FUNC_INEXISTENT_NAME_COLLISION: FUNCTION <db.name> does not exist. Check ...
        3024,  # ER_QUERY_TIMEOUT: maximum statement execution time exceeded
        3065,  # ER_FIELD_IN_ORDER_NOT_SELECT: ORDER BY ... column '<db.table.column>' ... DISTINCT
        3573,  # ER_CTE_RECURSIVE_REQUIRES_UNION: Recursive Common Table Expression '<name>' should ...
        3575,  # ER_CTE_RECURSIVE_FORBIDS_AGGREGATION: Recursive Common Table Expression '<name>' can ...
        3579,  # ER_WINDOW_NO_SUCH_WINDOW: Window name '<name>' is not defined.
        3593,  # ER_WINDOW_INVALID_WINDOW_FUNC_USE: You cannot use the window function '<name>' ...
        3636,  # ER_CTE_MAX_RECURSION_DEPTH: Recursive query aborted after <n> iterations. ...
    }
)

# Login and privilege errors. Each but 1227 names the database user, a host
# (the client's address or the account's host part) or both, and 1044 names a
# database. 1227 names the missing privilege.
ACCESS_ERROR_NUMBERS: frozenset[int] = frozenset(
    {
        1044,  # ER_DBACCESS_DENIED_ERROR
        1045,  # ER_ACCESS_DENIED_ERROR
        1130,  # ER_HOST_NOT_PRIVILEGED
        1227,  # ER_SPECIFIC_ACCESS_DENIED_ERROR
    }
)

# Privilege errors MySQL also sends for a name that does not exist, because it
# checks the privilege before the name: 1142 for a misspelled table under
# table-level grants or a table in another schema, 1143 for a misspelled
# column under column-level grants, and 1370 for a function MySQL does not
# have, called by a user without EXECUTE (the usual read-only user). Each
# driver message names the database user and a host, so it is withheld, and
# the fixed text says which kind of name to check and that it may not exist.
NAME_ERROR_TEXTS: dict[int, str] = {
    # ER_TABLEACCESS_DENIED_ERROR
    1142: (
        "the database user cannot read a table this query names, or no table has that "
        "name; see server logs"
    ),
    # ER_COLUMNACCESS_DENIED_ERROR
    1143: (
        "the database user cannot read a column this query names, or its table has no "
        "column by that name; see server logs"
    ),
    # ER_PROCACCESS_DENIED_ERROR
    1370: (
        "the database user cannot run a function this query calls, or MySQL has no "
        "function by that name; see server logs"
    ),
}

# MySQL reserves 2000-2999 for errors the client library raises itself. The
# ones PyMySQL raises are about the connection: failing to connect (whose
# message names the server host), losing the connection, an authentication
# plugin it cannot use, and commands out of sync. It raises none of the range's
# prepared-statement errors, so the whole range gets the connection text.
_CLIENT_ERROR_NUMBERS: frozenset[int] = frozenset(range(2000, 3000))

# SQL Lens's own refusals: the guards' and the worker pool's. Each is raised
# with text SQL Lens wrote for the model. The only other exception text a
# refusal carries is sqlglot's error for a statement it cannot parse, which
# quotes the statement, or for a dialect name it cannot resolve. A guard that
# fails on an unexpected exception logs it and leaves its message out of the
# refusal: the rule-set guard's refusal names only the refusal's kind, and the
# other guards' name only the exception's type.
# ``UnsafeSqlError`` covers the read-only guard, the function denylist, the
# whole-row guard and the rule-set guard (``RuleSetRefusal``); ``RlsError``
# covers row-level security and the relation check. When a rule-set file is
# configured, ``RefusalRedactingRunner`` has already replaced an
# ``UnsafeSqlError`` or ``RlsError`` refusal's text with its kind. It leaves
# ``ResultMaskingError`` and ``SqlWorkersBusyError`` alone; neither's text
# includes another exception's message.
_OWN_REFUSALS = (UnsafeSqlError, RlsError, ResultMaskingError, SqlWorkersBusyError)


class RunSqlErrorText(NamedTuple):
    """The text for a failed ``run_sql`` call, and whether it replaced the exception's."""

    text: str
    """What the model and the client may see."""
    withheld: bool
    """True when ``text`` is fixed text standing in for the exception's own.

    The caller must then log the exception: the log is the only place its text
    is kept.
    """


def _mysql_error_number(exc: pymysql.err.MySQLError) -> int | None:
    """The MySQL error number PyMySQL put first in ``exc.args``, if it is one."""
    number = exc.args[0] if exc.args else None
    # bool is an int subclass, and True is not error number 1.
    if isinstance(number, int) and not isinstance(number, bool):
        return number
    return None


def run_sql_error_summary(exc: Exception) -> str:
    """The exception's type, and its MySQL error number when PyMySQL raised it.

    For the log line of a ``run_sql`` failure whose text is passed to the model.
    It leaves out the message, which for some errors (1064) quotes the statement.
    """
    if isinstance(exc, pymysql.err.MySQLError):
        number = _mysql_error_number(exc)
        if number is not None:
            return f"{type(exc).__name__} {number}"
    return type(exc).__name__


def _with_error_number(text: str, number: int | None) -> str:
    """``text`` followed by the MySQL error number, when the error has one.

    The number tells the model what kind of error the database reported (1690
    is a value out of range) while the message is withheld. It names no host,
    user, client address or value.
    MySQL numbers its errors from 1000; anything lower (PyMySQL's own ``0``)
    is not a MySQL error number and is left out.
    """
    if number is None or number < 1000:
        return text
    return f"{text} (MySQL error {number})"


def run_sql_error_text(exc: Exception) -> RunSqlErrorText:
    """Choose the text for an exception ``RunSqlTool`` caught.

    ``withheld`` is False when ``text`` is ``str(exc)`` unchanged, and True
    when ``text`` is fixed: ``INTERNAL_ERROR_TEXT``, or one of the other
    ``*_ERROR_TEXT`` constants or a ``NAME_ERROR_TEXTS`` entry, followed by
    the MySQL error number when the PyMySQL error has one
    (``_with_error_number``).

    Only PyMySQL's exception classes are read for an error number, MySQL being
    the only supported engine. Any other exception that is not one of SQL
    Lens's own refusals gets ``INTERNAL_ERROR_TEXT``.
    """
    if isinstance(exc, _OWN_REFUSALS):
        return RunSqlErrorText(str(exc), withheld=False)
    if isinstance(exc, pymysql.err.MySQLError):
        number = _mysql_error_number(exc)
        if number in QUERY_TEXT_ERROR_NUMBERS:
            return RunSqlErrorText(str(exc), withheld=False)
        if number in NAME_ERROR_TEXTS:
            fixed = NAME_ERROR_TEXTS[number]
        elif number in ACCESS_ERROR_NUMBERS:
            fixed = ACCESS_ERROR_TEXT
        elif isinstance(exc, pymysql.err.InterfaceError) or number in _CLIENT_ERROR_NUMBERS:
            fixed = CONNECTION_ERROR_TEXT
        else:
            fixed = DATABASE_ERROR_TEXT
        return RunSqlErrorText(_with_error_number(fixed, number), withheld=True)
    return RunSqlErrorText(INTERNAL_ERROR_TEXT, withheld=True)


def error_tool_result(
    *,
    text: str,
    llm_text: str,
    error_type: str,
    rich_component: RichComponent | None = None,
) -> ToolResult:
    """Build a ``ToolResult(success=False)`` from text safe for the model and client.

    ``text`` becomes ``error``, which the agent loop sends to the model and
    copies into the status card. ``llm_text`` becomes ``result_for_llm``, the
    error notification and the ``SimpleTextComponent``. Neither may contain
    unvetted exception text, such as a driver's connection or login message; a
    refusal SQL Lens wrote and a listed query-text error are vetted and may be
    passed.

    ``rich_component`` replaces the default error notification for a tool that
    shows its failure another way; the ``SimpleTextComponent`` is still built
    from ``llm_text``. The same rule applies to the component's text.
    """
    return ToolResult(
        success=False,
        result_for_llm=llm_text,
        ui_component=UiComponent(
            rich_component=rich_component
            or NotificationComponent(
                type=ComponentType.NOTIFICATION,
                level="error",
                message=llm_text,
            ),
            simple_component=SimpleTextComponent(text=llm_text),
        ),
        error=text,
        metadata={"error_type": error_type},
    )


def structured_tool_error(
    *,
    logger: Logger,
    where: str,
    context: ToolContext,
    error_type: str,
    sanitized: str,
    rich_component: RichComponent | None = None,
) -> ToolResult:
    """Build the sanitized ``ToolResult(success=False)`` for a tool's broad ``except``.

    Call it inside the ``except`` block: ``logger.exception`` logs the
    exception being handled with its traceback, the only place its text is
    kept, in a line that gives ``where`` and the request and conversation IDs
    from ``context``. ``sanitized`` is the fixed message that fills ``error``
    and ``result_for_llm``, and the notification unless ``rich_component`` is
    given ("Error emitting chart: internal error; see server logs").
    ``error_type`` tags the result metadata. ``rich_component``, when given, is
    shown in place of the notification and must carry fixed text only.
    """
    # getattr: a context built with ``ToolContext.model_construct()`` can lack
    # both fields, and logging must not raise inside the caller's ``except``.
    logger.exception(
        "%s (request %r, conversation %r)",
        where,
        getattr(context, "request_id", None),
        getattr(context, "conversation_id", None),
    )
    return error_tool_result(
        text=sanitized,
        llm_text=sanitized,
        error_type=error_type,
        rich_component=rich_component,
    )
