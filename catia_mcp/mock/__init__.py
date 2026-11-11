"""Offline mock mode: an in-memory fake CATIA session.

`CATIA_MCP_MOCK=1 catia-mcp serve` runs the whole server against
`catia_mcp.mock.model.Application` instead of a COM session, on any OS and
without CATIA or pywin32. It exists so people can try the server and so CI
can run end-to-end tool calls. It validates orchestration (schemas, the
dispatcher, the write guard, result envelopes), never CATIA behaviour.

Every result produced in mock mode is labelled: `label_result` adds a
`MOCK_SESSION` diagnostic with `"mock": true` to the result envelope, and
`label_call_result` does the same on an MCP CallToolResult (plus `_meta`).

Wiring (done by the connection and the server, see docs/TESTING-3DX.md):

    from catia_mcp import mock
    if mock.enabled():
        return mock.attach(connection)      # in CATIAConnection.connect()
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from typing import Any

from catia_mcp.mock.model import MODEL_ASSUMPTIONS, Application, MockError

__all__ = [
    "ENV_VAR",
    "MODEL_ASSUMPTIONS",
    "Application",
    "MockError",
    "attach",
    "enabled",
    "health",
    "install",
    "is_mock",
    "label_call_result",
    "label_result",
    "reset",
    "session",
]

ENV_VAR = "CATIA_MCP_MOCK"
DIAGNOSTIC_CODE = "MOCK_SESSION"
META_KEY = "catia-mcp/mock"
MESSAGE = (
    "Produced by the offline mock session (CATIA_MCP_MOCK): no real CATIA was involved. "
    "Volumes are bookkeeping, there is no topology, and nothing here validates CATIA "
    "behaviour."
)

_TRUE = {"1", "true", "yes", "on"}
_session: Application | None = None


def enabled(environ: Mapping[str, str] | None = None) -> bool:
    """True when CATIA_MCP_MOCK asks for the mock session."""
    env = os.environ if environ is None else environ
    return str(env.get(ENV_VAR, "")).strip().lower() in _TRUE


def session() -> Application:
    """The process-wide mock session. Like a real CATIA, it outlives
    disconnects; `reset()` starts a new one."""
    global _session
    if _session is None:
        _session = Application()
    return _session


def reset() -> None:
    """Forget the process-wide mock session (the next attach starts empty)."""
    global _session
    _session = None


def is_mock(obj: Any) -> bool:
    """True for a mock Application, or a connection attached to one."""
    if isinstance(obj, Application):
        return True
    return isinstance(getattr(obj, "app", None), Application)


def install(connection: Any, app: Application | None = None) -> Application:
    """Attach `connection` to a mock Application (a private one when `app`
    is given, else the process-wide session) the way connect() attaches to
    a running CATIA: new generation, 3DEXPERIENCE platform, caption."""
    from catia_mcp.connection import PLATFORM_3DX

    app = app if app is not None else session()
    connection.app = app
    connection.generation += 1
    active_bodies = getattr(connection, "_active_bodies", None)
    if active_bodies is not None:
        active_bodies.clear()
    connection.platform = PLATFORM_3DX
    connection.caption = app.Caption
    return app


def attach(connection: Any) -> str:
    """connect() replacement for mock mode; returns the status message."""
    if is_mock(connection):
        return f"Already connected to the mock session ({connection.app.Caption})"
    app = install(connection)
    return (
        f"Connected to the offline mock session ({app.Caption}). No real CATIA is "
        f"involved; unset {ENV_VAR} to drive CATIA."
    )


def health(connection: Any) -> dict[str, Any]:
    """Fields for /health; plain attribute reads only."""
    return {"mock": is_mock(connection)}


def label_result(result: dict[str, Any]) -> dict[str, Any]:
    """Mark a result envelope as mock output (in place, idempotent)."""
    diagnostics = result.get("diagnostics")
    if not isinstance(diagnostics, list):
        diagnostics = [] if diagnostics is None else [diagnostics]
        result["diagnostics"] = diagnostics
    if not any(isinstance(d, dict) and d.get("code") == DIAGNOSTIC_CODE for d in diagnostics):
        diagnostics.append({"code": DIAGNOSTIC_CODE, "mock": True, "message": MESSAGE})
    return result


def label_call_result(result: Any) -> Any:
    """Mark an MCP CallToolResult as mock output.

    `_meta` gets {"catia-mcp/mock": true} on every result. A structured
    result also gets the MOCK_SESSION diagnostic, in `structuredContent`
    and in the JSON text block that mirrors it. Plain-text and image
    results carry the `_meta` marker only."""
    meta = dict(getattr(result, "meta", None) or {})
    meta[META_KEY] = True
    result.meta = meta
    structured = getattr(result, "structuredContent", None)
    if not isinstance(structured, dict) or "ok" not in structured:
        return result
    label_result(structured)
    for block in getattr(result, "content", None) or []:
        text = getattr(block, "text", None)
        if not isinstance(text, str) or not text.lstrip().startswith("{"):
            continue
        try:
            payload = json.loads(text)
        except ValueError:
            continue
        if isinstance(payload, dict) and "ok" in payload:
            indent = 2 if "\n" in text else None
            block.text = json.dumps(
                label_result(payload), ensure_ascii=False, allow_nan=False, indent=indent,
                separators=None if indent else (",", ":"),
            )
            break
    return result
