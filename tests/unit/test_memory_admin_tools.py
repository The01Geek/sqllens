# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""The memory-administration MCP tools, gated by SQLLENS_MEMORY__ALLOW_ADMIN_TOOLS.

These tools (list/get/delete/clear/add/update groups/export/stats) curate the training set.
The destructive subset additionally refuses to run on an unauthenticated
endpoint. The tool closures are invoked directly via the tool manager's ``.fn``
(the established pattern in test_server.py): MCPServer.call_tool converts the
return to a CallToolResult, but here we assert the structured JSON / isError
branch the closure produces. A raised failure arrives as the SDK's ``ToolError``
(server.py's ``_tool_errors`` wrapper) carrying the tool's message.
"""

from __future__ import annotations

import csv
import io
import json

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult

from sqllens.agent.core.tool import ToolContext
from sqllens.agent.core.user.models import User
from sqllens.config import AuthConfig, Config
from sqllens.server import build_server
from tests.unit._config_builders import build_test_config
from tests.unit._memory_helpers import patch_fake_embeddings

pytestmark = pytest.mark.asyncio

_ADMIN_TOOLS = {
    "list_memories",
    "get_memory",
    "delete_memory",
    "clear_memories",
    "add_memories",
    "update_memory_groups",
    "export_memories",
    "get_memory_stats",
}

_DSID = "ds-test-uuid"


def _cfg(tmp_path, *, allow_admin_tools: bool, auth: AuthConfig | None = None) -> Config:
    # insecure=True acknowledges a closed network so the destructive tools are
    # callable under the default mode="none" used by most of these tests.
    return build_test_config(
        tmp_path / "chroma",
        allow_admin_tools=allow_admin_tools,
        auth=auth or AuthConfig(mode="none", insecure=True),
    )


def _fn(mcp, name: str):
    """The (error-wrapped) async closure MCPServer registered for ``name``."""
    return mcp._tool_manager.get_tool(name).fn


async def _tool_names(mcp) -> set[str]:
    return {t.name for t in await mcp.list_tools()}


def _parse(result) -> dict:
    """Decode a tool return into its JSON payload (str or CallToolResult body)."""
    if isinstance(result, CallToolResult):
        return json.loads(result.content[0].text)
    return json.loads(result)


# --- Registration / gating ----------------------------------------------------


async def test_admin_tools_absent_by_default(tmp_path) -> None:
    names = await _tool_names(build_server(_cfg(tmp_path, allow_admin_tools=False)))
    assert _ADMIN_TOOLS.isdisjoint(names)
    assert {"query_database", "list_data_sources"} <= names


async def test_admin_tools_present_when_enabled(tmp_path) -> None:
    names = await _tool_names(build_server(_cfg(tmp_path, allow_admin_tools=True)))
    assert _ADMIN_TOOLS <= names


# --- Self-driving memory-admin widget resource (#188) ------------------------
#
# The widget URI is registered only inside the same `allow_admin_tools` gate
# as its backing tools, so a host never advertises a panel it cannot
# power. The two tests below pin: (a) the gate works in both directions, and
# (b) the served HTML is the inlined, self-contained payload.

_MEMORY_WIDGET_URI = "ui://sqllens/memory-admin.html"


async def test_memory_admin_widget_absent_when_admin_tools_off(tmp_path) -> None:
    mcp = build_server(_cfg(tmp_path, allow_admin_tools=False))
    uris = {str(r.uri) for r in await mcp.list_resources()}
    assert _MEMORY_WIDGET_URI not in uris


async def test_memory_admin_widget_listed_when_admin_tools_on(tmp_path) -> None:
    mcp = build_server(_cfg(tmp_path, allow_admin_tools=True))
    resources = await mcp.list_resources()
    matching = [r for r in resources if str(r.uri) == _MEMORY_WIDGET_URI]
    assert len(matching) == 1
    assert matching[0].mime_type == "text/html;profile=mcp-app"


async def test_memory_admin_widget_serves_self_contained_html(tmp_path) -> None:
    # The served body must be the inlined HTML — vendored JS spliced in, no
    # relative <script src> or `import "./vendor/…"` surviving — so the host
    # can document.write it into an about:blank-base iframe with no further
    # fetch to the server origin.
    mcp = build_server(_cfg(tmp_path, allow_admin_tools=True))
    contents = await mcp.read_resource(_MEMORY_WIDGET_URI)
    body = "".join(c.content for c in contents)
    assert "<!doctype html>" in body.lower()
    assert 'import { App } from "./vendor/app-with-deps.js"' not in body
    assert '<script src="./vendor/echarts.min.js">' not in body
    assert "var App =" in body
    assert "echarts.init" in body
    # Self-driving wiring: the widget pulls its own data via callServerTool.
    assert "app.callServerTool" in body


# --- add_memories + list_memories ---------------------------------------------


async def test_add_then_list(tmp_path, monkeypatch) -> None:
    patch_fake_embeddings(monkeypatch)
    mcp = build_server(_cfg(tmp_path, allow_admin_tools=True))

    add = await _fn(mcp, "add_memories")(
        data_source_id=_DSID,
        sql_pairs=[
            {"question": "how many users?", "sql": "SELECT count(*) FROM users"},
            {"question": "list orders", "sql": "SELECT * FROM orders"},
        ],
        schema_docs=[{"content": "users(id, name)"}],
    )
    added = _parse(add)
    assert added["saved_count"] == 3
    assert added["duplicate_count"] == 0
    assert added["errors"] == []

    listed = _parse(await _fn(mcp, "list_memories")(data_source_id=_DSID))
    assert listed["total"] == 3
    questions = {m.get("question") for m in listed["memories"]}
    assert "how many users?" in questions
    sql_pairs = [m for m in listed["memories"] if m["memory_type"] == "tool_usage"]
    docs = [m for m in listed["memories"] if m["memory_type"] == "text"]
    assert len(sql_pairs) == 2
    assert len(docs) == 1
    assert any(m["sql"] == "SELECT count(*) FROM users" for m in sql_pairs)


async def test_list_filters_by_type(tmp_path, monkeypatch) -> None:
    patch_fake_embeddings(monkeypatch)
    mcp = build_server(_cfg(tmp_path, allow_admin_tools=True))
    await _fn(mcp, "add_memories")(
        data_source_id=_DSID,
        sql_pairs=[{"question": "q", "sql": "SELECT 1"}],
        schema_docs=[{"content": "a doc"}],
    )
    tool_only = _parse(
        await _fn(mcp, "list_memories")(data_source_id=_DSID, memory_type="tool_usage")
    )
    assert tool_only["total"] == 1
    assert tool_only["memories"][0]["memory_type"] == "tool_usage"

    text_only = _parse(
        await _fn(mcp, "list_memories")(data_source_id=_DSID, memory_type="text")
    )
    assert text_only["total"] == 1
    assert text_only["memories"][0]["content"] == "a doc"


async def test_list_rejects_bad_memory_type(tmp_path, monkeypatch) -> None:
    patch_fake_embeddings(monkeypatch)
    mcp = build_server(_cfg(tmp_path, allow_admin_tools=True))
    with pytest.raises(ToolError) as excinfo:
        await _fn(mcp, "list_memories")(data_source_id=_DSID, memory_type="bogus")
    assert "Unknown memory_type" in str(excinfo.value)


async def test_add_partial_failure_is_error(tmp_path, monkeypatch) -> None:
    """An invalid row makes add_memories an isError result, but the structured
    errors[] (with the original input index) is still returned."""
    patch_fake_embeddings(monkeypatch)
    mcp = build_server(_cfg(tmp_path, allow_admin_tools=True))
    result = await _fn(mcp, "add_memories")(
        data_source_id=_DSID,
        sql_pairs=[
            {"question": "ok", "sql": "SELECT 1"},
            {"question": "bad", "sql": "   "},  # blank sql → validation error
        ],
    )
    assert isinstance(result, CallToolResult)
    assert result.is_error is True
    payload = _parse(result)
    assert payload["saved_count"] == 1
    assert len(payload["errors"]) == 1
    assert payload["errors"][0]["index"] == 1
    assert payload["errors"][0]["question"] == "bad"


# --- get_memory / delete_memory -----------------------------------------------


async def test_add_duplicate_dedup_reports_nonzero(tmp_path, monkeypatch) -> None:
    """Re-adding the same (question, sql) is deduped: duplicate_count > 0,
    saved_count == 0 on the second add (the dedup contract)."""
    patch_fake_embeddings(monkeypatch)
    mcp = build_server(_cfg(tmp_path, allow_admin_tools=True))
    pair = [{"question": "dup q", "sql": "SELECT 42"}]
    first = _parse(await _fn(mcp, "add_memories")(data_source_id=_DSID, sql_pairs=pair))
    assert first["saved_count"] == 1
    second = _parse(await _fn(mcp, "add_memories")(data_source_id=_DSID, sql_pairs=pair))
    assert second["saved_count"] == 0
    assert second["duplicate_count"] == 1
    assert second["errors"] == []


async def test_add_non_dict_item_is_clean_row_error(tmp_path, monkeypatch) -> None:
    """A bare string in sql_pairs becomes a per-row error (question null), not an
    AttributeError aborting the batch."""
    patch_fake_embeddings(monkeypatch)
    mcp = build_server(_cfg(tmp_path, allow_admin_tools=True))
    result = await _fn(mcp, "add_memories")(
        data_source_id=_DSID, sql_pairs=["not a dict"]
    )
    assert isinstance(result, CallToolResult)
    assert result.is_error is True
    payload = _parse(result)
    assert payload["saved_count"] == 0
    assert len(payload["errors"]) == 1
    assert payload["errors"][0]["index"] == 0
    assert payload["errors"][0]["question"] is None


async def test_clear_all_reports_total_and_empties_store(tmp_path, monkeypatch) -> None:
    patch_fake_embeddings(monkeypatch)
    mcp = build_server(_cfg(tmp_path, allow_admin_tools=True))
    await _fn(mcp, "add_memories")(
        data_source_id=_DSID,
        sql_pairs=[{"question": "q1", "sql": "SELECT 1"}],
        schema_docs=[{"content": "doc"}],
    )
    cleared = _parse(await _fn(mcp, "clear_memories")(data_source_id=_DSID))
    assert cleared == {"deleted_count": 2}
    remaining = _parse(await _fn(mcp, "list_memories")(data_source_id=_DSID))
    assert remaining["total"] == 0


async def test_export_rejects_unknown_format(tmp_path, monkeypatch) -> None:
    patch_fake_embeddings(monkeypatch)
    mcp = build_server(_cfg(tmp_path, allow_admin_tools=True))
    with pytest.raises(ToolError) as excinfo:
        await _fn(mcp, "export_memories")(data_source_id=_DSID, format="xml")
    assert "Unknown export format" in str(excinfo.value)


async def test_export_corrupt_store_fails_loudly(tmp_path, monkeypatch) -> None:
    """A wholesale-corrupt store must not export as an empty success — the tool
    surfaces MemoryCorruptionError as a distinct isError, not a green blob."""
    patch_fake_embeddings(monkeypatch)
    from sqllens.memory import MemoryCorruptionError

    def boom(self):
        raise MemoryCorruptionError("12 of 13 rows unrepresentable")

    monkeypatch.setattr("sqllens.memory.store.MemoryStore.iter_all", boom)
    mcp = build_server(_cfg(tmp_path, allow_admin_tools=True))
    with pytest.raises(ToolError) as excinfo:
        await _fn(mcp, "export_memories")(data_source_id=_DSID, format="json")
    assert "corrupt" in str(excinfo.value).lower()


async def test_stats_excludes_hits_older_than_30d(tmp_path, monkeypatch) -> None:
    """An old last_hit_date still counts the memory in tool_usage_count and
    top_hit_memories, but its hits are excluded from total_hits_last_30d."""
    patch_fake_embeddings(monkeypatch)
    cfg = _cfg(tmp_path, allow_admin_tools=True)
    mcp = build_server(cfg)
    await _fn(mcp, "add_memories")(
        data_source_id=_DSID, sql_pairs=[{"question": "old q", "sql": "SELECT 1"}]
    )
    listed = _parse(await _fn(mcp, "list_memories")(data_source_id=_DSID))
    memory_id = listed["memories"][0]["memory_id"]

    # Stamp an old hit directly on the row (simulating a retrieval long ago).
    from sqllens.memory import MemoryStore

    probe = MemoryStore(cfg)
    collection = probe._mem._get_collection()
    existing = collection.get(ids=[memory_id]).get("metadatas")[0]
    bumped = dict(existing)
    bumped["hit_count"] = 5
    bumped["last_hit_date"] = "2020-01-01T00:00:00"
    collection.update(ids=[memory_id], metadatas=[bumped])

    stats = _parse(await _fn(mcp, "get_memory_stats")(data_source_id=_DSID))
    assert stats["tool_usage_count"] == 1
    assert stats["total_hits_last_30d"] == 0  # old hit excluded from the window
    assert stats["top_hit_memories"][0]["hit_count"] == 5  # still a top-hit row


async def test_get_memory_and_not_found(tmp_path, monkeypatch) -> None:
    patch_fake_embeddings(monkeypatch)
    mcp = build_server(_cfg(tmp_path, allow_admin_tools=True))
    await _fn(mcp, "add_memories")(
        data_source_id=_DSID, sql_pairs=[{"question": "q1", "sql": "SELECT 1"}]
    )
    listed = _parse(await _fn(mcp, "list_memories")(data_source_id=_DSID))
    memory_id = listed["memories"][0]["memory_id"]

    got = _parse(await _fn(mcp, "get_memory")(data_source_id=_DSID, memory_id=memory_id))
    assert got["memory_id"] == memory_id
    assert got["question"] == "q1"
    # full embedding included
    assert "embedding" in got and got["embedding_dim"] == len(got["embedding"])

    missing = await _fn(mcp, "get_memory")(data_source_id=_DSID, memory_id="nope")
    assert isinstance(missing, CallToolResult)
    assert missing.is_error is True
    assert _parse(missing)["error"] == "memory not found"


async def test_delete_memory(tmp_path, monkeypatch) -> None:
    patch_fake_embeddings(monkeypatch)
    mcp = build_server(_cfg(tmp_path, allow_admin_tools=True))
    await _fn(mcp, "add_memories")(
        data_source_id=_DSID, sql_pairs=[{"question": "q", "sql": "SELECT 1"}]
    )
    listed = _parse(await _fn(mcp, "list_memories")(data_source_id=_DSID))
    memory_id = listed["memories"][0]["memory_id"]

    deleted = _parse(
        await _fn(mcp, "delete_memory")(data_source_id=_DSID, memory_id=memory_id)
    )
    assert deleted == {"deleted": True}

    again = await _fn(mcp, "delete_memory")(data_source_id=_DSID, memory_id=memory_id)
    assert isinstance(again, CallToolResult)
    assert again.is_error is True
    assert _parse(again)["deleted"] is False


async def test_clear_by_type(tmp_path, monkeypatch) -> None:
    patch_fake_embeddings(monkeypatch)
    mcp = build_server(_cfg(tmp_path, allow_admin_tools=True))
    await _fn(mcp, "add_memories")(
        data_source_id=_DSID,
        sql_pairs=[{"question": "q", "sql": "SELECT 1"}],
        schema_docs=[{"content": "doc"}],
    )
    cleared = _parse(
        await _fn(mcp, "clear_memories")(data_source_id=_DSID, memory_type="text")
    )
    assert cleared == {"deleted_count": 1}
    remaining = _parse(await _fn(mcp, "list_memories")(data_source_id=_DSID))
    assert remaining["total"] == 1
    assert remaining["memories"][0]["memory_type"] == "tool_usage"


# --- export round-trip --------------------------------------------------------


async def test_export_json_roundtrips_into_add(tmp_path, monkeypatch) -> None:
    """export_memories(JSON) output feeds straight back into add_memories."""
    patch_fake_embeddings(monkeypatch)
    mcp = build_server(_cfg(tmp_path, allow_admin_tools=True))
    await _fn(mcp, "add_memories")(
        data_source_id=_DSID,
        sql_pairs=[
            {"question": "q1", "sql": "SELECT 1"},
            {"question": "q2", "sql": "SELECT 2"},
        ],
        schema_docs=[{"content": "schema doc one"}],
    )

    exported = _parse(
        await _fn(mcp, "export_memories")(data_source_id=_DSID, format="json")
    )
    blob = json.loads(exported["data"])
    assert {"sql_pairs", "schema_docs"} == set(blob.keys())

    # Feed the export back into a *fresh* store unmodified → everything saves.
    mcp2 = build_server(_cfg(tmp_path / "second", allow_admin_tools=True))
    re_added = _parse(
        await _fn(mcp2, "add_memories")(data_source_id=_DSID, **blob)
    )
    assert re_added["saved_count"] == 3
    assert re_added["errors"] == []


async def test_export_empty_store_warns_but_succeeds(tmp_path, monkeypatch) -> None:
    """An empty store is not data loss (nothing existed) — it exports as a
    non-fatal success carrying an explanatory warning, matching the CLI."""
    patch_fake_embeddings(monkeypatch)
    mcp = build_server(_cfg(tmp_path, allow_admin_tools=True))
    result = await _fn(mcp, "export_memories")(data_source_id=_DSID, format="json")
    assert isinstance(result, str)
    payload = _parse(result)
    assert payload["lossy"] is False
    assert any("empty" in w for w in payload["warnings"])


async def test_export_csv_dropping_schema_docs_is_lossy(tmp_path, monkeypatch) -> None:
    """CSV can't carry schema docs; dropping ones that EXIST is genuine partial
    loss → isError, with the warning surfaced in the body."""
    patch_fake_embeddings(monkeypatch)
    mcp = build_server(_cfg(tmp_path, allow_admin_tools=True))
    await _fn(mcp, "add_memories")(
        data_source_id=_DSID,
        sql_pairs=[{"question": "q", "sql": "SELECT 1"}],
        schema_docs=[{"content": "doc that CSV cannot carry"}],
    )
    result = await _fn(mcp, "export_memories")(data_source_id=_DSID, format="csv")
    assert isinstance(result, CallToolResult)
    assert result.is_error is True
    payload = _parse(result)
    assert payload["lossy"] is True
    assert any("schema doc" in w for w in payload["warnings"])


# --- hit tracking -------------------------------------------------------------


async def test_export_csv_protection_survives_mcp_tool_wrapper(tmp_path, monkeypatch) -> None:
    patch_fake_embeddings(monkeypatch)
    mcp = build_server(_cfg(tmp_path, allow_admin_tools=True))
    values = [prefix + f"synthetic-{index}" for index, prefix in enumerate("=+-@\t\r\n")]
    await _fn(mcp, "add_memories")(
        data_source_id=_DSID, sql_pairs=[{"question": v, "sql": v} for v in values],
    )
    result = await _fn(mcp, "export_memories")(data_source_id=_DSID, format="csv")
    payload = _parse(result)
    assert isinstance(result, str)  # Nonfatal warning, not isError.
    assert payload["lossy"] is False
    assert len(payload["warnings"]) == 1
    assert "CSV formula protection" in payload["warnings"][0]
    assert "synthetic" not in payload["warnings"][0]
    rows = list(csv.reader(io.StringIO(payload["data"])))
    assert rows[0] == ["question", "sql"]
    assert sorted(rows[1:]) == sorted([["'" + v, "'" + v] for v in values])


async def test_hit_count_advances_on_retrieval(tmp_path, monkeypatch) -> None:
    """hit_count / last_hit_date advance when a memory is retrieved via the same
    search path query_database uses (search_similar_usage)."""
    patch_fake_embeddings(monkeypatch)
    cfg = _cfg(tmp_path, allow_admin_tools=True)
    mcp = build_server(cfg)
    await _fn(mcp, "add_memories")(
        data_source_id=_DSID,
        sql_pairs=[{"question": "how many users?", "sql": "SELECT count(*) FROM users"}],
    )

    # Reach the same retrieval method the agent's search tool calls at query
    # time. A second MemoryStore over the same persist dir/collection sees the
    # rows the admin tools wrote and shares their on-disk hit_count.
    from sqllens.memory import MemoryStore

    probe = MemoryStore(cfg)
    ctx = ToolContext(
        user=User(id="t"), conversation_id="c", request_id="r", agent_memory=probe._mem
    )

    before = _parse(await _fn(mcp, "list_memories")(data_source_id=_DSID))
    assert before["memories"][0]["hit_count"] == 0
    assert before["memories"][0]["last_hit_date"] is None

    hits = await probe._mem.search_similar_usage(
        question="how many users?", context=ctx, limit=10, similarity_threshold=0.0
    )
    assert len(hits) == 1

    after = _parse(await _fn(mcp, "list_memories")(data_source_id=_DSID))
    assert after["memories"][0]["hit_count"] == 1
    assert after["memories"][0]["last_hit_date"] is not None

    await probe._mem.search_similar_usage(
        question="how many users?", context=ctx, limit=10, similarity_threshold=0.0
    )
    after2 = _parse(await _fn(mcp, "list_memories")(data_source_id=_DSID))
    assert after2["memories"][0]["hit_count"] == 2


async def test_get_memory_stats(tmp_path, monkeypatch) -> None:
    patch_fake_embeddings(monkeypatch)
    cfg = _cfg(tmp_path, allow_admin_tools=True)
    mcp = build_server(cfg)
    await _fn(mcp, "add_memories")(
        data_source_id=_DSID,
        sql_pairs=[{"question": "q1", "sql": "SELECT 1"}],
        schema_docs=[{"content": "doc"}],
    )

    from sqllens.memory import MemoryStore

    probe = MemoryStore(cfg)
    ctx = ToolContext(
        user=User(id="t"), conversation_id="c", request_id="r", agent_memory=probe._mem
    )
    await probe._mem.search_similar_usage(
        question="q1", context=ctx, limit=10, similarity_threshold=0.0
    )

    stats = _parse(await _fn(mcp, "get_memory_stats")(data_source_id=_DSID))
    assert stats["tool_usage_count"] == 1
    assert stats["text_count"] == 1
    assert stats["total_hits_last_30d"] == 1
    assert len(stats["top_hit_memories"]) == 1
    assert stats["top_hit_memories"][0]["hit_count"] == 1


# --- auth gating on destructive tools -----------------------------------------


async def test_destructive_tools_blocked_without_auth(tmp_path, monkeypatch) -> None:
    patch_fake_embeddings(monkeypatch)
    # mode="none" and NOT insecure → destructive tools must refuse.
    cfg = build_test_config(
        tmp_path / "chroma",
        allow_admin_tools=True,
        auth=AuthConfig(mode="none", insecure=False),
    )
    mcp = build_server(cfg)

    for name, kwargs in (
        ("add_memories", {"sql_pairs": [{"question": "q", "sql": "SELECT 1"}]}),
        ("delete_memory", {"memory_id": "x"}),
        ("clear_memories", {}),
        ("update_memory_groups", {"memory_ids": ["x"], "clear": True}),
    ):
        with pytest.raises(ToolError) as excinfo:
            await _fn(mcp, name)(data_source_id=_DSID, **kwargs)
        assert "unauthenticated endpoint" in str(excinfo.value)

    # Read-only tools stay available even without auth.
    listed = _parse(await _fn(mcp, "list_memories")(data_source_id=_DSID))
    assert listed["total"] == 0


async def test_destructive_tools_allowed_with_bearer_auth(tmp_path, monkeypatch) -> None:
    patch_fake_embeddings(monkeypatch)
    cfg = build_test_config(
        tmp_path / "chroma",
        allow_admin_tools=True,
        auth=AuthConfig(mode="bearer", bearer_token="s3cr3t-token-value-padding-xxxxxxx"),
    )
    mcp = build_server(cfg)
    added = _parse(
        await _fn(mcp, "add_memories")(
            data_source_id=_DSID, sql_pairs=[{"question": "q", "sql": "SELECT 1"}]
        )
    )
    assert added["saved_count"] == 1
