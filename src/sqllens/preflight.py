# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""Eager preflight checks for the four infrastructure dependencies of ``sqllens serve``.

Without these, every infra failure (bad DSN, bad API key, unwritable Chroma dir,
missing bearer token) is deferred until the first ``query_database`` call and
gets collapsed into the agent's blanket exception handler — operators see only
"Please try again" in their MCP client while the real error sits in stderr.

The probes are side-effect-light by design — except ``probe_memory``, which
necessarily writes to disk: it creates the persist dir (and any missing
parents) and touches then removes a sentinel file to confirm writability,
since ``os.access`` alone gives wrong answers under EUID/ACL setups; an
existing ``chroma.sqlite3`` is opened for writing but left unchanged. Even
``probe_memory`` avoids opening a Chroma collection so the ~80 MB embedding
download stays lazy. The remaining probes are non-mutating: open and
immediately close a connection (no query, except the rule-set catalog check
when a rule-set file is configured and, while ``[[rls]]`` rules or a rule-set
file are configured, one loadable-function lookup, which reports a check that
cannot run as a warning instead of a failure), construct the LLM client (no
API round-trip), and build the authenticator (catches bearer-mode configs
missing a token).
"""

from __future__ import annotations

import contextlib
import errno
from pathlib import Path
from typing import Literal

from sqllens.auth import build_authenticator
from sqllens.config import API_KEY_MISSING_MESSAGE, Config
from sqllens.rule_sets import (
    LoadedRuleSets,
    RuleSetCatalogError,
    check_catalog,
    mysql_connect_kwargs,
)

Subsystem = Literal["database", "llm", "memory", "auth"]

_DB_CONNECT_TIMEOUT_SECONDS = 5


class PreflightError(Exception):
    """Raised by ``run_preflight`` when any probe fails."""

    def __init__(self, subsystem: Subsystem, detail: str) -> None:
        super().__init__(f"{subsystem}: {detail}")
        self.subsystem = subsystem
        self.detail = detail


def probe_database(cfg: Config) -> list[str]:
    """Open and immediately close a connection to the configured database.

    Without ``[[rls]]`` rules or a rule-set file, runs no SQL of its own
    against MySQL (the driver's connect still sends its own session setup
    statements) — a query would burn round-trips and could trigger permission
    checks unrelated to reachability. With a rule-set file configured, reads
    ``information_schema`` on that connection to confirm every listed table
    and column exists as listed (``sqllens.rule_sets.check_catalog``); a
    mismatch, or a catalog read that fails, raises ``PreflightError``. With
    ``[[rls]]`` rules or a rule-set file configured, also runs the
    loadable-function lookup the relation check runs per statement
    (``sqllens.safety.relations.loadable_function_check_warning``); when that
    check cannot run, or the lookup fails with a database error, the reason is
    returned as a warning and the probe still passes, and any other failure
    of it raises ``PreflightError`` (``_loadable_function_warnings``). The
    connect is bounded by ``_DB_CONNECT_TIMEOUT_SECONDS``; the
    catalog read and the loadable-function lookup set no read timeout. A URL
    scheme other than MySQL's raises ``PreflightError``.

    Returns:
        Warnings for the operator: conditions that do not stop the server
        from starting. Empty when there are none.

    Raises:
        PreflightError: with ``subsystem='database'`` and a detail that names
        what failed without echoing credentials. The original driver exception is chained via
        ``__cause__``.
    """
    url = cfg.database.url
    if "://" not in url:
        raise PreflightError(
            "database", "database.url is missing the '://' separator"
        )
    scheme = url.split("://", 1)[0].lower()

    if scheme.startswith("mysql"):
        try:
            import pymysql
        except ImportError as exc:
            raise PreflightError(
                "database",
                "PyMySQL is missing, so this sqllens installation is broken — "
                "reinstall sqllens",
            ) from exc

        try:
            connect_kwargs = mysql_connect_kwargs(url)
        except ValueError as exc:
            # Fixed text: the URL can carry a password.
            raise PreflightError(
                "database", "invalid MySQL URL; it must name a user and host and a numeric port"
            ) from exc
        try:
            connection = pymysql.connect(
                **connect_kwargs, connect_timeout=_DB_CONNECT_TIMEOUT_SECONDS
            )
        except pymysql.MySQLError as exc:
            raise PreflightError(
                "database", f"{type(exc).__name__}: connection failed; check connection settings."
            ) from exc
        with contextlib.closing(connection):
            rule_sets = cfg.rule_sets.loaded
            if rule_sets is not None:
                _check_rule_set_catalog(connection, rule_sets)
            if cfg.rls or rule_sets is not None:
                # Row rules are active, so the runners will ask for the
                # relation check on every statement.
                return _loadable_function_warnings(connection)
        return []

    raise PreflightError(
        "database",
        "unsupported database scheme (expected mysql)",
    )


def _loadable_function_warnings(connection: object) -> list[str]:
    """Run the startup loadable-function check and return its warning, if any.

    A role that may not read the server's loadable-function list, the
    Performance Schema being off, and a database error from the lookup each
    come back as a warning: none of them stops the server from starting. Any
    other exception means the check itself did not work, so it is a failed
    probe rather than a quiet warning.
    """
    # Imported here: the ``sqllens.safety`` package pulls in pandas and the agent.
    from sqllens.safety.relations import loadable_function_check_warning

    try:
        warning = loadable_function_check_warning(connection)
    except Exception as exc:
        import pymysql

        if not isinstance(exc, pymysql.MySQLError):
            raise PreflightError(
                "database",
                f"{type(exc).__name__}: the loadable-function check failed with an "
                "internal error (not a database error).",
            ) from exc
        # The lookup's own database errors are warnings; this one came from
        # opening or closing the cursor.
        raise PreflightError(
            "database",
            f"{type(exc).__name__}: the loadable-function check could not use the "
            "database connection; check connection settings.",
        ) from exc
    return [] if warning is None else [warning]


def _check_rule_set_catalog(connection: object, rule_sets: LoadedRuleSets) -> None:
    """Run the rule-set catalog existence check; a pass confirms it for request handling."""
    try:
        check_catalog(connection, rule_sets)
    except RuleSetCatalogError as exc:
        raise PreflightError("database", str(exc)) from exc
    except Exception as exc:
        import pymysql

        if not isinstance(exc, pymysql.MySQLError):
            # Not a driver error, so not a failed information_schema read; do
            # not point the operator at connection settings or privileges.
            raise PreflightError(
                "database",
                f"{type(exc).__name__}: the rule-set catalog check failed with an "
                "internal error (not a database error).",
            ) from exc
        raise PreflightError(
            "database",
            f"{type(exc).__name__}: the rule-set catalog check could not read "
            "information_schema (check the connection and the database user's "
            "privileges on it).",
        ) from exc
    rule_sets.catalog.confirmed = True


def probe_llm(cfg: Config) -> None:
    """Construct the Anthropic client via ``AnthropicLlmService`` to validate config.

    Goes through ``AnthropicLlmService`` rather than the SDK client
    directly so ``ANTHROPIC_BASE_URL`` / ``ANTHROPIC_API_KEY`` / ``ANTHROPIC_MODEL``
    env fallback and the model-default behavior match what ``build_agent`` will
    instantiate at serve time. No network round-trip — that would cost a
    token-billed ``messages.create`` and slow restarts.
    """
    if cfg.llm.api_key is None:
        raise PreflightError("llm", API_KEY_MISSING_MESSAGE)

    import anthropic

    from sqllens.agent.integrations import AnthropicLlmService

    try:
        AnthropicLlmService(
            model=cfg.llm.model,
            api_key=cfg.llm.api_key.get_secret_value(),
        )
    except anthropic.AnthropicError as exc:
        raise PreflightError("llm", f"{type(exc).__name__}: {exc}") from exc


def probe_memory(cfg: Config) -> None:
    """Ensure the ChromaDB persist directory and any existing store file are writable.

    Creates the directory (and any missing parents) and confirms writability
    with a sentinel file — ``os.access`` alone gives wrong answers under
    EUID/ACL setups and races with the actual write. When the directory
    already holds ``chroma.sqlite3``, also opens it for writing (``r+b``,
    nothing written), because Chroma (observed on 1.5.9) cannot open a store
    whose database file this process cannot write, even to read it. Segment
    directories are not checked. Does **not** open a Chroma collection (that
    would trigger the ~80 MB embedding model download, which stays lazy by
    design).

    Must run before this process opens the store: on unix, closing any
    descriptor on ``chroma.sqlite3`` drops every SQLite lock the process
    holds on it.
    """
    persist_dir = Path(cfg.memory.persist_dir)

    try:
        persist_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise PreflightError(
            "memory", f"cannot create persist_dir {persist_dir}: {exc}"
        ) from exc

    sentinel = persist_dir / ".sqllens-preflight"
    try:
        sentinel.touch()
    except OSError as exc:
        raise PreflightError(
            "memory", f"persist_dir {persist_dir} is not writable: {exc}"
        ) from exc
    finally:
        # missing_ok=True only suppresses FileNotFoundError; the sentinel
        # could still be unremovable on a permission flip between touch and
        # unlink. Don't let cleanup-noise shadow the real probe result.
        with contextlib.suppress(OSError):
            sentinel.unlink(missing_ok=True)

    # Not a SQLite ``mode=rw`` connection: SQLite silently falls back to
    # read-only on a 0444 file, so that check passes on the very store this
    # one exists to catch.
    store_file = persist_dir / "chroma.sqlite3"
    try:
        with open(store_file, "r+b"):
            pass
    except FileNotFoundError:
        return
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        if isinstance(exc, PermissionError) or exc.errno == errno.EROFS:
            detail = f"memory store file {store_file} is not writable by this process: {reason}"
        else:
            detail = f"cannot open memory store file {store_file} for writing: {reason}"
        raise PreflightError("memory", detail) from exc


def probe_auth(cfg: Config) -> None:
    """Build the configured authenticator.

    For stdio mode this is the only place the auth config is exercised before
    the first request, so a ``bearer`` mode with no token (silent footgun in
    stdio today) surfaces here.
    """
    try:
        build_authenticator(cfg.auth)
    except ValueError as exc:
        # build_authenticator raises ValueError with an actionable message
        # ("auth.mode='bearer' requires auth.bearer_token to be set"). Pass
        # the message through unmodified — the "ValueError:" prefix would
        # otherwise read as an internal bug rather than a config oversight.
        raise PreflightError("auth", str(exc)) from exc
    except Exception as exc:
        raise PreflightError("auth", f"{type(exc).__name__}: {exc}") from exc


_PROBES = (probe_database, probe_llm, probe_memory, probe_auth)


def run_preflight(cfg: Config) -> list[str]:
    """Run every probe in order, raising at the first failure.

    Returns the warnings the probes reported (today only ``probe_database``
    reports any): conditions the operator should see that do not stop the
    server from starting.

    Ordering is most-likely-to-fail first: a typo in ``database.url`` or
    ``llm.api_key`` is the common operator mistake; ``memory.persist_dir``
    and ``auth.mode`` rarely change. Surfacing the noisy edges early means
    the operator doesn't wait on slower probes to learn about a config typo.
    """
    warnings: list[str] = []
    for probe in _PROBES:
        warnings.extend(probe(cfg) or [])
    return warnings
