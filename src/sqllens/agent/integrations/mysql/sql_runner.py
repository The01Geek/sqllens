"""MySQL implementation of SqlRunner interface."""

import logging
from typing import Optional
import pandas as pd

from sqllens._executed_sql import record_statement
from sqllens.agent.capabilities.sql_runner import SqlRunner, RunSqlToolArgs
from sqllens.agent.core.tool import ToolContext
from sqllens.agent.integrations.sql_threads import run_blocking_sql
# The row cap is read per call through effective_row_cap, not fixed at construction,
# because a per-request profile can narrow it without rebuilding the agent.
from sqllens.safety.limits import effective_row_cap, rows_to_capped_df
from sqllens.safety.readonly import is_read_shaped
from sqllens.safety.relations import verify_base_tables


_DEFAULT_MAX_ROWS = 10_000

logger = logging.getLogger(__name__)


class MySQLRunner(SqlRunner):
    """MySQL implementation of the SqlRunner interface."""

    def __init__(
        self,
        host: str,
        database: str,
        user: str,
        password: str,
        port: int = 3306,
        statement_timeout_ms: int = 0,
        max_rows: int = _DEFAULT_MAX_ROWS,
        read_only: bool = True,
        remove_sql_modes: frozenset[str] = frozenset(),
        **kwargs,
    ):
        """Initialize with MySQL connection parameters.

        Args:
            host: Database host address
            database: Database name
            user: Database user
            password: Database password
            port: Database port (default: 3306)
            statement_timeout_ms: Per-query timeout in milliseconds (0 disables)
            max_rows: Hard ceiling on rows returned per SELECT
            read_only: Force the session read-only regardless of the DB role
                (defence-in-depth backstop for the parser guard).
            remove_sql_modes: ``sql_mode`` flags removed from every query
                connection's session mode before the query runs, whatever
                ``read_only`` and ``statement_timeout_ms`` are; a failure to
                read or set the mode fails the query.
            **kwargs: Additional PyMySQL connection parameters
        """
        try:
            import pymysql.cursors

            self.pymysql = pymysql
        except ImportError as e:
            raise ImportError(
                "PyMySQL package is required. Install with: pip install pymysql"
            ) from e

        if statement_timeout_ms < 0:
            raise ValueError(
                f"statement_timeout_ms must be >= 0 (got {statement_timeout_ms}); "
                "use 0 to disable"
            )
        self.host = host
        self.database = database
        self.user = user
        self.password = password
        self.port = port
        self.kwargs = kwargs
        self._statement_timeout_ms = statement_timeout_ms
        self._max_rows = max_rows
        self._read_only = read_only
        self._remove_sql_modes = frozenset(mode.upper() for mode in remove_sql_modes)

    async def run_sql(
        self, args: RunSqlToolArgs, context: ToolContext, *, require_base_tables: bool = False
    ) -> pd.DataFrame:
        """Execute SQL query against MySQL database and return results as DataFrame.

        Args:
            args: SQL query arguments
            context: Tool execution context
            require_base_tables: Check relation types and called routines on this
                connection and refuse views, calls to stored or loadable
                functions, or failed catalog lookups before executing RLS SQL
                (``verify_base_tables`` names the one lookup that may be skipped).

        Returns:
            DataFrame with query results. For SELECTs, ``df.attrs['truncated']`` is True
            when the result was capped at ``max_rows`` and the agent should re-issue
            with a narrower WHERE / LIMIT.

        Raises:
            pymysql.Error: If query execution fails (including MAX_EXECUTION_TIME firing).
            SqlWorkersBusyError: If no SQL worker slot freed in time; the query
                never ran.
        """
        # The driver calls below block, so they run on the SQL worker pool and
        # the event loop stays free for health checks and other requests. See
        # ``sql_threads`` for its concurrency limit and cancellation behaviour.
        return await run_blocking_sql(
            self._run_sql_blocking, args, require_base_tables=require_base_tables
        )

    def _run_sql_blocking(
        self, args: RunSqlToolArgs, *, require_base_tables: bool
    ) -> pd.DataFrame:
        """Execute ``args.sql`` synchronously; called on a worker thread by ``run_sql``."""
        conn = self.pymysql.connect(
            host=self.host,
            user=self.user,
            password=self.password,
            database=self.database,
            port=self.port,
            **self.kwargs,
        )

        cursor = None
        try:
            conn.ping(reconnect=True)

            if self._read_only or self._statement_timeout_ms > 0 or self._remove_sql_modes:
                setup = conn.cursor()
                try:
                    if self._remove_sql_modes:
                        setup.execute("SELECT @@SESSION.sql_mode")
                        row = setup.fetchone()
                        if row is None:
                            raise RuntimeError("could not read the session sql_mode")
                        kept = [
                            mode
                            for mode in str(row[0] or "").split(",")
                            if mode and mode.upper() not in self._remove_sql_modes
                        ]
                        setup.execute("SET SESSION sql_mode = %s", (",".join(kept),))
                    if self._read_only:
                        # Force the session read-only regardless of the DB
                        # role — a guard miss still cannot mutate.
                        setup.execute("SET SESSION TRANSACTION READ ONLY")
                    if self._statement_timeout_ms > 0:
                        # MAX_EXECUTION_TIME (ms) only affects SELECTs in
                        # MySQL; for non-SELECTs the setting is a
                        # no-op (acceptable since the read-only guard rejects
                        # those upstream in production).
                        setup.execute(
                            "SET SESSION MAX_EXECUTION_TIME = %s",
                            (int(self._statement_timeout_ms),),
                        )
                finally:
                    setup.close()

            if require_base_tables:
                verify_base_tables(conn, args.sql, dialect="mysql")

            if is_read_shaped(args.sql, "mysql"):
                # SSDictCursor streams from the server instead of materialising the
                # whole result set in the driver. We deliberately do NOT call
                # cursor.close() on this path — PyMySQL's SSCursor.close() drains
                # every remaining row from the wire to keep the connection in sync,
                # which would defeat the row cap for huge result sets. The outer
                # ``finally: conn.close()`` tears the socket down server-side.
                cursor = conn.cursor(self.pymysql.cursors.SSDictCursor)
                cap = effective_row_cap(self._max_rows)
                statement = record_statement(args.sql)
                cursor.execute(args.sql)
                # A statement timeout can be raised here rather than by
                # execute, so "ok" must wait for the rows.
                rows = cursor.fetchmany(cap + 1)
                statement.status = "ok"
                return rows_to_capped_df(rows, cap)

            cursor = conn.cursor(self.pymysql.cursors.DictCursor)
            try:
                statement = record_statement(args.sql)
                cursor.execute(args.sql)
                conn.commit()
                statement.status = "ok"
                rows_affected = cursor.rowcount
            finally:
                # Log-and-swallow secondary exceptions on the write cleanup path
                # so the primary query error reaches RunSqlTool rather than
                # being masked by a secondary error from closing a cursor in an
                # indeterminate state.
                try:
                    cursor.close()
                except Exception:
                    logger.warning("cursor.close() failed during cleanup", exc_info=True)
            return pd.DataFrame({"rows_affected": [rows_affected]})

        finally:
            # Log-and-swallow secondary exceptions during connection teardown so
            # the primary query error (e.g. MAX_EXECUTION_TIME / lost-connection)
            # reaches RunSqlTool rather than being masked by a secondary
            # error (InterfaceError, BrokenPipeError) from closing a connection
            # in an indeterminate state. This is also the SELECT cleanup path:
            # the streaming SSDictCursor is deliberately left open (closing it
            # would drain the wire and defeat the row cap), so ``conn.close()``
            # is what tears the socket down. Cleanup failures are still worth a
            # breadcrumb for diagnosing chronic teardown problems.
            try:
                conn.close()
            except Exception:
                logger.warning("conn.close() failed during cleanup", exc_info=True)
