# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""The shipped MySQL demo config loads and points at the demo container.

No database is started. The release smoke step reads nothing under
``examples/``, so these are the automated checks on the files the first-run
walkthroughs use.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from sqlalchemy.engine.url import make_url
from typer.testing import CliRunner

from sqllens.cli import app
from sqllens.config import Config

DEMO = Path(__file__).resolve().parents[2] / "examples" / "mysql-demo"


@pytest.fixture(autouse=True)
def _no_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    # An exported SQLLENS_* value would override the file under test.
    for name in list(os.environ):
        if name.startswith("SQLLENS_"):
            monkeypatch.delenv(name)


def test_demo_config_points_at_the_demo_container() -> None:
    cfg = Config.load(DEMO / "sqllens.toml")
    url = make_url(cfg.database.url)
    assert url.drivername == "mysql+pymysql"
    assert (url.username, url.password) == ("chinook_reader", "chinook_reader")
    assert (url.host, url.port, url.database) == ("127.0.0.1", 3306, "Chinook")
    assert cfg.database.read_only is True
    assert Path(cfg.memory.persist_dir) == Path("examples/mysql-demo/chroma")
    # The port the config connects to is the one the compose file publishes.
    assert '"127.0.0.1:3306:3306"' in (DEMO / "compose.yaml").read_text(encoding="utf-8")


def test_validate_accepts_the_demo_config_without_a_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SQLLENS_LLM__API_KEY", "sk-ant-placeholder")
    result = CliRunner().invoke(app, ["validate", "-c", str(DEMO / "sqllens.toml")])
    assert result.exit_code == 0, result.output
    assert "Config OK" in result.output
