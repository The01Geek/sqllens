# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""Each listed module imports cleanly as the first SQL Lens import.

An import cycle only fails for some first imports: ``sqllens._table_payload``
imports ``sqllens.agent``, whose core reaches ``agent.core.workflow.default``,
so a module that file imports must not lead back to ``_table_payload`` through
``sqllens.agent.tools``. The test suite imports most modules before any test
runs, so only a fresh interpreter sees such a cycle; ``sqllens serve`` and the
stdio integration tests start one.
"""

from __future__ import annotations

import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

# Entry points, and the modules on the agent-core / tools / table-payload path.
_FIRST_IMPORTS = (
    "sqllens.cli",
    "sqllens.server",
    "sqllens.preflight",
    "sqllens._table_payload",
    "sqllens._error_text",
    "sqllens.tools.query_database",
    "sqllens.agent",
    "sqllens.agent.factory",
    "sqllens.agent.core.workflow.default",
    "sqllens.agent.tools",
    "sqllens.agent.tools._errors",
    "sqllens.agent.tools.run_sql",
    "sqllens.safety",
    "sqllens.safety.rule_sets",
)


def _first_import(module: str) -> tuple[str, int, str]:
    completed = subprocess.run(
        [sys.executable, "-c", f"import {module}"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    return module, completed.returncode, completed.stderr


def test_each_module_imports_first_in_a_fresh_interpreter() -> None:
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_first_import, _FIRST_IMPORTS))
    failures = {
        module: stderr.strip().splitlines()[-1:] for module, code, stderr in results if code
    }
    if failures:
        pytest.fail(f"modules that fail as the first import: {failures}")
