# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""The ``update_memory_groups`` admin tool and the stats group catalog (issue #448)."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult

from sqllens.config import AuthConfig
from sqllens.memory import MemoryStore
from sqllens.memory import admin as memory_admin
from sqllens.memory import store as store_module
from sqllens.server import build_server
from tests.unit._config_builders import build_test_config
from tests.unit._memory_helpers import patch_fake_embeddings
from tests.unit._rule_set_fixtures import example_document
from tests.unit.test_memory_groups import _server_cfg

pytestmark = pytest.mark.asyncio

_DSID = "ds"
_GROUP_KEYS = ("memory_groups", "memory_tagged")


def _document() -> dict[str, Any]:
    """``finance`` and ``sales`` are configured; ``ops`` is listed by no rule set."""
    document = example_document()
    document["rule_sets"][0]["memory_groups"] = ["sales", "finance"]
    return document


def _fn(mcp: Any, name: str):
    return mcp._tool_manager.get_tool(name).fn


def _parse(result: Any) -> Any:
    if isinstance(result, CallToolResult):
        return json.loads(result.content[0].text)
    return json.loads(result)


def _error(result: Any) -> dict[str, Any]:
    assert isinstance(result, CallToolResult) and result.is_error, result
    return json.loads(result.content[0].text)


def _metadatas(store: MemoryStore) -> dict[str, dict[str, Any]]:
    got = store._mem._get_collection().get(include=["metadatas"])
    return dict(zip(got["ids"], got["metadatas"], strict=True))


def _put(store: MemoryStore, memory_id: str, **extra: Any) -> None:
    """Store one SQL pair with tracking keys set, so their preservation is visible."""
    metadata = {
        "question": f"q {memory_id}", "tool_name": "run_sql",
        "args_json": json.dumps({"sql": "SELECT 1"}), "timestamp": f"2026-01-01T{memory_id}",
        "success": True, "metadata_json": "{}", "hit_count": 7,
        "last_hit_date": "2026-02-02T00:00:00", **extra,
    }
    store._mem._get_collection().upsert(
        ids=[memory_id], documents=[metadata["question"]], embeddings=[[0.1] * 384],
        metadatas=[metadata],
    )


def _tagged(*groups: str) -> dict[str, Any]:
    return {"memory_groups": list(groups), "memory_tagged": True}


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    patch_fake_embeddings(monkeypatch)
    cfg = _server_cfg(tmp_path, _document())
    return build_server(cfg), MemoryStore(cfg), cfg


@pytest.fixture
def plain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """No rule-set file."""
    patch_fake_embeddings(monkeypatch)
    cfg = _server_cfg(tmp_path, None)
    return build_server(cfg), MemoryStore(cfg), cfg


async def _update(mcp: Any, **kwargs: Any) -> Any:
    return await _fn(mcp, "update_memory_groups")(data_source_id=_DSID, **kwargs)


# --- tool surface --------------------------------------------------------------


@pytest.mark.parametrize("enabled", [True, False])
async def test_tool_is_listed_only_with_admin_tools(tmp_path, monkeypatch, enabled) -> None:
    patch_fake_embeddings(monkeypatch)
    cfg = build_test_config(tmp_path / "chroma", allow_admin_tools=enabled)
    tools = {tool.name: tool for tool in await build_server(cfg).list_tools()}
    if not enabled:
        assert "update_memory_groups" not in tools
        return
    schema = tools["update_memory_groups"].input_schema
    assert set(schema["properties"]) == {"data_source_id", "memory_ids", "add", "remove", "clear"}
    assert schema["properties"]["add"]["default"] == []
    assert schema["properties"]["remove"]["default"] == []
    assert schema["properties"]["clear"]["default"] is False
    assert set(schema["required"]) == {"data_source_id", "memory_ids"}


# --- the update itself ---------------------------------------------------------


async def test_clear_then_remove_then_add_from_stored_groups(env) -> None:
    mcp, store, _ = env
    _put(store, "a", **_tagged("finance", "ops"))
    _put(store, "b", **_tagged("ops"))
    _put(store, "c")
    result = _parse(await _update(mcp, memory_ids=["a", "b", "c"], remove=["ops"], add=["sales"]))
    assert result == {"memories": [
        {"memory_id": "a", "groups": ["finance", "sales"]},
        {"memory_id": "b", "groups": ["sales"]},
        {"memory_id": "c", "groups": ["sales"]},
    ]}
    cleared = _parse(await _update(mcp, memory_ids=["a"], clear=True, add=["finance"]))
    assert cleared["memories"] == [{"memory_id": "a", "groups": ["finance"]}]
    # clear runs before add, and remove before add: a name in add survives clear.
    listed = _parse(await _fn(mcp, "list_memories")(data_source_id=_DSID))["memories"]
    assert {m["memory_id"]: m["groups"] for m in listed} == {
        "a": ["finance"], "b": ["sales"], "c": ["sales"],
    }


async def test_a_group_added_after_the_client_read_survives(env) -> None:
    mcp, store, _ = env
    _put(store, "a", **_tagged("finance", "ops"))
    seen = _parse(await _fn(mcp, "get_memory")(data_source_id=_DSID, memory_id="a"))["groups"]
    assert seen == ["finance", "ops"]
    store.add_groups({"a": ["sales"]})  # an import's merge, after the client's read
    result = _parse(await _update(mcp, memory_ids=["a"], remove=["ops"]))
    assert result["memories"] == [{"memory_id": "a", "groups": ["finance", "sales"]}]


async def test_reads_computes_and_writes_in_one_worker_call(env, monkeypatch) -> None:
    _, store, cfg = env
    _put(store, "a", **_tagged("finance"))
    calls: list[str] = []
    original = store_module.run_memory_call

    async def recording(func, /, *args, **kwargs):
        calls.append(func.__name__)
        return await original(func, *args, **kwargs)

    monkeypatch.setattr(store_module, "run_memory_call", recording)
    threads: list[str] = []
    real = MemoryStore.update_groups

    def spy(self, *args, **kwargs):
        threads.append(threading.current_thread().name)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(MemoryStore, "update_groups", spy)
    await _update(build_server(cfg), memory_ids=["a"], add=["sales"])
    assert calls == ["update_memory_groups"]
    assert len(threads) == 1 and threads[0].startswith("sqllens-memory")


async def test_update_and_add_memories_never_run_together(env, monkeypatch) -> None:
    mcp, store, _ = env
    _put(store, "a", **_tagged("finance"))
    release = threading.Event()
    entered = threading.Event()
    real = MemoryStore.update_groups

    def held(self, *args, **kwargs):
        entered.set()
        release.wait(15)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(MemoryStore, "update_groups", held)
    add_started = asyncio.Event()
    real_add = memory_admin.add_memories

    async def add(*args, **kwargs):
        add_started.set()
        return await real_add(*args, **kwargs)

    monkeypatch.setattr(memory_admin, "add_memories", add)
    update = asyncio.create_task(_update(mcp, memory_ids=["a"], add=["sales"]))
    assert await asyncio.to_thread(entered.wait, 15)
    adding = asyncio.create_task(_fn(mcp, "add_memories")(
        data_source_id=_DSID, schema_docs=[{"content": "d", "groups": ["finance"]}]
    ))
    await asyncio.sleep(0.3)
    assert not add_started.is_set()
    release.set()
    await update
    await adding
    assert add_started.is_set()


async def test_untagging_removes_both_keys_on_a_real_store(env) -> None:
    mcp, store, cfg = env
    _put(store, "a", **_tagged("finance", "ops"))
    _put(store, "b", **_tagged("ops"))
    _parse(await _update(mcp, memory_ids=["a"], clear=True))
    _parse(await _update(mcp, memory_ids=["b"], remove=["ops"]))
    stored = _metadatas(MemoryStore(cfg))
    for memory_id in ("a", "b"):
        assert not set(_GROUP_KEYS) & set(stored[memory_id]), stored[memory_id]
    listed = _parse(await _fn(mcp, "list_memories")(data_source_id=_DSID))["memories"]
    assert all(m["groups"] == [] for m in listed)
    one = _parse(await _fn(mcp, "get_memory")(data_source_id=_DSID, memory_id="a"))
    assert one["groups"] == []


async def test_other_metadata_keys_are_kept(env) -> None:
    mcp, store, _ = env
    _put(store, "a", **_tagged("finance"))
    _put(store, "b")
    before = _metadatas(store)
    await _update(mcp, memory_ids=["a", "b"], add=["sales"])
    await _update(mcp, memory_ids=["a", "b"], clear=True)
    after = _metadatas(store)
    for memory_id in ("a", "b"):
        kept = {k: v for k, v in before[memory_id].items() if k not in _GROUP_KEYS}
        assert {k: v for k, v in after[memory_id].items() if k not in _GROUP_KEYS} == kept
        assert kept["hit_count"] == 7 and kept["last_hit_date"] and kept["timestamp"]


# --- refusals ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "needle"),
    [
        ({"memory_ids": ["a"], "add": ["ops"]}, "'ops'"),
        ({"memory_ids": ["a", "nope"], "add": ["sales"]}, "nope"),
        ({"memory_ids": [], "add": ["sales"]}, "empty"),
        ({"memory_ids": [f"id{i}" for i in range(1001)], "add": ["sales"]}, "1000"),
        ({"memory_ids": ["a", "b", "a"], "add": ["sales"]}, "repeats"),
        ({"memory_ids": ["a"]}, "clear is false"),
        ({"memory_ids": ["a"], "add": ["sales"], "remove": ["sales"]}, "both"),
        ({"memory_ids": ["a", "bad"], "remove": ["finance"]}, "bad"),
        ({"memory_ids": ["a", "bad"], "add": ["sales"]}, "bad"),
    ],
)
async def test_refusals_write_nothing(env, kwargs, needle) -> None:
    mcp, store, _ = env
    _put(store, "a", **_tagged("finance"))
    _put(store, "b")
    _put(store, "bad", memory_tagged=True)
    before = _metadatas(store)
    body = _error(await _update(mcp, **kwargs))
    assert needle in body["error"]
    assert "groups" in body["error"]
    assert "bundle" not in body["error"] and "Nothing was imported" not in body["error"]
    assert _metadatas(store) == before


async def test_unreadable_refusal_names_only_unreadable_ids(env) -> None:
    mcp, store, _ = env
    _put(store, "a", **_tagged("finance"))
    _put(store, "bad", memory_tagged=True)
    body = _error(await _update(mcp, memory_ids=["a", "bad"], remove=["finance"]))
    assert body["memory_ids"] == ["bad"]


async def test_add_is_refused_without_a_rule_set_file(plain) -> None:
    mcp, store, _ = plain
    _put(store, "a", **_tagged("ops"))
    before = _metadatas(store)
    body = _error(await _update(mcp, memory_ids=["a"], add=["ops"]))
    assert "'ops'" in body["error"]
    assert _metadatas(store) == before


async def test_write_auth_refuses_like_delete_memory(tmp_path, monkeypatch) -> None:
    patch_fake_embeddings(monkeypatch)
    cfg = build_test_config(
        tmp_path / "chroma", allow_admin_tools=True, auth=AuthConfig(mode="none", insecure=False)
    )
    mcp = build_server(cfg)
    store = MemoryStore(cfg)
    _put(store, "a", **_tagged("ops"))
    before = _metadatas(store)
    with pytest.raises(ToolError) as deleted:
        await _fn(mcp, "delete_memory")(data_source_id=_DSID, memory_id="a")
    with pytest.raises(ToolError) as updated:
        await _update(mcp, memory_ids=["a"], clear=True)
    assert str(updated.value) == str(deleted.value).replace("delete_memory", "update_memory_groups")
    assert "unauthenticated endpoint" in str(updated.value)
    assert _metadatas(store) == before


# --- removal is never refused for its name -------------------------------------


async def test_removal_of_unlisted_or_unheld_names_succeeds(env) -> None:
    mcp, store, _ = env
    _put(store, "a", **_tagged("finance", "ops"))
    _put(store, "b", **_tagged("finance"))
    result = _parse(await _update(mcp, memory_ids=["a", "b"], remove=["ops", "never-held"]))
    assert result["memories"] == [
        {"memory_id": "a", "groups": ["finance"]},
        {"memory_id": "b", "groups": ["finance"]},
    ]


async def test_remove_and_clear_work_without_a_rule_set_file(plain) -> None:
    mcp, store, _ = plain
    _put(store, "a", **_tagged("ops", "hr"))
    _put(store, "b", **_tagged("ops"))
    assert _parse(await _update(mcp, memory_ids=["a"], remove=["ops"]))["memories"] == [
        {"memory_id": "a", "groups": ["hr"]}
    ]
    assert _parse(await _update(mcp, memory_ids=["a", "b"], clear=True))["memories"] == [
        {"memory_id": "a", "groups": []}, {"memory_id": "b", "groups": []},
    ]


@pytest.mark.parametrize(
    ("add", "expected"), [([], []), (["sales", "finance"], ["finance", "sales"])]
)
async def test_unreadable_groups_can_be_cleared_and_regrouped(env, add, expected) -> None:
    mcp, store, _ = env
    _put(store, "bad", memory_tagged=True, memory_groups=[1, 2])
    listed = _parse(await _fn(mcp, "list_memories")(data_source_id=_DSID))["memories"]
    assert listed[0]["groups"] is None
    result = _parse(await _update(mcp, memory_ids=["bad"], clear=True, add=add))
    assert result["memories"] == [{"memory_id": "bad", "groups": expected}]
    listed = _parse(await _fn(mcp, "list_memories")(data_source_id=_DSID))["memories"]
    assert listed[0]["groups"] == expected


# --- read-back -----------------------------------------------------------------


async def test_a_record_written_wrong_is_reported(env, monkeypatch) -> None:
    mcp, store, _ = env
    _put(store, "a", **_tagged("finance"))
    _put(store, "b", **_tagged("finance"))
    real = store_module.with_groups

    def wrong_for_b(metadata, groups):
        if metadata.get("question") == "q b":
            return real(metadata, ["finance"])
        return real(metadata, groups)

    monkeypatch.setattr(store_module, "with_groups", wrong_for_b)
    body = _error(await _update(mcp, memory_ids=["a", "b"], remove=["finance"]))
    assert body["memory_ids"] == ["b"]
    assert "b" in body["error"]


async def test_a_record_missing_at_read_back_is_reported(env, monkeypatch) -> None:
    mcp, store, _ = env
    _put(store, "a", **_tagged("finance"))
    _put(store, "b", **_tagged("finance"))
    collection_type = type(store._mem._get_collection())
    real_update = collection_type.update

    def update_then_delete(self, *args, **kwargs):
        real_update(self, *args, **kwargs)
        self.delete(ids=["a"])

    monkeypatch.setattr(collection_type, "update", update_then_delete)
    body = _error(await _update(mcp, memory_ids=["a", "b"], add=["sales"]))
    assert body["memory_ids"] == ["a"]


# --- stats catalog -------------------------------------------------------------


async def test_stats_report_the_configured_groups(env, plain) -> None:
    stats = _parse(await _fn(env[0], "get_memory_stats")(data_source_id=_DSID))
    assert stats["configured_groups"] == ["finance", "sales"]
    assert stats["rule_sets_configured"] is True
    stats = _parse(await _fn(plain[0], "get_memory_stats")(data_source_id=_DSID))
    assert stats["configured_groups"] == []
    assert stats["rule_sets_configured"] is False
