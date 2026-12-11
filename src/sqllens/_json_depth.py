# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""Measure the container nesting of a parsed JSON value without recursion."""

from __future__ import annotations


def nesting_exceeds(value: object, limit: int) -> bool:
    """Return whether ``value`` nests arrays and objects deeper than ``limit``.

    The top-level container is level 1 and each array or object directly
    inside another adds one level; a scalar has no levels. The walk is
    iterative because ``json.loads`` on Python 3.14 returns values far deeper
    than the recursion limit.
    """
    stack: list[tuple[dict | list, int]] = []
    if isinstance(value, (dict, list)):
        stack.append((value, 1))
    while stack:
        container, depth = stack.pop()
        if depth > limit:
            return True
        children = container.values() if isinstance(container, dict) else container
        for child in children:
            if isinstance(child, (dict, list)):
                stack.append((child, depth + 1))
    return False
