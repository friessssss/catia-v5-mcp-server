"""Part Design tools for CATIA V5 and CATIA 3DEXPERIENCE.

3D feature creation (Pad, Pocket, Shaft, Groove, Hole, Fillet, Chamfer,
patterns, Mirror, Rib, Slot, Shell, Thickness, Draft, Thread, body scale /
translate / rotate / copy), bodies and booleans, feature management (edit,
delete, suppress, in-work object, reorder) and topology listing.

Contract of this module (0.4.0):

- Every tool returns catia_mcp.results.operation_result: the created
  feature, its parameters and the measured effect are in ``data``; failures
  are typed errors from catia_mcp.errors.
- Every material-changing feature is verified by the body volume before and
  after (and the face count where the volume may not move): no change is
  FEATURE_NO_EFFECT, the wrong sign is WRONG_GEOMETRY_EFFECT, a rejected
  update is UPDATE_FAILED. The rejected feature is then removed, and
  ``data.removed`` says what a read-back of the tree shows (true gone,
  false still there, null not verifiable); a rejected boolean is left in
  the tree, because deleting it could delete the operated body.
- A profile-based feature (pad, pocket, shaft, groove, hole) is built,
  measured and reported in ONE body: the body owning its sketch, else the
  active body (never a geometrical set).
- Faces, edges and vertices are addressed by the tokens of
  catia_list_faces / catia_list_edges / catia_list_vertices
  (catia_mcp.topology). Every shape-changing tool here bumps the part's
  topology generation; a token listed before that is refused with
  STALE_TOPOLOGY_TOKEN before anything is created.

The ShapeFactory API is the same on both platforms once the Part is
resolved (connection.get_active_part). Platform differences are confined to
measurement (measure.Measurer), topology search (references), the
circular-pattern axis recipe and the user-pattern refusal of Hole seeds.
"""

from __future__ import annotations

import math
import re
from typing import Any, ClassVar

from catia_mcp import topology
from catia_mcp.automation import (
    call_fill_array,
    com_name,
    iter_items,
    name_exists,
    put_property_raw,
    safe_get,
)
from catia_mcp.connection import CATIAConnection
from catia_mcp.errors import (
    CATIAToolError,
    FeatureNoEffect,
    InvalidArgument,
    ObjectNotFound,
    UnsupportedCapability,
    UpdateFailed,
    WrongGeometryEffect,
    after_mutation,
)
from catia_mcp.introspect import type_name
from catia_mcp.measure import Measurer, body_has_solid, body_vertex_box, box_dims, empty_body_hint
from catia_mcp.references import (
    body_by_name,
    find_element,
    iter_geosets,
    last_feature_edge_references,
    preserved_selection,
    search_cells,
    topology_match,
)
from catia_mcp.results import operation_result

# CatHoleThreadStandard codes for Hole.CreateStandardThreadDesignTable.
# 1 = metric coarse (thick pitch) is field-proven on R428 SP6 (2026-11-02
# field report: CreateStandardThreadDesignTable(1) + "M6" gave M6x1.0 with
# the 4.917 mm tap drill). 0 = metric fine (thin pitch) follows the enum
# order of the automation reference; UNC = 2 and UNF = 3 are UNVERIFIED
# guesses. The designation read-back catches a wrong table.
_THREAD_STANDARDS = {
    "metric_coarse": 1,
    "metric_fine": 0,
    "unc": 2,
    "unf": 3,
}

# CatHoleThreadingMode (B30 type libraries): threaded = 0, smooth = 1.
_THREADED = 0
_SMOOTH = 1

# CatLimitMode (V5 automation reference). catUpToLastLimit = 2 is the only
# value used before 0.4.0 (through-all holes, itself UNVERIFIED live); the
# pad / pocket limit types are UNVALIDATED LIVE.
_LIMIT_MODES = {
    "dimension": 0,
    "up_to_next": 1,
    "up_to_last": 2,
    "up_to_plane": 3,
    "up_to_surface": 4,
}
_UP_TO_LAST = _LIMIT_MODES["up_to_last"]

_ORIGIN_PLANES = ("xy", "yz", "zx")
_AXIS_VECTORS = {"x": (1.0, 0.0, 0.0), "y": (0.0, 1.0, 0.0), "z": (0.0, 0.0, 1.0)}
_IDENTIFIER_PATH = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")

# catia_edit_feature aliases -> automation property paths ending in a
# parameter object (something with .Value), first one that resolves wins.
_EDIT_ALIASES: dict[str, tuple[str, ...]] = {
    "first_limit": ("FirstLimit.Dimension",),
    "height": ("FirstLimit.Dimension",),
    "depth": ("BottomLimit.Dimension", "FirstLimit.Dimension", "Depth"),
    "length": ("FirstLimit.Dimension", "Length1"),
    "second_limit": ("SecondLimit.Dimension",),
    "radius": ("Radius",),
    "diameter": ("Diameter",),
    "angle": ("FirstAngle", "Angle", "DraftAngle"),
    "first_angle": ("FirstAngle",),
    "second_angle": ("SecondAngle",),
    "length1": ("Length1",),
    "length2": ("Length2",),
    "thickness": ("InternalThickness",),
    "internal_thickness": ("InternalThickness",),
    "external_thickness": ("ExternalThickness",),
    "offset": ("Offset",),
    "pitch": ("Pitch", "ThreadPitch"),
    "thread_depth": ("ThreadDepth",),
    "thread_designation": ("HoleThreadDescription",),
    "ratio_x": ("XRatio",),
    "ratio_y": ("YRatio",),
    "ratio_z": ("ZRatio",),
    "instances_1": ("FirstDirectionRepartition.InstancesCount",),
    "spacing_1": ("FirstDirectionRepartition.Spacing",),
    "instances_2": ("SecondDirectionRepartition.InstancesCount",),
    "spacing_2": ("SecondDirectionRepartition.Spacing",),
    "angular_instances": ("AngularRepartition.InstancesCount",),
    "angular_spacing": ("AngularRepartition.AngularSpacing",),
}

# Tools that never change the model.
_READ_ONLY = frozenset(
    {"catia_list_features", "catia_list_faces", "catia_list_edges", "catia_list_vertices"}
)
# Tools that change the model but not any solid's shape.
_SHAPE_NEUTRAL = frozenset(
    {
        "catia_add_body",
        "catia_set_active_body",
        "catia_rename_feature",
        "catia_set_visibility",
        "catia_set_color",
    }
)

# A feature changing the volume by no more than this (absolute mm3, or
# fraction of the body volume before it) had no effect: above the noise of
# re-measuring an unchanged solid, below any real feature. Not
# field-calibrated (needs live validation).
NOISE_MM3 = 1e-3
NOISE_FRACTION = 1e-7


def volume_noise(before: float | None) -> float:
    return max(NOISE_MM3, NOISE_FRACTION * abs(before or 0.0))


def classify_effect(
    expect: str,
    before: float | None,
    after: float | None,
    *,
    faces_before: int | None = None,
    faces_after: int | None = None,
) -> str:
    """Judge a feature by the body volume (mm3) before and after it.

    expect: 'add' (material must be added), 'remove' (removed), 'change'
    (either sign, or a different face count), 'same' (a transform: the
    volume must not move).
    Returns 'OK', 'FEATURE_NO_EFFECT', 'WRONG_GEOMETRY_EFFECT' or
    'UNVERIFIED' (the volume could not be measured)."""
    faces_changed = (
        faces_before is not None and faces_after is not None and faces_before != faces_after
    )
    if before is None or after is None:
        return "OK" if expect == "change" and faces_changed else "UNVERIFIED"
    delta = after - before
    moved = abs(delta) > volume_noise(before)
    if expect == "add":
        return "OK" if delta > 0 and moved else ("WRONG_GEOMETRY_EFFECT" if moved else "FEATURE_NO_EFFECT")
    if expect == "remove":
        return "OK" if delta < 0 and moved else ("WRONG_GEOMETRY_EFFECT" if moved else "FEATURE_NO_EFFECT")
    if expect == "change":
        return "OK" if moved or faces_changed else "FEATURE_NO_EFFECT"
    if expect == "same":
        return "WRONG_GEOMETRY_EFFECT" if moved else "OK"
    raise ValueError(f"unknown expectation {expect!r}")


def _set_prop(obj: Any, name: str, value: Any) -> bool:
    """Set a COM property with a parameter-object fallback.

    Direct property PUTs can fail under dynamic dispatch on objects returned
    by factory methods (field-verified on V5-6R2020); properties exposed as
    parameter objects are then set through their ``Value`` attribute.
    """
    try:
        setattr(obj, name, value)
        return True
    except Exception:
        try:
            getattr(obj, name).Value = value
            return True
        except Exception:
            return False


def _put_object(obj: Any, name: str, value: Any) -> bool:
    """Set an object-valued property (a Reference, a Direction). Plain
    assignment first; then the raw DISPATCH_PROPERTYPUT that
    Affinity.AxisOrigin needed on R428 SP6 (automation.put_property_raw)."""
    try:
        setattr(obj, name, value)
        return True
    except Exception:
        try:
            put_property_raw(obj, name, value)
            return True
        except Exception:
            return False


def _read_number(obj: Any, name: str) -> float | None:
    """``obj.name`` or ``obj.name.Value`` as a float, else None."""
    try:
        value = getattr(obj, name)
        value = getattr(value, "Value", value)
        return float(value)
    except Exception:
        return None


def _mm(value: float | None) -> float | None:
    return None if value is None else round(float(value), 6)


def _sketch_owner(sketch: Any) -> Any | None:
    """The Body owning a sketch (``Sketch.Parent`` is the Sketches
    collection, so climb one more level), or None when unreadable."""
    try:
        parent = sketch.Parent
        if getattr(parent, "Name", "") in ("Sketches", "HybridSketches"):
            parent = parent.Parent
        return parent
    except Exception:
        return None


# ── schema fragments ──

_REBIND = {
    "type": "string",
    "enum": list(topology.REBIND_MODES),
    "default": "none",
    "description": (
        "What to do with a stale face/edge reference: 'none' (default) fails with "
        "STALE_TOPOLOGY_TOKEN; 'by_descriptor' re-finds the cell by the geometry recorded "
        "when it was listed and proceeds only if exactly one cell matches."
    ),
}
_SKETCH = {
    "type": "string",
    "description": (
        "Profile sketch name as reported by catia_close_sketch (e.g. 'Sketch.2'). "
        "Default: the sketch still open or just closed; pass the name to be certain. "
        "A sketch of another body builds the feature in THAT body (reported in data.body, "
        "with a warning); a sketch of a geometrical set builds in the active body."
    ),
}
_BODY = {"type": "string", "description": "Body name (default: the active body)"}
_XYZ = {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3}
_EDGE_REF = "an edge token from catia_list_edges (or a legacy 'Edge.N')"
_FACE_REF = "a face token from catia_list_faces (or a legacy 'Face.N')"
# Confirmed live on R428 SP6 (2026-11-10): a 100 x 60 x 40 mm pad measured
# 0 -> 240000.0 mm3, a 4 mm x 20 mm pocket removed 1005.3 mm3, its circular
# pattern of four removed 3015.9 mm3 more (faces 8 -> 14), each with
# verified=true; a boolean add of a body lying inside the target was caught
# as FEATURE_NO_EFFECT. Still not exercised live: WRONG_GEOMETRY_EFFECT and
# the UPDATE_FAILED removal.
_EFFECT = (
    " The body volume is measured before and after and returned in data.effects; "
    "no change fails with FEATURE_NO_EFFECT, the wrong sign with WRONG_GEOMETRY_EFFECT "
    "(both leave the feature in the tree: effects.modified is true, data.feature names "
    "it, catia_delete_feature removes it), and a feature CATIA cannot update fails with "
    "UPDATE_FAILED and is removed."
)
_PRISM_LIMITS = {
    "limit_type": {
        "type": "string",
        "enum": list(_LIMIT_MODES),
        "default": "dimension",
        "description": (
            "First limit: 'dimension' (default, uses the length), 'up_to_next', "
            "'up_to_last', 'up_to_plane' or 'up_to_surface' (both need limit_element). "
            "Other than 'dimension' is not yet validated live."
        ),
    },
    "limit_element": {
        "type": "string",
        "description": (
            "For up_to_plane / up_to_surface: a plane or surface name, 'xy' / 'yz' / 'zx', "
            "or " + _FACE_REF + "."
        ),
    },
    "second_limit_mm": {
        "type": "number",
        "description": (
            "Length of a second limit on the opposite side of the sketch plane, in mm "
            "(may be negative to start the feature off the plane). Not with symmetric."
        ),
    },
    "thin_thickness_mm": {
        "type": "number",
        "exclusiveMinimum": 0,
        "description": (
            "Make a thin feature: wall thickness in mm on the inner side of the profile "
            "(open profiles allowed). Not yet validated live."
        ),
    },
    "thin_thickness2_mm": {
        "type": "number",
        "minimum": 0,
        "description": "Thin feature: wall thickness on the outer side, in mm (default 0)",
    },
    "rebind": _REBIND,
}


def _hints(*, read_only: bool = False, destructive: bool = False, idempotent: bool = False) -> dict[str, bool]:
    return {
        "readOnlyHint": read_only,
        "destructiveHint": destructive,
        "idempotentHint": idempotent or read_only,
        "openWorldHint": False,
    }


def _tool(
    name: str,
    description: str,
    properties: dict[str, Any],
    required: tuple[str, ...] = (),
    **hints: bool,
) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": list(required),
            "additionalProperties": False,
        },
        "annotations": _hints(**hints),
    }


def _list_cells_schema(kind: str) -> dict[str, Any]:
    types = {
        "face": ["plane", "cylinder", "cone", "sphere", "surface"],
        "edge": ["line", "circle", "curve"],
        "vertex": ["point"],
    }[kind]
    size = {"face": "area in mm2", "edge": "length in mm", "vertex": "(not applicable)"}[kind]
    properties: dict[str, Any] = {
        "body_name": _BODY,
        "type": {"type": "string", "enum": types, "description": f"Keep only this {kind} type"},
        "feature": {
            "type": "string",
            "description": "Keep only cells produced by this feature (e.g. 'Pad.1'), when CATIA's reference name reveals it",
        },
        "near_point": {**_XYZ, "description": "[x, y, z] in mm: adds distance_mm and sorts nearest first"},
        "max_distance_mm": {"type": "number", "minimum": 0, "description": "With near_point: keep cells within this distance"},
        "include_geometry": {
            "type": "boolean",
            "default": True,
            "description": "Measure descriptors (several CATIA calls per cell, cached until the shape changes). false returns tokens only.",
        },
        "detail": {
            "type": "string",
            "enum": list(topology.DETAIL_LEVELS),
            "default": "basic",
            "description": (
                "'basic' (default, fastest): token, name, type, area / length, centroid, "
                "normal / axis / direction, radius. 'full' adds what costs more CATIA calls "
                "per cell: the producing feature ('feature', 'related_features') and bbox_mm. "
                "The 'feature' filter reads the producing feature whatever the level."
            ),
        },
        "limit": {"type": "integer", "minimum": 1, "description": "Return at most this many cells"},
        "sort_by": {
            "type": "string",
            "enum": ["index", "size", "x", "y", "z", "distance", "radius"],
            "description": f"Order by index, size ({size}), centroid coordinate, distance to near_point or radius",
        },
        "descending": {"type": "boolean", "default": False, "description": "Reverse the sort order"},
    }
    if kind != "vertex":
        properties.update(
            {
                "direction": {
                    "description": (
                        "Keep cells aligned with this direction: [x, y, z] or 'x', '+z', '-y'. "
                        "Planar faces compare their outward normal (a bare axis name such as 'z' "
                        "matches either side); cylinders, lines and circles compare their axis."
                    ),
                    "oneOf": [{"type": "string"}, _XYZ],
                },
                "direction_sense": {
                    "type": "string",
                    "enum": ["same", "either"],
                    "description": "Override: 'same' requires the same sense, 'either' accepts the opposite too",
                },
                "angle_tolerance_deg": {"type": "number", "minimum": 0, "default": 1.0, "description": "Tolerance for direction"},
                "min_size": {"type": "number", "description": f"Minimum {size}"},
                "max_size": {"type": "number", "description": f"Maximum {size}"},
                "radius_mm": {"type": "number", "exclusiveMinimum": 0, "description": "Keep cells with this radius"},
                "pick": {
                    "type": "string",
                    "enum": ["largest", "smallest"],
                    "description": "Return only the largest or smallest cell left after the other filters",
                },
                "include_bbox": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Also return bbox_mm per cell without the rest of detail='full' (faces: "
                        "one more search per face, not yet validated live; edges: from end and "
                        "mid points, which 3DEXPERIENCE R428 does not expose)"
                    ),
                },
            }
        )
    return properties


class PartDesignTools:
    """Tools for 3D Part Design features in CATIA V5 and 3DEXPERIENCE."""

    def __init__(self, connection: CATIAConnection) -> None:
        self.conn = connection
        self.measure = Measurer(connection)
        # Name of a sketch the current call closed automatically (see
        # _close_open_sketch); reported with the result, then cleared.
        self._auto_closed_sketch: str | None = None
        # Per-call state, reset by execute().
        self._tool = ""
        self._warnings: list[str] = []
        self._consumed: list[dict[str, Any]] = []
        self._part_obj: Any | None = None
        self._generation_before: int | None = None

    def reset_session_state(self) -> None:
        """Drop every cached COM proxy after a CATIA reconnect.

        The Measurer caches the measurable-type enum and the codes that
        worked on the previous session; the open-sketch handle shared with
        the sketcher points into the old process; topology tokens name cells
        of the old session.
        """
        self.measure = Measurer(self.conn)
        self._auto_closed_sketch = None
        self._part_obj = None
        self.conn.open_sketch = None
        try:
            self.conn.last_closed_sketch = None
        except Exception:
            pass
        topology.reset(self.conn)

    def get_tool_definitions(self) -> list[dict[str, Any]]:
        edge_list = {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "description": "Edges: each " + _EDGE_REF + ".",
        }
        return [
            _tool(
                "catia_pad",
                "Create a Pad (extrusion) from a closed sketch, along the normal to the sketch "
                "plane. A sketch still open in the sketcher is closed first and used as the "
                "profile. symmetric=true is CATIA's mirrored extent: 'height' on EACH side of "
                "the sketch plane (total 2 x height); for another split use second_limit_mm."
                + _EFFECT
                + " A pad that adds nothing stays in the tree (delete it with catia_delete_feature).",
                {
                    "height": {
                        "type": "number",
                        "description": "First limit length in mm (> 0). Required for limit_type 'dimension'.",
                    },
                    "direction": {
                        "type": "string",
                        "enum": ["normal", "reverse", "both"],
                        "default": "normal",
                        "description": "'normal' (default), 'reverse', or 'both' (same as symmetric=true)",
                    },
                    "symmetric": {
                        "type": "boolean",
                        "default": False,
                        "description": "Mirrored extent: 'height' on each side of the sketch plane (total 2 x height)",
                    },
                    "sketch_name": _SKETCH,
                    **_PRISM_LIMITS,
                },
            ),
            _tool(
                "catia_pocket",
                "Create a Pocket (cut extrusion) from a closed sketch. Without 'direction', a "
                "pocket that removes nothing is flipped once; a pocket that still removes "
                "nothing, or removes nothing in an explicit 'direction', fails with "
                "FEATURE_NO_EFFECT (the pocket stays in the tree). symmetric=true cuts 'depth' "
                "on EACH side of the sketch plane." + _EFFECT,
                {
                    "depth": {
                        "type": "number",
                        "description": "Cut depth in mm (> 0). Required for limit_type 'dimension'.",
                    },
                    "direction": {
                        "type": "string",
                        "enum": ["normal", "reverse"],
                        "description": "Cut side. Omit to let the tool flip once when nothing is removed.",
                    },
                    "symmetric": {
                        "type": "boolean",
                        "default": False,
                        "description": "Mirrored extent: cuts 'depth' on each side (reliable on V5-6R2020, where DirectionOrientation may not flip the cut side)",
                    },
                    "sketch_name": _SKETCH,
                    **_PRISM_LIMITS,
                },
            ),
            _tool(
                "catia_shaft",
                "Create a Shaft (solid of revolution) from a closed sketch. The revolution axis "
                "is the sketch's own V direction (default) or H direction; do not draw an axis "
                "line (rejected on V5-6R2020)." + _EFFECT,
                {
                    "angle": {"type": "number", "default": 360, "description": "Revolution angle in degrees, in (0, 360]"},
                    "sketch_name": _SKETCH,
                    "axis": {
                        "type": "string",
                        "enum": ["sketch_v", "sketch_h"],
                        "default": "sketch_v",
                        "description": "Revolution axis: the sketch's V (default) or H direction through its origin. sketch_h is not yet validated live.",
                    },
                },
            ),
            _tool(
                "catia_groove",
                "Create a Groove (revolution cut) from a closed sketch, around the sketch's V "
                "(default) or H direction." + _EFFECT,
                {
                    "angle": {"type": "number", "default": 360, "description": "Revolution angle in degrees, in (0, 360]"},
                    "sketch_name": _SKETCH,
                    "axis": {
                        "type": "string",
                        "enum": ["sketch_v", "sketch_h"],
                        "default": "sketch_v",
                        "description": "Revolution axis: the sketch's V (default) or H direction",
                    },
                },
            ),
            _tool(
                "catia_fillet",
                "Fillet edges of the active body. mode 'constant' (default) rounds 'edges' (or, "
                "when none are given, every edge of the last feature) with one radius; "
                "'variable' adds per-vertex radii (vertex_radii); 'face_face' fillets between "
                "two faces. Edges are tokens from catia_list_edges; a token listed before the "
                "solid changed fails with STALE_TOPOLOGY_TOKEN and nothing is created."
                + _EFFECT
                + " Modes 'variable' and 'face_face' are not yet validated live.",
                {
                    "radius": {"type": "number", "description": "Fillet radius in mm (> 0)"},
                    "edges": edge_list,
                    "edge_name": {"type": "string", "description": "A single edge (same as edges with one entry)"},
                    "mode": {
                        "type": "string",
                        "enum": ["constant", "variable", "face_face"],
                        "default": "constant",
                        "description": "Fillet type",
                    },
                    "propagation": {
                        "type": "string",
                        "enum": ["tangency", "minimal"],
                        "default": "tangency",
                        "description": "Edge propagation",
                    },
                    "faces": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 2,
                        "maxItems": 2,
                        "description": "mode 'face_face': the two faces, each " + _FACE_REF,
                    },
                    "vertex_radii": {
                        "type": "array",
                        "minItems": 1,
                        "description": "mode 'variable': radius imposed at vertices of the filleted edges",
                        "items": {
                            "type": "object",
                            "properties": {
                                "vertex": {"type": "string", "description": "Vertex token from catia_list_vertices (or 'Vertex.N')"},
                                "radius": {"type": "number", "minimum": 0, "description": "Radius at that vertex in mm"},
                            },
                            "required": ["vertex", "radius"],
                            "additionalProperties": False,
                        },
                    },
                    "rebind": _REBIND,
                },
                ("radius",),
            ),
            _tool(
                "catia_chamfer",
                "Chamfer edges of the active body: 'edges' (tokens from catia_list_edges) or, "
                "when none are given, every edge of the last feature. mode 'length_angle' "
                "(default) uses length + angle, 'length_length' uses length + length2." + _EFFECT,
                {
                    "length": {"type": "number", "description": "Chamfer length in mm (> 0)"},
                    "angle": {"type": "number", "default": 45, "description": "Chamfer angle in degrees, strictly between 0 and 90 (mode length_angle)"},
                    "length2": {"type": "number", "exclusiveMinimum": 0, "description": "Second length in mm (mode length_length)"},
                    "mode": {
                        "type": "string",
                        "enum": ["length_angle", "length_length"],
                        "default": "length_angle",
                        "description": "Chamfer definition. length_length is not yet validated live.",
                    },
                    "edges": edge_list,
                    "edge_name": {"type": "string", "description": "A single edge (same as edges with one entry)"},
                    "rebind": _REBIND,
                },
                ("length",),
            ),
            _tool(
                "catia_hole",
                "Create a Hole at the point of a sketch. Supports simple, tapered, counterbored "
                "and countersunk holes (head dimensions keep CATIA defaults). The depth is set "
                "on the bottom limit and read back. A hole that removes nothing is reversed "
                "once; if it still removes nothing the call fails with FEATURE_NO_EFFECT (the "
                "hole stays in the tree). Threaded holes use a standard thread table: with "
                "thread_standard metric_coarse and designation 'M6', CATIA sets the tap drill "
                "itself (diameter becomes 4.917 mm); the resulting values are read back. A "
                "smooth hole has any thread settings CATIA carried over from the previous hole "
                "reset. If CATIA rejects the hole (UPDATE_FAILED) it is removed; CATIA deletes "
                "the input sketch with it, so the error lists the sketch's points to recreate it.",
                {
                    "diameter": {
                        "type": "number",
                        "description": "Hole diameter in mm. For a standard thread, the nominal diameter (6 for M6); CATIA replaces it with the tap drill.",
                    },
                    "depth": {"type": "number", "description": "Hole depth in mm. Optional when through_all is true."},
                    "through_all": {
                        "type": "boolean",
                        "default": False,
                        "description": "Drill through the whole solid (bottom limit 'up to last') instead of to 'depth'",
                    },
                    "type": {
                        "type": "string",
                        "enum": ["simple", "counterbored", "countersunk", "tapered"],
                        "default": "simple",
                        "description": "Hole type",
                    },
                    "threaded": {
                        "type": "boolean",
                        "default": False,
                        "description": "Add threading. Implied by thread_standard, designation or thread_depth.",
                    },
                    "thread_standard": {
                        "type": "string",
                        "enum": list(_THREAD_STANDARDS),
                        "description": "Thread table (default metric_coarse). metric_coarse is field-proven on 3DEXPERIENCE R428; the others are unverified.",
                    },
                    "designation": {
                        "type": "string",
                        "description": "Thread designation from the table, e.g. 'M6'. Default for metric_coarse: 'M' + diameter. Required for metric_fine (e.g. 'M8x1'), unc and unf.",
                    },
                    "thread_depth": {
                        "type": "number",
                        "description": "Thread depth in mm (default: the hole depth). Must not exceed the hole depth.",
                    },
                    "sketch_name": {
                        "type": "string",
                        "description": "Sketch containing the hole centre point (default: the sketch still open or just closed)",
                    },
                },
                ("diameter",),
            ),
            _tool(
                "catia_thread",
                "Add a Thread / Tap feature on a cylindrical face (a cosmetic thread: the solid "
                "does not change). lateral_face is the cylinder, limit_face the planar face the "
                "thread starts from. Diameter, depth and pitch are read back. Not yet validated "
                "live. For a threaded hole use catia_hole with thread options instead.",
                {
                    "lateral_face": {"type": "string", "description": "Cylindrical face: " + _FACE_REF},
                    "limit_face": {"type": "string", "description": "Planar start face: " + _FACE_REF},
                    "depth": {"type": "number", "exclusiveMinimum": 0, "description": "Thread depth in mm"},
                    "diameter": {"type": "number", "exclusiveMinimum": 0, "description": "Thread diameter in mm (default: CATIA's value for the face)"},
                    "pitch": {"type": "number", "exclusiveMinimum": 0, "description": "Thread pitch in mm (default: CATIA's value)"},
                    "left_handed": {"type": "boolean", "default": False, "description": "Left-handed thread"},
                    "reverse": {"type": "boolean", "default": False, "description": "Reverse the thread direction from the limit face"},
                    "rebind": _REBIND,
                },
                ("lateral_face", "limit_face", "depth"),
            ),
            _tool(
                "catia_rect_pattern",
                "Create a Rectangular Pattern of a feature (default: the last one) in a grid "
                "along two directions." + _EFFECT,
                {
                    "dir1_edge": {
                        "type": "string",
                        "description": "Edge giving direction 1: " + _EDGE_REF + ". Pass with dir2_edge, two ADJACENT edges sharing a corner (CATIA rejects parallel directions). Omit both for the origin X and Y directions.",
                    },
                    "dir2_edge": {"type": "string", "description": "Edge giving direction 2, adjacent to dir1_edge"},
                    "dir1_count": {"type": "integer", "minimum": 1, "description": "Instances along direction 1"},
                    "dir1_spacing": {"type": "number", "description": "Spacing along direction 1 in mm"},
                    "dir2_count": {"type": "integer", "minimum": 1, "default": 1, "description": "Instances along direction 2"},
                    "dir2_spacing": {"type": "number", "default": 0, "description": "Spacing along direction 2 in mm"},
                    "dir1_reverse": {"type": "boolean", "default": False, "description": "Reverse direction 1"},
                    "dir2_reverse": {"type": "boolean", "default": False, "description": "Reverse direction 2"},
                    "feature_name": {"type": "string", "description": "Feature to pattern (default: the last feature)"},
                    "rebind": _REBIND,
                },
                ("dir1_count", "dir1_spacing"),
            ),
            _tool(
                "catia_circ_pattern",
                "Create a Circular Pattern of a feature (default: the last one) around an axis. "
                "On 3DEXPERIENCE the axis is a line kept (and reused) in the geometrical set "
                "'MCP_Construction'; on CATIA V5 the part must contain no geometrical set."
                + _EFFECT,
                {
                    "axis": {"type": "string", "enum": ["x", "y", "z"], "description": "Rotation axis direction (default z)"},
                    "center": {**_XYZ, "description": "Point [x, y, z] in mm the rotation axis passes through (default origin)"},
                    "count": {"type": "integer", "description": "Number of instances around the circle (>= 1)"},
                    "angular_spacing": {"type": "number", "description": "Angular spacing in degrees (default 360 / count)"},
                    "feature_name": {"type": "string", "description": "Feature to pattern (default: the last feature)"},
                },
                ("count",),
            ),
            _tool(
                "catia_user_pattern",
                "Create a User Pattern: copies of a feature placed on the points of a sketch "
                "(e.g. arbitrary bolt layouts). Draw the points with catia_sketch_point in a "
                "dedicated sketch and close it; pass its name from catia_close_sketch. Points "
                "must not coincide with the seed feature's position. On 3DEXPERIENCE a Hole "
                "seed is refused with UNSUPPORTED_CAPABILITY (CATIA rejects it); cut circles "
                "with catia_pocket instead." + _EFFECT,
                {
                    "count": {
                        "type": "integer",
                        "description": "Instance count handed to CATIA (>= 1); the positions come from the sketch points",
                    },
                    "sketch_name": {"type": "string", "description": "Name of the points sketch (e.g. 'Sketch.3')"},
                    "feature_name": {"type": "string", "description": "Feature to pattern (default: the last feature)"},
                },
                ("count", "sketch_name"),
            ),
            _tool(
                "catia_mirror",
                "Mirror the active body's whole solid about a plane (ShapeFactory.AddNewMirror "
                "mirrors the body; it cannot mirror a single feature). To mirror one feature, "
                "build it in its own body (catia_add_body), mirror that body, then join it "
                "with catia_boolean." + _EFFECT,
                {
                    "plane": {
                        "type": "string",
                        "description": "Mirror plane: 'xy', 'yz', 'zx', a plane's tree name, or a planar face: " + _FACE_REF,
                    },
                    "rebind": _REBIND,
                },
                ("plane",),
            ),
            _tool(
                "catia_shell",
                "Shell the active body: hollow it out leaving walls of the given thickness, "
                "opening the listed faces. If CATIA refuses one of the faces nothing is kept."
                + _EFFECT,
                {
                    "thickness": {"type": "number", "exclusiveMinimum": 0, "description": "Inside wall thickness in mm"},
                    "outside_thickness": {"type": "number", "minimum": 0, "default": 0, "description": "Outside thickness in mm"},
                    "faces_to_remove": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "description": "Faces to open, each " + _FACE_REF + "; the first one anchors the shell",
                    },
                    "rebind": _REBIND,
                },
                ("thickness", "faces_to_remove"),
            ),
            _tool(
                "catia_draft",
                "Add a Draft Angle to a face. The pulling direction is the normal of an origin "
                "plane; the neutral element is that plane unless neutral_element is given."
                + _EFFECT,
                {
                    "angle": {"type": "number", "description": "Draft angle in degrees (not 0)"},
                    "face_name": {"type": "string", "description": "Face to draft: " + _FACE_REF},
                    "pulling_direction": {
                        "type": "string",
                        "enum": list(_ORIGIN_PLANES),
                        "default": "xy",
                        "description": "Origin plane whose normal is the pulling direction",
                    },
                    "neutral_element": {
                        "type": "string",
                        "description": "Neutral plane or face (default: the pulling-direction plane): a plane name or " + _FACE_REF + ". Not yet validated live.",
                    },
                    "rebind": _REBIND,
                },
                ("angle", "face_name"),
            ),
            _tool(
                "catia_thickness",
                "Add (offset > 0) or remove (offset < 0) thickness on a face. Caution "
                "(field-proven on 3DEXPERIENCE R428 SP6): CATIA also offsets every face "
                "tangent-connected to the chosen one, so fillets and side walls grow too. To "
                "grow a body uniformly along one axis, use catia_scale_body instead." + _EFFECT,
                {
                    "offset": {"type": "number", "description": "Offset in mm (positive adds material, negative removes; not 0)"},
                    "face_name": {"type": "string", "description": "Face to thicken: " + _FACE_REF},
                    "rebind": _REBIND,
                },
                ("offset", "face_name"),
            ),
            _tool(
                "catia_scale_body",
                "Scale one body per axis with a Part Design Affinity "
                "(ShapeFactory.AddNewAffinity2). Give 'axis' + 'ratio' (e.g. axis='z', "
                "ratio=1.0012 grows only Z) or 'ratios' [x, y, z]. The scaling origin stays "
                "fixed: a point name, 'xy-origin' (default, the absolute origin) or [x, y, z] "
                "(a point is created in the 'MCP_Construction' geometrical set). Verified by "
                "the body's bounding box and volume before and after (expected = before x "
                "ratio); a mismatch fails with WRONG_GEOMETRY_EFFECT. Unlike catia_thickness, "
                "this does not spill onto tangent-connected faces. Axes are the absolute X/Y/Z.",
                {
                    "body_name": {"type": "string", "description": "Body to scale (default: the active body)"},
                    "axis": {"type": "string", "enum": ["x", "y", "z"], "description": "Single axis to scale (with 'ratio')"},
                    "ratio": {"type": "number", "exclusiveMinimum": 0, "description": "Scale ratio along 'axis' (1 = unchanged)"},
                    "ratios": {
                        "type": "array",
                        "items": {"type": "number", "exclusiveMinimum": 0},
                        "minItems": 3,
                        "maxItems": 3,
                        "description": "[x_ratio, y_ratio, z_ratio] (instead of axis + ratio)",
                    },
                    "origin": {
                        "description": "Fixed point of the scaling: a point's tree name, 'xy-origin' (default) or [x, y, z] in mm",
                        "oneOf": [{"type": "string"}, _XYZ],
                    },
                },
            ),
            _tool(
                "catia_translate_body",
                "Move a body by a vector with a Part Design Translation feature "
                "(ShapeFactory.AddNewTranslate2). Verified by the body's centre of gravity "
                "before and after (it must move by the vector) and an unchanged volume; a "
                "mismatch fails with WRONG_GEOMETRY_EFFECT. Not yet validated live.",
                {
                    "body_name": _BODY,
                    "vector": {**_XYZ, "description": "Translation [dx, dy, dz] in mm (not all zero)"},
                },
                ("vector",),
            ),
            _tool(
                "catia_rotate_body",
                "Rotate a body about an axis with a Part Design Rotation feature "
                "(ShapeFactory.AddNewRotate2). The axis is 'x', 'y' or 'z' through 'center' (a "
                "construction line kept in 'MCP_Construction'), or a named line. A positive "
                "angle follows the right-hand rule about the axis; the centre of gravity is "
                "checked and the angle is reversed once if CATIA turned the other way. Not "
                "yet validated live.",
                {
                    "body_name": _BODY,
                    "axis": {"type": "string", "enum": ["x", "y", "z"], "default": "z", "description": "Axis direction (with center)"},
                    "center": {**_XYZ, "description": "Point [x, y, z] in mm the axis passes through (default origin)"},
                    "axis_element": {"type": "string", "description": "Tree name of a line to rotate about (instead of axis + center); its sense is CATIA's"},
                    "angle_deg": {"type": "number", "description": "Rotation angle in degrees (not 0)"},
                },
                ("angle_deg",),
            ),
            _tool(
                "catia_copy_body",
                "Copy a body inside the active part through the clipboard (Selection.Copy / "
                "Paste; the Windows clipboard content is replaced). mode 'with_history' keeps "
                "the feature tree, 'result' pastes the solid only. Verified by the new body's "
                "existence and volume. The active body is unchanged. Not yet validated live.",
                {
                    "body_name": {"type": "string", "description": "Body to copy"},
                    "new_name": {"type": "string", "description": "Name for the copy (default: CATIA's)"},
                    "mode": {
                        "type": "string",
                        "enum": ["with_history", "result"],
                        "default": "with_history",
                        "description": "What to paste",
                    },
                },
                ("body_name",),
            ),
            _tool(
                "catia_delete_feature",
                "Delete a feature, sketch, body or GSD element by name, then update the part. "
                "If the update fails afterwards (other features depended on it) the call "
                "fails with UPDATE_FAILED: the element is gone and the dependants are in "
                "error. The volume before and after is returned.",
                {
                    "feature_name": {"type": "string", "description": "Name of the element to delete (see catia_list_features)"},
                },
                ("feature_name",),
                destructive=True,
            ),
            _tool(
                "catia_edit_feature",
                "Change one parameter of an existing feature and update the part, with "
                "read-back. 'parameter' is an alias (first_limit / height / depth / "
                "second_limit, radius, diameter, angle, length1, length2, thickness, offset, "
                "pitch, thread_depth, ratio_x/y/z, instances_1, spacing_1, angular_instances, "
                "angular_spacing), an automation property path ending in a parameter (e.g. "
                "'FirstLimit.Dimension'), or the feature's knowledge parameter name. If the "
                "update fails the old value is restored and the call fails with "
                "UPDATE_FAILED. The volume before and after is returned. Not yet validated live.",
                {
                    "feature_name": {"type": "string", "description": "Feature to edit (e.g. 'Pad.1')"},
                    "parameter": {"type": "string", "description": "Alias, property path or parameter name"},
                    "value": {"type": ["number", "string", "boolean"], "description": "New value (lengths in mm, angles in degrees)"},
                },
                ("feature_name", "parameter", "value"),
                idempotent=True,
            ),
            _tool(
                "catia_set_in_work_object",
                "Define the in-work object: the feature after which, or the body in which, the "
                "next features are created (CATIA's 'Define In Work Object'). Naming a feature "
                "rolls the body back to that feature for insertion; naming a body resumes at "
                "its end and makes it the active body. Read back afterwards.",
                {
                    "name": {"type": "string", "description": "Feature or body name"},
                },
                ("name",),
                idempotent=True,
            ),
            _tool(
                "catia_reorder_feature",
                "Move a feature after another feature of the same body. CATIA's automation API "
                "has no reorder call, so this cuts the feature and pastes it after the target "
                "through the selection: features that depend on it can break, the pasted "
                "feature may get a new name, and the clipboard is replaced. It runs only with "
                "confirm_cut_paste=true (otherwise UNSUPPORTED_CAPABILITY, nothing changed) "
                "and is NOT yet validated live. To create a new feature earlier in the tree, "
                "prefer catia_set_in_work_object.",
                {
                    "feature_name": {"type": "string", "description": "Feature to move"},
                    "after": {"type": "string", "description": "Feature of the same body to place it after"},
                    "confirm_cut_paste": {"type": "boolean", "default": False, "description": "Must be true to run the cut/paste recipe"},
                },
                ("feature_name", "after"),
                destructive=True,
            ),
            _tool(
                "catia_list_features",
                "List the solid features of a body (default: the active body; 'all' for every "
                "body) with index, name, type, owning body, and whether each is deactivated "
                "or out of date when CATIA says so. Also reports the in-work object.",
                {
                    "body_name": {"type": "string", "description": "Body name, or 'all' (default: the active body)"},
                    "include_parameters": {
                        "type": "boolean",
                        "default": False,
                        "description": "Also list each feature's parameters (name, value); slower",
                    },
                },
                read_only=True,
            ),
            _tool(
                "catia_list_edges",
                "List the edges of a body's final solid. Each has an opaque 'token' to pass to "
                "catia_fillet, catia_chamfer and catia_rect_pattern, the legacy name 'Edge.N', "
                "and descriptors: type (line / circle / curve), length_mm, direction or "
                "axis_direction, radius_mm, and on CATIA V5 start_mm, end_mm and centroid_mm "
                "(3DEXPERIENCE R428 exposes no points on an edge: select there by type, "
                "direction and length). detail='full' adds the producing feature. Filters "
                "select deterministically. Tokens are valid until the solid changes; after "
                "that they fail with STALE_TOPOLOGY_TOKEN. data.coverage says whether every "
                "edge of the solid is listed (on 3DEXPERIENCE a fallback lists the last "
                "feature's edges only). Lengths are cross-checked against vertex coordinates; "
                "a listing whose unit could not be checked carries a warning.",
                _list_cells_schema("edge"),
                read_only=True,
            ),
            _tool(
                "catia_list_faces",
                "List the faces of a body's final solid. Each has an opaque 'token' to pass to "
                "catia_shell, catia_draft, catia_thickness, catia_thread, catia_create_sketch "
                "and the pad / pocket limit, the legacy name 'Face.N', and descriptors: type "
                "(plane / cylinder / cone / sphere / surface), area_mm2, centroid_mm, normal "
                "(planes, pointing away from the body's centre of gravity), axis_direction and "
                "radius_mm (cylinders). detail='full' adds the producing feature ('Pad.1', "
                "'Pocket.1', 'CircPattern.1_ResultOUT'). Example: the top face is "
                "type='plane', direction='+z', sort_by='z', descending=true, limit=1. Tokens "
                "are valid until the solid changes; after that they fail with "
                "STALE_TOPOLOGY_TOKEN. Confirmed live on 3DEXPERIENCE R428 SP6 (2026-11-10).",
                _list_cells_schema("face"),
                read_only=True,
            ),
            _tool(
                "catia_list_vertices",
                "List the vertices of a body's final solid with a token, the legacy name "
                "'Vertex.N' and point_mm. Tokens feed catia_fillet's vertex_radii.",
                _list_cells_schema("vertex"),
                read_only=True,
            ),
            _tool(
                "catia_rib",
                "Create a Rib: sweep a closed profile along a center curve, adding material. "
                "Profile and center curve are sketch or curve element names (close the "
                "sketches first)." + _EFFECT,
                {
                    "profile": {"type": "string", "description": "Profile sketch/curve name (closed)"},
                    "center_curve": {"type": "string", "description": "Center curve sketch/curve name"},
                },
                ("profile", "center_curve"),
            ),
            _tool(
                "catia_slot",
                "Create a Slot: sweep a closed profile along a center curve, removing "
                "material." + _EFFECT,
                {
                    "profile": {"type": "string", "description": "Profile sketch/curve name (closed)"},
                    "center_curve": {"type": "string", "description": "Center curve sketch/curve name"},
                },
                ("profile", "center_curve"),
            ),
            _tool(
                "catia_add_body",
                "Add a new Body to the active part and make it the active body: new sketches "
                "and features go into it until catia_set_active_body changes it. Combine "
                "bodies with catia_boolean.",
                {"name": {"type": "string", "description": "Optional body name"}},
            ),
            _tool(
                "catia_set_active_body",
                "Choose the body that receives new sketches and features (by name, e.g. "
                "'Body.2'). Omit body_name to go back to the part's main body.",
                {"body_name": {"type": "string", "description": "Body name; omit for the main body"}},
                idempotent=True,
            ),
            _tool(
                "catia_boolean",
                "Boolean operation of a body into a target body (default: the part's main "
                "body): add (union), remove (subtract), intersect, or assemble. The target "
                "becomes the active body afterwards (the operated body is consumed). A "
                "boolean CATIA rejects on update fails with UPDATE_FAILED and is left in the "
                "tree (data.removed false): it is not deleted automatically, because that "
                "could delete the operated body."
                + _EFFECT,
                {
                    "operation": {
                        "type": "string",
                        "enum": ["add", "remove", "intersect", "assemble"],
                        "description": "Boolean operation",
                    },
                    "body_name": {"type": "string", "description": "Body operated into the target (not the main body)"},
                    "target_body": {"type": "string", "description": "Body receiving the operation (default: main body)"},
                },
                ("operation", "body_name"),
            ),
            _tool(
                "catia_rename_feature",
                "Rename a feature, sketch, body, geometrical set or GSD element of the active "
                "part. The new name is read back.",
                {
                    "name": {"type": "string", "description": "Current name (e.g. 'Pad.1')"},
                    "new_name": {"type": "string", "description": "New name"},
                },
                ("name", "new_name"),
                idempotent=True,
            ),
            _tool(
                "catia_set_feature_active",
                "Activate or deactivate (suppress) a feature of the active part, then update "
                "the part. Deactivated features stay in the tree. If the update fails the "
                "previous state is restored and the call fails with UPDATE_FAILED.",
                {
                    "name": {"type": "string", "description": "Feature name (e.g. 'Pocket.2')"},
                    "active": {"type": "boolean", "description": "true = activate, false = deactivate"},
                },
                ("name", "active"),
                idempotent=True,
            ),
            _tool(
                "catia_set_visibility",
                "Show or hide elements of the active part (bodies, features, sketches, GSD "
                "elements, geometrical sets).",
                {
                    "names": {"type": "array", "items": {"type": "string"}, "minItems": 1, "description": "Element names"},
                    "visible": {"type": "boolean", "description": "true = show, false = hide"},
                },
                ("names", "visible"),
                idempotent=True,
            ),
            _tool(
                "catia_set_color",
                "Set the display color (RGB 0-255) of elements of the active part.",
                {
                    "names": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "description": "Element names (bodies, features, GSD elements)",
                    },
                    "rgb": {
                        "type": "array",
                        "items": {"type": "integer", "minimum": 0, "maximum": 255},
                        "minItems": 3,
                        "maxItems": 3,
                        "description": "[red, green, blue], 0-255",
                    },
                },
                ("names", "rgb"),
                idempotent=True,
            ),
        ]

    # ── dispatch ──

    def execute(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self._auto_closed_sketch = None
        self._tool = tool_name
        self._warnings = []
        self._consumed = []
        self._part_obj = None
        self._generation_before = None
        shape_changing = tool_name not in _READ_ONLY and tool_name not in _SHAPE_NEUTRAL
        try:
            result = self._dispatch(tool_name, arguments)
        except CATIAToolError as error:
            note = self._auto_close_note()
            if note:
                # The sketch was closed before the failure: CATIA changed.
                error.args = (f"{error} {note}",)
                if error.modified is False:
                    error.modified = None
            if shape_changing and error.modified is not False:
                self._bump_generation()
            raise
        except Exception:
            if shape_changing:
                self._bump_generation()
            raise
        note = self._auto_close_note()
        if note:
            result["warnings"].append(note)
        if shape_changing and result["effects"].get("modified") is not False:
            after = self._bump_generation()
            if after is not None:
                generations = {
                    "topology_generation_before": self._generation_before,
                    "topology_generation_after": after,
                }
                result["effects"].update(generations)
        return result

    def _part(self) -> Any:
        """The active Part, resolved once per call; the first resolution
        records the topology generation the call started from."""
        if self._part_obj is None:
            self._part_obj = self.conn.get_active_part()
            self._generation_before = topology.current_generation(self.conn, self._part_obj)
        return self._part_obj

    def _bump_generation(self) -> int | None:
        """Invalidate the part's topology tokens after a shape change (or an
        attempt whose outcome is unknown)."""
        try:
            part = self._part_obj if self._part_obj is not None else self.conn.get_active_part()
            return topology.bump_generation(self.conn, part)
        except Exception:
            return None

    def _result(
        self,
        message: str,
        data: dict[str, Any],
        *,
        effects: dict[str, Any] | None = None,
        modified: bool | None = True,
    ) -> dict[str, Any]:
        if effects is not None:
            data = {**data, "effects": effects}
        if self._consumed:
            data = {**data, "topology_references": list(self._consumed)}
        result = operation_result(
            tool=self._tool,
            ok=True,
            code="OK",
            message=message,
            data=data,
            modified=modified,
            warnings=list(self._warnings),
        )
        if effects:
            result["effects"].update(effects)
        return result

    def _warn(self, text: str) -> None:
        if text and text not in self._warnings:
            self._warnings.append(text)

    def _auto_close_note(self) -> str:
        name, self._auto_closed_sketch = self._auto_closed_sketch, None
        if not name:
            return ""
        return (
            f"Note: sketch '{name}' was still open in the sketcher; it was closed "
            "automatically before building the feature (call catia_close_sketch "
            "after drawing to avoid this)."
        )

    def _dispatch(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        match tool_name:
            case "catia_pad":
                return self._pad(arguments)
            case "catia_pocket":
                return self._pocket(arguments)
            case "catia_shaft":
                return self._revolve("Shaft", arguments)
            case "catia_groove":
                return self._revolve("Groove", arguments)
            case "catia_fillet":
                return self._fillet(arguments)
            case "catia_chamfer":
                return self._chamfer(arguments)
            case "catia_hole":
                return self._hole(arguments)
            case "catia_thread":
                return self._thread(arguments)
            case "catia_rect_pattern":
                return self._rect_pattern(arguments)
            case "catia_user_pattern":
                return self._user_pattern(arguments)
            case "catia_circ_pattern":
                return self._circ_pattern(arguments)
            case "catia_mirror":
                return self._mirror(arguments)
            case "catia_shell":
                return self._shell(arguments)
            case "catia_draft":
                return self._draft(arguments)
            case "catia_thickness":
                return self._thickness(arguments)
            case "catia_scale_body":
                return self._scale_body(arguments)
            case "catia_translate_body":
                return self._translate_body(arguments)
            case "catia_rotate_body":
                return self._rotate_body(arguments)
            case "catia_copy_body":
                return self._copy_body(arguments)
            case "catia_delete_feature":
                return self._delete_feature(arguments)
            case "catia_edit_feature":
                return self._edit_feature(arguments)
            case "catia_set_in_work_object":
                return self._set_in_work_object(arguments["name"])
            case "catia_reorder_feature":
                return self._reorder_feature(arguments)
            case "catia_list_features":
                return self._list_features(arguments)
            case "catia_list_faces":
                return self._list_cells("Face", arguments)
            case "catia_list_edges":
                return self._list_cells("Edge", arguments)
            case "catia_list_vertices":
                return self._list_cells("Vertex", arguments)
            case "catia_rib":
                return self._sweep_feature("rib", arguments)
            case "catia_slot":
                return self._sweep_feature("slot", arguments)
            case "catia_add_body":
                return self._add_body(arguments.get("name"))
            case "catia_set_active_body":
                return self._set_active_body(arguments.get("body_name"))
            case "catia_boolean":
                return self._boolean(arguments)
            case "catia_rename_feature":
                return self._rename(arguments["name"], arguments["new_name"])
            case "catia_set_feature_active":
                return self._set_feature_active(arguments["name"], bool(arguments["active"]))
            case "catia_set_visibility":
                return self._set_visibility(arguments["names"], bool(arguments["visible"]))
            case "catia_set_color":
                return self._set_color(arguments["names"], arguments["rgb"])
            case _:
                raise ValueError(f"Unknown part design tool: {tool_name}")

    # ── sketches ──

    def _close_open_sketch(self) -> Any | None:
        """Close the sketch the sketcher left in edition, if any.

        A solid feature built while a sketch is still in edition can use an
        unclosed profile. The sketcher records its open sketch on the shared
        connection (``connection.open_sketch``); close it the way
        catia_close_sketch does (CloseEdition, then UpdateObject) and return
        it so a call without ``sketch_name`` builds on the sketch that was
        just drawn. Needs live validation: closing a sketch from Part Design
        tools rather than catia_close_sketch is not field-proven.
        """
        sketch = getattr(self.conn, "open_sketch", None)
        if sketch is None:
            return None
        self.conn.open_sketch = None
        try:
            name = str(sketch.Name)
        except Exception:
            name = "sketch"
        try:
            sketch.CloseEdition()
        except Exception as e:
            # Still open in CATIA: keep publishing it, or the sketcher would
            # report "already closed" and refuse to close it on the retry.
            self.conn.open_sketch = sketch
            raise CATIAToolError(
                f"Sketch '{name}' was still open in the sketcher and could not be closed "
                f"automatically ({e}). Close it with catia_close_sketch, then retry.",
                modified=None,
            ) from e
        try:
            self._part().UpdateObject(sketch)
        except Exception:
            pass
        self._auto_closed_sketch = name
        self._remember_closed_sketch(name)
        return sketch

    def _remember_closed_sketch(self, name: str) -> None:
        """Publish the sketch just closed as ``connection.last_closed_sketch``
        (the sketch name), the hint _default_sketch prefers over a
        positional pick. The sketcher sets the same attribute when it closes
        a sketch."""
        try:
            self.conn.last_closed_sketch = name
        except Exception:
            pass

    def _named_sketch(self, part: Any, body: Any, sketch_name: str) -> Any:
        sketches = body.Sketches
        try:
            return sketches.Item(sketch_name)
        except Exception:
            pass
        try:
            # A sketch of another body, or one in a geometrical set.
            return find_element(part, sketch_name)
        except Exception:
            names = ", ".join(str(sketches.Item(i).Name) for i in range(1, sketches.Count + 1))
            raise ObjectNotFound(
                f"No sketch named '{sketch_name}' in the active body or the geometrical sets. "
                f"Sketches of the active body: {names or 'none'}."
            ) from None

    def _default_sketch(self, part: Any, body: Any) -> Any:
        """The sketch a feature without ``sketch_name`` builds on.

        ``Sketches.Item(Count)`` is not trustworthy for this: field-proven,
        right after CloseEdition the last item can still resolve to the
        PREVIOUS sketch. The sketch that was last closed is therefore taken
        by NAME from ``connection.last_closed_sketch`` (set by this module's
        automatic close and by the sketcher's catia_close_sketch). Only when
        no such hint exists for this part does the positional pick remain,
        and the result then carries a warning naming the sketch used."""
        hint = getattr(self.conn, "last_closed_sketch", None)
        name = None
        if isinstance(hint, dict):
            if hint.get("part") in (None, topology.part_key(self.conn, part)):
                name = hint.get("name")
        elif isinstance(hint, str):
            name = hint
        if name:
            try:
                return body.Sketches.Item(name)
            except Exception:
                pass
        sketches = body.Sketches
        if sketches.Count == 0:
            raise ObjectNotFound("No sketches found in the active body. Create a sketch first.")
        sketch = sketches.Item(sketches.Count)
        self._warn(
            f"No sketch_name was given: used '{com_name(sketch)}', the last sketch of body "
            f"'{com_name(body)}' by position. Right after a sketch is closed CATIA can still "
            "return the previous one there; pass sketch_name to be certain."
        )
        return sketch

    def _profile_sketch(self, part: Any, body: Any, sketch_name: str | None) -> Any:
        """The sketch a profile-based feature builds on: the named one, else
        the sketch just closed automatically, else the last closed one."""
        closed = self._close_open_sketch()
        if sketch_name:
            return self._named_sketch(part, body, sketch_name)
        if closed is not None:
            return closed
        return self._default_sketch(part, body)

    def _build_body(self, part: Any, active_body: Any, sketch: Any) -> Any:
        """The ONE body a profile-based feature is built in, measured in and
        reported in.

        CATIA builds a solid feature in the in-work object, and (V5-6R2020)
        refuses it with E_FAIL unless that is the body owning the profile
        sketch. A sketch named from another body, or one auto-closed after
        the active body changed, therefore builds in ITS body: that body is
        returned, with a warning, so volume before / after, the direction
        checks and ``data.body`` all describe the body that changed. A
        sketch of a geometrical set (or one whose owner cannot be read)
        builds in the active body: a geometrical set is never put in work
        for a solid feature.

        UNVERIFIED live: that CATIA accepts a solid feature on a sketch of
        a non-active body once that body is in work."""
        owner = _sketch_owner(sketch)
        if owner is None or owner is active_body:
            return active_body
        owner_name = com_name(owner, "")
        if not owner_name or owner_name == com_name(active_body, ""):
            return active_body
        try:
            in_geoset = str(sketch.Parent.Name) == "HybridSketches"
        except Exception:
            in_geoset = False
        if in_geoset:
            return active_body
        is_body = False
        try:
            part.Bodies.Item(owner_name)
            is_body = True
        except Exception:
            # Not a top-level body: a body nested under a boolean still
            # exposes Shapes and Sketches; a geometrical set exposes neither.
            is_body = (
                safe_get(owner, "Shapes") is not None and safe_get(owner, "Sketches") is not None
            )
        if not is_body:
            return active_body
        self._warn(
            f"Sketch '{com_name(sketch)}' belongs to body '{owner_name}', not to the active "
            f"body '{com_name(active_body)}': the feature is built, measured and reported in "
            f"'{owner_name}'. Call catia_set_active_body to keep working in that body."
        )
        return owner

    def _get_last_shape(self, body: Any, feature_name: str | None = None) -> Any:
        """A feature of `body` by name, or its last one."""
        shapes = body.Shapes
        if feature_name:
            try:
                return shapes.Item(feature_name)
            except Exception:
                names = ", ".join(str(shapes.Item(i).Name) for i in range(1, shapes.Count + 1))
                raise ObjectNotFound(
                    f"No feature named '{feature_name}' in the active body. "
                    f"Available: {names or 'none'}."
                ) from None
        if shapes.Count == 0:
            raise ObjectNotFound("No features found in the active body.")
        return shapes.Item(shapes.Count)

    # ── in-work object, measurement, update ──

    def _ensure_solid_inwork(self, part: Any, body: Any) -> None:
        """Make sure the next solid feature lands in `body`.

        Freshly created parts start with a Geometrical Set in work, and every
        GSD tool leaves its new shape in work; solid features then fail with
        E_FAIL (field-verified on V5-6R2020). The in-work object is kept
        when it already is the body or one of its features (an insertion
        point chosen with catia_set_in_work_object); otherwise the body
        becomes the in-work object."""
        try:
            name = str(part.InWorkObject.Name)
            if name == str(body.Name):
                return
            body.Shapes.Item(name)
            return
        except Exception:
            pass
        try:
            part.InWorkObject = body
        except Exception:
            pass

    def _volume(self, part: Any, body: Any) -> float | None:
        """Measure the body's solid volume in mm3, or None if unavailable."""
        return self.measure.body_volume_mm3(part, body)

    def _volume_before_feature(self, part: Any, body: Any) -> float | None:
        """Body volume before an additive feature. A body without solid
        features holds no material (0 mm3) even where measuring an empty
        body fails, so the first pad of a body is verified too."""
        try:
            if body.Shapes.Count == 0:
                return 0.0
        except Exception:
            pass
        return self._volume(part, body)

    def _face_count(self, body: Any) -> int | None:
        """Number of faces of the body's final shape, or None. Used where a
        feature can change the solid without moving its volume."""
        try:
            if int(body.Shapes.Count) == 0:
                return 0
            with preserved_selection(self.conn.hso) as sel:
                return search_cells(sel, body, "Face", is_3dx=self.conn.is_3dx).count
        except Exception:
            return None

    def _effects(
        self,
        before: float | None,
        after: float | None,
        *,
        verified: bool,
        faces_before: int | None = None,
        faces_after: int | None = None,
    ) -> dict[str, Any]:
        effects: dict[str, Any] = {
            "volume_before_mm3": None if before is None else round(before, 4),
            "volume_after_mm3": None if after is None else round(after, 4),
            "volume_delta_mm3": None if before is None or after is None else round(after - before, 4),
            "verified": verified,
        }
        if faces_before is not None and faces_after is not None:
            effects["face_count_before"] = faces_before
            effects["face_count_after"] = faces_after
        return effects

    @staticmethod
    def _effect_text(effects: dict[str, Any]) -> str:
        delta = effects.get("volume_delta_mm3")
        if delta is None:
            return ""
        before, after = effects["volume_before_mm3"], effects["volume_after_mm3"]
        verb = "Added" if delta > 0 else "Removed"
        if delta == 0:
            return f" Volume unchanged ({before:.1f} mm3)."
        return f" {verb} {abs(delta):.1f} mm3 ({before:.1f} -> {after:.1f})."

    def _judge(
        self,
        name: str,
        label: str,
        expect: str,
        before: float | None,
        after: float | None,
        *,
        faces_before: int | None = None,
        faces_after: int | None = None,
        hint: str = "",
    ) -> dict[str, Any]:
        """Classify a feature's geometry effect; return the effects on OK,
        raise FEATURE_NO_EFFECT / WRONG_GEOMETRY_EFFECT otherwise. The
        feature stays in the tree in both failure cases (removing it can
        delete the sketch it absorbed), so both report modified=True: the
        model DID change, by one feature, whatever its volume did.

        Confirmed live on R428 SP6 (2026-11-10): OK for a pad (0 -> 240000
        mm3), a pocket and a circular pattern; FEATURE_NO_EFFECT for a
        boolean add of a body lying inside the target ('Add.1' stayed in
        the tree, volume unchanged)."""
        outcome = classify_effect(
            expect, before, after, faces_before=faces_before, faces_after=faces_after
        )
        effects = self._effects(
            before, after, verified=outcome == "OK", faces_before=faces_before, faces_after=faces_after
        )
        if outcome == "OK":
            return effects
        if outcome == "UNVERIFIED":
            self._warn(
                f"{label} '{name}': volume verification unavailable on this installation, "
                "so the geometry effect was not verified."
            )
            return effects
        volumes = f"volume {before:.1f} -> {after:.1f} mm3"
        if outcome == "FEATURE_NO_EFFECT":
            verb = {
                "add": "added no material",
                "remove": "removed no material",
                "change": "did not change the solid",
            }[expect]
            error: CATIAToolError = FeatureNoEffect(
                f"{label} '{name}' was created in the tree but {verb} ({volumes}). "
                f"{hint}Delete it with catia_delete_feature.",
                modified=True,
            )
        else:
            did = {
                "add": "removed material instead of adding it",
                "remove": "added material instead of removing it",
                "same": "changed the body volume, which it must not",
            }.get(expect, "changed the solid the wrong way")
            error = WrongGeometryEffect(
                f"{label} '{name}' was created but {did} ({volumes}). It remains in the "
                "tree: delete it with catia_delete_feature.",
                modified=True,
            )
        error.data = self._left_in_tree(name, effects)
        raise error

    @staticmethod
    def _left_in_tree(name: str, effects: dict[str, Any] | None = None) -> dict[str, Any]:
        """Failure data for a feature that exists in the tree but is not
        what was asked for: its name, that it is still there, and the tool
        that removes it."""
        data: dict[str, Any] = {
            "feature": name,
            "feature_created": True,
            "removed": False,
            "next_actions": ["catia_delete_feature"],
        }
        if effects is not None:
            data["effects"] = effects
        return data

    def _safe_update(
        self,
        part: Any,
        feature: Any,
        *,
        full_update_fallback: bool = False,
        body: Any | None = None,
        sketch: Any | None = None,
    ) -> None:
        """Update a feature; if CATIA rejects it, remove the broken feature
        from the tree so a failed attempt does not poison later features.

        ``full_update_fallback`` keeps the V5-6R2020 (B30) recipe of Shaft,
        Groove and Hole: when UpdateObject raises, a full ``part.Update()``
        is tried before the feature is declared broken.

        Raises UPDATE_FAILED saying, from a read-back of the tree, whether
        the feature was removed, still needs catia_delete_feature, or could
        not be checked. ``body`` (the body the feature was built in) helps
        that read-back; ``sketch`` (the profile sketch) makes the error say
        whether the sketch survived the removal.

        Not for booleans: deleting a boolean can delete the operated body
        (see _boolean).
        """
        try:
            part.UpdateObject(feature)
            return
        except Exception as e:
            error = e
        if full_update_fallback:
            try:
                part.Update()
                return
            except Exception as e:
                error = e
        self._raise_update_failed(feature, error, body=body, sketch=sketch)

    def _feature_container(self, feature: Any, name: str, body: Any | None = None) -> Any | None:
        """The body whose Shapes lists `feature` under `name`, or None when
        it cannot be found: the hinted body, the feature's parents, then
        the part's top-level bodies."""
        if not name:
            return None
        candidates: list[Any] = []
        if body is not None:
            candidates.append(body)
        try:
            parent = feature.Parent
            candidates.append(parent)
            candidates.append(parent.Parent)
        except Exception:
            pass
        try:
            candidates.extend(iter_items(self._part().Bodies))
        except Exception:
            pass
        for candidate in candidates:
            try:
                candidate.Shapes.Item(name)
                return candidate
            except Exception:
                continue
        return None

    def _remove_feature(self, feature: Any, body: Any | None = None) -> bool | None:
        """Delete one feature through the selection and READ BACK the result.

        True   the feature was listed in its body before and is not any more
        False  Selection.Delete raised, or the feature is still listed
        None   the delete did not raise but the result could not be read
               back (the feature's body was not found, or its Shapes could
               not be read afterwards)

        A Delete() that returns without error is not evidence: only the
        read-back makes ``removed`` true.
        """
        name = com_name(feature, "")
        container = self._feature_container(feature, name, body)
        selection = None
        try:
            selection = self.conn.hso
            selection.Clear()
            selection.Add(feature)
            selection.Delete()
        except Exception:
            return False
        finally:
            if selection is not None:
                try:
                    selection.Clear()
                except Exception:
                    pass
        if container is None:
            return None
        try:
            shapes = container.Shapes
            int(shapes.Count)
        except Exception:
            return None
        try:
            shapes.Item(name)
        except Exception:
            return True
        return False

    @staticmethod
    def _removal_text(name: str, removed: bool | None, retry: str = "") -> str:
        """The sentence of a failure message that says what became of the
        rejected feature, for the three outcomes of _remove_feature."""
        if removed is True:
            return (
                "it was removed from the tree (read back: its body no longer lists it), "
                f"so no broken feature is left behind. {retry}"
            ).rstrip()
        if removed is False:
            return (
                "it could NOT be removed automatically and remains in the tree in "
                f"error: delete '{name}' with catia_delete_feature before continuing."
            )
        return (
            "its removal was requested but could not be verified: look for "
            f"'{name}' with catia_list_features and delete it with catia_delete_feature "
            "if it is still there."
        )

    def _sketch_present(self, name: str) -> bool | None:
        """Whether a sketch of that name exists in a body or a geometrical
        set of the active part; None when that cannot be read."""
        if not name:
            return None
        try:
            find_element(self._part(), name)
            return True
        except ObjectNotFound:
            return False
        except Exception:
            return None

    def _profile_sketch_fate(self, sketch_name: str, known_before: bool) -> tuple[bool | None, str]:
        """(kept, sentence) for a profile sketch after its feature was
        removed. CATIA can delete an input with the feature that used it
        (field-proven for the sketch a hole absorbs); nothing is claimed
        about a sketch that could not be found before the removal."""
        kept = self._sketch_present(sketch_name) if known_before else None
        if kept is True:
            return kept, f" Its profile '{sketch_name}' was kept and can be reused for the retry."
        if kept is False:
            return kept, (
                f" CATIA deleted its profile '{sketch_name}' with it: recreate it before "
                "retrying."
            )
        return kept, (
            f" Whether its profile '{sketch_name}' was kept could not be read: check the "
            "tree before retrying."
        )

    def _raise_update_failed(
        self,
        feature: Any,
        error: Exception,
        extra: str = "",
        *,
        body: Any | None = None,
        sketch: Any | None = None,
    ) -> None:
        name = com_name(feature, "the feature")
        # Read before the removal: the sketch object may not answer after it.
        sketch_name = com_name(sketch, "") if sketch is not None else ""
        sketch_known = bool(sketch_name) and self._sketch_present(sketch_name) is True
        removed = self._remove_feature(feature, body)
        outcome = self._removal_text(
            name, removed, "Check the inputs (edge/face choice, sizes, profile) and retry."
        )
        data: dict[str, Any] = {"feature": name, "removed": removed}
        sketch_note = ""
        if sketch_name:
            kept, sketch_note = self._profile_sketch_fate(sketch_name, sketch_known)
            data["sketch"] = sketch_name
            data["sketch_kept"] = kept
        failure = UpdateFailed(
            f"CATIA rejected '{name}' (update failed: {error}); {outcome}{sketch_note}{extra}",
            modified=None,
        )
        failure.data = data
        raise failure from error

    def _reject(self, feature: Any, label: str, what: str) -> None:
        """A feature exists but CATIA refused one of its settings."""
        name = com_name(feature, "the feature")
        error = WrongGeometryEffect(
            f"{label} '{name}' was created but CATIA rejected {what}. It remains in the "
            "tree, not built as requested: delete it with catia_delete_feature, then retry.",
            modified=True,
        )
        error.data = self._left_in_tree(name)
        raise error

    def _configure(
        self,
        feature: Any,
        label: str,
        error: Exception,
        *,
        body: Any | None = None,
        sketch: Any | None = None,
    ) -> None:
        """An untyped failure while configuring a feature that already
        exists: remove the half-built feature and say, from a read-back,
        what became of it (and of its profile `sketch`). A lost CATIA is
        re-raised as is, for the server to classify."""
        lost = getattr(self.conn, "lost", None)
        try:
            connection_lost = bool(lost(error)) if lost is not None else False
        except Exception:
            connection_lost = False
        if connection_lost or isinstance(error, CATIAToolError):
            raise error
        name = com_name(feature, "the feature")
        sketch_name = com_name(sketch, "") if sketch is not None else ""
        sketch_known = bool(sketch_name) and self._sketch_present(sketch_name) is True
        removed = self._remove_feature(feature, body)
        data: dict[str, Any] = {"feature": name, "removed": removed}
        sketch_note = ""
        if sketch_name:
            kept, sketch_note = self._profile_sketch_fate(sketch_name, sketch_known)
            data["sketch"] = sketch_name
            data["sketch_kept"] = kept
        failure = CATIAToolError(
            f"{label} '{name}' could not be configured ({error}); "
            f"{self._removal_text(name, removed)}{sketch_note}",
            modified=None,
        )
        failure.data = data
        raise failure from error

    def _finish(
        self,
        part: Any,
        body: Any,
        feature: Any,
        label: str,
        expect: str,
        before: float | None,
        *,
        faces_before: int | None = None,
        full_update_fallback: bool = False,
        hint: str = "",
        sketch: Any | None = None,
    ) -> dict[str, Any]:
        """Update a new feature (removing it when CATIA rejects it), measure
        the body again and judge the geometry effect. `sketch` is the
        feature's profile sketch, reported on when the feature is removed."""
        self._safe_update(
            part, feature, full_update_fallback=full_update_fallback, body=body, sketch=sketch
        )
        self.conn.refresh_display()
        after = self._volume(part, body)
        faces_after = self._face_count(body) if faces_before is not None else None
        return self._judge(
            com_name(feature),
            label,
            expect,
            before,
            after,
            faces_before=faces_before,
            faces_after=faces_after,
            hint=hint,
        )

    # ── topology ──

    def _cell(self, part: Any, body: Any, given: str, kind: str, rebind: str) -> topology.Resolved:
        """Resolve a face / edge / vertex token (or legacy indexed name) of
        the active body BEFORE anything is created. Stale references raise
        STALE_TOPOLOGY_TOKEN with modified=False."""
        if not isinstance(given, str) or not given.strip():
            raise InvalidArgument(f"A {kind.lower()} reference must be a non-empty string.")
        resolved = topology.resolve(
            self.conn,
            part,
            given.strip(),
            kind,
            rebind=rebind,
            measurer=self.measure,
            expect_body=com_name(body),
        )
        for warning in resolved.warnings:
            self._warn(warning)
        self._consumed.append(
            {
                "given": given,
                "kind": kind.lower(),
                "name": f"{kind}.{resolved.index}",
                "token": resolved.token,
                "rebound": resolved.rebound,
            }
        )
        return resolved

    def _element_reference(self, part: Any, body: Any, name: str, rebind: str) -> Any:
        """Reference to a named plane / surface ('xy', 'yz', 'zx' included)
        or to a face of the active body (token or 'Face.N')."""
        if topology.is_token(name) or topology_match(name):
            return self._cell(part, body, name, "Face", rebind).ref
        return part.CreateReferenceFromObject(find_element(part, name))

    @staticmethod
    def _rebind(args: dict[str, Any]) -> str:
        return args.get("rebind") or "none"

    def _list_cells(self, kind: str, args: dict[str, Any]) -> dict[str, Any]:
        part = self._part()
        body_name = args.get("body_name")
        body = body_by_name(part, body_name) if body_name else self.conn.get_active_part_body()
        name = com_name(body)
        plural = {"Face": "faces", "Edge": "edges", "Vertex": "vertices"}[kind]
        data: dict[str, Any] = {
            "body": name,
            "kind": kind.lower(),
            "topology_generation": topology.current_generation(self.conn, part),
        }
        if not body_has_solid(body):
            data.update({"count": 0, "returned": 0, "cells": []})
            return self._result(f"Body '{name}' has no solid shape yet.", data, modified=False)
        detail = args.get("detail") or "basic"
        if detail not in topology.DETAIL_LEVELS:
            raise InvalidArgument("detail must be 'basic' or 'full'.")
        full = detail == "full"
        listed = topology.list_cells(
            self.conn,
            self.measure,
            part,
            body,
            kind,
            geometry=bool(args.get("include_geometry", True)),
            bbox=bool(args.get("include_bbox", False)) or (full and kind != "Vertex"),
            # The producing feature is one more CATIA read per cell: only
            # for detail='full' or when the caller filters on it.
            features=full or bool(args.get("feature")),
        )
        data["detail"] = detail
        for warning in listed["warnings"]:
            self._warn(warning)
        cells, filter_warnings = topology.filter_cells(
            listed["cells"],
            cell_type=args.get("type"),
            feature=args.get("feature"),
            near_point=args.get("near_point"),
            max_distance_mm=args.get("max_distance_mm"),
            direction=args.get("direction"),
            direction_sense=args.get("direction_sense"),
            angle_tolerance_deg=float(args.get("angle_tolerance_deg", 1.0)),
            normals_oriented=listed["normals"] != "unoriented",
            min_size=args.get("min_size"),
            max_size=args.get("max_size"),
            radius_mm=args.get("radius_mm"),
            pick=args.get("pick"),
            sort_by=args.get("sort_by"),
            descending=bool(args.get("descending", False)),
            limit=args.get("limit"),
        )
        for warning in filter_warnings:
            self._warn(warning)
        info = listed["info"]
        data.update(
            {
                "count": len(listed["cells"]),
                "returned": len(cells),
                "coverage": info.coverage,
                "cells": cells,
            }
        )
        if kind == "Face":
            data["normals"] = listed["normals"]
        result = self._result(
            f"{len(cells)} of {len(listed['cells'])} {plural} of body '{name}'.",
            data,
            modified=False,
        )
        # Where the call spent its time (search, per-cell reads, the unit
        # cross-check, ...): the first face listing of the R428 SP6 run of
        # 2026-11-10 took 8 s and nothing said why.
        if listed.get("timing"):
            result["diagnostics"].append(listed["timing"])
        return result

    # ── pad / pocket ──

    @staticmethod
    def _prism_spec(args: dict[str, Any], length_key: str, advice: str) -> dict[str, Any]:
        """Validate the extent arguments of a pad / pocket before any CATIA
        call."""
        limit_type = args.get("limit_type") or "dimension"
        if limit_type not in _LIMIT_MODES:
            raise InvalidArgument(f"limit_type must be one of: {', '.join(_LIMIT_MODES)}.")
        length = args.get(length_key)
        if limit_type == "dimension":
            if length is None or not length > 0:
                raise InvalidArgument(f"{length_key} must be positive (mm){advice}.")
        elif length is not None and not length > 0:
            raise InvalidArgument(f"{length_key} must be positive (mm) when given.")
        limit_element = args.get("limit_element")
        needs_element = limit_type in ("up_to_plane", "up_to_surface")
        if needs_element and not limit_element:
            raise InvalidArgument(f"limit_type '{limit_type}' needs 'limit_element'.")
        if limit_element and not needs_element:
            raise InvalidArgument(
                "limit_element only applies to limit_type 'up_to_plane' or 'up_to_surface'."
            )
        symmetric = bool(args.get("symmetric", False)) or args.get("direction") == "both"
        second = args.get("second_limit_mm")
        if second is not None:
            if symmetric:
                raise InvalidArgument("second_limit_mm cannot be combined with a symmetric extent.")
            if not math.isfinite(second) or second == 0:
                raise InvalidArgument("second_limit_mm must be a non-zero length in mm.")
        thin1 = args.get("thin_thickness_mm")
        thin2 = args.get("thin_thickness2_mm")
        if thin2 is not None and thin1 is None:
            raise InvalidArgument("thin_thickness2_mm needs thin_thickness_mm.")
        if thin1 is not None and not thin1 > 0:
            raise InvalidArgument("thin_thickness_mm must be positive (mm).")
        return {
            "length": length,
            "limit_type": limit_type,
            "limit_element": limit_element,
            "symmetric": symmetric,
            "second": second,
            "thin1": thin1,
            "thin2": thin2,
        }

    def _feature_parameters(self, part: Any, feature: Any) -> list[Any]:
        """The knowledge parameters aggregated under a feature
        (Parameters.SubList(feature, True)), or [] when unreadable."""
        try:
            return list(iter_items(part.Parameters.SubList(feature, True)))
        except Exception:
            return []

    def _set_feature_parameter(
        self, part: Any, feature: Any, names: tuple[str, ...], value: float
    ) -> bool:
        """Set a feature value by automation property name, else by the
        suffix of its knowledge parameter name; True when it reads back."""
        for name in names:
            try:
                target = getattr(feature, name)
                target.Value = value
                if abs(float(target.Value) - value) <= 1e-6:
                    return True
            except Exception:
                continue
        for parameter in self._feature_parameters(part, feature):
            tail = str(safe_get(parameter, "Name", "")).rsplit("\\", 1)[-1]
            if tail in names:
                try:
                    parameter.Value = value
                    if abs(float(parameter.Value) - value) <= 1e-6:
                        return True
                except Exception:
                    continue
        return False

    def _apply_prism_limits(
        self, part: Any, feature: Any, label: str, spec: dict[str, Any], limit_ref: Any | None
    ) -> None:
        """Limit type, second limit and thin options of a pad / pocket.
        UNVALIDATED LIVE (CatLimitMode values and Limit members from the V5
        automation reference). Every setting is read back where readable."""
        if spec["limit_type"] != "dimension":
            code = _LIMIT_MODES[spec["limit_type"]]
            try:
                limit = feature.FirstLimit
            except Exception:
                self._reject(feature, label, "access to its first limit")
            applied = _set_prop(limit, "LimitMode", code)
            if applied:
                try:
                    applied = int(limit.LimitMode) == code
                except Exception:
                    pass
            if not applied:
                self._reject(feature, label, f"the '{spec['limit_type']}' limit type")
            if limit_ref is not None and not _put_object(limit, "LimitingElement", limit_ref):
                self._reject(feature, label, f"the limiting element '{spec['limit_element']}'")
        if spec["second"] is not None:
            try:
                dimension = feature.SecondLimit.Dimension
                dimension.Value = spec["second"]
                applied_second = float(dimension.Value)
            except Exception:
                self._reject(feature, label, "the second limit")
            if abs(applied_second - spec["second"]) > 1e-6:
                self._reject(feature, label, f"the second limit (it reads {applied_second:g} mm)")
        if spec["thin1"] is not None:
            if not _set_prop(feature, "IsThin", True):
                self._reject(feature, label, "the thin option")
            if not self._set_feature_parameter(part, feature, ("ThickThin1", "Thickness1"), spec["thin1"]):
                self._reject(feature, label, "the thin thickness")
            if spec["thin2"] and not self._set_feature_parameter(
                part, feature, ("ThickThin2", "Thickness2"), spec["thin2"]
            ):
                self._reject(feature, label, "the second thin thickness")

    @staticmethod
    def _prism_parameters(spec: dict[str, Any], length_key: str, direction: str) -> dict[str, Any]:
        parameters: dict[str, Any] = {
            f"{length_key}_mm": spec["length"],
            "direction": direction,
            "symmetric": spec["symmetric"],
            "limit_type": spec["limit_type"],
        }
        if spec["symmetric"] and spec["length"] is not None:
            parameters["total_extent_mm"] = 2 * spec["length"]
        if spec["limit_element"]:
            parameters["limit_element"] = spec["limit_element"]
        if spec["second"] is not None:
            parameters["second_limit_mm"] = spec["second"]
        if spec["thin1"] is not None:
            parameters["thin_thickness_mm"] = spec["thin1"]
            parameters["thin_thickness2_mm"] = spec["thin2"] or 0
        return parameters

    def _pad(self, args: dict[str, Any]) -> dict[str, Any]:
        spec = self._prism_spec(
            args, "height", "; use direction='reverse' to extrude the other way"
        )
        direction = args.get("direction") or "normal"
        height = spec["length"]
        part = self._part()
        body = self.conn.get_active_part_body()
        sketch = self._profile_sketch(part, body, args.get("sketch_name"))
        # V5-6R2020: solid features fail with E_FAIL unless the sketch's
        # owning BODY is the in-work object (fresh documents start on a
        # Geometrical Set). That body is the one measured and reported.
        body = self._build_body(part, body, sketch)
        limit_ref = (
            self._element_reference(part, body, spec["limit_element"], self._rebind(args))
            if spec["limit_element"]
            else None
        )
        self._ensure_solid_inwork(part, body)
        before = self._volume_before_feature(part, body)

        pad = part.ShapeFactory.AddNewPad(sketch, height if height is not None else 10.0)
        name = com_name(pad)

        # Direct PUTs can fail on factory-returned objects under dynamic
        # dispatch (B30 evidence, see _set_prop); a pad whose extent did not
        # take would silently be one-sided in the wrong place.
        if spec["symmetric"]:
            prop, value, wanted = "IsSymmetric", True, "symmetric extent"
        elif direction == "reverse":
            prop, value, wanted = "DirectionOrientation", 1, "reversed direction"  # catReverse
        else:
            prop = None
        if prop and not _set_prop(pad, prop, value):
            error = WrongGeometryEffect(
                f"Pad '{name}' was created but CATIA rejected the {wanted} ({prop}), "
                "so it extrudes one-sided along the sketch normal. It remains in the "
                "tree: delete it with catia_delete_feature, then retry or set the "
                "extent in CATIA.",
                modified=True,
            )
            error.data = self._left_in_tree(name)
            raise error
        self._apply_prism_limits(part, pad, "Pad", spec, limit_ref)

        effects = self._finish(
            part, body, pad, "Pad", "add", before, sketch=sketch,
            hint="Check that the extrusion does not lie entirely inside existing material. ",
        )
        if spec["limit_type"] == "dimension":
            extent = f"{height} mm ({'symmetric' if args.get('symmetric') else direction})"
        else:
            extent = spec["limit_type"].replace("_", " ")
        return self._result(
            f"Pad '{name}' created: {extent}.{self._effect_text(effects)}",
            {
                "feature": name,
                "type": "Pad",
                "body": com_name(body),
                "sketch": com_name(sketch),
                "parameters": self._prism_parameters(spec, "height", direction),
            },
            effects=effects,
        )

    def _pocket(self, args: dict[str, Any]) -> dict[str, Any]:
        spec = self._prism_spec(args, "depth", "")
        depth = spec["length"]
        explicit_direction = args.get("direction") is not None
        reverse = args.get("direction") == "reverse"
        symmetric = spec["symmetric"]
        part = self._part()
        body = self.conn.get_active_part_body()
        sketch = self._profile_sketch(part, body, args.get("sketch_name"))
        # V5-6R2020: see _pad - the sketch's owning body must be in-work,
        # and it is the body measured and reported.
        body = self._build_body(part, body, sketch)
        limit_ref = (
            self._element_reference(part, body, spec["limit_element"], self._rebind(args))
            if spec["limit_element"]
            else None
        )
        self._ensure_solid_inwork(part, body)
        before = self._volume(part, body)

        pocket = part.ShapeFactory.AddNewPocket(sketch, depth if depth is not None else 10.0)
        name = com_name(pocket)

        def orient(value: int) -> None:
            if not _set_prop(pocket, "DirectionOrientation", value):
                self._reject(pocket, "Pocket", "its cut direction (DirectionOrientation)")

        if symmetric:
            # Mirrored extent: cuts equally on both sides. Reliable on
            # V5-6R2020, where DirectionOrientation is accepted but may not
            # flip the cut side. Set through the parameter-object fallback:
            # direct PUTs can fail on factory-returned objects.
            if not _set_prop(pocket, "IsSymmetric", True):
                error = WrongGeometryEffect(
                    f"Pocket '{name}' was created but CATIA rejected the symmetric "
                    "extent, so it is one-sided. Delete it with catia_delete_feature or "
                    "retry without 'symmetric'.",
                    modified=True,
                )
                error.data = self._left_in_tree(name)
                raise error
        else:
            # A pocket cuts on one side of the profile's support plane only,
            # so the orientation is set explicitly in both cases
            # (field-verified: the wrong side produces a tree feature that
            # removes nothing).
            orient(1 if reverse else 0)
        self._apply_prism_limits(part, pocket, "Pocket", spec, limit_ref)
        self._safe_update(part, pocket, body=body, sketch=sketch)

        noise = volume_noise(before)
        flipped = False
        after = self._volume(part, body)
        if (
            before is not None
            and after is not None
            and before - after <= noise
            and not explicit_direction
            and not symmetric
        ):
            # No material removed and the caller did not pin the side: flip
            # and re-verify instead of reporting a false success. An explicit
            # 'direction' is honored as-is and reported honestly below.
            orient(0 if reverse else 1)
            new_after = None
            try:
                part.UpdateObject(pocket)
                new_after = self._volume(part, body)
            except Exception:
                new_after = None  # CATIA rejects the other side: restore below
            if new_after is not None and before - new_after > noise:
                after = new_after
                flipped = True
            else:
                # The flip did not help either: restore the requested
                # orientation so the tree reflects the original intent.
                orient(1 if reverse else 0)
                self._safe_update(part, pocket, body=body, sketch=sketch)
                after = self._volume(part, body)

        self.conn.refresh_display()
        measured = before is not None and after is not None
        effects = self._effects(before, after, verified=measured)
        data = {
            "feature": name,
            "type": "Pocket",
            "body": com_name(body),
            "sketch": com_name(sketch),
            "parameters": {
                **self._prism_parameters(spec, "depth", "reverse" if reverse != flipped else "normal"),
                "direction_auto_flipped": flipped,
            },
        }
        if not measured:
            self._warn(
                f"Pocket '{name}': volume verification unavailable on this installation, "
                "so the geometry effect was not verified."
            )
            return self._result(f"Pocket '{name}' created: {depth} mm deep.", data, effects=effects)
        removed = before - after
        if removed < -noise:
            error = WrongGeometryEffect(
                f"Pocket '{name}' was created but added material instead of removing it "
                f"(volume {before:.1f} -> {after:.1f} mm3). It remains in the tree: delete "
                "it with catia_delete_feature.",
                modified=True,
            )
            error.data = self._left_in_tree(name, effects)
            raise error
        if removed <= noise:
            error = FeatureNoEffect(
                f"Pocket '{name}' was created in the tree but removed no material"
                + (" in the requested direction" if explicit_direction else " in either direction")
                + f" (volume stayed {before:.1f} mm3). Check that the profile "
                "intersects the solid, then delete the pocket with catia_delete_feature.",
                modified=True,
            )
            error.data = self._left_in_tree(name, effects)
            raise error
        flip_note = " (direction auto-flipped to reach material)" if flipped else ""
        extent = f"{depth} mm deep" if spec["limit_type"] == "dimension" else spec["limit_type"].replace("_", " ")
        return self._result(
            f"Pocket '{name}' created: {extent}{flip_note}. "
            f"Removed {removed:.1f} mm3 ({before:.1f} -> {after:.1f}).",
            data,
            effects=effects,
        )

    # ── shaft / groove ──

    def _revolve(self, kind: str, args: dict[str, Any]) -> dict[str, Any]:
        angle = args.get("angle", 360)
        if not 0 < angle <= 360:
            raise InvalidArgument("angle must be in (0, 360] degrees.")
        axis_key = args.get("axis") or "sketch_v"
        if axis_key not in ("sketch_v", "sketch_h"):
            raise InvalidArgument("axis must be 'sketch_v' or 'sketch_h'.")
        part = self._part()
        body = self.conn.get_active_part_body()
        sketch = self._profile_sketch(part, body, args.get("sketch_name"))
        additive = kind == "Shaft"

        # V5-6R2020: see _pad - the sketch's owning body must be in-work,
        # and it is the body measured and reported.
        body = self._build_body(part, body, sketch)
        self._ensure_solid_inwork(part, body)
        before = self._volume_before_feature(part, body) if additive else self._volume(part, body)
        feature = getattr(part.ShapeFactory, f"AddNew{kind}")(sketch)
        name = com_name(feature)
        # V5-6R2020: drive the revolution axis from the sketch's own reference
        # frame (AbsoluteAxis.VDirection); a drawn-line axis raises E_FAIL and
        # wrapping the sketch raises DISP_E_BADTYPE. FirstAngle goes through
        # the parameter-object fallback (direct PUTs fail on factory-returned
        # objects under dynamic dispatch).
        try:
            abs_axis = sketch.GeometricElements.Item("AbsoluteAxis")
            direction = abs_axis.GetItem("VDirection" if axis_key == "sketch_v" else "HDirection")
            feature.RevoluteAxis = part.CreateReferenceFromObject(direction)
        except Exception as error:
            self._configure(feature, kind, error, body=body, sketch=sketch)
        if not _set_prop(feature, "FirstAngle", angle):
            error = WrongGeometryEffect(
                f"{kind} '{name}' was created but its angle could not be set to "
                f"{angle} degrees. Delete it with catia_delete_feature before retrying.",
                modified=True,
            )
            error.data = self._left_in_tree(name)
            raise error

        effects = self._finish(
            part, body, feature, kind, "add" if additive else "remove", before,
            full_update_fallback=True, sketch=sketch,
            hint="" if additive else "Check that the profile revolves through the solid. ",
        )
        what = "revolution" if additive else "revolution cut"
        return self._result(
            f"{kind} ({what}) '{name}' created: {angle} deg.{self._effect_text(effects)}",
            {
                "feature": name,
                "type": kind,
                "body": com_name(body),
                "sketch": com_name(sketch),
                "parameters": {"angle_deg": angle, "axis": axis_key},
            },
            effects=effects,
        )

    # ── fillet / chamfer ──

    def _edge_specs(self, args: dict[str, Any]) -> list[str]:
        edges = list(args.get("edges") or [])
        single = args.get("edge_name")
        if single:
            if edges:
                raise InvalidArgument("Pass either 'edges' or 'edge_name', not both.")
            edges = [single]
        if len(set(edges)) != len(edges):
            raise InvalidArgument("The same edge is listed twice.")
        return edges

    def _default_edges(self, part: Any, body: Any) -> tuple[list[Any], str]:
        """Targets when no edge is named: every edge of the last feature.

        3DEXPERIENCE: the last feature's solid edges from the topology
        search (field-proven on R428 SP6, where the whole-feature reference
        failed for fillets). CATIA V5, or no edge found at all: a Reference
        to the last feature, which fillets / chamfers its edges with
        tangency propagation."""
        if self.conn.is_3dx:
            refs = last_feature_edge_references(self.conn, body)
            if refs:
                return refs, f"all {len(refs)} edges of the last feature"
        target = part.CreateReferenceFromObject(self._get_last_shape(body))
        return [target], "all edges of the last feature"

    def _fillet(self, args: dict[str, Any]) -> dict[str, Any]:
        radius = args["radius"]
        if not radius > 0:
            raise InvalidArgument("radius must be positive (mm).")
        mode = args.get("mode") or "constant"
        if mode not in ("constant", "variable", "face_face"):
            raise InvalidArgument("mode must be 'constant', 'variable' or 'face_face'.")
        propagation = {"tangency": 1, "minimal": 0}.get(args.get("propagation") or "tangency")
        if propagation is None:
            raise InvalidArgument("propagation must be 'tangency' or 'minimal'.")
        edge_specs = self._edge_specs(args)
        face_specs = list(args.get("faces") or [])
        vertex_specs = list(args.get("vertex_radii") or [])
        if mode == "face_face":
            if len(face_specs) != 2 or edge_specs or vertex_specs:
                raise InvalidArgument("mode 'face_face' needs exactly two 'faces' and no edges.")
        elif face_specs:
            raise InvalidArgument("'faces' only applies to mode 'face_face'.")
        if mode == "variable" and not (edge_specs and vertex_specs):
            raise InvalidArgument("mode 'variable' needs 'edges' and 'vertex_radii'.")
        if mode == "constant" and vertex_specs:
            raise InvalidArgument("'vertex_radii' only applies to mode 'variable'.")
        for entry in vertex_specs:
            if not entry.get("vertex") or entry.get("radius") is None or entry["radius"] < 0:
                raise InvalidArgument("Each vertex_radii entry needs 'vertex' and a 'radius' >= 0.")

        part = self._part()
        body = self.conn.get_active_part_body()
        rebind = self._rebind(args)
        sf = part.ShapeFactory
        edge_refs = [self._cell(part, body, spec, "Edge", rebind).ref for spec in edge_specs]
        face_refs = [self._cell(part, body, spec, "Face", rebind).ref for spec in face_specs]
        vertex_refs = [
            (self._cell(part, body, entry["vertex"], "Vertex", rebind).ref, float(entry["radius"]))
            for entry in vertex_specs
        ]
        if mode == "face_face":
            scope = "between 2 faces"
        elif edge_refs:
            scope = edge_specs[0] if len(edge_specs) == 1 else f"{len(edge_refs)} edges"
        else:
            edge_refs, scope = self._default_edges(part, body)

        self._ensure_solid_inwork(part, body)
        before = self._volume(part, body)
        faces_before = self._face_count(body)

        if mode == "face_face":
            # UNVALIDATED LIVE: ShapeFactory.AddNewSolidFaceFillet(face1, face2, radius).
            fillet = sf.AddNewSolidFaceFillet(face_refs[0], face_refs[1], radius)
        elif mode == "variable":
            # UNVALIDATED LIVE: AddNewSolidEdgeFilletWithVaryingRadius(edge,
            # propagation, variation (1 = cubic), default radius), then
            # AddEdgeToFillet(edge, radius) and AddImposedVertex(vertex, radius).
            fillet = sf.AddNewSolidEdgeFilletWithVaryingRadius(edge_refs[0], propagation, 1, radius)
            try:
                for ref in edge_refs[1:]:
                    fillet.AddEdgeToFillet(ref, radius)
                for ref, vertex_radius in vertex_refs:
                    fillet.AddImposedVertex(ref, vertex_radius)
            except Exception as error:
                self._raise_update_failed(
                    fillet, RuntimeError(f"the variable fillet refused an edge or vertex: {error}")
                )
        else:
            # Field-proven on R428 SP6 (2026-11-02 field report): create the
            # fillet on the first edge with tangency propagation
            # (1 = catTangencyFilletEdgePropagation), add every other edge
            # with AddObjectToFillet, then update.
            fillet = sf.AddNewSolidEdgeFilletWithConstantRadius(edge_refs[0], propagation, radius)
            added = 1
            try:
                for ref in edge_refs[1:]:
                    fillet.AddObjectToFillet(ref)
                    added += 1
            except Exception as error:
                # The fillet exists but holds only some edges: remove it rather
                # than leave a partial, un-updated feature in the tree.
                self._raise_update_failed(
                    fillet,
                    RuntimeError(
                        f"AddObjectToFillet refused edge {added + 1} of {len(edge_refs)}: {error}"
                    ),
                )
        name = com_name(fillet)
        # A radius larger than the adjacent faces allow fails on update; the
        # broken fillet is removed instead of poisoning every later feature.
        effects = self._finish(
            part, body, fillet, "Fillet", "change", before, faces_before=faces_before
        )
        return self._result(
            f"Fillet '{name}' created: R{radius} mm on {scope}.{self._effect_text(effects)}",
            {
                "feature": name,
                "type": "EdgeFillet" if mode != "face_face" else "FaceFillet",
                "body": com_name(body),
                "parameters": {
                    "radius_mm": radius,
                    "mode": mode,
                    "propagation": args.get("propagation") or "tangency",
                    "edge_count": 0 if mode == "face_face" else len(edge_refs),
                    "scope": scope,
                },
            },
            effects=effects,
        )

    def _chamfer(self, args: dict[str, Any]) -> dict[str, Any]:
        length = args["length"]
        angle = args.get("angle", 45)
        mode = args.get("mode") or "length_angle"
        length2 = args.get("length2")
        if not length > 0:
            raise InvalidArgument("length must be positive (mm).")
        if mode == "length_angle":
            if not 0 < angle < 90:
                raise InvalidArgument("angle must be strictly between 0 and 90 degrees.")
            if length2 is not None:
                raise InvalidArgument("length2 only applies to mode 'length_length'.")
            second = angle
        elif mode == "length_length":
            if length2 is None or not length2 > 0:
                raise InvalidArgument("mode 'length_length' needs a positive 'length2' (mm).")
            second = length2
        else:
            raise InvalidArgument("mode must be 'length_angle' or 'length_length'.")
        edge_specs = self._edge_specs(args)

        part = self._part()
        body = self.conn.get_active_part_body()
        rebind = self._rebind(args)
        edge_refs = [self._cell(part, body, spec, "Edge", rebind).ref for spec in edge_specs]
        if edge_refs:
            scope = edge_specs[0] if len(edge_specs) == 1 else f"{len(edge_refs)} edges"
        else:
            # 3DEXPERIENCE: the edge route, like the fillet (the whole-feature
            # reference failed live on R428 SP6 for fillets). V5: the
            # whole-feature reference.
            edge_refs, scope = self._default_edges(part, body)

        self._ensure_solid_inwork(part, body)
        before = self._volume(part, body)
        faces_before = self._face_count(body)

        # AddNewChamfer(iObjectToChamfer, iPropagation, iMode, iOrientation,
        #               iLength1, iLength2OrAngle) - 6 parameters.
        chamfer = part.ShapeFactory.AddNewChamfer(
            edge_refs[0],
            1,  # catTangencyChamferPropagation
            0 if mode == "length_angle" else 1,  # catLengthAngleChamfer / catTwoLengthChamfer
            0,  # catNoReverseChamfer orientation
            length,
            second,
        )
        added = 1
        try:
            for ref in edge_refs[1:]:
                # UNVALIDATED LIVE: Chamfer.AddElementToChamfer(reference).
                chamfer.AddElementToChamfer(ref)
                added += 1
        except Exception as error:
            self._raise_update_failed(
                chamfer,
                RuntimeError(
                    f"AddElementToChamfer refused edge {added + 1} of {len(edge_refs)}: {error}"
                ),
            )
        name = com_name(chamfer)
        effects = self._finish(
            part, body, chamfer, "Chamfer", "change", before, faces_before=faces_before
        )
        size = f"{length} mm at {angle} deg" if mode == "length_angle" else f"{length} x {length2} mm"
        parameters: dict[str, Any] = {
            "length_mm": length,
            "mode": mode,
            "edge_count": len(edge_refs),
            "scope": scope,
        }
        if mode == "length_angle":
            parameters["angle_deg"] = angle
        else:
            parameters["length2_mm"] = length2
        return self._result(
            f"Chamfer '{name}' created: {size} on {scope}.{self._effect_text(effects)}",
            {"feature": name, "type": "Chamfer", "body": com_name(body), "parameters": parameters},
            effects=effects,
        )

    # ── hole ──

    # A hole removing less than this fraction of its nominal cylinder
    # (pi/4 * d^2 * depth) had no effect: far above the measurement noise of
    # an unchanged solid, far below what any hole entering the solid removes.
    _HOLE_NO_EFFECT_FRACTION = 1e-3

    def _hole_thread_args(self, args: dict[str, Any], diameter: float, depth: float | None,
                          through_all: bool) -> dict[str, Any] | None:
        """Validate the thread options before any CATIA call; None = smooth."""
        standard = args.get("thread_standard")
        designation = args.get("designation")
        thread_depth = args.get("thread_depth")
        threaded = bool(args.get("threaded", False)) or any(
            v is not None for v in (standard, designation, thread_depth)
        )
        if not threaded:
            return None
        standard = standard or "metric_coarse"
        if standard not in _THREAD_STANDARDS:
            raise InvalidArgument(
                f"Unknown thread_standard '{standard}'. Use one of: {', '.join(_THREAD_STANDARDS)}."
            )
        if designation is None:
            # "M<d>" is a coarse-table name; a fine table lists "M8x1" etc.
            if standard != "metric_coarse":
                raise InvalidArgument(
                    f"thread_standard '{standard}' needs a 'designation' as listed in "
                    "CATIA's thread table (e.g. 'M8x1' for metric_fine, '1/4-20' for unc)."
                )
            designation = f"M{diameter:g}"
        designation = str(designation).strip()
        if not designation:
            raise InvalidArgument("designation must not be empty.")
        if thread_depth is None:
            if depth is None:
                raise InvalidArgument(
                    "A through-all threaded hole needs 'thread_depth' (or 'depth')."
                )
            thread_depth = depth
        if not thread_depth > 0:
            raise InvalidArgument("thread_depth must be positive (mm).")
        if depth is not None and not through_all and thread_depth > depth + 1e-9:
            raise InvalidArgument(
                f"thread_depth {thread_depth:g} mm exceeds the hole depth {depth:g} mm."
            )
        return {
            "standard": standard,
            "code": _THREAD_STANDARDS[standard],
            "designation": designation,
            "depth": float(thread_depth),
        }

    _SNAPSHOT_POINTS = 20

    def _sketch_snapshot(self, sketch: Any) -> dict[str, Any]:
        """Name, axis system and points of a hole's input sketch, captured
        before AddNewHoleFromSketch absorbs it. Deleting a rejected hole
        deletes that sketch with it (2026-11-02 field report: the rollback
        removed hole and sketch, the retry got OBJECT_NOT_FOUND), so the
        failure message carries what is needed to recreate it.

        Point2D.GetCoordinates and Sketch.GetAbsoluteAxisData are SAFEARRAY
        out-parameter methods (read through SystemService.Evaluate, see
        automation.call_fill_array). UNVERIFIED live on these two methods;
        anything unreadable is simply left out.
        """
        snapshot: dict[str, Any] = {"name": None, "points": [], "axis": None}
        try:
            snapshot["name"] = str(sketch.Name)
        except Exception:
            pass
        app = getattr(self.conn, "app", None)
        try:
            snapshot["axis"] = call_fill_array(app, sketch, "GetAbsoluteAxisData", 9)
        except Exception:
            pass
        try:
            elements = list(iter_items(sketch.GeometricElements))
        except Exception:
            elements = []
        # Only elements that expose GetCoordinates (Point2D) go through
        # Evaluate: no script is run that is known to fail (axis, lines),
        # and a large sketch costs at most _SNAPSHOT_POINTS calls.
        for element in elements:
            if len(snapshot["points"]) >= self._SNAPSHOT_POINTS:
                break
            if com_name(element, "") == "AbsoluteAxis" or not name_exists(element, "GetCoordinates"):
                continue
            try:
                snapshot["points"].append(tuple(call_fill_array(app, element, "GetCoordinates", 2)))
            except Exception:
                pass
        return snapshot

    def _sketch_note(self, snapshot: dict[str, Any], body: Any) -> str:
        """What happened to the hole's input sketch after the hole was removed."""
        name = snapshot.get("name")
        if not name:
            return ""
        try:
            body.Sketches.Item(name)
            return f"Its input sketch '{name}' was kept; retry with sketch_name='{name}'."
        except Exception:
            pass
        if self._sketch_present(name) is True:
            # A sketch of a geometrical set (the hole is built in the
            # active body then) is not in body.Sketches.
            return f"Its input sketch '{name}' was kept; retry with sketch_name='{name}'."
        note = (
            f"CATIA deleted its input sketch '{name}' with it (a hole absorbs its "
            "sketch); recreate it with catia_create_sketch and catia_sketch_point"
        )
        points = snapshot.get("points") or []
        if not points:
            return note + " (its point coordinates could not be read)."
        axis = snapshot.get("axis")
        described = []
        for x, y in points:
            text = f"({x:g}, {y:g})"
            if axis:
                o, h, v = axis[0:3], axis[3:6], axis[6:9]
                xyz = [o[i] + x * h[i] + y * v[i] for i in range(3)]
                text += " = 3D ({:g}, {:g}, {:g})".format(*xyz)
            described.append(text)
        where = ""
        if axis:
            where = (
                " on the plane with origin ({:g}, {:g}, {:g}), H ({:g}, {:g}, {:g}), "
                "V ({:g}, {:g}, {:g})".format(*axis)
            )
        return f"{note}{where}: sketch point(s) {', '.join(described)} mm."

    def _hole_error(self, hole: Any, message: str, effects: dict[str, Any] | None = None) -> WrongGeometryEffect:
        # The hole exists in the tree (every caller says so): modified=True.
        error = WrongGeometryEffect(message, modified=True)
        error.data = self._left_in_tree(com_name(hole), effects or None)
        return error

    def _hole(self, args: dict[str, Any]) -> dict[str, Any]:
        diameter = args["diameter"]
        depth = args.get("depth")
        through_all = bool(args.get("through_all", False))
        if not diameter > 0:
            raise InvalidArgument("diameter must be positive (mm).")
        if depth is None and not through_all:
            raise InvalidArgument("depth is required unless through_all is true.")
        if depth is not None and not depth > 0:
            raise InvalidArgument("diameter and depth must be positive (mm).")
        hole_type = args.get("type", "simple")
        # CatHoleType: 0 simple, 1 tapered, 2 counterbored, 3 countersunk.
        type_map = {"simple": 0, "tapered": 1, "counterbored": 2, "countersunk": 3}
        if hole_type not in type_map:
            raise InvalidArgument(
                f"Unknown hole type '{hole_type}'. Use one of: {', '.join(type_map)}."
            )
        thread = self._hole_thread_args(args, diameter, depth, through_all)
        part = self._part()
        body = self.conn.get_active_part_body()
        sf = part.ShapeFactory

        sketch = self._profile_sketch(part, body, args.get("sketch_name"))
        # V5-6R2020: see _pad - the sketch's owning body must be in-work,
        # and it is the body measured (the reverse decision below depends
        # on it) and reported.
        body = self._build_body(part, body, sketch)
        snapshot = self._sketch_snapshot(sketch)
        before = self._volume(part, body)

        self._ensure_solid_inwork(part, body)
        # AddNewHole takes a support FACE reference; the sketch-positioned
        # form is AddNewHoleFromSketch. Diameter is a read-only Length
        # parameter object whose .Value is assigned.
        hole = sf.AddNewHoleFromSketch(sketch, depth if depth is not None else 10.0)
        name = com_name(hole)
        hole.Diameter.Value = diameter
        if through_all:
            # UNVERIFIED live: bottom limit "up to last" (CatLimitMode 2).
            applied = _set_prop(hole.BottomLimit, "LimitMode", _UP_TO_LAST)
            if applied:
                try:
                    applied = int(hole.BottomLimit.LimitMode) == _UP_TO_LAST
                except Exception:
                    pass
            if not applied:
                raise self._hole_error(
                    hole,
                    f"Hole '{name}' was created but CATIA rejected the 'up to last' "
                    "bottom limit, so it is not through-all. It remains in the tree; "
                    "delete it with catia_delete_feature, then retry with a depth.",
                )
            applied_depth = None
        else:
            # 3DEXPERIENCE R428 ignores AddNewHoleFromSketch's depth (live: the
            # bottom limit read 10 after asking for 20), so it is set on the
            # bottom limit explicitly, as V5 recorded macros do, and read back.
            hole.BottomLimit.Dimension.Value = depth
            applied_depth = float(hole.BottomLimit.Dimension.Value)
            if abs(applied_depth - depth) > 1e-6:
                raise self._hole_error(
                    hole,
                    f"Hole '{name}' kept a depth of "
                    f"{applied_depth:g} mm after {depth:g} mm was set on its bottom limit. "
                    "It remains in the tree; delete it with catia_delete_feature.",
                )
        # catFlatBottom; a release that refuses the put keeps its default.
        _set_prop(hole, "BottomType", 0)

        if thread is None:
            # 2026-11-02 field report: a new hole inherited the previous hole's
            # thread settings. A smooth hole is made smooth explicitly
            # (CatHoleThreadingMode smooth = 1), before the first update so a
            # carried-over thread cannot make that update fail. Only written
            # when it does not already read smooth (no-op otherwise).
            self._reset_smooth(hole)

        type_note = ""
        if hole_type != "simple":
            wanted = type_map[hole_type]
            applied = _set_prop(hole, "Type", wanted)
            if applied:
                # Read back: a PUT CATIA accepts but coerces is still a
                # different hole. Unreadable (parameter object): trust the PUT.
                try:
                    applied = int(hole.Type) == wanted
                except Exception:
                    pass
            if not applied:
                # Previously reported as success with a silent simple hole.
                raise self._hole_error(
                    hole,
                    f"Hole '{name}' was created as a simple hole: CATIA rejected the "
                    f"requested type '{hole_type}'. It remains in the tree; delete it with "
                    "catia_delete_feature, then retry with type 'simple' or set the type "
                    "in CATIA.",
                )
            type_note = (
                f" Type: {hole_type} (head dimensions keep CATIA "
                "defaults; adjust in the tree if needed)."
            )

        # One update (it used to run twice); the full part.Update() fallback
        # is the V5-6R2020 recipe, and a hole CATIA still rejects is removed.
        # Only the hole is put in the selection; CATIA deletes the sketch it
        # absorbed with it, which the note reports (with the sketch points).
        self._hole_update(part, hole, body, snapshot)
        nominal_depth = depth if depth is not None else 1.0
        threshold = self._HOLE_NO_EFFECT_FRACTION * math.pi * diameter**2 * nominal_depth / 4.0
        after = self._volume(part, body)
        reversed_once = False
        if before is not None and after is not None and before - after <= threshold:
            # Live R428: a hole sketched on the XY origin plane at the pad's
            # bottom face drilled outward, into air. Reverse once, re-measure.
            hole.Reverse()
            self._hole_update(part, hole, body, snapshot)
            after = self._volume(part, body)
            reversed_once = True
        measured = before is not None and after is not None
        effects = self._effects(before, after, verified=measured)
        if measured and after - before > volume_noise(before):
            raise self._hole_error(
                hole,
                f"Hole '{name}' was created but added material instead of removing it "
                f"(volume {before:.1f} -> {after:.1f} mm3). It remains in the tree; delete "
                "it with catia_delete_feature.",
                effects,
            )
        if measured and before - after <= threshold:
            error = FeatureNoEffect(
                f"Hole '{name}' was created in the tree but removed no material "
                f"in either direction (volume {before:.1f} -> {after:.1f} mm3; the hole "
                "is left reversed). Check that the sketch point lies over the solid, "
                "then delete the hole with catia_delete_feature.",
                modified=True,
            )
            error.data = self._left_in_tree(name, effects)
            raise error

        thread_data = None
        if thread is not None:
            thread_note, thread_data = self._apply_thread(part, hole, body, snapshot, thread)
            type_note += thread_note
        self.conn.refresh_display()
        try:
            final_diameter = float(hole.Diameter.Value)
        except Exception:
            final_diameter = float(diameter)
        reversed_note = " (direction reversed to reach material)" if reversed_once else ""
        extent = "through all" if applied_depth is None else f"depth {applied_depth:g} mm"
        summary = f"Hole '{name}' created: D{final_diameter:g} mm, {extent}{reversed_note}."
        parameters: dict[str, Any] = {
            "diameter_mm": final_diameter,
            "requested_diameter_mm": diameter,
            "depth_mm": applied_depth,
            "through_all": through_all,
            "hole_type": hole_type,
            "reversed": reversed_once,
            "threaded": thread is not None,
        }
        if thread_data:
            parameters["thread"] = thread_data
        data = {
            "feature": name,
            "type": "Hole",
            "body": com_name(body),
            "sketch": snapshot.get("name"),
            "parameters": parameters,
        }
        if not measured:
            self._warn(
                f"Hole '{name}': volume verification unavailable on this installation, "
                "so the geometry effect was not verified."
            )
            return self._result(f"{summary}{type_note}", data, effects=effects)
        return self._result(
            f"{summary} Removed {before - after:.1f} mm3 ({before:.1f} -> {after:.1f})."
            f"{type_note}",
            data,
            effects=effects,
        )

    def _hole_update(self, part: Any, hole: Any, body: Any, snapshot: dict[str, Any]) -> None:
        try:
            part.UpdateObject(hole)
            return
        except Exception as e:
            error = e
        try:
            part.Update()
            return
        except Exception as e:
            error = e
        # Only now (after the removal) can we tell whether the sketch went too.
        name = com_name(hole, "the hole")
        removed = self._remove_feature(hole, body)
        outcome = self._removal_text(
            name, removed, "Check the inputs (sizes, thread, sketch point) and retry."
        )
        if removed is not False:
            # Gone, or not verifiable: either way say what a read of the
            # tree shows for the input sketch.
            outcome = f"{outcome} {self._sketch_note(snapshot, body)}".rstrip()
        failure = UpdateFailed(
            f"CATIA rejected '{name}' (update failed: {error}); {outcome}",
            modified=None,
        )
        failure.data = {"feature": name, "removed": removed, "sketch": snapshot}
        raise failure from error

    @staticmethod
    def _reset_smooth(hole: Any) -> None:
        # Fail only when CATIA positively reads "threaded" afterwards: a
        # release whose ThreadingMode is unreadable and unwritable made plain
        # holes before this reset existed, and must keep doing so.
        try:
            current: int | None = int(hole.ThreadingMode)
        except Exception:
            current = None
        if current == _SMOOTH:
            return
        _set_prop(hole, "ThreadingMode", _SMOOTH)
        try:
            still_threaded = int(hole.ThreadingMode) != _SMOOTH
        except Exception:
            still_threaded = False
        if still_threaded:
            raise WrongGeometryEffect(
                f"Hole '{hole.Name}' was created but CATIA kept the threading it carried "
                "over from the previous hole (ThreadingMode could not be set to smooth). "
                "It remains in the tree; delete it with catia_delete_feature, or retry "
                "with threaded=true and explicit thread values.",
                modified=True,
            )

    def _apply_thread(
        self, part: Any, hole: Any, body: Any, snapshot: dict[str, Any], thread: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        """Thread an updated hole from a standard table, setting every thread
        field so nothing carries over from the previous hole.

        Field-proven on R428 SP6 (2026-11-02 field report):
        CreateStandardThreadDesignTable(1) (metric coarse),
        HoleThreadDescription.Value = "M6", ThreadDepth.Value = depth; CATIA
        then set the tap drill (diameter 4.917). V5-6R2020: threading a hole
        that has not materialized yet breaks the rebuild, so this runs AFTER
        the first update. B30 type libraries: threaded = 0 (1 = smooth).
        """
        name = str(hole.Name)

        def wrong(message: str) -> CATIAToolError:
            return WrongGeometryEffect(
                f"Hole '{name}' was created but {message} It remains in the tree, not "
                "correctly threaded; delete it with catia_delete_feature or fix the "
                "thread in CATIA.",
                modified=True,
            )

        if not _set_prop(hole, "ThreadingMode", _THREADED):
            raise wrong("CATIA rejected the threading mode, so it is smooth.")
        try:
            hole.CreateStandardThreadDesignTable(thread["code"])
        except Exception as error:
            raise wrong(
                f"CATIA refused the '{thread['standard']}' thread table "
                f"(CreateStandardThreadDesignTable({thread['code']}): {error})."
            ) from error

        def set_param(prop: str, value: Any) -> bool:
            try:
                return _set_prop(getattr(hole, prop), "Value", value)
            except Exception:  # the parameter itself is not exposed
                return False

        if not set_param("HoleThreadDescription", thread["designation"]):
            raise wrong(f"CATIA rejected the thread designation '{thread['designation']}'.")
        if not set_param("ThreadDepth", thread["depth"]):
            raise wrong(f"CATIA rejected the thread depth {thread['depth']:g} mm.")

        self._hole_update(part, hole, body, snapshot)

        read_designation = self._read_value(hole, "HoleThreadDescription")
        read_depth = self._read_value(hole, "ThreadDepth")
        if read_designation is not None and str(read_designation).strip() != thread["designation"]:
            raise wrong(
                f"its thread designation reads '{read_designation}' after "
                f"'{thread['designation']}' was set (not in the '{thread['standard']}' table?)."
            )
        if read_depth is not None and abs(float(read_depth) - thread["depth"]) > 1e-6:
            raise wrong(
                f"its thread depth reads {float(read_depth):g} mm after "
                f"{thread['depth']:g} mm was set."
            )
        final_depth = float(read_depth if read_depth is not None else thread["depth"])
        data: dict[str, Any] = {
            "standard": thread["standard"],
            "designation": str(read_designation or thread["designation"]).strip(),
            "thread_depth_mm": final_depth,
        }
        parts = [f"Threaded: {data['designation']} ({thread['standard']})"]
        parts.append(f"thread depth {final_depth:g} mm")
        for label, prop, key in (
            ("thread diameter", "ThreadDiameter", "thread_diameter_mm"),
            ("pitch", "ThreadPitch", "pitch_mm"),
        ):
            value = self._read_value(hole, prop)
            if value is not None:
                try:
                    data[key] = float(value)
                    parts.append(f"{label} {float(value):g} mm")
                except (TypeError, ValueError):
                    pass
        return " " + ", ".join(parts) + "; the hole diameter is the tap drill CATIA chose.", data

    @staticmethod
    def _read_value(obj: Any, prop: str) -> Any:
        """``obj.<prop>.Value`` for a parameter-object property, else None."""
        try:
            return getattr(obj, prop).Value
        except Exception:
            return None

    # ── thread on a cylindrical face ──

    def _thread(self, args: dict[str, Any]) -> dict[str, Any]:
        """Thread / Tap feature on an existing cylindrical face.

        UNVALIDATED LIVE. V5 automation reference:
        ShapeFactory.AddNewThreadWithOutRef(), then Thread.LateralFaceElement
        / LimitFaceElement (References), Depth / Diameter / Pitch (Value),
        Side (catRightSide = 0, catLeftSide = 1), ReverseDirection()."""
        depth = args["depth"]
        diameter = args.get("diameter")
        pitch = args.get("pitch")
        for label, value in (("depth", depth), ("diameter", diameter), ("pitch", pitch)):
            if value is not None and not value > 0:
                raise InvalidArgument(f"{label} must be positive (mm).")
        part = self._part()
        body = self.conn.get_active_part_body()
        rebind = self._rebind(args)
        lateral = self._cell(part, body, args["lateral_face"], "Face", rebind)
        limit = self._cell(part, body, args["limit_face"], "Face", rebind)
        lateral_type = lateral.descriptor.get("type")
        if lateral_type and lateral_type != "cylinder":
            raise InvalidArgument(
                f"lateral_face must be a cylindrical face; '{args['lateral_face']}' is a {lateral_type}."
            )
        limit_type = limit.descriptor.get("type")
        if limit_type and limit_type != "plane":
            raise InvalidArgument(
                f"limit_face must be a planar face; '{args['limit_face']}' is a {limit_type}."
            )
        if not lateral_type:
            self._warn("The lateral face's type is unknown; CATIA decides whether it can carry a thread.")
        sf = part.ShapeFactory
        if not name_exists(sf, "AddNewThreadWithOutRef"):
            raise UnsupportedCapability(
                "This CATIA release's ShapeFactory exposes no AddNewThreadWithOutRef; a "
                "thread feature cannot be created through the automation API. Nothing was changed."
            )
        self._ensure_solid_inwork(part, body)
        before = self._volume(part, body)

        thread = sf.AddNewThreadWithOutRef()
        name = com_name(thread)
        try:
            if not _put_object(thread, "LateralFaceElement", lateral.ref):
                raise RuntimeError("LateralFaceElement was refused")
            if not _put_object(thread, "LimitFaceElement", limit.ref):
                raise RuntimeError("LimitFaceElement was refused")
        except Exception as error:
            self._configure(thread, "Thread", error)
        for prop, value in (("Depth", depth), ("Diameter", diameter), ("Pitch", pitch)):
            if value is not None and not self._set_feature_parameter(part, thread, (prop,), float(value)):
                self._reject(thread, "Thread", f"its {prop.lower()} ({value:g} mm)")
        if args.get("left_handed") and not _set_prop(thread, "Side", 1):
            self._reject(thread, "Thread", "the left-handed side")
        if args.get("reverse"):
            try:
                thread.ReverseDirection()
            except Exception:
                self._reject(thread, "Thread", "the reversed direction")

        self._safe_update(part, thread)
        self.conn.refresh_display()
        after = self._volume(part, body)
        effects = self._effects(before, after, verified=False)
        if before is not None and after is not None and abs(after - before) > volume_noise(before):
            self._warn(
                "The body volume changed although a thread feature is cosmetic; inspect the result."
            )
        parameters = {
            "depth_mm": _read_number(thread, "Depth"),
            "diameter_mm": _read_number(thread, "Diameter"),
            "pitch_mm": _read_number(thread, "Pitch"),
            "left_handed": bool(args.get("left_handed", False)),
            "reversed": bool(args.get("reverse", False)),
        }
        return self._result(
            f"Thread '{name}' created on {args['lateral_face']}: depth {depth:g} mm.",
            {"feature": name, "type": "Thread", "body": com_name(body), "parameters": parameters},
            effects=effects,
        )

    # ── patterns ──

    def _pattern_result(
        self, part: Any, body: Any, pattern: Any, label: str, before: float | None,
        faces_before: int | None, summary: str, parameters: dict[str, Any],
    ) -> dict[str, Any]:
        type_names = {
            "Rectangular pattern": "RectPattern",
            "Circular pattern": "CircPattern",
            "User pattern": "UserPattern",
        }
        effects = self._finish(
            part, body, pattern, label, "change", before, faces_before=faces_before,
            hint="Check the instance count, spacing and directions. ",
        )
        name = com_name(pattern)
        return self._result(
            f"{label} '{name}' created: {summary}.{self._effect_text(effects)}",
            {"feature": name, "type": type_names[label], "body": com_name(body), "parameters": parameters},
            effects=effects,
        )

    def _rect_pattern(self, args: dict[str, Any]) -> dict[str, Any]:
        d1_count = int(args["dir1_count"])
        d1_spacing = args["dir1_spacing"]
        d2_count = int(args.get("dir2_count", 1))
        d2_spacing = args.get("dir2_spacing", 0)
        if d1_count < 1 or d2_count < 1:
            raise InvalidArgument("dir1_count and dir2_count must be at least 1.")
        if d1_count * d2_count < 2:
            raise InvalidArgument("A 1 x 1 pattern adds no instance; raise dir1_count or dir2_count.")
        # AddNewRectPattern takes 12 parameters. Field-proven on V5R20:
        # topology edge references (Selection.Item(i).Reference) are accepted
        # as direction references, and CATIA rejects two PARALLEL directions,
        # so pass two ADJACENT edges (sharing a corner). Without explicit
        # edges, the origin planes give deterministic X/Y directions.
        dir1_edge = args.get("dir1_edge")
        dir2_edge = args.get("dir2_edge")
        if bool(dir1_edge) != bool(dir2_edge):
            raise InvalidArgument(
                "Pass both 'dir1_edge' and 'dir2_edge' (edge tokens from "
                "catia_list_edges, two adjacent edges sharing a corner), "
                "or neither."
            )
        part = self._part()
        body = self.conn.get_active_part_body()
        feature = self._get_last_shape(body, args.get("feature_name"))
        if dir1_edge:
            rebind = self._rebind(args)
            ref1 = self._cell(part, body, dir1_edge, "Edge", rebind).ref
            ref2 = self._cell(part, body, dir2_edge, "Edge", rebind).ref
            directions = f"{dir1_edge} -> dir1, {dir2_edge} -> dir2"
        else:
            # Field-proven default on V5R20 (measured 2x2 boss grid): the
            # origin planes give deterministic directions, PlaneYZ -> X
            # and PlaneZX -> Y, through CreateReferenceFromObject.
            planes = self.conn.get_origin_elements()
            ref1 = part.CreateReferenceFromObject(planes["yz"])
            ref2 = part.CreateReferenceFromObject(planes["zx"])
            directions = "origin PlaneYZ -> dir1 (X), PlaneZX -> dir2 (Y)"

        before = self._volume(part, body)
        faces_before = self._face_count(body)
        self._ensure_solid_inwork(part, body)
        pattern = part.ShapeFactory.AddNewRectPattern(
            feature,
            d1_count, d2_count,
            d1_spacing, d2_spacing,
            1, 1,          # position of the original along dir1/dir2
            ref1, ref2,    # direction references
            bool(args.get("dir1_reverse", False)), bool(args.get("dir2_reverse", False)),
            0.0,           # rotation angle
        )
        return self._pattern_result(
            part, body, pattern, "Rectangular pattern", before, faces_before,
            f"{d1_count}x{d2_count}, spacing {d1_spacing}x{d2_spacing} mm, directions: {directions}",
            {
                "seed": com_name(feature),
                "dir1_count": d1_count,
                "dir2_count": d2_count,
                "dir1_spacing_mm": d1_spacing,
                "dir2_spacing_mm": d2_spacing,
                "dir1_reverse": bool(args.get("dir1_reverse", False)),
                "dir2_reverse": bool(args.get("dir2_reverse", False)),
                "directions": directions,
            },
        )

    def _mint_axis_reference(self, axis: str, center: list[float]) -> Any:
        """Build a rotation-axis Reference from a GSD line in a throwaway
        donor document.

        Field-proven on V5R20: AddNewCircPattern fails with 0x80020009 when
        the patterned document itself contains GSD geometry, but a Reference
        minted from a line in a separate document is accepted and survives
        closing that document.
        """
        app = self.conn.app
        target_doc = app.ActiveDocument
        target_name = str(target_doc.Name)
        previous_alerts = None
        try:
            previous_alerts = app.DisplayFileAlerts
            app.DisplayFileAlerts = False
        except Exception:
            pass
        donor_doc = app.Documents.Add("Part")
        try:
            donor = donor_doc.Part
            hsf = donor.HybridShapeFactory
            geoset = donor.HybridBodies.Add()
            dx, dy, dz = _AXIS_VECTORS[axis]
            cx, cy, cz = center
            p1 = hsf.AddNewPointCoord(cx - 50 * dx, cy - 50 * dy, cz - 50 * dz)
            geoset.AppendHybridShape(p1)
            p2 = hsf.AddNewPointCoord(cx + 50 * dx, cy + 50 * dy, cz + 50 * dz)
            geoset.AppendHybridShape(p2)
            line = hsf.AddNewLinePtPt(
                donor.CreateReferenceFromObject(p1),
                donor.CreateReferenceFromObject(p2),
            )
            geoset.AppendHybridShape(line)
            donor.Update()
            # Both references are minted from the donor, exactly as the
            # validated recipe does.
            axis_ref = donor.CreateReferenceFromObject(line)
            center_ref = donor.CreateReferenceFromName("")
            return axis_ref, center_ref
        finally:
            try:
                donor_doc.Close()
            except Exception:
                pass
            try:
                target_doc.Activate()
            except Exception:
                pass
            if previous_alerts is not None:
                try:
                    app.DisplayFileAlerts = previous_alerts
                except Exception:
                    pass
            try:
                if str(app.ActiveDocument.Name) != target_name:
                    raise RuntimeError(
                        f"Could not re-activate '{target_name}' after the "
                        "donor round trip; aborting before patterning the "
                        "wrong document."
                    )
            except RuntimeError:
                raise
            except Exception:
                pass

    def _construction_geoset(self, part: Any) -> Any:
        for hb in iter_geosets(part.HybridBodies):
            if str(hb.Name) == "MCP_Construction":
                return hb
        geoset = part.HybridBodies.Add()
        geoset.Name = "MCP_Construction"
        return geoset

    def _axis_line(self, part: Any, axis: str, center: list[float]) -> tuple[Any, Any, bool]:
        """A construction line along `axis` through `center` in the
        MCP_Construction geometrical set: (line, geoset, created). The line
        is named after its definition and reused by later calls, so repeated
        patterns / rotations do not pile up points and lines. It runs from
        center - 50 mm to center + 50 mm along the positive axis."""
        geoset = self._construction_geoset(part)
        cx, cy, cz = (float(c) for c in center)
        name = f"MCP_Axis_{axis.upper()}_{cx:g}_{cy:g}_{cz:g}"
        try:
            return geoset.HybridShapes.Item(name), geoset, False
        except Exception:
            pass
        hsf = part.HybridShapeFactory
        dx, dy, dz = _AXIS_VECTORS[axis]
        p1 = hsf.AddNewPointCoord(cx - 50 * dx, cy - 50 * dy, cz - 50 * dz)
        geoset.AppendHybridShape(p1)
        part.UpdateObject(p1)
        p2 = hsf.AddNewPointCoord(cx + 50 * dx, cy + 50 * dy, cz + 50 * dz)
        geoset.AppendHybridShape(p2)
        part.UpdateObject(p2)
        line = hsf.AddNewLinePtPt(
            part.CreateReferenceFromObject(p1), part.CreateReferenceFromObject(p2)
        )
        geoset.AppendHybridShape(line)
        part.UpdateObject(line)
        try:
            line.Name = name
        except Exception:
            pass
        return line, geoset, True

    def _circ_pattern(self, args: dict[str, Any]) -> dict[str, Any]:
        count = int(args["count"])
        if count < 1:
            raise InvalidArgument("count must be at least 1")
        if count < 2:
            raise InvalidArgument("count 1 adds no instance; use at least 2.")
        angular_spacing = args.get("angular_spacing")
        if angular_spacing is None:
            angular_spacing = 360.0 / count
        axis = (args.get("axis") or "z").lower()
        if axis not in _AXIS_VECTORS:
            raise InvalidArgument("axis must be 'x', 'y' or 'z'")
        center = args.get("center") or [0.0, 0.0, 0.0]
        if len(center) != 3:
            raise InvalidArgument("center must be [x, y, z] in mm")
        part = self._part()
        body = self.conn.get_active_part_body()
        parameters: dict[str, Any] = {
            "count": count,
            "angular_spacing_deg": angular_spacing,
            "axis": axis,
            "center_mm": [float(c) for c in center],
        }
        axis_note = ""
        if self.conn.is_3dx:
            # The V5R20 donor-document recipe needs file documents, which
            # 3DEXPERIENCE does not have; the rotation axis is a GSD line in
            # the part itself, kept in MCP_Construction.
            feature = self._get_last_shape(body, args.get("feature_name"))
            with after_mutation():
                line, geoset, _created = self._axis_line(part, axis, center)
            axis_ref = part.CreateReferenceFromObject(line)
            center_ref = part.CreateReferenceFromName("")
            parameters["axis_line"] = com_name(line)
            axis_note = (
                f" The construction axis line '{com_name(line)}' remains in geometrical "
                f"set '{com_name(geoset)}'; delete it if it is not needed."
            )
        else:
            # Field-proven precondition: AddNewCircPattern fails with 0x80020009
            # when the patterned document itself contains GSD geometry.
            try:
                geosets = part.HybridBodies.Count
            except Exception:
                geosets = 0
            if geosets:
                raise UnsupportedCapability(
                    "catia_circ_pattern cannot run on a part that contains "
                    "geometrical sets (GSD geometry): CATIA rejects the pattern "
                    "with 0x80020009 in that case. Remove the geometrical sets "
                    "or pattern a GSD-free part."
                )
            self._get_last_shape(body, args.get("feature_name"))  # validate early
            axis_ref, center_ref = self._mint_axis_reference(axis, center)
            # Re-resolve after the donor round trip: the active document
            # changed and came back.
            self._part_obj = None
            part = self._part()
            body = self.conn.get_active_part_body()
            feature = self._get_last_shape(body, args.get("feature_name"))
        parameters["seed"] = com_name(feature)

        before = self._volume(part, body)
        faces_before = self._face_count(body)
        self._ensure_solid_inwork(part, body)
        try:
            # AddNewCircPattern takes 12 parameters; instances around the axis
            # belong in the ANGULAR slot (3rd). Flags as field-validated
            # (4 bosses at radius 40, angles 0/90/180/270 on V5R20).
            pattern = part.ShapeFactory.AddNewCircPattern(
                feature,
                1, count,              # radial copies, angular copies
                0.0, angular_spacing,  # radial step, angular step (deg)
                1, 1,                  # position of the original
                center_ref, axis_ref,  # rotation center (from axis line), axis
                False,                 # reversed rotation axis
                0.0,                   # rotation angle
                False,                 # radius aligned
            )
            return self._pattern_result(
                part, body, pattern, "Circular pattern", before, faces_before,
                f"{count} instances, {angular_spacing} deg spacing around the "
                f"{axis.upper()} axis through {center}",
                parameters,
            )
        except CATIAToolError as error:
            if axis_note:
                # Keep the typed code; the axis line exists, so the model
                # changed whatever the error said before.
                error.args = (f"{error}{axis_note}",)
                error.modified = None
            raise
        except Exception as error:
            if axis_note:
                raise CATIAToolError(f"{error}{axis_note}", modified=None) from error
            raise

    @staticmethod
    def _is_hole(feature: Any) -> bool:
        """Locale-independent: the COM class name from type information, or
        the members only a Hole exposes when type information is missing."""
        if type_name(feature) == "Hole":
            return True
        return name_exists(feature, "BottomLimit") and name_exists(feature, "ThreadingMode")

    def _user_pattern(self, args: dict[str, Any]) -> dict[str, Any]:
        count = int(args["count"])
        if count < 1:
            raise InvalidArgument("count must be at least 1")
        sketch_name = args.get("sketch_name")
        if not sketch_name:
            # Field-proven trap: the last item of body.Sketches is stale right
            # after CloseEdition and resolves to the previous sketch, so the
            # points sketch must be addressed by name.
            raise InvalidArgument(
                "catia_user_pattern requires 'sketch_name': the points sketch "
                "name reported by catia_close_sketch (e.g. 'Sketch.3')."
            )
        part = self._part()
        body = self.conn.get_active_part_body()
        feature = self._get_last_shape(body, args.get("feature_name"))
        if self.conn.is_3dx and self._is_hole(feature):
            # Live R428 SP6: CATIA rejects the update of a user pattern of a
            # sketch-positioned Hole. The likely missing input is the anchor
            # point, but DSYAutomation.chm R428 types UserPattern.AnchorPoint
            # only as CATIABase (no SetAnchorPoint, no example), so no
            # deterministic anchor recipe is established.
            raise UnsupportedCapability(
                f"catia_user_pattern cannot pattern the hole '{feature.Name}' on "
                "3DEXPERIENCE: CATIA rejects a user pattern of a sketch-positioned Hole "
                "on update (live R428 SP6), and the anchor point it would need "
                "(UserPattern.AnchorPoint) has no documented recipe. Nothing was created. "
                "Instead, draw one circle per position in a sketch and cut them with "
                "catia_pocket, or create one catia_hole per position."
            )
        # The points sketch must be closed before it can locate instances.
        self._close_open_sketch()
        sketch = self._named_sketch(part, body, sketch_name)

        before = self._volume(part, body)
        faces_before = self._face_count(body)
        self._ensure_solid_inwork(part, body)
        # Field-proven on V5R20: AddNewUserPattern(shape, n) then
        # AddFeatureToLocatePositions(points sketch). A locating point that
        # coincides with the seed makes the update fail (0x80020009).
        pattern = part.ShapeFactory.AddNewUserPattern(feature, count)
        try:
            pattern.AddFeatureToLocatePositions(sketch)
        except Exception as error:
            self._configure(pattern, "User pattern", error)
        return self._pattern_result(
            part, body, pattern, "User pattern", before, faces_before,
            f"{count} instances placed on the points of sketch '{com_name(sketch)}'",
            {"seed": com_name(feature), "count": count, "sketch": com_name(sketch)},
        )

    # ── dress-up and transformation features ──

    def _mirror(self, args: dict[str, Any]) -> dict[str, Any]:
        part = self._part()
        # A deleted/renamed active body is refused (OBJECT_NOT_FOUND) before
        # anything is created.
        body = self.conn.get_active_part_body()
        plane = str(args["plane"]).strip()
        if not plane:
            raise InvalidArgument("plane must not be empty.")
        key = plane.lower()
        if key in ("xy", "yz", "zx", "xz"):
            planes = self.conn.get_origin_elements()
            ref = part.CreateReferenceFromObject(planes["zx" if key == "xz" else key])
            label = f"the {key.upper()} plane"
        else:
            ref = self._element_reference(part, body, plane, self._rebind(args))
            label = f"'{plane}'"
        if not body_has_solid(body):
            raise ObjectNotFound(f"Body '{com_name(body)}' has no solid to mirror.")
        self._ensure_solid_inwork(part, body)
        before = self._volume(part, body)

        # AddNewMirror takes only the mirroring element and mirrors the
        # body's current solid; per-feature mirroring is not expressible
        # through this API.
        mirror = part.ShapeFactory.AddNewMirror(ref)
        name = com_name(mirror)
        effects = self._finish(
            part, body, mirror, "Mirror", "add", before,
            hint="A body symmetric about the plane gains nothing from a mirror. ",
        )
        return self._result(
            f"Mirror '{name}' created: body '{com_name(body)}' about {label}."
            f"{self._effect_text(effects)}",
            {
                "feature": name,
                "type": "Mirror",
                "body": com_name(body),
                "parameters": {"plane": plane, "scope": "body"},
            },
            effects=effects,
        )

    def _shell(self, args: dict[str, Any]) -> dict[str, Any]:
        thickness = args["thickness"]
        outside = args.get("outside_thickness", 0) or 0
        faces = list(args.get("faces_to_remove") or [])
        if not faces:
            raise InvalidArgument(
                "catia_shell requires 'faces_to_remove' with at least one face (a token "
                "from catia_list_faces): AddNewShell's first parameter is the face to remove."
            )
        if not thickness > 0 or outside < 0:
            raise InvalidArgument("thickness must be positive and outside_thickness >= 0 (mm).")
        if len(set(faces)) != len(faces):
            raise InvalidArgument("The same face is listed twice in faces_to_remove.")
        part = self._part()
        body = self.conn.get_active_part_body()
        rebind = self._rebind(args)
        refs = [self._cell(part, body, face, "Face", rebind).ref for face in faces]
        self._ensure_solid_inwork(part, body)
        before = self._volume(part, body)

        # AddNewShell(iFaceToRemove, iInternalThickness, iExternalThickness)
        shell = part.ShapeFactory.AddNewShell(refs[0], thickness, outside)
        for extra, ref in zip(faces[1:], refs[1:]):
            try:
                shell.AddFaceToRemove(ref)
            except Exception as error:
                # A shell opened on fewer faces than asked is not the shell
                # that was asked for: remove it rather than report success.
                self._raise_update_failed(
                    shell, RuntimeError(f"AddFaceToRemove refused '{extra}': {error}")
                )
        name = com_name(shell)
        # Inside thickness only removes material; with an outside thickness
        # the sign depends on the part, so any change is accepted.
        effects = self._finish(
            part, body, shell, "Shell", "remove" if outside == 0 else "change", before,
            faces_before=None if outside == 0 else self._face_count(body),
        )
        return self._result(
            f"Shell '{name}' created: {thickness} mm wall, {len(faces)} face(s) opened."
            f"{self._effect_text(effects)}",
            {
                "feature": name,
                "type": "Shell",
                "body": com_name(body),
                "parameters": {
                    "thickness_mm": thickness,
                    "outside_thickness_mm": outside,
                    "faces_removed": len(faces),
                },
            },
            effects=effects,
        )

    def _draft(self, args: dict[str, Any]) -> dict[str, Any]:
        angle = args["angle"]
        face_name = args.get("face_name")
        if not face_name:
            raise InvalidArgument(
                "catia_draft requires 'face_name' (a face token from catia_list_faces): "
                "the face to draft."
            )
        if angle == 0:
            raise InvalidArgument("angle must not be 0 degrees.")
        plane_key = (args.get("pulling_direction") or "xy").lower()
        if plane_key not in _ORIGIN_PLANES:
            raise InvalidArgument(f"Unknown pulling direction plane: {plane_key}")
        part = self._part()
        body = self.conn.get_active_part_body()
        rebind = self._rebind(args)
        face_ref = self._cell(part, body, face_name, "Face", rebind).ref
        neutral_name = args.get("neutral_element")
        if neutral_name:
            neutral_ref = self._element_reference(part, body, neutral_name, rebind)
        else:
            neutral_ref = part.CreateReferenceFromObject(self.conn.get_origin_elements()[plane_key])

        # Pulling direction = the selected plane's normal.
        direction = {"xy": (0, 0, 1), "yz": (1, 0, 0), "zx": (0, 1, 0)}[plane_key]
        parting_ref = part.CreateReferenceFromName("")
        self._ensure_solid_inwork(part, body)
        before = self._volume(part, body)
        faces_before = self._face_count(body)

        # AddNewDraft(iFaceToDraft, iNeutral, iNeutralMode, iParting,
        #             iDirX, iDirY, iDirZ, iMode, iAngle, iMultiselectionMode)
        draft = part.ShapeFactory.AddNewDraft(
            face_ref, neutral_ref, 0, parting_ref,
            direction[0], direction[1], direction[2],
            0, angle, 0,
        )
        name = com_name(draft)
        effects = self._finish(
            part, body, draft, "Draft", "change", before, faces_before=faces_before
        )
        return self._result(
            f"Draft '{name}' created: {angle} deg on {face_name}.{self._effect_text(effects)}",
            {
                "feature": name,
                "type": "Draft",
                "body": com_name(body),
                "parameters": {
                    "angle_deg": angle,
                    "pulling_direction": plane_key,
                    "neutral_element": neutral_name or f"origin {plane_key} plane",
                },
            },
            effects=effects,
        )

    def _thickness(self, args: dict[str, Any]) -> dict[str, Any]:
        offset = args["offset"]
        face_name = args.get("face_name")
        if not face_name:
            raise InvalidArgument(
                "catia_thickness requires 'face_name' (a face token from "
                "catia_list_faces): the face to thicken."
            )
        if offset == 0:
            raise InvalidArgument("offset must not be 0 mm.")
        part = self._part()
        body = self.conn.get_active_part_body()
        face_ref = self._cell(part, body, face_name, "Face", self._rebind(args)).ref
        self._ensure_solid_inwork(part, body)
        before = self._volume(part, body)

        # AddNewThickness(iFaceToThicken, iOffset) - 2 parameters.
        feature = part.ShapeFactory.AddNewThickness(face_ref, offset)
        name = com_name(feature)
        effects = self._finish(
            part, body, feature, "Thickness", "add" if offset > 0 else "remove", before
        )
        return self._result(
            f"Thickness '{name}' created: {offset} mm on {face_name}.{self._effect_text(effects)}",
            {
                "feature": name,
                "type": "Thickness",
                "body": com_name(body),
                "parameters": {"offset_mm": offset},
            },
            effects=effects,
        )

    def _sweep_feature(self, kind: str, args: dict[str, Any]) -> dict[str, Any]:
        part = self._part()
        body = self.conn.get_active_part_body()
        sf = part.ShapeFactory
        # Profile and center curve are addressed by name, so a sketch still
        # open in the sketcher is only closed, never substituted.
        self._close_open_sketch()
        profile = find_element(part, args["profile"])
        center = find_element(part, args["center_curve"])
        additive = kind == "rib"
        before = self._volume_before_feature(part, body) if additive else self._volume(part, body)
        self._ensure_solid_inwork(part, body)
        method = "AddNewRib" if additive else "AddNewSlot"
        try:
            feature = getattr(sf, method)(profile, center)
        except Exception as first_error:
            # GSD curves (not sketches): the FromRef variant takes References.
            try:
                feature = getattr(sf, method + "FromRef")(
                    part.CreateReferenceFromObject(profile), part.CreateReferenceFromObject(center)
                )
            except Exception as second_error:
                raise CATIAToolError(
                    f"CATIA created no {kind}: {method} failed ({first_error}) and "
                    f"{method}FromRef failed ({second_error}). Check that the profile is "
                    "closed and the center curve is a single curve.",
                    modified=None,
                ) from second_error
        label = kind.capitalize()
        name = com_name(feature)
        effects = self._finish(
            part, body, feature, label, "add" if additive else "remove", before, sketch=profile,
            hint="" if additive else "Check that the profile sweeps through the solid. ",
        )
        volumes = ""
        if effects["volume_delta_mm3"] is not None:
            volumes = (
                f" Volume {effects['volume_before_mm3']:.1f} -> "
                f"{effects['volume_after_mm3']:.1f} mm3."
            )
        return self._result(
            f"{label} '{name}' created along '{args['center_curve']}'.{volumes}",
            {
                "feature": name,
                "type": label,
                "body": com_name(body),
                "parameters": {"profile": args["profile"], "center_curve": args["center_curve"]},
            },
            effects=effects,
        )

    # ── body transformations ──

    _ORIGIN_ALIASES = ("xy-origin", "origin", "absolute", "absolute-origin")

    @staticmethod
    def _scale_ratios(args: dict[str, Any]) -> list[float]:
        ratios = args.get("ratios")
        axis = args.get("axis")
        ratio = args.get("ratio")
        if ratios is not None and (axis is not None or ratio is not None):
            raise InvalidArgument("Pass either 'ratios' or 'axis' + 'ratio', not both.")
        if ratios is None:
            if axis not in ("x", "y", "z") or ratio is None:
                raise InvalidArgument(
                    "catia_scale_body needs 'axis' ('x', 'y' or 'z') with 'ratio', "
                    "or 'ratios' [x, y, z]."
                )
            ratios = [1.0, 1.0, 1.0]
            ratios["xyz".index(axis)] = ratio
        try:
            values = [float(r) for r in ratios]
        except (TypeError, ValueError):
            raise InvalidArgument("ratios must be numbers.") from None
        if len(values) != 3 or not all(math.isfinite(v) and v > 0 for v in values):
            raise InvalidArgument("Scale ratios must be 3 finite numbers greater than 0.")
        if all(abs(v - 1.0) < 1e-12 for v in values):
            raise InvalidArgument("Every ratio is 1: the body would not change.")
        return values

    @classmethod
    def _parse_origin(cls, origin: Any) -> tuple[str, Any]:
        """('coords', [x, y, z]) or ('name', point name)."""
        if origin is None:
            return "coords", [0.0, 0.0, 0.0]
        if isinstance(origin, str):
            if origin.strip().lower() in cls._ORIGIN_ALIASES:
                return "coords", [0.0, 0.0, 0.0]
            if not origin.strip():
                raise InvalidArgument("origin must not be empty.")
            return "name", origin.strip()
        if isinstance(origin, (list, tuple)) and len(origin) == 3:
            try:
                coords = [float(c) for c in origin]
            except (TypeError, ValueError):
                raise InvalidArgument("origin coordinates must be numbers.") from None
            if all(math.isfinite(c) for c in coords):
                return "coords", coords
        raise InvalidArgument("origin must be a point name, 'xy-origin' or [x, y, z].")

    def _origin_reference(self, part: Any, kind: str, value: Any) -> tuple[Any, str]:
        if kind == "name":
            point = find_element(part, value)
            return part.CreateReferenceFromObject(point), f"point '{value}'"
        x, y, z = value
        point = part.HybridShapeFactory.AddNewPointCoord(x, y, z)
        self._construction_geoset(part).AppendHybridShape(point)
        part.UpdateObject(point)
        label = f"point '{com_name(point)}' at ({x:g}, {y:g}, {z:g}) mm"
        return part.CreateReferenceFromObject(point), label

    def _body_box(self, body: Any) -> dict[str, Any] | None:
        """Vertex box of the body, or None when unreadable. A sweep capped at
        BOX_VERTEX_CAP vertices is not comparable before/after (the capped
        subset can differ), so it counts as unreadable too."""
        try:
            box = body_vertex_box(self.measure, self.conn.hso, body, is_3dx=self.conn.is_3dx)
        except Exception:
            return None
        return None if box.get("truncated") else box

    def _target_body(self, part: Any, body_name: str | None, action: str) -> Any:
        body = body_by_name(part, body_name) if body_name else self.conn.get_active_part_body()
        if not body_has_solid(body):
            hint = empty_body_hint(part, body)
            raise InvalidArgument(
                f"Body '{com_name(body)}' has no solid features to {action}."
                + (f" {hint}" if hint else "")
            )
        return body

    def _scale_body(self, args: dict[str, Any]) -> dict[str, Any]:
        """Affinity on one body.

        Field-proven on R428 SP6 (field report 2026-11-03/04):
        ShapeFactory.AddNewAffinity2(1, 1, ratio) scaled a body along Z only;
        Affinity.AxisOrigin refuses pywin32 assignment, VBScript Set and
        DISPATCH_PROPERTYPUTREF, and is set only through a raw IDispatch
        Invoke with DISPATCH_PROPERTYPUT (automation.put_property_raw).
        UNVERIFIED: creating the origin point here, the default absolute
        axis directions, and the read-back of XRatio/YRatio/ZRatio; the
        bounding box and volume comparison is what proves the result."""
        ratios = self._scale_ratios(args)
        origin_kind, origin_value = self._parse_origin(args.get("origin"))
        part = self._part()
        body = self._target_body(part, args.get("body_name"), "scale")
        if origin_kind == "name":
            # Resolve before any change so a bad name modifies nothing.
            find_element(part, origin_value)
        before = self._body_box(body)
        volume_before = self._volume(part, body)

        with after_mutation():
            origin_ref, origin_label = self._origin_reference(part, origin_kind, origin_value)
            part.InWorkObject = body
            affinity = part.ShapeFactory.AddNewAffinity2(*ratios)
            try:
                put_property_raw(affinity, "AxisOrigin", origin_ref)
            except Exception as e:
                removed = self._remove_feature(affinity, body)
                fate = {
                    True: "The affinity was removed.",
                    False: (
                        "The affinity was left in the tree: delete "
                        f"'{com_name(affinity)}' with catia_delete_feature."
                    ),
                    None: (
                        "The removal of the affinity could not be verified: delete "
                        f"'{com_name(affinity)}' with catia_delete_feature if it is still there."
                    ),
                }[removed]
                raise CATIAToolError(
                    f"Setting Affinity.AxisOrigin failed ({e}). {fate}"
                    f" Origin construction point kept: {origin_label}.",
                    modified=None,
                ) from e
            self._safe_update(part, affinity)
            self.conn.refresh_display()

        name = com_name(affinity)
        read_back = {axis: _read_number(affinity, f"{axis.upper()}Ratio") for axis in "xyz"}
        mismatched = [
            axis for axis, want in zip("xyz", ratios)
            if read_back[axis] is not None and abs(read_back[axis] - want) > 1e-9 * max(1.0, want)
        ]
        if mismatched:
            error = WrongGeometryEffect(
                f"Affinity '{name}' reads back ratios {read_back} instead "
                f"of {dict(zip('xyz', ratios))}. Delete it with catia_delete_feature.",
                modified=True,
            )
            error.data = {"feature": name, "ratios_read_back": read_back}
            raise error

        after = self._body_box(body)
        volume_after = self._volume(part, body)
        effects = self._effects(volume_before, volume_after, verified=False)
        expected_volume = None
        if volume_before is not None:
            expected_volume = volume_before * ratios[0] * ratios[1] * ratios[2]
            effects["volume_expected_mm3"] = round(expected_volume, 4)
        data: dict[str, Any] = {
            "feature": name,
            "type": "Affinity",
            "body": com_name(body),
            "parameters": {
                "ratios": {"x": ratios[0], "y": ratios[1], "z": ratios[2]},
                "origin": origin_label,
            },
        }
        summary = (
            f"Scaled body '{com_name(body)}' with Affinity '{name}': "
            f"ratios x={ratios[0]:g}, y={ratios[1]:g}, z={ratios[2]:g} about {origin_label}."
        )

        def fmt(values: list[float]) -> str:
            return " x ".join(f"{v:.4f}" for v in values)

        checks = []
        if before is not None and after is not None:
            dims_before = box_dims(before)
            dims_after = box_dims(after)
            expected = [d * r for d, r in zip(dims_before, ratios)]
            effects["bbox_before_mm"] = [round(v, 4) for v in dims_before]
            effects["bbox_after_mm"] = [round(v, 4) for v in dims_after]
            effects["bbox_expected_mm"] = [round(v, 4) for v in expected]
            bad = [
                i for i in range(3)
                if abs(dims_after[i] - expected[i]) > max(1e-3, 1e-5 * abs(expected[i]))
            ]
            if bad:
                error = WrongGeometryEffect(
                    f"{summary} Bounding box check FAILED on "
                    f"{', '.join('xyz'[i] for i in bad)}: before {fmt(dims_before)} mm, "
                    f"expected {fmt(expected)} mm, got {fmt(dims_after)} mm. Delete "
                    f"'{name}' with catia_delete_feature if this is wrong.",
                    modified=True,
                )
                error.data = self._left_in_tree(name, effects)
                raise error
            checks.append(
                f"bounding box: {fmt(dims_before)} -> {fmt(dims_after)} mm (expected {fmt(expected)})"
            )
        if expected_volume is not None and volume_after is not None and expected_volume > 0:
            if abs(volume_after - expected_volume) > max(NOISE_MM3, 1e-5 * expected_volume):
                error = WrongGeometryEffect(
                    f"{summary} Volume check FAILED: {volume_before:.1f} -> {volume_after:.1f} "
                    f"mm3, expected {expected_volume:.1f} mm3. Delete '{name}' with "
                    "catia_delete_feature if this is wrong.",
                    modified=True,
                )
                error.data = self._left_in_tree(name, effects)
                raise error
            checks.append(f"volume: {volume_before:.1f} -> {volume_after:.1f} mm3")
        if not checks:
            self._warn(
                "NOT verified: neither the bounding box (no vertices, or more than the "
                "vertex-sweep cap) nor the volume could be read before/after. Check with "
                "catia_get_bounding_box or a screenshot."
            )
            return self._result(summary + " NOT verified.", data, effects=effects)
        effects["verified"] = True
        return self._result(f"{summary} Verified by {'; '.join(checks)}.", data, effects=effects)

    def _cog(self, part: Any, body: Any) -> list[float] | None:
        try:
            values = [float(v) for v in self.measure.cog_mm(part, body)]
        except Exception:
            return None
        return values if len(values) == 3 and all(math.isfinite(v) for v in values) else None

    @staticmethod
    def _rotated(point: list[float], origin: list[float], axis: tuple[float, float, float], degrees: float) -> list[float]:
        """Rodrigues rotation of `point` about the line through `origin`
        along the unit vector `axis` (right-hand rule)."""
        theta = math.radians(degrees)
        v = [point[i] - origin[i] for i in range(3)]
        cos, sin = math.cos(theta), math.sin(theta)
        dot = sum(axis[i] * v[i] for i in range(3))
        cross = [
            axis[1] * v[2] - axis[2] * v[1],
            axis[2] * v[0] - axis[0] * v[2],
            axis[0] * v[1] - axis[1] * v[0],
        ]
        return [
            origin[i] + v[i] * cos + cross[i] * sin + axis[i] * dot * (1 - cos) for i in range(3)
        ]

    def _transform_result(
        self, part: Any, body: Any, feature: Any, label: str, summary: str,
        parameters: dict[str, Any], volume_before: float | None, cog_before: list[float] | None,
        cog_expected: list[float] | None, cog_after: list[float] | None,
    ) -> dict[str, Any]:
        name = com_name(feature)
        volume_after = self._volume(part, body)
        effects = self._effects(volume_before, volume_after, verified=False)
        effects["cog_before_mm"] = None if cog_before is None else [round(v, 4) for v in cog_before]
        effects["cog_after_mm"] = None if cog_after is None else [round(v, 4) for v in cog_after]
        effects["cog_expected_mm"] = None if cog_expected is None else [round(v, 4) for v in cog_expected]
        data = {"feature": name, "type": label, "body": com_name(body), "parameters": parameters}
        if classify_effect("same", volume_before, volume_after) == "WRONG_GEOMETRY_EFFECT":
            error = WrongGeometryEffect(
                f"{label} '{name}' changed the body volume ({volume_before:.1f} -> "
                f"{volume_after:.1f} mm3), which a rigid move must not. It remains in the "
                "tree: delete it with catia_delete_feature.",
                modified=True,
            )
            error.data = self._left_in_tree(name, effects)
            raise error
        if cog_expected is None or cog_after is None:
            self._warn(
                "NOT verified: the body's centre of gravity could not be measured, so the "
                "displacement was not checked. Check with catia_get_bounding_box or a screenshot."
            )
            return self._result(f"{summary} NOT verified.", data, effects=effects)
        miss = math.dist(cog_after, cog_expected)
        tolerance = max(1e-3, 1e-6 * max(abs(c) for c in cog_expected))
        if miss > tolerance:
            error = WrongGeometryEffect(
                f"{label} '{name}' was created but the body's centre of gravity is at "
                f"{effects['cog_after_mm']} mm instead of {effects['cog_expected_mm']} mm "
                f"({miss:.4f} mm off). It remains in the tree: delete it with catia_delete_feature.",
                modified=True,
            )
            error.data = self._left_in_tree(name, effects)
            raise error
        effects["verified"] = True
        return self._result(
            f"{summary} Verified by the centre of gravity: {effects['cog_before_mm']} -> "
            f"{effects['cog_after_mm']} mm.",
            data,
            effects=effects,
        )

    def _translate_body(self, args: dict[str, Any]) -> dict[str, Any]:
        """Translation feature on one body.

        UNVALIDATED LIVE. Recorded-macro recipe (V5):
        ShapeFactory.AddNewTranslate2(distance), then on Translate.HybridShape
        (a HybridShapeTranslate): VectorType = 0 (direction + distance),
        Direction = HybridShapeFactory.AddNewDirectionByCoord(x, y, z),
        DistanceValue = distance."""
        try:
            vector = [float(c) for c in args["vector"]]
        except (TypeError, ValueError):
            raise InvalidArgument("vector must be three numbers [dx, dy, dz] in mm.") from None
        distance = math.sqrt(sum(c * c for c in vector)) if len(vector) == 3 else 0.0
        if len(vector) != 3 or not math.isfinite(distance) or distance < 1e-9:
            raise InvalidArgument("vector must be three finite numbers, not all zero (mm).")
        part = self._part()
        body = self._target_body(part, args.get("body_name"), "move")
        sf = part.ShapeFactory
        if not name_exists(sf, "AddNewTranslate2"):
            raise UnsupportedCapability(
                "This CATIA release's ShapeFactory exposes no AddNewTranslate2. Nothing was changed."
            )
        volume_before = self._volume(part, body)
        cog_before = self._cog(part, body)
        part.InWorkObject = body
        translate = sf.AddNewTranslate2(distance)
        try:
            shape = translate.HybridShape
            _set_prop(shape, "VectorType", 0)
            unit = [c / distance for c in vector]
            direction = part.HybridShapeFactory.AddNewDirectionByCoord(*unit)
            if not _put_object(shape, "Direction", direction):
                raise RuntimeError("the translation direction was refused")
            if not (_set_prop(shape, "DistanceValue", distance) or _set_prop(shape, "Distance", distance)):
                raise RuntimeError("the translation distance was refused")
        except Exception as error:
            self._configure(translate, "Translation", error)
        self._safe_update(part, translate)
        self.conn.refresh_display()
        cog_after = self._cog(part, body)
        expected = None if cog_before is None else [cog_before[i] + vector[i] for i in range(3)]
        return self._transform_result(
            part, body, translate, "Translation",
            f"Translated body '{com_name(body)}' by ({vector[0]:g}, {vector[1]:g}, {vector[2]:g}) mm "
            f"with '{com_name(translate)}'.",
            {"vector_mm": vector, "distance_mm": round(distance, 6)},
            volume_before, cog_before, expected, cog_after,
        )

    def _rotate_body(self, args: dict[str, Any]) -> dict[str, Any]:
        """Rotation feature on one body.

        UNVALIDATED LIVE. ShapeFactory.AddNewRotate2(axis reference, angle);
        the angle is also reachable on Rotate.HybridShape (AngleValue). The
        sense CATIA gives a positive angle about a line is not established,
        so the centre of gravity decides: when it lands where the opposite
        angle would put it, the angle is negated once and checked again."""
        angle = float(args["angle_deg"])
        if not math.isfinite(angle) or angle == 0:
            raise InvalidArgument("angle_deg must be a non-zero angle in degrees.")
        axis_element = args.get("axis_element")
        axis = (args.get("axis") or "z").lower()
        center = args.get("center")
        if axis_element and (args.get("axis") or center is not None):
            raise InvalidArgument("Pass either 'axis_element' or 'axis' (+ 'center'), not both.")
        if axis not in _AXIS_VECTORS:
            raise InvalidArgument("axis must be 'x', 'y' or 'z'.")
        center = [float(c) for c in (center or [0.0, 0.0, 0.0])]
        if len(center) != 3:
            raise InvalidArgument("center must be [x, y, z] in mm.")
        part = self._part()
        body = self._target_body(part, args.get("body_name"), "rotate")
        sf = part.ShapeFactory
        if not name_exists(sf, "AddNewRotate2"):
            raise UnsupportedCapability(
                "This CATIA release's ShapeFactory exposes no AddNewRotate2. Nothing was changed."
            )
        named_axis = find_element(part, axis_element) if axis_element else None
        volume_before = self._volume(part, body)
        cog_before = self._cog(part, body)

        with after_mutation():
            if named_axis is not None:
                axis_ref = part.CreateReferenceFromObject(named_axis)
                axis_label = f"'{axis_element}'"
            else:
                line, _geoset, _created = self._axis_line(part, axis, center)
                axis_ref = part.CreateReferenceFromObject(line)
                axis_label = f"{axis.upper()} through ({center[0]:g}, {center[1]:g}, {center[2]:g}) mm"
            part.InWorkObject = body
            rotate = sf.AddNewRotate2(axis_ref, angle)
            self._safe_update(part, rotate)
        self.conn.refresh_display()
        cog_after = self._cog(part, body)
        expected = None
        applied = angle
        if cog_before is not None and named_axis is None:
            vector = _AXIS_VECTORS[axis]
            expected = self._rotated(cog_before, center, vector, angle)
            opposite = self._rotated(cog_before, center, vector, -angle)
            tolerance = max(1e-3, 1e-6 * max(abs(c) for c in expected))
            if (
                cog_after is not None
                and math.dist(cog_after, expected) > tolerance
                and math.dist(cog_after, opposite) <= tolerance
            ):
                # CATIA turned the other way about this line: negate once.
                applied = -angle
                with after_mutation():
                    shape = safe_get(rotate, "HybridShape")
                    if not (
                        (shape is not None and _set_prop(shape, "AngleValue", applied))
                        or _set_prop(rotate, "AngleValue", applied)
                    ):
                        self._reject(rotate, "Rotation", "the reversed angle")
                    self._safe_update(part, rotate)
                self.conn.refresh_display()
                cog_after = self._cog(part, body)
        elif named_axis is not None:
            self._warn(
                "The rotation sense about a named line is CATIA's; the centre of gravity "
                "was not checked against an expected position."
            )
        return self._transform_result(
            part, body, rotate, "Rotation",
            f"Rotated body '{com_name(body)}' by {angle:g} deg about {axis_label} "
            f"with '{com_name(rotate)}'.",
            {"angle_deg": angle, "angle_applied_deg": applied, "axis": axis_label},
            volume_before, cog_before, expected, cog_after,
        )

    def _copy_body(self, args: dict[str, Any]) -> dict[str, Any]:
        """Copy a body within the part through the clipboard.

        UNVALIDATED LIVE: Selection.Copy on the body, Selection.Paste (or
        PasteSpecial("CATPrtResultWithOutLink") for the solid only) with the
        Part selected."""
        mode = args.get("mode") or "with_history"
        if mode not in ("with_history", "result"):
            raise InvalidArgument("mode must be 'with_history' or 'result'.")
        new_name = args.get("new_name")
        part = self._part()
        source = body_by_name(part, args["body_name"])
        names_before = [com_name(b) for b in iter_items(part.Bodies)]
        if new_name and new_name in names_before:
            raise InvalidArgument(f"A body named '{new_name}' already exists.")
        source_volume = self._volume(part, source) if body_has_solid(source) else None

        with after_mutation():
            with preserved_selection(self.conn.hso) as sel:
                sel.Clear()
                sel.Add(source)
                sel.Copy()
                sel.Clear()
                sel.Add(part)
                if mode == "result":
                    sel.PasteSpecial("CATPrtResultWithOutLink")
                else:
                    sel.Paste()
            try:
                part.Update()
            except Exception as error:
                failure = UpdateFailed(
                    f"The body was pasted but the part update failed afterwards ({error}). "
                    "Inspect the tree; delete the copy with catia_delete_feature if it is broken.",
                    modified=True,
                )
                raise failure from error
            created = [b for b in iter_items(part.Bodies) if com_name(b) not in names_before]
            if not created:
                raise FeatureNoEffect(
                    f"Copying body '{com_name(source)}' created no new body in the part "
                    "(the paste was ignored).",
                    modified=None,
                )
            copy = created[-1]
            if new_name:
                copy.Name = new_name
        self.conn.refresh_display()
        copy_name = com_name(copy)
        copy_volume = self._volume(part, copy) if body_has_solid(copy) else None
        effects: dict[str, Any] = {
            "source_volume_mm3": None if source_volume is None else round(source_volume, 4),
            "copy_volume_mm3": None if copy_volume is None else round(copy_volume, 4),
            "verified": False,
        }
        data = {
            "body": copy_name,
            "source": com_name(source),
            "mode": mode,
            "bodies_created": [com_name(b) for b in created],
        }
        if source_volume is not None and copy_volume is not None:
            if abs(copy_volume - source_volume) > max(NOISE_MM3, 1e-6 * source_volume):
                error = WrongGeometryEffect(
                    f"Body '{copy_name}' was pasted but its volume ({copy_volume:.1f} mm3) "
                    f"differs from the source's ({source_volume:.1f} mm3). Delete it with "
                    "catia_delete_feature if it is wrong.",
                    modified=True,
                )
                error.data = {**data, "effects": effects}
                raise error
            effects["verified"] = True
        else:
            self._warn("The copy's volume could not be compared with the source's.")
        return self._result(
            f"Body '{com_name(source)}' copied to '{copy_name}' ({mode.replace('_', ' ')}).",
            data,
            effects=effects,
        )

    # ── bodies and booleans ──

    def _add_body(self, name: str | None) -> dict[str, Any]:
        part = self._part()
        body = part.Bodies.Add()
        with after_mutation():
            if name:
                body.Name = name
            self.conn.set_active_body(str(body.Name))
            part.Update()
        return self._result(
            f"Body '{body.Name}' added and set as the active body: new sketches and "
            "features go into it.",
            {"body": com_name(body), "active_body": com_name(body)},
        )

    def _set_active_body(self, body_name: str | None) -> dict[str, Any]:
        body = self.conn.set_active_body(body_name)
        return self._result(f"Active body: '{body.Name}'.", {"active_body": com_name(body)})

    _BOOLEAN_METHODS: ClassVar[dict[str, str]] = {
        "add": "AddNewAdd",
        "remove": "AddNewRemove",
        "intersect": "AddNewIntersect",
        "assemble": "AddNewAssemble",
    }
    _BOOLEAN_EXPECT: ClassVar[dict[str, str]] = {"add": "add", "remove": "remove", "intersect": "remove", "assemble": "change"}

    def _boolean(self, args: dict[str, Any]) -> dict[str, Any]:
        operation = args["operation"]
        if operation not in self._BOOLEAN_METHODS:
            raise InvalidArgument(f"operation must be one of: {', '.join(self._BOOLEAN_METHODS)}.")
        part = self._part()
        tool_body = body_by_name(part, args["body_name"])
        main = part.MainBody
        target = body_by_name(part, args["target_body"]) if args.get("target_body") else main
        tool_name, target_name = com_name(tool_body), com_name(target)
        if tool_name == target_name:
            raise InvalidArgument("body_name and the target body must differ.")
        if tool_name == com_name(main):
            raise InvalidArgument(
                f"The main body '{tool_name}' cannot be operated into another body; "
                "swap body_name and target_body."
            )
        # UNVERIFIED live: Body.InBooleanOperation says the body is already
        # consumed by a boolean; unreadable = not checked.
        if safe_get(tool_body, "InBooleanOperation") is True:
            raise InvalidArgument(
                f"Body '{tool_name}' is already used in a boolean operation."
            )
        before = self._volume_before_feature(part, target)
        faces_before = self._face_count(target) if operation == "assemble" else None
        part.InWorkObject = target
        feature = getattr(part.ShapeFactory, self._BOOLEAN_METHODS[operation])(tool_body)
        name = com_name(feature)

        def activate_target() -> bool:
            # The operated body is now consumed under the boolean: new
            # sketches and features must go to the target, not into the
            # consumed body.
            try:
                self.conn.set_active_body(None if target_name == com_name(main) else target_name)
                return True
            except Exception:
                return False

        try:
            part.UpdateObject(feature)
        except Exception as error:
            # No automatic removal here, unlike _safe_update: the operated
            # body is aggregated under the boolean, and deleting a feature
            # can delete what it aggregates (field-proven for the sketch a
            # hole absorbs). UNVERIFIED live: whether Selection.Delete on a
            # boolean removes the operated body on V5 / R428. Until that is
            # known, user geometry is not put at risk by a rollback.
            activated = activate_target()
            failure = UpdateFailed(
                f"CATIA rejected boolean '{name}' (update failed: {error}). It remains in "
                f"the tree in error, with body '{tool_name}' under it; it was NOT deleted "
                "automatically because deleting a boolean can delete the operated body. "
                f"Fix the bodies and call catia_update_part, or remove '{name}' with "
                f"catia_delete_feature (check afterwards that '{tool_name}' is still there)."
                + (
                    ""
                    if activated
                    else f" The active body could not be reset to '{target_name}'; call "
                    "catia_set_active_body."
                ),
                modified=None,
            )
            failure.data = {
                "feature": name,
                "removed": False,
                "body": target_name,
                "operated_body": tool_name,
                "active_body": target_name if activated else None,
            }
            raise failure from error
        if not activate_target():
            self._warn(
                f"The active body could not be reset to '{target_name}'; call catia_set_active_body."
            )
        self.conn.refresh_display()
        after = self._volume(part, target)
        effects = self._judge(
            name, f"Boolean {operation}", self._BOOLEAN_EXPECT[operation], before, after,
            faces_before=faces_before,
            faces_after=self._face_count(target) if faces_before is not None else None,
            hint="Check that the two bodies overlap as intended. ",
        )
        return self._result(
            f"Boolean {operation} '{name}': '{tool_name}' into '{target_name}'."
            f"{self._effect_text(effects)}",
            {
                "feature": name,
                "type": operation.capitalize(),
                "body": target_name,
                "operated_body": tool_name,
                "active_body": target_name,
                "parameters": {"operation": operation},
            },
            effects=effects,
        )

    # ── feature management ──

    def _find_named(self, part: Any, name: str) -> Any:
        """Body, feature, sketch, geometrical set or GSD element by name."""
        for body in iter_items(part.Bodies):
            if str(body.Name) == name:
                return body
            for collection in ("Shapes", "Sketches"):
                try:
                    return getattr(body, collection).Item(name)
                except Exception:
                    pass
        for geoset in iter_geosets(part.HybridBodies):
            if str(geoset.Name) == name:
                return geoset
        try:
            return find_element(part, name)
        except ObjectNotFound:
            pass
        # Elements nested where the walks above do not look (bodies under a
        # boolean, ordered geometrical sets).
        try:
            found = part.FindObjectByName(name)
            if found is not None:
                return found
        except Exception:
            pass
        raise ObjectNotFound(
            f"No body, feature, sketch, geometrical set or GSD element named "
            f"'{name}' in the active part. Use catia_list_features to see names."
        )

    def _locate_feature(self, part: Any, name: str) -> tuple[Any, Any]:
        """(feature, owning body) for a solid feature of any body."""
        for body in iter_items(part.Bodies):
            try:
                return body.Shapes.Item(name), body
            except Exception:
                continue
        raise ObjectNotFound(
            f"No feature named '{name}' in any body of the active part. "
            "Use catia_list_features to see names."
        )

    def _owning_body(self, part: Any, name: str) -> Any | None:
        for body in iter_items(part.Bodies):
            if str(body.Name) == name:
                return body
            for collection in ("Shapes", "Sketches"):
                try:
                    getattr(body, collection).Item(name)
                    return body
                except Exception:
                    pass
        return None

    def _rename(self, name: str, new_name: str) -> dict[str, Any]:
        if not new_name.strip():
            raise InvalidArgument("new_name must not be empty.")
        part = self._part()
        obj = self._find_named(part, name)
        obj.Name = new_name
        applied = com_name(obj)
        key = topology.part_key(self.conn, part)
        active = getattr(self.conn, "_active_bodies", None)
        if isinstance(active, dict) and active.get(key) == name:
            # The active body was renamed: keep it active under its new name.
            active[key] = applied
        if applied != new_name:
            self._warn(f"CATIA stored the name as '{applied}', not '{new_name}'.")
        return self._result(
            f"'{name}' renamed to '{applied}'.", {"previous_name": name, "name": applied}
        )

    def _set_feature_active(self, name: str, active: bool) -> dict[str, Any]:
        part = self._part()
        feature = self._find_named(part, name)
        body = self._owning_body(part, name)
        was_inactive = None
        try:
            was_inactive = bool(part.IsInactive(feature))
        except Exception:
            pass
        state = "activated" if active else "deactivated"
        if was_inactive is not None and was_inactive != active:
            return self._result(
                f"'{name}' is already {'active' if active else 'deactivated'}; nothing changed.",
                {"feature": name, "active": active, "changed": False},
                modified=False,
            )
        before = self._volume(part, body) if body is not None else None

        def toggle(make_active: bool) -> None:
            if make_active:
                part.Activate(feature)
            else:
                part.Inactivate(feature)

        toggle(active)
        try:
            part.Update()
        except Exception as error:
            restored = False
            try:
                toggle(not active)
                part.Update()
                restored = True
            except Exception:
                restored = False
            self.conn.refresh_display()
            failure = UpdateFailed(
                f"'{name}' was {state}, but the part update failed afterwards ({error}): "
                "features that depend on it would be in error. "
                + (
                    f"The previous state was restored ('{name}' is "
                    f"{'deactivated' if active else 'active'} again) and the part updates."
                    if restored
                    else f"The previous state could NOT be restored: '{name}' is {state} and "
                    "dependent features are in error."
                ),
                modified=None if not restored else False,
            )
            failure.data = {"feature": name, "restored": restored}
            raise failure from error
        self.conn.refresh_display()
        after = self._volume(part, body) if body is not None else None
        effects = self._effects(before, after, verified=before is not None and after is not None)
        return self._result(
            f"'{name}' {state}; part updated.{self._effect_text(effects)}",
            {"feature": name, "active": active, "changed": True},
            effects=effects,
        )

    def _select_named(self, names: list[str]) -> Any:
        part = self._part()
        objects = [self._find_named(part, n) for n in names]
        sel = self.conn.hso
        sel.Clear()
        for obj in objects:
            sel.Add(obj)
        return sel

    def _set_visibility(self, names: list[str], visible: bool) -> dict[str, Any]:
        sel = self._select_named(names)
        try:
            # CatVisPropertyShow: 0 = show, 1 = no show
            sel.VisProperties.SetShow(0 if visible else 1)
        finally:
            try:
                sel.Clear()
            except Exception:
                pass
        self.conn.refresh_display()
        return self._result(
            f"{'Shown' if visible else 'Hidden'}: {', '.join(names)}.",
            {"names": list(names), "visible": visible},
        )

    def _set_color(self, names: list[str], rgb: list[int]) -> dict[str, Any]:
        r, g, b = (int(v) for v in rgb)
        sel = self._select_named(names)
        try:
            sel.VisProperties.SetRealColor(r, g, b, 1)
        finally:
            try:
                sel.Clear()
            except Exception:
                pass
        self.conn.refresh_display()
        return self._result(
            f"Color ({r}, {g}, {b}) applied to: {', '.join(names)}.",
            {"names": list(names), "rgb": [r, g, b]},
        )

    def _delete_feature(self, args: dict[str, Any]) -> dict[str, Any]:
        part = self._part()
        target = args["feature_name"]
        try:
            feature, body = self._locate_feature(part, target)
        except ObjectNotFound:
            # Not a solid feature: a sketch, body, geometrical set or GSD element.
            try:
                feature = self._find_named(part, target)
            except ObjectNotFound:
                raise ObjectNotFound(
                    f"No feature named '{target}' in any body of the active part, and no "
                    "other element by that name. Use catia_list_features to see names."
                ) from None
            body = self._owning_body(part, target)
        if com_name(feature) == com_name(part.MainBody):
            raise InvalidArgument(f"The main body '{target}' cannot be deleted.")
        is_body = body is not None and com_name(body) == target
        measured_body = None if is_body else body
        before = self._volume(part, measured_body) if measured_body is not None else None
        sel = self.conn.hso
        try:
            sel.Clear()
            sel.Add(feature)
            sel.Delete()
        finally:
            try:
                sel.Clear()
            except Exception:
                pass
        if is_body:
            # A deleted active body must not stay the target of new features.
            active = getattr(self.conn, "_active_bodies", None)
            key = topology.part_key(self.conn, part)
            if isinstance(active, dict) and active.get(key) == target:
                active.pop(key, None)
        try:
            part.Update()
        except Exception as e:
            self.conn.refresh_display()
            failure = UpdateFailed(
                f"Feature '{target}' was deleted, but the part update failed "
                f"afterwards ({e}): features that depended on it are now "
                "in error. Fix or delete them too (catia_list_features shows which).",
                modified=True,
            )
            failure.data = {"deleted": target}
            raise failure from e
        self.conn.refresh_display()
        after = self._volume(part, measured_body) if measured_body is not None else None
        effects = self._effects(before, after, verified=before is not None and after is not None)
        return self._result(
            f"Feature '{target}' deleted.{self._effect_text(effects)}",
            {"deleted": target, "body": None if body is None else com_name(body)},
            effects=effects,
        )

    def _edit_target(self, part: Any, feature: Any, parameter: str) -> tuple[Any, str]:
        """The parameter object (something with .Value) an edit addresses,
        and how it was found. Resolved before anything is changed."""
        paths = list(_EDIT_ALIASES.get(parameter.lower(), ()))
        if not paths and _IDENTIFIER_PATH.match(parameter):
            paths = [parameter]
        for path in paths:
            target = feature
            try:
                for member in path.split("."):
                    target = getattr(target, member)
                _ = target.Value
            except Exception:
                continue
            return target, path
        known = self._feature_parameters(part, feature)
        wanted = parameter.lower()
        for item in known:
            full = str(safe_get(item, "Name", ""))
            if full.lower() == wanted or full.rsplit("\\", 1)[-1].lower() == wanted:
                return item, full
        names = [str(safe_get(p, "Name", "")).rsplit("\\", 1)[-1] for p in known][:30]
        raise InvalidArgument(
            f"'{parameter}' is not an editable parameter of '{com_name(feature)}'. Aliases: "
            f"{', '.join(sorted(_EDIT_ALIASES))}."
            + (f" Parameters of this feature: {', '.join(n for n in names if n)}." if names else "")
        )

    @staticmethod
    def _same_value(a: Any, b: Any) -> bool:
        if isinstance(a, str) or isinstance(b, str):
            return str(a).strip() == str(b).strip()
        if isinstance(a, bool) or isinstance(b, bool):
            return bool(a) == bool(b)
        try:
            return abs(float(a) - float(b)) <= 1e-9 * max(1.0, abs(float(a)), abs(float(b)))
        except (TypeError, ValueError):
            return a == b

    def _edit_feature(self, args: dict[str, Any]) -> dict[str, Any]:
        """Edit one parameter of a feature with read-back and rollback.
        UNVALIDATED LIVE (the property paths behind the aliases)."""
        part = self._part()
        name = args["feature_name"]
        parameter = str(args["parameter"]).strip()
        value = args["value"]
        if not parameter:
            raise InvalidArgument("parameter must not be empty.")
        if isinstance(value, float) and not math.isfinite(value):
            raise InvalidArgument("value must be finite.")
        feature, body = self._locate_feature(part, name)
        target, path = self._edit_target(part, feature, parameter)
        old = target.Value
        data: dict[str, Any] = {
            "feature": name,
            "body": com_name(body),
            "parameter": parameter,
            "resolved_as": path,
            "old_value": old,
            "new_value": old,
        }
        if self._same_value(old, value):
            return self._result(
                f"'{name}' {parameter} already is {old}; nothing changed.", data, modified=False
            )
        before = self._volume(part, body)
        faces_before = self._face_count(body)
        try:
            target.Value = value
        except Exception as error:
            unchanged = self._same_value(safe_get(target, "Value"), old)
            raise CATIAToolError(
                f"CATIA refused {value!r} for {parameter} of '{name}' ({error}).",
                code="INVALID_ARGUMENT",
                modified=False if unchanged else None,
            ) from error
        applied = safe_get(target, "Value")
        if not self._same_value(applied, value):
            try:
                target.Value = old
            except Exception:
                pass
            error = WrongGeometryEffect(
                f"{parameter} of '{name}' reads {applied!r} after {value!r} was set; the "
                f"previous value {old!r} was put back.",
                modified=None,
            )
            error.data = data
            raise error
        try:
            part.Update()
        except Exception as error:
            restored = False
            try:
                target.Value = old
                part.Update()
                restored = True
            except Exception:
                restored = False
            self.conn.refresh_display()
            failure = UpdateFailed(
                f"Setting {parameter} of '{name}' to {value!r} made the part update fail "
                f"({error}). "
                + (
                    f"The previous value {old!r} was restored and the part updates again."
                    if restored
                    else f"The previous value {old!r} could NOT be restored: the part is in error."
                ),
                modified=False if restored else None,
            )
            failure.data = {**data, "restored": restored}
            raise failure from error
        self.conn.refresh_display()
        after = self._volume(part, body)
        faces_after = self._face_count(body)
        measured = before is not None and after is not None
        effects = self._effects(
            before, after, verified=measured, faces_before=faces_before, faces_after=faces_after
        )
        if measured and classify_effect(
            "change", before, after, faces_before=faces_before, faces_after=faces_after
        ) != "OK":
            self._warn(
                "The value was changed and reads back, but the body volume and face count "
                "did not move (expected for cosmetic parameters only)."
            )
        data["new_value"] = applied
        return self._result(
            f"'{name}' {parameter}: {old} -> {applied}.{self._effect_text(effects)}",
            data,
            effects=effects,
        )

    def _set_in_work_object(self, name: str) -> dict[str, Any]:
        part = self._part()
        target = self._find_named(part, name)
        body = self._owning_body(part, name)
        if body is not None:
            # New sketches must go to the same body as new features.
            main = com_name(part.MainBody)
            self.conn.set_active_body(None if com_name(body) == main else com_name(body))
        with after_mutation():
            part.InWorkObject = target
        read = com_name(safe_get(part, "InWorkObject"), "")
        if read != name:
            error = WrongGeometryEffect(
                f"The in-work object reads '{read or 'unknown'}' after '{name}' was set.",
                modified=None,
            )
            error.data = {"in_work_object": read or None}
            raise error
        self.conn.refresh_display()
        return self._result(
            f"In-work object: '{name}'."
            + (f" Active body: '{com_name(body)}'." if body is not None else ""),
            {
                "in_work_object": name,
                "active_body": None if body is None else com_name(body),
                "is_body": body is not None and com_name(body) == name,
            },
        )

    def _reorder_feature(self, args: dict[str, Any]) -> dict[str, Any]:
        """Move a feature after another one by cut / paste.

        UNVALIDATED LIVE and destructive. The automation API has no reorder
        call (Part exposes Activate / Inactivate / InWorkObject only), so the
        recipe is: Selection.Cut the feature, define the target as the
        in-work object, Selection.Paste. If the paste fails the feature is
        pasted back where it was; the outcome is always read back from the
        body's feature order."""
        name = args["feature_name"]
        after_name = args["after"]
        if name == after_name:
            raise InvalidArgument("feature_name and after must differ.")
        part = self._part()
        feature, body = self._locate_feature(part, name)
        try:
            anchor = body.Shapes.Item(after_name)
        except Exception:
            raise ObjectNotFound(
                f"No feature named '{after_name}' in body '{com_name(body)}' (the body of '{name}')."
            ) from None
        order = [com_name(s) for s in iter_items(body.Shapes)]
        position = order.index(name)
        if position > 0 and order[position - 1] == after_name:
            return self._result(
                f"'{name}' already follows '{after_name}'; nothing changed.",
                {"feature": name, "after": after_name, "order": order, "changed": False},
                modified=False,
            )
        if not args.get("confirm_cut_paste"):
            raise UnsupportedCapability(
                "CATIA's automation API has no reorder call. This tool can cut the feature "
                "and paste it after the target, which may break features that depend on it "
                "and is not validated live: pass confirm_cut_paste=true to run it. Nothing "
                "was changed. To build a new feature earlier in the tree, use "
                "catia_set_in_work_object instead."
            )
        previous = body.Shapes.Item(order[position - 1]) if position > 0 else body
        before = self._volume(part, body)
        sel = self.conn.hso
        pasted = recovered = False
        failure_text = ""
        with after_mutation():
            sel.Clear()
            sel.Add(feature)
            sel.Cut()
            for destination, is_recovery in ((anchor, False), (previous, True)):
                try:
                    part.InWorkObject = destination
                    sel.Clear()
                    sel.Add(destination)
                    sel.Paste()
                    pasted, recovered = True, is_recovery
                    break
                except Exception as error:
                    failure_text = failure_text or str(error)
            try:
                sel.Clear()
            except Exception:
                pass
            update_error = None
            try:
                part.Update()
            except Exception as error:
                update_error = error
            try:
                part.InWorkObject = body
            except Exception:
                pass
        self.conn.refresh_display()
        new_order = [com_name(s) for s in iter_items(body.Shapes)]
        data = {"feature": name, "after": after_name, "order_before": order, "order": new_order}
        if not pasted:
            error = CATIAToolError(
                f"'{name}' was cut but could not be pasted after '{after_name}' nor back "
                f"where it was ({failure_text}). It is on the clipboard: paste it in CATIA, "
                "or undo.",
                modified=True,
            )
            error.data = data
            raise error
        if recovered:
            error = CATIAToolError(
                f"CATIA refused to paste '{name}' after '{after_name}' ({failure_text}); it was "
                "pasted back at its previous position. Check the tree: its name and links "
                "may have changed.",
                modified=True,
            )
            error.data = data
            raise error
        if update_error is not None:
            failure = UpdateFailed(
                f"'{name}' was moved after '{after_name}', but the part update failed "
                f"afterwards ({update_error}): features that depended on its old position "
                "are in error.",
                modified=True,
            )
            failure.data = data
            raise failure from update_error
        anchor_index = new_order.index(after_name) if after_name in new_order else -1
        moved = new_order[anchor_index + 1] if 0 <= anchor_index < len(new_order) - 1 else None
        if len(new_order) != len(order) or moved is None or (moved != name and moved in order):
            error = WrongGeometryEffect(
                f"After the cut / paste the feature order of body '{com_name(body)}' is "
                f"{new_order}; '{name}' does not follow '{after_name}'. Inspect the tree.",
                modified=True,
            )
            error.data = data
            raise error
        after = self._volume(part, body)
        effects = self._effects(before, after, verified=before is not None and after is not None)
        if moved != name:
            self._warn(f"CATIA renamed the moved feature: '{name}' is now '{moved}'.")
        if before is not None and after is not None and abs(after - before) > volume_noise(before):
            self._warn("The body volume changed with the new feature order.")
        data.update({"feature": moved, "previous_name": name, "changed": True})
        return self._result(
            f"'{moved}' now follows '{after_name}'.{self._effect_text(effects)}",
            data,
            effects=effects,
        )

    def _list_features(self, args: dict[str, Any]) -> dict[str, Any]:
        part = self._part()
        body_name = args.get("body_name")
        if body_name == "all":
            bodies = list(iter_items(part.Bodies))
            scope = "all bodies"
        elif body_name:
            bodies = [body_by_name(part, body_name)]
            scope = f"body '{body_name}'"
        else:
            bodies = [self.conn.get_active_part_body()]
            scope = f"the active body '{com_name(bodies[0])}'"
        include_parameters = bool(args.get("include_parameters", False))

        def flag(method: str, shape: Any) -> bool | None:
            try:
                return bool(getattr(part, method)(shape))
            except Exception:
                return None

        features = []
        for body in bodies:
            shapes = body.Shapes
            for i in range(1, shapes.Count + 1):
                shape = shapes.Item(i)
                entry: dict[str, Any] = {
                    "index": i,
                    "name": str(shape.Name),
                    "type": self._feature_type(shape),
                    "body": com_name(body),
                }
                inactive = flag("IsInactive", shape)
                if inactive is not None:
                    entry["active"] = not inactive
                up_to_date = flag("IsUpToDate", shape)
                if up_to_date is not None:
                    entry["up_to_date"] = up_to_date
                if include_parameters:
                    entry["parameters"] = [
                        {
                            "name": str(safe_get(p, "Name", "")).rsplit("\\", 1)[-1],
                            "value": safe_get(p, "Value"),
                        }
                        for p in self._feature_parameters(part, shape)
                    ]
                features.append(entry)
        in_work = safe_get(part, "InWorkObject")
        return self._result(
            f"{len(features)} feature(s) in {scope}.",
            {
                "features": features,
                "bodies": [com_name(b) for b in bodies],
                "in_work_object": None if in_work is None else com_name(in_work, "") or None,
            },
            modified=False,
        )

    @staticmethod
    def _feature_type(shape: Any) -> str:
        """Feature type for catia_list_features.

        The COM class name from type information first (locale-independent;
        type_name already resolves Hole on R428, see _is_hole). Live R428 and
        V5 smoke runs reported 'unknown' for every feature because shapes
        expose no string ``Type`` property (Hole.Type is the CatHoleType
        enum). Fallbacks: a string ``Type`` property, then the tree name
        without its ``.N`` suffix (locale-dependent), then 'unknown'.
        """
        name = type_name(shape)
        if name:
            return name
        try:
            value = shape.Type
            if isinstance(value, str) and value:
                return value
        except Exception:
            pass
        try:
            stem = str(shape.Name).rsplit(".", 1)[0].strip()
            if stem:
                return stem
        except Exception:
            pass
        return "unknown"
