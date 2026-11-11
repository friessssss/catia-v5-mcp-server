"""Assembly tools for CATIA V5 and CATIA 3DEXPERIENCE.

V5: Product/Assembly management: add and remove components, constraints
(Fix, Coincidence, Offset, Angle), placement, product structure listing and
the Clash technological object.

3DEXPERIENCE: the product structure is VPMReference / VPMInstance /
VPMOccurrence. Listing and placement work through occurrences and instance
Positions. The automation API lost its add/remove structure methods after
2013x, so components are inserted by copy/paste through the editor
selections (catia_insert_existing_component, catia_add_new_part) and removed
by deleting the occurrence through the editor selection
(catia_remove_component); both are verified by counting child occurrences
before and after. Assembly constraints became engineering connections, which
the documented automation API does not create: the V5 constraint tools fail
there with a typed UNSUPPORTED_CAPABILITY before touching CATIA, and
catia_list_constraints reads the connections instead.

Every tool returns a structured operation_result.

Positions: Position.GetComponents fills an in/out array, which does not
marshal through late-bound COM, so it is read through the
SystemService.Evaluate detour. The 12 components are the X, Y and Z axis
vectors followed by the origin, in mm, relative to the parent reference.
Absolute positions are computed here by composing the relative positions
from the root; they are not read from CATIA.

Interference: only CATIA V5 has a documented automation clash service
(Product.GetTechnologicalObject("Clashes")). Where it is missing (always on
3DEXPERIENCE) catia_check_interference runs a bounding-box pre-check and
says so in the result code (PRECHECK_ONLY), the method and the warnings: it
is never presented as a clash result.

Nested writes: catia_move_component and catia_remove_component only touch an
instance inside a sub-assembly with allow_nested=true, because that edits
the sub-assembly reference for every assembly using it. The write guard then
checks that sub-assembly reference (owner, maturity) instead of the root in
front, through the write_target hook the server calls before the tool runs.

Insertion never closes a window it did not open: the source editor is closed
only when the open added a window; an object that was already open stays
open, and an open that yields no separate editor is refused before anything
is copied.

UNVALIDATED LIVE (no CATIA on the development machine): absolute placement
read-back, removal through Selection.Delete, engineering-connection member
names, the V5 clash enum values, the V5 constraint reference strings, and
the bounding boxes of components measured from an assembly editor.
"""

from __future__ import annotations

import math
from typing import Any

from catia_mcp.automation import call_fill_array, com_name, iter_items, resolves, safe_get
from catia_mcp.connection import PLATFORM_3DX, CATIAConnection
from catia_mcp.errors import (
    AmbiguousTarget,
    CATIAToolError,
    InvalidArgument,
    ObjectNotFound,
    UnsupportedCapability,
    WriteProtected,
    after_mutation,
)
from catia_mcp.plm import TREE_SCAN_CAP, PLMSession, TreeNode, file_alerts_off, walk_tree
from catia_mcp.results import operation_result

IDENTITY_POSITION = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0]
MATRIX_LAYOUT = "[Xx, Xy, Xz, Yx, Yy, Yz, Zx, Zy, Zz, Ox, Oy, Oz]: axis vectors, then origin in mm"

# Read-back tolerances: axis components (unitless) and origin (mm).
AXIS_TOLERANCE = 1e-6
ORIGIN_TOLERANCE_MM = 1e-4

# V5 CatConstraintType values used by Constraints.AddMonoEltCst / AddBiEltCst
# (the same enum catia_mcp/tools/sketcher.py records: Reference=0,
# Distance=1, On=2, Angle=6).
CST_REFERENCE = 0  # fix
CST_DISTANCE = 1  # offset
CST_ON = 2  # coincidence
CST_ANGLE = 6

# V5 SPA clash enums. UNVALIDATED LIVE (from the V5 automation reference).
CLASH_AGAINST_ALL = 1  # catClashComputationTypeAgainstAll
CLASH_BETWEEN_TWO = 2  # catClashComputationTypeBetweenTwo
CLASH_BETWEEN_ALL = 3  # catClashComputationTypeBetweenAll
CLASH_TYPE_CONTACT = 0  # catClashInterferenceTypeContact (contact + clash)
CLASH_TYPE_CLEARANCE = 1  # catClashInterferenceTypeClearance
CONFLICT_TYPES = {0: "clash", 1: "contact", 2: "clearance"}

# Bounds of one interference pre-check.
PRECHECK_MAX_PAIRS = 200
PRECHECK_LEAF_CAP = 40
CHILD_NAMES_CAP = 50

_READ_ONLY = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
_ADDS = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": False,
}

_ELEMENT_HELP = (
    "Geometry of that component the constraint applies to: the name of a published "
    "element (publication, the reliable route), or a CATIA generic name inside the "
    "component. A value containing '/!' is passed to CreateReferenceFromName verbatim."
)


_NESTED_WRITE_TOOLS = ("catia_move_component", "catia_remove_component")


def _same_window(first: Any, second: Any) -> bool:
    """Whether two Window objects are the same window. COM hands out a new
    wrapper per access, so identity alone is not enough: wrappers compare
    equal when they hold the same interface, and a window's caption is
    unique in the session."""
    if first is None or second is None:
        return False
    if first is second:
        return True
    try:
        if first == second:
            return True
    except Exception:  # noqa: BLE001 -- wrappers that cannot be compared: use the caption
        pass
    caption_a = safe_get(first, "Caption")
    caption_b = safe_get(second, "Caption")
    return bool(caption_a) and str(caption_a) == str(caption_b)


def _with_data(error: CATIAToolError, data: dict[str, Any]) -> CATIAToolError:
    """Attach structured data to a typed failure (the server copies
    error.data into the failure result)."""
    error.data = data
    return error


# ── Position math (pure) ──


def compose_position(
    matrix: list[float],
    translation: tuple[float, float, float],
    rotation_deg: tuple[float, float, float],
) -> list[float]:
    """Rotate a component about its own origin, then translate it.

    `matrix` is CATIA's 12-value position: X axis (0-2), Y axis (3-5),
    Z axis (6-8), origin (9-11). The rotation applies about the global X,
    then Y, then Z directions (Q = Rz * Ry * Rx) to each axis vector; the
    origin only moves by the translation.
    """
    rx, ry, rz = (math.radians(a) for a in rotation_deg)
    cx, sx = math.cos(rx), math.sin(rx)
    cy, sy = math.cos(ry), math.sin(ry)
    cz, sz = math.cos(rz), math.sin(rz)
    q = (
        (cy * cz, cz * sx * sy - cx * sz, sx * sz + cx * cz * sy),
        (cy * sz, cx * cz + sx * sy * sz, cx * sy * sz - cz * sx),
        (-sy, cy * sx, cx * cy),
    )
    result = list(matrix)
    for axis in range(3):
        v = matrix[3 * axis: 3 * axis + 3]
        for row in range(3):
            result[3 * axis + row] = q[row][0] * v[0] + q[row][1] * v[1] + q[row][2] * v[2]
    result[9] = matrix[9] + translation[0]
    result[10] = matrix[10] + translation[1]
    result[11] = matrix[11] + translation[2]
    return result


def _rotate(matrix: list[float], vector: list[float]) -> list[float]:
    """Apply the rotation part of a 12-value position (axes are columns)."""
    return [
        matrix[i] * vector[0] + matrix[3 + i] * vector[1] + matrix[6 + i] * vector[2]
        for i in range(3)
    ]


def transform_point(matrix: list[float], point: list[float]) -> list[float]:
    """A point given in the component's frame, expressed in the parent frame."""
    rotated = _rotate(matrix, point)
    return [rotated[i] + matrix[9 + i] for i in range(3)]


def combine_positions(parent: list[float], child: list[float]) -> list[float]:
    """Position of a child in the frame its parent's position is given in."""
    return [
        *_rotate(parent, child[0:3]),
        *_rotate(parent, child[3:6]),
        *_rotate(parent, child[6:9]),
        *transform_point(parent, child[9:12]),
    ]


def validate_position_matrix(values: Any) -> list[float]:
    """12 finite numbers whose axes form a right-handed orthonormal frame
    (a rigid placement: no scaling, shear or mirror), or InvalidArgument."""
    if not isinstance(values, (list, tuple)) or len(values) != 12:
        raise InvalidArgument(f"position_matrix must hold exactly 12 numbers {MATRIX_LAYOUT}.")
    try:
        matrix = [float(v) for v in values]
    except (TypeError, ValueError):
        raise InvalidArgument("position_matrix must hold numbers only.") from None
    if not all(math.isfinite(v) for v in matrix):
        raise InvalidArgument("position_matrix must hold finite numbers.")
    x, y, z = matrix[0:3], matrix[3:6], matrix[6:9]

    def dot(a: list[float], b: list[float]) -> float:
        return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]

    for label, axis in (("X", x), ("Y", y), ("Z", z)):
        if abs(math.sqrt(dot(axis, axis)) - 1.0) > 1e-6:
            raise InvalidArgument(
                f"position_matrix {label} axis is not a unit vector (length "
                f"{math.sqrt(dot(axis, axis)):.6g}); a placement cannot scale the component."
            )
    for label, a, b in (("X and Y", x, y), ("Y and Z", y, z), ("X and Z", x, z)):
        if abs(dot(a, b)) > 1e-6:
            raise InvalidArgument(f"position_matrix {label} axes are not perpendicular.")
    cross = [x[1] * y[2] - x[2] * y[1], x[2] * y[0] - x[0] * y[2], x[0] * y[1] - x[1] * y[0]]
    if dot(cross, z) < 0:
        raise InvalidArgument(
            "position_matrix is left-handed (X x Y points opposite to Z): a placement "
            "cannot mirror the component."
        )
    return matrix


def positions_close(a: list[float], b: list[float]) -> bool:
    return all(abs(a[i] - b[i]) <= AXIS_TOLERANCE for i in range(9)) and all(
        abs(a[i] - b[i]) <= ORIGIN_TOLERANCE_MM for i in range(9, 12)
    )


def position_record(matrix: list[float] | None) -> dict[str, Any] | None:
    if matrix is None:
        return None
    return {
        "matrix": [round(v, 9) + 0.0 for v in matrix],
        "origin_mm": [round(v, 6) + 0.0 for v in matrix[9:12]],
    }


def box_relation(a: dict[str, Any], b: dict[str, Any], clearance_mm: float) -> dict[str, Any]:
    """How two axis-aligned boxes relate. `gaps` are per-axis separations
    (negative = overlap depth); a pre-check verdict, never a clash result."""
    gaps = [max(a["min"][i] - b["max"][i], b["min"][i] - a["max"][i]) for i in range(3)]
    distance = math.sqrt(sum(max(g, 0.0) ** 2 for g in gaps))
    if all(g < 0 for g in gaps):
        verdict = "boxes_overlap"
    elif distance == 0:
        verdict = "boxes_touch"
    elif clearance_mm > 0 and distance <= clearance_mm:
        verdict = "boxes_within_clearance"
    else:
        verdict = "boxes_separated"
    relation: dict[str, Any] = {
        "verdict": verdict,
        "possible_interference": verdict != "boxes_separated",
        "box_distance_mm": round(distance, 6),
    }
    if verdict == "boxes_overlap":
        relation["box_overlap_extent_mm"] = [round(-g, 6) for g in gaps]
    return relation


def _v5_children(product: Any) -> list[Any]:
    try:
        return list(iter_items(product.Products))
    except Exception:
        return []


class AssemblyTools:
    """Tools for assembly (Product) operations in CATIA V5 and 3DEXPERIENCE."""

    # Read by the server's module registry. catia_check_interference never
    # writes into the content it inspects: 3DEXPERIENCE only reads, V5 adds
    # and removes a temporary clash analysis.
    GUARD_EXEMPT = ("catia_check_interference",)

    def __init__(self, connection: CATIAConnection) -> None:
        self.conn = connection
        self.plm = PLMSession(connection)

    def get_tool_definitions(self) -> list[dict[str, Any]]:
        component = {"type": "string", "description": "Instance name of the component"}
        return [
            {
                "name": "catia_add_component",
                "description": (
                    "CATIA V5 only: add an existing CATPart or CATProduct file as a "
                    "component in the active assembly, inserted at the origin (verified by "
                    "the component count). On 3DEXPERIENCE it fails with "
                    "UNSUPPORTED_CAPABILITY: use catia_insert_existing_component "
                    "(database content)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "file_path": {
                            "type": "string",
                            "description": "Full path to the .CATPart or .CATProduct file to add",
                        },
                    },
                    "required": ["file_path"],
                    "additionalProperties": False,
                },
                "annotations": {"title": "Add a V5 file as component", **_ADDS},
            },
            {
                "name": "catia_add_new_part",
                "description": (
                    "Create a new empty Part directly inside the active assembly. "
                    "3DEXPERIENCE: creates a 3D Part (the site's customized part type "
                    "when one was learned, see catia_new_part) and pastes it under the "
                    "active product, verified by the child count; the new part's own "
                    "editor stays open for modeling. Where the site refuses scripted 3D "
                    "Part creation this fails fast with UNSUPPORTED_CAPABILITY (a 3D "
                    "Shape cannot be pasted as a component); insert an existing "
                    "part with catia_insert_existing_component instead."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "Name for the new part component",
                        },
                    },
                    "additionalProperties": False,
                },
                "annotations": {"title": "Add a new part to the assembly", **_ADDS},
            },
            {
                "name": "catia_insert_existing_component",
                "description": (
                    "3DEXPERIENCE only: insert an existing Physical Product / 3D Part from "
                    "the database under the root of the active product (open it, copy, "
                    "paste; verified by the child count). Pass exactly one of title, "
                    "plm_external_id or physical_id (as catia_open_from_database). "
                    "Several matches are refused: pass revision or index. A requested "
                    "revision is checked against the object's read-back revision; another "
                    "revision is never inserted. An identity that cannot be read back "
                    "(physical id or revision) is refused unless allow_unverified=true. "
                    "The source editor is closed again only when this call opened it: an "
                    "object that was already open stays open "
                    "(data.source_was_already_open), and the active product cannot be "
                    "inserted into itself."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "description": "Title (V_Name) of the object to insert"},
                        "plm_external_id": {
                            "type": "string",
                            "description": "Exact PLM_ExternalID (name), no wildcards",
                        },
                        "physical_id": {
                            "type": "string",
                            "pattern": "^[0-9A-Fa-f]{32}$",
                            "description": "3DSpace physical id (32 hex; UNVALIDATED on a live site)",
                        },
                        "revision": {"type": "string", "description": "Optional revision"},
                        "index": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "1-based result index when several objects match",
                        },
                        "allow_unverified": {
                            "type": "boolean",
                            "default": False,
                            "description": (
                                "Insert even when the requested physical id or revision "
                                "cannot be read back from the object found (default false: "
                                "refused, nothing inserted). Check data.source afterwards."
                            ),
                        },
                    },
                    "additionalProperties": False,
                },
                "annotations": {"title": "Insert a database object as component", **_ADDS, "openWorldHint": True},
            },
            {
                "name": "catia_remove_component",
                "description": (
                    "Remove a component instance from the active assembly (the reference "
                    "itself stays in the database / on disk). DESTRUCTIVE: constraints or "
                    "engineering connections on it are lost. Verified by the parent's "
                    "child count. 3DEXPERIENCE: deletes the occurrence through the editor "
                    "selection (UNVALIDATED on a live site; CATIA may show a dialog). Only "
                    "top-level components unless allow_nested=true: removing an instance "
                    "inside a sub-assembly edits that sub-assembly for every assembly "
                    "using it. Not saved until catia_save_document."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "component_name": {
                            "type": "string",
                            "description": (
                                "Instance name, or '/'-separated path from the root "
                                "(as catia_list_components reports in 'path')"
                            ),
                        },
                        "allow_nested": {
                            "type": "boolean",
                            "description": (
                                "Allow removing an instance below the first level, which "
                                "modifies its parent sub-assembly (default false)"
                            ),
                        },
                    },
                    "required": ["component_name"],
                    "additionalProperties": False,
                },
                "annotations": {
                    "title": "Remove a component",
                    "readOnlyHint": False,
                    "destructiveHint": True,
                    "idempotentHint": False,
                    "openWorldHint": False,
                },
            },
            {
                "name": "catia_fix_constraint",
                "description": (
                    "CATIA V5 only: fix a component in place (Fix constraint on the "
                    "component itself). Verified by the constraint count. On 3DEXPERIENCE "
                    "it fails with UNSUPPORTED_CAPABILITY before touching CATIA: "
                    "engineering connections are not creatable through automation (read "
                    "them with catia_list_constraints; place components with "
                    "catia_move_component)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "component_name": {
                            "type": "string",
                            "description": "Instance name of the top-level component to fix",
                        },
                    },
                    "required": ["component_name"],
                    "additionalProperties": False,
                },
                "annotations": {"title": "Fix constraint (V5)", **_ADDS},
            },
            {
                "name": "catia_coincidence_constraint",
                "description": (
                    "CATIA V5 only: Coincidence constraint between one geometry element of "
                    "each of two top-level components (element1 on component1, element2 "
                    "on component2; both required). Verified by the constraint count. "
                    "UNSUPPORTED_CAPABILITY on 3DEXPERIENCE (see catia_fix_constraint)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "component1": component,
                        "component2": component,
                        "element1": {"type": "string", "description": _ELEMENT_HELP},
                        "element2": {"type": "string", "description": _ELEMENT_HELP},
                    },
                    "required": ["component1", "component2", "element1", "element2"],
                    "additionalProperties": False,
                },
                "annotations": {"title": "Coincidence constraint (V5)", **_ADDS},
            },
            {
                "name": "catia_offset_constraint",
                "description": (
                    "CATIA V5 only: Offset (distance) constraint between one face/plane "
                    "element of each of two top-level components. Verified by the "
                    "constraint count; the offset is read back. UNSUPPORTED_CAPABILITY on "
                    "3DEXPERIENCE (see catia_fix_constraint)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "component1": component,
                        "component2": component,
                        "element1": {"type": "string", "description": _ELEMENT_HELP},
                        "element2": {"type": "string", "description": _ELEMENT_HELP},
                        "offset": {
                            "type": "number",
                            "description": "Offset distance in mm",
                        },
                    },
                    "required": ["component1", "component2", "element1", "element2", "offset"],
                    "additionalProperties": False,
                },
                "annotations": {"title": "Offset constraint (V5)", **_ADDS},
            },
            {
                "name": "catia_angle_constraint",
                "description": (
                    "CATIA V5 only: Angle constraint between one element of each of two "
                    "top-level components. Verified by the constraint count; the angle is "
                    "read back. UNSUPPORTED_CAPABILITY on 3DEXPERIENCE (see "
                    "catia_fix_constraint)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "component1": component,
                        "component2": component,
                        "element1": {"type": "string", "description": _ELEMENT_HELP},
                        "element2": {"type": "string", "description": _ELEMENT_HELP},
                        "angle": {
                            "type": "number",
                            "description": "Angle in degrees",
                        },
                    },
                    "required": ["component1", "component2", "element1", "element2", "angle"],
                    "additionalProperties": False,
                },
                "annotations": {"title": "Angle constraint (V5)", **_ADDS},
            },
            {
                "name": "catia_move_component",
                "description": (
                    "Place a component, verified by reading the position back. Either "
                    "RELATIVE: translate by tx/ty/tz (mm) and rotate by rx/ry/rz (degrees "
                    "about the global X, then Y, then Z directions, around the "
                    "component's own origin); or ABSOLUTE: position_matrix sets the full "
                    "12-value position " + MATRIX_LAYOUT + " (a rigid, right-handed "
                    "frame) relative to the component's parent, which is the assembly "
                    "frame for a top-level component. The two modes cannot be combined. "
                    "3DEXPERIENCE: component_name is the instance name (PLM_ExternalID), "
                    "the reference title, or a '/'-separated path. Moving an instance "
                    "inside a sub-assembly edits that sub-assembly for every assembly "
                    "using it: it is refused unless allow_nested=true, and the write guard "
                    "then checks that sub-assembly (owner, maturity; target_id names it)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "component_name": {
                            "type": "string",
                            "description": "Instance name (or '/'-separated path) of the component",
                        },
                        "tx": {"type": "number", "description": "Translation X (mm)", "default": 0},
                        "ty": {"type": "number", "description": "Translation Y (mm)", "default": 0},
                        "tz": {"type": "number", "description": "Translation Z (mm)", "default": 0},
                        "rx": {"type": "number", "description": "Rotation around X (degrees)", "default": 0},
                        "ry": {"type": "number", "description": "Rotation around Y (degrees)", "default": 0},
                        "rz": {"type": "number", "description": "Rotation around Z (degrees)", "default": 0},
                        "position_matrix": {
                            "type": "array",
                            "items": {"type": "number"},
                            "minItems": 12,
                            "maxItems": 12,
                            "description": "Absolute placement: " + MATRIX_LAYOUT,
                        },
                        "allow_nested": {
                            "type": "boolean",
                            "default": False,
                            "description": (
                                "Allow moving an instance inside a sub-assembly (edits that "
                                "sub-assembly for every assembly using it). Default false: "
                                "refused, nothing moved."
                            ),
                        },
                    },
                    "required": ["component_name"],
                    "additionalProperties": False,
                },
                "annotations": {
                    "title": "Move / place a component",
                    "readOnlyHint": False,
                    "destructiveHint": False,
                    "idempotentHint": False,
                    "openWorldHint": False,
                },
            },
            {
                "name": "catia_list_components",
                "description": (
                    "List the components of the active assembly as structured rows in "
                    "pre-order: index, depth, path, parent_path, instance_name, reference "
                    "(3DEXPERIENCE: title, name = PLM_ExternalID, revision, maturity, "
                    "physical_id where readable; V5: part_number), kind, child_count, "
                    "children (instance names), position_relative (to the parent) and "
                    "position_absolute (assembly frame, computed by composing the "
                    "relative positions), each as a 12-value matrix plus origin_mm. "
                    "max_depth 1 (default) lists the first level; page with limit / "
                    "offset (data.next_offset). Read-only."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "max_depth": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 50,
                            "description": "Deepest level listed (default 1 = direct children)",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 500,
                            "description": "Maximum components returned (default 100)",
                        },
                        "offset": {
                            "type": "integer",
                            "minimum": 0,
                            "description": "Pre-order components to skip (default 0)",
                        },
                    },
                    "additionalProperties": False,
                },
                "annotations": {"title": "List assembly components", **_READ_ONLY},
            },
            {
                "name": "catia_list_constraints",
                "description": (
                    "Read the assembly constraints (V5: name, type, status) or the "
                    "engineering connections (3DEXPERIENCE: name plus type, status and "
                    "member constraints where the release exposes them; fields that "
                    "cannot be read are listed, never invented) of the active product. "
                    "Read-only; engineering connections cannot be created through "
                    "automation."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                "annotations": {"title": "List constraints / engineering connections", **_READ_ONLY},
            },
            {
                "name": "catia_check_interference",
                "description": (
                    "Check components of the active assembly for interference. With "
                    "component1 and component2: that pair; with only component1: it "
                    "against every other top-level component; with neither: every pair "
                    "of top-level components. CATIA V5 with the clash service "
                    "(GetTechnologicalObject('Clashes')): a real clash computation "
                    "(code OK, data.is_clash_result=true; data.interference_found is "
                    "true, false, or null when the service returned conflicts whose type "
                    "could not be classified: treat null as possible interference and "
                    "read data.conflicts). Otherwise, always on "
                    "3DEXPERIENCE, only a BOUNDING-BOX PRE-CHECK (code PRECHECK_ONLY, "
                    "data.is_clash_result=false): overlapping boxes mean possible "
                    "interference, separated boxes make it unlikely, and neither is a "
                    "clash result (boxes come from a vertex sweep that under-reports "
                    "curved solids). Changes nothing on 3DEXPERIENCE; on V5 a temporary "
                    "clash analysis is created and removed."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "component1": {
                            "type": "string",
                            "description": "Instance name or path of the first component (optional)",
                        },
                        "component2": {
                            "type": "string",
                            "description": "Instance name or path of the second component (needs component1)",
                        },
                        "clearance_mm": {
                            "type": "number",
                            "minimum": 0,
                            "description": "Also report pairs closer than this distance (default 0)",
                        },
                        "max_pairs": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": PRECHECK_MAX_PAIRS,
                            "description": "Pre-check only: maximum pairs evaluated (default 100)",
                        },
                    },
                    "additionalProperties": False,
                },
                "annotations": {
                    "title": "Check interference",
                    # False because the V5 clash service creates (and removes)
                    # a temporary analysis object; 3DEXPERIENCE only reads.
                    "readOnlyHint": False,
                    "destructiveHint": False,
                    "idempotentHint": True,
                    "openWorldHint": False,
                },
            },
        ]

    def execute(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        match tool_name:
            case "catia_add_component":
                return self._add_component(arguments["file_path"])
            case "catia_add_new_part":
                return self._add_new_part(arguments.get("name"))
            case "catia_insert_existing_component":
                return self._insert_existing(arguments)
            case "catia_remove_component":
                return self._remove_component(
                    arguments["component_name"], bool(arguments.get("allow_nested", False))
                )
            case "catia_fix_constraint":
                return self._v5_constraint(
                    tool_name, CST_REFERENCE, "Fix", [(arguments["component_name"], None)]
                )
            case "catia_coincidence_constraint":
                return self._v5_constraint(tool_name, CST_ON, "Coincidence", self._pair(arguments))
            case "catia_offset_constraint":
                return self._v5_constraint(
                    tool_name, CST_DISTANCE, "Offset", self._pair(arguments), arguments["offset"], "mm"
                )
            case "catia_angle_constraint":
                return self._v5_constraint(
                    tool_name, CST_ANGLE, "Angle", self._pair(arguments), arguments["angle"], "deg"
                )
            case "catia_move_component":
                return self._move_component(arguments)
            case "catia_list_components":
                return self._list_components(
                    int(arguments.get("max_depth", 1)),
                    int(arguments.get("limit", 100)),
                    int(arguments.get("offset", 0)),
                )
            case "catia_list_constraints":
                return self._list_constraints()
            case "catia_check_interference":
                return self._check_interference(arguments)
            case _:
                raise ValueError(f"Unknown assembly tool: {tool_name}")

    # ── Shared helpers ──

    @staticmethod
    def _ok(
        tool: str,
        message: str,
        data: dict[str, Any],
        *,
        modified: bool | None,
        warnings: list[str] | None = None,
        code: str = "OK",
    ) -> dict[str, Any]:
        return operation_result(
            tool=tool, ok=True, code=code, message=message, data=data, modified=modified, warnings=warnings
        )

    def _read_position(self, position: Any) -> list[float]:
        return call_fill_array(self.conn.app, position, "GetComponents", 12)

    def _constraints_unsupported(self, tool: str) -> None:
        if self.conn.is_3dx:
            raise UnsupportedCapability(
                f"{tool}: 3DEXPERIENCE replaced V5 assembly constraints with engineering "
                "connections, which the documented automation API does not create. "
                "Nothing was changed. Read the existing connections with "
                "catia_list_constraints, position components with catia_move_component "
                "(position_matrix for an absolute placement), or add the connection in "
                "the UI (Assembly Design / Mechanical Systems)."
            )

    def _children(self, obj: Any) -> list[Any]:
        return self.plm.child_occurrences(obj) if self.conn.is_3dx else _v5_children(obj)

    def _label(self, obj: Any) -> str:
        return self.plm.occurrence_name(obj) if self.conn.is_3dx else com_name(obj)

    def _root(self) -> Any:
        return self.conn.root_occurrence() if self.conn.is_3dx else self.conn.get_active_product()

    def _position_holder(self, obj: Any) -> Any:
        """The object whose Position places a component in its parent."""
        if self.conn.is_3dx:
            instance = safe_get(obj, "InstanceOccurrenceOf")
            return instance if instance is not None else obj
        return obj

    def _locate(self, name: str) -> tuple[Any, Any, int]:
        """(component, parent, depth) by instance name, title or path."""
        root = self._root()
        if self.conn.is_3dx:
            return self.plm.locate_occurrence(root, name)
        return self._locate_v5(root, name)

    def _locate_v5(self, root: Any, name: str) -> tuple[Any, Any, int]:
        try:
            return root.Products.Item(name), root, 1
        except Exception:
            pass
        matches: list[tuple[Any, Any, int]] = []

        def visit(product: Any, depth: int) -> None:
            for child in _v5_children(product):
                if com_name(child) == name:
                    matches.append((child, product, depth))
                visit(child, depth + 1)

        visit(root, 1)
        if not matches and "/" in name:
            parent, current, depth = None, root, 0
            for segment in [part for part in name.split("/") if part]:
                found = [c for c in _v5_children(current) if com_name(c) == segment]
                if len(found) != 1:
                    current = None
                    break
                parent, current, depth = current, found[0], depth + 1
            if current is not None and parent is not None:
                return current, parent, depth
        if not matches:
            names = ", ".join(com_name(c) for c in _v5_children(root)) or "none"
            raise ObjectNotFound(
                f"No component named '{name}' in the active assembly. Top-level "
                f"components: {names}. Use catia_list_components."
            )
        if len(matches) > 1:
            raise AmbiguousTarget(
                f"{len(matches)} components are named '{name}'. Use the '/'-separated path "
                "shown by catia_list_components."
            )
        return matches[0]

    # ── Add components ──

    def _add_component(self, file_path: str) -> dict[str, Any]:
        if self.conn.is_3dx:
            raise UnsupportedCapability(
                "catia_add_component adds CATIA V5 files; 3DEXPERIENCE components come "
                "from the database. Nothing was changed. Use "
                "catia_insert_existing_component (title, plm_external_id or physical_id "
                "from catia_search_database / the platform search)."
            )
        product = self.conn.get_active_product()
        products = product.Products
        before = int(products.Count)
        products.AddComponentsFromFiles([file_path], "All")
        with after_mutation():
            after = int(products.Count)
            if after <= before:
                raise CATIAToolError(
                    f"AddComponentsFromFiles returned, but the assembly still has {after} "
                    f"component(s): nothing was added from {file_path}. Check the path and "
                    "that the file is a CATPart or CATProduct.",
                    code="NO_EFFECT",
                    modified=False,
                )
            added = [com_name(products.Item(i)) for i in range(before + 1, after + 1)]
        self.conn.refresh_display()
        return self._ok(
            "catia_add_component",
            f"Component added from: {file_path} ({before} -> {after} components)",
            {"file_path": file_path, "added": added, "children_before": before, "children_after": after},
            modified=True,
        )

    def _add_new_part(self, name: str | None = None) -> dict[str, Any]:
        if self.conn.is_3dx:
            self.conn.ensure_connected()
            return self._paste_under_root(
                "catia_add_new_part", self._create_3d_part, name, "new 3D Part", close_source=False
            )
        product = self.conn.get_active_product()
        products = product.Products
        before = int(products.Count)
        new_product = products.AddNewProduct("Part")
        with after_mutation():
            if name:
                new_product.Name = name
            created = com_name(new_product)
            after = int(products.Count)
        self.conn.refresh_display()
        return self._ok(
            "catia_add_new_part",
            f"New Part component created in assembly: '{created}'",
            {"component": created, "children_before": before, "children_after": after},
            modified=True,
        )

    def _create_3d_part(self) -> None:
        # Same type order and on-disk refusal cache as catia_new_part 'auto'
        # (remembered type, CATIA_MCP_PART_TYPE, customized types of open 3D
        # Parts, '3DPart'), but without the 3D Shape fallback: no paste recipe
        # for a 3D Shape is field-proven, so fail fast (nothing pasted yet).
        try:
            self.plm.create_part("auto", shape_fallback=False)
        except UnsupportedCapability as refusal:
            raise UnsupportedCapability(
                f"{refusal} No new part can be pasted into the assembly; insert an "
                "existing part with catia_insert_existing_component instead.",
                modified=refusal.modified,
            ) from refusal

    def _insert_existing(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        self.conn.require_platform(PLATFORM_3DX, "catia_insert_existing_component")
        selector_args = {k: v for k, v in args.items() if k != "allow_unverified"}
        allow_unverified = bool(args.get("allow_unverified", False))
        entity, matched_by, verified = self.plm.resolve_entity(selector_args, "VPMReference")
        summary = self.plm.summary(entity)
        label = f"'{summary.get('title') or summary.get('name') or args.get(matched_by)}'"
        revision = args.get("revision")
        revision_verified = self.plm.revision_matches(entity, revision) is True if revision else None
        unverified = []
        if matched_by == "physical_id" and not verified:
            unverified.append(
                "its physical id cannot be read back (it is the single result of the "
                "physical-id search)"
            )
        if revision and not revision_verified:
            unverified.append(f"its revision cannot be read back to confirm {revision}")
        if unverified and not allow_unverified:
            raise _with_data(
                UnsupportedCapability(
                f"{label} was found, but " + " and ".join(unverified) + ", so its identity "
                "is not confirmed and nothing was inserted. Pass plm_external_id and "
                "revision of an object whose revision is readable (catia_search_database "
                "lists them), or allow_unverified=true if the user confirms data.source "
                "is the intended object.",
                modified=False,
                ),
                {"source": summary, "matched_by": matched_by},
            )
        self._refuse_self_insertion(summary, label)
        result = self._paste_under_root(
            "catia_insert_existing_component",
            lambda: self.plm.open_entity(entity),
            None,
            label,
            close_source=True,
        )
        result["data"]["source"] = summary
        result["data"]["matched_by"] = matched_by
        if matched_by == "physical_id":
            result["data"]["physical_id_verified"] = bool(verified)
        if revision:
            result["data"]["revision_verified"] = revision_verified
        for reason in unverified:
            result["warnings"].append(
                f"Inserted with allow_unverified: {reason}. Check data.source."
            )
        return result

    def _refuse_self_insertion(self, summary: dict[str, Any], label: str) -> None:
        """A product cannot be pasted into itself; PLMOpen of the active
        product opens no separate editor to copy from."""
        root_reference = self.plm.root_reference()
        if root_reference is None:
            return
        active = self.plm.summary(root_reference)
        same_physical = bool(summary.get("physical_id")) and summary.get("physical_id") == active.get(
            "physical_id"
        )
        same_name = (
            bool(summary.get("name"))
            and summary.get("name") == active.get("name")
            and bool(summary.get("revision"))
            and summary.get("revision") == active.get("revision")
        )
        if same_physical or same_name:
            raise InvalidArgument(
                f"{label} is the active product itself; it cannot be inserted into itself. "
                "Nothing was opened, pasted or closed. Activate the assembly that should "
                "receive it first (catia_activate_document)."
            )

    def _open_windows(self) -> list[Any] | None:
        """The windows open right now, or None when they cannot be listed."""
        try:
            return list(iter_items(self.conn.app.Windows))
        except Exception:
            return None

    def _paste_under_root(
        self, tool: str, open_source: Any, name: str | None, label: str, close_source: bool
    ) -> dict[str, Any]:
        """Open/create the source in its own editor, copy its root occurrence
        and paste it under the target's root occurrence; verify by count.

        The source window is only ever closed when `open_source` added it:
        the windows open before the call are recorded and compared."""
        app = self.conn.app
        target_window = app.ActiveWindow
        target_editor = self.conn.active_editor
        target_root = self.conn.root_occurrence(target_editor)
        before = len(self.plm.child_occurrences(target_root))
        windows_before = self._open_windows()

        open_source()
        # Mutation-wise nothing has happened yet for an insert (an open
        # changes no model); a new part has been created in the session.
        opened_modifies = not close_source
        source_window = app.ActiveWindow
        source_editor = self.conn.active_editor
        windows_after = self._open_windows()
        if _same_window(source_window, target_window) or source_editor is target_editor:
            raise CATIAToolError(
                f"No separate editor became active for {label}: the active window is still "
                "the target assembly (the object is the active product, or the open did "
                "not change the active window). Nothing was pasted and no window was "
                "closed."
                + (" A new part may have been created in the session." if opened_modifies else ""),
                code="NO_EFFECT",
                modified=None if opened_modifies else False,
            )
        already_open = windows_before is not None and any(
            _same_window(source_window, window) for window in windows_before
        )
        grew = (
            None
            if windows_before is None or windows_after is None
            else len(windows_after) > len(windows_before)
        )
        # Closing is only safe for a window this call opened: nothing was
        # edited in it. Unknown (windows not listable) counts as not ours.
        opened_new = not already_open and grew is True
        with after_mutation():
            return self._copy_paste(
                tool,
                app,
                target_window,
                target_editor,
                before,
                name,
                label,
                close_source,
                source_window,
                source_editor,
                opened_new,
            )

    def _copy_paste(
        self,
        tool: str,
        app: Any,
        target_window: Any,
        target_editor: Any,
        before: int,
        name: str | None,
        label: str,
        close_source: bool,
        source_window: Any,
        source_editor: Any,
        opened_new: bool,
    ) -> dict[str, Any]:
        source_root = self.conn.root_occurrence(source_editor)
        if name:
            reference = self.plm.reference_of(source_root)
            if reference is not None:
                self.plm.set_title(reference, name)
        source_sel = source_editor.Selection
        source_sel.Clear()
        source_sel.Add(source_root)
        source_sel.Copy()
        source_sel.Clear()

        target_window.Activate()
        target_root = self.conn.root_occurrence(target_editor)
        target_sel = target_editor.Selection
        target_sel.Clear()
        target_sel.Add(target_root)
        target_sel.Paste()
        target_sel.Clear()

        target_root = self.conn.root_occurrence(target_editor)
        children = self.plm.child_occurrences(target_root)
        source_note = ""
        source_closed: bool | None = None
        already_open = False
        warnings: list[str] = []
        if close_source and opened_new:
            try:
                # Alerts off so a prompt cannot block the COM thread; safe
                # because this call opened the window and edited nothing in it.
                with file_alerts_off(app):
                    source_window.Close()
                source_closed = True
                source_note = " The source editor this call opened was closed again."
            except Exception as error:
                source_closed = False
                source_note = f" The source editor could not be closed and stays open ({error})."
                warnings.append(source_note.strip())
        elif close_source:
            source_closed = False
            already_open = True
            source_note = (
                " The source was already open in its own editor (or the open added no "
                "window) and was left open, with whatever unsaved work it holds."
            )
            warnings.append(source_note.strip())
        else:
            source_note = " The new part's own editor stays open (activate it to model)."
        close_data = {"source_editor_closed": source_closed, "source_was_already_open": already_open}
        if len(children) != before + 1:
            unchanged = len(children) == before
            raise _with_data(
                CATIAToolError(
                f"Paste of {label} under the product did not add exactly one component "
                f"({before} -> {len(children)} children). Inspect the product tree; "
                "nothing was rolled back." + source_note,
                code="NO_EFFECT" if unchanged else "UNEXPECTED_EFFECT",
                modified=None if unchanged else True,
                ),
                {"children_before": before, "children_after": len(children), **close_data},
            )
        new_name = self.plm.occurrence_name(children[-1])
        self.conn.refresh_display()
        return self._ok(
            tool,
            f"Inserted {label} as component '{new_name}' under the active product "
            f"({before} -> {len(children)} children). Not yet saved to the database."
            + source_note,
            {
                "component": new_name,
                "children_before": before,
                "children_after": len(children),
                **close_data,
                "saved": False,
            },
            modified=True,
            warnings=warnings,
        )

    # ── Write guard target ──

    # write_target() names an object inside the active root: the server
    # accepts a target_id naming either one.
    WRITE_TARGET_INSIDE_ACTIVE = True

    def write_target(self, name: str, args: dict[str, Any]) -> Any | None:
        """PLM object a call really writes, for the server's write guard.

        A move or removal inside a sub-assembly modifies that sub-assembly's
        reference, not the root product in front, so the guard must check
        the sub-assembly's owner and maturity. None lets the guard use the
        active editor (top-level writes, V5, and nested calls the tool
        itself refuses for a missing allow_nested)."""
        if name not in _NESTED_WRITE_TOOLS or not self.conn.is_3dx:
            return None
        component_name = args.get("component_name")
        if not component_name or not args.get("allow_nested"):
            return None
        component, parent, depth = self._locate(str(component_name))
        if depth <= 1:
            return None
        reference = self.plm.occurrence_reference(parent)
        if reference is None or not resolves(reference, "GetAttributeValue"):
            raise WriteProtected(
                f"{name} was not run: '{self._label(component)}' sits inside the "
                f"sub-assembly '{self._label(parent)}', whose reference could not be read, "
                "so its owner and maturity are unknown. Nothing was changed. Open that "
                "sub-assembly in its own editor and edit it there."
            )
        return reference

    # ── Remove ──

    def _remove_component(self, name: str, allow_nested: bool) -> dict[str, Any]:
        tool = "catia_remove_component"
        self.conn.ensure_connected()
        component, parent, depth = self._locate(name)
        label = self._label(component)
        if depth > 1 and not allow_nested:
            raise InvalidArgument(
                f"'{label}' sits at depth {depth}, inside a sub-assembly: removing it edits "
                "that sub-assembly for every assembly that uses it. Nothing was removed. "
                "Pass allow_nested=true if that is intended, or open the sub-assembly and "
                "remove it there."
            )
        before = len(self._children(parent))
        if self.conn.is_3dx:
            # UNVALIDATED LIVE: the documented API has no structure-removal
            # method; deleting the occurrence through the editor selection is
            # the scripted equivalent of Delete in the tree.
            selection = self.conn.active_editor.Selection
            selection.Clear()
            selection.Add(component)
            selection.Delete()
            with after_mutation():
                try:
                    selection.Clear()
                except Exception:
                    pass
                if depth == 1:
                    parent = self.conn.root_occurrence()
        else:
            # V5: Products.Remove takes the instance name (or 1-based index).
            parent.Products.Remove(label)
        with after_mutation():
            remaining = self._children(parent)
            after = len(remaining)
            if after == before:
                raise CATIAToolError(
                    f"The removal of '{label}' returned, but its parent still has {after} "
                    "component(s): nothing was removed (CATIA may be showing a dialog, or "
                    "the component is protected).",
                    code="NO_EFFECT",
                    modified=None,
                )
            if after != before - 1:
                raise CATIAToolError(
                    f"Removing '{label}' changed the parent from {before} to {after} "
                    "components instead of removing exactly one. Inspect the product tree "
                    "(catia_list_components); nothing was rolled back.",
                    code="UNEXPECTED_EFFECT",
                    modified=True,
                )
            names = [self._label(c) for c in remaining]
        self.conn.refresh_display()
        warnings = []
        if depth > 1:
            warnings.append(
                "The instance was removed from a sub-assembly: that sub-assembly reference "
                "is now modified and a save writes it too."
            )
        return self._ok(
            tool,
            f"Removed component '{label}' ({before} -> {after} components in its parent). "
            "Not saved: catia_undo restores it; catia_save_document makes it permanent.",
            {
                "removed": label,
                "depth": depth,
                "children_before": before,
                "children_after": after,
                "remaining": names[:CHILD_NAMES_CAP],
                "saved": False,
            },
            modified=True,
            warnings=warnings,
        )

    # ── V5 constraints ──

    @staticmethod
    def _pair(args: dict[str, Any]) -> list[tuple[str, str | None]]:
        return [(args["component1"], args["element1"]), (args["component2"], args["element2"])]

    def _v5_reference(self, product: Any, component: str, element: str | None) -> Any:
        """Reference to a component (element None: the component itself, for
        Fix) or to a named element inside it, through
        Product.CreateReferenceFromName. UNVALIDATED LIVE."""
        try:
            product.Products.Item(component)
        except Exception:
            names = ", ".join(com_name(c) for c in _v5_children(product)) or "none"
            raise ObjectNotFound(
                f"No top-level component named '{component}'. Components: {names}."
            ) from None
        root = com_name(product)
        if element is None:
            path = f"{root}/{component}/!{root}/{component}/"
        elif "/!" in element:
            path = element
        else:
            if not element.strip():
                raise InvalidArgument(f"The element of component '{component}' must not be empty.")
            path = f"{root}/{component}/!{element.strip()}"
        try:
            reference = product.CreateReferenceFromName(path)
        except Exception as error:
            raise ObjectNotFound(
                f"CATIA could not build a reference from '{path}' ({error}). Publish the "
                "element in the component (Tools > Publication) and pass the publication "
                "name, or pass a full reference path containing '/!'."
            ) from error
        if reference is None:
            raise ObjectNotFound(f"CATIA returned no reference for '{path}'.")
        return reference

    def _v5_constraint(
        self,
        tool: str,
        cst_type: int,
        kind: str,
        targets: list[tuple[str, str | None]],
        value: float | None = None,
        unit: str | None = None,
    ) -> dict[str, Any]:
        self._constraints_unsupported(tool)
        product = self.conn.get_active_product()
        constraints = product.Connections("CATIAConstraints")
        before = int(constraints.Count)
        references = [self._v5_reference(product, comp, element) for comp, element in targets]
        if len(references) == 1:
            constraint = constraints.AddMonoEltCst(cst_type, references[0])
        else:
            constraint = constraints.AddBiEltCst(cst_type, references[0], references[1])
        read_back: float | None = None
        warnings: list[str] = []
        with after_mutation():
            if len(targets) == 1:
                try:
                    constraint.Name = f"Fix.{targets[0][0]}"
                except Exception:
                    pass
            if value is not None:
                constraint.Dimension.Value = value
                try:
                    read_back = float(constraint.Dimension.Value)
                except Exception:
                    warnings.append("The constraint value could not be read back.")
            try:
                product.Update()
            except Exception as error:
                warnings.append(
                    f"The constraint was created but the assembly update failed ({error}); "
                    "the constraint may be over-constraining or inconsistent."
                )
            after = int(constraints.Count)
            if after != before + 1:
                raise CATIAToolError(
                    f"{kind} constraint: CATIA returned, but the constraint count went "
                    f"{before} -> {after} instead of adding one.",
                    code="NO_EFFECT" if after == before else "UNEXPECTED_EFFECT",
                    modified=None,
                )
            name = com_name(constraint)
        self.conn.refresh_display()
        names = [comp for comp, _ in targets]
        data: dict[str, Any] = {
            "constraint": name,
            "kind": kind.lower(),
            "components": names,
            "elements": [element for _, element in targets if element is not None],
            "constraints_before": before,
            "constraints_after": after,
        }
        if value is not None:
            data[f"value_{unit}"] = read_back if read_back is not None else value
            data["value_read_back"] = read_back is not None
        if len(targets) == 1:
            message = f"Fix constraint applied to '{names[0]}'"
        else:
            shown = f": {value} {'mm' if unit == 'mm' else '°'}" if value is not None else " created"
            message = f"{kind} constraint{shown} between '{names[0]}' and '{names[1]}'"
        return self._ok(tool, message, data, modified=True, warnings=warnings)

    # ── Positions ──

    def _move_component(self, args: dict[str, Any]) -> dict[str, Any]:
        tool = "catia_move_component"
        name = args["component_name"]
        translation = tuple(float(args.get(k, 0) or 0) for k in ("tx", "ty", "tz"))
        rotation = tuple(float(args.get(k, 0) or 0) for k in ("rx", "ry", "rz"))
        relative = any(translation) or any(rotation)
        absolute = args.get("position_matrix") is not None
        if absolute and relative:
            raise InvalidArgument(
                "position_matrix (absolute placement) cannot be combined with tx/ty/tz/"
                "rx/ry/rz (relative move). Pass one or the other."
            )
        requested = validate_position_matrix(args["position_matrix"]) if absolute else None
        component, parent, depth = self._locate(name)
        label = self._label(component)
        if depth > 1 and not args.get("allow_nested", False):
            raise InvalidArgument(
                f"'{label}' sits at depth {depth}, inside the sub-assembly "
                f"'{self._label(parent)}': moving it edits that sub-assembly for every "
                "assembly that uses it. Nothing was moved. Pass allow_nested=true if that "
                "is intended (the write guard then checks that sub-assembly), or move the "
                "sub-assembly itself."
            )
        position = self._position_holder(component).Position
        before = self._read_position(position)
        target = requested if requested is not None else compose_position(before, translation, rotation)
        base = {
            "component": label,
            "mode": "absolute" if absolute else "relative",
            "depth": depth,
            "frame": "parent" if depth > 1 else "assembly",
            "matrix_layout": MATRIX_LAYOUT,
            "position_before": position_record(before),
        }
        if positions_close(before, target):
            reason = (
                "it is already at the requested position"
                if absolute
                else "no translation or rotation was given"
            )
            return self._ok(
                tool,
                f"Component '{label}' was not moved: {reason}.",
                {**base, "position_after": position_record(before), "verified": True},
                modified=False,
                code="NO_CHANGE",
            )
        position.SetComponents(target)
        with after_mutation():
            after = self._read_position(position)
        # The read-back is a measurement: an unchanged position is reported as
        # not modified, anything else as modified.
        if not positions_close(after, target):
            unchanged = positions_close(after, before)
            raise CATIAToolError(
                f"SetComponents returned, but '{label}' reads back at origin "
                f"({after[9]:.3f}, {after[10]:.3f}, {after[11]:.3f}) mm instead of "
                f"({target[9]:.3f}, {target[10]:.3f}, {target[11]:.3f}) mm"
                + (
                    ": the position did not change (the component may be fixed by a "
                    "constraint or engineering connection, or read-only)."
                    if unchanged
                    else ": the position changed, but not to the requested one. Inspect it "
                    "with catia_list_components."
                ),
                code="NO_EFFECT" if unchanged else "UNEXPECTED_EFFECT",
                modified=not unchanged,
            )
        self.conn.refresh_display()
        warnings = []
        if depth > 1:
            warnings.append(
                "The component sits inside a sub-assembly: its position is relative to that "
                "sub-assembly, whose reference is now modified (every assembly using it sees "
                "the move)."
            )
        if absolute:
            message = (
                f"Component '{label}' placed at origin ({after[9]:.3f}, {after[10]:.3f}, "
                f"{after[11]:.3f}) mm (absolute, read back)."
            )
        else:
            message = (
                f"Component '{label}' moved: "
                f"T=({translation[0]:g}, {translation[1]:g}, {translation[2]:g}) mm, "
                f"R=({rotation[0]:g}, {rotation[1]:g}, {rotation[2]:g})°. "
                f"Origin now ({after[9]:.3f}, {after[10]:.3f}, {after[11]:.3f}) mm (read back)."
            )
        return self._ok(
            tool,
            message,
            {**base, "position_after": position_record(after), "verified": True},
            modified=True,
            warnings=warnings,
        )

    # ── Listing ──

    def _relative(self, node: TreeNode) -> list[float] | None:
        if "relative" not in node.cache:
            try:
                node.cache["relative"] = self._read_position(self._position_holder(node.obj).Position)
            except Exception as error:
                node.cache["relative"] = None
                node.cache["position_error"] = str(error)
        return node.cache["relative"]

    def _absolute(self, node: TreeNode) -> list[float] | None:
        matrix: list[float] | None = None
        for step in [*node.ancestors(), node]:
            relative = self._relative(step)
            if relative is None:
                return None
            matrix = relative if matrix is None else combine_positions(matrix, relative)
        return matrix

    def _node_label(self, node: TreeNode, labels: dict[int, str]) -> str:
        key = id(node.obj)
        if key not in labels:
            labels[key] = self._label(node.obj)
        return labels[key]

    def _component_row(self, node: TreeNode, labels: dict[int, str]) -> dict[str, Any]:
        parents = [self._node_label(a, labels) for a in node.ancestors()]
        label = self._node_label(node, labels)
        row: dict[str, Any] = {
            "index": node.index,
            "depth": node.depth,
            "path": "/".join([*parents, label]),
            "parent_path": "/".join(parents) or None,
            "instance_name": label,
        }
        if self.conn.is_3dx:
            reference = self.plm.occurrence_reference(node.obj)
            summary = self.plm.summary(reference) if reference is not None else {}
            row["reference"] = {
                key: summary[key]
                for key in ("title", "name", "revision", "maturity", "physical_id", "type")
                if key in summary
            }
            row["kind"] = "sub-assembly" if node.child_count else "part"
        else:
            row["reference"] = {"part_number": str(safe_get(node.obj, "PartNumber", ""))}
            row["kind"] = "sub-assembly" if node.child_count else "component"
        row["child_count"] = node.child_count
        if node.child_count <= CHILD_NAMES_CAP:
            row["children"] = []
            for child in node.children:
                key = id(child)
                if key not in labels:
                    labels[key] = self._label(child)
                row["children"].append(labels[key])
        else:
            row["children"] = None
            row["children_omitted"] = f"{node.child_count} children: list them with max_depth / offset"
        row["depth_truncated"] = node.depth_truncated
        relative = self._relative(node)
        row["position_relative"] = position_record(relative)
        row["position_absolute"] = position_record(self._absolute(node))
        if relative is None:
            row["position_error"] = node.cache.get("position_error")
        return row

    def _list_components(self, max_depth: int = 1, limit: int = 100, offset: int = 0) -> dict[str, Any]:
        self.conn.ensure_connected()
        root = self._root()
        nodes, stats = walk_tree(root, self._children, max_depth=max_depth, offset=offset, limit=limit)
        labels: dict[int, str] = {}
        rows = [self._component_row(node, labels) for node in nodes]
        warnings: list[str] = []
        if stats["scan_cap_reached"]:
            warnings.append(
                f"The walk stopped after {stats['scanned']} components; 'total' is unknown. "
                "Lower max_depth or page with offset."
            )
        if any(row["position_relative"] is None for row in rows):
            warnings.append("Some positions could not be read (see position_error on those rows).")
        total = stats["total"]
        if not rows and not offset:
            message = "No components in the active " + ("product" if self.conn.is_3dx else "assembly")
        else:
            message = (
                f"{len(rows)} component(s) from offset {offset}"
                + (f" of {total}" if total is not None else "")
                + f", max depth {max_depth}"
                + ("; more available (data.next_offset)." if stats["has_more"] else ".")
            )
        return self._ok(
            "catia_list_components",
            message,
            {
                "platform": "3DEXPERIENCE" if self.conn.is_3dx else "V5",
                "matrix_layout": MATRIX_LAYOUT,
                "position_absolute_source": "computed by composing relative positions from the root",
                **stats,
                "components": rows,
            },
            modified=False,
            warnings=warnings,
        )

    def _list_constraints(self) -> dict[str, Any]:
        tool = "catia_list_constraints"
        self.conn.ensure_connected()
        if self.conn.is_3dx:
            return self._list_connections_3dx()
        product = self.conn.get_active_product()
        constraints = product.Connections("CATIAConstraints")

        rows = []
        for i in range(1, int(constraints.Count) + 1):
            cst = constraints.Item(i)
            info: dict[str, Any] = {
                "index": i,
                "name": com_name(cst),
                "type": safe_get(cst, "Type", "unknown"),
            }
            status = safe_get(cst, "Status")
            if status is not None:
                info["status"] = "resolved" if status == 0 else "broken"
            rows.append(info)
        return self._ok(
            tool,
            f"{len(rows)} constraint(s) in the active assembly" if rows else "No constraints in the active assembly",
            {"platform": "V5", "kind": "constraints", "count": len(rows), "constraints": rows},
            modified=False,
        )

    @staticmethod
    def _plain(value: Any) -> Any:
        """A JSON-safe scalar of an optional COM member, or None."""
        if value is None or isinstance(value, (bool, int, float, str)):
            return value
        return None

    def _connection_row(self, index: int, connection: Any) -> tuple[dict[str, Any], list[str]]:
        """One engineering connection. UNVALIDATED LIVE: only Name is used by
        earlier releases of this server; Type, status and the member
        constraints are feature-detected and reported as unavailable when
        the object does not answer them."""
        row: dict[str, Any] = {"index": index, "name": com_name(connection)}
        missing: list[str] = []
        for key, members in (
            ("type", ("Type",)),
            ("status", ("Status", "UpdateStatus")),
            ("fixed", ("Fixed",)),
        ):
            value = None
            for member in members:
                value = self._plain(safe_get(connection, member))
                if value is not None:
                    break
            if value is None:
                missing.append(key)
            else:
                row[key] = value
        members_collection = safe_get(connection, "AssemblyConstraints")
        if members_collection is None:
            missing.append("constraints")
        else:
            try:
                row["constraints"] = [
                    {
                        key: value
                        for key, value in (
                            ("name", com_name(item, "")),
                            ("type", self._plain(safe_get(item, "Type"))),
                            ("mode", self._plain(safe_get(item, "Mode"))),
                        )
                        if value not in (None, "")
                    }
                    for item in iter_items(members_collection)
                ]
            except Exception:
                missing.append("constraints")
        return row, missing

    def _list_connections_3dx(self) -> dict[str, Any]:
        tool = "catia_list_constraints"
        root = self.conn.root_occurrence()
        reference = self.plm.reference_of(root)
        if reference is None:
            raise UnsupportedCapability("Could not reach the root VPMReference of the product.")
        try:
            connections = reference.GetItem("CATEngConnections")
            count = int(connections.Count)
        except Exception as e:
            raise UnsupportedCapability(
                f"Engineering connections are not reachable here (GetItem('CATEngConnections') "
                f"failed: {e}). Inspect them in the UI (Assembly Design)."
            ) from e
        rows = []
        unavailable: set[str] = set()
        for i in range(1, count + 1):
            row, missing = self._connection_row(i, connections.Item(i))
            rows.append(row)
            unavailable.update(missing)
        warnings = []
        if rows and unavailable:
            warnings.append(
                "Not readable on this release for some connections: "
                + ", ".join(sorted(unavailable))
                + ". Only the fields present in each row were read from CATIA."
            )
        return self._ok(
            tool,
            f"{len(rows)} engineering connection(s) in the active product"
            if rows
            else "No engineering connections in the active product",
            {
                "platform": "3DEXPERIENCE",
                "kind": "engineering_connections",
                "count": len(rows),
                "connections": rows,
                "fields_unavailable": sorted(unavailable),
                "scope": "connections stored on the root reference only",
            },
            modified=False,
            warnings=warnings,
        )

    # ── Interference ──

    def _find_node(self, nodes: list[TreeNode], labels: dict[int, str], name: str) -> TreeNode:
        def path_of(node: TreeNode) -> str:
            return "/".join(self._node_label(n, labels) for n in [*node.ancestors(), node])

        matches = [n for n in nodes if self._node_label(n, labels) == name or path_of(n) == name]
        if not matches and self.conn.is_3dx:
            for node in nodes:
                reference = self.plm.occurrence_reference(node.obj)
                if reference is not None and self.plm.attribute(reference, "V_Name") == name:
                    matches.append(node)
        if not matches:
            top = ", ".join(self._node_label(n, labels) for n in nodes if n.depth == 1) or "none"
            raise ObjectNotFound(
                f"No component named '{name}' in the active assembly. Top-level components: "
                f"{top}. Use catia_list_components."
            )
        if len(matches) > 1:
            raise AmbiguousTarget(
                f"{len(matches)} components are named '{name}'. Use the '/'-separated path "
                "shown by catia_list_components."
            )
        return matches[0]

    def _check_interference(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        first, second = args.get("component1"), args.get("component2")
        if second and not first:
            raise InvalidArgument("component2 needs component1.")
        if first and second and first == second:
            raise InvalidArgument("component1 and component2 name the same component.")
        clearance = float(args.get("clearance_mm", 0) or 0)
        max_pairs = int(args.get("max_pairs", 100))
        root = self._root()
        nodes, _stats = walk_tree(
            root, self._children, max_depth=50 if (first or second) else 1, limit=TREE_SCAN_CAP
        )
        labels: dict[int, str] = {}
        top = [n for n in nodes if n.depth == 1]
        node_a = self._find_node(nodes, labels, first) if first else None
        node_b = self._find_node(nodes, labels, second) if second else None
        if node_a is not None and node_b is not None:
            pairs = [(node_a, node_b)]
        elif node_a is not None:
            pairs = [(node_a, other) for other in top if other is not node_a and node_a not in other.ancestors()]
        else:
            pairs = [(a, b) for i, a in enumerate(top) for b in top[i + 1:]]
        if not pairs:
            raise InvalidArgument(
                "There is no pair of components to check: the active assembly has "
                f"{len(top)} top-level component(s)."
            )
        scope = "pair" if node_b is not None else "one_against_all" if node_a is not None else "all_pairs"
        service_note: str | None = None
        if not self.conn.is_3dx:
            result, service_note = self._clash_service_v5(root, node_a, node_b, clearance, scope, labels)
            if result is not None:
                return result
        return self._bbox_precheck(pairs, labels, clearance, max_pairs, scope, service_note)

    def _clash_service_v5(
        self,
        product: Any,
        node_a: TreeNode | None,
        node_b: TreeNode | None,
        clearance: float,
        scope: str,
        labels: dict[int, str],
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Clash computation through the V5 SPA technological object.
        Returns (result, None), or (None, why the service is not usable).
        UNVALIDATED LIVE."""
        tool = "catia_check_interference"
        try:
            clashes = product.GetTechnologicalObject("Clashes")
            clash = clashes.Add()
        except Exception as error:
            return None, f"the V5 clash service is not available ({error})"
        groups = None
        made_groups = 0
        failure = ""
        rows: list[dict[str, Any]] | None = None
        cleanup_failed: list[str] = []
        try:
            if node_a is not None:
                groups = product.GetTechnologicalObject("Groups")
                group_a = groups.Add()
                made_groups += 1
                group_a.AddExplicit(node_a.obj)
                clash.FirstGroup = group_a
                if node_b is not None:
                    group_b = groups.Add()
                    made_groups += 1
                    group_b.AddExplicit(node_b.obj)
                    clash.SecondGroup = group_b
                    clash.ComputationType = CLASH_BETWEEN_TWO
                else:
                    clash.ComputationType = CLASH_AGAINST_ALL
            else:
                clash.ComputationType = CLASH_BETWEEN_ALL
            if clearance > 0:
                clash.InterferenceType = CLASH_TYPE_CLEARANCE
                clash.Clearance = clearance
            else:
                clash.InterferenceType = CLASH_TYPE_CONTACT
            clash.Compute()
            found: list[dict[str, Any]] = []
            for conflict in iter_items(clash.Conflicts):
                kind = safe_get(conflict, "Type")
                known = isinstance(kind, int) and not isinstance(kind, bool) and kind in CONFLICT_TYPES
                row: dict[str, Any] = {
                    "a": com_name(safe_get(conflict, "FirstProduct"), "?"),
                    "b": com_name(safe_get(conflict, "SecondProduct"), "?"),
                    "type": CONFLICT_TYPES[kind] if known else f"unknown ({kind})",
                }
                if not known:
                    row["raw_type"] = kind if isinstance(kind, (int, float, str)) else None
                value = safe_get(conflict, "Value")
                if isinstance(value, (int, float)):
                    row["value_mm"] = float(value)
                found.append(row)
            rows = found
        except Exception as error:
            failure = str(error)
        finally:
            try:
                clashes.Remove(int(clashes.Count))
            except Exception as error:
                cleanup_failed.append(f"clash analysis ({error})")
            for _ in range(made_groups):
                try:
                    groups.Remove(int(groups.Count))
                except Exception as error:
                    cleanup_failed.append(f"group ({error})")
        cleanup_warning = (
            ["Temporary objects could not be removed from the product: " + "; ".join(cleanup_failed) + "."]
            if cleanup_failed
            else []
        )
        if rows is None:
            return None, (
                f"the V5 clash computation failed ({failure})"
                + (" and left temporary objects in the product" if cleanup_failed else "")
            )
        counts = {kind: sum(1 for r in rows if r["type"] == kind) for kind in ("clash", "contact", "clearance")}
        unclassified = [r for r in rows if r["type"] not in counts]
        # A conflict whose type could not be classified may be a clash: never
        # report a definite "no interference" while one exists.
        interference: bool | None = True if counts["clash"] > 0 else (None if unclassified else False)
        message = (
            f"Clash computation ({scope.replace('_', ' ')}): {counts['clash']} clash(es), "
            f"{counts['contact']} contact(s), {counts['clearance']} clearance violation(s)"
        )
        warnings = list(cleanup_warning)
        if unclassified:
            raw = sorted({str(r.get("raw_type")) for r in unclassified})
            message += (
                f", {len(unclassified)} conflict(s) of unrecognised type (possible clashes, "
                "not classified)"
            )
            warnings.append(
                f"{len(unclassified)} conflict(s) returned by the clash service have a type "
                f"this server could not classify (raw Type values: {', '.join(raw)}). Treat "
                "them as possible clashes and check data.conflicts; this is not a "
                "no-interference result."
            )
        return (
            self._ok(
                tool,
                message + ".",
                {
                    "method": "v5_clash_service",
                    "is_clash_result": True,
                    "scope": scope,
                    "clearance_mm": clearance,
                    "components": [
                        self._node_label(n, labels) for n in (node_a, node_b) if n is not None
                    ],
                    "conflicts": rows,
                    "summary": {**counts, "unclassified": len(unclassified)},
                    "interference_found": interference,
                },
                modified=bool(cleanup_failed),
                warnings=warnings,
            ),
            None,
        )

    def _leaves(self, node: TreeNode) -> tuple[list[tuple[Any, list[float]]], bool]:
        """(leaf object, absolute position) under a component, bounded."""
        base = self._absolute(node)
        if base is None:
            raise UnsupportedCapability(
                f"position not readable ({node.cache.get('position_error') or 'ancestor position missing'})"
            )
        leaves: list[tuple[Any, list[float]]] = []
        truncated = False
        stack: list[tuple[Any, list[float], list[Any] | None]] = [(node.obj, base, node.children)]
        while stack:
            obj, matrix, known = stack.pop()
            children = known if known is not None else self._children(obj)
            if not children:
                if len(leaves) >= PRECHECK_LEAF_CAP:
                    truncated = True
                    break
                leaves.append((obj, matrix))
                continue
            for child in children:
                relative = self._read_position(self._position_holder(child).Position)
                stack.append((child, combine_positions(matrix, relative), None))
        return leaves, truncated

    def _part_of(self, leaf: Any) -> Any | None:
        if self.conn.is_3dx:
            reference = self.plm.occurrence_reference(leaf)
            return self.conn.part_from_reference(reference) if reference is not None else None
        reference_product = safe_get(leaf, "ReferenceProduct")
        document = safe_get(reference_product, "Parent") if reference_product is not None else None
        return safe_get(document, "Part") if document is not None else None

    def _local_box(self, part: Any) -> dict[str, Any]:
        """Box of a part's solid bodies in the part's own frame (vertex
        sweep, see measure.body_vertex_box). UNVALIDATED LIVE from an
        assembly editor."""
        from catia_mcp.measure import Measurer, bodies_with_solid, body_vertex_box

        bodies = bodies_with_solid(part)
        if not bodies:
            raise UnsupportedCapability("the part has no solid body")
        measurer = Measurer(self.conn)
        selection = self.conn.hso
        box: dict[str, Any] | None = None
        for body in bodies:
            one = body_vertex_box(measurer, selection, body, is_3dx=self.conn.is_3dx)
            if box is None:
                box = {"min": list(one["min"]), "max": list(one["max"]), "truncated": bool(one["truncated"])}
            else:
                box["min"] = [min(box["min"][i], one["min"][i]) for i in range(3)]
                box["max"] = [max(box["max"][i], one["max"][i]) for i in range(3)]
                box["truncated"] = box["truncated"] or bool(one["truncated"])
        return box

    def _component_box(self, node: TreeNode, labels: dict[int, str]) -> dict[str, Any]:
        """World-frame box of a component: {name, box_min_mm, box_max_mm, ...}
        or {name, error}."""
        name = self._node_label(node, labels)
        try:
            leaves, truncated = self._leaves(node)
            lo, hi = [math.inf] * 3, [-math.inf] * 3
            vertex_truncated = False
            for leaf, matrix in leaves:
                part = self._part_of(leaf)
                if part is None:
                    raise UnsupportedCapability(
                        f"'{self._label(leaf)}' has no reachable Part (not loaded, or not a 3D Part)"
                    )
                local = self._local_box(part)
                vertex_truncated = vertex_truncated or local["truncated"]
                for ix in ("min", "max"):
                    for iy in ("min", "max"):
                        for iz in ("min", "max"):
                            point = transform_point(
                                matrix, [local[ix][0], local[iy][1], local[iz][2]]
                            )
                            lo = [min(lo[i], point[i]) for i in range(3)]
                            hi = [max(hi[i], point[i]) for i in range(3)]
        except Exception as error:
            return {"name": name, "error": str(error)}
        return {
            "name": name,
            "box_min_mm": [round(v, 6) for v in lo],
            "box_max_mm": [round(v, 6) for v in hi],
            "parts_measured": len(leaves),
            "parts_truncated": truncated,
            "vertex_sweep_truncated": vertex_truncated,
        }

    def _bbox_precheck(
        self,
        pairs: list[tuple[TreeNode, TreeNode]],
        labels: dict[int, str],
        clearance: float,
        max_pairs: int,
        scope: str,
        service_note: str | None,
    ) -> dict[str, Any]:
        tool = "catia_check_interference"
        total_pairs = len(pairs)
        pairs = pairs[:max_pairs]
        boxes: dict[int, dict[str, Any]] = {}
        for node in [n for pair in pairs for n in pair]:
            if id(node) not in boxes:
                boxes[id(node)] = self._component_box(node, labels)
        rows = []
        for a, b in pairs:
            box_a, box_b = boxes[id(a)], boxes[id(b)]
            row: dict[str, Any] = {"a": box_a["name"], "b": box_b["name"]}
            if "error" in box_a or "error" in box_b:
                row.update(verdict="not_evaluated", possible_interference=None)
            else:
                row.update(
                    box_relation(
                        {"min": box_a["box_min_mm"], "max": box_a["box_max_mm"]},
                        {"min": box_b["box_min_mm"], "max": box_b["box_max_mm"]},
                        clearance,
                    )
                )
            rows.append(row)
        evaluated = [r for r in rows if r["verdict"] != "not_evaluated"]
        if not evaluated:
            errors = "; ".join(
                f"{box['name']}: {box['error']}" for box in boxes.values() if "error" in box
            )
            raise UnsupportedCapability(
                "No interference check is possible here: "
                + (f"{service_note}, and " if service_note else "there is no documented clash "
                   "service for this platform, and ")
                + f"no component bounding box could be measured ({errors}). Nothing was "
                "changed. Check the clash in the CATIA UI (Assembly Design > Interference)."
            )
        possible = [r for r in evaluated if r["possible_interference"]]
        warnings = [
            (
                "BOUNDING-BOX PRE-CHECK ONLY, not a clash result: overlapping boxes do not "
                "prove interference and separated boxes do not prove clearance. Confirm in "
                "the CATIA UI (Assembly Design > Interference)."
            ),
            (
                "Boxes come from a vertex sweep of each part's solid bodies and under-report "
                "curved solids; positions are composed from the instance positions."
            ),
        ]
        if service_note:
            warnings.append(f"A real clash computation was not possible: {service_note}.")
        if len(evaluated) < len(rows):
            warnings.append(
                f"{len(rows) - len(evaluated)} pair(s) were not evaluated because a component's "
                "box could not be measured (see data.components[].error)."
            )
        if total_pairs > len(pairs):
            warnings.append(f"Only the first {len(pairs)} of {total_pairs} pairs were evaluated (max_pairs).")
        if any(box.get("vertex_sweep_truncated") or box.get("parts_truncated") for box in boxes.values()):
            warnings.append("Some boxes are incomplete (vertex or part cap reached); see data.components.")
        return self._ok(
            tool,
            f"Bounding-box pre-check only (NOT a clash result): {len(evaluated)} pair(s) "
            f"evaluated, {len(possible)} with overlapping or touching boxes (possible "
            f"interference), {len(evaluated) - len(possible)} with separated boxes.",
            {
                "method": "bounding_box_precheck",
                "is_clash_result": False,
                "scope": scope,
                "clearance_mm": clearance,
                "components": list(boxes.values()),
                "pairs": rows,
                "summary": {
                    "pairs_total": total_pairs,
                    "pairs_evaluated": len(evaluated),
                    "pairs_not_evaluated": len(rows) - len(evaluated),
                    "possible_interference": len(possible),
                    "boxes_separated": len(evaluated) - len(possible),
                },
            },
            modified=False,
            warnings=warnings,
            code="PRECHECK_ONLY",
        )
