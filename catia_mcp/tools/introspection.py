"""API discovery tools: inspect the live automation API, run opt-in scripts.

CATIA automation signatures and enum values drift between releases, and the
3DEXPERIENCE API is documented only in each installation's
DSYAutomation.chm. catia_inspect_api reads the type information of live
objects (read-only), so an agent can find the exact member names,
parameters and enum values of the user's CATIA before calling them.

catia_run_script runs VBScript inside CATIA to bridge gaps no tool covers.
It is disabled unless the server was started with --allow-scripts (or
CATIA_MCP_ALLOW_SCRIPTS=1), because a script can do anything the user can.

catia_run_python is the Fusion-style script tool. Around the script it
adds what an agent otherwise has to ask for separately: a model fingerprint
before and after (what changed, which features appeared or vanished), an
optional part update with its error text, an optional screenshot in the
same result, saved scripts by name, and a soft time budget.

The time budget is cooperative. Python cannot kill a thread, and the script
runs on the one thread that owns the CATIA COM apartment, so the budget is
checked between the lines of the script's own code (sys.settrace). It stops
a runaway Python loop. It cannot interrupt a COM call CATIA is still
executing, and a script that catches every exception in its loop (bare
`except:`) can swallow the stop once.
"""

from __future__ import annotations

import ast
import contextlib
import io
import json
import math
import os
import re
import sys
import time
import traceback
from typing import Any

from catia_mcp.automation import (
    call_fill_array,
    call_out_object,
    call_out_values,
    evaluate,
    get_member,
)
from catia_mcp.connection import CATIAConnection
from catia_mcp.errors import (
    CATIAToolError,
    InvalidArgument,
    NoActiveDocument,
    ObjectNotFound,
    PermissionDenied,
)
from catia_mcp.introspect import describe_members, find_enum, list_enums, type_name
from catia_mcp.tools._contract import READ, explicit, hints

RUN_PYTHON = "catia_run_python"
_SCRIPT_FILE = "<catia_run_python>"
_MAX_BUDGET_S = 3600.0

# Getter-like methods allowed in an inspection path; no other call is made.
_ALLOWED_CALLS = {
    "item", "getitem", "getservice", "getsessionservice", "getworkbench",
    "gettechnologicalobject", "referencerootoccurrenceof", "referenceinstanceof",
    "instanceoccurrenceof",
}
_SEGMENT = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)(?:\((?:(-?\d+)|"([^"]*)")?\))?')
_ROOTS = ("app", "editor", "document", "part", "product", "selection", "window")
_MAX_OUTPUT = 40_000


def _parse_path(path: str) -> list[tuple[str, bool, Any]]:
    segments: list[tuple[str, bool, Any]] = []
    pos = 0
    text = path.strip()
    while pos < len(text):
        match = _SEGMENT.match(text, pos)
        if not match:
            raise InvalidArgument(f"Cannot parse inspection path at: {text[pos:]!r}")
        name, number, string = match.groups()
        called = match.group(0).endswith(")")
        arg = int(number) if number is not None else string
        segments.append((name, called, arg))
        pos = match.end()
        if pos < len(text):
            if text[pos] != ".":
                raise InvalidArgument(f"Expected '.' at: {text[pos:]!r}")
            pos += 1
    if not segments:
        raise InvalidArgument("Empty inspection path.")
    return segments


def _jsonable(value: Any, depth: int = 0) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)) and depth < 3:
        return [_jsonable(v, depth + 1) for v in value]
    if hasattr(value, "_oleobj_"):
        return f"<COM object {type_name(value) or 'unknown type'}>"
    return str(value)


# ── Static read-only check (an allowlist) ──
#
# A script counts as read-only only when every statement and call in it is of
# a form known to change nothing in CATIA. Anything else counts as a write:
# the write guard applies, the model is fingerprinted and effects.modified is
# never reported false on the strength of the check.

# Python builtins that only read their arguments, and the namespace helpers
# that resolve an object. Called by their bare name, and only while the
# script does not rebind the name. Not here on purpose: getattr / setattr /
# delattr, eval / exec / compile, __import__, open, vars / globals / locals,
# map / filter / iter / next (they call what they are given), and the
# out-parameter helpers vbscript / out_values / out_object / fill_array.
_PURE_CALLS = frozenset({
    "len", "str", "int", "float", "bool", "list", "dict", "tuple", "set", "frozenset",
    "sorted", "reversed", "range", "enumerate", "zip", "min", "max", "sum", "abs", "round",
    "isinstance", "hasattr", "print", "repr", "type", "any", "all",
    "part", "body", "document", "editor", "product", "selection",
    "time_left", "check_budget",
})
# Keyword arguments a pure builtin may take. `key` is checked separately: it
# must be a lambda, whose body is checked like the rest of the script.
_PURE_KEYWORDS = frozenset({"key", "reverse", "sep", "end", "start", "default", "strict"})
# Modules of the namespace whose functions compute without touching CATIA.
_PURE_MODULES = frozenset({"math", "json"})
# Automation methods that read. Case-sensitive: COM resolves names without
# regard to case, so only CATIA's own spelling of a getter is accepted.
_GETTER_CALL = re.compile(r"^(Item|GetItem|ValueAsString|Get[A-Z]\w*|Is[A-Z]\w*|Has[A-Z]\w*|Find[A-Z]\w*)$")
# Read methods of Python strings, dicts and lists.
_PY_READ_METHODS = frozenset({
    "get", "keys", "values", "items", "format", "join", "split", "rsplit", "splitlines",
    "strip", "lstrip", "rstrip", "startswith", "endswith", "lower", "upper", "count", "index",
    "isdigit",
})
# Mutating methods, allowed only on a container the script itself built from
# a literal (or on the helper dict `session`).
_CONTAINER_METHODS = frozenset({
    "append", "extend", "insert", "add", "update", "setdefault", "pop", "remove", "discard",
    "clear", "sort", "reverse",
})
_CONTAINER_LITERALS = (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp)
# Statements with effects the check cannot follow: imports bring in arbitrary
# code, a decorator or a metaclass calls without a Call node, `with` calls
# __enter__/__exit__, and global/nonlocal defeat the name bookkeeping.
_UNCHECKED_NODES = (
    ast.Import, ast.ImportFrom, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
    ast.With, ast.AsyncWith, ast.Global, ast.Nonlocal, ast.Await, ast.Yield, ast.YieldFrom,
    ast.NamedExpr,
)

# Exceptions that end an interpreter; naming one takes a script off the
# read-only allowlist (it is then guarded and fingerprinted).
_PROCESS_EXITS = frozenset({"SystemExit", "KeyboardInterrupt", "GeneratorExit", "BaseException"})


def _rebound_names(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.alias):
            names.add((node.asname or node.name).split(".")[0])
        elif isinstance(node, ast.arg):
            names.add(node.arg)
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
            names.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            names.add(node.rest)
    return names


def _own_containers(tree: ast.AST, rebound: set[str]) -> set[str]:
    """Names that hold a list, dict or set the script built itself: every
    binding of the name is a plain `name = <literal or comprehension>` (or
    list() / dict() / set() by their builtin names). A name bound any other
    way, anywhere in the script, is not included."""
    literal_bindings: dict[str, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target, value = node.target, node.value
        else:
            continue
        if not isinstance(target, ast.Name):
            continue
        built = isinstance(value, _CONTAINER_LITERALS) or (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id in {"list", "dict", "set"}
            and value.func.id not in rebound
        )
        if built:
            literal_bindings[target.id] = literal_bindings.get(target.id, 0) + 1
    all_bindings: dict[str, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            all_bindings[node.id] = all_bindings.get(node.id, 0) + 1
        elif isinstance(node, ast.arg):
            all_bindings[node.arg] = all_bindings.get(node.arg, 0) + 1
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
            all_bindings[node.name] = all_bindings.get(node.name, 0) + 1
        elif isinstance(node, ast.MatchMapping) and node.rest:
            all_bindings[node.rest] = all_bindings.get(node.rest, 0) + 1
    return {name for name, count in literal_bindings.items() if all_bindings.get(name) == count}


def _call_reads_only(node: ast.Call, rebound: set[str], containers: set[str]) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        if func.id not in _PURE_CALLS or func.id in rebound:
            return False
        for keyword in node.keywords:
            if keyword.arg not in _PURE_KEYWORDS:
                return False  # **kwargs, print(file=...), anything unknown
            if keyword.arg == "key" and not isinstance(keyword.value, ast.Lambda):
                return False  # a bound method as key= is called without a Call node
        return True
    if not isinstance(func, ast.Attribute):
        return False  # getattr(o, "Update")(), (lambda: ...)(), table[0]()
    name, receiver = func.attr, func.value
    if isinstance(receiver, ast.Name) and receiver.id not in rebound:
        if receiver.id in _PURE_MODULES:
            return True
        if receiver.id == "session" and name in _CONTAINER_METHODS:
            return True
    if name in _CONTAINER_METHODS:
        return isinstance(receiver, ast.Name) and receiver.id in containers
    return name in _PY_READ_METHODS or bool(_GETTER_CALL.match(name))


def _looks_read_only(tree: ast.AST) -> bool:
    """True only when the script stays inside a static allowlist of forms
    that cannot change CATIA. Fail closed: anything outside it counts as a
    possible write.

    Allowed: reading attributes and items; binding plain names; storing into
    `session[...]` or into a list/dict/set the script built itself; calling
    the pure builtins and namespace read helpers in _PURE_CALLS by their own
    (unrebound) name, math.* / json.*, automation getters spelled as CATIA
    spells them (Item, GetItem, Get*, Is*, Has*, Find*, ValueAsString), the
    read methods of str/dict/list, and container methods on the script's own
    containers.

    Not allowed, among others: any attribute assignment or deletion
    (`x.Name = ...`, whatever x is called), any other method call
    (ValuateFromString, Update, Inactivate, Quit, Open, lower-case update /
    clear on an object), any call whose target is not a plain name or
    attribute (getattr(o, "Delete")(), a lambda call), getattr / eval / exec,
    imports, def / class, with, and the out-parameter helpers.

    It is a static check of the source, not a sandbox."""
    rebound = _rebound_names(tree)
    containers = _own_containers(tree, rebound)
    stores_ok = set(containers)
    if "session" not in rebound:
        stores_ok.add("session")
    for node in ast.walk(tree):
        if isinstance(node, _UNCHECKED_NODES):
            return False
        if isinstance(node, ast.Name) and node.id in _PROCESS_EXITS:
            # `raise SystemExit` needs no call: a script that mentions an
            # interpreter-ending exception is not a plain read.
            return False
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
            return False
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.ctx, (ast.Store, ast.Del))
            and not (isinstance(node.value, ast.Name) and node.value.id in stores_ok)
        ):
            return False
        if isinstance(node, ast.Call) and not _call_reads_only(node, rebound, containers):
            return False
    return True


_WENT_DIRTY_NOTE = (
    "\n\nThe script passed the static read-only check, but the document went from "
    "saved to modified while it ran: treat the model as CHANGED and re-read it "
    "(catia_get_model_state)."
)


class ScriptBudgetExceeded(BaseException):
    """Raised inside a script whose time budget ran out. A BaseException so
    that the script's own `except Exception` does not swallow it."""


def default_budget_s() -> float:
    """CATIA_MCP_SCRIPT_BUDGET_S, else 120 s. 0 disables the budget."""
    try:
        value = float(os.environ.get("CATIA_MCP_SCRIPT_BUDGET_S", "120"))
    except ValueError:
        return 120.0
    return min(max(value, 0.0), _MAX_BUDGET_S)


def _budget_tracer(deadline: float, budget: float) -> Any:
    """A sys.settrace function that stops the script's own frames once the
    deadline has passed. Other frames (library code) are not traced."""

    def local(frame: Any, event: str, arg: Any) -> Any:
        if event == "line" and time.monotonic() > deadline:
            raise ScriptBudgetExceeded(f"time budget of {budget:g} s exceeded")
        return local

    def tracer(frame: Any, event: str, arg: Any) -> Any:
        if frame.f_code.co_filename == _SCRIPT_FILE:
            return local
        return None

    return tracer


def _holds_com(value: Any, depth: int = 0) -> bool:
    if hasattr(value, "_oleobj_"):
        return True
    if depth >= 3:
        return False
    if isinstance(value, dict):
        return any(_holds_com(v, depth + 1) for v in value.values())
    if isinstance(value, (list, tuple, set)):
        return any(_holds_com(v, depth + 1) for v in value)
    return False


def resolve_script(arguments: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    """(code to run, saved-script record or None) for catia_run_python
    arguments: exactly one of `code` and `script_name`."""
    code = arguments.get("code")
    name = arguments.get("script_name")
    if code and name:
        raise InvalidArgument("Pass either 'code' or 'script_name', not both.")
    if name:
        from catia_mcp import scripts_library

        record = scripts_library.load(str(name))
        return record["code"], record
    if not isinstance(code, str) or not code.strip():
        raise InvalidArgument("Pass 'code' (Python source) or 'script_name' (a saved script).")
    return code, None


def script_reads_only(arguments: dict[str, Any]) -> bool:
    """True when a catia_run_python call stays inside the static read-only
    allowlist (see _looks_read_only): the code it will run (inline or saved)
    passes the check and no update was requested. Anything outside the
    allowlist is treated as a write. The server's write-guard and mutation decisions
    must use this, not the bare `code` argument: a saved script has no
    `code`, and update=true rebuilds the part. Anything doubtful is False."""
    if arguments.get("update"):
        return False
    try:
        code, _ = resolve_script(arguments)
        return _looks_read_only(ast.parse(code))
    except Exception:  # noqa: BLE001 -- unknown means "may write"
        return False


def _clip(text: str) -> str:
    if len(text) <= _MAX_OUTPUT:
        return text
    return text[:_MAX_OUTPUT] + f"\n... ({len(text) - _MAX_OUTPUT} more characters cut)"


# MCP hints of the tools whose definitions do not carry their own.
_HINTS = {
    "catia_inspect_api": READ,
    "catia_run_script": hints(False, destructive=True),
}

class IntrospectionTools:
    """Read-only API inspection and opt-in script execution."""

    CORE = ("catia_run_python", "catia_inspect_api")
    # Set to True by the server once its write-guard decision for
    # catia_run_python goes through script_reads_only(arguments). Until
    # then this module guards the cases the server cannot see (a saved
    # script, update=true) itself.
    guard_wired = False

    def __init__(
        self, connection: CATIAConnection, allow_scripts: bool = False, export_tools: Any = None
    ) -> None:
        self.conn = connection
        self.allow_scripts = allow_scripts
        # Survives between catia_run_python calls (like a notebook kernel).
        self._session: dict[str, Any] = {}
        self._dropped_session_keys: list[str] = []
        self._export_tools = export_tools
        self._measurer: Any = None

    def reset_session_state(self) -> None:
        """Called after CATIA was re-attached. COM proxies kept in `session`
        belong to the previous CATIA process and would fail with RPC errors:
        drop those entries (also when nested in a list or dict) and keep the
        plain values. The next run reports what was dropped."""
        stale = [key for key, value in self._session.items() if _holds_com(value)]
        for key in stale:
            del self._session[key]
        self._dropped_session_keys.extend(str(key) for key in stale)
        if self._measurer is not None:
            self._measurer.reset_session_state()

    def _fingerprint(self) -> dict[str, Any]:
        from catia_mcp import model_state
        from catia_mcp.measure import Measurer

        if self._measurer is None:
            self._measurer = Measurer(self.conn)
        return model_state.fingerprint(self.conn, self._measurer)

    def get_tool_definitions(self) -> list[dict[str, Any]]:
        return explicit(self._tool_definitions(), _HINTS)

    def _tool_definitions(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "catia_inspect_api",
                "description": (
                    "Read-only discovery of the live CATIA automation API: resolve an "
                    "object path and list its properties and methods (with parameter "
                    "names and directions) from the installation's type library, and "
                    "read enum values. Use it when a tool reports "
                    "UNSUPPORTED_CAPABILITY or before scripting. Path roots: app, "
                    "editor (3DEXPERIENCE), document, part, product, selection, window; "
                    "segments are properties or the getters Item(n|\"name\"), "
                    "GetItem(\"X\"), GetService(\"X\"), GetSessionService(\"X\"), "
                    "GetWorkbench(\"X\"). Examples: 'part.ShapeFactory', "
                    "'editor.GetService(\"MeasurableService\")', "
                    "'app.ActiveEditor.ActiveObject'."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Object path, e.g. 'part.HybridShapeFactory'"},
                        "filter": {
                            "type": "string",
                            "description": "Case-insensitive substring filter on member names",
                        },
                        "enum": {
                            "type": "string",
                            "description": "Enum to read from the object's type library, e.g. 'CATMeasurableType'",
                        },
                        "list_enums": {
                            "type": "boolean",
                            "description": "List the enum names declared in the object's type library",
                        },
                    },
                    "required": ["path"],
                },
            },
            {
                "name": "catia_run_python",
                "description": (
                    "Run Python inside the server against the live CATIA automation API "
                    "(the escape hatch for anything no dedicated tool covers - like "
                    "Fusion's script execution). Pass 'code', or 'script_name' to run a "
                    "script saved with catia_script_save. Predefined names: catia (the "
                    "Application), conn (connection helpers), platform ('v5'/'3dx'), "
                    "part(), body(), document(), editor(), product(), selection() "
                    "(resolve lazily, raise if absent), win32com, math, json, args (the "
                    "'args' object you passed) and session (a dict kept between calls; "
                    "COM objects in it are dropped when CATIA is re-attached). Methods "
                    "that return values through ByRef/array parameters read back as "
                    "None or zeros under pywin32; call them through CATIA's script "
                    "engine instead: fill_array(obj, 'GetCoordinates', 3, *inputs) -> "
                    "[x, y, z], out_values(obj, 'GetDirection', 3) -> scalar outs, "
                    "out_object(obj, 'GetLink', *inputs) -> object out, vbscript(code, "
                    "'Fn', *args) for raw VBScript. Print to report, or set `result` "
                    "(or end with an expression) to return a value. COM objects print "
                    "as their type. A script is treated as read-only (no write guard, no "
                    "fingerprint, effects.modified=false, data.read_only_detected=true) "
                    "only when a static allowlist check passes: it reads attributes, "
                    "calls automation getters (Item, GetItem, Get*, Is*, Has*, Find*, "
                    "ValueAsString), pure builtins and string/dict read methods, and "
                    "stores only into plain names, session[...] or lists/dicts it built "
                    "itself. Anything else (any attribute assignment, any other method "
                    "call, getattr, imports, def) is treated as a write: the write "
                    "guard applies and the result carries data.model: whether the model "
                    "fingerprint changed, features added/removed and volume "
                    "before/after (mm3); effects.modified is true when it changed "
                    "(null when no change was seen but one cannot be excluded, e.g. "
                    "colours or PLM attributes). update=true "
                    "rebuilds the active part afterwards and fails with UPDATE_FAILED "
                    "(with CATIA's error text) when the rebuild fails. "
                    "screenshot_after=true appends a picture of the view. "
                    "time_budget_s is a soft limit checked between the lines of your "
                    "script (SCRIPT_TIMEOUT): it stops a runaway Python loop but cannot "
                    "interrupt a COM call CATIA is still executing, so keep loops "
                    "bounded. A script error is SCRIPT_ERROR with the traceback. Never "
                    "assign DrawingText.Text on formatted text (see catia_guide "
                    "topic=drawing_text). Use catia_inspect_api / catia_api_search to "
                    "find member names. Example: \"p = part(); print([b.Name for b in "
                    "p.Bodies])\". Requires scripts to be enabled (default for local "
                    "use)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "code": {"type": "string", "description": "Python source to run"},
                        "script_name": {
                            "type": "string",
                            "description": (
                                "Run a script saved with catia_script_save instead of "
                                "'code' (see catia_script_list)."
                            ),
                        },
                        "args": {
                            "type": "object",
                            "description": (
                                "Values for the script, available as the dict `args` "
                                "(how saved scripts take their inputs)."
                            ),
                        },
                        "update": {
                            "type": "boolean",
                            "default": False,
                            "description": (
                                "Rebuild the active part (Part.Update) after the script "
                                "and report the update error if it fails."
                            ),
                        },
                        "screenshot_after": {
                            "type": "boolean",
                            "default": False,
                            "description": (
                                "Append a screenshot of the active view (as it is; the "
                                "camera is not moved) to the result."
                            ),
                        },
                        "verify": {
                            "type": "boolean",
                            "default": True,
                            "description": (
                                "Fingerprint the model before and after to report what "
                                "changed. False skips it (faster on very large models); "
                                "effects.modified is then null."
                            ),
                        },
                        "time_budget_s": {
                            "type": "number",
                            "minimum": 0,
                            "maximum": _MAX_BUDGET_S,
                            "description": (
                                "Soft time limit in seconds, checked between script "
                                "lines (default 120, or CATIA_MCP_SCRIPT_BUDGET_S; 0 = "
                                "no limit)."
                            ),
                        },
                    },
                    "additionalProperties": False,
                },
                "annotations": {
                    "title": "Run Python against CATIA",
                    "readOnlyHint": False,
                    "destructiveHint": True,
                    "idempotentHint": False,
                    "openWorldHint": False,
                },
            },
            {
                "name": "catia_run_script",
                "description": (
                    "Run a VBScript function inside CATIA through "
                    "SystemService.Evaluate and return its result. Disabled unless the "
                    "server was started with --allow-scripts (or "
                    "CATIA_MCP_ALLOW_SCRIPTS=1): a script runs with the user's full "
                    "rights in CATIA and on the machine. The global CATIA object is "
                    "available inside the script. Model changes are not verified."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "code": {
                            "type": "string",
                            "description": "VBScript source defining the function to call",
                        },
                        "function": {
                            "type": "string",
                            "description": "Name of the function to call (default 'CATMain')",
                        },
                        "args": {
                            "type": "array",
                            "items": {"type": ["string", "number", "boolean"]},
                            "description": "Arguments passed to the function",
                        },
                    },
                    "required": ["code"],
                },
            },
        ]

    def execute(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        match tool_name:
            case "catia_inspect_api":
                return self._inspect(arguments)
            case "catia_run_script":
                return self._run_script(arguments)
            case "catia_run_python":
                return self._run_python(arguments)
            case _:
                raise ValueError(f"Unknown introspection tool: {tool_name}")

    def _root(self, name: str) -> Any:
        key = name.lower()
        if key == "app":
            return self.conn.app
        if key == "editor":
            return self.conn.active_editor
        if key == "document":
            return self.conn.active_document
        if key == "part":
            return self.conn.get_active_part()
        if key == "product":
            return self.conn.get_active_product()
        if key == "selection":
            return self.conn.hso
        if key == "window":
            return self.conn.active_window
        raise InvalidArgument(f"Unknown path root '{name}'. Use one of: {', '.join(_ROOTS)}.")

    def _resolve(self, path: str) -> Any:
        segments = _parse_path(path)
        root_name, root_called, _ = segments[0]
        if root_called:
            raise InvalidArgument("The path root cannot be a call.")
        obj = self._root(root_name)
        walked = root_name
        for name, called, arg in segments[1:]:
            if called and name.lower() not in _ALLOWED_CALLS:
                raise InvalidArgument(
                    f"'{name}(...)' is not an allowed getter. Allowed calls: Item, GetItem, "
                    "GetService, GetSessionService, GetWorkbench, GetTechnologicalObject, "
                    "ReferenceRootOccurrenceOf, ReferenceInstanceOf, InstanceOccurrenceOf."
                )
            try:
                if called and arg is not None:
                    obj = getattr(obj, name)(arg)
                else:
                    obj = get_member(obj, name)
            except AttributeError:
                raise ObjectNotFound(f"'{walked}' has no member '{name}'.")
            except Exception as e:  # noqa: BLE001 -- any COM failure means "not readable"
                raise ObjectNotFound(f"Reading '{walked}.{name}' failed: {e}")
            walked += f".{name}"
        return obj

    def _inspect(self, args: dict[str, Any]) -> str:
        self.conn.ensure_connected()
        obj = self._resolve(args["path"])
        result: dict[str, Any] = {"path": args["path"], "platform": self.conn.platform_label}
        if not hasattr(obj, "_oleobj_"):
            result["value"] = _jsonable(obj)
            return json.dumps(result, indent=2, ensure_ascii=False)
        result["type"] = type_name(obj)
        if args.get("enum"):
            values = find_enum([obj, self.conn.app], args["enum"])
            result["enum"] = {args["enum"]: values} if values else (
                f"Enum '{args['enum']}' not found in this object's type library."
            )
        if args.get("list_enums"):
            result["enums"] = list_enums([obj])
        if not args.get("enum") or args.get("filter"):
            members = describe_members(obj)
            needle = (args.get("filter") or "").lower()
            if needle:
                members = [m for m in members if needle in m["name"].lower()]
            result["members"] = members
        return json.dumps(result, indent=2, ensure_ascii=False)

    def _require_scripts(self, tool: str) -> None:
        if not self.allow_scripts:
            raise PermissionDenied(
                f"{tool} is disabled on this server (it was started with --no-scripts, "
                "CATIA_MCP_ALLOW_SCRIPTS=0, or listens beyond this machine without "
                "--allow-scripts). Scripts run with the user's full rights in CATIA and "
                "on the machine."
            )

    def _namespace(self) -> dict[str, Any]:
        conn = self.conn

        def document() -> Any:
            return conn.active_document

        def editor() -> Any:
            return conn.active_editor

        app = conn.app

        def fill_array(obj: Any, method: str, count: int, *inputs: Any) -> list[float]:
            return call_fill_array(app, obj, method, count, *inputs)

        def out_values(obj: Any, method: str, count: int, *inputs: Any) -> list[Any]:
            return call_out_values(app, obj, method, count, *inputs)

        def out_object(obj: Any, method: str, *inputs: Any) -> Any:
            return call_out_object(app, obj, method, *inputs)

        def vbscript(code: str, function: str = "CATMain", *args: Any) -> Any:
            return evaluate(app, code, function, list(args))

        def script_exit(code: Any = None) -> None:
            # site's exit()/quit() close sys.stdin before raising, which
            # would cut a stdio server off from its client. These only
            # raise; _run_python reports the SystemExit as SCRIPT_ERROR.
            raise SystemExit(code)

        namespace: dict[str, Any] = {
            "exit": script_exit,
            "quit": script_exit,
            # ByRef/SAFEARRAY out-parameters come back empty through pywin32's
            # late binding (field report 2026-11-02: GetLink, GetCoordinates,
            # GetDirection); these run the call inside CATIA's script engine,
            # the route the measurement tools already rely on.
            "fill_array": fill_array,
            "out_values": out_values,
            "out_object": out_object,
            "vbscript": vbscript,
            "catia": conn.app,
            "app": conn.app,
            "conn": conn,
            "platform": conn.platform,
            "part": conn.get_active_part,
            "body": conn.get_active_part_body,
            "product": conn.get_active_product,
            "document": document,
            "editor": editor,
            "selection": lambda: conn.hso,
            "math": math,
            "json": json,
            "session": self._session,
            "args": {},
            "__name__": "__catia__",
        }
        try:
            import win32com.client

            namespace["win32com"] = win32com
        except ImportError:
            pass
        return namespace

    def _self_guard(self, arguments: dict[str, Any], effective_read_only: bool) -> None:
        """Write guard for the cases an unwired server cannot see. The
        server decides from the inline `code` alone; a saved script (no
        `code`) or update=true would then run unguarded. Without the
        server's arguments there is no override here: wire
        script_reads_only() into the server to get allow_protected_write."""
        if self.guard_wired or effective_read_only:
            return
        try:
            server_saw_read_only = _looks_read_only(ast.parse(str(arguments.get("code") or "")))
        except SyntaxError:
            server_saw_read_only = False
        if not server_saw_read_only:
            return  # the server already guarded this call
        from catia_mcp import guard

        try:
            target = guard.active_target(self.conn)
        except NoActiveDocument:
            return  # nothing open: nothing to protect
        except Exception as error:
            if not getattr(self.conn, "is_3dx", False):
                return  # V5: plain document reads, proceed as before
            # Fail closed like the server's guard: content that could not be
            # identified may be released or someone else's.
            raise guard.WriteProtected(
                f"{RUN_PYTHON} was not run: the object it would modify could not be "
                f"identified ({error}), so its owner and maturity are unknown. Nothing "
                "was changed. Check catia_status."
            ) from error
        guard.check(self.conn, RUN_PYTHON, None, False, target)

    def _budget(self, arguments: dict[str, Any]) -> float:
        value = arguments.get("time_budget_s")
        if value is None:
            return default_budget_s()
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise InvalidArgument("time_budget_s must be a number of seconds.")
        if not 0 <= value <= _MAX_BUDGET_S:
            raise InvalidArgument(f"time_budget_s must be between 0 and {_MAX_BUDGET_S:g}.")
        return float(value)

    def _update_part(self) -> dict[str, Any]:
        """Part.Update on the active part; the error text CATIA raises is the
        only update diagnosis automation gives."""
        try:
            part = self.conn.get_active_part()
        except Exception as error:  # noqa: BLE001 -- no part to update is reported, not fatal
            return {"requested": True, "performed": False, "ok": None,
                    "reason": f"No active part to update ({error})."}
        try:
            part.Update()
        except Exception as error:  # noqa: BLE001 -- the update error is the result
            return {"requested": True, "performed": True, "ok": False, "error": str(error)}
        return {"requested": True, "performed": True, "ok": True}

    def _model_summary(self, before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
        from catia_mcp import model_state

        delta = model_state.diff_features(before, after)
        return {
            "changed": model_state.changed(before, after),
            "fingerprint_before": before["fingerprint"],
            "fingerprint_after": after["fingerprint"],
            "kind_before": before["kind"],
            "kind_after": after["kind"],
            "features_added": delta["added"],
            "features_removed": delta["removed"],
            "feature_count_before": before["feature_count"],
            "feature_count_after": after["feature_count"],
            "volume_before_mm3": before["volume_mm3"],
            "volume_after_mm3": after["volume_mm3"],
            "fingerprint_complete": bool(before["complete"] and after["complete"]),
        }

    def _dirty(self) -> bool | None:
        from catia_mcp import model_state

        try:
            return model_state.dirty_flag(self.conn)[0]
        except Exception:  # noqa: BLE001 -- unknown
            return None

    def _run_python(self, args: dict[str, Any]) -> Any:
        self._require_scripts(RUN_PYTHON)
        code, record = resolve_script(args)
        script_args = args.get("args") or {}
        if not isinstance(script_args, dict):
            raise InvalidArgument("args must be an object (it becomes the dict `args`).")
        budget = self._budget(args)
        update = bool(args.get("update", False))
        try:
            tree = ast.parse(code, _SCRIPT_FILE, "exec")
        except SyntaxError as error:
            raise InvalidArgument(f"Python syntax error: {error}") from error
        read_only = _looks_read_only(tree)
        self.conn.ensure_connected()
        self._self_guard(args, read_only and not update)
        tail = None
        if tree.body and isinstance(tree.body[-1], ast.Expr):
            tail = ast.Expression(tree.body.pop().value)
        namespace = self._namespace()
        namespace["args"] = dict(script_args)
        warnings: list[str] = []
        if self._dropped_session_keys:
            warnings.append(
                "CATIA was re-attached: these session entries held COM objects of the "
                "previous CATIA process and were dropped: "
                + ", ".join(self._dropped_session_keys) + "."
            )
            self._dropped_session_keys = []
        verify = bool(args.get("verify", True)) and not (read_only and not update)
        before = self._fingerprint() if verify else None
        # The saved/unsaved flag is one property read: taken even for a
        # script the static check calls read-only, as a second opinion.
        assumed_read_only = read_only and not update
        dirty_before = self._dirty() if (verify or assumed_read_only) else None

        deadline = time.monotonic() + budget if budget > 0 else None

        def time_left() -> float | None:
            return None if deadline is None else max(0.0, deadline - time.monotonic())

        def check_budget() -> None:
            if deadline is not None and time.monotonic() > deadline:
                raise ScriptBudgetExceeded(f"time budget of {budget:g} s exceeded")

        namespace["time_left"] = time_left
        namespace["check_budget"] = check_budget

        out = io.StringIO()
        value: Any = None
        failure: BaseException | None = None
        trace = ""
        started = time.monotonic()
        previous_trace = sys.gettrace()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                if deadline is not None:
                    sys.settrace(_budget_tracer(deadline, budget))
                try:
                    exec(compile(tree, _SCRIPT_FILE, "exec"), namespace)  # noqa: S102 -- opt-in tool
                    if tail is not None:
                        value = eval(compile(tail, _SCRIPT_FILE, "eval"), namespace)
                finally:
                    sys.settrace(previous_trace)
            except ScriptBudgetExceeded as error:
                failure = error
            except BaseException as error:  # noqa: BLE001 -- reported with traceback
                # BaseException on purpose: sys.exit() / exit() / raise
                # KeyboardInterrupt in a script must not leave this call and
                # stop the server. Signals reach the main thread only, so
                # one raised here is the script's own.
                failure = error
                trace = traceback.format_exc(limit=-6)
        elapsed = round(time.monotonic() - started, 3)
        printed = _clip(out.getvalue())

        if failure is not None:
            # What the failed script left behind decides `modified`.
            modified: bool | None = None
            note = ""
            if before is not None:
                summary = self._model_summary(before, self._fingerprint())
                if summary["changed"]:
                    modified = True
                    note = (
                        "\n\nThe model CHANGED before the script stopped (features added: "
                        f"{summary['features_added'] or 'none'}; removed: "
                        f"{summary['features_removed'] or 'none'}). Inspect it or catia_undo."
                    )
                else:
                    note = "\n\nNo model change was seen (fingerprint unchanged)."
            elif assumed_read_only:
                modified = False
                if dirty_before is False and self._dirty() is True:
                    modified = True
                    note = _WENT_DIRTY_NOTE
            if isinstance(failure, ScriptBudgetExceeded):
                raise CATIAToolError(
                    f"The script was stopped after its time budget of {budget:g} s "
                    f"(ran {elapsed} s). The budget is checked between script lines; raise "
                    "time_budget_s or split the work.\n\nOutput before the stop:\n"
                    f"{printed or '(none)'}{note}",
                    code="SCRIPT_TIMEOUT",
                    modified=modified,
                ) from failure
            if not isinstance(failure, Exception):
                detail = f"{type(failure).__name__}: {failure}".rstrip(": ")
                if isinstance(failure, SystemExit):
                    detail = (
                        f"SystemExit: the script called sys.exit() / exit() (code "
                        f"{failure.code!r}). Scripts must not exit the interpreter: end "
                        "the script normally or assign `result`"
                    )
                raise CATIAToolError(
                    f"{detail}. The server kept running.\n\nOutput before the stop:\n"
                    f"{printed or '(none)'}\n\nTraceback:\n{_clip(trace)}{note}",
                    code="SCRIPT_ERROR",
                    modified=modified,
                ) from None
            raise CATIAToolError(
                f"{type(failure).__name__}: {failure}\n\nOutput before the error:\n"
                f"{printed or '(none)'}\n\nTraceback:\n{_clip(trace)}{note}",
                code="SCRIPT_ERROR",
                modified=modified,
            ) from failure

        if "result" in namespace:
            value = namespace["result"]
        from catia_mcp.results import operation_result

        data: dict[str, Any] = {
            "result": _jsonable(value),
            "stdout": printed,
            "read_only_detected": read_only,
            "elapsed_s": elapsed,
            "time_budget_s": budget or None,
        }
        if record is not None:
            data["script"] = {"name": record.get("name"), "sha256": record.get("sha256")}
        update_info = self._update_part() if update else None
        if update_info is not None:
            data["update"] = update_info
        modified = False if assumed_read_only else None
        if assumed_read_only and before is None and dirty_before is False and self._dirty() is True:
            # The static check said read-only, CATIA says the document went
            # from saved to modified during the run.
            modified = True
            data["read_only_contradicted"] = True
            warnings.append(_WENT_DIRTY_NOTE.strip())
        if before is not None:
            summary = self._model_summary(before, self._fingerprint())
            data["model"] = summary
            if summary["changed"]:
                modified = True
            elif dirty_before is False and self._dirty() is False:
                # V5 only: the document was saved before and still is.
                modified = False
            if not summary["fingerprint_complete"]:
                warnings.append(
                    "The model exceeds the fingerprint caps; a change outside them is not seen."
                )
        update_failed = bool(update_info and update_info.get("ok") is False)
        if update_failed:
            modified = True if modified is not False else None
        risky: list[str] = []
        image = None
        if args.get("screenshot_after"):
            try:
                if self._export_tools is None:
                    from catia_mcp.tools.export import ExportTools

                    self._export_tools = ExportTools(self.conn)
                shot, image = self._export_tools.capture({"fit": False})
                warnings.extend(shot.pop("warnings", []))
                data["screenshot"] = shot
            except Exception as error:  # noqa: BLE001 -- the script result still counts
                warnings.append(f"screenshot_after failed: {error}")
        if record is not None or image is not None:
            # The server audits inline code on plain results only; a saved
            # script or an image result is audited here instead.
            from catia_mcp import guard

            risky = guard.risky_calls(code)
            if risky:
                warnings.append(
                    f"Script called {', '.join(risky)}: check that only the intended "
                    "objects were affected."
                )
        if update_failed:
            result = operation_result(
                tool=RUN_PYTHON, ok=False, code="UPDATE_FAILED",
                message=(
                    "The script ran, but the part update failed afterwards: "
                    f"{update_info['error']}. The script's changes are in the model; fix "
                    "the failing feature or catia_undo."
                ),
                data=data, modified=modified, warnings=warnings,
            )
        else:
            result = operation_result(
                tool=RUN_PYTHON, ok=True, code="OK",
                message=printed or "(no output)",
                data=data,
                # False: inside the static read-only allowlist, or (V5) saved
                # before and after.
                # True: the fingerprint changed. None: no change seen, but
                # one outside the fingerprint cannot be excluded.
                modified=modified,
                warnings=warnings,
            )
        if image is None:
            return result
        from catia_mcp.tools.export import image_result

        return image_result(result, [image])

    def _run_script(self, args: dict[str, Any]) -> str:
        self._require_scripts("catia_run_script")
        self.conn.ensure_connected()
        function = args.get("function") or "CATMain"
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", function):
            raise InvalidArgument(f"Invalid function name {function!r}.")
        result = evaluate(self.conn.app, args["code"], function, list(args.get("args") or []))
        return json.dumps({"function": function, "result": _jsonable(result)}, indent=2, ensure_ascii=False)
