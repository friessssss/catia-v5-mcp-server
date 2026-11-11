"""Sketcher tools for CATIA V5 and CATIA 3DEXPERIENCE.

2D sketch creation and editing. All dimensions are in millimeters, angles
in degrees. The Sketcher automation API (Sketches.Add, OpenEdition,
Factory2D, Constraints) is the same on both platforms once the Part is
resolved.

Contract of this module (0.4.0):

* ``catia_sketch_draw`` draws a whole sketch in one call: it can create the
  sketch, draw a list of entities, apply constraints / dimensions that
  reference those entities, and close the sketch.
* Every element has an id: its name inside the sketch ('Line.1',
  'Circle.2'), which is unique per sketch and survives a server restart.
  Draw tools return the ids; ``catia_sketch_get_geometry`` lists them;
  constraints address elements by id, a point of an element as
  ``<id>.start`` / ``<id>.end`` / ``<id>.center``, and the sketch axes as
  ``origin`` / ``h_axis`` / ``v_axis``.
* Profiles are connected: consecutive lines share their end point objects
  (the way CATIA's own recorded macros build them), so a later dimension
  edit cannot open the profile.
* The open sketch is bound to the part it was created in. Drawing while
  another document is active is refused (ACTIVE_DOCUMENT_CHANGED).

Results are structured (catia_mcp.results.operation_result).

Live validation status: Sketches.Add / OpenEdition / CloseEdition,
CreateLine, CreateClosedCircle, CreatePoint and the length constraint
recipe (AddMonoEltCst(5) + Dimension.Value) are field-proven. Shared end
points (Line2D.StartPoint / EndPoint puts), the constraint types beyond
length, ellipses, control-point splines, projections and the computed
operations (corner, offset, mirror, trim) are written from the automation
reference and are UNVERIFIED live.
"""

from __future__ import annotations

import math
import re
from typing import Any, ClassVar

from catia_mcp.automation import (
    call_fill_array,
    com_name,
    name_exists,
    put_property_raw,
    safe_get,
)
from catia_mcp.connection import CATIAConnection
from catia_mcp.errors import (
    ActiveDocumentChanged,
    CATIAToolError,
    InvalidArgument,
    ObjectNotFound,
    UnsupportedCapability,
)
from catia_mcp.references import element_or_face_reference, find_element
from catia_mcp.results import operation_result

# Plane name mapping
PLANE_MAP = {
    "xy": "PlaneXY",
    "yz": "PlaneYZ",
    "zx": "PlaneZX",
    "xz": "PlaneZX",  # alias
}
_PLANE_LABELS = {"xy": "XY (front)", "yz": "YZ (right)", "zx": "ZX (top)", "xz": "ZX (top)"}

# CatGeometricType (SketcherInterfaces, R20 automation reference).
_GEO_TYPES = {
    0: "unknown",
    1: "axis",
    2: "point",
    3: "line",
    4: "control_point",
    5: "circle",
    6: "hyperbola",
    7: "parabola",
    8: "ellipse",
    9: "spline",
}

_TOLERANCE_MM = 1e-4
_POINT_ROLES = {"start": "StartPoint", "end": "EndPoint", "center": "CenterPoint"}
_SPECIAL_REFS = ("origin", "h_axis", "v_axis")
_ALIAS = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

ENTITY_TYPES = (
    "line",
    "polyline",
    "rectangle",
    "centered_rectangle",
    "circle",
    "arc",
    "ellipse",
    "slot",
    "polygon",
    "spline",
    "point",
)

# Arguments each entity type accepts (besides type / id / construction).
_ENTITY_KEYS: dict[str, set[str]] = {
    "line": {"x1", "y1", "x2", "y2"},
    "polyline": {"points", "closed"},
    "rectangle": {"x1", "y1", "x2", "y2", "dimensions"},
    "centered_rectangle": {"cx", "cy", "width", "height", "dimensions"},
    "circle": {"cx", "cy", "radius"},
    "arc": {"cx", "cy", "radius", "start_angle", "end_angle", "start", "mid", "end", "clockwise"},
    "ellipse": {"cx", "cy", "major_radius", "minor_radius", "angle"},
    "slot": {"x1", "y1", "x2", "y2", "width"},
    "polygon": {"cx", "cy", "radius", "sides", "angle", "inscribed"},
    "spline": {"points", "closed"},
    "point": {"x", "y"},
}

# type -> (number of refs allowed, value: "required" | "optional" | "none")
_CONSTRAINT_RULES: dict[str, tuple[tuple[int, ...], str]] = {
    "coincident": ((2,), "none"),
    "tangent": ((2,), "none"),
    "parallel": ((2,), "none"),
    "perpendicular": ((2,), "none"),
    "concentric": ((2,), "none"),
    "equal": ((2,), "optional"),
    "symmetric": ((3,), "none"),
    "midpoint": ((2,), "none"),
    "fix": ((1,), "none"),
    "horizontal": ((1,), "none"),
    "vertical": ((1,), "none"),
    "distance": ((1, 2), "required"),
    "length": ((1,), "required"),
    "angle": ((2,), "required"),
    "radius": ((1,), "required"),
    "diameter": ((1,), "required"),
}
# Accepted spellings of older / alternative names.
_CONSTRAINT_ALIASES = {"coincidence": "coincident", "symmetry": "symmetric", "equality": "equal"}
CONSTRAINT_TYPES = tuple(_CONSTRAINT_RULES)

OPERATIONS = ("project", "intersect", "corner", "offset", "mirror", "trim")
_OPERATION_KEYS: dict[str, set[str]] = {
    "project": {"refs", "construction"},
    "intersect": {"refs", "construction"},
    "corner": {"refs", "radius", "constrain"},
    "offset": {"refs", "distance", "construction"},
    "mirror": {"refs", "axis", "constrain", "construction"},
    "trim": {"refs", "end"},
}

_READ_ONLY = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
_DRAW = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": False,
}
_EDIT = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

_POINT_2D = {
    "type": "array",
    "items": {"type": "number"},
    "minItems": 2,
    "maxItems": 2,
}
_ID_HELP = (
    "an element id from a draw tool or catia_sketch_get_geometry (e.g. 'Line.1'), a "
    "point of it ('Line.1.start', 'Line.1.end', 'Circle.2.center'), or 'origin', "
    "'h_axis', 'v_axis'"
)

_ENTITY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "type": {"type": "string", "enum": list(ENTITY_TYPES), "description": "Entity type"},
        "id": {
            "type": "string",
            "pattern": _ALIAS.pattern,
            "description": (
                "Name for this entity inside this call, used by 'constraints' "
                "(default 'e1', 'e2', ... by position)"
            ),
        },
        "construction": {
            "type": "boolean",
            "default": False,
            "description": "Construction geometry (not part of the profile)",
        },
        "x1": {"type": "number", "description": "line / rectangle / slot: first point or corner X (mm)"},
        "y1": {"type": "number", "description": "line / rectangle / slot: first point or corner Y (mm)"},
        "x2": {"type": "number", "description": "line / rectangle / slot: second point or opposite corner X (mm)"},
        "y2": {"type": "number", "description": "line / rectangle / slot: second point or opposite corner Y (mm)"},
        "cx": {"type": "number", "description": "Center X (mm), default 0"},
        "cy": {"type": "number", "description": "Center Y (mm), default 0"},
        "x": {"type": "number", "description": "point: X (mm)"},
        "y": {"type": "number", "description": "point: Y (mm)"},
        "radius": {
            "type": "number",
            "exclusiveMinimum": 0,
            "description": "circle / arc / polygon: radius (mm)",
        },
        "width": {
            "type": "number",
            "exclusiveMinimum": 0,
            "description": "centered_rectangle: width; slot: slot width (mm)",
        },
        "height": {"type": "number", "exclusiveMinimum": 0, "description": "centered_rectangle: height (mm)"},
        "dimensions": {
            "type": "boolean",
            "default": True,
            "description": "rectangle: add driving width and height dimensions (default true)",
        },
        "points": {
            "type": "array",
            "items": _POINT_2D,
            "minItems": 2,
            "description": "polyline / spline: [x, y] points in order (mm)",
        },
        "closed": {
            "type": "boolean",
            "default": False,
            "description": "polyline / spline: close back to the first point",
        },
        "start_angle": {"type": "number", "description": "arc (center + angles): start angle (deg, CCW from +X)"},
        "end_angle": {"type": "number", "description": "arc (center + angles): end angle (deg, CCW from +X)"},
        "start": {**_POINT_2D, "description": "arc (3-point or center-start-end): start point"},
        "mid": {**_POINT_2D, "description": "arc (3-point): a point the arc passes through"},
        "end": {**_POINT_2D, "description": "arc (3-point or center-start-end): end point"},
        "clockwise": {
            "type": "boolean",
            "default": False,
            "description": (
                "arc (center-start-end): run clockwise from start to end. 'eN.start' / "
                "'eN.end' in this call still mean the points given as start / end; the "
                "result then has reversed: true (CATIA stores the arc counter-clockwise)"
            ),
        },
        "major_radius": {"type": "number", "exclusiveMinimum": 0, "description": "ellipse: major radius (mm)"},
        "minor_radius": {"type": "number", "exclusiveMinimum": 0, "description": "ellipse: minor radius (mm)"},
        "angle": {
            "type": "number",
            "default": 0,
            "description": "ellipse: major axis angle; polygon: angle of the first vertex (deg from +X)",
        },
        "sides": {"type": "integer", "minimum": 3, "maximum": 64, "description": "polygon: number of sides"},
        "inscribed": {
            "type": "boolean",
            "default": True,
            "description": (
                "polygon: true = vertices on the circle of 'radius'; false = flats "
                "tangent to it"
            ),
        },
    },
    "required": ["type"],
    "additionalProperties": False,
}

_CONSTRAINT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "type": {
            "type": "string",
            "enum": list(CONSTRAINT_TYPES),
            "description": "Constraint or dimension type",
        },
        "refs": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "maxItems": 3,
            "description": (
                "Elements it applies to: 1 for horizontal / vertical / fix / length / "
                "radius / diameter, 2 for the relational types, 3 for symmetric "
                "(element, element, axis)"
            ),
        },
        "value": {
            "type": "number",
            "description": "mm for distance / length / radius / diameter, degrees for angle",
        },
    },
    "required": ["type", "refs"],
    "additionalProperties": False,
}


# The open sketch belongs to a part that is no longer the active one.
SketchDocumentChanged = ActiveDocumentChanged


def _finite(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise InvalidArgument(f"{label} must be a finite number, got {value!r}.")
    return float(value)


def _positive(value: Any, label: str) -> float:
    number = _finite(value, label)
    if number <= 0:
        raise InvalidArgument(f"{label} must be greater than 0, got {value!r}.")
    return number


def _xy(value: Any, label: str) -> list[float]:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise InvalidArgument(f"{label} must be [x, y], got {value!r}.")
    return [_finite(value[0], f"{label}[0]"), _finite(value[1], f"{label}[1]")]


def _dist(a: list[float], b: list[float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _r(value: float) -> float:
    return round(float(value), 6)


def _pt(point: list[float]) -> list[float]:
    return [_r(point[0]), _r(point[1])]


def _polar(center: list[float], radius: float, angle_deg: float) -> list[float]:
    a = math.radians(angle_deg)
    return [center[0] + radius * math.cos(a), center[1] + radius * math.sin(a)]


def _three_point_arc(start: list[float], mid: list[float], end: list[float]) -> dict[str, Any]:
    """Center, radius and CCW start / end angles of the arc from `start` to
    `end` through `mid`. `reversed` is True when the arc runs clockwise from
    `start` to `end`, so the CCW start angle is the caller's `end`."""
    (ax, ay), (bx, by), (cx, cy) = start, mid, end
    d = 2 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-12:
        raise InvalidArgument("arc: start, mid and end are collinear (or coincide).")
    a2, b2, c2 = ax * ax + ay * ay, bx * bx + by * by, cx * cx + cy * cy
    ux = (a2 * (by - cy) + b2 * (cy - ay) + c2 * (ay - by)) / d
    uy = (a2 * (cx - bx) + b2 * (ax - cx) + c2 * (bx - ax)) / d
    center = [ux, uy]
    radius = _dist(center, start)
    angle = [math.degrees(math.atan2(p[1] - uy, p[0] - ux)) for p in (start, mid, end)]
    # CCW from start to end passes through mid when mid's sweep is shorter.
    sweep_mid = (angle[1] - angle[0]) % 360.0
    sweep_end = (angle[2] - angle[0]) % 360.0
    swapped = not sweep_mid < sweep_end
    first, last = (angle[2], angle[0]) if swapped else (angle[0], angle[2])
    return {
        "center": center,
        "radius": radius,
        "start_angle": first,
        "end_angle": last,
        "reversed": swapped,
    }


def analyse_profile(curves: list[dict[str, Any]], basis: str) -> dict[str, Any]:
    """Whether a set of curve definitions forms closed profiles.

    `curves`: dicts with "kind" and either "closed": True or "start" /
    "end" coordinates. A profile is closed when every open curve end meets
    exactly one other end (within 1e-4 mm). This is a coordinate check, not
    CATIA's own profile analysis."""
    nodes: list[list[float]] = []
    degree: list[int] = []
    parent: list[int] = []

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def node(point: list[float]) -> int:
        for index, existing in enumerate(nodes):
            if _dist(existing, point) <= _TOLERANCE_MM:
                return index
        nodes.append(list(point))
        degree.append(0)
        parent.append(len(nodes) - 1)
        return len(nodes) - 1

    loops = 0
    open_curves = 0
    unknown = 0
    for curve in curves:
        if curve.get("closed"):
            loops += 1
            continue
        start, end = curve.get("start"), curve.get("end")
        if start is None or end is None:
            unknown += 1
            continue
        open_curves += 1
        i, j = node(start), node(end)
        degree[i] += 1
        degree[j] += 1
        parent[find(i)] = find(j)
    open_ends = [nodes[i] for i, d in enumerate(degree) if d == 1]
    branches = sum(1 for d in degree if d > 2)
    chains = len({find(i) for i in range(len(nodes))})
    total = loops + open_curves
    result: dict[str, Any] = {
        "closed": bool(total) and not open_ends and not branches and not unknown,
        "curve_count": total + unknown,
        "contour_count": loops + chains,
        "open_end_count": len(open_ends),
        "open_ends_mm": [_pt(p) for p in open_ends[:10]],
        "branch_point_count": branches,
        "basis": basis,
    }
    if unknown:
        result["closed"] = None
        result["curves_without_coordinates"] = unknown
    return result


class SketcherTools:
    """Tools for 2D sketch operations in CATIA V5 and 3DEXPERIENCE."""

    # Listed in the default (core) toolset.
    CORE = ("catia_sketch_draw",)

    def __init__(self, connection: CATIAConnection) -> None:
        self.conn = connection
        self._active_sketch: Any | None = None
        self._active_factory: Any | None = None
        self._sketch_part: Any | None = None
        # connection.part_key of the part that owns the open sketch.
        self._sketch_part_key: str | None = None
        self._records: dict[str, dict[str, Any]] = {}
        self._counter = 0
        # Degree-of-freedom bookkeeping for the estimate in constraint_status:
        # valid only while every element and constraint came from this server.
        self._dof_known = False
        self._equations = 0
        self._notes: list[str] = []
        self._tool = "catia_sketch"

    # ── Session state ──

    def reset_session_state(self) -> None:
        """Drop the cached sketch, factory and part proxies: after a CATIA
        reconnect they point into the previous process, and before a
        document switch the sketch belongs to the document being left.

        A sketch this module still holds open is closed first (best
        effort): left in edition it would keep its document in the Sketcher
        workbench. After a reconnect the proxy is dead and the close simply
        fails."""
        sketch = self._active_sketch
        if sketch is not None and getattr(self.conn, "open_sketch", None) is sketch:
            try:
                sketch.CloseEdition()
                if self._sketch_part is not None:
                    self._sketch_part.UpdateObject(sketch)
            except Exception:
                pass
        self._clear_local_state()
        self.conn.open_sketch = None

    def _clear_local_state(self) -> None:
        self._active_sketch = None
        self._active_factory = None
        self._sketch_part = None
        self._sketch_part_key = None
        self._records = {}
        self._counter = 0
        self._dof_known = False
        self._equations = 0

    def _open_elsewhere_closed(self) -> bool:
        """True when this tool still holds a sketch that the shared
        connection no longer lists as open.

        The open sketch is published on the connection (``open_sketch``) so
        Part Design tools can close it before building a feature on it;
        when they do, or after a reconnect, the cached factory here is stale.
        """
        return (
            self._active_sketch is not None
            and getattr(self.conn, "open_sketch", None) is not self._active_sketch
        )

    # ── Tool definitions ──

    def get_tool_definitions(self) -> list[dict[str, Any]]:
        plane = {
            "type": "string",
            "description": "Reference plane: 'xy' (front), 'yz' (right), 'zx' (top)",
            "enum": ["xy", "yz", "zx"],
        }
        support = {
            "type": "string",
            "description": (
                "Support overriding 'plane': a plane element name "
                "(e.g. 'Plane.1' from catia_gsd_plane_offset) or a planar "
                "face 'Face.N' from catia_list_faces"
            ),
        }
        construction = {
            "type": "boolean",
            "default": False,
            "description": "Construction geometry (not part of the profile)",
        }
        entity_note = (
            " Returns data.id (the element id for catia_sketch_constraint) and "
            "data.ids. For several entities use catia_sketch_draw."
        )
        return [
            {
                "name": "catia_sketch_draw",
                "description": (
                    "Draw a sketch in ONE call: optionally create it ('plane' or "
                    "'support'), draw 'entities', apply 'constraints' / dimensions and "
                    "close it ('close': true). Entity types: line, polyline, "
                    "rectangle, centered_rectangle, circle, arc (center + angles, "
                    "3-point start/mid/end, or center + start/end), ellipse, slot, "
                    "polygon, spline, point; any can be 'construction'. Profiles are "
                    "connected (shared end points); rectangles get horizontal / "
                    "vertical constraints and width / height dimensions. Each entity "
                    "has an 'id' for this call (default e1, e2, ...); constraints "
                    "reference it in 'refs' as 'e1', a part of a composite "
                    "('e1.bottom|right|top|left' for rectangles, 'e1.1', 'e1.2', ... "
                    "for polyline / polygon segments, 'e1.line1|line2|arc1|arc2' for "
                    "slots), a point ('e1.start', 'e1.end', 'e1.center'), an existing "
                    "element id, or 'origin' / 'h_axis' / 'v_axis'. For an arc of this "
                    "call 'e1.start' / 'e1.end' are the points given as start / end, "
                    "whatever its direction; a point by element id ('Circle.1.start') "
                    "follows the counter-clockwise direction CATIA stores, which is the "
                    "other way round when the entity reports reversed: true "
                    "(ccw_start_mm / ccw_end_mm). Constraint types: "
                    + ", ".join(CONSTRAINT_TYPES)
                    + ". Everything is validated before the first element is drawn. "
                    "Returns data.entities (the element ids), data.sketch, "
                    "data.profile (closed or not, open ends) and "
                    "data.constraint_status. A composite entity reports connected: "
                    "false (with unconnected_ends) when CATIA refused a shared end "
                    "point. Without 'plane' / 'support' it draws in "
                    "the open sketch. A refused constraint or rectangle dimension "
                    "fails the call with CONSTRAINT_FAILED (data.failed_constraints / "
                    "data.failed_dimensions); the geometry and the other constraints "
                    "stay and the sketch is left open. An entity that cannot be drawn "
                    "stops the call: the error data lists what was drawn "
                    "(entities, partial_element_ids) and what was not attempted."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "plane": {
                            **plane,
                            "description": plane["description"] + ". Creates a new sketch on it first.",
                        },
                        "support": {
                            **support,
                            "description": support["description"] + ". Creates a new sketch on it first.",
                        },
                        "entities": {
                            "type": "array",
                            "items": _ENTITY_SCHEMA,
                            "maxItems": 500,
                            "description": "Entities to draw, in order",
                        },
                        "constraints": {
                            "type": "array",
                            "items": _CONSTRAINT_SCHEMA,
                            "maxItems": 500,
                            "description": "Constraints and dimensions, applied after the entities",
                        },
                        "close": {
                            "type": "boolean",
                            "default": False,
                            "description": "Close the sketch at the end (ready for pad / pocket / ...)",
                        },
                    },
                    "additionalProperties": False,
                },
                "annotations": _DRAW,
            },
            {
                "name": "catia_create_sketch",
                "description": (
                    "Create a new 2D sketch on a reference plane (xy, yz, or zx), on a "
                    "named plane element, or on a planar face of the solid. "
                    "The sketch is created in the active body and opened for editing; "
                    "a sketch this server still had open is closed first. "
                    "Close it with catia_close_sketch before creating 3D features. "
                    "data.axis gives the sketch origin and H / V directions in part "
                    "coordinates when CATIA reports them."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "plane": {**plane, "default": "xy"},
                        "support": support,
                    },
                    "additionalProperties": False,
                },
                "annotations": _DRAW,
            },
            {
                "name": "catia_open_sketch",
                "description": (
                    "Reopen an existing sketch for editing by name (e.g. 'Sketch.2'), "
                    "to add geometry or constraints with the sketch tools. Close it "
                    "again with catia_close_sketch; features built on it update then."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "sketch_name": {"type": "string", "description": "Name of the sketch to edit"},
                    },
                    "required": ["sketch_name"],
                    "additionalProperties": False,
                },
                "annotations": _EDIT,
            },
            {
                "name": "catia_close_sketch",
                "description": (
                    "Close the active sketch and return to Part Design. "
                    "Must be called after finishing sketch geometry before applying 3D "
                    "features. data.profile says whether the profile drawn in this "
                    "session is closed."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                "annotations": _EDIT,
            },
            {
                "name": "catia_sketch_line",
                "description": (
                    "Draw a line in the active sketch from (x1, y1) to (x2, y2). "
                    "Coordinates in mm." + entity_note
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "x1": {"type": "number", "description": "Start X coordinate (mm)"},
                        "y1": {"type": "number", "description": "Start Y coordinate (mm)"},
                        "x2": {"type": "number", "description": "End X coordinate (mm)"},
                        "y2": {"type": "number", "description": "End Y coordinate (mm)"},
                        "construction": construction,
                    },
                    "required": ["x1", "y1", "x2", "y2"],
                    "additionalProperties": False,
                },
                "annotations": _DRAW,
            },
            {
                "name": "catia_sketch_rectangle",
                "description": (
                    "Draw a rectangle in the active sketch defined by two opposite corners. "
                    "Creates 4 lines forming a closed, connected profile (shared corner "
                    "points, horizontal / vertical constraints) and, by default, length "
                    "constraints for its width and height. Coordinates in mm. "
                    "data.parts maps bottom / right / top / left to the line ids."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "x1": {"type": "number", "description": "First corner X (mm)"},
                        "y1": {"type": "number", "description": "First corner Y (mm)"},
                        "x2": {"type": "number", "description": "Opposite corner X (mm)"},
                        "y2": {"type": "number", "description": "Opposite corner Y (mm)"},
                        "dimensions": {
                            "type": "boolean",
                            "description": (
                                "Add driving length constraints on one horizontal and one "
                                "vertical edge (width and height), so drawings can generate "
                                "the dimensions. Default true."
                            ),
                            "default": True,
                        },
                        "construction": construction,
                    },
                    "required": ["x1", "y1", "x2", "y2"],
                    "additionalProperties": False,
                },
                "annotations": _DRAW,
            },
            {
                "name": "catia_sketch_centered_rectangle",
                "description": (
                    "Draw a rectangle centered at (cx, cy) with given width and height: "
                    "a closed, connected profile with horizontal / vertical constraints. "
                    "By default adds length constraints for the width and height, so a "
                    "drawing can generate them. Coordinates and dimensions in mm. "
                    "data.parts maps bottom / right / top / left to the line ids."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "cx": {"type": "number", "description": "Center X (mm)", "default": 0},
                        "cy": {"type": "number", "description": "Center Y (mm)", "default": 0},
                        "width": {"type": "number", "exclusiveMinimum": 0, "description": "Width in mm"},
                        "height": {"type": "number", "exclusiveMinimum": 0, "description": "Height in mm"},
                        "dimensions": {
                            "type": "boolean",
                            "description": (
                                "Add driving length constraints on one horizontal and one "
                                "vertical edge (width and height), so drawings can generate "
                                "the dimensions. Default true."
                            ),
                            "default": True,
                        },
                        "construction": construction,
                    },
                    "required": ["width", "height"],
                    "additionalProperties": False,
                },
                "annotations": _DRAW,
            },
            {
                "name": "catia_sketch_circle",
                "description": (
                    "Draw a circle in the active sketch. Coordinates and radius in mm."
                    + entity_note
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "cx": {"type": "number", "description": "Center X (mm)", "default": 0},
                        "cy": {"type": "number", "description": "Center Y (mm)", "default": 0},
                        "radius": {"type": "number", "exclusiveMinimum": 0, "description": "Radius in mm"},
                        "construction": construction,
                    },
                    "required": ["radius"],
                    "additionalProperties": False,
                },
                "annotations": _DRAW,
            },
            {
                "name": "catia_sketch_arc",
                "description": (
                    "Draw a circular arc defined by center, radius, and start/end angles (degrees). "
                    "Angles are measured counter-clockwise from the positive X axis; the "
                    "arc runs counter-clockwise from start to end. For a 3-point or "
                    "center-start-end arc use catia_sketch_draw." + entity_note
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "cx": {"type": "number", "description": "Center X (mm)"},
                        "cy": {"type": "number", "description": "Center Y (mm)"},
                        "radius": {"type": "number", "exclusiveMinimum": 0, "description": "Radius (mm)"},
                        "start_angle": {"type": "number", "description": "Start angle (degrees)"},
                        "end_angle": {"type": "number", "description": "End angle (degrees)"},
                        "construction": construction,
                    },
                    "required": ["cx", "cy", "radius", "start_angle", "end_angle"],
                    "additionalProperties": False,
                },
                "annotations": _DRAW,
            },
            {
                "name": "catia_sketch_spline",
                "description": (
                    "Draw a spline through a list of control points. "
                    "Each point is [x, y] in mm. 'closed' repeats the first point as "
                    "the last one: the curve is closed but not tangent-continuous at "
                    "that point." + entity_note
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "points": {
                            "type": "array",
                            "items": _POINT_2D,
                            "description": "List of [x, y] control points in mm",
                            "minItems": 2,
                        },
                        "closed": {
                            "type": "boolean",
                            "description": "Close the spline back to its first point (needs 3+ points; default false)",
                            "default": False,
                        },
                        "construction": construction,
                    },
                    "required": ["points"],
                    "additionalProperties": False,
                },
                "annotations": _DRAW,
            },
            {
                "name": "catia_sketch_point",
                "description": (
                    "Create a point in the active sketch. Coordinates in mm. A standard "
                    "(non-construction) point by default, as hole and user-pattern "
                    "positions need." + entity_note
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "x": {"type": "number", "description": "X coordinate (mm)"},
                        "y": {"type": "number", "description": "Y coordinate (mm)"},
                        "construction": construction,
                    },
                    "required": ["x", "y"],
                    "additionalProperties": False,
                },
                "annotations": _DRAW,
            },
            {
                "name": "catia_sketch_constraint",
                "description": (
                    "Add a constraint or dimension to the active sketch. Types: "
                    + ", ".join(CONSTRAINT_TYPES)
                    + ". 'refs' lists the elements: "
                    + _ID_HELP
                    + ". One ref for horizontal / vertical / fix / length / radius / "
                    "diameter (and for distance, which is then the element's length); "
                    "two for coincident, tangent, parallel, perpendicular, concentric, "
                    "equal, midpoint (point, line), distance, angle; three for symmetric "
                    "(element, element, axis). 'value' is required for distance, "
                    "length, radius, diameter (mm) and angle (deg). A diameter is "
                    "stored as a radius constraint of half the value. 'equal' has no "
                    "native CATIA constraint: both elements get a driving dimension and "
                    "a formula links the second to the first. Returns the constraint "
                    "name, the value read back and data.constraint_status. "
                    "DEPRECATED: geometry_index_1 / geometry_index_2 (1-based positions "
                    "in the sketch's element list) are still accepted instead of 'refs'."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "type": {
                            "type": "string",
                            "description": "Constraint type",
                            "enum": [*CONSTRAINT_TYPES, *_CONSTRAINT_ALIASES],
                        },
                        "refs": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 1,
                            "maxItems": 3,
                            "description": "Element ids the constraint applies to: " + _ID_HELP,
                        },
                        "value": {
                            "type": "number",
                            "description": "Constraint value (mm or degrees). Required for distance, length, radius, diameter, angle.",
                        },
                        "geometry_index_1": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "DEPRECATED (use refs): index of the first element (1-based, from catia_sketch_get_geometry)",
                        },
                        "geometry_index_2": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "DEPRECATED (use refs): index of the second element",
                        },
                    },
                    "required": ["type"],
                    "additionalProperties": False,
                },
                "annotations": _DRAW,
            },
            {
                "name": "catia_sketch_operation",
                "description": (
                    "Sketch operations on the active sketch. "
                    "'project': project 3D elements onto the sketch plane (refs = 3D "
                    "element names or 'Face.N' / 'Edge.N'). "
                    "'intersect': intersect 3D elements with the sketch plane (same refs). "
                    "'corner': round the corner shared by two lines with an arc of "
                    "'radius' (refs = the two line ids); the lines are shortened to the "
                    "tangent points. "
                    "'offset': copy lines, circles and arcs at 'distance' (positive = "
                    "left of a line's direction, larger radius for circles and arcs). "
                    "'mirror': copy points, lines, circles, arcs, ellipses and splines "
                    "across 'axis' ('h_axis', 'v_axis' or a line id). "
                    "'trim': move one 'end' of a line (refs[0]) to its intersection with "
                    "another line (refs[1]); this shortens or extends it. "
                    "project / intersect use Factory2D.CreateProjection(s) / "
                    "CreateIntersection(s) and fail with UNSUPPORTED_CAPABILITY when the "
                    "session does not expose them. corner, offset, mirror and trim have "
                    "no automation method: they are computed from the element "
                    "coordinates, and element types they do not cover are refused with "
                    "UNSUPPORTED_CAPABILITY before anything changes. Arguments that do "
                    "not belong to the chosen operation are rejected."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "operation": {"type": "string", "enum": list(OPERATIONS), "description": "Operation"},
                        "refs": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 1,
                            "maxItems": 50,
                            "description": "Elements the operation applies to (see the description)",
                        },
                        "radius": {"type": "number", "exclusiveMinimum": 0, "description": "corner: radius (mm)"},
                        "distance": {"type": "number", "description": "offset: signed distance (mm), not 0"},
                        "axis": {"type": "string", "description": "mirror: 'h_axis', 'v_axis' or a line id"},
                        "end": {
                            "type": "string",
                            "enum": ["start", "end"],
                            "description": "trim: which end of refs[0] moves (default: the nearer one)",
                        },
                        "constrain": {
                            "type": "boolean",
                            "default": True,
                            "description": "corner: add tangency constraints; mirror: add symmetry constraints (points and lines)",
                        },
                        "construction": {
                            "type": "boolean",
                            "default": False,
                            "description": "project / intersect / offset / mirror: make the results construction geometry",
                        },
                    },
                    "required": ["operation", "refs"],
                    "additionalProperties": False,
                },
                "annotations": _DRAW,
            },
            {
                "name": "catia_sketch_get_geometry",
                "description": (
                    "List the elements of the active sketch: id (the element name, used "
                    "by catia_sketch_constraint), index, type, construction flag and "
                    "coordinates in mm (read back from CATIA; 'coordinates': false skips "
                    "the read-back). Also lists the constraints, whether the profile is "
                    "closed (data.profile) and data.constraint_status: CATIA's solving "
                    "status when the session exposes it (state 'unknown' otherwise), "
                    "the broken / not-updated constraint counts, and for a sketch drawn "
                    "entirely by this server an estimated number of free degrees of "
                    "freedom."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "coordinates": {
                            "type": "boolean",
                            "default": True,
                            "description": "Read each element's coordinates back from CATIA",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 2000,
                            "default": 300,
                            "description": "Maximum number of elements listed",
                        },
                    },
                    "additionalProperties": False,
                },
                "annotations": _READ_ONLY,
            },
        ]

    # ── Dispatch ──

    def execute(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self._notes = []
        self._tool = tool_name
        match tool_name:
            case "catia_sketch_draw":
                return self._sketch_draw(arguments)
            case "catia_create_sketch":
                return self._create_sketch(arguments.get("plane", "xy"), arguments.get("support"))
            case "catia_open_sketch":
                return self._open_sketch(arguments["sketch_name"])
            case "catia_close_sketch":
                return self._close_sketch()
            case "catia_sketch_line":
                return self._draw_one("line", arguments)
            case "catia_sketch_rectangle":
                return self._draw_one("rectangle", arguments)
            case "catia_sketch_centered_rectangle":
                return self._draw_one("centered_rectangle", arguments)
            case "catia_sketch_circle":
                return self._draw_one("circle", arguments)
            case "catia_sketch_arc":
                return self._draw_one("arc", arguments)
            case "catia_sketch_spline":
                return self._draw_one("spline", arguments)
            case "catia_sketch_point":
                return self._draw_one("point", arguments)
            case "catia_sketch_constraint":
                return self._add_constraint(arguments)
            case "catia_sketch_operation":
                return self._operation(arguments)
            case "catia_sketch_get_geometry":
                return self._get_geometry(
                    coordinates=bool(arguments.get("coordinates", True)),
                    limit=int(arguments.get("limit", 300)),
                )
            case _:
                raise ValueError(f"Unknown sketcher tool: {tool_name}")

    def _ok(
        self, message: str, data: dict[str, Any], *, modified: bool | None = True
    ) -> dict[str, Any]:
        return operation_result(
            tool=self._tool,
            ok=True,
            code="OK",
            message=message,
            data=data,
            modified=modified,
            warnings=list(self._notes),
        )

    def _note(self, text: str) -> None:
        if text not in self._notes:
            self._notes.append(text)

    # ── Open sketch ──

    def _sketch_name(self) -> str:
        return com_name(self._active_sketch, "sketch")

    def _owner_part(self) -> Any:
        return self._sketch_part or self.conn.get_active_part()

    def _ensure_sketch_open(self) -> None:
        if self._open_elsewhere_closed():
            self._clear_local_state()
            raise ObjectNotFound(
                "No active sketch: the last sketch was closed (automatically by a Part "
                "Design feature, or by a CATIA reconnect). Use catia_create_sketch to "
                "open a new sketch."
            )
        if self._active_sketch is None:
            raise ObjectNotFound(
                "No active sketch. Use catia_create_sketch first to open a sketch."
            )
        self._check_document()

    def _check_document(self) -> None:
        """Refuse to draw when the sketch's part is not the active one any
        more (the user or a tool activated another document)."""
        if self._sketch_part_key is None:
            return
        try:
            current = self.conn.part_key(self.conn.get_active_part())
        except CATIAToolError as error:
            raise SketchDocumentChanged(
                f"Sketch '{self._sketch_name()}' is open in another document than the "
                f"active one ({error}). Nothing was changed. Activate its document "
                "(catia_activate_document) to continue, or start a new sketch.",
                modified=False,
            ) from error
        except Exception:
            return  # identity not readable: the draw call itself will tell
        if current != self._sketch_part_key:
            raise SketchDocumentChanged(
                f"Sketch '{self._sketch_name()}' is open in '{self._sketch_part_key}', "
                f"but the active part is now '{current}'. Nothing was changed. Activate "
                "the sketch's document (catia_activate_document) to continue, or start "
                "a new sketch here with catia_create_sketch.",
                modified=False,
            )

    def _close_edition(self, sketch: Any, part: Any | None) -> None:
        sketch.CloseEdition()
        owner = part or self.conn.get_active_part()
        owner.UpdateObject(sketch)

    def _axis_data(self, sketch: Any) -> dict[str, Any] | None:
        """Sketch origin and H / V directions in part coordinates
        (Sketch.GetAbsoluteAxisData), when CATIA reports them."""
        try:
            values = call_fill_array(self.conn.app, sketch, "GetAbsoluteAxisData", 9)
        except Exception:
            return None
        return {
            "origin_mm": [_r(v) for v in values[0:3]],
            "h_direction": [_r(v) for v in values[3:6]],
            "v_direction": [_r(v) for v in values[6:9]],
        }

    def _publish(self, sketch: Any, factory: Any, part: Any, *, dof_known: bool) -> None:
        self._active_sketch = sketch
        self._active_factory = factory
        self._sketch_part = part
        try:
            self._sketch_part_key = self.conn.part_key(part)
        except Exception:
            self._sketch_part_key = None
        self._records = {}
        self._counter = 0
        self._dof_known = dof_known
        self._equations = 0
        # Shared with the Part Design tools, which close a sketch left open
        # before building a feature (see PartDesignTools._close_open_sketch).
        self.conn.open_sketch = sketch

    def _close_previous(self) -> str | None:
        """Close a sketch this module still holds open before opening
        another one. Returns its name."""
        if self._active_sketch is None:
            return None
        if self._open_elsewhere_closed():
            self._clear_local_state()
            return None
        sketch, part = self._active_sketch, self._sketch_part
        name = com_name(sketch, "sketch")
        try:
            self._close_edition(sketch, part)
        except Exception as e:
            raise CATIAToolError(
                f"Sketch '{name}' is still open and could not be closed first ({e}). "
                "Close it with catia_close_sketch, then retry.",
                modified=None,
            ) from e
        self._clear_local_state()
        self.conn.open_sketch = None
        self._remember_closed(name)
        self._note(f"Sketch '{name}' was still open; it was closed first.")
        return name

    def _remember_closed(self, name: str) -> None:
        try:
            self.conn.last_closed_sketch = name
        except Exception:
            pass

    def _create_sketch(self, plane: str = "xy", support: str | None = None) -> dict[str, Any]:
        self.conn.ensure_connected()
        plane_key = str(plane).lower()
        if not support and plane_key not in PLANE_MAP:
            raise InvalidArgument(f"Unknown plane '{plane}'. Use 'xy', 'yz', or 'zx'.")
        part = self.conn.get_active_part()
        body = self.conn.get_active_part_body()

        if support:
            ref = element_or_face_reference(self.conn, part, support)
        else:
            ref_plane = getattr(part.OriginElements, PLANE_MAP[plane_key])
            ref = part.CreateReferenceFromObject(ref_plane)

        closed_previous = self._close_previous()

        # Create the sketch on the plane
        sketches = body.Sketches
        sketch = sketches.Add(ref)

        # Open the sketch for editing. V5-6R2020: the first OpenEdition can
        # return None; close/recreate the sketch and retry once before
        # giving up.
        try:
            factory = sketch.OpenEdition()
        except Exception:
            factory = None
        if factory is None:
            orphan = sketch
            try:
                orphan.CloseEdition()
            except Exception:
                pass
            if not self._delete(orphan):
                self._note(
                    f"An empty sketch '{com_name(orphan, 'sketch')}' from a failed first "
                    "OpenEdition was left in the tree."
                )
            sketch = sketches.Add(ref)
            try:
                factory = sketch.OpenEdition()
            except Exception as e:
                raise CATIAToolError(
                    f"Failed to open sketch edition: {e}", modified=None
                ) from e
            if factory is None:
                raise CATIAToolError(
                    "Failed to open sketch edition: OpenEdition returned None twice.",
                    modified=None,
                )
        self._publish(sketch, factory, part, dof_known=True)

        sketch_name = self._sketch_name()
        data: dict[str, Any] = {
            "sketch": sketch_name,
            "body": com_name(body, "body"),
            "open": True,
        }
        if closed_previous:
            data["closed_previous_sketch"] = closed_previous
        axis = self._axis_data(sketch)
        if axis:
            data["axis"] = axis
        if support:
            data["support"] = support
            message = (
                f"Sketch '{sketch_name}' created on '{support}' in body '{data['body']}'. "
                "Ready for geometry."
            )
        else:
            data["plane"] = "zx" if plane_key == "xz" else plane_key
            message = (
                f"Sketch '{sketch_name}' created on {_PLANE_LABELS[plane_key]} plane. "
                "Ready for geometry."
            )
        return self._ok(message, data)

    def _delete(self, obj: Any) -> bool:
        selection = None
        try:
            selection = self.conn.hso
            selection.Clear()
            selection.Add(obj)
            selection.Delete()
            return True
        except Exception:
            return False
        finally:
            try:
                if selection is not None:
                    selection.Clear()
            except Exception:
                pass

    def _open_sketch(self, sketch_name: str) -> dict[str, Any]:
        self.conn.ensure_connected()
        part = self.conn.get_active_part()
        sketch = find_element(part, sketch_name)
        if not name_exists(sketch, "OpenEdition"):
            raise InvalidArgument(f"'{sketch_name}' is not a sketch.")
        closed_previous = self._close_previous()
        try:
            factory = sketch.OpenEdition()
        except Exception as e:
            raise CATIAToolError(
                f"Sketch '{sketch_name}' could not be opened for editing: {e}", modified=None
            ) from e
        if factory is None:
            raise CATIAToolError(
                f"Sketch '{sketch_name}' could not be opened for editing: OpenEdition "
                "returned nothing.",
                modified=None,
            )
        self._publish(sketch, factory, part, dof_known=False)
        data: dict[str, Any] = {"sketch": self._sketch_name(), "open": True}
        if closed_previous:
            data["closed_previous_sketch"] = closed_previous
        try:
            data["element_count"] = int(sketch.GeometricElements.Count)
        except Exception:
            pass
        axis = self._axis_data(sketch)
        if axis:
            data["axis"] = axis
        return self._ok(
            f"Sketch '{data['sketch']}' opened for editing. Use catia_sketch_get_geometry "
            "for its element ids.",
            data,
        )

    def _close_sketch(self) -> dict[str, Any]:
        if self._open_elsewhere_closed():
            name = self._sketch_name()
            self._clear_local_state()
            return self._ok(
                f"Sketch '{name}' was already closed (automatically by a Part Design "
                "feature or a CATIA reconnect); nothing to do.",
                {"sketch": name, "closed": True, "already_closed": True},
                modified=False,
            )
        if self._active_sketch is None:
            # The cached handle does not survive a server restart while CATIA
            # keeps the sketch open in edition. Re-adopt the document's
            # in-work object when it looks like a sketch instead of failing.
            try:
                part = self.conn.get_active_part()
                candidate = part.InWorkObject
                if not name_exists(candidate, "CloseEdition"):
                    raise AttributeError("the in-work object is not a sketch")
                self._active_sketch = candidate
                self._sketch_part = part
                self.conn.open_sketch = candidate
            except Exception:
                pass
        if self._open_elsewhere_closed() or self._active_sketch is None:
            self._ensure_sketch_open()
        sketch = self._active_sketch
        name = self._sketch_name()
        profile = self._session_profile()
        try:
            try:
                sketch.CloseEdition()
            except Exception as e:
                raise CATIAToolError(
                    f"Sketch '{name}' could not be closed: {e}", modified=None
                ) from e
            try:
                owner = self._sketch_part or self.conn.get_active_part()
                owner.UpdateObject(sketch)
            except Exception as e:
                raise CATIAToolError(
                    f"Sketch '{name}' was closed, but it does not update: {e}. Its "
                    "geometry or constraints are inconsistent; reopen it with "
                    "catia_open_sketch.",
                    code="UPDATE_FAILED",
                    modified=True,
                ) from e
        finally:
            # Clear cached state even when the close fails, so a broken
            # handle cannot poison subsequent calls.
            self._clear_local_state()
            self.conn.open_sketch = None
        self._remember_closed(name)
        self.conn.refresh_display()
        data: dict[str, Any] = {"sketch": name, "closed": True, "already_closed": False}
        if profile is not None:
            data["profile"] = profile
            if profile["closed"] is False and profile["curve_count"]:
                self._note(
                    f"The profile drawn in this session is not closed "
                    f"({profile['open_end_count']} open end(s)); a pad or pocket on it "
                    "may fail."
                )
        return self._ok(
            f"Sketch '{name}' closed. You can now apply Part Design features "
            "(pad, pocket, user pattern on its points, etc.).",
            data,
        )

    # ── Element registry ──

    def _register(
        self,
        obj: Any,
        kind: str,
        definition: dict[str, Any],
        *,
        dof: int = 0,
        fix_dof: int | None = None,
        role: str | None = None,
    ) -> dict[str, Any]:
        """Record an element of the open sketch under its id: its name in
        the sketch (unique there). An element whose name is unreadable gets
        a session-only id ('line#3')."""
        self._counter += 1
        name = None
        try:
            name = str(obj.Name)
        except Exception:
            name = None
        if not name or name in self._records or name in _SPECIAL_REFS:
            name = f"{kind}#{self._counter}"
        record = {
            "id": name,
            "kind": kind,
            "obj": obj,
            "def": definition,
            "construction": False,
            "points": {},
            "dof": dof,
            "fix_dof": dof if fix_dof is None else fix_dof,
            "role": role,
        }
        self._records[name] = record
        return record

    def _set_construction(self, record: dict[str, Any], construction: bool | None) -> None:
        if construction is None:
            return
        try:
            record["obj"].Construction = bool(construction)
            record["construction"] = bool(construction)
        except Exception as e:
            if construction:
                self._note(f"'{record['id']}' could not be made construction geometry: {e}")

    def _attach(
        self, curve: dict[str, Any], role: str, point: dict[str, Any], *, quiet: bool = False
    ) -> bool:
        """Make `point` the start / end / center point object of `curve`
        (Line2D.StartPoint = point, as CATIA's recorded macros do). Curves
        that share a point object are connected. A refusal is recorded in
        curve["unattached"][role]; `quiet` leaves the warning to the caller
        (composites report all their ends at once)."""
        member = _POINT_ROLES[role]
        try:
            setattr(curve["obj"], member, point["obj"])
        except Exception:
            try:
                put_property_raw(curve["obj"], member, point["obj"])
            except Exception as e:
                curve.setdefault("unattached", {})[role] = str(e)
                if not quiet:
                    self._note(
                        f"'{curve['id']}' could not take '{point['id']}' as its {role} point "
                        f"({e}); it is not connected there."
                    )
                return False
        curve.get("unattached", {}).pop(role, None)
        if role not in curve["points"]:
            curve["dof"] = max(0, curve["dof"] - 2)
        curve["points"][role] = point["id"]
        return True

    # ── Primitives ──

    def _new_point(
        self, xy: list[float], *, construction: bool | None = None, role: str | None = None
    ) -> dict[str, Any]:
        obj = self._active_factory.CreatePoint(xy[0], xy[1])
        record = self._register(obj, "point", {"x": xy[0], "y": xy[1]}, dof=2, role=role)
        self._set_construction(record, construction)
        return record

    def _vertices(self, coordinates: list[list[float]]) -> list[dict[str, Any]] | None:
        """Shared end points for a chain of curves. None (with a warning)
        when the factory cannot create points: the curves are then drawn
        unconnected, as before 0.4.0."""
        points: list[dict[str, Any]] = []
        for xy in coordinates:
            try:
                points.append(self._new_point(xy, role="vertex"))
            except Exception as e:
                if points:
                    raise
                self._note(
                    f"Shared end points could not be created ({e}); the curves are drawn "
                    "unconnected (coincident coordinates only)."
                )
                return None
        return points

    def _new_line(
        self,
        a: list[float],
        b: list[float],
        pa: dict[str, Any] | None = None,
        pb: dict[str, Any] | None = None,
        *,
        construction: bool = False,
        quiet: bool = False,
    ) -> dict[str, Any]:
        obj = self._active_factory.CreateLine(a[0], a[1], b[0], b[1])
        record = self._register(
            obj, "line", {"start": list(a), "end": list(b)}, dof=4, fix_dof=4
        )
        if pa is not None:
            self._attach(record, "start", pa, quiet=quiet)
        if pb is not None:
            self._attach(record, "end", pb, quiet=quiet)
        if construction:
            self._set_construction(record, True)
        return record

    def _new_circle(
        self, center: list[float], radius: float, *, construction: bool = False
    ) -> dict[str, Any]:
        obj = self._active_factory.CreateClosedCircle(center[0], center[1], radius)
        record = self._register(
            obj, "circle", {"center": list(center), "radius": radius, "closed": True}, dof=3
        )
        if construction:
            self._set_construction(record, True)
        return record

    def _new_arc(
        self,
        center: list[float],
        radius: float,
        start_angle: float,
        end_angle: float,
        pa: dict[str, Any] | None = None,
        pb: dict[str, Any] | None = None,
        *,
        construction: bool = False,
        quiet: bool = False,
    ) -> dict[str, Any]:
        # Factory2D has no CreateArc in CATIA V5 (field-verified against the
        # R20 API reference). An arc is an open circle: CreateCircle takes
        # optional start/end parameters in radians that leave it open.
        start_rad = math.radians(start_angle)
        end_rad = math.radians(end_angle)
        # CreateCircle requires endParam strictly greater than startParam;
        # normalize sweeps that wrap past 0 degrees.
        while end_rad <= start_rad:
            end_rad += 2 * math.pi
        obj = self._active_factory.CreateCircle(center[0], center[1], radius, start_rad, end_rad)
        definition = {
            "center": list(center),
            "radius": radius,
            "start_angle_deg": start_angle,
            "end_angle_deg": math.degrees(end_rad),
            "start": _polar(center, radius, start_angle),
            "end": _polar(center, radius, end_angle),
        }
        record = self._register(obj, "arc", definition, dof=5, fix_dof=5)
        if pa is not None:
            self._attach(record, "start", pa, quiet=quiet)
        if pb is not None:
            self._attach(record, "end", pb, quiet=quiet)
        if construction:
            self._set_construction(record, True)
        return record

    def _new_ellipse(
        self,
        center: list[float],
        major: float,
        minor: float,
        angle: float,
        *,
        construction: bool = False,
    ) -> dict[str, Any]:
        a = math.radians(angle)
        # CreateClosedEllipse(center X, center Y, major axis direction X, Y,
        # major radius, minor radius). UNVERIFIED live.
        obj = self._active_factory.CreateClosedEllipse(
            center[0], center[1], math.cos(a), math.sin(a), major, minor
        )
        record = self._register(
            obj,
            "ellipse",
            {
                "center": list(center),
                "major_radius": major,
                "minor_radius": minor,
                "angle_deg": angle,
                "closed": True,
            },
            dof=5,
        )
        if construction:
            self._set_construction(record, True)
        return record

    def _new_spline(
        self, points: list[list[float]], closed: bool, *, construction: bool = False
    ) -> dict[str, Any]:
        factory = self._active_factory
        # Recorded macros build splines from control points
        # (Factory2D.CreateControlPoint); older servers passed plain points,
        # kept as fallback where the factory has no CreateControlPoint.
        make = factory.CreateControlPoint if name_exists(factory, "CreateControlPoint") else factory.CreatePoint
        path = list(points) + ([points[0]] if closed else [])
        poles = [make(p[0], p[1]) for p in path]
        obj = factory.CreateSpline(poles)
        definition: dict[str, Any] = {"points": [list(p) for p in points]}
        if closed:
            definition["closed"] = True
            definition["closure"] = (
                "first point repeated as the last control point; not tangent-continuous there"
            )
        else:
            definition["start"], definition["end"] = list(points[0]), list(points[-1])
        record = self._register(obj, "spline", definition, dof=2 * len(points))
        if construction:
            self._set_construction(record, True)
        return record

    # ── Constraints (low level) ──

    # CatConstraintType values from the R20 automation reference
    # (MecModInterfaces, enum CatConstraintType): Reference=0, Distance=1,
    # On=2, Concentricity=3, Tangency=4, Length=5, Angle=6, PlanarAngle=7,
    # Parallelism=8, AxisParallelism=9, Horizontality=10, Perpendicularity=11,
    # AxisPerpendicularity=12, Verticality=13, Radius=14, Symmetry=15,
    # Midpoint=16, Equidistance=17.
    _CST_REFERENCE = 0
    _CST_DISTANCE = 1
    _CST_ON = 2
    _CST_CONCENTRICITY = 3
    _CST_TANGENCY = 4
    _CST_LENGTH = 5
    _CST_ANGLE = 6
    _CST_PARALLELISM = 8
    _CST_HORIZONTALITY = 10
    _CST_PERPENDICULARITY = 11
    _CST_VERTICALITY = 13
    _CST_RADIUS = 14
    _CST_SYMMETRY = 15
    _CST_MIDPOINT = 16
    _CST_NAMES: ClassVar[dict[int, str]] = {
        0: "fix",
        1: "distance",
        2: "coincident",
        3: "concentric",
        4: "tangent",
        5: "length",
        6: "angle",
        8: "parallel",
        10: "horizontal",
        11: "perpendicular",
        13: "vertical",
        14: "radius",
        15: "symmetric",
        16: "midpoint",
    }
    _BI_CODES: ClassVar[dict[str, int]] = {
        "coincident": _CST_ON,
        "tangent": _CST_TANGENCY,
        "parallel": _CST_PARALLELISM,
        "perpendicular": _CST_PERPENDICULARITY,
        "concentric": _CST_CONCENTRICITY,
        "midpoint": _CST_MIDPOINT,
    }

    def _ref(self, obj: Any) -> Any:
        # AddMonoEltCst/AddBiEltCst take Reference arguments; passing raw
        # geometry elements raises DISP_E_TYPEMISMATCH (field-verified).
        return self._owner_part().CreateReferenceFromObject(obj)

    def _axis_item(self, which: str) -> Any:
        """The sketch's origin point or H / V direction line."""
        axis = self._active_sketch.AbsoluteAxis
        member, item = {
            "origin": ("Origin", "Origin"),
            "h_axis": ("HorizontalReference", "HDirection"),
            "v_axis": ("VerticalReference", "VDirection"),
        }[which]
        try:
            found = getattr(axis, member)
            if found is not None:
                return found
        except Exception:
            pass
        return axis.GetItem(item)

    @staticmethod
    def _drive(cst: Any, value: float) -> float | None:
        """Make a dimensional constraint driving, set its value and return
        the value read back (None when unreadable)."""
        try:
            # V5-6R2020: dimensional constraints must be driving to take
            # the value (CatConstraintMode: driving = 0).
            cst.Mode = 0
        except Exception:
            pass
        cst.Dimension.Value = value
        try:
            return float(cst.Dimension.Value)
        except Exception:
            return None

    def _dimension_lines(
        self, edges: list[tuple[str, Any, float]]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Driving length constraint on each (label, line, length). Returns
        (added, refused): a refusal does not raise, so the caller can still
        orient the lines and report it; `refused` lists the dimensions that
        were not added ({"dimension", "value_mm", "error"}).

        Field-proven on 3DEXPERIENCE R428 SP6 (2026-11-02 field report):
        Constraints.AddMonoEltCst(5, reference of the line) (5 =
        catCstTypeLength), then cst.Dimension.Value = length. The field
        recipe called Sketch.OpenEdition() first because it ran on a closed
        sketch; here the sketch is still in edition from catia_create_sketch.
        Mode = 0 (driving) is the V5-6R2020 recipe of catia_sketch_constraint.
        The rectangle lines already exist when this runs. After the first
        refusal the remaining dimensions are not attempted (the same call
        would fail the same way).
        """
        sketch = self._active_sketch
        part = self._owner_part()
        added: list[dict[str, Any]] = []
        refused: list[dict[str, Any]] = []
        wanted = [edge for edge in edges if edge[2] > 0]
        for position, (label, line, length) in enumerate(wanted):
            try:
                cst = sketch.Constraints.AddMonoEltCst(
                    self._CST_LENGTH, part.CreateReferenceFromObject(line)
                )
                try:
                    cst.Mode = 0
                except Exception:
                    pass
                cst.Dimension.Value = length
            except Exception as error:
                refused.append({"dimension": label, "value_mm": length, "error": str(error)})
                refused.extend(
                    {
                        "dimension": other,
                        "value_mm": value,
                        "error": f"not attempted after the {label} dimension was refused",
                    }
                    for other, _, value in wanted[position + 1 :]
                )
                break
            try:
                name = str(cst.Name)
            except Exception:
                name = "Length"
            added.append({"dimension": label, "name": name, "type": "length", "value_mm": length})
            self._equations += 1
        return added, refused

    @staticmethod
    def _dimension_failure_text(summary: dict[str, Any]) -> str:
        """What a refused rectangle dimension left behind, for a message."""
        refused = summary["failed_dimensions"]
        done = [c for c in summary.get("constraints", []) if "dimension" in c]
        oriented = [c for c in summary.get("constraints", []) if c["type"] in ("horizontal", "vertical")]
        text = "The rectangle lines were drawn, but adding its length constraints failed"
        if done:
            text += " (" + ", ".join(f"{c['dimension']} {c['value_mm']:g} mm" for c in done) + " added)"
        text += f": {refused[0]['error']}. "
        if len(oriented) == 4:
            text += "Its horizontal / vertical constraints were applied. "
        elif oriented:
            text += (
                f"Only {len(oriented)} of its 4 horizontal / vertical constraints were "
                "applied (see the warnings). "
            )
        else:
            text += (
                "Its horizontal / vertical constraints were NOT applied (see the "
                "warnings), so a single dimension can shear it. "
            )
        missing = ", ".join(f"{r['dimension']} {r['value_mm']:g} mm" for r in refused)
        return text + (
            f"Do not redraw it: add the missing dimension ({missing}) with "
            "catia_sketch_constraint (type 'length' on one line), or ignore it if the "
            "drawing does not need it."
        )

    def _orient(self, line: dict[str, Any], horizontal: bool) -> str | None:
        """Horizontal / vertical constraint on a line. Returns the
        constraint name, or None (with a warning) when CATIA refuses both
        the single-element form and the form against the sketch axis."""
        constraints = self._active_sketch.Constraints
        code = self._CST_HORIZONTALITY if horizontal else self._CST_VERTICALITY
        reference = self._ref(line["obj"])
        try:
            cst = constraints.AddMonoEltCst(code, reference)
        except Exception as first:
            try:
                axis = self._ref(self._axis_item("h_axis" if horizontal else "v_axis"))
                cst = constraints.AddBiEltCst(code, reference, axis)
            except Exception as second:
                self._note(
                    f"'{line['id']}' could not be constrained "
                    f"{'horizontal' if horizontal else 'vertical'} ({first}; {second})."
                )
                return None
        self._equations += 1
        return com_name(cst, "constraint")

    def _tangent(self, a: dict[str, Any], b: dict[str, Any]) -> str | None:
        try:
            cst = self._active_sketch.Constraints.AddBiEltCst(
                self._CST_TANGENCY, self._ref(a["obj"]), self._ref(b["obj"])
            )
        except Exception as e:
            self._note(f"Tangency between '{a['id']}' and '{b['id']}' was refused ({e}).")
            return None
        self._equations += 1
        return com_name(cst, "constraint")

    # ── Entities ──

    @staticmethod
    def _plan_entity(index: int, spec: dict[str, Any], alias: str | None = None) -> dict[str, Any]:
        """Validate one entity spec and normalise it. Pure: no COM."""
        if not isinstance(spec, dict):
            raise InvalidArgument(f"entities[{index}] must be an object.")
        kind = spec.get("type")
        where = f"entities[{index}] ({kind})"
        if kind not in _ENTITY_KEYS:
            raise InvalidArgument(
                f"entities[{index}]: unknown type {kind!r}. Use one of {', '.join(ENTITY_TYPES)}."
            )
        extra = set(spec) - _ENTITY_KEYS[kind] - {"type", "id", "construction"}
        if extra:
            raise InvalidArgument(
                f"{where}: {', '.join(sorted(extra))} do(es) not apply to a {kind}. "
                f"Accepted: {', '.join(sorted(_ENTITY_KEYS[kind]))}."
            )
        alias = spec.get("id") or alias or f"e{index + 1}"
        if not _ALIAS.match(str(alias)) or alias in _SPECIAL_REFS:
            raise InvalidArgument(
                f"{where}: id {alias!r} must be letters, digits and underscores, and not "
                "'origin' / 'h_axis' / 'v_axis'."
            )

        def need(key: str) -> Any:
            if key not in spec:
                raise InvalidArgument(f"{where}: '{key}' is required.")
            return spec[key]

        def number(key: str, default: float | None = None) -> float:
            if key not in spec and default is not None:
                return default
            return _finite(need(key), f"{where}: {key}")

        plan: dict[str, Any] = {
            "type": kind,
            "alias": alias,
            "construction": bool(spec.get("construction", False)),
        }
        if kind in ("line", "slot"):
            a = [number("x1"), number("y1")]
            b = [number("x2"), number("y2")]
            if _dist(a, b) <= _TOLERANCE_MM:
                raise InvalidArgument(f"{where}: the two points coincide.")
            plan.update(a=a, b=b)
            if kind == "slot":
                plan["width"] = _positive(need("width"), f"{where}: width")
            plan["parts"] = ["line1", "line2", "arc1", "arc2"] if kind == "slot" else []
        elif kind in ("rectangle", "centered_rectangle"):
            if kind == "rectangle":
                xs = sorted((number("x1"), number("x2")))
                ys = sorted((number("y1"), number("y2")))
            else:
                cx, cy = number("cx", 0.0), number("cy", 0.0)
                hw = _positive(need("width"), f"{where}: width") / 2
                hh = _positive(need("height"), f"{where}: height") / 2
                xs, ys = [cx - hw, cx + hw], [cy - hh, cy + hh]
            if xs[1] - xs[0] <= _TOLERANCE_MM or ys[1] - ys[0] <= _TOLERANCE_MM:
                raise InvalidArgument(f"{where}: the rectangle has no width or no height.")
            plan.update(xs=xs, ys=ys, dimensions=bool(spec.get("dimensions", True)))
            plan["parts"] = ["bottom", "right", "top", "left"]
        elif kind == "circle":
            plan.update(
                center=[number("cx", 0.0), number("cy", 0.0)],
                radius=_positive(need("radius"), f"{where}: radius"),
            )
            plan["parts"] = []
        elif kind == "arc":
            plan["parts"] = []
            if "mid" in spec:
                unused = {"cx", "cy", "radius", "start_angle", "end_angle", "clockwise"} & set(spec)
                if unused:
                    raise InvalidArgument(
                        f"{where}: a 3-point arc takes start, mid and end only "
                        f"(remove {', '.join(sorted(unused))})."
                    )
                plan.update(
                    _three_point_arc(
                        _xy(need("start"), f"{where}: start"),
                        _xy(spec["mid"], f"{where}: mid"),
                        _xy(need("end"), f"{where}: end"),
                    )
                )
            elif "start" in spec or "end" in spec:
                unused = {"radius", "start_angle", "end_angle"} & set(spec)
                if unused:
                    raise InvalidArgument(
                        f"{where}: a center-start-end arc takes cx, cy, start, end "
                        f"(remove {', '.join(sorted(unused))})."
                    )
                center = [number("cx"), number("cy")]
                start = _xy(need("start"), f"{where}: start")
                end = _xy(need("end"), f"{where}: end")
                radius = _dist(center, start)
                if radius <= _TOLERANCE_MM:
                    raise InvalidArgument(f"{where}: start coincides with the center.")
                if abs(_dist(center, end) - radius) > 1e-3:
                    raise InvalidArgument(
                        f"{where}: start and end are not at the same distance from the "
                        f"center ({radius:g} vs {_dist(center, end):g} mm)."
                    )
                angles = [
                    math.degrees(math.atan2(p[1] - center[1], p[0] - center[0])) for p in (start, end)
                ]
                clockwise = bool(spec.get("clockwise", False))
                if clockwise:
                    angles.reverse()
                plan.update(
                    center=center,
                    radius=radius,
                    start_angle=angles[0],
                    end_angle=angles[1],
                    reversed=clockwise,
                )
            else:
                if "clockwise" in spec:
                    raise InvalidArgument(
                        f"{where}: 'clockwise' applies to a center-start-end arc; with "
                        "angles the arc runs counter-clockwise from start_angle to end_angle."
                    )
                plan.update(
                    center=[number("cx"), number("cy")],
                    radius=_positive(need("radius"), f"{where}: radius"),
                    start_angle=number("start_angle"),
                    end_angle=number("end_angle"),
                )
        elif kind == "ellipse":
            major = _positive(need("major_radius"), f"{where}: major_radius")
            minor = _positive(need("minor_radius"), f"{where}: minor_radius")
            if minor > major:
                raise InvalidArgument(f"{where}: minor_radius is larger than major_radius.")
            plan.update(
                center=[number("cx", 0.0), number("cy", 0.0)],
                major=major,
                minor=minor,
                angle=number("angle", 0.0),
            )
            plan["parts"] = []
        elif kind == "polygon":
            sides = need("sides")
            if isinstance(sides, bool) or not isinstance(sides, int) or not 3 <= sides <= 64:
                raise InvalidArgument(f"{where}: sides must be an integer from 3 to 64.")
            radius = _positive(need("radius"), f"{where}: radius")
            if not spec.get("inscribed", True):
                radius = radius / math.cos(math.pi / sides)
            center = [number("cx", 0.0), number("cy", 0.0)]
            first = number("angle", 0.0)
            plan.update(
                points=[_polar(center, radius, first + 360.0 * k / sides) for k in range(sides)],
                closed=True,
                center=center,
                circumradius=radius,
            )
            plan["parts"] = [str(k + 1) for k in range(sides)]
        elif kind in ("polyline", "spline"):
            raw = need("points")
            if not isinstance(raw, (list, tuple)) or len(raw) < 2:
                raise InvalidArgument(f"{where}: 'points' needs at least 2 points.")
            points = [_xy(p, f"{where}: points[{k}]") for k, p in enumerate(raw)]
            closed = bool(spec.get("closed", False))
            if closed and len(points) < 3:
                raise InvalidArgument(f"{where}: a closed {kind} needs at least 3 points.")
            for k in range(len(points) - 1):
                if _dist(points[k], points[k + 1]) <= _TOLERANCE_MM:
                    raise InvalidArgument(f"{where}: points[{k}] and points[{k + 1}] coincide.")
            if closed and _dist(points[0], points[-1]) <= _TOLERANCE_MM:
                raise InvalidArgument(
                    f"{where}: the last point repeats the first; drop it, 'closed' closes the {kind}."
                )
            plan.update(points=points, closed=closed)
            segments = len(points) if closed else len(points) - 1
            plan["parts"] = [str(k + 1) for k in range(segments)] if kind == "polyline" else []
        else:  # point
            plan.update(xy=[number("x"), number("y")])
            plan["parts"] = []
        return plan

    @staticmethod
    def _planned_refs(plan: dict[str, Any]) -> set[str]:
        alias = plan["alias"]
        if plan["parts"]:
            return {f"{alias}.{part}" for part in plan["parts"]}
        return {alias}

    def _link_report(
        self, what: str, records: list[dict[str, Any]], vertices: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Whether the curves of a composite really share the vertex points.

        Creating the points proves nothing: CATIA can refuse the StartPoint /
        EndPoint put (UNVERIFIED live on 3DEXPERIENCE). `connected` is True
        only when every curve end took its point. A vertex no curve took is
        a stray point: it is deleted (or, when the delete is refused, made
        construction geometry) and not reported as a point of the entity.
        """
        if not vertices:
            return {"connected": False, "points": [], "unconnected_ends": []}
        open_ends = [
            {"id": r["id"], "role": role}
            for r in records
            for role in ("start", "end")
            if role not in r["points"]
        ]
        used = {pid for r in records for pid in r["points"].values()}
        deleted, kept = [], []
        for vertex in vertices:
            if vertex["id"] in used:
                continue
            if self._delete(vertex["obj"]):
                self._records.pop(vertex["id"], None)
                deleted.append(vertex["id"])
            else:
                self._set_construction(vertex, True)
                kept.append(vertex["id"])
        if open_ends:
            reason = next(
                (
                    text
                    for r in records
                    for text in r.get("unattached", {}).values()
                ),
                "no reason given",
            )
            ends = len(records) * 2
            if len(open_ends) == ends:
                text = (
                    f"The {what} is {len(records)} unconnected curves: CATIA refused every "
                    f"shared end point ({reason}). The ends only coincide by coordinates"
                )
            else:
                text = (
                    f"The {what} is not fully connected: CATIA refused the shared end "
                    f"point at {len(open_ends)} of {ends} curve ends ("
                    + ", ".join(f"{e['id']}.{e['role']}" for e in open_ends)
                    + f"; {reason}). Those ends only coincide by coordinates"
                )
            text += (
                ", so a dimension edit can open the profile; no orientation / tangency "
                "constraints were added. Join the ends with catia_sketch_constraint "
                "(type 'coincident' on '<id>.end' and '<id>.start') if the profile "
                "must stay closed."
            )
            if deleted:
                text += f" Unused corner points deleted: {', '.join(deleted)}."
            if kept:
                text += (
                    f" Unused corner points could not be deleted and were made "
                    f"construction geometry: {', '.join(kept)}."
                )
            self._note(text)
        return {
            "connected": not open_ends,
            "points": [v["id"] for v in vertices if v["id"] in used],
            "unconnected_ends": open_ends,
        }

    def _build_chain(
        self, points: list[list[float]], closed: bool, construction: bool
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        vertices = self._vertices(points)
        count = len(points)
        lines = []
        for k in range(count if closed else count - 1):
            j = (k + 1) % count
            lines.append(
                self._new_line(
                    points[k],
                    points[j],
                    vertices[k] if vertices else None,
                    vertices[j] if vertices else None,
                    construction=construction,
                    quiet=True,
                )
            )
        return lines, vertices or []

    def _build(self, plan: dict[str, Any]) -> dict[str, Any]:
        """Draw one planned entity. Returns its summary: type, ids, parts
        (composites), points (shared vertices) and constraints added."""
        kind, construction = plan["type"], plan["construction"]
        summary: dict[str, Any] = {"ref": plan["alias"], "type": kind}
        records: list[dict[str, Any]] = []
        parts: dict[str, str] = {}
        vertices: list[dict[str, Any]] = []
        constraints: list[dict[str, Any]] = []
        link: dict[str, Any] | None = None

        if kind == "line":
            records = [self._new_line(plan["a"], plan["b"], construction=construction)]
            summary["length_mm"] = _r(_dist(plan["a"], plan["b"]))
        elif kind in ("rectangle", "centered_rectangle"):
            (x1, x2), (y1, y2) = plan["xs"], plan["ys"]
            corners = [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]
            records, vertices = self._build_chain(corners, True, construction)
            parts = dict(zip(plan["parts"], (r["id"] for r in records), strict=True))
            width, height = x2 - x1, y2 - y1
            link = self._link_report("rectangle", records, vertices)
            summary.update(width_mm=_r(width), height_mm=_r(height), connected=link["connected"])
            if plan["dimensions"]:
                # Field-proven recipe first; orientation constraints after. A
                # refused dimension must not skip them: without them the
                # rectangle is a free four-bar linkage.
                added, refused = self._dimension_lines(
                    [("width", records[0]["obj"], width), ("height", records[1]["obj"], height)]
                )
                constraints.extend(added)
                if refused:
                    summary["failed_dimensions"] = refused
            if link["connected"]:
                for record, horizontal in zip(records, (True, False, True, False), strict=True):
                    name = self._orient(record, horizontal)
                    if name:
                        constraints.append(
                            {
                                "name": name,
                                "type": "horizontal" if horizontal else "vertical",
                                "refs": [record["id"]],
                            }
                        )
            elif not vertices:
                self._note(
                    "The rectangle is four unconnected lines (no shared corner points); "
                    "no horizontal / vertical constraints were added."
                )
        elif kind in ("polyline", "polygon"):
            records, vertices = self._build_chain(plan["points"], plan["closed"], construction)
            parts = dict(zip(plan["parts"], (r["id"] for r in records), strict=True))
            link = self._link_report(kind, records, vertices)
            summary.update(closed=plan["closed"], connected=link["connected"])
            if kind == "polygon":
                summary["circumradius_mm"] = _r(plan["circumradius"])
        elif kind == "circle":
            records = [self._new_circle(plan["center"], plan["radius"], construction=construction)]
            summary["radius_mm"] = _r(plan["radius"])
        elif kind == "arc":
            record = self._new_arc(
                plan["center"], plan["radius"], plan["start_angle"], plan["end_angle"],
                construction=construction,
            )
            records = [record]
            ccw_start, ccw_end = _pt(record["def"]["start"]), _pt(record["def"]["end"])
            summary.update(center_mm=_pt(plan["center"]), radius_mm=_r(plan["radius"]))
            if plan.get("reversed"):
                # CATIA stores an arc counter-clockwise: the element's own
                # start is the point the caller gave as `end`.
                summary.update(
                    start_mm=ccw_end,
                    end_mm=ccw_start,
                    reversed=True,
                    ccw_start_mm=ccw_start,
                    ccw_end_mm=ccw_end,
                )
            else:
                summary.update(start_mm=ccw_start, end_mm=ccw_end)
        elif kind == "ellipse":
            records = [
                self._new_ellipse(
                    plan["center"], plan["major"], plan["minor"], plan["angle"],
                    construction=construction,
                )
            ]
        elif kind == "slot":
            records, link, constraints = self._build_slot(plan)
            parts = dict(zip(plan["parts"], (r["id"] for r in records), strict=True))
            summary.update(width_mm=_r(plan["width"]), connected=link["connected"])
        elif kind == "spline":
            record = self._new_spline(plan["points"], plan["closed"], construction=construction)
            records = [record]
            summary["closed"] = plan["closed"]
            if plan["closed"]:
                summary["closure"] = record["def"]["closure"]
        else:  # point
            records = [self._new_point(plan["xy"], construction=construction)]

        summary["ids"] = [r["id"] for r in records]
        if len(records) == 1 and not parts:
            summary["id"] = records[0]["id"]
        if parts:
            summary["parts"] = parts
        if link is not None:
            if link["points"]:
                summary["points"] = link["points"]
            if link["unconnected_ends"]:
                summary["unconnected_ends"] = link["unconnected_ends"]
        if constraints:
            summary["constraints"] = constraints
        if construction:
            summary["construction"] = True
        return summary

    def _build_slot(
        self, plan: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], dict[str, Any], list[dict[str, Any]]]:
        c1, c2, radius = plan["a"], plan["b"], plan["width"] / 2
        construction = plan["construction"]
        theta = math.degrees(math.atan2(c2[1] - c1[1], c2[0] - c1[0]))
        a, d = _polar(c1, radius, theta + 90), _polar(c1, radius, theta - 90)
        b, c = _polar(c2, radius, theta + 90), _polar(c2, radius, theta - 90)
        vertices = self._vertices([a, b, c, d])
        pa, pb, pc, pd = vertices if vertices else (None, None, None, None)
        line1 = self._new_line(a, b, pa, pb, construction=construction, quiet=True)
        line2 = self._new_line(c, d, pc, pd, construction=construction, quiet=True)
        # Each arc runs counter-clockwise around its centre, on the far side.
        arc1 = self._new_arc(
            c1, radius, theta + 90, theta + 270, pa, pd, construction=construction, quiet=True
        )
        arc2 = self._new_arc(
            c2, radius, theta - 90, theta + 90, pc, pb, construction=construction, quiet=True
        )
        link = self._link_report("slot", [line1, line2, arc1, arc2], vertices or [])
        constraints = []
        if link["connected"]:
            for line, arc in ((line1, arc1), (line1, arc2), (line2, arc1), (line2, arc2)):
                name = self._tangent(line, arc)
                if name:
                    constraints.append(
                        {"name": name, "type": "tangent", "refs": [line["id"], arc["id"]]}
                    )
        return [line1, line2, arc1, arc2], link, constraints

    def _draw_one(self, kind: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """A single-entity draw tool: same builders as catia_sketch_draw."""
        plan = self._plan_entity(0, {"type": kind, **arguments}, alias="e1")
        self._ensure_sketch_open()
        try:
            summary = self._build(plan)
        except CATIAToolError:
            raise
        except Exception as e:
            raise CATIAToolError(
                f"Drawing the {kind} failed: {e}. Inspect the sketch with "
                "catia_sketch_get_geometry before retrying.",
                modified=None,
            ) from e
        summary.pop("ref", None)
        data = {"sketch": self._sketch_name(), **summary}
        if summary.get("failed_dimensions"):
            error = CATIAToolError(
                self._dimension_failure_text(summary), code="CONSTRAINT_FAILED", modified=None
            )
            error.data = data
            raise error
        return self._ok(self._entity_text(plan, summary), data)

    @staticmethod
    def _entity_text(plan: dict[str, Any], summary: dict[str, Any]) -> str:
        kind = plan["type"]
        ids = ", ".join(summary["ids"])
        if kind == "line":
            a, b = plan["a"], plan["b"]
            return f"Line created from ({a[0]:g}, {a[1]:g}) to ({b[0]:g}, {b[1]:g}) mm [{ids}]"
        if kind in ("rectangle", "centered_rectangle"):
            (x1, x2), (y1, y2) = plan["xs"], plan["ys"]
            text = (
                f"Rectangle created from ({x1:g}, {y1:g}) to ({x2:g}, {y2:g}) mm "
                f"[{x2 - x1:.1f} x {y2 - y1:.1f} mm]"
            )
            dims = [c for c in summary.get("constraints", []) if "dimension" in c]
            if dims:
                text += "; constraints: " + ", ".join(
                    f"{c['dimension']} {c['value_mm']:g} mm ('{c['name']}')" for c in dims
                )
            return text
        if kind == "circle":
            c = plan["center"]
            return f"Circle created at ({c[0]:g}, {c[1]:g}) with radius {plan['radius']:g} mm [{ids}]"
        if kind == "arc":
            c = plan["center"]
            return (
                f"Arc created at ({c[0]:g}, {c[1]:g}), radius={plan['radius']:g} mm, "
                f"from {plan['start_angle']:g}° to {plan['end_angle']:g}° [{ids}]"
            )
        if kind == "spline":
            return (
                f"Spline created through {len(plan['points'])} points"
                + (" (closed)" if plan["closed"] else "")
                + f" [{ids}]"
            )
        if kind == "point":
            return f"Point created at ({plan['xy'][0]:g}, {plan['xy'][1]:g}) mm [{ids}]"
        return f"{kind.capitalize()} created [{ids}]"

    # ── Addressing elements ──

    def _adopt(self, obj: Any, name: str | None = None) -> dict[str, Any]:
        """A record for an element that exists in the sketch but was not
        drawn in this session (reopened sketch, server restart)."""
        kind = _GEO_TYPES.get(safe_get(obj, "GeometricType"), "unknown")
        definition = self._read_definition(obj, kind) or {}
        if kind == "circle" and not definition.get("closed", True):
            kind = "arc"
        key = name or com_name(obj, "")
        if key and key in self._records:
            return self._records[key]
        record = self._register(obj, kind, definition)
        self._dof_known = False
        return record

    def _lookup(self, text: str, aliases: dict[str, str | None]) -> dict[str, Any] | None:
        """The record for an alias of this call or an element id; None when
        nothing is named so."""
        if text in aliases:
            target = aliases[text]
            if target is None:
                raise InvalidArgument(
                    f"'{text}' is a composite entity; reference one of its parts "
                    f"(for example '{text}.1' or '{text}.bottom', as listed in data.entities)."
                )
            return self._records[target]
        if text in self._records:
            return self._records[text]
        try:
            obj = self._active_sketch.GeometricElements.Item(text)
        except Exception:
            return None
        if obj is None:
            return None
        return self._adopt(obj, text)

    @staticmethod
    def _caller_point_ref(text: Any, reversed_arcs: set[str]) -> Any:
        """'eN.start' / 'eN.end' of an arc of this call mean the points the
        caller gave as `start` / `end`. CATIA stores an arc counter-clockwise,
        so for an arc drawn clockwise the element's own start is the caller's
        end: swap the role for those aliases. Element-id refs
        ('Circle.1.start') are not touched: they follow CATIA's direction,
        as catia_sketch_get_geometry reports it."""
        if not isinstance(text, str) or not reversed_arcs:
            return text
        base, separator, role = text.strip().replace(":", ".").rpartition(".")
        if separator and base in reversed_arcs and role in ("start", "end"):
            return f"{base}.{'end' if role == 'start' else 'start'}"
        return text

    def _target(self, text: str, aliases: dict[str, str | None] | None = None) -> dict[str, Any]:
        """Resolve a reference string to {"ref", "obj", "kind", "record"}."""
        aliases = aliases or {}
        if not isinstance(text, str) or not text.strip():
            raise InvalidArgument("An element reference must be a non-empty string.")
        text = text.strip()
        if text in _SPECIAL_REFS:
            try:
                obj = self._axis_item(text)
            except Exception as e:
                raise UnsupportedCapability(
                    f"The sketch axis element '{text}' is not reachable ({e})."
                ) from e
            return {
                "ref": text,
                "obj": obj,
                "kind": "point" if text == "origin" else "line",
                "record": None,
                "fixed": True,
            }
        record = self._lookup(text, aliases)
        if record is not None:
            return {"ref": text, "obj": record["obj"], "kind": record["kind"], "record": record}
        base, separator, role = text.replace(":", ".").rpartition(".")
        if separator and role in _POINT_ROLES and base:
            owner = self._lookup(base, aliases)
            if owner is not None:
                point = self._role_point(owner, role)
                return {"ref": text, "obj": point["obj"], "kind": "point", "record": point}
        raise ObjectNotFound(
            f"No sketch element '{text}'. Use the ids returned by the draw tools or "
            "catia_sketch_get_geometry (a point of an element is '<id>.start', "
            "'<id>.end' or '<id>.center'; the axes are 'origin', 'h_axis', 'v_axis')."
        )

    def _role_point(self, owner: dict[str, Any], role: str) -> dict[str, Any]:
        """The start / end / center point of an element, as a record. A
        centre (or end) that has no point object yet gets one."""
        valid = {
            "line": ("start", "end"),
            "arc": ("start", "end", "center"),
            "circle": ("center",),
            "ellipse": ("center",),
            "spline": ("start", "end"),
        }.get(owner["kind"], ())
        if role not in valid:
            raise InvalidArgument(
                f"'{owner['id']}' is a {owner['kind']}: it has no '{role}' point"
                + (f" (available: {', '.join(valid)})." if valid else ".")
            )
        known = owner["points"].get(role)
        if known and known in self._records:
            return self._records[known]
        existing = safe_get(owner["obj"], _POINT_ROLES[role])
        if existing is not None:
            name = com_name(existing, "")
            if name and name in self._records:
                record = self._records[name]
            else:
                record = self._register(existing, "point", {}, dof=0, role="vertex")
            owner["points"][role] = record["id"]
            return record
        definition = owner["def"] or self._read_definition(owner["obj"], owner["kind"]) or {}
        xy = definition.get(role)
        if xy is None:
            raise UnsupportedCapability(
                f"The {role} point of '{owner['id']}' has no point object and its "
                "coordinates could not be read; it cannot be referenced."
            )
        point = self._new_point(list(xy), role="vertex")
        if not self._attach(owner, role, point):
            raise UnsupportedCapability(
                f"CATIA refused a point object as the {role} of '{owner['id']}'; it "
                "cannot be referenced."
            )
        return point

    # ── Constraints (public) ──

    @staticmethod
    def _check_constraint(index: int, spec: dict[str, Any]) -> dict[str, Any]:
        """Validate a constraint spec (type, number of refs, value). Pure."""
        where = f"constraints[{index}]"
        if not isinstance(spec, dict):
            raise InvalidArgument(f"{where} must be an object.")
        ctype = _CONSTRAINT_ALIASES.get(spec.get("type"), spec.get("type"))
        if ctype not in _CONSTRAINT_RULES:
            raise InvalidArgument(
                f"{where}: unknown constraint type {spec.get('type')!r}. Use one of "
                f"{', '.join(CONSTRAINT_TYPES)}."
            )
        refs = spec.get("refs")
        if not isinstance(refs, (list, tuple)) or not all(isinstance(r, str) and r for r in refs):
            raise InvalidArgument(f"{where}: 'refs' must be a list of element references.")
        counts, value_rule = _CONSTRAINT_RULES[ctype]
        if len(refs) not in counts:
            wanted = " or ".join(str(c) for c in counts)
            raise InvalidArgument(
                f"{where}: '{ctype}' takes {wanted} reference(s), got {len(refs)}."
            )
        if len(set(refs)) != len(refs):
            raise InvalidArgument(f"{where}: the same element is referenced twice.")
        value = spec.get("value")
        if value_rule == "required" and value is None:
            raise InvalidArgument(f"{where}: '{ctype}' requires a 'value'.")
        if value_rule == "none" and value is not None:
            raise InvalidArgument(f"{where}: '{ctype}' takes no 'value'.")
        if value is not None:
            value = _finite(value, f"{where}: value")
            if ctype in ("length", "radius", "diameter", "equal") and value <= 0:
                raise InvalidArgument(f"{where}: a {ctype} must be greater than 0.")
            if ctype == "distance" and value < 0:
                raise InvalidArgument(f"{where}: a distance cannot be negative.")
        return {"type": ctype, "refs": list(refs), "value": value}

    def _count_equations(self, ctype: str, targets: list[dict[str, Any]]) -> None:
        """Bookkeeping for the degree-of-freedom estimate."""
        if ctype == "coincident":
            self._equations += 2 if all(t["kind"] == "point" for t in targets) else 1
        elif ctype in ("concentric", "symmetric", "midpoint", "equal"):
            self._equations += 2
        elif ctype == "fix":
            record = targets[0]["record"]
            if record is None:
                return  # the sketch axes are fixed already
            if not record["fix_dof"]:
                self._dof_known = False
            self._equations += record["fix_dof"]
        else:
            self._equations += 1

    def _apply_constraint(
        self, ctype: str, targets: list[dict[str, Any]], value: float | None
    ) -> dict[str, Any]:
        """Create one constraint. Raises whatever CATIA raises."""
        constraints = self._active_sketch.Constraints
        refs = [self._ref(t["obj"]) for t in targets]
        result: dict[str, Any] = {"type": ctype, "refs": [t["ref"] for t in targets]}
        cst: Any

        if ctype in ("horizontal", "vertical"):
            code = self._CST_HORIZONTALITY if ctype == "horizontal" else self._CST_VERTICALITY
            try:
                cst = constraints.AddMonoEltCst(code, refs[0])
            except Exception:
                axis = self._ref(self._axis_item("h_axis" if ctype == "horizontal" else "v_axis"))
                cst = constraints.AddBiEltCst(code, refs[0], axis)
                result["form"] = "against the sketch axis"
        elif ctype == "fix":
            cst = constraints.AddMonoEltCst(self._CST_REFERENCE, refs[0])
            try:
                # Fix-in-space needs the reference type set explicitly
                # (CatConstraintReferenceType: fix in space = 1).
                cst.ReferenceType = 1
            except Exception:
                pass
        elif ctype in self._BI_CODES:
            cst = constraints.AddBiEltCst(self._BI_CODES[ctype], refs[0], refs[1])
        elif ctype == "symmetric":
            cst = constraints.AddTriEltCst(self._CST_SYMMETRY, refs[0], refs[1], refs[2])
        elif ctype in ("length", "distance") and len(refs) == 1:
            # A single-element distance is a length dimension in CATIA.
            cst = constraints.AddMonoEltCst(self._CST_LENGTH, refs[0])
            result.update(type="length", value_mm=value, value_readback_mm=self._drive(cst, value))
        elif ctype == "distance":
            cst = constraints.AddBiEltCst(self._CST_DISTANCE, refs[0], refs[1])
            result.update(value_mm=value, value_readback_mm=self._drive(cst, value))
        elif ctype == "angle":
            cst = constraints.AddBiEltCst(self._CST_ANGLE, refs[0], refs[1])
            result.update(value_deg=value, value_readback_deg=self._drive(cst, value))
        elif ctype in ("radius", "diameter"):
            radius = value if ctype == "radius" else value / 2
            cst = constraints.AddMonoEltCst(self._CST_RADIUS, refs[0])
            result.update(radius_mm=radius, value_readback_mm=self._drive(cst, radius))
            if ctype == "diameter":
                result.update(diameter_mm=value, stored_as="radius constraint of half the diameter")
        elif ctype == "equal":
            return self._apply_equal(targets, refs, value, result)
        else:  # pragma: no cover - guarded by _check_constraint
            raise InvalidArgument(f"Unknown constraint type: {ctype}")

        result["name"] = com_name(cst, "constraint")
        self._count_equations(ctype, targets)
        return result

    def _apply_equal(
        self,
        targets: list[dict[str, Any]],
        refs: list[Any],
        value: float | None,
        result: dict[str, Any],
    ) -> dict[str, Any]:
        """'Equal' has no CatConstraintType: dimension both elements (length
        for lines, radius for circles and arcs) and drive the second
        dimension from the first with a formula. UNVERIFIED live."""
        kinds = {t["kind"] for t in targets}
        if kinds <= {"line"}:
            code, label = self._CST_LENGTH, "length"
        elif kinds <= {"circle", "arc"}:
            code, label = self._CST_RADIUS, "radius"
        else:
            raise UnsupportedCapability(
                "'equal' needs two lines (equal length) or two circles / arcs (equal "
                f"radius); got {' and '.join(t['kind'] for t in targets)}.",
                modified=False,
            )
        if value is None:
            definition = (targets[0]["record"] or {}).get("def") or {}
            if label == "length" and "start" in definition:
                value = _dist(definition["start"], definition["end"])
            elif label == "radius" and "radius" in definition:
                value = float(definition["radius"])
            else:
                raise InvalidArgument(
                    "'equal' needs a 'value' here: the size of the first element is "
                    "not known to this server."
                )
        constraints = self._active_sketch.Constraints
        first = constraints.AddMonoEltCst(code, refs[0])
        self._drive(first, value)
        second = constraints.AddMonoEltCst(code, refs[1])
        readback = self._drive(second, value)
        self._equations += 2
        names = [com_name(first, "constraint"), com_name(second, "constraint")]
        result.update(
            name=names[1],
            names=names,
            dimension=label,
            value_mm=value,
            value_readback_mm=readback,
        )
        part = self._owner_part()
        try:
            source = str(first.Dimension.Name)
            formula = part.Relations.CreateFormula(
                f"Equal_{names[1]}".replace("\\", "_"),
                "catia_sketch_constraint equal",
                second.Dimension,
                f"`{source}`",
            )
            result["formula"] = com_name(formula, "formula")
            result["linked"] = True
        except Exception as e:
            result["linked"] = False
            raise CATIAToolError(
                f"'equal' was applied as two driving {label} dimensions of {value:g} mm "
                f"({names[0]}, {names[1]}), but the formula linking them was refused "
                f"({e}): they are equal now, not linked. Keep them in step yourself, or "
                "link them with catia_set_formula.",
                code="UNSUPPORTED_CAPABILITY",
                modified=True,
            ) from e
        return result

    def _add_constraint(self, args: dict[str, Any]) -> dict[str, Any]:
        refs = args.get("refs")
        indices = [args.get("geometry_index_1"), args.get("geometry_index_2")]
        legacy = refs is None
        if not legacy and any(i is not None for i in indices):
            raise InvalidArgument("Pass 'refs' or the deprecated geometry_index_1/2, not both.")
        if legacy:
            ctype = _CONSTRAINT_ALIASES.get(args.get("type"), args.get("type"))
            if indices[0] is None:
                raise InvalidArgument(
                    f"Constraint type '{ctype}' requires 'refs' (or the deprecated "
                    "'geometry_index_1')."
                )
            refs = [f"#{i}" for i in indices if i is not None]
        spec = self._check_constraint(0, {"type": args["type"], "refs": refs, "value": args.get("value")})
        self._ensure_sketch_open()
        if legacy:
            geometry = self._active_sketch.GeometricElements
            targets = []
            for index in (i for i in indices if i is not None):
                try:
                    obj = geometry.Item(index)
                except Exception as e:
                    raise ObjectNotFound(
                        f"The sketch has no element at index {index} ({e}). See "
                        "catia_sketch_get_geometry."
                    ) from e
                record = self._adopt(obj)
                targets.append(
                    {"ref": record["id"], "obj": obj, "kind": record["kind"], "record": record}
                )
            self._note("geometry_index_1/2 are deprecated; pass element ids in 'refs'.")
        else:
            targets = [self._target(ref) for ref in spec["refs"]]
        try:
            created = self._apply_constraint(spec["type"], targets, spec["value"])
        except CATIAToolError:
            raise
        except Exception as e:
            raise CATIAToolError(
                f"CATIA refused the {spec['type']} constraint on "
                f"{', '.join(t['ref'] for t in targets)}: {e}",
                code="CONSTRAINT_FAILED",
                modified=None,
            ) from e
        data = {
            "sketch": self._sketch_name(),
            "constraint": created,
            "constraint_status": self._constraint_status(),
        }
        label = created["type"].capitalize()
        if "value_deg" in created:
            message = f"{label} constraint '{created['name']}' added: {created['value_deg']:g} deg"
        elif "diameter_mm" in created:
            message = (
                f"Diameter constraint '{created['name']}' added: {created['diameter_mm']:g} mm "
                f"(stored as radius {created['radius_mm']:g} mm)"
            )
        elif "radius_mm" in created:
            message = f"{label} constraint '{created['name']}' added: {created['radius_mm']:g} mm"
        elif "value_mm" in created:
            message = f"{label} constraint '{created['name']}' added: {created['value_mm']:g} mm"
        else:
            message = f"{label} constraint '{created['name']}' added"
        return self._ok(message, data)

    # ── Status ──

    def _session_curves(self) -> list[dict[str, Any]]:
        return [
            {"kind": r["kind"], **r["def"]}
            for r in self._records.values()
            if r["kind"] in ("line", "arc", "circle", "ellipse", "spline")
            and not r["construction"]
            and r["def"]
        ]

    def _session_profile(self) -> dict[str, Any] | None:
        curves = self._session_curves()
        if not curves:
            return None
        return analyse_profile(
            curves, "coordinates of the elements drawn or read in this session, as drawn"
        )

    def _constraint_status(self) -> dict[str, Any]:
        """What can be said about how constrained the sketch is.

        The automation Sketch object documents no solving status; the
        members probed below exist on no release this was checked against
        and are read only in case a release exposes one. `state` is
        therefore usually 'unknown', and never guessed. The estimate counts
        equations for a sketch drawn entirely by this server."""
        status: dict[str, Any] = {"state": "unknown", "source": None}
        sketch = self._active_sketch
        try:
            constraints = sketch.Constraints
            status["constraint_count"] = int(constraints.Count)
        except Exception:
            constraints = None
        if constraints is not None:
            for member, key in (
                ("BrokenConstraintsCount", "broken_constraints"),
                ("UnUpdatedConstraintsCount", "not_updated_constraints"),
            ):
                value = safe_get(constraints, member)
                if isinstance(value, int) and not isinstance(value, bool):
                    status[key] = value
            if status.get("broken_constraints"):
                status.update(state="inconsistent", source="Constraints.BrokenConstraintsCount")
        for member in ("SolvingStatus", "ConstraintStatus"):
            value = safe_get(sketch, member) if name_exists(sketch, member) else None
            if isinstance(value, str) and value:
                status.update(state=value.lower(), source=f"Sketch.{member}")
                break
            if isinstance(value, int) and not isinstance(value, bool):
                status.update(solving_status_raw=value, source=f"Sketch.{member} (raw, unmapped)")
                break
        if status["source"] is None:
            status["reason"] = (
                "CATIA automation exposes no sketch solving status; check the colours in "
                "the Sketcher (white = under-constrained, green = fixed, purple = over-"
                "constrained) with catia_screenshot when it matters"
            )
        if self._dof_known and self._records:
            free = sum(r["dof"] for r in self._records.values()) - self._equations
            status["estimate"] = {
                "free_degrees_of_freedom": free,
                "state": "under" if free > 0 else ("iso" if free == 0 else "over"),
                "basis": (
                    "counted (element freedoms minus constraint equations) for the "
                    "elements and constraints this server created; ignores redundant "
                    "constraints, so CATIA's solver is authoritative"
                ),
            }
        return status

    # ── catia_sketch_draw ──

    def _sketch_draw(self, args: dict[str, Any]) -> dict[str, Any]:
        entity_specs = list(args.get("entities") or [])
        constraint_specs = list(args.get("constraints") or [])
        create = "plane" in args or "support" in args
        close = bool(args.get("close", False))
        if not (entity_specs or constraint_specs or create or close):
            raise InvalidArgument(
                "Nothing to do: pass 'entities', 'constraints', 'plane' / 'support' or 'close'."
            )

        # 1. Validate everything before the first COM mutation.
        plans = [self._plan_entity(i, spec) for i, spec in enumerate(entity_specs)]
        planned: set[str] = set()
        composites: set[str] = set()
        for plan in plans:
            names = self._planned_refs(plan)
            if plan["alias"] in composites or plan["alias"] in planned or names & planned:
                raise InvalidArgument(f"Entity id '{plan['alias']}' is used twice.")
            planned |= names
            if plan["parts"]:
                composites.add(plan["alias"])
        checked = [self._check_constraint(i, spec) for i, spec in enumerate(constraint_specs)]
        external: list[str] = []
        for index, spec in enumerate(checked):
            for ref in spec["refs"]:
                if ref in _SPECIAL_REFS or ref in planned:
                    continue
                if ref in composites:
                    raise InvalidArgument(
                        f"constraints[{index}]: '{ref}' is a composite entity; reference "
                        f"one of its parts ({', '.join(sorted(n for n in planned if n.startswith(ref + '.')))})."
                    )
                base, _, role = ref.replace(":", ".").rpartition(".")
                if role in _POINT_ROLES and base in planned:
                    continue
                if create:
                    raise InvalidArgument(
                        f"constraints[{index}]: '{ref}' is not an entity of this call "
                        "(the sketch is new, so nothing else exists in it)."
                    )
                external.append(ref)
        plane = args.get("plane")
        if plane is not None and not args.get("support") and str(plane).lower() not in PLANE_MAP:
            raise InvalidArgument(f"Unknown plane '{plane}'. Use 'xy', 'yz', or 'zx'.")

        # 2. The sketch.
        data: dict[str, Any] = {}
        if create:
            created = self._create_sketch(args.get("plane", "xy"), args.get("support"))
            data.update(created["data"])
            data["sketch_created"] = True
        else:
            self._ensure_sketch_open()
            for ref in external:
                self._target(ref)  # ObjectNotFound before anything is drawn
            data.update(sketch=self._sketch_name(), sketch_created=False)

        # 3. Entities, then constraints.
        aliases: dict[str, str | None] = {}
        reversed_arcs: set[str] = set()
        entities: list[dict[str, Any]] = []
        known = set(self._records)
        try:
            for plan in plans:
                known = set(self._records)
                summary = self._build(plan)
                entities.append(summary)
                if "parts" in summary:
                    aliases[plan["alias"]] = None
                    for part_name, element_id in summary["parts"].items():
                        aliases[f"{plan['alias']}.{part_name}"] = element_id
                else:
                    aliases[plan["alias"]] = summary["ids"][0]
                if plan.get("reversed"):
                    reversed_arcs.add(plan["alias"])
        except Exception as e:
            index = len(entities)
            kind = plans[index]["type"]
            drawn = ", ".join(i for s in entities for i in s["ids"]) or "nothing"
            partial = [name for name in self._records if name not in known]
            skipped = [plan["alias"] for plan in plans[index + 1 :]]
            context = f"Drawn before it: {drawn}. "
            if partial:
                context += (
                    f"entities[{index}] itself left {', '.join(partial)} in the sketch "
                    "(incomplete, without its constraints). "
                )
            if skipped:
                context += (
                    f"entities[{index + 1}..{len(plans) - 1}] ({', '.join(skipped)}) were "
                    "not attempted. "
                )
            if checked:
                context += f"None of the {len(checked)} constraint(s) was attempted. "
            context += (
                f"The sketch '{self._sketch_name()}' is still open"
                + (" and was not closed" if close else "")
                + "; inspect it with catia_sketch_get_geometry before retrying."
            )
            details = {
                "sketch": self._sketch_name(),
                "sketch_created": create,
                "open": True,
                "failed_entity_index": index,
                "failed_entity": {"ref": plans[index]["alias"], "type": kind},
                "entities": entities,
                "partial_element_ids": partial,
                "not_attempted_entities": skipped,
                "not_attempted_constraints": len(checked),
            }
            modified = True if (create or entities or partial) else None
            if isinstance(e, CATIAToolError):
                # Same type and code; the batch context is added to it.
                e.args = (f"entities[{index}] ({kind}): {e} {context}",)
                e.data = {**(getattr(e, "data", None) or {}), **details}
                e.modified = modified
                raise
            error = CATIAToolError(
                f"Drawing entities[{index}] ({kind}) failed: {e}. {context}", modified=modified
            )
            error.data = details
            raise error from e

        applied: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for index, spec in enumerate(checked):
            try:
                targets = [
                    self._target(self._caller_point_ref(ref, reversed_arcs), aliases)
                    for ref in spec["refs"]
                ]
                applied.append({"index": index, **self._apply_constraint(spec["type"], targets, spec["value"])})
            except Exception as e:
                failed.append(
                    {"index": index, "type": spec["type"], "refs": spec["refs"], "error": str(e)}
                )

        data["entities"] = entities
        data["constraints"] = applied
        profile = self._session_profile()
        if profile is not None:
            data["profile"] = profile
        data["constraint_status"] = self._constraint_status()

        # 4. Close.
        failed_dimensions = [
            {"entity_index": position, "ref": summary["ref"], **refusal}
            for position, summary in enumerate(entities)
            for refusal in summary.get("failed_dimensions", [])
        ]
        if failed or failed_dimensions:
            data["open"] = True
            reasons = []
            if failed_dimensions:
                data["failed_dimensions"] = failed_dimensions
                first = next(s for s in entities if s.get("failed_dimensions"))
                reasons.append(
                    f"entities[{failed_dimensions[0]['entity_index']}] "
                    f"({first['type']} '{first['ref']}'): {self._dimension_failure_text(first)}"
                )
            if failed:
                data["failed_constraints"] = failed
                reasons.append(
                    f"{len(failed)} of {len(checked)} constraint(s) were refused by CATIA "
                    f"(first: constraints[{failed[0]['index']}] {failed[0]['type']}: "
                    f"{failed[0]['error']})."
                )
            return operation_result(
                tool=self._tool,
                ok=False,
                code="CONSTRAINT_FAILED",
                message=(
                    " ".join(reasons)
                    + f" The {len(entities)} entities and the other "
                    f"constraints were created; sketch '{data['sketch']}' was left open"
                    + (" ('close' was not applied)." if close else ".")
                ),
                data=data,
                modified=True,
                warnings=list(self._notes),
            )
        if close:
            closed = self._close_sketch()
            data["open"] = False
            data["closed"] = True
            self._notes = list(closed["warnings"])
        else:
            data["open"] = True
        elements = sum(len(s["ids"]) for s in entities)
        message = (
            f"Sketch '{data['sketch']}': {len(entities)} entit{'y' if len(entities) == 1 else 'ies'} "
            f"({elements} element(s)), {len(applied)} constraint(s)"
            + (", created" if create else "")
            + (", closed" if close else ", open")
        )
        if profile is not None:
            message += f"; profile {'closed' if profile['closed'] else 'NOT closed'}"
        return self._ok(message, data)

    # ── Reading geometry back ──

    def _read_definition(self, obj: Any, kind: str) -> dict[str, Any] | None:
        """Coordinates of an element read from CATIA (mm), or None when the
        read fails. Point2D.GetCoordinates, Curve2D.GetEndPoints,
        Circle2D.GetCenter / Radius, Ellipse2D.MajorRadius / MinorRadius:
        from the automation reference, UNVERIFIED live."""
        app = self.conn.app
        try:
            if kind in ("point", "control_point"):
                x, y = call_fill_array(app, obj, "GetCoordinates", 2)
                return {"x": x, "y": y}
            if kind == "line":
                ends = call_fill_array(app, obj, "GetEndPoints", 4)
                return {"start": ends[0:2], "end": ends[2:4]}
            if kind in ("circle", "arc", "ellipse"):
                definition: dict[str, Any] = {"center": call_fill_array(app, obj, "GetCenter", 2)}
                if kind == "ellipse":
                    definition["major_radius"] = float(obj.MajorRadius)
                    definition["minor_radius"] = float(obj.MinorRadius)
                else:
                    definition["radius"] = float(obj.Radius)
                try:
                    ends = call_fill_array(app, obj, "GetEndPoints", 4)
                except Exception:
                    return definition  # open or closed: not known
                if _dist(ends[0:2], ends[2:4]) > _TOLERANCE_MM:
                    definition["start"], definition["end"] = ends[0:2], ends[2:4]
                else:
                    definition["closed"] = True
                return definition
            if kind == "spline":
                ends = call_fill_array(app, obj, "GetEndPoints", 4)
                if _dist(ends[0:2], ends[2:4]) <= _TOLERANCE_MM:
                    return {"closed": True}
                return {"start": ends[0:2], "end": ends[2:4]}
        except Exception:
            return None
        return None

    def _definition(self, record: dict[str, Any]) -> dict[str, Any]:
        """Current coordinates of a recorded element: read back when CATIA
        answers, else as drawn."""
        fresh = self._read_definition(record["obj"], record["kind"])
        if fresh:
            record["def"] = {**record["def"], **fresh}
        if not record["def"]:
            raise UnsupportedCapability(
                f"The coordinates of '{record['id']}' could not be read from CATIA; this "
                "operation needs them.",
                modified=False,
            )
        return record["def"]

    @staticmethod
    def _public_definition(kind: str, definition: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if "x" in definition:
            out["x_mm"], out["y_mm"] = _r(definition["x"]), _r(definition["y"])
        for key in ("start", "end", "center"):
            if key in definition:
                out[f"{key}_mm"] = _pt(definition[key])
        for key in ("radius", "major_radius", "minor_radius"):
            if key in definition:
                out[f"{key}_mm"] = _r(definition[key])
        if "angle_deg" in definition:
            out["angle_deg"] = _r(definition["angle_deg"])
        if kind == "line" and "start" in definition:
            out["length_mm"] = _r(_dist(definition["start"], definition["end"]))
        if definition.get("closed"):
            out["closed"] = True
        if "points" in definition:
            out["points_mm"] = [_pt(p) for p in definition["points"]]
        return out

    def _get_geometry(self, *, coordinates: bool = True, limit: int = 300) -> dict[str, Any]:
        self._ensure_sketch_open()
        sketch = self._active_sketch
        geom = sketch.GeometricElements
        total = int(geom.Count)

        elements: list[dict[str, Any]] = []
        curves: list[dict[str, Any]] = []
        as_drawn = 0
        for i in range(1, min(total, limit) + 1):
            elem = geom.Item(i)
            name = com_name(elem, f"element#{i}")
            record = self._records.get(name)
            raw_type = safe_get(elem, "GeometricType")
            kind = record["kind"] if record else _GEO_TYPES.get(raw_type, "unknown")
            info: dict[str, Any] = {"id": name, "index": i, "name": name, "type": kind}
            if isinstance(raw_type, int) and not isinstance(raw_type, bool):
                info["geometric_type"] = raw_type
            construction = safe_get(elem, "Construction")
            if isinstance(construction, bool):
                info["construction"] = construction
            elif record:
                info["construction"] = record["construction"]
            definition = None
            if coordinates and kind not in ("axis", "unknown"):
                definition = self._read_definition(elem, kind)
            if definition is None and record and record["def"]:
                definition = record["def"]
                info["coordinates_source"] = "as drawn (not read back)"
                as_drawn += 1
            if definition:
                if kind == "circle" and "start" in definition:
                    kind = info["type"] = "arc"
                info.update(self._public_definition(kind, definition))
            if record:
                for role, point_id in record["points"].items():
                    info[f"{role}_point"] = point_id
            if kind in ("line", "arc", "circle", "ellipse", "spline") and not info.get("construction"):
                curves.append({"kind": kind, **(definition or {})})
            elements.append(info)

        listed: list[dict[str, Any]] = []
        try:
            constraints = sketch.Constraints
            count = int(constraints.Count)
        except Exception:
            constraints, count = None, 0
        for i in range(1, min(count, limit) + 1):
            cst = constraints.Item(i)
            row: dict[str, Any] = {"index": i, "name": com_name(cst, f"constraint#{i}")}
            code = safe_get(cst, "Type")
            if isinstance(code, int) and not isinstance(code, bool):
                row["type"] = self._CST_NAMES.get(code, f"type_{code}")
            dimension = safe_get(cst, "Dimension")
            value = safe_get(dimension, "Value") if dimension is not None else None
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                row["value"] = _r(value)
            status = safe_get(cst, "Status")
            if isinstance(status, int) and not isinstance(status, bool):
                row["status_raw"] = status
            listed.append(row)

        data: dict[str, Any] = {
            "sketch": self._sketch_name(),
            "elements": elements,
            "count": len(elements),
            "total": total,
            "truncated": total > len(elements),
            "units": "mm",
            "constraints": listed,
        }
        if curves and not data["truncated"]:
            basis = "coordinates read back from CATIA"
            if not coordinates or as_drawn:
                basis = "coordinates as drawn in this session (not all read back)"
            data["profile"] = analyse_profile(curves, basis)
        data["constraint_status"] = self._constraint_status()
        if not elements:
            return self._ok("No geometry elements in the active sketch", data, modified=False)
        return self._ok(
            f"Sketch '{data['sketch']}': {len(elements)} element(s), {len(listed)} constraint(s)",
            data,
            modified=False,
        )

    # ── Operations ──

    def _operation(self, args: dict[str, Any]) -> dict[str, Any]:
        operation = args["operation"]
        if operation not in _OPERATION_KEYS:
            raise InvalidArgument(f"Unknown operation '{operation}'. Use one of {', '.join(OPERATIONS)}.")
        extra = set(args) - _OPERATION_KEYS[operation] - {"operation"}
        if extra:
            raise InvalidArgument(
                f"{', '.join(sorted(extra))} do(es) not apply to '{operation}'. Accepted: "
                f"{', '.join(sorted(_OPERATION_KEYS[operation]))}."
            )
        refs = list(args["refs"])
        if len(set(refs)) != len(refs):
            raise InvalidArgument("'refs' lists the same element twice.")
        self._ensure_sketch_open()
        construction = bool(args.get("construction", False))
        if operation in ("project", "intersect"):
            data = self._op_project(operation, refs, construction)
        elif operation == "corner":
            if "radius" not in args:
                raise InvalidArgument("corner: 'radius' is required.")
            data = self._op_corner(
                refs, _positive(args["radius"], "radius"), bool(args.get("constrain", True))
            )
        elif operation == "offset":
            distance = _finite(args.get("distance"), "distance")
            if distance == 0:
                raise InvalidArgument("offset: 'distance' cannot be 0.")
            data = self._op_offset(refs, distance, construction)
        elif operation == "mirror":
            if not args.get("axis"):
                raise InvalidArgument("mirror: 'axis' is required ('h_axis', 'v_axis' or a line id).")
            data = self._op_mirror(refs, args["axis"], bool(args.get("constrain", True)), construction)
        else:
            data = self._op_trim(refs, args.get("end"))
        data = {"sketch": self._sketch_name(), "operation": operation, **data}
        profile = self._session_profile()
        if profile is not None:
            data["profile"] = profile
        created = data.get("created", [])
        return self._ok(
            f"{operation.capitalize()} done in sketch '{data['sketch']}'"
            + (f": created {', '.join(created)}" if created else ""),
            data,
        )

    def _after_mutation(self, operation: str, error: Exception) -> CATIAToolError:
        if isinstance(error, CATIAToolError):
            error.modified = None
            return error
        return CATIAToolError(
            f"The {operation} failed part-way: {error}. Inspect the sketch with "
            "catia_sketch_get_geometry before retrying.",
            modified=None,
        )

    def _op_project(self, operation: str, refs: list[str], construction: bool) -> dict[str, Any]:
        factory = self._active_factory
        many, one = (
            ("CreateProjections", "CreateProjection")
            if operation == "project"
            else ("CreateIntersections", "CreateIntersection")
        )
        has_many, has_one = name_exists(factory, many), name_exists(factory, one)
        if not (has_many or has_one):
            raise UnsupportedCapability(
                f"Factory2D exposes neither {many} nor {one} in this CATIA session; "
                f"'{operation}' is not supported here."
            )
        part = self._owner_part()
        references = [(name, element_or_face_reference(self.conn, part, name)) for name in refs]
        created: list[str] = []
        sources: dict[str, list[str]] = {}
        try:
            for name, reference in references:
                produced: list[Any] = []
                if has_many:
                    try:
                        collection = getattr(factory, many)(reference)
                        produced = [collection.Item(i) for i in range(1, int(collection.Count) + 1)]
                    except Exception:
                        if not has_one:
                            raise
                if not produced and has_one:
                    single = getattr(factory, one)(reference)
                    produced = [single] if single is not None else []
                ids = []
                for obj in produced:
                    kind = _GEO_TYPES.get(safe_get(obj, "GeometricType"), "unknown")
                    definition = self._read_definition(obj, kind) or {}
                    if kind == "circle" and "start" in definition:
                        kind = "arc"
                    # Associative with the 3D element: no free degrees of freedom.
                    record = self._register(obj, kind, definition, dof=0)
                    if construction:
                        self._set_construction(record, True)
                    ids.append(record["id"])
                if not ids:
                    self._note(f"'{name}' produced no sketch element.")
                sources[name] = ids
                created.extend(ids)
        except Exception as e:
            raise self._after_mutation(operation, e) from e
        if not created:
            raise CATIAToolError(
                f"The {operation} produced no sketch element for {', '.join(refs)}.",
                code="FEATURE_NO_EFFECT",
                modified=None,
            )
        return {"created": created, "by_source": sources}

    def _line_target(self, ref: str, operation: str) -> dict[str, Any]:
        target = self._target(ref)
        if target["kind"] != "line" or target["record"] is None:
            raise UnsupportedCapability(
                f"{operation}: '{ref}' is a {target['kind']}"
                + (" (a sketch axis)" if target["record"] is None else "")
                + "; only lines drawn in the sketch are supported.",
                modified=False,
            )
        return target["record"]

    def _retire_point(self, point_id: str | None) -> str | None:
        """A shared point no curve uses any more would stay in the profile
        as a stray point: make it construction geometry."""
        if not point_id or point_id not in self._records:
            return None
        if any(point_id in r["points"].values() for r in self._records.values()):
            return None
        self._set_construction(self._records[point_id], True)
        return point_id

    def _op_corner(self, refs: list[str], radius: float, constrain: bool) -> dict[str, Any]:
        if len(refs) != 2:
            raise InvalidArgument("corner: 'refs' must name the two lines that meet at the corner.")
        first, second = (self._line_target(ref, "corner") for ref in refs)
        da, db = self._definition(first), self._definition(second)
        shared = [
            (ra, rb)
            for ra in ("start", "end")
            for rb in ("start", "end")
            if _dist(da[ra], db[rb]) <= 1e-3
        ]
        if len(shared) != 1:
            raise InvalidArgument(
                f"corner: '{refs[0]}' and '{refs[1]}' do not share exactly one end point."
            )
        ra, rb = shared[0]
        corner = da[ra]
        far_a = da["end" if ra == "start" else "start"]
        far_b = db["end" if rb == "start" else "start"]
        len_a, len_b = _dist(corner, far_a), _dist(corner, far_b)
        u = [(far_a[0] - corner[0]) / len_a, (far_a[1] - corner[1]) / len_a]
        v = [(far_b[0] - corner[0]) / len_b, (far_b[1] - corner[1]) / len_b]
        theta = math.acos(max(-1.0, min(1.0, u[0] * v[0] + u[1] * v[1])))
        if theta < 1e-6 or math.pi - theta < 1e-6:
            raise InvalidArgument("corner: the two lines are collinear.")
        setback = radius / math.tan(theta / 2)
        if setback >= min(len_a, len_b) - _TOLERANCE_MM:
            raise InvalidArgument(
                f"corner: radius {radius:g} mm needs {setback:g} mm on each line, but the "
                f"shorter one is {min(len_a, len_b):g} mm."
            )
        t1 = [corner[0] + u[0] * setback, corner[1] + u[1] * setback]
        t2 = [corner[0] + v[0] * setback, corner[1] + v[1] * setback]
        bis = math.hypot(u[0] + v[0], u[1] + v[1])
        reach = radius / math.sin(theta / 2)
        center = [corner[0] + (u[0] + v[0]) / bis * reach, corner[1] + (u[1] + v[1]) / bis * reach]
        a1 = math.degrees(math.atan2(t1[1] - center[1], t1[0] - center[0]))
        a2 = math.degrees(math.atan2(t2[1] - center[1], t2[0] - center[0]))
        first_is_start = (a2 - a1) % 360.0 <= 180.0

        old_a, old_b = first["points"].get(ra), second["points"].get(rb)
        try:
            p1 = self._new_point(t1, role="vertex")
            p2 = self._new_point(t2, role="vertex")
            if first_is_start:
                arc = self._new_arc(center, radius, a1, a2, p1, p2)
            else:
                arc = self._new_arc(center, radius, a2, a1, p2, p1)
            if not (self._attach(first, ra, p1) and self._attach(second, rb, p2)):
                raise CATIAToolError(
                    "The corner arc was drawn, but CATIA refused the new end points of "
                    "the lines: they still run to the old corner.",
                    modified=None,
                )
            first["def"][ra], second["def"][rb] = t1, t2
            retired = [p for p in {self._retire_point(old_a), self._retire_point(old_b)} if p]
            constraints = []
            if constrain:
                for line in (first, second):
                    name = self._tangent(line, arc)
                    if name:
                        constraints.append(name)
        except Exception as e:
            raise self._after_mutation("corner", e) from e
        data: dict[str, Any] = {
            "created": [arc["id"], p1["id"], p2["id"]],
            "arc": arc["id"],
            "radius_mm": _r(radius),
            "center_mm": _pt(center),
            "tangent_points_mm": [_pt(t1), _pt(t2)],
            "shortened": [first["id"], second["id"]],
            "tangency_constraints": constraints,
        }
        if retired:
            data["old_corner_points_made_construction"] = retired
        self._note(
            "The lines were shortened by giving them new end points; a length dimension "
            "on either line now measures the shortened line."
        )
        return data

    def _op_offset(self, refs: list[str], distance: float, construction: bool) -> dict[str, Any]:
        jobs: list[tuple[str, dict[str, Any]]] = []
        for ref in refs:
            target = self._target(ref)
            record = target["record"]
            if record is None or target["kind"] not in ("line", "circle", "arc"):
                raise UnsupportedCapability(
                    f"offset: '{ref}' is a {target['kind']}; lines, circles and arcs are "
                    "supported (nothing was changed).",
                    modified=False,
                )
            definition = dict(self._definition(record))
            if target["kind"] == "line":
                a, b = definition["start"], definition["end"]
                length = _dist(a, b)
                n = [-(b[1] - a[1]) / length * distance, (b[0] - a[0]) / length * distance]
                definition = {"start": [a[0] + n[0], a[1] + n[1]], "end": [b[0] + n[0], b[1] + n[1]]}
            else:
                radius = definition["radius"] + distance
                if radius <= _TOLERANCE_MM:
                    raise InvalidArgument(
                        f"offset: '{ref}' has radius {definition['radius']:g} mm; an offset "
                        f"of {distance:g} mm leaves no circle."
                    )
                definition["radius"] = radius
            jobs.append((target["kind"], definition))
        created = []
        try:
            for kind, definition in jobs:
                if kind == "line":
                    record = self._new_line(definition["start"], definition["end"], construction=construction)
                elif "start" in definition:
                    center = definition["center"]
                    angles = [
                        math.degrees(math.atan2(p[1] - center[1], p[0] - center[0]))
                        for p in (definition["start"], definition["end"])
                    ]
                    record = self._new_arc(
                        center, definition["radius"], angles[0], angles[1], construction=construction
                    )
                else:
                    record = self._new_circle(
                        definition["center"], definition["radius"], construction=construction
                    )
                created.append(record["id"])
        except Exception as e:
            raise self._after_mutation("offset", e) from e
        return {"created": created, "distance_mm": _r(distance), "sources": refs}

    def _op_mirror(
        self, refs: list[str], axis_ref: str, constrain: bool, construction: bool
    ) -> dict[str, Any]:
        axis = self._target(axis_ref)
        if axis["kind"] != "line":
            raise InvalidArgument(f"mirror: axis '{axis_ref}' is a {axis['kind']}, not a line.")
        if axis_ref == "h_axis":
            origin, direction = [0.0, 0.0], [1.0, 0.0]
        elif axis_ref == "v_axis":
            origin, direction = [0.0, 0.0], [0.0, 1.0]
        else:
            definition = self._definition(axis["record"])
            origin = definition["start"]
            length = _dist(definition["start"], definition["end"])
            direction = [
                (definition["end"][0] - origin[0]) / length,
                (definition["end"][1] - origin[1]) / length,
            ]
        axis_angle = math.degrees(math.atan2(direction[1], direction[0]))

        def reflect(p: list[float]) -> list[float]:
            dx, dy = p[0] - origin[0], p[1] - origin[1]
            along = dx * direction[0] + dy * direction[1]
            return [
                2 * (origin[0] + along * direction[0]) - p[0],
                2 * (origin[1] + along * direction[1]) - p[1],
            ]

        jobs: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for ref in refs:
            target = self._target(ref)
            record, kind = target["record"], target["kind"]
            if record is None or kind not in ("point", "line", "circle", "arc", "ellipse", "spline"):
                raise UnsupportedCapability(
                    f"mirror: '{ref}' is a {kind}; points, lines, circles, arcs, ellipses "
                    "and splines are supported (nothing was changed).",
                    modified=False,
                )
            definition = self._definition(record)
            if kind == "spline" and "points" not in definition:
                raise UnsupportedCapability(
                    f"mirror: the control points of spline '{ref}' are not known to this "
                    "server (it was not drawn in this session).",
                    modified=False,
                )
            if kind == "ellipse" and "angle_deg" not in definition:
                raise UnsupportedCapability(
                    f"mirror: the axis angle of ellipse '{ref}' is not known to this server.",
                    modified=False,
                )
            jobs.append((record, definition))

        created: list[str] = []
        constrained: list[str] = []
        try:
            for record, d in jobs:
                kind = record["kind"]
                if kind == "point":
                    copy = self._new_point(reflect([d["x"], d["y"]]), construction=construction or None)
                elif kind == "line":
                    copy = self._new_line(reflect(d["start"]), reflect(d["end"]), construction=construction)
                elif kind == "circle":
                    copy = self._new_circle(reflect(d["center"]), d["radius"], construction=construction)
                elif kind == "arc":
                    center = reflect(d["center"])
                    # A reflection reverses the sense: the mirrored arc runs
                    # counter-clockwise from the image of the old end.
                    angles = [
                        math.degrees(math.atan2(p[1] - center[1], p[0] - center[0]))
                        for p in (reflect(d["end"]), reflect(d["start"]))
                    ]
                    copy = self._new_arc(center, d["radius"], angles[0], angles[1], construction=construction)
                elif kind == "ellipse":
                    copy = self._new_ellipse(
                        reflect(d["center"]), d["major_radius"], d["minor_radius"],
                        2 * axis_angle - d["angle_deg"], construction=construction,
                    )
                else:
                    copy = self._new_spline(
                        [reflect(p) for p in d["points"]], bool(d.get("closed")), construction=construction
                    )
                created.append(copy["id"])
                if constrain and kind in ("point", "line"):
                    try:
                        self._active_sketch.Constraints.AddTriEltCst(
                            self._CST_SYMMETRY,
                            self._ref(record["obj"]),
                            self._ref(copy["obj"]),
                            self._ref(axis["obj"]),
                        )
                        self._equations += 2
                        constrained.append(copy["id"])
                    except Exception as e:
                        self._note(f"Symmetry constraint for '{copy['id']}' was refused ({e}).")
        except Exception as e:
            raise self._after_mutation("mirror", e) from e
        return {
            "created": created,
            "axis": axis_ref,
            "sources": refs,
            "symmetry_constrained": constrained,
        }

    def _op_trim(self, refs: list[str], end: str | None) -> dict[str, Any]:
        if len(refs) != 2:
            raise InvalidArgument("trim: 'refs' must be [line to trim, cutting line].")
        line = self._line_target(refs[0], "trim")
        cutter = self._target(refs[1])
        if cutter["kind"] != "line":
            raise UnsupportedCapability(
                f"trim: the cutting element '{refs[1]}' is a {cutter['kind']}; only a "
                "line (or 'h_axis' / 'v_axis') is supported.",
                modified=False,
            )
        d = self._definition(line)
        if refs[1] == "h_axis":
            c0, c1 = [0.0, 0.0], [1.0, 0.0]
        elif refs[1] == "v_axis":
            c0, c1 = [0.0, 0.0], [0.0, 1.0]
        else:
            cd = self._definition(cutter["record"])
            c0, c1 = cd["start"], cd["end"]
        a, b = d["start"], d["end"]
        r = [b[0] - a[0], b[1] - a[1]]
        s = [c1[0] - c0[0], c1[1] - c0[1]]
        cross = r[0] * s[1] - r[1] * s[0]
        if abs(cross) < 1e-12:
            raise InvalidArgument(f"trim: '{refs[0]}' and '{refs[1]}' are parallel.")
        t = ((c0[0] - a[0]) * s[1] - (c0[1] - a[1]) * s[0]) / cross
        hit = [a[0] + t * r[0], a[1] + t * r[1]]
        if end is None:
            end = "start" if _dist(hit, a) <= _dist(hit, b) else "end"
        other = b if end == "start" else a
        if _dist(hit, other) <= _TOLERANCE_MM:
            raise InvalidArgument(
                f"trim: moving the {end} of '{refs[0]}' to the intersection would leave a "
                "line of no length."
            )
        if _dist(hit, d[end]) <= _TOLERANCE_MM:
            return {
                "created": [],
                "trimmed": line["id"],
                "end": end,
                "intersection_mm": _pt(hit),
                "changed": False,
            }
        old = line["points"].get(end)
        try:
            point = self._new_point(hit, role="vertex")
            if not self._attach(line, end, point):
                raise CATIAToolError(
                    f"CATIA refused the new {end} point of '{line['id']}'; the line is "
                    "unchanged, and a stray point was left at the intersection.",
                    modified=None,
                )
            line["def"][end] = hit
            retired = self._retire_point(old)
        except Exception as e:
            raise self._after_mutation("trim", e) from e
        data: dict[str, Any] = {
            "created": [point["id"]],
            "trimmed": line["id"],
            "end": end,
            "intersection_mm": _pt(hit),
            "changed": True,
            "length_mm": _r(_dist(hit, other)),
        }
        if retired:
            data["old_end_point_made_construction"] = retired
        return data
