"""Session tools: status, model state, selection, verified undo/redo, API
docs search, and (without COM) CATIA's windows and dialogs.

These give an agent the perception and verification loop the Fusion MCP
offers: look at what CATIA is showing (catia_status, catia_get_model_state,
catia_get_selection, catia_get_ui_state), step back (catia_undo /
catia_redo) and read the installed automation reference (catia_api_search /
catia_api_doc) before writing calls.

Two classes live here:

- SessionTools talks to CATIA over COM and runs on the CATIA worker.
- UiTools (catia_get_ui_state, catia_dismiss_dialog) uses Win32 only
  (uses_com = False), so it answers while CATIA is blocked by a modal
  dialog and every COM call is refused.

catia_status never raises for a missing piece: anything CATIA cannot report
(no document, no part, SystemConfiguration absent) comes back as null.

Undo/redo go through Application.StartCommand with the command's UI name
(English by default; CATIA_MCP_UNDO_COMMAND / CATIA_MCP_REDO_COMMAND
override it for a localized UI). That mechanism is not field-proven on
3DEXPERIENCE R428, so the tools never trust it: the model is fingerprinted
before and after every step and a step that changes nothing is reported as
NO_EFFECT, not as success.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from catia_mcp import apidocs, model_state, winutil
from catia_mcp.automation import name_exists
from catia_mcp.connection import CATIAConnection
from catia_mcp.errors import InvalidArgument, UnsupportedCapability
from catia_mcp.introspect import type_name
from catia_mcp.measure import Measurer
from catia_mcp.results import operation_result

_MAX_STEPS = 20
# Waits before re-reading the model when an undo/redo step showed no change:
# StartCommand may return before CATIA has applied the command.
_HISTORY_SETTLE_S: tuple[float, ...] = (0.15, 0.35)
_DOCS_WAIT_S = 5

_READ_ONLY = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

_NO_UNDO_STACK_QUERY = (
    "CATIA automation exposes no query of the undo/redo stack; this is known only "
    "right after a step that verifiably changed the model."
)
_NO_ACTIVE_COMMAND = (
    "CATIA automation exposes no 'active command' query; an open command panel shows "
    "up as a dialog instead."
)


def _try(getter: Callable[[], Any]) -> Any:
    """Value of getter(), or None when CATIA cannot provide it."""
    try:
        return getter()
    except Exception:  # noqa: BLE001 -- status reports missing pieces as null
        return None


def _text(value: Any) -> str | None:
    return None if value is None else str(value)


def _int_arg(arguments: dict[str, Any], name: str, default: int, lo: int, hi: int) -> int:
    value = arguments.get(name)
    if value is None:
        return default
    try:
        number = int(value)
    except (TypeError, ValueError) as e:
        raise InvalidArgument(f"{name} must be an integer, got {value!r}.") from e
    if isinstance(value, bool) or not lo <= number <= hi:
        raise InvalidArgument(f"{name} must be an integer between {lo} and {hi}.")
    return number


def workbench_state(conn: Any) -> dict[str, Any]:
    """Active workbench of a connected CATIA (one COM call), and the honest
    answer about the active command. UNVALIDATED LIVE on 3DEXPERIENCE:
    Application.GetWorkbenchId is the V5-documented member."""
    app = conn.app
    workbench = None
    reason = None
    if app is None:
        reason = "Not connected to CATIA."
    elif not name_exists(app, "GetWorkbenchId"):
        reason = "This CATIA exposes no Application.GetWorkbenchId."
    else:
        workbench = _text(_try(lambda: app.GetWorkbenchId()))
        if workbench is None:
            reason = "Application.GetWorkbenchId could not be read."
    state: dict[str, Any] = {
        "workbench_id": workbench,
        "active_command": None,
        "active_command_reason": _NO_ACTIVE_COMMAND,
    }
    if reason:
        state["workbench_reason"] = reason
    return state


def _dialog_brief(dialog: dict[str, Any]) -> dict[str, Any]:
    return {
        "hwnd": dialog.get("hwnd"),
        "title": dialog.get("title"),
        "class": dialog.get("class"),
        "modal": dialog.get("modal"),
        "enabled": dialog.get("enabled"),
        "static_text": dialog.get("static_text", []),
        "buttons": [b.get("label") for b in dialog.get("buttons", [])],
        "controls_readable": dialog.get("controls_readable"),
    }


def open_dialogs(conn: Any = None) -> dict[str, Any]:
    """CATIA's open dialogs for a status report (Win32 only, never raises).
    Not probed for a mock session (CATIA_MCP_MOCK, or `conn` attached to a
    mock Application): the windows found would be those of a real CATIA
    running on the same machine, reported as the mock's state."""
    from catia_mcp import mock

    if mock.enabled() or (conn is not None and mock.is_mock(conn)):
        return {"supported": False, "reason": winutil.MOCK_REASON, "dialogs": [], "blocked": None}
    try:
        state = winutil.ui_state()
    except Exception as error:  # noqa: BLE001 -- status reports it, never fails on it
        return {"supported": False, "reason": str(error), "dialogs": [], "blocked": None}
    return {
        "supported": state["supported"],
        "reason": state.get("reason"),
        "dialogs": [_dialog_brief(d) for d in state["dialogs"]],
        "blocked": state["blocked"],
    }


def get_ui_state(
    arguments: dict[str, Any] | None = None,
    com_state: Callable[[], dict[str, Any] | None] | None = None,
) -> Any:
    """catia_get_ui_state as a plain function: safe to call from any thread
    and without the CATIA worker (it makes no COM call). `com_state`, when
    given, is asked for the workbench; it must not block (the caller decides
    whether COM is free)."""
    arguments = arguments or {}
    state = winutil.ui_state(
        include_tool_windows=bool(arguments.get("include_tool_windows", False)),
        include_field_values=bool(arguments.get("include_field_values", False)),
    )
    max_size = _int_arg(arguments, "max_size", 1600, 64, 4096)
    com: dict[str, Any] | None = None
    if com_state is not None:
        try:
            com = com_state()
        except Exception:  # noqa: BLE001 -- COM is busy or gone: report it as unknown
            com = None
    if com:
        state.update(com)
    else:
        state.update({
            "workbench_id": None,
            "workbench_reason": (
                "Read without COM so that this answers while CATIA is blocked; "
                "catia_status reports the workbench when CATIA is free."
            ),
            "active_command": None,
            "active_command_reason": _NO_ACTIVE_COMMAND,
        })
    warnings: list[str] = []
    image = None
    if arguments.get("screenshot"):
        if not state["supported"]:
            warnings.append(
                "screenshot skipped: " + (state.get("reason") or "window capture is not available.")
            )
        else:
            try:
                from catia_mcp.tools.export import window_image

                image, shot = window_image(max_size)
                state["screenshot"] = shot
            except Exception as error:  # noqa: BLE001 -- the listing is still worth returning
                warnings.append(f"screenshot failed: {error}")
    if not state["supported"]:
        message = "Window inspection is not supported on this host (Windows only)."
    elif not state["catia_running"]:
        message = "No CATIA window was found in this Windows session."
    else:
        dialogs = state["dialogs"]
        modal = [d for d in dialogs if d.get("modal")]
        message = (
            f"{len(state['main_windows'])} CATIA window(s), {len(dialogs)} dialog(s)"
            + (f", {len(modal)} modal: CATIA is blocked until answered" if modal else "")
            + "."
        )
        if dialogs:
            message += " Dialogs: " + "; ".join(repr(d["title"]) for d in dialogs[:5]) + "."
    result = operation_result(
        tool="catia_get_ui_state", ok=True, code="OK", message=message, data=state,
        modified=False, warnings=warnings,
    )
    if image is None:
        return result
    from catia_mcp.tools.export import image_result

    return image_result(result, [image])


class UiTools:
    """CATIA's windows and dialogs through Win32. No COM: works while CATIA
    is blocked. Run it off the CATIA worker."""

    uses_com = False
    CORE = ("catia_get_ui_state", "catia_dismiss_dialog")
    NO_AUTO_CONNECT = ("catia_get_ui_state", "catia_dismiss_dialog")
    # Pressing Close / Cancel / an acknowledging OK changes no CATIA content,
    # and must work exactly when the guard's COM reads cannot.
    GUARD_EXEMPT = ("catia_get_ui_state", "catia_dismiss_dialog")

    def __init__(self, connection: Any = None) -> None:
        self.conn = connection
        # Optional: a callable returning workbench_state() when the caller
        # knows COM is free (never called on a blocked session).
        self.com_state_provider: Callable[[], dict[str, Any] | None] | None = None

    def get_tool_definitions(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "catia_get_ui_state",
                "description": (
                    "What CATIA's user interface is showing, read through Windows "
                    "(Win32) only, so it answers even while CATIA is blocked and other "
                    "tools fail with CATIA_BUSY / CATIA_TIMEOUT / MODAL_DIALOG_BLOCKED. "
                    "Returns CATIA's main windows and every open dialog: title, window "
                    "class, hwnd, enabled, modal (its owner window is disabled), static "
                    "text, button labels (with enabled/default), counts of other "
                    "controls, and 'blocked' (a modal dialog owns the input). "
                    "screenshot=true also returns a PNG of the whole CATIA window with "
                    "its dialogs. Panels CATIA draws with its own toolkit expose no "
                    "Win32 controls: they are listed with controls_readable=false. "
                    "workbench_id is filled only when the server can ask CATIA without "
                    "blocking, else null (catia_status reports it). Windows only: "
                    "elsewhere supported=false. Dismiss a dialog with "
                    "catia_dismiss_dialog."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "screenshot": {
                            "type": "boolean",
                            "default": False,
                            "description": (
                                "Also return a PNG of the CATIA window including dialogs "
                                "(PrintWindow; no COM call)."
                            ),
                        },
                        "max_size": {
                            "type": "integer",
                            "default": 1600,
                            "minimum": 64,
                            "maximum": 4096,
                            "description": (
                                "Longest side in px of the returned screenshot (applied "
                                "when Pillow is installed)."
                            ),
                        },
                        "include_tool_windows": {
                            "type": "boolean",
                            "default": False,
                            "description": "Also list floating toolbars and palettes.",
                        },
                        "include_field_values": {
                            "type": "boolean",
                            "default": False,
                            "description": (
                                "Also return the text of edit fields in dialogs (never "
                                "password fields)."
                            ),
                        },
                    },
                    "additionalProperties": False,
                },
                "annotations": {"title": "CATIA windows and dialogs", **_READ_ONLY},
            },
            {
                "name": "catia_dismiss_dialog",
                "description": (
                    "Press one button on one open CATIA dialog, named exactly as "
                    "catia_get_ui_state lists them (title: case-insensitive exact match; "
                    "pass hwnd when several dialogs share a title). Only non-destructive "
                    "choices are pressed: OK on a message that offers no other button, "
                    "Close, Cancel, and (title regex=Button) pairs the user listed in "
                    "the CATIA_MCP_DIALOG_ALLOW environment variable. Save, Yes, No, "
                    "Delete, Overwrite, Replace are never pressed (PERMISSION_DENIED): "
                    "describe the dialog and ask the user. OK is also refused "
                    "(PERMISSION_DENIED) when it cannot be shown to be the only choice: "
                    "the dialog's controls were not all readable, a button has no "
                    "readable label, there are other controls, or it is not a standard "
                    "dialog. Only the topmost enabled dialog can be answered: a dialog "
                    "that is disabled or waiting on another dialog is refused with "
                    "INVALID_STATE naming the one to answer first. No label guessing. "
                    "Returns what was pressed, whether the dialog closed and the dialogs "
                    "still open; DIALOG_STILL_OPEN when the button was pressed but the "
                    "dialog stayed. Errors: OBJECT_NOT_FOUND (no such dialog or button), "
                    "AMBIGUOUS_TARGET, UNSUPPORTED_CAPABILITY off Windows. Uses Win32 "
                    "only, so it works while CATIA is blocked. Re-read the model before "
                    "repeating a write the dialog interrupted."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "title": {
                            "type": "string",
                            "minLength": 1,
                            "description": "Dialog title exactly as listed by catia_get_ui_state.",
                        },
                        "button": {
                            "type": "string",
                            "minLength": 1,
                            "description": "Button label to press, e.g. 'Close' or 'OK'.",
                        },
                        "hwnd": {
                            "type": "integer",
                            "description": "Window handle from catia_get_ui_state, to pick one of several dialogs with the same title.",
                        },
                    },
                    "required": ["title", "button"],
                    "additionalProperties": False,
                },
                "annotations": {
                    "title": "Dismiss a CATIA dialog (safe buttons only)",
                    "readOnlyHint": False,
                    "destructiveHint": False,
                    "idempotentHint": False,
                    "openWorldHint": False,
                },
            },
        ]

    def execute(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        match tool_name:
            case "catia_get_ui_state":
                return get_ui_state(arguments, self.com_state_provider)
            case "catia_dismiss_dialog":
                return self._dismiss(arguments)
            case _:
                raise ValueError(f"Unknown UI tool: {tool_name}")

    @staticmethod
    def _dismiss(arguments: dict[str, Any]) -> dict[str, Any]:
        hwnd = arguments.get("hwnd")
        if hwnd is not None and (isinstance(hwnd, bool) or not isinstance(hwnd, int)):
            raise InvalidArgument("hwnd must be an integer window handle.")
        outcome = winutil.dismiss_dialog(arguments.get("title", ""), arguments.get("button", ""), hwnd)
        rejected = winutil.env_rules()[1]
        warnings = [f"CATIA_MCP_DIALOG_ALLOW entry ignored: {entry}" for entry in rejected]
        title = outcome["dialog"]["title"]
        if outcome["closed"]:
            left = len(outcome["remaining_dialogs"])
            return operation_result(
                tool="catia_dismiss_dialog", ok=True, code="OK",
                message=(
                    f"Pressed '{outcome['button']}' on '{title}'; the dialog closed. "
                    f"{left} dialog(s) still open."
                ),
                data=outcome,
                # The press itself changes no content; what CATIA does once
                # unblocked (a queued command finishing) is not observed here.
                modified=None,
                warnings=warnings,
                next_actions=["Call catia_status, then re-read the model before repeating a write"],
            )
        return operation_result(
            tool="catia_dismiss_dialog", ok=False,
            code="DIALOG_STILL_OPEN" if outcome["pressed"] else "COM_ERROR",
            message=(
                f"'{outcome['button']}' on '{title}' was "
                + ("pressed but the dialog is still open" if outcome["pressed"]
                   else "not delivered (PostMessage failed)")
                + ". Check catia_get_ui_state; the user may have to answer it in CATIA."
            ),
            data=outcome, modified=None, warnings=warnings,
        )


class SessionTools:
    """Status, model state, selection, undo/redo and installed API docs."""

    CORE = (
        "catia_status", "catia_get_model_state", "catia_get_selection", "catia_undo",
        "catia_redo", "catia_api_search", "catia_api_doc",
    )
    # They attach by themselves and must answer while CATIA is not running.
    NO_AUTO_CONNECT = ("catia_status", "catia_api_search", "catia_api_doc")

    def __init__(self, connection: CATIAConnection) -> None:
        self.conn = connection
        self.docs = apidocs.ApiDocs()
        self.measurer = Measurer(connection)
        # Optional: a callable returning the session-health snapshot (the
        # server's SessionHealth.snapshot); reported by catia_status.
        self.health_provider: Callable[[], dict[str, Any]] | None = None

    def reset_session_state(self) -> None:
        """Called after CATIA was re-attached: measurement codes belong to
        the previous process."""
        self.measurer.reset_session_state()

    def get_tool_definitions(self) -> list[dict[str, Any]]:
        steps = {
            "type": "integer",
            "default": 1,
            "minimum": 1,
            "maximum": _MAX_STEPS,
        }
        history_note = (
            " The model is fingerprinted before and after each step (feature tree, "
            "sketch element counts, parameter values, solid volume; drawings: view "
            "position/scale and the content and position of texts, dimension values and "
            "frames, table cells). Returns changed, verified, steps_issued, steps_applied, "
            "steps_unverified, features added/removed and volume before/after. Stops at "
            "the first step that shows no change. Verification is structural: "
            "changed=true and verified=true prove a step; changed=null does NOT prove "
            "nothing was undone (data.fingerprint_blind_to lists what the fingerprint "
            "cannot see, e.g. text formatting, feature activation, colour). ok=false "
            "with code NO_EFFECT means no change was seen (empty history, an "
            "unrecognised command name on a localized UI, or an unseen change): look "
            "with catia_drawing_read / catia_get_model_state / catia_screenshot before "
            "calling again, or a second undo steps past an edit you wanted to keep. "
            "can_undo / can_redo are null unless this call proves them. Uses "
            "Application.StartCommand (UNSUPPORTED_CAPABILITY when absent); a localized "
            "CATIA needs CATIA_MCP_UNDO_COMMAND / CATIA_MCP_REDO_COMMAND set to its "
            "command names. An open sketch is undone inside the sketch."
        )
        wait = {
            "type": "integer",
            "default": _DOCS_WAIT_S,
            "minimum": 0,
            "maximum": 60,
            "description": (
                "Seconds to wait for a first-time index build before answering "
                "INDEX_BUILDING (default 5)."
            ),
        }
        return [
            {
                "name": "catia_status",
                "description": (
                    "Cheap snapshot of the CATIA session: connected or not, platform "
                    "(V5 / 3DEXPERIENCE), release, the active document or editor and "
                    "its kind (part/product/drawing), dirty (unsaved changes; null on "
                    "3DEXPERIENCE, which exposes no such flag), the in-work object, "
                    "selection count, workbench, the write target (id, owner, "
                    "maturity), open dialogs (title, modal, buttons; Windows only) and "
                    "the server's session health when available. Call it first and "
                    "whenever you are unsure what CATIA is showing. Missing pieces are "
                    "null; never fails."
                ),
                "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
                "annotations": {"title": "CATIA session status", **_READ_ONLY},
            },
            {
                "name": "catia_get_model_state",
                "description": (
                    "One call returning the structured state needed to verify work on "
                    "the active object. Always: platform, kind, active (name, PLM id, "
                    "type, owner, maturity, dirty) and a 'fingerprint' that changes when "
                    "the model changes. Part: bodies with their feature tree (name, "
                    "type, active/suppressed, up_to_date, update_error), volume_mm3 per "
                    "body and in total, in_work_object, sketches (geometry and "
                    "constraint counts), geometrical sets, parameters (name, value, "
                    "unit; user parameters first) and update status. Product: root and "
                    "first-level children. Drawing: sheets and views with text / "
                    "dimension / table counts (use catia_drawing_read for content). "
                    "Read-only. Lengths mm, volumes mm3. update_error is derived: an "
                    "active feature that is not up to date; CATIA gives no error text "
                    "to a read. bounding_box=true adds bounding_box_mm per body from a "
                    "vertex sweep (slower, and it replaces the user's selection). "
                    "fingerprint_only=true returns just the fingerprint. The fingerprint "
                    "does not cover colours, visibility, PLM attributes or note text. "
                    "Nothing open: kind='none'."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "max_features": {
                            "type": "integer", "default": 200, "minimum": 1, "maximum": 2000,
                            "description": "Maximum tree elements listed (features and surface elements).",
                        },
                        "max_parameters": {
                            "type": "integer", "default": 50, "minimum": 0, "maximum": 1000,
                            "description": "Maximum parameters listed (0 = none).",
                        },
                        "parameter_filter": {
                            "type": "string",
                            "description": "Case-insensitive substring of the parameter name.",
                        },
                        "measure": {
                            "type": "boolean", "default": True,
                            "description": "Measure the solid volume of each body.",
                        },
                        "bounding_box": {
                            "type": "boolean", "default": False,
                            "description": "Add bounding_box_mm per body (vertex sweep; uses the selection).",
                        },
                        "fingerprint_only": {
                            "type": "boolean", "default": False,
                            "description": "Return only the fingerprint (cheapest change check).",
                        },
                    },
                    "additionalProperties": False,
                },
                "annotations": {"title": "Get the CATIA model state", **_READ_ONLY},
            },
            {
                "name": "catia_get_selection",
                "description": (
                    "List what the user has selected in CATIA: each item's name, "
                    "automation type, reference and leaf product. Use it to act on "
                    "\"this face / this feature\" the user picked by hand."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "max_items": {
                            "type": "integer",
                            "description": "Maximum items to list (default 100)",
                            "default": 100,
                            "minimum": 1,
                            "maximum": 1000,
                        },
                    },
                    "additionalProperties": False,
                },
                "annotations": {"title": "Get the CATIA selection", **_READ_ONLY},
            },
            {
                "name": "catia_undo",
                "description": (
                    "Undo the last CATIA operation(s), verified: issues CATIA's Undo "
                    "command up to 'steps' times." + history_note
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "steps": {**steps, "description": "Number of undo steps (1-20, default 1)"},
                    },
                    "additionalProperties": False,
                },
                "annotations": {
                    "title": "Undo in CATIA",
                    "readOnlyHint": False,
                    "destructiveHint": True,
                    "idempotentHint": False,
                    "openWorldHint": False,
                },
            },
            {
                "name": "catia_redo",
                "description": (
                    "Redo operation(s) undone with catia_undo, verified: issues CATIA's "
                    "Redo command up to 'steps' times." + history_note
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "steps": {**steps, "description": "Number of redo steps (1-20, default 1)"},
                    },
                    "additionalProperties": False,
                },
                "annotations": {
                    "title": "Redo in CATIA",
                    "readOnlyHint": False,
                    "destructiveHint": True,
                    "idempotentHint": False,
                    "openWorldHint": False,
                },
            },
            {
                "name": "catia_api_search",
                "description": (
                    "Search the automation API reference shipped with the user's CATIA "
                    "(DSYAutomation.chm / V5Automation.chm) by regex over page titles "
                    "and text, case-insensitive. Returns page names and snippets; read "
                    "one with catia_api_doc. Use it before writing catia_run_python or "
                    "VBScript against an unfamiliar object. The first use extracts and "
                    "indexes the CHM in the background (it can take minutes): while "
                    "that runs the call answers ok=false, code INDEX_BUILDING with "
                    "progress, and CATIA stays usable. Call again later; once built, "
                    "calls are instant."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Regex, e.g. 'AddNewPad' or 'HybridShapeFactory.*Offset'",
                        },
                        "max_results": {
                            "type": "integer",
                            "description": "Maximum pages to return (default 20)",
                            "default": 20,
                            "minimum": 1,
                            "maximum": 200,
                        },
                        "wait_seconds": wait,
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
                "annotations": {"title": "Search the CATIA API reference", **_READ_ONLY},
            },
            {
                "name": "catia_api_doc",
                "description": (
                    "Read one page of the installed CATIA automation reference as plain "
                    "text (members, signatures, parameters). 'page' is a page path or "
                    "file name from catia_api_search, or an exact page title. Long "
                    "pages (e.g. HybridShapeFactory) come back in chunks: pass the "
                    "returned next_offset as 'offset' to read on. Answers INDEX_BUILDING "
                    "while the reference is still being indexed."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "page": {
                            "type": "string",
                            "description": "Page path, file name or title from catia_api_search",
                        },
                        "offset": {
                            "type": "integer",
                            "description": "Character offset to start from (default 0)",
                            "default": 0,
                            "minimum": 0,
                        },
                        "wait_seconds": wait,
                    },
                    "required": ["page"],
                    "additionalProperties": False,
                },
                "annotations": {"title": "Read a CATIA API reference page", **_READ_ONLY},
            },
        ]

    def execute(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        match tool_name:
            case "catia_status":
                return self._status()
            case "catia_get_model_state":
                return self._model_state(arguments)
            case "catia_get_selection":
                return self._selection(_int_arg(arguments, "max_items", 100, 1, 1000))
            case "catia_undo":
                return self._history(
                    "catia_undo", "Undo", _int_arg(arguments, "steps", 1, 1, _MAX_STEPS)
                )
            case "catia_redo":
                return self._history(
                    "catia_redo", "Redo", _int_arg(arguments, "steps", 1, 1, _MAX_STEPS)
                )
            case "catia_api_search":
                return self._api_search(
                    arguments["query"],
                    _int_arg(arguments, "max_results", 20, 1, 200),
                    _int_arg(arguments, "wait_seconds", _DOCS_WAIT_S, 0, 60),
                )
            case "catia_api_doc":
                return self._api_doc(
                    arguments["page"],
                    _int_arg(arguments, "offset", 0, 0, 10**9),
                    _int_arg(arguments, "wait_seconds", _DOCS_WAIT_S, 0, 60),
                )
            case _:
                raise ValueError(f"Unknown session tool: {tool_name}")

    def _attach(self) -> None:
        """ensure_connected without ever launching CATIA: a status or docs
        lookup must not start a CATIA session even when CATIA_MCP_LAUNCH=1.
        All tool calls run serialized on one worker, so the temporary flag
        cannot leak into a concurrent call."""
        launch = self.conn.launch
        self.conn.launch = False
        try:
            self.conn.ensure_connected()
        finally:
            self.conn.launch = launch

    # ── Status ──

    def _health(self) -> dict[str, Any] | None:
        provider = self.health_provider
        if provider is None:
            return None
        health = _try(provider)
        return health if isinstance(health, dict) else None

    def _status(self) -> dict[str, Any]:
        ui = open_dialogs(self.conn)
        common: dict[str, Any] = {
            "health": self._health(),
            "dialogs": ui["dialogs"],
            "ui_blocked": ui["blocked"],
            "dialogs_supported": ui["supported"],
        }
        if not ui["supported"]:
            common["dialogs_unsupported_reason"] = ui.get("reason")
        try:
            self._attach()
        except Exception as e:  # noqa: BLE001 -- "not connected" is a status, not a failure
            return operation_result(
                tool="catia_status",
                ok=True,
                code="OK",
                message=f"Not connected to CATIA: {e}",
                data={"connected": False, "reason": str(e), "platform": None, **common},
                modified=False,
            )
        conn = self.conn
        app = conn.app
        config = _try(lambda: app.SystemConfiguration)
        data: dict[str, Any] = {
            "connected": True,
            "platform": conn.platform,
            "platform_label": conn.platform_label,
            "caption": _text(_try(lambda: app.Caption)),
            "version": _try(lambda: config.Version) if config is not None else None,
            "release": _try(lambda: config.Release) if config is not None else None,
            "service_pack": _try(lambda: config.ServicePack) if config is not None else None,
            "windows_count": _try(lambda: app.Windows.Count),
            "active_window": _text(_try(lambda: app.ActiveWindow.Caption)),
        }
        if conn.is_3dx:
            obj = _try(conn.active_object)
            data["active"] = None if obj is None else {
                "title": _text(_try(lambda: app.ActiveWindow.Caption)),
                "name": _text(_try(lambda: obj.Name)),
                "kind": conn.classify(obj),
            }
            data["editors_count"] = _try(lambda: app.Editors.Count)
        else:
            doc = _try(lambda: app.ActiveDocument)
            data["active"] = None if doc is None else {
                "title": _text(_try(lambda: doc.Name)),
                "name": _text(_try(lambda: doc.Name)),
                "kind": self._v5_kind(doc),
                "path": _text(_try(lambda: doc.FullName)),
            }
            data["documents_count"] = _try(lambda: app.Documents.Count)
        part = _try(conn.get_active_part) if data["active"] else None
        data["in_work_object"] = _text(_try(lambda: part.InWorkObject.Name)) if part else None
        data["selection_count"] = _try(lambda: conn.hso.Count) if data["active"] else None
        dirty, dirty_reason = model_state.dirty_flag(conn) if data["active"] else (None, "Nothing is open.")
        data["dirty"] = dirty
        if dirty is None:
            data["dirty_unknown_reason"] = dirty_reason
        data.update(workbench_state(conn))
        if data["active"]:
            # What a write lands on, as the write guard sees it: pass "id" as
            # target_id to write tools; owner/state show whether it is protected.
            from catia_mcp import guard

            target = _try(lambda: guard.active_target(conn))
            if target:
                data["write_target"] = {**target, "user": guard.current_user()}
        data.update(common)
        active = data["active"]
        summary = (
            f"{active['kind']} '{active['name']}'" if active else "no active document"
        )
        from catia_mcp import mock

        if mock.is_mock(conn):
            message = (
                f"Connected to the offline mock session ({data['caption']}), not to a "
                f"real CATIA; {summary}."
            )
        else:
            message = f"Connected to {conn.platform_label}; {summary}."
        if ui["dialogs"]:
            message += (
                f" {len(ui['dialogs'])} CATIA dialog(s) open"
                + (" (CATIA is blocked)" if ui["blocked"] else "")
                + ": " + "; ".join(repr(d["title"]) for d in ui["dialogs"][:5]) + "."
            )
        health = common["health"]
        if health and health.get("state") not in (None, "healthy"):
            message += f" Session health: {health.get('state')} ({health.get('reason')})."
        return operation_result(
            tool="catia_status",
            ok=True,
            code="OK",
            message=message,
            data=data,
            modified=False,
        )

    @staticmethod
    def _v5_kind(doc: Any) -> str:
        return model_state.v5_kind(doc)

    # ── Model state ──

    def _fingerprint(self, measure: bool = True) -> dict[str, Any]:
        return model_state.fingerprint(self.conn, self.measurer, measure=measure)

    def _model_state(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        measure = bool(arguments.get("measure", True))
        if arguments.get("fingerprint_only"):
            print_ = self._fingerprint(measure)
            return operation_result(
                tool="catia_get_model_state", ok=True, code="OK",
                message=f"Fingerprint {print_['fingerprint']} ({print_['kind']}).",
                data={
                    "platform": self.conn.platform,
                    "kind": print_["kind"],
                    "fingerprint": print_["fingerprint"],
                    "fingerprint_complete": print_["complete"],
                    "feature_count": print_["feature_count"],
                    "volume_mm3": print_["volume_mm3"],
                },
                modified=False,
            )
        state = model_state.collect(
            self.conn,
            self.measurer,
            max_features=_int_arg(arguments, "max_features", 200, 1, 2000),
            max_parameters=_int_arg(arguments, "max_parameters", 50, 0, 1000),
            parameter_filter=arguments.get("parameter_filter"),
            measure=measure,
            bounding_box=bool(arguments.get("bounding_box", False)),
        )
        warnings = [f"Could not read {item}" for item in state["incomplete"]]
        part = state.get("part")
        if part:
            warnings.extend(part.pop("warnings", []))
            if part["tree_truncated"]:
                warnings.append("The feature tree was truncated; raise max_features.")
        if not state["fingerprint_complete"]:
            warnings.append(
                "The model is larger than the fingerprint caps: an unchanged fingerprint "
                "is weaker evidence here."
            )
        if state["kind"] == "none":
            message = "Nothing is open in CATIA."
        elif part:
            features = sum(b["feature_count"] for b in part["bodies"])
            stale = part["update"]["features_not_up_to_date"]
            message = (
                f"{state['kind']} '{(state['active'] or {}).get('name') or part['name']}': "
                f"{len(part['bodies'])} body(ies), {features} feature(s)"
                + (f", volume {part['volume_mm3']} mm3" if part["volume_mm3"] is not None else "")
                + (f"; NOT up to date: {', '.join(stale[:5])}" if stale else "")
                + "."
            )
        elif state.get("drawing"):
            sheets = state["drawing"]["sheets"]
            message = (
                f"drawing '{state['drawing']['name']}': {len(sheets)} sheet(s), "
                f"{sum(s['views_count'] for s in sheets)} view(s)."
            )
        elif state.get("product"):
            message = (
                f"product '{state['product']['root']}': "
                f"{state['product']['children_count']} child(ren)."
            )
        else:
            message = f"Active object of kind '{state['kind']}'."
        return operation_result(
            tool="catia_get_model_state", ok=True, code="OK", message=message,
            data=state, modified=False, warnings=warnings,
        )

    # ── Selection ──

    def _selection(self, max_items: int) -> dict[str, Any]:
        selection = self.conn.hso
        count = int(selection.Count)
        items: list[dict[str, Any]] = []
        for index in range(1, min(count, max_items) + 1):
            element = selection.Item(index)
            value = _try(lambda e=element: e.Value)
            reference = _try(lambda e=element: e.Reference)
            leaf = _try(lambda e=element: e.LeafProduct)
            items.append({
                "index": index,
                "name": _text(_try(lambda v=value: v.Name)),
                # Live COM type first; SelectedElement.Type is the V5 fallback.
                "type": (type_name(value) if value is not None else None)
                or _text(_try(lambda e=element: e.Type)),
                "reference": _text(_try(lambda r=reference: r.Name)),
                "reference_display_name": _text(_try(lambda r=reference: r.DisplayName)),
                "leaf_product": _text(_try(lambda p=leaf: p.Name)),
            })
        message = f"{count} item(s) selected"
        if count > max_items:
            message += f"; listed the first {max_items}"
        return operation_result(
            tool="catia_get_selection",
            ok=True,
            code="OK",
            message=message + ".",
            data={"count": count, "items": items, "truncated": count > max_items},
            modified=False,
        )

    # ── Undo / redo ──

    def _history(self, tool: str, kind: str, steps: int) -> dict[str, Any]:
        self.conn.ensure_connected()
        app = self.conn.app
        if not name_exists(app, "StartCommand"):
            raise UnsupportedCapability(
                "This CATIA session exposes no Application.StartCommand, so undo/redo "
                "cannot be issued. Use Ctrl+Z / Ctrl+Y in CATIA."
            )
        command = (os.environ.get(f"CATIA_MCP_{kind.upper()}_COMMAND") or "").strip() or kind
        before = self._fingerprint()
        current = before
        issued = applied = 0
        # No refresh_display here: it Reframes, which would also change the
        # user's camera.
        for _ in range(steps):
            app.StartCommand(command)
            issued += 1
            after = self._fingerprint()
            for wait in _HISTORY_SETTLE_S:
                if model_state.changed(current, after):
                    break
                time.sleep(wait)
                after = self._fingerprint()
            if not model_state.changed(current, after):
                break  # nothing left to undo/redo, or a change we cannot see
            applied += 1
            current = after
        changed = applied > 0
        delta = model_state.diff_features(before, current)
        undo = kind == "Undo"
        # A step that was issued but showed no fingerprint change: it may
        # still have been applied to something the fingerprint does not see.
        unverified = issued - applied
        blind = list(current.get("blind_to") or [])
        complete = bool(before["complete"] and current["complete"])
        data = {
            "command": command,
            "mechanism": "Application.StartCommand",
            "steps_requested": steps,
            "steps_issued": issued,
            "steps_applied": applied,
            "steps_unverified": unverified,
            # True: a fingerprint change proved it. False: nothing is open,
            # so nothing could change. None: no change was SEEN, which does
            # not show that nothing was undone.
            "changed": True if changed else (None if (blind or not complete) else False),
            # Only a fingerprint change verifies a step.
            "verified": changed,
            "fingerprint_kind": current["kind"],
            "fingerprint_blind_to": blind,
            "fingerprint_before": before["fingerprint"],
            "fingerprint_after": current["fingerprint"],
            "features_added": delta["added"],
            "features_removed": delta["removed"],
            "volume_before_mm3": before["volume_mm3"],
            "volume_after_mm3": current["volume_mm3"],
            # Proven only by a step that verifiably changed the model.
            "can_undo": (True if changed else None) if not undo else None,
            "can_redo": (True if changed else None) if undo else None,
            "can_undo_redo_reason": _NO_UNDO_STACK_QUERY,
        }
        diagnostics = [{
            "mechanism": "Application.StartCommand",
            "command": command,
            "feature_detected": True,
            "validated_live": False,
            "note": (
                "StartCommand takes the command's UI name; a localized CATIA ignores an "
                "English name silently. Verification is by model fingerprint, not by "
                "the command's return."
            ),
        }]
        warnings: list[str] = []
        if not before["complete"] or not current["complete"]:
            warnings.append(
                "The model exceeds the fingerprint caps; a change outside them is not seen."
            )
        drawing = current["kind"] == "drawing"
        look = (
            "catia_drawing_read (texts, dimensions, tables) or catia_screenshot"
            if drawing else "catia_get_model_state or catia_screenshot"
        )
        if changed:
            if applied < steps:
                warnings.append(
                    f"Only {applied} of {steps} step(s) changed the model; stopped at the "
                    "first step with no visible effect."
                )
            if unverified:
                warnings.append(
                    f"The last {kind.lower()} command issued (step {issued} of {steps}) "
                    "showed no fingerprint change. It may still have been applied to "
                    "something the fingerprint does not cover, so the history may be one "
                    f"step further than steps_applied says; the remaining {steps - issued} "
                    f"step(s) were not issued. Check with {look} before issuing more."
                )
            return operation_result(
                tool=tool, ok=True, code="OK",
                message=(
                    f"{kind} applied: {applied} step(s) changed the model"
                    + (f" (removed {', '.join(delta['removed'][:5])})" if delta["removed"] else "")
                    + (f" (restored {', '.join(delta['added'][:5])})" if delta["added"] else "")
                    + "."
                ),
                data=data, modified=True, diagnostics=diagnostics, warnings=warnings,
            )
        return operation_result(
            tool=tool, ok=False, code="NO_EFFECT",
            message=(
                f"CATIA '{command}' was issued and no change was SEEN in the model "
                f"fingerprint: whether the {kind.lower()} was applied is unknown. It may "
                "have been applied to something the fingerprint does not cover"
                + (
                    " (on a drawing: text formatting, dimension position, view geometry"
                    " and dress-up; also colour, visibility, camera, another window)"
                    if drawing else
                    " (feature activation, sketch geometry moved without a count change,"
                    " colour, visibility, camera, another window)"
                )
                + f". Otherwise there is nothing to {kind.lower()}, or the command name "
                "is not recognised by this CATIA (localized UI: set "
                f"CATIA_MCP_{kind.upper()}_COMMAND). Do NOT repeat {tool} blindly: a "
                "second call would step past an edit you want to keep. Check first with "
                f"{look}."
            ),
            data=data,
            # The command was issued; an invisible change cannot be excluded.
            modified=None,
            diagnostics=diagnostics, warnings=warnings,
            next_actions=[
                f"Check what changed with {look} before calling {tool} again",
            ],
        )

    # ── API docs ──

    def _app_full_name(self) -> str | None:
        if self.docs.index is not None:
            return None  # already indexed; no COM round trip needed
        try:
            self._attach()
        except Exception:  # noqa: BLE001 -- a cached index works without CATIA
            return None
        return _text(_try(lambda: self.conn.app.FullName))

    def _type_libraries(self) -> list[Any]:
        """Type libraries of this CATIA: the .tlb files beside the executable
        (every framework) plus those of the reachable live objects."""
        from catia_mcp.introspect import _type_libraries

        libs: list[Any] = []
        names: set[str] = set()

        def add(lib: Any) -> None:
            try:
                name = str(lib.GetDocumentation(-1)[0])
            except Exception:  # noqa: BLE001
                return
            if name not in names:
                names.add(name)
                libs.append(lib)

        full_name = _text(_try(lambda: self.conn.app.FullName))
        try:
            import pythoncom
        except ImportError:
            pythoncom = None  # not Windows: live objects only
        if full_name and pythoncom is not None:
            for tlb in sorted(Path(full_name).parent.glob("*.tlb")):
                try:
                    add(pythoncom.LoadTypeLib(str(tlb)))
                except Exception:  # noqa: BLE001, S112 -- not every .tlb loads
                    continue
        objects: list[Any] = [self.conn.app]
        for getter in (
            lambda: self.conn.active_document,
            lambda: self.conn.get_active_part(),
            lambda: self.conn.get_active_part().ShapeFactory,
            lambda: self.conn.get_active_part().HybridShapeFactory,
        ):
            obj = _try(getter)
            if obj is not None:
                objects.append(obj)
        for lib in _type_libraries(objects):
            add(lib)
        return libs

    def _ensure_docs(self, wait_s: float) -> tuple[Any, list[dict[str, str]]] | None:
        """(html dir, index), or None while the index is still being built
        on the background thread."""
        return self.docs.ensure_async(self._app_full_name(), self._type_libraries, wait_s)

    def _index_building(self, tool: str) -> dict[str, Any]:
        progress = self.docs.progress()
        phase = progress.get("phase") or "starting"
        detail = ""
        if progress.get("pages_total"):
            detail = f" ({progress.get('pages_indexed', 0)}/{progress['pages_total']} pages)"
        elif progress.get("files_extracted") is not None:
            detail = f" ({progress['files_extracted']} files extracted)"
        return operation_result(
            tool=tool, ok=False, code="INDEX_BUILDING",
            message=(
                f"The API reference index is still being built ({phase}{detail}, "
                f"{progress.get('elapsed_s', 0)} s so far). CATIA stays usable; call "
                "again in a few seconds. catia_inspect_api works meanwhile."
            ),
            data={"index": progress, "retry_after_s": 5},
            modified=False,
            next_actions=[f"Call {tool} again in a few seconds"],
        )

    def _api_search(self, query: str, max_results: int, wait_s: float = _DOCS_WAIT_S) -> dict[str, Any]:
        apidocs.search([], query, 1)  # reject a bad regex before any build starts
        ready = self._ensure_docs(wait_s)
        if ready is None:
            return self._index_building("catia_api_search")
        results = apidocs.search(ready[1], query, max_results)
        return operation_result(
            tool="catia_api_search",
            ok=True,
            code="OK",
            message=f"{len(results)} page(s) match '{query}'.",
            data={"results": results, **self.docs.describe()},
            modified=False,
        )

    def _api_doc(self, page: str, offset: int = 0, wait_s: float = _DOCS_WAIT_S) -> dict[str, Any]:
        if self._ensure_docs(wait_s) is None:
            return self._index_building("catia_api_doc")
        resolved, title, text, total, next_offset = self.docs.chunk(page, offset)
        message = f"API reference page '{title}'."
        if next_offset is not None:
            message += f" More text follows: call again with offset={next_offset}."
        return operation_result(
            tool="catia_api_doc",
            ok=True,
            code="OK",
            message=message,
            data={
                "page": resolved,
                "title": title,
                "text": text,
                "offset": offset,
                "total_chars": total,
                "next_offset": next_offset,
                **self.docs.describe(),
            },
            modified=False,
        )
