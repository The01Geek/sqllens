# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""``agent.return_executed_sql`` and ``_meta["sqllens/executed_sql"]`` (#407).

The stub agent runs scripted SQL through the ``run_sql`` tool that
``build_agent`` wires, so every guard and the real ``MySQLRunner`` run over a
fake ``pymysql`` driver. The fake logs each statement it is handed, and the
tests compare the field with that log.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pymysql
import pytest
from mcp.server.mcpserver.exceptions import ToolError

import sqllens.server as server_module
from sqllens import rule_sets as rule_sets_module
from sqllens._executed_sql import ExecutedStatement
from sqllens._table_payload import _serialized_len
from sqllens.agent.capabilities.sql_runner import RunSqlToolArgs
from sqllens.agent.core.tool import ToolContext
from sqllens.agent.factory import _RuleSetUserResolver, build_agent
from sqllens.agent.integrations import sql_threads
from sqllens.config import AgentRuntimeConfig, Config, RlsRule
from sqllens.conversation_store import BoundedConversationStore
from sqllens.eval.golden import GoldenCase
from sqllens.eval.runner import run_verification
from sqllens.profiles import Profile, ProfileStore
from sqllens.server import build_server
from sqllens.tools import query_database as qd
from sqllens.tools._format import executed_sql_payload

from ._agent_stubs import make_dataframe, make_text_component, make_tool_cards
from ._config_builders import build_test_config
from ._fake_pymysql import FakeMySQL, FakeMySQLError
from ._rule_set_fixtures import MYSQL_URL, row_rule_document, rule_set_config

KEY = "sqllens/executed_sql"
OWNER = {"role": "2", "account": "5", "user": 7}
ORDERS = "SELECT o.id, o.total FROM orders o WHERE o.total > 100"
COUNT = "SELECT COUNT(*) AS n FROM orders o"
LIMIT = 130 * 1024


@pytest.fixture(autouse=True)
def _reset_conversation_queues():
    qd._CONVERSATION_QUEUES.clear()
    yield
    qd._CONVERSATION_QUEUES.clear()


@pytest.fixture(autouse=True)
def confirmed_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rule_sets_module, "_check_catalog_blocking", lambda _url, _loaded: None)


@pytest.fixture
def mysql(monkeypatch: pytest.MonkeyPatch) -> FakeMySQL:
    names = ("orders", "customers", "customer_reps")
    server = FakeMySQL(rows=[{"id": 1, "total": 150}], kinds=dict.fromkeys(names, "BASE TABLE"))
    server.install(monkeypatch)
    return server


def _sent(mysql: FakeMySQL) -> list[str]:
    """Every statement the fake driver was handed on a query cursor, in order."""
    return [e.sql for c in mysql.connections for e in c.executed if e.cursor != "catalog"]


class _ScriptedAgent:
    """Runs each scripted SQL text through the real ``run_sql`` tool.

    A callable in the script runs between statements, so a test can change the
    fake server mid-turn. A failed last statement ends the turn as an error.
    """

    def __init__(self, cfg: Config, script: list[str | Callable[[], None]]) -> None:
        self.conversation_store = BoundedConversationStore()
        self.user_resolver = _RuleSetUserResolver()
        self.agent_memory = None
        self.registry = build_agent(cfg).tool_registry
        self.script = script
        self.raises: Exception | None = None

    async def send_message(
        self, request_context: Any, message: str, *, conversation_id: str | None = None
    ) -> AsyncIterator[Any]:
        tool = await self.registry.get_tool("run_sql")
        context = ToolContext.model_construct(metadata=dict(request_context.metadata))
        for step in self.script:
            if callable(step):
                step()
                continue
            result = await tool.execute(context, RunSqlToolArgs(sql=step))
            for card in make_tool_cards(
                "run_sql", {"sql": step}, ok=result.success, error=result.error
            ):
                yield card
            if result.success:
                yield make_dataframe([{"id": 1, "total": 150}])
        if self.raises is not None:
            raise self.raises
        yield make_text_component("one order")


def _flat_cfg(tmp_path: Path) -> Config:
    cfg = build_test_config(persist_dir=tmp_path / "chroma")
    cfg.database.url = MYSQL_URL
    return cfg


def _rls_cfg(tmp_path: Path) -> Config:
    cfg = _flat_cfg(tmp_path)
    cfg.rls = [RlsRule(table="orders", column="tenant_id", value="acme")]
    return cfg


def _rule_set_cfg(tmp_path: Path) -> Config:
    return rule_set_config(tmp_path, row_rule_document())


def _both_cfg(tmp_path: Path) -> Config:
    rule = RlsRule(table="orders", column="tenant_id", value="acme")
    return rule_set_config(tmp_path, row_rule_document(), rls=[rule])


GUARDS = [
    pytest.param(_flat_cfg, (), id="neither"),
    pytest.param(_rls_cfg, ("tenant_id", "acme"), id="rls"),
    pytest.param(_rule_set_cfg, ("customer_reps", "void"), id="rule-set"),
    pytest.param(_both_cfg, ("customer_reps", "void", "tenant_id", "acme"), id="both"),
]


def _with(cfg: Config, **agent: Any) -> Config:
    cfg.agent = AgentRuntimeConfig(**{"return_executed_sql": True, **agent})
    return cfg


async def _call(
    cfg: Config,
    monkeypatch: pytest.MonkeyPatch,
    agent: _ScriptedAgent,
    *,
    conversation_id: str = "conv",
    **kwargs: Any,
) -> Any:
    async def get_agent(_cfg: Config) -> Any:
        return agent

    monkeypatch.setattr(qd, "get_agent", get_agent)

    class _Ctx:
        class request_context:
            meta = OWNER

    fn = build_server(cfg)._tool_manager.get_tool("query_database").fn
    return await fn("how many?", _Ctx(), conversation_id=conversation_id, **kwargs)


# --- success --------------------------------------------------------------------


@pytest.mark.parametrize(("make_cfg", "injected"), GUARDS)
async def test_field_equals_what_the_driver_was_handed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mysql: FakeMySQL, make_cfg, injected
) -> None:
    cfg = _with(make_cfg(tmp_path), show_details=True)
    result = await _call(cfg, monkeypatch, _ScriptedAgent(cfg, [COUNT, ORDERS]))

    sent = _sent(mysql)
    assert len(sent) == 2
    assert result.meta[KEY] == {
        "statements": [
            {"written_sql": COUNT, "sql": sent[0], "status": "ok"},
            {"written_sql": ORDERS, "sql": sent[1], "status": "ok"},
        ],
        "truncated": False,
    }
    for text in injected:
        assert text in sent[1]
    if injected:
        # The rewritten text reaches no other surface.
        others = [
            result.content[0].text,
            json.dumps(result.meta["sqllens/query"]),
            json.dumps(result.meta["sqllens/blocks"]),
        ]
        for surface in others:
            assert not any(sql in surface or json.dumps(sql)[1:-1] in surface for sql in sent)
            assert not any(text in surface for text in injected)


async def test_setting_off_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mysql: FakeMySQL
) -> None:
    cfg = _with(_rls_cfg(tmp_path), return_executed_sql=False, show_details=True)
    off = await _call(cfg, monkeypatch, _ScriptedAgent(cfg, [ORDERS]))
    cfg = _with(cfg, show_details=True)
    on = await _call(cfg, monkeypatch, _ScriptedAgent(cfg, [ORDERS]))

    assert KEY not in off.meta
    assert on.content == off.content
    rest = {k: v for k, v in on.meta.items() if k != KEY}
    rest.pop("sqllens/agent_trace")
    expected = dict(off.meta)
    expected.pop("sqllens/agent_trace")  # carries wall-clock durations
    assert rest == expected


@pytest.mark.parametrize("on", [True, False])
@pytest.mark.parametrize("details", [True, False])
async def test_profile_and_show_details_do_not_control_the_field(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mysql: FakeMySQL, on: bool, details: bool
) -> None:
    cfg = _with(_flat_cfg(tmp_path), return_executed_sql=on, show_details=not details)
    await ProfileStore(cfg).upsert("p", Profile(show_details=details))
    result = await _call(cfg, monkeypatch, _ScriptedAgent(cfg, [ORDERS]), profile="p")
    assert ("sqllens/query" in result.meta) is details
    assert (KEY in result.meta) is on


def test_profile_has_no_such_field() -> None:
    assert "return_executed_sql" not in Profile.model_fields


async def test_turn_that_sent_nothing_has_no_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mysql: FakeMySQL
) -> None:
    cfg = _with(_flat_cfg(tmp_path))
    result = await _call(cfg, monkeypatch, _ScriptedAgent(cfg, []))
    assert KEY not in result.meta


# --- status ---------------------------------------------------------------------


@pytest.mark.parametrize("step", ["execute", "fetchmany"])
async def test_failed_statement_is_an_error_entry_beside_a_later_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mysql: FakeMySQL, step: str
) -> None:
    cfg = _with(_rls_cfg(tmp_path))
    mysql.query_errors[step] = FakeMySQLError(3024, "SECRET-DRIVER-TEXT")
    agent = _ScriptedAgent(cfg, [COUNT, mysql.query_errors.clear, ORDERS])
    result = await _call(cfg, monkeypatch, agent)

    assert not result.is_error
    entries = result.meta[KEY]["statements"]
    assert [e["sql"] for e in entries] == _sent(mysql)
    assert [(e["written_sql"], e["status"]) for e in entries] == [
        (COUNT, "error"), (ORDERS, "ok"),
    ]
    assert "SECRET-DRIVER-TEXT" not in json.dumps(result.meta[KEY])


@pytest.mark.parametrize(
    ("step", "status"), [(None, "ok"), ("execute", "error"), ("commit", "error")]
)
async def test_write_status_follows_the_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mysql: FakeMySQL,
    step: str | None, status: str,
) -> None:
    cfg = _with(_flat_cfg(tmp_path))
    cfg.database.read_only = False
    if step is not None:
        mysql.query_errors[step] = FakeMySQLError(2013, "lost")
    write = "UPDATE orders SET total = 1 WHERE id = 1"
    result = await _call(cfg, monkeypatch, _ScriptedAgent(cfg, [write]))
    assert bool(result.is_error) is (status == "error")
    assert result.meta[KEY]["statements"] == [
        {"written_sql": write, "sql": write, "status": status}
    ]


# --- statements that were never sent --------------------------------------------


def _refuse_view(mysql: FakeMySQL, monkeypatch: pytest.MonkeyPatch) -> None:
    mysql.kinds["orders"] = "VIEW"


def _refuse_connect(mysql: FakeMySQL, monkeypatch: pytest.MonkeyPatch) -> None:
    mysql.query_errors["connect"] = pymysql.err.OperationalError(2003, "no route")


def _refuse_setup(mysql: FakeMySQL, monkeypatch: pytest.MonkeyPatch) -> None:
    from . import _fake_pymysql

    def broken(self: Any, sql: str, params: Any = None) -> None:
        raise pymysql.err.OperationalError(1227, "denied")

    monkeypatch.setattr(_fake_pymysql._CatalogCursor, "execute", broken)


def _refuse_busy(mysql: FakeMySQL, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sql_threads, "SQL_WORKER_THREADS", 0)
    monkeypatch.setattr(sql_threads, "WORKER_WAIT_TIMEOUT_S", 0.01)


def _refuse_nothing(mysql: FakeMySQL, monkeypatch: pytest.MonkeyPatch) -> None:
    pass


@pytest.mark.parametrize(
    ("arrange", "sql", "expected"),
    [
        pytest.param(_refuse_nothing, "DELETE FROM orders", "SELECT", id="guard"),
        pytest.param(_refuse_view, ORDERS, "views are not supported", id="view"),
        pytest.param(_refuse_connect, ORDERS, "MySQL error 2003", id="connect"),
        pytest.param(_refuse_setup, ORDERS, "MySQL error 1227", id="session-setup"),
        pytest.param(_refuse_busy, ORDERS, "workers are busy", id="busy"),
    ],
)
async def test_statement_stopped_before_sending_has_no_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mysql: FakeMySQL, arrange, sql, expected
) -> None:
    arrange(mysql, monkeypatch)
    cfg = _with(_rls_cfg(tmp_path), show_details=True)
    result = await _call(cfg, monkeypatch, _ScriptedAgent(cfg, [sql]))
    assert result.is_error
    assert expected in result.content[0].text
    assert _sent(mysql) == []
    assert KEY not in result.meta


# --- failed turns ---------------------------------------------------------------


async def _error_text(cfg, monkeypatch, agent) -> str:
    """The error text the client receives, whichever way the handler fails."""
    try:
        result = await _call(cfg, monkeypatch, agent)
    except ToolError as exc:
        return f"Error executing tool query_database: {exc}"
    assert result.is_error
    assert KEY not in (result.meta or {})
    return result.content[0].text


@pytest.mark.parametrize("details", [True, False])
@pytest.mark.parametrize("footer", [True, False])
@pytest.mark.parametrize("failure", ["statement", "format", "stream"])
async def test_failed_turn_carries_the_field_and_the_same_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mysql: FakeMySQL,
    details: bool, footer: bool, failure: str,
) -> None:
    cfg = _rls_cfg(tmp_path)
    settings = {"show_details": details, "show_conversation_footer": footer}
    if failure == "statement":
        mysql.query_errors["fetchmany"] = FakeMySQLError(1242, "Subquery returns more than 1 row")
    elif failure == "format":
        def broken(*_args: Any, **_kwargs: Any) -> Any:
            raise ValueError("formatter")

        monkeypatch.setattr(qd, "components_to_blocks", broken)

    def agent() -> _ScriptedAgent:
        scripted = _ScriptedAgent(cfg, [ORDERS])
        if failure == "stream":
            scripted.raises = RuntimeError("socket")
        return scripted

    _with(cfg, return_executed_sql=False, **settings)
    text_off = await _error_text(cfg, monkeypatch, agent())
    mysql.connections.clear()
    _with(cfg, **settings)
    result = await _call(cfg, monkeypatch, agent())

    assert result.is_error is True
    assert result.content[0].text == text_off
    (sent,) = _sent(mysql)
    status = "error" if failure == "statement" else "ok"
    assert result.meta[KEY] == {
        "statements": [{"written_sql": ORDERS, "sql": sent, "status": status}],
        "truncated": False,
    }
    assert result.meta["sqllens/conversation"] == {"conversation_id": "conv"}


async def test_footer_off_strips_the_conversation_tail_with_the_field_attached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mysql: FakeMySQL
) -> None:
    cfg = _with(_flat_cfg(tmp_path), show_conversation_footer=False)
    real = qd.query_database_impl_with_widgets

    async def impl(*args: Any, **kwargs: Any) -> Any:
        await real(*args, **kwargs)
        raise qd.AgentRunError("failed\n\nConversation ID: conv")

    monkeypatch.setattr(server_module, "query_database_impl_with_widgets", impl)
    result = await _call(cfg, monkeypatch, _ScriptedAgent(cfg, [ORDERS]))
    assert result.content[0].text == "Error executing tool query_database: failed"
    assert len(result.meta[KEY]["statements"]) == 1


# --- isolation, logs, verify-memory ----------------------------------------------


async def test_concurrent_requests_receive_only_their_own_statements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mysql: FakeMySQL
) -> None:
    cfg = _with(_flat_cfg(tmp_path))
    # Both statements are inside the driver at once, on separate threads.
    both_running = threading.Barrier(2, timeout=10)
    monkeypatch.setattr(mysql, "raise_for", lambda step: step == "fetchmany" and
                        both_running.wait() and None)
    sql = {f"c{i}": f"SELECT {i} AS n FROM orders" for i in range(2)}

    class _ByConversation:
        def __init__(self) -> None:
            self.agents = {c: _ScriptedAgent(cfg, [s]) for c, s in sql.items()}
            first = self.agents["c0"]
            self.conversation_store = first.conversation_store
            self.user_resolver = first.user_resolver
            self.agent_memory = None

        def send_message(self, ctx: Any, message: str, *, conversation_id: str) -> Any:
            return self.agents[conversation_id].send_message(ctx, message)

    agent: Any = _ByConversation()
    results = await asyncio.gather(
        *(_call(cfg, monkeypatch, agent, conversation_id=c) for c in sql)
    )
    for written, result in zip(sql.values(), results, strict=True):
        # "ok" also proves the overlap: a statement running alone breaks the barrier.
        assert result.meta[KEY]["statements"] == [
            {"written_sql": written, "sql": written, "status": "ok"}
        ]


async def test_rewritten_sql_is_not_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mysql: FakeMySQL,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    cfg = _with(_rls_cfg(tmp_path), show_details=True)
    monkeypatch.setattr("sqllens.tools._format._MAX_EXECUTED_SQL_PAYLOAD_BYTES", 10)
    result = await _call(cfg, monkeypatch, _ScriptedAgent(cfg, [ORDERS]))
    assert result.meta[KEY]["truncated"] is True
    ours = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("sqllens"))
    assert "over its 10-byte limit" in ours
    assert _sent(mysql)[0] not in ours and "acme" not in ours


def test_statement_repr_holds_no_sql() -> None:
    assert "SELECT" not in repr(ExecutedStatement(sql="SELECT 1", written_sql="SELECT 1"))


async def test_verify_memory_report_ignores_the_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mysql: FakeMySQL
) -> None:
    reports = []
    for on in (False, True):
        cfg = _with(_rls_cfg(tmp_path), return_executed_sql=on)
        scripted = _ScriptedAgent(cfg, [ORDERS])
        with monkeypatch.context() as patch:
            patch.setattr("sqllens.agent.factory.build_agent", lambda *_a, _s=scripted, **_k: _s)
            reports.append(
                await run_verification(cfg, [GoldenCase(question="q", expected_sql=ORDERS)])
            )
    assert reports[0] == reports[1]
    assert reports[0].results[0].actual_sql == ORDERS


# --- size limit -----------------------------------------------------------------


def _statement(size: int, status: Any = "ok", char: str = "x") -> ExecutedStatement:
    return ExecutedStatement(sql=char * size, written_sql="w", status=status)


def test_no_statements_gives_no_payload() -> None:
    assert executed_sql_payload([]) is None


def test_payload_at_the_limit_is_kept_and_one_byte_more_is_not() -> None:
    overhead = _serialized_len(executed_sql_payload([_statement(0)]))
    at_limit = executed_sql_payload([_statement(LIMIT - overhead)])
    assert _serialized_len(at_limit) == LIMIT
    assert at_limit["truncated"] is False
    assert executed_sql_payload([_statement(LIMIT - overhead + 1)]) == {
        "statements": [{"status": "ok", "sql_omitted": True}], "truncated": True,
    }


def test_over_the_limit_drops_whole_texts_oldest_first(caplog: pytest.LogCaptureFixture) -> None:
    statements = [
        _statement(60_000, "error", "a"), _statement(50_000, "ok", "b"),
        _statement(50_000, "ok", "c"), _statement(20, "error", "d"),
    ]
    payload = executed_sql_payload(statements)
    assert payload["truncated"] is True
    assert payload["statements"] == [
        {"status": "error", "sql_omitted": True},
        *({"written_sql": "w", "sql": s.sql, "status": s.status} for s in statements[1:]),
    ]
    assert _serialized_len(payload) <= LIMIT
    (record,) = caplog.records
    assert record.levelno == logging.WARNING
    assert "aaaa" not in record.getMessage() and "1 of 4" in record.getMessage()


def test_limit_counts_escaped_non_ascii_text() -> None:
    payload = executed_sql_payload([_statement(LIMIT // 6, char="é")])
    assert payload["truncated"] is True


def test_entries_with_no_text_left_may_exceed_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sqllens.tools._format._MAX_EXECUTED_SQL_PAYLOAD_BYTES", 100)
    payload = executed_sql_payload([_statement(100)] * 5)
    assert payload["statements"] == [{"status": "ok", "sql_omitted": True}] * 5
    assert _serialized_len(payload) > 100
