"""Measurement overhaul (0.4.0): structured results, accurate bounding box,
catia_measure_between, 3DEXPERIENCE element measures, verified parameter
edits with automatic revert.

Offline contract tests on doubles; they prove orchestration, not live CATIA
behaviour.
"""

from __future__ import annotations

import math
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator

import catia_mcp.measure as measure_module
from catia_mcp.connection import PLATFORM_3DX, PLATFORM_V5, CATIAConnection
from catia_mcp.errors import (
    AmbiguousTarget,
    CATIAToolError,
    InvalidArgument,
    ObjectNotFound,
    UnsupportedCapability,
)
from catia_mcp.measure import Measurer, body_box, body_vertex_box
from catia_mcp.tools.measurement import MeasurementTools
from tests.fakes import App3DX, Coll, Selection, SystemService, make_part

R428_TYPES = {
    "CAAMeasurableAxisSystem": 0, "CAAMeasurableBetween": 1, "CAAMeasurableCircle": 2,
    "CAAMeasurableCone": 3, "CAAMeasurableCurve": 4, "CAAMeasurableCylinder": 5,
    "CAAMeasurableLine": 6, "CAAMeasurablePlane": 7, "CAAMeasurablePoint": 8,
    "CAAMeasurableSphere": 9, "CAAMeasurableSurface": 10, "CAAMeasurableVolume": 11,
}


@pytest.fixture(autouse=True)
def _r428_enum(monkeypatch):
    monkeypatch.setattr(measure_module, "find_enum", lambda objs, name: dict(R428_TYPES))


def connected(app, platform=PLATFORM_3DX) -> CATIAConnection:
    conn = CATIAConnection(platform=platform)
    conn.app = app
    conn.platform = platform
    return conn


# ── doubles ──


class BoxSystemService(SystemService):
    """Also runs the one-call vertex sweep (catia_mcp_box) like CATIA would."""

    def __init__(self, refuse_box=False):
        super().__init__()
        self.refuse_box = refuse_box

    def Evaluate(self, code, language, function, params):
        if function != "catia_mcp_box":
            return super().Evaluate(code, language, function, params)
        self.calls.append((function, "", list(params)))
        if self.refuse_box:
            raise RuntimeError("script refused")
        sel, service, type_code, cap = params
        points = []
        for i in range(1, min(sel.Count, cap) + 1):
            measurable = service.GetMeasurable(sel.Item(i).Reference, type_code)
            points.append(measurable._outs_GetPoint())
        lo = [min(p[i] for p in points) for i in range(3)]
        hi = [max(p[i] for p in points) for i in range(3)]
        return [*lo, *hi, len(points)]


class Solid:
    """A body: a box with an optional dome that rises above its vertices."""

    def __init__(self, name, lo, hi, dome=0.0):
        self.Name = name
        self.lo, self.hi, self.dome = list(lo), list(hi), dome
        self.Shapes = Coll([SimpleNamespace(Name="Pad.1")])
        self.Sketches = Coll()
        self.topology = {
            "Vertex": [
                SimpleNamespace(Reference=("vertex", x, y, z))
                for x in (lo[0], hi[0])
                for y in (lo[1], hi[1])
                for z in (lo[2], hi[2])
            ]
        }

    def true_bounds(self):
        hi = list(self.hi)
        hi[2] += self.dome
        return list(self.lo), hi


class Between:
    """CAAMeasurableBetween of a Solid: DistanceMinTo an origin plane placed
    by the axis system passed for it."""

    DistanceMinTo = None

    def __init__(self, solid, *, honour_axis=True, calls=None):
        self.solid, self.honour_axis, self.calls = solid, honour_axis, calls

    def _outs_DistanceMinTo(self, plane_ref, frame):
        if self.calls is not None:
            self.calls.append((plane_ref, list(frame)))
        axis = {"yz": 0, "zx": 1, "xy": 2}[plane_ref[1]]
        position = frame[axis] if self.honour_axis else 0.0
        lo, hi = self.solid.true_bounds()
        if position <= lo[axis]:
            distance, coordinate = lo[axis] - position, lo[axis]
        elif position >= hi[axis]:
            distance, coordinate = position - hi[axis], hi[axis]
        else:
            distance, coordinate = 0.0, position
        on_body = [0.0, 0.0, 0.0]
        on_body[axis] = coordinate
        return [distance, *on_body, 0.0, 0.0, 0.0]


class Service:
    def __init__(self, *, between=True, honour_axis=True):
        self.between, self.honour_axis = between, honour_axis
        self.distance_calls: list = []

    def GetMeasurable(self, target, code):
        if isinstance(target, tuple) and target[0] == "vertex":
            x, y, z = target[1:]
            return SimpleNamespace(GetPoint=None, _outs_GetPoint=lambda: [x, y, z])
        solid = target[1] if isinstance(target, tuple) and target[0] == "ref" else target
        if isinstance(solid, Solid) and code == R428_TYPES["CAAMeasurableBetween"] and self.between:
            return Between(solid, honour_axis=self.honour_axis, calls=self.distance_calls)
        raise RuntimeError("The method GetMeasurable failed")


def box_rig(solids, *, refuse_box=False, **service_options):
    part = make_part()
    part.MainBody = solids[0]
    part.Bodies = Coll(solids)
    part.CreateReferenceFromObject = lambda obj: ("ref", obj)
    part.OriginElements = SimpleNamespace(PlaneXY="xy", PlaneYZ="yz", PlaneZX="zx")
    app = App3DX()
    app.SystemService = BoxSystemService(refuse_box)
    service = Service(**service_options)
    app.open_editor(part, "Shape", {"MeasurableService": service})
    return MeasurementTools(connected(app)), app, service, part


# ── bounding box ──


def test_bounding_box_uses_measure_service_extremes_and_sees_curved_faces():
    solid = Solid("PartBody", (0, -5, 0), (40, 10, 12), dome=3.0)
    tools, app, service, _ = box_rig([solid])
    result = tools.execute("catia_get_bounding_box", {})
    assert result["ok"] and result["effects"]["modified"] is False
    data = result["data"]
    assert data["method"] == "measure_extremes" and data["exact"] is True
    # The dome (15) is above every vertex (12): a vertex sweep would miss it.
    assert data["max"] == {"x": 40.0, "y": 10.0, "z": 15.0}
    assert data["dimensions"] == {"length_x": 40.0, "length_y": 15.0, "length_z": 15.0}
    assert data["units"] == "mm" and data["body"] == "PartBody"
    assert len(service.distance_calls) == 6  # six measures, no geometry created
    assert {tuple(f[0:3]) for _, f in service.distance_calls} == {
        (-1e5, 0, 0), (1e5, 0, 0), (0, -1e5, 0), (0, 1e5, 0), (0, 0, -1e5), (0, 0, 1e5),
    }
    assert not any(call[0] == "catia_mcp_box" for call in app.SystemService.calls)


def test_extremes_that_ignore_the_axis_system_are_detected_and_fall_back():
    solid = Solid("PartBody", (10, 0, 0), (40, 10, 12), dome=3.0)
    tools, app, _, _ = box_rig([solid], honour_axis=False)
    data = tools.execute("catia_get_bounding_box", {})["data"]
    assert data["method"] == "vertices_batched" and data["exact"] is None
    assert data["max"]["z"] == 12.0  # the sweep cannot see the dome, and says so
    assert "curved faces may extend" in data["method_note"]
    assert "measure_extremes_unavailable" in data
    assert sum(1 for call in app.SystemService.calls if call[0] == "catia_mcp_box") == 1
    with pytest.raises(UnsupportedCapability):
        tools.execute("catia_get_bounding_box", {"method": "measure_extremes"})


def test_vertex_sweep_runs_in_one_call_then_per_vertex_when_refused():
    solid = Solid("PartBody", (0, 0, 0), (10, 20, 30))
    tools, app, _, _ = box_rig([solid], between=False)
    batched = tools.execute("catia_get_bounding_box", {"method": "vertices"})["data"]
    assert batched["method"] == "vertices_batched"
    assert batched["dimensions"] == {"length_x": 10.0, "length_y": 20.0, "length_z": 30.0}
    assert [c[0] for c in app.SystemService.calls].count("catia_mcp_out") == 0  # no per-vertex calls

    tools, app, _, _ = box_rig([solid], between=False, refuse_box=True)
    fallback = tools.execute("catia_get_bounding_box", {"method": "vertices"})["data"]
    assert fallback["method"] == "vertices" and fallback["dimensions"] == batched["dimensions"]
    assert [c[0] for c in app.SystemService.calls].count("catia_mcp_out") == 8
    assert app.ActiveEditor.Selection.Count == 0  # selection left clean


def test_bounding_box_all_bodies_and_failures():
    a = Solid("PartBody", (0, 0, 0), (10, 10, 10))
    b = Solid("Body.2", (10, -5, 0), (40, 10, 12))
    tools, _, _, _ = box_rig([a, b])
    every = tools.execute("catia_get_bounding_box", {"body_name": "all"})["data"]
    assert every["dimensions"] == {"length_x": 40.0, "length_y": 15.0, "length_z": 12.0}
    assert [(e["body"], e["method"]) for e in every["bodies"]] == [
        ("PartBody", "measure_extremes"), ("Body.2", "measure_extremes"),
    ]
    with pytest.raises(ObjectNotFound):
        tools.execute("catia_get_bounding_box", {"body_name": "Nope"})
    with pytest.raises(InvalidArgument):
        tools.execute("catia_get_bounding_box", {"method": "guess"})
    empty = Solid("PartBody", (0, 0, 0), (1, 1, 1))
    empty.Shapes = Coll()
    tools, _, _, _ = box_rig([empty])
    with pytest.raises(ObjectNotFound, match="no solid shape"):
        tools.execute("catia_get_bounding_box", {})


def test_body_box_helpers_keep_the_part_design_contract():
    solid = Solid("PartBody", (0, 0, 0), (10, 20, 30))
    tools, app, _, part = box_rig([solid], between=False)
    box = body_vertex_box(tools.measure, app.ActiveEditor.Selection, solid, is_3dx=True)
    assert box["min"] == [0, 0, 0] and box["max"] == [10, 20, 30]
    assert box["vertices"] == 8 and box["truncated"] is False
    auto = body_box(tools.measure, app.ActiveEditor.Selection, part, solid, is_3dx=True)
    assert auto["exact"] is None and "fallback_reason" in auto
    solid.topology = {}
    with pytest.raises(UnsupportedCapability, match="no vertices"):
        body_vertex_box(tools.measure, app.ActiveEditor.Selection, solid, is_3dx=True)


def test_extremes_refuse_a_body_past_the_reach():
    solid = Solid("PartBody", (0, 0, 0), (10, 10, 10))
    tools, _, _, part = box_rig([solid])
    with pytest.raises(UnsupportedCapability, match="extend past"):
        tools.measure.extreme_box_3dx(part, solid, reach_mm=5.0)
    v5 = Measurer(connected(SimpleNamespace(Caption="CATIA V5"), PLATFORM_V5))
    with pytest.raises(UnsupportedCapability):
        v5.extreme_box_3dx(part, solid)


# ── distance, angle, element ──


class Geometry:
    """One named element with whatever the 3DEXPERIENCE typed measurables
    of it can answer."""

    def __init__(self, name, **measures):
        self.Name = name
        self.measures = measures


class GeometryService:
    def __init__(self, distance=None):
        self.distance = distance
        self.requested: list = []

    def GetMeasurable(self, target, code):
        element = target[1] if isinstance(target, tuple) else target
        kind = next(k for k, v in R428_TYPES.items() if v == code)[len("CAAMeasurable"):].lower()
        self.requested.append((element.Name, kind))
        m = element.measures
        ns = SimpleNamespace()
        if kind == "between":
            if self.distance is None:
                raise RuntimeError("no distance")
            ns.DistanceMinTo = None
            ns._outs_DistanceMinTo = lambda other, axis: [self.distance, 0, 0, 0, 0, 0, self.distance]
            ns._fill_GetAxisSystemFromMeasurable = lambda: [0.0] * 12
        elif kind == "plane" and "plane" in m:
            ns.GetPlane = None
            ns._fill_GetPlane = lambda: list(m["plane"])
        elif kind == "line" and "direction" in m:
            ns.GetDirection = None
            ns._outs_GetDirection = lambda: list(m["direction"])
        elif kind == "cylinder" and "axis" in m:
            ns.GetAxis = None
            ns._outs_GetAxis = lambda: list(m["axis"])
            ns.GetRadius = lambda: m["radius_m"]
        elif kind == "circle" and "circle_radius_m" in m:
            ns.GetRadius = lambda: m["circle_radius_m"]
        elif kind == "surface" and "area_m2" in m:
            ns.GetArea = lambda: m["area_m2"]
            ns.GetPerimeter = lambda: m["perimeter_m"]
            ns.GetCOfG = None
            ns._outs_GetCOfG = lambda: list(m["cog"])
        elif kind == "curve" and "length_m" in m:
            ns.GetLength = lambda: m["length_m"]
        elif kind == "point" and "point" in m:
            ns.GetPoint = None
            ns._outs_GetPoint = lambda: list(m["point"])
        else:
            raise RuntimeError(f"no {kind} measurable")
        return ns


class NameSelection(Selection):
    def __init__(self, elements):
        super().__init__()
        self.elements = elements

    def Search(self, query):
        if query.startswith("Name="):
            wanted = query[len("Name="):].split(",")[0]
            self.items = [SimpleNamespace(Value=e) for e in self.elements if e.Name == wanted]
            return
        super().Search(query)


def geometry_rig(elements, distance=None):
    part = make_part()
    part.CreateReferenceFromObject = lambda obj: ("ref", obj)
    app = App3DX()
    service = GeometryService(distance)
    editor = app.open_editor(part, "Shape", {"MeasurableService": service})
    editor.Selection = NameSelection(elements)
    return MeasurementTools(connected(app)), service, part


# Raw values as R428 SP6 returned them live (2026-11-10): area in m2, but
# perimeter, length and radius already in mm (the "_m" keys are the raw
# readings, whatever their unit).
TOP = Geometry("Top", plane=[0, 0, 40, 1, 0, 0, 0, 1, 0], area_m2=0.006, perimeter_m=320.0, cog=[50, 30, 40])
TOP_METRES = Geometry("TopMetres", plane=[0, 0, 40, 1, 0, 0, 0, 1, 0], area_m2=0.006, perimeter_m=0.32, cog=[50, 30, 40])
SIDE = Geometry("Side", plane=[100, 0, 0, 0, 1, 0, 0, 0, 1])
SLOPE = Geometry("Slope", plane=[0, 0, 0, 1, 0, 0, 0, math.cos(math.radians(30)), math.sin(math.radians(30))])
EDGE = Geometry("EdgeZ", direction=[0, 0, 2], length_m=40.0)
BORE = Geometry("Bore", axis=[0, 0, 1], radius_m=4.0, area_m2=0.001, perimeter_m=50.0, cog=[1, 2, 3])
RIM = Geometry("Rim", circle_radius_m=0.004, length_m=2 * math.pi * 4.0)  # radius in m
RIM_MM = Geometry("RimMm", circle_radius_m=4.0, length_m=2 * math.pi * 4.0)  # as on R428
VERTEX = Geometry("Corner", point=[1, 2, 3])
ALL = [TOP, TOP_METRES, SIDE, SLOPE, EDGE, BORE, RIM, RIM_MM, VERTEX]


def test_measure_between_reports_distance_and_computed_angle():
    tools, _, _ = geometry_rig(ALL, distance=12.5)
    result = tools.execute("catia_measure_between", {"element1": "Top", "element2": "Slope"})
    data = result["data"]
    assert result["ok"] and data["distance_mm"] == 12.5
    assert data["angle_deg"] == pytest.approx(30.0) and data["angle_between"] == ["plane", "plane"]
    assert data["point2_mm"] == [0, 0, 12.5]
    assert "distance 12.5000 mm" in result["message"] and "angle 30.0000 deg" in result["message"]

    def angle(a, b):
        return tools.execute("catia_measure_between", {"element1": a, "element2": b})["data"]["angle_deg"]

    assert angle("Top", "Side") == pytest.approx(90.0)
    assert angle("EdgeZ", "Top") == pytest.approx(90.0)  # line to plane: the edge is normal to it
    assert angle("EdgeZ", "Side") == pytest.approx(0.0)  # and lies in the side plane
    assert angle("EdgeZ", "Bore") == pytest.approx(0.0)  # line to cylinder axis


def test_measure_between_leaves_out_what_cannot_be_measured():
    tools, _, _ = geometry_rig(ALL, distance=3.0)
    result = tools.execute("catia_measure_between", {"element1": "Top", "element2": "Corner"})
    assert result["ok"] and result["data"]["distance_mm"] == 3.0 and "angle_deg" not in result["data"]
    assert any("Angle not measured" in w for w in result["warnings"])

    tools, _, _ = geometry_rig(ALL, distance=None)
    only_angle = tools.execute("catia_measure_between", {"element1": "Top", "element2": "Side"})
    assert "distance_mm" not in only_angle["data"] and only_angle["data"]["angle_deg"] == pytest.approx(90)
    with pytest.raises(CATIAToolError) as info:
        tools.execute("catia_measure_between", {"element1": "Corner", "element2": "Rim"})
    assert info.value.code == "MEASUREMENT_FAILED" and info.value.modified is False
    with pytest.raises(ObjectNotFound):
        tools.execute("catia_measure_between", {"element1": "Top", "element2": "Missing"})


def test_measure_distance_is_structured_and_keeps_its_message():
    tools, _, _ = geometry_rig(ALL, distance=50.0)
    result = tools.execute("catia_measure_distance", {"element1": "Top", "element2": "Side"})
    assert result["data"]["distance_mm"] == 50.0 and result["data"]["point1_mm"] == [0, 0, 0]
    assert ": 50.0000 mm; closest points (0, 0, 0) and (0, 0, 50) mm" in result["message"]
    with pytest.raises(InvalidArgument, match="comma"):
        tools.execute("catia_measure_distance", {"element1": "Top,all", "element2": "Side"})


def test_3dx_element_measure_gains_radius_perimeter_cog_and_orientation():
    tools, _service, _ = geometry_rig(ALL)
    bore = tools.execute("catia_measure_element", {"element": "Bore"})["data"]
    assert bore["area_mm2"] == 1000.0 and bore["perimeter_mm"] == 50.0
    assert bore["center_of_gravity_mm"] == [1, 2, 3]
    assert bore["radius_mm"] == 4.0 and bore["radius_source"] == "cylinder measurable"
    assert "R428 SP6" in bore["radius_unit_basis"] and "not cross-checked" in bore["radius_unit_basis"]
    assert "not cross-checked" in bore["perimeter_unit_basis"]  # not a planar face
    assert bore["orientation"] == {"kind": "axis", "direction": [0, 0, 1]}

    top = tools.execute("catia_measure_element", {"element": "Top"})["data"]
    assert top["orientation"]["kind"] == "plane" and top["orientation"]["normal"] == [0, 0, 1]
    assert "radius_mm" not in top
    # Live on R428 SP6: 320 for the 100 x 60 face (0.4.0 reported 320000). The
    # planar face area cross-checks the unit, so a release answering in metres
    # is converted too, with a warning.
    assert top["perimeter_mm"] == 320.0 and "raw mm" in top["perimeter_unit_basis"]
    assert "_perimeter_raw" not in top
    metres = tools.execute("catia_measure_element", {"element": "TopMetres"})
    assert metres["data"]["perimeter_mm"] == 320.0 and "raw m;" in metres["data"]["perimeter_unit_basis"]
    assert any("metres" in w for w in metres["warnings"])
    edge = tools.execute("catia_measure_element", {"element": "EdgeZ"})["data"]
    assert edge["length_mm"] == 40.0

    # A full circle's length settles the radius unit either way.
    rim = tools.execute("catia_measure_element", {"element": "Rim"})["data"]
    assert rim["radius_mm"] == 4.0 and "raw m; agrees" in rim["radius_unit_basis"]
    rim_mm = tools.execute("catia_measure_element", {"element": "RimMm"})["data"]
    assert rim_mm["radius_mm"] == 4.0 and "raw mm; agrees" in rim_mm["radius_unit_basis"]

    corner = tools.execute("catia_measure_element", {"element": "Corner"})
    assert corner["data"]["point_mm"] == [1, 2, 3] and "point_mm" in corner["message"]
    nothing = Geometry("Ghost")
    tools, _, _ = geometry_rig([nothing])
    with pytest.raises(CATIAToolError) as info:
        tools.execute("catia_measure_element", {"element": "Ghost"})
    assert info.value.code == "MEASUREMENT_FAILED"


def test_strict_measurable_gives_up_when_the_release_has_no_such_type(monkeypatch):
    monkeypatch.setattr(measure_module, "find_enum", lambda objs, name: {"CAAMeasurableVolume": 11})
    tools, service, _ = geometry_rig(ALL)
    with pytest.raises(UnsupportedCapability, match="no 'circle' measurable"):
        tools.measure.measurable_3dx(("ref", RIM), "circle", strict=True)
    assert service.requested == []


def test_duplicate_names_are_reported_and_tree_lookup_is_the_fallback():
    twin = Geometry("Top", plane=[0, 0, 0, 1, 0, 0, 0, 1, 0])
    tools, _, part = geometry_rig([TOP, twin])
    result = tools.execute("catia_measure_element", {"element": "Top"})
    assert any("2 objects are named 'Top'" in w for w in result["warnings"])

    # The Name= search finds nothing: the geometrical sets are looked up.
    plane = Geometry("Plane.1", plane=[0, 0, 7, 1, 0, 0, 0, 1, 0])
    tools, _, part = geometry_rig([])
    part.HybridBodies = Coll(
        [SimpleNamespace(Name="Set", HybridShapes=Coll([plane]), HybridSketches=Coll(), HybridBodies=Coll())]
    )
    found = tools.execute("catia_measure_element", {"element": "Plane.1"})
    assert found["data"]["orientation"]["origin_mm"] == [0, 0, 7]


def test_topology_tokens_and_indexed_names_go_through_the_topology_module(monkeypatch):
    from catia_mcp.tools import measurement

    seen = []
    face = Geometry("face", plane=[0, 0, 0, 1, 0, 0, 0, 1, 0])

    def resolve(conn, part, given, **options):
        seen.append(given)
        return SimpleNamespace(ref=("ref", face), warnings=["rebound by descriptor"])

    fake = SimpleNamespace(resolve=resolve, is_token=lambda value: value.startswith("face:"))
    monkeypatch.setattr(measurement, "_topology_module", lambda: fake)
    tools, _, _ = geometry_rig([])
    result = tools.execute("catia_measure_element", {"element": "face:0123456789ab"})
    assert result["data"]["orientation"]["kind"] == "plane"
    assert result["warnings"] == ["rebound by descriptor"]
    tools.execute("catia_measure_element", {"element": "Face.3"})
    assert seen == ["face:0123456789ab", "Face.3"]

    # Without the module only indexed names resolve, through the selection.
    monkeypatch.setattr(measurement, "_topology_module", lambda: None)
    tools, _, part = geometry_rig([])
    part.MainBody.Shapes.append(SimpleNamespace(Name="Pad.1"))
    part.MainBody.topology = {"Face": [SimpleNamespace(Reference=("ref", face))]}
    assert tools.execute("catia_measure_element", {"element": "Face.1"})["ok"]
    with pytest.raises(ObjectNotFound, match="out of range"):
        tools.execute("catia_measure_element", {"element": "Face.2"})


def test_v5_native_angle_is_only_offered_raw():
    measurable = SimpleNamespace(GetMinimumDistance=lambda ref: 0.05, GetAngleBetween=lambda ref: 1.5708)
    spa = SimpleNamespace(GetMeasurable=lambda ref: measurable)
    element = SimpleNamespace(Name="A")
    document = SimpleNamespace(
        Part=make_part(), Selection=NameSelection([element]), GetWorkbench=lambda name: spa
    )
    document.Part.CreateReferenceFromObject = lambda obj: obj
    app = SimpleNamespace(Caption="CATIA V5", ActiveDocument=document, SystemService=SystemService())
    tools = MeasurementTools(connected(app, PLATFORM_V5))
    result = tools.execute("catia_measure_between", {"element1": "A", "element2": "A"})
    data = result["data"]
    assert data["distance_mm"] == 50.0 and "angle_deg" not in data
    assert data["angle_native_raw"] == 1.5708 and "unverified" in data["angle_native_raw_unit"]


# ── parameters ──


class Param:
    def __init__(self, name, value, unit="", relation=None, bound=None):
        self.Name, self._value, self.unit = name, value, unit
        self.OptionalRelation = relation
        self.Comment = ""
        self.bound = bound
        self.sets: list = []

    @property
    def Value(self):
        return self._value

    @Value.setter
    def Value(self, value):
        self.sets.append(value)
        if isinstance(self._value, str) != isinstance(value, str):
            raise RuntimeError("type mismatch")
        self._value = value if self.bound is None else min(value, self.bound)

    def ValueAsString(self):
        return f"{self._value:g}{self.unit}" if self.unit else str(self._value)

    def ValuateFromString(self, text):
        number = float("".join(c for c in text if c in "0123456789.-e"))
        factor = {"cm": 10.0, "in": 25.4, "m": 1000.0}.get(text.lstrip("0123456789.-e"), 1.0)
        self.Value = number * factor


class Params(Coll):
    def __init__(self, items):
        super().__init__(items)
        self.removed: list = []
        self.refuse_remove = False

    def Remove(self, name):
        if self.refuse_remove:
            raise RuntimeError("intrinsic parameter")
        self.removed.append(name)
        self.items = [p for p in self.items if p.Name != name]


def param_rig(*, fail_updates=0):
    height = Param("Part1\\PartBody\\Pad.1\\FirstLimit\\Length", 20.0, "mm")
    other = Param("Part1\\PartBody\\Pad.2\\FirstLimit\\Length", 5.0, "mm")
    angle = Param("Part1\\Draft", 3.0, "deg")
    label = Param("Part1\\Label", "A")
    flag = Param("Part1\\Enabled", True)
    driven = Param("Part1\\Driven", 7.0, "mm", relation=SimpleNamespace(Name="Formula.1", Value="Thickness*2"))
    part = make_part()
    part.Parameters = Params([height, other, angle, label, flag, driven])
    part.updates = 0
    state = {"fail": fail_updates}

    def update():
        part.updates += 1
        if state["fail"] > 0:
            state["fail"] -= 1
            raise RuntimeError("Pad.1: the profile is not closed")

    part.Update = update
    app = App3DX()
    app.open_editor(part, "Shape")
    tools = MeasurementTools(connected(app))
    return tools, part, SimpleNamespace(height=height, other=other, angle=angle, label=label, flag=flag)


def test_set_parameter_reads_back_and_reports_old_and_new():
    tools, part, p = param_rig()
    result = tools.execute("catia_set_parameter", {"name": "Pad.1\\FirstLimit\\Length", "value": 25})
    data = result["data"]
    assert result["ok"] and result["effects"]["modified"] is True
    assert data["name"] == p.height.Name  # a unique trailing path is enough
    assert (data["old_value"], data["new_value"]) == (20.0, 25)
    assert (data["old_value_string"], data["new_value_string"]) == ("20mm", "25mm")
    assert data["verified"] is True and data["changed"] is True and data["updated"] is True
    assert part.updates == 1 and "20.0 -> 25" in result["message"]


def test_set_parameter_units_strings_and_booleans():
    tools, _, p = param_rig()
    inches = tools.execute("catia_set_parameter", {"name": p.height.Name, "value": 2, "unit": "in"})
    assert inches["data"]["new_value"] == pytest.approx(50.8) and inches["data"]["verified"] is True
    assert inches["data"]["unit"] == "in"
    assert tools.execute("catia_set_parameter", {"name": "Label", "value": "B"})["data"]["new_value"] == "B"
    assert tools.execute("catia_set_parameter", {"name": "Enabled", "value": False})["data"]["new_value"] is False
    odd = tools.execute("catia_set_parameter", {"name": "Draft", "value": 4, "unit": "grad"})
    assert odd["data"]["verified"] is False  # unknown unit: applied, comparison not possible
    assert any("could not be compared" in w for w in odd["warnings"])
    with pytest.raises(InvalidArgument, match="numeric"):
        tools.execute("catia_set_parameter", {"name": "Label", "value": "B", "unit": "mm"})
    with pytest.raises(InvalidArgument, match="unit symbol"):
        tools.execute("catia_set_parameter", {"name": "Draft", "value": 1, "unit": "5 mm; x"})


def test_set_parameter_same_value_is_a_reported_no_op():
    tools, _part, p = param_rig()
    result = tools.execute("catia_set_parameter", {"name": p.height.Name, "value": 20.0})
    assert result["ok"] and result["effects"]["modified"] is False
    assert result["data"]["changed"] is False and "nothing changed" in result["message"]


def test_update_failure_restores_the_old_value():
    tools, part, p = param_rig(fail_updates=1)
    with pytest.raises(CATIAToolError) as info:
        tools.execute("catia_set_parameter", {"name": p.height.Name, "value": 200})
    assert info.value.code == "UPDATE_FAILED" and info.value.modified is False
    assert p.height.Value == 20.0 and p.height.sets == [200, 20.0]
    assert part.updates == 2  # the failed one, then the update with the old value
    assert "old value was restored" in str(info.value) and "profile is not closed" in str(info.value)

    # The part does not even update with the old value back: say unknown.
    tools, part, p = param_rig(fail_updates=2)
    with pytest.raises(CATIAToolError) as info:
        tools.execute("catia_set_parameter", {"name": p.height.Name, "value": 200})
    assert info.value.code == "UPDATE_FAILED" and info.value.modified is None
    assert "FAILED" in str(info.value)


def test_set_parameter_refusals_change_nothing():
    tools, part, p = param_rig()
    with pytest.raises(CATIAToolError) as driven:
        tools.execute("catia_set_parameter", {"name": "Driven", "value": 1})
    assert driven.value.code == "PARAMETER_DRIVEN" and driven.value.modified is False
    assert "Formula.1" in str(driven.value)
    with pytest.raises(AmbiguousTarget, match="2 parameters"):
        tools.execute("catia_set_parameter", {"name": "FirstLimit\\Length", "value": 1})
    with pytest.raises(ObjectNotFound):
        tools.execute("catia_set_parameter", {"name": "Nope", "value": 1})
    with pytest.raises(CATIAToolError) as wrong_type:
        tools.execute("catia_set_parameter", {"name": "Label", "value": 3})
    assert wrong_type.value.code == "INVALID_ARGUMENT" and wrong_type.value.modified is False
    assert p.label.Value == "A" and part.updates == 0

    p.height.bound = 30.0  # CATIA clamps the value: the read-back catches it
    with pytest.raises(CATIAToolError) as clamped:
        tools.execute("catia_set_parameter", {"name": p.height.Name, "value": 99})
    assert clamped.value.code == "VALUE_NOT_APPLIED" and clamped.value.modified is False
    assert p.height.Value == 20.0


def test_set_parameter_without_update_says_so():
    tools, part, p = param_rig()
    result = tools.execute("catia_set_parameter", {"name": p.height.Name, "value": 21, "update": False})
    assert part.updates == 0 and result["data"]["updated"] is False
    assert any("catia_update_part" in w for w in result["warnings"])


def test_set_parameters_is_one_update_and_all_or_nothing():
    tools, part, p = param_rig()
    result = tools.execute(
        "catia_set_parameters",
        {"parameters": [
            {"name": p.height.Name, "value": 30},
            {"name": "Draft", "value": 5},
            {"name": "Label", "value": "A"},
        ]},
    )
    assert part.updates == 1 and result["data"]["count"] == 3
    assert [c["changed"] for c in result["data"]["parameters"]] == [True, True, False]
    assert "2 of 3" in result["message"]

    # Nothing is touched when one name does not resolve.
    with pytest.raises(ObjectNotFound):
        tools.execute("catia_set_parameters", {"parameters": [
            {"name": p.height.Name, "value": 1}, {"name": "Nope", "value": 2}]})
    assert p.height.Value == 30
    with pytest.raises(InvalidArgument, match="more than once"):
        tools.execute("catia_set_parameters", {"parameters": [
            {"name": p.height.Name, "value": 1}, {"name": "Pad.1\\FirstLimit\\Length", "value": 2}]})

    # A failing update restores every value.
    tools, part, p = param_rig(fail_updates=1)
    with pytest.raises(CATIAToolError) as info:
        tools.execute("catia_set_parameters", {"parameters": [
            {"name": p.height.Name, "value": 1}, {"name": "Draft", "value": 9}]})
    assert info.value.code == "UPDATE_FAILED" and info.value.modified is False
    assert (p.height.Value, p.angle.Value) == (20.0, 3.0)

    # A value refused half-way restores the ones already set.
    tools, part, p = param_rig()
    with pytest.raises(CATIAToolError) as info:
        tools.execute("catia_set_parameters", {"parameters": [
            {"name": p.height.Name, "value": 1}, {"name": "Label", "value": 9}]})
    assert info.value.modified is False and p.height.Value == 20.0 and part.updates == 0


def test_delete_parameter_paths():
    tools, part, _p = param_rig()
    result = tools.execute("catia_delete_parameter", {"name": "Label"})
    assert result["data"] == {"name": "Part1\\Label", "deleted": True, "old_value": "A", "old_value_string": "A"}
    assert part.Parameters.removed == ["Part1\\Label"] and part.updates == 1
    with pytest.raises(ObjectNotFound):
        tools.execute("catia_delete_parameter", {"name": "Label"})

    part.Parameters.refuse_remove = True
    with pytest.raises(CATIAToolError) as refused:
        tools.execute("catia_delete_parameter", {"name": "Draft"})
    assert refused.value.code == "PERMISSION_DENIED" and refused.value.modified is False

    tools, part, _p = param_rig(fail_updates=1)
    with pytest.raises(CATIAToolError) as broken:
        tools.execute("catia_delete_parameter", {"name": "Draft"})
    assert broken.value.code == "UPDATE_FAILED" and broken.value.modified is True

    tools, part, _p = param_rig()
    part.Parameters.Remove = lambda name: None  # CATIA accepts but removes nothing
    with pytest.raises(CATIAToolError) as no_effect:
        tools.execute("catia_delete_parameter", {"name": "Draft"})
    assert no_effect.value.code == "FEATURE_NO_EFFECT"


def test_get_parameters_is_structured_filtered_and_paged():
    tools, _part, p = param_rig()
    everything = tools.execute("catia_get_parameters", {})["data"]
    assert everything["count"] == everything["total_matching"] == 6 and not everything["truncated"]
    height = everything["parameters"][0]
    assert height == {"name": p.height.Name, "value": 20.0, "value_string": "20mm", "unit": "mm"}
    driven = everything["parameters"][-1]
    assert driven["driven_by"] == "Formula.1" and driven["formula"] == "Thickness*2"

    page = tools.execute("catia_get_parameters", {"limit": 2, "offset": 1, "details": False})["data"]
    assert [r["name"] for r in page["parameters"]] == [p.other.Name, p.angle.Name]
    assert page["truncated"] is True and "value_string" not in page["parameters"][0]

    filtered = tools.execute("catia_get_parameters", {"filter": "firstlimit", "limit": 1})
    assert filtered["data"]["total_matching"] == 2 and filtered["data"]["truncated"] is True
    none = tools.execute("catia_get_parameters", {"filter": "zzz"})
    assert none["ok"] and none["data"]["parameters"] == [] and "No parameters found" in none["message"]


def test_update_part_reports_failure_as_update_failed():
    tools, _part, _ = param_rig()
    assert tools.execute("catia_update_part", {})["data"] == {"updated": True}
    tools, _part, _ = param_rig(fail_updates=1)
    with pytest.raises(CATIAToolError) as info:
        tools.execute("catia_update_part", {})
    assert info.value.code == "UPDATE_FAILED" and info.value.modified is None


def test_inertia_is_an_envelope_with_the_same_data(monkeypatch):
    tools, _, _ = param_rig()
    monkeypatch.setattr(tools.conn, "get_active_part_body", lambda: SimpleNamespace(Name="PartBody", Shapes=Coll([1])))
    monkeypatch.setattr(tools.measure, "volume_mm3", lambda p, b: 240000.0)
    monkeypatch.setattr(tools.measure, "area_mm2", lambda p, b: 24800.0)
    monkeypatch.setattr(tools.measure, "cog_mm", lambda p, b: [50.0, 30.0, 20.0])
    monkeypatch.setattr(tools.measure, "inertia", lambda p, b: {"mass_kg": 1.8, "matrix": [1.0] * 9})
    result = tools.execute("catia_get_inertia", {"density": 7800})
    assert result["ok"] and result["effects"]["modified"] is False
    assert result["data"]["volume_mm3"] == 240000.0 and result["data"]["mass_kg"] == pytest.approx(1.872)
    assert result["data"]["center_of_gravity_mm"] == {"x": 50.0, "y": 30.0, "z": 20.0}
    assert "volume 240000 mm3" in result["message"]
    with pytest.raises(InvalidArgument):
        tools.execute("catia_get_inertia", {"density": -1})


def test_tool_definitions_are_explicit_and_valid():
    definitions = MeasurementTools(connected(App3DX())).get_tool_definitions()
    by_name = {d["name"]: d for d in definitions}
    assert {"catia_measure_between", "catia_set_parameters", "catia_delete_parameter"} <= set(by_name)
    for definition in definitions:
        Draft202012Validator.check_schema(definition["inputSchema"])
        assert definition["inputSchema"]["additionalProperties"] is False
        assert set(definition["annotations"]) == {
            "readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint",
        }
    read_only = {n for n, d in by_name.items() if d["annotations"]["readOnlyHint"]}
    assert read_only == {
        "catia_measure_distance", "catia_measure_between", "catia_get_inertia",
        "catia_get_bounding_box", "catia_get_parameters", "catia_measure_element",
    }
    assert by_name["catia_delete_parameter"]["annotations"]["destructiveHint"] is True
    assert by_name["catia_set_parameter"]["inputSchema"]["properties"]["value"]["type"] == [
        "number", "string", "boolean",
    ]
