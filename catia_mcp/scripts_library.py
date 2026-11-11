"""Script library: vetted catia_run_python snippets kept between sessions.

A script that worked is worth keeping: the next session loads it instead of
rediscovering the API. Scripts are stored one JSON file each under
<state dir>/scripts (see catia_mcp.paths), with a description and the
result of the same static checks catia_run_python applies (read-only or
not, risky calls such as Delete / Save).

Storing, listing and loading never touch CATIA (uses_com is False). Running
a saved script is catia_run_python's job (its script_name argument), so it
goes through the same permission check, write guard and audit as inline
code.

Saving or deleting is refused when scripts are disabled on the server: a
client that may not run code must not be able to replace code a trusted
user runs later.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

from catia_mcp.errors import CATIAToolError, InvalidArgument, ObjectNotFound, PermissionDenied
from catia_mcp.paths import state_dir
from catia_mcp.results import operation_result

SAVE = "catia_script_save"
LIST = "catia_script_list"
LOAD = "catia_script_load"
DELETE = "catia_script_delete"

MAX_CODE_CHARS = 200_000
MAX_DESCRIPTION_CHARS = 2_000
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_NAME_RULE = (
    "1-64 characters: letters, digits, '_', '-' and '.', starting with a letter or digit"
)


def scripts_dir() -> Path:
    path = state_dir() / "scripts"
    path.mkdir(parents=True, exist_ok=True)
    return path


def check_name(name: Any) -> str:
    text = str(name or "").strip()
    if not _NAME.match(text) or text.endswith(".") or ".." in text:
        raise InvalidArgument(f"Invalid script name {name!r}. Use {_NAME_RULE}.")
    return text


def analyse(code: str) -> dict[str, Any]:
    """Static facts about a script: syntax, the read-only allowlist check
    catia_run_python applies (anything outside it counts as a write), risky calls.
    Raises InvalidArgument on a syntax error."""
    from catia_mcp import guard
    from catia_mcp.tools.introspection import _looks_read_only

    try:
        tree = ast.parse(code, "<catia_script>", "exec")
    except SyntaxError as error:
        raise InvalidArgument(f"Python syntax error: {error}") from error
    return {
        "read_only_detected": _looks_read_only(tree),
        "risky_calls": guard.risky_calls(code),
        "lines": code.count("\n") + 1,
    }


def _path(name: str) -> Path:
    return scripts_dir() / f"{check_name(name)}.json"


def _summary(record: dict[str, Any]) -> dict[str, Any]:
    return {key: record.get(key) for key in (
        "name", "description", "read_only_detected", "risky_calls", "lines",
        "sha256", "created", "updated",
    )}


def load(name: str) -> dict[str, Any]:
    """The stored record of one script. Raises ObjectNotFound."""
    path = _path(name)
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        names = ", ".join(entry["name"] for entry in list_scripts()) or "none"
        raise ObjectNotFound(
            f"No saved script named '{name}'. Saved scripts: {names}."
        ) from None
    except (OSError, ValueError) as error:
        raise CATIAToolError(
            f"The saved script '{name}' cannot be read ({error}). Delete it with "
            f"{DELETE} and save it again.",
            code="SCRIPT_STORE_ERROR",
        ) from error
    if not isinstance(record, dict) or not isinstance(record.get("code"), str):
        raise CATIAToolError(
            f"The saved script '{name}' is not a valid library entry. Delete it with "
            f"{DELETE} and save it again.",
            code="SCRIPT_STORE_ERROR",
        )
    return record


def save(name: str, code: str, description: str = "", overwrite: bool = False) -> tuple[dict[str, Any], bool]:
    """Store a script. Returns (record, replaced an existing one)."""
    name = check_name(name)
    if not isinstance(code, str) or not code.strip():
        raise InvalidArgument("code must not be empty.")
    if len(code) > MAX_CODE_CHARS:
        raise InvalidArgument(f"code is longer than {MAX_CODE_CHARS} characters.")
    description = str(description or "").strip()
    if len(description) > MAX_DESCRIPTION_CHARS:
        raise InvalidArgument(f"description is longer than {MAX_DESCRIPTION_CHARS} characters.")
    facts = analyse(code)
    path = _path(name)
    existing: dict[str, Any] | None = None
    existed = path.exists()
    if existed:
        if not overwrite:
            raise CATIAToolError(
                f"A script named '{name}' already exists. Pass overwrite=true to replace "
                "it, or choose another name. Nothing was changed.",
                code="ALREADY_EXISTS",
            )
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = None
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    record = {
        "name": name,
        "description": description,
        "code": code,
        "sha256": hashlib.sha256(code.encode("utf-8")).hexdigest(),
        "created": (existing or {}).get("created") or now,
        "updated": now,
        **facts,
    }
    partial = path.with_name(path.name + ".partial")
    partial.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
    partial.replace(path)
    return record, existed


def list_scripts(query: str | None = None) -> list[dict[str, Any]]:
    needle = (query or "").strip().lower()
    entries: list[dict[str, Any]] = []
    for path in sorted(scripts_dir().glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            entries.append({"name": path.stem, "unreadable": True})
            continue
        if not isinstance(record, dict):
            entries.append({"name": path.stem, "unreadable": True})
            continue
        record.setdefault("name", path.stem)
        text = f"{record.get('name', '')} {record.get('description', '')}".lower()
        if needle and needle not in text:
            continue
        entries.append(_summary(record))
    return entries


def delete(name: str) -> None:
    path = _path(name)
    if not path.exists():
        names = ", ".join(entry["name"] for entry in list_scripts()) or "none"
        raise ObjectNotFound(f"No saved script named '{name}'. Saved scripts: {names}.")
    path.unlink()


class ScriptLibraryTools:
    """catia_script_save / _list / _load / _delete. Never touches CATIA."""

    uses_com = False
    CORE = (LIST, SAVE)
    NO_AUTO_CONNECT = (SAVE, LIST, LOAD, DELETE)
    # They write a file in the server's state directory, never CATIA content.
    GUARD_EXEMPT = (SAVE, LIST, LOAD, DELETE)

    def __init__(self, connection: Any = None, allow_scripts: bool = True) -> None:
        self.conn = connection
        self.allow_scripts = allow_scripts

    def get_tool_definitions(self) -> list[dict[str, Any]]:
        name_property = {
            "type": "string",
            "pattern": _NAME.pattern,
            "description": f"Script name ({_NAME_RULE}).",
        }
        return [
            {
                "name": SAVE,
                "description": (
                    "Save a catia_run_python snippet that worked, with a description, "
                    "so a later session can reuse it (catia_run_python script_name=...). "
                    "The code is syntax-checked and stored under the server's state "
                    "directory; it is not run. An existing name is refused "
                    "(ALREADY_EXISTS) unless overwrite=true. Refused with "
                    "PERMISSION_DENIED when scripts are disabled on this server. Needs "
                    "no CATIA."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": name_property,
                        "code": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": MAX_CODE_CHARS,
                            "description": (
                                "Python source, as it would be passed to catia_run_python. "
                                "Read per-run inputs from the predefined `args` dict."
                            ),
                        },
                        "description": {
                            "type": "string",
                            "maxLength": MAX_DESCRIPTION_CHARS,
                            "description": (
                                "What the script does, what it expects to be active, the "
                                "`args` it reads, and where it was proven (release)."
                            ),
                        },
                        "overwrite": {
                            "type": "boolean",
                            "default": False,
                            "description": "Replace an existing script of that name.",
                        },
                    },
                    "required": ["name", "code"],
                    "additionalProperties": False,
                },
                "annotations": {
                    "title": "Save a script to the library",
                    "readOnlyHint": False,
                    "destructiveHint": False,
                    "idempotentHint": True,
                    "openWorldHint": False,
                },
            },
            {
                "name": LIST,
                "description": (
                    "List the saved catia_run_python scripts: name, description, "
                    "whether the static check found it read-only, risky calls (Delete, "
                    "Save, ...) and dates. 'query' filters by a substring of name or "
                    "description. Needs no CATIA."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Case-insensitive substring of name or description.",
                        },
                    },
                    "additionalProperties": False,
                },
                "annotations": {
                    "title": "List saved scripts",
                    "readOnlyHint": True,
                    "destructiveHint": False,
                    "idempotentHint": True,
                    "openWorldHint": False,
                },
            },
            {
                "name": LOAD,
                "description": (
                    "Read one saved script: its code, description and static-check "
                    "facts. Use it to review or adapt a script; to run it unchanged "
                    "pass script_name to catia_run_python instead. OBJECT_NOT_FOUND "
                    "when no script has that name. Needs no CATIA."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {"name": name_property},
                    "required": ["name"],
                    "additionalProperties": False,
                },
                "annotations": {
                    "title": "Load a saved script",
                    "readOnlyHint": True,
                    "destructiveHint": False,
                    "idempotentHint": True,
                    "openWorldHint": False,
                },
            },
            {
                "name": DELETE,
                "description": (
                    "Delete one saved script from the library (the file is removed; "
                    "this cannot be undone). OBJECT_NOT_FOUND when no script has that "
                    "name. Refused with PERMISSION_DENIED when scripts are disabled on "
                    "this server. Never touches CATIA."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {"name": name_property},
                    "required": ["name"],
                    "additionalProperties": False,
                },
                "annotations": {
                    "title": "Delete a saved script",
                    "readOnlyHint": False,
                    "destructiveHint": True,
                    "idempotentHint": True,
                    "openWorldHint": False,
                },
            },
        ]

    def _require_scripts(self, tool: str) -> None:
        if not self.allow_scripts:
            raise PermissionDenied(
                f"{tool} is disabled because scripts are disabled on this server "
                "(--no-scripts, CATIA_MCP_ALLOW_SCRIPTS=0, or a non-local bind without "
                "--allow-scripts). Listing and loading still work."
            )

    def execute(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        match tool_name:
            case "catia_script_save":
                self._require_scripts(SAVE)
                record, replaced = save(
                    arguments["name"],
                    arguments["code"],
                    arguments.get("description", ""),
                    bool(arguments.get("overwrite", False)),
                )
                warnings = []
                if record["risky_calls"]:
                    warnings.append(
                        "The script calls " + ", ".join(record["risky_calls"])
                        + ": whoever runs it should know it deletes, saves or closes."
                    )
                if not record["description"]:
                    warnings.append("No description: the next session will not know what it does.")
                return operation_result(
                    tool=SAVE, ok=True, code="OK",
                    message=f"Script '{record['name']}' {'replaced' if replaced else 'saved'}.",
                    data={**_summary(record), "replaced": replaced,
                          "path": str(_path(record["name"]))},
                    modified=False, warnings=warnings,
                )
            case "catia_script_list":
                entries = list_scripts(arguments.get("query"))
                return operation_result(
                    tool=LIST, ok=True, code="OK",
                    message=f"{len(entries)} saved script(s).",
                    data={"scripts": entries, "count": len(entries),
                          "directory": str(scripts_dir())},
                    modified=False,
                )
            case "catia_script_load":
                record = load(arguments["name"])
                return operation_result(
                    tool=LOAD, ok=True, code="OK",
                    message=f"Script '{record.get('name')}': {record.get('description') or '(no description)'}",
                    data={**_summary(record), "code": record["code"]},
                    modified=False,
                )
            case "catia_script_delete":
                self._require_scripts(DELETE)
                name = check_name(arguments["name"])
                delete(name)
                return operation_result(
                    tool=DELETE, ok=True, code="OK",
                    message=f"Script '{name}' deleted from the library.",
                    data={"name": name, "deleted": True},
                    modified=False,
                )
            case _:
                raise ValueError(f"Unknown script library tool: {tool_name}")
