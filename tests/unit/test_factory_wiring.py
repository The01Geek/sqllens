# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""Regression tests for ``factory.build_agent``'s tool wiring."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest
from pydantic import SecretStr

from sqllens.agent import Agent, User
from sqllens.agent.core import DefaultLlmContextEnhancer
from sqllens.agent.core.system_prompt.default import DefaultSystemPromptBuilder
from sqllens.agent.factory import build_agent
from sqllens.agent.tools import (
    EmitChartTool,
    EmitTextTool,
    RunSqlTool,
    SaveQuestionToolArgsTool,
    SaveTextMemoryTool,
    SearchSavedCorrectToolUsesTool,
)
from sqllens.config import (
    AgentRuntimeConfig,
    AuthConfig,
    Config,
    DatabaseConfig,
    LLMConfig,
    MemoryConfig,
)

from ._config_builders import build_test_config


def _unwrap(tool: object) -> object:
    """Strip the ToolRegistry's access-group wrapper if present."""
    return getattr(tool, "_wrapped_tool", tool)


async def test_run_sql_writes_no_scratch_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ``run_sql`` tool ``build_agent`` registers writes no file for a read.

    It used to save each result as a CSV under ``tempfile.gettempdir()``, a
    directory other accounts on the host can share, and before that under the
    process's working directory. Both are redirected here and must stay empty.
    """
    import pandas as pd

    from sqllens.agent.capabilities.sql_runner import RunSqlToolArgs
    from sqllens.agent.core.tool import ToolContext

    from ._agent_stubs import StubAgentMemory

    temp_dir = tmp_path / "tmp"
    cwd = tmp_path / "cwd"
    temp_dir.mkdir()
    cwd.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp_dir))
    monkeypatch.chdir(cwd)
    assert tempfile.gettempdir() == str(temp_dir)

    cfg = build_test_config(persist_dir=tmp_path / "chroma")
    run_sql_tool = _unwrap(build_agent(cfg).tool_registry._tools["run_sql"])
    assert isinstance(run_sql_tool, RunSqlTool)

    class _Rows:
        async def run_sql(self, args: object, context: object) -> pd.DataFrame:
            return pd.DataFrame({"id": [1, 2], "label": ["red widget", "blue widget"]})

    run_sql_tool.sql_runner = _Rows()
    context = ToolContext(
        user=User(id="test-user"),
        conversation_id="c",
        request_id="r",
        agent_memory=StubAgentMemory(),
    )
    out = await run_sql_tool.execute(context, RunSqlToolArgs(sql="SELECT id, label FROM widgets"))

    assert out.success is True
    assert out.metadata["row_count"] == 2
    assert list(temp_dir.rglob("*")) == []
    assert list(cwd.rglob("*")) == []
    assert "saved to file" not in out.result_for_llm


@pytest.mark.parametrize(
    ("url", "dialect", "sql", "query_type"),
    [
        ("mysql+pymysql://u:p@db.internal:3306/shop", "mysql", "# c\nSELECT n FROM t", "SELECT"),
        ("sqlite:///:memory:", "sqlite", "# c\nSELECT n FROM t", ""),
        # The same symbol-led statement in MySQL syntax, where "#" would open a comment.
        ("mysql+pymysql://u:p@db.internal:3306/shop", "mysql", "? c\nSELECT n FROM t", ""),
    ],
)
async def test_run_sql_classifies_with_database_dialect(
    tmp_path: Path, url: str, dialect: str, sql: str, query_type: str
) -> None:
    """Issue #304: ``RunSqlTool`` must classify with the dialect the runner uses.

    ``#`` opens a comment on MySQL and not on SQLite, so a ``#``-led statement is read-shaped
    there (a result table) and not on SQLite (a row count).
    """
    import pandas as pd

    from sqllens.agent.capabilities.sql_runner import RunSqlToolArgs

    if dialect == "mysql":
        pytest.importorskip("pymysql")
    cfg = Config(
        database=DatabaseConfig(url=url, read_only=False),
        llm=LLMConfig(api_key=SecretStr("sk-ant-test")),
        memory=MemoryConfig(persist_dir=tmp_path / "chroma"),
        auth=AuthConfig(mode="none"),
        agent=AgentRuntimeConfig(),
    )
    run_sql_tool = _unwrap(build_agent(cfg).tool_registry._tools["run_sql"])
    assert isinstance(run_sql_tool, RunSqlTool)
    assert run_sql_tool.dialect == dialect

    class _Rows:
        async def run_sql(self, args: object, context: object) -> pd.DataFrame:
            return pd.DataFrame({"rows_affected": [1]})

    run_sql_tool.sql_runner = _Rows()
    out = await run_sql_tool.execute(None, RunSqlToolArgs(sql=sql))
    assert out.metadata["query_type"] == query_type
    assert ("results" in out.metadata) is (query_type == "SELECT")


def test_default_max_tool_iterations_is_twenty(tmp_path: Path) -> None:
    """The default surfaces our raised baseline, not the framework's 10.

    Real schema exploration on untrained DBs routinely needs >10 tool calls;
    a regression that drops this default would silently re-introduce the
    "tool iteration limit reached" cutoff users hit on first-time queries.
    """
    cfg = build_test_config(persist_dir=tmp_path / "chroma")
    agent = build_agent(cfg)
    assert agent.config.max_tool_iterations == 20


def test_max_tool_iterations_flows_through_config(tmp_path: Path) -> None:
    """A config override must reach the underlying agent unchanged."""
    cfg = build_test_config(
        persist_dir=tmp_path / "chroma",
        agent=AgentRuntimeConfig(max_tool_iterations=42),
    )
    agent = build_agent(cfg)
    assert agent.config.max_tool_iterations == 42


def test_bounded_conversation_store_is_wired(tmp_path: Path) -> None:
    """build_agent wires the bounded LRU store (not the framework's unbounded
    default) with the configured cap, so multi-turn conversations persist but a
    long-running server cannot leak conversations."""
    from sqllens.conversation_store import BoundedConversationStore

    cfg = build_test_config(
        persist_dir=tmp_path / "chroma",
        agent=AgentRuntimeConfig(max_conversations=5),
    )
    agent = build_agent(cfg)
    assert isinstance(agent.conversation_store, BoundedConversationStore)
    assert agent.conversation_store._max == 5


def test_emit_chart_tool_is_registered(tmp_path: Path) -> None:
    """Without ``emit_chart`` in the ToolRegistry the LLM never sees it and
    ``query_database`` silently degrades to table/text-only (never a chart) —
    exactly the silent failure the precedent
    ``test_save_text_memory_tool_registered_when_enabled`` exists to catch.
    Pins that a future re-lift or factory refactor cannot drop the
    registration without test signal.
    """
    cfg = build_test_config(persist_dir=tmp_path / "chroma")
    agent = build_agent(cfg)

    assert "emit_chart" in agent.tool_registry._tools
    emit_chart_tool = _unwrap(agent.tool_registry._tools["emit_chart"])
    assert isinstance(emit_chart_tool, EmitChartTool)


def test_emit_text_tool_is_registered(tmp_path: Path) -> None:
    """Without ``emit_text`` in the ToolRegistry the LLM never sees it and
    the multi-block answer feature silently regresses to single-block:
    intermediate-reasoning TEXT is dropped as chatter (no marker), only the
    terminal answer surfaces, and the agent can no longer interleave
    deliberate prose between artifacts. Pins that the registration added
    alongside ``EmitChartTool`` does not silently disappear in a future
    factory refactor — mirrors the precedent ``test_emit_chart_tool_is_
    registered`` immediately above.
    """
    cfg = build_test_config(persist_dir=tmp_path / "chroma")
    agent = build_agent(cfg)

    assert "emit_text" in agent.tool_registry._tools
    emit_text_tool = _unwrap(agent.tool_registry._tools["emit_text"])
    assert isinstance(emit_text_tool, EmitTextTool)


def test_show_details_on_unlocks_only_tool_arguments(tmp_path: Path) -> None:
    """show_details=True admits the static group to tool_arguments
    *only* — every other admin-gated UI feature stays admin-only, and the
    module-level DEFAULT_UI_FEATURES list is not mutated.
    """
    from sqllens.agent.core.agent.config import (
        DEFAULT_UI_FEATURES,
        UiFeature,
    )

    cfg = build_test_config(
        persist_dir=tmp_path / "chroma",
        agent=AgentRuntimeConfig(show_details=True),
    )
    assert cfg.agent.show_details is True
    agent = build_agent(cfg)

    fga = agent.config.ui_features.feature_group_access
    assert "default" in fga[UiFeature.UI_FEATURE_SHOW_TOOL_ARGUMENTS]
    # Targeted: the other admin-only features are untouched.
    assert fga[UiFeature.UI_FEATURE_SHOW_TOOL_ERROR] == ["admin"]
    assert fga[UiFeature.UI_FEATURE_SHOW_MEMORY_DETAILED_RESULTS] == ["admin"]
    # The shared module-level default must not have been mutated in place.
    assert DEFAULT_UI_FEATURES[UiFeature.UI_FEATURE_SHOW_TOOL_ARGUMENTS] == [
        "admin"
    ]


def test_show_details_off_still_admits_default_group_at_build_time(
    tmp_path: Path,
) -> None:
    """Per-request profile design (#198): UiFeatures now ALWAYS admits the
    static user group for tool_arguments, so the executed-SQL card is always
    produced into the stream — even when base ``cfg.agent.show_details`` is
    off. The per-request emit-time filter in ``query_database`` is what
    drops it from the answer/_meta on the default profile.

    The test pins the *new* invariant: the framework gate is permissive at
    build time; per-request semantic correctness lives in the
    ``query_database`` filter (covered separately in test_query_database).
    """
    from sqllens.agent import User
    from sqllens.agent.core.agent.config import UiFeature

    cfg = build_test_config(
        persist_dir=tmp_path / "chroma",
        agent=AgentRuntimeConfig(show_details=False),
    )
    agent = build_agent(cfg)

    fga = agent.config.ui_features.feature_group_access
    assert "default" in fga[UiFeature.UI_FEATURE_SHOW_TOOL_ARGUMENTS]

    static_user = User(id="anyone", group_memberships=["default"])
    assert (
        agent.config.ui_features.can_user_access_feature(
            UiFeature.UI_FEATURE_SHOW_TOOL_ARGUMENTS, static_user
        )
        is True
    )


def test_show_details_on_grants_static_user_access_to_tool_arguments(
    tmp_path: Path,
) -> None:
    """End-to-end gate check for the show_details=True chain: config → factory
    → AgentConfig.ui_features.can_user_access_feature returns True for the
    static DEFAULT_USER_GROUP user, which is what the agent calls before
    yielding the run_sql STATUS_CARD. This is the missing integration link
    between the access-list state (already pinned) and the framework gate
    function (previously trusted by inspection)."""
    from sqllens.agent import User
    from sqllens.agent.core.agent.config import UiFeature

    cfg = build_test_config(
        persist_dir=tmp_path / "chroma",
        agent=AgentRuntimeConfig(show_details=True),
    )
    assert cfg.agent.show_details is True
    agent = build_agent(cfg)

    static_user = User(id="anyone", group_memberships=["default"])
    assert (
        agent.config.ui_features.can_user_access_feature(
            UiFeature.UI_FEATURE_SHOW_TOOL_ARGUMENTS, static_user
        )
        is True
    )
    # And the other admin features are still locked for the static user.
    assert (
        agent.config.ui_features.can_user_access_feature(
            UiFeature.UI_FEATURE_SHOW_TOOL_ERROR, static_user
        )
        is False
    )


async def _prompt_from_agent_tools(agent: Agent) -> str:
    """Build the system prompt with the agent's own builder and tool list.

    A fresh ``DefaultSystemPromptBuilder()`` here would not see the dialect
    ``build_agent`` gives the agent's builder, so the prompt assertions would
    miss the ``Database:`` section.
    """
    user = User(id="anyone", group_memberships=["default"])
    tools = await agent.get_available_tools(user)
    assert isinstance(agent.system_prompt_builder, DefaultSystemPromptBuilder)
    prompt = await agent.system_prompt_builder.build_system_prompt(user, tools)
    assert prompt is not None
    return prompt


@pytest.mark.parametrize(
    ("url", "driver", "database_lines"),
    [
        (
            "mysql+pymysql://u:p@db.internal:3306/shop",
            "pymysql",
            [
                "- The connected database is MySQL. Write every query, catalog lookups"
                " included, in MySQL's SQL dialect.",
                "- MySQL has no ILIKE operator. For a case-insensitive match, use"
                " LOWER(column) LIKE LOWER('pattern').",
            ],
        ),
        (
            "sqlite:///:memory:",
            None,
            [
                "- The connected database is SQLite. Write every query, catalog lookups"
                " included, in SQLite's SQL dialect.",
                "- SQLite has no ILIKE operator. For a case-insensitive match, use"
                " LOWER(column) LIKE LOWER('pattern').",
            ],
        ),
    ],
)
async def test_build_agent_prompt_names_the_database_engine(
    tmp_path: Path, url: str, driver: str | None, database_lines: list[str]
) -> None:
    """Issue #343: ``build_agent`` hands its dialect to the agent's prompt builder."""
    if driver:
        pytest.importorskip(driver)
    cfg = Config(
        database=DatabaseConfig(url=url),
        llm=LLMConfig(api_key=SecretStr("sk-ant-test")),
        memory=MemoryConfig(persist_dir=tmp_path / "chroma"),
        auth=AuthConfig(mode="none"),
        agent=AgentRuntimeConfig(),
    )
    lines = (await _prompt_from_agent_tools(build_agent(cfg))).splitlines()
    start = lines.index("Database:") + 1
    assert lines[start : start + len(database_lines)] == database_lines
    assert lines[start + len(database_lines)] == "Tool Errors:"


async def test_save_text_memory_tool_omitted_when_field_unset(
    tmp_path: Path,
) -> None:
    """``memory.save_text_memories`` is OFF by default, so the agent must not
    get the ``save_text_memory`` tool and the default system prompt must carry
    no TEXT MEMORY section.

    ``MemoryConfig`` is built without the field, not through
    ``build_test_config``, which always passes it: this is the config a
    deployment written before #267 loads, and it is the only arm here that
    exercises the field default rather than an explicit value.
    """
    cfg = Config(
        database=DatabaseConfig(url="mysql+pymysql://u@db.invalid/shop"),
        llm=LLMConfig(api_key=SecretStr("sk-ant-test")),
        memory=MemoryConfig(persist_dir=tmp_path / "chroma"),
        auth=AuthConfig(mode="none"),
        agent=AgentRuntimeConfig(),
    )
    agent = build_agent(cfg)

    assert "save_text_memory" not in agent.tool_registry._tools
    assert "TEXT MEMORY" not in await _prompt_from_agent_tools(agent)


async def test_save_text_memory_tool_omitted_when_explicitly_false(
    tmp_path: Path,
) -> None:
    """An explicit ``save_text_memories=False`` reaches the same outcome as
    leaving the field unset — the registration and the prompt section both
    stay absent."""
    cfg = build_test_config(
        persist_dir=tmp_path / "chroma", save_text_memories=False
    )
    agent = build_agent(cfg)

    assert "save_text_memory" not in agent.tool_registry._tools
    assert "TEXT MEMORY" not in await _prompt_from_agent_tools(agent)


async def test_save_text_memory_tool_registered_when_enabled(
    tmp_path: Path,
) -> None:
    """Setting ``memory.save_text_memories=True`` registers ``save_text_memory``
    and brings the prompt's TEXT MEMORY section back, which is how an operator
    restores the pre-#267 behavior."""
    cfg = build_test_config(persist_dir=tmp_path / "chroma", save_text_memories=True)
    agent = build_agent(cfg)

    assert "save_text_memory" in agent.tool_registry._tools
    save_text_memory_tool = _unwrap(agent.tool_registry._tools["save_text_memory"])
    assert isinstance(save_text_memory_tool, SaveTextMemoryTool)
    assert "TEXT MEMORY" in await _prompt_from_agent_tools(agent)


async def test_save_instruction_omitted_with_no_save_tool(tmp_path: Path) -> None:
    cfg = build_test_config(persist_dir=tmp_path / "chroma")
    agent = build_agent(cfg)

    assert "save_question_tool_args" not in agent.tool_registry._tools
    assert "save_text_memory" not in agent.tool_registry._tools
    assert "search_saved_correct_tool_uses" in agent.tool_registry._tools
    prompt = await _prompt_from_agent_tools(agent)
    assert "Do NOT forget to save successful executions." not in prompt


def test_save_question_tool_omitted_by_default(tmp_path: Path) -> None:
    """``memory.save_queries`` is OFF by default, so the agent must not get the
    ``save_question_tool_args`` tool. The default system prompt switches its save
    instructions on the tool's presence, so omitting it also drops the guidance.
    """
    cfg = build_test_config(persist_dir=tmp_path / "chroma")
    agent = build_agent(cfg)

    assert "save_question_tool_args" not in agent.tool_registry._tools


def test_save_question_tool_registered_when_enabled(tmp_path: Path) -> None:
    """Setting ``memory.save_queries=True`` registers ``save_question_tool_args``."""
    cfg = build_test_config(persist_dir=tmp_path / "chroma", save_queries=True)
    agent = build_agent(cfg)

    assert "save_question_tool_args" in agent.tool_registry._tools
    tool = _unwrap(agent.tool_registry._tools["save_question_tool_args"])
    assert isinstance(tool, SaveQuestionToolArgsTool)


def test_memory_similarity_threshold_flows_into_search_tool(tmp_path: Path) -> None:
    """``cfg.memory.similarity_threshold`` must become the effective default
    used by ``search_saved_correct_tool_uses`` when the LLM omits the per-call
    argument — otherwise the operator-facing config knob is dead (issue #76).
    """
    cfg = Config(
        database=DatabaseConfig(url="mysql+pymysql://u@db.invalid/shop"),
        llm=LLMConfig(api_key=SecretStr("sk-ant-test")),
        memory=MemoryConfig(persist_dir=tmp_path / "chroma", similarity_threshold=0.42),
        auth=AuthConfig(mode="none"),
        agent=AgentRuntimeConfig(),
    )
    agent = build_agent(cfg)

    search_tool = _unwrap(agent.tool_registry._tools["search_saved_correct_tool_uses"])
    assert isinstance(search_tool, SearchSavedCorrectToolUsesTool)
    assert search_tool._default_similarity_threshold == 0.42


def test_memory_thresholds_flow_into_context_enhancer(tmp_path: Path) -> None:
    """Both ``cfg.memory.similarity_threshold`` and the new
    ``cfg.memory.context_similarity_threshold`` must reach the wired
    ``DefaultLlmContextEnhancer`` (issue #251) — otherwise the permissive
    context tier is dead config, exactly as the tool-path knob was before
    issue #76. Today ``factory.build_agent`` does not construct the enhancer at
    all (it rides ``Agent``'s 0.7/0.7 fallback), so this pins the wiring.
    """
    cfg = Config(
        database=DatabaseConfig(url="mysql+pymysql://u@db.invalid/shop"),
        llm=LLMConfig(api_key=SecretStr("sk-ant-test")),
        memory=MemoryConfig(
            persist_dir=tmp_path / "chroma",
            similarity_threshold=0.6,
            context_similarity_threshold=0.3,
        ),
        auth=AuthConfig(mode="none"),
        agent=AgentRuntimeConfig(),
    )
    agent = build_agent(cfg)

    enhancer = agent.llm_context_enhancer
    assert isinstance(enhancer, DefaultLlmContextEnhancer)
    assert enhancer.similarity_threshold == 0.6
    assert enhancer.context_similarity_threshold == 0.3
    # The enhancer must share the agent's ChromaAgentMemory, not a second store.
    assert enhancer.agent_memory is agent.agent_memory


def test_database_timeout_and_cap_flow_through_to_runner(tmp_path: Path) -> None:
    """A regression that drops statement_timeout_ms or max_rows from the runner
    constructor (e.g. a future refactor of build_sql_runner) would silently
    disable the safety primitives — this test pins the wiring shape.

    Decorator stack order is also pinned, with refuse_whole_row_selects off:
    ResultMaskingRunner outermost, then ReadOnlyGuardRunner (parse-time
    reject), then RowCapRunner (post-execution cap), then the engine-specific
    runner. With the setting on (the default), WholeRowSelectGuardRunner sits
    between masking and the read-only guard.
    """
    from sqllens.agent.integrations.mysql import MySQLRunner
    from sqllens.safety import ReadOnlyGuardRunner, ResultMaskingRunner, RowCapRunner

    cfg = Config(
        database=DatabaseConfig(
            url="mysql+pymysql://u@db.invalid/shop",
            statement_timeout_ms=1234,
            max_rows=77,
            # Off so the stack below asserts the shape without the whole-row
            # guard, which test_safety_whole_row.py pins directly beneath
            # masking when it is on (the default).
            refuse_whole_row_selects=False,
        ),
        llm=LLMConfig(api_key=SecretStr("sk-ant-test")),
        memory=MemoryConfig(persist_dir=tmp_path / "chroma"),
        auth=AuthConfig(mode="none"),
        agent=AgentRuntimeConfig(),
    )
    agent = build_agent(cfg)
    run_sql_tool = _unwrap(agent.tool_registry._tools["run_sql"])

    masking = run_sql_tool.sql_runner
    assert isinstance(masking, ResultMaskingRunner)
    outer = masking._inner
    assert isinstance(outer, ReadOnlyGuardRunner)
    cap = outer._inner
    assert isinstance(cap, RowCapRunner)
    assert cap._max_rows == 77
    inner = cap._inner
    assert isinstance(inner, MySQLRunner)
    assert inner._statement_timeout_ms == 1234
    assert inner._max_rows == 77


@pytest.mark.parametrize("read_only", [True, False])
def test_readonly_guard_wraps_iff_read_only_enabled(
    tmp_path: Path, read_only: bool
) -> None:
    """``ReadOnlyGuardRunner`` wraps the stack iff ``database.read_only=True``.

    A refactor that flips the default or drops the conditional wrap silently
    disables the parser guard — this pins the wiring both ways. With no
    ``[[rls]]`` rules and ``refuse_whole_row_selects`` off, as here, the
    enabled guard sits directly beneath the masking guard (parse-time reject
    before any row-cap / engine work); with rules, ``RlsGuardRunner`` sits
    between them, and with the whole-row setting on (the default),
    ``WholeRowSelectGuardRunner`` sits beneath masking.
    """
    from sqllens.agent.integrations.mysql import MySQLRunner
    from sqllens.safety import ReadOnlyGuardRunner, ResultMaskingRunner

    cfg = Config(
        database=DatabaseConfig(
            url="mysql+pymysql://u@db.invalid/shop",
            read_only=read_only,
            # Off so the stack below asserts the shape without the whole-row
            # guard, which test_safety_whole_row.py pins directly beneath
            # masking when it is on (the default).
            refuse_whole_row_selects=False,
        ),
        llm=LLMConfig(api_key=SecretStr("sk-ant-test")),
        memory=MemoryConfig(persist_dir=tmp_path / "chroma"),
        auth=AuthConfig(mode="none"),
        agent=AgentRuntimeConfig(),
    )
    agent = build_agent(cfg)
    masking = _unwrap(agent.tool_registry._tools["run_sql"]).sql_runner
    assert isinstance(masking, ResultMaskingRunner)
    runner = masking._inner

    if read_only:
        assert isinstance(runner, ReadOnlyGuardRunner), (
            "read_only=True must wrap the runner in ReadOnlyGuardRunner"
        )
    else:
        assert not isinstance(runner, ReadOnlyGuardRunner), (
            "read_only=False must NOT wrap in ReadOnlyGuardRunner"
        )

        def _walk(r: object) -> bool:
            while r is not None:
                if isinstance(r, ReadOnlyGuardRunner):
                    return True
                r = getattr(r, "_inner", None)
            return False

        assert not _walk(runner), "no ReadOnlyGuardRunner anywhere in the stack"

    # The connector-level read-only flag must track the same config flag.
    leaf = runner
    while getattr(leaf, "_inner", None) is not None:
        leaf = leaf._inner
    assert isinstance(leaf, MySQLRunner)
    assert leaf._read_only is read_only


def test_build_sql_runner_mysql_percent_decodes_credentials() -> None:
    """A '/' in a MySQL password must be written %2F in the URL (a raw '/'
    breaks urlparse host detection) and must reach the MySQLRunner decoded.
    Without the unquote, the literal '%2F' is sent as the password and auth
    fails with a misleading "Access denied (using password: YES)".
    """
    pytest.importorskip("pymysql")
    from sqllens.agent.factory import build_sql_runner
    from sqllens.agent.integrations.mysql import MySQLRunner

    runner = build_sql_runner(
        "mysql+pymysql://user%40corp:p%2Fw%3As@db.internal:3306/shop"
    )

    assert isinstance(runner, MySQLRunner)
    assert runner.user == "user@corp"
    assert runner.password == "p/w:s"


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://u:p@h:5432/db",
        "postgres://u:p@h:5432/db",
        "postgresql+psycopg2://u:p@h:5432/db",
    ],
)
def test_build_sql_runner_refuses_postgresql_url(url: str) -> None:
    """Called directly, bypassing config validation, a PostgreSQL URL is an
    unsupported scheme: a ``ValueError``, never an import or driver error."""
    from sqllens.agent.factory import build_sql_runner

    with pytest.raises(
        ValueError, match=r"unsupported database scheme: .* \(expected sqlite/mysql\)"
    ):
        build_sql_runner(url)


def test_allow_memory_writes_false_drops_every_save_tool(tmp_path: Path) -> None:
    """``allow_memory_writes=False`` (the verify-memory build) must omit both
    memory-writing tools even when the operator config enables query saving,
    while keeping memory search and the SQL tool."""
    cfg = build_test_config(
        persist_dir=tmp_path / "chroma", save_queries=True, save_text_memories=True,
    )
    agent = build_agent(cfg, allow_memory_writes=False)

    tools = agent.tool_registry._tools
    assert "save_question_tool_args" not in tools
    assert "save_text_memory" not in tools
    assert "search_saved_correct_tool_uses" in tools
    assert "run_sql" in tools


async def test_build_agent_passes_standing_instructions_to_prompt(tmp_path: Path) -> None:
    """Issue #358: ``agent.standing_instructions`` reaches the agent's prompt builder."""
    text = "Count only fully paid orders as revenue unless the user says otherwise."
    configured = build_agent(
        build_test_config(
            persist_dir=tmp_path / "a",
            agent=AgentRuntimeConfig(standing_instructions=text),
        )
    )
    prompt = await _prompt_from_agent_tools(configured)
    assert f"--- BEGIN DEPLOYMENT INSTRUCTIONS ---\n{text}\n" in prompt

    unconfigured = build_agent(build_test_config(persist_dir=tmp_path / "b"))
    assert "DEPLOYMENT INSTRUCTIONS" not in await _prompt_from_agent_tools(unconfigured)


# --- #374: per-role rule sets ---------------------------------------------------


def _rule_set_cfg(tmp_path: Path, **kwargs: object) -> Config:
    pytest.importorskip("pymysql")
    from ._rule_set_fixtures import rule_set_config

    return rule_set_config(tmp_path, **kwargs)  # type: ignore[arg-type]


def test_rule_sets_drop_both_save_tools_even_when_enabled(tmp_path: Path) -> None:
    cfg = _rule_set_cfg(
        tmp_path,
        memory=MemoryConfig(
            persist_dir=tmp_path / "chroma", save_queries=True, save_text_memories=True
        ),
    )
    agent = build_agent(cfg)
    assert "save_question_tool_args" not in agent.tool_registry._tools
    assert "save_text_memory" not in agent.tool_registry._tools
    assert "search_saved_correct_tool_uses" in agent.tool_registry._tools
    assert agent.agent_memory._track_usage is False


def test_rls_skips_catalog_views_only_with_a_rule_set_file(tmp_path: Path) -> None:
    from sqllens.config import RlsRule
    from sqllens.safety import RlsGuardRunner

    rules = [RlsRule(table="tables", column="tenant_id", operator="=", value=9)]

    def rls_runner(cfg: Config) -> RlsGuardRunner:
        node = _unwrap(build_agent(cfg).tool_registry._tools["run_sql"]).sql_runner  # type: ignore[attr-defined]
        while not isinstance(node, RlsGuardRunner):
            node = node._inner
        return node

    with_sets = _rule_set_cfg(tmp_path, rls=rules)
    from sqllens.config import RuleSetsConfig

    without = with_sets.model_copy(update={"rule_sets": RuleSetsConfig()})
    assert without.rule_sets.loaded is None
    assert rls_runner(with_sets)._skip_catalog_views is True
    assert rls_runner(without)._skip_catalog_views is False


def test_runner_chain_with_rule_sets(tmp_path: Path) -> None:
    from sqllens.agent.factory import RULE_SET_REMOVED_SQL_MODES
    from sqllens.agent.integrations.mysql import MySQLRunner
    from sqllens.safety import ReadOnlyGuardRunner, ResultMaskingRunner, RowCapRunner
    from sqllens.safety.rule_sets import RefusalRedactingRunner, RuleSetGuardRunner
    from sqllens.safety.whole_row import WholeRowSelectGuardRunner

    runner = _unwrap(build_agent(_rule_set_cfg(tmp_path)).tool_registry._tools["run_sql"])
    chain = []
    node = runner.sql_runner  # type: ignore[attr-defined]
    while node is not None:
        chain.append(type(node))
        node = getattr(node, "_inner", None)
    assert chain == [
        ResultMaskingRunner,
        RefusalRedactingRunner,
        WholeRowSelectGuardRunner,
        RuleSetGuardRunner,
        ReadOnlyGuardRunner,
        RowCapRunner,
        MySQLRunner,
    ]
    engine = runner.sql_runner
    while not isinstance(engine, MySQLRunner):
        engine = engine._inner  # type: ignore[attr-defined]
    assert engine._remove_sql_modes == RULE_SET_REMOVED_SQL_MODES == frozenset(
        {"HIGH_NOT_PRECEDENCE", "NO_BACKSLASH_ESCAPES"}
    )


def test_runner_chain_without_rule_sets_has_no_rule_set_runners(tmp_path: Path) -> None:
    pytest.importorskip("pymysql")
    from sqllens.agent.integrations.mysql import MySQLRunner
    from sqllens.safety.rule_sets import RefusalRedactingRunner, RuleSetGuardRunner

    cfg = Config(
        database=DatabaseConfig(url="mysql+pymysql://u:p@db.internal:3306/shop"),
        llm=LLMConfig(api_key=SecretStr("sk-ant-test")),
        memory=MemoryConfig(persist_dir=tmp_path / "chroma"),
        auth=AuthConfig(mode="none"),
        agent=AgentRuntimeConfig(),
    )
    node = _unwrap(build_agent(cfg).tool_registry._tools["run_sql"]).sql_runner  # type: ignore[attr-defined]
    while not isinstance(node, MySQLRunner):
        assert not isinstance(node, (RefusalRedactingRunner, RuleSetGuardRunner))
        node = node._inner
    assert node._remove_sql_modes == frozenset()


async def test_rule_set_user_resolver_keys_by_identity_and_keeps_default_group(
    tmp_path: Path,
) -> None:
    from sqllens.agent import RequestContext
    from sqllens.rule_sets import (
        RuleSetSelection,
        reset_rule_set_selection,
        set_rule_set_selection,
    )

    agent = build_agent(_rule_set_cfg(tmp_path))
    context = RequestContext(headers={}, cookies={}, metadata={})
    token = set_rule_set_selection(RuleSetSelection("2", "5", 7))
    try:
        user = await agent.user_resolver.resolve_user(context)
    finally:
        reset_rule_set_selection(token)
    assert user.id == "rule-set:2/account:5/user:7"
    assert user.group_memberships == ["default"]
    assert {t.name for t in await agent.get_available_tools(user)} >= {"run_sql"}


async def test_rule_set_agent_prompt_adds_two_lines_and_switches_schema_lookup(
    tmp_path: Path,
) -> None:
    import difflib

    pytest.importorskip("pymysql")
    on = await _prompt_from_agent_tools(build_agent(_rule_set_cfg(tmp_path)))
    off_cfg = Config(
        database=DatabaseConfig(url="mysql+pymysql://u:p@db.internal:3306/shop"),
        llm=LLMConfig(api_key=SecretStr("sk-ant-test")),
        memory=MemoryConfig(persist_dir=tmp_path / "chroma2"),
        auth=AuthConfig(mode="none"),
        agent=AgentRuntimeConfig(),
    )
    off = await _prompt_from_agent_tools(build_agent(off_cfg))
    diff = [d for d in difflib.ndiff(off.splitlines(), on.splitlines()) if d[:2] in ("+ ", "- ")]
    added = [d[2:] for d in diff if d.startswith("+ ")]
    removed = [d[2:] for d in diff if d.startswith("- ")]
    assert len(added) == 3 and len(removed) == 1
    assert "Qualify every column" in added[0]
    assert "Refused by the rule set:" in added[1]
    assert "INFORMATION_SCHEMA.KEY_COLUMN_USAGE" in added[2] and "SHOW TABLES" not in added[2]
    assert "structural SHOW variants" in removed[0]
    for text in ("Sales reps see their customers", "confirmed_against_production"):
        assert text not in on


@pytest.mark.parametrize("refuse_whole_row_selects", [True, False])
@pytest.mark.parametrize("sql", ["", "   ", "-- note", "/* note */", "# note"])
async def test_rule_set_chain_refuses_a_statementless_argument(
    tmp_path: Path, sql: str, refuse_whole_row_selects: bool
) -> None:
    """An argument whose parse yields no statement never reaches MySQL.

    With the whole-row guard on it refuses first, so the text is its parse
    refusal; with it off the rule-set guard refuses it.
    """
    from sqllens.agent.capabilities.sql_runner import RunSqlToolArgs
    from sqllens.agent.core.tool import ToolContext
    from sqllens.agent.integrations.mysql import MySQLRunner
    from sqllens.rule_sets import (
        RuleSetSelection,
        reset_rule_set_selection,
        set_rule_set_selection,
    )
    from sqllens.safety.readonly import UnsafeSqlError
    from sqllens.safety.rule_sets import REDACTED_PARSE

    cfg = _rule_set_cfg(tmp_path, refuse_whole_row_selects=refuse_whole_row_selects)
    runner = _unwrap(build_agent(cfg).tool_registry._tools["run_sql"]).sql_runner  # type: ignore[attr-defined]
    engine = runner
    while not isinstance(engine, MySQLRunner):
        engine = engine._inner
    reached: list[str] = []

    async def _record(args: RunSqlToolArgs, context: ToolContext, **_: object) -> None:
        reached.append(args.sql)

    engine.run_sql = _record  # type: ignore[method-assign]
    token = set_rule_set_selection(RuleSetSelection("2", "5", 7))
    try:
        with pytest.raises(UnsafeSqlError) as caught:
            await runner.run_sql(RunSqlToolArgs(sql=sql), None)  # type: ignore[arg-type]
    finally:
        reset_rule_set_selection(token)
    assert reached == []
    text = str(caught.value)
    if refuse_whole_row_selects:
        assert text == REDACTED_PARSE
        assert not text.startswith("Refused by the rule set:")
    else:
        assert text.startswith("Refused by the rule set:")
    for name in ("customers", "orders", "email", "name"):
        assert name not in text
