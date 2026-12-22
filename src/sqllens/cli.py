# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""Command-line entrypoint for SQL Lens."""

from __future__ import annotations

import logging
import os
import sys
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import typer
from pydantic import ValidationError
from pydantic_settings import SettingsError
from rich.console import Console
from rich.markup import escape

from sqllens import __version__
from sqllens._atomic import atomic_write_text
from sqllens._errors import validation_error_lines
from sqllens.auth.policy import (
    INSECURE_NON_LOOPBACK_MESSAGE as _INSECURE_NON_LOOPBACK_MESSAGE,
)
from sqllens.auth.policy import unauthenticated_non_loopback
from sqllens.config import API_KEY_MISSING_MESSAGE, ConfigBomError

if TYPE_CHECKING:
    from sqllens.config import Config
    from sqllens.eval import RunReport

app = typer.Typer(
    name="sqllens",
    help="Natural-language SQL analytics over MCP.",
    no_args_is_help=True,
    add_completion=False,
)
console = Console()
# `sqllens serve` shares stdout with the stdio MCP JSON-RPC stream; routing
# errors to stderr keeps that channel clean. Other commands follow suit.
err_console = Console(stderr=True)


# Non-``ValidationError`` exception types whose ``str()`` is structurally
# incapable of carrying a config value, so echoing it cannot leak a secret:
#
# - ``ConfigBomError``    — message is ``_bom_error_message(path)`` by
#                           construction: a file path + rewrite commands only.
# - ``tomllib.TOMLDecodeError`` — CPython's parser emits a line/column
#                           coordinate only; it never interpolates the
#                           offending source line. This invariant is the
#                           enforcement point of
#                           ``test_real_tomldecodeerror_with_secret_scrubbed``
#                           and must be re-checked on any supported-CPython
#                           bump rather than assumed for an unbounded range.
# - ``SettingsError``     — pydantic-settings' env/secrets/TOML parse failures
#                           name the *field* and *source* only and chain the
#                           underlying value-bearing error via ``__cause__``;
#                           the ``SettingsError`` message itself omits the
#                           value by design. It would also be the wrapper type
#                           if a future pydantic-settings re-raised a
#                           ``TOMLDecodeError`` through it, so allowlisting it
#                           is expected to cover that case without a
#                           cause-chain walk (see _format_config_error's
#                           docstring for why the chain is not trusted) —
#                           but this rests on observed behaviour pinned by
#                           ``test_real_settingserror_with_secret_scrubbed``,
#                           which gates any pydantic-settings bump, not on a
#                           documented forward-compat contract.
# - ``OSError`` / ``ImportError`` — filesystem errors from ``Config.load``
#                           carry errno + path; import errors carry a module
#                           name. Neither carries a config value.
_SAFE_CONFIG_ERROR_TYPES = (
    ConfigBomError,
    tomllib.TOMLDecodeError,
    SettingsError,
    OSError,
    ImportError,
)



def _format_config_error(exc: Exception) -> str:
    """Render a config-load exception for stderr without leaking secrets.

    A pydantic ``ValidationError``'s ``str()`` can embed the offending input
    (bearer token, API key, DSN password) for schema-validation failures —
    including plain-``str`` fields like ``database.url`` whose value is not a
    self-masking ``SecretStr``. Emit only ``loc``/``msg``/``type``, dropping
    ``input``/``ctx``.

    For non-``ValidationError`` errors, ``str(exc)`` is echoed only for the
    ``_SAFE_CONFIG_ERROR_TYPES`` allowlist (see the comment on that tuple for
    why each entry's message cannot carry a config value). The match is on the
    exception's own type, not its ``__cause__``/``__context__`` chain: an
    unrelated secret-bearing exception can acquire a safe type in its implicit
    context merely by being raised inside an ``except`` block, so trusting the
    chain would widen the leak surface past the allowlist. Any other exception
    type is treated as untrusted — its message is suppressed and only the class
    name is surfaced.
    """
    if isinstance(exc, ValidationError):
        return "\n".join(validation_error_lines(exc, with_type=True))

    if isinstance(exc, _SAFE_CONFIG_ERROR_TYPES):
        return str(exc)

    return (
        f"configuration could not be loaded ({type(exc).__name__}). The "
        "original error text is withheld because an unrecognised error type "
        "may quote a secret-bearing value from your config file or "
        "environment. Re-run after checking the syntax around api_key, "
        "bearer_token, and database.url."
    )


def _loopback_policy_violated(cfg: Config) -> bool:
    """True when the unauthenticated-non-loopback policy condition holds.

    Callers (``serve``, ``validate``) combine this with ``cfg.auth.insecure``:
    when the policy condition holds and the operator has *not* set
    ``SQLLENS_AUTH__INSECURE=1`` they hard-fail; with the opt-out set they
    proceed and emit a visible breadcrumb. This helper does not consult
    ``cfg.auth.insecure`` itself so callers can phrase the warning/error
    message in surface-appropriate terms.
    """
    return cfg.server.transport == "http" and unauthenticated_non_loopback(cfg)


def _unconfirmed_rule_sets(cfg: Config) -> list[str]:
    loaded = cfg.rule_sets.loaded
    return [] if loaded is None else loaded.unconfirmed


def _unconfirmed_message(name: str) -> str:
    return (
        f"rule set {name!r} is not confirmed against production "
        "(source.confirmed_against_production is not true); requests that select it "
        "are refused"
    )


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"sqllens {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(
        False,
        "--version",
        callback=_version_callback,
        is_eager=True,
        help="Show the version and exit.",
    ),
) -> None:
    pass


@app.command()
def version() -> None:
    """Print the installed version."""
    console.print(f"sqllens {__version__}")


@app.command()
def init(
    path: Path = typer.Option(
        Path("sqllens.toml"),
        "--path",
        help="Where to write the config file.",
    ),
    force: bool = typer.Option(False, "--force", help="Overwrite if it exists."),
) -> None:
    """Write a sample sqllens.toml to the current directory."""
    if path.exists() and not force:
        err_console.print(f"[red]{path} already exists. Use --force to overwrite.[/red]")
        raise typer.Exit(code=1)
    try:
        if path.is_symlink():
            raise OSError("refusing a symlink config destination")
        atomic_write_text(path, _SAMPLE_CONFIG)
    except OSError as exc:
        err_console.print(f"[red]Could not write config:[/red] {escape(str(exc))}")
        raise typer.Exit(code=1) from exc
    console.print(f"[green]Wrote {path}[/green]")
    console.print(
        "Edit it: set [bold]database.url[/bold] to an existing database, "
        "then run [bold]sqllens serve[/bold]."
    )


@app.command()
def serve(
    config: Path | None = typer.Option(
        None, "--config", "-c", help="Path to sqllens.toml. Falls back to env / ./sqllens.toml."
    ),
    no_preflight: bool = typer.Option(
        False,
        "--no-preflight",
        envvar="SQLLENS_NO_PREFLIGHT",
        help=(
            "Skip eager DB/LLM/Chroma/auth probes. Useful in container "
            "orchestrators where dependencies come up after the server, or in "
            "tests. Otherwise leave on — the probes are your fail-fast guard."
        ),
    ),
) -> None:
    """Start the MCP server."""
    from sqllens.config import Config
    from sqllens.preflight import PreflightError, run_preflight
    from sqllens.server import run

    try:
        cfg = Config.load(config)
    except Exception as e:
        err_console.print(f"[red]Config error:[/red] {escape(_format_config_error(e))}")
        raise typer.Exit(code=2) from e
    if cfg.llm.api_key is None:
        err_console.print(f"[red]Config error:[/red] {escape(API_KEY_MISSING_MESSAGE)}")
        raise typer.Exit(code=2)
    if _loopback_policy_violated(cfg):
        if not cfg.auth.insecure:
            err_console.print(
                f"[red]Refusing to start:[/red] "
                f"{escape(_INSECURE_NON_LOOPBACK_MESSAGE.format(host=cfg.server.host))}"
            )
            raise typer.Exit(code=2)
        err_console.print(
            f"[yellow]Warning:[/yellow] SQLLENS_AUTH__INSECURE=1 — starting "
            f"unauthenticated HTTP server on {escape(cfg.server.host)}. "
            "Closed-network deployments only."
        )
    for name in _unconfirmed_rule_sets(cfg):
        logging.getLogger("sqllens.rule_sets").warning(_unconfirmed_message(name))
    if no_preflight:
        err_console.print("[yellow]Preflight skipped (--no-preflight).[/yellow]")
    else:
        try:
            warnings = run_preflight(cfg)
        except PreflightError as e:
            err_console.print(f"[red]Preflight failed:[/red] {escape(str(e))}")
            raise typer.Exit(code=2) from e
        for warning in warnings:
            logging.getLogger("sqllens.preflight").warning(warning)
    run(cfg)


@app.command(name="validate")
def validate(
    config: Path | None = typer.Option(None, "--config", "-c"),
    check_db: bool = typer.Option(False, "--check-db", help="Probe the database connection."),
    check_llm: bool = typer.Option(False, "--check-llm", help="Probe the LLM client."),
    check_memory: bool = typer.Option(
        False, "--check-memory", help="Probe the Chroma persist directory."
    ),
    check_auth: bool = typer.Option(False, "--check-auth", help="Probe the authenticator."),
) -> None:
    """Validate config without starting the server.

    Schema is always validated. Pass any combination of ``--check-*`` flags to
    also run the corresponding preflight probe — same checks ``serve`` runs.
    """
    from sqllens.config import Config
    from sqllens.preflight import (
        PreflightError,
        probe_auth,
        probe_database,
        probe_llm,
        probe_memory,
    )

    try:
        cfg = Config.load(config)
    except Exception as e:
        err_console.print(f"[red]Invalid:[/red] {escape(_format_config_error(e))}")
        raise typer.Exit(code=2) from e
    # Mirror serve's guard so CI / pre-deploy linting catches the
    # misconfiguration before `serve` would refuse to start.
    violated = _loopback_policy_violated(cfg)
    if violated and not cfg.auth.insecure:
        err_console.print(
            f"[red]Invalid:[/red] "
            f"{escape(_INSECURE_NON_LOOPBACK_MESSAGE.format(host=cfg.server.host))}"
        )
        raise typer.Exit(code=2)
    console.print("[green]Config OK[/green]")
    console.print(f"  database: {cfg.database.name} ({cfg.database.url.split('://')[0]})")
    llm_suffix = "" if cfg.llm.api_key is not None else " (api_key NOT SET)"
    console.print(f"  llm:      {cfg.llm.provider} / {cfg.llm.model}{llm_suffix}")
    auth_line = f"  auth:     {cfg.auth.mode}"
    if violated:
        auth_line += (
            f" [yellow](SQLLENS_AUTH__INSECURE=1 — non-loopback host "
            f"{escape(cfg.server.host)} with auth.mode=none)[/yellow]"
        )
    console.print(auth_line)
    console.print(f"  transport: {cfg.server.transport}")
    for name in _unconfirmed_rule_sets(cfg):
        err_console.print(f"[yellow]Warning:[/yellow] {escape(_unconfirmed_message(name))}")

    selected: list[tuple[str, Callable[..., list[str] | None]]] = []
    if check_db:
        selected.append(("database", probe_database))
    if check_llm:
        selected.append(("llm", probe_llm))
    if check_memory:
        selected.append(("memory", probe_memory))
    if check_auth:
        selected.append(("auth", probe_auth))

    for label, probe in selected:
        try:
            warnings = probe(cfg)
        except PreflightError as e:
            err_console.print(f"[red]Preflight failed:[/red] {escape(str(e))}")
            raise typer.Exit(code=2) from e
        for warning in warnings or []:
            err_console.print(f"[yellow]Warning:[/yellow] {escape(warning)}")
        console.print(f"  [green]{label} OK[/green]")

    # Exit-code contract: 0 = OK, 1 = parses but would fail to start (api_key
    # unset), 2 = parse/schema error (raised above). Probes run before this so
    # --check-llm output is not suppressed by the early exit.
    if cfg.llm.api_key is None:
        err_console.print(
            f"[red]Would fail to start:[/red] {escape(API_KEY_MISSING_MESSAGE)}"
        )
        raise typer.Exit(code=1)


# ---------------------------------------------------------------------------
# `sqllens claude-desktop ...` sub-app
# ---------------------------------------------------------------------------

claude_desktop_app = typer.Typer(
    name="claude-desktop",
    help="Wire SQL Lens into Claude Desktop's MCP configuration.",
    no_args_is_help=True,
    add_completion=False,
)
app.add_typer(claude_desktop_app, name="claude-desktop")


@claude_desktop_app.command(name="install")
def claude_desktop_install(
    db: str = typer.Option(
        ...,
        "--db",
        "-d",
        help="SQLAlchemy DSN. Same form accepted by [database].url.",
    ),
    api_key: str | None = typer.Option(
        None,
        "--api-key",
        "-k",
        help="Anthropic API key. Defaults to $SQLLENS_LLM__API_KEY if set.",
    ),
    name: str | None = typer.Option(
        None,
        "--name",
        help="Display name and mcpServers key. Derived from the DSN by default.",
    ),
    model: str = typer.Option(
        "claude-opus-5-5",
        "--model",
        help="Anthropic model id used by the agent.",
    ),
    memory_dir: Path | None = typer.Option(
        None,
        "--memory-dir",
        help="ChromaDB persistence directory. Defaults to <working-dir>/chroma.",
    ),
    working_dir: Path | None = typer.Option(
        None,
        "--working-dir",
        help="Where sqllens.toml (and the .cmd launcher on Windows) are written.",
    ),
    config_path: Path | None = typer.Option(
        None,
        "--config-path",
        help="Override the detected claude_desktop_config.json location.",
    ),
    read_only: bool = typer.Option(
        True,
        "--read-only/--no-read-only",
        help="Enforce read-only SQL (recommended).",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Print the planned changes without writing anything.",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Overwrite an existing sqllens.toml / launcher with different content.",
    ),
) -> None:
    """Generate sqllens.toml, merge the server into Claude Desktop's MCP config."""
    from sqllens.installers.claude_desktop import (
        InstallError,
        format_install_result,
        resolve_options,
        run_install,
    )

    try:
        options = resolve_options(
            db_url=db,
            api_key=api_key,
            name=name,
            model=model,
            read_only=read_only,
            memory_dir=memory_dir,
            working_dir=working_dir,
            config_path=config_path,
            platform_name=sys.platform,
            env=os.environ,
        )
        result = run_install(options, dry_run=dry_run, force=force)
    except InstallError as exc:
        err_console.print(f"[red]Error:[/red] {escape(str(exc))}")
        raise typer.Exit(code=1) from exc
    except Exception as exc:
        # Friendly framing only; re-raising would dump a Python traceback right
        # after the framing line and contradict the "we've handled this" UX.
        # The chained exception is preserved on the typer.Exit via __cause__
        # for any future debug hook or test that inspects it.
        err_console.print(
            f"[red]Unexpected error:[/red] {type(exc).__name__}: {exc}\n"
            "This is likely a bug — please file an issue at "
            "https://github.com/The01Geek/sqllens/issues"
        )
        raise typer.Exit(code=2) from exc

    for line in format_install_result(result):
        console.print(line)


@app.command(name="import-memory")
def import_memory(
    path: Path = typer.Argument(..., help="Bundle file to import (JSON or CSV)."),
    config: Path | None = typer.Option(
        None, "--config", "-c", help="Path to sqllens.toml. Falls back to env / ./sqllens.toml."
    ),
    fmt: str = typer.Option("json", "--format", help="Bundle format (json or csv)."),
    clear: bool = typer.Option(
        False, "--clear", help="Wipe the collection before importing (prompts to confirm)."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Validate and report without writing anything."
    ),
    batch_size: int = typer.Option(
        100, "--batch-size", min=1, help="Writes issued before yielding."
    ),
) -> None:
    """Bulk-load a curated memory bundle into the configured store."""
    import asyncio

    from sqllens.config import Config
    from sqllens.memory import (
        MemoryStore,
        UnknownMemoryGroupsError,
        configured_groups,
        import_bundle,
    )
    from sqllens.memory.importer import unknown_groups
    from sqllens.memory.io import VALID_FORMATS, BundleFormatError, parse_csv, parse_json

    if fmt not in VALID_FORMATS:
        err_console.print(f"[red]Error:[/red] --format must be 'json' or 'csv' (got {escape(fmt)})")
        raise typer.Exit(code=1)
    try:
        cfg = Config.load(config)
    except Exception as e:
        err_console.print(f"[red]Config error:[/red] {escape(_format_config_error(e))}")
        raise typer.Exit(code=2) from e
    try:
        with path.open(encoding="utf-8", newline="") as source:
            text = source.read()
    except (OSError, UnicodeError) as e:
        err_console.print(f"[red]Error:[/red] cannot read {escape(str(path))}: {escape(str(e))}")
        raise typer.Exit(code=1) from e
    try:
        bundle = parse_csv(text) if fmt == "csv" else parse_json(text)
    except BundleFormatError as e:
        err_console.print(f"[red]Invalid bundle:[/red] {escape(str(e))}")
        raise typer.Exit(code=1) from e
    known_groups = configured_groups(cfg)
    # Before the --clear prompt and the store open, so a refused import touches nothing.
    unknown = unknown_groups(bundle, known_groups)
    if unknown:
        err_console.print(
            f"[red]Import refused:[/red] {escape(str(UnknownMemoryGroupsError(unknown)))}"
        )
        raise typer.Exit(code=1)

    if clear and not dry_run:
        typer.confirm(
            f"This wipes every memory in collection '{cfg.memory.collection}'. Continue?",
            abort=True,
        )

    try:
        store = MemoryStore(cfg)
    except Exception as e:
        err_console.print(
            f"[red]Memory store error ({type(e).__name__}):[/red] {escape(str(e))}\n"
            "If this is a storage issue: check the configured persist_dir is writable."
        )
        raise typer.Exit(code=1) from e
    try:
        report = asyncio.run(
            import_bundle(
                store,
                bundle,
                dry_run=dry_run,
                clear=clear,
                batch_size=batch_size,
                known_groups=known_groups,
            )
        )
    except Exception as e:
        # Store constructed OK, so a wipe (if --clear) already ran before the
        # failure — the collection may now be empty or partial.
        data_loss = (
            "The collection was wiped (--clear) and the import did not "
            "complete — memory may now be empty or partial.\n"
            if clear and not dry_run
            else ""
        )
        err_console.print(
            f"[red]Memory import error ({type(e).__name__}):[/red] {escape(str(e))}\n"
            f"{data_loss}"
            "If this is a download or storage issue: the embedding model (~80 MB) "
            "downloads from chroma-onnx-models.s3.amazonaws.com into "
            "~/.cache/chroma/onnx_models the first time the store embeds text; "
            "check network access to that host and that the configured "
            "persist_dir is writable."
        )
        raise typer.Exit(code=1) from e

    prefix = "[yellow](dry-run)[/yellow] " if dry_run else ""
    console.print(
        f"{prefix}saved={report.saved} "
        f"updated={report.updated} "
        f"skipped_duplicate={report.skipped_duplicate} "
        f"errors={len(report.errors)}"
    )
    for err in report.errors:
        err_console.print(
            f"  [red]{escape(err.kind)}[{err.index}]:[/red] {escape(err.message)}"
        )
    if report.errors:
        raise typer.Exit(code=1)


@app.command(name="verify-memory")
def verify_memory(
    path: Path = typer.Argument(..., help="Golden file (JSON or CSV) of question -> expected SQL."),
    config: Path | None = typer.Option(
        None, "--config", "-c", help="Path to sqllens.toml. Falls back to env / ./sqllens.toml."
    ),
    fmt: str = typer.Option("json", "--format", help="Golden-file format (json or csv)."),
    fail_under: float | None = typer.Option(
        None,
        "--fail-under",
        min=0.0,
        max=100.0,
        help=(
            "PASS-rate percentage tolerance (0-100). When set, the command exits "
            "0 only if at least one case PASSes and PASS rate >= this threshold. Without it, "
            "any non-PASS case exits non-zero. Use this when occasional CHANGED "
            "noise from LLM non-determinism is expected."
        ),
    ),
    rule_set: str | None = typer.Option(
        None,
        "--rule-set",
        help=(
            "Rule set every case runs under. Used only with a \\[rule_sets] file, "
            "where it is required."
        ),
    ),
    account: str | None = typer.Option(
        None,
        "--account",
        help=(
            "Account ID every case runs under. Used only with a \\[rule_sets] file; "
            "may be omitted when the file binds exactly one account, which is then used."
        ),
    ),
    user: str | None = typer.Option(
        None,
        "--user",
        help=(
            "User ID every case runs under; row rules filter each case's rows for "
            "this user. Used only with a \\[rule_sets] file, where it is required."
        ),
    ),
) -> None:
    """Verify the agent still produces expected SQL for a curated golden set.

    Runs each ``(question, expected_sql)`` pair through the live agent and
    classifies the result as PASS, CHANGED, or ERROR by normalised-SQL
    comparison against the configured database dialect. CHANGED means the
    agent's SQL changed and needs review — normalised-SQL comparison cannot
    prove semantic equivalence, so a different-but-correct query (different
    JOIN order, ``IN`` vs ``EXISTS``) registers as CHANGED, not PASS.

    Each case is a full live agent run: typically several billed LLM
    requests, plus the queries the agent runs against the configured
    database. The run disables memory saving and retrieval-counter updates.

    With a \\[rule_sets] file, every case runs under the rule set, account and
    user given by --rule-set, --account and --user, as a query_database
    request with that identity would. The identity and the rule-set catalog
    are checked before the first case; a refusal exits 1.

    Exits non-zero on any non-PASS case (or, with ``--fail-under``, when the
    PASS rate is below the threshold). Empty and all-non-PASS runs always
    exit non-zero, including with ``--fail-under 0``.
    """
    import asyncio

    from sqllens.config import Config
    from sqllens.eval import VerificationIdentityError, load_golden, run_verification
    from sqllens.memory.io import VALID_FORMATS, BundleFormatError

    try:
        cfg = Config.load(config)
    except Exception as e:
        err_console.print(f"[red]Config error:[/red] {escape(_format_config_error(e))}")
        raise typer.Exit(code=2) from e
    if fmt not in VALID_FORMATS:
        err_console.print(f"[red]Error:[/red] --format must be 'json' or 'csv' (got {escape(fmt)})")
        raise typer.Exit(code=1)
    if cfg.llm.api_key is None:
        err_console.print(f"[red]Config error:[/red] {escape(API_KEY_MISSING_MESSAGE)}")
        raise typer.Exit(code=2)
    try:
        with path.open(encoding="utf-8", newline="") as source:
            text = source.read()
    except (OSError, UnicodeError) as e:
        err_console.print(f"[red]Error:[/red] cannot read {escape(str(path))}: {escape(str(e))}")
        raise typer.Exit(code=1) from e
    try:
        cases = load_golden(text, fmt)
    except BundleFormatError as e:
        err_console.print(f"[red]Invalid golden file:[/red] {escape(str(e))}")
        raise typer.Exit(code=1) from e
    if not cases:
        # Empty golden set — per AGENTS.md "structured signal, never silent
        # success" — refuse to exit 0 on a vacuous run.
        err_console.print(
            "[red]Error:[/red] golden file is empty (no sql_pairs). "
            "There is nothing to verify."
        )
        raise typer.Exit(code=1)

    # Pass only the options given: stand-ins for run_verification (tests,
    # embedders) that predate the identity keywords must keep working.
    identity = {
        name: value
        for name, value in (("rule_set", rule_set), ("user_id", user), ("account_id", account))
        if value is not None
    }
    try:
        report = asyncio.run(run_verification(cfg, cases, **identity))
    except VerificationIdentityError as e:
        message = e.describe(
            {"rule_set": "--rule-set", "account_id": "--account", "user_id": "--user"}
        )
        err_console.print(f"[red]Error:[/red] {escape(message)}")
        raise typer.Exit(code=1) from e
    except Exception as e:
        err_console.print(
            f"[red]Verification run failed ({type(e).__name__}):[/red] {escape(str(e))}"
        )
        raise typer.Exit(code=1) from e

    _print_report(report)
    _exit_for_report(report, fail_under)


def _print_report(report: RunReport) -> None:
    """Render the per-case table, then the summary line plus non-PASS details."""
    from rich.table import Table

    from sqllens.eval import Status

    status_colour = {Status.PASS: "green", Status.CHANGED: "yellow", Status.ERROR: "red"}
    table = Table(title="verify-memory results", show_lines=False)
    table.add_column("#", justify="right", no_wrap=True)
    table.add_column("status", no_wrap=True)
    table.add_column("question", overflow="fold")
    for idx, case in enumerate(report.results, start=1):
        colour = status_colour.get(case.status, "white")
        table.add_row(
            str(idx),
            f"[{colour}]{case.status.value}[/{colour}]",
            escape(case.question),
        )
    console.print(table)
    console.print(
        f"PASS {report.passed} | CHANGED {report.changed} | ERROR {report.errored} "
        f"(total {report.total}, pass-rate {report.pass_rate * 100:.1f}%)"
    )
    # Per-case detail for every non-PASS row — operator needs the diff to
    # decide whether CHANGED is real regression or LLM noise.
    for idx, case in enumerate(report.results, start=1):
        if case.status is Status.PASS:
            continue
        console.print()
        console.print(f"[bold]Case {idx}:[/bold] {escape(case.question)}")
        console.print(f"  [bold]Expected SQL:[/bold] {escape(case.expected_sql)}")
        if case.actual_sql is not None:
            console.print(f"  [bold]Actual SQL:[/bold]   {escape(case.actual_sql)}")
        else:
            console.print("  [bold]Actual SQL:[/bold] (not available)")
        if case.error is not None:
            console.print(f"  [bold red]Error:[/bold red] {escape(case.error)}")


def _exit_for_report(report: RunReport, fail_under: float | None) -> None:
    """Apply the exit-code policy.

    Without ``--fail-under``: any non-PASS case exits non-zero — the strict
    interpretation, matching the issue's "regression guard" framing.

    With ``--fail-under``: exits 0 iff the PASS rate (in percent) is greater
    than or equal to the threshold, **and** at least one case PASSed. An
    all-non-PASS run (every case CHANGED or ERROR) always exits non-zero
    regardless of threshold — the AGENTS.md "structured signal, never silent
    success" rule overrides ``--fail-under 0``, which would otherwise score
    ``0% >= 0%`` as a green result on a fully-broken agent.
    """
    from decimal import Decimal

    from sqllens.eval import Status

    # Defence-in-depth symmetry: ``verify_memory`` already refuses an empty
    # golden file upstream, but ``_exit_for_report`` is the canonical exit
    # policy and must remain self-sufficient — if a future caller bypassed
    # the upstream guard, ``all([])`` would vacuously return success.
    if report.total == 0:
        err_console.print(
            "[red]Refusing to exit 0:[/red] verification produced zero cases."
        )
        raise typer.Exit(code=1)
    if fail_under is None:
        if all(r.status is Status.PASS for r in report.results):
            return
        err_console.print(
            "[red]Verification failed:[/red] one or more cases did not PASS. "
            "See the per-case details."
        )
        raise typer.Exit(code=1)
    if report.passed == 0:
        err_console.print(
            "[red]Refusing to exit 0:[/red] no case PASSed. "
            "All-non-PASS runs always fail regardless of --fail-under."
        )
        raise typer.Exit(code=1)
    threshold = Decimal(str(fail_under))
    pct = report.pass_rate * 100
    if threshold.is_finite() and report.passed * 100 >= threshold * report.total:
        return
    err_console.print(
        f"[red]Pass rate {pct:.1f}% below threshold {fail_under:.1f}%.[/red]"
    )
    raise typer.Exit(code=1)


@app.command(name="export-memory")
def export_memory(
    path: Path = typer.Argument(..., help="Destination file for the exported bundle."),
    config: Path | None = typer.Option(
        None, "--config", "-c", help="Path to sqllens.toml. Falls back to env / ./sqllens.toml."
    ),
    fmt: str = typer.Option("json", "--format", help="Bundle format."),
) -> None:
    """Export the configured memory store to a bundle file."""
    from sqllens.config import Config
    from sqllens.memory import MemoryCorruptionError, MemoryStore, export_bundle
    from sqllens.memory.io import VALID_FORMATS

    if fmt not in VALID_FORMATS:
        err_console.print(f"[red]Error:[/red] --format must be 'json' or 'csv' (got {escape(fmt)})")
        raise typer.Exit(code=1)
    try:
        cfg = Config.load(config)
    except Exception as e:
        err_console.print(f"[red]Config error:[/red] {escape(_format_config_error(e))}")
        raise typer.Exit(code=2) from e

    try:
        store = MemoryStore(cfg)
        result = export_bundle(store, fmt)
    except MemoryCorruptionError as e:
        # Refuse to write a destroyed/near-empty backup as if it succeeded —
        # the documented "export before --clear" path makes a false success
        # here a permanent data-loss trap.
        err_console.print(
            f"[red]Refusing to export:[/red] {escape(str(e))}\n"
            "No file was written. Investigate the store before relying on a "
            "backup."
        )
        raise typer.Exit(code=1) from e
    except Exception as e:
        err_console.print(
            f"[red]Memory store error ({type(e).__name__}):[/red] {escape(str(e))}\n"
            "If this is a storage issue: check the configured persist_dir is readable."
        )
        raise typer.Exit(code=1) from e
    try:
        path.write_text(result.text, encoding="utf-8")
    except OSError as e:
        err_console.print(f"[red]Error:[/red] cannot write {escape(str(path))}: {escape(str(e))}")
        raise typer.Exit(code=1) from e
    for warning in result.warnings:
        err_console.print(f"[yellow]Warning:[/yellow] {escape(warning)}")
    console.print(f"[green]Wrote {escape(str(path))}[/green]")


_SAMPLE_CONFIG = """\
# SQL Lens configuration. See https://github.com/The01Geek/sqllens for docs.

[database]
url = "mysql+pymysql://user:password@127.0.0.1:3306/database"
name = "primary"
read_only = true

[llm]
provider = "anthropic"
api_key = "sk-ant-..."   # or set SQLLENS_LLM__API_KEY env var
model = "claude-opus-5-5"
# effort = "high"        # low | medium | high | xhigh | max; unset uses the model default

[memory]
persist_dir = "./chroma"
collection = "sqllens"
similarity_threshold = 0.7
# allow_import = false   # set true to expose the import_memory MCP tool
                         # (memory-poisoning risk — trusted operators only).
                         # The import-memory / export-memory CLI commands work
                         # regardless of this flag.

[agent]
# show_details = false   # set true to append the generated SQL to query
                         # answers. OFF by default: exposing the SQL to MCP
                         # clients can leak schema details and query logic.
# show_conversation_footer = true   # set false to keep the conversation id
                         # out of query_database text (answer footer and
                         # error-message tail); hosts then read it from
                         # _meta["sqllens/conversation"]. Env override:
                         # SQLLENS_AGENT__SHOW_CONVERSATION_FOOTER.
# return_executed_sql = false   # set true to return the exact SQL sent to
                         # MySQL, access-rule filters included, in
                         # _meta["sqllens/executed_sql"]. OFF by default:
                         # every client that can call query_database gets
                         # it, so the host must keep it from end users. Env
                         # override: SQLLENS_AGENT__RETURN_EXECUTED_SQL.

[auth]
mode = "none"            # one of: none, bearer (jwt is not implemented yet)
# For mode = "bearer", set a strong random token. The validator enforces a
# 32-character floor; generate something well above it with:
#     openssl rand -hex 32          # 64 hex chars / 256 bits
# bearer_token = "..."   # or set SQLLENS_AUTH__BEARER_TOKEN env var

[server]
transport = "stdio"      # one of: stdio, http
host = "127.0.0.1"
port = 8765

# Row-Level Security (optional). Each [[rls]] block injects a WHERE predicate
# into every query that references `table`, including occurrences inside
# subqueries, CTEs, and joins. The predicate is AND-combined with whatever
# SQL the agent generated; a query that cannot be safely rewritten is blocked,
# never run unfiltered. Operators: = != < <= > >= in.
#
# Static value — same filter for every request (works on stdio and http):
# [[rls]]
# table = "orders"
# column = "region"
# operator = "="
# value = "us-east"
#
# Dynamic value — resolved per request from caller-supplied MCP metadata.
# A missing or suspicious value blocks the query. The embedding application
# is the source of truth for identity — SQL Lens does not authenticate it.
# [[rls]]
# table = "orders"
# column = "tenant_id"
# operator = "="
# value_from_metadata = "tenant_id"
"""


if __name__ == "__main__":
    app()
