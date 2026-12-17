# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""Bound memory work before writes and avoid materializing an entire listing."""

import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError

from sqllens._memory_consistency import CollectionState
from sqllens.agent.core.registry import ToolRegistry
from sqllens.agent.core.tool import ToolCall, ToolContext
from sqllens.agent.core.user import User
from sqllens.agent.tools.agent_memory import (
    SearchSavedCorrectToolUsesParams,
    SearchSavedCorrectToolUsesTool,
)
from sqllens.memory import admin
from sqllens.memory.schema import MAX_BUNDLE_ITEMS
from sqllens.memory.store import MemoryStore

from ._agent_stubs import StubAgentMemory


@pytest.mark.parametrize("kind", ["sql_pairs", "schema_docs"])
async def test_oversized_add_rejected_before_validation_or_store_work(kind):
    store = Mock()
    with pytest.raises(ValueError, match="item cap"):
        await admin.add_memories(store, **{kind: [{}] * (MAX_BUNDLE_ITEMS + 1)})
    assert store.mock_calls == []


@pytest.mark.parametrize(
    "kind,item,method",
    [
        ("sql_pairs", {"question": "valid", "sql": "SELECT 1"}, "add_sql_pair"),
        ("schema_docs", {"content": "valid schema note"}, "add_schema_doc"),
    ],
)
async def test_exact_add_boundary_preserves_deduplication(kind, item, method):
    store = Mock()
    store.dedup_entries.return_value = []
    writer = AsyncMock()
    setattr(store, method, writer)
    result = await admin.add_memories(store, **{kind: [item] * MAX_BUNDLE_ITEMS})
    assert result["saved_count"] == 1
    assert result["duplicate_count"] == MAX_BUNDLE_ITEMS - 1
    assert result["errors"] == []
    writer.assert_awaited_once()


async def test_mixed_errors_keep_indices_and_counts_without_raw_details():
    store = Mock()
    store.dedup_entries.return_value = []
    store.add_sql_pair = AsyncMock(side_effect=[None, RuntimeError("synthetic-private-path")])
    result = await admin.add_memories(
        store,
        sql_pairs=[
            {"question": "valid", "sql": "SELECT 1"},
            {"question": "invalid", "sql": {"secret": "synthetic-secret-canary"}},
            {"question": "failed write", "sql": "SELECT 2"},
        ],
    )
    assert result["saved_count"] == 1
    assert [error["index"] for error in result["errors"]] == [1, 2]
    assert "synthetic-secret-canary" not in json.dumps(result)
    assert "synthetic-private-path" not in json.dumps(result)
    assert "sql:" in result["errors"][0]["error"]
    assert "Failed to save" in result["errors"][1]["error"]


class PagedCollection:
    def __init__(self, count=1200):
        self.count = count
        self.calls = []

    def get(self, *, include, limit=None, offset=0):
        self.calls.append((limit, offset, include))
        assert limit is not None and 0 < limit <= 256, "unbounded collection read"
        rows = list(range(offset, min(offset + limit, self.count)))
        return {
            "ids": [str(i) for i in rows],
            "metadatas": [
                {"timestamp": f"{i:06d}", "is_text_memory": i % 2 == 1, "content": f"note {i}"}
                for i in rows
            ],
            "embeddings": [[float(i)] * 12 for i in rows] if "embeddings" in include else None,
        }


def store_with_pages(collection):
    store = object.__new__(MemoryStore)
    store._mem = SimpleNamespace(
        _get_collection=lambda: collection, _collection_state=CollectionState()
    )
    return store


def test_listing_pages_store_and_preserves_newest_first_total_and_preview():
    collection = PagedCollection()
    result = admin.list_memories(
        store_with_pages(collection),
        memory_type="text",
        limit=3,
        include_embedding_preview=True,
    )
    assert result["total"] == 600
    assert [row["memory_id"] for row in result["memories"]] == ["1199", "1197", "1195"]
    assert result["memories"][0]["embedding_preview"] == [1199.0] * 8
    assert result["memories"][0]["embedding_dim"] == 12
    assert len(collection.calls) == 5


def test_zero_limit_still_counts_matching_rows():
    collection = PagedCollection()
    result = admin.list_memories(store_with_pages(collection), limit=0)
    assert result == {"memories": [], "total": 1200}
    assert all("embeddings" not in call[2] for call in collection.calls)


def test_default_listing_limit_and_equal_timestamp_order():
    collection = PagedCollection()
    original_get = collection.get

    def same_timestamp(**kwargs):
        rows = original_get(**kwargs)
        for metadata in rows["metadatas"]:
            metadata["timestamp"] = "same"
        return rows

    collection.get = same_timestamp
    result = admin.list_memories(store_with_pages(collection))
    assert result["total"] == 1200
    ids = sorted((str(i) for i in range(1200)), reverse=True)
    assert [row["memory_id"] for row in result["memories"]] == ids[:1000]
    rest = admin.list_memories(store_with_pages(collection), cursor=result["next_cursor"])
    assert [row["memory_id"] for row in rest["memories"]] == ids[1000:]
    assert rest["total"] == 1200 and "next_cursor" not in rest


def test_next_cursor_is_absent_when_the_last_matching_row_was_returned():
    store = store_with_pages(PagedCollection(4))
    assert set(admin.list_memories(store, limit=4)) == {"memories", "total"}
    assert "next_cursor" in admin.list_memories(store, limit=3)
    # Two of the four rows are text memories, so a page of two is the whole type.
    assert "next_cursor" not in admin.list_memories(store, memory_type="text", limit=2)


def test_mixed_and_missing_timestamps_are_ordered_by_text_and_returned_as_stored():
    stamps = {"a": None, "b": "", "c": 5, "d": "2026-01-01", "e": 2.5, "f": "absent"}
    metadatas = [
        {"question": key} if key == "f" else {"question": key, "timestamp": value}
        for key, value in stamps.items()
    ]
    collection = Mock()
    collection.get.return_value = {"ids": list(stamps), "metadatas": metadatas}
    store = store_with_pages(collection)
    listed = admin.list_memories(store)["memories"]
    assert [row["memory_id"] for row in listed] == ["c", "d", "e", "f", "b", "a"]
    assert {row["memory_id"]: row["timestamp"] for row in listed} == {**stamps, "f": None}
    walked, cursor = [], None
    while True:
        page = admin.list_memories(store, limit=1, cursor=cursor)
        walked += [row["memory_id"] for row in page["memories"]]
        cursor = page.get("next_cursor")
        if cursor is None:
            break
    assert walked == [row["memory_id"] for row in listed]


@pytest.mark.parametrize("with_cursor", [False, True])
def test_listing_retains_at_most_limit_candidates(monkeypatch, with_cursor):
    collection = PagedCollection()
    store = store_with_pages(collection)
    cursor = admin.list_memories(store, limit=100)["next_cursor"] if with_cursor else None
    seen = []
    real = admin.heapq.nlargest

    def spy(limit, records, key):
        assert not isinstance(records, (list, tuple)), "scan was materialized"
        seen.append(limit)
        return real(limit, records, key=key)

    monkeypatch.setattr(admin.heapq, "nlargest", spy)
    page = admin.list_memories(store, limit=7, cursor=cursor)
    assert seen == [7] and len(page["memories"]) == 7 and page["total"] == 1200


def _b64(payload) -> str:
    raw = payload if isinstance(payload, bytes) else json.dumps(
        payload, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode()


_ISSUED = admin.list_memories(store_with_pages(PagedCollection()), limit=1)["next_cursor"]
_PARTS = json.loads(base64.urlsafe_b64decode(_ISSUED))


@pytest.mark.parametrize("limit", [0, 10])
@pytest.mark.parametrize(
    "cursor",
    [
        pytest.param("", id="empty"),
        pytest.param(_ISSUED[:-4], id="cut-short"),
        pytest.param(_ISSUED[:-1], id="one-character-cut"),
        pytest.param(_ISSUED + "\n", id="trailing-newline"),
        pytest.param(json.dumps(_PARTS), id="plain-json"),
        pytest.param("not a cursor é", id="not-base64"),
        pytest.param(_b64(b"\xff\xfe\xfd"), id="not-text"),
        pytest.param(_b64(_PARTS[1:]), id="part-removed"),
        pytest.param(_b64([*_PARTS, "x"]), id="part-added"),
        pytest.param(_b64(["bogus", *_PARTS[1:]]), id="unknown-type"),
        pytest.param(_b64([[], *_PARTS[1:]]), id="type-not-text"),
        pytest.param(_b64([_PARTS[0], 5, _PARTS[2]]), id="timestamp-not-text"),
        pytest.param(_b64([*_PARTS[:2], None]), id="id-not-text"),
        pytest.param(_b64({"a": 1}), id="object"),
        pytest.param(_b64(b"[" * 3000), id="deeply-nested"),
        pytest.param(_b64([None, "t", "x" * 4096]), id="too-long"),
    ],
)
def test_malformed_cursor_is_refused_before_storage(cursor, limit):
    collection = PagedCollection()
    with pytest.raises(admin.MemoryInputError, match="cursor is invalid"):
        admin.list_memories(store_with_pages(collection), limit=limit, cursor=cursor)
    assert collection.calls == []


def test_cursor_length_limit_is_inclusive():
    # 3,072 payload bytes encode to exactly 4,096 characters.
    overhead = len(json.dumps([None, "t", ""], separators=(",", ":")))
    at_limit = _b64([None, "t", "x" * (3072 - overhead)])
    assert len(at_limit) == admin.MAX_CURSOR_LENGTH == 4096
    assert admin.list_memories(store_with_pages(PagedCollection(3)), cursor=at_limit)["total"] == 3


@pytest.mark.parametrize("limit", [0, 10])
@pytest.mark.parametrize("issued", [None, "text", "tool_usage"])
@pytest.mark.parametrize("sent", [None, "text", "tool_usage"])
def test_cursor_is_bound_to_its_memory_type_selection(issued, sent, limit):
    cursor = admin.list_memories(
        store_with_pages(PagedCollection()), memory_type=issued, limit=1
    )["next_cursor"]
    collection = PagedCollection()
    store = store_with_pages(collection)
    if issued == sent:
        assert "memories" in admin.list_memories(
            store, memory_type=sent, limit=limit, cursor=cursor)
        return
    with pytest.raises(admin.MemoryInputError, match="does not match memory_type") as err:
        admin.list_memories(store, memory_type=sent, limit=limit, cursor=cursor)
    assert (issued or "all types") in str(err.value) and (sent or "all types") in str(err.value)
    assert collection.calls == []


@pytest.mark.parametrize("limit", [-1, 1001, None])
def test_invalid_listing_limit_rejected_before_storage(limit):
    collection = PagedCollection()
    with pytest.raises(ValueError, match="limit"):
        admin.list_memories(store_with_pages(collection), limit=limit)
    assert collection.calls == []


@pytest.mark.parametrize("limit", [0, -1, 101, 1000000])
def test_search_limit_rejects_out_of_range_values(limit):
    with pytest.raises(ValidationError):
        SearchSavedCorrectToolUsesParams(question="sample", limit=limit)


@pytest.mark.parametrize("limit", [None, 1, 10, 100])
def test_search_limit_preserves_supported_values(limit):
    assert SearchSavedCorrectToolUsesParams(question="sample", limit=limit).limit == limit


@pytest.mark.parametrize("limit", [None, 1, 100, 101])
async def test_registry_search_limit_signal_and_backend_calls(limit):
    memory = StubAgentMemory()
    memory.search_similar_usage = AsyncMock(return_value=[])
    context = ToolContext(
        user=User(id="test"), conversation_id="c", request_id="r", agent_memory=memory
    )
    registry = ToolRegistry()
    registry.register_local_tool(SearchSavedCorrectToolUsesTool(), access_groups=[])
    result = await registry.execute(
        ToolCall(
            id="test",
            name="search_saved_correct_tool_uses",
            arguments={"question": "test", "limit": limit},
        ),
        context,
    )
    if limit == 101:
        assert result.success is False
        assert "limit" in result.error and "100" in result.error
        memory.search_similar_usage.assert_not_awaited()
    else:
        assert result.success is True
        assert memory.search_similar_usage.await_args.kwargs["limit"] == (limit or 10)
