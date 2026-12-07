# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the preflight probes.

These tests call ``probe_*`` and ``run_preflight`` directly with synthetic
``Config`` objects — the CLI tests in ``test_cli.py`` cover the Typer wiring,
this file covers the probe-level behavior the CLI cannot ergonomically reach
(scheme parsing, sentinel cleanup, order, short-circuit, error chaining).
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from unittest.mock import patch

import pytest

from sqllens.config import (
    API_KEY_MISSING_MESSAGE,
    AuthConfig,
    Config,
    DatabaseConfig,
    LLMConfig,
    MemoryConfig,
)
from sqllens.preflight import (
    PreflightError,
    probe_auth,
    probe_database,
    probe_llm,
    probe_memory,
    run_preflight,
)


def _cfg(
    *,
    db_url: str = "mysql+pymysql://u@db.invalid/shop",
    api_key: str | None = "sk-ant-test",
    persist_dir: Path | None = None,
    auth: AuthConfig | None = None,
) -> Config:
    return Config(
        database=DatabaseConfig(url=db_url, name="primary"),
        llm=LLMConfig(api_key=api_key),
        memory=MemoryConfig(persist_dir=persist_dir or Path("./chroma")),
        auth=auth or AuthConfig(mode="none"),
    )


def _cfg_unvalidated_url(db_url: str) -> Config:
    """A config whose URL skipped the load-time scheme rule, as a programmatic
    caller can build one, so the probe's own scheme handling is reached."""
    return Config(
        database=DatabaseConfig.model_construct(url=db_url, name="primary"),
        llm=LLMConfig(api_key="sk-ant-test"),
        memory=MemoryConfig(persist_dir=Path("./chroma")),
        auth=AuthConfig(mode="none"),
    )


# ---------------------------------------------------------------------------
# probe_database
# ---------------------------------------------------------------------------


def test_probe_database_missing_scheme_separator() -> None:
    with pytest.raises(PreflightError) as exc_info:
        probe_database(_cfg_unvalidated_url("not-a-url"))
    assert exc_info.value.subsystem == "database"
    assert "missing the '://' separator" in exc_info.value.detail


def test_probe_database_unsupported_scheme() -> None:
    with pytest.raises(PreflightError) as exc_info:
        probe_database(_cfg_unvalidated_url("oracle://user@host/db"))
    assert exc_info.value.subsystem == "database"
    assert "unsupported database scheme" in exc_info.value.detail


@pytest.mark.parametrize(
    "db_url",
    [
        "postgresql://user:pw@localhost:5432/db",
        "postgres://user:pw@localhost:5432/db",
        "postgresql+psycopg2://user:pw@localhost:5432/db",
        "sqlite:///:memory:",
        "sqlite:///./demo.db",
        "sqlite+pysqlite:///x.db",
    ],
)
def test_probe_database_refuses_non_mysql_url_as_unsupported(db_url: str) -> None:
    """A PostgreSQL or SQLite URL that bypassed config validation is refused as
    an unsupported scheme whose expected list names only MySQL, not as a
    missing driver, a driver error or an opened file."""
    with pytest.raises(PreflightError) as exc_info:
        probe_database(_cfg_unvalidated_url(db_url))
    assert exc_info.value.subsystem == "database"
    assert exc_info.value.detail == "unsupported database scheme (expected mysql)"
    assert exc_info.value.__cause__ is None


def test_probe_database_mysql_passes_and_closes_its_connection() -> None:
    import pymysql

    with patch.object(pymysql, "connect") as mock_connect:
        probe_database(_cfg())  # does not raise

    mock_connect.assert_called_once()
    connection = mock_connect.return_value
    # Without row rules or a rule-set file the probe runs no SQL of its own.
    connection.cursor.assert_not_called()
    connection.close.assert_called_once()


def _row_rule_cfg() -> Config:
    from sqllens.config import RlsRule

    return _cfg().model_copy(
        update={"rls": [RlsRule(table="orders", column="tenant_id", value="alpha")]}
    )


def _probe_with_lookup(answer: object) -> tuple[list[str], object]:
    """Run the MySQL probe under a row rule; the loadable-function lookup gives ``answer``.

    An exception is raised by the lookup's ``execute``; anything else is the
    row its ``fetchone`` returns. Returns the probe's warnings and the connection.
    """
    import pymysql

    with patch.object(pymysql, "connect") as mock_connect:
        cursor = mock_connect.return_value.cursor.return_value
        if isinstance(answer, Exception):
            cursor.execute.side_effect = answer
        else:
            cursor.fetchone.return_value = answer
        warnings = probe_database(_row_rule_cfg())
    return warnings, mock_connect.return_value


def test_probe_database_under_row_rules_runs_the_loadable_function_lookup_once() -> None:
    warnings, connection = _probe_with_lookup((1, None))

    assert warnings == []
    cursor = connection.cursor.return_value
    cursor.execute.assert_called_once()
    assert "performance_schema.user_defined_functions" in cursor.execute.call_args.args[0]
    cursor.close.assert_called_once()
    connection.close.assert_called_once()


@pytest.mark.parametrize("number", [1142, 1143])
def test_probe_database_warns_and_passes_when_the_role_may_not_read_the_list(number: int) -> None:
    import pymysql

    denied = pymysql.err.OperationalError(number, "SELECT command denied; CANARY-DETAIL")
    warnings, connection = _probe_with_lookup(denied)

    [warning] = warnings
    assert "cannot refuse calls to MySQL loadable functions" in warning
    assert f"MySQL error {number}" in warning
    assert "grant the role SELECT on that table" in warning
    assert "CANARY-DETAIL" not in warning
    connection.close.assert_called_once()


def test_probe_database_warns_and_passes_when_the_performance_schema_is_off() -> None:
    [warning] = _probe_with_lookup((0, None))[0]
    assert "performance_schema off" in warning
    assert "start the server with performance_schema on" in warning


def test_probe_database_warns_and_passes_when_the_lookup_fails_with_a_database_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import pymysql

    error = pymysql.err.ProgrammingError(1146, "CANARY-DETAIL")
    with caplog.at_level("WARNING", logger="sqllens.safety.relations"):
        [warning] = _probe_with_lookup(error)[0]

    assert "could not check at startup" in warning
    assert "(ProgrammingError, MySQL error 1146)" in warning
    assert "CANARY-DETAIL" not in warning
    # The cause is logged with its traceback, so it can be told from a missing privilege.
    [record] = caplog.records
    assert record.exc_info is not None and record.exc_info[1] is error


@pytest.mark.parametrize(
    "answer",
    [
        AttributeError("CANARY-DETAIL"),  # a bug in the check itself
        None,  # the lookup returned no row
        (2, None),  # an unreadable @@performance_schema value
    ],
)
def test_probe_database_fails_when_the_loadable_check_itself_breaks(answer: object) -> None:
    """Only a database error from the lookup is a warning; nothing else passes quietly."""
    with pytest.raises(PreflightError) as exc_info:
        _probe_with_lookup(answer)

    assert exc_info.value.subsystem == "database"
    assert "the loadable-function check failed with an internal error" in exc_info.value.detail
    assert "CANARY-DETAIL" not in exc_info.value.detail
    assert exc_info.value.__cause__ is not None


def test_probe_database_does_not_blame_the_lookup_for_a_failed_cursor_close() -> None:
    import pymysql

    with patch.object(pymysql, "connect") as mock_connect:
        cursor = mock_connect.return_value.cursor.return_value
        cursor.fetchone.return_value = (1, None)
        cursor.close.side_effect = pymysql.err.OperationalError(2013, "CANARY-DETAIL")
        with pytest.raises(PreflightError) as exc_info:
            probe_database(_row_rule_cfg())

    assert "could not use the database connection" in exc_info.value.detail
    assert "CANARY-DETAIL" not in exc_info.value.detail
    mock_connect.return_value.close.assert_called_once()


def test_run_preflight_returns_the_probes_warnings() -> None:
    def db(_cfg: Config) -> list[str]:
        return ["first", "second"]

    def quiet(_cfg: Config) -> None:
        return None

    with patch("sqllens.preflight._PROBES", (db, quiet, quiet, quiet)):
        assert run_preflight(_cfg()) == ["first", "second"]


def test_probe_database_mysql_url_requires_user_and_host() -> None:
    with pytest.raises(PreflightError) as exc_info:
        probe_database(_cfg(db_url="mysql://localhost/db"))
    assert "user and host" in exc_info.value.detail


def test_probe_database_mysql_missing_driver_raises_clean_preflight_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(__import__("sys").modules, "pymysql", None)
    with pytest.raises(PreflightError) as exc_info:
        probe_database(_cfg(db_url="mysql://user:pw@localhost:3306/db"))
    assert exc_info.value.subsystem == "database"
    assert "PyMySQL" in exc_info.value.detail
    assert "reinstall sqllens" in exc_info.value.detail
    assert "sqllens[" not in exc_info.value.detail
    assert isinstance(exc_info.value.__cause__, ImportError)


def test_probe_database_mysql_maps_connect_kwargs() -> None:
    # test_probe_database_mysql_url_requires_user_and_host only covers the
    # early-validation guard. Assert the full url -> pymysql.connect kwargs
    # mapping (host, port-default, user, password-default, db path strip).
    pymysql = pytest.importorskip("pymysql")
    with patch.object(pymysql, "connect") as mock_connect:
        probe_database(_cfg(db_url="mysql://alice:s3cret@db.internal:3307/shop"))

    mock_connect.assert_called_once()
    kwargs = mock_connect.call_args.kwargs
    assert kwargs["host"] == "db.internal"
    assert kwargs["port"] == 3307
    assert kwargs["user"] == "alice"
    assert kwargs["password"] == "s3cret"
    assert kwargs["database"] == "shop"
    assert kwargs["connect_timeout"] == 5


def test_probe_database_mysql_applies_port_password_db_defaults() -> None:
    # No port -> 3306, no password -> "", no path -> "" (lstrip of "").
    pymysql = pytest.importorskip("pymysql")
    with patch.object(pymysql, "connect") as mock_connect:
        probe_database(_cfg(db_url="mysql://bob@db.internal"))

    kwargs = mock_connect.call_args.kwargs
    assert kwargs["host"] == "db.internal"
    assert kwargs["port"] == 3306
    assert kwargs["user"] == "bob"
    assert kwargs["password"] == ""
    assert kwargs["database"] == ""


def test_probe_database_mysql_percent_decodes_credentials() -> None:
    # urlparse does not percent-decode userinfo; SQLAlchemy's make_url does.
    # A password containing '/' must be written as %2F in the URL (a raw '/'
    # breaks host parsing) and must reach pymysql decoded, or auth fails with
    # a misleading "Access denied (using password: YES)".
    pymysql = pytest.importorskip("pymysql")
    with patch.object(pymysql, "connect") as mock_connect:
        probe_database(
            _cfg(db_url="mysql://user%40corp:p%2Fw%3As@db.internal:3306/shop")
        )

    kwargs = mock_connect.call_args.kwargs
    assert kwargs["user"] == "user@corp"
    assert kwargs["password"] == "p/w:s"


def test_probe_database_mysql_wraps_driver_error_with_cause() -> None:
    pymysql = pytest.importorskip("pymysql")

    with patch.object(
        pymysql, "connect", side_effect=pymysql.MySQLError("unreachable")
    ):
        with pytest.raises(PreflightError) as exc_info:
            probe_database(_cfg(db_url="mysql://alice:pw@db.internal:3306/shop"))

    assert exc_info.value.subsystem == "database"
    assert "MySQLError" in exc_info.value.detail
    assert isinstance(exc_info.value.__cause__, pymysql.MySQLError)


@pytest.mark.parametrize(
    ("driver_module", "db_url"),
    [
        ("pymysql", "mysql://user:pw@localhost:3306/db"),
    ],
)
def test_probe_database_does_not_swallow_programmer_errors(
    monkeypatch: pytest.MonkeyPatch, driver_module: str, db_url: str
) -> None:
    # A TypeError from the driver's connect() represents a bug in our caller,
    # not a database reachability failure — it must propagate rather than be
    # relabeled as a PreflightError("database", ...) which would mislead
    # operators into chasing a config issue that doesn't exist.
    driver = pytest.importorskip(driver_module)

    def boom(*_args: object, **_kwargs: object) -> None:
        raise TypeError("not a real connect error")

    monkeypatch.setattr(driver, "connect", boom)
    with pytest.raises(TypeError, match="not a real connect error"):
        probe_database(_cfg(db_url=db_url))


@pytest.mark.parametrize(
    ("raised", "expected", "unexpected"),
    [
        (KeyError("varchar"), "internal error (not a database error)", "privileges"),
        (None, "could not read information_schema", "internal error"),
    ],
)
def test_rule_set_catalog_check_names_driver_and_internal_failures_apart(
    monkeypatch: pytest.MonkeyPatch,
    raised: Exception | None,
    expected: str,
    unexpected: str,
) -> None:
    pymysql = pytest.importorskip("pymysql")
    import sqllens.preflight as preflight

    exc = raised if raised is not None else pymysql.OperationalError(1142, "denied")

    def boom(*_args: object) -> None:
        raise exc

    monkeypatch.setattr(preflight, "check_catalog", boom)
    loaded = type("Loaded", (), {"catalog": type("Cat", (), {"confirmed": False})()})()
    with pytest.raises(PreflightError) as info:
        preflight._check_rule_set_catalog(object(), loaded)
    assert expected in str(info.value)
    assert unexpected not in str(info.value)
    assert info.value.__cause__ is exc
    assert loaded.catalog.confirmed is False


# ---------------------------------------------------------------------------
# probe_llm
# ---------------------------------------------------------------------------


def test_probe_llm_missing_api_key_uses_canonical_message() -> None:
    with pytest.raises(PreflightError) as exc_info:
        probe_llm(_cfg(api_key=None))
    assert exc_info.value.subsystem == "llm"
    assert exc_info.value.detail == API_KEY_MISSING_MESSAGE


def test_probe_llm_constructs_anthropic_service_without_round_trip() -> None:
    # Importing here so the patch target resolves the same module probe_llm uses.
    with patch(
        "sqllens.agent.integrations.AnthropicLlmService"
    ) as mock_service:
        probe_llm(_cfg(api_key="sk-ant-real-test"))

    mock_service.assert_called_once()
    kwargs = mock_service.call_args.kwargs
    assert kwargs["api_key"] == "sk-ant-real-test"
    assert "model" in kwargs


def test_probe_llm_builds_real_sdk_client() -> None:
    import anthropic

    assert anthropic.__version__.startswith("2.")
    probe_llm(_cfg(api_key="sk-ant-real-test"))


def test_probe_llm_constructor_anthropic_error_becomes_preflight_error() -> None:
    # When AnthropicLlmService's constructor raises an anthropic.AnthropicError
    # (e.g. a malformed base_url or client-side validation), the probe must
    # translate it to PreflightError(subsystem="llm") with the original
    # exception chained via __cause__ — not let it escape raw.
    import anthropic

    original = anthropic.AnthropicError("nope")
    with patch(
        "sqllens.agent.integrations.AnthropicLlmService",
        side_effect=original,
    ):
        with pytest.raises(PreflightError) as exc_info:
            probe_llm(_cfg(api_key="sk-ant-real-test"))

    assert exc_info.value.subsystem == "llm"
    assert "AnthropicError" in exc_info.value.detail
    assert "nope" in exc_info.value.detail
    assert exc_info.value.__cause__ is original


def test_probe_llm_does_not_swallow_programmer_errors() -> None:
    # A TypeError from constructing the LLM service represents a bug, not an
    # API-level failure — it must propagate rather than be relabeled as a
    # PreflightError("llm", ...).
    with patch(
        "sqllens.agent.integrations.AnthropicLlmService",
        side_effect=TypeError("not a real anthropic error"),
    ):
        with pytest.raises(TypeError, match="not a real anthropic error"):
            probe_llm(_cfg(api_key="sk-ant-real-test"))


# ---------------------------------------------------------------------------
# probe_memory
# ---------------------------------------------------------------------------


def test_probe_memory_creates_persist_dir_and_cleans_sentinel(tmp_path: Path) -> None:
    target = tmp_path / "new-chroma"
    probe_memory(_cfg(persist_dir=target))
    assert target.is_dir()
    assert not (target / ".sqllens-preflight").exists()


def test_probe_memory_unwritable_parent_raises(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("file-where-dir-expected")
    with pytest.raises(PreflightError) as exc_info:
        probe_memory(_cfg(persist_dir=blocker / "child"))
    assert exc_info.value.subsystem == "memory"
    assert "cannot create persist_dir" in exc_info.value.detail


_skip_when_root = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root bypasses file permission bits",
)


@_skip_when_root
def test_probe_memory_read_only_store_file_raises(tmp_path: Path) -> None:
    db_file = tmp_path / "chroma.sqlite3"
    db_file.write_bytes(b"existing store")
    os.chmod(db_file, stat.S_IREAD)
    try:
        with pytest.raises(PreflightError) as exc_info:
            probe_memory(_cfg(persist_dir=tmp_path))
    finally:
        os.chmod(db_file, stat.S_IREAD | stat.S_IWRITE)
    assert exc_info.value.subsystem == "memory"
    assert str(db_file) in exc_info.value.detail
    assert "not writable by this process" in exc_info.value.detail
    assert isinstance(exc_info.value.__cause__, PermissionError)


def test_probe_memory_store_path_that_is_a_directory_raises_without_claiming_permissions(
    tmp_path: Path,
) -> None:
    # An open failure that is not about permissions must not be reported as
    # "not writable by this process".
    (tmp_path / "chroma.sqlite3").mkdir()
    with pytest.raises(PreflightError) as exc_info:
        probe_memory(_cfg(persist_dir=tmp_path))
    assert exc_info.value.subsystem == "memory"
    assert "cannot open memory store file" in exc_info.value.detail
    assert "not writable by this process" not in exc_info.value.detail
    assert not isinstance(exc_info.value.__cause__, PermissionError)


def test_probe_memory_writable_store_file_is_left_unchanged(tmp_path: Path) -> None:
    db_file = tmp_path / "chroma.sqlite3"
    db_file.write_bytes(b"existing store")
    # Back-date the mtime so a write during the probe would be visible even on
    # filesystems with coarse timestamp resolution.
    os.utime(db_file, ns=(1_000_000_000_000_000_000, 1_000_000_000_000_000_000))
    before = db_file.stat().st_mtime_ns

    probe_memory(_cfg(persist_dir=tmp_path))

    assert db_file.read_bytes() == b"existing store"
    assert db_file.stat().st_mtime_ns == before


def test_probe_memory_absent_store_file_passes_without_creating_it(tmp_path: Path) -> None:
    probe_memory(_cfg(persist_dir=tmp_path))
    assert not (tmp_path / "chroma.sqlite3").exists()


@_skip_when_root
def test_probe_memory_ignores_segment_directories(tmp_path: Path) -> None:
    # Segment directories are never checked: a read-only segment file must not
    # fail the probe, and of the store's files only chroma.sqlite3 is opened.
    segment = tmp_path / "2f1c0f3e-segment"
    segment.mkdir()
    segment_file = segment / "data_level0.bin"
    segment_file.write_bytes(b"segment")
    os.chmod(segment_file, stat.S_IREAD)
    (tmp_path / "chroma.sqlite3").write_bytes(b"existing store")

    opened: list[Path] = []
    real_open = open

    def recording_open(file, *args, **kwargs):  # type: ignore[no-untyped-def]
        opened.append(Path(file))
        return real_open(file, *args, **kwargs)

    try:
        with patch("builtins.open", recording_open):
            probe_memory(_cfg(persist_dir=tmp_path))
    finally:
        os.chmod(segment_file, stat.S_IREAD | stat.S_IWRITE)
    assert opened == [tmp_path / "chroma.sqlite3"]


def test_probe_memory_constructs_no_chroma_client(tmp_path: Path) -> None:
    (tmp_path / "chroma.sqlite3").write_bytes(b"existing store")
    with patch("chromadb.PersistentClient", side_effect=AssertionError("opened Chroma")) as pc:
        probe_memory(_cfg(persist_dir=tmp_path))
    pc.assert_not_called()


# ---------------------------------------------------------------------------
# probe_auth
# ---------------------------------------------------------------------------


def test_probe_auth_bearer_without_token_message_is_clean() -> None:
    # bearer+no-token is rejected at Config.load() by the AuthConfig model
    # validator (#51), so it can no longer reach probe_auth through normal
    # config loading. probe_auth remains the defense-in-depth net for callers
    # that bypass validation via model_construct (the same bypass path
    # build_authenticator's own check guards). Construct that way here so the
    # ValueError -> PreflightError translation stays under test.
    cfg = _cfg()
    # Config (a BaseSettings) re-validates nested submodels passed to its
    # constructor, so the bad auth must be injected post-construction —
    # mirroring a model_construct bypass in the wild.
    cfg.auth = AuthConfig.model_construct(mode="bearer", bearer_token=None)
    with pytest.raises(PreflightError) as exc_info:
        probe_auth(cfg)
    assert exc_info.value.subsystem == "auth"
    # The "ValueError:" prefix from the underlying exception should NOT leak.
    assert not exc_info.value.detail.startswith("ValueError")
    assert "bearer_token" in exc_info.value.detail


def test_probe_auth_none_mode_passes() -> None:
    probe_auth(_cfg(auth=AuthConfig(mode="none")))  # does not raise


# ---------------------------------------------------------------------------
# run_preflight ordering + short-circuit
# ---------------------------------------------------------------------------


def test_run_preflight_calls_probes_in_order_and_short_circuits() -> None:
    called: list[str] = []

    def db(_cfg: Config) -> None:
        called.append("database")

    def llm(_cfg: Config) -> None:
        called.append("llm")
        raise PreflightError("llm", "boom")

    def mem(_cfg: Config) -> None:
        called.append("memory")

    def auth(_cfg: Config) -> None:
        called.append("auth")

    with patch("sqllens.preflight._PROBES", (db, llm, mem, auth)):
        with pytest.raises(PreflightError) as exc_info:
            run_preflight(_cfg())

    assert called == ["database", "llm"]
    assert exc_info.value.subsystem == "llm"


def test_preflight_error_str_format() -> None:
    err = PreflightError("database", "bad dsn")
    assert str(err) == "database: bad dsn"
    assert err.subsystem == "database"
    assert err.detail == "bad dsn"
