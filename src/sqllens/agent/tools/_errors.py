"""Shared error text policy for first-party agent tools.

``ToolResult.error`` is not a private field. On a failed call the agent loop
sends it to the model as the ``tool_result`` content and copies it into the
tool's status card (``Tool failed: ...``), which ``query_database`` returns to
the MCP client when no later query in the turn succeeds. So every tool in this
package puts only text that is safe for the model and the client in
``error``, ``result_for_llm`` and its ``ui_component``; the raw exception goes
to the server log and nowhere else.

Two helpers keep the producers on one policy:

- :func:`structured_tool_error` builds the ``ToolResult(success=False)`` for
  the broad ``except`` of ``EmitChartTool`` and ``EmitTextTool``, whose
  failures are implementation bugs: all three fields carry the caller's fixed
  text.
- :func:`run_sql_error_text` chooses the text for a ``RunSqlTool`` failure. It
  classifies by exception type and MySQL error number, never by message text,
  and returns the exception's own text only for the guards' refusals and the
  listed query-text errors the model corrects itself from. Everything else,
  including any exception type it does not recognize, becomes fixed text.
"""

from __future__ import annotations

from logging import Logger

import pymysql.err

from sqllens.agent.components import (
    ComponentType,
    NotificationComponent,
    SimpleTextComponent,
    UiComponent,
)
from sqllens.agent.core.tool import ToolResult
from sqllens.agent.integrations.sql_threads import SqlWorkersBusyError
from sqllens.safety.masking import ResultMaskingError
from sqllens.safety.readonly import UnsafeSqlError
from sqllens.safety.rls import RlsError

CONNECTION_ERROR_TEXT = "the database could not be reached; see server logs"
ACCESS_ERROR_TEXT = "the database denied access; see server logs"
DATABASE_ERROR_TEXT = "the database reported an error; see server logs"
INTERNAL_ERROR_TEXT = "internal error; see server logs"

# MySQL server errors about the text of the statement, which the model needs
# to correct its query. Each message is fixed text, or repeats only a name or
# fragment of the statement the server ran (some qualify a column, table or
# function with the database name). None names a host, a user or a client
# address, and none repeats a value read from a row. The comment beside each
# number gives the shape of its MySQL 8.0 message. Add a number only after
# reading its message for the same properties.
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
        1140,  # ER_MIX_OF_GROUP_FUNC_AND_FIELDS: ... nonaggregated column '<db.table.column>'
        1146,  # ER_NO_SUCH_TABLE: Table '<db.table>' doesn't exist
        1222,  # ER_WRONG_NUMBER_OF_COLUMNS_IN_SELECT: different number of columns
        1235,  # ER_NOT_SUPPORTED_YET: This version of MySQL doesn't yet support '<feature>'
        1241,  # ER_OPERAND_COLUMNS: Operand should contain <n> column(s)
        1242,  # ER_SUBQUERY_NO_1_ROW: Subquery returns more than 1 row
        1248,  # ER_DERIVED_MUST_HAVE_ALIAS: Every derived table must have its own alias
        1305,  # ER_SP_DOES_NOT_EXIST: FUNCTION <db.name> does not exist
        1582,  # ER_WRONG_PARAMCOUNT_TO_NATIVE_FCT: Incorrect parameter count ... '<function>'
        3024,  # ER_QUERY_TIMEOUT: maximum statement execution time exceeded
        3065,  # ER_FIELD_IN_ORDER_NOT_SELECT: ORDER BY ... column '<db.table.column>' ... DISTINCT
        3579,  # ER_WINDOW_NO_SUCH_WINDOW: Window name '<name>' is not defined.
        3593,  # ER_WINDOW_INVALID_WINDOW_FUNC_USE: You cannot use the window function '<name>' ...
    }
)

# Login and privilege errors. Their messages name the database user and the
# client host, and several name a table, column or routine.
ACCESS_ERROR_NUMBERS: frozenset[int] = frozenset(
    {
        1044,  # ER_DBACCESS_DENIED_ERROR
        1045,  # ER_ACCESS_DENIED_ERROR
        1130,  # ER_HOST_NOT_PRIVILEGED
        1142,  # ER_TABLEACCESS_DENIED_ERROR
        1143,  # ER_COLUMNACCESS_DENIED_ERROR
        1227,  # ER_SPECIFIC_ACCESS_DENIED_ERROR
        1370,  # ER_PROCACCESS_DENIED_ERROR
    }
)

# MySQL reserves 2000-2999 for errors the client library raises itself:
# connecting, and losing the connection. PyMySQL's name the server host.
_CLIENT_ERROR_NUMBERS = range(2000, 3000)

# The guards' own refusals and the worker-pool refusal. Each is raised with
# text SQL Lens wrote for the model: ``UnsafeSqlError`` covers the read-only
# guard, the whole-row guard and the rule-set guard (``RuleSetRefusal``), and
# ``RefusalRedactingRunner`` has already replaced a refusal's text with its
# kind when a rule-set file is configured.
_OWN_REFUSALS = (UnsafeSqlError, RlsError, ResultMaskingError, SqlWorkersBusyError)


def _mysql_error_number(exc: pymysql.err.MySQLError) -> int | None:
    """The MySQL error number PyMySQL put first in ``exc.args``, if it is one."""
    number = exc.args[0] if exc.args else None
    # bool is an int subclass; no driver error carries one.
    if isinstance(number, int) and not isinstance(number, bool):
        return number
    return None


def run_sql_error_text(exc: Exception) -> tuple[str, bool]:
    """Return ``(text, withheld)`` for an exception ``RunSqlTool`` caught.

    ``text`` is what the model and the client may see. ``withheld`` is False
    when ``text`` is ``str(exc)`` unchanged, and True when ``text`` is one of
    the fixed ``*_ERROR_TEXT`` constants standing in for it; the caller then
    logs ``exc``, because the log is the only place its text is kept.

    Only PyMySQL's exception classes are read for an error number, MySQL being
    the only supported engine. Any other exception, the legacy SQLite driver's
    included, gets ``INTERNAL_ERROR_TEXT``.
    """
    if isinstance(exc, _OWN_REFUSALS):
        return str(exc), False
    if isinstance(exc, pymysql.err.MySQLError):
        number = _mysql_error_number(exc)
        if number in QUERY_TEXT_ERROR_NUMBERS:
            return str(exc), False
        if number in ACCESS_ERROR_NUMBERS:
            return ACCESS_ERROR_TEXT, True
        if isinstance(exc, pymysql.err.InterfaceError) or number in _CLIENT_ERROR_NUMBERS:
            return CONNECTION_ERROR_TEXT, True
        return DATABASE_ERROR_TEXT, True
    return INTERNAL_ERROR_TEXT, True


def error_tool_result(*, text: str, llm_text: str, error_type: str) -> ToolResult:
    """Build a ``ToolResult(success=False)`` from text safe for the model and client.

    ``text`` becomes ``error``, which the agent loop sends to the model and
    copies into the status card. ``llm_text`` becomes ``result_for_llm`` and
    the error notification. Neither may contain raw exception text.
    """
    return ToolResult(
        success=False,
        result_for_llm=llm_text,
        ui_component=UiComponent(
            rich_component=NotificationComponent(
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
    error_type: str,
    sanitized: str,
) -> ToolResult:
    """Build the sanitized ``ToolResult(success=False)`` for a tool's broad ``except``.

    Call it inside the ``except`` block: ``logger.exception(where)`` logs the
    exception being handled with its traceback, the only place its text is
    kept. ``sanitized`` is the fixed message that fills ``error``,
    ``result_for_llm`` and the notification, so it is what the model, the
    status card and the widget show ("Error emitting chart: internal error;
    see server logs"). ``error_type`` tags the result metadata.
    """
    logger.exception(where)
    return error_tool_result(text=sanitized, llm_text=sanitized, error_type=error_type)
