"""Sketcher overhaul (0.4.0): catia_sketch_draw, element ids, constraints by
id, connected profiles, document binding and the computed operations.

Offline contract tests on doubles of the Sketcher object model. They prove
orchestration (what is called, in which order, what is reported), not live
CATIA behaviour.
"""

from __future__ import annotations

import math
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator

from catia_mcp.connection import PLATFORM_3DX, CATIAConnection
from catia_mcp.errors import CATIAToolError, InvalidArgument, ObjectNotFound, UnsupportedCapability
from catia_mcp.tools.sketcher import SketcherTools, analyse_profile
from tests.fakes import App3DX, Coll, Selection, make_part

# ── doubles ──


class Point2D:
    GeometricType = 2

    def __init__(self, name, x, y):
        self.Name, self.x, self.y = name, x, y
        self.Construction = True  # CreatePoint default (field-validated on V5R20)

    def _fill_GetCoordinates(self):
        return [self.x, self.y]


class Line2D:
    GeometricType = 3

    def __init__(self, name, coords):
        self.Name, self.coords = name, list(coords)
        self.StartPoint = self.EndPoint = None
        self.Construction = False

    def _fill_GetEndPoints(self):
        a = [self.StartPoint.x, self.StartPoint.y] if self.StartPoint else self.coords[0:2]
        b = [self.EndPoint.x, self.EndPoint.y] if self.EndPoint else self.coords[2:4]
        return [*a, *b]


class Circle2D:
    GeometricType = 5

    def __init__(self, name, cx, cy, radius, start=None, end=None):
        self.Name, self.center, self.Radius = name, [cx, cy], radius
        self.params = (start, end)
        self.StartPoint = self.EndPoint = self.CenterPoint = None
        self.Construction = False

    def _fill_GetCenter(self):
        return list(self.center)

    def _fill_GetEndPoints(self):
        start, end = self.params
        if start is None:
            p = [self.center[0] + self.Radius, self.center[1]]
            return [*p, *p]
        return [
            self.center[0] + self.Radius * math.cos(start),
            self.center[1] + self.Radius * math.sin(start),
            self.center[0] + self.Radius * math.cos(end),
            self.center[1] + self.Radius * math.sin(end),
        ]


class Factory2D:
    def __init__(self, sketch, *, points=True, control_points=True, projections=False):
        self.sketch = sketch
        self.poles = []
        if points:
            self.CreatePoint = lambda x, y: self._add(Point2D(self._name("Point"), x, y))
        if control_points:
            self.CreateControlPoint = self._control_point
        if projections:
            self.CreateProjections = self._projections

    def _name(self, kind):
        self.sketch.counter += 1
        return f"{kind}.{self.sketch.counter}"

    def _add(self, obj):
        self.sketch.GeometricElements.append(obj)
        return obj

    def _control_point(self, x, y):
        pole = SimpleNamespace(x=x, y=y, control=True)
        self.poles.append(pole)
        return pole

    def CreateLine(self, x1, y1, x2, y2):
        return self._add(Line2D(self._name("Line"), (x1, y1, x2, y2)))

    def CreateClosedCircle(self, cx, cy, radius):
        return self._add(Circle2D(self._name("Circle"), cx, cy, radius))

    def CreateCircle(self, cx, cy, radius, start, end):
        return self._add(Circle2D(self._name("Circle"), cx, cy, radius, start, end))

    def CreateClosedEllipse(self, cx, cy, mx, my, major, minor):
        return self._add(
            SimpleNamespace(Name=self._name("Ellipse"), GeometricType=8, args=(cx, cy, mx, my, major, minor),
                            Construction=False)
        )

    def CreateSpline(self, poles):
        return self._add(
            SimpleNamespace(Name=self._name("Spline"), GeometricType=9, poles=list(poles), Construction=False)
        )

    def _projections(self, reference):
        line = self._add(Line2D(self._name("Projection"), (0, 0, 5, 0)))
        return Coll([line])


class Constraints(Coll):
    def __init__(self):
        super().__init__()
        self.refuse: set[int] = set()
        self.refuse_mono: set[int] = set()

    def _new(self, kind, refs):
        if kind in self.refuse:
            raise RuntimeError(f"constraint type {kind} refused")
        name = f"Constraint.{self.Count + 1}"
        cst = SimpleNamespace(
            Name=name, Type=kind, refs=[r[1] for r in refs], Mode=None, ReferenceType=None,
            Dimension=SimpleNamespace(Value=None, Name=f"Part1\\Sketch.1\\{name}\\Value"),
        )
        self.append(cst)
        return cst

    def AddMonoEltCst(self, kind, ref):
        if kind in self.refuse_mono:
            raise RuntimeError("mono form refused")
        return self._new(kind, [ref])

    def AddBiEltCst(self, kind, ref1, ref2):
        return self._new(kind, [ref1, ref2])

    def AddTriEltCst(self, kind, ref1, ref2, ref3):
        return self._new(kind, [ref1, ref2, ref3])


class Sketch:
    def __init__(self, name, **factory_options):
        self.Name = name
        self.counter = 0
        self.GeometricElements = Coll()
        self.Constraints = Constraints()
        self.AbsoluteAxis = SimpleNamespace(
            Origin=Point2D("Origin", 0, 0),
            HorizontalReference=Line2D("HDirection", (0, 0, 1, 0)),
            VerticalReference=Line2D("VDirection", (0, 0, 0, 1)),
        )
        self.factory = Factory2D(self, **factory_options)
        self.opened = self.closed = 0
        self.open_results: list = []

    def OpenEdition(self):
        self.opened += 1
        if self.open_results:
            return self.open_results.pop(0)
        return self.factory

    def CloseEdition(self):
        self.closed += 1

    def _fill_GetAbsoluteAxisData(self):
        return [0, 0, 5, 1, 0, 0, 0, 1, 0]


class Rig:
    def __init__(self, **factory_options):
        self.app = App3DX()
        self.part = self.make_part("Part1", factory_options)
        self.editor = self.app.open_editor(self.part, "Part1")
        self.editor.Selection = Selection()
        self.deleted: list = []
        self.editor.Selection.Delete = lambda: self.deleted.extend(self.editor.Selection.items)
        self.conn = CATIAConnection(platform=PLATFORM_3DX)
        self.conn.app = self.app
        self.conn.platform = PLATFORM_3DX
        self.tools = SketcherTools(self.conn)

    def make_part(self, name, factory_options=None):
        part = make_part(name)
        part.CreateReferenceFromObject = lambda obj: ("ref", obj)
        part.OriginElements = SimpleNamespace(PlaneXY="xy", PlaneYZ="yz", PlaneZX="zx")
        part.updated = []
        part.UpdateObject = part.updated.append
        part.sketches = []
        part.formulas = []

        def formula(name, comment, target, body):
            part.formulas.append((name, target, body))
            return SimpleNamespace(Name=name)

        part.Relations = SimpleNamespace(CreateFormula=formula)

        def add(ref):
            sketch = Sketch(f"Sketch.{len(part.sketches) + 1}", **(factory_options or {}))
            part.sketches.append(sketch)
            part.MainBody.Sketches.append(sketch)
            return sketch

        part.MainBody.Sketches.Add = add
        return part

    @property
    def sketch(self) -> Sketch:
        return self.part.sketches[-1]

    def call(self, name, **arguments):
        return self.tools.execute(name, arguments)

    def draw(self, **arguments):
        return self.call("catia_sketch_draw", **arguments)


def names(sketch, kind):
    return [e.Name for e in sketch.GeometricElements.items if e.Name.startswith(kind)]


# ── catia_sketch_draw ──


def test_one_call_creates_draws_constrains_and_closes():
    rig = Rig()
    result = rig.draw(
        plane="xy",
        entities=[
            {"type": "centered_rectangle", "id": "plate", "width": 100, "height": 60},
            {"type": "circle", "id": "hole", "cx": 20, "cy": 0, "radius": 4},
        ],
        constraints=[
            {"type": "diameter", "refs": ["hole"], "value": 8},
            {"type": "distance", "refs": ["hole.center", "plate.left"], "value": 70},
            {"type": "coincident", "refs": ["plate.bottom.start", "origin"]},
        ],
        close=True,
    )
    assert result["ok"] and result["code"] == "OK" and result["effects"]["modified"] is True
    data = result["data"]
    assert data["sketch"] == "Sketch.1" and data["sketch_created"] and data["closed"]
    assert data["open"] is False
    plate, hole = data["entities"]
    assert set(plate["parts"]) == {"bottom", "right", "top", "left"}
    assert plate["connected"] is True and len(plate["points"]) == 4
    assert hole["id"] == hole["ids"][0] == "Circle.9"
    assert [c["type"] for c in data["constraints"]] == ["diameter", "distance", "coincident"]
    diameter = data["constraints"][0]
    assert diameter["radius_mm"] == 4 and diameter["value_readback_mm"] == 4
    assert "radius" in diameter["stored_as"]
    assert data["profile"]["closed"] is True and data["profile"]["contour_count"] == 2
    status = data["constraint_status"]
    assert status["state"] == "unknown" and "reason" in status  # never guessed
    assert status["estimate"]["state"] in ("under", "iso", "over")
    sketch = rig.sketch
    assert sketch.closed == 1 and rig.part.updated == [sketch]
    assert rig.conn.open_sketch is None and rig.conn.last_closed_sketch == "Sketch.1"
    assert data["axis"]["origin_mm"] == [0, 0, 5]


def test_rectangle_is_connected_with_orientation_and_both_dimensions():
    rig = Rig()
    result = rig.draw(plane="xy", entities=[{"type": "rectangle", "x1": 10, "y1": 5, "x2": 0, "y2": 0}])
    sketch = rig.sketch
    lines = [e for e in sketch.GeometricElements.items if isinstance(e, Line2D)]
    assert len(lines) == 4
    # Consecutive lines share one point object: the profile cannot open.
    for k, line in enumerate(lines):
        assert line.EndPoint is lines[(k + 1) % 4].StartPoint is not None
    kinds = [c.Type for c in sketch.Constraints.items]
    assert kinds == [5, 5, 10, 13, 10, 13]  # field-proven dimensions first
    assert [c.Dimension.Value for c in sketch.Constraints.items[:2]] == [10, 5]
    entity = result["data"]["entities"][0]
    assert entity["width_mm"] == 10 and entity["height_mm"] == 5
    assert entity["parts"]["bottom"] == lines[0].Name
    assert lines[0].coords == [0, 0, 10, 0]  # corners normalised: bottom is the low edge
    # 4 points (8) - 4 orientation - 2 dimensions = 2: free to translate.
    assert result["data"]["constraint_status"]["estimate"]["free_degrees_of_freedom"] == 2


def test_rectangle_without_point_support_falls_back_and_says_so():
    rig = Rig(points=False)
    result = rig.draw(plane="xy", entities=[{"type": "rectangle", "x1": 0, "y1": 0, "x2": 10, "y2": 5}])
    entity = result["data"]["entities"][0]
    assert entity["connected"] is False
    assert [c.Type for c in rig.sketch.Constraints.items] == [5, 5]
    assert any("unconnected" in w for w in result["warnings"])


def test_every_entity_type_draws_and_reports_ids():
    rig = Rig()
    result = rig.draw(
        plane="zx",
        entities=[
            {"type": "line", "x1": 0, "y1": 0, "x2": 10, "y2": 0},
            {"type": "polyline", "points": [[0, 10], [5, 15], [10, 10]]},
            {"type": "arc", "start": [1, 0], "mid": [0, 1], "end": [-1, 0]},
            {"type": "arc", "cx": 0, "cy": 0, "start": [2, 0], "end": [0, 2], "clockwise": True},
            {"type": "arc", "cx": 0, "cy": 0, "radius": 3, "start_angle": 350, "end_angle": 10},
            {"type": "ellipse", "major_radius": 8, "minor_radius": 3, "angle": 90},
            {"type": "slot", "x1": 0, "y1": 30, "x2": 20, "y2": 30, "width": 6},
            {"type": "polygon", "sides": 6, "radius": 10, "cx": 50},
            {"type": "spline", "points": [[0, 40], [5, 45], [10, 40]], "closed": True},
            {"type": "point", "x": 1, "y": 2},
            {"type": "circle", "radius": 2, "construction": True},
        ],
    )
    data = result["data"]
    by_ref = {e["ref"]: e for e in data["entities"]}
    assert data["plane"] == "zx" and data["open"] is True
    assert list(by_ref["e2"]["parts"]) == ["1", "2"] and by_ref["e2"]["closed"] is False
    three_point = by_ref["e3"]
    assert three_point["center_mm"] == [0, 0] and three_point["radius_mm"] == 1
    assert three_point["start_mm"] == [1, 0] and three_point["end_mm"][0] == -1
    assert "reversed" not in three_point  # start -> mid -> end runs counter-clockwise
    # Clockwise from (2,0) to (0,2): start / end stay the caller's; CATIA
    # stores the arc counter-clockwise from (0,2) to (2,0).
    assert by_ref["e4"]["start_mm"] == [2, 0] and by_ref["e4"]["end_mm"] == [0, 2]
    assert by_ref["e4"]["reversed"] is True
    assert by_ref["e4"]["ccw_start_mm"] == [0, 2] and by_ref["e4"]["ccw_end_mm"] == [2, 0]
    arcs = [e for e in rig.sketch.GeometricElements.items if isinstance(e, Circle2D) and e.params[0] is not None]
    wrapped = next(a for a in arcs if a.Radius == 3)
    assert wrapped.params[1] > wrapped.params[0]  # 350 -> 10 deg wraps past 0
    assert set(by_ref["e7"]["parts"]) == {"line1", "line2", "arc1", "arc2"}
    assert [c["type"] for c in by_ref["e7"]["constraints"]] == ["tangent"] * 4
    assert len(by_ref["e8"]["parts"]) == 6 and by_ref["e8"]["closed"] is True
    spline = next(e for e in rig.sketch.GeometricElements.items if e.GeometricType == 9)
    assert len(spline.poles) == 4 and all(p.control for p in spline.poles)
    assert (spline.poles[0].x, spline.poles[0].y) == (spline.poles[-1].x, spline.poles[-1].y)
    assert "not tangent-continuous" in by_ref["e9"]["closure"]
    point = next(e for e in rig.sketch.GeometricElements.items if e.Name == by_ref["e10"]["id"])
    assert point.Construction is False  # hole / user-pattern positions need standard points
    circle = next(e for e in rig.sketch.GeometricElements.items if e.Name == by_ref["e11"]["id"])
    assert circle.Construction is True and by_ref["e11"]["construction"] is True
    # The open line and polyline leave open ends; construction geometry is ignored.
    assert data["profile"]["closed"] is False and data["profile"]["open_end_count"] > 0


@pytest.mark.parametrize(
    "arguments, fragment",
    [
        ({"entities": [{"type": "circle", "radius": 2, "width": 3}]}, "width"),
        ({"entities": [{"type": "line", "x1": 0, "y1": 0, "x2": 0, "y2": 0}]}, "coincide"),
        ({"entities": [{"type": "arc", "start": [0, 0], "mid": [1, 1], "end": [2, 2]}]}, "collinear"),
        ({"entities": [{"type": "ellipse", "major_radius": 1, "minor_radius": 2}]}, "minor_radius"),
        ({"entities": [{"type": "circle", "radius": 1, "id": "a"}, {"type": "point", "x": 0, "y": 0, "id": "a"}]},
         "used twice"),
        ({"entities": [{"type": "circle", "radius": 1}],
          "constraints": [{"type": "radius", "refs": ["e1"]}]}, "requires a 'value'"),
        ({"entities": [{"type": "circle", "radius": 1}],
          "constraints": [{"type": "tangent", "refs": ["e1", "e2"]}]}, "not an entity of this call"),
        ({"entities": [{"type": "rectangle", "x1": 0, "y1": 0, "x2": 1, "y2": 1}],
          "constraints": [{"type": "horizontal", "refs": ["e1"]}]}, "composite"),
        ({"entities": [{"type": "circle", "radius": 1}],
          "constraints": [{"type": "horizontal", "refs": ["e1"], "value": 3}]}, "takes no 'value'"),
        ({}, "Nothing to do"),
    ],
)
def test_everything_is_validated_before_anything_is_created(arguments, fragment):
    rig = Rig()
    with pytest.raises(InvalidArgument, match=fragment) as info:
        rig.draw(plane="xy", **arguments) if arguments else rig.draw()
    assert info.value.modified is False
    assert rig.part.sketches == []  # not even the sketch


def test_refused_constraint_fails_the_call_but_keeps_the_geometry():
    rig = Rig()
    rig.call("catia_create_sketch", plane="xy")
    rig.sketch.Constraints.refuse = {4}
    result = rig.draw(
        entities=[{"type": "circle", "radius": 5}, {"type": "line", "x1": -9, "y1": 5, "x2": 9, "y2": 5}],
        constraints=[
            {"type": "tangent", "refs": ["e1", "e2"]},
            {"type": "radius", "refs": ["e1"], "value": 5},
        ],
        close=True,
    )
    assert result["ok"] is False and result["code"] == "CONSTRAINT_FAILED"
    assert result["effects"]["modified"] is True
    data = result["data"]
    assert data["failed_constraints"][0]["index"] == 0 and "refused" in data["failed_constraints"][0]["error"]
    assert [c["type"] for c in data["constraints"]] == ["radius"]
    assert len(data["entities"]) == 2
    assert data["open"] is True and rig.sketch.closed == 0  # left open for the repair


def test_draw_into_the_open_sketch_checks_existing_ids_first():
    rig = Rig()
    rig.call("catia_create_sketch", plane="xy")
    line = rig.call("catia_sketch_line", x1=0, y1=0, x2=10, y2=0)["data"]["id"]
    with pytest.raises(ObjectNotFound) as info:
        rig.draw(
            entities=[{"type": "circle", "radius": 1}],
            constraints=[{"type": "tangent", "refs": ["e1", "Line.99"]}],
        )
    assert info.value.modified is False and names(rig.sketch, "Circle") == []
    result = rig.draw(
        entities=[{"type": "circle", "radius": 1}],
        constraints=[{"type": "tangent", "refs": ["e1", line]}],
    )
    assert result["ok"] and result["data"]["sketch_created"] is False


def test_draw_without_an_open_sketch_is_object_not_found():
    rig = Rig()
    with pytest.raises(ObjectNotFound):
        rig.draw(entities=[{"type": "circle", "radius": 1}])


# ── ids and constraints ──


def test_single_entity_tools_return_ids_that_constraints_accept():
    rig = Rig()
    rig.call("catia_create_sketch", plane="xy")
    line = rig.call("catia_sketch_line", x1=0, y1=0, x2=10, y2=0)
    circle = rig.call("catia_sketch_circle", cx=5, cy=5, radius=2)
    assert line["data"]["id"] == "Line.1" and circle["data"]["id"] == "Circle.2"
    assert "Line created from (0, 0) to (10, 0) mm" in line["message"]

    horizontal = rig.call("catia_sketch_constraint", type="horizontal", refs=["Line.1"])
    assert horizontal["data"]["constraint"]["name"] == "Constraint.1"
    length = rig.call("catia_sketch_constraint", type="distance", refs=["Line.1"], value=10)
    assert length["data"]["constraint"]["type"] == "length"  # one element: a length
    assert rig.sketch.Constraints.items[-1].Type == 5

    # A point of an element, and the sketch origin.
    rig.call("catia_sketch_constraint", type="coincident", refs=["Line.1.start", "origin"])
    cst = rig.sketch.Constraints.items[-1]
    assert cst.Type == 2 and cst.refs[0] is rig.sketch.GeometricElements.Item("Line.1").StartPoint
    assert cst.refs[1] is rig.sketch.AbsoluteAxis.Origin
    # The centre of a circle gets a point object on demand.
    rig.call("catia_sketch_constraint", type="distance", refs=["Circle.2.center", "h_axis"], value=5)
    assert rig.sketch.GeometricElements.Item("Circle.2").CenterPoint is not None

    angle = rig.call("catia_sketch_constraint", type="angle", refs=["Line.1", "v_axis"], value=90)
    assert angle["data"]["constraint"]["value_deg"] == 90 and "90 deg" in angle["message"]
    fixed = rig.call("catia_sketch_constraint", type="fix", refs=["Circle.2"])
    assert rig.sketch.Constraints.items[-1].ReferenceType == 1 and fixed["ok"]


def test_symmetric_midpoint_and_concentric_use_the_documented_types():
    rig = Rig()
    rig.draw(
        plane="xy",
        entities=[
            {"type": "line", "id": "a", "x1": -5, "y1": 0, "x2": -5, "y2": 9},
            {"type": "line", "id": "b", "x1": 5, "y1": 0, "x2": 5, "y2": 9},
            {"type": "circle", "id": "c1", "radius": 2},
            {"type": "circle", "id": "c2", "radius": 4},
            {"type": "point", "id": "p", "x": 0, "y": 4},
        ],
        constraints=[
            {"type": "symmetric", "refs": ["a", "b", "v_axis"]},
            {"type": "concentric", "refs": ["c1", "c2"]},
            {"type": "midpoint", "refs": ["p", "a"]},
            {"type": "parallel", "refs": ["a", "b"]},
            {"type": "perpendicular", "refs": ["a", "h_axis"]},
        ],
    )
    assert [c.Type for c in rig.sketch.Constraints.items] == [15, 3, 16, 8, 11]
    assert len(rig.sketch.Constraints.items[0].refs) == 3


def test_horizontal_falls_back_to_the_axis_form():
    rig = Rig()
    rig.call("catia_create_sketch", plane="xy")
    rig.call("catia_sketch_line", x1=0, y1=0, x2=10, y2=0)
    rig.sketch.Constraints.refuse_mono = {10}
    result = rig.call("catia_sketch_constraint", type="horizontal", refs=["Line.1"])
    cst = rig.sketch.Constraints.items[-1]
    assert cst.refs[1] is rig.sketch.AbsoluteAxis.HorizontalReference
    assert result["data"]["constraint"]["form"] == "against the sketch axis"


def test_equal_dimensions_both_and_links_them_with_a_formula():
    rig = Rig()
    rig.draw(
        plane="xy",
        entities=[
            {"type": "line", "x1": 0, "y1": 0, "x2": 8, "y2": 0},
            {"type": "line", "x1": 0, "y1": 5, "x2": 3, "y2": 5},
        ],
    )
    result = rig.call("catia_sketch_constraint", type="equal", refs=["Line.1", "Line.2"])
    created = result["data"]["constraint"]
    assert created["linked"] is True and created["value_mm"] == 8 and created["dimension"] == "length"
    first, second = rig.sketch.Constraints.items
    assert (first.Type, second.Type) == (5, 5) and second.Dimension.Value == 8
    _, target, body = rig.part.formulas[0]
    assert target is second.Dimension and body == f"`{first.Dimension.Name}`"


def test_equal_without_formula_support_is_not_reported_as_linked():
    rig = Rig()
    rig.draw(plane="xy", entities=[{"type": "circle", "radius": 2}, {"type": "circle", "cx": 9, "radius": 3}])

    def refuse(*args):
        raise RuntimeError("no knowledgeware licence")

    rig.part.Relations.CreateFormula = refuse
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_sketch_constraint", type="equal", refs=["Circle.1", "Circle.2"])
    assert info.value.code == "UNSUPPORTED_CAPABILITY" and info.value.modified is True
    assert "not linked" in str(info.value)
    with pytest.raises(UnsupportedCapability) as mixed:
        rig.call("catia_sketch_constraint", type="equal", refs=["Circle.1", "h_axis"])
    assert mixed.value.modified is False


def test_constraint_failures_are_typed():
    rig = Rig()
    rig.call("catia_create_sketch", plane="xy")
    rig.call("catia_sketch_line", x1=0, y1=0, x2=10, y2=0)
    with pytest.raises(ObjectNotFound) as missing:
        rig.call("catia_sketch_constraint", type="horizontal", refs=["Line.7"])
    assert missing.value.modified is False
    with pytest.raises(InvalidArgument, match="no 'center' point"):
        rig.call("catia_sketch_constraint", type="coincident", refs=["Line.1.center", "origin"])
    with pytest.raises(InvalidArgument, match="2 reference"):
        rig.call("catia_sketch_constraint", type="tangent", refs=["Line.1"])
    with pytest.raises(InvalidArgument, match="not both"):
        rig.call("catia_sketch_constraint", type="horizontal", refs=["Line.1"], geometry_index_1=1)
    rig.sketch.Constraints.refuse = {13}
    with pytest.raises(CATIAToolError) as refused:
        rig.call("catia_sketch_constraint", type="vertical", refs=["Line.1"])
    assert refused.value.code == "CONSTRAINT_FAILED" and refused.value.modified is None
    assert rig.sketch.Constraints.Count == 0


def test_deprecated_index_addressing_still_works_and_says_so():
    rig = Rig()
    rig.call("catia_create_sketch", plane="xy")
    rig.call("catia_sketch_circle", radius=3)
    result = rig.call("catia_sketch_constraint", type="radius", geometry_index_1=1, value=3)
    assert result["data"]["constraint"]["refs"] == ["Circle.1"]
    assert any("deprecated" in w for w in result["warnings"])
    with pytest.raises(ObjectNotFound):
        rig.call("catia_sketch_constraint", type="radius", geometry_index_1=9, value=3)


def test_get_geometry_lists_ids_coordinates_constraints_and_profile():
    rig = Rig()
    rig.draw(
        plane="xy",
        entities=[{"type": "rectangle", "x1": 0, "y1": 0, "x2": 10, "y2": 5}, {"type": "circle", "radius": 1}],
    )
    result = rig.call("catia_sketch_get_geometry")
    assert result["effects"]["modified"] is False
    data = result["data"]
    by_id = {e["id"]: e for e in data["elements"]}
    assert by_id["Line.5"] == {
        "id": "Line.5", "index": 5, "name": "Line.5", "type": "line", "geometric_type": 3,
        "construction": False, "start_mm": [0, 0], "end_mm": [10, 0], "length_mm": 10,
        "start_point": "Point.1", "end_point": "Point.2",
    }
    assert by_id["Circle.9"]["radius_mm"] == 1 and by_id["Circle.9"]["closed"] is True
    assert by_id["Point.1"]["type"] == "point" and by_id["Point.1"]["x_mm"] == 0
    assert data["count"] == data["total"] == 9 and data["truncated"] is False
    assert [c["type"] for c in data["constraints"]][:2] == ["length", "length"]
    assert data["constraints"][0]["value"] == 10
    assert data["profile"]["closed"] is True and "read back" in data["profile"]["basis"]
    limited = rig.call("catia_sketch_get_geometry", limit=3, coordinates=False)["data"]
    assert limited["truncated"] is True and "profile" not in limited


def test_reopened_sketch_resolves_ids_by_name_and_makes_no_estimate():
    rig = Rig()
    rig.draw(plane="xy", entities=[{"type": "line", "x1": 0, "y1": 0, "x2": 10, "y2": 0}], close=True)
    with pytest.raises(ObjectNotFound):
        rig.call("catia_open_sketch", sketch_name="Sketch.9")
    opened = rig.call("catia_open_sketch", sketch_name="Sketch.1")
    assert opened["data"]["element_count"] == 1 and rig.conn.open_sketch is rig.sketch
    result = rig.call("catia_sketch_constraint", type="length", refs=["Line.1"], value=12)
    assert result["ok"] and "estimate" not in result["data"]["constraint_status"]
    closed = rig.call("catia_close_sketch")
    assert closed["data"]["closed"] is True and rig.sketch.closed == 2


# ── open sketch lifecycle and document binding ──


def test_drawing_into_another_document_is_refused():
    rig = Rig()
    rig.call("catia_create_sketch", plane="xy")
    other = rig.make_part("Part2")
    rig.app.open_editor(other, "Part2")  # the user activates another part
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_sketch_line", x1=0, y1=0, x2=1, y2=1)
    assert info.value.code == "ACTIVE_DOCUMENT_CHANGED" and info.value.modified is False
    assert rig.sketch.GeometricElements.Count == 0 and other.sketches == []
    with pytest.raises(CATIAToolError) as batch:
        rig.draw(entities=[{"type": "circle", "radius": 1}])
    assert batch.value.code == "ACTIVE_DOCUMENT_CHANGED"
    # The sketch is not dropped: back in its document, drawing continues.
    rig.app.Windows.Item(1).Activate()
    assert rig.call("catia_sketch_line", x1=0, y1=0, x2=1, y2=1)["ok"]
    # Closing is allowed from anywhere and updates the owning part.
    rig.app.Windows.Item(2).Activate()
    rig.call("catia_close_sketch")
    assert rig.sketch.closed == 1 and rig.part.updated == [rig.sketch] and other.updated == []


def test_reset_closes_the_sketch_it_drops():
    rig = Rig()
    rig.call("catia_create_sketch", plane="xy")
    sketch = rig.sketch
    rig.tools.reset_session_state()
    assert sketch.closed == 1 and rig.part.updated == [sketch]
    assert rig.conn.open_sketch is None and rig.tools._active_sketch is None
    with pytest.raises(ObjectNotFound):
        rig.call("catia_sketch_line", x1=0, y1=0, x2=1, y2=1)

    # A dead proxy (CATIA reconnected) must not make the reset fail.
    rig.call("catia_create_sketch", plane="xy")

    def dead():
        raise RuntimeError("RPC server unavailable")

    rig.sketch.CloseEdition = dead
    rig.tools.reset_session_state()
    assert rig.tools._active_sketch is None


def test_create_sketch_closes_the_one_left_open():
    rig = Rig()
    rig.call("catia_create_sketch", plane="xy")
    first = rig.sketch
    result = rig.call("catia_create_sketch", plane="yz")
    assert first.closed == 1 and result["data"]["closed_previous_sketch"] == "Sketch.1"
    assert any("still open" in w for w in result["warnings"])
    assert rig.conn.open_sketch is rig.sketch is not first
    with pytest.raises(InvalidArgument):
        rig.call("catia_create_sketch", plane="top")


def test_failed_first_open_edition_does_not_leave_an_orphan_unreported():
    rig = Rig()
    original = rig.part.MainBody.Sketches.Add

    def add(ref):
        sketch = original(ref)
        if len(rig.part.sketches) == 1:
            sketch.open_results = [None]  # V5-6R2020: first OpenEdition returns None
        return sketch

    rig.part.MainBody.Sketches.Add = add
    result = rig.call("catia_create_sketch", plane="xy")
    assert result["data"]["sketch"] == "Sketch.2"
    assert rig.deleted == [rig.part.sketches[0]]  # the empty first sketch was removed
    assert result["warnings"] == []


def test_close_paths_success_already_closed_and_failure():
    rig = Rig()
    rig.draw(plane="xy", entities=[{"type": "line", "x1": 0, "y1": 0, "x2": 5, "y2": 0}])
    closed = rig.call("catia_close_sketch")
    assert closed["data"]["profile"]["closed"] is False
    assert any("not closed" in w for w in closed["warnings"])
    with pytest.raises(ObjectNotFound):
        rig.call("catia_close_sketch")

    rig.call("catia_create_sketch", plane="xy")
    rig.conn.open_sketch = None  # Part Design closed it before a pad
    again = rig.call("catia_close_sketch")
    assert again["data"]["already_closed"] is True and again["effects"]["modified"] is False
    assert "already closed" in again["message"] and rig.sketch.closed == 0

    rig.call("catia_create_sketch", plane="xy")
    rig.part.UpdateObject = lambda obj: (_ for _ in ()).throw(RuntimeError("over-constrained"))
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_close_sketch")
    assert info.value.code == "UPDATE_FAILED" and info.value.modified is True
    assert rig.conn.open_sketch is None


# ── operations ──


def _rectangle(rig):
    data = rig.draw(
        plane="xy",
        entities=[{"type": "rectangle", "x1": 0, "y1": 0, "x2": 20, "y2": 10, "dimensions": False}],
    )["data"]
    return data["entities"][0]


def test_corner_rounds_a_shared_corner_and_shortens_both_lines():
    rig = Rig()
    parts = _rectangle(rig)["parts"]
    bottom = rig.sketch.GeometricElements.Item(parts["bottom"])
    right = rig.sketch.GeometricElements.Item(parts["right"])
    old_corner = bottom.EndPoint
    result = rig.call("catia_sketch_operation", operation="corner",
                      refs=[parts["bottom"], parts["right"]], radius=2)
    data = result["data"]
    assert data["center_mm"] == [18, 2] and data["tangent_points_mm"] == [[18, 0], [20, 2]]
    arc = rig.sketch.GeometricElements.Item(data["arc"])
    assert arc.Radius == 2 and arc.StartPoint is bottom.EndPoint and arc.EndPoint is right.StartPoint
    assert (bottom.EndPoint.x, bottom.EndPoint.y) == (18, 0) and bottom.EndPoint is not old_corner
    assert old_corner.Name in data["old_corner_points_made_construction"]
    assert [c.Type for c in rig.sketch.Constraints.items][-2:] == [4, 4]
    assert data["profile"]["closed"] is True  # still one closed contour


def test_corner_is_refused_before_any_change_when_it_cannot_fit():
    rig = Rig()
    parts = _rectangle(rig)["parts"]
    before = rig.sketch.GeometricElements.Count
    with pytest.raises(InvalidArgument, match="radius"):
        rig.call("catia_sketch_operation", operation="corner",
                 refs=[parts["bottom"], parts["right"]], radius=10)
    with pytest.raises(InvalidArgument, match="share"):
        rig.call("catia_sketch_operation", operation="corner",
                 refs=[parts["bottom"], parts["top"]], radius=1)
    with pytest.raises(UnsupportedCapability):
        rig.call("catia_sketch_operation", operation="corner", refs=[parts["bottom"], "h_axis"], radius=1)
    assert rig.sketch.GeometricElements.Count == before


def test_offset_mirror_and_trim_are_computed_from_coordinates():
    rig = Rig()
    rig.draw(
        plane="xy",
        entities=[
            {"type": "line", "id": "l", "x1": 2, "y1": 0, "x2": 2, "y2": 10},
            {"type": "circle", "id": "c", "cx": 5, "cy": 5, "radius": 2},
            {"type": "arc", "id": "a", "cx": 8, "cy": 0, "radius": 1, "start_angle": 0, "end_angle": 90},
            {"type": "line", "id": "cut", "x1": 0, "y1": 4, "x2": 9, "y2": 4},
        ],
    )
    offset = rig.call("catia_sketch_operation", operation="offset", refs=["Line.1", "Circle.2"], distance=1)
    copy_line, copy_circle = (rig.sketch.GeometricElements.Item(i) for i in offset["data"]["created"])
    assert copy_line.coords == [1, 0, 1, 10]  # left of the upward direction
    assert copy_circle.Radius == 3
    with pytest.raises(InvalidArgument, match="leaves no circle"):
        rig.call("catia_sketch_operation", operation="offset", refs=["Circle.2"], distance=-2)

    mirror = rig.call("catia_sketch_operation", operation="mirror",
                      refs=["Line.1", "Circle.2", "Circle.3"], axis="v_axis")
    line, circle, arc = (rig.sketch.GeometricElements.Item(i) for i in mirror["data"]["created"])
    assert line.coords == [-2, 0, -2, 10] and circle.center == [-5, 5]
    ends = arc._fill_GetEndPoints()
    assert [round(v, 6) for v in ends] == [-8, 1, -9, 0]  # sense reversed, still CCW
    assert mirror["data"]["symmetry_constrained"] == [line.Name]
    assert rig.sketch.Constraints.items[-1].Type == 15

    trim = rig.call("catia_sketch_operation", operation="trim", refs=["Line.1", "Line.4"], end="end")
    assert trim["data"]["intersection_mm"] == [2, 4] and trim["data"]["length_mm"] == 4
    assert rig.sketch.GeometricElements.Item("Line.1").EndPoint.y == 4
    same = rig.call("catia_sketch_operation", operation="trim", refs=["Line.1", "Line.4"], end="end")
    assert same["data"]["changed"] is False and same["data"]["created"] == []  # no effect
    with pytest.raises(InvalidArgument, match="parallel"):
        rig.call("catia_sketch_operation", operation="trim", refs=["Line.1", "v_axis"])
    with pytest.raises(UnsupportedCapability):
        rig.call("catia_sketch_operation", operation="offset",
                 refs=["Line.1", trim["data"]["created"][0]], distance=1)


def test_operation_rejects_arguments_of_other_operations():
    rig = Rig()
    rig.call("catia_create_sketch", plane="xy")
    with pytest.raises(InvalidArgument, match="radius"):
        rig.call("catia_sketch_operation", operation="offset", refs=["Line.1"], distance=1, radius=2)
    with pytest.raises(InvalidArgument, match="distance"):
        rig.call("catia_sketch_operation", operation="offset", refs=["Line.1"])
    with pytest.raises(InvalidArgument, match="axis"):
        rig.call("catia_sketch_operation", operation="mirror", refs=["Line.1"])


def test_projection_is_feature_detected():
    plane = SimpleNamespace(Name="Plane.1")
    geoset = SimpleNamespace(Name="Set", HybridShapes=Coll([plane]), HybridSketches=Coll(), HybridBodies=Coll())

    rig = Rig()
    rig.part.HybridBodies = Coll([geoset])
    rig.call("catia_create_sketch", plane="xy")
    with pytest.raises(UnsupportedCapability, match="CreateProjection") as info:
        rig.call("catia_sketch_operation", operation="project", refs=["Plane.1"])
    assert info.value.modified is False and rig.sketch.GeometricElements.Count == 0

    rig = Rig(projections=True)
    rig.part.HybridBodies = Coll([geoset])
    rig.call("catia_create_sketch", plane="xy")
    with pytest.raises(ObjectNotFound):
        rig.call("catia_sketch_operation", operation="project", refs=["Missing"])
    result = rig.call("catia_sketch_operation", operation="project", refs=["Plane.1"], construction=True)
    created = result["data"]["created"]
    assert created == ["Projection.1"] and result["data"]["by_source"] == {"Plane.1": created}
    assert rig.sketch.GeometricElements.Item("Projection.1").Construction is True
    with pytest.raises(UnsupportedCapability):
        rig.call("catia_sketch_operation", operation="intersect", refs=["Plane.1"])


# ── pure helpers and schemas ──


def test_profile_analysis():
    square = [
        {"kind": "line", "start": [0, 0], "end": [1, 0]},
        {"kind": "line", "start": [1, 0], "end": [1, 1]},
        {"kind": "line", "start": [1, 1], "end": [0, 1]},
        {"kind": "line", "start": [0, 1], "end": [0, 0]},
    ]
    assert analyse_profile(square, "t")["closed"] is True
    opened = analyse_profile(square[:3], "t")
    assert opened["closed"] is False and opened["open_end_count"] == 2
    branch = analyse_profile([*square, {"kind": "line", "start": [0, 0], "end": [5, 5]}], "t")
    assert branch["closed"] is False and branch["branch_point_count"] == 1
    assert analyse_profile([{"kind": "circle", "closed": True}], "t")["closed"] is True
    assert analyse_profile([{"kind": "spline"}], "t")["closed"] is None  # not readable: not guessed
    assert analyse_profile([], "t")["closed"] is False


def test_tool_definitions_are_explicit_and_valid():
    definitions = SketcherTools(CATIAConnection()).get_tool_definitions()
    by_name = {d["name"]: d for d in definitions}
    assert {"catia_sketch_draw", "catia_sketch_operation", "catia_open_sketch"} <= set(by_name)
    for definition in definitions:
        Draft202012Validator.check_schema(definition["inputSchema"])
        assert definition["inputSchema"]["additionalProperties"] is False
        assert set(definition["annotations"]) == {
            "readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint",
        }
    assert by_name["catia_sketch_get_geometry"]["annotations"]["readOnlyHint"] is True
    assert "DEPRECATED" in by_name["catia_sketch_constraint"]["description"]
    constraint = by_name["catia_sketch_constraint"]["inputSchema"]["properties"]
    assert {"concentric", "equal", "symmetric", "diameter"} <= set(constraint["type"]["enum"])
    assert set(SketcherTools.CORE) <= set(by_name)


# ── Review fixes: batch failure context, arc point roles, real connectivity ──


def test_draw_typed_entity_failure_reports_what_was_drawn_and_skipped():
    rig = Rig()
    rig.call("catia_create_sketch", plane="xy")
    real = rig.tools._new_line

    def second_line_fails(*args, **kwargs):
        if len(names(rig.sketch, "Line")) == 1:
            raise UnsupportedCapability("this release cannot draw that line")
        return real(*args, **kwargs)

    rig.tools._new_line = second_line_fails
    with pytest.raises(UnsupportedCapability) as info:
        rig.draw(
            entities=[
                {"type": "circle", "radius": 3},
                {"type": "polyline", "points": [[0, 0], [10, 0], [10, 5]]},
                {"type": "circle", "id": "late", "cx": 5, "cy": 2, "radius": 1},
            ],
            constraints=[{"type": "concentric", "refs": ["e1", "late"]}],
            close=True,
        )
    error = info.value
    text = str(error)
    assert error.code == "UNSUPPORTED_CAPABILITY" and error.modified is True
    assert text.startswith("entities[1] (polyline): this release cannot draw that line")
    assert "Drawn before it: Circle.1" in text
    assert "(late) were not attempted" in text
    assert "None of the 1 constraint(s) was attempted" in text
    assert "still open and was not closed" in text
    data = error.data
    assert data["failed_entity_index"] == 1 and data["open"] is True
    assert data["failed_entity"] == {"ref": "e2", "type": "polyline"}
    assert [e["id"] for e in data["entities"]] == ["Circle.1"]
    # The failing entity's own leftovers are named, not hidden.
    assert data["partial_element_ids"] == ["Point.2", "Point.3", "Point.4", "Line.5"]
    assert "Line.5" in text
    assert data["not_attempted_entities"] == ["late"] and data["not_attempted_constraints"] == 1
    assert rig.sketch.closed == 0 and rig.conn.open_sketch is not None
    assert rig.sketch.Constraints.Count == 0


def test_draw_untyped_entity_failure_carries_the_same_account():
    rig = Rig()
    rig.call("catia_create_sketch", plane="xy")
    rig.sketch.factory.CreateClosedEllipse = lambda *a: (_ for _ in ()).throw(RuntimeError("E_FAIL"))
    with pytest.raises(CATIAToolError) as info:
        rig.draw(
            entities=[
                {"type": "point", "x": 1, "y": 1},
                {"type": "ellipse", "major_radius": 4, "minor_radius": 2},
                {"type": "point", "x": 2, "y": 2},
            ]
        )
    assert "Drawing entities[1] (ellipse) failed: E_FAIL" in str(info.value)
    assert "entities[2..2] (e3) were not attempted" in str(info.value)
    data = info.value.data
    assert data["failed_entity_index"] == 1 and data["not_attempted_entities"] == ["e3"]
    assert data["partial_element_ids"] == [] and info.value.modified is True


def test_refused_rectangle_dimension_does_not_abort_the_list():
    rig = Rig()
    rig.call("catia_create_sketch", plane="xy")
    rig.sketch.Constraints.refuse_mono = {5}
    result = rig.draw(
        entities=[
            {"type": "circle", "radius": 3},
            {"type": "rectangle", "x1": 0, "y1": 0, "x2": 10, "y2": 5},
            {"type": "circle", "cx": 5, "cy": 2, "radius": 1},
        ],
        constraints=[{"type": "concentric", "refs": ["e1", "e3"]}],
        close=True,
    )
    assert result["ok"] is False and result["code"] == "CONSTRAINT_FAILED"
    assert result["effects"]["modified"] is True
    data = result["data"]
    # Everything else was drawn and constrained, and all of it is reported.
    assert [e["ref"] for e in data["entities"]] == ["e1", "e2", "e3"]
    assert [c["type"] for c in data["constraints"]] == ["concentric"]
    assert [(d["ref"], d["dimension"]) for d in data["failed_dimensions"]] == [
        ("e2", "width"), ("e2", "height"),
    ]
    assert data["failed_dimensions"][0]["error"] == "mono form refused"
    assert "not attempted" in data["failed_dimensions"][1]["error"]
    assert "entities[1]" in result["message"] and "width 10 mm" in result["message"]
    assert "horizontal / vertical constraints were applied" in result["message"]
    assert [c.Type for c in rig.sketch.Constraints.items][:4] == [10, 13, 10, 13]
    # Left open so the missing dimension can be added.
    assert data["open"] is True and rig.sketch.closed == 0
    assert "'close' was not applied" in result["message"]


def test_rectangle_dimension_failure_still_orients_the_lines():
    rig = Rig()
    rig.call("catia_create_sketch", plane="xy")
    constraints = rig.sketch.Constraints
    real = constraints.AddMonoEltCst

    def refuse_length(kind, ref):
        if kind == SketcherTools._CST_LENGTH:
            raise RuntimeError("E_FAIL")
        return real(kind, ref)

    constraints.AddMonoEltCst = refuse_length
    result = rig.draw(entities=[{"type": "rectangle", "x1": 0, "y1": 0, "x2": 10, "y2": 5}])
    assert result["code"] == "CONSTRAINT_FAILED"
    horizontal, vertical = SketcherTools._CST_HORIZONTALITY, SketcherTools._CST_VERTICALITY
    assert [c.Type for c in constraints.items] == [horizontal, vertical, horizontal, vertical]
    lines = [e for e in rig.sketch.GeometricElements.items if isinstance(e, Line2D)]
    assert [c.refs[0] for c in constraints.items] == lines
    assert "horizontal / vertical constraints were applied" in result["message"]
    entity = result["data"]["entities"][0]
    assert [c["type"] for c in entity["constraints"]] == ["horizontal", "vertical"] * 2


def test_single_rectangle_tool_says_whether_it_was_oriented_when_a_dimension_fails():
    rig = Rig()
    rig.call("catia_create_sketch", plane="xy")
    constraints = rig.sketch.Constraints
    real = constraints.AddMonoEltCst
    calls = []

    def refuse_second_length(kind, ref):
        calls.append(kind)
        if calls.count(SketcherTools._CST_LENGTH) == 2 and kind == SketcherTools._CST_LENGTH:
            raise RuntimeError("E_FAIL")
        return real(kind, ref)

    constraints.AddMonoEltCst = refuse_second_length
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_sketch_rectangle", x1=0, y1=0, x2=10, y2=5)
    text = str(info.value)
    assert info.value.code == "CONSTRAINT_FAILED"
    assert "(width 10 mm added)" in text and "missing dimension (height 5 mm)" in text
    assert "horizontal / vertical constraints were applied" in text and "Do not redraw" in text
    data = info.value.data
    assert len(data["ids"]) == 4 and data["failed_dimensions"][0]["dimension"] == "height"
    assert constraints.Count == 5  # width + 4 orientation constraints


def _arc_end(rig, constraint_index=0):
    """(x, y) of the arc-side point of a coincidence applied in the rig."""
    point = rig.sketch.Constraints.items[constraint_index].refs[0]
    return (round(point.x, 6), round(point.y, 6))


@pytest.mark.parametrize(
    "arc, role, expected",
    [
        # center-start-end, clockwise: CATIA's own start is the caller's end.
        ({"cx": 0, "cy": 0, "start": [10, 0], "end": [0, 10], "clockwise": True}, "start", (10, 0)),
        ({"cx": 0, "cy": 0, "start": [10, 0], "end": [0, 10], "clockwise": True}, "end", (0, 10)),
        ({"cx": 0, "cy": 0, "start": [10, 0], "end": [0, 10]}, "start", (10, 0)),
        # 3-point, clockwise through mid.
        ({"start": [0, 10], "mid": [7.0710678, 7.0710678], "end": [10, 0]}, "start", (0, 10)),
        ({"start": [0, 10], "mid": [7.0710678, 7.0710678], "end": [10, 0]}, "end", (10, 0)),
        # 3-point, counter-clockwise control.
        ({"start": [1, 0], "mid": [0, 1], "end": [-1, 0]}, "start", (1, 0)),
        ({"start": [1, 0], "mid": [0, 1], "end": [-1, 0]}, "end", (-1, 0)),
    ],
)
def test_arc_point_refs_follow_the_callers_start_and_end(arc, role, expected):
    rig = Rig()
    result = rig.draw(
        plane="xy",
        entities=[{"type": "arc", **arc}, {"type": "line", "x1": 50, "y1": 50, "x2": 60, "y2": 50}],
        constraints=[{"type": "coincident", "refs": [f"e1.{role}", "e2.start"]}],
    )
    assert result["ok"]
    assert _arc_end(rig) == pytest.approx(expected, abs=1e-5)
    entity = result["data"]["entities"][0]
    assert entity[f"{role}_mm"] == pytest.approx(list(expected), abs=1e-4)


def test_colon_form_of_an_arc_point_ref_is_mapped_too():
    rig = Rig()
    rig.draw(
        plane="xy",
        entities=[
            {"type": "arc", "id": "a", "cx": 0, "cy": 0, "start": [10, 0], "end": [0, 10], "clockwise": True},
            {"type": "line", "x1": 10, "y1": 0, "x2": 20, "y2": 0},
        ],
        constraints=[{"type": "coincident", "refs": ["a:start", "e2.start"]}],
    )
    assert _arc_end(rig) == (10, 0)


def test_element_id_point_ref_of_a_clockwise_arc_keeps_catias_direction():
    rig = Rig()
    drawn = rig.draw(
        plane="xy",
        entities=[
            {"type": "arc", "cx": 0, "cy": 0, "start": [10, 0], "end": [0, 10], "clockwise": True},
            {"type": "line", "x1": 50, "y1": 50, "x2": 60, "y2": 50},
        ],
    )
    arc, line = (e["id"] for e in drawn["data"]["entities"])
    assert drawn["data"]["entities"][0]["ccw_start_mm"] == [0, 10]
    # A later call addresses the element, not the entity spec: '<id>.start'
    # is the counter-clockwise start, as catia_sketch_get_geometry reports.
    rig.draw(constraints=[{"type": "coincident", "refs": [f"{arc}.start", f"{line}.start"]}])
    assert _arc_end(rig) == (0, 10)
    geometry = rig.call("catia_sketch_get_geometry")["data"]
    listed = next(e for e in geometry["elements"] if e["id"] == arc)
    assert listed["start_mm"] == pytest.approx([0, 10], abs=1e-4)


class StubbornLine2D(Line2D):
    """A line whose StartPoint / EndPoint put CATIA refuses."""

    refused = ("StartPoint", "EndPoint")

    def __setattr__(self, name, value):
        if name in self.refused and value is not None:
            raise RuntimeError("can not be set")
        super().__setattr__(name, value)


class HalfStubbornLine2D(StubbornLine2D):
    refused = ("EndPoint",)


class StubbornArc2D(Circle2D):
    def __setattr__(self, name, value):
        if name in ("StartPoint", "EndPoint") and value is not None:
            raise RuntimeError("can not be set")
        super().__setattr__(name, value)


def stubborn_rig(line_class=StubbornLine2D, only=None, arcs=False):
    rig = Rig()
    rig.call("catia_create_sketch", plane="xy")
    factory = rig.sketch.factory

    def create_line(x1, y1, x2, y2):
        index = len(names(rig.sketch, "Line"))
        cls = line_class if only is None or index in only else Line2D
        return factory._add(cls(factory._name("Line"), (x1, y1, x2, y2)))

    factory.CreateLine = create_line
    if arcs:
        factory.CreateCircle = lambda cx, cy, r, a, b: factory._add(
            StubbornArc2D(factory._name("Circle"), cx, cy, r, a, b)
        )
    return rig


def test_rectangle_with_refused_endpoint_put_reports_unconnected():
    rig = stubborn_rig()
    result = rig.draw(entities=[{"type": "rectangle", "x1": 0, "y1": 0, "x2": 10, "y2": 5}])
    entity = result["data"]["entities"][0]
    assert entity["connected"] is False
    assert "points" not in entity  # no point is shared: none is reported
    assert len(entity["unconnected_ends"]) == 8
    assert [c.Type for c in rig.sketch.Constraints.items] == [5, 5]  # no H / V
    unconnected = [w for w in result["warnings"] if "unconnected" in w]
    assert len(unconnected) == 1 and len(result["warnings"]) == 1  # one note, not eight
    assert "refused every shared end point" in unconnected[0]
    assert "can open the profile" in unconnected[0]
    # The four stray corner points are deleted and no longer counted.
    assert [p.Name for p in rig.deleted] == ["Point.1", "Point.2", "Point.3", "Point.4"]
    assert not any(k.startswith("Point") for k in rig.tools._records)
    # 4 free lines (16) - 2 dimensions.
    assert result["data"]["constraint_status"]["estimate"]["free_degrees_of_freedom"] == 14


def test_stray_corner_points_that_cannot_be_deleted_become_construction():
    rig = stubborn_rig()
    rig.editor.Selection.Delete = lambda: (_ for _ in ()).throw(RuntimeError("delete refused"))
    result = rig.draw(entities=[{"type": "polyline", "points": [[0, 0], [10, 0], [10, 5]]}])
    entity = result["data"]["entities"][0]
    assert entity["connected"] is False and "points" not in entity
    points = [e for e in rig.sketch.GeometricElements.items if isinstance(e, Point2D)]
    assert len(points) == 3 and all(p.Construction is True for p in points)
    assert any("made construction geometry: Point.1, Point.2, Point.3" in w for w in result["warnings"])


def test_polygon_with_refused_endpoint_put_reports_unconnected():
    rig = stubborn_rig()
    result = rig.draw(entities=[{"type": "polygon", "sides": 3, "radius": 10}])
    entity = result["data"]["entities"][0]
    assert entity["connected"] is False and len(entity["unconnected_ends"]) == 6
    assert any("polygon is 3 unconnected curves" in w for w in result["warnings"])


def test_slot_with_refused_endpoint_put_has_no_tangency_and_is_unconnected():
    rig = stubborn_rig(arcs=True)
    result = rig.draw(entities=[{"type": "slot", "x1": 0, "y1": 0, "x2": 20, "y2": 0, "width": 6}])
    entity = result["data"]["entities"][0]
    assert entity["connected"] is False and "constraints" not in entity
    assert rig.sketch.Constraints.Count == 0
    assert len(entity["unconnected_ends"]) == 8 and len(rig.deleted) == 4


def test_one_refused_end_is_enough_to_report_unconnected():
    rig = stubborn_rig(HalfStubbornLine2D, only={2})
    result = rig.draw(entities=[{"type": "rectangle", "x1": 0, "y1": 0, "x2": 10, "y2": 5}])
    entity = result["data"]["entities"][0]
    assert entity["connected"] is False
    assert entity["unconnected_ends"] == [{"id": entity["parts"]["top"], "role": "end"}]
    assert len(entity["points"]) == 4 and rig.deleted == []  # every corner is still used
    assert [c.Type for c in rig.sketch.Constraints.items] == [5, 5]
    assert any("1 of 8 curve ends" in w for w in result["warnings"])
