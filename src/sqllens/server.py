# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""MCP server wiring (mcp 2.x ``MCPServer``).

Builds the ``MCPServer`` instance and registers the two always-on tools
(``query_database``, ``list_data_sources``) plus the single ``ui://`` widget
resource that renders the agent's ordered ``blocks`` array (text, table, and
chart blocks in stream order). An opt-in third tool (``import_memory``) is
registered only when ``cfg.memory.allow_import`` is set. ``run()`` dispatches
to stdio or HTTP based on ``cfg.server.transport``; the HTTP transport
(``sqllens.transport.http``) wraps this server with the configured auth
middleware (none / bearer / jwt) and path normalization.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, ParamSpec, TypeVar, get_args

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolResult, TextContent
from pydantic import Field, ValidationError

from sqllens._bounded_json import JsonBoundsError, copy_bounded_json
from sqllens._executed_sql import capture_executed_sql
from sqllens._memory_consistency import MemoryChangedError
from sqllens.config import Config
from sqllens.profiles import (
    DEFAULT_PROFILE_NAME,
    Profile,
    ProfileNameError,
    ProfileStore,
    validate_profile_name,
)
from sqllens.tools._format import append_conversation_footer, executed_sql_payload
from sqllens.tools.list_data_sources import list_data_sources_impl
from sqllens.tools.query_database import (
    AgentRunError,
    has_rewriting_guard,
    outgoing_query_info,
    query_database_impl_with_widgets,
)
from sqllens.ui import load_widget_html

logger = logging.getLogger("sqllens.server")

# MCP Apps spec (2026-01-26). The host renders the ``ui://`` resource in a
# sandboxed iframe when a tool's ``_meta.ui.resourceUri`` points at it, then
# pushes the CallToolResult in. A single widget backs the one ``query_database``
# tool and renders the ordered ``_meta["sqllens/blocks"]`` array — one container
# per block (chart, table, or text) in stream order. The widget does **not**
# render ``_meta["sqllens/query"]``: that channel still rides on the
# CallToolResult for apps-aware/programmatic consumers (#202 removed the
# in-widget "Executed SQL" panel), and the SQL itself reaches users via the
# Markdown rail (the fenced block appended by ``_append_sql_block`` in
# ``tools/query_database.py``). Non-apps hosts ignore
# ``_meta`` entirely, so the plain Markdown text content (a serialization of
# the same ordered blocks) keeps working byte-for-byte everywhere else.
_WIDGET_URI = "ui://sqllens/query-results.html"
# Self-driving memory-administration widget. Registered only inside the
# allow_admin_tools block so a host never advertises a widget whose backing
# tools are off. Unlike _WIDGET_URI (a *push* surface — the model invokes
# query_database and the host pushes the CallToolResult into the widget via
# ontoolresult), this widget *pulls* its own data on mount via the App SDK's
# callServerTool(...) and drives every admin tool directly. Resource-only —
# no launcher tool; hosts mount it via resources/read.
_MEMORY_WIDGET_URI = "ui://sqllens/memory-admin.html"
# Self-driving profile-administration widget. Same shape as the memory-admin
# widget — pulls its own data on mount via the App SDK's callServerTool(...)
# and drives every profile-admin tool directly. Gated on
# cfg.profiles.allow_admin_tools alongside the four backing tools so a host
# never advertises a widget whose backing tools are off.
_CONFIG_WIDGET_URI = "ui://sqllens/config-admin.html"
# Read-only access-rules widget, same self-driving shape; gated on
# cfg.access_rules.allow_admin_tools together with get_access_rules.
_ACCESS_RULES_WIDGET_URI = "ui://sqllens/access-rules.html"
# Ordered typed-block data channel. The single structured-data channel for the
# query result: a JSON array of discriminated blocks ({"type": "text", "text":
# ...}, {"type": "table", ...table payload...}, {"type": "chart", ...chart
# payload...}). Apps-aware hosts render each block in order; the widget reads
# this same key. The previous flat sqllens/chart + sqllens/table channels were
# retired in favour of this ordered array (#194).
_BLOCKS_META_KEY = "sqllens/blocks"
# Sibling channel: the SQL the agent wrote + lightweight metadata ({"sql",
# "query_type", "row_count"?}, plus "as_written" under a rewriting guard — see
# ``outgoing_query_info``). Present only when ``agent.show_details`` is on
# and SQL ran. Apps-aware hosts and programmatic consumers (debuggers, audit
# pipelines, observability tooling) can read the SQL off the CallToolResult
# via this channel. The query-result widget does **not** consume it (#202
# removed the in-widget "Executed SQL" panel) — users see the SQL via the
# fenced block in the Markdown text content instead.
_QUERY_META_KEY = "sqllens/query"
# Memory hit/miss channel. Present whenever a memory search completed (a hit or
# a miss) this turn (a search that errored emits no signal). This channel is
# independent of ``agent.show_details`` and is the single source of truth for
# the hit/miss signal — apps-aware hosts render it directly. Aggregate signal
# only — {"searched", "hit_count", "top_similarity", "threshold"} — never the
# matched memory contents.
_MEMORY_META_KEY = "sqllens/memory_info"
# Step-by-step agent-trace channel. Present only when ``agent.show_details`` is
# on (the same gate as the executed-SQL card, which already admits schema/SQL
# leakage — so this knob adds no new security surface). Carries the structured
# loop trace: ``{iterations, max_iterations, total_duration_ms, steps[],
# terminal_error}``. Attached on the success result and also on the
# ``isError`` result, since the failure modes the trace most helps debug (a tool
# failure, a DB timeout, an LLM error) drive the turn down the error path.
_AGENT_TRACE_META_KEY = "sqllens/agent_trace"
# Configured-model channel (shape and posture in the tool docstring below).
# Do not gate it behind ``show_details`` or a new knob, and do not attach it to
# ``_agent_error_result``: a consumer renders it per stored answer, so a gate
# would silently blank the model and effort on deployments that leave the flag
# off. Both values are what sqllens was configured to *request* — the
# ``LlmResponse`` the Anthropic integration builds carries no served model id
# and no applied effort, so neither can be reported here instead.
_MODEL_INFO_META_KEY = "sqllens/model_info"
# The exact SQL handed to the MySQL driver, on success and error results alike.
# Gate it only on ``cfg.agent.return_executed_sql``, never on ``show_details``:
# a caller's profile can change ``show_details``, and this text carries
# access-rule filters and identity values.
_EXECUTED_SQL_META_KEY = "sqllens/executed_sql"
# Conversation continuity channel. The resolved conversation id is returned on
# every successful turn and on every ``isError`` result built by
# ``_agent_error_result``. Structured here for apps-aware hosts, and — unless
# ``agent.show_conversation_footer`` is off — as a plain-Markdown footer in the
# text content for non-apps clients. The calling model passes it back as the
# ``conversation_id`` tool argument on the next turn so the agent loads the
# prior turn's history (e.g. to answer its own clarifying question).
_CONVERSATION_META_KEY = "sqllens/conversation"


def _profile_field_bounds() -> dict[str, dict[str, float]]:
    """Derive the per-knob ``ge``/``le`` bounds from the ``Profile`` pydantic model.

    Single source of truth: the bounds shipped over the wire (and into the
    widget's bounded number inputs) come from the same pydantic Field
    metadata the upsert path validates against, so a model change cannot
    leave the widget admitting values the validator rejects.
    """
    bounds: dict[str, dict[str, float]] = {}
    for name, info in Profile.model_fields.items():
        knob: dict[str, float] = {}
        for meta in info.metadata:
            for attr in ("ge", "le"):
                value = getattr(meta, attr, None)
                if value is not None:
                    knob[attr] = value
        if knob:
            bounds[name] = knob
    return bounds


def _conversation_result(
    markdown: str,
    conversation_id: str,
    extra_meta: dict[str, Any],
    *,
    show_footer: bool,
) -> CallToolResult:
    """Build the success CallToolResult for the conversational ``query_database`` tool.

    Seeds ``_meta`` with the resolved conversation id, merges the tool-specific
    ``extra_meta`` (ordered blocks + query/memory/trace channels), and appends
    the conversation-id footer to the text content when ``show_footer`` is true.
    """
    meta: dict = {_CONVERSATION_META_KEY: {"conversation_id": conversation_id}}
    meta.update(extra_meta)
    text = append_conversation_footer(markdown, conversation_id) if show_footer else markdown
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        _meta=meta,
    )


def _agent_error_result(
    message: str,
    conversation_id: str,
    agent_trace: dict | None,
    executed_sql: dict | None = None,
) -> CallToolResult:
    """Build the ``isError`` CallToolResult for a failed ``query_database`` turn.

    The text mirrors the SDK's own tool-error format
    (``Error executing tool query_database: <message>``, which
    ``mcp.server.mcpserver.tools.base.Tool.run`` builds from the ``ToolError``
    that ``_tool_errors`` raises). When the caller passes the
    exception message unchanged (``agent.show_conversation_footer`` on), the
    text is byte-for-byte what the re-raise path would produce; with the
    setting off the caller strips the conversation-id tail first, so the text
    differs by that tail. ``_meta`` carries the
    conversation channel, plus the agent trace and the executed SQL each only
    when its argument is not ``None``.
    """
    meta: dict = {_CONVERSATION_META_KEY: {"conversation_id": conversation_id}}
    if agent_trace is not None:
        meta[_AGENT_TRACE_META_KEY] = agent_trace
    if executed_sql is not None:
        meta[_EXECUTED_SQL_META_KEY] = executed_sql
    return CallToolResult(
        content=[
            TextContent(
                type="text",
                text=f"Error executing tool query_database: {message}",
            )
        ],
        isError=True,
        _meta=meta,
    )


_P = ParamSpec("_P")
_R = TypeVar("_R")


def _tool_errors(fn: Callable[_P, Awaitable[_R]]) -> Callable[_P, Awaitable[_R]]:
    """Keep 1.x's client-visible text for an ``Exception`` a tool raises.

    mcp 2.x shows the client only ``Error executing tool <name>`` for an
    exception other than ``ToolError``/``ResourceError``/``MCPError``. Raising
    ``ToolError(str(exc))`` instead makes the SDK send
    ``Error executing tool <name>: <message>``, the text 1.x sent. A
    ``BaseException`` that is not an ``Exception`` (``CancelledError``,
    ``KeyboardInterrupt``) is not caught, so a cancelled call still unwinds.
    ``functools.wraps`` must stay: the SDK derives the tool's name,
    description, input schema and ``Context`` parameter from the wrapped
    function.
    """

    @functools.wraps(fn)
    async def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        try:
            return await fn(*args, **kwargs)
        except (ToolError, MCPError):
            raise
        except Exception as exc:
            raise ToolError(str(exc)) from exc

    return wrapper


def _resource_errors(uri: str) -> Callable[[Callable[[], str]], Callable[[], str]]:
    """Keep 1.x's client-visible text for an ``Exception`` a resource raises.

    mcp 2.x replaces any exception other than ``ResourceError``/``MCPError``
    with ``Error reading resource <uri>``, dropping the message. Raising
    ``ResourceError`` with the 1.x text keeps it.
    """

    def decorate(fn: Callable[[], str]) -> Callable[[], str]:
        @functools.wraps(fn)
        def wrapper() -> str:
            try:
                return fn()
            except (ResourceError, MCPError):
                raise
            except Exception as exc:
                raise ResourceError(f"Error reading resource {uri}: {exc}") from exc

        return wrapper

    return decorate


# Request ``_meta`` keys that belong to the protocol, not the caller: the
# progress token (either spelling) and the reserved ``io.modelcontextprotocol/``
# namespace the 2026-07-28 protocol stamps onto every request.
_PROGRESS_TOKEN_KEYS = frozenset({"progressToken", "progress_token"})
_RESERVED_META_PREFIX = "io.modelcontextprotocol/"


def _request_metadata(ctx: Context, *, count_declared_keys: bool = False) -> dict[str, Any]:
    """The bounded request metadata of :func:`_bounded_request_metadata`, without its flag."""
    return _bounded_request_metadata(ctx, count_declared_keys=count_declared_keys)[0]


def _bounded_request_metadata(
    ctx: Context, *, count_declared_keys: bool = False
) -> tuple[dict[str, Any], bool]:
    """Extract caller-supplied per-request metadata from the MCP request.

    The calling application asserts per-request identity via the MCP request's
    ``_meta`` object, which mcp 2.x exposes as a plain dict. Every key is
    forwarded except the progress token (``progressToken`` or
    ``progress_token``) and keys starting with ``io.modelcontextprotocol/``.
    The rule fails open: any other SDK-managed key is forwarded like a caller
    key. This is the dynamic-value source the row-level-security guard reads.

    Forward at most 64 keys, 16 KiB of compact ASCII-escaped JSON,
    1024 nodes (including keys), and eight nesting levels below the root. With
    ``count_declared_keys`` the 64-key limit instead counts every key in
    ``_meta``, the progress token and reserved keys included; a rule-set
    request passes it, so that a request whose ``_meta`` carries more than 64
    keys is refused as rule-set key missing. Without it the count is unchanged,
    so a request made with no rule-set file configured behaves as before.
    Invalid or oversized trees are discarded as a whole. These bounds apply
    after the MCP transport has parsed the request, not to HTTP body parsing.

    Returns ``(metadata, discarded)``. ``discarded`` is ``True`` only when the
    tree failed these bounds, so a rule-set refusal can say SQL Lens dropped
    it; every other ``{}`` below, no ``_meta`` included, reports ``False``.

    Fail-secure: any failure to read the request context yields ``{}`` — a
    dynamic RLS rule then sees its key as missing and blocks the query (static
    rules are unaffected), rather than the tool crashing or, worse, a request
    influencing the query unfiltered. Metadata is read from the MCP request
    context on either transport; requests without ``_meta`` receive ``{}``.
    """
    try:
        meta = ctx.request_context.meta
    except ValueError:
        # The MCP SDK raises ValueError when no request is active. This
        # expected case needs no traceback; actual extraction faults do.
        logger.debug("no active request context; returning empty metadata")
        return {}, False
    except Exception:
        # Genuinely unexpected: a future SDK swapping to ``LookupError`` /
        # ``RequestContextNotAvailableError``, a ``contextvars`` change, an
        # attribute lookup blowing up. Must still fail-secure to ``{}`` so the
        # docstring's "any failure" promise holds and the tool never crashes
        # with a raw traceback — but this one is real signal, so log it at
        # warning with a traceback to make the drift diagnosable.
        logger.warning(
            "failed to read request_context.meta; returning empty metadata",
            exc_info=True,
        )
        return {}, False
    if meta is None:
        return {}, False
    # Keep metadata diagnostics content-free, including unexpected SDK/helper
    # faults: exception messages and tracebacks can contain metadata values.
    if not isinstance(meta, dict):
        logger.warning("invalid or oversized request metadata; returning empty metadata")
        return {}, False
    try:
        forwarded = {
            key: value
            for key, value in meta.items()
            if key not in _PROGRESS_TOKEN_KEYS
            and not (isinstance(key, str) and key.startswith(_RESERVED_META_PREFIX))
        }
    except Exception:
        logger.warning("failed to read request metadata; returning empty metadata")
        return {}, False
    try:
        if len(forwarded) > 64 or (count_declared_keys and len(meta) > 64):
            raise JsonBoundsError("request metadata key limit")
        bounded, _ = copy_bounded_json(forwarded)
        return bounded, False
    except JsonBoundsError:
        # A rejected tree is never partially forwarded to dynamic RLS rules.
        logger.warning("invalid or oversized request metadata; returning empty metadata")
        return {}, True
    except Exception:
        logger.warning("unexpected failure bounding request metadata; returning empty metadata")
        return {}, False


def build_server(cfg: Config) -> MCPServer:
    """Create an ``MCPServer`` instance with tools registered against ``cfg``."""
    mcp = MCPServer("sqllens")

    # Register tools and widget resources only through these two helpers, never
    # ``@mcp.tool``/``@mcp.resource`` directly: a bypassing registration loses
    # the error-text wrapper and its client sees a bare "Error executing tool".
    def _tool(**kwargs: Any) -> Callable[[Callable[..., Awaitable[Any]]], Any]:
        def decorate(fn: Callable[..., Awaitable[Any]]) -> Any:
            return mcp.tool(**kwargs)(_tool_errors(fn))

        return decorate

    def _resource(uri: str, **kwargs: Any) -> Callable[[Callable[[], str]], Any]:
        def decorate(fn: Callable[[], str]) -> Any:
            return mcp.resource(uri, **kwargs)(_resource_errors(uri)(fn))

        return decorate

    @_resource(
        _WIDGET_URI,
        mime_type="text/html;profile=mcp-app",
        meta={"ui": {"prefersBorder": True}},
    )
    def query_results_widget() -> str:
        return load_widget_html()

    # Eager profile-store singleton shared between ``query_database`` and the
    # profile-admin tools. Construction is one small JSON file read at boot —
    # paying it here keeps the request path free of a first-request hitch and
    # matches the eager construction of ``admin_store`` for memory-admin below.
    profile_store = ProfileStore(cfg)

    def _json_error_result(payload: dict[str, Any]) -> CallToolResult:
        """Structured-body + ``isError: true`` CallToolResult.

        Shared by every admin tool (memory + profile) so the wire shape stays
        identical and the helper has exactly one home.
        """
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(payload))],
            isError=True,
        )

    def _require_write_auth(noun: str) -> None:
        """Refuse to mutate a persisted store on an unauthenticated endpoint.

        ``noun`` ("memory" / "profile") only changes the error string; the
        gate is identical, so the policy lives in one place.
        """
        if cfg.auth.mode == "none" and not cfg.auth.insecure:
            raise RuntimeError(
                f"This tool mutates the {noun} store and is disabled on an "
                "unauthenticated endpoint. Set auth.mode='bearer' (or "
                "auth.insecure=true on a closed network) to enable it."
            )

    # structured_output=False: the success path may return a CallToolResult
    # carrying _meta; an auto-derived outputSchema would make the SDK validate
    # a (deliberately absent) structuredContent and reject it.
    @_tool(meta={"ui": {"resourceUri": _WIDGET_URI}}, structured_output=False)
    async def query_database(
        question: str,
        ctx: Context,
        conversation_id: str | None = None,
        profile: str | None = None,
    ) -> str | CallToolResult:
        """Ask a question; return an ordered list of text/table/chart blocks.

        The agent decides the response shape: an answer can interleave any
        number of charts, tables, and prose blocks (chart → text → table → ...)
        which apps-aware hosts render in stream order via
        ``_meta["sqllens/blocks"]``. Non-apps clients receive a stable Markdown
        rendering of the same blocks in the text content.

        For multi-turn conversations (e.g. the agent asks a clarifying
        question), pass the ``conversation_id`` returned by the previous turn
        back in as the ``conversation_id`` argument so the agent retains
        context. Omit it to start a fresh conversation. An answer returns the
        conversation id in ``_meta["sqllens/conversation"]``, and also as a
        text footer unless the server's ``show_conversation_footer`` setting
        is off.
        When a result is a clarifying question rather than an answer, ask the
        user that question, or use the answer the user's earlier messages
        already give; then call ``query_database`` again with that answer as
        ``question`` and the ``conversation_id`` the result returned.

        ``profile`` selects a named config profile for this single request —
        the request-local overlay of result-shaping knobs (``show_details``,
        ``max_tool_iterations``, ``max_rows``, ``similarity_threshold``).
        A non-empty name must use 1-64 characters from ``[A-Za-z0-9_.-]``;
        other names fail before the agent runs. Omitting it, passing an empty
        string, or passing an unknown valid name resolves through the reserved
        ``default`` profile, which falls back to base config. Profiles are managed
        through ``list_profiles`` / ``get_profile`` / ``upsert_profile`` /
        ``delete_profile`` (all gated on ``profiles.allow_admin_tools``).

        When the resolved profile's ``show_details`` is on and the agent
        successfully executed a SQL query, the answer also includes the SQL
        the agent wrote — as a fenced ``sql`` block in the text and as
        structured data under ``_meta["sqllens/query"]``. The heading is
        ``**Executed SQL:**`` only on a server with no rule-set file and no
        ``[[rls]]`` rules. On a server with a rule-set file or
        ``[[rls]]`` rules, access rules rewrite that SQL before it runs, so the
        SQL is the query as written: the heading is ``**Query as written:**``,
        the SQL starts with the line ``-- SQL Lens applies this server's access
        rules to queries before running them, so the query that ran can differ
        from this text.``, and ``sqllens/query`` carries ``"as_written": true``.
        Non-SELECT / no-SQL / error responses omit the SQL block; the default
        profile keeps ``show_details`` off so the SQL block is suppressed.

        The same effective ``show_details`` additionally attaches a structured
        step-by-step agent trace under ``_meta["sqllens/agent_trace"]`` —
        per-tool name, arguments, status, duration, on-failure error, and the
        run's ``terminal_error`` — on both successful and failed responses.
        The ``sqllens/agent_trace`` key is omitted entirely when the resolved
        profile's ``show_details`` is off.

        Every successful answer also carries ``_meta["sqllens/model_info"]`` —
        ``{"model", "reasoning_effort"}``, the model id and reasoning effort
        this server is configured to request — gated by no flag. The error
        result does not carry it.

        When the server's vector memory store could not be opened, the call
        returns an error result whose message is ``Memory store unavailable: ...``
        (after the MCP SDK's ``Error executing tool query_database:`` prefix) instead of
        an answer produced without saved memory.
        """
        metadata, metadata_discarded = _bounded_request_metadata(
            ctx, count_declared_keys=cfg.rule_sets.loaded is not None
        )
        # Mint a stable id when the caller did not supply one, so the resolved
        # id can be returned for the caller to thread on the next turn (passing
        # None down would let the agent mint one we never see).
        conversation_id = conversation_id or str(uuid.uuid4())
        with capture_executed_sql(cfg.agent.return_executed_sql) as statements:
            try:
                markdown, blocks, query_info, memory_info, agent_trace = (
                    await query_database_impl_with_widgets(
                        cfg,
                        question,
                        metadata=metadata,
                        metadata_discarded=metadata_discarded,
                        conversation_id=conversation_id,
                        profile=profile,
                        profile_store=profile_store,
                    )
                )
            except Exception as exc:
                executed_sql = executed_sql_payload(statements)
                agent_trace = None
                message = str(exc)
                if isinstance(exc, AgentRunError):
                    agent_trace = exc.agent_trace
                    if not cfg.agent.show_conversation_footer:
                        # Exact suffix the vendored agent's catch-all error card
                        # appends (sqllens/agent/core/agent/agent.py); keep the two
                        # in step or the id leaks back into the text.
                        message = message.removesuffix(f"\n\nConversation ID: {conversation_id}")
                        return _agent_error_result(
                            message, conversation_id, agent_trace, executed_sql
                        )
                # With nothing to attach, re-raise so the SDK formats the failure
                # (via _tool_errors' ToolError) with no _meta.
                if agent_trace is None and executed_sql is None:
                    raise
                return _agent_error_result(message, conversation_id, agent_trace, executed_sql)
        # Attach the ordered ``blocks`` array (the single structured-data channel
        # for the rendered answer) plus the independent observability channels.
        # The widget iterates ``blocks`` and renders one container per block in
        # stream order — no chart-wins precedence, no chart vs. table conflict.
        extra_meta: dict = {}
        if blocks:
            extra_meta[_BLOCKS_META_KEY] = blocks
        if query_info:
            extra_meta[_QUERY_META_KEY] = outgoing_query_info(
                query_info, as_written=has_rewriting_guard(cfg)
            )
        if memory_info:
            extra_meta[_MEMORY_META_KEY] = memory_info
        if agent_trace is not None:
            extra_meta[_AGENT_TRACE_META_KEY] = agent_trace
        executed_sql = executed_sql_payload(statements)
        if executed_sql is not None:
            extra_meta[_EXECUTED_SQL_META_KEY] = executed_sql
        extra_meta[_MODEL_INFO_META_KEY] = {
            "model": cfg.llm.model,
            "reasoning_effort": cfg.llm.effort,
        }
        return _conversation_result(
            markdown,
            conversation_id,
            extra_meta,
            show_footer=cfg.agent.show_conversation_footer,
        )

    @_tool()
    async def list_data_sources() -> str:
        """Describe the configured database."""
        return list_data_sources_impl(cfg)

    # Opt-in, default OFF: a client that can write memory can poison future
    # SQL generation. Only registered when an operator sets allow_import.
    if cfg.memory.allow_import:
        from sqllens.memory import (
            MemoryCorruptionError,
            MemoryStore,
            UnknownMemoryGroupsError,
            configured_groups,
            import_bundle,
        )
        from sqllens.memory.io import BundleFormatError, parse_json

        store = MemoryStore(cfg)
        # Concurrent import_memory calls share this one closure-bound store.
        # Without serialization both would snapshot the dedup baseline before
        # either writes and double-save identical pairs, breaking the
        # documented "re-import is safe" guarantee. Single-writer it is.
        import_lock = asyncio.Lock()

        @_tool()
        async def import_memory(bundle_json: str) -> str:
            """Bulk-load a curated memory bundle (JSON) into the store.

            The bundle has optional ``sql_pairs`` and ``schema_docs`` blocks; any
            item may carry ``groups``, each of which a rule set's
            ``memory_groups`` must list. A duplicate (already stored or repeated
            in the bundle) creates no record and adds its groups to the records
            it matches. Returns a Markdown summary of saved / updated / skipped /
            errors.
            """
            _require_write_auth("memory")
            try:
                bundle = parse_json(bundle_json)
            except BundleFormatError as exc:
                raise RuntimeError(f"Invalid memory bundle: {exc}") from exc
            try:
                async with import_lock:
                    report = await import_bundle(
                        store, bundle, known_groups=configured_groups(cfg)
                    )
            except UnknownMemoryGroupsError as exc:
                raise RuntimeError(f"Memory import refused: {exc}") from exc
            except MemoryCorruptionError as exc:
                # The dedup baseline could not be reconstructed — importing
                # would re-save duplicates. Distinct, actionable signal; not
                # the generic "write failed" message.
                logger.error("import_memory aborted: corrupt store baseline")
                raise RuntimeError(
                    f"Memory store looks corrupt: {exc} Import aborted; "
                    "nothing was written. Check the server logs."
                ) from exc
            except Exception as exc:
                # Per the AGENTS.md isError contract: a Chroma/embedding/disk
                # failure must reach the client as a clear message, never a
                # raw traceback (which can also leak the persist path).
                logger.exception("import_memory tool failed")
                raise RuntimeError(
                    "Memory import failed while writing to the store; "
                    "the bundle was not (fully) saved. Check the server logs."
                ) from exc
            # Any per-item error makes this a failed import — including a
            # partial run that saved some pairs and errored on others. Per the
            # AGENTS.md isError contract "partial failure is failure": returning
            # to_markdown() as a plain string would reach the client as
            # isError:false even though some items did not save. The calling
            # agent needs a structured failure signal, so we raise whenever
            # report.errors is non-empty (not only when report.saved == 0).
            if report.errors:
                # Per-item messages are raw exception text and can carry the
                # on-disk persist path / driver internals; the full detail goes
                # to the server log, the client gets sanitized counts only.
                logger.error(
                    "import_memory: %d item(s) failed (%d saved, %d skipped): %s",
                    len(report.errors),
                    report.saved,
                    report.skipped_duplicate,
                    "; ".join(
                        f"{e.kind}[{e.index}]: {e.message}" for e in report.errors
                    ),
                )
                raise RuntimeError(
                    f"Memory import failed: {len(report.errors)} item(s) errored "
                    f"({report.saved} saved, {report.skipped_duplicate} skipped). "
                    "A partial import is a failure; check the server logs."
                )
            return report.to_markdown()

    # Opt-in, default OFF: the curation surface for the training set. The
    # read-only tools (list/get/export/stats) enumerate memory; the destructive
    # subset (delete/clear/add/update groups) additionally refuses to run on an unauthenticated
    # endpoint unless auth.insecure acknowledges a closed network.
    if cfg.memory.allow_admin_tools:
        from sqllens.memory import (
            MemoryCorruptionError,
            MemoryStore,
            UnknownMemoryGroupsError,
            configured_groups,
        )
        from sqllens.memory import admin as memory_admin
        from sqllens.memory.admin import MemoryNotFoundError
        from sqllens.memory.store import (
            MissingMemoriesError,
            UnreadableMemoryGroupsError,
            run_memory_call,
        )

        # Self-driving memory-administration widget. Gated on the same flag as
        # its backing tools so a host never advertises a widget it can't
        # power — resources/list shows it iff allow_admin_tools is set.
        @_resource(
            _MEMORY_WIDGET_URI,
            mime_type="text/html;profile=mcp-app",
            meta={"ui": {"prefersBorder": True}},
        )
        def memory_admin_widget() -> str:
            return load_widget_html("memory_admin.html")

        admin_store = MemoryStore(cfg)
        # Serialize admin mutations so concurrent add/delete/clear calls can't
        # race the dedup baseline or each other's deletes.
        admin_write_lock = asyncio.Lock()

        # Single source of truth: derive the runtime gate from the MemoryType
        # literal so adding a type can't leave this set stale.
        _VALID_MEMORY_TYPES = set(get_args(memory_admin.MemoryType))

        def _parse_memory_type(value: str | None) -> str | None:
            # JSON null arrives as None; tolerate the string forms a client might
            # send for "all" too. Anything else is a caller error, surfaced as a
            # clear isError rather than silently matching nothing.
            if value is None or value.lower() in ("", "null", "all"):
                return None
            if value not in _VALID_MEMORY_TYPES:
                raise RuntimeError(
                    f"Unknown memory_type {value!r}; expected 'tool_usage', "
                    "'text', or omit for all."
                )
            return value

        def _memory_write_auth() -> None:
            _require_write_auth("memory")

        _json_error = _json_error_result

        @_tool(structured_output=False)
        async def list_memories(
            data_source_id: str,
            memory_type: str | None = None,
            limit: Annotated[int, Field(ge=0, le=1000)] = 1000,
            include_embedding_preview: bool = False,
            cursor: str | None = None,
        ) -> str:
            """List stored memories (newest first), optionally filtered by type.

            ``data_source_id`` is accepted for client-contract stability but is
            advisory: this server serves a single database. ``memory_type`` is
            ``tool_usage``, ``text``, or omitted for all. Returns a JSON object
            ``{"memories": [...], "total": N}``. ``limit`` ranges from 0 to 1000;
            zero returns no rows while still counting all matching memories.

            When ``limit`` is above 0 and older matching memories remain, the
            object also has ``next_cursor``. Send that value back as ``cursor``, with the same
            ``memory_type`` for the whole walk, to get the next page. Stop only
            when ``next_cursor`` is absent, not when a page looks short. A cursor
            that is invalid, or that was issued for another ``memory_type``, is a
            tool error.

            A concurrent managed write aborts listing with a retryable tool error.
            """
            mtype = _parse_memory_type(memory_type)
            try:
                result = await run_memory_call(
                    memory_admin.list_memories,
                    admin_store,
                    memory_type=mtype,
                    limit=limit,
                    include_embedding_preview=include_embedding_preview,
                    cursor=cursor,
                )
            except (memory_admin.MemoryInputError, MemoryChangedError) as exc:
                raise RuntimeError(str(exc)) from None
            except Exception:
                logger.exception("list_memories tool failed")
                raise RuntimeError(
                    "Failed to read the memory store; check the server logs."
                ) from None
            return json.dumps(result)

        @_tool(structured_output=False)
        async def get_memory(data_source_id: str, memory_id: str) -> str | CallToolResult:
            """Fetch one memory by id (including its full embedding).

            Returns the memory's JSON object, or an ``isError`` result with
            ``{"error": ...}`` when no memory has that id.
            """
            try:
                result = await run_memory_call(memory_admin.get_memory, admin_store, memory_id)
            except MemoryNotFoundError:
                return _json_error(
                    {"error": "memory not found", "memory_id": memory_id}
                )
            except Exception:
                logger.exception("get_memory tool failed")
                raise RuntimeError(
                    "Failed to read the memory store; check the server logs."
                ) from None
            return json.dumps(result)

        @_tool(structured_output=False)
        async def delete_memory(
            data_source_id: str, memory_id: str
        ) -> str | CallToolResult:
            """Delete one memory by id (write-guarded — see allow_admin_tools).

            Refuses to run on an unauthenticated endpoint unless auth.insecure
            is set. Returns ``{"deleted": true}``, or an ``isError`` result with
            ``{"deleted": false}`` when no memory has that id.
            """
            _memory_write_auth()
            try:
                async with admin_write_lock:
                    result = await run_memory_call(
                        memory_admin.delete_memory, admin_store, memory_id
                    )
            except MemoryNotFoundError:
                return _json_error(
                    {"deleted": False, "error": "memory not found",
                     "memory_id": memory_id}
                )
            except Exception:
                logger.exception("delete_memory tool failed")
                raise RuntimeError(
                    "Failed to delete from the memory store; check the server logs."
                ) from None
            return json.dumps(result)

        @_tool(structured_output=False)
        async def clear_memories(
            data_source_id: str, memory_type: str | None = None
        ) -> str:
            """Delete all memories, or just one type (write-guarded).

            Refuses to run on an unauthenticated endpoint unless auth.insecure
            is set. ``memory_type`` is ``tool_usage``, ``text``, or omitted for
            all. Returns ``{"deleted_count": N}``.
            """
            _memory_write_auth()
            mtype = _parse_memory_type(memory_type)
            try:
                async with admin_write_lock:
                    result = await run_memory_call(
                        memory_admin.clear_memories, admin_store, memory_type=mtype
                    )
            except Exception:
                logger.exception("clear_memories tool failed")
                raise RuntimeError(
                    "Failed to clear the memory store; check the server logs."
                ) from None
            return json.dumps(result)

        @_tool(structured_output=False)
        async def add_memories(
            data_source_id: str,
            sql_pairs: list[dict[str, Any]] | None = None,
            schema_docs: list[dict[str, Any]] | None = None,
        ) -> str | CallToolResult:
            """Bulk-add curated SQL pairs and schema docs, with server-side dedup.

            ``sql_pairs`` items are ``{"question", "sql"}``; ``schema_docs`` items
            are ``{"content"}``; either may add ``"groups"``, each of which a rule
            set's ``memory_groups`` must list. Each block accepts up to 10,000
            items. A duplicate (already stored or repeated in the batch) creates no
            record and adds its groups to the records it matches. Write-guarded:
            refuses on an unauthenticated endpoint unless auth.insecure is set.

            Returns ``{"saved_count", "updated_count", "duplicate_count",
            "skipped_count", "errors": [{"index", "question", "error"}]}``. Per the
            partial-failure contract, any per-item error makes this an ``isError``
            result (the structured body is still returned so the caller sees which
            rows failed).
            """
            _memory_write_auth()
            try:
                async with admin_write_lock:
                    result = await memory_admin.add_memories(
                        admin_store,
                        sql_pairs=sql_pairs,
                        schema_docs=schema_docs,
                        known_groups=configured_groups(cfg),
                    )
            except memory_admin.MemoryInputError as exc:
                raise RuntimeError(str(exc)) from None
            except UnknownMemoryGroupsError as exc:
                raise RuntimeError(f"Memory add refused: {exc}") from None
            except Exception:
                logger.exception("add_memories tool failed")
                raise RuntimeError(
                    "Failed to write to the memory store; the batch was not "
                    "(fully) saved. Check the server logs."
                ) from None
            # Partial failure is failure: a batch that errored on any row reaches
            # the client as isError, even though some rows may have saved.
            if result["errors"]:
                logger.error(
                    "add_memories: %d item(s) failed (%d saved, %d duplicate)",
                    len(result["errors"]),
                    result["saved_count"],
                    result["duplicate_count"],
                )
                return _json_error(result)
            return json.dumps(result)

        @_tool(structured_output=False)
        async def update_memory_groups(
            data_source_id: str,
            memory_ids: list[str],
            # The SDK's argument model copies these defaults per call, and the
            # body never mutates them; a None default would drop "default: []"
            # from the published schema.
            add: list[str] = [],  # noqa: B006
            remove: list[str] = [],  # noqa: B006
            clear: bool = False,
        ) -> str | CallToolResult:
            """Change the groups of stored memories (write-guarded — see allow_admin_tools).

            For each id in ``memory_ids`` (1 to 1,000, no repeats) it starts from the
            groups stored when the call runs, removes every group when ``clear`` is
            true, then removes each ``remove`` name, then adds each ``add`` name. Each
            ``add`` name must be listed in some rule set's ``memory_groups``; a ``remove``
            name need not be. A memory left with no groups is untagged,
            readable by every rule set. Returns ``{"memories": [{"memory_id",
            "groups"}]}``. Refused input, an unknown id, or (without ``clear``) a
            memory whose groups are unreadable is an ``isError`` result with
            nothing written; so is a failed write-auth check. A memory missing or
            different at read-back is an ``isError`` result naming its id, and
            other listed memories may have been written. Any other failure
            raises an error that names no ids.
            """
            _memory_write_auth()
            try:
                async with admin_write_lock:
                    result = await run_memory_call(
                        memory_admin.update_memory_groups,
                        admin_store,
                        memory_ids=memory_ids,
                        add=add,
                        remove=remove,
                        clear=clear,
                        known_groups=configured_groups(cfg),
                    )
            except memory_admin.MemoryGroupsUpdateError as exc:
                return _json_error({"error": str(exc)})
            except (MissingMemoriesError, UnreadableMemoryGroupsError) as exc:
                return _json_error({"error": str(exc), "memory_ids": exc.memory_ids})
            except memory_admin.MemoryGroupsVerifyError as exc:
                logger.error("update_memory_groups: %s", exc)
                return _json_error({"error": str(exc), "memory_ids": exc.memory_ids})
            except Exception:
                logger.exception("update_memory_groups tool failed")
                raise RuntimeError(
                    "Failed to update memory groups. Listed memories may or may not "
                    "have been changed; reload them to check, and see the server logs."
                ) from None
            return json.dumps(result)

        @_tool(structured_output=False)
        async def export_memories(
            data_source_id: str, format: str = "json"
        ) -> str | CallToolResult:
            """Export the store as a JSON or CSV blob.

            JSON uses the ``{"sql_pairs": [...], "schema_docs": [...]}``
            shape accepted by ``add_memories``. Split larger exports into
            batches of at most 10,000 items per block before adding. Returns
            ``{"format", "data", "warnings", "lossy"}``. JSON carries each
            record's ``groups``; CSV carries none. When ``lossy`` is true (data
            that exists was dropped, groups included) the result is an
            ``isError``, and a
            wholesale-corrupt store fails loudly rather than exporting an empty
            success.
            """
            if format not in ("json", "csv"):
                raise RuntimeError(
                    f"Unknown export format {format!r}; expected 'json' or 'csv'."
                )
            try:
                result = await run_memory_call(
                    memory_admin.export_memories, admin_store, format  # type: ignore[arg-type]
                )
            except MemoryCorruptionError as exc:
                # A wholesale-corrupt store must never serialize as an empty
                # success — distinct, actionable signal, not the generic message.
                logger.error("export_memories aborted: corrupt store baseline")
                raise RuntimeError(
                    f"Memory store looks corrupt: {exc} Export aborted. "
                    "Check the server logs."
                ) from exc
            except Exception:
                logger.exception("export_memories tool failed")
                raise RuntimeError(
                    "Failed to export the memory store; check the server logs."
                ) from None
            # Genuine partial loss — data that EXISTS in the store was dropped
            # from the export (unrepresentable rows, or schema docs absent from a
            # CSV) — is the data-loss trap the isError contract warns of, so it
            # reaches the client as isError (warnings still in the body). A
            # merely-empty store is not loss (nothing existed) and returns
            # success with an explanatory warning, matching the CLI exporter.
            if result["lossy"]:
                return _json_error(result)
            return json.dumps(result)

        @_tool(structured_output=False)
        async def get_memory_stats(data_source_id: str) -> str:
            """Return aggregate memory stats: counts, recent hits, top-hit pairs.

            Shape: ``{"tool_usage_count", "text_count", "total_hits_last_30d",
            "unretrievable_count", "configured_groups", "rule_sets_configured",
            "top_hit_memories": [...]}``.
            ``unretrievable_count`` counts records whose groups no rule set's
            ``memory_groups`` lists; it is 0 without a rule-set file.
            ``configured_groups`` is the sorted names any rule set's
            ``memory_groups`` lists (``[]`` without a rule-set file);
            ``rule_sets_configured`` is whether a rule-set file is loaded.
            """
            rule_sets = cfg.rule_sets.loaded
            try:
                result = await run_memory_call(
                    memory_admin.get_memory_stats,
                    admin_store,
                    known_groups=None if rule_sets is None else rule_sets.memory_groups,
                )
            except Exception:
                logger.exception("get_memory_stats tool failed")
                raise RuntimeError(
                    "Failed to read the memory store; check the server logs."
                ) from None
            return json.dumps(result)

    # Profile-admin surface — opt-in, default OFF. Mirrors the memory-admin
    # block above: a read-only triple (list_profiles, get_profile) plus a
    # write-guarded pair (upsert_profile, delete_profile) that refuses to run
    # on an unauthenticated endpoint unless ``auth.insecure`` acknowledges a
    # closed network. The eager ``profile_store`` singleton above backs
    # both the request path and these admin tools so they share one in-memory
    # cache and the atomic-file-replace write path.
    if cfg.profiles.allow_admin_tools:
        # Same widget/host advertisement contract as the memory-admin widget:
        # gated on the admin flag so a host never sees a widget whose backing
        # tools are off.
        @_resource(
            _CONFIG_WIDGET_URI,
            mime_type="text/html;profile=mcp-app",
            meta={"ui": {"prefersBorder": True}},
        )
        def config_admin_widget() -> str:
            return load_widget_html("config_admin.html")

        # Serialize profile-admin mutations. The underlying ProfileStore
        # already holds its own write lock per call; this lock is a thin
        # outer guard around the *call* so the cache-mutation-plus-disk-write
        # the store performs cannot be interleaved with a sibling write
        # against the same shared store instance from a different admin tool.
        # Body validation (``Profile.model_validate``) deliberately stays
        # OUTSIDE this lock — it is a pure function on the request input and
        # holds no reference to the store.
        profile_admin_lock = asyncio.Lock()

        def _profile_write_auth() -> None:
            _require_write_auth("profile")

        _profile_error = _json_error_result

        def _profile_name_error(name: str) -> CallToolResult | None:
            try:
                validate_profile_name(name)
            except ProfileNameError as exc:
                return _profile_error({"error": str(exc)})
            return None

        # Bounds derived from the live Profile pydantic model so the wire
        # shape (and the widget's bounded inputs) cannot drift from the
        # validator the upsert path enforces. Adding a fifth knob to
        # ``Profile`` makes the bounds surface here pick it up automatically
        # via ``_profile_field_bounds``; the sibling ``base`` dict in
        # ``list_profiles`` below hardcodes the four field names and must be
        # extended by hand.
        _PROFILE_BOUNDS = _profile_field_bounds()

        @_tool(structured_output=False)
        async def list_profiles() -> str | CallToolResult:
            """List stored named profiles plus base-config values and per-knob bounds.

            Returns ``{"default_name": "default", "base": {...}, "bounds":
            {...}, "profiles": [{"name": ..., "knobs": {...}}, ...]}``. No
            secrets, no DB URL — the response is safe to render in a widget
            and to log. When the underlying store failed to load (corrupt
            JSON, unreadable file, malformed entries), the same payload is
            returned as an ``isError`` with a top-level ``"warning"`` so a
            non-LLM client cannot mistake the empty / partial listing for a
            clean state. Mirrors the discipline ``export_memories`` applies
            to a lossy export.
            """
            store = profile_store
            profiles_view: list[dict[str, Any]] = []
            for name, p in sorted(store.list_profiles().items()):
                profiles_view.append(
                    {"name": name, "knobs": p.model_dump(exclude_none=True)}
                )
            payload: dict[str, Any] = {
                "default_name": DEFAULT_PROFILE_NAME,
                "base": {
                    "show_details": cfg.agent.show_details,
                    "max_tool_iterations": cfg.agent.max_tool_iterations,
                    "max_rows": cfg.database.max_rows,
                    "similarity_threshold": cfg.memory.similarity_threshold,
                },
                "bounds": _PROFILE_BOUNDS,
                "profiles": profiles_view,
            }
            if store.load_error:
                payload["warning"] = store.load_error
                return _profile_error(payload)
            return json.dumps(payload)

        @_tool(structured_output=False)
        async def get_profile(name: str) -> str | CallToolResult:
            """Fetch one named profile by name.

            Names must be 1-64 characters from ``[A-Za-z0-9_.-]``.

            Returns the profile's JSON object, or an ``isError`` result with
            ``{"error": "profile not found", "name": ...}`` when no profile
            has that name. Per AGENTS.md's isError discipline an unknown name
            is a failed lookup, not a green ``null``. When the underlying
            store failed to load, a degraded-store ``isError`` is returned
            instead — a plain "not found" against a corrupt store would
            silently mask the real reason the profile is unreachable.
            """
            if error := _profile_name_error(name):
                return error
            store = profile_store
            if store.load_error:
                return _profile_error(
                    {
                        "error": "profile store is in a degraded state",
                        "warning": store.load_error,
                        "name": name,
                    }
                )
            profile = store.get(name)
            if profile is None:
                return _profile_error(
                    {"error": "profile not found", "name": name}
                )
            return json.dumps(
                {"name": name, "knobs": profile.model_dump(exclude_none=True)}
            )

        @_tool(structured_output=False)
        async def upsert_profile(
            name: str, knobs: dict[str, Any]
        ) -> str | CallToolResult:
            """Create or replace ``name`` with ``knobs`` (write-guarded).

            Names must be 1-64 characters from ``[A-Za-z0-9_.-]``.

            ``knobs`` is a dict of the four profile fields; omit a field to
            mean "inherit from base config". Refuses on an unauthenticated
            endpoint unless ``auth.insecure`` is set. Returns the saved
            profile; an out-of-bounds value or unknown field returns
            ``isError`` with a structured ``{"error": ...}`` body — never a
            success that merely reports the failure.
            """
            _profile_write_auth()
            if error := _profile_name_error(name):
                return error
            if not isinstance(knobs, dict):
                return _profile_error(
                    {"error": "knobs must be a JSON object"}
                )
            try:
                profile = Profile.model_validate(knobs)
            except ValidationError as exc:
                # Narrow catch: a broader `except Exception` would route
                # genuinely unexpected failures (an environmental import
                # error, a future pydantic refactor) through the
                # "invalid profile body" message, sending operators on a
                # phantom-validation chase. Pydantic raises ValidationError
                # for body-shape problems; anything else is real signal and
                # should reach the server log via the broad-except branch
                # below on store.upsert (or surface through the
                # _tool_errors wrapper if it escapes here).
                return _profile_error(
                    {"error": f"invalid profile body: {exc}"}
                )
            store = profile_store
            try:
                async with profile_admin_lock:
                    saved = await store.upsert(name, profile)
            except ProfileNameError as exc:
                return _profile_error({"error": str(exc)})
            except Exception:
                logger.exception("upsert_profile tool failed")
                raise RuntimeError(
                    "Failed to write the profile store; check the server logs."
                ) from None
            return json.dumps(
                {"name": name, "knobs": saved.model_dump(exclude_none=True)}
            )

        @_tool(structured_output=False)
        async def delete_profile(name: str) -> str | CallToolResult:
            """Delete the named profile (write-guarded).

            Names must be 1-64 characters from ``[A-Za-z0-9_.-]``.

            The reserved ``default`` name cannot be deleted; the call returns
            ``isError`` with a clear message. An unknown name also returns
            ``isError``. Refuses on an unauthenticated endpoint unless
            ``auth.insecure`` is set. A degraded store (load failed) returns
            ``isError`` rather than a misleading "not found" — see
            ``get_profile`` for the same short-circuit rationale.
            """
            _profile_write_auth()
            if error := _profile_name_error(name):
                return error
            if name == DEFAULT_PROFILE_NAME:
                return _profile_error(
                    {"error": "cannot delete the reserved 'default' profile",
                     "name": name}
                )
            store = profile_store
            if store.load_error:
                return _profile_error(
                    {
                        "error": "profile store is in a degraded state",
                        "warning": store.load_error,
                        "name": name,
                    }
                )
            try:
                async with profile_admin_lock:
                    await store.delete(name)
            except ProfileNameError as exc:
                return _profile_error({"error": str(exc)})
            except KeyError:
                return _profile_error(
                    {"error": "profile not found", "name": name}
                )
            except Exception:
                logger.exception("delete_profile tool failed")
                raise RuntimeError(
                    "Failed to delete from the profile store; check the server logs."
                ) from None
            return json.dumps({"deleted": True, "name": name})

    # Opt-in, default OFF, read-only. No caller check beyond the server's
    # authentication: visibility ["app"] only asks a host to keep the tool out
    # of the model's tool list.
    if cfg.access_rules.allow_admin_tools:
        from sqllens.access_rules import access_rules_json

        @_resource(
            _ACCESS_RULES_WIDGET_URI,
            mime_type="text/html;profile=mcp-app",
            meta={"ui": {"prefersBorder": True}},
        )
        def access_rules_widget() -> str:
            return load_widget_html("access_rules.html")

        @_tool(structured_output=False, meta={"ui": {"visibility": ["app"]}})
        async def get_access_rules() -> str | CallToolResult:
            """List the row-level-security rules and rule sets this server process loaded.

            Read-only. Returns JSON with ``loaded_at`` (when the configuration
            holding these rules loaded, ISO 8601 UTC), ``flat_rls`` (each
            ``[[rls]]`` rule), ``rule_set_file`` (path, SHA-256 of the bytes
            read at load, binding, metadata key names, catalog-check state and
            each rule set with its source, refusal state and tables), and
            ``empty``. Every number and rule value is ``{"type", "text"}``.
            Returns ``isError`` when ``rule_sets.file`` is set but was never
            loaded, or when the configuration was never validated.
            """
            # Built from the cfg the guards were built from; re-reading the
            # files here could describe rules this process does not enforce.
            try:
                return access_rules_json(cfg)
            except RuntimeError as exc:
                return _json_error_result({"error": str(exc)})

    return mcp


def run(cfg: Config) -> None:
    """Start the MCP server with the configured transport."""
    if cfg.server.transport == "stdio":
        mcp = build_server(cfg)
        mcp.run()
    elif cfg.server.transport == "http":
        # Imported lazily so stdio mode doesn't pay for uvicorn at startup.
        from sqllens.transport.http import run as run_http

        run_http(cfg)
    else:
        raise ValueError(f"unknown transport: {cfg.server.transport}")
