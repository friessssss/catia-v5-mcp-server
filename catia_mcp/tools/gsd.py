"""Generative Shape Design (GSD) tools for CATIA V5 and CATIA 3DEXPERIENCE.

Wireframe and surface creation via Part.HybridShapeFactory:
points, lines, planes, 3D splines, circles, projections, intersections,
multi-sections surface (loft), sweep, extrude, revolve, fill, blend, offset,
join, split, trim, symmetry — plus ThickSurface/CloseSurface to turn
surfaces back into Part Design solids.

All GSD features live in a Geometrical Set (HybridBody). Elements are
addressed by their tree name; most creation tools accept an optional
'name' to rename the result so later tools can reference it.
All dimensions are in millimeters, angles in degrees. The
HybridShapeFactory API is the same on both platforms once the Part is
resolved.
"""

from __future__ import annotations

import math
from typing import Any

from catia_mcp import topology
from catia_mcp.automation import com_name, name_exists, safe_get
from catia_mcp.connection import CATIAConnection
from catia_mcp.errors import (
    CATIAToolError,
    InvalidArgument,
    ObjectNotFound,
    UnsupportedCapability,
    UpdateFailed,
)
from catia_mcp.measure import Measurer
from catia_mcp.references import find_element, iter_geosets
from catia_mcp.results import operation_result

_READ_ONLY = {
    "readOnlyHint": True,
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
_VECTOR = {
    "type": "array",
    "items": {"type": "number"},
    "minItems": 3,
    "maxItems": 3,
}
# A solid bridge whose volume change stays below this (absolute mm3, or
# fraction of the volume before) had no effect. Same thresholds as the pad
# check in Part Design; not field-calibrated.
_NO_EFFECT_MM3 = 1e-3
_NO_EFFECT_FRACTION = 1e-9

# Schema fragment: an element addressed by tree name, or [x, y, z] coordinates
# (coordinates create a new 3D point on the fly).
POINT_OR_NAME = {
    "oneOf": [
        {"type": "string", "description": "Name of an existing point element"},
        {
            "type": "array",
            "items": {"type": "number"},
            "minItems": 3,
            "maxItems": 3,
            "description": "[x, y, z] coordinates in mm (creates a new point)",
        },
    ],
}


class GSDTools:
    """Tools for Generative Shape Design (wireframe & surface), V5 and 3DEXPERIENCE."""

    DEFAULT_GEOSET = "GSD_Set"

    def __init__(self, connection: CATIAConnection) -> None:
        self.conn = connection
        self.measure = Measurer(connection)
        self._active_geoset_name: str | None = None
        # Part the remembered geometrical set belongs to (connection.part_key).
        self._active_geoset_part: str | None = None
        self._created_points = 0
        self._created_point_names: list[str] = []
        self._tool = "catia_gsd"

    def reset_session_state(self) -> None:
        """Forget per-session state after a CATIA reconnect: the remembered
        active geometrical set belongs to the previous session's document,
        and a sketch the sketcher held open is gone with that process."""
        self._active_geoset_name = None
        self._active_geoset_part = None
        self._created_points = 0
        self._created_point_names = []
        self.measure = Measurer(self.conn)
        self.conn.open_sketch = None

    # ────────────────────────────────────────────────────────────
    # Tool definitions
    # ────────────────────────────────────────────────────────────

    def get_tool_definitions(self) -> list[dict[str, Any]]:
        definitions = self._definitions() + self._new_definitions()
        for definition in definitions:
            # Truthful contract for the whole module: explicit hints, and no
            # undeclared argument is accepted.
            read_only = definition["name"] in (
                "catia_gsd_list_elements",
                "catia_gsd_set_active_geoset",
            )
            definition.setdefault("annotations", dict(_READ_ONLY if read_only else _CREATE))
            definition["inputSchema"].setdefault("additionalProperties", False)
        return definitions

    def _definitions(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "catia_gsd_create_geoset",
                "description": (
                    "Create a new Geometrical Set (HybridBody) in the active Part and "
                    "make it the active target for subsequent GSD elements."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "Name for the new geometrical set",
                            "default": "GSD_Set",
                        },
                    },
                },
            },
            {
                "name": "catia_gsd_set_active_geoset",
                "description": (
                    "Select which Geometrical Set receives subsequently created GSD "
                    "elements (server-side choice; the model is not changed). Without "
                    "it, elements go to the set named 'GSD_Set', created on first use; "
                    "an existing set is never picked implicitly."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "Name of an existing geometrical set",
                        },
                    },
                    "required": ["name"],
                },
            },
            {
                "name": "catia_gsd_list_elements",
                "description": (
                    "List all geometrical sets with their wireframe/surface elements and "
                    "sketches, plus sketches in solid bodies. Use this to find element "
                    "names for other GSD tools."
                ),
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "catia_gsd_point",
                "description": "Create a 3D point at (x, y, z). Coordinates in mm.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "x": {"type": "number", "description": "X coordinate (mm)"},
                        "y": {"type": "number", "description": "Y coordinate (mm)"},
                        "z": {"type": "number", "description": "Z coordinate (mm)"},
                        "name": {"type": "string", "description": "Optional name for the point"},
                    },
                    "required": ["x", "y", "z"],
                },
            },
            {
                "name": "catia_gsd_line",
                "description": (
                    "Create a 3D line between two points. Each point is an existing "
                    "element name or [x, y, z] coordinates."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "point1": POINT_OR_NAME,
                        "point2": POINT_OR_NAME,
                        "name": {"type": "string", "description": "Optional name for the line"},
                    },
                    "required": ["point1", "point2"],
                },
            },
            {
                "name": "catia_gsd_plane_offset",
                "description": (
                    "Create a plane offset from a reference plane. Reference is 'xy', 'yz', "
                    "'zx', or the name of an existing plane element."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "base_plane": {
                            "type": "string",
                            "description": "Reference plane: 'xy', 'yz', 'zx', or element name",
                        },
                        "offset": {"type": "number", "description": "Offset distance (mm)"},
                        "reverse": {
                            "type": "boolean",
                            "description": "Offset in the opposite direction",
                            "default": False,
                        },
                        "name": {"type": "string", "description": "Optional name for the plane"},
                    },
                    "required": ["base_plane", "offset"],
                },
            },
            {
                "name": "catia_gsd_plane_3points",
                "description": "Create a plane through three points (element names or [x,y,z]).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "point1": POINT_OR_NAME,
                        "point2": POINT_OR_NAME,
                        "point3": POINT_OR_NAME,
                        "name": {"type": "string", "description": "Optional name for the plane"},
                    },
                    "required": ["point1", "point2", "point3"],
                },
            },
            {
                "name": "catia_gsd_spline",
                "description": (
                    "Create a 3D spline through a list of points. Each point is an existing "
                    "element name or [x, y, z] coordinates in mm."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "points": {
                            "type": "array",
                            "items": POINT_OR_NAME,
                            "minItems": 2,
                            "description": "Points the spline passes through, in order",
                        },
                        "closed": {
                            "type": "boolean",
                            "description": "Close the spline into a loop",
                            "default": False,
                        },
                        "name": {"type": "string", "description": "Optional name for the spline"},
                    },
                    "required": ["points"],
                },
            },
            {
                "name": "catia_gsd_circle",
                "description": (
                    "Create a full 3D circle from a center point, a support plane, and a "
                    "radius. Useful as a section for multi-sections surfaces."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "center": POINT_OR_NAME,
                        "support_plane": {
                            "type": "string",
                            "description": "Support plane: 'xy', 'yz', 'zx', or element name",
                        },
                        "radius": {"type": "number", "description": "Radius (mm)"},
                        "name": {"type": "string", "description": "Optional name for the circle"},
                    },
                    "required": ["center", "support_plane", "radius"],
                },
            },
            {
                "name": "catia_gsd_project",
                "description": "Project a curve/point onto a support surface or plane.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "element": {
                            "type": "string",
                            "description": "Name of the element to project",
                        },
                        "support": {
                            "type": "string",
                            "description": "Projection support: 'xy', 'yz', 'zx', or element name",
                        },
                        "name": {"type": "string", "description": "Optional name for the result"},
                    },
                    "required": ["element", "support"],
                },
            },
            {
                "name": "catia_gsd_intersection",
                "description": "Create the intersection of two elements (e.g. surface ∩ plane).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "element1": {"type": "string", "description": "First element name"},
                        "element2": {
                            "type": "string",
                            "description": "Second element: 'xy', 'yz', 'zx', or element name",
                        },
                        "name": {"type": "string", "description": "Optional name for the result"},
                    },
                    "required": ["element1", "element2"],
                },
            },
            {
                "name": "catia_gsd_multi_section_surface",
                "description": (
                    "Create a Multi-sections Surface (loft) through 2+ section curves "
                    "(sketches, circles, splines...), optionally following guide curves. "
                    "Sections should be listed in order along the lofting direction."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "sections": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 2,
                            "description": "Section curve element names, in lofting order",
                        },
                        "guides": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": (
                                "Optional guide curve element names. Each guide MUST "
                                "geometrically intersect every section, or the surface fails."
                            ),
                        },
                        "orientations": {
                            "type": "array",
                            "items": {"type": "integer", "enum": [1, -1]},
                            "description": (
                                "Optional per-section orientation, same length/order as "
                                "sections. Set -1 for a section whose curve direction opposes "
                                "the others (otherwise the loft twists or fails). Default: all 1."
                            ),
                        },
                        "name": {"type": "string", "description": "Optional name for the surface"},
                    },
                    "required": ["sections"],
                },
            },
            {
                "name": "catia_gsd_sweep",
                "description": (
                    "Create a swept surface by sweeping a profile curve along a guide curve "
                    "(explicit sweep)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "profile": {"type": "string", "description": "Profile curve element name"},
                        "guide": {"type": "string", "description": "Guide curve element name"},
                        "name": {"type": "string", "description": "Optional name for the surface"},
                    },
                    "required": ["profile", "guide"],
                },
            },
            {
                "name": "catia_gsd_extrude",
                "description": (
                    "Extrude a profile (curve/sketch) into a surface along a direction "
                    "vector. limit1/limit2 are the extents on each side (mm)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "profile": {"type": "string", "description": "Profile element name"},
                        "direction": {
                            "type": "array",
                            "items": {"type": "number"},
                            "minItems": 3,
                            "maxItems": 3,
                            "description": "Extrusion direction vector [x, y, z]",
                        },
                        "limit1": {"type": "number", "description": "Length along direction (mm)"},
                        "limit2": {
                            "type": "number",
                            "description": "Length opposite to direction (mm)",
                            "default": 0,
                        },
                        "name": {"type": "string", "description": "Optional name for the surface"},
                    },
                    "required": ["profile", "direction", "limit1"],
                },
            },
            {
                "name": "catia_gsd_revolve",
                "description": (
                    "Revolve a profile curve around an axis line to create a surface of "
                    "revolution. Angles in degrees."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "profile": {"type": "string", "description": "Profile element name"},
                        "axis": {"type": "string", "description": "Axis line element name"},
                        "angle1": {
                            "type": "number",
                            "description": "First angle limit (degrees)",
                            "default": 360,
                        },
                        "angle2": {
                            "type": "number",
                            "description": "Second angle limit (degrees)",
                            "default": 0,
                        },
                        "name": {"type": "string", "description": "Optional name for the surface"},
                    },
                    "required": ["profile", "axis"],
                },
            },
            {
                "name": "catia_gsd_fill",
                "description": (
                    "Create a Fill surface bounded by a closed contour of curves "
                    "(one closed curve or several connected curves)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "boundaries": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 1,
                            "description": "Boundary curve element names, in contour order",
                        },
                        "name": {"type": "string", "description": "Optional name for the surface"},
                    },
                    "required": ["boundaries"],
                },
            },
            {
                "name": "catia_gsd_blend",
                "description": "Create a Blend surface connecting two curves.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "curve1": {"type": "string", "description": "First curve element name"},
                        "curve2": {"type": "string", "description": "Second curve element name"},
                        "name": {"type": "string", "description": "Optional name for the surface"},
                    },
                    "required": ["curve1", "curve2"],
                },
            },
            {
                "name": "catia_gsd_offset_surface",
                "description": "Create a surface offset from an existing surface.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "surface": {"type": "string", "description": "Surface element name"},
                        "offset": {"type": "number", "description": "Offset distance (mm)"},
                        "reverse": {
                            "type": "boolean",
                            "description": "Offset in the opposite direction",
                            "default": False,
                        },
                        "name": {"type": "string", "description": "Optional name for the surface"},
                    },
                    "required": ["surface", "offset"],
                },
            },
            {
                "name": "catia_gsd_join",
                "description": "Join (assemble) two or more curves or surfaces into one element.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "elements": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 2,
                            "description": "Element names to join",
                        },
                        "name": {"type": "string", "description": "Optional name for the result"},
                    },
                    "required": ["elements"],
                },
            },
            {
                "name": "catia_gsd_split",
                "description": (
                    "Split an element by a cutting element, keeping one side. "
                    "Use orientation to flip which side is kept."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "element": {"type": "string", "description": "Element to split"},
                        "cutter": {
                            "type": "string",
                            "description": "Cutting element: 'xy', 'yz', 'zx', or element name",
                        },
                        "reverse": {
                            "type": "boolean",
                            "description": "Keep the other side",
                            "default": False,
                        },
                        "name": {"type": "string", "description": "Optional name for the result"},
                    },
                    "required": ["element", "cutter"],
                },
            },
            {
                "name": "catia_gsd_trim",
                "description": (
                    "Mutually trim two elements, keeping one side of each. "
                    "Use reverse flags to flip which sides are kept."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "element1": {"type": "string", "description": "First element name"},
                        "element2": {"type": "string", "description": "Second element name"},
                        "reverse1": {
                            "type": "boolean",
                            "description": "Keep the other side of element1",
                            "default": False,
                        },
                        "reverse2": {
                            "type": "boolean",
                            "description": "Keep the other side of element2",
                            "default": False,
                        },
                        "name": {"type": "string", "description": "Optional name for the result"},
                    },
                    "required": ["element1", "element2"],
                },
            },
            {
                "name": "catia_gsd_symmetry",
                "description": "Mirror an element about a plane ('xy', 'yz', 'zx', or plane name).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "element": {"type": "string", "description": "Element to mirror"},
                        "plane": {
                            "type": "string",
                            "description": "Mirror plane: 'xy', 'yz', 'zx', or element name",
                        },
                        "name": {"type": "string", "description": "Optional name for the result"},
                    },
                    "required": ["element", "plane"],
                },
            },
            {
                "name": "catia_gsd_thick_surface",
                "description": (
                    "Turn a surface into a SOLID by adding thickness (Part Design "
                    "ThickSurface). The solid is created in the active body. The body "
                    "volume is measured before and after: a feature that changes "
                    "nothing is removed and reported as FEATURE_NO_EFFECT."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "surface": {"type": "string", "description": "Surface element name"},
                        "thickness1": {
                            "type": "number",
                            "description": "Thickness on the primary side (mm)",
                        },
                        "thickness2": {
                            "type": "number",
                            "description": "Thickness on the other side (mm)",
                            "default": 0,
                        },
                    },
                    "required": ["surface", "thickness1"],
                },
            },
            {
                "name": "catia_gsd_close_surface",
                "description": (
                    "Turn a closed (watertight) surface into a SOLID (Part Design "
                    "CloseSurface). The solid is created in the active body. The body "
                    "volume is measured before and after: a feature that changes "
                    "nothing is removed and reported as FEATURE_NO_EFFECT."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "surface": {"type": "string", "description": "Surface element name"},
                    },
                    "required": ["surface"],
                },
            },
            {
                "name": "catia_gsd_translate",
                "description": "Translate (copy) an element along a direction vector by a distance.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "element": {"type": "string", "description": "Element to translate"},
                        "direction": {
                            "type": "array",
                            "items": {"type": "number"},
                            "minItems": 3,
                            "maxItems": 3,
                            "description": "Direction vector [x, y, z]",
                        },
                        "distance": {"type": "number", "description": "Distance (mm)"},
                        "name": {"type": "string", "description": "Optional name for the result"},
                    },
                    "required": ["element", "direction", "distance"],
                },
            },
            {
                "name": "catia_gsd_rotate",
                "description": "Rotate (copy) an element around an axis line by an angle.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "element": {"type": "string", "description": "Element to rotate"},
                        "axis": {"type": "string", "description": "Axis line element name"},
                        "angle": {"type": "number", "description": "Angle (degrees)"},
                        "name": {"type": "string", "description": "Optional name for the result"},
                    },
                    "required": ["element", "axis", "angle"],
                },
            },
            {
                "name": "catia_gsd_point_on_curve",
                "description": (
                    "Create a point on a curve at a fraction of its length (0 = start, "
                    "1 = end)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "curve": {"type": "string", "description": "Curve element name"},
                        "ratio": {
                            "type": "number",
                            "minimum": 0,
                            "maximum": 1,
                            "description": "Position as a fraction of the curve length",
                        },
                        "reverse": {
                            "type": "boolean",
                            "description": "Measure from the other end",
                            "default": False,
                        },
                        "name": {"type": "string", "description": "Optional name for the point"},
                    },
                    "required": ["curve", "ratio"],
                },
            },
            {
                "name": "catia_gsd_extract",
                "description": (
                    "Extract a face or edge of the solid (a token from catia_list_faces / "
                    "catia_list_edges, or a legacy 'Face.N' / 'Edge.N') or a GSD element as "
                    "a new surface/curve element. A token listed before the solid changed "
                    "is refused with STALE_TOPOLOGY_TOKEN."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "element": {
                            "type": "string",
                            "description": "Face / edge token, 'Face.N', 'Edge.N' or element name",
                        },
                        "name": {"type": "string", "description": "Optional name for the result"},
                    },
                    "required": ["element"],
                },
            },
            {
                "name": "catia_gsd_shape_fillet",
                "description": (
                    "Create a bi-tangent shape fillet surface of constant radius between "
                    "two surfaces, trimming both supports. Use the reverse flags to pick "
                    "the fillet side on each surface."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "surface1": {"type": "string", "description": "First surface element name"},
                        "surface2": {"type": "string", "description": "Second surface element name"},
                        "radius": {"type": "number", "description": "Fillet radius (mm)"},
                        "reverse1": {"type": "boolean", "description": "Flip side on surface1", "default": False},
                        "reverse2": {"type": "boolean", "description": "Flip side on surface2", "default": False},
                        "trim": {
                            "type": "boolean",
                            "description": "Trim the supports and join them with the fillet (default true)",
                            "default": True,
                        },
                        "name": {"type": "string", "description": "Optional name for the result"},
                    },
                    "required": ["surface1", "surface2", "radius"],
                },
            },
        ]

    # ────────────────────────────────────────────────────────────
    # Dispatch
    # ────────────────────────────────────────────────────────────

    def execute(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self._created_points = 0
        self._created_point_names = []
        self._tool = tool_name
        try:
            return self._dispatch(tool_name, arguments)
        except CATIAToolError as error:
            # [x, y, z] point specs create points before later elements are
            # resolved; a lookup failure after that is not "unmodified".
            if self._created_points:
                error.modified = None
            raise

    def _dispatch(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        match tool_name:
            case "catia_gsd_create_geoset":
                return self._create_geoset(arguments)
            case "catia_gsd_set_active_geoset":
                return self._set_active_geoset(arguments)
            case "catia_gsd_list_elements":
                return self._list_elements()
            case "catia_gsd_point":
                return self._point(arguments)
            case "catia_gsd_line":
                return self._line(arguments)
            case "catia_gsd_plane_offset":
                return self._plane_offset(arguments)
            case "catia_gsd_plane_3points":
                return self._plane_3points(arguments)
            case "catia_gsd_spline":
                return self._spline(arguments)
            case "catia_gsd_circle":
                return self._circle(arguments)
            case "catia_gsd_project":
                return self._project(arguments)
            case "catia_gsd_intersection":
                return self._intersection(arguments)
            case "catia_gsd_multi_section_surface":
                return self._multi_section_surface(arguments)
            case "catia_gsd_sweep":
                return self._sweep(arguments)
            case "catia_gsd_extrude":
                return self._extrude(arguments)
            case "catia_gsd_revolve":
                return self._revolve(arguments)
            case "catia_gsd_fill":
                return self._fill(arguments)
            case "catia_gsd_blend":
                return self._blend(arguments)
            case "catia_gsd_offset_surface":
                return self._offset_surface(arguments)
            case "catia_gsd_join":
                return self._join(arguments)
            case "catia_gsd_split":
                return self._split(arguments)
            case "catia_gsd_trim":
                return self._trim(arguments)
            case "catia_gsd_symmetry":
                return self._symmetry(arguments)
            case "catia_gsd_thick_surface":
                return self._thick_surface(arguments)
            case "catia_gsd_close_surface":
                return self._close_surface(arguments)
            case "catia_gsd_translate":
                return self._translate(arguments)
            case "catia_gsd_rotate":
                return self._rotate(arguments)
            case "catia_gsd_point_on_curve":
                return self._point_on_curve(arguments)
            case "catia_gsd_extract":
                return self._extract(arguments)
            case "catia_gsd_shape_fillet":
                return self._shape_fillet(arguments)
            case "catia_gsd_plane_point_normal":
                return self._plane_point_normal(arguments)
            case "catia_gsd_plane_angle":
                return self._plane_angle(arguments)
            case "catia_gsd_line_point_direction":
                return self._line_point_direction(arguments)
            case "catia_gsd_offset_curve":
                return self._offset_curve(arguments)
            case "catia_gsd_boundary":
                return self._boundary(arguments)
            case "catia_gsd_extrapolate":
                return self._extrapolate(arguments)
            case _:
                raise ValueError(f"Unknown GSD tool: {tool_name}")

    # ────────────────────────────────────────────────────────────
    # Helpers: geoset management and element resolution
    # ────────────────────────────────────────────────────────────

    def _factory(self) -> Any:
        return self.conn.get_active_part().HybridShapeFactory

    def _iter_geosets(self, hybrid_bodies: Any):
        """Yield all geometrical sets, including nested ones."""
        return iter_geosets(hybrid_bodies)

    def _need(self, member: str) -> Any:
        """The HybridShapeFactory, after checking it exposes `member`.
        Called before anything is created, so an unsupported capability
        leaves the model untouched."""
        factory = self._factory()
        if not name_exists(factory, member):
            raise UnsupportedCapability(
                f"HybridShapeFactory.{member} is not available in this CATIA session "
                f"(release or licence); {self._tool} is not supported here."
            )
        return factory

    def _ok(
        self,
        message: str,
        data: dict[str, Any],
        *,
        modified: bool | None,
        warnings: list[str] | None = None,
    ) -> dict[str, Any]:
        if self._created_point_names:
            data = {**data, "helper_points": list(self._created_point_names)}
        return operation_result(
            tool=self._tool, ok=True, code="OK", message=message, data=data,
            modified=modified, warnings=warnings,
        )

    def _part_key(self, part: Any) -> str | None:
        try:
            return self.conn.part_key(part)
        except Exception:
            return None

    def _get_geoset(self) -> Any:
        """The geometrical set that receives new elements: the one chosen
        with catia_gsd_create_geoset / catia_gsd_set_active_geoset for this
        part, else the set named DEFAULT_GEOSET, created when absent.

        An arbitrary existing set (HybridBodies.Item(1)) is never used: it
        may be another tool's construction set or the user's own."""
        part = self.conn.get_active_part()
        hbs = part.HybridBodies
        key = self._part_key(part)

        if self._active_geoset_name and self._active_geoset_part in (None, key):
            for hb in self._iter_geosets(hbs):
                if hb.Name == self._active_geoset_name:
                    return hb
        # Nothing remembered for this part (another document, or the set
        # was deleted): fall through to the default set.
        self._active_geoset_name = None

        for hb in self._iter_geosets(hbs):
            if hb.Name == self.DEFAULT_GEOSET:
                self._active_geoset_name, self._active_geoset_part = hb.Name, key
                return hb

        # HybridBodies.Add makes the new set the in-work object; put the
        # previous one back so the default set never becomes it implicitly.
        previous = safe_get(part, "InWorkObject")
        hb = hbs.Add()
        hb.Name = self.DEFAULT_GEOSET
        self._restore_in_work(part, previous)
        self._active_geoset_name, self._active_geoset_part = hb.Name, key
        return hb

    def _find_element(self, name: str) -> Any:
        """Find a wireframe/surface element or sketch by its tree name.

        Search order: origin planes (xy/yz/zx aliases), hybrid shapes and
        sketches in all geometrical sets (nested included), then sketches
        in solid bodies.
        """
        if not isinstance(name, str) or not name.strip():
            raise InvalidArgument("An element name is required.")
        return find_element(self.conn.get_active_part(), name)

    def _ref(self, name: str) -> Any:
        """Reference to a named element, or to the face / edge / vertex a
        topology token (catia_list_faces / catia_list_edges) names. A stale
        token is refused with STALE_TOPOLOGY_TOKEN before anything is built."""
        part = self.conn.get_active_part()
        if topology.is_token(name):
            return topology.resolve(self.conn, part, name).ref
        return part.CreateReferenceFromObject(self._find_element(name))

    def _point_ref(self, spec: Any) -> Any:
        """Resolve a point spec (element name or [x, y, z]) to a Reference.

        Coordinates create a new point feature in the active geoset.
        """
        if isinstance(spec, str):
            return self._ref(spec)
        if (
            isinstance(spec, (list, tuple))
            and len(spec) == 3
            and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in spec)
        ):
            part = self.conn.get_active_part()
            point = self._factory().AddNewPointCoord(spec[0], spec[1], spec[2])
            self._created_points = getattr(self, "_created_points", 0) + 1
            self._get_geoset().AppendHybridShape(point)
            part.UpdateObject(point)
            self._created_point_names.append(com_name(point, "point"))
            return part.CreateReferenceFromObject(point)
        raise InvalidArgument(f"Invalid point spec: {spec!r}. Use an element name or [x, y, z].")

    def _remove(self, feature: Any) -> bool:
        """Delete a feature through the selection. True when CATIA accepted
        the delete."""
        selection = None
        try:
            selection = self.conn.hso
            selection.Clear()
            selection.Add(feature)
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

    def _safe_update(self, feature: Any) -> None:
        """Update a feature; if CATIA rejects it, delete the broken feature so
        failed attempts don't linger in the tree, then raise
        UPDATE_FAILED saying whether the delete worked."""
        part = self.conn.get_active_part()
        try:
            part.UpdateObject(feature)
        except Exception as e:
            name = com_name(feature, "feature")
            if self._remove(feature):
                outcome = "The broken feature was removed from the tree."
            else:
                outcome = (
                    f"The broken feature could NOT be removed from the tree: delete "
                    f"'{name}' in CATIA before retrying."
                )
            raise UpdateFailed(
                f"CATIA rejected '{name}' (update failed): {e}. {outcome}", modified=None
            ) from e

    def _restore_in_work(self, part: Any, previous: Any) -> None:
        """Put the in-work object back where it was before a GSD element was
        built. Leaving it on a hybrid shape makes later solid features fail
        with E_FAIL (field-verified on V5-6R2020)."""
        target = previous
        if target is None:
            try:
                target = self.conn.get_active_part_body()
            except Exception:
                return
        try:
            part.InWorkObject = target
        except Exception:
            pass

    def _finish(
        self,
        shape: Any,
        name: str | None,
        message: str,
        warnings: list[str] | None = None,
        **data: Any,
    ) -> dict[str, Any]:
        """Append a hybrid shape to the active geoset, rename, update, refresh.

        The shape is made the in-work object for its update (the recipe the
        live GSD smoke script runs), then the previous in-work object is
        restored whether the update succeeded or not."""
        part = self.conn.get_active_part()
        previous = safe_get(part, "InWorkObject")
        geoset = self._get_geoset()
        geoset.AppendHybridShape(shape)
        if name:
            shape.Name = name
        try:
            try:
                part.InWorkObject = shape
            except Exception:
                pass
            self._safe_update(shape)
        finally:
            self._restore_in_work(part, previous)
        self.conn.refresh_display()
        element = com_name(shape, name or "element")
        geoset_name = com_name(geoset, self.DEFAULT_GEOSET)
        return self._ok(
            f"{message} Element: '{element}' in geometrical set '{geoset_name}'",
            {"element": element, "geoset": geoset_name, **data},
            modified=True,
            warnings=warnings or None,
        )

    @staticmethod
    def _positive(args: dict[str, Any], key: str) -> float:
        value = args[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
            raise InvalidArgument(f"'{key}' must be a positive number, got {value!r}.")
        return float(value)

    @staticmethod
    def _vector(args: dict[str, Any], key: str) -> list[float]:
        value = args[key]
        if (
            not isinstance(value, (list, tuple))
            or len(value) != 3
            or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in value)
        ):
            raise InvalidArgument(f"'{key}' must be a vector [x, y, z].")
        vector = [float(v) for v in value]
        if not all(math.isfinite(v) for v in vector) or not any(vector):
            raise InvalidArgument(f"'{key}' must be a finite, non-null vector.")
        return vector

    # ────────────────────────────────────────────────────────────
    # Geoset management
    # ────────────────────────────────────────────────────────────

    def _create_geoset(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        part = self.conn.get_active_part()
        name = args.get("name", self.DEFAULT_GEOSET)
        if not isinstance(name, str) or not name.strip():
            raise InvalidArgument("A geometrical set name is required.")

        previous = safe_get(part, "InWorkObject")
        hb = part.HybridBodies.Add()
        hb.Name = name
        self._active_geoset_name = hb.Name
        self._active_geoset_part = self._part_key(part)
        warnings: list[str] = []
        try:
            part.Update()
        except Exception as e:
            warnings.append(f"The part did not update after creating the set: {e}")
        # HybridBodies.Add makes the new set the in-work object; solid
        # features need a body there.
        self._restore_in_work(part, previous)
        created = com_name(hb, name)
        if created != name:
            warnings.append(f"CATIA named the set '{created}' instead of '{name}'.")
        return self._ok(
            f"Geometrical set '{created}' created and set as active.",
            {"geoset": created, "active_geoset": created},
            modified=True,
            warnings=warnings,
        )

    def _set_active_geoset(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        part = self.conn.get_active_part()
        name = args["name"]

        for hb in self._iter_geosets(part.HybridBodies):
            if hb.Name == name:
                self._active_geoset_name = name
                self._active_geoset_part = self._part_key(part)
                return self._ok(
                    f"Active geometrical set: '{name}'", {"active_geoset": name}, modified=False
                )

        available = [hb.Name for hb in self._iter_geosets(part.HybridBodies)]
        raise ObjectNotFound(
            f"Geometrical set '{name}' not found. Available: {available or 'none'}"
        )

    def _list_elements(self) -> dict[str, Any]:
        self.conn.ensure_connected()
        part = self.conn.get_active_part()

        active = self._active_geoset_name
        if active and self._active_geoset_part not in (None, self._part_key(part)):
            active = None  # remembered for another part
        result: dict[str, Any] = {
            "active_geoset": active,
            "default_geoset": self.DEFAULT_GEOSET,
            "geometrical_sets": [],
            "body_sketches": [],
        }
        in_work = safe_get(part, "InWorkObject")
        if in_work is not None:
            result["in_work_object"] = com_name(in_work, "?")

        for hb in self._iter_geosets(part.HybridBodies):
            shapes = []
            try:
                hs = hb.HybridShapes
                for i in range(1, hs.Count + 1):
                    shapes.append(hs.Item(i).Name)
            except Exception:
                pass
            sketches = []
            try:
                sk = hb.HybridSketches
                for i in range(1, sk.Count + 1):
                    sketches.append(sk.Item(i).Name)
            except Exception:
                pass
            result["geometrical_sets"].append(
                {"name": hb.Name, "elements": shapes, "sketches": sketches}
            )

        bodies = part.Bodies
        for i in range(1, bodies.Count + 1):
            body = bodies.Item(i)
            try:
                for j in range(1, body.Sketches.Count + 1):
                    result["body_sketches"].append(
                        {"body": body.Name, "sketch": body.Sketches.Item(j).Name}
                    )
            except Exception:
                pass

        elements = sum(
            len(g["elements"]) + len(g["sketches"]) for g in result["geometrical_sets"]
        )
        return self._ok(
            f"{len(result['geometrical_sets'])} geometrical set(s), {elements} element(s), "
            f"{len(result['body_sketches'])} body sketch(es)",
            result,
            modified=False,
        )

    # ────────────────────────────────────────────────────────────
    # Wireframe
    # ────────────────────────────────────────────────────────────

    def _point(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        x, y, z = args["x"], args["y"], args["z"]
        point = self._factory().AddNewPointCoord(x, y, z)
        return self._finish(point, args.get("name"), f"3D point created at ({x}, {y}, {z}) mm.")

    def _line(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        ref1 = self._point_ref(args["point1"])
        ref2 = self._point_ref(args["point2"])
        line = self._factory().AddNewLinePtPt(ref1, ref2)
        return self._finish(line, args.get("name"), "3D line created between two points.")

    def _plane_offset(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        base_ref = self._ref(args["base_plane"])
        offset = args["offset"]
        reverse = args.get("reverse", False)
        plane = self._factory().AddNewPlaneOffset(base_ref, offset, reverse)
        return self._finish(
            plane, args.get("name"),
            f"Offset plane created: {offset} mm from '{args['base_plane']}'"
            f"{' (reversed)' if reverse else ''}.",
        )

    def _plane_3points(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        ref1 = self._point_ref(args["point1"])
        ref2 = self._point_ref(args["point2"])
        ref3 = self._point_ref(args["point3"])
        plane = self._factory().AddNewPlane3Points(ref1, ref2, ref3)
        return self._finish(plane, args.get("name"), "Plane created through 3 points.")

    def _spline(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        points = args["points"]
        closed = args.get("closed", False)
        if len(points) < 2:
            raise InvalidArgument("A spline needs at least 2 points.")

        refs = [self._point_ref(p) for p in points]
        spline = self._factory().AddNewSpline()
        for ref in refs:
            spline.AddPoint(ref)
        if closed:
            spline.SetClosing(1)

        return self._finish(
            spline, args.get("name"),
            f"3D spline created through {len(points)} points{' (closed)' if closed else ''}.",
        )

    def _circle(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        radius = self._positive(args, "radius")
        center_ref = self._point_ref(args["center"])
        support_ref = self._ref(args["support_plane"])

        # AddNewCircleCtrRad(center, support, geodesic, radius); limitation 1 = whole circle
        circle = self._factory().AddNewCircleCtrRad(center_ref, support_ref, False, radius)
        circle.SetLimitation(1)

        return self._finish(
            circle, args.get("name"),
            f"3D circle created: radius {radius} mm on '{args['support_plane']}'.",
        )

    def _project(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        elem_ref = self._ref(args["element"])
        support_ref = self._ref(args["support"])
        projection = self._factory().AddNewProject(elem_ref, support_ref)
        return self._finish(
            projection, args.get("name"),
            f"Projection of '{args['element']}' onto '{args['support']}' created.",
        )

    def _intersection(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        ref1 = self._ref(args["element1"])
        ref2 = self._ref(args["element2"])
        inter = self._factory().AddNewIntersection(ref1, ref2)
        return self._finish(
            inter, args.get("name"),
            f"Intersection of '{args['element1']}' and '{args['element2']}' created.",
        )

    # ────────────────────────────────────────────────────────────
    # Surfaces
    # ────────────────────────────────────────────────────────────

    def _multi_section_surface(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        sections = args["sections"]
        guides = args.get("guides", [])
        orientations = args.get("orientations") or [1] * len(sections)
        if len(orientations) != len(sections):
            raise InvalidArgument(
                f"'orientations' has {len(orientations)} entries but there are "
                f"{len(sections)} sections — lengths must match."
            )
        if len(sections) < 2:
            raise InvalidArgument("A multi-sections surface needs at least 2 sections.")

        loft = self._factory().AddNewLoft()
        for section_name, orientation in zip(sections, orientations):
            ref = self._ref(section_name)
            # (section, orientation, closing point). Nothing/None = automatic.
            try:
                loft.AddSectionToLoft(ref, orientation, None)
            except Exception:
                loft.AddSectionToLoft(ref, orientation)
        for guide_name in guides:
            loft.AddGuide(self._ref(guide_name))

        guides_msg = f" with {len(guides)} guide(s)" if guides else ""
        try:
            return self._finish(
                loft, args.get("name"),
                f"Multi-sections surface created through {len(sections)} sections{guides_msg}.",
            )
        except CATIAToolError as e:
            if e.code != "UPDATE_FAILED":
                raise
            raise CATIAToolError(
                f"{e} Common causes: a guide that does not intersect every section "
                f"(check with measurements), or a section whose curve direction "
                f"opposes the others (flip it with orientations=-1).",
                code=e.code,
                modified=e.modified,
            ) from e

    def _sweep(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        profile_ref = self._ref(args["profile"])
        guide_ref = self._ref(args["guide"])
        sweep = self._factory().AddNewSweepExplicit(profile_ref, guide_ref)
        return self._finish(
            sweep, args.get("name"),
            f"Swept surface created: profile '{args['profile']}' along guide '{args['guide']}'.",
        )

    def _extrude(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        factory = self._factory()
        dx, dy, dz = self._vector(args, "direction")
        profile_ref = self._ref(args["profile"])
        limit1 = args["limit1"]
        limit2 = args.get("limit2", 0)

        direction = factory.AddNewDirectionByCoord(dx, dy, dz)
        extrude = factory.AddNewExtrude(profile_ref, limit1, limit2, direction)
        return self._finish(
            extrude, args.get("name"),
            f"Extruded surface created: {limit1} mm along [{dx}, {dy}, {dz}].",
        )

    def _revolve(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        profile_ref = self._ref(args["profile"])
        axis_ref = self._ref(args["axis"])
        angle1 = args.get("angle1", 360)
        angle2 = args.get("angle2", 0)
        revol = self._factory().AddNewRevol(profile_ref, angle1, angle2, axis_ref)
        return self._finish(
            revol, args.get("name"),
            f"Revolution surface created: {angle1}° around '{args['axis']}'.",
        )

    def _fill(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        boundaries = args["boundaries"]
        if not boundaries:
            raise InvalidArgument("A fill needs at least 1 boundary curve.")
        boundary_refs = [self._ref(boundary_name) for boundary_name in boundaries]
        fill = self._factory().AddNewFill()
        for boundary_ref in boundary_refs:
            fill.AddBound(boundary_ref)
        return self._finish(
            fill, args.get("name"),
            f"Fill surface created from {len(boundaries)} boundary curve(s).",
        )

    def _blend(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        blend = self._factory().AddNewBlend()
        blend.SetCurve(1, self._ref(args["curve1"]))
        blend.SetCurve(2, self._ref(args["curve2"]))
        return self._finish(
            blend, args.get("name"),
            f"Blend surface created between '{args['curve1']}' and '{args['curve2']}'.",
        )

    def _offset_surface(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        surface_ref = self._ref(args["surface"])
        offset = args["offset"]
        reverse = args.get("reverse", False)
        # AddNewOffset(surface, value, orientation, repetition)
        offset_surf = self._factory().AddNewOffset(surface_ref, offset, reverse, 0)
        return self._finish(
            offset_surf, args.get("name"),
            f"Offset surface created: {offset} mm from '{args['surface']}'.",
        )

    # ────────────────────────────────────────────────────────────
    # Operations
    # ────────────────────────────────────────────────────────────

    def _join(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        elements = args["elements"]
        if len(elements) < 2:
            raise InvalidArgument("A join needs at least 2 elements.")
        refs = [self._ref(name) for name in elements]

        join = self._factory().AddNewJoin(refs[0], refs[1])
        for ref in refs[2:]:
            join.AddElement(ref)

        return self._finish(join, args.get("name"), f"Join created from {len(elements)} elements.")

    def _split(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        elem_ref = self._ref(args["element"])
        cutter_ref = self._ref(args["cutter"])
        orientation = -1 if args.get("reverse", False) else 1
        split = self._factory().AddNewHybridSplit(elem_ref, cutter_ref, orientation)
        return self._finish(
            split, args.get("name"),
            f"Split of '{args['element']}' by '{args['cutter']}' created.",
        )

    def _trim(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        ref1 = self._ref(args["element1"])
        ref2 = self._ref(args["element2"])
        orient1 = -1 if args.get("reverse1", False) else 1
        orient2 = -1 if args.get("reverse2", False) else 1
        trim = self._factory().AddNewHybridTrim(ref1, orient1, ref2, orient2)
        return self._finish(
            trim, args.get("name"),
            f"Trim of '{args['element1']}' with '{args['element2']}' created.",
        )

    def _symmetry(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        elem_ref = self._ref(args["element"])
        plane_ref = self._ref(args["plane"])
        symmetry = self._factory().AddNewSymmetry(elem_ref, plane_ref)
        return self._finish(
            symmetry, args.get("name"),
            f"Symmetry of '{args['element']}' about '{args['plane']}' created.",
        )

    # ────────────────────────────────────────────────────────────
    # Surface → solid bridges (Part Design features on GSD surfaces)
    # ────────────────────────────────────────────────────────────

    def _solid_bridge(self, label: str, surface: str, build: Any) -> dict[str, Any]:
        """Build a Part Design feature on a GSD surface in the active body
        and judge its effect by the body volume before and after."""
        part = self.conn.get_active_part()
        body = self.conn.get_active_part_body()
        surface_ref = self._ref(surface)
        before = self.measure.body_volume_mm3(part, body) if body.Shapes.Count else 0.0

        part.InWorkObject = body
        feature = build(part, surface_ref)
        self._safe_update(feature)
        self.conn.refresh_display()
        name = com_name(feature, label)
        data: dict[str, Any] = {
            "feature": name,
            "body": com_name(body, "body"),
            "surface": surface,
            "volume_before_mm3": None if before is None else round(before, 4),
        }
        after = self.measure.body_volume_mm3(part, body)
        warnings: list[str] = []
        if before is None or after is None:
            data["volume_after_mm3"] = None if after is None else round(after, 4)
            warnings.append(
                "The body volume could not be measured; the geometry effect of "
                f"'{name}' is not verified."
            )
            return self._ok(
                f"{label} solid created from '{surface}'. Feature: '{name}' (effect not verified)",
                data, modified=True, warnings=warnings,
            )
        delta = after - before
        data.update({"volume_after_mm3": round(after, 4), "volume_delta_mm3": round(delta, 4)})
        if abs(delta) <= max(_NO_EFFECT_MM3, _NO_EFFECT_FRACTION * before):
            removed = self._remove(feature)
            raise CATIAToolError(
                f"{label} '{name}' updated but did not change the body volume "
                f"({before:.1f} -> {after:.1f} mm3): the surface is probably not closed, "
                "or the solid lies inside existing material. "
                + (
                    "The feature was removed again."
                    if removed
                    else f"Delete it with catia_delete_feature (feature_name='{name}')."
                ),
                code="FEATURE_NO_EFFECT",
                modified=None,
            )
        return self._ok(
            f"{label} solid created from '{surface}'. Feature: '{name}' "
            f"({delta:+.1f} mm3: {before:.1f} -> {after:.1f})",
            data,
            modified=True,
        )

    def _thick_surface(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        thickness1 = args["thickness1"]
        thickness2 = args.get("thickness2", 0)
        if not (thickness1 or thickness2):
            raise InvalidArgument("thickness1 and thickness2 cannot both be 0.")
        # AddNewThickSurface(surface, isymmetric, top offset, bottom offset)
        result = self._solid_bridge(
            "ThickSurface",
            args["surface"],
            lambda part, ref: part.ShapeFactory.AddNewThickSurface(ref, 0, thickness1, thickness2),
        )
        result["data"].update({"thickness1_mm": thickness1, "thickness2_mm": thickness2})
        return result

    def _close_surface(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        return self._solid_bridge(
            "CloseSurface",
            args["surface"],
            lambda part, ref: part.ShapeFactory.AddNewCloseSurface(ref),
        )

    # ────────────────────────────────────────────────────────────
    # Transformations and extra wireframe/surface operations
    # ────────────────────────────────────────────────────────────

    def _translate(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        factory = self._factory()
        dx, dy, dz = self._vector(args, "direction")
        elem_ref = self._ref(args["element"])
        distance = args["distance"]
        direction = factory.AddNewDirectionByCoord(dx, dy, dz)
        translate = factory.AddNewTranslate(elem_ref, direction, distance)
        return self._finish(
            translate, args.get("name"),
            f"Translation of '{args['element']}' by {distance} mm along [{dx}, {dy}, {dz}] created.",
        )

    def _rotate(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        elem_ref = self._ref(args["element"])
        axis_ref = self._ref(args["axis"])
        angle = args["angle"]
        rotate = self._factory().AddNewRotate(elem_ref, axis_ref, angle)
        return self._finish(
            rotate, args.get("name"),
            f"Rotation of '{args['element']}' by {angle} deg around '{args['axis']}' created.",
        )

    def _point_on_curve(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        ratio = float(args["ratio"])
        if not 0.0 <= ratio <= 1.0:
            raise InvalidArgument(f"'ratio' must be between 0 and 1, got {ratio}.")
        curve_ref = self._ref(args["curve"])
        reverse = bool(args.get("reverse", False))
        # AddNewPointOnCurveFromPercent(curve, ratio of the length, orientation)
        point = self._factory().AddNewPointOnCurveFromPercent(curve_ref, ratio, reverse)
        return self._finish(
            point, args.get("name"),
            f"Point created on '{args['curve']}' at {ratio:.0%} of its length"
            f"{' (from the end)' if reverse else ''}.",
        )

    def _extract(self, args: dict[str, Any]) -> dict[str, Any]:
        from catia_mcp.references import topology_match

        self.conn.ensure_connected()
        element = args["element"]
        warnings: list[str] = []
        if topology.is_token(element) or topology_match(element):
            # Tokens and indexed names ('Face.3') go through the same
            # resolver: a stale one is refused before anything is built and
            # a never-listed index is reported as a warning.
            resolved = topology.resolve(self.conn, self.conn.get_active_part(), element)
            ref = resolved.ref
            warnings = list(getattr(resolved, "warnings", None) or [])
        else:
            ref = self._ref(element)
        extract = self._factory().AddNewExtract(ref)
        return self._finish(
            extract, args.get("name"), f"Extract of '{element}' created.", warnings=warnings
        )

    def _shape_fillet(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        radius = self._positive(args, "radius")
        ref1 = self._ref(args["surface1"])
        ref2 = self._ref(args["surface2"])
        orient1 = -1 if args.get("reverse1", False) else 1
        orient2 = -1 if args.get("reverse2", False) else 1
        trim = 1 if args.get("trim", True) else 0
        # AddNewFilletBiTangent(element1, element2, radius, orientation1,
        #     orientation2, supports trim mode, ribbon relimitation mode)
        fillet = self._factory().AddNewFilletBiTangent(
            ref1, ref2, radius, orient1, orient2, trim, 0
        )
        return self._finish(
            fillet, args.get("name"),
            f"Shape fillet R{radius} mm between '{args['surface1']}' and '{args['surface2']}' created.",
        )

    # ────────────────────────────────────────────────────────────
    # Construction basics added in 0.4.0. Each checks that the factory
    # exposes the method before creating anything (UNSUPPORTED_CAPABILITY
    # otherwise). The call sequences follow the V5 automation reference and
    # are UNVERIFIED live on both platforms.
    # ────────────────────────────────────────────────────────────

    def _new_definitions(self) -> list[dict[str, Any]]:
        name = {"type": "string", "description": "Optional name for the result"}
        return [
            {
                "name": "catia_gsd_plane_point_normal",
                "description": (
                    "Create a plane through a point, normal to a direction vector. "
                    "Built as a helper line from the point along the normal plus a "
                    "plane normal to that line at the point, so the plane passes "
                    "through the point by construction; the helper line (and the "
                    "point, when given as coordinates) stay in the geometrical set "
                    "and are named in data. UNSUPPORTED_CAPABILITY when the session's "
                    "HybridShapeFactory lacks AddNewLinePtDir / AddNewPlaneNormal."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "point": POINT_OR_NAME,
                        "normal": {**_VECTOR, "description": "Plane normal [x, y, z] (any length)"},
                        "name": name,
                    },
                    "required": ["point", "normal"],
                    "additionalProperties": False,
                },
                "annotations": dict(_CREATE),
            },
            {
                "name": "catia_gsd_plane_angle",
                "description": (
                    "Create a plane at an angle to a reference plane, rotated about an "
                    "axis line lying in it (angle 90 = normal to the reference plane). "
                    "UNSUPPORTED_CAPABILITY when AddNewPlaneAngle is not exposed."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "base_plane": {
                            "type": "string",
                            "description": "Reference plane: 'xy', 'yz', 'zx', or element name",
                        },
                        "axis": {"type": "string", "description": "Rotation axis: line element name"},
                        "angle": {"type": "number", "description": "Angle from the reference plane (degrees)"},
                        "reverse": {
                            "type": "boolean",
                            "default": False,
                            "description": "Rotate the other way",
                        },
                        "name": name,
                    },
                    "required": ["base_plane", "axis", "angle"],
                    "additionalProperties": False,
                },
                "annotations": dict(_CREATE),
            },
            {
                "name": "catia_gsd_line_point_direction",
                "description": (
                    "Create a line (or axis) from a point along a direction: a vector "
                    "[x, y, z], or the name of a line (its direction) or plane (its "
                    "normal). It runs from start_offset to length along the direction, "
                    "measured from the point (mm). UNSUPPORTED_CAPABILITY when "
                    "AddNewLinePtDir is not exposed."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "point": POINT_OR_NAME,
                        "direction": {
                            "oneOf": [
                                {**_VECTOR, "description": "Direction vector [x, y, z]"},
                                {"type": "string", "description": "Line or plane element name ('xy', 'yz', 'zx' allowed)"},
                            ],
                        },
                        "length": {"type": "number", "description": "End offset from the point (mm)"},
                        "start_offset": {
                            "type": "number",
                            "default": 0,
                            "description": "Start offset from the point (mm); negative extends behind it",
                        },
                        "reverse": {
                            "type": "boolean",
                            "default": False,
                            "description": "Run against the direction",
                        },
                        "name": name,
                    },
                    "required": ["point", "direction", "length"],
                    "additionalProperties": False,
                },
                "annotations": dict(_CREATE),
            },
            {
                "name": "catia_gsd_offset_curve",
                "description": (
                    "Create a curve parallel to a curve on its support (plane or "
                    "surface) at a distance (GSD Parallel Curve). 'reverse' offsets to "
                    "the other side. UNSUPPORTED_CAPABILITY when AddNewCurvePar is not "
                    "exposed."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "curve": {"type": "string", "description": "Curve element name"},
                        "support": {
                            "type": "string",
                            "description": "Support the curve lies on: 'xy', 'yz', 'zx', or element name",
                        },
                        "offset": {"type": "number", "exclusiveMinimum": 0, "description": "Offset distance (mm)"},
                        "reverse": {"type": "boolean", "default": False, "description": "Offset to the other side"},
                        "geodesic": {
                            "type": "boolean",
                            "default": False,
                            "description": "Measure the distance along the support (geodesic) instead of Euclidean",
                        },
                        "name": name,
                    },
                    "required": ["curve", "support", "offset"],
                    "additionalProperties": False,
                },
                "annotations": dict(_CREATE),
            },
            {
                "name": "catia_gsd_boundary",
                "description": (
                    "Create the boundary curve(s) of a surface (all its free edges). "
                    "UNSUPPORTED_CAPABILITY when AddNewBoundaryOfSurface is not exposed."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "surface": {"type": "string", "description": "Surface element name"},
                        "name": name,
                    },
                    "required": ["surface"],
                    "additionalProperties": False,
                },
                "annotations": dict(_CREATE),
            },
            {
                "name": "catia_gsd_extrapolate",
                "description": (
                    "Extrapolate a surface from one of its boundary curves, or a curve "
                    "from one of its end points, by a length (tangent continuity). "
                    "UNSUPPORTED_CAPABILITY when AddNewExtrapolLength is not exposed."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "element": {"type": "string", "description": "Surface or curve to extrapolate"},
                        "boundary": {
                            "type": "string",
                            "description": (
                                "Where to extrapolate from: a boundary curve of the surface "
                                "(e.g. from catia_gsd_boundary) or an end point of the curve"
                            ),
                        },
                        "length": {"type": "number", "exclusiveMinimum": 0, "description": "Extrapolation length (mm)"},
                        "name": name,
                    },
                    "required": ["element", "boundary", "length"],
                    "additionalProperties": False,
                },
                "annotations": dict(_CREATE),
            },
        ]

    def _direction(self, factory: Any, spec: Any, key: str = "direction") -> Any:
        """A HybridShapeDirection from a vector or from a line / plane name."""
        if isinstance(spec, str):
            return factory.AddNewDirection(self._ref(spec))
        x, y, z = self._vector({key: spec}, key)
        return factory.AddNewDirectionByCoord(x, y, z)

    def _plane_point_normal(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        normal = self._vector(args, "normal")
        factory = self._need("AddNewLinePtDir")
        self._need("AddNewPlaneNormal")
        part = self.conn.get_active_part()
        point_ref = self._point_ref(args["point"])
        direction = factory.AddNewDirectionByCoord(*normal)
        # AddNewLinePtDir(point, direction, begin offset, end offset, orientation)
        line = factory.AddNewLinePtDir(point_ref, direction, 0, 10, False)
        geoset = self._get_geoset()
        geoset.AppendHybridShape(line)
        if args.get("name"):
            try:
                line.Name = f"{args['name']}_normal"
            except Exception:
                pass
        self._safe_update(line)
        # AddNewPlaneNormal(curve, point): normal to the curve at the point.
        plane = factory.AddNewPlaneNormal(part.CreateReferenceFromObject(line), point_ref)
        return self._finish(
            plane, args.get("name"),
            f"Plane created through the point, normal to [{normal[0]:g}, {normal[1]:g}, {normal[2]:g}].",
            helper_line=com_name(line, "line"),
            normal=normal,
        )

    def _plane_angle(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        angle = args["angle"]
        factory = self._need("AddNewPlaneAngle")
        plane_ref = self._ref(args["base_plane"])
        axis_ref = self._ref(args["axis"])
        reverse = bool(args.get("reverse", False))
        # AddNewPlaneAngle(plane, revolution axis, angle (deg), orientation)
        plane = factory.AddNewPlaneAngle(plane_ref, axis_ref, angle, reverse)
        return self._finish(
            plane, args.get("name"),
            f"Plane created at {angle} deg to '{args['base_plane']}' about '{args['axis']}'"
            f"{' (reversed)' if reverse else ''}.",
            angle_deg=angle,
        )

    def _line_point_direction(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        length = args["length"]
        start = args.get("start_offset", 0)
        if length == start:
            raise InvalidArgument("'length' and 'start_offset' are equal: the line would be null.")
        if not isinstance(args["direction"], str):
            self._vector(args, "direction")
        factory = self._need("AddNewLinePtDir")
        if isinstance(args["direction"], str):
            self._need("AddNewDirection")
        point_ref = self._point_ref(args["point"])
        direction = self._direction(factory, args["direction"])
        reverse = bool(args.get("reverse", False))
        line = factory.AddNewLinePtDir(point_ref, direction, start, length, reverse)
        return self._finish(
            line, args.get("name"),
            f"Line created from the point along the direction ({start:g} to {length:g} mm)"
            f"{' (reversed)' if reverse else ''}.",
            length_mm=abs(length - start),
        )

    def _offset_curve(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        offset = self._positive(args, "offset")
        factory = self._need("AddNewCurvePar")
        curve_ref = self._ref(args["curve"])
        support_ref = self._ref(args["support"])
        reverse = bool(args.get("reverse", False))
        geodesic = bool(args.get("geodesic", False))
        # AddNewCurvePar(curve, support, distance, invert direction, geodesic)
        parallel = factory.AddNewCurvePar(curve_ref, support_ref, offset, reverse, geodesic)
        return self._finish(
            parallel, args.get("name"),
            f"Parallel curve created: {offset:g} mm from '{args['curve']}' on '{args['support']}'"
            f"{' (reversed)' if reverse else ''}.",
            offset_mm=offset,
        )

    def _boundary(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        factory = self._need("AddNewBoundaryOfSurface")
        surface_ref = self._ref(args["surface"])
        boundary = factory.AddNewBoundaryOfSurface(surface_ref)
        return self._finish(
            boundary, args.get("name"), f"Boundary of '{args['surface']}' created."
        )

    def _extrapolate(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        length = self._positive(args, "length")
        factory = self._need("AddNewExtrapolLength")
        boundary_ref = self._ref(args["boundary"])
        element_ref = self._ref(args["element"])
        # AddNewExtrapolLength(boundary, element to extrapolate, length)
        extrapol = factory.AddNewExtrapolLength(boundary_ref, element_ref, length)
        return self._finish(
            extrapol, args.get("name"),
            f"Extrapolation of '{args['element']}' by {length:g} mm from '{args['boundary']}' created.",
            length_mm=length,
        )
