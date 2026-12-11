# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for `sqllens claude-desktop install`.

Tests target the installer module directly (pure-function path) plus the CLI
glue (via Typer's CliRunner). No real Claude Desktop, network, or DB access.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from typing import Any

import pytest
from typer.testing import CliRunner

from sqllens.cli import app
from sqllens.installers.claude_desktop import (
    InstallError,
    InstallOptions,
    default_config_path,
    default_memory_dir,
    default_working_dir,
    derive_default_name,
    generate_cmd_launcher,
    generate_toml,
    make_backup_path,
    merge_into_mcp_servers,
    resolve_invocation,
    resolve_options,
    run_install,
)

BOM = b"\xef\xbb\xbf"
FAKE_KEY = "sk-ant-test-fake"


# ---------------------------------------------------------------------------
# Pure-function tests
# ---------------------------------------------------------------------------


class TestTomlGeneration:
    def test_no_bom_in_generated_toml(self, tmp_path: Path) -> None:
        toml = generate_toml(
            db_url="mysql+pymysql://u@db.invalid/demo",
            db_name="demo",
            read_only=True,
            model="claude-opus-5-5",
            memory_dir=str(tmp_path / "chroma"),
        )
        path = tmp_path / "sqllens.toml"
        path.write_text(toml, encoding="utf-8")
        with path.open("rb") as f:
            assert f.read(3) != BOM

    def test_round_trips_through_config_load(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        toml = generate_toml(
            db_url="mysql+pymysql://u@db.invalid/demo",
            db_name="demo",
            read_only=True,
            model="claude-opus-5-5",
            memory_dir=str(tmp_path / "chroma"),
        )
        path = tmp_path / "sqllens.toml"
        path.write_text(toml, encoding="utf-8")
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        from sqllens.config import Config

        cfg = Config.load(path)
        assert cfg.database.url == "mysql+pymysql://u@db.invalid/demo"
        assert cfg.database.name == "demo"
        assert cfg.database.read_only is True
        assert cfg.llm.model == "claude-opus-5-5"

    def test_windows_path_with_backslashes_round_trips(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # TOML literal strings (single-quoted) avoid the backslash-escape trap.
        windows_path = r"C:\Users\dan\sqllens\chroma"
        toml = generate_toml(
            db_url="mysql+pymysql://u@db.invalid/demo",
            db_name="demo",
            read_only=True,
            model="claude-opus-5-5",
            memory_dir=windows_path,
        )
        # Single-quoted literal string preserves backslashes verbatim.
        assert f"persist_dir = '{windows_path}'" in toml
        path = tmp_path / "sqllens.toml"
        path.write_text(toml, encoding="utf-8")
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        from sqllens.config import Config

        cfg = Config.load(path)
        # Path normalisation differs by host platform; just confirm load succeeded.
        assert str(cfg.memory.persist_dir).endswith("chroma")

    def test_toml_omits_api_key(self, tmp_path: Path) -> None:
        toml = generate_toml(
            db_url="mysql+pymysql://u@db.invalid/demo",
            db_name="demo",
            read_only=True,
            model="claude-opus-5-5",
            memory_dir=str(tmp_path / "chroma"),
        )
        # Any line that mentions api_key as a key (start-of-line, optionally
        # indented) must be a TOML comment, not an assignment. The substring
        # match also catches paths like ".../test_toml_omits_api_key0/..." so
        # we anchor to the start of the stripped line.
        for line in toml.splitlines():
            stripped = line.lstrip()
            if stripped.lower().startswith("api_key"):
                pytest.fail(f"uncommented api_key assignment: {line!r}")
            if stripped.startswith("#") and "api_key" in stripped.lower():
                continue
        assert FAKE_KEY not in toml


class TestPathDetection:
    def test_default_working_dir_windows(self) -> None:
        env = {"USERPROFILE": r"C:\Users\dan"}
        result = default_working_dir("win32", env)
        # PureWindowsPath comparison so the test works on Linux/macOS hosts.
        assert PureWindowsPath(str(result)) == PureWindowsPath(r"C:\Users\dan\sqllens")

    def test_default_working_dir_macos(self) -> None:
        result = default_working_dir("darwin", {})
        assert result == Path.home() / ".sqllens"

    def test_default_working_dir_linux(self) -> None:
        result = default_working_dir("linux", {})
        assert result == Path.home() / ".sqllens"

    def test_default_memory_dir_macos(self) -> None:
        result = default_memory_dir("darwin", {})
        assert result == Path.home() / ".sqllens" / "chroma"

    def test_default_config_path_windows(self) -> None:
        env = {"APPDATA": r"C:\Users\dan\AppData\Roaming"}
        result = default_config_path("win32", env)
        assert result is not None
        assert PureWindowsPath(str(result)) == PureWindowsPath(
            r"C:\Users\dan\AppData\Roaming\Claude\claude_desktop_config.json"
        )

    def test_default_config_path_windows_missing_appdata(self) -> None:
        assert default_config_path("win32", {}) is None

    def test_default_config_path_macos(self) -> None:
        result = default_config_path("darwin", {})
        assert result == (
            Path.home()
            / "Library"
            / "Application Support"
            / "Claude"
            / "claude_desktop_config.json"
        )

    def test_default_config_path_linux(self) -> None:
        result = default_config_path("linux", {})
        assert result == Path.home() / ".config" / "Claude" / "claude_desktop_config.json"

    def test_default_config_path_unknown_platform(self) -> None:
        assert default_config_path("freebsd", {}) is None


class TestDeriveDefaultName:
    @pytest.mark.parametrize(
        "url,expected",
        [
            ("mysql+pymysql://u:p@h:3306/orders", "orders"),
            ("mysql+pymysql://u:p@127.0.0.1:3306/Chinook", "Chinook"),
            # A database name keeps a file-like suffix.
            ("mysql+pymysql://u:p@h:3306/sales.db", "sales.db"),
            ("mysql://u:p@h/x.sqlite3", "x.sqlite3"),
        ],
    )
    def test_derives_from_dsn(self, url: str, expected: str) -> None:
        assert derive_default_name(url) == expected

    def test_falls_back_for_unparseable(self) -> None:
        assert derive_default_name("not a url") == "sqllens"

    @pytest.mark.parametrize("url", ["mysql+pymysql://u:p@h:3306", "mysql://u:p@h/"])
    def test_falls_back_without_a_database_segment(self, url: str) -> None:
        assert derive_default_name(url) == "sqllens"


class TestResolveInvocation:
    def test_uses_path_when_found(self) -> None:
        result = resolve_invocation(
            platform_name="linux",
            which=lambda exe: "/usr/local/bin/sqllens" if exe == "sqllens" else None,
        )
        assert result.command == "/usr/local/bin/sqllens"
        assert result.args_prefix == ()
        assert result.used_python_module_fallback is False

    def test_falls_back_to_python_m_when_not_on_path(self) -> None:
        result = resolve_invocation(
            platform_name="linux",
            which=lambda exe: None,
            sys_executable="/usr/bin/python3",
        )
        assert result.command == "/usr/bin/python3"
        assert result.args_prefix == ("-m", "sqllens")
        assert result.used_python_module_fallback is True

    def test_windows_prefers_exe_suffix(self) -> None:
        seen: list[str] = []

        def which(name: str) -> str | None:
            seen.append(name)
            return r"C:\Python\Scripts\sqllens.exe" if name == "sqllens.exe" else None

        result = resolve_invocation(platform_name="win32", which=which)
        assert "sqllens.exe" in seen
        assert result.command.endswith("sqllens.exe")
        assert result.used_python_module_fallback is False


# ---------------------------------------------------------------------------
# JSON merge tests
# ---------------------------------------------------------------------------


def _entry(name: str) -> dict[str, Any]:
    return {"command": f"/usr/local/bin/{name}", "args": [], "env": {}}


class TestMergeMcpServers:
    def test_preserves_preferences_and_siblings(self) -> None:
        existing = {
            "preferences": {"theme": "dark", "notifications": True},
            "mcpServers": {
                "other-server": _entry("other-server"),
            },
        }
        merged, siblings = merge_into_mcp_servers(
            existing, name="sqllens", entry=_entry("sqllens")
        )
        assert merged["preferences"] == {"theme": "dark", "notifications": True}
        assert "other-server" in merged["mcpServers"]
        assert "sqllens" in merged["mcpServers"]
        assert siblings == 1

    def test_inserts_when_no_mcp_servers_block(self) -> None:
        existing = {"preferences": {"theme": "dark"}}
        merged, siblings = merge_into_mcp_servers(
            existing, name="sqllens", entry=_entry("sqllens")
        )
        assert merged["preferences"] == {"theme": "dark"}
        assert "sqllens" in merged["mcpServers"]
        assert siblings == 0

    def test_overwrites_same_name_entry(self) -> None:
        existing = {
            "mcpServers": {"sqllens": {"command": "OLD", "args": [], "env": {}}}
        }
        new_entry = {"command": "NEW", "args": ["serve"], "env": {"K": "V"}}
        merged, siblings = merge_into_mcp_servers(existing, name="sqllens", entry=new_entry)
        assert merged["mcpServers"]["sqllens"] == new_entry
        assert siblings == 0  # no other servers to preserve

    def test_handles_missing_file(self) -> None:
        merged, siblings = merge_into_mcp_servers(None, name="sqllens", entry=_entry("sqllens"))
        assert "sqllens" in merged["mcpServers"]
        assert siblings == 0

    def test_rejects_non_object_mcp_servers(self) -> None:
        with pytest.raises(InstallError, match=r"non-object 'mcpServers'.*got str"):
            merge_into_mcp_servers(
                {"mcpServers": "this should be a dict"},
                name="sqllens",
                entry=_entry("sqllens"),
            )


# ---------------------------------------------------------------------------
# End-to-end run_install tests
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_config_json(tmp_path: Path) -> Path:
    """Pre-existing Claude Desktop config with preferences + sibling server."""
    path = tmp_path / "claude_desktop_config.json"
    path.write_text(
        json.dumps(
            {
                "preferences": {"theme": "dark"},
                "mcpServers": {"other-server": _entry("other-server")},
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return path


@pytest.fixture
def base_options(tmp_path: Path, fake_config_json: Path) -> InstallOptions:
    return InstallOptions(
        db_url="mysql+pymysql://u@db.invalid/demo",
        api_key=FAKE_KEY,
        name="demo",
        model="claude-opus-5-5",
        read_only=True,
        memory_dir=str(tmp_path / "chroma"),
        working_dir=tmp_path / "workdir",
        config_path=fake_config_json,
    )


def _fixed_now() -> datetime:
    return datetime(2026, 5, 5, 17, 42, 11, tzinfo=UTC)


class TestRunInstall:
    def test_writes_artifacts_on_linux(
        self, base_options: InstallOptions, fake_config_json: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        result = run_install(
            base_options,
            dry_run=False,
            force=False,
            platform_name="linux",
            which=lambda _: "/usr/local/bin/sqllens",
            now=_fixed_now,
        )
        toml_path = base_options.working_dir / "sqllens.toml"
        assert toml_path.exists()
        assert toml_path.read_bytes()[:3] != BOM
        assert result.cmd_path is None  # no .cmd on Linux
        merged = json.loads(fake_config_json.read_text(encoding="utf-8"))
        assert merged["preferences"] == {"theme": "dark"}
        assert "other-server" in merged["mcpServers"]
        assert merged["mcpServers"]["demo"]["command"] == "/usr/local/bin/sqllens"
        assert merged["mcpServers"]["demo"]["args"] == ["serve", "-c", str(toml_path)]
        assert merged["mcpServers"]["demo"]["env"]["SQLLENS_LLM__API_KEY"] == FAKE_KEY
        assert result.backup_path is not None
        assert result.backup_path.exists()
        assert ".bak." in result.backup_path.name

    def test_writes_cmd_launcher_on_windows(
        self, base_options: InstallOptions, fake_config_json: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        result = run_install(
            base_options,
            dry_run=False,
            force=False,
            platform_name="win32",
            which=lambda exe: r"C:\Python\Scripts\sqllens.exe" if "sqllens" in exe else None,
            now=_fixed_now,
        )
        assert result.cmd_path is not None
        assert result.cmd_written is True
        cmd_body = result.cmd_path.read_text(encoding="utf-8")
        assert "@echo off" in cmd_body
        assert "cd /d" in cmd_body
        assert "sqllens.exe" in cmd_body
        merged = json.loads(fake_config_json.read_text(encoding="utf-8"))
        # JSON points at the .cmd, not the .exe directly.
        assert merged["mcpServers"]["demo"]["command"] == str(result.cmd_path)
        assert merged["mcpServers"]["demo"]["args"] == []

    def test_python_module_fallback_in_json(
        self, base_options: InstallOptions, fake_config_json: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        result = run_install(
            base_options,
            dry_run=False,
            force=False,
            platform_name="linux",
            which=lambda _: None,
            now=_fixed_now,
        )
        merged = json.loads(fake_config_json.read_text(encoding="utf-8"))
        entry = merged["mcpServers"]["demo"]
        assert entry["args"][:2] == ["-m", "sqllens"]
        assert entry["args"][2:] == ["serve", "-c", str(base_options.working_dir / "sqllens.toml")]
        assert result.used_python_module_fallback is True

    def test_idempotent_double_run(
        self, base_options: InstallOptions, fake_config_json: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        first = run_install(
            base_options,
            dry_run=False,
            force=False,
            platform_name="linux",
            which=lambda _: "/usr/local/bin/sqllens",
            now=_fixed_now,
        )
        first_json = json.loads(fake_config_json.read_text(encoding="utf-8"))
        assert first.toml_written is True
        assert first.backup_path is not None
        second = run_install(
            base_options,
            dry_run=False,
            force=False,
            platform_name="linux",
            which=lambda _: "/usr/local/bin/sqllens",
            now=lambda: datetime(2026, 5, 5, 18, 0, 0, tzinfo=UTC),
        )
        second_json = json.loads(fake_config_json.read_text(encoding="utf-8"))
        assert first_json == second_json
        # One entry for sqllens, one for other-server — never doubled.
        assert list(second_json["mcpServers"].keys()) == ["other-server", "demo"]
        # No-op rerun must not produce a second backup file or rewrite the TOML.
        assert second.toml_written is False
        assert second.backup_path is None
        bak_files = list(fake_config_json.parent.glob("claude_desktop_config.json.bak.*"))
        assert len(bak_files) == 1

    def test_dry_run_writes_nothing(
        self, base_options: InstallOptions, fake_config_json: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        before_files = set(base_options.config_path.parent.iterdir())
        result = run_install(
            base_options,
            dry_run=True,
            force=False,
            platform_name="linux",
            which=lambda _: "/usr/local/bin/sqllens",
            now=_fixed_now,
        )
        after_files = set(base_options.config_path.parent.iterdir())
        # No new files in the config dir.
        assert before_files == after_files
        # Working dir was not created.
        assert not (base_options.working_dir / "sqllens.toml").exists()
        # JSON on disk is unchanged.
        json_on_disk = json.loads(fake_config_json.read_text(encoding="utf-8"))
        assert "demo" not in json_on_disk["mcpServers"]
        # Result captures the plan.
        assert result.dry_run is True
        assert result.toml_content
        assert result.json_diff
        assert "demo" in result.json_after["mcpServers"]

    def test_backup_written_when_config_exists(
        self, base_options: InstallOptions, fake_config_json: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        original = fake_config_json.read_text(encoding="utf-8")
        result = run_install(
            base_options,
            dry_run=False,
            force=False,
            platform_name="linux",
            which=lambda _: "/usr/local/bin/sqllens",
            now=_fixed_now,
        )
        assert result.backup_path is not None
        assert result.backup_path.exists()
        assert result.backup_path.read_text(encoding="utf-8") == original
        assert re.search(r"\.bak\.\d{14}$", result.backup_path.name)

    def test_malformed_json_errors(
        self, base_options: InstallOptions, fake_config_json: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        fake_config_json.write_text("{ not valid json", encoding="utf-8")
        with pytest.raises(InstallError, match="not valid JSON"):
            run_install(
                base_options,
                dry_run=False,
                force=False,
                platform_name="linux",
                which=lambda _: "/usr/local/bin/sqllens",
                now=_fixed_now,
            )

    def test_non_object_top_level_json_errors(
        self, base_options: InstallOptions, fake_config_json: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        fake_config_json.write_text("[1, 2, 3]", encoding="utf-8")
        with pytest.raises(InstallError, match="does not contain a JSON object"):
            run_install(
                base_options,
                dry_run=False,
                force=False,
                platform_name="linux",
                which=lambda _: "/usr/local/bin/sqllens",
                now=_fixed_now,
            )

    def test_empty_file_treated_as_empty_object(
        self, base_options: InstallOptions, fake_config_json: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # An empty (or whitespace-only) config is a no-op preferences case;
        # the merge should succeed and add only the new server.
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        fake_config_json.write_text("   \n", encoding="utf-8")
        run_install(
            base_options,
            dry_run=False,
            force=False,
            platform_name="linux",
            which=lambda _: "/usr/local/bin/sqllens",
            now=_fixed_now,
        )
        merged = json.loads(fake_config_json.read_text(encoding="utf-8"))
        assert "demo" in merged["mcpServers"]
        assert set(merged.keys()) == {"mcpServers"}

    def test_missing_config_path_errors(
        self, base_options: InstallOptions, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        opts = dataclasses.replace(
            base_options, config_path=tmp_path / "does-not-exist.json"
        )
        with pytest.raises(InstallError, match="Claude Desktop config not found"):
            run_install(
                opts,
                dry_run=False,
                force=False,
                platform_name="linux",
                which=lambda _: "/usr/local/bin/sqllens",
                now=_fixed_now,
            )

    def test_force_required_to_overwrite_existing_toml(
        self, base_options: InstallOptions, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        base_options.working_dir.mkdir(parents=True, exist_ok=True)
        (base_options.working_dir / "sqllens.toml").write_text(
            "# hand-edited stuff\n", encoding="utf-8"
        )
        with pytest.raises(InstallError, match="already exists with different content"):
            run_install(
                base_options,
                dry_run=False,
                force=False,
                platform_name="linux",
                which=lambda _: "/usr/local/bin/sqllens",
                now=_fixed_now,
            )
        # --force overrides:
        result = run_install(
            base_options,
            dry_run=False,
            force=True,
            platform_name="linux",
            which=lambda _: "/usr/local/bin/sqllens",
            now=_fixed_now,
        )
        assert result.toml_written is True

    def test_invalid_toml_leaves_json_untouched_and_reverts_toml(
        self,
        base_options: InstallOptions,
        fake_config_json: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        # Patch the validator to raise so we exercise the revert path without
        # crafting a malformed TOML.
        original_json = fake_config_json.read_text(encoding="utf-8")
        from sqllens.installers import claude_desktop as installer_mod

        def boom(*_: object, **__: object) -> None:
            # ValueError stays in pydantic's family (ValidationError inherits
            # from it), so the test exercises the same broad-catch behaviour
            # the production code will hit.
            raise ValueError("synthetic validation failure")

        monkeypatch.setattr(installer_mod, "validate_toml", boom)

        with pytest.raises(InstallError, match="failed validation"):
            run_install(
                base_options,
                dry_run=False,
                force=False,
                platform_name="linux",
                which=lambda _: "/usr/local/bin/sqllens",
                now=_fixed_now,
            )
        # JSON unchanged.
        assert fake_config_json.read_text(encoding="utf-8") == original_json
        # TOML reverted (didn't exist before, so it should be gone).
        assert not (base_options.working_dir / "sqllens.toml").exists()

    def test_validation_failure_with_existing_toml_restores_original(
        self,
        base_options: InstallOptions,
        fake_config_json: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Exercises _revert_toml's "restore original" branch (not the unlink one).
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        base_options.working_dir.mkdir(parents=True, exist_ok=True)
        hand_edited = "# user hand-edited\nfoo = 1\n"
        toml_path = base_options.working_dir / "sqllens.toml"
        toml_path.write_text(hand_edited, encoding="utf-8")
        original_json = fake_config_json.read_text(encoding="utf-8")
        from sqllens.installers import claude_desktop as installer_mod

        def boom(*_: object, **__: object) -> None:
            raise ValueError("synthetic validation failure")

        monkeypatch.setattr(installer_mod, "validate_toml", boom)
        with pytest.raises(InstallError, match="failed validation"):
            run_install(
                base_options,
                dry_run=False,
                force=True,  # allow overwrite, then we expect a revert
                platform_name="linux",
                which=lambda _: "/usr/local/bin/sqllens",
                now=_fixed_now,
            )
        # User's hand-edited TOML must come back, not the generated one.
        assert toml_path.read_text(encoding="utf-8") == hand_edited
        assert fake_config_json.read_text(encoding="utf-8") == original_json

    def test_validation_failure_on_windows_reverts_cmd_launcher(
        self,
        base_options: InstallOptions,
        fake_config_json: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # On Windows, the .cmd launcher is written before validate_toml runs.
        # A validation failure must clean it up — the contract is "never
        # half-applied state".
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        from sqllens.installers import claude_desktop as installer_mod

        def boom(*_: object, **__: object) -> None:
            raise ValueError("synthetic validation failure")

        monkeypatch.setattr(installer_mod, "validate_toml", boom)
        original_json = fake_config_json.read_text(encoding="utf-8")
        toml_path = base_options.working_dir / "sqllens.toml"
        cmd_path = base_options.working_dir / "run-sqllens.cmd"
        with pytest.raises(InstallError, match="failed validation"):
            run_install(
                base_options,
                dry_run=False,
                force=False,
                platform_name="win32",
                which=lambda _: r"C:\Python\Scripts\sqllens.exe",
                now=_fixed_now,
            )
        assert not toml_path.exists()
        assert not cmd_path.exists(), "orphan .cmd left after validation failure"
        assert fake_config_json.read_text(encoding="utf-8") == original_json

    def test_validation_failure_on_windows_restores_existing_cmd(
        self,
        base_options: InstallOptions,
        fake_config_json: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # If a hand-edited .cmd existed before, --force overwrites it and
        # then validation fails: the original .cmd must come back.
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        base_options.working_dir.mkdir(parents=True, exist_ok=True)
        cmd_path = base_options.working_dir / "run-sqllens.cmd"
        # Plain \n — Path.read_text translates \r\n on Linux hosts anyway,
        # so what the installer captures as "existing_cmd" is the \n form.
        original_cmd = "@echo off\necho hand edited\n"
        cmd_path.write_text(original_cmd, encoding="utf-8")
        from sqllens.installers import claude_desktop as installer_mod

        def boom(*_: object, **__: object) -> None:
            raise ValueError("synthetic validation failure")

        monkeypatch.setattr(installer_mod, "validate_toml", boom)
        with pytest.raises(InstallError, match="failed validation"):
            run_install(
                base_options,
                dry_run=False,
                force=True,
                platform_name="win32",
                which=lambda _: r"C:\Python\Scripts\sqllens.exe",
                now=_fixed_now,
            )
        assert cmd_path.read_text(encoding="utf-8") == original_cmd

    @pytest.mark.parametrize("dry_run", [False, True])
    @pytest.mark.parametrize("env_url", [None, "mysql+pymysql://env@db.invalid/envdb"])
    @pytest.mark.parametrize("platform_name", ["linux", "win32"])
    def test_sqlite_url_is_refused_before_any_artifact_lands(
        self,
        base_options: InstallOptions,
        fake_config_json: Path,
        monkeypatch: pytest.MonkeyPatch,
        platform_name: str,
        env_url: str | None,
        dry_run: bool,
    ) -> None:
        # An exported SQLLENS_DATABASE__URL overrides the TOML's url when the
        # generated file is validated in this process, so the refusal must not
        # depend on that validation.
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        if env_url is None:
            monkeypatch.delenv("SQLLENS_DATABASE__URL", raising=False)
        else:
            monkeypatch.setenv("SQLLENS_DATABASE__URL", env_url)
        before = fake_config_json.read_bytes()
        options = dataclasses.replace(base_options, db_url="sqlite:///./secret-chinook.db")
        with pytest.raises(InstallError, match="unsupported database URL scheme") as excinfo:
            run_install(
                options,
                dry_run=dry_run,
                force=False,
                platform_name=platform_name,
                which=lambda _: r"C:\Python\Scripts\sqllens.exe",
                now=_fixed_now,
            )
        assert "secret-chinook" not in str(excinfo.value)
        assert fake_config_json.read_bytes() == before
        assert not options.working_dir.exists()

    def test_mysql_url_passes_the_upfront_scheme_check(
        self,
        base_options: InstallOptions,
        fake_config_json: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        options = dataclasses.replace(base_options, db_url="MySQL+PyMySQL://u@db.invalid/demo")
        result = run_install(
            options,
            dry_run=False,
            force=False,
            platform_name="linux",
            which=lambda _: "/usr/local/bin/sqllens",
            now=_fixed_now,
        )
        assert result.toml_written is True
        assert "demo" in json.loads(fake_config_json.read_text(encoding="utf-8"))["mcpServers"]

    def test_validation_failure_does_not_leak_secret_in_install_error(
        self,
        base_options: InstallOptions,
        fake_config_json: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # #125 wiring test: stubs validate_toml to raise a real pydantic
        # ValidationError whose input embeds a DSN secret (the shape
        # Config.load would produce from the generated --db). Verifies
        # run_install routes the failure through _format_config_error (secret
        # scrubbed, msg preserved) and still reverts — not the full
        # generator→Config.load→formatter integration.
        from pydantic import BaseModel, ValidationError, model_validator

        from sqllens.installers import claude_desktop as installer_mod

        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        secret = "p@ssw0rd-INSTALLER-CANARY"

        class _M(BaseModel):
            dsn: str

            @model_validator(mode="after")
            def _reject(self) -> _M:
                raise ValueError("database.url is malformed")

        def boom(*_: object, **__: object) -> None:
            try:
                _M(dsn=f"mysql+pymysql://u:{secret}@h/db")
            except ValidationError as exc:
                raise exc

        monkeypatch.setattr(installer_mod, "validate_toml", boom)
        with pytest.raises(InstallError) as excinfo:
            run_install(
                base_options,
                dry_run=False,
                force=False,
                platform_name="linux",
                which=lambda _: "/usr/local/bin/sqllens",
                now=_fixed_now,
            )
        msg = str(excinfo.value)
        assert "failed validation" in msg
        assert "database.url is malformed" in msg
        assert secret not in msg

    def test_validation_failure_unknown_exception_is_suppressed(
        self,
        base_options: InstallOptions,
        fake_config_json: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # An unforeseen NON-(ValueError/OSError/ImportError) exception — here a
        # RuntimeError — must still be caught (the installer now `except
        # Exception`s so the secret-bearing generated TOML is always reverted
        # and the message always scrubbed, instead of escaping to cli.py's raw
        # f"{exc}" backstop with no revert). Its message is withheld, the class
        # name appears exactly once, and the generated TOML is reverted.
        from sqllens.installers import claude_desktop as installer_mod

        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        secret = "sk-ant-INSTALLER-SUPPRESS-CANARY"
        toml_path = base_options.working_dir / "sqllens.toml"

        def boom(*_: object, **__: object) -> None:
            raise RuntimeError(f'api_key = "{secret}"')

        monkeypatch.setattr(installer_mod, "validate_toml", boom)
        with pytest.raises(InstallError) as excinfo:
            run_install(
                base_options,
                dry_run=False,
                force=False,
                platform_name="linux",
                which=lambda _: "/usr/local/bin/sqllens",
                now=_fixed_now,
            )
        msg = str(excinfo.value)
        assert "failed validation" in msg
        assert secret not in msg
        assert msg.count("RuntimeError") == 1
        # Broadened catch must still revert the secret-bearing generated TOML.
        assert not toml_path.exists()

    def test_cmd_conflict_reverts_toml(
        self,
        base_options: InstallOptions,
        fake_config_json: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # If a hand-edited .cmd blocks the install, the just-written TOML must
        # not be left orphaned in the working dir.
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        base_options.working_dir.mkdir(parents=True, exist_ok=True)
        cmd_path = base_options.working_dir / "run-sqllens.cmd"
        cmd_path.write_text("@echo off\r\necho hand edited\r\n", encoding="utf-8")
        toml_path = base_options.working_dir / "sqllens.toml"
        assert not toml_path.exists()  # fresh
        with pytest.raises(InstallError, match="already exists with different content"):
            run_install(
                base_options,
                dry_run=False,
                force=False,
                platform_name="win32",
                which=lambda _: r"C:\Python\Scripts\sqllens.exe",
                now=_fixed_now,
            )
        # TOML must be reverted (didn't exist before, so it should be unlinked).
        assert not toml_path.exists()
        # JSON must be untouched.
        assert fake_config_json.read_text(encoding="utf-8").strip().startswith("{")

    def test_windows_python_module_fallback_in_cmd_launcher(
        self,
        base_options: InstallOptions,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The {Windows + sqllens not on PATH} combination must embed
        # "python -m sqllens" into the .cmd body, not bare "python".
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        result = run_install(
            base_options,
            dry_run=False,
            force=False,
            platform_name="win32",
            which=lambda _: None,
            now=_fixed_now,
        )
        assert result.cmd_content is not None
        assert "-m sqllens" in result.cmd_content
        assert "serve -c" in result.cmd_content
        # The .cmd should also CRLF-terminate every line, not just the first.
        assert result.cmd_content.count("\r\n") == 3
        assert "\n" not in result.cmd_content.replace("\r\n", "")


# ---------------------------------------------------------------------------
# resolve_options tests
# ---------------------------------------------------------------------------


class TestResolveOptions:
    def test_uses_env_api_key_when_flag_absent(self, tmp_path: Path) -> None:
        cfg = tmp_path / "claude_desktop_config.json"
        cfg.write_text("{}", encoding="utf-8")
        opts = resolve_options(
            db_url="mysql+pymysql://u@db.invalid/demo",
            api_key=None,
            name=None,
            model="claude-opus-5-5",
            read_only=True,
            memory_dir=None,
            working_dir=tmp_path / "workdir",
            config_path=cfg,
            platform_name="linux",
            env={"SQLLENS_LLM__API_KEY": "env-key"},
        )
        assert opts.api_key == "env-key"
        assert opts.name == "demo"  # derived from DSN

    def test_raises_when_no_api_key_anywhere(self, tmp_path: Path) -> None:
        cfg = tmp_path / "claude_desktop_config.json"
        cfg.write_text("{}", encoding="utf-8")
        with pytest.raises(InstallError, match="API key is required"):
            resolve_options(
                db_url="mysql+pymysql://u@db.invalid/demo",
                api_key=None,
                name=None,
                model="claude-opus-5-5",
                read_only=True,
                memory_dir=None,
                working_dir=tmp_path / "workdir",
                config_path=cfg,
                platform_name="linux",
                env={},
            )

    def test_raises_for_unknown_platform_without_config_path(self, tmp_path: Path) -> None:
        with pytest.raises(InstallError, match="Could not detect"):
            resolve_options(
                db_url="mysql+pymysql://u@db.invalid/demo",
                api_key=FAKE_KEY,
                name=None,
                model="claude-opus-5-5",
                read_only=True,
                memory_dir=None,
                working_dir=tmp_path / "workdir",
                config_path=None,
                platform_name="freebsd",
                env={},
            )

    def test_rejects_unparseable_dsn_upfront(self, tmp_path: Path) -> None:
        # A malformed --db value must fail at resolve_options, BEFORE the
        # installer writes a TOML and a .cmd that would only fail at the
        # later validate_toml step. Catches the "wrote files, then failed"
        # surprise the prior derive_default_name fallback silently allowed.
        cfg = tmp_path / "claude_desktop_config.json"
        cfg.write_text("{}", encoding="utf-8")
        with pytest.raises(InstallError, match="not a valid SQLAlchemy URL"):
            resolve_options(
                db_url="this is not a dsn",
                api_key=FAKE_KEY,
                name=None,
                model="claude-opus-5-5",
                read_only=True,
                memory_dir=None,
                working_dir=tmp_path / "workdir",
                config_path=cfg,
                platform_name="linux",
                env={},
            )
        # Nothing was created.
        assert not (tmp_path / "workdir").exists()


# ---------------------------------------------------------------------------
# CLI integration via Typer's CliRunner
# ---------------------------------------------------------------------------


_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _strip_ansi(text: str) -> str:
    return re.sub(r"\s+", " ", _ANSI.sub("", text))


class TestCli:
    def test_help_lists_every_flag(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Force a wide terminal so Rich doesn't wrap flag names across lines.
        monkeypatch.setenv("COLUMNS", "200")
        runner = CliRunner()
        result = runner.invoke(app, ["claude-desktop", "install", "--help"])
        assert result.exit_code == 0
        clean = _strip_ansi(result.stdout)
        for flag in (
            "--db",
            "--api-key",
            "--name",
            "--model",
            "--memory-dir",
            "--working-dir",
            "--config-path",
            "--read-only",
            "--no-read-only",
            "--dry-run",
            "--force",
        ):
            assert flag in clean, f"missing flag in --help: {flag}"

    def test_missing_required_db_exits_nonzero(self) -> None:
        runner = CliRunner()
        result = runner.invoke(app, ["claude-desktop", "install", "--api-key", FAKE_KEY])
        assert result.exit_code != 0

    def test_dry_run_via_cli_writes_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        monkeypatch.setenv("COLUMNS", "200")
        cfg = tmp_path / "claude_desktop_config.json"
        cfg.write_text(json.dumps({"preferences": {"theme": "dark"}}), encoding="utf-8")
        runner = CliRunner()
        result = runner.invoke(
            app,
            [
                "claude-desktop",
                "install",
                "--db",
                "mysql+pymysql://u@db.invalid/demo",
                "--working-dir",
                str(tmp_path / "workdir"),
                "--config-path",
                str(cfg),
                "--dry-run",
            ],
        )
        clean = _strip_ansi(result.stdout)
        assert result.exit_code == 0, clean
        assert "Dry run" in clean
        assert not (tmp_path / "workdir" / "sqllens.toml").exists()
        # JSON on disk unchanged.
        assert "demo" not in json.loads(cfg.read_text(encoding="utf-8")).get("mcpServers", {})

    @pytest.mark.parametrize("env_url", [None, "mysql+pymysql://env@db.invalid/envdb"])
    @pytest.mark.parametrize("url", ["sqlite:///./chinook.db", "sqlite+pysqlite:///x.db"])
    def test_sqlite_url_install_aborts_and_leaves_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str, env_url: str | None
    ) -> None:
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        monkeypatch.setenv("COLUMNS", "200")
        if env_url is None:
            monkeypatch.delenv("SQLLENS_DATABASE__URL", raising=False)
        else:
            monkeypatch.setenv("SQLLENS_DATABASE__URL", env_url)
        cfg = tmp_path / "claude_desktop_config.json"
        original = json.dumps({"preferences": {"theme": "dark"}})
        cfg.write_text(original, encoding="utf-8")
        workdir = tmp_path / "workdir"
        result = CliRunner().invoke(
            app,
            [
                "claude-desktop",
                "install",
                "--db",
                url,
                "--working-dir",
                str(workdir),
                "--config-path",
                str(cfg),
            ],
        )
        assert result.exit_code == 1
        stderr = _strip_ansi(result.stderr)
        assert "unsupported database URL scheme" in stderr
        assert url not in stderr and url not in _strip_ansi(result.stdout)
        assert cfg.read_text(encoding="utf-8") == original
        assert not workdir.exists()

    def test_missing_config_path_via_cli(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        monkeypatch.setenv("COLUMNS", "200")
        runner = CliRunner()
        result = runner.invoke(
            app,
            [
                "claude-desktop",
                "install",
                "--db",
                "mysql+pymysql://u@db.invalid/demo",
                "--working-dir",
                str(tmp_path / "workdir"),
                "--config-path",
                str(tmp_path / "does-not-exist.json"),
            ],
        )
        assert result.exit_code != 0
        assert "Claude Desktop config not found" in _strip_ansi(result.stderr)
        # Stdio-safety: this error must not leak onto stdout either.
        assert "Claude Desktop config not found" not in _strip_ansi(result.stdout)

    def test_post_install_output_contains_required_lines(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        monkeypatch.setenv("COLUMNS", "200")
        cfg = tmp_path / "claude_desktop_config.json"
        cfg.write_text("{}", encoding="utf-8")
        runner = CliRunner()
        result = runner.invoke(
            app,
            [
                "claude-desktop",
                "install",
                "--db",
                "mysql+pymysql://u@db.invalid/demo",
                "--working-dir",
                str(tmp_path / "workdir"),
                "--config-path",
                str(cfg),
            ],
        )
        clean = _strip_ansi(result.stdout)
        assert result.exit_code == 0, clean
        assert str(cfg) in clean
        assert str(tmp_path / "workdir") in clean
        assert "plaintext" in clean
        assert "Restart Claude Desktop" in clean


# ---------------------------------------------------------------------------
# Helpers used in artifact generation
# ---------------------------------------------------------------------------


class TestCmdLauncher:
    def test_renders_quoted_paths(self) -> None:
        out = generate_cmd_launcher(
            working_dir=Path(r"C:\Users\dan\sqllens"),
            server_command=r"C:\Python\Scripts\sqllens.exe",
            server_args=["serve", "-c", r"C:\Users\dan\sqllens\sqllens.toml"],
        )
        assert out.startswith("@echo off\r\n")
        assert "cd /d " in out
        assert r"sqllens.exe" in out
        assert "sqllens.toml" in out

    def test_quotes_paths_with_spaces(self) -> None:
        out = generate_cmd_launcher(
            working_dir=Path(r"C:\Users\with space\sqllens"),
            server_command=r"C:\Program Files\Python\sqllens.exe",
            server_args=["serve", "-c", r"C:\Users\with space\sqllens\sqllens.toml"],
        )
        assert '"C:\\Users\\with space\\sqllens"' in out
        assert '"C:\\Program Files\\Python\\sqllens.exe"' in out


class TestBackupPath:
    def test_make_backup_path_appends_timestamp(self, tmp_path: Path) -> None:
        cfg = tmp_path / "claude_desktop_config.json"
        cfg.write_text("{}", encoding="utf-8")
        result = make_backup_path(cfg, _fixed_now())
        assert result.name == "claude_desktop_config.json.bak.20260505174211"


# ---------------------------------------------------------------------------
# Regression: Windows idempotency under CRLF round-trip (PR #25 follow-up)
# ---------------------------------------------------------------------------


class TestWindowsIdempotency:
    def test_idempotent_double_run_windows(
        self, base_options: InstallOptions, fake_config_json: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # generate_cmd_launcher emits CRLF; Path.read_text would collapse to LF
        # under universal newlines, so the second run would otherwise demand
        # --force. Comparing bytes pins the no-op.
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        first = run_install(
            base_options,
            dry_run=False,
            force=False,
            platform_name="win32",
            which=lambda exe: r"C:\Python\Scripts\sqllens.exe" if "sqllens" in exe else None,
            now=_fixed_now,
        )
        assert first.cmd_written is True
        second = run_install(
            base_options,
            dry_run=False,
            force=False,
            platform_name="win32",
            which=lambda exe: r"C:\Python\Scripts\sqllens.exe" if "sqllens" in exe else None,
            now=lambda: datetime(2026, 5, 5, 18, 0, 0, tzinfo=UTC),
        )
        # No --force needed, no rewrite, no second backup.
        assert second.cmd_written is False
        assert second.toml_written is False
        assert second.backup_path is None
        # And the on-disk bytes still carry CRLF.
        assert first.cmd_path is not None
        raw = first.cmd_path.read_bytes()
        assert b"\r\n" in raw

    def test_dry_run_works_without_existing_claude_config(
        self, base_options: InstallOptions, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Fresh machine: Claude Desktop config doesn't exist yet; --dry-run
        # should still preview the plan instead of erroring.
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        missing = tmp_path / "no-such" / "claude_desktop_config.json"
        opts = dataclasses.replace(base_options, config_path=missing)
        result = run_install(
            opts,
            dry_run=True,
            force=False,
            platform_name="linux",
            which=lambda _: "/usr/local/bin/sqllens",
            now=_fixed_now,
        )
        assert result.dry_run is True
        assert "demo" in result.json_after["mcpServers"]
        assert not missing.exists()


class TestRestoreHint:
    def test_uses_copy_on_windows(self, tmp_path: Path) -> None:
        from sqllens.installers.claude_desktop import _restore_hint

        hint = _restore_hint("win32", tmp_path / "x.bak", tmp_path / "x.json")
        assert hint.startswith("copy ")
        assert hint.count('"') == 4  # both paths quoted

    def test_uses_cp_on_unix(self, tmp_path: Path) -> None:
        from sqllens.installers.claude_desktop import _restore_hint

        hint = _restore_hint("linux", tmp_path / "x.bak", tmp_path / "x.json")
        assert hint.startswith("cp ")


class TestReadExistingConfig:
    def test_oserror_translates_to_install_error(
        self, base_options: InstallOptions, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Non-FileNotFoundError OSError (e.g. permission denied) must hit the
        # InstallError channel rather than the CLI's "file an issue" backstop.
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        from sqllens.installers import claude_desktop as installer_mod

        def boom_read(*_: object, **__: object) -> str:
            raise PermissionError("simulated EACCES")

        monkeypatch.setattr(Path, "read_text", boom_read)
        with pytest.raises(InstallError, match="Could not read"):
            run_install(
                base_options,
                dry_run=False,
                force=False,
                platform_name="linux",
                which=lambda _: "/usr/local/bin/sqllens",
                now=_fixed_now,
            )
        # silence unused import warning
        _ = installer_mod

    def test_symlink_probe_oserror_exits_1(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Path.is_symlink re-raises EACCES on Python 3.11 and 3.12; without the
        # wrap it reaches the CLI's exit-2 "Unexpected error" backstop.
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        cfg = tmp_path / "desktop" / "claude_desktop_config.json"
        cfg.parent.mkdir()
        cfg.write_text("{}", encoding="utf-8")

        def boom_is_symlink(self: Path) -> bool:
            raise PermissionError(13, "Permission denied", str(self))

        monkeypatch.setattr(Path, "is_symlink", boom_is_symlink)
        result = CliRunner().invoke(
            app,
            [
                "claude-desktop",
                "install",
                "--db",
                "mysql+pymysql://u@db.invalid/demo",
                "--working-dir",
                str(tmp_path / "workdir"),
                "--config-path",
                str(cfg),
                "--dry-run",
            ],
        )
        assert result.exit_code == 1, (result.stdout, result.stderr)
        stderr = _strip_ansi(result.stderr)
        assert "Error: Could not check" in stderr
        assert "for a symlink" in stderr
        assert "Unexpected error" not in stderr


class TestAtomicJsonWrite:
    def test_no_tmp_file_left_on_success(
        self, base_options: InstallOptions, fake_config_json: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        run_install(
            base_options,
            dry_run=False,
            force=False,
            platform_name="linux",
            which=lambda _: "/usr/local/bin/sqllens",
            now=_fixed_now,
        )
        # Atomic write uses a tempfile in the config dir; on success it must
        # be renamed away, not left behind.
        tmps = list(fake_config_json.parent.glob("claude_desktop_config.json.*.tmp"))
        assert tmps == []

    def test_failed_write_cleans_up_tmp_and_keeps_backup(
        self, base_options: InstallOptions, fake_config_json: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        from sqllens import _atomic as atomic_mod

        original_replace = atomic_mod.os.replace

        def boom_replace(source, destination) -> None:
            if Path(destination) == fake_config_json:
                raise OSError("simulated rename failure")
            original_replace(source, destination)

        monkeypatch.setattr(atomic_mod.os, "replace", boom_replace)
        with pytest.raises(InstallError, match="If it is missing or corrupt, restore it with"):
            run_install(
                base_options,
                dry_run=False,
                force=False,
                platform_name="linux",
                which=lambda _: "/usr/local/bin/sqllens",
                now=_fixed_now,
            )
        # No tmp left behind.
        tmps = list(fake_config_json.parent.glob("claude_desktop_config.json.*.tmp"))
        assert tmps == []
        # Backup still present.
        baks = list(fake_config_json.parent.glob("claude_desktop_config.json.bak.*"))
        assert len(baks) == 1
        # silence
        _ = original_replace


class TestTomlStringDoubleQuotedFallback:
    def test_password_with_apostrophe_round_trips(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A DSN containing a single quote forces _toml_string into its
        # double-quoted basic-string fallback. The generated TOML must still
        # parse cleanly back through Config.load.
        url_with_apostrophe = "mysql+pymysql://u@db.invalid/demo's"
        toml = generate_toml(
            db_url=url_with_apostrophe,
            db_name="demo",
            read_only=True,
            model="claude-opus-5-5",
            memory_dir=str(tmp_path / "chroma"),
        )
        # Must have picked the double-quoted form for this field.
        assert 'url = "mysql+pymysql://u@db.invalid/demo\'s"' in toml
        path = tmp_path / "sqllens.toml"
        path.write_text(toml, encoding="utf-8")
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        from sqllens.config import Config

        cfg = Config.load(path)
        assert cfg.database.url == url_with_apostrophe


class TestRevertVisibility:
    """Revert handlers must not silently swallow secondary OSErrors.

    Prior to the iteration-3 fix, ``_revert_toml`` / ``_revert_cmd_bytes``
    used a bare ``except OSError: pass``. If the revert itself failed (the
    documented case: antivirus has the freshly-written file locked) the
    user got *no* signal — Typer's pretty error renderer doesn't surface
    ``__context__``. These tests pin that a warning lands on stderr.
    """

    def test_revert_toml_warns_on_secondary_oserror(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from sqllens.installers.claude_desktop import _revert_toml

        toml_path = tmp_path / "sqllens.toml"
        toml_path.write_text("# new content", encoding="utf-8")

        def boom(*_args: object, **_kwargs: object) -> None:
            raise PermissionError("simulated antivirus lock")

        # Patch the unlink path (original was None -> revert calls unlink).
        original_unlink = Path.unlink
        try:
            Path.unlink = boom  # type: ignore[method-assign]
            _revert_toml(toml_path, original=None)
        finally:
            Path.unlink = original_unlink  # type: ignore[method-assign]

        captured = capsys.readouterr()
        assert "WARNING" in captured.err
        assert str(toml_path) in captured.err
        assert "inconsistent state" in captured.err

    def test_revert_cmd_bytes_warns_on_secondary_oserror(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from sqllens.installers.claude_desktop import _revert_cmd_bytes

        cmd_path = tmp_path / "run-sqllens.cmd"
        cmd_path.write_bytes(b"@echo new\r\n")

        def boom(*_args: object, **_kwargs: object) -> None:
            raise PermissionError("simulated antivirus lock")

        monkeypatch.setattr("sqllens.installers.claude_desktop._atomic_write_bytes", boom)
        _revert_cmd_bytes(cmd_path, original=b"@echo old\r\n")

        captured = capsys.readouterr()
        assert "WARNING" in captured.err
        assert str(cmd_path) in captured.err


class TestCliUnexpectedError:
    def test_unexpected_error_exits_with_code_2(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """CLI's ``except Exception`` backstop must use a clean Typer Exit.

        A bare ``raise`` would dump a Python traceback right after the
        friendly "this is likely a bug" framing, contradicting the framing
        and producing dual output. The fix swaps the bare raise for
        ``raise typer.Exit(code=2) from exc``.
        """
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        monkeypatch.setenv("COLUMNS", "200")
        cfg = tmp_path / "claude_desktop_config.json"
        cfg.write_text("{}", encoding="utf-8")

        from sqllens.installers import claude_desktop as installer_mod

        def boom_run(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("simulated unexpected failure")

        monkeypatch.setattr(installer_mod, "run_install", boom_run)
        # Re-import the symbol the CLI uses to ensure the patch lands on the
        # name the CLI's local-import resolves at call time.
        import sqllens.cli  # noqa: F401

        runner = CliRunner()
        result = runner.invoke(
            app,
            [
                "claude-desktop",
                "install",
                "--db",
                "mysql+pymysql://u@db.invalid/demo",
                "--working-dir",
                str(tmp_path / "workdir"),
                "--config-path",
                str(cfg),
            ],
        )
        assert result.exit_code == 2, (
            f"expected exit 2 from typer.Exit, got {result.exit_code}\n"
            f"stdout={result.stdout}\nstderr={result.stderr}\nexception={result.exception}"
        )
        clean = _strip_ansi(result.stderr)
        assert "Unexpected error" in clean
        assert "RuntimeError" in clean
        assert "file an issue" in clean
        # Stdio-safety: error framing must not leak onto stdout either.
        assert "Unexpected error" not in _strip_ansi(result.stdout)


# ---------------------------------------------------------------------------
# Malformed existing files: one-line errors, exit 1, nothing written
# ---------------------------------------------------------------------------


def _nested_config_objects(depth: int) -> str:
    return '{"a": ' * (depth - 1) + "{}" + "}" * (depth - 1)


def _nested_config_arrays(depth: int) -> str:
    return "[" * depth + "]" * depth


def _over_long_integer() -> str:
    import sys

    limit = sys.get_int_max_str_digits()
    if limit == 0:
        pytest.skip("the interpreter's integer digit limit is turned off")
    return "1" * (limit + 1)


class TestMalformedExistingFiles:
    @pytest.fixture(autouse=True)
    def _env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SQLLENS_LLM__API_KEY", FAKE_KEY)
        monkeypatch.setenv("COLUMNS", "400")

    @staticmethod
    def _install(cfg: Path, workdir: Path, *extra: str) -> Any:
        return CliRunner().invoke(
            app,
            [
                "claude-desktop",
                "install",
                "--db",
                "mysql+pymysql://u@db.invalid/demo",
                "--working-dir",
                str(workdir),
                "--config-path",
                str(cfg),
                *extra,
            ],
        )

    @staticmethod
    def _assert_refused(result: Any, expected: str) -> None:
        assert result.exit_code == 1, (result.stdout, result.stderr)
        stderr = _strip_ansi(result.stderr)
        # Lines are read before _strip_ansi collapses whitespace, and
        # COLUMNS=400 stops Rich wrapping, so an embedded newline in the
        # message splits it and fails this exact match.
        raw_lines = _ANSI.sub("", result.stderr).splitlines()
        error_lines = [line.rstrip() for line in raw_lines if "Error:" in line]
        assert error_lines == [f"Error: {expected}"], result.stderr
        assert "Unexpected error" not in stderr
        assert "Traceback" not in result.output

    @staticmethod
    def _assert_nothing_written(cfg: Path, original: bytes, workdir: Path) -> None:
        assert cfg.read_bytes() == original
        assert sorted(p.name for p in cfg.parent.iterdir()) == [cfg.name]
        assert not workdir.exists()

    @pytest.mark.parametrize("dry_run", [False, True])
    @pytest.mark.parametrize(
        "raw", ["{}".encode("utf-16"), b'{"theme": "caf\xe9"}'], ids=["utf16", "latin1"]
    )
    def test_config_not_utf8(self, tmp_path: Path, dry_run: bool, raw: bytes) -> None:
        cfg = tmp_path / "desktop" / "claude_desktop_config.json"
        cfg.parent.mkdir()
        cfg.write_bytes(raw)
        workdir = tmp_path / "workdir"
        result = self._install(cfg, workdir, *(["--dry-run"] if dry_run else []))
        self._assert_refused(
            result, f"{cfg} is not valid UTF-8 text; refusing to overwrite."
        )
        assert "UnicodeDecodeError" not in _strip_ansi(result.stderr)
        self._assert_nothing_written(cfg, raw, workdir)

    @pytest.mark.parametrize("dry_run", [False, True])
    def test_config_over_long_integer(self, tmp_path: Path, dry_run: bool) -> None:
        cfg = tmp_path / "desktop" / "claude_desktop_config.json"
        cfg.parent.mkdir()
        raw = ('{"a": ' + _over_long_integer() + "}").encode()
        cfg.write_bytes(raw)
        workdir = tmp_path / "workdir"
        result = self._install(cfg, workdir, *(["--dry-run"] if dry_run else []))
        self._assert_refused(
            result,
            f"{cfg} holds a number with too many digits to parse; refusing to overwrite.",
        )
        assert "Exceeds the limit" not in _strip_ansi(result.stderr)
        self._assert_nothing_written(cfg, raw, workdir)

    @pytest.mark.parametrize("dry_run", [False, True])
    @pytest.mark.parametrize(
        "build, depth",
        [
            (_nested_config_objects, 65),
            (_nested_config_arrays, 65),
            (_nested_config_objects, 600),
            (_nested_config_objects, 5_000),
            (_nested_config_objects, 20_000),
        ],
    )
    def test_config_nested_too_deeply(
        self, tmp_path: Path, dry_run: bool, build: Any, depth: int
    ) -> None:
        cfg = tmp_path / "desktop" / "claude_desktop_config.json"
        cfg.parent.mkdir()
        raw = build(depth).encode()
        cfg.write_bytes(raw)
        workdir = tmp_path / "workdir"
        result = self._install(cfg, workdir, *(["--dry-run"] if dry_run else []))
        self._assert_refused(
            result,
            f"{cfg} is nested more than 64 levels deep; refusing to overwrite.",
        )
        assert "RecursionError" not in _strip_ansi(result.stderr)
        self._assert_nothing_written(cfg, raw, workdir)

    @pytest.mark.parametrize("dry_run", [False, True])
    def test_config_loads_recursion_error(
        self, tmp_path: Path, dry_run: bool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from sqllens.installers import claude_desktop as installer_mod

        def _raise(*_args: object, **_kwargs: object) -> object:
            raise RecursionError("maximum recursion depth exceeded")

        monkeypatch.setattr(installer_mod.json, "loads", _raise)
        cfg = tmp_path / "desktop" / "claude_desktop_config.json"
        cfg.parent.mkdir()
        raw = b'{"preferences": {}}'
        cfg.write_bytes(raw)
        workdir = tmp_path / "workdir"
        result = self._install(cfg, workdir, *(["--dry-run"] if dry_run else []))
        self._assert_refused(
            result,
            f"{cfg} is nested more than 64 levels deep; refusing to overwrite.",
        )
        assert "maximum recursion depth" not in _strip_ansi(result.stderr)
        self._assert_nothing_written(cfg, raw, workdir)

    def test_config_nested_exactly_64_levels_installs(self, tmp_path: Path) -> None:
        cfg = tmp_path / "desktop" / "claude_desktop_config.json"
        cfg.parent.mkdir()
        cfg.write_text(_nested_config_objects(64), encoding="utf-8")
        result = self._install(cfg, tmp_path / "workdir")
        assert result.exit_code == 0, (result.stdout, result.stderr)
        assert "demo" in json.loads(cfg.read_text(encoding="utf-8"))["mcpServers"]

    @pytest.mark.parametrize("force", [False, True])
    def test_existing_toml_not_utf8(self, tmp_path: Path, force: bool) -> None:
        cfg = tmp_path / "desktop" / "claude_desktop_config.json"
        cfg.parent.mkdir()
        original_cfg = b'{"preferences": {"theme": "dark"}}'
        cfg.write_bytes(original_cfg)
        workdir = tmp_path / "workdir"
        workdir.mkdir()
        toml = workdir / "sqllens.toml"
        original_toml = b'[database]\nname = "caf\xe9"\n'
        toml.write_bytes(original_toml)
        result = self._install(cfg, workdir, *(["--force"] if force else []))
        self._assert_refused(
            result, f"{toml} is not valid UTF-8 text; refusing to overwrite."
        )
        assert "UnicodeDecodeError" not in _strip_ansi(result.stderr)
        assert cfg.read_bytes() == original_cfg
        assert toml.read_bytes() == original_toml
        assert sorted(p.name for p in cfg.parent.iterdir()) == [cfg.name]
        assert sorted(p.name for p in workdir.iterdir()) == ["sqllens.toml"]

    def test_bracketed_path_printed_verbatim(self, tmp_path: Path) -> None:
        # A path segment such as "[dev]" is Rich markup unless escaped; the
        # refusal must still name the path as written.
        cfg = tmp_path / "[dev]" / "claude_desktop_config.json"
        cfg.parent.mkdir()
        raw = b'{"theme": "caf\xe9"}'
        cfg.write_bytes(raw)
        workdir = tmp_path / "workdir"
        result = self._install(cfg, workdir)
        self._assert_refused(
            result, f"{cfg} is not valid UTF-8 text; refusing to overwrite."
        )
        self._assert_nothing_written(cfg, raw, workdir)

    def test_newline_in_path_keeps_message_one_line(self, tmp_path: Path) -> None:
        cfg = tmp_path / "a\nb" / "claude_desktop_config.json"
        try:
            cfg.parent.mkdir()
        except OSError:
            pytest.skip("this filesystem does not allow a newline in a file name")
        raw = ('{"a": ' + _over_long_integer() + "}").encode()
        cfg.write_bytes(raw)
        workdir = tmp_path / "workdir"
        result = self._install(cfg, workdir, "--dry-run")
        shown = str(cfg).replace("\n", "\\n")
        self._assert_refused(
            result,
            f"{shown} holds a number with too many digits to parse; refusing to overwrite.",
        )
        self._assert_nothing_written(cfg, raw, workdir)

    @pytest.mark.parametrize(
        "raw, expected",
        [
            ("{}".encode("utf-16"), "is not valid UTF-8 text"),
            (_nested_config_objects(65).encode(), "is nested more than 64 levels deep"),
        ],
        ids=["not-utf8", "too-deep"],
    )
    def test_reader_escapes_control_characters_in_path(
        self, tmp_path: Path, raw: bytes, expected: str
    ) -> None:
        from sqllens.installers.claude_desktop import InstallError, _read_existing_config

        cfg = tmp_path / "a\tb" / "claude_desktop_config.json"
        cfg.parent.mkdir()
        cfg.write_bytes(raw)
        with pytest.raises(InstallError) as excinfo:
            _read_existing_config(cfg)
        message = str(excinfo.value)
        assert "\t" not in message
        assert message.startswith(str(cfg).replace("\t", "\\t") + " " + expected)

    def test_toml_refusal_through_dotdot_working_dir_leaves_no_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # "missing/../x" reaches x/sqllens.toml only after mkdir creates
        # "missing"; the refusal must remove it again.
        cfg = tmp_path / "desktop" / "claude_desktop_config.json"
        cfg.parent.mkdir()
        original_cfg = b'{"preferences": {}}'
        cfg.write_bytes(original_cfg)
        base = tmp_path / "base"
        (base / "x").mkdir(parents=True)
        toml = base / "x" / "sqllens.toml"
        original_toml = b'name = "caf\xe9"\n'
        toml.write_bytes(original_toml)
        monkeypatch.chdir(base)
        result = self._install(cfg, Path("missing/../x"))
        assert result.exit_code == 1, (result.stdout, result.stderr)
        assert "is not valid UTF-8 text; refusing to overwrite." in _strip_ansi(result.stderr)
        assert sorted(p.name for p in base.iterdir()) == ["x"]
        assert sorted(p.name for p in (base / "x").iterdir()) == ["sqllens.toml"]
        assert toml.read_bytes() == original_toml
        assert cfg.read_bytes() == original_cfg

    @pytest.mark.parametrize("force", [False, True])
    def test_toml_refusal_keeps_existing_empty_dir_on_dotdot_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, force: bool
    ) -> None:
        # "m/../e/../x" passes through the existing empty directory "e"; only
        # "m", which mkdir creates, may be removed.
        cfg = tmp_path / "desktop" / "claude_desktop_config.json"
        cfg.parent.mkdir()
        cfg.write_bytes(b'{"preferences": {}}')
        base = tmp_path / "base"
        (base / "e").mkdir(parents=True)
        (base / "x").mkdir()
        toml = base / "x" / "sqllens.toml"
        toml.write_bytes(b'name = "caf\xe9"\n')
        monkeypatch.chdir(base)
        result = self._install(cfg, Path("m/../e/../x"), *(["--force"] if force else []))
        assert result.exit_code == 1, (result.stdout, result.stderr)
        assert "is not valid UTF-8 text; refusing to overwrite." in _strip_ansi(result.stderr)
        assert sorted(p.name for p in base.iterdir()) == ["e", "x"]

    @pytest.mark.skipif(
        not hasattr(os, "geteuid") or os.geteuid() == 0,
        reason="needs a POSIX user that directory permissions apply to",
    )
    def test_toml_refusal_under_unsearchable_ancestor_leaves_no_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # With an ancestor of the cwd unsearchable, resolving or checking the
        # working dir's absolute form fails; the directory mkdir creates for
        # "missing/../x" must still be removed.
        cfg = tmp_path / "desktop" / "claude_desktop_config.json"
        cfg.parent.mkdir()
        original_cfg = b'{"preferences": {}}'
        cfg.write_bytes(original_cfg)
        cwd = tmp_path / "outer" / "cwd"
        (cwd / "x").mkdir(parents=True)
        toml = cwd / "x" / "sqllens.toml"
        original_toml = b'name = "caf\xe9"\n'
        toml.write_bytes(original_toml)
        monkeypatch.chdir(cwd)
        outer = tmp_path / "outer"
        outer.chmod(0)
        try:
            result = self._install(cfg, Path("missing/../x"))
            names = sorted(os.listdir("."))
        finally:
            outer.chmod(0o755)
        assert result.exit_code == 1, (result.stdout, result.stderr)
        assert "is not valid UTF-8 text; refusing to overwrite." in _strip_ansi(result.stderr)
        assert names == ["x"]
        assert toml.read_bytes() == original_toml
        assert cfg.read_bytes() == original_cfg

    def test_remove_empty_dirs_warns_when_a_directory_stays(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from sqllens.installers.claude_desktop import _remove_empty_dirs

        kept = tmp_path / "kept"
        kept.mkdir()
        (kept / "file").write_text("x", encoding="utf-8")
        _remove_empty_dirs([kept])
        assert kept.is_dir()
        assert f"WARNING: could not remove {kept}, created by this install:" in (
            capsys.readouterr().err
        )

    def test_existing_toml_differs_through_dotdot_leaves_no_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg = tmp_path / "desktop" / "claude_desktop_config.json"
        cfg.parent.mkdir()
        cfg.write_bytes(b'{"preferences": {}}')
        base = tmp_path / "base"
        (base / "x").mkdir(parents=True)
        (base / "x" / "sqllens.toml").write_text("# someone else's\n", encoding="utf-8")
        monkeypatch.chdir(base)
        result = self._install(cfg, Path("missing/../x"))
        assert result.exit_code == 1, (result.stdout, result.stderr)
        assert "already exists with different content" in _strip_ansi(result.stderr)
        assert sorted(p.name for p in base.iterdir()) == ["x"]

    def test_symlink_refusal_escapes_control_characters_in_path(self, tmp_path: Path) -> None:
        from sqllens.installers.claude_desktop import InstallError, _read_existing_config

        target = tmp_path / "real.json"
        target.write_text("{}", encoding="utf-8")
        link = tmp_path / "a\tb.json"
        link.symlink_to(target)
        with pytest.raises(InstallError) as excinfo:
            _read_existing_config(link)
        shown = str(link).replace("\t", "\\t")
        assert str(excinfo.value) == f"Refusing symlink destination: {shown}"

    def test_config_syntax_error_keeps_existing_message(self, tmp_path: Path) -> None:
        cfg = tmp_path / "claude_desktop_config.json"
        cfg.write_text("{ not json", encoding="utf-8")
        result = self._install(cfg, tmp_path / "workdir")
        assert result.exit_code == 1
        assert f"{cfg} is not valid JSON; refusing to overwrite." in _strip_ansi(result.stderr)

    def test_installer_does_not_load_memory_package(self) -> None:
        import subprocess
        import sys

        code = (
            "import sys\n"
            "import sqllens.cli, sqllens.config, sqllens.installers.claude_desktop\n"
            "assert not any(m == 'sqllens.memory' or m.startswith('sqllens.memory.')"
            " for m in sys.modules), sorted(m for m in sys.modules if 'memory' in m)\n"
        )
        subprocess.run([sys.executable, "-c", code], check=True)
