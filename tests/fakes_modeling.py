"""Geometric doubles for the Part Design / topology tests.

A `SolidBody` holds faces, edges and vertices that carry real geometry (a
box, optionally with a drilled hole), and the measurement doubles answer the
way the two platforms do: CATIA V5 through SPAWorkbench.GetMeasurable(ref)
(scalars in MKS, arrays through SystemService.Evaluate), 3DEXPERIENCE
through MeasurableService.GetMeasurable(ref, code) with scalar
out-parameters. The 3DEXPERIENCE measurable reproduces the units and the
missing members seen live on R428 SP6 (2026-11-10, see Measurable3DX); the
rest establishes orchestration contracts only and proves no live CATIA
behaviour.
"""

from __future__ import annotations

import math
from types import SimpleNamespace
from typing import Any, ClassVar

from catia_mcp.connection import PLATFORM_3DX, PLATFORM_V5, CATIAConnection
from catia_mcp.tools.part_design import PartDesignTools
from tests.fakes import App3DX, Coll, Selection, SystemService, make_part


def _sub(a, b):
    return [a[i] - b[i] for i in range(3)]


def _cross(a, b):
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def _unit(a):
    n = math.sqrt(sum(c * c for c in a))
    return [c / n for c in a]


class Ref:
    """A topology Reference: geometry plus CATIA's generic (BRep) name."""

    def __init__(self, geometry: dict[str, Any], display: str) -> None:
        self.geometry = geometry
        self.DisplayName = display

    def __repr__(self) -> str:
        return f"Ref({self.DisplayName})"


def cell(geometry: dict[str, Any], display: str) -> SimpleNamespace:
    """A selection item: `.Reference` like SelectedElement, and usable as the
    selected object itself (the fakes' Selection.Item returns the object)."""
    item = SimpleNamespace(Reference=Ref(geometry, display))
    item.geometry = geometry
    return item


def plane_axes(normal: list[float], flipped: bool) -> tuple[list[float], list[float]]:
    """Two in-plane unit axes. Their cross product is the normal, or its
    opposite when `flipped` (GetPlane promises no side)."""
    seed = [1.0, 0.0, 0.0] if abs(normal[0]) < 0.9 else [0.0, 1.0, 0.0]
    u = _unit(_cross(seed, normal))
    v = _cross(normal, u)
    return (v, u) if flipped else (u, v)


class _Measurable:
    """Members exist only where the geometry supports them (name_exists),
    array methods answer through `_fill_<Method>` / `_outs_<Method>`."""

    # Methods that only answer one calling convention: {"Name": "fill" | "out"}.
    # Empty = either works (unknown, or not relevant to the test).
    conventions: ClassVar[dict[str, str]] = {}

    def _array(self, method: str, values: list[float]) -> None:
        setattr(self, method, None)
        only = self.conventions.get(method)
        if only in (None, "fill"):
            setattr(self, f"_fill_{method}", lambda: [float(v) for v in values])
        if only in (None, "out"):
            setattr(self, f"_outs_{method}", lambda: [float(v) for v in values])


class V5Measurable(_Measurable):
    """SPAWorkbench measurable: Area / Volume / Length / Radius in MKS
    (`length_scale` = 1000) or already in mm (`length_scale` = 1)."""

    def __init__(self, geometry: dict[str, Any], length_scale: float = 1000.0) -> None:
        kind = geometry["type"]
        self.GeometryName = {
            "volume": 2, "cylinder": 4, "plane": 7, "circle": 9, "line": 10, "point": 11,
        }[kind]
        if "volume" in geometry:
            self.Volume = geometry["volume"] / 1e9
        if "area" in geometry:
            self.Area = geometry["area"] / 1e6
        if "centroid" in geometry:
            self._array("GetCOG", geometry["centroid"])
        if kind == "plane":
            u, v = plane_axes(geometry["normal"], geometry.get("flipped", False))
            self._array("GetPlane", [*geometry.get("origin", geometry["centroid"]), *u, *v])
        elif kind == "cylinder":
            self.Radius = geometry["radius"] / length_scale
            self._array("GetAxis", geometry["axis"])
            p = geometry["axis_point"]
            a = geometry["axis"]
            self._array(
                "GetPointsOnAxis",
                [*[p[i] - a[i] for i in range(3)], *p, *[p[i] + a[i] for i in range(3)]],
            )
        elif kind == "line":
            start, end = geometry["start"], geometry["end"]
            length = math.dist(start, end)
            self.Length = length / length_scale
            middle = [(start[i] + end[i]) / 2 for i in range(3)]
            self._array("GetPointsOnCurve", [*start, *middle, *end])
            self._array("GetDirection", _unit(_sub(end, start)))
        elif kind == "circle":
            self.Radius = geometry["radius"] / length_scale
            self.Length = 2 * math.pi * geometry["radius"] / length_scale
            self._array("GetCenter", geometry["center"])
            self._array("GetAxis", geometry["axis"])
        elif kind == "point":
            self._array("GetPoint", geometry["point"])


class Measurable3DX(_Measurable):
    """One 3DEXPERIENCE measurable exposing whatever applies to the element
    (GetMeasurable hands back the type that is asked for; only the members
    the geometry supports resolve).

    `profile="r428"` (default) is what the live run on R428 SP6 showed on
    2026-11-10: area and volume in MKS, but GetLength and GetRadius already
    in mm, and a curve measurable WITHOUT GetPointsOnCurve / GetCOG (edges
    came back with no start, end or mid point). The other profiles are a
    hypothetical release whose lengths are metres and whose curves give
    their points ("mks_points") or not ("mks"), kept so the unit cross-check
    is tested both ways.

    R428 type information: GetCOfG and GetPoint take scalar out-parameters
    (a filled array is refused), GetPlane fills an array."""

    conventions: ClassVar[dict[str, str]] = {"GetCOfG": "out", "GetPoint": "out", "GetPlane": "fill"}

    def __init__(self, geometry: dict[str, Any], profile: str = "r428") -> None:
        kind = geometry["type"]
        raw = 1.0 if profile == "r428" else 1000.0
        if "volume" in geometry:
            self.GetVolume = lambda: geometry["volume"] / 1e9
            self._array("GetCOfG", geometry["centroid"])
        if "area" in geometry:
            self.GetArea = lambda: geometry["area"] / 1e6
            if kind != "volume":
                self._array("GetCOG", geometry["centroid"])
        if kind == "plane":
            u, v = plane_axes(geometry["normal"], geometry.get("flipped", False))
            self._array("GetPlane", [*geometry.get("origin", geometry["centroid"]), *u, *v])
        elif kind == "cylinder":
            self.GetRadius = lambda: geometry["radius"] / raw
            self._array("GetAxis", geometry["axis"])
        elif kind == "line":
            start, end = geometry["start"], geometry["end"]
            self.GetLength = lambda: math.dist(start, end) / raw
            if profile == "mks_points":
                middle = [(start[i] + end[i]) / 2 for i in range(3)]
                self._array("GetPointsOnCurve", [*start, *middle, *end])
            self._array("GetDirection", _unit(_sub(end, start)))
        elif kind == "circle":
            self.GetLength = lambda: 2 * math.pi * geometry["radius"] / raw
            self.GetRadius = lambda: geometry["radius"] / raw
            self._array("GetCenter", geometry["center"])
        elif kind == "point":
            self._array("GetPoint", geometry["point"])


def box_cells(lo, hi, feature: str = "Pad.1", flipped: bool = False):
    """Faces (6), edges (12) and vertices (8) of an axis-aligned box."""
    lo, hi = [float(c) for c in lo], [float(c) for c in hi]
    size = _sub(hi, lo)
    center = [(lo[i] + hi[i]) / 2 for i in range(3)]
    faces = []
    for axis in range(3):
        others = [i for i in range(3) if i != axis]
        area = size[others[0]] * size[others[1]]
        for sign, bound in ((-1.0, lo), (1.0, hi)):
            centroid = list(center)
            centroid[axis] = bound[axis]
            normal = [0.0, 0.0, 0.0]
            normal[axis] = sign
            name = f"{'xyz'[axis]}{'-' if sign < 0 else '+'}"
            faces.append(cell(
                {"type": "plane", "area": area, "centroid": centroid, "normal": normal, "flipped": flipped},
                f"Selection_RSur:(Face:(Brp:({feature};{name});None:();Cf11:());{feature}_ResultOUT)",
            ))
    corners = [(x, y, z) for x in (lo[0], hi[0]) for y in (lo[1], hi[1]) for z in (lo[2], hi[2])]
    vertices = [
        cell({"type": "point", "point": list(c)}, f"Selection_RVtx:(Vertex:(Brp:({feature};v{i})))")
        for i, c in enumerate(corners)
    ]
    edges = []
    for i, a in enumerate(corners):
        for b in corners[i + 1:]:
            if sum(1 for k in range(3) if a[k] != b[k]) == 1:
                edges.append(cell(
                    {"type": "line", "start": list(a), "end": list(b)},
                    f"Selection_REdge:(Edge:(Face:(Brp:({feature};e{len(edges)}));None:()))",
                ))
    return faces, edges, vertices


def hole_cells(center_xy, radius: float, z_top: float, z_bottom: float, feature: str = "Hole.1"):
    """A through hole along Z: one cylindrical face and its two rim circles."""
    x, y = center_xy
    depth = z_top - z_bottom
    face = cell(
        {
            "type": "cylinder",
            "area": 2 * math.pi * radius * depth,
            "centroid": [x, y, (z_top + z_bottom) / 2],
            "axis": [0.0, 0.0, 1.0],
            "axis_point": [x, y, (z_top + z_bottom) / 2],
            "radius": radius,
        },
        f"Selection_RSur:(Face:(Brp:({feature};0);None:();Cf11:());{feature}_ResultOUT)",
    )
    rims = [
        cell(
            {"type": "circle", "center": [x, y, z], "radius": radius, "axis": [0.0, 0.0, 1.0]},
            f"Selection_REdge:(Edge:(Face:(Brp:({feature};rim{i}));None:()))",
        )
        for i, z in enumerate((z_top, z_bottom))
    ]
    return face, rims


class SolidBody:
    """A body with measurable cells. `topology` is what Selection.Search
    reads; `cgm_on_body` says whether the body-level CGMEdge search answers
    (3DEXPERIENCE)."""

    def __init__(self, name: str = "PartBody") -> None:
        self.Name = name
        self.Shapes = Coll()
        self.Sketches = Coll()
        self.faces: list[Any] = []
        self.edges: list[Any] = []
        self.vertices: list[Any] = []
        self.volume_mm3 = 0.0
        self.cog = [0.0, 0.0, 0.0]
        self.cgm_on_body = True
        self.generic_edge_extra: list[Any] = []

    @property
    def topology(self) -> dict[str, list[Any]]:
        cells = {
            "Face": self.faces,
            "Edge": self.edges + self.generic_edge_extra,
            "Vertex": self.vertices,
        }
        if self.cgm_on_body:
            cells["CGMEdge"] = self.edges
        return cells

    def set_box(self, lo, hi, feature: str = "Pad.1", flipped: bool = False) -> None:
        self.faces, self.edges, self.vertices = box_cells(lo, hi, feature, flipped)
        size = _sub(list(hi), list(lo))
        self.volume_mm3 = float(size[0] * size[1] * size[2])
        self.cog = [(lo[i] + hi[i]) / 2 for i in range(3)]

    def add_feature(self, name: str, own_edges: list[Any] | None = None, **attrs: Any) -> SimpleNamespace:
        """Append a feature. CATIA V5 searches the last shape and gets the
        cumulative solid; 3DEXPERIENCE gets only the feature's own edges."""
        body = self

        class _Feature(SimpleNamespace):
            @property
            def topology(self) -> dict[str, list[Any]]:
                if getattr(self, "own_only", False):
                    return {"CGMEdge": list(self.own_edges), "Edge": list(self.own_edges)}
                return body.topology

        feature = _Feature(Name=name, own_edges=list(own_edges or []), **attrs)
        self.Shapes.append(feature)
        return feature


class ModelRig:
    """PartDesignTools on one platform over a part with measurable bodies.
    Deleting through the selection removes the feature from its body and is
    recorded in `deleted`."""

    def __init__(
        self, platform: str = PLATFORM_3DX, *, length_scale: float = 1000.0, profile: str = "r428"
    ) -> None:
        self.platform = platform
        self.length_scale = length_scale  # CATIA V5 raw length unit
        self.profile = profile  # 3DEXPERIENCE measurable behaviour
        self.measurable_calls = 0
        self.service_fetches = 0
        self.part = make_part()
        self.body = SolidBody("PartBody")
        self.part.MainBody = self.body
        self.part.Bodies = Coll([self.body])
        self.part.CreateReferenceFromObject = lambda obj: obj
        self.part.CreateReferenceFromName = lambda name: ("named", name)
        self.part.OriginElements = SimpleNamespace(PlaneXY="plane-xy", PlaneYZ="plane-yz", PlaneZX="plane-zx")
        self.updated: list[Any] = []
        self.on_update = None
        self.part.UpdateObject = self._update_object
        self.full_updates = 0
        self.part.Update = self._update
        self.selection = Selection()
        self.deleted: list[Any] = []
        self.selection.Delete = self._delete
        if platform == PLATFORM_V5:
            spa = SimpleNamespace(GetMeasurable=self._v5_measurable)
            document = SimpleNamespace(
                Part=self.part, Selection=self.selection, GetWorkbench=lambda name: spa, Name="Part1.CATPart"
            )
            self.app = SimpleNamespace(
                Caption="CATIA V5",
                ActiveDocument=document,
                SystemService=SystemService(),
                ActiveWindow=SimpleNamespace(
                    ActiveViewer=SimpleNamespace(Reframe=lambda: None, Update=lambda: None)
                ),
            )
        else:
            self.app = App3DX()
            service = SimpleNamespace(GetMeasurable=self._measurable_3dx)
            editor = self.app.open_editor(self.part, "Part", {"MeasurableService": service})
            editor.Selection = self.selection
        self.conn = CATIAConnection(platform=platform)
        self.conn.app = self.app
        self.conn.platform = platform
        self.tools = PartDesignTools(self.conn)

    # measurement

    def _body_geometry(self, body: SolidBody) -> dict[str, Any]:
        return {"type": "volume", "volume": body.volume_mm3, "centroid": body.cog, "area": 1.0}

    def _v5_measurable(self, ref: Any) -> Any:
        if isinstance(ref, Ref):
            return V5Measurable(ref.geometry, self.length_scale)
        if isinstance(ref, SolidBody):
            return V5Measurable(self._body_geometry(ref))
        raise RuntimeError("GetMeasurable failed")

    def _measurable_3dx(self, target: Any, code: int) -> Any:
        self.measurable_calls += 1
        if isinstance(target, Ref):
            return Measurable3DX(target.geometry, self.profile)
        if isinstance(target, SolidBody):
            return Measurable3DX(self._body_geometry(target), self.profile)
        raise RuntimeError("The method GetMeasurable failed")

    # model changes

    def _update_object(self, obj: Any) -> None:
        self.updated.append(obj)
        if self.on_update:
            self.on_update(obj)

    def _update(self) -> None:
        self.full_updates += 1
        if self.on_update:
            self.on_update(None)

    def _delete(self) -> None:
        for obj in list(self.selection.items):
            self.deleted.append(obj)
            for body in self.part.Bodies.items:
                if obj in body.Shapes.items:
                    body.Shapes.items.remove(obj)
                if obj in body.Sketches.items:
                    body.Sketches.items.remove(obj)
            if obj in self.part.Bodies.items:
                self.part.Bodies.items.remove(obj)

    def add_box(self, lo=(0, 0, 0), hi=(100, 60, 40), feature: str = "Pad.1", body: SolidBody | None = None):
        body = body or self.body
        body.set_box(lo, hi, feature)
        return body.add_feature(feature)

    def drill(self, center_xy=(50.0, 30.0), radius: float = 5.0, feature: str = "Hole.1") -> None:
        """Change the solid as a through hole would: a new face and two
        edges are inserted FIRST, so every earlier index shifts."""
        z_bottom = min(c.geometry["point"][2] for c in self.body.vertices)
        z_top = max(c.geometry["point"][2] for c in self.body.vertices)
        face, rims = hole_cells(center_xy, radius, z_top, z_bottom, feature)
        self.body.faces.insert(0, face)
        self.body.edges[0:0] = rims
        self.body.volume_mm3 -= math.pi * radius**2 * (z_top - z_bottom)
        self.body.add_feature(feature, own_edges=rims, own_only=self.platform == PLATFORM_3DX)

    def add_body(self, name: str = "Body.2") -> SolidBody:
        body = SolidBody(name)
        self.part.Bodies.append(body)
        return body

    def call(self, name: str, arguments: dict | None = None) -> dict:
        return self.tools.execute(name, arguments or {})

    def cells(self, kind: str, **arguments: Any) -> list[dict]:
        return self.call(f"catia_list_{kind}", arguments)["data"]["cells"]


PLATFORMS = [PLATFORM_V5, PLATFORM_3DX]
