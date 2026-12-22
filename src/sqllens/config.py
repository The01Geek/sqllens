# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""Configuration model for SQL Lens.

Resolution order (highest priority first):
1. ``SQLLENS_*`` environment variables (nested fields use ``__`` delimiter,
   e.g. ``SQLLENS_LLM__API_KEY``).
2. ``sqllens.toml`` — path picked from (a) the ``--config`` CLI flag, (b) the
   ``SQLLENS_CONFIG`` env var, or (c) ``./sqllens.toml`` if present.
3. Field defaults defined here.

Env vars taking priority over TOML matches what containerized deploys expect:
TOML provides committed defaults; env vars provide per-deployment overrides
and secrets.
"""

from __future__ import annotations

import contextvars
import datetime
import logging
import os
import re
import shlex
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SecretStr,
    field_validator,
    model_validator,
)

if TYPE_CHECKING:
    from sqllens.rule_sets import LoadedRuleSets
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

logger = logging.getLogger(__name__)

# Sub-section models are BaseModel, not BaseSettings: a nested BaseSettings would
# spin up its own unprefixed env_settings source and silently consume bare env
# vars (MODE, HOST, URL, ...) that happen to match its field names. The parent
# Config is the only env-aware layer and resolves nested fields via the
# SQLLENS_<SECTION>__<FIELD> spelling.


# Must stay fixed text, never built from the URL: the CLI prints each
# validation error's message, and a database URL can carry a password.
UNSUPPORTED_DATABASE_URL_MESSAGE = (
    "unsupported database URL scheme; use a mysql:// or mysql+pymysql:// URL (MySQL 8.0+)"
)


def is_supported_database_url(value: str) -> bool:
    """True if ``value``'s URL scheme, ignoring case, is ``mysql`` or starts with ``mysql+``.

    The rule ``DatabaseConfig.url`` applies at load. A value with no ``://``
    has no scheme and is not supported.
    """
    if "://" not in value:
        return False
    scheme = value.split("://", 1)[0].lower()
    return scheme == "mysql" or scheme.startswith("mysql+")


class DatabaseConfig(BaseModel):
    """Single-database connection settings."""

    url: str = Field(
        ...,
        description=(
            "SQLAlchemy-style DSN whose scheme is mysql or starts with mysql+, e.g. "
            "mysql+pymysql://u:p@h:3306/db. Any other scheme, or a value with no "
            "'://', is refused at load."
        ),
    )
    name: str = Field(default="primary", description="Display name shown via list_data_sources")
    read_only: bool = Field(default=True, description="Reject non-SELECT statements via SQL parser")
    refuse_whole_row_selects: bool = Field(
        default=True,
        description=(
            "Refuse, before it runs, SQL whose SELECT * or alias.* expands a table or "
            "view, so the agent selects only the columns a question needs. COUNT(*), "
            "a * inside EXISTS, and a * over a CTE, derived table or system catalog "
            "are allowed."
        ),
    )
    statement_timeout_ms: int = Field(
        default=30_000,
        ge=0,
        # 24h ceiling rejects values so large they almost certainly reflect a
        # unit-confusion typo (microseconds passed as ms, an epoch timestamp
        # pasted in, etc.). Sub-second typos in the other direction
        # (seconds-meant-as-ms producing too-short timeouts) are not catchable
        # mechanically and stay the operator's responsibility.
        le=24 * 60 * 60 * 1000,
        description=(
            "Server-side statement timeout in milliseconds. Applied via "
            "SET SESSION MAX_EXECUTION_TIME (MySQL). 0 disables. "
            "Upper bound is 24h (86_400_000) to catch unit-confusion typos."
        ),
    )
    max_rows: int = Field(
        default=10_000,
        ge=1,
        le=1_000_000,
        description=(
            "Hard ceiling on rows materialised per query. Runners stream via fetchmany "
            "and stop at max_rows; the agent is told the result was truncated so it can "
            "re-issue a narrower query."
        ),
    )

    @field_validator("url")
    @classmethod
    def _supported_url_scheme(cls, value: str) -> str:
        if is_supported_database_url(value):
            return value
        raise ValueError(UNSUPPORTED_DATABASE_URL_MESSAGE)

    @property
    def dialect(self) -> str:
        """SQLAlchemy URL scheme with any ``+driver`` suffix stripped.

        ``mysql+pymysql://...`` → ``mysql``.
        """
        scheme = self.url.split("://", 1)[0]
        return scheme.split("+", 1)[0]


# Must equal sqllens.agent.core.llm.models.EffortLevel (pinned by a unit test);
# not imported so config loading stays free of the agent package.
EffortLevel = Literal["low", "medium", "high", "xhigh", "max"]

TEMPERATURE_REMOVED_MESSAGE = (
    "llm.temperature is no longer accepted: the Anthropic API and SDK SQL Lens "
    "uses reject a sampling temperature. Remove `temperature` from the [llm] "
    "section (and unset SQLLENS_LLM__TEMPERATURE)."
)


class LLMConfig(BaseModel):
    """LLM provider settings. v1: Anthropic only."""

    provider: Literal["anthropic"] = "anthropic"
    # Enforced at serve-time, not load-time, so ``validate`` can lint without secrets.
    # Every CLI-launched transport (stdio and HTTP) goes through ``cli.serve``,
    # which exits 2 with ``API_KEY_MISSING_MESSAGE`` before ``run`` is reached.
    # ``agent.factory.build_agent`` is a second-layer guard for programmatic
    # embedders and tests that bypass the CLI entirely; it raises ``ValueError``
    # with the same message.
    api_key: SecretStr | None = Field(default=None, description="Anthropic API key")
    model: str = Field(default="claude-opus-5-5", description="Anthropic model id")
    # Output-token cap for every agent LLM call. The framework fallback was 512,
    # which cuts off a tool call carrying a long SQL statement mid-arguments
    # (#247). Env override: SQLLENS_LLM__MAX_TOKENS.
    max_tokens: int = Field(
        default=8192,
        ge=1,
        le=128_000,
        description=(
            "Maximum output tokens per agent LLM call. Too low truncates long SQL "
            "tool calls; the model's own output limit still applies."
        ),
    )
    effort: EffortLevel | None = Field(
        default=None,
        description=(
            "Anthropic effort level (output_config.effort) sent on every agent LLM "
            "call; unset sends none and the model uses its default."
        ),
    )

    # Do not drop this guard: LLMConfig ignores unknown keys, so without it a
    # leftover `temperature` would load silently and have no effect.
    @model_validator(mode="before")
    @classmethod
    def _reject_temperature(cls, data: Any) -> Any:
        if isinstance(data, dict) and "temperature" in data:
            raise ValueError(TEMPERATURE_REMOVED_MESSAGE)
        return data


_DEFAULT_SIMILARITY_THRESHOLD = 0.7


class MemoryConfig(BaseModel):
    """Vector memory (ChromaDB) settings."""

    persist_dir: Path = Field(
        default=Path("./chroma"),
        description="Local filesystem directory for ChromaDB persistence",
    )
    collection: str = Field(default="sqllens", description="ChromaDB collection name")
    similarity_threshold: float = Field(
        default=_DEFAULT_SIMILARITY_THRESHOLD,
        ge=0.0,
        le=1.0,
        description="Minimum cosine similarity for memory hits",
    )
    context_similarity_threshold: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description=(
            "Opt-in floor for system-prompt context injection only. Unset (the "
            "default) keeps the context tier off. When set below the effective "
            "similarity_threshold, text memories and saved question->SQL pairs "
            "scoring at or above it are injected as related context."
        ),
    )
    save_queries: bool = Field(
        default=False,
        description=(
            "Expose the save_question_tool_args agent tool, which lets the agent "
            "persist successful question -> SQL pairs into vector memory. OFF by "
            "default: when disabled the tool is not registered and the system "
            "prompt drops its save guidance. Reading saved "
            "memory (search_saved_correct_tool_uses) is unaffected."
        ),
    )
    save_text_memories: bool = Field(
        default=False,
        description=(
            "Expose the save_text_memory agent tool, which lets the agent "
            "persist free-form notes (schema vocabulary, semantic hints) into "
            "vector memory. OFF by default. When "
            "disabled the tool is not registered and the default system prompt "
            "drops its TEXT MEMORY section automatically. Notes already stored "
            "— including curated imports — are untouched, and the context "
            "enhancer still injects the ones matching a question. A blank "
            "value (an empty or whitespace-only environment variable or TOML "
            "string) reads as OFF."
        ),
    )
    allow_import: bool = Field(
        default=False,
        description=(
            "Expose the import_memory MCP tool. OFF by default: a remote client "
            "that can write memory can poison future SQL generation. Enable only "
            "for trusted operators. Calls require auth.mode='bearer' or an "
            "explicit auth.insecure=true acknowledgement on a closed network. "
            "The CLI import/export commands are unaffected."
        ),
    )
    allow_admin_tools: bool = Field(
        default=False,
        description=(
            "Expose the memory-administration MCP tools (list_memories, "
            "get_memory, delete_memory, clear_memories, add_memories, "
            "export_memories, get_memory_stats) for curating the training set. "
            "OFF by default: these enumerate and mutate the store. The "
            "destructive subset (delete_memory / clear_memories / add_memories) "
            "additionally refuses to run on an unauthenticated endpoint "
            "(auth.mode='none') unless auth.insecure acknowledges a closed "
            "network."
        ),
    )

    @field_validator("save_text_memories", mode="before")
    @classmethod
    def _blank_save_text_memories_is_off(cls, value: object) -> object:
        # Keep the blank test narrow — widening it to any unparseable string
        # would accept a typo like "ture" as OFF instead of failing config
        # validation, silently leaving note saving disabled for an operator
        # who asked for it.
        if isinstance(value, str) and not value.strip():
            return False
        return value


class ProfilesConfig(BaseModel):
    """Per-request named-profile settings.

    Named profiles overlay base ``Config`` knobs (``show_details``,
    ``max_tool_iterations``, ``max_rows``, ``similarity_threshold``) per request
    via the ``profile`` argument on ``query_database``. The profile data itself
    is **not** part of ``Config``
    — it lives in a JSON store under ``memory.persist_dir`` and is loaded by
    :mod:`sqllens.profiles`. This config section only carries the admin gate
    that opts a server into exposing the profile-admin MCP tools.
    """

    # extra="forbid" so a misspelled key under [profiles] (e.g.
    # ``allow_admintools``) fails loudly at load — via TOML or the
    # SQLLENS_PROFILES__ env path — instead of silently reverting to the
    # closed-by-default admin gate. Pydantic v2 does NOT cascade the top-level
    # Config(extra="forbid") into nested BaseModels, so each nested section
    # that wants strict admit-on-rename must set it itself.
    model_config = ConfigDict(extra="forbid")

    allow_admin_tools: bool = Field(
        default=False,
        description=(
            "Expose the profile-admin MCP tools (list_profiles, get_profile, "
            "upsert_profile, delete_profile) and the config-admin widget. OFF "
            "by default: these tools mutate the persisted profile store. "
            "Write paths additionally refuse to run on an unauthenticated "
            "endpoint (auth.mode='none') unless auth.insecure acknowledges a "
            "closed network — same gate the memory-admin tools use."
        ),
    )


class AccessRulesConfig(BaseModel):
    """The read-only access-rules admin surface (``get_access_rules`` and its widget)."""

    model_config = ConfigDict(extra="forbid")

    allow_admin_tools: bool = Field(
        default=False,
        description=(
            "Expose the read-only get_access_rules MCP tool and the access-rules "
            "widget, which list the loaded [[rls]] rules and rule sets. OFF by "
            "default: any caller that passes the server's authentication can read "
            "the listing, which reveals the schema and every role's scope. Turn it "
            "on only on an instance end users' assistants cannot reach."
        ),
    )


class ResultMaskingConfig(BaseModel):
    """Secret-column masking of query results; always on, see ``safety/masking.py``."""

    # extra="forbid": a misspelled key (e.g. ``unmasked_column``) must fail at
    # load rather than silently leave a false positive masked or a secret shown.
    model_config = ConfigDict(extra="forbid")

    extra_words: list[str] = Field(
        default_factory=list,
        description=(
            "Entries added to the built-in secret-word list. Each entry splits "
            "into words by the same rule as column labels."
        ),
    )
    unmasked_columns: list[str] = Field(
        default_factory=list,
        description=(
            "Exact result column labels, compared without regard to case, that "
            "are never masked."
        ),
    )
    unmasked_words: list[str] = Field(
        default_factory=list,
        description=(
            "Built-in entries to stop applying. Only token, hash, salt, pin, otp, "
            "totp and mfa may be removed; every other built-in entry stays in force."
        ),
    )

    @field_validator("extra_words", "unmasked_columns")
    @classmethod
    def _entries_have_words(cls, value: list[str]) -> list[str]:
        from sqllens.safety.masking import entry_words

        for entry in value:
            entry_words(entry)
        return value

    @field_validator("unmasked_words")
    @classmethod
    def _entries_are_removable(cls, value: list[str]) -> list[str]:
        from sqllens.safety.masking import removable_entry_words

        for entry in value:
            removable_entry_words(entry)
        return value


class AuthConfig(BaseModel):
    """Authentication mode."""

    # "jwt" stays in the Literal for schema stability and the JwtAuthenticator
    # scaffold, but _reject_unimplemented_jwt rejects it at load — use none|bearer.
    mode: Literal["none", "bearer", "jwt"] = "none"
    bearer_token: SecretStr | None = Field(default=None, description="Required when mode=bearer")
    # Opt-out for the cli.serve loopback guard: closed-network deployments
    # (private VPC, k8s ClusterIP, host-only Docker network) can set
    # SQLLENS_AUTH__INSECURE=1 to acknowledge that mode=none on a non-loopback
    # host is intentional. The CLI guard refuses to start otherwise.
    insecure: bool = Field(
        default=False,
        description=(
            "Acknowledge mode=none on a non-loopback host "
            "(closed-network deployments only)"
        ),
    )
    # JWT fields land in Phase 4 — placeholder so config schema is stable.
    jwt_jwks_url: str | None = None
    jwt_issuer: str | None = None
    jwt_audience: str | None = None

    # Pydantic runs mode="after" validators in definition order; jwt rejection
    # is defined first so a jwt config gets JWT_NOT_IMPLEMENTED_MESSAGE rather
    # than the misleading "bearer_token set with non-bearer mode" message from
    # _token_only_with_bearer_mode.
    @model_validator(mode="after")
    def _reject_unimplemented_jwt(self) -> AuthConfig:
        # mode='jwt' parses against the Literal but JWT only raises at request
        # time, so without this guard `validate` prints Config OK against a
        # server that 401s every request.
        if self.mode == "jwt":
            raise ValueError(JWT_NOT_IMPLEMENTED_MESSAGE)
        return self

    @model_validator(mode="after")
    def _bearer_requires_token(self) -> AuthConfig:
        # mode='bearer' with an unusable token (None, empty, or whitespace-only
        # — a footgun from shell env vars like ``SQLLENS_AUTH__BEARER_TOKEN=``)
        # would otherwise load cleanly and fail every request at auth time with
        # no startup signal. Length is measured post-strip to match what
        # BearerTokenAuthenticator stores and _extract_bearer compares against.
        if self.mode != "bearer":
            return self
        token = (
            "" if self.bearer_token is None
            else self.bearer_token.get_secret_value().strip()
        )
        if not token:
            raise ValueError(BEARER_TOKEN_MISSING_MESSAGE)
        if len(token) < MIN_BEARER_TOKEN_LENGTH:
            raise ValueError(BEARER_TOKEN_TOO_SHORT_MESSAGE)
        return self

    @model_validator(mode="after")
    def _token_only_with_bearer_mode(self) -> AuthConfig:
        # Inverse of _bearer_requires_token: reject a stored bearer_token when the
        # mode isn't "bearer". The token sits unused under any other mode; the most
        # dangerous case is mode='none', where the active authenticator is
        # NoOpAuthenticator and the server runs completely unauthenticated despite
        # the operator believing bearer auth is enabled. mode='jwt' is a milder but
        # still confusing variant — JWT is active while the stale bearer token
        # implies the wrong credential will authorize. Loud config-load failure
        # beats silent misconfiguration in either case.
        if self.mode != "bearer" and self.bearer_token is not None:
            raise ValueError(
                "auth.bearer_token is set but auth.mode is "
                f"{self.mode!r}. Either set auth.mode='bearer' to use it, "
                "or remove bearer_token / unset SQLLENS_AUTH__BEARER_TOKEN."
            )
        return self


class ServerConfig(BaseModel):
    """Transport + bind settings."""

    transport: Literal["stdio", "http"] = "stdio"
    host: str = "127.0.0.1"
    port: int = 8765
    # Field + validation only; uvicorn / logging wiring lands in a later issue.
    # Domain deliberately includes uvicorn's "trace"; AuditConfig.log_level
    # below is the narrower stdlib-logging domain (no "trace"). The future
    # wiring must not conflate the two — they map to different sinks.
    log_level: Literal["critical", "error", "warning", "info", "debug", "trace"] = "info"


class AuditConfig(BaseModel):
    """Audit-logging surface. The agent factory consumes this in a later issue.

    Mirrors what the future factory needs to construct/configure a
    ``LoggingAuditLogger``: ``log_level`` is a friendly string the factory will
    translate to a Python ``logging`` level int for
    ``LoggingAuditLogger(log_level=...)``. ``include_response_text`` maps to
    the ``include_full_text`` per-call argument of
    ``AuditLogger.log_ai_response``; ``sanitize_parameters`` maps to the
    ``sanitize_parameters`` per-call argument of
    ``AuditLogger.log_tool_invocation`` (per-call arguments, not constructor
    parameters). ``enabled`` is the master gate: when False (the default) the
    factory builds no audit logger and the other three fields are inert. No
    factory wiring lands here — this issue defines the surface only.
    """

    # extra="forbid" so a misspelled key inside [agent.audit] (e.g.
    # `sanitize_paramters`) fails loudly at load — via TOML *or* the
    # SQLLENS_AGENT__AUDIT__ env path — instead of silently reverting to the
    # privacy-safe default. This is an audit/privacy surface, so a silent
    # revert is the worst outcome. The top-level Config(extra="forbid") only
    # guards top-level keys, not nested tables, hence the per-model setting.
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    log_level: Literal["critical", "error", "warning", "info", "debug"] = "info"
    include_response_text: bool = False
    sanitize_parameters: bool = True


#: Upper bound on ``agent.standing_instructions``, counted after surrounding
#: whitespace is stripped. The text rides in the system prompt of every LLM
#: call, so the cap keeps a pasted document from inflating each request.
MAX_STANDING_INSTRUCTIONS_CHARS = 10_000

#: The lines that fence ``agent.standing_instructions`` in the system prompt.
#: The text may not contain either one on a line of its own.
STANDING_INSTRUCTIONS_BEGIN = "--- BEGIN DEPLOYMENT INSTRUCTIONS ---"
STANDING_INSTRUCTIONS_END = "--- END DEPLOYMENT INSTRUCTIONS ---"
STANDING_INSTRUCTIONS_DELIMITERS = (STANDING_INSTRUCTIONS_BEGIN, STANDING_INSTRUCTIONS_END)


#: ``[agent]`` keys removed in earlier releases. The section rejects unknown
#: keys, but these are accepted and dropped because their removal notes said so.
_RETIRED_AGENT_KEYS = frozenset({"show_memory_details", "show_sql"})


class AgentRuntimeConfig(BaseModel):
    """Agent runtime knobs exposed to deployers.

    Only fields that operators legitimately tune per deployment live here;
    the rest of the framework's ``AgentConfig`` keeps its built-in defaults.
    """

    # The top-level Config's extra="forbid" does not reach nested models, so a
    # misspelt [agent] key (e.g. ``standing_instruction``) would otherwise be
    # dropped silently and its rule would never reach a request.
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _drop_retired_keys(cls, data: Any) -> Any:
        # Keys removed in earlier releases whose release notes promised they
        # would be ignored. Strictness must not turn them into a start-up
        # failure, so they are dropped here with a warning instead.
        if isinstance(data, dict):
            retired = [key for key in _RETIRED_AGENT_KEYS if key in data]
            if retired:
                data = {k: v for k, v in data.items() if k not in _RETIRED_AGENT_KEYS}
                for key in sorted(retired):
                    logger.warning(
                        "agent.%s was removed and is ignored; remove it from "
                        "your configuration.",
                        key,
                    )
        return data

    # Default raised from the framework's 10 — real-world schema exploration
    # (catalog lookups + memory searches + final query) routinely needs more
    # than 10 tool calls on untrained databases. Upper bound caps runaway loops.
    max_tool_iterations: int = Field(default=20, ge=1, le=100)
    # When true, query_database surfaces the SQL the agent wrote alongside
    # the answer: as structured data in the result _meta and as a fenced
    # ```sql block in the Markdown text (labelled the query as written under a
    # rule-set file or [[rls]] rules). Env override: SQLLENS_AGENT__SHOW_DETAILS.
    show_details: bool = Field(
        default=False,
        description=(
            "Append the SQL the agent wrote to query answers (with a rule-set file "
            "or [[rls]] rules, labelled as the query as written, since access rules "
            "change it before it runs). OFF by default: exposing "
            "the generated SQL to MCP clients can leak schema details and query "
            "logic. Enable only for trusted, debugging-oriented deployments."
        ),
    )
    # Hard cap on the in-process LRU conversation store that backs multi-turn
    # conversations (see sqllens.conversation_store). Once exceeded, the
    # least-recently-used conversation is evicted so a long-running server does
    # not leak conversations. Conversations are ephemeral and never persisted to
    # disk — they are dropped on restart. Env override: SQLLENS_AGENT__MAX_CONVERSATIONS.
    max_conversations: int = Field(default=1000, ge=1, le=1_000_000)
    # Deployment rules the default system prompt carries on every request, in a
    # delimited section after the generic rules (see DefaultSystemPromptBuilder).
    # Env override: SQLLENS_AGENT__STANDING_INSTRUCTIONS.
    standing_instructions: str | None = Field(
        default=None,
        description=(
            "Standing instructions from the deployment's operator, added to the "
            "agent's system prompt on every request. Unset, empty or whitespace "
            f"only adds nothing. At most {MAX_STANDING_INSTRUCTIONS_CHARS} characters "
            "after surrounding whitespace is removed."
        ),
    )
    # Server-wide, not a per-request Profile knob. Env override:
    # SQLLENS_AGENT__SHOW_CONVERSATION_FOOTER.
    show_conversation_footer: bool = Field(
        default=True,
        description=(
            "Write the conversation id into query_database text: the footer on "
            "answers and the 'Conversation ID: <id>' line ending agent-run error "
            "messages. Set false to return the id only in "
            "_meta['sqllens/conversation']."
        ),
    )
    # Server-wide, not a per-request Profile knob: a caller picks its profile,
    # so a Profile field would let any caller turn this on. Env override:
    # SQLLENS_AGENT__RETURN_EXECUTED_SQL.
    return_executed_sql: bool = Field(
        default=False,
        description=(
            "Return the exact SQL handed to the MySQL driver, after access rules "
            "rewrote it, in _meta['sqllens/executed_sql'] of query_database "
            "results. OFF by default: every client that can call query_database "
            "receives it, and it can contain user IDs, row filters and "
            "request-metadata values. The host must keep it from end users."
        ),
    )
    audit: AuditConfig = Field(default_factory=lambda: AuditConfig())

    @field_validator("standing_instructions")
    @classmethod
    def _normalize_standing_instructions(cls, value: str | None) -> str | None:
        # Blank text means "no instructions", so an empty env override restores
        # the unconfigured prompt exactly rather than adding an empty section.
        if value is None:
            return None
        text = value.strip()
        if not text:
            return None
        if len(text) > MAX_STANDING_INSTRUCTIONS_CHARS:
            raise ValueError(
                f"agent.standing_instructions is {len(text)} characters; the limit is "
                f"{MAX_STANDING_INSTRUCTIONS_CHARS}. Every request sends it to the model, "
                "so keep it to the rules that must hold on every question."
            )
        for line in text.splitlines():
            if line.strip() in STANDING_INSTRUCTIONS_DELIMITERS:
                raise ValueError(
                    f"agent.standing_instructions contains the line {line.strip()!r}; "
                    "SQL Lens wraps the text in that line itself, so it would end or "
                    "restart the instructions section early. Remove that line."
                )
        return text


# Strict identifier allowlist for RLS table/column names. A bare SQL identifier
# only: ASCII letter or underscore, then letters/digits/underscores. No dots
# (schema-qualified names are out of scope for v1), no quotes, no whitespace,
# no operators. This is the CWE-89/CWE-284 posture — request-influenced
# strings never reach the SQL text as identifiers; only names matching this
# pattern (validated at config load, never per request) are emitted, and
# values are always built as sqlglot literal nodes (see safety/rls.py).
_RLS_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Permitted comparison operators for an RLS predicate. Kept deliberately small:
# equality/inequality, the four ordered comparisons, and set membership. Each
# maps to a sqlglot expression class in safety/rls.py; adding an operator here
# without adding the mapping there fails closed (the rewrite raises and the
# fail-secure runner blocks the query).
_RLS_OPERATORS: frozenset[str] = frozenset({"=", "!=", "<", "<=", ">", ">=", "in"})

# Internal agent-control metadata keys that are stripped at the request
# boundary (tools/query_database.py) before being forwarded to the agent —
# untrusted caller metadata must not be able to steer internal agent control
# flow. The same set is also forbidden as ``value_from_metadata`` here so a
# typo cannot create a rule that resolves to a key that will always be
# stripped (which would silently block every query against the protected
# table). This constant is the canonical definition; tools/query_database.py
# imports it.
RESERVED_METADATA_KEYS: frozenset[str] = frozenset(
    {"starter_ui_request", "ui_features_available"}
)


RLS_BAD_IDENTIFIER_MESSAGE = (
    "rls rule {field}={value!r} is not a bare SQL identifier. Use only ASCII "
    "letters, digits, and underscores (must not start with a digit); "
    "schema-qualified or quoted names are not supported."
)


RLS_BAD_OPERATOR_MESSAGE = (
    "rls rule operator={value!r} is not supported. Allowed operators: "
    + ", ".join(sorted(_RLS_OPERATORS))
    + "."
)


RLS_VALUE_SOURCE_MESSAGE = (
    "rls rule for {table}.{column} must set exactly one of `value` (static) "
    "or `value_from_metadata` (resolved per request from caller-supplied MCP "
    "metadata); got {got}."
)


RLS_IN_REQUIRES_LIST_MESSAGE = (
    "rls rule for {table}.{column} uses operator 'in', so a static `value` "
    "must be a non-empty list."
)


RLS_METADATA_KEY_MESSAGE = (
    "rls rule for {table}.{column}: value_from_metadata={value!r} is not a "
    "valid metadata key. Use only ASCII letters, digits, and underscores "
    "(must not start with a digit)."
)


RLS_RESERVED_METADATA_KEY_MESSAGE = (
    "rls rule for {table}.{column}: value_from_metadata={value!r} is a "
    "reserved internal agent-control key and cannot be used. Reserved keys: "
    + ", ".join(sorted(RESERVED_METADATA_KEYS))
    + "."
)


class RlsRule(BaseModel):
    """One row-level-security predicate to inject into generated SQL.

    Each rule says: every base-table reference to ``table`` (in any SELECT
    scope — subquery, CTE body, join) gets an extra ``WHERE`` predicate
    ``table.column <operator> <value>``, AND-combined with whatever the agent
    already generated. ``value`` is a fixed literal; ``value_from_metadata``
    instead names a key resolved per request from the caller-supplied MCP
    metadata. Exactly one of the two must be set.

    Enforcement and fail-secure behaviour live in ``safety/rls.py`` /
    ``RlsGuardRunner``; this model only validates that a rule is well-formed
    at config-load time so ``sqllens validate`` rejects a typo instead of the
    query failing later.
    """

    # extra="forbid": a misspelled key inside a [[rls]] table (e.g. `colum`)
    # must fail loudly at load, not silently drop the predicate — a dropped
    # RLS predicate is an unfiltered query, the exact failure this feature
    # exists to prevent. frozen=True: the validated invariants (XOR of
    # value/value_from_metadata, operator allowlist) must hold for the rule's
    # lifetime, not just at construction — a security-config object should not
    # be mutable into an invalid state after load. The validator's operator
    # normalization uses object.__setattr__, which bypasses pydantic's frozen
    # check entirely; it runs inside the mode="after" validator so the rule is
    # already canonical before any caller sees it.
    model_config = ConfigDict(extra="forbid", frozen=True)

    table: str = Field(description="Base table the predicate applies to")
    column: str = Field(description="Column on `table` the predicate compares")
    operator: str = Field(
        default="=",
        description="Comparison operator: one of = != < <= > >= in",
    )
    value: str | int | float | bool | list[str | int | float | bool] | None = Field(
        default=None,
        description="Static predicate value. Mutually exclusive with value_from_metadata.",
    )
    value_from_metadata: str | None = Field(
        default=None,
        description=(
            "Resolve the predicate value per request from this caller-supplied "
            "MCP metadata key. Mutually exclusive with value."
        ),
    )

    @model_validator(mode="after")
    def _validate(self) -> RlsRule:
        for field in ("table", "column"):
            name = getattr(self, field)
            if not _RLS_IDENTIFIER_RE.match(name):
                raise ValueError(
                    RLS_BAD_IDENTIFIER_MESSAGE.format(field=field, value=name)
                )
        op = self.operator.strip().lower()
        if op not in _RLS_OPERATORS:
            raise ValueError(RLS_BAD_OPERATOR_MESSAGE.format(value=self.operator))
        # Normalize so downstream consumers see the canonical lower-case form.
        object.__setattr__(self, "operator", op)

        has_static = self.value is not None
        has_dynamic = self.value_from_metadata is not None
        if has_static == has_dynamic:
            got = "both" if has_static and has_dynamic else "neither"
            raise ValueError(
                RLS_VALUE_SOURCE_MESSAGE.format(
                    table=self.table, column=self.column, got=got
                )
            )
        if has_dynamic and not _RLS_IDENTIFIER_RE.match(
            self.value_from_metadata or ""
        ):
            raise ValueError(
                RLS_METADATA_KEY_MESSAGE.format(
                    table=self.table,
                    column=self.column,
                    value=self.value_from_metadata,
                )
            )
        if has_dynamic and self.value_from_metadata in RESERVED_METADATA_KEYS:
            raise ValueError(
                RLS_RESERVED_METADATA_KEY_MESSAGE.format(
                    table=self.table,
                    column=self.column,
                    value=self.value_from_metadata,
                )
            )
        if op == "in" and has_static and not (
            isinstance(self.value, list) and len(self.value) > 0
        ):
            raise ValueError(
                RLS_IN_REQUIRES_LIST_MESSAGE.format(
                    table=self.table, column=self.column
                )
            )
        return self


class RuleSetsConfig(BaseModel):
    """Per-role rule sets: the version-1 rule-set file to load, if any.

    With ``file`` unset, nothing about rule sets applies. With it set, the file
    is read and validated whenever config loads (see :mod:`sqllens.rule_sets`),
    and every ``query_database`` request must select one of its sets.
    """

    model_config = ConfigDict(extra="forbid")

    file: Path | None = Field(
        default=None,
        description=(
            "Path of the version-1 rule-set file (MySQL only). Read once when config "
            "loads; a change takes effect after a restart."
        ),
    )
    _loaded: LoadedRuleSets | None = PrivateAttr(default=None)

    @property
    def loaded(self) -> LoadedRuleSets | None:
        """The validated file, or ``None`` when no rule-set file is configured.

        Raises ``RuntimeError`` when ``file`` is set but was never loaded (a
        ``RuleSetsConfig`` built outside ``Config``): every consumer reads
        ``None`` as "no rule sets", so returning it would serve requests with
        no rule-set guard.
        """
        if self._loaded is None and self.file is not None:
            raise RuntimeError(
                "rule_sets.file is set but the rule-set file was never loaded; "
                "build the configuration through Config so the file is validated"
            )
        return self._loaded


# Set by Config.load to the single resolved TOML Path for the duration of one
# load; settings_customise_sources reads it instead of re-resolving. Unset
# (LookupError on .get()) for direct Config() construction. A ContextVar keeps
# concurrent in-process loads from clobbering each other's resolved path.
_LOAD_TOML_PATH: contextvars.ContextVar[Path | None] = contextvars.ContextVar(
    "_LOAD_TOML_PATH"
)


class Config(BaseSettings):
    """Top-level config object."""

    model_config = SettingsConfigDict(
        env_prefix="SQLLENS_",
        env_nested_delimiter="__",
        extra="forbid",
    )

    # Accepted-but-ignored for now: a future schema migration can branch on it.
    # Must be a real declared field — model_config sets extra="forbid", so an
    # unknown top-level key would otherwise be rejected.
    config_version: int = 1

    database: DatabaseConfig
    llm: LLMConfig = Field(default_factory=lambda: LLMConfig())
    memory: MemoryConfig = Field(default_factory=lambda: MemoryConfig())
    auth: AuthConfig = Field(default_factory=lambda: AuthConfig())
    server: ServerConfig = Field(default_factory=lambda: ServerConfig())
    agent: AgentRuntimeConfig = Field(default_factory=lambda: AgentRuntimeConfig())
    profiles: ProfilesConfig = Field(default_factory=lambda: ProfilesConfig())
    result_masking: ResultMaskingConfig = Field(default_factory=lambda: ResultMaskingConfig())
    # Opt-in row-level-security predicates; empty disables the guard entirely.
    rls: list[RlsRule] = Field(default_factory=list)
    rule_sets: RuleSetsConfig = Field(default_factory=lambda: RuleSetsConfig())
    access_rules: AccessRulesConfig = Field(default_factory=lambda: AccessRulesConfig())

    _loaded_at: datetime.datetime | None = PrivateAttr(default=None)

    @model_validator(mode="after")
    def _load_rule_sets(self) -> Config:
        if self.rule_sets.file is not None:
            from sqllens.rule_sets import load_rule_sets

            self.rule_sets._loaded = load_rule_sets(
                self.rule_sets.file, database_url=self.database.url
            )
        self._loaded_at = datetime.datetime.now(datetime.UTC)
        return self

    @property
    def loaded_at(self) -> datetime.datetime:
        """When this configuration, its rule-set file included, finished loading (UTC)."""
        if self._loaded_at is None:
            raise RuntimeError("the configuration was never validated, so it has no load time")
        return self._loaded_at

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # Resolution order: init kwargs (used by tests/programmatic) → env → toml → defaults.
        # When called from Config.load the path was already resolved once (after the
        # SQLLENS_CONFIG mutation, before cls()) and stashed here; reuse it so the
        # BOM re-read in load's except branch sees the exact same Path — no TOCTOU
        # window from a second _resolved_toml_path() call. Direct Config()
        # construction (tests/programmatic) has no stashed value and resolves here.
        try:
            toml_path = _LOAD_TOML_PATH.get()
        except LookupError:
            # Not an error: the var is unset because this is a direct Config()
            # construction outside any Config.load — resolve the path fresh.
            toml_path = _resolved_toml_path()
        sources: list[PydanticBaseSettingsSource] = [init_settings, env_settings]
        if toml_path is not None:
            sources.append(
                TomlConfigSettingsSource(settings_cls, toml_file=toml_path)
            )
        sources.append(file_secret_settings)
        return tuple(sources)

    @classmethod
    def load(cls, path: str | Path | None = None, *, llm_api_key: str | None = None) -> Config:
        """Resolve config from env + TOML.

        If ``path`` is given it takes precedence over ``SQLLENS_CONFIG`` and the
        default ``./sqllens.toml`` location.

        ``llm_api_key`` supplies an explicit key override without exporting it
        into the process environment. Other values keep their usual precedence.

        Raises ``ConfigBomError`` — a ``ValueError`` subclass, so ``except
        ValueError:`` still catches it — when the resolved TOML begins with a
        UTF-8 BOM. The original ``tomllib.TOMLDecodeError`` is chained via
        ``__cause__`` at the raise site (an in-process guarantee; like all
        Python exceptions the cause is not preserved across a pickle /
        cross-process round-trip). Programmatic embedders that ``except
        TOMLDecodeError:`` need to also catch ``ValueError``.
        """
        # Stash + restore so a failed load doesn't pollute SQLLENS_CONFIG for any
        # subsequent in-process ``Config.load()`` call (tests, programmatic embedders).
        prior = os.environ.get("SQLLENS_CONFIG")
        if path is not None:
            os.environ["SQLLENS_CONFIG"] = str(path)
        token = None
        try:
            # Resolve exactly once — after the SQLLENS_CONFIG mutation above so
            # the cached value matches what settings_customise_sources will see,
            # and before cls() so the same Path drives both the parse source and
            # the BOM re-read below. Closes the C-5 TOCTOU window.
            resolved = _resolved_toml_path()
            token = _LOAD_TOML_PATH.set(resolved)
            try:
                return cls(llm={"api_key": llm_api_key}) if llm_api_key is not None else cls()
            except Exception as exc:
                # BOM detection drives the message swap — we check the file's first
                # three bytes, not the exception text. Any other parse error keeps
                # its original message. (Don't be tempted to switch on the
                # "Invalid statement (at line 1, column 1)" string tomllib emits;
                # it's a side effect, not the trigger.)
                if resolved is not None and _has_utf8_bom(resolved):
                    raise ConfigBomError(resolved) from exc
                raise
        finally:
            if token is not None:
                _LOAD_TOML_PATH.reset(token)
            if path is not None:
                if prior is None:
                    os.environ.pop("SQLLENS_CONFIG", None)
                else:
                    os.environ["SQLLENS_CONFIG"] = prior


def _resolved_toml_path() -> Path | None:
    explicit = os.environ.get("SQLLENS_CONFIG")
    if explicit:
        p = Path(explicit)
        return p if p.exists() else None
    default = Path("./sqllens.toml")
    return default if default.exists() else None


# Contains literal ``[llm]`` — callers that print this through ``rich`` must route
# it through ``rich.markup.escape`` or the brackets will be eaten as markup tags.
API_KEY_MISSING_MESSAGE = (
    "llm.api_key is not set. Either set SQLLENS_LLM__API_KEY in your environment, "
    'or add `api_key = "..."` to the [llm] section of sqllens.toml.'
)
"""Shared by ``cli.serve`` (exits 2 before agent build) and ``agent.factory.build_agent``
(raises before dereferencing the secret). The factory guard catches the residual
bypass paths — programmatic embedders and tests that build an ``Agent`` without
going through the CLI — so they get the same actionable message instead of an
opaque ``AttributeError``."""


# Contains literal ``[auth]`` — same rich-markup caveat as ``API_KEY_MISSING_MESSAGE``.
BEARER_TOKEN_MISSING_MESSAGE = (
    "auth.mode='bearer' requires auth.bearer_token to be set. "
    "Either set SQLLENS_AUTH__BEARER_TOKEN in your environment, "
    'add `bearer_token = "..."` to the [auth] section of sqllens.toml, '
    "or set auth.mode to a different value (none)."
)


# Minimum accepted bearer-token length (post-strip). Shared by the AuthConfig
# validator and BearerTokenAuthenticator so the construction-time guard and
# the config-load guard agree. 32 matches the floor produced by the
# recommended ``openssl rand -hex 32`` generator (64 hex chars / 256 bits);
# 16 was below that floor and let weak operator-chosen passphrases through.
# The threat model is online guessing against a leaked-token-replay attacker
# who can probe the running server, not offline brute-force of a stored hash
# (there is none — the bearer compare is constant-time against the configured
# value); operators should still generate something well above the floor.
MIN_BEARER_TOKEN_LENGTH = 32


BEARER_TOKEN_TOO_SHORT_MESSAGE = (
    f"auth.bearer_token must be at least {MIN_BEARER_TOKEN_LENGTH} characters; "
    "a short token is trivially brute-forceable. Generate a strong one with "
    "`openssl rand -hex 32`."
)


# ``mode='jwt'`` parses against the Literal but JWT is unimplemented — reject it
# at config-validation time (see AuthConfig._reject_unimplemented_jwt) so a
# green ``validate`` can't mask a server that 401s every request.
JWT_NOT_IMPLEMENTED_MESSAGE = (
    'auth.mode="jwt" is not implemented yet; use "bearer" or "none".'
)


class ConfigBomError(ValueError):
    """Raised by ``Config.load`` when the resolved TOML begins with a UTF-8 BOM.

    Subclasses ``ValueError`` so existing ``except ValueError`` /
    ``except (ValueError, OSError, ...)`` callers in ``cli`` and ``installers``
    keep catching it. It is deliberately **not** a ``tomllib.TOMLDecodeError``
    subclass, so an embedder that narrowly catches only ``TOMLDecodeError``
    continues to see the BOM case escape (the documented pre-existing
    behaviour) — note ``except ValueError`` is a strict superset that also
    catches every ``TOMLDecodeError``; the two are not disjoint. The dedicated
    type lets ``cli._format_config_error`` recognise this message as
    operator-safe without fragile message-string matching.

    The constructor takes the offending ``Path`` and builds the message itself
    via ``_bom_error_message``, so "an instance's ``str()`` is exactly the
    BOM remediation text for some path — never a config value" is true by
    construction for *every* instance, not by the convention that only
    ``Config.load`` raises it. That is what justifies ``_format_config_error``
    trusting this type unconditionally.
    """

    #: The offending TOML path. A stable, read-only public attribute:
    #: ``__reduce__`` depends on it for pickle round-trips, so treat it as
    #: part of this type's contract rather than mutating it after construction.
    path: Path

    def __init__(self, path: Path) -> None:
        # Normalize so ``__reduce__``'s round-trip is exact even when callers
        # pass a ``str``-ish path; ``Path(Path(...))`` is idempotent.
        self.path = Path(path)
        super().__init__(_bom_error_message(self.path))

    # BaseException.__reduce__ defaults to (type, self.args); self.args is the
    # built message string, so a default unpickle would call
    # ConfigBomError(<message-str>) and re-run _bom_error_message on the
    # message. Round-trip on the Path instead so an unpickled instance is
    # identical to the original except for the cause chain:
    # __cause__/__context__ are not pickled —
    # a CPython-wide exception limitation, not introduced here — so the
    # chained TOMLDecodeError documented above is an in-process guarantee
    # only; it does not survive a cross-process (multiprocessing) round-trip.
    def __reduce__(self) -> tuple[type[ConfigBomError], tuple[Path]]:
        return (self.__class__, (self.path,))


_UTF8_BOM = b"\xef\xbb\xbf"


def _has_utf8_bom(path: Path) -> bool:
    """Return True if ``path`` begins with the UTF-8 BOM byte sequence.

    Returns False on any ``OSError`` from opening the file (missing, permission
    denied, ``NotADirectoryError`` from a path like ``/etc/hosts/whatever``, …).
    The caller re-raises the original pydantic/tomllib error from its own path,
    so swallowing here is safe.
    """
    try:
        with path.open("rb") as f:
            return f.read(3) == _UTF8_BOM
    except OSError:
        return False


def _bom_error_message(path: Path) -> str:
    # Quote the path for every shell flavor so paths with spaces produce a
    # copy-pasteable command. PowerShell uses single quotes; bash uses ``shlex``.
    quoted = shlex.quote(str(path))
    ps_quoted = str(path).replace("'", "''")  # PowerShell single-quote escape
    return (
        f"{path} starts with a UTF-8 BOM, which Python's TOML parser rejects.\n"
        "Rewrite the file without a BOM, e.g.:\n"
        f"  PowerShell 7+:   Set-Content '{ps_quoted}' -Encoding utf8NoBOM -Value $contents\n"
        f"  PowerShell 5.1:  [System.IO.File]::WriteAllText('{ps_quoted}', $contents, "
        "[System.Text.UTF8Encoding]::new($false))\n"
        f"  bash (GNU sed):  iconv -f UTF-8 -t UTF-8 {quoted} | sed '1s/^\\xEF\\xBB\\xBF//' > "
        f"{quoted}.tmp && mv {quoted}.tmp {quoted}\n"
        # ``[3:]`` not ``lstrip(b'\\xef\\xbb\\xbf')`` — ``lstrip`` strips any
        # combination of those bytes, which corrupts files whose post-BOM
        # content happens to start with one of them (e.g. CJK fullwidth chars
        # like U+FF03 = ``\\xef\\xbc\\x83``). The BOM is exactly 3 bytes when
        # this branch fires.
        f"  bash (BSD/macOS sed lacks \\xNN escapes — use Python instead): "
        f"python3 -c 'import sys,pathlib; p=pathlib.Path(sys.argv[1]); "
        f"p.write_bytes(p.read_bytes()[3:])' {quoted}"
    )
