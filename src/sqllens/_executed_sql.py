# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""Request-local record of the statements handed to the MySQL driver.

The ``query_database`` handler in ``server.py`` opens a capture with
:func:`capture_executed_sql` when ``agent.return_executed_sql`` is on,
``RunSqlTool`` publishes the SQL the model wrote with :func:`written_sql`, and
``MySQLRunner`` calls :func:`record_statement` just before the driver's
``execute``. With no open capture, nothing is recorded.

Like :mod:`sqllens.runtime`, this is a leaf module: the vendored agent tree
imports it, so it must import nothing from :mod:`sqllens.agent`.
"""

from __future__ import annotations

import contextvars
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Literal


@dataclass
class ExecutedStatement:
    """One statement handed to the driver.

    ``status`` starts as ``"error"`` so that every way of leaving the driver
    calls other than success reports an error; the runner sets ``"ok"``.
    ``written_sql`` is ``None`` only when the runner was called without
    ``RunSqlTool``.
    """

    sql: str = field(repr=False)
    written_sql: str | None = field(repr=False)
    status: Literal["ok", "error"] = "error"


# The runner works on a thread with a copied context, where setting a context
# variable is lost: it must append to this list, never replace it.
_CAPTURE: contextvars.ContextVar[list[ExecutedStatement] | None] = contextvars.ContextVar(
    "sqllens_executed_sql_capture", default=None
)
_WRITTEN_SQL: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "sqllens_written_sql", default=None
)


@contextmanager
def capture_executed_sql(enabled: bool) -> Iterator[list[ExecutedStatement]]:
    """Yield the list this request's statements are appended to, in run order.

    With ``enabled`` false the list stays empty.
    """
    statements: list[ExecutedStatement] = []
    token = _CAPTURE.set(statements if enabled else None)
    try:
        yield statements
    finally:
        _CAPTURE.reset(token)


@contextmanager
def written_sql(sql: str) -> Iterator[None]:
    """Publish ``sql`` as the model's text for the statements run in this block."""
    token = _WRITTEN_SQL.set(sql)
    try:
        yield
    finally:
        _WRITTEN_SQL.reset(token)


def record_statement(sql: str) -> ExecutedStatement:
    """Record ``sql``, about to be handed to the driver, in the open capture if any."""
    statement = ExecutedStatement(sql=sql, written_sql=_WRITTEN_SQL.get())
    capture = _CAPTURE.get()
    if capture is not None:
        capture.append(statement)
    return statement
