# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""Memory limits and listing pages, checked through the MCP client."""

import json
from unittest.mock import AsyncMock, Mock

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from sqllens._memory_consistency import MemoryChangedError
from sqllens.config import AuthConfig
from sqllens.memory import admin
from sqllens.memory.schema import MAX_BUNDLE_ITEMS
from sqllens.memory.store import MemoryRecord, MemoryStore


async def test_memory_limits_on_the_wire(make_server, monkeypatch):
    build_app = make_server.__globals__["build_asgi_app"]

    def with_memory_admin(cfg):
        cfg.memory.allow_admin_tools = True
        return build_app(cfg)

    monkeypatch.setitem(make_server.__globals__, "build_asgi_app", with_memory_admin)
    importer = AsyncMock()
    reader = Mock()
    monkeypatch.setattr(admin, "import_bundle", importer)
    monkeypatch.setattr(admin, "list_memories", reader)
    handle = make_server(AuthConfig(mode="none", insecure=True))
    async with streamable_http_client(handle.mcp_url) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            tool = next(tool for tool in tools if tool.name == "list_memories")
            assert tool.input_schema["properties"]["limit"]["maximum"] == 1000
            result = await session.call_tool(
                "list_memories",
                {
                    "data_source_id": "test",
                    "limit": 1001,
                },
            )
            assert result.is_error
            assert "1000" in "".join(getattr(item, "text", "") for item in result.content)
            reader.assert_not_called()

            result = await session.call_tool(
                "add_memories",
                {
                    "data_source_id": "test",
                    "sql_pairs": [{"question": "test", "sql": "SELECT 1"}] * (MAX_BUNDLE_ITEMS + 1),
                },
            )
            assert result.is_error
            assert "item cap" in "".join(getattr(item, "text", "") for item in result.content)
            importer.assert_not_called()


async def test_overlapping_memory_write_returns_retry_error_on_the_wire(make_server, monkeypatch):
    build_app = make_server.__globals__["build_asgi_app"]

    def with_memory_admin(cfg):
        cfg.memory.allow_admin_tools = True
        return build_app(cfg)

    monkeypatch.setitem(make_server.__globals__, "build_asgi_app", with_memory_admin)
    monkeypatch.setattr(admin, "list_memories", Mock(side_effect=MemoryChangedError))
    handle = make_server(AuthConfig(mode="none", insecure=True))
    async with streamable_http_client(handle.mcp_url) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool("list_memories", {"data_source_id": "test"})
            assert result.is_error is True
            message = result.content[0].text
            assert "Memory store changed during listing; retry the request." in message
            assert result.structured_content is None
            assert '\"memories\":' not in message


async def test_listing_cursor_on_the_wire(make_server, monkeypatch):
    build_app = make_server.__globals__["build_asgi_app"]

    def with_memory_admin(cfg):
        cfg.memory.allow_admin_tools = True
        return build_app(cfg)

    monkeypatch.setitem(make_server.__globals__, "build_asgi_app", with_memory_admin)
    scans = []

    def iter_records(self, *, include_embeddings=False):
        scans.append(1)
        for i in range(5):
            yield MemoryRecord(memory_id=f"m{i}", metadata={"timestamp": "same", "question": "q"})

    monkeypatch.setattr(MemoryStore, "iter_records", iter_records)
    handle = make_server(AuthConfig(mode="none", insecure=True))
    async with streamable_http_client(handle.mcp_url) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            text = next(tool for tool in tools if tool.name == "list_memories").description
            for phrase in ("``cursor``", "``next_cursor``", "Stop only", "whole walk"):
                assert phrase in text

            async def call(**arguments):
                return await session.call_tool(
                    "list_memories", {"data_source_id": "test", "limit": 2, **arguments}
                )

            ids, cursor = [], None
            for _ in range(3):
                page = json.loads((await call(cursor=cursor)).content[0].text)
                ids += [row["memory_id"] for row in page["memories"]]
                cursor = page.get("next_cursor") or cursor
            assert ids == ["m4", "m3", "m2", "m1", "m0"]
            assert "next_cursor" not in page

            # The SDK decodes the text "null" to None: the first page.
            first = json.loads((await call(cursor="null")).content[0].text)
            assert [row["memory_id"] for row in first["memories"]] == ["m4", "m3"]

            scanned = len(scans)
            bad = ["", "123", '["a", "b"]', {"a": 1}, 5, cursor[:-4], "[" * 20000]
            for value in bad:
                for limit in (0, 2):
                    result = await call(cursor=value, limit=limit)
                    assert result.is_error, value
                    assert '"memories":' not in result.content[0].text
            mismatch = await call(cursor=cursor, memory_type="text")
            assert mismatch.is_error
            assert "does not match memory_type" in mismatch.content[0].text
            assert len(scans) == scanned
