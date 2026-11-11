"""MCP transport with one shared CATIA connection and one serial STA worker.

Request path:

    MCP request -> validation (precompiled schemas, unknown arguments rejected)
      -> non-COM module?  yes: 'catia-http' thread pool (never waits for CATIA)
                          no:  session-health gate -> CATIA work queue
                               (queued | executing) -> the single STA worker
      -> result envelope (operation_id minted at call start, timing stamped)

See docs/server-runtime.md.
"""

from __future__ import annotations

import argparse
import asyncio
import difflib
import json
import logging
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from jsonschema import Draft202012Validator
from jsonschema.exceptions import best_match
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolRequest, CallToolResult, ServerResult, TextContent, Tool

from catia_mcp import __version__, drawing_text, guard, mock, topology
from catia_mcp.com_thread import BUSY_HRESULTS, ComWorker, hresult, init_worker
from catia_mcp.connection import CATIAConnection, normalize_platform
from catia_mcp.errors import CATIAToolError, NoActiveDocument
from catia_mcp.guide import GuideTools
from catia_mcp.health import RECOVERY_ACTIONS, SessionHealth
from catia_mcp.paths import build_commit, log_path
from catia_mcp.results import is_envelope, operation_result
from catia_mcp.scripts_library import ScriptLibraryTools
from catia_mcp.tools.assembly import AssemblyTools
from catia_mcp.tools.diagnostics import DiagnosticsTools
from catia_mcp.tools.document import DocumentTools
from catia_mcp.tools.drawing import DraftingTools
from catia_mcp.tools.drawing_annotate import DrawingAnnotateTools
from catia_mcp.tools.drawing_read import DrawingReadTools
from catia_mcp.tools.export import ExportTools
from catia_mcp.tools.gsd import GSDTools
from catia_mcp.tools.introspection import IntrospectionTools, resolve_script, script_reads_only
from catia_mcp.tools.knowledge import KnowledgeTools
from catia_mcp.tools.measurement import MeasurementTools
from catia_mcp.tools.meta import BATCH, MetaTools
from catia_mcp.tools.part_design import PartDesignTools
from catia_mcp.tools.platform import PlatformTools
from catia_mcp.tools.plm import PLMTools
from catia_mcp.tools.session import SessionTools, UiTools
from catia_mcp.tools.sketcher import SketcherTools

logger = logging.getLogger("catia_mcp")

# ── Tool module registry ─────────────────────────────────────────────────
#
# One ordered list; the order is the listing order. To add a module, import
# its class and append one entry:
#
#     ("attribute_name", ModuleClass)                      # ModuleClass(connection)
#     ("attribute_name", ModuleClass, lambda server: ...)  # custom construction
#
# A class may instead define `from_server(server)` (classmethod). Everything
# else is declared on the class itself (all optional):
#
#     uses_com = False          the module never touches COM: its tools run on
#                               the 'catia-http' pool, skip auto-connect, the
#                               busy check, the health gate and the write guard
#     USES_COM = (names,)       exceptions inside a uses_com=False module
#     CORE = (names,)           listed in the default 'core' toolset
#     STANDARD = (names,)       additionally listed in the 'standard' toolset
#     NO_AUTO_CONNECT = (names,)  the server does not attach to CATIA first
#     DOCUMENT_SWITCH = (names,)  changes which document/editor is in front
#     GUARD_EXEMPT = (names,)   writes, but never into existing content
#     HEALTH_EXEMPT = (names,)  may run while the session is blocked/unknown
#                               although not read-only (view, dialog handling)
#
# The server unions these with its own sets below.
TOOL_MODULES: list[tuple] = [
    ("session_tools", SessionTools),
    ("ui_tools", UiTools),
    ("document_tools", DocumentTools),
    ("sketcher_tools", SketcherTools),
    ("part_design_tools", PartDesignTools),
    ("gsd_tools", GSDTools),
    ("diagnostics_tools", DiagnosticsTools),
    ("drafting_tools", DraftingTools),
    ("drawing_read_tools", DrawingReadTools),
    ("drawing_annotate_tools", DrawingAnnotateTools),
    ("knowledge_tools", KnowledgeTools),
    ("assembly_tools", AssemblyTools),
    ("measurement_tools", MeasurementTools),
    ("export_tools", ExportTools),
    ("plm_tools", PLMTools),
    (
        "introspection_tools",
        IntrospectionTools,
        lambda server: IntrospectionTools(server.connection, server.allow_scripts),
    ),
    ("guide_tools", GuideTools),
    (
        "script_library_tools",
        ScriptLibraryTools,
        lambda server: ScriptLibraryTools(server.connection, server.allow_scripts),
    ),
    ("platform_tools", PlatformTools),
    ("meta_tools", MetaTools),
]

# Modules whose every tool is listed with CATIA_MCP_TOOLSET=standard (on top
# of the core): day-to-day part modelling and assemblies. Surfacing (GSD)
# and the drawing write tools stay behind catia_find_tools / catia_batch.
STANDARD_MODULES = frozenset(
    {
        "session_tools",
        "ui_tools",
        "guide_tools",
        "script_library_tools",
        "document_tools",
        "sketcher_tools",
        "part_design_tools",
        "knowledge_tools",
        "assembly_tools",
        "measurement_tools",
        "export_tools",
        "plm_tools",
        "introspection_tools",
        "diagnostics_tools",
        "drawing_read_tools",
        "meta_tools",
    }
)

TOOLSETS = ("core", "standard", "full")
_TOOLSET_ALIASES = {"all": "full", "default": "core", "": "core"}


def _json(data: Any) -> str:
    """Single-line JSON (no indentation): results are read by models, not
    people. The default separators are kept so the text matches what tools
    that return json.dumps() strings produce."""
    return json.dumps(data, ensure_ascii=False, allow_nan=False)


def structured_result(data: dict[str, Any], extra_content: list[Any] | None = None) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=_json(data)), *(extra_content or [])],
        structuredContent=data,
        isError=data.get("ok") is not True,
    )


def failure(
    code: str,
    message: str,
    stage: str,
    modified: bool | None,
    tool: str,
    data: dict[str, Any] | None = None,
    next_actions: list[str] | None = None,
) -> CallToolResult:
    return structured_result(
        operation_result(
            tool=tool,
            ok=False,
            code=code,
            message=message,
            data={"failure_stage": stage, **(data or {})},
            modified=modified,
            next_actions=next_actions,
        )
    )


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


INSTRUCTIONS = """\
Drives the user's running CATIA (3DEXPERIENCE or V5, detected on connect)
through COM. CATIA must be running (and logged in, on 3DEXPERIENCE); the
server attaches by itself, no connect call is needed.

TOOL SURFACE. Only a small core is listed; about 200 tools exist (sketcher,
part design, surfaces, drawings, assembly, knowledge, PLM, platform).
- catia_find_tools(query="fillet") searches ALL tools and returns their
  input schemas. Any tool it finds can be called by name.
- catia_batch(steps=[{tool, arguments}, ...]) runs tools, listed or not, in
  order in ONE call with the same validation and safety checks. Use it to
  cut round trips (sketch + pad + check is one batch). It stops at the first
  failing step and reports every step; steps already done stay done.
- catia_sketch_draw draws a whole sketch (entities, constraints, close) in
  one call.
- catia_run_python runs Python on the live COM objects when no tool fits;
  look members up with catia_inspect_api / catia_api_search first, keep
  proven snippets with catia_script_save. catia_guide has the recipes and
  the 3DEXPERIENCE pitfalls: read its topic before unfamiliar work.

LOOP. Start with catia_status. Act in small steps and verify each one with
catia_get_model_state (tree, bodies, volume_mm3, update errors, fingerprint;
fingerprint_only=true is the cheap check) or catia_screenshot. A write that
reports FEATURE_NO_EFFECT or WRONG_GEOMETRY_EFFECT did not do what was
asked: fix it, do not build on it. catia_undo / catia_redo report whether
the model really changed (NO_EFFECT otherwise).

FACES AND EDGES. catia_list_faces / catia_list_edges / catia_list_vertices
return an opaque token per cell with its geometry (type, area or length,
centroid, normal or axis, radius). Pass tokens, not Face.N names, to part
design, measurement, sketch supports (catia_sketch_draw support=...) and
catia_gsd_extract. Tokens die when the solid changes: on
STALE_TOPOLOGY_TOKEN list again, or pass rebind="by_descriptor" where the
tool offers it.

RESULTS. One JSON envelope per call: ok, code, message, data,
effects.modified (true / false / null = unknown), warnings, diagnostics
(timing), recovery.next_actions. Unknown arguments are rejected
(INVALID_ARGUMENT lists the valid ones). Common codes: INVALID_ARGUMENT,
UNKNOWN_TOOL, NO_ACTIVE_DOCUMENT, WRONG_DOCUMENT_TYPE, OBJECT_NOT_FOUND,
UNSUPPORTED_CAPABILITY, UPDATE_FAILED, FEATURE_NO_EFFECT,
WRONG_GEOMETRY_EFFECT, CONSTRAINT_FAILED, UNSAVED_CHANGES, COM_ERROR,
INTERNAL_ERROR, CATIA_NOT_RUNNING.

BUSY, TIMEOUTS, SESSION HEALTH. Calls to CATIA are serialized.
- CALL_CANCELLED_NOT_STARTED, or CATIA_BUSY with modified=false: the call
  never ran; retry when CATIA is free.
- CATIA_BUSY with modified=null: CATIA refused a call partway through a
  write, so part of it may be applied. The session becomes 'unknown' as
  after a timeout: inspect the model before repeating the write.
- CATIA_TIMEOUT: the call is still running inside CATIA and may complete.
  After a timed-out write the session is 'unknown' (or 'blocked' when a
  dialog is open) and writes are refused with SESSION_STATE_UNKNOWN /
  MODAL_DIALOG_BLOCKED. Recover: catia_get_ui_state (answers even while
  CATIA is blocked; catia_status and viewer screenshots wait behind the
  stuck call) to see the dialogs, catia_dismiss_dialog (OK / Close / Cancel
  only) or ask the user to close them, then catia_status; a successful read
  tool re-enables writes (catia_run_python, catia_disconnect and the steps
  of the batch that timed out do not). Inspect the model before repeating
  the write. Never blindly retry a write.

SHARED DATABASE SAFETY (3DEXPERIENCE). Writes are refused with
WRITE_PROTECTED when the target belongs to another user, is
Frozen/Released/Obsolete, or cannot be identified; pass
allow_protected_write=true only when the user explicitly asked to change
that object. Read catia_status.write_target and pass its id as target_id
on writes (or once as steps_target_id on catia_batch): the call is refused
(TARGET_MISMATCH) if another window is in front. Never save
(catia_save_document publishes to the shared space; preview=true shows what
would be written) unless the user asked. catia_close_document needs
save=true or discard_changes=true.

DRAWINGS. Read one whole with catia_drawing_read (texts come with their
formatting runs) before editing. Character positions in drawing text are
1-BASED. catia_drawing_edit_text keeps the existing formatting when the
content changes; catia_drawing_format_text frames, colours or restyles
part of a text (substring=... or start + length) or whole_text=true. Never
assign a text's content through catia_run_python: it wipes the formatting.
Annotations are placed in SHEET millimetres. Generated view edges cannot be
dimensioned by automation: ask the user to place those dimensions in the
UI, then format them.

PLATFORM (3DEXPERIENCE web services, no CATIA needed).
catia_platform_status says whether it is set up (the user runs
`catia-mcp platform-login` once). catia_platform_search,
catia_platform_get_item and catia_platform_bom read the database directly
and are read-only by default; open a hit in CATIA with
catia_open_from_database (plm_external_id + revision, or physical_id).
"""


_SCRIPT_TOOLS = frozenset({"catia_run_python", "catia_run_script"})
# Win32 window enumeration: never run against the offline mock session.
_WIN32_UI_TOOLS = frozenset({"catia_get_ui_state", "catia_dismiss_dialog"})
_CREATES_CONTENT = frozenset({"catia_new_part", "catia_new_product", "catia_new_drawing"})

# Tools that manage the connection themselves: status and the API docs must
# answer while CATIA is not running. Modules add theirs with NO_AUTO_CONNECT.
_NO_AUTO_CONNECT = frozenset(
    {"catia_connect", "catia_disconnect", "catia_status", "catia_api_search", "catia_api_doc"}
)

# Modules add theirs with DOCUMENT_SWITCH.
_DOCUMENT_SWITCH = frozenset(
    {
        "catia_new_part",
        "catia_new_product",
        "catia_new_drawing",
        "catia_open_document",
        "catia_open_from_database",
        "catia_close_document",
        "catia_activate_document",
    }
)

# Not read-only, yet never change the model: allowed while the session is
# blocked or unknown (they are how the agent looks at and recovers CATIA).
# Modules add theirs with HEALTH_EXEMPT.
_HEALTH_EXEMPT = frozenset(
    {
        "catia_connect",
        "catia_disconnect",
        "catia_screenshot",
        "catia_set_view",
        "catia_fit_all",
        "catia_export",
        "catia_drawing_print",
        "catia_drawing_export_pdf",
        "catia_dismiss_dialog",
    }
)

# Exempt from the guard by name, but write when an argument says so: they
# still accept target_id / allow_protected_write.
_CONDITIONAL_GUARD = frozenset({"catia_close_document"})

# After these the cached write target may describe another object.
_RETARGETS = frozenset(
    {"catia_save_document", "catia_set_plm_attributes", "catia_connect", "catia_disconnect"}
)

# Tools outside Part Design that can change the shape of a solid. After one
# of them succeeds (or fails with the model possibly changed) the part's
# topology tokens are invalidated: a token must never resolve to a face or
# edge of a solid that was rebuilt behind it. Part Design bumps the
# generation itself.
_RESHAPES_SOLID = frozenset(
    {
        "catia_set_parameter",
        "catia_set_parameters",
        "catia_delete_parameter",
        "catia_create_parameter",
        "catia_update_part",
        "catia_set_formula",
        "catia_delete_relation",
        "catia_create_design_table",
        "catia_gsd_thick_surface",
        "catia_gsd_close_surface",
        "catia_open_sketch",
        "catia_undo",
        "catia_redo",
        "catia_run_python",
        "catia_run_script",
    }
)

# AttributeError raised by a plain Python object ("'Foo' object has no
# attribute 'x'", "module 'm' has no attribute", "type object 'T' ..."): a
# server bug or an unexpected value, never a missing CATIA API. pywin32
# reports a missing COM member as "<unknown>.Member" / "Name.Member"
# (dynamic dispatch) or with a "'<win32com.gen_py... instance>'" repr.
_PY_ATTRIBUTE_ERROR = re.compile(
    r"^'[A-Za-z_]\w*' object has no attribute|^module '[\w.]+' has no attribute|^type object '"
)
_COM_WRAPPER_TYPES = ("CDispatch", "COMObject", "DispatchBaseClass", "CoClassBaseClass")

# Listed with CATIA_MCP_TOOLSET=core (the default): a deliberately small
# surface in the style of Fusion's MCP (look, verify, script, find, batch)
# plus the document lifecycle. Modules add their own with CORE:
#   session       status, get_model_state, get_selection, undo, redo,
#                 api_search, api_doc
#   ui            get_ui_state, dismiss_dialog
#   export        screenshot, set_view
#   introspection run_python, inspect_api
#   guide         guide                scripts   script_list, script_save
#   sketcher      sketch_draw          meta      find_tools, batch
#   platform      platform_status / search / get_item / bom
# Everything else is found with catia_find_tools and called by name or
# through catia_batch (every registered tool is callable whatever is listed).
CORE_TOOLS = frozenset(
    {
        # document lifecycle
        "catia_list_documents",
        "catia_get_active_document_info",
        "catia_new_part",
        "catia_new_product",
        "catia_open_document",
        "catia_activate_document",
        "catia_save_document",
        "catia_close_document",
        # PLM database (3DEXPERIENCE, over COM)
        "catia_search_database",
        "catia_open_from_database",
        # measure
        "catia_measure_between",
        "catia_measure_element",
        "catia_get_bounding_box",
        # drawings: read everything, edit and format text
        "catia_drawing_read",
        "catia_drawing_edit_text",
        "catia_drawing_format_text",
    }
)

# catia_fit_all moves the camera: it is not in the read-only names.
_READ_ONLY = re.compile(
    r"^catia_(status|diagnose|inspect_api|api_search|api_doc|screenshot|"
    r"(list|get|measure|search)_.*|.*_list_.*|.*_get_.*)$"
)
_DESTRUCTIVE = re.compile(
    r"^catia_(close_document|delete_.*|run_python|run_script|set_plm_attributes|"
    r"save_document|disconnect|.*_delete_.*)$"
)

# Names the regex would get wrong. A definition's own `annotations` win.
_ANNOTATION_OVERRIDES: dict[str, dict[str, Any]] = {
    # refresh (the default) regenerates the views: not a read.
    "catia_drawing_list_dimensions": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "catia_fit_all": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
}


def default_annotations(name: str) -> dict[str, Any]:
    """MCP tool hints derived from the tool's name (a definition may set its
    own). Reads change nothing; most writes add features without destroying
    existing ones."""
    if name in _ANNOTATION_OVERRIDES:
        return dict(_ANNOTATION_OVERRIDES[name])
    if _READ_ONLY.match(name):
        return {"readOnlyHint": True, "openWorldHint": False}
    return {
        "readOnlyHint": False,
        "destructiveHint": bool(_DESTRUCTIVE.match(name)),
        "openWorldHint": False,
    }


def is_guarded(definition: dict[str, Any], exempt: frozenset[str] | set[str] | None = None) -> bool:
    """Modifying tools that act on existing content go through the guard."""
    name = definition["name"]
    if name in (guard.EXEMPT if exempt is None else exempt):
        return False
    hints = definition.get("annotations") or default_annotations(name)
    return not hints.get("readOnlyHint", False)


def _with_guard_args(definition: dict[str, Any]) -> dict[str, Any]:
    schema = dict(definition["inputSchema"])
    properties = dict(schema.get("properties") or {})
    for key, spec in guard.GUARD_SCHEMA.items():
        properties.setdefault(key, spec)
    schema["properties"] = properties
    return schema


def _preview(arguments: dict[str, Any]) -> str:
    text = repr(arguments)
    return text if len(text) <= 500 else text[:500] + "..."


def _dialog_titles() -> list[str]:
    """Titles of open CATIA dialogs (window enumeration, no COM call)."""
    if mock.enabled():
        return []  # never report a real CATIA's dialogs while driving the mock
    try:
        from catia_mcp.winutil import catia_dialog_titles

        return list(catia_dialog_titles() or [])
    except Exception:  # noqa: BLE001 -- hint only
        return []


def _script_changed_model(name: str, result: Any) -> bool:
    """A script the static check called read-only that changed the model
    anyway (fingerprint, or the document went from saved to modified)."""
    if name not in _SCRIPT_TOOLS or not isinstance(result, dict):
        return False
    effects = result.get("effects") if isinstance(result.get("effects"), dict) else {}
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    return effects.get("modified") is True or data.get("read_only_contradicted") is True


def _dialog_hint(titles: list[str] | None = None) -> str:
    titles = _dialog_titles() if titles is None else titles
    if not titles:
        return ""
    return " Open CATIA dialog(s): " + "; ".join(repr(t) for t in titles) + "."


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def unsupported_message(name: str, error: Exception, is_3dx: bool) -> str:
    message = (
        f"UNSUPPORTED_CAPABILITY in {name}: the required CATIA automation API "
        f"did not resolve ({error}). The API may be absent from this CATIA release, "
        "or a stale pywin32 gen_py cache may be blocking resolution. Clearing caches "
        "cannot add an absent API. For a stale cache, close CATIA and the server, "
        "delete the %TEMP%\\gen_py folder, restart and retry once. A missing "
        "workbench licence can also lock methods. Run catia_diagnose for details."
    )
    if is_3dx:
        message += (
            " On 3DEXPERIENCE, member names can differ from V5: catia_inspect_api lists "
            "what this installation exposes, and DSYAutomation.chm (win_b64\\code\\bin) "
            "documents it. Your role/licence also gates some services."
        )
    return message


def _is_python_attribute_error(error: AttributeError) -> bool:
    text = str(error)
    if not _PY_ATTRIBUTE_ERROR.match(text):
        return False
    return not any(text.startswith(f"'{name}'") for name in _COM_WRAPPER_TYPES)


@dataclass
class BatchState:
    """Shared by the steps of one catia_batch."""

    # Write target of the batch, valid only while the editor identity it
    # was read under (guard.target_identity) is still in front.
    target: dict[str, Any] | None = None
    target_key: tuple | None = None
    has_target: bool = False


@dataclass
class CallContext:
    """One tool call (or one batch step) from start to envelope."""

    operation_id: str
    tool: str
    enqueued: float = field(default_factory=time.monotonic)
    started: float | None = None
    group_id: str | None = None
    batch: BatchState | None = None
    # Timeout bookkeeping between the event loop and the worker.
    lock: threading.Lock = field(default_factory=threading.Lock)
    timed_out: bool = False
    finished: bool = False
    outcome: tuple[bool | None, str | None] = (None, None)
    health_note: dict[str, Any] | None = None

    def timing(self) -> dict[str, Any]:
        now = time.monotonic()
        started = self.started if self.started is not None else now
        return {
            "kind": "timing",
            "queued_ms": round(max(0.0, started - self.enqueued) * 1000, 1),
            "elapsed_ms": round(max(0.0, now - started) * 1000, 1),
        }


class CATIAMCPServer:
    def __init__(self, platform: str | None = None, allow_scripts: bool | None = None) -> None:
        self.server = Server("catia-mcp", version=__version__, instructions=INSTRUCTIONS)
        self.connection = CATIAConnection(platform)
        if allow_scripts is None:
            allow_scripts = _env_flag("CATIA_MCP_ALLOW_SCRIPTS")
        self.allow_scripts = bool(allow_scripts)
        # The single CATIA STA worker and its queue; non-COM modules run on
        # a separate pool so they answer while CATIA is busy or closed.
        self._com = ComWorker(initializer=init_worker, name="catia-sta")
        self._http_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="catia-http")
        self._executor = self._com  # former attribute name (tests, embedders)
        self._tls = threading.local()
        self._closed = False
        self.health = SessionHealth()
        self._started = time.monotonic()
        self._busy: tuple[str, float] | None = None
        self._calls = 0
        self._catia_state: dict[str, Any] = {"connected": False, "platform": None, "caption": None}
        # An EXECUTING call still running after call_timeout is reported to
        # the client (the clock starts when it starts executing). A call
        # still QUEUED after queue_timeout is cancelled and never runs. While
        # the worker stays inside one call past busy_grace, new calls fail
        # fast instead of queuing.
        self.call_timeout = _env_float("CATIA_MCP_CALL_TIMEOUT", 600.0)
        self.queue_timeout = _env_float("CATIA_MCP_QUEUE_TIMEOUT", 60.0)
        self.busy_grace = _env_float("CATIA_MCP_BUSY_GRACE", 30.0)
        self._target_cache = guard.TargetCache(_env_float("CATIA_MCP_GUARD_TTL", 2.0))
        self.toolset = self._normalize_toolset(os.environ.get("CATIA_MCP_TOOLSET", "core"))
        self._tool_modules: list[Any] = []
        self._module_names: dict[int, str] = {}
        for entry in TOOL_MODULES:
            attribute, cls = entry[0], entry[1]
            if len(entry) > 2:
                module = entry[2](self)
            elif hasattr(cls, "from_server"):
                module = cls.from_server(self)
            else:
                module = cls(self.connection)
            setattr(self, attribute, module)
            self._tool_modules.append(module)
            self._module_names[id(module)] = attribute
        # catia_status reports the session health; the run_python write
        # guard is decided here from script_reads_only(arguments).
        self.session_tools.health_provider = self._health_for_status
        self.introspection_tools.guard_wired = True
        self._generation_seen = self.connection.generation
        self._register()
        self._setup_handlers()

    # ── Registration ──

    @staticmethod
    def _normalize_toolset(value: str | None) -> str:
        key = (value or "").strip().lower()
        key = _TOOLSET_ALIASES.get(key, key)
        if key not in TOOLSETS:
            logger.warning("Unknown CATIA_MCP_TOOLSET %r; using 'core'", value)
            return "core"
        return key

    def _register(self) -> None:
        """Build the router, effective schemas, validators, annotations and
        the per-toolset listings once."""
        self._tool_router: dict[str, Any] = {}
        self._definitions: dict[str, dict[str, Any]] = {}
        self._schemas: dict[str, dict] = {}
        self._validators: dict[str, Draft202012Validator] = {}
        self._allowed_args: dict[str, frozenset[str] | None] = {}
        self._annotations: dict[str, dict[str, Any]] = {}
        self._guarded: set[str] = set()
        self._guard_args: set[str] = set()
        self._non_com: set[str] = set()
        self._tool_module_name: dict[str, str] = {}
        core = set(CORE_TOOLS)
        standard: set[str] = set()
        no_auto_connect = set(_NO_AUTO_CONNECT)
        document_switch = set(_DOCUMENT_SWITCH)
        guard_exempt = set(guard.EXEMPT)
        health_exempt = set(_HEALTH_EXEMPT)
        raw: list[tuple[Any, dict[str, Any]]] = []
        for module in self._tool_modules:
            cls = type(module)
            core.update(getattr(cls, "CORE", ()))
            standard.update(getattr(cls, "STANDARD", ()))
            no_auto_connect.update(getattr(cls, "NO_AUTO_CONNECT", ()))
            document_switch.update(getattr(cls, "DOCUMENT_SWITCH", ()))
            guard_exempt.update(getattr(cls, "GUARD_EXEMPT", ()))
            health_exempt.update(getattr(cls, "HEALTH_EXEMPT", ()))
            non_com_module = getattr(module, "uses_com", True) is False
            com_exceptions = set(getattr(cls, "USES_COM", ()))
            attribute = self._module_names[id(module)]
            for definition in module.get_tool_definitions():
                name = definition["name"]
                if name in self._tool_router:
                    raise ValueError(f"Duplicate tool: {name}")
                self._tool_router[name] = module
                self._tool_module_name[name] = attribute.removesuffix("_tools")
                if non_com_module and name not in com_exceptions:
                    self._non_com.add(name)
                if attribute in STANDARD_MODULES:
                    standard.add(name)
                raw.append((module, definition))
        self._no_auto_connect = frozenset(no_auto_connect)
        self._document_switch = frozenset(document_switch)
        self._guard_exempt = frozenset(guard_exempt)
        self._health_exempt = frozenset(health_exempt)
        self._retargets = self._document_switch | _SCRIPT_TOOLS | _RETARGETS
        for _module, definition in raw:
            name = definition["name"]
            definition = dict(definition)
            hints = dict(definition.get("annotations") or default_annotations(name))
            # Hints a definition left out get explicit values (MCP's own
            # defaults are destructive=true, openWorld=true).
            hints.setdefault("readOnlyHint", False)
            hints.setdefault("openWorldHint", False)
            if not hints["readOnlyHint"]:
                hints.setdefault("destructiveHint", bool(_DESTRUCTIVE.match(name)))
            definition["annotations"] = hints
            self._annotations[name] = hints
            # _guarded: the tools that take target_id / allow_protected_write.
            # _needs_guard() decides per call (close only when it saves, a
            # script only when it writes).
            if name not in self._non_com and (
                is_guarded(definition, self._guard_exempt) or name in _CONDITIONAL_GUARD
            ):
                self._guarded.add(name)
                self._guard_args.add(name)
            schema = (
                _with_guard_args(definition)
                if name in self._guard_args
                else dict(definition["inputSchema"])
            )
            # Truthful schemas: an argument the tool does not declare is
            # rejected, not silently dropped (a module may opt out by
            # setting additionalProperties itself).
            schema.setdefault("additionalProperties", False)
            definition["inputSchema"] = schema
            self._schemas[name] = schema
            self._validators[name] = Draft202012Validator(schema)
            strict = schema.get("additionalProperties") is False and not schema.get(
                "patternProperties"
            )
            self._allowed_args[name] = (
                frozenset(schema.get("properties") or {}) if strict else None
            )
            self._definitions[name] = definition
        names = set(self._tool_router)
        self._toolsets: dict[str, frozenset[str]] = {
            "core": frozenset(core & names),
            "standard": frozenset((core | standard) & names),
            "full": frozenset(names),
        }
        self._tool_objects = {
            name: Tool(**definition) for name, definition in self._definitions.items()
        }
        self._listings: dict[str, list[Tool]] = {}
        self._catalog: list[dict[str, Any]] | None = None

    def _setup_handlers(self) -> None:
        @self.server.list_tools()
        async def handle_list_tools() -> list[Tool]:
            return self.list_tools()

        async def handle_call_tool(request: CallToolRequest) -> ServerResult:
            # Registered directly rather than through Server.call_tool(): the
            # SDK wrapper re-reads the tool list and warns for every call to
            # an unlisted tool, and validation is done here against the
            # precompiled schemas.
            params = request.params
            return ServerResult(await self.call_tool(params.name, params.arguments or {}))

        self.server.request_handlers[CallToolRequest] = handle_call_tool

    def listed_names(self, toolset: str | None = None) -> frozenset[str]:
        return self._toolsets[self._normalize_toolset(toolset or self.toolset)]

    def list_tools(self) -> list[Tool]:
        """The tools of the active toolset (CATIA_MCP_TOOLSET: core by
        default, standard, full), annotated, with effective schemas. Built
        once per toolset. Every tool stays callable by name and through
        catia_batch whatever is listed."""
        toolset = self._normalize_toolset(self.toolset)
        listing = self._listings.get(toolset)
        if listing is None:
            names = self._toolsets[toolset]
            listing = [tool for name, tool in self._tool_objects.items() if name in names]
            self._listings[toolset] = listing
        return list(listing)

    def tool_catalog(self) -> list[dict[str, Any]]:
        """Every registered tool, for catia_find_tools."""
        if self._catalog is None:
            self._catalog = [
                {
                    "name": name,
                    "module": self._tool_module_name[name],
                    "description": definition.get("description", ""),
                    "inputSchema": definition["inputSchema"],
                    "annotations": self._annotations[name],
                    "read_only": bool(self._annotations[name].get("readOnlyHint")),
                    "guarded": name in self._guarded,
                    "uses_com": name not in self._non_com,
                }
                for name, definition in self._definitions.items()
            ]
        listed = self.listed_names()
        return [{**tool, "listed": tool["name"] in listed} for tool in self._catalog]

    # ── Runtime state (read by /health and the busy guard) ──

    def status(self) -> dict[str, Any]:
        """Health payload. Never touches COM: it reads what the worker last
        recorded, so it answers even while CATIA is blocked. `status` is the
        session-health state (healthy / blocked / unknown / disconnected)."""
        busy = None
        if self._busy is not None:
            tool, since = self._busy
            busy = {"tool": tool, "seconds": round(time.monotonic() - since, 1)}
        health = self.health.snapshot()
        return {
            "service": "catia-mcp",
            "status": health["state"],
            "health": health,
            "version": __version__,
            "pid": os.getpid(),
            "uptime_s": round(time.monotonic() - self._started, 1),
            "tools": len(self._tool_router),
            "tools_listed": len(self.listed_names()),
            "calls": self._calls,
            "busy": busy,
            "queued": self._com.depth,
            "catia": dict(self._catia_state),
            "scripts": self.allow_scripts,
            "toolset": self.toolset,
            "commit": build_commit(),
            "log": str(log_path()),
            "platform": self._platform_health(),
            **mock.health(self.connection),
        }

    def _health_for_status(self) -> dict[str, Any]:
        """Session health for catia_status, which attaches by itself: the
        attach it just made must already show (plain attribute read)."""
        self._follow_connection()
        return self.health.snapshot()

    def _platform_health(self) -> dict[str, Any] | None:
        """Web-services client state (no network I/O, no secrets)."""
        tools = getattr(self, "platform_tools", None)
        try:
            return tools.health() if tools is not None else None
        except Exception:  # noqa: BLE001 -- status only
            return None

    def _record_connection(self) -> None:
        """Plain attribute reads only: a COM call here could block the
        worker after the busy marker is cleared."""
        conn = self.connection
        connected = conn.app is not None
        self._catia_state = {
            "connected": connected,
            "platform": conn.platform_label if connected else None,
            "caption": conn.caption if connected else None,
        }
        self._follow_connection()

    def _follow_connection(self) -> bool:
        """Tell session health whether CATIA is attached (plain attribute
        reads). A detach the user asked for (catia_disconnect) is not a
        lost CATIA: it must not end a blocked or unknown session."""
        conn = self.connection
        connected = conn.app is not None
        if connected and getattr(conn, "detached_by_user", False):
            conn.detached_by_user = False  # attached again (by whatever path)
        lost = not connected and not getattr(conn, "detached_by_user", False)
        self.health.connection_changed(connected, lost=lost)
        return connected

    # ── Classification ──

    def _uses_com(self, name: str, arguments: dict[str, Any]) -> bool:
        if name == BATCH:
            steps = arguments.get("steps") or []
            return any(
                isinstance(step, dict)
                and step.get("tool") in self._tool_router
                and step.get("tool") not in self._non_com
                and step.get("tool") != BATCH
                for step in steps
            ) or bool(arguments.get("final_screenshot"))
        return name not in self._non_com

    def _mutates(self, name: str, arguments: dict[str, Any]) -> bool:
        """Whether this call may change the model or the database (decides
        the health gate and what a timeout or failure may claim)."""
        if name == BATCH:
            return any(
                isinstance(step, dict)
                and self._mutates(str(step.get("tool")), step.get("arguments") or {})
                for step in (arguments.get("steps") or [])
                if isinstance(step, dict) and step.get("tool") != BATCH
            )
        if name not in self._tool_router or name in self._non_com:
            return False
        if name in self._health_exempt:
            return False
        if name == "catia_save_document" and arguments.get("preview"):
            return False
        if name == "catia_run_python" and script_reads_only(arguments):
            # script_reads_only is an allow-list: an unknown method, getattr,
            # an alias or an import counts as a possible write.
            return False
        if name == "catia_drawing_list_dimensions":
            return arguments.get("refresh", True) is not False
        return not self._annotations[name].get("readOnlyHint", False)


    def _validation_error(self, name: str, arguments: Any) -> str | None:
        if not isinstance(arguments, dict):
            return f"The arguments of {name} must be an object."
        allowed = self._allowed_args.get(name)
        if allowed is not None:
            unknown = [key for key in arguments if key not in allowed]
            if unknown:
                valid = ", ".join(sorted(allowed)) or "(none: this tool takes no arguments)"
                return (
                    f"Unknown argument(s) {', '.join(repr(key) for key in unknown)} for "
                    f"{name}. Valid arguments: {valid}."
                )
        error = best_match(self._validators[name].iter_errors(arguments))
        if error is None:
            return None
        path = ".".join(str(part) for part in error.absolute_path)
        return f"{path}: {error.message}" if path else error.message

    # ── Envelope helpers ──

    def _stamp(self, envelope: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
        envelope["operation_id"] = ctx.operation_id
        diagnostics = envelope.get("diagnostics")
        if not isinstance(diagnostics, list):
            diagnostics = [] if diagnostics is None else [diagnostics]
        envelope["diagnostics"] = [*diagnostics, ctx.timing()]
        if ctx.health_note is not None:
            envelope["diagnostics"].append(ctx.health_note)
        if ctx.group_id is not None:
            recovery = envelope.get("recovery")
            if isinstance(recovery, dict):
                recovery["operation_group_id"] = ctx.group_id
        return envelope

    def _failure(
        self,
        ctx: CallContext,
        code: str,
        message: str,
        stage: str,
        modified: bool | None,
        data: dict[str, Any] | None = None,
        next_actions: list[str] | None = None,
    ) -> CallToolResult:
        envelope = operation_result(
            tool=ctx.tool,
            ok=False,
            code=code,
            message=message,
            data={"failure_stage": stage, **(data or {})},
            modified=modified,
            next_actions=next_actions,
        )
        return structured_result(self._stamp(envelope, ctx))

    def envelope_with_content(self, envelope: dict[str, Any], content: list[Any]) -> CallToolResult:
        """An envelope plus non-text content blocks (images). The server
        stamps it and writes the JSON text block on the way out."""
        return CallToolResult(
            content=[TextContent(type="text", text=""), *content],
            structuredContent=envelope,
            isError=envelope.get("ok") is not True,
        )

    def _normalise(
        self, name: str, arguments: dict[str, Any], result: Any, ctx: CallContext
    ) -> CallToolResult:
        """Every tool result leaves with a structuredContent envelope."""
        if isinstance(result, CallToolResult):
            envelope = result.structuredContent
            if not is_envelope(envelope):
                # A module built its own content (image plus text): keep it
                # and attach the envelope it lacks.
                blocks = list(result.content or [])
                kinds = [getattr(block, "type", type(block).__name__) for block in blocks]
                text = next((b.text for b in blocks if isinstance(b, TextContent)), "")
                ok = result.isError is not True
                mutating = self._mutates(name, arguments)
                data: dict[str, Any] = {"content_types": kinds}
                if isinstance(envelope, dict):
                    data["result"] = envelope
                envelope = self._stamp(
                    operation_result(
                        tool=name,
                        ok=ok,
                        code="OK" if ok else "TOOL_ERROR",
                        message=text or f"{name} returned {len(blocks)} content block(s).",
                        data=data,
                        modified=False if not mutating else (True if ok else None),
                    ),
                    ctx,
                )
                return CallToolResult(content=blocks, structuredContent=envelope, isError=not ok)
            self._stamp(envelope, ctx)
            rest = list(result.content or [])
            if rest and isinstance(rest[0], TextContent):
                rest = rest[1:]
            logger.info("Tool result %s: %s %s", ctx.operation_id, name, envelope.get("code"))
            return structured_result(envelope, rest)
        if is_envelope(result):
            logger.info("Tool result %s: %s %s", ctx.operation_id, name, result.get("code"))
            return structured_result(self._stamp(result, ctx))
        modified = self._mutates(name, arguments)
        warnings: list[str] = []
        content: list[Any] | None = None
        data: dict[str, Any] = {}
        if isinstance(result, list) and result and not isinstance(result[0], (dict, str, int, float)):
            # MCP content blocks (a screenshot): passed on as they are.
            content = list(result)
            kinds = [getattr(block, "type", type(block).__name__) for block in content]
            message = f"{name} returned {len(content)} content block(s): {', '.join(kinds)}."
            data = {"content_types": kinds}
        elif isinstance(result, (dict, list)):
            message = f"{name} returned data."
            data = result if isinstance(result, dict) else {"items": result}
        elif result is None:
            message = f"{name} finished and returned nothing."
            warnings.append("The tool returned no result; verify its effect.")
        else:
            text = result if isinstance(result, str) else str(result)
            message = text
            stripped = text.lstrip()
            if stripped[:1] in ("{", "["):
                try:
                    parsed = json.loads(text)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    data, message = parsed, f"{name} returned data."
                elif isinstance(parsed, list):
                    data, message = {"items": parsed}, f"{name} returned {len(parsed)} item(s)."
            content = [TextContent(type="text", text=text)]
        logger.info("Tool result %s: %s", ctx.operation_id, message[:200])
        envelope = self._stamp(
            operation_result(
                tool=name,
                ok=True,
                code="OK",
                message=message,
                data=data,
                modified=modified,
                warnings=warnings,
            ),
            ctx,
        )
        if content is None:
            return structured_result(envelope)
        # Legacy text and image results keep their content verbatim; the
        # envelope travels as structuredContent.
        return CallToolResult(content=content, structuredContent=envelope, isError=False)

    # ── Dispatch (event loop side) ──

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> CallToolResult:
        result = await self._dispatch(name, arguments)
        if mock.is_mock(self.connection):
            # Every result of a mock session says so (validation failures,
            # timeouts and busy rejections included).
            result = mock.label_call_result(result)
        return result

    async def _dispatch(self, name: str, arguments: dict[str, Any]) -> CallToolResult:
        ctx = CallContext(operation_id=uuid4().hex, tool=name)
        logger.info("Tool call %s: %s(%s)", ctx.operation_id, name, _preview(arguments))
        try:
            return await self._call_tool(name, arguments, ctx)
        except asyncio.CancelledError:
            raise
        except (Exception, SystemExit) as error:  # the transport must always get an envelope
            # SystemExit: no tool call may end the server process (asyncio
            # would re-raise it out of the event loop). The worker and
            # _invoke already convert it; this is the last line of defence.
            logger.exception("Dispatch failed %s: %s", ctx.operation_id, name)
            return self._failure(
                ctx, "INTERNAL_ERROR",
                f"Server error while dispatching {name}: {type(error).__name__}: {error}",
                "dispatch", None,
            )

    async def _call_tool(
        self, name: str, arguments: dict[str, Any], ctx: CallContext
    ) -> CallToolResult:
        rejected = self._precheck(name, arguments, ctx)
        if rejected is not None:
            return rejected
        loop = asyncio.get_running_loop()
        if not self._uses_com(name, arguments):
            future = loop.run_in_executor(self._http_pool, self._execute_plain, name, arguments, ctx)
            try:
                return await asyncio.wait_for(asyncio.shield(future), self.call_timeout)
            except asyncio.TimeoutError:
                future.add_done_callback(_consume)
                return self._failure(
                    ctx, "TOOL_TIMEOUT",
                    f"{name} did not finish within {self.call_timeout:.0f} s; it is still "
                    "running in the server.",
                    "execute", None if not self._annotations[name].get("readOnlyHint") else False,
                )
        mutating = self._mutates(name, arguments)
        if name != BATCH and mutating:
            blocked = self._health_rejection(name, ctx)
            if blocked is not None:
                return blocked
        if self._busy is not None:
            tool, since = self._busy
            waited = time.monotonic() - since
            if waited > self.busy_grace:
                # The worker is still inside an earlier call (typically a CATIA
                # modal dialog). Queuing more work behind it would hang the
                # client too, so answer now.
                return self._failure(
                    ctx,
                    "CATIA_BUSY",
                    f"CATIA has been busy with {tool} for {waited:.0f} s, so this call was "
                    "not started. CATIA is probably showing a dialog or still computing: "
                    "look at the CATIA window, close any dialog, then retry."
                    + _dialog_hint(self._dialogs()),
                    "queue",
                    False,
                    {"busy_tool": tool, "busy_seconds": round(waited, 1), "call_state": "not_queued"},
                )
        call = self._com.submit(lambda: self._execute_tool(name, arguments, ctx), name)
        started = asyncio.wrap_future(call.started)
        try:
            try:
                await asyncio.wait_for(asyncio.shield(started), self.queue_timeout)
            except asyncio.TimeoutError:
                if call.cancel():
                    return self._never_started(name, ctx, call.queued_seconds)
                # It started in the same instant: fall through and wait for it.
            done = asyncio.wrap_future(call.done)
            done.add_done_callback(_consume)
            remaining = max(0.0, (call.started_at or time.monotonic()) + self.call_timeout
                            - time.monotonic())
            try:
                return await asyncio.wait_for(asyncio.shield(done), remaining)
            except asyncio.TimeoutError:
                return self._timed_out(name, ctx, mutating)
        except asyncio.CancelledError:
            if call.cancel():
                logger.info("Cancelled before start %s: %s never ran", ctx.operation_id, name)
            else:
                # COM cannot be cancelled: the worker finishes the call before
                # it takes the next one.
                logger.warning(
                    "Client cancelled %s while %s was executing; it continues in CATIA",
                    ctx.operation_id, name,
                )
            raise

    def _precheck(self, name: str, arguments: Any, ctx: CallContext) -> CallToolResult | None:
        """Unknown tool / invalid arguments: answered without any thread or
        COM access."""
        if name not in self._tool_router:
            close = difflib.get_close_matches(name, list(self._tool_router), n=3, cutoff=0.6)
            hint = f" Did you mean {', '.join(close)}?" if close else ""
            return self._failure(
                ctx, "UNKNOWN_TOOL",
                f"Unknown tool: {name}.{hint} catia_find_tools searches every tool.",
                "validate", False, {"suggestions": close},
            )
        problem = self._validation_error(name, arguments)
        if problem is not None:
            return self._failure(ctx, "INVALID_ARGUMENT", problem, "validate", False)
        return None

    def _health_rejection(self, name: str, ctx: CallContext) -> CallToolResult | None:
        error = self.health.rejection(name)
        if error is None:
            return None
        logger.warning("Rejected %s: %s (%s)", ctx.operation_id, name, error.code)
        return self._failure(
            ctx, error.code, str(error), "health", False,
            {"session_health": self.health.snapshot()}, list(RECOVERY_ACTIONS),
        )

    def _never_started(self, name: str, ctx: CallContext, waited: float) -> CallToolResult:
        busy = self._busy[0] if self._busy is not None else None
        logger.warning(
            "Cancelled in queue %s: %s waited %.1f s behind %s", ctx.operation_id, name, waited, busy
        )
        return self._failure(
            ctx,
            "CALL_CANCELLED_NOT_STARTED",
            f"{name} waited {waited:.0f} s in the queue"
            + (f" behind {busy}" if busy else "")
            + " and was cancelled. It never started: nothing was changed and it will "
            "not run later. CATIA is probably showing a dialog or still computing; "
            "check the CATIA window, then retry." + _dialog_hint(self._dialogs()),
            "queue",
            False,
            {"call_state": "queued", "queued_seconds": round(waited, 1), "busy_tool": busy},
        )

    def _timed_out(self, name: str, ctx: CallContext, mutating: bool) -> CallToolResult:
        dialogs = self._dialogs()
        with ctx.lock:
            ctx.timed_out = True
            state = self.health.call_timed_out(name, ctx.operation_id, mutating, dialogs)
            if ctx.finished:
                self.health.call_finished(ctx.operation_id, *ctx.outcome)
        logger.warning(
            "Timed out %s: %s still executing after %.0f s (health: %s)",
            ctx.operation_id, name, self.call_timeout, state,
        )
        return self._failure(
            ctx,
            "CATIA_TIMEOUT",
            f"{name} did not finish within {self.call_timeout:.0f} s of starting. It is "
            "still running inside CATIA and may yet complete; CATIA may be waiting on a "
            "dialog. Check the CATIA window, then inspect the model before repeating a "
            "write." + _dialog_hint(dialogs)
            + (
                f" The session is now '{state}': modifying tools are refused until "
                "catia_status (or another read) succeeds."
                if mutating
                else ""
            ),
            "execute",
            None if mutating else False,
            {"call_state": "executing", "session_health": self.health.snapshot(),
             "dialogs": dialogs},
            list(RECOVERY_ACTIONS) if mutating else None,
        )

    # ── Execution (worker side) ──

    def _execute_plain(self, name: str, arguments: dict[str, Any], ctx: CallContext) -> CallToolResult:
        """A non-COM tool on the 'catia-http' pool: no busy slot, no
        connection, no guard."""
        ctx.started = time.monotonic()
        self._calls += 1
        return self._run_step(name, arguments, ctx)

    def _execute_tool(self, name: str, arguments: dict[str, Any], ctx: CallContext) -> CallToolResult:
        """One queued call on the CATIA worker."""
        ctx.started = time.monotonic()
        self._busy = (name, ctx.started)
        self._calls += 1
        result: CallToolResult | None = None
        try:
            with self.connection.call_scope():
                result = self._run_step(name, arguments, ctx)
            return result
        finally:
            try:
                self._record_connection()
            except Exception:
                logger.debug("Could not record the connection state", exc_info=True)
            self._busy = None
            envelope = getattr(result, "structuredContent", None) or {}
            with ctx.lock:
                ctx.finished = True
                ctx.outcome = (envelope.get("ok"), envelope.get("code"))
                if ctx.timed_out:
                    self.health.call_finished(ctx.operation_id, *ctx.outcome)

    def _run_step(self, name: str, arguments: dict[str, Any], ctx: CallContext) -> CallToolResult:
        """The full pipeline for one tool: validation, health gate, then the
        tool. Used for direct calls and for every catia_batch step."""
        rejected = self._precheck(name, arguments, ctx)
        if rejected is not None:
            return rejected
        module = self._tool_router[name]
        if name in _WIN32_UI_TOOLS and (mock.enabled() or mock.is_mock(self.connection)):
            # The Win32 probe would find (and catia_dismiss_dialog would
            # press buttons in) a real CATIA running next to the mock.
            return self._failure(
                ctx, "UNSUPPORTED_CAPABILITY",
                f"{name} looks at real CATIA windows; the offline mock session has none.",
                "execute", False,
            )
        if module is getattr(self, "platform_tools", None) and (
            mock.enabled() or mock.is_mock(self.connection)
        ):
            # The mock replaces the CATIA session only: the platform client
            # would still log in to the real tenant from the environment and
            # its answer would be labelled "no real CATIA was involved".
            return self._failure(
                ctx, "UNSUPPORTED_CAPABILITY",
                f"{name} talks to the real 3DEXPERIENCE platform; the offline mock "
                "session never contacts it. Nothing was sent.",
                "execute", False,
            )
        if name in self._non_com or name == BATCH:
            return self._invoke(module, name, arguments, ctx, com=False)
        if not self._on_com_thread():
            return self._failure(
                ctx, "INTERNAL_ERROR",
                f"{name} needs CATIA but was dispatched off the CATIA worker thread.",
                "dispatch", False,
            )
        mutating = self._mutates(name, arguments)
        if mutating:
            # Checked again here: the session may have become unknown while
            # this call waited in the queue.
            blocked = self._health_rejection(name, ctx)
            if blocked is not None:
                return blocked
        latched = not self.health.allows_mutation
        result = self._invoke(module, name, arguments, ctx, com=True)
        connected = self._follow_connection()
        if (
            latched
            and not mutating
            and result.isError is not True
            and name not in self._health_exempt
            and name not in _SCRIPT_TOOLS
        ):
            # A read that ran after the stuck call returned (single worker)
            # re-establishes the session, unless a dialog is still open. A
            # script never does (its read-only verdict is a static guess),
            # nor does a step of the batch that caused the latch (group_id).
            restored = self.health.read_succeeded(
                name, connected, self._dialogs(), group_id=ctx.group_id
            )
            if restored:
                logger.info("Session health restored by %s (%s)", name, ctx.operation_id)
                result = _with_diagnostic(
                    result, {"kind": "session_health", "restored": True, **self.health.snapshot()}
                )
        return result

    def _dialogs(self) -> list[str]:
        """Open CATIA dialogs, never those of a real CATIA while this server
        drives a mock session (CATIA_MCP_MOCK, or a mock Application
        installed on the connection)."""
        if mock.is_mock(self.connection):
            return []
        return _dialog_titles()

    def _on_com_thread(self) -> bool:
        return threading.current_thread().name.startswith("catia-sta")

    def _invoke(
        self, module: Any, name: str, arguments: dict[str, Any], ctx: CallContext, com: bool
    ) -> CallToolResult:
        original = arguments
        arguments = dict(arguments)
        target_id = None
        override = False
        if name in self._guard_args:
            target_id = arguments.pop("target_id", None)
            override = bool(arguments.pop("allow_protected_write", False))
        stage = "connect" if com else "execute"
        try:
            target = None
            if com:
                if name not in self._no_auto_connect:
                    self.connection.ensure_connected()
                self._reset_stale_modules()
                if name in self._document_switch:
                    # A sketch left open in the previous document must not be
                    # closed or used as a profile in the next one.
                    sketcher = getattr(self, "sketcher_tools", None)
                    if sketcher is not None:
                        sketcher.reset_session_state()
                    # Nor may a sketch name remembered from the document
                    # being left become the default profile in the next.
                    self.connection.last_closed_sketch = None
                stage = "connect" if name == "catia_connect" else "execute"
                if self._needs_guard(name, arguments) or (target_id and name in self._guard_args):
                    target = self._guard(module, name, arguments, target_id, override, ctx)
                script_code = ""
                if name in _SCRIPT_TOOLS:
                    script_code = self._script_code(name, arguments)
                    self._log_script(name, script_code, target)
            if name == BATCH:
                self._tls.ctx = ctx
                if ctx.batch is None:
                    ctx.batch = BatchState()
            result = None
            try:
                result = module.execute(name, arguments)
            finally:
                if name == BATCH:
                    self._tls.ctx = None
                if com and name in self._retargets:
                    self._forget_target(ctx)
                if com and name in _RESHAPES_SOLID and (
                    self._mutates(name, original) or _script_changed_model(name, result)
                ):
                    self._invalidate_topology()
            if com:
                if name in _SCRIPT_TOOLS and isinstance(result, dict):
                    self._audit_script(script_code, target, result)
                if name in _CREATES_CONTENT:
                    self._learn_login()
            return self._normalise(name, original, result, ctx)
        except CATIAToolError as error:
            logger.warning("Tool failed %s: %s: %s %s", ctx.operation_id, name, error.code, error)
            if com and name in _SCRIPT_TOOLS and error.modified is True:
                # A script the static check called read-only changed the
                # model before it failed: its cells may be gone as well.
                self._invalidate_topology()
            data = getattr(error, "data", None)
            data = dict(data) if isinstance(data, dict) else None
            next_actions = (data or {}).pop("next_actions", None) if data else None
            return self._failure(
                ctx, error.code, str(error), stage, error.modified, data,
                list(next_actions) if isinstance(next_actions, (list, tuple)) else None,
            )
        except Exception as error:
            logger.exception("Tool failed %s: %s: %s", ctx.operation_id, name, error)  # noqa: TRY401 -- log preview includes the error message
            return self._classify(name, original, error, stage, ctx, com)
        except BaseException as error:  # SystemExit / KeyboardInterrupt from a tool
            # A script ending in sys.exit() / exit() / quit(), or any tool
            # raising a process-terminating exception, must not take the
            # server down: it becomes a failure envelope like any other.
            logger.exception("Tool aborted %s: %s raised %s", ctx.operation_id, name,
                             type(error).__name__)
            kind = type(error).__name__
            modified = False if stage == "connect" or not self._mutates(name, original) else None
            if name in _SCRIPT_TOOLS:
                return self._failure(
                    ctx, "SCRIPT_ERROR",
                    f"The script raised {kind} ({error}). Scripts must not exit the "
                    "interpreter (sys.exit(), exit(), quit()): end the script or assign "
                    "`result` instead. The server kept running; what the script did "
                    "before that stays applied.",
                    stage, modified, {"exception": kind},
                )
            return self._failure(
                ctx, "INTERNAL_ERROR",
                f"{name} raised {kind} ({error}); the server kept running.",
                stage, modified, {"exception": kind},
            )

    def _classify(
        self,
        name: str,
        arguments: dict[str, Any],
        error: Exception,
        stage: str,
        ctx: CallContext,
        com: bool,
    ) -> CallToolResult:
        """Map an untyped exception to a stable code."""
        if com:
            lost = self.connection.lost(error)
            if not lost and self.connection.app is not None and hresult(error) not in BUSY_HRESULTS:
                # Liveness was probed once at the start of the call; a tool
                # may have swallowed the HRESULT that says CATIA went away.
                lost = not self.connection.recheck()
            if lost:
                self.connection.drop()
                return self._failure(
                    ctx,
                    "CATIA_NOT_RUNNING",
                    "CATIA closed or stopped responding during the call. Start CATIA "
                    "(log in on 3DEXPERIENCE) and retry; the server reattaches by itself.",
                    stage,
                    None,
                )
            if hresult(error) in BUSY_HRESULTS:
                dialogs = self._dialogs()
                if stage == "connect" or not self._mutates(name, arguments):
                    # A refused read (or a refusal before the tool ran)
                    # cannot have changed anything.
                    return self._failure(
                        ctx,
                        "CATIA_BUSY",
                        "CATIA kept refusing the call because it is busy (a command, a "
                        "document load or a dialog). Finish or cancel it in CATIA, then "
                        "retry." + _dialog_hint(dialogs),
                        stage,
                        False,
                        {"call_state": "rejected"},
                    )
                # A write was already executing: the COM calls it made before
                # the refused one may be applied. Latched like a timeout, so
                # the write cannot be repeated blindly.
                state = self.health.call_interrupted(name, ctx.operation_id, dialogs)
                return self._failure(
                    ctx,
                    "CATIA_BUSY",
                    f"CATIA refused a call partway through {name} because it became busy "
                    "(a command, a document load or a dialog). The call had started and "
                    "may be partly applied: do NOT simply repeat it. Finish or cancel "
                    "what CATIA is doing, then inspect the model." + _dialog_hint(dialogs)
                    + f" The session is now '{state}': modifying tools are refused until "
                    "catia_status (or another read) succeeds.",
                    stage,
                    None,
                    {"call_state": "interrupted", "session_health": self.health.snapshot(),
                     "dialogs": dialogs},
                    list(RECOVERY_ACTIONS),
                )
        # A failure of unknown origin inside a tool that may write leaves the
        # model state unknown; a read (or a failure before the tool ran)
        # cannot have changed anything.
        modified = False if stage == "connect" or not self._mutates(name, arguments) else None
        if isinstance(error, AttributeError) and not _is_python_attribute_error(error):
            message = unsupported_message(name, error, self.connection.is_3dx)
            return self._failure(ctx, "UNSUPPORTED_CAPABILITY", message, stage, modified)
        if isinstance(error, (AttributeError, TypeError)):
            # A plain Python object (often None where CATIA returned
            # nothing) lacks the member or has the wrong type: not a
            # missing CATIA API.
            return self._failure(
                ctx,
                "INTERNAL_ERROR",
                f"{error}. CATIA returned an unexpected empty or wrong-typed value, or "
                "this is a server bug. Check the model state (catia_status) and the log.",
                stage,
                modified,
                {"exception": type(error).__name__},
            )
        if isinstance(error, ValueError):
            return self._failure(ctx, "INVALID_ARGUMENT", str(error), stage, modified)
        return self._failure(ctx, "COM_ERROR" if com else "TOOL_ERROR", str(error), stage, modified)

    # ── catia_batch support (called by MetaTools on the executing thread) ──

    def run_batch_step(
        self, index: int, name: str, arguments: dict[str, Any], target_id: str | None = None
    ) -> tuple[dict[str, Any], list[Any]]:
        """Run one step through the full pipeline. Returns (report, extra
        content blocks such as images)."""
        parent: CallContext | None = getattr(self._tls, "ctx", None)
        if parent is None:
            raise RuntimeError("run_batch_step called outside catia_batch")
        now = time.monotonic()
        ctx = CallContext(
            operation_id=f"{parent.operation_id}.{index}",
            tool=name,
            enqueued=now,
            started=now,
            group_id=parent.operation_id,
            batch=parent.batch,
        )
        if target_id and name in self._guard_args and "target_id" not in arguments:
            arguments = {**arguments, "target_id": target_id}
        logger.info("Batch step %s: %s(%s)", ctx.operation_id, name, _preview(arguments))
        with parent.lock:
            abandoned = parent.timed_out
        if name == BATCH:
            result = self._failure(
                ctx, "INVALID_ARGUMENT", "catia_batch cannot be nested.", "validate", False
            )
        elif abandoned:
            # The client was already told CATIA_TIMEOUT for this batch and
            # sees none of its results: nothing more is started.
            logger.warning("Batch step %s not started: the batch timed out", ctx.operation_id)
            result = self._failure(
                ctx, "CALL_CANCELLED_NOT_STARTED",
                f"{name} was not started: the batch exceeded its timeout and the client "
                "was told CATIA_TIMEOUT. This step changed nothing.",
                "queue", False, {"call_state": "not_started"},
            )
        else:
            try:
                result = self._run_step(name, arguments, ctx)
            finally:
                self._tls.ctx = parent  # a step must not clear the batch context
        envelope = result.structuredContent
        extra = [block for block in (result.content or []) if not isinstance(block, TextContent)]
        if not is_envelope(envelope):
            text = next(
                (block.text for block in result.content or [] if isinstance(block, TextContent)), ""
            )
            return (
                {"index": index, "tool": name, "ok": result.isError is not True,
                 "code": "OK" if result.isError is not True else "TOOL_ERROR",
                 "message": text, "modified": None, "operation_id": ctx.operation_id},
                extra,
            )
        report: dict[str, Any] = {
            "index": index,
            "tool": name,
            "ok": envelope["ok"],
            "code": envelope["code"],
            "message": envelope.get("message", ""),
            "data": envelope.get("data") or {},
            "modified": (envelope.get("effects") or {}).get("modified"),
            "operation_id": ctx.operation_id,
            "elapsed_ms": ctx.timing()["elapsed_ms"],
        }
        if envelope.get("warnings"):
            report["warnings"] = envelope["warnings"]
        actions = (envelope.get("recovery") or {}).get("next_actions")
        if actions:
            report["next_actions"] = actions
        return report, extra

    # ── Write guard ──

    def _needs_guard(self, name: str, arguments: dict[str, Any]) -> bool:
        """Guarded tools, plus the ones whose writing depends on arguments."""
        if name in self._non_com:
            return False
        if name == "catia_save_document" and arguments.get("preview"):
            return False  # a preview writes nothing: let it describe protected content
        if name == "catia_close_document":
            return bool(arguments.get("save"))  # close-with-save publishes
        if name == "catia_run_python" and script_reads_only(arguments):
            # Reading a Released or someone else's drawing (pre-checks) is
            # safe; anything not provably a read keeps the guard on.
            return False
        if name == "catia_drawing_list_dimensions":
            # refresh (default) regenerates the views, which modifies them.
            return arguments.get("refresh", True) is not False
        return name in self._guarded

    def _forget_target(self, ctx: CallContext | None = None) -> None:
        self._target_cache.invalidate()
        if ctx is not None and ctx.batch is not None:
            ctx.batch.target, ctx.batch.target_key, ctx.batch.has_target = None, None, False

    def _read_target(self, entity: Any, ctx: CallContext | None) -> dict[str, Any]:
        if entity is not None:
            return guard.active_target(self.connection, entity)
        batch = ctx.batch if ctx is not None else None
        if batch is None:
            return self._target_cache.get(self.connection)
        # Inside a batch the target is evaluated once per editor identity
        # (three cheap reads per step), with no TTL: when another window
        # comes to the front between two steps, the next write is checked
        # against what is really in front, exactly like a direct call.
        key = guard.target_identity(self.connection) if self.connection.is_3dx else None
        if (
            batch.has_target
            and batch.target is not None
            and key is not None
            and key == batch.target_key
        ):
            return dict(batch.target)
        if batch.has_target:
            self._target_cache.invalidate()  # the front changed mid-batch: read afresh
        target = self._target_cache.get(self.connection)
        if key is not None and guard.cacheable(target):
            batch.target, batch.target_key, batch.has_target = dict(target), key, True
        else:
            # V5, no readable identity or an unreadable target: never reused.
            batch.target, batch.target_key, batch.has_target = None, None, False
        return target

    def _guard(
        self,
        module: Any,
        name: str,
        arguments: dict[str, Any],
        target_id: str | None,
        override: bool,
        ctx: CallContext | None = None,
    ) -> dict[str, Any] | None:
        """Write guard (catia_mcp/guard.py). A module may name the object a
        call really writes (write_target), e.g. a drawing found by title
        while another window is in front.

        When the target cannot be read: nothing open means nothing to
        protect. Any other failure on 3DEXPERIENCE fails CLOSED (the object
        could be someone else's or released) unless allow_protected_write
        is given; on V5 the write proceeds as before."""
        entity = None
        hook = getattr(module, "write_target", None)
        if hook is not None:
            # A typed failure here (no drawing to write) is the tool's own
            # failure too: report it before anything runs.
            entity = hook(name, arguments)
        try:
            target = self._read_target(entity, ctx)
        except Exception as error:
            if target_id:
                raise guard.TargetMismatch(
                    f"{name} was meant for '{target_id}', but the object it would modify "
                    f"could not be identified ({error}). Nothing was changed."
                ) from error
            if isinstance(error, NoActiveDocument):
                return None  # nothing open: nothing to protect
            if self.connection.is_3dx and not override:
                raise guard.WriteProtected(
                    f"{name} was not run: the object it would modify could not be "
                    f"identified ({error}), so its owner and maturity are unknown. "
                    "Nothing was changed. Check catia_status; pass "
                    "allow_protected_write=true only if the user explicitly asked to "
                    "modify what is in front."
                ) from error
            logger.warning("Write guard could not read the target for %s: %s", name, error)
            return None
        if (
            entity is not None
            and target_id
            and getattr(module, "WRITE_TARGET_INSIDE_ACTIVE", False)
            and not guard.matches_target(target, target_id)
        ):
            # The write lands on an object inside what is in front (a
            # sub-assembly of the active root). target_id may name either:
            # the root read from catia_status.write_target, or the object
            # itself. Owner and maturity are checked on the object written.
            target_id = self._nested_target_id(name, target_id, target, ctx)
        target = guard.check(self.connection, name, target_id, override, target)
        if override:
            logger.warning("Write guard overridden: %s on %s", name, target)
        return target

    def _nested_target_id(
        self, name: str, target_id: str, target: dict[str, Any], ctx: CallContext | None
    ) -> None:
        """Accept a target_id that names the active root of a nested write;
        raise TARGET_MISMATCH naming both objects otherwise."""
        try:
            front = self._read_target(None, ctx)
        except Exception:  # noqa: BLE001 -- reported as a mismatch below
            front = None
        if front is not None and guard.matches_target(front, target_id):
            return
        inner = target.get("title") or target.get("id") or "a sub-assembly"
        shown = (front or {}).get("title") or (front or {}).get("id") or "unknown"
        raise guard.TargetMismatch(
            f"{name} was meant for '{target_id}', but it would modify '{inner}' "
            f"(id {target.get('id') or 'unknown'}) inside the active window "
            f"'{shown}' (id {(front or {}).get('id') or 'unknown'}). Nothing was "
            "changed. Pass the PLM id of either one as target_id."
        )

    def _learn_login(self) -> None:
        """New content is owned by the 3DEXPERIENCE login, which may differ
        from the Windows user name: learn it so the guard never blocks the
        user's own work."""
        if not self.connection.is_3dx:
            return
        try:
            guard.learn_login(guard.active_target(self.connection).get("owner"))
        except Exception:
            logger.debug("Could not learn the 3DEXPERIENCE login", exc_info=True)

    def _invalidate_topology(self) -> None:
        """Face / edge / vertex tokens of the active part stop resolving
        (STALE_TOPOLOGY_TOKEN) until the cells are listed again."""
        try:
            topology.bump_generation(self.connection)
        except Exception:
            logger.debug("No part to invalidate topology tokens for", exc_info=True)

    @staticmethod
    def _script_code(name: str, arguments: dict[str, Any]) -> str:
        """The source a script tool will run (inline, or a saved script),
        for the audit log; '' when it cannot be resolved (the tool then
        reports the problem itself)."""
        if name == "catia_run_python":
            try:
                return resolve_script(arguments)[0]
            except Exception:  # noqa: BLE001 -- the tool raises the typed error
                return ""
        return str(arguments.get("code", "") or "")

    def _log_script(self, name: str, code: str, target: dict[str, Any] | None) -> None:
        """Logged before running, so a script that deletes and then fails is
        still on record."""
        calls = guard.risky_calls(code)
        if calls:
            where = (target or {}).get("title") or (target or {}).get("id") or "the active window"
            logger.warning("%s about to run %s with '%s' active", name, ", ".join(calls), where)

    def _audit_script(self, code: str, target: dict[str, Any] | None, result: dict) -> None:
        """Log and report deletes, saves and pastes a script performed."""
        calls = guard.risky_calls(code)
        if not calls:
            return
        where = (target or {}).get("title") or (target or {}).get("id") or "the active window"
        message = (
            f"Script called {', '.join(calls)} with '{where}' active: check that only "
            "the intended objects were affected."
        )
        logger.warning("catia_run_python audit: %s", message)
        result.setdefault("warnings", []).append(message)

    def _reset_stale_modules(self) -> None:
        """After CATIA was re-attached (restart, disconnect), drop the COM
        proxies modules cached from the previous process."""
        generation = self.connection.generation
        if generation == self._generation_seen:
            return
        self._generation_seen = generation
        self._target_cache.invalidate()
        drawing_text.reset_cache()  # enum tables read from the previous CATIA
        for module in self._tool_modules:
            reset = getattr(module, "reset_session_state", None)
            if reset is None:
                continue
            try:
                reset()
            except Exception:  # noqa: BLE001 -- best effort
                logger.warning("reset_session_state failed for %s", type(module).__name__)

    # ── Lifecycle ──

    async def close(self) -> None:
        """Release CATIA on the worker, but never wait on a worker stuck in
        CATIA (modal dialog): shutdown must stay bounded. Calls still queued
        are cancelled and never run."""
        if self._closed:
            return
        self._closed = True
        self._http_pool.shutdown(wait=False, cancel_futures=True)
        if not self._com.started:
            self.connection.disconnect()
            self._com.shutdown(wait=False)
            return
        cancelled = self._com.cancel_pending()
        if cancelled:
            logger.warning("Shutdown cancelled %d queued call(s); they never ran", cancelled)
        call = self._com.submit(self.connection.disconnect, "disconnect")
        done = asyncio.wrap_future(call.done)
        done.add_done_callback(_consume)
        try:
            await asyncio.wait_for(asyncio.shield(done), timeout=5.0)
        except asyncio.TimeoutError:
            logger.warning("CATIA worker still busy at shutdown; not waiting for it")
            self._com.shutdown(wait=False)
        else:
            await asyncio.get_running_loop().run_in_executor(None, self._com.shutdown, True, 5.0)

    @property
    def worker_stuck(self) -> bool:
        return self._busy is not None

    async def run(self) -> None:
        logger.info(
            "Starting CATIA MCP Server: %d tools (%d listed, toolset %s)",
            len(self._tool_router), len(self.listed_names()), self.toolset,
        )
        try:
            async with stdio_server() as (read_stream, write_stream):
                await self.server.run(
                    read_stream, write_stream, self.server.create_initialization_options()
                )
        finally:
            await self.close()

    async def run_http(self, host: str, port: int, token: str | None) -> None:
        from catia_mcp.http_transport import serve

        logger.info(
            "Starting CATIA MCP Server (HTTP): %d tools (%d listed, toolset %s)",
            len(self._tool_router), len(self.listed_names()), self.toolset,
        )
        try:
            await serve(self.server, host, port, token, self.status)
        finally:
            await self.close()


def _with_diagnostic(result: CallToolResult, entry: dict[str, Any]) -> CallToolResult:
    """Append a diagnostics entry to a finished result, keeping the JSON
    text block (when the result has one) equal to structuredContent."""
    envelope = result.structuredContent
    if not is_envelope(envelope):
        return result
    envelope.setdefault("diagnostics", []).append(entry)
    content = list(result.content or [])
    if content and isinstance(content[0], TextContent) and content[0].text.startswith('{"ok": '):
        return structured_result(envelope, content[1:])
    return result


def _consume(future: Any) -> None:
    """Retrieve a late result so asyncio never logs 'exception was never
    retrieved' for a call whose client stopped waiting."""
    if not future.cancelled():
        future.exception()



COMMANDS = ("serve", "proxy", "install", "uninstall", "update", "start", "stop", "status")
# Handled before the main parser: they have their own flags
# (catia_mcp/platform/cli.py).
PLATFORM_COMMANDS = ("platform-login", "platform-logout")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    from catia_mcp.http_transport import DEFAULT_HOST, DEFAULT_PORT

    parser = argparse.ArgumentParser(
        prog="catia-mcp",
        description=(
            "CATIA MCP server for CATIA V5 and CATIA 3DEXPERIENCE. Without a command it "
            "speaks MCP over stdio. Commands: install (background service that starts "
            "at logon + Claude client setup), serve (run the HTTP service in the "
            "foreground), proxy (stdio bridge to the service, used by Claude Desktop), "
            "update (install the newest version of the branch you installed; --check only "
            "compares), start, stop, status, uninstall. Platform web services: "
            "platform-login (store the 3DEXPERIENCE password in the Windows Credential "
            "Manager; see 'catia-mcp platform-login --help') and platform-logout."
        ),
    )
    parser.add_argument("command", nargs="?", choices=COMMANDS, help="Optional command")
    parser.add_argument(
        "--http",
        action="store_true",
        help="Serve over Streamable HTTP at /mcp instead of stdio (same as 'serve')",
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help="Bind address (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Port (default 8765)")
    parser.add_argument(
        "--token",
        default=os.environ.get("CATIA_MCP_TOKEN"),
        help="Bearer token required from clients (default: CATIA_MCP_TOKEN env var). "
        "Mandatory when --host is not a loopback address.",
    )
    parser.add_argument(
        "--new-token", action="store_true", help="Print a fresh random token and exit"
    )
    parser.add_argument(
        "--platform",
        default=os.environ.get("CATIA_MCP_PLATFORM", "auto"),
        help="CATIA platform: auto (default, detected on connect), v5 or 3dx "
        "(default: CATIA_MCP_PLATFORM env var)",
    )
    scripts = parser.add_mutually_exclusive_group()
    scripts.add_argument(
        "--allow-scripts",
        action="store_true",
        default=None,
        help="Enable the script tools (catia_run_python, catia_run_script) even when "
        "listening beyond this machine. They are on by default for stdio and loopback "
        "(env: CATIA_MCP_ALLOW_SCRIPTS=1/0).",
    )
    scripts.add_argument(
        "--no-scripts",
        dest="allow_scripts",
        action="store_false",
        help="Disable the script tools.",
    )
    parser.add_argument(
        "--branch",
        default=None,
        help="update: branch to install (default: the one this copy came from)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="update: only report whether GitHub has a newer commit",
    )
    parser.add_argument(
        "--no-clients",
        action="store_true",
        help="install: do not configure Claude Desktop / Claude Code",
    )
    args = parser.parse_args(argv)
    try:
        normalize_platform(args.platform)
    except ValueError as error:
        parser.error(str(error))
    if args.allow_scripts is None:
        env = os.environ.get("CATIA_MCP_ALLOW_SCRIPTS")
        if env is not None and env.strip():
            args.allow_scripts = _env_flag("CATIA_MCP_ALLOW_SCRIPTS")
        else:
            from catia_mcp.http_transport import is_loopback

            # Like Fusion's MCP: full scripting for local agents; a server
            # reachable from the network needs an explicit opt-in.
            args.allow_scripts = not (args.http or args.command == "serve") or is_loopback(
                args.host
            )
    return args


def _redact_platform_secrets() -> None:
    """Every log handler scrubs platform passwords, tickets, cookies and
    CSRF tokens (catia_mcp/platform/credentials.py)."""
    try:
        from catia_mcp.platform.credentials import install_log_redaction

        install_log_redaction()
    except Exception:
        logger.warning("Could not install platform log redaction", exc_info=True)


def main(argv: list[str] | None = None) -> None:
    from catia_mcp.paths import configure_logging

    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] in PLATFORM_COMMANDS:
        from catia_mcp.platform import cli as platform_cli

        run = platform_cli.login if raw[0] == "platform-login" else platform_cli.logout
        code = run(raw[1:])
        if code:
            sys.exit(code)
        return
    args = parse_args(argv)
    if args.new_token:
        from catia_mcp.http_transport import new_token

        print(new_token())
        return
    command = "serve" if args.http and args.command is None else args.command
    if command in ("install", "uninstall", "update", "start", "stop", "status"):
        from catia_mcp import service

        if command == "install":
            lines = service.install(args.port, configure_clients=not args.no_clients)
        elif command == "uninstall":
            lines = service.uninstall(args.port)
        elif command == "update":
            lines = (
                service.update_check(args.branch)
                if args.check
                else service.update(args.branch, port=args.port)
            )
        elif command == "start":
            status = service.ensure_running(args.port)
            lines = [f"Service running at {service.mcp_url(args.port)} (PID {status.get('pid')})."]
        elif command == "stop":
            lines = [service.stop(args.port)]
        else:
            lines = service.status_lines(args.port)
        print("\n".join(lines))
        if any(line.startswith("SERVICE NOT RUNNING") for line in lines):
            sys.exit(1)
        return
    if command == "proxy":
        from catia_mcp.proxy import run_proxy

        # Its own file: a second process holding catia_mcp.log open would make
        # the service's log rotation fail on Windows.
        configure_logging(console=True, filename="proxy.log")
        run_proxy(args.port, args.token)
        return
    if command == "serve":
        from catia_mcp import service
        from catia_mcp.http_transport import check_bind

        configure_logging(console=True)
        _redact_platform_secrets()
        if mock.enabled():
            logger.warning("CATIA_MCP_MOCK is set: serving the offline mock session, not CATIA")
        check_bind(args.host, args.token)
        lock = service.acquire_instance_lock(args.port)
        running = service.health(args.port, token=args.token)
        if lock is None or running is not None:
            pid = running.get("pid") if running else "?"
            logger.info("A CATIA MCP service already runs on port %d (PID %s)", args.port, pid)
            print(f"Already running on port {args.port} (PID {pid}).", file=sys.stderr)
            return
        server = CATIAMCPServer(args.platform, args.allow_scripts)
        service.write_pid_file(args.port)
        try:
            asyncio.run(server.run_http(args.host, args.port, args.token))
        finally:
            service.clear_pid_file()
        if server.worker_stuck:
            # The worker thread is blocked inside CATIA and would keep the
            # interpreter from exiting; nothing else is left to clean up.
            logging.shutdown()
            os._exit(0)
        return
    configure_logging(console=True)
    _redact_platform_secrets()
    if mock.enabled():
        logger.warning("CATIA_MCP_MOCK is set: serving the offline mock session, not CATIA")
    asyncio.run(CATIAMCPServer(args.platform, args.allow_scripts).run())


if __name__ == "__main__":
    main()
