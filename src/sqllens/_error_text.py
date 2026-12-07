# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""Fixed error text shared by the agent tools and the agent's slash commands.

A leaf module with no imports, so ``sqllens.agent.core.workflow.default`` can
read it at import time. Importing it from ``sqllens.agent.tools._errors``
instead would run ``sqllens.agent.tools``, whose ``run_sql`` imports
``sqllens._table_payload``; when ``sqllens._table_payload`` is imported first,
it imports ``sqllens.agent``, which reaches ``workflow.default`` before
``_table_payload`` has finished, and the import fails.
"""

INTERNAL_ERROR_TEXT = "internal error; see server logs"
