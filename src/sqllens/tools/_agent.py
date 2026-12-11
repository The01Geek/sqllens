# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""Process-wide agent singleton shared by the MCP tool wrappers.

The ``query_database`` tool translates natural language to SQL through a single
agent: it is constructed once per process, wired with both ``RunSqlTool`` and
``EmitChartTool``, and reused across requests. This module owns that singleton
(the agent object graph, the cold-start lock, and the boot-time memory warm) so
a tool wrapper and the transport-layer warmup cannot accidentally build two
competing agents.

The client-facing error taxonomy is deliberately *not* here — it stays in
``query_database`` so it is defined in one place. This module only constructs
and caches the agent.
"""

from __future__ import annotations

import asyncio
import logging

from sqllens.agent import Agent
from sqllens.agent.factory import build_agent
from sqllens.config import Config

logger = logging.getLogger("sqllens.tools._agent")

# Lazy-built singleton — first call wires the agent, subsequent calls reuse it.
# The agent and the ``Config`` that built it are stored as one tuple assigned
# atomically: the cfg-mismatch warning's correctness depends on the two never
# disagreeing, so they cannot be separate globals that a future edit (or a
# half-completed assignment) could let drift apart. ``_AGENT_LOCK`` serializes
# the cold start so the agent object graph is wired exactly once under
# concurrent HTTP load.
_AGENT_STATE: tuple[Agent, Config] | None = None
_AGENT_LOCK = asyncio.Lock()


async def get_agent(cfg: Config) -> Agent:
    """Return the process-wide agent, building it exactly once.

    Double-checked locking: the outer ``_AGENT_STATE is None`` test is a
    fast-path optimization that skips the lock once the agent exists;
    correctness comes from the *inner* re-check after awaiting ``_AGENT_LOCK``
    (the only suspension point *in this function*), so two concurrent first
    calls cannot both run ``build_agent``. A later call whose ``cfg`` differs
    is still served by the original agent but logs a warning rather than
    silently honoring a config it is not using.

    The mismatch test is by object identity, not value: ``server.py`` builds
    the MCPServer tools once and closes over a single ``Config`` instance that is
    passed to every call, so identity is stable for a correctly-run server and
    a *different* object genuinely means a second config was introduced. Do
    not "fix" this to ``!=`` — value-equality would false-warn on a benign
    config reload that produced an equal-but-distinct object.
    """
    global _AGENT_STATE
    if _AGENT_STATE is None:
        async with _AGENT_LOCK:
            if _AGENT_STATE is None:
                _AGENT_STATE = (build_agent(cfg), cfg)
    agent, built_cfg = _AGENT_STATE
    if cfg is not built_cfg:
        logger.warning(
            "agent called with a different Config than the one that built it; "
            "reusing the original agent and ignoring the new config. Run a "
            "separate server instance per database."
        )
    return agent


async def _warm_memory(agent: Agent) -> None:
    """Open the agent's memory store. Propagates any failure to the caller.

    Must not read every record or embed text: the warm-up's cost would then grow
    with the store, and embedding text downloads the embedding model.
    """
    await agent.agent_memory.open_store()


async def prime_agent(cfg: Config) -> None:
    """Eagerly build, cache, and warm the process-wide agent.

    Delegates to ``get_agent`` so the agent built at server startup *is* the
    same ``_AGENT_STATE`` singleton the request path serves — the object graph
    is constructed once, not once per consumer. Then runs ``_warm_memory`` to
    open the memory store. The embedding model still downloads the first time
    the store embeds text, such as a query's memory search.

    Propagates any build *or* warm failure to the caller (which decides
    whether a failed warmup should block startup); ``get_agent``'s own retry
    contract is unchanged — a failed warm leaves ``_AGENT_STATE`` populated
    (the agent built fine; only the store open failed), so the request path
    still functions and re-attempts the lazy store open itself.
    """
    agent = await get_agent(cfg)
    await _warm_memory(agent)
