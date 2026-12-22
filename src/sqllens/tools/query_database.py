# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""``query_database`` MCP tool implementation.

``server.py`` registers the tool on the MCP SDK's ``MCPServer``
(``mcp.server.mcpserver``, mcp 2.x). Its ``_tool_errors`` wrapper converts
any exception from this module to the SDK's ``ToolError``, which the SDK maps
to an ``isError: true`` result whose client text is
``Error executing tool query_database: <message>``. Our contract is therefore
the *raised message* (the categorized text below), which the client receives
as the suffix after that wrapper prefix — the category split stays observable
because the forms here remain mutually distinguishable under it.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from sqllens.agent import Agent, RequestContext
from sqllens.agent.core.user import User
from sqllens.config import RESERVED_METADATA_KEYS, Config
from sqllens.conversation_store import ConversationOwnerMismatchError
from sqllens.profiles import ProfileStore, resolve_effective_settings
from sqllens.rule_sets import (
    REFUSED_CONVERSATION_OWNER,
    RuleSetRequestError,
    RuleSetSelection,
    audit_line,
    ensure_catalog_confirmed,
    refusal_log_fields,
    reset_kept_metadata_keys,
    reset_rule_set_selection,
    select_rule_set,
    set_kept_metadata_keys,
    set_rule_set_selection,
)
from sqllens.runtime import (
    EffectiveSettings,
    reset_effective_settings,
    set_effective_settings,
)
from sqllens.safety import RlsError, UnsafeSqlError, sqlglot_dialect_for_url
from sqllens.tools._agent import get_agent, prime_agent
from sqllens.tools._format import build_agent_trace, components_to_blocks

# ``prime_agent`` lives in ``tools/_agent.py`` but the transport-layer warmup
# (``transport/http.py``) and several tests import it from here — keep it in
# ``__all__`` so it is a stable re-export, not an implementation detail.
__all__ = [
    "AgentRunError",
    "prime_agent",
    "query_database_impl",
    "query_database_impl_with_widgets",
]

logger = logging.getLogger("sqllens.tools.query_database")


class AgentRunError(RuntimeError):
    """An agent-reported query failure that may carry a step-by-step trace.

    Subclasses ``RuntimeError`` so the established error taxonomy is unchanged:
    callers that only catch ``RuntimeError`` and read
    the message keep working byte-for-byte. The extra ``agent_trace`` rides
    alongside the message so the server can attach it to the ``isError`` result's
    ``_meta`` when ``agent.show_details`` is on. It is ``None`` when details are
    off — in which case the server re-raises and the SDK formats the failure
    exactly as before, with no trace leaked into a details-off deployment —
    unless ``agent.show_conversation_footer`` is off, or
    ``agent.return_executed_sql`` is on and the turn sent a statement to MySQL,
    when the server returns an ``isError`` result carrying the conversation id
    in ``_meta`` instead.

    ``query_info`` retains captured SQL for the verification runner, under
    the same resolved ``show_details`` gate as the trace.
    """

    def __init__(
        self,
        message: str,
        *,
        agent_trace: dict | None = None,
        query_info: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.agent_trace = agent_trace
        self.query_info = query_info

# Client-facing error taxonomy. The MCP wrapper collapses every failure into
# one ``isError: true`` result, so the *message* is the only category signal
# the caller gets — keep every form named here so the split stays observable
# in one place:
#  - tool-internal / infrastructure failures get the stable sanitized message
#    (driver exceptions carry host/port/db/role; the full traceback is logged
#    server-side instead of echoed to the MCP client),
#  - SQL-execution failures the agent reported get a recognizable prefix,
#  - ``UnsafeSqlError`` is surfaced verbatim — issue #91 mandates the original
#    safety message reach the client unaltered, so this form is deliberately
#    *not* prefixed; it stays distinguishable by its own recognizable text
#    ("refusing to execute non-SELECT SQL: ..."), not by a constant prefix,
#  - a turn run while the agent's memory store could not be opened gets the
#    fixed memory-unavailable message, which must never carry the persist
#    path or the Chroma exception text (the exception, which can name the
#    path, is logged server-side instead).
_INTERNAL_ERROR_MESSAGE = "internal error; see server logs"
_SQL_EXECUTION_ERROR_PREFIX = "SQL execution error: "
_MEMORY_UNAVAILABLE_MESSAGE = (
    "Memory store unavailable: the vector memory store could not be opened, so the "
    "answer would have been produced without saved memory. Check that "
    "memory.persist_dir and the files in it are writable by the server process, "
    "then check the server logs."
)

# Internal agent-control keys that the agent reads off
# ``request_context.metadata`` (e.g. ``starter_ui_request`` at
# agent/core/agent/agent.py, ``ui_features_available`` injected into the tool
# context). Caller-supplied MCP ``_meta`` now flows into that same mapping for
# row-level-security dynamic values, so these keys are stripped at the boundary
# — untrusted request metadata must not be able to steer internal agent
# control flow, only supply RLS predicate values. The same set is also forbidden
# at config load for ``value_from_metadata`` (see sqllens.config) so a typo
# cannot create a rule that always resolves to a key that will always be
# stripped here. Single source of truth lives in sqllens.config.
_RESERVED_METADATA_KEYS = RESERVED_METADATA_KEYS


def strip_reserved_metadata(metadata: Mapping[str, Any] | None) -> dict[str, Any]:
    """Drop reserved internal-control keys from caller-supplied MCP metadata.

    Untrusted request metadata must not be able to steer internal agent control
    flow (only supply RLS predicate values), so the reserved keys are stripped
    at the boundary. The comprehension also copies, so a caller's mapping can't
    be mutated downstream, and an absent/empty mapping yields ``{}`` —
    preserving the prior empty-context behaviour byte-for-byte. Shared by both
    tool wrappers so the strip is defined once.
    """
    return {
        k: v
        for k, v in (metadata or {}).items()
        if k not in _RESERVED_METADATA_KEYS
    }


@dataclass
class _ConversationQueueEntry:
    """One conversation id's turn lock plus its live user count.

    ``users`` counts holders *and* waiters, not just the holder, so the entry
    survives until the last interested call has let go. Counting only holders
    would let the entry be deleted while a waiter was still parked inside
    ``acquire`` on its lock, and the next call would mint a *second* lock for
    the same conversation id — two calls would then run concurrently on one
    conversation, which is the overlap the queue exists to prevent.
    """

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


# Per-conversation turn locks, keyed by conversation id. Created on demand and
# deleted as soon as no call holds or awaits them, so a long-running server
# accumulates no entry per conversation ever seen (the conversation *store* is
# separately LRU-bounded; this registry is bounded by concurrency instead).
#
# Safe as plain dict mutations: every read-modify-write below runs on the event
# loop with no intervening ``await``, so no other task can interleave. The agent
# loop and the conversation store stay on the event loop for exactly this
# reason. Work that does run on worker threads (SQL driver calls, ChromaDB
# memory calls) never touches this registry.
_CONVERSATION_QUEUES: dict[str, _ConversationQueueEntry] = {}


def _release_queue_entry(conversation_id: str, entry: _ConversationQueueEntry) -> None:
    """Drop one user of ``entry``, deleting it once nobody is left.

    The identity re-check (``is entry``) keeps a late release from deleting a
    *successor* entry: if this entry was already removed and a new call minted
    a fresh one for the same id, that new entry has its own users and must not
    be collected by this one's bookkeeping.
    """
    entry.users -= 1
    if entry.users <= 0 and _CONVERSATION_QUEUES.get(conversation_id) is entry:
        del _CONVERSATION_QUEUES[conversation_id]


@asynccontextmanager
async def _conversation_turn(conversation_id: str | None) -> AsyncIterator[str | None]:
    """Serialize agent runs that share ``conversation_id``.

    Yields the queued conversation id when the turn lock was taken, or None
    when the call runs unqueued — so the caller gets the id it should roll back
    and the queued/unqueued decision in one value. Unqueued is the
    ``conversation_id is None`` case only: the agent then mints a private id
    that no other caller can name, so no second call can ever target the same
    conversation and there is nothing to serialize or roll back. The MCP server
    layer always passes a concrete id (``server.py`` mints one when the caller
    sends none), so the unqueued path is reached by direct ``_impl`` callers
    alone.

    Cancellation while parked in ``acquire`` releases this call's claim on the
    entry before propagating, so a cancelled waiter leaves no entry behind.
    """
    if conversation_id is None:
        yield None
        return

    entry = _CONVERSATION_QUEUES.get(conversation_id)
    if entry is None:
        entry = _ConversationQueueEntry()
        _CONVERSATION_QUEUES[conversation_id] = entry
    entry.users += 1

    try:
        await entry.lock.acquire()
    except BaseException:
        # Includes the cancellation of a call still waiting for its turn.
        _release_queue_entry(conversation_id, entry)
        raise

    try:
        yield conversation_id
    finally:
        entry.lock.release()
        _release_queue_entry(conversation_id, entry)


async def _check_conversation_owner(
    agent: Any, request_context: RequestContext, conversation_id: str
) -> None:
    """Refuse a request whose identity differs from the one that started the conversation.

    Raises ``RuleSetRequestError`` on a mismatch, before the agent runs, so the
    stored conversation keeps its history for its owner. A store with no
    ``owner_id`` lookup, or a resolver or store that raises, fails closed with
    the sanitized internal error.
    """
    owner_lookup = getattr(agent.conversation_store, "owner_id", None)
    try:
        if owner_lookup is None:
            raise TypeError(
                f"{type(agent.conversation_store).__name__} has no owner_id lookup"
            )
        user = await agent.user_resolver.resolve_user(request_context)
        owner = owner_lookup(conversation_id)
    except Exception as e:
        logger.exception("conversation owner check failed")
        raise RuntimeError(_INTERNAL_ERROR_MESSAGE) from e
    if owner is not None and owner != user.id:
        raise RuleSetRequestError(REFUSED_CONVERSATION_OWNER)


async def _conversation_baseline(
    agent: Any, request_context: RequestContext, conversation_id: str
) -> tuple[User, int]:
    """Resolve the request's user and the conversation's current message count.

    Read after the turn lock is held and before the agent run, so the count is
    the history as it stood when this call's turn began — including the
    messages of any earlier call on the same id that has already finished. The
    pair is what the cancellation handler rolls back to and where the
    unanswered-``tool_use`` trim starts scanning. A conversation the agent has
    not created yet counts zero.
    """
    user = await agent.user_resolver.resolve_user(request_context)
    conversation = await agent.conversation_store.get_conversation(
        conversation_id, user
    )
    return user, 0 if conversation is None else len(conversation.messages)


def _tool_use_ids(message: Any) -> set[str | None]:
    """Every tool-use id an assistant message carries.

    Both sources count: the Anthropic request builder replays an assistant
    message from ``provider_content`` when it has one, so its ``tool_use``
    blocks reach the API even when ``tool_calls`` is empty.
    """
    ids: set[str | None] = {call.id for call in message.tool_calls or ()}
    for block in message.provider_content or ():
        if isinstance(block, dict) and block.get("type") == "tool_use":
            # A block with no id is kept as None: it is answered only by a
            # tool message whose tool_call_id is also None.
            ids.add(block.get("id"))
    return ids


def _first_unanswered_tool_use(messages: list[Any], start: int) -> int | None:
    """Index of the earliest assistant message from ``start`` with an unanswered tool use.

    A tool use is answered when a ``role="tool"`` message carrying its id sits
    in the run of tool messages directly after the assistant message.
    """
    for index in range(start, len(messages)):
        message = messages[index]
        if message.role != "assistant":
            continue
        ids = _tool_use_ids(message)
        if not ids:
            continue
        answered: set[str | None] = set()
        for following in messages[index + 1 :]:
            if following.role != "tool":
                break
            answered.add(following.tool_call_id)
        if not ids <= answered:
            return index
    return None


async def _trim_unanswered_tool_use(
    agent: Any, conversation_id: str, user: User, start: int
) -> None:
    """Cut a finished call's history back to before its first unanswered tool use.

    Runs when a call ends without cancellation, still inside the turn lock. The
    agent saves an assistant ``tool_use`` before its tools run and their
    results after, so a call that stopped in between leaves a ``tool_use``
    the Anthropic API rejects on every later request in this conversation.
    Only messages from ``start`` (this call's baseline) are scanned, so an
    earlier call's history is never cut.

    The read, the scan of the stored messages and the ``truncate_messages``
    call are each guarded and logged at ERROR, as is a store with no
    ``truncate_messages``, because the caller is about to return or raise the
    call's own result, which must not be replaced by a cleanup failure.
    """
    store = agent.conversation_store
    try:
        conversation = await store.get_conversation(conversation_id, user)
    except Exception:
        logger.exception(
            "query_database call on conversation %s: could not check for an "
            "unanswered tool_use; conversation store %s raised from "
            "get_conversation",
            conversation_id,
            type(store).__name__,
        )
        return
    if conversation is None:
        return
    try:
        cut = _first_unanswered_tool_use(conversation.messages, start)
    except Exception:
        logger.exception(
            "query_database call on conversation %s: could not check for an "
            "unanswered tool_use; a message read from conversation store %s "
            "could not be scanned",
            conversation_id,
            type(store).__name__,
        )
        return
    if cut is None:
        return
    removed = len(conversation.messages) - cut
    truncate = getattr(store, "truncate_messages", None)
    if truncate is None:
        logger.error(
            "query_database call on conversation %s left an unanswered tool_use "
            "that was not removed: conversation store %s has no "
            "truncate_messages; the next call on this conversation will be "
            "rejected by the model API",
            conversation_id,
            type(store).__name__,
        )
        return
    try:
        removed_any = truncate(conversation_id, user.id, cut)
    except ConversationOwnerMismatchError:
        logger.error(
            "query_database call on conversation %s left an unanswered tool_use "
            "that was not removed: conversation store %s raised "
            "ConversationOwnerMismatchError from truncate_messages (the "
            "conversation belongs to a different user than the one the call "
            "resolved); the next call on this conversation will be rejected by "
            "the model API",
            conversation_id,
            type(store).__name__,
        )
        return
    except Exception:
        logger.exception(
            "query_database call on conversation %s left an unanswered tool_use "
            "that was not removed: conversation store %s raised from "
            "truncate_messages; the next call on this conversation will be "
            "rejected by the model API",
            conversation_id,
            type(store).__name__,
        )
        return
    if not removed_any:
        logger.error(
            "query_database call on conversation %s left an unanswered tool_use "
            "that was not removed: conversation store %s truncate_messages "
            "removed nothing; the next call on this conversation will be "
            "rejected by the model API",
            conversation_id,
            type(store).__name__,
        )
        return
    logger.warning(
        "query_database call on conversation %s ended with an unanswered "
        "tool_use; removed %d message(s) from its history",
        conversation_id,
        removed,
    )


def _rollback_conversation(
    agent: Any, conversation_id: str, user_id: str, length: int, reason: str = "cancelled"
) -> None:
    """Remove a call's messages, synchronously.

    Two callers: a cancelled call (``reason="cancelled"``) and a call that ran
    while the memory store could not be opened (``reason="memory-unavailable"``);
    ``reason`` names which one in the log lines below. Must not suspend: the
    cancelled caller is already inside a cancelled task, where a suspending
    ``await`` would never resume and the rollback would silently not happen.
    ``BoundedConversationStore.truncate_messages`` is synchronous for exactly
    this call site.

    ``agent.conversation_store`` is read unguarded: ``Agent.__init__`` always
    sets it, and ``_conversation_baseline`` already dereferenced it before the
    run. The method lookup *and the call itself* are both guarded, because the
    ``ConversationStore`` ABC does not declare ``truncate_messages`` — an
    embedder that constructs ``Agent`` with a different store (the framework's
    own ``MemoryConversationStore``, say) reaches a missing method, and one
    whose own implementation raises reaches the second guard. Each logs at ERROR
    naming the store class rather than raising, because the cancelled caller is
    propagating a cancellation, and the memory-unavailable caller raises its
    structured error right after, and neither may be replaced by a different
    exception — and a swallowed rollback would
    otherwise leave the next call on this conversation reading a half-finished
    turn's messages with no signal at all.
    """
    store = agent.conversation_store
    truncate = getattr(store, "truncate_messages", None)
    if truncate is None:
        logger.error(
            "%s query_database call on conversation %s was not rolled "
            "back: conversation store %s has no synchronous truncate_messages; "
            "the next call on this conversation will see that call's "
            "messages",
            reason,
            conversation_id,
            type(store).__name__,
        )
        return
    try:
        rolled_back = truncate(conversation_id, user_id, length)
    except ConversationOwnerMismatchError:
        # Unlike the "nothing to roll back" outcomes below, the messages are
        # still there. Not reachable with the shipped _StaticUserResolver,
        # which always resolves the same user.
        logger.error(
            "%s query_database call on conversation %s was not rolled "
            "back: the conversation belongs to a different user than the one "
            "the call resolved; the next call on this conversation will see "
            "that call's messages",
            reason,
            conversation_id,
        )
        return
    except Exception:
        # Same rationale as the missing-method branch above: the caller is
        # propagating a cancellation (or its own structured error) that must not
        # be replaced by a different exception, so a store whose
        # truncate_messages raises is logged at ERROR rather than allowed to
        # escape and displace the CancelledError or AgentRunError with nothing
        # recording that the rollback did not happen. Apart from
        # the owner mismatch handled above, the shipped BoundedConversationStore
        # raises only ValueError for a negative length, which this caller's
        # len()-derived baseline cannot produce, so this is unreachable with the
        # default wiring.
        logger.exception(
            "%s query_database call on conversation %s was not rolled "
            "back: conversation store %s raised from truncate_messages; the "
            "next call on this conversation will see that call's "
            "messages",
            reason,
            conversation_id,
            type(store).__name__,
        )
        return
    if rolled_back:
        logger.info(
            "%s query_database call: rolled conversation %s back to %d "
            "message(s)",
            reason,
            conversation_id,
            length,
        )
    else:
        # Not an error: a conversation evicted mid-call, or one the
        # call never got far enough to append to, has nothing to restore.
        logger.info(
            "%s query_database call on conversation %s: nothing to roll "
            "back (unknown/evicted id, or already at %d message(s))",
            reason,
            conversation_id,
            length,
        )


AS_WRITTEN_NOTE_LINE = (
    "-- SQL Lens applies this server's access rules to queries before running them, "
    "so the query that ran can differ from this text."
)


def has_rewriting_guard(cfg: Config) -> bool:
    """Whether a guard rewrites the model's SQL before it runs.

    True when a rule-set file is loaded or at least one ``[[rls]]`` rule is
    configured: the two cases in which ``build_agent`` wires a rewriting guard.
    """
    return cfg.rule_sets.loaded is not None or bool(cfg.rls)


def _as_written_sql(sql: str) -> str:
    return f"{AS_WRITTEN_NOTE_LINE}\n{sql}"


def outgoing_query_info(query_info: dict, *, as_written: bool) -> dict:
    """The ``_meta["sqllens/query"]`` value for ``query_info``.

    With ``as_written``, a copy whose ``sql`` starts with the note line and
    which carries ``"as_written": True``. Never mutates ``query_info``: the
    verify-memory runner compares its ``sql`` with golden SQL, and sqlglot's
    comparison keeps comments.
    """
    sql = query_info.get("sql")
    if not as_written or not sql:
        return query_info
    return {**query_info, "sql": _as_written_sql(sql), "as_written": True}


def _append_sql_block(
    markdown: str, query_info: dict | None, *, as_written: bool = False
) -> str:
    """Append the model's SQL as a fenced ``sql`` block (text fallback).

    Structured ``query_info`` in ``_meta`` is the source of truth; this is the
    plain-text rendering for non-apps clients. Falsy ``query_info`` returns
    markdown unchanged byte-for-byte (show_details off / no SQL ran). With
    ``as_written`` (a rewriting guard is configured) the heading is
    ``**Query as written:**`` and the note line precedes the SQL; otherwise the
    heading is ``**Executed SQL:**``.
    """
    if not query_info:
        return markdown
    sql = query_info.get("sql")
    if not sql:
        return markdown
    heading = "Executed SQL"
    if as_written:
        heading, sql = "Query as written", _as_written_sql(sql)
    fence = "`" * max(3, 1 + max((len(run) for run in re.findall(r"`+", sql)), default=0))
    return f"{markdown}\n\n**{heading}:**\n\n{fence}sql\n{sql}\n{fence}"


async def query_database_impl(
    cfg: Config,
    question: str,
    *,
    metadata: Mapping[str, Any] | None = None,
    conversation_id: str | None = None,
    profile: str | None = None,
    profile_store: ProfileStore | None = None,
) -> str:
    """Translate ``question`` to SQL, execute, and return a Markdown answer.

    Backwards-compatible wrapper over :func:`query_database_impl_with_widgets`
    that drops the structured payloads. The error taxonomy, sanitization, and
    exact raised messages are identical — they live in the sibling below.
    """
    markdown, _, _, _, _ = await query_database_impl_with_widgets(
        cfg,
        question,
        metadata=metadata,
        conversation_id=conversation_id,
        profile=profile,
        profile_store=profile_store,
    )
    return markdown


async def query_database_impl_with_widgets(
    cfg: Config,
    question: str,
    *,
    metadata: Mapping[str, Any] | None = None,
    metadata_discarded: bool = False,
    conversation_id: str | None = None,
    profile: str | None = None,
    profile_store: ProfileStore | None = None,
    agent: Agent | None = None,
) -> tuple[str, list[dict], dict | None, dict | None, dict | None]:
    """Translate ``question`` to SQL, execute, return ordered ``blocks`` + ``memory_info``.

    Returns ``(markdown, blocks, query_info, memory_info, agent_trace)``.

    The single agent path behind the consolidated ``query_database`` MCP tool.
    One ``agent.send_message`` run is buffered and collapsed in a single pass by
    :func:`~sqllens.tools._format.components_to_blocks`, which yields the
    Markdown answer (interleaved DataFrame tables, deliberate prose, and chart
    placeholders) and the ordered ``blocks`` array — one typed block per
    DataFrame, chart, or answer-marked TEXT in stream order (a one-row
    DataFrame of at most four columns that fits the size budget becomes a
    text block rather than a table block). A DataFrame from a schema-
    introspection query, classified under the configured database's sqlglot
    dialect, adds no block: only the agent sees it. The blocks array
    is the single structured-data channel: apps-aware hosts render each block
    in order, and ``server.py`` attaches it to ``_meta["sqllens/blocks"]``.

    While a rule-set file is configured, a ``RuleSetRequestError`` raised
    before the agent runs (the five request classes, the conversation-owner
    check, the existence check) is logged once at WARNING with its class and
    the kept ``_meta`` key names, or, when ``metadata_discarded`` says the
    server dropped the request's ``_meta`` for exceeding its limits, with that
    note instead. Every call then writes one INFO ``rule-set audit:`` line on
    any ending, cancellation included: ``served``, ``refused: <class>`` or
    ``failed``, with the rule set, account ID and user ID that passed their
    checks. Without a rule-set file neither line is written.

    Invalid non-empty profile names raise ``ProfileNameError`` before agent work.
    Tool-internal failures raise
    ``_INTERNAL_ERROR_MESSAGE``, agent-reported SQL failures raise
    ``_SQL_EXECUTION_ERROR_PREFIX + answer`` (as an :class:`AgentRunError`),
    a turn finished while the agent memory reports an ``open_error`` raises
    ``_MEMORY_UNAVAILABLE_MESSAGE`` (as an :class:`AgentRunError`, after the
    turn's messages are removed from the conversation history),
    and ``UnsafeSqlError`` is re-raised verbatim. ``blocks`` is an empty list
    on the error path and on a turn that produced no structured artifacts;
    callers attach it to ``_meta`` only when non-empty.

    ``query_info`` carries the SQL the agent wrote when the **resolved
    profile's** ``show_details`` is on, ``None`` otherwise — and when present,
    the same SQL is also appended to ``markdown`` as a fenced ``sql`` block so
    plain-text clients see it too (under a rewriting guard the block, but never
    ``query_info``, carries the note line; see ``_append_sql_block``). The gate is the per-request
    ``effective.show_details``; a profile can flip it on for one request
    without ``cfg.agent.show_details`` ever being true.

    ``memory_info`` carries the aggregate memory hit/miss signal whenever a
    memory search *completes* (a hit or a miss) this turn. It is ``None`` when
    only a search error occurred (no card emitted); on the agent error path the
    function raises before returning anything at all. It is surfaced regardless
    of the resolved ``show_details`` and flows to ``_meta["sqllens/memory_info"]``
    via ``server.py`` — the structured channel is the single source of truth
    for the hit/miss signal.

    ``agent_trace`` is the structured step-by-step trace of the agent loop —
    per-tool name, arguments, status, duration, and on-failure error, plus the
    derived ``terminal_error`` — assembled by
    :func:`~sqllens.tools._format.build_agent_trace` from the same component
    stream. It is built only when the resolved profile's ``show_details``
    (``effective.show_details``) is on (``None`` otherwise), so a deployment
    whose base config has ``show_details=False`` and whose callers do not
    select a profile that turns it on is byte-for-byte unchanged. On the
    agent-error path the function raises :class:`AgentRunError`, carrying this
    same trace on ``.agent_trace`` so the server can attach it to the
    ``isError`` result; the three tool-failure / timeout / LLM-error terminal
    reasons all surface there, while the max-iteration reason surfaces on the
    success path (the agent answers, so no error is raised).

    ``conversation_id`` is threaded into ``send_message`` so a follow-up turn
    loads the prior ``Conversation`` (its message history) and the agent can
    answer its own clarifying question. ``None`` lets the agent mint a fresh id
    internally; the MCP server layer mints and returns a stable id to the caller.

    ``agent`` overrides the process-wide singleton from
    :func:`~sqllens.tools._agent.get_agent`. ``None`` (every MCP request path)
    uses the singleton. ``sqllens verify-memory`` passes its own agent, built
    with ``build_agent(..., allow_memory_writes=False)``, so the verification
    run goes through this exact pipeline without the cached agent's memory
    write tools. Callers supplying an agent must build it from the same
    ``cfg`` passed here so its guards and request settings agree.
    """
    # Resolve the named profile into an EffectiveSettings and publish it on
    # the ContextVar BEFORE the agent is invoked, so every downstream shaping
    # site (each integration runner's fetchmany cap, RowCapRunner, the agent
    # run-loop iteration cap, the search-memory threshold fallback) reads the
    # request-local value. An unknown valid or omitted profile name resolves through
    # ``default`` to base config. Invalid non-empty names fail before agent work.
    # While a rule-set file is configured, the five request classes run first,
    # before the named-profile lookup, so a refused request does no other work.
    rule_sets = cfg.rule_sets.loaded
    if rule_sets is None:
        return await _query_database_turn(
            cfg, question, None, metadata=metadata, conversation_id=conversation_id,
            profile=profile, profile_store=profile_store, agent=agent,
        )
    kept = strip_reserved_metadata(metadata)
    outcome = "failed"
    identity: dict[str, Any] = {}
    keys_token = set_kept_metadata_keys(tuple(kept))
    try:
        try:
            try:
                selection = select_rule_set(rule_sets, kept)
            except RuleSetRequestError as e:
                identity = {
                    "rule_set": e.rule_set, "account_id": e.account_id, "user_id": e.user_id
                }
                raise
            identity = {
                "rule_set": selection.name,
                "account_id": selection.account_id,
                "user_id": selection.user_id,
            }
            result = await _query_database_turn(
                cfg, question, selection, metadata=metadata,
                conversation_id=conversation_id, profile=profile,
                profile_store=profile_store, agent=agent,
            )
        except RuleSetRequestError as e:
            outcome = f"refused: {e.refusal_class}"
            logger.warning(
                "rule-set request refused: %s",
                refusal_log_fields(
                    e.refusal_class, kept, metadata_discarded=metadata_discarded
                ),
            )
            raise
        outcome = "served"
        return result
    finally:
        # Every other ending, a cancellation included, keeps ``outcome`` at
        # "failed"; the line must be written here, not after a return.
        logger.info("%s", audit_line(outcome, **identity))
        reset_kept_metadata_keys(keys_token)


async def _query_database_turn(
    cfg: Config,
    question: str,
    selection: RuleSetSelection | None,
    *,
    metadata: Mapping[str, Any] | None,
    conversation_id: str | None,
    profile: str | None,
    profile_store: ProfileStore | None,
    agent: Agent | None,
) -> tuple[str, list[dict], dict | None, dict | None, dict | None]:
    """Run one ``query_database`` turn under ``selection``; see the public wrapper."""
    rule_sets = cfg.rule_sets.loaded
    effective: EffectiveSettings = resolve_effective_settings(
        cfg, profile, store=profile_store
    )
    _profile_token = set_effective_settings(effective)
    _rule_set_token = set_rule_set_selection(selection)
    try:
        try:
            if agent is None:
                agent = await get_agent(cfg)
        except Exception as e:
            logger.exception("agent construction failed")
            raise RuntimeError(_INTERNAL_ERROR_MESSAGE) from e
        # Per-request metadata (caller-supplied MCP metadata, used by the
        # row-level-security guard) flows in here, with reserved internal-control
        # keys stripped at the boundary (see strip_reserved_metadata).
        request_context = RequestContext(
            headers={}, cookies={}, metadata=strip_reserved_metadata(metadata)
        )

        components = []
        # The turn lock is taken BEFORE ``started``, so a call that waited for
        # an earlier call on the same conversation does not report that wait as
        # part of its own duration.
        async with _conversation_turn(conversation_id) as queued_id:
            if rule_sets is not None:
                # Inside the turn lock, so a request under another identity
                # that waited for the owner's running turn sees the owner.
                if queued_id is not None:
                    await _check_conversation_owner(agent, request_context, queued_id)
                await ensure_catalog_confirmed(cfg.database.url, rule_sets)
            baseline_user: User | None = None
            baseline_messages = 0
            if queued_id is not None:
                # Inside the turn lock but above the agent-run ``try`` below, so
                # this call needs its own handler to stay inside this function's
                # error taxonomy: an embedder-supplied ``user_resolver`` or
                # ``conversation_store`` can raise here, and without this clause
                # the raw exception would travel past ``server.py`` (which
                # keeps an exception's own text) to the MCP client instead of the
                # sanitized message this function's docstring promises. The
                # shipped _StaticUserResolver and BoundedConversationStore cannot
                # raise, so this is unreachable with the default wiring.
                # CancelledError is a BaseException and so is not caught here.
                try:
                    baseline_user, baseline_messages = await _conversation_baseline(
                        agent, request_context, queued_id
                    )
                except Exception as e:
                    logger.exception("conversation baseline read failed")
                    raise RuntimeError(_INTERNAL_ERROR_MESSAGE) from e
            started = time.monotonic()
            try:
                # A call that ends without cancellation — answered, error
                # answer, or raised — is trimmed before the lock is released;
                # a cancelled one takes the full rollback below instead.
                try:
                    async for comp in agent.send_message(
                        request_context, question, conversation_id=conversation_id
                    ):
                        components.append(comp)
                except Exception:
                    if baseline_user is not None and queued_id is not None:
                        await _trim_unanswered_tool_use(
                            agent, queued_id, baseline_user, baseline_messages
                        )
                    raise
                if baseline_user is not None and queued_id is not None:
                    await _trim_unanswered_tool_use(
                        agent, queued_id, baseline_user, baseline_messages
                    )
            except asyncio.CancelledError:
                # Runs before the turn lock is released (still inside the
                # context manager), so the next call on this conversation sees
                # the history as it was when this turn began. CancelledError is
                # a BaseException, so the ``except Exception`` handler below
                # never catches it; this clause must come first and re-raise,
                # returning no result.
                if baseline_user is not None and queued_id is not None:
                    _rollback_conversation(
                        agent, queued_id, baseline_user.id, baseline_messages
                    )
                raise
            except UnsafeSqlError as e:
                # Defensive path: the vendored agent catches the read-only guard
                # violation inside RunSqlTool today, so this branch is not
                # exercised by that pipeline. Kept so a future direct guard call
                # or a code-path change surfaces UnsafeSqlError verbatim, distinct
                # from the sanitized internal-error category below.
                logger.warning("query rejected by read-only guard: %s", e)
                raise RuntimeError(str(e)) from e
            except RlsError as e:
                # Same defensive rationale as the UnsafeSqlError branch above.
                logger.warning("query rejected by row-level-security guard: %s", e)
                raise RuntimeError(str(e)) from e
            except Exception as e:
                # Tool-internal / infrastructure failure. The driver exception
                # string (host, port, db, role) is logged server-side only; the
                # client gets a stable, sanitized message.
                logger.exception("agent.send_message failed")
                raise RuntimeError(_INTERNAL_ERROR_MESSAGE) from e

            total_duration_ms = int((time.monotonic() - started) * 1000)
            # Read inside the turn lock: a turn that ran to completion without
            # saved memory is failed below, so its messages are rolled back here,
            # before the next call on this conversation can build on an answer the
            # caller never got. A failed rollback is logged at ERROR by the helper.
            # A turn whose ``send_message`` raised never gets here: it left through
            # one of the handlers above (a cancellation's full rollback, the guard
            # errors, or the internal error after the unanswered-tool_use trim).
            open_error = getattr(getattr(agent, "agent_memory", None), "open_error", None)
            if open_error is not None and baseline_user is not None and queued_id is not None:
                _rollback_conversation(
                    agent,
                    queued_id,
                    baseline_user.id,
                    baseline_messages,
                    reason="memory-unavailable",
                )

        try:
            answer, is_error, blocks, query_info, memory_info = components_to_blocks(
                components, dialect=sqlglot_dialect_for_url(cfg.database.url)
            )
        except Exception as e:
            # A formatter failure (e.g. an unexpected sqlglot exception from the
            # introspection classifier) must not decide what the user sees by
            # guessing; surface it as the sanitized internal error.
            logger.exception("formatting the agent's response failed")
            if open_error is not None:
                # Keep the memory-unavailable category when both failed, and log
                # its cause as the normal path below does.
                logger.warning(
                    "agent memory store could not be opened; failing the query",
                    exc_info=open_error,
                )
                raise AgentRunError(_MEMORY_UNAVAILABLE_MESSAGE) from e
            raise RuntimeError(_INTERNAL_ERROR_MESSAGE) from e
        # The build-time UiFeatures gate now always admits the tool-args card,
        # so the run_sql STATUS_CARD is always present in the component stream
        # — meaning ``query_info`` is always populated when SQL ran. The
        # per-request profile filters it out at emit time: dropping it here
        # is what makes the default profile show NO SQL fence, NO query
        # _meta channel, and NO agent trace — even though the framework now
        # always emits the card. This filter MUST NOT LEAK: if effective
        # show_details is false, neither query_info nor agent_trace can
        # reach the caller.
        if not effective.show_details:
            query_info = None
        # Trace is gated by the same effective.show_details — same security
        # surface as the SQL card (admits schema/SQL detail). Built before the
        # is_error branch so the error path can ship it too (tool-failure /
        # timeout / LLM-error terminal reasons land there).
        agent_trace: dict | None = None
        if effective.show_details:
            try:
                agent_trace = build_agent_trace(
                    components,
                    total_duration_ms=total_duration_ms,
                    max_iterations=effective.max_tool_iterations,
                )
            except Exception:
                logger.exception("agent trace assembly failed; serving answer without trace")
                agent_trace = None
        # ``open_error`` was read inside the turn lock above. Checked before
        # ``is_error`` so a turn that ran without saved memory never
        # reads as a success or as a SQL failure carrying raw Chroma text. The
        # memory instance is shared across turns, so a failure recorded by an
        # earlier turn fails this one too until a later open succeeds.
        if open_error is not None:
            # The client message omits the cause, so log the exception (its text
            # can name the persist path) here for the operator.
            logger.warning(
                "agent memory store could not be opened; failing the query",
                exc_info=open_error,
            )
            raise AgentRunError(
                _MEMORY_UNAVAILABLE_MESSAGE,
                agent_trace=agent_trace,
                query_info=query_info,
            )
        if is_error:
            logger.warning("agent reported query failure: %s", answer)
            raise AgentRunError(
                f"{_SQL_EXECUTION_ERROR_PREFIX}{answer}",
                agent_trace=agent_trace,
                query_info=query_info,
            )
        markdown = _append_sql_block(answer, query_info, as_written=has_rewriting_guard(cfg))
        return markdown, blocks, query_info, memory_info, agent_trace
    finally:
        reset_rule_set_selection(_rule_set_token)
        reset_effective_settings(_profile_token)
