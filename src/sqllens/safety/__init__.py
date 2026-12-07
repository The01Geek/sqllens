# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""SQL safety guards.

Seven orthogonal protections, composed at the factory:

* ``assert_select_only`` / ``ReadOnlyGuardRunner`` — sqlglot parse rejects
  anything that isn't a single ``SELECT``/``WITH``.
* ``apply_rls`` / ``RlsGuardRunner`` — per-request row-level-security
  predicate injection via sqlglot AST rewrite; the rewritten SQL is what
  flows on to the read-only guard. With rules configured, ``RlsGuardRunner``
  also applies the read-only guard's function denylist to the rewritten SQL,
  whatever ``database.read_only`` is. The engine runner then verifies on
  its execution connection that every referenced relation is a base table
  or an allowlisted metadata-only system view, and, on MySQL, that no called
  name matches a stored function or, where the database role can read the
  server's list of them, a loadable function. Fail-secure: any rewrite
  failure (parse error, scope-analysis error, missing/suspicious dynamic
  value, unprovable protected-table reference), any other view or
  unverifiable relation, and any failed catalog lookup blocks the query. The
  one exception is the loadable-function lookup, which lets the query run
  when the role may not read that list or the server runs with the
  Performance Schema off. It logs each of those two reasons at WARNING the
  first time it is seen in the process and at DEBUG after that, and
  ``sqllens serve`` and ``sqllens validate --check-db`` report the same
  condition as a startup warning.
* ``RuleSetGuardRunner`` (``safety/rule_sets.py``) — while a rule-set file
  is configured, limits every statement to the request's selected rule set:
  each listed table becomes a derived table of its listed columns, and any
  other table, catalog read or shape the guard cannot check is refused. It
  also applies the function denylist and the relation check whatever
  ``[[rls]]`` and ``database.read_only`` are, and ``RefusalRedactingRunner``
  keeps table, column and function names out of every guard's refusal text.
* Per-runner statement timeout (``SET SESSION MAX_EXECUTION_TIME`` on MySQL) —
  a server-side time bound.
* ``RowCapRunner`` — per-runner streaming via ``fetchmany`` stops at
  ``max_rows``; this decorator is the secondary belt-and-suspenders check
  on the returned DataFrame.
* ``assert_no_whole_row_select`` / ``WholeRowSelectGuardRunner`` — refuses a
  ``*`` or ``alias.*`` that expands a table or view before the query runs;
  composed beneath ``ResultMaskingRunner`` (and, with a rule-set file,
  ``RefusalRedactingRunner``) and outside every other runner, unless
  ``database.refuse_whole_row_selects`` is off.
* ``ResultMaskingRunner`` — outermost; replaces every value in a result
  column whose label matches the secret-word rule with ``[withheld]``.
"""

from __future__ import annotations

import inspect
import logging
from typing import TYPE_CHECKING

import pandas as pd

from sqllens.agent.capabilities.sql_runner import RunSqlToolArgs, SqlRunner
from sqllens.safety.limits import (
    MAX_ROWS_ATTR,
    TRUNCATED_ATTR,
    RowCapRunner,
    mark_truncation,
)
from sqllens.safety.masking import (
    MASKED_COLUMNS_ATTR,
    WITHHELD_PLACEHOLDER,
    ResultMaskingError,
    ResultMaskingRunner,
)
from sqllens.safety.readonly import (
    UnsafeSqlError,
    assert_no_denied_functions,
    assert_select_only,
    first_sql_keyword,
    is_introspection_query,
    is_read_shaped,
    sqlglot_dialect_for_url,
)
from sqllens.safety.rls import RlsError, apply_rls
from sqllens.safety.whole_row import (
    WholeRowSelectError,
    WholeRowSelectGuardRunner,
    assert_no_whole_row_select,
)

if TYPE_CHECKING:
    from sqllens.agent.core.tool import ToolContext
    from sqllens.config import RlsRule

logger = logging.getLogger(__name__)

__all__ = [
    "MASKED_COLUMNS_ATTR",
    "MAX_ROWS_ATTR",
    "TRUNCATED_ATTR",
    "WITHHELD_PLACEHOLDER",
    "ReadOnlyGuardRunner",
    "ResultMaskingError",
    "ResultMaskingRunner",
    "RlsError",
    "RlsGuardRunner",
    "RowCapRunner",
    "UnsafeSqlError",
    "WholeRowSelectError",
    "WholeRowSelectGuardRunner",
    "apply_rls",
    "assert_no_whole_row_select",
    "assert_select_only",
    "first_sql_keyword",
    "is_introspection_query",
    "is_read_shaped",
    "mark_truncation",
    "sqlglot_dialect_for_url",
]


class ReadOnlyGuardRunner(SqlRunner):
    """Decorator that runs ``assert_select_only`` before delegating execution.

    Composition keeps the agent's lifted code untouched — the guard is wired in
    at ``factory.build_sql_runner()`` based on ``cfg.database.read_only``.
    """

    def __init__(self, inner: SqlRunner, *, dialect: str | None = None) -> None:
        self._inner = inner
        self._dialect = dialect

    async def run_sql(
        self, args: RunSqlToolArgs, context: ToolContext, *, require_base_tables: bool = False
    ) -> pd.DataFrame:
        try:
            assert_select_only(args.sql, dialect=self._dialect)
        except UnsafeSqlError as e:
            # Surface as a normal exception — the agent's tool-result path will
            # convert it into a tool error visible to the LLM/client.
            raise UnsafeSqlError(f"refusing to execute non-SELECT SQL: {e}") from e
        except Exception as e:
            # Fail closed: any unexpected error from the parser layer (e.g. a
            # sqlglot AST shape change within the pinned version range) must
            # block the query, not escape as an unstructured crash. Same
            # invariant as "parse failure is unsafe". Log with a traceback so
            # a genuine guard logic bug is diagnosable — without this it would
            # be indistinguishable from a user typing bad SQL, visible only in
            # the LLM transcript.
            logger.warning(
                "read-only guard raised an unexpected %s; failing closed",
                type(e).__name__,
                exc_info=True,
            )
            # The exception's text stays in the log above, out of the refusal:
            # the refusal reaches the model and the client, and an unexpected
            # exception's message is not text SQL Lens vetted for them.
            raise UnsafeSqlError(
                f"refusing to execute SQL: read-only guard errored ({type(e).__name__})"
            ) from e
        options = {"require_base_tables": True} if require_base_tables else {}
        return await self._inner.run_sql(args, context, **options)


class RlsGuardRunner(SqlRunner):
    """Decorator that rewrites SQL to enforce row-level-security predicates.

    Mirrors :class:`ReadOnlyGuardRunner`'s fail-closed discipline: the rewrite
    runs in ``run_sql`` *before* delegating, and any failure to safely scope
    the query blocks it — the original, unfiltered SQL is never passed to the
    inner runner. Composed in ``factory.build_agent`` **ahead of** the
    read-only guard so the read-only guard validates the *rewritten* SQL.

    Dynamic predicate values are read from ``context.metadata`` (populated per
    request from caller-supplied MCP metadata). Static rules need no metadata
    and so are enforced on every transport, including stdio.

    With active rules, the rewritten SQL must pass the read-only guard's
    function denylist (``UnsafeSqlError``), and the inner runner must also
    verify relations and called functions on its execution connection; stored
    views and calls matching database-defined functions (as
    ``verify_base_tables`` scopes them) are refused rather than expanded.
    """

    def __init__(
        self,
        inner: SqlRunner,
        rules: list[RlsRule],
        *,
        dialect: str | None = None,
        skip_catalog_views: bool = False,
    ) -> None:
        executor = _relation_check_executor(inner)
        if rules and not _declares_relation_check(executor):
            # Checked once at construction so a runner that cannot verify
            # relations is a wiring error at startup, not a per-query failure.
            raise TypeError(
                f"{type(executor).__name__}.run_sql must declare the require_base_tables "
                "keyword to run beneath RlsGuardRunner"
            )
        self._inner = inner
        # Copied so a caller mutating its list cannot add rules the
        # construction check above never saw.
        self._rules = list(rules)
        self._dialect = dialect
        # True only beneath RuleSetGuardRunner (see apply_rls).
        self._skip_catalog_views = skip_catalog_views

    async def run_sql(
        self, args: RunSqlToolArgs, context: ToolContext, *, require_base_tables: bool = False
    ) -> pd.DataFrame:
        try:
            rewritten = apply_rls(
                args.sql,
                self._rules,
                dialect=self._dialect,
                metadata=context.metadata,
                skip_catalog_views=self._skip_catalog_views,
            )
        except RlsError as e:
            # Actionable safety signal — surface verbatim like UnsafeSqlError
            # so the calling agent gets a structured "blocked" result.
            raise RlsError(
                f"refusing to execute query: row-level security could not be "
                f"applied: {e}"
            ) from e
        except Exception as e:
            # Fail closed: any unexpected error from the rewrite layer (e.g. a
            # sqlglot AST shape change within the pinned version range) must
            # block the query, not escape as an unstructured crash or — worse —
            # fall through to an unfiltered execution. Same invariant as the
            # read-only guard. Log with a traceback so a genuine guard logic
            # bug is diagnosable rather than indistinguishable from bad input.
            logger.warning(
                "row-level-security guard raised an unexpected %s; failing closed",
                type(e).__name__,
                exc_info=True,
            )
            # The exception's text stays in the log above, out of the refusal:
            # the refusal reaches the model and the client, and an unexpected
            # exception's message is not text SQL Lens vetted for them.
            raise RlsError(
                f"refusing to execute query: row-level-security guard errored "
                f"({type(e).__name__})"
            ) from e
        if self._rules:
            _refuse_denied_functions(rewritten, self._dialect)
        options = {"require_base_tables": True} if self._rules or require_base_tables else {}
        return await self._inner.run_sql(
            args.model_copy(update={"sql": rewritten}), context, **options
        )


def _refuse_denied_functions(sql: str, dialect: str | None) -> None:
    """Apply the read-only guard's function denylist, whatever ``database.read_only`` is."""
    try:
        assert_no_denied_functions(sql, dialect=dialect)
    except UnsafeSqlError as e:
        raise UnsafeSqlError(f"refusing to execute SQL: {e}") from e
    except Exception as e:
        logger.warning(
            "row-level-security function denylist check raised an unexpected %s; failing closed",
            type(e).__name__,
            exc_info=True,
        )
        # The exception's text stays in the log above, out of the refusal.
        raise UnsafeSqlError(
            f"refusing to execute SQL: function denylist check errored ({type(e).__name__})"
        ) from e


def _relation_check_executor(runner: object) -> object:
    """Return the runner that receives ``require_base_tables`` beneath the guards.

    The SQL Lens wrappers only forward the requirement, so the runner that must
    honor it is the first one beneath them. Exact types only: a subclass may
    override ``run_sql`` without forwarding, so it is checked itself.
    """
    from sqllens.safety.rule_sets import RefusalRedactingRunner, RuleSetGuardRunner

    while type(runner) in (
        ResultMaskingRunner,
        RefusalRedactingRunner,
        WholeRowSelectGuardRunner,
        RuleSetGuardRunner,
        RlsGuardRunner,
        ReadOnlyGuardRunner,
        RowCapRunner,
    ):
        runner = runner._inner  # type: ignore[attr-defined]
    return runner


def _declares_relation_check(runner: object) -> bool:
    """True if ``runner.run_sql`` names a ``require_base_tables`` parameter.

    A bare ``**kwargs`` does not count: it accepts the keyword without
    showing that the runner acts on it.
    """
    try:
        params = inspect.signature(runner.run_sql).parameters  # type: ignore[attr-defined]
    except (AttributeError, TypeError, ValueError):
        return False
    param = params.get("require_base_tables")
    return param is not None and param.kind in (
        inspect.Parameter.KEYWORD_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    )
