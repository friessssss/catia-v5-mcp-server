"""Knowledgeware tools for CATIA V5 and CATIA 3DEXPERIENCE.

Parameters, formulas, design tables and relation listing on the active
Part, through the documented Parameters / Relations automation
interfaces (identical on both platforms once the Part is resolved). Lengths
and angles are valuated from strings with explicit units ("20mm", "45deg"),
which sidesteps the magnitude/unit ambiguity of Dimension.Value.

Every tool returns the structured result envelope
(catia_mcp.results.operation_result). A change that leaves the part unable
to update is undone where that is possible and reported as UPDATE_FAILED.
"""

from __future__ import annotations

import math
import os
from typing import Any

from catia_mcp.automation import com_name, safe_get
from catia_mcp.connection import CATIAConnection
from catia_mcp.errors import CATIAToolError, InvalidArgument, ObjectNotFound, UpdateFailed
from catia_mcp.results import operation_result

_UNITS = {"length": "mm", "angle": "deg"}
_TYPES = ("length", "angle", "real", "integer", "string", "boolean")

_READ_ONLY = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
_EDIT = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
_CREATE = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": False,
}
_DESTRUCTIVE = {
    "readOnlyHint": False,
    "destructiveHint": True,
    "idempotentHint": False,
    "openWorldHint": False,
}


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _plain(value: Any) -> Any:
    if isinstance(value, (bool, int, str)) or value is None:
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    return str(value)


def _coerce(ptype: str, value: Any) -> Any:
    """The value in the Python type the parameter type needs, or
    InvalidArgument. Nothing is guessed: "abc" is not a length and the
    string "false" is the boolean False, not a truthy string."""
    if ptype in ("length", "angle", "real"):
        if _number(value) and math.isfinite(float(value)):
            return float(value)
        raise InvalidArgument(f"A {ptype} parameter needs a finite number, got {value!r}.")
    if ptype == "integer":
        if _number(value) and float(value).is_integer():
            return int(value)
        raise InvalidArgument(f"An integer parameter needs a whole number, got {value!r}.")
    if ptype == "boolean":
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.strip().lower() in ("true", "false"):
            return value.strip().lower() == "true"
        raise InvalidArgument(f"A boolean parameter needs true or false, got {value!r}.")
    if ptype == "string":
        if isinstance(value, str):
            return value
        raise InvalidArgument(f"A string parameter needs a string, got {value!r}.")
    raise InvalidArgument(f"Unknown parameter type '{ptype}'. Use one of {', '.join(_TYPES)}.")


class KnowledgeTools:
    """Tools for CATIA Knowledgeware (parameters, formulas, design tables)."""

    def __init__(self, connection: CATIAConnection) -> None:
        self.conn = connection

    def get_tool_definitions(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "catia_create_parameter",
                "description": (
                    "Create a user parameter on the active Part, or set its "
                    "value if a parameter of that name already exists "
                    "(data.created tells which). Types: length (value in mm), "
                    "angle (value in deg), real, integer, string, boolean. The "
                    "value is read back into data.value. Parameters can then "
                    "drive features through formulas (catia_set_formula)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "Parameter name (e.g. 'Thickness')"},
                        "type": {
                            "type": "string",
                            "enum": list(_TYPES),
                            "description": "Parameter type",
                        },
                        "value": {
                            "type": ["number", "string", "boolean"],
                            "description": (
                                "Initial value: a number for length (mm), angle (deg), "
                                "real and integer; a string for string; true / false "
                                "for boolean"
                            ),
                        },
                    },
                    "required": ["name", "type", "value"],
                    "additionalProperties": False,
                },
                "annotations": _EDIT,
            },
            {
                "name": "catia_set_formula",
                "description": (
                    "Create or update a formula driving a parameter of the "
                    "active Part. The expression uses CATIA syntax, with "
                    "parameter paths in backticks, e.g. "
                    "\"`PartBody\\\\Pad.1\\\\FirstLimit\\\\Length` * 2\" or "
                    "\"Thickness + 5mm\". If a relation with the same name "
                    "exists its expression (and comment, when given) is modified "
                    "in place; its target parameter is not changed. When the "
                    "part does not update with the formula, the formula is "
                    "removed (or its previous expression restored) and the call "
                    "fails with UPDATE_FAILED."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "Formula (relation) name"},
                        "target_parameter": {
                            "type": "string",
                            "description": (
                                "Parameter that receives the result (name or full path "
                                "from catia_get_parameters). Used when the formula is "
                                "created; must exist."
                            ),
                        },
                        "expression": {"type": "string", "description": "Formula body in CATIA syntax"},
                        "comment": {"type": "string", "description": "Optional comment"},
                    },
                    "required": ["name", "target_parameter", "expression"],
                    "additionalProperties": False,
                },
                "annotations": _EDIT,
            },
            {
                "name": "catia_list_relations",
                "description": (
                    "List the relations of the active Part (formulas, design "
                    "tables, rules, checks) with their bodies and comments. "
                    "Optional case-insensitive substring filter on name, body "
                    "and comment."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "filter": {"type": "string", "description": "Case-insensitive substring filter"},
                    },
                    "additionalProperties": False,
                },
                "annotations": _READ_ONLY,
            },
            {
                "name": "catia_delete_relation",
                "description": (
                    "Delete a relation (formula, design table, rule, check) of the "
                    "active Part by name, then update the part. The parameter it "
                    "drove keeps its last value."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "Relation name (see catia_list_relations)"},
                    },
                    "required": ["name"],
                    "additionalProperties": False,
                },
                "annotations": _DESTRUCTIVE,
            },
            {
                "name": "catia_create_design_table",
                "description": (
                    "Create a design table from an Excel or text sheet "
                    "(absolute path on the CATIA machine; the file must exist) "
                    "and associate its columns to parameters of the active Part "
                    "by name. The sheet's column headers must match the "
                    "parameter names given in 'parameters'. An association CATIA "
                    "refuses is reported in data.failed_associations and the "
                    "call fails."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "Design table name"},
                        "file_path": {
                            "type": "string",
                            "description": "Absolute path to the .xls/.xlsx/.txt sheet on the CATIA machine",
                        },
                        "parameters": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 1,
                            "description": "Parameter names to associate (one per sheet column with the same header)",
                        },
                        "copy_mode": {
                            "type": "boolean",
                            "default": True,
                            "description": "Copy the sheet data into the part (default true) rather than linking the file",
                        },
                        "comment": {"type": "string", "description": "Optional comment"},
                    },
                    "required": ["name", "file_path", "parameters"],
                    "additionalProperties": False,
                },
                "annotations": _CREATE,
            },
        ]

    def execute(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        match tool_name:
            case "catia_create_parameter":
                return self._create_parameter(arguments)
            case "catia_set_formula":
                return self._set_formula(arguments)
            case "catia_list_relations":
                return self._list_relations(arguments.get("filter"))
            case "catia_delete_relation":
                return self._delete_relation(arguments["name"])
            case "catia_create_design_table":
                return self._create_design_table(arguments)
            case _:
                raise ValueError(f"Unknown knowledge tool: {tool_name}")

    # ------------------------------------------------------------------
    @staticmethod
    def _ok(
        tool: str,
        message: str,
        data: dict[str, Any],
        *,
        modified: bool | None,
        warnings: list[str] | None = None,
    ) -> dict[str, Any]:
        return operation_result(
            tool=tool, ok=True, code="OK", message=message, data=data,
            modified=modified, warnings=warnings,
        )

    def _find_parameter(self, params: Any, name: str) -> Any | None:
        try:
            return params.Item(name)
        except Exception:
            return None

    @staticmethod
    def _find_relation(relations: Any, name: str) -> Any | None:
        try:
            return relations.Item(name)
        except Exception:
            return None

    @staticmethod
    def _value_string(param: Any) -> str | None:
        try:
            text = param.ValueAsString()
        except Exception:
            return None
        return None if text is None else str(text)

    def _parameter_data(self, param: Any, ptype: str) -> dict[str, Any]:
        data: dict[str, Any] = {"name": com_name(param), "type": ptype}
        try:
            data["value"] = _plain(param.Value)
        except Exception:
            data["value"] = None
        text = self._value_string(param)
        if text is not None:
            data["value_string"] = text
        if ptype in _UNITS:
            data["unit"] = _UNITS[ptype]
        return data

    def _create_parameter(self, args: dict[str, Any]) -> dict[str, Any]:
        tool = "catia_create_parameter"
        name, ptype = args["name"], args["type"]
        if not isinstance(name, str) or not name.strip():
            raise InvalidArgument("A parameter name is required.")
        value = _coerce(ptype, args["value"])
        self.conn.ensure_connected()
        part = self.conn.get_active_part()
        params = part.Parameters

        existing = self._find_parameter(params, name)
        if existing is not None:
            relation = safe_get(existing, "OptionalRelation")
            if relation is not None:
                raise CATIAToolError(
                    f"Parameter '{name}' exists and is driven by the relation "
                    f"'{com_name(relation, 'relation')}'; its value cannot be set.",
                    code="PARAMETER_DRIVEN",
                    modified=False,
                )
            try:
                old_value = existing.Value
            except Exception:
                old_value = None
            old_string = self._value_string(existing)
            try:
                self._assign(existing, ptype, value)
            except Exception as e:
                raise InvalidArgument(
                    f"Parameter '{name}' already exists and refused the {ptype} value "
                    f"{value!r}: {e}. It probably has another type; set it with "
                    "catia_set_parameter."
                ) from e
            try:
                part.Update()
            except Exception as e:
                restored = self._put_back(existing, old_value, old_string)
                if restored:
                    try:
                        part.Update()
                    except Exception:
                        restored = False
                raise UpdateFailed(
                    f"The part does not update with '{name}' = {value!r}: {e}. "
                    + ("The old value was restored." if restored else "Restoring the old value FAILED."),
                    modified=False if restored else None,
                ) from e
            data = self._parameter_data(existing, ptype)
            data.update({"created": False, "old_value": _plain(old_value)})
            changed = old_value != data["value"]
            return self._ok(
                tool,
                f"Parameter '{name}' already existed; value set to {value}{_UNITS.get(ptype, '')}.",
                data,
                modified=changed,
            )

        if ptype == "length":
            param = params.CreateDimension(name, "LENGTH", 0)
            param.ValuateFromString(f"{value}mm")
        elif ptype == "angle":
            param = params.CreateDimension(name, "ANGLE", 0)
            param.ValuateFromString(f"{value}deg")
        elif ptype == "real":
            param = params.CreateReal(name, value)
        elif ptype == "integer":
            param = params.CreateInteger(name, value)
        elif ptype == "string":
            param = params.CreateString(name, value)
        else:
            param = params.CreateBoolean(name, value)
        try:
            part.Update()
        except Exception as e:
            raise UpdateFailed(
                f"Parameter '{com_name(param, name)}' was created, but the part did not "
                f"update: {e}",
                modified=True,
            ) from e
        data = self._parameter_data(param, ptype)
        data["created"] = True
        return self._ok(
            tool,
            f"Parameter '{data['name']}' ({ptype}) created with value {value}{_UNITS.get(ptype, '')}.",
            data,
            modified=True,
        )

    @staticmethod
    def _put_back(param: Any, old_value: Any, old_string: str | None) -> bool:
        try:
            param.Value = old_value
            return True
        except Exception:
            pass
        if old_string is None:
            return False
        try:
            param.ValuateFromString(old_string)
            return True
        except Exception:
            return False

    @staticmethod
    def _assign(param: Any, ptype: str, value: Any) -> None:
        if ptype in _UNITS:
            param.ValuateFromString(f"{float(value)}{_UNITS[ptype]}")
        elif ptype == "integer":
            param.Value = int(value)
        elif ptype == "real":
            param.Value = float(value)
        elif ptype == "boolean":
            param.Value = bool(value)
        else:
            param.Value = str(value)

    def _set_formula(self, args: dict[str, Any]) -> dict[str, Any]:
        tool = "catia_set_formula"
        name, expression = args["name"], args["expression"]
        if not str(name).strip() or not str(expression).strip():
            raise InvalidArgument("Both a formula name and an expression are required.")
        self.conn.ensure_connected()
        part = self.conn.get_active_part()
        params = part.Parameters
        target = self._find_parameter(params, args["target_parameter"])
        if target is None:
            raise ObjectNotFound(
                f"No parameter '{args['target_parameter']}' on the active part. "
                "Use catia_get_parameters to find the exact name or path."
            )
        relations = part.Relations
        comment = args.get("comment")
        existing = self._find_relation(relations, name)
        warnings: list[str] = []

        if existing is not None:
            old_body = safe_get(existing, "Value")
            existing.Modify(expression)
            if comment is not None:
                try:
                    existing.Comment = comment
                except Exception as e:
                    warnings.append(f"The comment could not be set: {e}")
            try:
                part.Update()
            except Exception as e:
                restored = False
                if old_body not in (None, ""):
                    try:
                        existing.Modify(str(old_body))
                        part.Update()
                        restored = True
                    except Exception:
                        restored = False
                raise UpdateFailed(
                    f"The part does not update with formula '{name}' = {expression}: {e}. "
                    + (
                        "The previous expression was restored."
                        if restored
                        else "The previous expression could NOT be restored."
                    ),
                    modified=False if restored else None,
                ) from e
            data = {
                "name": com_name(existing, name),
                "created": False,
                "expression": expression,
                "previous_expression": None if old_body is None else str(old_body),
                "target_parameter": args["target_parameter"],
                "target_value": _plain(safe_get(target, "Value")),
            }
            return self._ok(
                tool, f"Formula '{name}' updated: {expression}", data,
                modified=True, warnings=warnings,
            )

        formula = relations.CreateFormula(name, comment or "", target, expression)
        created_name = com_name(formula, name)
        try:
            part.Update()
        except Exception as e:
            removed = False
            try:
                relations.Remove(created_name)
                part.Update()
                removed = True
            except Exception:
                removed = False
            raise UpdateFailed(
                f"The part does not update with formula '{created_name}' = {expression}: "
                f"{e}. "
                + (
                    "The formula was removed again."
                    if removed
                    else "The formula could NOT be removed; delete it with catia_delete_relation."
                ),
                modified=False if removed else None,
            ) from e
        data = {
            "name": created_name,
            "created": True,
            "expression": expression,
            "target_parameter": args["target_parameter"],
            "target_value": _plain(safe_get(target, "Value")),
        }
        text = self._value_string(target)
        if text is not None:
            data["target_value_string"] = text
        return self._ok(
            tool,
            f"Formula '{created_name}' created on '{args['target_parameter']}': {expression}",
            data,
            modified=True,
        )

    def _list_relations(self, name_filter: str | None) -> dict[str, Any]:
        self.conn.ensure_connected()
        part = self.conn.get_active_part()
        relations = part.Relations
        needle = (name_filter or "").lower()
        rows = []
        total = int(relations.Count)
        for i in range(1, total + 1):
            rel = relations.Item(i)
            row: dict[str, Any] = {"index": i, "name": str(rel.Name)}
            for attr, key in (("Value", "body"), ("Comment", "comment")):
                try:
                    v = getattr(rel, attr)
                    if v not in (None, ""):
                        row[key] = str(v)
                except Exception:
                    pass
            activated = safe_get(rel, "Activated")
            if isinstance(activated, bool):
                row["activated"] = activated
            if needle and not any(
                needle in str(row.get(k, "")).lower() for k in ("name", "body", "comment")
            ):
                continue
            rows.append(row)
        data: dict[str, Any] = {"relations": rows, "count": len(rows), "total_in_part": total}
        if name_filter:
            data["filter"] = name_filter
        if not rows:
            message = (
                "No relations"
                + (f" matching '{name_filter}'" if name_filter else "")
                + " on the active part."
            )
        else:
            message = f"{len(rows)} relation(s) on the active part."
        return self._ok("catia_list_relations", message, data, modified=False)

    def _delete_relation(self, name: str) -> dict[str, Any]:
        self.conn.ensure_connected()
        part = self.conn.get_active_part()
        relations = part.Relations
        relation = self._find_relation(relations, name)
        if relation is None:
            raise ObjectNotFound(f"No relation named '{name}'. See catia_list_relations.")
        body = safe_get(relation, "Value")
        before = int(relations.Count)
        relations.Remove(name)
        if int(relations.Count) >= before:
            raise CATIAToolError(
                f"Relation '{name}' is still listed after Remove; nothing was deleted.",
                code="FEATURE_NO_EFFECT",
                modified=None,
            )
        try:
            part.Update()
        except Exception as e:
            raise UpdateFailed(
                f"Relation '{name}' was deleted, but the part did not update: {e}",
                modified=True,
            ) from e
        data: dict[str, Any] = {"name": name, "deleted": True}
        if body not in (None, ""):
            data["body"] = str(body)
        return self._ok("catia_delete_relation", f"Relation '{name}' deleted.", data, modified=True)

    def _create_design_table(self, args: dict[str, Any]) -> dict[str, Any]:
        tool = "catia_create_design_table"
        names = list(args["parameters"])
        file_path = args["file_path"]
        if not names:
            raise InvalidArgument("'parameters' needs at least one parameter name.")
        if len(set(names)) != len(names):
            raise InvalidArgument("'parameters' lists a parameter more than once.")
        if not os.path.isabs(file_path) and not _windows_absolute(file_path):
            raise InvalidArgument(f"file_path must be absolute, got '{file_path}'.")
        if not os.path.isfile(file_path):
            raise ObjectNotFound(
                f"Design table sheet '{file_path}' does not exist on this machine. "
                "Nothing was created."
            )
        self.conn.ensure_connected()
        part = self.conn.get_active_part()
        params = part.Parameters
        missing = [n for n in names if self._find_parameter(params, n) is None]
        if missing:
            raise ObjectNotFound(
                f"Unknown parameter(s): {', '.join(missing)}. Create them first "
                "with catia_create_parameter."
            )
        copy_mode = bool(args.get("copy_mode", True))
        table = part.Relations.CreateDesignTable(
            args["name"], args.get("comment") or "", copy_mode, file_path
        )
        table_name = com_name(table, args["name"])
        associated: list[str] = []
        failed: list[dict[str, str]] = []
        for n in names:
            try:
                table.AddAssociation(params.Item(n), n)
                associated.append(n)
            except Exception as e:
                failed.append({"parameter": n, "error": str(e)})
        data: dict[str, Any] = {
            "name": table_name,
            "file_path": file_path,
            "copy_mode": copy_mode,
            "associations": associated,
        }
        configuration = safe_get(table, "Configuration")
        if isinstance(configuration, int) and not isinstance(configuration, bool):
            data["configuration"] = configuration
        rows = safe_get(table, "ConfigurationsNb")
        if isinstance(rows, int) and not isinstance(rows, bool):
            data["configuration_count"] = rows
        if failed:
            data["failed_associations"] = failed
            return operation_result(
                tool=tool,
                ok=False,
                code="ASSOCIATION_FAILED",
                message=(
                    f"Design table '{table_name}' was created, but {len(failed)} of "
                    f"{len(names)} association(s) were refused (column header missing "
                    "in the sheet?): " + ", ".join(f["parameter"] for f in failed)
                ),
                data=data,
                modified=True,
            )
        try:
            part.Update()
        except Exception as e:
            raise UpdateFailed(
                f"Design table '{table_name}' was created and associated, but the part "
                f"did not update: {e}",
                modified=True,
            ) from e
        return self._ok(
            tool,
            f"Design table '{table_name}' created from '{file_path}' with "
            f"{len(names)} association(s): {', '.join(names)}.",
            data,
            modified=True,
        )


def _windows_absolute(path: str) -> bool:
    """'C:\\dir\\file' or a UNC path, recognised on any host OS (the path
    is on the CATIA machine)."""
    return (len(path) > 2 and path[0].isalpha() and path[1] == ":" and path[2] in "\\/") or (
        path.startswith("\\\\")
    )
