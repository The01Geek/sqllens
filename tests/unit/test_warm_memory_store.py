# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""The HTTP warm-up (``prime_agent``) against a real Chroma memory store."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from chromadb.api.client import SharedSystemClient
from chromadb.api.models.Collection import Collection
from chromadb.utils.embedding_functions import DefaultEmbeddingFunction

from sqllens.agent.integrations.chromadb.agent_memory import ChromaAgentMemory
from sqllens.tools import _agent as agent_module
from sqllens.tools._agent import prime_agent
from tests.unit._config_builders import build_test_config
from tests.unit._memory_helpers import FakeEmbeddingFunction

_RECORDS = 500


@pytest.fixture(autouse=True)
def _stop_chroma_systems() -> Iterator[None]:
    # Chroma shares one client system per path; stopping it per instance breaks
    # the next open of the same path in this process, so stop them all at the end.
    yield
    SharedSystemClient.clear_system_cache()


def _close(memory: ChromaAgentMemory) -> None:
    memory._executor.shutdown(wait=True)


def _seed(persist_dir: Path) -> None:
    seed = ChromaAgentMemory(str(persist_dir), embedding_function=FakeEmbeddingFunction())
    collection = seed._get_collection()
    collection.add(
        ids=[f"id-{i:04}" for i in range(_RECORDS)],
        embeddings=[[float(i)] * 16 for i in range(_RECORDS)],
        documents=[f"q{i}" for i in range(_RECORDS)],
        metadatas=[
            {
                "question": f"q{i}",
                "tool_name": "run_sql",
                "args_json": '{"sql":"SELECT 1"}',
                "timestamp": f"2026-01-01T00:{i // 60:02}:{i % 60:02}",
                "success": True,
                "hit_count": i % 7,
                "last_hit_date": f"2026-02-{i % 28 + 1:02}",
            }
            for i in range(_RECORDS)
        ],
    )
    assert collection.count() == _RECORDS
    _close(seed)


def _snapshot(persist_dir: Path) -> dict[str, Any]:
    reader = ChromaAgentMemory(str(persist_dir))
    try:
        return reader._get_collection().get(include=["metadatas", "documents"])
    finally:
        _close(reader)


@pytest.fixture
def embed_calls(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Fail loudly and record any call of the default embedding function.

    Patched on the class: chromadb binds a ``DefaultEmbeddingFunction()``
    instance as a default argument at import, so patching the module name
    would miss it.
    """
    calls: list[int] = []

    def _call(self: DefaultEmbeddingFunction, input: list[str]) -> list[list[float]]:
        calls.append(len(input))
        raise AssertionError("the warm-up called the embedding function")

    monkeypatch.setattr(DefaultEmbeddingFunction, "__call__", _call)
    return calls


async def _prime(
    persist_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> ChromaAgentMemory:
    memory = ChromaAgentMemory(str(persist_dir))
    monkeypatch.setattr(
        agent_module, "build_agent", lambda _cfg: SimpleNamespace(agent_memory=memory)
    )
    await prime_agent(build_test_config(persist_dir=persist_dir))
    return memory


@pytest.mark.asyncio
async def test_warm_up_reads_at_most_one_record_and_embeds_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    embed_calls: list[int],
) -> None:
    persist_dir = tmp_path / "chroma"
    _seed(persist_dir)
    before = _snapshot(persist_dir)

    reads: list[tuple[str, dict, int]] = []
    real_get = Collection.get

    def _get(self: Collection, *args: Any, **kwargs: Any) -> Any:
        result = real_get(self, *args, **kwargs)
        reads.append(("get", kwargs, len(result["ids"])))
        return result

    def _forbidden(name: str):
        def _read(self: Collection, *args: Any, **kwargs: Any) -> Any:
            reads.append((name, kwargs, -1))
            raise AssertionError(f"the warm-up called collection.{name}")

        return _read

    with monkeypatch.context() as spy:
        spy.setattr(Collection, "get", _get)
        for name in ("count", "peek", "query", "search"):
            spy.setattr(Collection, name, _forbidden(name))
        memory = await _prime(persist_dir, monkeypatch)
    _close(memory)

    assert reads, "the warm-up made no collection read"
    assert all(method == "get" for method, _, _ in reads), reads
    assert all("limit" in kwargs and kwargs["limit"] is not None for _, kwargs, _ in reads), reads
    assert sum(returned for _, _, returned in reads) <= 1
    assert embed_calls == []

    # Writes nothing: every record, its metadata (hit_count, last_hit_date
    # included) and its document are unchanged.
    after = _snapshot(persist_dir)
    assert after["ids"] == before["ids"]
    assert after["metadatas"] == before["metadatas"]
    assert after["documents"] == before["documents"]
    assert len(after["ids"]) == _RECORDS


@pytest.mark.asyncio
async def test_warm_up_creates_missing_collection_without_embedding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    embed_calls: list[int],
) -> None:
    persist_dir = tmp_path / "fresh"
    assert not persist_dir.exists()

    memory = await _prime(persist_dir, monkeypatch)
    try:
        names = [c.name for c in memory._get_client().list_collections()]
    finally:
        _close(memory)

    assert memory.collection_name in names
    assert embed_calls == []


@pytest.mark.asyncio
async def test_warm_up_store_open_failure_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x")

    memory = ChromaAgentMemory(str(blocker / "chroma"))
    monkeypatch.setattr(
        agent_module, "build_agent", lambda _cfg: SimpleNamespace(agent_memory=memory)
    )
    try:
        # Chroma's open error type is not public; identity with open_error pins it.
        with pytest.raises(Exception) as exc_info:
            await prime_agent(build_test_config(persist_dir=tmp_path / "chroma"))
        assert exc_info.value is memory.open_error
    finally:
        _close(memory)
