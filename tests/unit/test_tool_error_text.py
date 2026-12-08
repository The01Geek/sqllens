# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""What a failed tool call tells the model and the MCP client.

``ToolResult.error`` is what the agent loop sends to the model as the
``tool_result`` and copies into the status card that ``query_database``
returns to the client. The end-to-end tests drive the real ``Agent`` and the
real tools through ``query_database_impl_with_widgets`` with a SQL runner that
raises driver errors and a stub Anthropic client that records each request
payload, so they read the exact text each side receives. The rest call a tool's
``execute`` or the error-text classifier directly.
"""

from __future__ import annotations

import json
import logging
import re
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pandas as pd
import pymysql.err
import pytest
from anthropic.types import Message as AnthropicMessage
from pydantic import BaseModel

from sqllens.agent.capabilities.agent_memory import AgentMemory
from sqllens.agent.capabilities.sql_runner import RunSqlToolArgs, SqlRunner
from sqllens.agent.components import StatusBarUpdateComponent
from sqllens.agent.core import AgentConfig
from sqllens.agent.core.agent.agent import Agent
from sqllens.agent.core.agent.config import UiFeature, UiFeatures
from sqllens.agent.core.registry import TOOL_EXECUTION_FAILED_MESSAGE, ToolRegistry
from sqllens.agent.core.tool import Tool, ToolCall, ToolContext, ToolResult
from sqllens.agent.core.user import User
from sqllens.agent.factory import DEFAULT_USER_GROUP, _StaticUserResolver
from sqllens.agent.integrations.anthropic.llm import AnthropicLlmService
from sqllens.agent.integrations.chromadb.agent_memory import ChromaAgentMemory
from sqllens.agent.integrations.sql_threads import SqlWorkersBusyError
from sqllens.agent.tools import (
    EmitChartTool,
    EmitTextTool,
    RunSqlTool,
    SaveQuestionToolArgsTool,
    SaveTextMemoryTool,
    SearchSavedCorrectToolUsesTool,
)
from sqllens.agent.tools import emit_chart as emit_chart_module
from sqllens.agent.tools import emit_text as emit_text_module
from sqllens.agent.tools._errors import (
    ACCESS_ERROR_NUMBERS,
    ACCESS_ERROR_TEXT,
    CONNECTION_ERROR_TEXT,
    DATABASE_ERROR_TEXT,
    INTERNAL_ERROR_TEXT,
    NAME_ERROR_TEXTS,
    QUERY_TEXT_ERROR_NUMBERS,
    run_sql_error_text,
)
from sqllens.agent.tools.agent_memory import (
    SaveQuestionToolArgsParams,
    SaveTextMemoryParams,
    SearchSavedCorrectToolUsesParams,
)
from sqllens.config import AgentRuntimeConfig, RlsRule
from sqllens.conversation_store import BoundedConversationStore
from sqllens.safety import (
    ReadOnlyGuardRunner,
    ResultMaskingError,
    RlsError,
    RlsGuardRunner,
    UnsafeSqlError,
    WholeRowSelectError,
)
from sqllens.safety.rule_sets import (
    KIND_UNLISTED_TABLE,
    REDACTED_READ_ONLY,
    RefusalRedactingRunner,
    RuleSetRefusal,
)
from sqllens.tools import query_database as query_database_module
from sqllens.tools.query_database import (
    _MEMORY_UNAVAILABLE_MESSAGE,
    AgentRunError,
    query_database_impl_with_widgets,
)

from ._agent_stubs import StubAgentMemory
from ._config_builders import build_test_config

_HOST = "db-primary.internal.example"
_DB_USER = "report_reader"
_CLIENT_ADDRESS = "10.20.30.40"
_CONVERSATION = "conv-errors"

_CONNECT_ERROR = pymysql.err.OperationalError(
    2003, f"Can't connect to MySQL server on '{_HOST}' ([Errno 111] Connection refused)"
)
_LOGIN_ERROR = pymysql.err.OperationalError(
    1045, f"Access denied for user '{_DB_USER}'@'{_CLIENT_ADDRESS}' (using password: YES)"
)
_TABLE_DENIED_ERROR = pymysql.err.OperationalError(
    1142, f"SELECT command denied to user '{_DB_USER}'@'{_CLIENT_ADDRESS}' for table 'payroll'"
)
# MySQL publishes 1105 as the fixed text "Unknown error" and sends it with text
# of its own: an XPATH function's error repeats its argument, here the session
# user, and can as easily repeat a value read from a row.
_XPATH_ERROR = pymysql.err.OperationalError(
    1105, f"XPATH syntax error: '~{_DB_USER}@{_CLIENT_ADDRESS}'"
)
_SYNTAX_ERROR = pymysql.err.ProgrammingError(
    1064,
    "You have an error in your SQL syntax; check the manual that corresponds to your "
    "MySQL server version for the right syntax to use near 'FORM orders' at line 1",
)


@pytest.fixture(autouse=True)
def _reset_conversation_queues():
    query_database_module._CONVERSATION_QUEUES.clear()
    yield
    query_database_module._CONVERSATION_QUEUES.clear()


class _Messages:
    """Stub ``client.messages``: replays ``script``, one content list per request."""

    def __init__(self, script: list[list[dict[str, Any]]]) -> None:
        self._script = script
        self.requests: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> AnthropicMessage:
        self.requests.append(deepcopy(kwargs))
        content = self._script[min(len(self.requests), len(self._script)) - 1]
        wants_tool = any(block["type"] == "tool_use" for block in content)
        return AnthropicMessage.model_validate({
            "id": f"msg-{len(self.requests)}",
            "role": "assistant",
            "model": "claude-opus-5-5",
            "content": content,
            "stop_reason": "tool_use" if wants_tool else "end_turn",
            "stop_sequence": None,
            "type": "message",
            "usage": {"input_tokens": 10, "output_tokens": 5},
        })


def _call(tool: str, arguments: dict[str, Any], id_: str = "toolu_1") -> list[dict[str, Any]]:
    return [{"type": "tool_use", "id": id_, "name": tool, "input": arguments}]


def _run_sql(sql: str, id_: str = "toolu_1") -> list[dict[str, Any]]:
    return _call("run_sql", {"sql": sql}, id_)


_REPLY = [{"type": "text", "text": "The query could not be run."}]


class _ScriptedRunner(SqlRunner):
    """Raises or returns each outcome in turn; records the SQL and context it was given."""

    def __init__(self, *outcomes: Exception | pd.DataFrame) -> None:
        self._outcomes = list(outcomes)
        self.statements: list[str] = []
        self.contexts: list[ToolContext] = []

    async def run_sql(
        self, args: RunSqlToolArgs, context: ToolContext, *, require_base_tables: bool = False
    ) -> pd.DataFrame:
        self.statements.append(args.sql)
        self.contexts.append(context)
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _agent(
    tools: list[Tool[Any]],
    script: list[list[dict[str, Any]]],
    memory: AgentMemory | None = None,
) -> tuple[Agent, _Messages, BoundedConversationStore]:
    service = AnthropicLlmService(api_key="test-key")
    messages = _Messages(script)
    service._client = SimpleNamespace(messages=messages)
    registry = ToolRegistry()
    for tool in tools:
        registry.register_local_tool(tool, access_groups=[DEFAULT_USER_GROUP])
    # Same UI-feature grant as factory.build_agent, so the tool status cards the
    # MCP layer reads are emitted exactly as in production.
    ui_features = UiFeatures()
    ui_features.register_feature(
        UiFeature.UI_FEATURE_SHOW_TOOL_ARGUMENTS,
        [
            *ui_features.feature_group_access.get(UiFeature.UI_FEATURE_SHOW_TOOL_ARGUMENTS, []),
            DEFAULT_USER_GROUP,
        ],
    )
    store = BoundedConversationStore()
    agent = Agent(
        llm_service=service,
        tool_registry=registry,
        user_resolver=_StaticUserResolver(),
        agent_memory=memory or StubAgentMemory(),
        conversation_store=store,
        config=AgentConfig(
            max_tool_iterations=5,
            max_tokens=4096,
            ui_features=ui_features,
            stream_responses=False,
        ),
    )
    return agent, messages, store


def _sql_tool(runner: SqlRunner) -> RunSqlTool:
    return RunSqlTool(sql_runner=runner, dialect="mysql")


@pytest.fixture
def cfg(tmp_path: Path):
    # show_details on: the failed call also returns the agent trace, the
    # widest client-visible surface.
    return build_test_config(
        persist_dir=tmp_path / "chroma", agent=AgentRuntimeConfig(show_details=True)
    )


def _tool_results(messages: _Messages) -> list[str]:
    """Every ``tool_result`` content in the last request the model received."""
    found: list[str] = []
    for message in messages.requests[-1]["messages"]:
        if isinstance(message["content"], str):
            continue
        for block in message["content"]:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                found.append(block["content"])
    return found


async def _failed_turn(cfg: Any, agent: Agent) -> str:
    """Run one failing turn; return everything the MCP client can receive from it."""
    with pytest.raises(AgentRunError) as excinfo:
        await query_database_impl_with_widgets(
            cfg, "orders by month", conversation_id=_CONVERSATION, agent=agent
        )
    error = excinfo.value
    # show_details is on, so the failed step's error is in the trace too.
    assert error.agent_trace is not None
    assert any(step.get("error") for step in error.agent_trace["steps"])
    return json.dumps(
        {"message": str(error), "trace": error.agent_trace, "query": error.query_info},
        default=str,
    )


async def _stored_history(store: BoundedConversationStore) -> str:
    user = await _StaticUserResolver().resolve_user(None)
    conversation = await store.get_conversation(_CONVERSATION, user)
    assert conversation is not None
    return json.dumps([message.content for message in conversation.messages], default=str)


def _assert_names_request_and_conversation(record: logging.LogRecord) -> None:
    """The log line names the turn's request ID and conversation ID."""
    message = record.getMessage()
    assert re.search(r"\(request '[^']+', conversation ", message), message
    assert f"conversation {_CONVERSATION!r})" in message


def _run_sql_log(caplog: pytest.LogCaptureFixture) -> list[BaseException | None]:
    """The exception attached to each record ``RunSqlTool`` logged."""
    return [
        record.exc_info[1] if record.exc_info else None
        for record in caplog.records
        if record.name == "sqllens.agent.tools.run_sql"
    ]


# ---------------------------------------------------------------------------
# run_sql through the real Agent
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raised", "fixed_text", "private"),
    [
        (
            _CONNECT_ERROR,
            "the database could not be reached; see server logs (MySQL error 2003)",
            [_HOST, "Errno 111"],
        ),
        (
            _LOGIN_ERROR,
            "the database denied access; see server logs (MySQL error 1045)",
            [_DB_USER, _CLIENT_ADDRESS],
        ),
        (
            _TABLE_DENIED_ERROR,
            "the database user cannot read a table this query names, or no table has that "
            "name; see server logs (MySQL error 1142)",
            [_DB_USER, _CLIENT_ADDRESS, "payroll"],
        ),
        (
            _XPATH_ERROR,
            "the database reported an error; see server logs (MySQL error 1105)",
            [_DB_USER, _CLIENT_ADDRESS, "XPATH"],
        ),
    ],
    ids=["connection", "login", "table-privilege", "reused-number"],
)
async def test_withheld_driver_errors_reach_no_one_but_the_log(
    cfg: Any,
    caplog: pytest.LogCaptureFixture,
    raised: Exception,
    fixed_text: str,
    private: list[str],
) -> None:
    runner = _ScriptedRunner(raised)
    agent, messages, store = _agent(
        [_sql_tool(runner)], [_run_sql("SELECT id FROM orders"), _REPLY]
    )

    with caplog.at_level(logging.ERROR, logger="sqllens.agent.tools.run_sql"):
        client_text = await _failed_turn(cfg, agent)

    assert runner.statements == ["SELECT id FROM orders"]
    # The model's tool_result is exactly the fixed text.
    assert _tool_results(messages) == [fixed_text]
    assert f"Tool failed: {fixed_text}" in client_text
    everything_sent_to_the_model = json.dumps(messages.requests, default=str)
    history = await _stored_history(store)
    for term in private:
        assert term not in client_text
        assert term not in everything_sent_to_the_model
        assert term not in history
    # The raw exception is kept, in the server log only.
    assert _run_sql_log(caplog) == [raised]
    # The log line says which request and conversation it belongs to, and
    # leaves the statement out.
    (record,) = [r for r in caplog.records if r.name == "sqllens.agent.tools.run_sql"]
    (context,) = runner.contexts
    assert context.conversation_id == _CONVERSATION
    assert context.request_id
    assert f"request {context.request_id!r}, conversation {_CONVERSATION!r}" in (
        record.getMessage()
    )
    assert "SELECT" not in record.getMessage()


async def test_syntax_error_reaches_the_model_unchanged_and_it_corrects(
    cfg: Any, caplog: pytest.LogCaptureFixture
) -> None:
    runner = _ScriptedRunner(_SYNTAX_ERROR, pd.DataFrame({"id": [1, 2]}))
    agent, messages, _ = _agent(
        [_sql_tool(runner)],
        [
            _run_sql("SELECT id FORM orders", "toolu_1"),
            _run_sql("SELECT id FROM orders", "toolu_2"),
            [{"type": "text", "text": "Two orders."}],
        ],
    )

    with caplog.at_level(logging.INFO, logger="sqllens.agent.tools.run_sql"):
        markdown, *_ = await query_database_impl_with_widgets(
            cfg, "orders", conversation_id=_CONVERSATION, agent=agent
        )

    assert runner.statements == ["SELECT id FORM orders", "SELECT id FROM orders"]
    # The second request carried the driver's text for the first call, unchanged.
    first_result = messages.requests[1]["messages"][-1]["content"][0]
    assert first_result["type"] == "tool_result"
    assert first_result["content"] == str(_SYNTAX_ERROR)
    assert "near 'FORM orders' at line 1" in first_result["content"]
    # The corrected query's success supersedes the error: a normal answer.
    assert "| 1 |" in markdown
    assert "Two orders." in markdown
    # A query-text error is ordinary self-correction, so it is logged at INFO,
    # by type and error number: its message quotes the statement.
    (record,) = [r for r in caplog.records if r.name == "sqllens.agent.tools.run_sql"]
    assert record.levelno == logging.INFO
    assert record.exc_info is None
    assert "ProgrammingError 1064" in record.getMessage()
    assert "FORM" not in record.getMessage()
    _assert_names_request_and_conversation(record)


class _VendorDriverError(Exception):
    """An exception type the classifier has never heard of."""


@pytest.mark.parametrize(
    "raised",
    [
        _VendorDriverError(f"could not open socket to {_HOST}:3306"),
        OSError(13, "Permission denied", "/srv/sqllens-data/tls/client-key.pem"),
        # Classified by type, never by text: a look-alike message earns nothing.
        RuntimeError(str(_SYNTAX_ERROR)),
    ],
    ids=["unknown-type", "os-error", "look-alike-text"],
)
async def test_unrecognized_exception_gives_the_internal_error_text(
    cfg: Any, caplog: pytest.LogCaptureFixture, raised: Exception
) -> None:
    runner = _ScriptedRunner(raised)
    agent, messages, _ = _agent(
        [_sql_tool(runner)], [_run_sql("SELECT id FROM orders"), _REPLY]
    )

    with caplog.at_level(logging.ERROR, logger="sqllens.agent.tools.run_sql"):
        client_text = await _failed_turn(cfg, agent)

    assert _tool_results(messages) == [INTERNAL_ERROR_TEXT]
    assert f"Tool failed: {INTERNAL_ERROR_TEXT}" in client_text
    for term in (_HOST, "/srv/sqllens-data", "FORM orders"):
        assert term not in client_text
        assert term not in json.dumps(messages.requests, default=str)
    assert _run_sql_log(caplog) == [raised]


async def test_guard_refusal_reaches_the_model_and_client_unchanged(cfg: Any) -> None:
    refusal = "refusing to execute non-SELECT SQL: only SELECT statements are allowed (got Delete)"
    runner = _ScriptedRunner(UnsafeSqlError(refusal))
    agent, messages, _ = _agent(
        [_sql_tool(runner)], [_run_sql("DELETE FROM orders"), _REPLY]
    )

    client_text = await _failed_turn(cfg, agent)

    assert _tool_results(messages) == [refusal]
    assert f"Tool failed: {refusal}" in client_text


_GUARD_BUG_TEXT = "guard internals at /srv/sqllens-data/state.bin"
_ORDERS_RULE = RlsRule(table="orders", column="tenant_id", value="alpha")


def _raise_guard_bug(*_args: object, **_kwargs: object) -> Any:
    raise RuntimeError(_GUARD_BUG_TEXT)


@pytest.mark.parametrize(
    ("patched", "build_guard", "logger_name"),
    [
        (
            "sqllens.safety.assert_select_only",
            lambda inner: ReadOnlyGuardRunner(inner, dialect="mysql"),
            "sqllens.safety",
        ),
        (
            "sqllens.safety.apply_rls",
            lambda inner: RlsGuardRunner(inner, [_ORDERS_RULE], dialect="mysql"),
            "sqllens.safety",
        ),
        (
            "sqllens.safety.assert_no_denied_functions",
            lambda inner: RlsGuardRunner(inner, [_ORDERS_RULE], dialect="mysql"),
            "sqllens.safety",
        ),
        (
            "sqllens.safety.rls.traverse_scope",
            lambda inner: RlsGuardRunner(inner, [_ORDERS_RULE], dialect="mysql"),
            "sqllens.safety.rls",
        ),
    ],
    ids=["read-only-guard", "rls-guard", "function-denylist", "rls-scope-analysis"],
)
async def test_guard_that_errors_names_only_the_exception_type(
    cfg: Any,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    patched: str,
    build_guard: Any,
    logger_name: str,
) -> None:
    """A guard's unexpected exception is refused by type; its message stays in the log."""
    monkeypatch.setattr(patched, _raise_guard_bug)
    runner = _ScriptedRunner(pd.DataFrame())
    agent, messages, store = _agent(
        [_sql_tool(build_guard(runner))], [_run_sql("SELECT id FROM orders"), _REPLY]
    )

    with caplog.at_level(logging.WARNING, logger=logger_name):
        client_text = await _failed_turn(cfg, agent)

    assert runner.statements == []
    (tool_result,) = _tool_results(messages)
    assert tool_result.startswith("refusing to execute")
    assert "(RuntimeError)" in tool_result
    everything_sent_to_the_model = json.dumps(messages.requests, default=str)
    history = await _stored_history(store)
    for surface in (client_text, everything_sent_to_the_model, history):
        assert "guard internals" not in surface
        assert "/srv/sqllens-data" not in surface
    # The message is kept, in the server log only.
    logged = [
        record.exc_info[1]
        for record in caplog.records
        if record.name == logger_name and record.exc_info
    ]
    assert any(str(exc) == _GUARD_BUG_TEXT for exc in logged)


async def test_rule_set_redaction_is_what_the_tool_returns() -> None:
    """With a rule-set file the redactor's text, and only it, is the tool's error."""
    named = UnsafeSqlError(
        "refusing to execute non-SELECT SQL: only SELECT statements are allowed (got Delete)"
    )
    listed = RuleSetRefusal(KIND_UNLISTED_TABLE, "table payroll is not listed")
    context = ToolContext.model_construct()

    for raised, expected in ((named, REDACTED_READ_ONLY), (listed, str(listed))):
        tool = _sql_tool(RefusalRedactingRunner(_ScriptedRunner(raised)))
        result = await tool.execute(context, RunSqlToolArgs(sql="SELECT id FROM payroll"))
        assert result.success is False
        assert result.error == expected
        assert result.result_for_llm == f"Error executing query: {expected}"
        assert "payroll" not in result.error

    # A database error the redactor lets through is still classified by the tool.
    tool = _sql_tool(RefusalRedactingRunner(_ScriptedRunner(_TABLE_DENIED_ERROR)))
    result = await tool.execute(context, RunSqlToolArgs(sql="SELECT id FROM payroll"))
    assert result.error == f"{NAME_ERROR_TEXTS[1142]} (MySQL error 1142)"


_RUN_SQL_LOGGER = "sqllens.agent.tools.run_sql"


def _tool_context() -> ToolContext:
    return ToolContext(
        user=User(id="u", group_memberships=[DEFAULT_USER_GROUP]),
        conversation_id=_CONVERSATION,
        request_id="req-1",
        agent_memory=StubAgentMemory(),
    )


@pytest.mark.parametrize(
    ("raised", "summary"),
    [
        (pymysql.err.OperationalError(3024, "Query execution was interrupted"), "3024"),
        (UnsafeSqlError("refusing to execute non-SELECT SQL: only SELECT"), "UnsafeSqlError"),
        (SqlWorkersBusyError(), "SqlWorkersBusyError"),
    ],
    ids=["statement-timeout", "guard-refusal", "workers-busy"],
)
async def test_passed_through_run_sql_failure_is_logged_at_info(
    caplog: pytest.LogCaptureFixture, raised: Exception, summary: str
) -> None:
    tool = _sql_tool(_ScriptedRunner(raised))
    with caplog.at_level(logging.INFO, logger=_RUN_SQL_LOGGER):
        result = await tool.execute(_tool_context(), RunSqlToolArgs(sql="SELECT id FROM orders"))

    assert result.error == str(raised)
    (record,) = [r for r in caplog.records if r.name == _RUN_SQL_LOGGER]
    assert record.levelno == logging.INFO
    assert summary in record.getMessage()
    assert "request 'req-1'" in record.getMessage()
    assert f"conversation {_CONVERSATION!r}" in record.getMessage()
    # Neither the statement nor the error's message is logged.
    assert "orders" not in record.getMessage()
    message_parts = [str(raised), *(arg for arg in raised.args if isinstance(arg, str))]
    for part in message_parts:
        assert part not in record.getMessage()


async def test_refusal_the_redactor_logged_is_not_logged_again(
    caplog: pytest.LogCaptureFixture,
) -> None:
    refusal = UnsafeSqlError("refusing to execute non-SELECT SQL: only SELECT")
    tool = _sql_tool(RefusalRedactingRunner(_ScriptedRunner(refusal)))
    with caplog.at_level(logging.INFO):
        result = await tool.execute(_tool_context(), RunSqlToolArgs(sql="SELECT 1"))

    assert result.error == REDACTED_READ_ONLY
    assert [r for r in caplog.records if r.name == _RUN_SQL_LOGGER] == []
    # The redactor's line is then the refusal's only record, so it names the
    # request and the conversation as the tool's own line would have.
    (record,) = [r for r in caplog.records if r.name == "sqllens.safety.rule_sets"]
    assert "request 'req-1'" in record.getMessage()
    assert f"conversation {_CONVERSATION!r}" in record.getMessage()


async def test_rule_set_refusal_the_guard_logged_is_not_logged_again(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The redactor marks a rule-set refusal too; its guard logged the reason."""
    refusal = RuleSetRefusal(KIND_UNLISTED_TABLE, "table payroll is not listed")
    tool = _sql_tool(RefusalRedactingRunner(_ScriptedRunner(refusal)))
    with caplog.at_level(logging.INFO):
        result = await tool.execute(_tool_context(), RunSqlToolArgs(sql="SELECT 1"))

    assert result.error == str(refusal)
    assert [r for r in caplog.records if r.name == _RUN_SQL_LOGGER] == []


async def test_empty_statement_refusal_is_logged_at_info(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO, logger=_RUN_SQL_LOGGER):
        result = await _sql_tool(_ScriptedRunner()).execute(
            _tool_context(), RunSqlToolArgs(sql="   ")
        )

    assert result.error == "SQL is empty"
    (record,) = [r for r in caplog.records if r.name == _RUN_SQL_LOGGER]
    assert record.levelno == logging.INFO
    assert "empty statement" in record.getMessage()
    assert "request 'req-1'" in record.getMessage()


async def test_every_field_of_a_failed_run_sql_result_is_sanitized() -> None:
    """``error``, ``result_for_llm`` and the error notification carry one text."""
    tool = _sql_tool(_ScriptedRunner(_CONNECT_ERROR))
    result = await tool.execute(ToolContext.model_construct(), RunSqlToolArgs(sql="SELECT 1"))

    assert result.success is False
    expected = f"{CONNECTION_ERROR_TEXT} (MySQL error 2003)"
    assert result.error == expected
    assert result.result_for_llm == f"Error executing query: {expected}"
    assert result.metadata["error_type"] == "sql_error"
    assert _HOST not in result.model_dump_json()


async def test_empty_sql_is_refused_before_the_runner() -> None:
    runner = _ScriptedRunner()
    result = await _sql_tool(runner).execute(
        ToolContext.model_construct(), RunSqlToolArgs(sql="   ")
    )
    assert result.success is False
    assert result.error == "SQL is empty"
    assert runner.statements == []


# ---------------------------------------------------------------------------
# emit_text / emit_chart through the real Agent
# ---------------------------------------------------------------------------


class _Exploding:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        raise RuntimeError(f"kaboom while rendering for {_HOST}")


_CHART_ARGUMENTS = {
    "chart_type": "bar",
    "title": "Sales",
    "x": {"field": "month", "label": "Month", "type": "category"},
    "y": {"field": "sales", "label": "Sales", "type": "value"},
    "data": [{"month": "2025-01", "sales": 1200}],
}


@pytest.mark.parametrize(
    ("tool", "module", "component", "arguments", "expected"),
    [
        (
            EmitTextTool,
            emit_text_module,
            "RichTextComponent",
            {"text": "Sales rose."},
            "Error emitting text: internal error; see server logs",
        ),
        (
            EmitChartTool,
            emit_chart_module,
            "ChartComponent",
            _CHART_ARGUMENTS,
            "Error emitting chart: internal error; see server logs",
        ),
    ],
    ids=["emit_text", "emit_chart"],
)
async def test_emit_tool_failure_text_is_fixed_for_model_and_client(
    cfg: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tool: type[Tool[Any]],
    module: Any,
    component: str,
    arguments: dict[str, Any],
    expected: str,
) -> None:
    monkeypatch.setattr(module, component, _Exploding)
    instance = tool()
    agent, messages, _ = _agent([instance], [_call(instance.name, arguments), _REPLY])

    with caplog.at_level(logging.ERROR, logger=module.__name__):
        client_text = await _failed_turn(cfg, agent)

    assert _tool_results(messages) == [expected]
    assert f"Tool failed: {expected}" in client_text
    assert "kaboom" not in client_text
    assert "kaboom" not in json.dumps(messages.requests, default=str)
    # The traceback, with the raw text, is in the server log, in a line that
    # names the request and the conversation.
    (record,) = [
        r for r in caplog.records if r.name == module.__name__ and r.exc_info
    ]
    assert "kaboom" in str(record.exc_info[1])
    _assert_names_request_and_conversation(record)


# ---------------------------------------------------------------------------
# The memory tools through the real Agent
# ---------------------------------------------------------------------------

_STORE_PATH = "/srv/sqllens-data/chroma"
_STORE_ERROR_TEXT = (
    f"error returned from database: (code: 14) unable to open database file "
    f"{_STORE_PATH}/chroma.sqlite3"
)
_MEMORY_LOGGER = "sqllens.agent.tools.agent_memory"
_WORKFLOW_LOGGER = "sqllens.agent.core.workflow.default"


class _FailingStoreMemory(StubAgentMemory):
    """A memory whose store raises on every tool-facing call, naming its path."""

    def __init__(self) -> None:
        super().__init__()
        self.raised: list[Exception] = []

    def _fail(self) -> Exception:
        exc = RuntimeError(_STORE_ERROR_TEXT)
        self.raised.append(exc)
        return exc

    async def save_tool_usage(self, *args: Any, **kwargs: Any) -> None:
        raise self._fail()

    async def save_text_memory(self, *args: Any, **kwargs: Any) -> Any:
        raise self._fail()

    async def search_similar_usage(self, *args: Any, **kwargs: Any) -> list[Any]:
        raise self._fail()


@pytest.mark.parametrize(
    ("tool", "arguments", "expected"),
    [
        (
            SearchSavedCorrectToolUsesTool,
            {"question": "orders by month"},
            f"Failed to search memories: {INTERNAL_ERROR_TEXT}",
        ),
        (
            SaveQuestionToolArgsTool,
            {"question": "orders by month", "tool_name": "run_sql", "args": {"sql": "SELECT 1"}},
            f"Failed to save memory: {INTERNAL_ERROR_TEXT}",
        ),
        (
            SaveTextMemoryTool,
            {"content": "An order belongs to one customer."},
            f"Failed to save text memory: {INTERNAL_ERROR_TEXT}",
        ),
    ],
    ids=["search", "save-question", "save-text"],
)
async def test_memory_tool_store_failure_reaches_no_one_but_the_log(
    cfg: Any,
    caplog: pytest.LogCaptureFixture,
    tool: type[Tool[Any]],
    arguments: dict[str, Any],
    expected: str,
) -> None:
    memory = _FailingStoreMemory()
    instance = tool()
    agent, messages, store = _agent(
        [instance], [_call(instance.name, arguments), _REPLY], memory=memory
    )

    with caplog.at_level(logging.ERROR, logger=_MEMORY_LOGGER):
        client_text = await _failed_turn(cfg, agent)

    assert _tool_results(messages) == [expected]
    assert f"Tool failed: {expected}" in client_text
    everything_sent_to_the_model = json.dumps(messages.requests, default=str)
    history = await _stored_history(store)
    for term in (_STORE_PATH, "chroma.sqlite3", "unable to open"):
        assert term not in client_text
        assert term not in everything_sent_to_the_model
        assert term not in history
    # The store's exception is kept, in the server log only.
    logged = [
        record.exc_info[1]
        for record in caplog.records
        if record.name == _MEMORY_LOGGER and record.exc_info
    ]
    assert logged == memory.raised
    assert len(logged) == 1
    (record,) = [r for r in caplog.records if r.name == _MEMORY_LOGGER and r.exc_info]
    _assert_names_request_and_conversation(record)


class _AdminUserResolver(_StaticUserResolver):
    async def resolve_user(self, request_context: Any) -> User:
        user = await super().resolve_user(request_context)
        return user.model_copy(update={"group_memberships": [*user.group_memberships, "admin"]})


class _FailingCommandMemory(StubAgentMemory):
    """A memory whose store raises, naming its path, on the slash commands' calls."""

    def __init__(self) -> None:
        super().__init__()
        self.raised: list[Exception] = []

    def _fail(self) -> Exception:
        exc = RuntimeError(_STORE_ERROR_TEXT)
        self.raised.append(exc)
        return exc

    async def get_recent_memories(self, *args: Any, **kwargs: Any) -> list[Any]:
        raise self._fail()

    async def delete_by_id(self, *args: Any, **kwargs: Any) -> bool:
        raise self._fail()


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("/memories", f"Failed to get recent memories: {INTERNAL_ERROR_TEXT}"),
        ("/delete mem-1", f"Failed to delete memory: {INTERNAL_ERROR_TEXT}"),
    ],
    ids=["memories", "delete"],
)
async def test_memory_command_store_failure_reaches_no_one_but_the_log(
    cfg: Any, caplog: pytest.LogCaptureFixture, command: str, expected: str
) -> None:
    memory = _FailingCommandMemory()
    agent, messages, _ = _agent([], [], memory=memory)
    # The commands are admin-only, and no user resolver SQL Lens ships grants
    # the admin group; a programmatic caller's resolver can.
    agent.user_resolver = _AdminUserResolver()

    # The failure is an error result (``AgentRunError`` becomes ``isError``),
    # not an answer.
    with (
        caplog.at_level(logging.ERROR, logger=_WORKFLOW_LOGGER),
        pytest.raises(AgentRunError) as excinfo,
    ):
        await query_database_impl_with_widgets(
            cfg, command, conversation_id=_CONVERSATION, agent=agent
        )

    error = excinfo.value
    assert str(error) == f"SQL execution error: {expected}"
    client_text = json.dumps(
        {"message": str(error), "trace": error.agent_trace, "query": error.query_info},
        default=str,
    )
    # The command is answered without the model.
    assert messages.requests == []
    for term in (_STORE_PATH, "chroma.sqlite3", "unable to open"):
        assert term not in client_text
    # The store's exception is kept, in the server log only.
    logged = [
        record.exc_info[1]
        for record in caplog.records
        if record.name == _WORKFLOW_LOGGER and record.exc_info
    ]
    assert logged == memory.raised
    assert len(logged) == 1
    # The log line is the only record of the failure: it names its conversation.
    (record,) = [r for r in caplog.records if r.name == _WORKFLOW_LOGGER]
    assert f"conversation {_CONVERSATION!r}" in record.getMessage()


@pytest.mark.parametrize(
    ("tool", "params"),
    [
        (SearchSavedCorrectToolUsesTool, SearchSavedCorrectToolUsesParams(question="q")),
        (SaveQuestionToolArgsTool, SaveQuestionToolArgsParams(question="q", tool_name="run_sql")),
        (SaveTextMemoryTool, SaveTextMemoryParams(content="note")),
    ],
    ids=["search", "save-question", "save-text"],
)
async def test_every_field_of_a_failed_memory_tool_result_is_fixed_text(
    tool: type[Tool[Any]], params: Any
) -> None:
    context = ToolContext(
        user=User(id="u", group_memberships=[DEFAULT_USER_GROUP]),
        conversation_id="c",
        request_id="r",
        agent_memory=_FailingStoreMemory(),
    )
    result = await tool().execute(context, params)

    assert result.success is False
    assert result.error == result.result_for_llm
    assert result.error.endswith(f": {INTERNAL_ERROR_TEXT}")
    assert result.metadata["error_type"] == "memory_error"
    # The failure is still shown as a status-bar update, now with fixed detail.
    rich = result.ui_component.rich_component
    assert isinstance(rich, StatusBarUpdateComponent)
    assert (rich.status, rich.detail) == ("error", INTERNAL_ERROR_TEXT)
    assert _STORE_PATH not in result.model_dump_json()


async def test_store_that_cannot_be_opened_is_still_the_memory_unavailable_error(
    cfg: Any, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The ``open_error`` path is unchanged; the model no longer reads the store's text."""
    memory = ChromaAgentMemory(persist_directory=str(tmp_path / "chroma"))
    tool = SearchSavedCorrectToolUsesTool()
    agent, messages, _ = _agent(
        [tool], [_call(tool.name, {"question": "orders by month"}), _REPLY], memory=memory
    )

    with (
        patch("chromadb.PersistentClient", side_effect=RuntimeError(_STORE_ERROR_TEXT)),
        caplog.at_level(logging.ERROR, logger=_MEMORY_LOGGER),
    ):
        client_text = await _failed_turn(cfg, agent)

    assert isinstance(memory.open_error, RuntimeError)
    # The client still gets query_database's fixed memory-unavailable message.
    assert json.loads(client_text)["message"] == _MEMORY_UNAVAILABLE_MESSAGE
    assert _tool_results(messages) == [f"Failed to search memories: {INTERNAL_ERROR_TEXT}"]
    for term in (_STORE_PATH, "chroma.sqlite3", "unable to open"):
        assert term not in client_text
        assert term not in json.dumps(messages.requests, default=str)
    assert any(
        record.name == _MEMORY_LOGGER
        and record.exc_info
        and _STORE_PATH in str(record.exc_info[1])
        for record in caplog.records
    )


# ---------------------------------------------------------------------------
# A tool that raises: the registry's backstop
# ---------------------------------------------------------------------------


class _NoArgs(BaseModel):
    pass


class _RaisingTool(Tool[_NoArgs]):
    """A tool that lets an exception escape ``execute``."""

    @property
    def name(self) -> str:
        return "raising_tool"

    @property
    def description(self) -> str:
        return "Raises"

    def get_args_schema(self) -> type[_NoArgs]:
        return _NoArgs

    async def execute(self, context: ToolContext, args: _NoArgs) -> ToolResult:
        raise RuntimeError(f"could not read {_STORE_PATH}/settings.json")


async def test_tool_that_raises_gets_the_fixed_execution_failed_text(
    cfg: Any, caplog: pytest.LogCaptureFixture
) -> None:
    tool = _RaisingTool()
    agent, messages, _ = _agent([tool], [_call(tool.name, {}), _REPLY])

    with caplog.at_level(logging.ERROR, logger="sqllens.agent.core.registry"):
        client_text = await _failed_turn(cfg, agent)

    assert _tool_results(messages) == [TOOL_EXECUTION_FAILED_MESSAGE]
    assert f"Tool failed: {TOOL_EXECUTION_FAILED_MESSAGE}" in client_text
    assert _STORE_PATH not in client_text
    assert _STORE_PATH not in json.dumps(messages.requests, default=str)
    (record,) = [r for r in caplog.records if r.name == "sqllens.agent.core.registry"]
    assert record.exc_info and _STORE_PATH in str(record.exc_info[1])
    # The traceback is the only record of the failure: it names its turn.
    _assert_names_request_and_conversation(record)


async def test_registry_refusals_read_as_before() -> None:
    """The backstop change leaves the registry's own refusals alone."""
    from sqllens.agent.core.agent.agent import _INVALID_ARGUMENTS_PREFIX

    registry = ToolRegistry()
    registry.register_local_tool(_RaisingTool(), access_groups=["admin"])
    registry.register_local_tool(_sql_tool(_ScriptedRunner()), access_groups=[DEFAULT_USER_GROUP])
    context = ToolContext(
        user=User(id="u", group_memberships=[DEFAULT_USER_GROUP]),
        conversation_id="c",
        request_id="r",
        agent_memory=StubAgentMemory(),
    )

    missing = await registry.execute(ToolCall(id="a", name="no_such_tool", arguments={}), context)
    assert missing.error == "Tool 'no_such_tool' not found"

    denied = await registry.execute(ToolCall(id="b", name="raising_tool", arguments={}), context)
    assert denied.error == "Insufficient group access for tool 'raising_tool'"

    # The agent loop stops a turn on this prefix, and the system prompt names it.
    invalid = await registry.execute(ToolCall(id="c", name="run_sql", arguments={}), context)
    assert invalid.success is False
    assert invalid.error is not None
    assert invalid.error.startswith("Invalid arguments: ")
    assert invalid.error.startswith(_INVALID_ARGUMENTS_PREFIX)


# ---------------------------------------------------------------------------
# The classifier
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("number", sorted(QUERY_TEXT_ERROR_NUMBERS))
def test_listed_query_text_errors_pass_through_unchanged(number: int) -> None:
    exc = pymysql.err.OperationalError(number, "message the model corrects itself from")
    assert run_sql_error_text(exc) == (str(exc), False)


def test_the_query_text_list_is_the_reviewed_one() -> None:
    """Adding a number is a security decision: it must show up as a diff here."""
    assert QUERY_TEXT_ERROR_NUMBERS == {
        1051, 1052, 1054, 1055, 1056, 1060, 1064, 1066, 1111, 1115, 1140, 1146,
        1191, 1222, 1235, 1241, 1242, 1248, 1267, 1271, 1273, 1305, 1582, 1630,
        3024, 3065, 3573, 3575, 3579, 3593, 3636,
    }  # fmt: skip
    assert not QUERY_TEXT_ERROR_NUMBERS & ACCESS_ERROR_NUMBERS
    # 2000-2999 are the client library's own errors; the connect failure's
    # message names the host.
    assert not any(2000 <= number < 3000 for number in QUERY_TEXT_ERROR_NUMBERS)


def test_a_number_mysql_sends_with_its_own_text_is_not_listed() -> None:
    """A fixed published message does not make a number safe to list.

    MySQL publishes 1105 as "Unknown error" and sends it with other text, such
    as an XPATH function's error, which repeats the function's argument: the
    session user, or a value read from a row.
    """
    assert 1105 not in QUERY_TEXT_ERROR_NUMBERS
    text, withheld = run_sql_error_text(_XPATH_ERROR)
    assert withheld is True
    assert _DB_USER not in text
    assert _CLIENT_ADDRESS not in text


def test_name_errors_are_the_reviewed_ones_and_no_other_group_holds_them() -> None:
    """MySQL sends these three for a name that does not exist, not only for a missing grant.

    A database user with table or column grants gets 1142 or 1143 for a
    misspelled table or column, and one without EXECUTE gets 1370 for a
    function MySQL does not have, so they are not login errors.
    """
    assert set(NAME_ERROR_TEXTS) == {1142, 1143, 1370}
    assert ACCESS_ERROR_NUMBERS == {1044, 1045, 1130, 1227}
    assert not set(NAME_ERROR_TEXTS) & ACCESS_ERROR_NUMBERS
    assert not set(NAME_ERROR_TEXTS) & QUERY_TEXT_ERROR_NUMBERS


@pytest.mark.parametrize(
    ("number", "message", "says"),
    [
        (
            1142,
            f"SELECT command denied to user '{_DB_USER}'@'{_CLIENT_ADDRESS}' for table 'custmers'",
            "table",
        ),
        (
            1143,
            f"SELECT command denied to user '{_DB_USER}'@'{_CLIENT_ADDRESS}' for column 'nme' "
            "in table 'customers'",
            "column",
        ),
        (
            1370,
            f"execute command denied to user '{_DB_USER}'@'{_CLIENT_ADDRESS}' for routine "
            "'shop.DATE_TRUNC'",
            "function",
        ),
    ],
)
def test_name_errors_get_their_own_text_and_number(number: int, message: str, says: str) -> None:
    text, withheld = run_sql_error_text(pymysql.err.OperationalError(number, message))
    assert withheld is True
    assert text == f"{NAME_ERROR_TEXTS[number]} (MySQL error {number})"
    # It says what kind of name to check, and that the name may not exist.
    assert says in text
    assert " or " in text
    # Nothing from the driver's message: no user, address or name.
    for private in (_DB_USER, _CLIENT_ADDRESS, "custmers", "nme", "customers", "DATE_TRUNC"):
        assert private not in text


@pytest.mark.parametrize("number", sorted(ACCESS_ERROR_NUMBERS))
def test_access_errors_get_the_access_text_and_their_number(number: int) -> None:
    exc = pymysql.err.OperationalError(number, f"denied to user '{_DB_USER}'@'{_CLIENT_ADDRESS}'")
    assert run_sql_error_text(exc) == (f"{ACCESS_ERROR_TEXT} (MySQL error {number})", True)


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (_CONNECT_ERROR, f"{CONNECTION_ERROR_TEXT} (MySQL error 2003)"),
        (
            pymysql.err.OperationalError(2013, "Lost connection to MySQL server during query"),
            f"{CONNECTION_ERROR_TEXT} (MySQL error 2013)",
        ),
        (
            pymysql.err.OperationalError(2006, f"MySQL server has gone away ({_HOST})"),
            f"{CONNECTION_ERROR_TEXT} (MySQL error 2006)",
        ),
        # PyMySQL's own 0 is not a MySQL error number, and neither is text.
        (pymysql.err.InterfaceError(0, ""), CONNECTION_ERROR_TEXT),
        (
            pymysql.err.InterfaceError(f"connection to {_HOST} already closed"),
            CONNECTION_ERROR_TEXT,
        ),
    ],
    ids=["2003", "2013", "2006", "interface-0", "interface-text"],
)
def test_client_side_errors_get_the_connection_text(exc: Exception, expected: str) -> None:
    assert run_sql_error_text(exc) == (expected, True)


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        # Unknown database: at connect time it names the configured database.
        (
            pymysql.err.OperationalError(1049, "Unknown database 'shop_internal'"),
            f"{DATABASE_ERROR_TEXT} (MySQL error 1049)",
        ),
        # A value from a row can appear in a data error's message.
        (
            pymysql.err.DataError(1292, "Truncated incorrect DOUBLE value: 'cell value'"),
            f"{DATABASE_ERROR_TEXT} (MySQL error 1292)",
        ),
        (
            pymysql.err.OperationalError(1205, "Lock wait timeout exceeded"),
            f"{DATABASE_ERROR_TEXT} (MySQL error 1205)",
        ),
        (
            pymysql.err.DataError(1690, "BIGINT UNSIGNED value is out of range in '(a.n - a.m)'"),
            "the database reported an error; see server logs (MySQL error 1690)",
        ),
        # No error number at all, one that is not an int, or one below MySQL's
        # first error number: the text carries no number.
        (
            pymysql.err.OperationalError(f"received unknown auth switch request from {_HOST}"),
            DATABASE_ERROR_TEXT,
        ),
        (pymysql.err.ProgrammingError("1064", "number given as text"), DATABASE_ERROR_TEXT),
        (pymysql.err.OperationalError(True, "bool is not an error number"), DATABASE_ERROR_TEXT),
        (pymysql.err.OperationalError(999, "below MySQL's first number"), DATABASE_ERROR_TEXT),
        (pymysql.err.OperationalError(-1, "negative"), DATABASE_ERROR_TEXT),
        (pymysql.err.Error(), DATABASE_ERROR_TEXT),
    ],
    ids=[
        "1049",
        "1292",
        "1205",
        "1690",
        "text-only",
        "text-number",
        "bool-number",
        "below-1000",
        "negative",
        "no-args",
    ],
)
def test_any_other_mysql_error_gets_the_database_text(exc: Exception, expected: str) -> None:
    assert run_sql_error_text(exc) == (expected, True)


@pytest.mark.parametrize(
    "exc",
    [
        UnsafeSqlError("refusing to execute non-SELECT SQL: only SELECT statements are allowed"),
        WholeRowSelectError("refusing to execute query: it selects every column"),
        RuleSetRefusal(KIND_UNLISTED_TABLE, "table payroll is not listed"),
        RlsError("row-level security could not verify relation types; query blocked"),
        ResultMaskingError("refusing to return query result: result masking guard errored"),
        SqlWorkersBusyError(),
    ],
    ids=["read-only", "whole-row", "rule-set", "rls", "masking", "workers-busy"],
)
def test_sql_lens_own_refusals_pass_through_unchanged(exc: Exception) -> None:
    assert run_sql_error_text(exc) == (str(exc), False)


@pytest.mark.parametrize(
    "exc",
    [
        _VendorDriverError(f"cannot reach {_HOST}"),
        ValueError("unexpected"),
        TypeError("unexpected"),
        RuntimeError("could not read the session sql_mode"),
        KeyError("column"),
    ],
    ids=["unknown-type", "value-error", "type-error", "runtime-error", "key-error"],
)
def test_everything_else_fails_closed_to_the_internal_text(exc: Exception) -> None:
    assert run_sql_error_text(exc) == (INTERNAL_ERROR_TEXT, True)
