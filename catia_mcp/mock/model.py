"""In-memory stand-in for the CATIA 3DEXPERIENCE automation object model.

This is NOT a geometry kernel and proves nothing about live CATIA. It models
the members the server's core loop touches (session, editors, PLMCreate, a
Part with bodies, sketches with 2D geometry, Pad / Pocket, a volume
measurable, a viewer that writes placeholder images, a drawing with texts)
so the server can be tried and tested end to end on any OS.

Rules the model follows:

- Members that are not modelled do not exist (AttributeError), so the
  server's feature detection behaves as it would against a release that
  lacks them. Factory methods that are not modelled raise `MockError` with
  a message naming the mock, never a silent success.
- Volumes are bookkeeping, not geometry: a Pad adds profile area x length,
  a Pocket removes profile area x depth (at most what the body holds).
  Overlap between features is not computed.
- There is no topology (faces, edges, vertices): `Selection.Search` raises.
- Out-parameter calls go through `SystemService.Evaluate`, recognised by the
  helper function names of `catia_mcp.automation` and dispatched to
  `_out_<Method>` / `_fill_<Method>` / `_outs_<Method>` on the target, the
  same convention as the test doubles in tests/fakes.py.

`MODEL_ASSUMPTIONS` lists behaviours copied from field reports or assumed;
each one is something only a live session can confirm.
"""

from __future__ import annotations

import math
import re
from typing import Any, ClassVar

from catia_mcp.mock.image import write_placeholder

MODEL_ASSUMPTIONS = (
    "Sketch.GeometricElements starts with the AbsoluteAxis element.",
    (
        "A 3D Part editor's ActiveObject is its root occurrence; the Part is reached "
        "through the reference's first representation (field path of connection.py)."
    ),
    (
        "A window caption keeps the title it was created with after a rename (field "
        "report 2026-11-03)."
    ),
    (
        "DrawingText follows what was measured live on 3DEXPERIENCE R428 SP6 (2026-11-10): "
        "assigning Text clears every per-character property while FrameType and the "
        "whole-text font survive; positions are 1-based; a start of 0 addresses the whole "
        "text whatever the count; a read past the end answers for the last character and a "
        "write there does nothing; catParagraph inserts a line break; catPlain does not read "
        "back; underline / overline and subscript / superscript exclude each other; "
        "catFontSize is in 1/1000 mm; WrappingWidth cannot be read until it is set; a new "
        "text is named 'Text N'."
    ),
    (
        "CatTextProperty / CatTextFrameType carry the values of the R428 SP6 type library; "
        "the mock has no type library of its own."
    ),
)

# Enum values exposed as Application.mock_enums: those of the R428 SP6 type
# library (see MODEL_ASSUMPTIONS).
MOCK_ENUMS: dict[str, dict[str, int]] = {
    "CatTextProperty": {
        "catBold": 0,
        "catItalic": 1,
        "catUnderline": 2,
        "catOverline": 3,
        "catStrikethrough": 4,
        "catSubscript": 5,
        "catSuperscript": 6,
        "catFontSize": 7,
        "catParagraph": 8,
        "catPlain": 9,
        "catColor": 10,
        "catFontName": 11,
        "catBorder": 12,
        "catAlignment": 13,
        "catCharRatio": 14,
        "catCharSpacing": 15,
        "catKerning": 16,
    },
    "CatTextFrameType": {
        "catNone": 0,
        "catRectangle": 1,
        "catSquare": 2,
        "catCircle": 3,
        "catScoredCircle": 4,
        "catDiamond": 5,
        "catTriangle": 6,
        "catRightFlag": 7,
        "catLeftFlag": 8,
        "catBothFlag": 9,
        "catOblong": 10,
        "catEllipse": 11,
        "catCustom": 12,
    },
}

_TOLERANCE = 1e-6


class MockError(RuntimeError):
    """Something the mock does not model, or a failure it simulates."""


def _not_modelled(what: str) -> MockError:
    return MockError(f"mock CATIA does not model {what} (CATIA_MCP_MOCK session, no real CATIA)")


class MockObject:
    """Base of every mock automation object."""

    mock = True
    Name = "MockObject"

    def __repr__(self) -> str:
        return f"<mock {type(self).__name__} {self.Name!r}>"


class Collection(MockObject):
    """1-based CATIA collection with Item(index or name)."""

    def __init__(self, name: str = "Collection", parent: Any = None, items: list[Any] | None = None) -> None:
        self.Name = name
        self.Parent = parent
        self.items: list[Any] = list(items or [])

    @property
    def Count(self) -> int:
        return len(self.items)

    def Item(self, key: Any) -> Any:
        if isinstance(key, bool):
            raise MockError(f"{self.Name}.Item: invalid index {key!r}")
        if isinstance(key, (int, float)):
            index = int(key)
            if index != key or index < 1 or index > len(self.items):
                raise MockError(f"{self.Name}.Item({key}): index out of range (1..{len(self.items)})")
            return self.items[index - 1]
        for item in self.items:
            if getattr(item, "Name", None) == key:
                return item
        raise MockError(f"{self.Name}.Item({key!r}): no such element")

    def GetItem(self, name: str) -> Any:
        return self.Item(name)

    def __iter__(self):
        return iter(list(self.items))

    def __len__(self) -> int:
        return len(self.items)

    def _append(self, item: Any) -> Any:
        self.items.append(item)
        return item

    def _discard(self, item: Any) -> bool:
        for i, existing in enumerate(self.items):
            if existing is item:
                del self.items[i]
                return True
        return False


class Reference(MockObject):
    """Reference returned by Part.CreateReferenceFromObject."""

    def __init__(self, target: Any) -> None:
        self.target = target
        self.Name = str(getattr(target, "Name", "Reference"))
        self.DisplayName = self.Name


def unwrap(obj: Any) -> Any:
    return obj.target if isinstance(obj, Reference) else obj


class Value(MockObject):
    """Parameter-like holder (Length, Angle): .Value in mm or degrees."""

    def __init__(self, value: float, name: str = "Value") -> None:
        self.Name = name
        self.Value = float(value)


class Limit(MockObject):
    def __init__(self, value: float) -> None:
        self.Name = "Limit"
        self.Dimension = Value(value, "Dimension")
        self.LimitMode = 0  # catOffsetLimit


# ── PLM objects ──


class PLMEntity(MockObject):
    """VPMReference / VPMRepReference with PLM attributes."""

    def __init__(self, custom_type: str, **attributes: Any) -> None:
        self.attributes: dict[str, Any] = dict(attributes)
        self._custom_type = custom_type

    @property
    def Name(self) -> str:
        return str(self.attributes.get("PLM_ExternalID", "PLMEntity"))

    def GetAttributeValue(self, name: str) -> Any:
        if name not in self.attributes:
            raise MockError(f"GetAttributeValue({name!r}): no such attribute on this mock object")
        return self.attributes[name]

    def SetAttributeValue(self, name: str, value: Any) -> None:
        self.attributes[name] = value

    def GetCustomType(self) -> str:
        return self._custom_type


class RepReference(PLMEntity):
    def __init__(self, custom_type: str, content: dict[str, Any], **attributes: Any) -> None:
        super().__init__(custom_type, **attributes)
        self._content = content

    def GetItem(self, name: str) -> Any:
        if name not in self._content:
            raise MockError(f"GetItem({name!r}): this representation holds no such item")
        return self._content[name]


class RepInstance(MockObject):
    def __init__(self, rep: RepReference) -> None:
        self.Name = f"{rep.Name}.1"
        self.ReferenceInstanceOf = rep


class VPMReference(PLMEntity):
    def __init__(self, custom_type: str, reps: list[RepReference], **attributes: Any) -> None:
        super().__init__(custom_type, **attributes)
        self.RepInstances = Collection("RepInstances", self, [RepInstance(r) for r in reps])
        self.Instances = Collection("Instances", self)


class RootOccurrence(MockObject):
    def __init__(self, reference: VPMReference) -> None:
        self.ReferenceRootOccurrenceOf = reference
        self.Occurrences = Collection("Occurrences", self)
        self.PLMEntity = reference

    @property
    def Name(self) -> str:
        return str(self.ReferenceRootOccurrenceOf.attributes.get("V_Name", "Root"))


class ProductService(MockObject):
    Name = "PLMProductService"

    def __init__(self, root: RootOccurrence) -> None:
        self.RootOccurrence = root


# ── Sketcher ──


class Geometry2D(MockObject):
    GeometricType = 0

    def __init__(self, name: str) -> None:
        self.Name = name
        self.Construction = False
        self.ReportName = 0


class Point2D(Geometry2D):
    GeometricType = 2  # catGeoTypePoint2D (placeholder value)

    def __init__(self, name: str, x: float, y: float) -> None:
        super().__init__(name)
        self.x, self.y = float(x), float(y)
        # Factory2D.CreatePoint makes construction points (field-validated V5R20).
        self.Construction = True

    def _fill_GetCoordinates(self) -> list[float]:
        return [self.x, self.y]

    def SetData(self, x: float, y: float) -> None:
        self.x, self.y = float(x), float(y)


class Line2D(Geometry2D):
    GeometricType = 6  # catGeoTypeLine2D (placeholder value)

    def __init__(self, name: str, x1: float, y1: float, x2: float, y2: float) -> None:
        super().__init__(name)
        self.start = (float(x1), float(y1))
        self.end = (float(x2), float(y2))
        self.StartPoint: Any = None
        self.EndPoint: Any = None

    def _fill_GetOrigin(self) -> list[float]:
        return list(self.start)

    def _fill_GetDirection(self) -> list[float]:
        dx, dy = self.end[0] - self.start[0], self.end[1] - self.start[1]
        length = math.hypot(dx, dy) or 1.0
        return [dx / length, dy / length]

    def _fill_GetEndPoints(self) -> list[float]:
        return [*self.start, *self.end]

    @property
    def length(self) -> float:
        return math.hypot(self.end[0] - self.start[0], self.end[1] - self.start[1])


class Circle2D(Geometry2D):
    GeometricType = 8  # catGeoTypeCircle2D (placeholder value)

    def __init__(self, name: str, cx: float, cy: float, radius: float, start: float, end: float) -> None:
        super().__init__(name)
        self.center = (float(cx), float(cy))
        self.Radius = float(radius)
        self.start_param, self.end_param = float(start), float(end)
        self.CenterPoint: Any = None

    @property
    def closed(self) -> bool:
        return self.end_param - self.start_param >= 2 * math.pi - _TOLERANCE

    def _fill_GetCenter(self) -> list[float]:
        return list(self.center)

    def point_at(self, param: float) -> tuple[float, float]:
        return (
            self.center[0] + self.Radius * math.cos(param),
            self.center[1] + self.Radius * math.sin(param),
        )


class Spline2D(Geometry2D):
    GeometricType = 7  # catGeoTypeSpline2D (placeholder value)

    def __init__(self, name: str, points: list[Point2D]) -> None:
        super().__init__(name)
        self.points = list(points)


class Axis2D(Geometry2D):
    GeometricType = 4  # catGeoTypeAxis2D (placeholder value)

    def __init__(self) -> None:
        super().__init__("AbsoluteAxis")
        self.Origin = Point2D("Origin", 0.0, 0.0)
        self.HorizontalReference = Line2D("HDirection", 0.0, 0.0, 1.0, 0.0)
        self.VerticalReference = Line2D("VDirection", 0.0, 0.0, 0.0, 1.0)

    def GetItem(self, name: str) -> Any:
        items = {
            "Origin": self.Origin,
            "HDirection": self.HorizontalReference,
            "VDirection": self.VerticalReference,
        }
        if name not in items:
            raise MockError(f"AbsoluteAxis.GetItem({name!r}): no such item")
        return items[name]


class Constraint(MockObject):
    _STEMS: ClassVar[dict[int, str]] = {0: "Fix", 1: "Offset", 2: "Coincidence", 3: "Concentricity", 4: "Tangency",
              5: "Length", 6: "Angle", 8: "Parallelism", 10: "Horizontality",
              11: "Perpendicularity", 13: "Verticality", 14: "Radius"}

    def __init__(self, name: str, kind: int, elements: list[Any]) -> None:
        self.Name = name
        self.Type = int(kind)
        self.elements = elements
        self.Mode = 0
        self.ReferenceType = 0
        self.Dimension = Value(0.0, "Dimension")
        self.Status = 0


class Constraints(Collection):
    def _add(self, kind: int, references: list[Any]) -> Constraint:
        elements = [unwrap(r) for r in references]
        for element in elements:
            if not isinstance(element, Geometry2D):
                raise MockError(
                    "Constraints.Add*: the reference does not point to sketch geometry "
                    "(DISP_E_TYPEMISMATCH on live CATIA when a raw object is passed)"
                )
        stem = Constraint._STEMS.get(int(kind), "Constraint")
        sketch: Sketch = self.Parent
        constraint = Constraint(sketch.part._next_name(stem), int(kind), elements)
        return self._append(constraint)

    def AddMonoEltCst(self, kind: int, reference: Any) -> Constraint:
        return self._add(kind, [reference])

    def AddBiEltCst(self, kind: int, first: Any, second: Any) -> Constraint:
        return self._add(kind, [first, second])

    def AddTriEltCst(self, kind: int, first: Any, second: Any, third: Any) -> Constraint:
        return self._add(kind, [first, second, third])


class Factory2D(MockObject):
    Name = "Factory2D"

    def __init__(self, sketch: Sketch) -> None:
        self._sketch = sketch

    def _require_edition(self) -> None:
        if not self._sketch.in_edition:
            raise MockError(
                f"Factory2D of '{self._sketch.Name}' used after CloseEdition (stale factory)"
            )

    def _add(self, element: Geometry2D) -> Geometry2D:
        self._require_edition()
        return self._sketch.GeometricElements._append(element)

    def _name(self, stem: str) -> str:
        return self._sketch.part._next_name(stem)

    def CreatePoint(self, x: float, y: float) -> Point2D:
        return self._add(Point2D(self._name("Point"), x, y))

    def CreateLine(self, x1: float, y1: float, x2: float, y2: float) -> Line2D:
        return self._add(Line2D(self._name("Line"), x1, y1, x2, y2))

    def CreateClosedCircle(self, cx: float, cy: float, radius: float) -> Circle2D:
        if not radius > 0:
            raise MockError("CreateClosedCircle: the radius must be positive")
        return self._add(Circle2D(self._name("Circle"), cx, cy, radius, 0.0, 2 * math.pi))

    def CreateCircle(self, cx: float, cy: float, radius: float, start: float, end: float) -> Circle2D:
        if not radius > 0:
            raise MockError("CreateCircle: the radius must be positive")
        if not end > start:
            raise MockError("CreateCircle: the end parameter must be greater than the start parameter")
        return self._add(Circle2D(self._name("Circle"), cx, cy, radius, start, end))

    def CreateSpline(self, points: Any) -> Spline2D:
        control = [p for p in points if isinstance(p, Point2D)]
        if len(control) < 2:
            raise MockError("CreateSpline: at least two control points are required")
        return self._add(Spline2D(self._name("Spline"), control))

    def __getattr__(self, name: str) -> Any:
        if name.startswith("Create"):
            def missing(*_args: Any, **_kwargs: Any) -> Any:
                raise _not_modelled(f"Factory2D.{name}")

            return missing
        raise AttributeError(name)


def _point_in_polygon(point: tuple[float, float], polygon: list[tuple[float, float]]) -> bool:
    x, y = point
    inside = False
    for (x1, y1), (x2, y2) in zip(polygon, polygon[1:] + polygon[:1]):
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def _same(a: tuple[float, float], b: tuple[float, float]) -> bool:
    return abs(a[0] - b[0]) <= _TOLERANCE and abs(a[1] - b[1]) <= _TOLERANCE


class _Edge:
    """A profile edge that can be walked in either direction."""

    def __init__(self, start: tuple[float, float], end: tuple[float, float], arc: Any = None) -> None:
        self.start, self.end, self.arc = start, end, arc

    def green(self, forward: bool) -> float:
        """This edge's term of the area integral 1/2 (x dy - y dx)."""
        if self.arc is None:
            (x1, y1), (x2, y2) = (self.start, self.end) if forward else (self.end, self.start)
            return (x1 * y2 - x2 * y1) / 2.0
        circle: Circle2D = self.arc
        a, b = circle.start_param, circle.end_param
        if not forward:
            a, b = b, a
        cx, cy = circle.center
        r = circle.Radius
        return (
            r * r * (b - a) + cx * r * (math.sin(b) - math.sin(a)) - cy * r * (math.cos(b) - math.cos(a))
        ) / 2.0

    def midpoint(self) -> tuple[float, float] | None:
        if self.arc is None:
            return None
        return self.arc.point_at((self.arc.start_param + self.arc.end_param) / 2.0)


class Profile:
    """Closed loops of a sketch's non-construction geometry (lines, arcs and
    full circles; a spline makes the profile open, the mock cannot integrate it)."""

    def __init__(self, sketch: Sketch) -> None:
        self.loops: list[dict[str, Any]] = []
        self.open_elements = 0
        edges: list[_Edge] = []
        for element in sketch.GeometricElements:
            if getattr(element, "Construction", False):
                continue
            if isinstance(element, Circle2D):
                if element.closed:
                    self.loops.append(
                        {"area": math.pi * element.Radius**2, "sample": element.point_at(0.0),
                         "circle": element}
                    )
                else:
                    edges.append(
                        _Edge(
                            element.point_at(element.start_param),
                            element.point_at(element.end_param),
                            element,
                        )
                    )
            elif isinstance(element, Line2D):
                if element.length > _TOLERANCE:
                    edges.append(_Edge(element.start, element.end))
            elif isinstance(element, Spline2D):
                self.open_elements += 1
        self._chain(edges)

    def _chain(self, edges: list[_Edge]) -> None:
        remaining = list(edges)
        while remaining:
            first = remaining.pop(0)
            walked: list[tuple[_Edge, bool]] = [(first, True)]
            origin, current = first.start, first.end
            closed = _same(origin, current) and first.arc is not None
            progressed = True
            while progressed and not closed:
                progressed = False
                for i, edge in enumerate(remaining):
                    if _same(edge.start, current):
                        walked.append((edge, True))
                        current = edge.end
                    elif _same(edge.end, current):
                        walked.append((edge, False))
                        current = edge.start
                    else:
                        continue
                    del remaining[i]
                    progressed = True
                    break
                closed = len(walked) > 1 and _same(origin, current)
            if not closed:
                self.open_elements += 1
                continue
            polygon: list[tuple[float, float]] = []
            for edge, forward in walked:
                polygon.append(edge.start if forward else edge.end)
                middle = edge.midpoint()
                if middle is not None:
                    polygon.append(middle)
            area = abs(sum(edge.green(forward) for edge, forward in walked))
            self.loops.append({"area": area, "sample": polygon[0], "polygon": polygon})

    @staticmethod
    def _contains(outer: dict[str, Any], point: tuple[float, float]) -> bool:
        if "circle" in outer:
            circle: Circle2D = outer["circle"]
            return math.hypot(point[0] - circle.center[0], point[1] - circle.center[1]) < (
                circle.Radius - _TOLERANCE
            )
        return _point_in_polygon(point, outer["polygon"])

    @property
    def area_mm2(self) -> float:
        """Net enclosed area: a loop nested inside an odd number of others is a hole."""
        total = 0.0
        for loop in self.loops:
            depth = sum(
                1 for other in self.loops if other is not loop and self._contains(other, loop["sample"])
            )
            total += loop["area"] if depth % 2 == 0 else -loop["area"]
        return max(total, 0.0)

    def problem(self) -> str | None:
        if self.open_elements:
            return f"the profile is not closed ({self.open_elements} open contour(s))"
        if not self.loops or self.area_mm2 <= _TOLERANCE:
            return "the profile is empty"
        return None


class Sketch(MockObject):
    def __init__(self, part: Part, name: str, support: Any, parent: Collection) -> None:
        self.part = part
        self.Name = name
        self.Parent = parent
        self.support = unwrap(support)
        self.in_edition = False
        self.AbsoluteAxis = Axis2D()
        self.GeometricElements = Collection("GeometricElements", self, [self.AbsoluteAxis])
        self.Constraints = Constraints("Constraints", self)
        self.CenterLine: Any = None

    def OpenEdition(self) -> Factory2D:
        self.in_edition = True
        self.part.InWorkObject = self
        return Factory2D(self)

    def CloseEdition(self) -> None:
        if not self.in_edition:
            raise MockError(f"Sketch '{self.Name}' is not in edition")
        self.in_edition = False
        body = self.body
        if body is not None:
            self.part.InWorkObject = body

    @property
    def body(self) -> Any:
        owner = getattr(self.Parent, "Parent", None)
        return owner if isinstance(owner, Body) else None

    def _fill_GetAbsoluteAxisData(self) -> list[float]:
        axes = {
            "xy plane": [0, 0, 0, 1, 0, 0, 0, 1, 0],
            "yz plane": [0, 0, 0, 0, 1, 0, 0, 0, 1],
            "zx plane": [0, 0, 0, 0, 0, 1, 1, 0, 0],
        }
        return [float(v) for v in axes.get(getattr(self.support, "Name", ""), axes["xy plane"])]

    def profile(self) -> Profile:
        return Profile(self)


# ── Part Design ──


class Shape(MockObject):
    """A solid feature built on a sketch profile."""

    kind = "Shape"

    def __init__(self, part: Part, name: str, sketch: Sketch, length: float) -> None:
        self.part = part
        self.Name = name
        self.Sketch = sketch
        self.FirstLimit = Limit(length)
        self.SecondLimit = Limit(0.0)
        self.IsSymmetric = False
        self.DirectionOrientation = 0
        self.Parent: Any = None
        self.Activated = True

    def problem(self) -> str | None:
        if not isinstance(self.Sketch, Sketch):
            return "the feature has no profile sketch"
        if self.Sketch.in_edition:
            return f"sketch '{self.Sketch.Name}' is still in edition"
        return self.Sketch.profile().problem()

    def swept_volume_mm3(self) -> float:
        length = self.FirstLimit.Dimension.Value
        if self.IsSymmetric:
            length *= 2
        else:
            length += self.SecondLimit.Dimension.Value
        return self.Sketch.profile().area_mm2 * max(length, 0.0)

    def apply(self, volume_mm3: float) -> float:
        raise NotImplementedError


class Pad(Shape):
    kind = "Pad"

    def apply(self, volume_mm3: float) -> float:
        return volume_mm3 + self.swept_volume_mm3()


class Pocket(Shape):
    kind = "Pocket"

    def apply(self, volume_mm3: float) -> float:
        return max(volume_mm3 - self.swept_volume_mm3(), 0.0)


class Body(MockObject):
    def __init__(self, part: Part, name: str, parent: Collection) -> None:
        self.part = part
        self.Name = name
        self.Parent = parent
        self.Shapes = Collection("Shapes", self)
        self.Sketches = Sketches("Sketches", self)
        self.HybridShapes = Collection("HybridShapes", self)
        self.InBooleanOperation = False

    def volume_mm3(self) -> float:
        volume = 0.0
        for shape in self.Shapes:
            if shape.Activated and shape.problem() is None:
                volume = shape.apply(volume)
        return volume


class Sketches(Collection):
    def Add(self, reference: Any) -> Sketch:
        body: Body = self.Parent
        support = unwrap(reference)
        if not isinstance(support, Plane):
            raise MockError(
                "Sketches.Add: the mock supports sketches on the origin planes only "
                "(no planar faces or offset planes)"
            )
        return self._append(Sketch(body.part, body.part._next_name("Sketch"), support, self))


class ShapeFactory(MockObject):
    Name = "ShapeFactory"

    def __init__(self, part: Part) -> None:
        self._part = part

    def _target_body(self, sketch: Sketch) -> Body:
        in_work = self._part.InWorkObject
        if isinstance(in_work, Body):
            return in_work
        return sketch.body or self._part.MainBody

    def _add(self, cls: type[Shape], sketch: Any, length: float) -> Shape:
        sketch = unwrap(sketch)
        if not isinstance(sketch, Sketch):
            raise MockError(f"AddNew{cls.kind}: the first argument must be a sketch")
        body = self._target_body(sketch)
        shape = cls(self._part, self._part._next_name(cls.kind), sketch, float(length))
        shape.Parent = body.Shapes
        body.Shapes._append(shape)
        self._part.InWorkObject = shape
        return shape

    def AddNewPad(self, sketch: Any, height: float) -> Shape:
        return self._add(Pad, sketch, height)

    def AddNewPocket(self, sketch: Any, depth: float) -> Shape:
        return self._add(Pocket, sketch, depth)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("AddNew"):
            def missing(*_args: Any, **_kwargs: Any) -> Any:
                raise _not_modelled(f"ShapeFactory.{name}")

            return missing
        raise AttributeError(name)


class HybridShapeFactory(MockObject):
    Name = "HybridShapeFactory"

    def __getattr__(self, name: str) -> Any:
        if name.startswith("AddNew"):
            def missing(*_args: Any, **_kwargs: Any) -> Any:
                raise _not_modelled(f"HybridShapeFactory.{name}")

            return missing
        raise AttributeError(name)


class Plane(MockObject):
    def __init__(self, name: str) -> None:
        self.Name = name


class OriginElements(MockObject):
    Name = "OriginElements"

    def __init__(self) -> None:
        self.PlaneXY = Plane("xy plane")
        self.PlaneYZ = Plane("yz plane")
        self.PlaneZX = Plane("zx plane")


class Bodies(Collection):
    def Add(self) -> Body:
        part: Part = self.Parent
        return self._append(Body(part, part._next_name("Body", start=2), self))


class Part(MockObject):
    def __init__(self, name: str) -> None:
        self.Name = name
        self.Parent: Any = None
        self._counters: dict[str, int] = {}
        self.OriginElements = OriginElements()
        self.Bodies = Bodies("Bodies", self)
        self.MainBody = self.Bodies._append(Body(self, "PartBody", self.Bodies))
        self.HybridBodies = Collection("HybridBodies", self)
        self.Parameters = Collection("Parameters", self)
        self.Relations = Collection("Relations", self)
        self.ShapeFactory = ShapeFactory(self)
        self.HybridShapeFactory = HybridShapeFactory()
        self.InWorkObject: Any = self.MainBody
        self.update_count = 0

    def _next_name(self, stem: str, start: int = 1) -> str:
        number = self._counters.get(stem, start - 1) + 1
        self._counters[stem] = number
        return f"{stem}.{number}"

    def CreateReferenceFromObject(self, obj: Any) -> Reference:
        if obj is None:
            raise MockError("CreateReferenceFromObject(None)")
        return Reference(unwrap(obj))

    def FindObjectByName(self, name: str) -> Any:
        for obj in self._all_objects():
            if obj.Name == name:
                return obj
        raise MockError(f"FindObjectByName({name!r}): not found")

    def _all_objects(self) -> list[Any]:
        found: list[Any] = [
            self.OriginElements.PlaneXY, self.OriginElements.PlaneYZ, self.OriginElements.PlaneZX
        ]
        for body in self.Bodies:
            found.append(body)
            found.extend(body.Sketches)
            found.extend(body.Shapes)
        return found

    def UpdateObject(self, obj: Any) -> None:
        target = unwrap(obj)
        if isinstance(target, Shape):
            problem = target.problem()
            if problem:
                raise MockError(f"Update of '{target.Name}' failed: {problem}")
        self.update_count += 1

    def Update(self) -> None:
        for body in self.Bodies:
            for shape in body.Shapes:
                problem = shape.problem() if shape.Activated else None
                if problem:
                    raise MockError(f"Update of '{shape.Name}' failed: {problem}")
        self.update_count += 1

    def IsUpToDate(self, _obj: Any) -> bool:
        return True


# ── Measurement ──


class VolumeMeasurable(MockObject):
    Name = "Measurable"

    def __init__(self, body: Body) -> None:
        self._body = body

    def GetVolume(self) -> float:
        """m3, like CATIA (MKS)."""
        return self._body.volume_mm3() / 1e9


class MeasurableService(MockObject):
    Name = "MeasurableService"

    def GetMeasurable(self, target: Any, _code: int) -> Any:
        obj = unwrap(target)
        if isinstance(obj, Shape):
            obj = obj.Parent.Parent if obj.Parent is not None else None
        if not isinstance(obj, Body):
            raise _not_modelled("a measurable for this element (bodies and solid features only)")
        if obj.Shapes.Count == 0:
            raise MockError("GetMeasurable: the body holds no solid")
        return VolumeMeasurable(obj)


# ── Selection, windows, viewer ──


def _part_of(active_object: Any) -> Any:
    """The Part behind an editor's ActiveObject (3D Shape or 3D Part), or None."""
    if isinstance(active_object, Part):
        return active_object
    reference = getattr(active_object, "ReferenceRootOccurrenceOf", None)
    for rep_instance in getattr(reference, "RepInstances", None) or []:
        try:
            return rep_instance.ReferenceInstanceOf.GetItem("Part")
        except MockError:
            continue
    return None


class SelectedElement(MockObject):
    def __init__(self, value: Any) -> None:
        self.Value = unwrap(value)
        self.Name = str(getattr(self.Value, "Name", ""))
        self.Type = type(self.Value).__name__
        self.Reference = value if isinstance(value, Reference) else Reference(self.Value)
        self.LeafProduct = None


class Selection(MockObject):
    Name = "Selection"

    def __init__(self, editor: Any = None) -> None:
        self._editor = editor
        self._items: list[SelectedElement] = []

    def Clear(self) -> None:
        self._items = []

    def Add(self, obj: Any) -> None:
        if obj is None:
            raise MockError("Selection.Add(None)")
        self._items.append(SelectedElement(obj))

    @property
    def Count(self) -> int:
        return len(self._items)

    @property
    def Count2(self) -> int:
        return len(self._items)

    def Item(self, index: int) -> SelectedElement:
        if index < 1 or index > len(self._items):
            raise MockError(f"Selection.Item({index}): index out of range (1..{len(self._items)})")
        return self._items[index - 1]

    def Item2(self, index: int) -> SelectedElement:
        return self.Item(index)

    def Search(self, query: str) -> None:
        """Only the by-name form `Name=<name>,all` is modelled (bodies,
        sketches, solid features and origin planes of the editor's part)."""
        match = re.match(r"^Name='?(.+?)'?,all$", str(query))
        part = _part_of(getattr(self._editor, "ActiveObject", None))
        if not match or part is None:
            raise _not_modelled(
                f"Selection.Search({query!r}): there is no topology and only "
                "'Name=<name>,all' searches of a part are supported"
            )
        self._items = [SelectedElement(o) for o in part._all_objects() if o.Name == match.group(1)]

    def Delete(self) -> None:
        for element in self._items:
            value = element.Value
            parent = getattr(value, "Parent", None)
            if not isinstance(parent, Collection) or not parent._discard(value):
                raise MockError(f"Selection.Delete: '{element.Name}' cannot be deleted in the mock")
        self._items = []

    def Copy(self) -> None:
        raise _not_modelled("Selection.Copy (no clipboard)")

    def Paste(self) -> None:
        raise _not_modelled("Selection.Paste (no clipboard)")


class Viewpoint3D(MockObject):
    Name = "Viewpoint3D"

    def __init__(self) -> None:
        self.sight = [-1.0, -1.0, -1.0]
        self.up = [0.0, 0.0, 1.0]
        self.Zoom = 1.0

    def PutSightDirection(self, vector: Any) -> None:
        self.sight = [float(v) for v in vector]

    def PutUpDirection(self, vector: Any) -> None:
        self.up = [float(v) for v in vector]

    def _fill_GetSightDirection(self) -> list[float]:
        return list(self.sight)

    def _fill_GetUpDirection(self) -> list[float]:
        return list(self.up)


class Viewpoint2D(MockObject):
    Name = "Viewpoint2D"

    def __init__(self) -> None:
        self.origin = [0.0, 0.0]
        self.Zoom = 1.0

    def PutOrigin(self, origin: Any) -> None:
        self.origin = [float(v) for v in origin]

    def _fill_GetOrigin(self) -> list[float]:
        return list(self.origin)


class Viewer(MockObject):
    Name = "Viewer"

    def __init__(self, app: Application, two_d: bool) -> None:
        self._app = app
        self.reframes = 0
        self.captures: list[str] = []
        if two_d:
            self.Viewpoint2D = Viewpoint2D()
        else:
            self.Viewpoint3D = Viewpoint3D()

    def Reframe(self) -> None:
        self.reframes += 1

    def Update(self) -> None:
        return None

    def CaptureToFile(self, capture_format: int, path: str) -> None:
        self._app.capture_count += 1
        write_placeholder(path, int(capture_format), self._app.capture_count)
        self.captures.append(str(path))


class Window(MockObject):
    def __init__(self, app: Application, editor: Editor, caption: str, two_d: bool) -> None:
        self._app = app
        self._editor = editor
        self.Caption = caption
        self.Name = caption
        self.ActiveViewer = Viewer(app, two_d)
        self.Viewers = Collection("Viewers", self, [self.ActiveViewer])
        self.Width, self.Height = 1280, 800

    def Activate(self) -> None:
        self._app.ActiveEditor = self._editor
        self._app.ActiveWindow = self

    def Close(self) -> None:
        self._app._close(self)


class Editor(MockObject):
    Name = "Editor"

    def __init__(self, active_object: Any, services: dict[str, Any]) -> None:
        self.ActiveObject = active_object
        self.Selection = Selection(self)
        self._services = services

    def GetService(self, name: str) -> Any:
        if name not in self._services:
            raise _not_modelled(f"the editor service '{name}' for this content")
        return self._services[name]


# ── Drawing ──


_TEXT = MOCK_ENUMS["CatTextProperty"]
# Per-character values of a fresh text (everything else reads 0).
_TEXT_DEFAULTS = {_TEXT["catColor"]: 255, _TEXT["catFontName"]: 1, _TEXT["catCharRatio"]: 100}
_TEXT_EXCLUSIVE = {
    _TEXT["catUnderline"]: _TEXT["catOverline"],
    _TEXT["catOverline"]: _TEXT["catUnderline"],
    _TEXT["catSubscript"]: _TEXT["catSuperscript"],
    _TEXT["catSuperscript"]: _TEXT["catSubscript"],
}


class DrawingText(MockObject):
    """Text annotation behaving as measured live on R428 SP6 (see
    MODEL_ASSUMPTIONS)."""

    def __init__(self, name: str, text: str, x: float, y: float) -> None:
        self.Name = name
        self.x, self.y = float(x), float(y)
        self.FrameType = 0
        self.AnchorPosition = 1
        self.Angle = 0.0
        self._wrapping_width: float | None = None
        self._font_name = "Mock Sans"
        self._font_size = 3.5
        self._text = str(text)
        # One {property code: value} per character, plus its own "font".
        self._chars: list[dict[Any, Any]] = [self._blank() for _ in self._text]
        self.Parent: Any = None

    def _blank(self) -> dict[Any, Any]:
        return {
            **_TEXT_DEFAULTS, _TEXT["catFontSize"]: round(self._font_size * 1000), "font": self._font_name,
        }

    @property
    def Text(self) -> str:
        return self._text

    @Text.setter
    def Text(self, value: str) -> None:
        self._text = str(value)
        self._chars = [self._blank() for _ in self._text]

    @property
    def WrappingWidth(self) -> float:
        if self._wrapping_width is None:
            raise MockError("The method WrappingWidth failed (the text has no wrapping width)")
        return self._wrapping_width

    @WrappingWidth.setter
    def WrappingWidth(self, value: float) -> None:
        self._wrapping_width = float(value)

    def _written(self, first: int, count: int) -> list[int]:
        """0-based indexes a WRITE touches: start 0 = all, past the end = none."""
        first, count = int(first), int(count)
        if count < 0:
            raise MockError("substring call: the character count cannot be negative")
        total = len(self._chars)
        if first == 0:
            return list(range(total))
        if first < 0 or first > total:
            return []
        return list(range(first - 1, min(first - 1 + count, total)))

    def _value(self, index: int, prop: int) -> int:
        if prop == _TEXT["catParagraph"]:
            return int(self._text[index] == "\n")
        return int(self._chars[index].get(prop, 0))

    def SetParameterOnSubString(self, prop: int, first: int, count: int, value: int) -> None:
        prop, value = int(prop), int(value)
        span = self._written(first, count)
        if not span or prop == _TEXT["catPlain"]:
            return
        if prop == _TEXT["catParagraph"]:
            if value:  # an action: a line break after the range
                at = span[-1] + 1
                self._text = self._text[:at] + "\n" + self._text[at:]
                self._chars.insert(at, dict(self._chars[at - 1]))
            return
        if prop == _TEXT["catAlignment"]:  # a paragraph property
            start = self._text.rfind("\n", 0, span[0]) + 1
            end = self._text.find("\n", span[-1])
            span = list(range(start, len(self._chars) if end < 0 else end + 1))
        if prop == _TEXT["catColor"]:  # live: a write of 1 read back 255
            value = (value & 0xFFFFFFFF) | 0xFF
            value = value - (1 << 32) if value >= (1 << 31) else value
        for index in span:
            self._chars[index][prop] = value
            if value and prop in _TEXT_EXCLUSIVE:
                self._chars[index][_TEXT_EXCLUSIVE[prop]] = 0

    def GetParameterOnSubString(self, prop: int, first: int, count: int) -> int:
        prop, first = int(prop), int(first)
        total = len(self._chars)
        if not total or prop == _TEXT["catPlain"]:
            return 0
        if first == 0:  # the whole text: 0 when mixed (-1 for the alignment)
            values = {self._value(index, prop) for index in range(total)}
            return values.pop() if len(values) == 1 else (-1 if prop == _TEXT["catAlignment"] else 0)
        return self._value(min(max(first, 1), total) - 1, prop)  # past the end: the last one

    def SetFontName(self, first: int, count: int, name: str) -> None:
        if int(first) == 0:
            self._font_name = str(name)
        for index in self._written(first, count):
            self._chars[index]["font"] = str(name)

    def GetFontName(self, first: int, _count: int) -> str:
        if int(first) == 0 or not self._chars:
            return self._font_name
        return self._chars[min(int(first), len(self._chars)) - 1]["font"]

    def SetFontSize(self, first: int, count: int, size: float) -> None:
        if int(first) == 0:
            self._font_size = float(size)
        for index in self._written(first, count):
            self._chars[index][_TEXT["catFontSize"]] = round(float(size) * 1000)

    def GetFontSize(self, first: int, _count: int) -> float:
        if int(first) == 0 or not self._chars:
            return self._font_size
        return self._chars[min(int(first), len(self._chars)) - 1][_TEXT["catFontSize"]] / 1000.0


class Texts(Collection):
    def Add(self, text: str, x: float, y: float) -> DrawingText:
        view: DrawingView = self.Parent
        # R428 names a new text 'Text 1' (a space), not 'Text.1'.
        name = view._sheet._drawing._next_name("Text").replace(".", " ")
        item = DrawingText(name, text, x, y)
        item.Parent = self
        return self._append(item)

    def Remove(self, index: int) -> None:
        self._discard(self.Item(index))


class DrawingView(MockObject):
    def __init__(self, sheet: DrawingSheet, name: str) -> None:
        self._sheet = sheet
        self.Name = name
        self.Parent = sheet
        self.x = self.y = 0.0
        self.Scale = 1.0
        self.Angle = 0.0
        self.Texts = Texts("Texts", self)
        self.Tables = Collection("Tables", self)
        self.Dimensions = Collection("Dimensions", self)
        self.Components = Collection("Components", self)
        self.GeometricElements = Collection("GeometricElements", self)

    def Activate(self) -> None:
        self._sheet.Views.ActiveView = self


class DrawingViews(Collection):
    ActiveView: Any = None

    def Add(self, name: str) -> DrawingView:
        return self._append(DrawingView(self.Parent, str(name)))


class DrawingSheet(MockObject):
    def __init__(self, drawing: DrawingRoot, name: str) -> None:
        self._drawing = drawing
        self.Name = name
        self.Parent = drawing
        self.PaperSize = 5  # placeholder code for A4
        self.Orientation = 1
        self.Scale = 1.0
        self.ProjectionMethod = 0
        self.Views = DrawingViews("Views", self)
        main = self.Views.Add("Main View")
        self.Views.Add("Background View")
        self.Views.ActiveView = main

    def GetPaperWidth(self) -> float:
        return 297.0

    def GetPaperHeight(self) -> float:
        return 210.0

    def Activate(self) -> None:
        self._drawing.Sheets.ActiveSheet = self


class DrawingSheets(Collection):
    ActiveSheet: Any = None

    def Add(self, name: str) -> DrawingSheet:
        return self._append(DrawingSheet(self.Parent, str(name)))


class DrawingRoot(MockObject):
    def __init__(self, name: str) -> None:
        self.Name = name
        self.Parent: Any = None
        self._counters: dict[str, int] = {}
        self.Standard = 1
        self.Sheets = DrawingSheets("Sheets", self)
        self.Sheets.ActiveSheet = self.Sheets.Add("Sheet.1")

    def _next_name(self, stem: str) -> str:
        number = self._counters.get(stem, 0) + 1
        self._counters[stem] = number
        return f"{stem}.{number}"

    def Update(self) -> None:
        return None


# ── Application ──


class SystemService(MockObject):
    """Evaluate emulation for the out-parameter helpers of catia_mcp.automation."""

    Name = "SystemService"
    _PREFIXES: ClassVar[dict[str, str]] = {"catia_mcp_obj": "_out_", "catia_mcp_fill": "_fill_", "catia_mcp_out": "_outs_"}

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def Evaluate(self, code: str, _language: int, function: str, params: Any) -> Any:
        prefix = self._PREFIXES.get(function)
        if prefix is None:
            raise _not_modelled(f"a script engine (Evaluate of function '{function}')")
        match = re.search(r"\bo\.([A-Za-z_]\w*)", code)
        if not match or not params:
            raise MockError("Evaluate: the helper script names no member of its target")
        method = match.group(1)
        self.calls.append((function, method))
        target, *args = list(params)
        handler = getattr(unwrap(target), f"{prefix}{method}", None)
        if handler is None:
            raise _not_modelled(f"{type(unwrap(target)).__name__}.{method} (out-parameter call)")
        return handler(*args)

    def Environ(self, _name: str) -> str:
        return ""


class SystemConfiguration(MockObject):
    Name = "SystemConfiguration"
    Version = 6
    Release = 0
    ServicePack = 0
    ProductCount = 0
    OperatingSystem = "mock"


class NewService(MockObject):
    """PLMNewService: PLMCreate(type, oEditor)."""

    Name = "PLMNewService"

    def __init__(self, app: Application) -> None:
        self._app = app

    def PLMCreate(self, plm_type: str) -> Editor:
        return self._app.create(str(plm_type))

    def _out_PLMCreate(self, plm_type: str) -> Editor:
        return self._app.create(str(plm_type))


class Application(MockObject):
    """Mock 3DEXPERIENCE Application: one in-memory session."""

    Name = "CATIA"
    Caption = "3DEXPERIENCE (catia-mcp mock session, not CATIA)"
    FullName = "catia-mcp mock"

    def __init__(self) -> None:
        self.Visible = True
        self.DisplayFileAlerts = True
        self.RefreshDisplay = True
        self.Interactive = True
        self.SystemService = SystemService()
        self.SystemConfiguration = SystemConfiguration()
        self.Editors = Collection("Editors", self)
        self.Windows = Collection("Windows", self)
        self.ActiveEditor: Any = None
        self.ActiveWindow: Any = None
        self.capture_count = 0
        self.commands: list[str] = []
        self.created: list[str] = []
        self.mock_enums = {name: dict(values) for name, values in MOCK_ENUMS.items()}
        self._serial = 0
        self._session_services: dict[str, Any] = {"PLMNewService": NewService(self)}

    # ── session services ──

    def GetSessionService(self, name: str) -> Any:
        if name not in self._session_services:
            raise _not_modelled(f"the session service '{name}' (no 3DSpace database)")
        return self._session_services[name]

    def StartCommand(self, name: str) -> None:
        raise _not_modelled(f"the UI command '{name}'")

    # ── content ──

    def _plm_id(self, prefix: str) -> str:
        self._serial += 1
        return f"mock-{prefix}-{self._serial:08d}"

    def _open(self, active_object: Any, title: str, services: dict[str, Any], two_d: bool = False) -> Editor:
        editor = Editor(active_object, services)
        window = Window(self, editor, f"{title} A.1", two_d)
        self.Editors._append(editor)
        self.Windows._append(window)
        window.Activate()
        return editor

    def _close(self, window: Window) -> None:
        self.Windows._discard(window)
        self.Editors._discard(window._editor)
        if self.ActiveWindow is window:
            self.ActiveWindow = None
            self.ActiveEditor = None
            if self.Windows.Count:
                self.Windows.Item(self.Windows.Count).Activate()

    def _new_part(self, title: str) -> tuple[Part, RepReference]:
        part = Part(title)
        rep = RepReference(
            "3DShape", {"Part": part}, V_Name=title, PLM_ExternalID=self._plm_id("3sh"),
            revision="A", current="IN_WORK",
        )
        part.Parent = rep
        return part, rep

    def create(self, plm_type: str) -> Editor:
        """What PLMNewService.PLMCreate does: new unsaved content in a new,
        active editor."""
        number = len(self.created) + 1
        measure = {"MeasurableService": MeasurableService()}
        if plm_type == "3DShape":
            part, _rep = self._new_part(f"Mock 3D Shape {number}")
            editor = self._open(part, part.Name, measure)
        elif plm_type == "3DPart":
            title = f"Mock 3D Part {number}"
            _part, rep = self._new_part(title)
            reference = VPMReference(
                "VPMReference", [rep], V_Name=title, PLM_ExternalID=self._plm_id("prd"),
                revision="A", current="IN_WORK",
            )
            root = RootOccurrence(reference)
            editor = self._open(root, title, {**measure, "PLMProductService": ProductService(root)})
        elif plm_type == "VPMReference":
            title = f"Mock Physical Product {number}"
            reference = VPMReference(
                "VPMReference", [], V_Name=title, PLM_ExternalID=self._plm_id("prd"),
                revision="A", current="IN_WORK",
            )
            root = RootOccurrence(reference)
            editor = self._open(root, title, {"PLMProductService": ProductService(root)})
        elif plm_type == "Drawing":
            title = f"Mock Drawing {number}"
            drawing = DrawingRoot(title)
            drawing.Parent = RepReference(
                "Drawing", {"DrawingRoot": drawing}, V_Name=title,
                PLM_ExternalID=self._plm_id("drw"), revision="A", current="IN_WORK",
            )
            editor = self._open(drawing, title, {}, two_d=True)
        else:
            raise MockError(f"PLMCreate failed: the mock knows no PLM type '{plm_type}'")
        self.created.append(plm_type)
        return editor
