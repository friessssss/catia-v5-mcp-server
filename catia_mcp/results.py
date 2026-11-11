"""The one result envelope every tool call returns (structuredContent)."""

from __future__ import annotations

from typing import Any
from uuid import uuid4


def operation_result(
    *,
    tool: str,
    ok: bool,
    code: str,
    message: str,
    data: dict[str, Any],
    modified: bool | None,
    operation_id: str | None = None,
    diagnostics: list[dict[str, Any]] | None = None,
    warnings: list[str] | None = None,
    next_actions: list[str] | None = None,
) -> dict[str, Any]:
    """`operation_id` is normally left out: the server mints it when the
    call starts and stamps it (with timing) on the way out."""
    if modified is None:
        actions = ["Inspect the CATIA model before retrying; model changes were not verified"]
    elif not ok and modified and not next_actions:
        # A tool that names its own way out (catia_delete_feature for a
        # feature left in the tree) is not contradicted by a generic line.
        actions = ["Inspect partial model changes; recovery is manual"]
    else:
        actions = []
    actions.extend(next_actions or [])
    return {
        "ok": ok,
        "code": code,
        "operation_id": operation_id or uuid4().hex,
        "tool": tool,
        "message": message,
        "data": data,
        "effects": {"modified": modified},
        "diagnostics": diagnostics or [],
        "warnings": warnings or [],
        "recovery": {
            "rollback_supported": False,
            "automatic_retry_allowed": False,
            "next_actions": actions,
        },
    }


def is_envelope(value: Any) -> bool:
    return isinstance(value, dict) and isinstance(value.get("ok"), bool) and "code" in value
