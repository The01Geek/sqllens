"""Generic SQL query execution tool with dependency injection."""

import logging
from typing import Any, Dict, List, Optional, Type, cast
from sqllens.agent.core.tool import Tool, ToolContext, ToolResult
from sqllens.agent.components import (
    UiComponent,
    DataFrameComponent,
    NotificationComponent,
    ComponentType,
    SimpleTextComponent,
)
from sqllens.agent.capabilities.sql_runner import SqlRunner, RunSqlToolArgs
from sqllens.agent.capabilities.file_system import FileSystem
from sqllens.agent.tools._errors import (
    error_tool_result,
    run_sql_error_summary,
    run_sql_error_text,
)
from sqllens._executed_sql import written_sql
from sqllens._table_payload import run_sql_display_line
from sqllens.agent.markers import row_cap_marker_data
from sqllens.safety.limits import MAX_ROWS_ATTR, TRUNCATED_ATTR
from sqllens.safety.masking import MASKED_COLUMNS_ATTR
from sqllens.safety.readonly import first_sql_keyword, is_read_shaped
from sqllens.safety.rule_sets import refusal_logged

logger = logging.getLogger(__name__)


def _sql_error_result(text: str) -> ToolResult:
    """The failed ``run_sql`` result for ``text``, which the model and client may see."""
    return error_tool_result(
        text=text,
        llm_text=f"Error executing query: {text}",
        error_type="sql_error",
    )


class RunSqlTool(Tool[RunSqlToolArgs]):
    """Tool that executes SQL queries using an injected SqlRunner implementation."""

    def __init__(
        self,
        sql_runner: SqlRunner,
        file_system: Optional[FileSystem] = None,
        custom_tool_name: Optional[str] = None,
        custom_tool_description: Optional[str] = None,
        dialect: Optional[str] = None,
    ):
        """Initialize the tool with a SqlRunner implementation.

        Args:
            sql_runner: SqlRunner implementation that handles actual query execution
            file_system: Accepted for existing callers and ignored. The tool
                writes no files: query results stay in memory.
            custom_tool_name: Optional custom name for the tool (overrides default "run_sql")
            custom_tool_description: Optional custom description for the tool (overrides default description)
            dialect: sqlglot dialect of the configured database. Must match the
                dialect the runner classifies with, or a read the runner
                streamed could be reported as a row count.
        """
        self.sql_runner = sql_runner
        self._custom_name = custom_tool_name
        self._custom_description = custom_tool_description
        self.dialect = dialect

    @property
    def name(self) -> str:
        return self._custom_name if self._custom_name else "run_sql"

    @property
    def description(self) -> str:
        return (
            self._custom_description
            if self._custom_description
            else "Execute SQL queries against the configured database"
        )

    def get_args_schema(self) -> Type[RunSqlToolArgs]:
        return RunSqlToolArgs

    async def execute(self, context: ToolContext, args: RunSqlToolArgs) -> ToolResult:
        """Execute a SQL query using the injected SqlRunner."""
        if not args.sql.strip():
            logger.info(
                "run_sql refused an empty statement (request %r, conversation %r)",
                getattr(context, "request_id", None),
                getattr(context, "conversation_id", None),
            )
            return _sql_error_result("SQL is empty")

        try:
            # Use the injected SqlRunner to execute the query
            with written_sql(args.sql):
                df = await self.sql_runner.run_sql(args, context)

            query_type = first_sql_keyword(args.sql, self.dialect)

            if is_read_shaped(args.sql, self.dialect):
                # Read the truncation signal before branching so the empty
                # branch also surfaces the "re-issue narrower" hint instead of
                # silently reporting "no rows". The constants index the
                # producer-side ``df.attrs`` contract; the metadata dict below
                # uses the literal wire-format keys ``"truncated"`` and
                # ``"max_rows"`` so a future rename of those constants does not
                # accidentally rename the public JSON-RPC schema.
                row_cap_hit = bool(df.attrs.get(TRUNCATED_ATTR, False))
                cap_size = int(df.attrs.get(MAX_ROWS_ATTR, 0))
                truncation_note = ""
                if row_cap_hit:
                    truncation_note = (
                        f"\n\nResult truncated at {cap_size} rows. "
                        "Re-issue with an explicit LIMIT or narrower WHERE clause."
                    )

                raw_masked = df.attrs.get(MASKED_COLUMNS_ATTR) or []
                masked_columns = (
                    [raw_masked] if isinstance(raw_masked, str) else [str(c) for c in raw_masked]
                )
                masking_note = ""
                if masked_columns:
                    masking_note = (
                        "\n\nSQL Lens withheld the values in these columns: "
                        f"{', '.join(masked_columns)}. Tell the user these values "
                        "are hidden; do not try to retrieve them with another query."
                    )

                if df.empty:
                    result = (
                        "Query executed successfully. No rows returned."
                        f"{truncation_note}{masking_note}"
                    )
                    description = "No rows returned"
                    if row_cap_hit:
                        description += f" (truncated at row cap {cap_size})"
                    ui_component = UiComponent(
                        rich_component=DataFrameComponent(
                            rows=[],
                            columns=[],
                            title="Query Results",
                            description=description,
                        ),
                        simple_component=SimpleTextComponent(text=result),
                    )
                    metadata = {
                        "row_count": 0,
                        "columns": [],
                        "query_type": query_type,
                        "results": [],
                        "truncated": row_cap_hit,
                        "max_rows": cap_size,
                    }
                else:
                    # Convert DataFrame to records
                    results_data = df.to_dict("records")
                    columns = df.columns.tolist()
                    row_count = len(df)

                    # The CSV text is only the model's preview. It is built in
                    # memory and never written to disk.
                    results_preview = df.to_csv(index=False)
                    if len(results_preview) > 1000:
                        results_preview = (
                            results_preview[:1000]
                            + "\n(Results truncated to 1000 characters for preview.)"
                        )

                    description = (
                        f"SQL query returned {row_count} rows with {len(columns)} columns"
                    )
                    if row_cap_hit:
                        description += f" (truncated at row cap {cap_size})"
                    dataframe_component = DataFrameComponent.from_records(
                        records=cast(List[Dict[str, Any]], results_data),
                        title="Query Results",
                        description=description,
                        data=row_cap_marker_data(cap_size) if row_cap_hit else {},
                    )

                    display_line = run_sql_display_line(
                        dataframe_component, args.sql, self.dialect
                    )
                    if display_line:
                        display_line = "\n\n" + display_line
                    result = (
                        f"{results_preview}"
                        f"{truncation_note}{display_line}{masking_note}"
                    )

                    ui_component = UiComponent(
                        rich_component=dataframe_component,
                        simple_component=SimpleTextComponent(text=result),
                    )

                    metadata = {
                        "row_count": row_count,
                        "columns": columns,
                        "query_type": query_type,
                        "results": results_data,
                        "truncated": row_cap_hit,
                        "max_rows": cap_size,
                    }
            else:
                # For statements that are not read-shaped (INSERT, UPDATE, DELETE, etc.)
                # The SqlRunner should return a DataFrame with affected row count
                rows_affected = len(df) if not df.empty else 0
                result = (
                    f"Query executed successfully. {rows_affected} row(s) affected."
                )

                metadata = {"rows_affected": rows_affected, "query_type": query_type}
                ui_component = UiComponent(
                    rich_component=NotificationComponent(
                        type=ComponentType.NOTIFICATION, level="success", message=result
                    ),
                    simple_component=SimpleTextComponent(text=result),
                )

            return ToolResult(
                success=True,
                result_for_llm=result,
                ui_component=ui_component,
                metadata=metadata,
            )

        except Exception as e:
            # The result's ``error`` goes to the model and into the status card
            # the MCP client can receive, so it carries the exception's own
            # text only for one of SQL Lens's own refusals or a listed
            # query-text error. Driver text for a connection or login failure
            # names the database host, user and client address; it stays in
            # the server log, with the request and conversation it belongs to.
            # The statement is left out of that line: it can hold values from
            # the user's question.
            chosen = run_sql_error_text(e)
            if chosen.withheld:
                logger.error(
                    "run_sql failed (request %r, conversation %r); the model and "
                    "client were told %r",
                    getattr(context, "request_id", None),
                    getattr(context, "conversation_id", None),
                    chosen.text,
                    exc_info=e,
                )
            elif not refusal_logged(e):
                # The model and client see this error's own text, so the
                # operator gets a record of it too: its type and MySQL error
                # number, not its message, which can quote the statement.
                # RefusalRedactingRunner has already logged a refusal it marked.
                logger.info(
                    "run_sql failed (request %r, conversation %r): %s; the model and "
                    "client were told its own text",
                    getattr(context, "request_id", None),
                    getattr(context, "conversation_id", None),
                    run_sql_error_summary(e),
                )
            return _sql_error_result(chosen.text)
