# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""Unit-scoped fixtures for ``sqllens.tools.query_database`` coverage.

Env scrubbing and the agent-singleton reset live in the top-level
``tests/conftest.py`` (shared by unit + integration). This file adds only
``agent_stub_factory``, which exposes the ``StubAgent`` class from
``_agent_stubs.py`` so tests build agent-shaped stubs without a real LLM or
ChromaDB instance, and ``over_long_integer``, shared by the bundle-parser and
installer tests of issue #423.
"""

from __future__ import annotations

import sys

import pytest

from ._agent_stubs import StubAgent


@pytest.fixture
def agent_stub_factory():
    """Return the ``StubAgent`` class so tests can build agent stubs per-call."""
    return StubAgent


@pytest.fixture
def over_long_integer() -> str:
    """An integer literal one digit past the interpreter's text-to-int limit.

    Skips when the limit is turned off (0): every input then parses, so a
    test of the over-long-integer refusal could only pass for the wrong reason.
    """
    limit = sys.get_int_max_str_digits()
    if limit == 0:
        pytest.skip("the interpreter's integer digit limit is turned off")
    return "1" * (limit + 1)
