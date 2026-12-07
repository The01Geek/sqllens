# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""``RunSqlTool`` keeps query results in memory and writes no file.

It used to save every read query's full result as ``query_results_<id>.csv``
through its file system and name that file to the model. Nothing read the file
and nothing deleted it.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from sqllens.agent import User
from sqllens.agent.capabilities.sql_runner import RunSqlToolArgs, SqlRunner
from sqllens.agent.core.tool import ToolContext
from sqllens.agent.integrations.local import LocalFileSystem
from sqllens.agent.tools.run_sql import RunSqlTool

from ._agent_stubs import StubAgentMemory


class _FrameRunner(SqlRunner):
    def __init__(self, df: pd.DataFrame) -> None:
        self._df = df

    async def run_sql(self, args: RunSqlToolArgs, context: ToolContext) -> pd.DataFrame:
        return self._df.copy()


def _context() -> ToolContext:
    return ToolContext(
        user=User(id="test-user"),
        conversation_id="c",
        request_id="r",
        agent_memory=StubAgentMemory(),
    )


async def test_successful_read_creates_no_file_and_names_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = tmp_path / "scratch"
    cwd = tmp_path / "cwd"
    scratch.mkdir()
    cwd.mkdir()
    # A tool built without a file system used to write under the working directory.
    monkeypatch.chdir(cwd)
    df = pd.DataFrame({"id": [1, 2], "label": ["red widget", "blue widget"]})
    tool = RunSqlTool(
        sql_runner=_FrameRunner(df),
        file_system=LocalFileSystem(str(scratch)),
        dialect="mysql",
    )

    out = await tool.execute(_context(), RunSqlToolArgs(sql="SELECT id, label FROM widgets"))

    assert out.success is True
    assert out.metadata["row_count"] == 2
    assert list(scratch.rglob("*")) == []
    assert list(cwd.rglob("*")) == []
    assert out.result_for_llm == "id,label\n1,red widget\n2,blue widget\n"
    assert "saved to file" not in out.result_for_llm
    assert "query_results_" not in out.result_for_llm
    assert "output_file" not in out.metadata
    assert "query_results_" not in out.ui_component.model_dump_json()
