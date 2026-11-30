# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""The shipped MySQL demo config loads and points at the demo container.

No database is started. The release smoke step reads nothing under
``examples/``, so these are the automated checks on the files the first-run
walkthroughs use.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest
from sqlalchemy.engine.url import make_url
from sqlglot.dialects.mysql import MySQL
from typer.testing import CliRunner

from sqllens.cli import app
from sqllens.config import Config

DEMO = Path(__file__).resolve().parents[2] / "examples" / "mysql-demo"
# The upstream v1.4.5 release asset, as the removal issue records it.
_CHINOOK_SHA256 = "02a1835417c3ea19bff64e1d1f22be738ce51b3f88b0473c24eebff9a3ccde4b"
_CHINOOK_BYTES = 616_450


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
    # The port the config connects to is the one the compose file publishes,
    # and the healthcheck logs in as the config's user against its database.
    compose = (DEMO / "compose.yaml").read_text(encoding="utf-8")
    assert '"127.0.0.1:3306:3306"' in compose
    assert f"- -u{url.username}\n" in compose
    assert f"- -p{url.password}\n" in compose
    assert f"FROM {url.database}.Album" in compose


def test_demo_user_script_grants_only_select_on_the_config_database() -> None:
    cfg = Config.load(DEMO / "sqllens.toml")
    url = make_url(cfg.database.url)
    script = (DEMO / "demo-user.sql").read_text(encoding="utf-8")
    texts = [token.text for token in MySQL().tokenize(script)]
    assert texts == [
        "CREATE", "USER", url.username, "@", "%", "IDENTIFIED", "BY", url.password, ";",
        "GRANT", "SELECT", "ON", url.database, ".", "*", "TO", url.username, "@", "%", ";",
    ]


def test_vendored_chinook_script_is_unchanged() -> None:
    # .gitattributes turns off line-ending conversion for this file, so the
    # checkout holds the release asset's bytes.
    data = (DEMO / "Chinook_MySql.sql").read_bytes()
    assert len(data) == _CHINOOK_BYTES
    assert hashlib.sha256(data).hexdigest() == _CHINOOK_SHA256


def test_validate_accepts_the_demo_config_without_a_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SQLLENS_LLM__API_KEY", "sk-ant-placeholder")
    result = CliRunner().invoke(app, ["validate", "-c", str(DEMO / "sqllens.toml")])
    assert result.exit_code == 0, result.output
    assert "Config OK" in result.output
