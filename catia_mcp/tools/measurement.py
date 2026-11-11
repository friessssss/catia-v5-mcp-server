"""Measurement and analysis tools for CATIA V5 and CATIA 3DEXPERIENCE.

Distance, angle, inertia, bounding box, element measures, and part
parameters. Platform specifics (V5 SPAWorkbench vs 3DEXPERIENCE
MeasurableService / InertiaService) live in catia_mcp.measure.Measurer.

Every tool returns the structured result envelope
(catia_mcp.results.operation_result); the measured values are in `data`,
with the unit in the key name (``distance_mm``, ``volume_mm3``).
"""

from __future__ import annotations

import math
import re
from typing import Any

from catia_mcp.automation import call_fill_array, com_name, safe_get
from catia_mcp.connection import CATIAConnection
from catia_mcp.errors import (
    AmbiguousTarget,
    CATIAToolError,
    InvalidArgument,
    ObjectNotFound,
    UpdateFailed,
)
from catia_mcp.measure import (
    BOX_METHODS,
    M2_TO_MM2,
    M3_TO_MM3,
    M_TO_MM,
    RAW_LENGTH_TO_MM_3DX,
    UNIT_NOTE_3DX,
    Measurer,
    bodies_with_solid,
    body_box,
    body_has_solid,
    box_dims,
    empty_body_hint,
    inertia_cog_to_mm,
    perimeter_scale,
    significant,
)
from catia_mcp.references import body_by_name, find_element, search_final_topology
from catia_mcp.results import operation_result

_ALL_BODIES = "all"


def _is_all(body_name: Any) -> bool:
    return isinstance(body_name, str) and body_name.strip().lower() == _ALL_BODIES

_BODY_NAME_SCHEMA = {
    "type": "string",
    "description": (
        "Body to measure (e.g. 'Body.2'). Default: the active body (catia_set_active_body, "
        "else the main body). 'all' = every body with solid content."
    ),
}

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
_DESTRUCTIVE = {
    "readOnlyHint": False,
    "destructiveHint": True,
    "idempotentHint": False,
    "openWorldHint": False,
}

_ELEMENT_DESCRIPTION = (
    "tree name (feature, sketch, GSD element: 'Pad.1', 'Sketch.2', 'Plane.1'), "
    "indexed topology ('Face.N' / 'Edge.N' / 'Vertex.N' from catia_list_faces / "
    "catia_list_edges) or an opaque topology token returned by the topology tools"
)

# CATIA V5's SPAWorkbench Measurable API returns every value in MKS units
# (meters, m2, m3, kg.m2) regardless of the document's display units.
# Feature creation APIs, by contrast, take millimeters. All measurement
# results are therefore converted to mm-based units here, at the server
# boundary, so agents always see consistent mm/mm2/mm3 values.
_M_TO_MM = M_TO_MM
# Result key holding a raw face perimeter until its unit is decided.
_RAW_PERIMETER = "_perimeter_raw"
_M2_TO_MM2 = M2_TO_MM2
_M3_TO_MM3 = M3_TO_MM3

# Factors from a unit suffix to the value Parameter.Value holds (mm, deg).
_TO_MODEL_UNIT = {
    "mm": 1.0,
    "cm": 10.0,
    "m": 1000.0,
    "in": 25.4,
    "ft": 304.8,
    "deg": 1.0,
    "rad": 180.0 / math.pi,
}
_VALUE_STRING = re.compile(r"^\s*[-+]?[\d.,]+(?:[eE][-+]?\d+)?\s*([^\d\s].*)?$")
_UNIT_INPUT = re.compile(r"^[A-Za-z][A-Za-z0-9_/^.]{0,15}$")

def _topology_module() -> Any | None:
    """catia_mcp.topology (opaque, generation-scoped face / edge / vertex
    tokens) when this tree has it; None on a tree without the module, where
    only the indexed Face.N / Edge.N / Vertex.N names resolve."""
    try:
        from catia_mcp import topology
    except Exception:
        return None
    if callable(getattr(topology, "resolve", None)) and callable(getattr(topology, "is_token", None)):
        return topology
    return None


def read_measurable_array(app: Any, measurable: Any, method: str, count: int) -> list[float]:
    """Run `measurable.<method> a` inside CATIA via SystemService.Evaluate and
    return the filled array (field-proven on V5R20 for GetCOG/GetPlane).

    Coordinates returned this way (GetCOG, GetPoint, GetPlane) are observed in
    the document's length unit (mm), unlike Area/Volume which are MKS.
    """
    return call_fill_array(app, measurable, method, count)


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


class MeasurementTools:
    """Tools for measurement and analysis in CATIA V5 and 3DEXPERIENCE."""

    def __init__(self, connection: CATIAConnection) -> None:
        self.conn = connection
        self.measure = Measurer(connection)
        self._skipped_operands: list[str] = []
        self._warnings: list[str] = []

    def reset_session_state(self) -> None:
        """Drop per-session caches (CATMeasurableType codes / enum). The
        server calls this after CATIA reconnects."""
        self.measure.reset_session_state()

    def get_tool_definitions(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "catia_measure_distance",
                "description": (
                    "Measure the minimum distance between two geometry elements. "
                    "Returns data.distance_mm (and the closest points on "
                    "3DEXPERIENCE). Elements resolve by tree name "
                    "(features, sketches, e.g. 'Pad.1', 'Sketch.2'), by "
                    "indexed topology ('Face.N' / 'Edge.N' as enumerated by "
                    "catia_list_faces / catia_list_edges on the final solid) or by "
                    "topology token. For the angle as well, use catia_measure_between."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "element1": {
                            "type": "string",
                            "description": "First element: " + _ELEMENT_DESCRIPTION,
                        },
                        "element2": {
                            "type": "string",
                            "description": "Second element (same forms)",
                        },
                    },
                    "required": ["element1", "element2"],
                    "additionalProperties": False,
                },
                "annotations": _READ_ONLY,
            },
            {
                "name": "catia_measure_between",
                "description": (
                    "Measure between two elements in one call: minimum distance "
                    "(data.distance_mm, closest points on 3DEXPERIENCE) and the angle "
                    "between them (data.angle_deg, 0..90, computed from the measured "
                    "plane normals / line directions / cylinder axes: plane-plane, "
                    "line-line, or line-to-plane). A quantity that cannot be measured "
                    "for these element types is left out and named in warnings; the "
                    "call fails with MEASUREMENT_FAILED only when neither can be read."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "element1": {
                            "type": "string",
                            "description": "First element: " + _ELEMENT_DESCRIPTION,
                        },
                        "element2": {
                            "type": "string",
                            "description": "Second element (same forms)",
                        },
                    },
                    "required": ["element1", "element2"],
                    "additionalProperties": False,
                },
                "annotations": _READ_ONLY,
            },
            {
                "name": "catia_get_inertia",
                "description": (
                    "Get inertia properties of a body of the active part (default: the "
                    "active body; body_name picks another, 'all' measures every body "
                    "with solid content and sums volume and mass): volume (mm3 and cm3), "
                    "surface area (mm2 and cm2), center of gravity (mm), mass in kg "
                    "(if a density is passed), inertia matrix (kg.m2, from the material "
                    "density defined in CATIA). All values are converted server-side "
                    "from CATIA's internal MKS measurement units. An empty body is "
                    "reported as empty (data.empty_body, naming the bodies that hold "
                    "geometry), not as zeros."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "density": {
                            "type": "number",
                            "exclusiveMinimum": 0,
                            "description": "Material density in kg/m3 (optional, for mass calculation)",
                        },
                        "body_name": _BODY_NAME_SCHEMA,
                    },
                    "additionalProperties": False,
                },
                "annotations": _READ_ONLY,
            },
            {
                "name": "catia_get_bounding_box",
                "description": (
                    "Axis-aligned bounding box of a body of the active part, in mm "
                    "(data.min / max / dimensions). data.method names the route: "
                    "'measure_extremes' (3DEXPERIENCE measure service, exact for curved "
                    "faces too; data.exact = true), 'vertices_batched' or 'vertices' (a "
                    "vertex sweep of the final shape: exact for planar-faced solids, "
                    "curved faces may extend beyond it; data.exact = null). method "
                    "'auto' (default) tries the extremes, then the sweep. Default: the "
                    "active body; body_name picks another, 'all' boxes every body with "
                    "solid content (per body and combined)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "body_name": _BODY_NAME_SCHEMA,
                        "method": {
                            "type": "string",
                            "enum": list(BOX_METHODS),
                            "default": "auto",
                            "description": (
                                "'auto', 'measure_extremes' (fails with "
                                "UNSUPPORTED_CAPABILITY when the measure service cannot "
                                "give them) or 'vertices'"
                            ),
                        },
                    },
                    "additionalProperties": False,
                },
                "annotations": _READ_ONLY,
            },
            {
                "name": "catia_get_parameters",
                "description": (
                    "List parameters of the active part (user parameters and feature "
                    "dimensions): name, value, value_string with its unit, unit, the "
                    "formula driving it when there is one, comment. Filter by name "
                    "substring and page with limit / offset; data.truncated says "
                    "whether more match."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "filter": {
                            "type": "string",
                            "description": "Case-insensitive name substring",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 2000,
                            "default": 200,
                            "description": "Maximum number of parameters returned",
                        },
                        "offset": {
                            "type": "integer",
                            "minimum": 0,
                            "default": 0,
                            "description": "Matching parameters to skip (paging)",
                        },
                        "details": {
                            "type": "boolean",
                            "default": True,
                            "description": (
                                "Read unit, driving formula and comment per parameter "
                                "(false = name and value only, faster on large parts)"
                            ),
                        },
                    },
                    "additionalProperties": False,
                },
                "annotations": _READ_ONLY,
            },
            {
                "name": "catia_set_parameter",
                "description": (
                    "Set one parameter of the active part, update the part and verify. "
                    "A number without 'unit' is in the model unit (mm for lengths, deg "
                    "for angles); with 'unit' ('mm', 'cm', 'm', 'in', 'deg', 'rad', ...) "
                    "the value is valuated with that unit. Strings and booleans set "
                    "string / boolean parameters. The value is read back; data holds "
                    "old_value / new_value. A formula-driven parameter is refused "
                    "(PARAMETER_DRIVEN). If the part does not update with the new value, "
                    "the old value is restored and the call fails with UPDATE_FAILED."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": (
                                "Parameter name or path from catia_get_parameters (e.g. "
                                "'Thickness' or 'Part1\\\\PartBody\\\\Pad.1\\\\FirstLimit\\\\Length'); "
                                "a unique trailing part of the path is accepted"
                            ),
                        },
                        "value": {
                            "type": ["number", "string", "boolean"],
                            "description": "New value",
                        },
                        "unit": {
                            "type": "string",
                            "description": "Unit of a numeric value (default: model unit, mm / deg)",
                        },
                        "update": {
                            "type": "boolean",
                            "default": True,
                            "description": (
                                "Update the part after the change (default). false "
                                "leaves the part not updated: call catia_update_part"
                            ),
                        },
                    },
                    "required": ["name", "value"],
                    "additionalProperties": False,
                },
                "annotations": _EDIT,
            },
            {
                "name": "catia_set_parameters",
                "description": (
                    "Set several parameters of the active part with ONE update "
                    "(all or nothing). Every name is resolved and checked before "
                    "anything changes; if a value is refused or the part does not "
                    "update, every parameter is restored and the call fails "
                    "(UPDATE_FAILED). Same value / unit rules as catia_set_parameter."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "parameters": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 200,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string", "description": "Parameter name or path"},
                                    "value": {
                                        "type": ["number", "string", "boolean"],
                                        "description": "New value",
                                    },
                                    "unit": {"type": "string", "description": "Unit of a numeric value"},
                                },
                                "required": ["name", "value"],
                                "additionalProperties": False,
                            },
                            "description": "Edits, applied in order",
                        },
                    },
                    "required": ["parameters"],
                    "additionalProperties": False,
                },
                "annotations": _EDIT,
            },
            {
                "name": "catia_delete_parameter",
                "description": (
                    "Delete a user parameter of the active part by name, then update "
                    "the part. Feature dimensions cannot be deleted (CATIA refuses). "
                    "If the part no longer updates (a formula used the parameter), "
                    "the call fails with UPDATE_FAILED and the parameter stays deleted."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "Parameter name or path from catia_get_parameters",
                        },
                    },
                    "required": ["name"],
                    "additionalProperties": False,
                },
                "annotations": _DESTRUCTIVE,
            },
            {
                "name": "catia_update_part",
                "description": (
                    "Force update/rebuild of the active part. Recalculates all features. "
                    "Fails with UPDATE_FAILED when CATIA reports an update error."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                "annotations": _EDIT,
            },
            {
                "name": "catia_measure_element",
                "description": (
                    "Measure one element: volume, area, perimeter, length, radius, "
                    "center of gravity, point coordinates and orientation (plane "
                    "normal, line direction or cylinder axis), whichever apply. "
                    "Elements resolve by tree name ('Pad.1', 'Sketch.2', GSD names), "
                    "indexed topology ('Face.N' / 'Edge.N' / 'Vertex.N') or topology "
                    "token. Values in mm, mm2, mm3; data.units_note states which "
                    "conversions are field-verified."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "element": {
                            "type": "string",
                            "description": "Element to measure: " + _ELEMENT_DESCRIPTION,
                        },
                    },
                    "required": ["element"],
                    "additionalProperties": False,
                },
                "annotations": _READ_ONLY,
            },
        ]

    def execute(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self._warnings = []
        match tool_name:
            case "catia_measure_distance":
                return self._measure_distance(arguments["element1"], arguments["element2"])
            case "catia_measure_between":
                return self._measure_between(arguments["element1"], arguments["element2"])
            case "catia_get_inertia":
                return self._get_inertia(arguments.get("density"), arguments.get("body_name"))
            case "catia_get_bounding_box":
                return self._get_bounding_box(
                    arguments.get("body_name"), arguments.get("method", "auto")
                )
            case "catia_get_parameters":
                return self._get_parameters(
                    arguments.get("filter"),
                    limit=arguments.get("limit", 200),
                    offset=arguments.get("offset", 0),
                    details=bool(arguments.get("details", True)),
                )
            case "catia_set_parameter":
                return self._set_parameters(
                    "catia_set_parameter",
                    [arguments],
                    update=bool(arguments.get("update", True)),
                )
            case "catia_set_parameters":
                return self._set_parameters(
                    "catia_set_parameters", list(arguments["parameters"]), update=True
                )
            case "catia_delete_parameter":
                return self._delete_parameter(arguments["name"])
            case "catia_update_part":
                return self._update_part()
            case "catia_measure_element":
                return self._measure_element(arguments["element"])
            case _:
                raise ValueError(f"Unknown measurement tool: {tool_name}")

    def _ok(
        self,
        tool: str,
        message: str,
        data: dict[str, Any],
        *,
        modified: bool | None = False,
        warnings: list[str] | None = None,
    ) -> dict[str, Any]:
        return operation_result(
            tool=tool,
            ok=True,
            code="OK",
            message=message,
            data=data,
            modified=modified,
            warnings=[*self._warnings, *(warnings or [])],
        )

    # ── Element resolution ──

    def _resolve_reference(self, part: Any, name: str) -> Any:
        """Resolve an element name to a CATIA Reference.

        Order: a topology token or indexed name (Face.N / Edge.N /
        Vertex.N over the body's final shape, matching catia_list_faces /
        catia_list_edges) through catia_mcp.topology when present, else the
        indexed name through the selection search here; then a tree name
        through a Name= search (field path), then the deterministic tree
        lookup of geometrical sets and sketches when the search finds
        nothing. Topology references come from the selection's Reference
        property: CreateReferenceFromObject rejects HSO-resolved topology
        cells (field-verified E_INVALIDARG on V5R20).
        """
        if not isinstance(name, str) or not name.strip():
            raise InvalidArgument("An element name is required.")
        topo = re.match(r"^(Face|Edge|Vertex)\.(\d+)$", name)
        topology = _topology_module()
        if topology is not None and (topo or topology.is_token(name)):
            # Tokens and indexed names share one resolver, which rejects a
            # token or index listed before the solid changed
            # (STALE_TOPOLOGY_TOKEN) instead of silently rebinding it.
            resolved = topology.resolve(self.conn, part, name, measurer=self.measure)
            for warning in getattr(resolved, "warnings", None) or []:
                if warning not in self._warnings:
                    self._warnings.append(warning)
            return resolved.ref
        sel = self.conn.hso
        try:
            if topo:
                kind, idx = topo.group(1), int(topo.group(2))
                body = self.conn.get_active_part_body()
                if body.Shapes.Count == 0:
                    raise ObjectNotFound(
                        f"Cannot resolve '{name}': the active body has no "
                        "solid shape to enumerate topology from."
                    )
                count = search_final_topology(sel, body, kind, is_3dx=self.conn.is_3dx)
                if idx < 1 or idx > count:
                    raise ObjectNotFound(
                        f"'{name}' is out of range: the final shape exposes "
                        f"{count} {kind.lower()}(s). Use catia_list_faces / "
                        "catia_list_edges to enumerate valid indices."
                    )
                return sel.Item(idx).Reference

            if "," in name:
                raise InvalidArgument(
                    f"'{name}' is not a valid element name (a comma cannot be searched)."
                )
            hits = 0
            try:
                sel.Clear()
                sel.Search(f"Name={name},all")
                hits = int(sel.Count)
            except CATIAToolError:
                raise
            except Exception:
                hits = 0
            if hits:
                if hits > 1:
                    self._warnings.append(
                        f"{hits} objects are named '{name}'; the first search hit was "
                        "measured. Rename one, or address the geometry as Face.N / Edge.N."
                    )
                obj = sel.Item(1).Value
                return part.CreateReferenceFromObject(obj)
            try:
                return part.CreateReferenceFromObject(find_element(part, name))
            except ObjectNotFound:
                raise ObjectNotFound(
                    f"Element '{name}' not found by tree name. Use feature "
                    "or sketch names (e.g. 'Pad.1'), or the indexed topology "
                    "form Face.N / Edge.N from catia_list_faces / "
                    "catia_list_edges."
                ) from None
        finally:
            try:
                sel.Clear()
            except Exception:
                pass

    # ── Distance and angle ──

    def _measure_distance(self, elem1_name: str, elem2_name: str) -> dict[str, Any]:
        self.conn.ensure_connected()
        part = self.conn.get_active_part()

        ref1 = self._resolve_reference(part, elem1_name)
        ref2 = self._resolve_reference(part, elem2_name)

        measured = self.measure.min_distance(ref1, ref2)
        data: dict[str, Any] = {
            "element1": elem1_name,
            "element2": elem2_name,
            "distance_mm": round(float(measured["distance_mm"]), 6),
        }
        points = ""
        if "point1_mm" in measured:
            data["point1_mm"] = [round(float(v), 6) for v in measured["point1_mm"]]
            data["point2_mm"] = [round(float(v), 6) for v in measured["point2_mm"]]
            p1 = ", ".join(f"{v:g}" for v in measured["point1_mm"])
            p2 = ", ".join(f"{v:g}" for v in measured["point2_mm"])
            points = f"; closest points ({p1}) and ({p2}) mm"
        note = ""
        if self.conn.is_3dx:
            data["units_note"] = UNIT_NOTE_3DX
            note = f" ({UNIT_NOTE_3DX})"
        else:
            data["units_note"] = (
                "V5 minimum distance converted from MKS (m) like the field-confirmed "
                "area and volume; not field-verified itself"
            )
        return self._ok(
            "catia_measure_distance",
            f"Minimum distance between '{elem1_name}' and '{elem2_name}': "
            f"{measured['distance_mm']:.4f} mm{points}{note}",
            data,
        )

    def _measure_between(self, elem1_name: str, elem2_name: str) -> dict[str, Any]:
        self.conn.ensure_connected()
        part = self.conn.get_active_part()
        ref1 = self._resolve_reference(part, elem1_name)
        ref2 = self._resolve_reference(part, elem2_name)
        data: dict[str, Any] = {"element1": elem1_name, "element2": elem2_name}
        warnings: list[str] = []
        parts: list[str] = []
        try:
            measured = self.measure.min_distance(ref1, ref2)
            data["distance_mm"] = round(float(measured["distance_mm"]), 6)
            parts.append(f"distance {data['distance_mm']:.4f} mm")
            if "point1_mm" in measured:
                data["point1_mm"] = [round(float(v), 6) for v in measured["point1_mm"]]
                data["point2_mm"] = [round(float(v), 6) for v in measured["point2_mm"]]
        except Exception as e:
            warnings.append(f"Minimum distance not measured: {e}")
        try:
            angle = self.measure.angle_between(ref1, ref2)
            data["angle_deg"] = round(angle["angle_deg"], 6)
            data["angle_between"] = angle["between"]
            data["angle_basis"] = angle["basis"]
            parts.append(f"angle {data['angle_deg']:.4f} deg")
        except Exception as e:
            warnings.append(
                f"Angle not measured (needs planar faces, straight edges / lines or "
                f"cylinders): {e}"
            )
            if not self.conn.is_3dx:
                try:
                    data["angle_native_raw"] = self.measure.native_angle_v5(ref1, ref2)
                    data["angle_native_raw_unit"] = (
                        "unverified: Measurable.GetAngleBetween as returned by CATIA "
                        "(degrees or radians)"
                    )
                except Exception:
                    pass
        if "distance_mm" not in data and "angle_deg" not in data:
            raise CATIAToolError(
                f"Neither the distance nor the angle between '{elem1_name}' and "
                f"'{elem2_name}' could be measured: " + " ".join(warnings),
                code="MEASUREMENT_FAILED",
                modified=False,
            )
        data["units_note"] = UNIT_NOTE_3DX if self.conn.is_3dx else (
            "V5 minimum distance converted from MKS (m); not field-verified"
        )
        return self._ok(
            "catia_measure_between",
            f"Between '{elem1_name}' and '{elem2_name}': " + ", ".join(parts),
            data,
            warnings=warnings,
        )

    def _bodies(self, part: Any, body_name: str | None) -> tuple[list[Any], str | None]:
        """Bodies to measure and, for the default single body, an empty-body
        hint. 'all' = every top-level body with solid features."""
        self._skipped_operands = []
        if _is_all(body_name):
            bodies = bodies_with_solid(part)
            if not bodies:
                raise ObjectNotFound("No body of the active part holds solid features.")
            # A body consumed by a boolean (Add / Remove / Intersect ...) is
            # already part of its target body's result: summing it again
            # would double-count. Body.InBooleanOperation is V5 API;
            # UNVERIFIED on R428 (unreadable = kept).
            operands = [b for b in bodies if safe_get(b, "InBooleanOperation", False) is True]
            kept = [b for b in bodies if b not in operands] or bodies
            self._skipped_operands = [com_name(b) for b in operands if b not in kept]
            return kept, None
        if body_name:
            body = body_by_name(part, body_name)
        else:
            body = self.conn.get_active_part_body()
        return [body], empty_body_hint(part, body)

    def _get_inertia(
        self, density: float | None = None, body_name: str | None = None
    ) -> dict[str, Any]:
        self.conn.ensure_connected()
        part = self.conn.get_active_part()
        if density is not None and (not isinstance(density, (int, float)) or density <= 0):
            raise InvalidArgument("density must be a positive number (kg/m3).")
        bodies, hint = self._bodies(part, body_name)
        if hint:
            # Field report 2026-11-03: an empty main body beside the real
            # geometry read as zeros. Say so instead of measuring nothing.
            return self._ok(
                "catia_get_inertia",
                f"Body '{com_name(bodies[0])}' is empty; nothing measured.",
                {"body": com_name(bodies[0]), "empty_body": True, "hint": hint},
                warnings=[hint],
            )
        if len(bodies) == 1 and not _is_all(body_name):
            result = {"body": com_name(bodies[0])}
            # An explicitly named body is never silently replaced by the
            # whole part; the default body keeps the earlier fallback.
            result.update(
                self._inertia_one(part, bodies[0], density, whole_part_fallback=not body_name)
            )
            if self.conn.is_3dx:
                result["units_note"] = UNIT_NOTE_3DX
            return self._ok("catia_get_inertia", self._inertia_text(result), result)

        per_body = []
        for body in bodies:
            entry = {"body": com_name(body)}
            entry.update(self._inertia_one(part, body, density, whole_part_fallback=False))
            per_body.append(entry)
        result = {"bodies": per_body, "total": self._totals(per_body, density)}
        if self._skipped_operands:
            result["skipped_boolean_operands"] = self._skipped_operands
        if self.conn.is_3dx:
            result["units_note"] = UNIT_NOTE_3DX
        return self._ok(
            "catia_get_inertia",
            f"{len(per_body)} bodies measured; " + self._inertia_text(result["total"]),
            result,
        )

    @staticmethod
    def _inertia_text(values: dict[str, Any]) -> str:
        parts = []
        for key, unit in (("volume_mm3", "mm3"), ("area_mm2", "mm2"), ("mass_kg", "kg")):
            if _number(values.get(key)):
                parts.append(f"{key.rsplit('_', 1)[0]} {values[key]:g} {unit}")
        body = values.get("body")
        prefix = f"Body '{body}': " if body else ""
        return prefix + (", ".join(parts) if parts else "no scalar measure available")

    @staticmethod
    def _totals(per_body: list[dict[str, Any]], density: float | None) -> dict[str, Any]:
        """Sums over bodies; a total is given only when every body measured."""
        total: dict[str, Any] = {"body_count": len(per_body)}
        volumes = [b.get("volume_mm3") for b in per_body]
        if all(isinstance(v, (int, float)) for v in volumes):
            volume = sum(volumes)
            total["volume_mm3"] = round(volume, 4)
            total["volume_cm3"] = round(volume / 1000.0, 4)
            if density:
                mass = density * volume / M3_TO_MM3
                total["mass_kg"] = round(mass, 6)
                total["mass_g"] = round(mass * 1000, 3)
                total["density_kg_m3"] = density
            cogs = [b.get("center_of_gravity_mm") for b in per_body]
            if volume > 0 and all(isinstance(c, dict) for c in cogs):
                total["center_of_gravity_mm"] = {
                    axis: round(sum(c[axis] * v for c, v in zip(cogs, volumes)) / volume, 4)
                    for axis in ("x", "y", "z")
                }
                total["center_of_gravity_basis"] = "volume-weighted (uniform density assumed)"
        else:
            total["volume_mm3"] = "incomplete: not every body could be measured"
        masses = [b.get("mass_from_material_kg") for b in per_body]
        if all(isinstance(m, (int, float)) for m in masses):
            total["mass_from_material_kg"] = round(sum(masses), 6)
        return total

    def _inertia_one(
        self, part: Any, body: Any, density: float | None, *, whole_part_fallback: bool
    ) -> dict[str, Any]:
        result: dict[str, Any] = {}
        volume_m3: float | None = None

        try:
            self.measure.last_volume_source = None
            volume_mm3 = self.measure.volume_mm3(part, body)
            volume_m3 = volume_mm3 / _M3_TO_MM3
            result["volume_mm3"] = round(volume_mm3, 4)
            result["volume_cm3"] = round(volume_m3 * 1e6, 4)
            if self.measure.last_volume_source:
                result["volume_source"] = self.measure.last_volume_source
        except Exception as e:
            result["volume_mm3"] = f"unavailable: {e}"

        try:
            area_mm2 = self.measure.area_mm2(part, body)
            result["area_mm2"] = round(area_mm2, 4)
            result["area_cm2"] = round(area_mm2 / 100.0, 4)
        except Exception as e:
            result["area_mm2"] = f"unavailable: {e}"

        cog: list[float] | None = None
        try:
            # GetCOG coordinates come back in the document's length unit
            # (mm), not MKS: field-observed on V5R20 for GetPlane/GetCOG.
            cog = self.measure.cog_mm(part, body)
            result["center_of_gravity_mm"] = {
                "x": round(cog[0], 4),
                "y": round(cog[1], 4),
                "z": round(cog[2], 4),
            }
        except Exception as e:
            result["center_of_gravity_mm"] = f"unavailable: {e}"

        if density and volume_m3 is not None:
            mass_kg = density * volume_m3
            result["mass_kg"] = round(mass_kg, 6)
            result["mass_g"] = round(mass_kg * 1000, 3)
            result["density_kg_m3"] = density

        try:
            # Inertia data lives on the inertia object (V5 SPAWorkbench
            # Inertias, 3DEXPERIENCE InertiaService), not on Measurable.
            if whole_part_fallback:
                inertia = self.measure.inertia(part, body)
            else:
                inertia = self.measure.inertia(part, body, whole_part_fallback=False)
            result["mass_from_material_kg"] = round(inertia["mass_kg"], 6)
            target = inertia.get("target")
            if target and target != "body":
                result["inertia_target"] = (
                    f"{target} (InertiaService refused the body itself: mass and "
                    "matrix are for the whole part, not this body)"
                )
            matrix = inertia.get("matrix")
            if matrix:
                # 6 significant figures: moments of a 100 mm part are ~1e-4
                # kg.m2, which 4 fixed decimals rounded to 0.0008 / 0.0.
                values = [significant(v) for v in matrix]
                result["inertia_matrix_kg_m2"] = [values[0:3], values[3:6], values[6:9]]
            else:
                result["inertia_matrix_kg_m2"] = f"unavailable: {inertia.get('matrix_error')}"
        except Exception as e:
            inertia = {}
            result["inertia_matrix_kg_m2"] = f"unavailable: {e}"
        if "cog_raw" in inertia:
            # Separate from the matrix block so a malformed COG cannot replace
            # an already computed matrix with "unavailable".
            try:
                inertia_cog, unit_basis = inertia_cog_to_mm(inertia["cog_raw"], cog)
                result["inertia_cog_mm"] = {
                    "x": round(inertia_cog[0], 4),
                    "y": round(inertia_cog[1], 4),
                    "z": round(inertia_cog[2], 4),
                }
                result["inertia_cog_unit_basis"] = unit_basis
            except Exception as e:
                result["inertia_cog_mm"] = f"unavailable: {e}"
            else:
                if cog is None and inertia.get("target", "body") == "body":
                    # The measurable COG failed: report the inertia COG in
                    # its place, labelled with where it came from.
                    result["center_of_gravity_measurable_error"] = result["center_of_gravity_mm"]
                    result["center_of_gravity_mm"] = dict(result["inertia_cog_mm"])
                    result["center_of_gravity_source"] = "InertiaService (" + unit_basis + ")"
        return result

    def _get_bounding_box(
        self, body_name: str | None = None, method: str = "auto"
    ) -> dict[str, Any]:
        # Measurable has no bounding-box method in any V5 release. On
        # 3DEXPERIENCE the box is read from the measure service (axis-aligned
        # extremes); otherwise, and as fallback, from the final shape's
        # vertices (exact for planar-faced solids; curved faces can extend
        # past their vertices, which the output states explicitly).
        if method not in BOX_METHODS:
            raise InvalidArgument(f"method must be one of {', '.join(BOX_METHODS)}.")
        self.conn.ensure_connected()
        part = self.conn.get_active_part()
        bodies, hint = self._bodies(part, body_name)
        if hint:
            raise ObjectNotFound(hint)
        if not body_has_solid(bodies[0]):
            raise ObjectNotFound(
                f"Body '{com_name(bodies[0])}' has no solid shape yet; no bounding box."
            )
        boxes = []
        for body in bodies:
            box = body_box(
                self.measure, self.conn.hso, part, body, is_3dx=self.conn.is_3dx, method=method
            )
            boxes.append((com_name(body), box))

        def shaped(box: dict[str, Any]) -> dict[str, Any]:
            dims = box_dims(box)
            return {
                "min": {k: round(v, 4) for k, v in zip("xyz", box["min"])},
                "max": {k: round(v, 4) for k, v in zip("xyz", box["max"])},
                "dimensions": {
                    "length_x": round(dims[0], 4),
                    "length_y": round(dims[1], 4),
                    "length_z": round(dims[2], 4),
                },
            }

        methods = sorted({b["method"] for _, b in boxes})
        exact = all(b.get("exact") is True for _, b in boxes)
        vertices = sum(b["vertices"] for _, b in boxes)
        truncated = any(b["truncated"] for _, b in boxes)
        if exact:
            note = (
                "axis-aligned extremes from the measure service (minimum distance to the "
                "origin planes placed outside the body); exact for curved faces too"
            )
        else:
            note = (
                f"vertex sweep over {vertices} vertices of the final shape; "
                "exact for planar-faced solids, curved faces may extend "
                "beyond these bounds"
                + (" (vertex count capped)" if truncated else "")
            )
        common = {
            "units": "mm",
            "method": methods[0] if len(methods) == 1 else "mixed",
            "exact": True if exact else None,
            "method_note": note,
        }
        reasons = [b["fallback_reason"] for _, b in boxes if b.get("fallback_reason")]
        if reasons:
            common["measure_extremes_unavailable"] = reasons[0]
        if truncated:
            self._warnings.append("The vertex sweep was capped; the box may be too small.")
        if len(boxes) == 1 and not _is_all(body_name):
            result = shaped(boxes[0][1])
            result["body"] = boxes[0][0]
            result.update(common)
            dims = result["dimensions"]
            return self._ok(
                "catia_get_bounding_box",
                f"Bounding box of '{result['body']}': {dims['length_x']:g} x "
                f"{dims['length_y']:g} x {dims['length_z']:g} mm ({result['method']})",
                result,
            )
        union = {
            "min": [min(b["min"][i] for _, b in boxes) for i in range(3)],
            "max": [max(b["max"][i] for _, b in boxes) for i in range(3)],
        }
        result = shaped(union)
        result["bodies"] = [
            {"body": name, **shaped(box), "method": box["method"]} for name, box in boxes
        ]
        if self._skipped_operands:
            result["skipped_boolean_operands"] = self._skipped_operands
        result.update(common)
        dims = result["dimensions"]
        return self._ok(
            "catia_get_bounding_box",
            f"Bounding box of {len(boxes)} bodies: {dims['length_x']:g} x "
            f"{dims['length_y']:g} x {dims['length_z']:g} mm ({result['method']})",
            result,
        )

    # ── One element ──

    @staticmethod
    def _radius_mm(raw: float, length_mm: float | None) -> tuple[float, str]:
        """Radius in mm from a raw 3DEXPERIENCE value.

        Confirmed live on R428 SP6 (2026-11-10): the cylinder measurable
        returned 4 for a 4 mm pocket wall, i.e. mm, as the curve length
        does; release 0.4.0 multiplied both by 1000. A full circle's edge
        length (already converted to mm) still decides when it is there,
        which keeps the radius in step with the length whatever the
        release; otherwise the live-confirmed mm is used and the basis says
        that nothing on this element cross-checked it."""
        if length_mm:
            for scale, unit in ((RAW_LENGTH_TO_MM_3DX, "mm"), (M_TO_MM, "m")):
                circumference = 2 * math.pi * raw * scale
                if abs(circumference - length_mm) <= 0.01 * length_mm:
                    return raw * scale, f"raw {unit}; agrees with the edge length (full circle)"
        return raw * RAW_LENGTH_TO_MM_3DX, (
            "raw read as mm (confirmed live on R428 SP6, 2026-11-10); not cross-checked "
            "on this element (no full-circle length)"
        )

    def _measure_element_3dx(self, ref: Any, result: dict[str, Any]) -> None:
        names = {
            "volume": ("GetVolume", "Volume"),
            "surface": ("GetArea", "Area"),
            "curve": ("GetLength", "Length"),
        }
        measurables: dict[str, Any] = {}
        for kind, label, scale in (
            ("volume", "volume_mm3", M3_TO_MM3),
            ("surface", "area_mm2", M2_TO_MM2),
            # Raw mm, not metres: confirmed live on R428 SP6 (2026-11-10),
            # where GetLength gave 60 / 100 / 40 for the block's edges.
            ("curve", "length_mm", RAW_LENGTH_TO_MM_3DX),
        ):
            try:
                measurable = self.measure.measurable_3dx(ref, kind)
                result[label] = round(self.measure.scalar(measurable, names[kind]) * scale, 4)
                measurables[kind] = measurable
            except Exception:
                continue
        # Perimeter and centre of gravity: members of the surface / volume
        # measurables (GetPerimeter, GetCOfG). Confirmed live on R428 SP6
        # (2026-11-10) for planar faces: the perimeter is raw mm (320 for
        # the 100 x 60 face; 0.4.0 reported 320000). The raw value is kept
        # for _measure_element, which converts it once it knows whether the
        # face is planar (then the area cross-checks the unit).
        surface = measurables.get("surface")
        if surface is not None:
            try:
                perimeter = self.measure.scalar(surface, ("GetPerimeter", "Perimeter"))
                if math.isfinite(perimeter) and perimeter > 0:
                    result[_RAW_PERIMETER] = perimeter
            except Exception:
                pass
        for kind in ("volume", "surface", "curve"):
            measurable = measurables.get(kind)
            if measurable is None or "center_of_gravity_mm" in result:
                continue
            for method in ("GetCOfG", "GetCOG"):
                try:
                    cog = self.measure._triple(measurable, method)
                except Exception:
                    continue
                if all(math.isfinite(v) for v in cog):
                    result["center_of_gravity_mm"] = [round(v, 4) for v in cog]
                    result["center_of_gravity_source"] = f"{kind} measurable"
                    break
        for kind in ("circle", "cylinder", "sphere"):
            try:
                measurable = self.measure.measurable_3dx(ref, kind, strict=True)
                raw = self.measure.scalar(measurable, ("GetRadius", "Radius"))
            except Exception:
                continue
            if not math.isfinite(raw) or raw <= 0:
                continue
            radius, basis = self._radius_mm(raw, result.get("length_mm"))
            result["radius_mm"] = round(radius, 4)
            result["radius_source"] = f"{kind} measurable"
            result["radius_unit_basis"] = basis
            break
        try:
            result["point_mm"] = [round(v, 4) for v in self.measure.point_mm(ref)]
        except Exception:
            pass
        result["units_note"] = UNIT_NOTE_3DX

    def _measure_element_v5(self, ref: Any, result: dict[str, Any]) -> None:
        measurable = self.measure.v5_measurable(ref)
        for attr, label, scale in (
            ("Volume", "volume_mm3", M3_TO_MM3),
            ("Area", "area_mm2", M2_TO_MM2),
            ("Length", "length_mm", M_TO_MM),
            ("Radius", "radius_mm", M_TO_MM),
            ("Perimeter", "perimeter_mm", M_TO_MM),
        ):
            try:
                value = float(getattr(measurable, attr))
            except Exception:
                continue
            result[label] = round(value * scale, 4)
        for method, label in (("GetCOG", "center_of_gravity_mm"), ("GetPoint", "point_mm")):
            try:
                values = call_fill_array(self.conn.app, measurable, method, 3)
                result[label] = [round(v, 4) for v in values]
            except Exception:
                continue
        if any(k in result for k in ("length_mm", "radius_mm", "perimeter_mm")):
            result["units_note"] = (
                "length, radius and perimeter converted from MKS (m) like the "
                "field-confirmed area and volume; not field-verified themselves"
            )

    def _measure_element(self, name: str) -> dict[str, Any]:
        self.conn.ensure_connected()
        part = self.conn.get_active_part()
        ref = self._resolve_reference(part, name)
        result: dict[str, Any] = {"element": name}
        if self.conn.is_3dx:
            self._measure_element_3dx(ref, result)
        else:
            self._measure_element_v5(ref, result)
        try:
            orientation = self.measure.orientation(ref)
            result["orientation"] = {
                key: ([round(v, 6) for v in value] if isinstance(value, list) else value)
                for key, value in orientation.items()
            }
        except Exception:
            pass
        raw_perimeter = result.pop(_RAW_PERIMETER, None)
        if raw_perimeter is not None:
            planar = (result.get("orientation") or {}).get("kind") == "plane"
            if planar:
                scale, basis = perimeter_scale(
                    raw_perimeter, result.get("area_mm2"), RAW_LENGTH_TO_MM_3DX
                )
            else:
                scale, basis = RAW_LENGTH_TO_MM_3DX, (
                    "raw read as mm (confirmed live on R428 SP6, 2026-11-10); not "
                    "cross-checked (only a planar face's area bounds its perimeter)"
                )
            result["perimeter_mm"] = round(raw_perimeter * scale, 4)
            result["perimeter_unit_basis"] = basis
            if scale != RAW_LENGTH_TO_MM_3DX:
                self._warnings.append(
                    "The raw perimeter is in metres on this installation, not the mm "
                    "confirmed on R428 SP6: it was converted by cross-checking the face area. "
                    "length_mm and radius_mm of single elements are NOT cross-checked and may "
                    "be 1000 times too small here."
                )
        if not set(result) - {"element", "units_note"}:
            raise CATIAToolError(
                f"No measure applies to '{name}' through the automation API (tried "
                "volume, area, length, radius, point, orientation).",
                code="MEASUREMENT_FAILED",
                modified=False,
            )
        measured = sorted(
            k for k in result if k.endswith(("_mm", "_mm2", "_mm3")) or k == "orientation"
        )
        return self._ok(
            "catia_measure_element", f"Measured '{name}': {', '.join(measured)}", result
        )

    # ── Parameters ──

    @staticmethod
    def _value_string(param: Any) -> str | None:
        try:
            text = param.ValueAsString()
        except Exception:
            return None
        return None if text is None else str(text)

    @staticmethod
    def _plain(value: Any) -> Any:
        """A JSON-safe parameter value."""
        if isinstance(value, (bool, int, str)) or value is None:
            return value
        if isinstance(value, float):
            return value if math.isfinite(value) else str(value)
        return str(value)

    def _describe_parameter(self, param: Any, *, details: bool) -> dict[str, Any]:
        info: dict[str, Any] = {"name": str(param.Name)}
        try:
            info["value"] = self._plain(param.Value)
        except Exception:
            info["value"] = None
            info["value_error"] = "the value is not readable through automation"
        if not details:
            return info
        text = self._value_string(param)
        if text is not None:
            info["value_string"] = text
            match = _VALUE_STRING.match(text)
            if match and match.group(1) and _number(info["value"]):
                info["unit"] = match.group(1).strip()
        relation = safe_get(param, "OptionalRelation")
        if relation is not None:
            info["driven_by"] = com_name(relation, "relation")
            body = safe_get(relation, "Value")
            if body not in (None, ""):
                info["formula"] = str(body)
        comment = safe_get(param, "Comment")
        if comment not in (None, ""):
            info["comment"] = str(comment)
        if safe_get(param, "ReadOnly") is True:
            info["read_only"] = True
        return info

    def _get_parameters(
        self,
        name_filter: str | None = None,
        *,
        limit: int = 200,
        offset: int = 0,
        details: bool = True,
    ) -> dict[str, Any]:
        self.conn.ensure_connected()
        part = self.conn.get_active_part()
        params = part.Parameters
        total = int(params.Count)
        needle = (name_filter or "").lower()

        rows: list[dict[str, Any]] = []
        if not needle:
            # Without a filter the page is read by index: no name scan.
            matching = total
            for i in range(offset + 1, min(total, offset + limit) + 1):
                rows.append(self._describe_parameter(params.Item(i), details=details))
        else:
            matching = 0
            for i in range(1, total + 1):
                param = params.Item(i)
                if needle not in str(param.Name).lower():
                    continue
                matching += 1
                if matching <= offset or len(rows) >= limit:
                    continue
                rows.append(self._describe_parameter(param, details=details))
        data = {
            "parameters": rows,
            "count": len(rows),
            "total_matching": matching,
            "total_in_part": total,
            "offset": offset,
            "truncated": offset + len(rows) < matching,
            "units_note": "value is in the model unit (mm, deg); value_string carries the unit",
        }
        if name_filter:
            data["filter"] = name_filter
        suffix = f" matching '{name_filter}'" if name_filter else ""
        if not rows:
            message = f"No parameters found{suffix}"
        else:
            message = f"{len(rows)} of {matching} parameter(s){suffix}"
        return self._ok("catia_get_parameters", message, data)

    def _find_parameter(self, params: Any, name: str) -> Any:
        """The parameter named `name`: exact name or path, else the single
        parameter whose path ends with it."""
        if not isinstance(name, str) or not name.strip():
            raise InvalidArgument("A parameter name is required.")
        try:
            found = params.Item(name)
            if found is not None:
                return found
        except Exception:
            pass
        wanted = name.lower()
        tail = "\\" + wanted
        matches = []
        for i in range(1, int(params.Count) + 1):
            param = params.Item(i)
            full = str(param.Name).lower()
            if full == wanted or full.endswith(tail):
                matches.append(param)
        if not matches:
            raise ObjectNotFound(
                f"No parameter '{name}' on the active part. Use catia_get_parameters "
                "(with a filter) to find the exact name or path."
            )
        if len(matches) > 1:
            names = ", ".join(repr(str(m.Name)) for m in matches[:5])
            raise AmbiguousTarget(
                f"'{name}' matches {len(matches)} parameters ({names}"
                f"{', ...' if len(matches) > 5 else ''}). Pass the full path."
            )
        return matches[0]

    @staticmethod
    def _check_edit(index: int, edit: dict[str, Any]) -> None:
        value, unit = edit.get("value"), edit.get("unit")
        where = f"parameters[{index}]"
        if not (_number(value) or isinstance(value, (str, bool))):
            raise InvalidArgument(f"{where}: value must be a number, a string or a boolean.")
        if _number(value) and not math.isfinite(float(value)):
            raise InvalidArgument(f"{where}: value must be finite.")
        if unit is not None:
            if not _number(value):
                raise InvalidArgument(f"{where}: 'unit' applies to numeric values only.")
            if not isinstance(unit, str) or not _UNIT_INPUT.match(unit):
                raise InvalidArgument(f"{where}: '{unit}' is not a unit symbol (e.g. 'mm', 'deg').")

    @staticmethod
    def _apply(param: Any, value: Any, unit: str | None) -> None:
        if isinstance(value, bool):
            param.Value = value
        elif _number(value) and unit:
            param.ValuateFromString(f"{float(value)!r}{unit}")
        elif _number(value):
            param.Value = value
        else:
            try:
                param.Value = value
            except Exception:
                # A dimension given as text with its unit ("20mm").
                param.ValuateFromString(value)

    @staticmethod
    def _applied(expected: Any, unit: str | None, actual: Any) -> bool | None:
        """True / False when the read-back can be compared, None when it
        cannot (text valuation, unknown unit)."""
        if isinstance(expected, bool):
            return bool(actual) is expected if isinstance(actual, (bool, int)) else None
        if _number(expected):
            if not _number(actual):
                return None
            if unit:
                factor = _TO_MODEL_UNIT.get(unit.lower())
                if factor is None:
                    return None
                expected = float(expected) * factor
            tolerance = max(1e-6, 1e-9 * abs(float(expected)))
            return abs(float(actual) - float(expected)) <= tolerance
        if isinstance(actual, str):
            return actual == expected
        return None

    def _restore(self, part: Any, applied: list[dict[str, Any]], *, update: bool) -> bool:
        """Put the old values back (reverse order) and update. True when
        every value was restored and the part updated."""
        clean = True
        for entry in reversed(applied):
            param = entry["param"]
            try:
                param.Value = entry["old_value"]
            except Exception:
                try:
                    param.ValuateFromString(entry["old_value_string"])
                except Exception:
                    clean = False
        if update:
            try:
                part.Update()
            except Exception:
                clean = False
        return clean

    def _set_parameters(
        self, tool: str, edits: list[dict[str, Any]], *, update: bool
    ) -> dict[str, Any]:
        self.conn.ensure_connected()
        part = self.conn.get_active_part()
        params = part.Parameters

        # 1. Validate and resolve everything before the first change.
        plan: list[dict[str, Any]] = []
        seen: set[str] = set()
        for index, edit in enumerate(edits):
            self._check_edit(index, edit)
            param = self._find_parameter(params, edit["name"])
            full_name = str(param.Name)
            if full_name in seen:
                raise InvalidArgument(f"Parameter '{full_name}' is listed more than once.")
            seen.add(full_name)
            relation = safe_get(param, "OptionalRelation")
            if relation is not None:
                raise CATIAToolError(
                    f"Parameter '{full_name}' is driven by the relation "
                    f"'{com_name(relation, 'relation')}'; its value cannot be set. Change "
                    "the formula (catia_set_formula) or delete it (catia_delete_relation).",
                    code="PARAMETER_DRIVEN",
                    modified=False,
                )
            try:
                old_value = param.Value
            except Exception as e:
                raise CATIAToolError(
                    f"Parameter '{full_name}' has no readable value: {e}", modified=False
                ) from e
            plan.append(
                {
                    "param": param,
                    "name": full_name,
                    "value": edit["value"],
                    "unit": edit.get("unit"),
                    "old_value": old_value,
                    "old_value_string": self._value_string(param),
                }
            )

        # 2. Apply, reading each value back.
        applied: list[dict[str, Any]] = []
        warnings: list[str] = []
        for entry in plan:
            param = entry["param"]
            try:
                self._apply(param, entry["value"], entry["unit"])
                applied.append(entry)
                entry["new_value"] = param.Value
            except Exception as e:
                if entry not in applied:
                    applied.append(entry)  # the put may have half-applied
                restored = self._restore(part, applied, update=False)
                raise CATIAToolError(
                    f"CATIA refused the value {entry['value']!r}"
                    f"{entry['unit'] or ''} for parameter '{entry['name']}': {e}. "
                    + self._restored_text(restored, len(applied)),
                    code="INVALID_ARGUMENT",
                    modified=False if restored else None,
                ) from e
            verdict = self._applied(entry["value"], entry["unit"], entry["new_value"])
            if verdict is False:
                restored = self._restore(part, applied, update=False)
                raise CATIAToolError(
                    f"Parameter '{entry['name']}' reads back {entry['new_value']!r} after "
                    f"setting {entry['value']!r}{entry['unit'] or ''}: the value was not "
                    "applied (wrong unit for this parameter type, or a bounded "
                    "parameter). " + self._restored_text(restored, len(applied)),
                    code="VALUE_NOT_APPLIED",
                    modified=False if restored else None,
                )
            if verdict is None:
                warnings.append(
                    f"'{entry['name']}': the read-back {entry['new_value']!r} could not be "
                    "compared with the request (text valuation or unknown unit); check "
                    "new_value."
                )
            entry["new_value_string"] = self._value_string(param)

        # 3. One update; restore everything when it fails.
        if update:
            try:
                part.Update()
            except Exception as e:
                restored = self._restore(part, applied, update=True)
                names = ", ".join(repr(a["name"]) for a in applied)
                raise UpdateFailed(
                    f"The part does not update with the new value(s) of {names}: {e}. "
                    + self._restored_text(restored, len(applied))
                    + (" The part was updated again with them." if restored else ""),
                    modified=False if restored else None,
                ) from e
            self.conn.refresh_display()
        else:
            warnings.append("The part was not updated (update=false); call catia_update_part.")

        changes = [
            {
                "name": entry["name"],
                "old_value": self._plain(entry["old_value"]),
                "new_value": self._plain(entry["new_value"]),
                **(
                    {"old_value_string": entry["old_value_string"]}
                    if entry["old_value_string"] is not None
                    else {}
                ),
                **(
                    {"new_value_string": entry["new_value_string"]}
                    if entry["new_value_string"] is not None
                    else {}
                ),
                **({"unit": entry["unit"]} if entry["unit"] else {}),
                "changed": entry["old_value"] != entry["new_value"],
                "verified": self._applied(entry["value"], entry["unit"], entry["new_value"]) is True,
            }
            for entry in plan
        ]
        modified = any(c["changed"] for c in changes)
        if tool == "catia_set_parameter":
            change = changes[0]
            data = {**change, "updated": update}
            message = (
                f"Parameter '{change['name']}' changed: {change['old_value']} -> "
                f"{change['new_value']}"
                if change["changed"]
                else f"Parameter '{change['name']}' already had the value "
                f"{change['new_value']}; nothing changed"
            )
        else:
            data = {"parameters": changes, "count": len(changes), "updated": update}
            message = (
                f"{sum(1 for c in changes if c['changed'])} of {len(changes)} parameter(s) "
                "changed with one update"
            )
        return self._ok(tool, message, data, modified=modified, warnings=warnings)

    @staticmethod
    def _restored_text(restored: bool, count: int) -> str:
        if restored:
            return (
                "The old value was restored." if count == 1 else "The old values were restored."
            )
        return (
            "Restoring the old value(s) FAILED: inspect the parameter(s) with "
            "catia_get_parameters."
        )

    def _delete_parameter(self, name: str) -> dict[str, Any]:
        self.conn.ensure_connected()
        part = self.conn.get_active_part()
        params = part.Parameters
        param = self._find_parameter(params, name)
        full_name = str(param.Name)
        old_value = self._plain(safe_get(param, "Value"))
        old_string = self._value_string(param)
        before = int(params.Count)
        try:
            params.Remove(full_name)
        except Exception as e:
            raise CATIAToolError(
                f"CATIA refused to delete parameter '{full_name}': {e}. Only user "
                "parameters can be deleted; feature dimensions belong to their feature.",
                code="PERMISSION_DENIED",
                modified=False,
            ) from e
        after = int(params.Count)
        if after >= before:
            raise CATIAToolError(
                f"Parameter '{full_name}' is still listed after Remove (count {before} -> "
                f"{after}); nothing was deleted.",
                code="FEATURE_NO_EFFECT",
                modified=None,
            )
        try:
            part.Update()
        except Exception as e:
            raise UpdateFailed(
                f"Parameter '{full_name}' was deleted, but the part no longer updates "
                f"(a relation probably used it): {e}. Fix or delete that relation "
                "(catia_list_relations), or undo with catia_undo.",
                modified=True,
            ) from e
        self.conn.refresh_display()
        data: dict[str, Any] = {"name": full_name, "deleted": True, "old_value": old_value}
        if old_string is not None:
            data["old_value_string"] = old_string
        return self._ok(
            "catia_delete_parameter", f"Parameter '{full_name}' deleted.", data, modified=True
        )

    def _update_part(self) -> dict[str, Any]:
        self.conn.ensure_connected()
        part = self.conn.get_active_part()
        try:
            part.Update()
        except Exception as e:
            raise UpdateFailed(
                f"The part did not update: {e}. A feature is in error; inspect the tree "
                "(catia_list_features) and fix or deactivate it.",
                modified=None,
            ) from e
        self.conn.refresh_display()
        return self._ok(
            "catia_update_part", "Part updated successfully", {"updated": True}, modified=True
        )
