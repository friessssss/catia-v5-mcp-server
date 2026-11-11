"""Explicit MCP hints and closed schemas for tool definitions that predate
the 0.4.0 module contract.

Every tool must state all four annotation hints and
`additionalProperties: false` itself rather than rely on name-derived
defaults in the server. A module whose older definitions lack them lists
the hints once and passes its definitions through `explicit()`.
"""

from __future__ import annotations

from typing import Any


def hints(read_only: bool, *, destructive: bool = False, idempotent: bool = False) -> dict[str, bool]:
    return {
        "readOnlyHint": read_only,
        "destructiveHint": destructive,
        "idempotentHint": idempotent,
        "openWorldHint": False,
    }


READ = hints(True, idempotent=True)
WRITE = hints(False)


def explicit(
    definitions: list[dict[str, Any]], table: dict[str, dict[str, bool]]
) -> list[dict[str, Any]]:
    """Fill in the annotations named in `table` (a definition's own hints
    win) and close every input schema that left additionalProperties open."""
    for definition in definitions:
        declared = table.get(definition["name"])
        if declared is not None:
            definition["annotations"] = {**declared, **(definition.get("annotations") or {})}
        definition["inputSchema"].setdefault("additionalProperties", False)
    return definitions
