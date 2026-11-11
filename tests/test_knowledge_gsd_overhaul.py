"""Knowledgeware and GSD overhaul (0.4.0): structured results, typed errors,
truthful schemas, the in-work object restored after GSD elements, the
default geometrical set, effect checks on the solid bridges and the new
feature-detected construction tools.

Offline contract tests on doubles; they prove orchestration, not live CATIA
behaviour.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator

from catia_mcp.connection import PLATFORM_3DX, CATIAConnection
from catia_mcp.errors import CATIAToolError, InvalidArgument, ObjectNotFound, UnsupportedCapability
from catia_mcp.tools.gsd import GSDTools
from catia_mcp.tools.knowledge import KnowledgeTools
from tests.fakes import App3DX, Coll, Selection, make_part


def connected(app) -> CATIAConnection:
    conn = CATIAConnection(platform=PLATFORM_3DX)
    conn.app = app
    conn.platform = PLATFORM_3DX
    return conn


# ══ Knowledgeware ══


class Param:
    def __init__(self, name, value=None, kind="real"):
        self.Name, self.Value, self.kind = name, value, kind
        self.OptionalRelation = None
        self.unit = ""

    def ValuateFromString(self, text):
        unit = text.lstrip("0123456789.-e")
        if self.kind not in ("LENGTH", "ANGLE"):
            raise RuntimeError("not a dimension")
        self.Value, self.unit = float(text[: len(text) - len(unit)]), unit

    def ValueAsString(self):
        return f"{self.Value:g}{self.unit}" if self.unit else str(self.Value)


class Params(Coll):
    def CreateDimension(self, name, kind, value):
        return self._add(Param(name, value, kind))

    def CreateReal(self, name, value):
        return self._add(Param(name, value))

    CreateInteger = CreateString = CreateBoolean = CreateReal

    def _add(self, param):
        self.append(param)
        return param


class Relations(Coll):
    def __init__(self):
        super().__init__()
        self.tables: list = []

    def CreateFormula(self, name, comment, target, body):
        relation = SimpleNamespace(Name=name, Comment=comment, Value=body, target=target, Activated=True)
        relation.Modify = lambda new: setattr(relation, "Value", new)
        target.OptionalRelation = relation
        self.append(relation)
        return relation

    def CreateDesignTable(self, name, comment, copy, path):
        table = SimpleNamespace(Name=name, Comment=comment, copy=copy, path=path, associations=[],
                                refuse=set())

        def associate(param, column):
            if column in table.refuse:
                raise RuntimeError("no such column")
            table.associations.append((param.Name, column))

        table.AddAssociation = associate
        self.tables.append(table)
        self.append(table)
        return table

    def Remove(self, name):
        self.items = [r for r in self.items if r.Name != name]


def knowledge_rig(*, fail_updates=0):
    part = make_part()
    part.Parameters = Params()
    part.Relations = Relations()
    part.updates = 0
    state = {"fail": fail_updates}

    def update():
        part.updates += 1
        if state["fail"] > 0:
            state["fail"] -= 1
            raise RuntimeError("cyclic relation")

    part.Update = update
    app = App3DX()
    app.open_editor(part, "Shape")
    return KnowledgeTools(connected(app)), part


def test_create_parameter_returns_the_value_read_back():
    tools, part = knowledge_rig()
    length = tools.execute("catia_create_parameter", {"name": "Thickness", "type": "length", "value": 5})
    assert length["ok"] and length["effects"]["modified"] is True
    assert length["data"] == {
        "name": "Thickness", "type": "length", "value": 5.0, "value_string": "5mm",
        "unit": "mm", "created": True,
    }
    count = tools.execute("catia_create_parameter", {"name": "Count", "type": "integer", "value": 4.0})
    assert count["data"]["value"] == 4 and isinstance(part.Parameters.Item("Count").Value, int)
    flag = tools.execute("catia_create_parameter", {"name": "On", "type": "boolean", "value": "false"})
    assert flag["data"]["value"] is False  # not bool("false")


def test_existing_parameter_is_set_and_no_change_is_reported():
    tools, _part = knowledge_rig()
    tools.execute("catia_create_parameter", {"name": "Thickness", "type": "length", "value": 5})
    again = tools.execute("catia_create_parameter", {"name": "Thickness", "type": "length", "value": 8})
    assert again["data"]["created"] is False and again["data"]["old_value"] == 5.0
    assert again["data"]["value"] == 8.0 and again["effects"]["modified"] is True
    same = tools.execute("catia_create_parameter", {"name": "Thickness", "type": "length", "value": 8})
    assert same["effects"]["modified"] is False
    tools.execute("catia_create_parameter", {"name": "Ratio", "type": "real", "value": 1.5})
    with pytest.raises(InvalidArgument, match="already exists"):
        tools.execute("catia_create_parameter", {"name": "Ratio", "type": "length", "value": 2})


@pytest.mark.parametrize(
    "ptype, value",
    [("length", "abc"), ("integer", 2.5), ("boolean", "maybe"), ("string", 3), ("real", True)],
)
def test_parameter_values_are_validated_before_catia(ptype, value):
    tools, part = knowledge_rig()
    with pytest.raises(InvalidArgument) as info:
        tools.execute("catia_create_parameter", {"name": "P", "type": ptype, "value": value})
    assert info.value.modified is False and part.Parameters.Count == 0 and part.updates == 0


def test_set_parameter_update_failure_restores_the_old_value():
    tools, part = knowledge_rig()
    tools.execute("catia_create_parameter", {"name": "T", "type": "length", "value": 5})
    part.Update = lambda: (_ for _ in ()).throw(RuntimeError("update error")) if part.Parameters.Item("T").Value == 9 else None
    with pytest.raises(CATIAToolError) as info:
        tools.execute("catia_create_parameter", {"name": "T", "type": "length", "value": 9})
    assert info.value.code == "UPDATE_FAILED" and info.value.modified is False
    assert part.Parameters.Item("T").Value == 5.0


def test_formula_create_update_and_rollback():
    tools, part = knowledge_rig()
    tools.execute("catia_create_parameter", {"name": "T", "type": "length", "value": 5})
    created = tools.execute(
        "catia_set_formula", {"name": "F1", "target_parameter": "T", "expression": "2mm * 3", "comment": "c"}
    )
    assert created["data"]["created"] is True and created["data"]["name"] == "F1"
    updated = tools.execute(
        "catia_set_formula", {"name": "F1", "target_parameter": "T", "expression": "9mm", "comment": "new"}
    )
    assert updated["data"]["created"] is False and updated["data"]["previous_expression"] == "2mm * 3"
    relation = part.Relations.Item("F1")
    assert relation.Value == "9mm" and relation.Comment == "new"  # the comment input is consumed

    # A driven parameter cannot be valuated through catia_create_parameter.
    with pytest.raises(CATIAToolError) as driven:
        tools.execute("catia_create_parameter", {"name": "T", "type": "length", "value": 1})
    assert driven.value.code == "PARAMETER_DRIVEN" and driven.value.modified is False

    with pytest.raises(ObjectNotFound) as missing:
        tools.execute("catia_set_formula", {"name": "F2", "target_parameter": "Nope", "expression": "1"})
    assert missing.value.modified is False


def test_formula_that_breaks_the_update_is_undone():
    tools, part = knowledge_rig()
    tools.execute("catia_create_parameter", {"name": "T", "type": "length", "value": 5})
    tools.execute("catia_create_parameter", {"name": "U", "type": "length", "value": 5})
    tools.execute("catia_set_formula", {"name": "F1", "target_parameter": "T", "expression": "1mm"})

    def update():
        bodies = [r.Value for r in part.Relations.items]
        if "bad" in bodies:
            raise RuntimeError("syntax error")

    part.Update = update
    with pytest.raises(CATIAToolError) as new:
        tools.execute("catia_set_formula", {"name": "F2", "target_parameter": "U", "expression": "bad"})
    assert new.value.code == "UPDATE_FAILED" and new.value.modified is False
    assert [r.Name for r in part.Relations.items] == ["F1"] and "removed again" in str(new.value)

    with pytest.raises(CATIAToolError) as edit:
        tools.execute("catia_set_formula", {"name": "F1", "target_parameter": "T", "expression": "bad"})
    assert edit.value.code == "UPDATE_FAILED" and edit.value.modified is False
    assert part.Relations.Item("F1").Value == "1mm"  # previous expression restored


def test_relations_list_and_delete():
    tools, part = knowledge_rig()
    empty = tools.execute("catia_list_relations", {})
    assert empty["ok"] and empty["data"]["relations"] == [] and "No relations" in empty["message"]
    tools.execute("catia_create_parameter", {"name": "T", "type": "length", "value": 5})
    tools.execute("catia_set_formula", {"name": "F1", "target_parameter": "T", "expression": "Width / 2"})
    listed = tools.execute("catia_list_relations", {"filter": "WIDTH"})
    assert listed["data"]["relations"] == [
        {"index": 1, "name": "F1", "body": "Width / 2", "activated": True}
    ]
    assert tools.execute("catia_list_relations", {"filter": "zzz"})["data"]["count"] == 0

    deleted = tools.execute("catia_delete_relation", {"name": "F1"})
    assert deleted["data"] == {"name": "F1", "deleted": True, "body": "Width / 2"}
    with pytest.raises(ObjectNotFound) as missing:
        tools.execute("catia_delete_relation", {"name": "F1"})
    assert missing.value.modified is False

    tools.execute("catia_set_formula", {"name": "F2", "target_parameter": "T", "expression": "1mm"})
    part.Relations.Remove = lambda name: None
    with pytest.raises(CATIAToolError) as no_effect:
        tools.execute("catia_delete_relation", {"name": "F2"})
    assert no_effect.value.code == "FEATURE_NO_EFFECT"


def test_design_table_checks_inputs_then_reports_associations(tmp_path):
    tools, part = knowledge_rig()
    sheet = tmp_path / "table.txt"
    sheet.write_text("A\tB\n1\t2\n")
    for name in ("A", "B"):
        tools.execute("catia_create_parameter", {"name": name, "type": "real", "value": 1})
    base = {"name": "DT", "parameters": ["A", "B"]}

    with pytest.raises(InvalidArgument, match="absolute"):
        tools.execute("catia_create_design_table", {**base, "file_path": "table.txt"})
    with pytest.raises(ObjectNotFound, match="does not exist"):
        tools.execute("catia_create_design_table", {**base, "file_path": str(tmp_path / "missing.txt")})
    with pytest.raises(ObjectNotFound, match="Unknown parameter"):
        tools.execute("catia_create_design_table", {"name": "DT", "parameters": ["A", "Z"], "file_path": str(sheet)})
    with pytest.raises(InvalidArgument, match="more than once"):
        tools.execute("catia_create_design_table", {"name": "DT", "parameters": ["A", "A"], "file_path": str(sheet)})
    assert part.Relations.tables == []  # nothing created by the refused calls

    result = tools.execute("catia_create_design_table", {**base, "file_path": str(sheet), "copy_mode": False})
    assert result["ok"] and result["data"]["associations"] == ["A", "B"]
    assert result["data"]["copy_mode"] is False and part.Relations.tables[0].copy is False

    original = part.Relations.CreateDesignTable

    def refusing(*args):
        table = original(*args)
        table.refuse = {"B"}
        return table

    part.Relations.CreateDesignTable = refusing
    partial = tools.execute("catia_create_design_table", {**base, "name": "DT2", "file_path": str(sheet)})
    assert partial["ok"] is False and partial["code"] == "ASSOCIATION_FAILED"
    assert partial["effects"]["modified"] is True
    assert partial["data"]["associations"] == ["A"]
    assert partial["data"]["failed_associations"][0]["parameter"] == "B"


# ══ GSD ══


class Shape:
    def __init__(self, name, kind, args=()):
        self.Name, self.kind, self.args = name, kind, args


class HybridFactory:
    """HybridShapeFactory exposing the methods named in `methods`."""

    BASE = (
        "AddNewPointCoord", "AddNewLinePtPt", "AddNewPlaneOffset", "AddNewDirectionByCoord",
        "AddNewExtrude", "AddNewCircleCtrRad", "AddNewJoin", "AddNewFill",
    )
    NEW = (
        "AddNewLinePtDir", "AddNewPlaneNormal", "AddNewPlaneAngle", "AddNewDirection",
        "AddNewCurvePar", "AddNewBoundaryOfSurface", "AddNewExtrapolLength",
    )

    def __init__(self, methods):
        self.created: list[Shape] = []
        self.counts: dict[str, int] = {}
        for method in methods:
            setattr(self, method, self._maker(method))

    def _maker(self, method):
        kind = method.removeprefix("AddNew")

        def make(*args):
            self.counts[kind] = self.counts.get(kind, 0) + 1
            shape = Shape(f"{kind}.{self.counts[kind]}", kind, args)
            shape.SetLimitation = lambda value: None
            shape.AddBound = lambda ref: None
            self.created.append(shape)
            return shape

        return make


class HybridBodies(Coll):
    def __init__(self, part, items=()):
        super().__init__(list(items))
        self.part = part

    def Add(self):
        geoset = make_geoset(f"Geometrical Set.{self.Count + 1}")
        self.append(geoset)
        self.part.InWorkObject = geoset  # as CATIA does
        return geoset


def make_geoset(name, shapes=()):
    geoset = SimpleNamespace(Name=name, HybridShapes=Coll(list(shapes)), HybridSketches=Coll(), HybridBodies=Coll())
    geoset.AppendHybridShape = geoset.HybridShapes.append
    return geoset


class GsdRig:
    def __init__(self, *, methods=HybridFactory.BASE + HybridFactory.NEW, geosets=(), volumes=None):
        self.part = make_part()
        self.part.HybridBodies = HybridBodies(self.part, geosets)
        self.part.HybridShapeFactory = self.factory = HybridFactory(methods)
        self.part.OriginElements = SimpleNamespace(PlaneXY="xy", PlaneYZ="yz", PlaneZX="zx")
        self.part.CreateReferenceFromObject = lambda obj: ("ref", obj)
        self.part.InWorkObject = self.part.MainBody
        self.fail_update: set[str] = set()
        self.in_work_at_update: list = []
        self.part.UpdateObject = self._update
        self.volumes = list(volumes or [])
        self.app = App3DX()
        service = SimpleNamespace(GetMeasurable=self._measurable)
        editor = self.app.open_editor(self.part, "Shape", {"MeasurableService": service})
        self.selection = editor.Selection = Selection()
        self.deleted: list = []
        self.selection.Delete = lambda: self.deleted.extend(self.selection.items)
        self.tools = GSDTools(connected(self.app))

    def _update(self, obj):
        self.in_work_at_update.append(self.part.InWorkObject)
        if getattr(obj, "kind", None) in self.fail_update:
            raise RuntimeError("update error")

    def _measurable(self, target, code):
        if not self.volumes:
            raise RuntimeError("no volume")
        value = self.volumes.pop(0) if len(self.volumes) > 1 else self.volumes[0]
        return SimpleNamespace(GetVolume=lambda: value / 1e9)

    def call(self, tool, /, **arguments):
        return self.tools.execute(tool, arguments)


def test_gsd_element_is_structured_and_restores_the_in_work_object():
    rig = GsdRig()
    result = rig.call("catia_gsd_point", x=1, y=2, z=3, name="P1")
    assert result["ok"] and result["effects"]["modified"] is True
    assert result["data"] == {"element": "P1", "geoset": "GSD_Set"}
    assert "Element: 'P1' in geometrical set 'GSD_Set'" in result["message"]
    point = rig.factory.created[0]
    assert rig.in_work_at_update == [point]  # in work for its own update, as before
    assert rig.part.InWorkObject is rig.part.MainBody  # and put back: no leak onto the shape


def test_in_work_object_is_restored_after_a_failed_update_too():
    rig = GsdRig()
    rig.fail_update = {"PointCoord"}
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_gsd_point", x=0, y=0, z=0)
    assert info.value.code == "UPDATE_FAILED" and info.value.modified is None
    assert "removed from the tree" in str(info.value)
    assert rig.deleted == [rig.factory.created[0]] and rig.selection.items == []
    assert rig.part.InWorkObject is rig.part.MainBody


def test_failed_update_whose_delete_fails_does_not_claim_removal():
    rig = GsdRig()
    rig.fail_update = {"PointCoord"}

    def refuse():
        raise RuntimeError("cannot delete")

    rig.selection.Delete = refuse
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_gsd_point", x=0, y=0, z=0)
    assert "could NOT be removed" in str(info.value) and "was removed" not in str(info.value)


def test_default_set_is_never_someone_elses_first_set():
    theirs = make_geoset("MCP_Construction")
    rig = GsdRig(geosets=[theirs])
    result = rig.call("catia_gsd_point", x=0, y=0, z=0)
    assert result["data"]["geoset"] == "GSD_Set" and theirs.HybridShapes.Count == 0
    assert [g.Name for g in rig.part.HybridBodies.items] == ["MCP_Construction", "GSD_Set"]

    chosen = rig.call("catia_gsd_set_active_geoset", name="MCP_Construction")
    assert chosen["effects"]["modified"] is False
    assert rig.call("catia_gsd_point", x=1, y=0, z=0)["data"]["geoset"] == "MCP_Construction"
    with pytest.raises(ObjectNotFound) as missing:
        rig.call("catia_gsd_set_active_geoset", name="Nope")
    assert missing.value.modified is False and "MCP_Construction" in str(missing.value)


def test_remembered_set_does_not_leak_into_another_part():
    rig = GsdRig()
    rig.call("catia_gsd_create_geoset", name="Wire")
    other = GsdRig()
    same_name = make_geoset("Wire")
    other.part.HybridBodies.append(same_name)
    other.part.Parent.attributes["PLM_ExternalID"] = "rep-other"
    rig.app.open_editor(other.part, "Other")
    listed = rig.call("catia_gsd_list_elements")
    assert listed["data"]["active_geoset"] is None  # remembered for the first part only
    assert rig.call("catia_gsd_point", x=0, y=0, z=0)["data"]["geoset"] == "GSD_Set"
    assert same_name.HybridShapes.Count == 0


def test_create_geoset_puts_the_in_work_object_back():
    rig = GsdRig()
    result = rig.call("catia_gsd_create_geoset", name="Wire")
    assert result["data"] == {"geoset": "Wire", "active_geoset": "Wire"}
    assert rig.part.InWorkObject is rig.part.MainBody
    listed = rig.call("catia_gsd_list_elements")
    assert listed["effects"]["modified"] is False
    assert listed["data"]["geometrical_sets"] == [{"name": "Wire", "elements": [], "sketches": []}]
    assert listed["data"]["in_work_object"] == "PartBody"


def test_helper_points_are_named_and_typed_errors_keep_modified_honest():
    rig = GsdRig()
    line = rig.call("catia_gsd_line", point1=[0, 0, 0], point2=[1, 0, 0], name="L1")
    assert line["data"]["helper_points"] == ["PointCoord.1", "PointCoord.2"]
    with pytest.raises(ObjectNotFound) as after_point:
        rig.call("catia_gsd_line", point1=[0, 0, 0], point2="Missing")
    assert after_point.value.modified is None  # a point was created before the lookup failed
    with pytest.raises(ObjectNotFound) as untouched:
        rig.call("catia_gsd_line", point1="Missing", point2="Other")
    assert untouched.value.modified is False
    with pytest.raises(InvalidArgument) as bad:
        rig.call("catia_gsd_line", point1=[0, 0], point2="L1")
    assert bad.value.modified is False


@pytest.mark.parametrize(
    "tool, arguments",
    [
        ("catia_gsd_circle", {"center": [0, 0, 0], "support_plane": "xy", "radius": 0}),
        ("catia_gsd_extrude", {"profile": "L1", "direction": [0, 0, 0], "limit1": 5}),
        ("catia_gsd_point_on_curve", {"curve": "L1", "ratio": 1.5}),
        ("catia_gsd_join", {"elements": ["L1"]}),
        ("catia_gsd_offset_curve", {"curve": "L1", "support": "xy", "offset": -1}),
        ("catia_gsd_plane_point_normal", {"point": [0, 0, 0], "normal": [0, 0, 0]}),
        ("catia_gsd_line_point_direction", {"point": [0, 0, 0], "direction": [0, 0, 1], "length": 0}),
    ],
)
def test_bad_values_are_refused_before_anything_is_created(tool, arguments):
    rig = GsdRig()
    with pytest.raises(InvalidArgument) as info:
        rig.call(tool, **arguments)
    assert info.value.modified is False and rig.factory.created == []


def test_new_construction_tools_build_the_documented_calls():
    rig = GsdRig()
    rig.call("catia_gsd_line", point1=[0, 0, 0], point2=[10, 0, 0], name="L1")

    plane = rig.call("catia_gsd_plane_point_normal", point=[0, 0, 5], normal=[0, 0, 2], name="Top")
    assert plane["data"]["element"] == "Top" and plane["data"]["helper_line"] == "Top_normal"
    assert plane["data"]["helper_points"] == ["PointCoord.3"]
    helper = next(s for s in rig.factory.created if s.kind == "LinePtDir")
    normal_plane = next(s for s in rig.factory.created if s.kind == "PlaneNormal")
    assert normal_plane.args[0] == ("ref", helper) and normal_plane.args[1] == helper.args[0]
    assert rig.part.InWorkObject is rig.part.MainBody

    angled = rig.call("catia_gsd_plane_angle", base_plane="xy", axis="L1", angle=30)
    args = next(s for s in rig.factory.created if s.kind == "PlaneAngle").args
    assert args[0] == ("ref", "xy") and args[2:] == (30, False) and angled["data"]["angle_deg"] == 30

    line = rig.call("catia_gsd_line_point_direction", point=[0, 0, 0], direction="xy",
                    length=20, start_offset=-5, reverse=True)
    made = [s for s in rig.factory.created if s.kind == "LinePtDir"][-1]
    assert made.args[2:] == (-5, 20, True) and made.args[1].kind == "Direction"
    assert line["data"]["length_mm"] == 25

    rig.call("catia_gsd_offset_curve", curve="L1", support="xy", offset=3, reverse=True)
    assert next(s for s in rig.factory.created if s.kind == "CurvePar").args[2:] == (3.0, True, False)
    rig.call("catia_gsd_boundary", surface="L1", name="Edge")
    extrapolated = rig.call("catia_gsd_extrapolate", element="L1", boundary="Edge", length=4)
    assert next(s for s in rig.factory.created if s.kind == "ExtrapolLength").args[2] == 4.0
    assert extrapolated["data"]["length_mm"] == 4.0


@pytest.mark.parametrize(
    "tool, arguments, member",
    [
        ("catia_gsd_plane_point_normal", {"point": [0, 0, 0], "normal": [0, 0, 1]}, "AddNewLinePtDir"),
        ("catia_gsd_plane_angle", {"base_plane": "xy", "axis": "L", "angle": 10}, "AddNewPlaneAngle"),
        ("catia_gsd_line_point_direction", {"point": [0, 0, 0], "direction": [1, 0, 0], "length": 5},
         "AddNewLinePtDir"),
        ("catia_gsd_offset_curve", {"curve": "L", "support": "xy", "offset": 1}, "AddNewCurvePar"),
        ("catia_gsd_boundary", {"surface": "S"}, "AddNewBoundaryOfSurface"),
        ("catia_gsd_extrapolate", {"element": "S", "boundary": "B", "length": 1}, "AddNewExtrapolLength"),
    ],
)
def test_new_tools_are_feature_detected(tool, arguments, member):
    rig = GsdRig(methods=HybridFactory.BASE)
    with pytest.raises(UnsupportedCapability, match=member) as info:
        rig.call(tool, **arguments)
    assert info.value.modified is False and rig.factory.created == []
    assert rig.part.HybridBodies.Count == 0  # not even the default set


def solid_rig(volumes):
    rig = GsdRig(volumes=volumes)
    surface = Shape("Surf", "Fill")
    rig.part.HybridBodies.append(make_geoset("GSD_Set", [surface]))
    rig.part.MainBody.Shapes.append(SimpleNamespace(Name="Pad.1"))
    made: list = []

    def thick(ref, symmetric, top, bottom):
        feature = Shape("ThickSurface.1", "ThickSurface", (ref, symmetric, top, bottom))
        made.append(feature)
        return feature

    rig.part.ShapeFactory = SimpleNamespace(
        AddNewThickSurface=thick,
        AddNewCloseSurface=lambda ref: made.append(Shape("CloseSurface.1", "CloseSurface")) or made[-1],
    )
    return rig, made


def test_solid_bridge_reports_the_volume_effect():
    rig, made = solid_rig([1000.0, 1500.0])
    result = rig.call("catia_gsd_thick_surface", surface="Surf", thickness1=2)
    data = result["data"]
    assert data["feature"] == "ThickSurface.1" and data["body"] == "PartBody"
    assert (data["volume_before_mm3"], data["volume_after_mm3"], data["volume_delta_mm3"]) == (1000.0, 1500.0, 500.0)
    assert data["thickness1_mm"] == 2 and made[0].args[1:] == (0, 2, 0)
    assert rig.part.InWorkObject is rig.part.MainBody


def test_solid_bridge_without_effect_is_removed_and_typed():
    rig, made = solid_rig([1000.0, 1000.0])
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_gsd_close_surface", surface="Surf")
    assert info.value.code == "FEATURE_NO_EFFECT" and info.value.modified is None
    assert rig.deleted == [made[0]] and "removed again" in str(info.value)

    rig, made = solid_rig([])  # volume not measurable: created, effect stated as unverified
    unverified = rig.call("catia_gsd_close_surface", surface="Surf")
    assert unverified["ok"] and unverified["data"]["volume_after_mm3"] is None
    assert any("not verified" in w for w in unverified["warnings"])

    with pytest.raises(InvalidArgument):
        rig.call("catia_gsd_thick_surface", surface="Surf", thickness1=0)
    with pytest.raises(ObjectNotFound) as missing:
        rig.call("catia_gsd_close_surface", surface="Nope")
    assert missing.value.modified is False


def test_gsd_and_knowledge_definitions_are_explicit_and_valid():
    gsd = GSDTools(CATIAConnection()).get_tool_definitions()
    knowledge = KnowledgeTools(CATIAConnection()).get_tool_definitions()
    assert len(gsd) == 35 and len({d["name"] for d in gsd}) == 35
    for definition in [*gsd, *knowledge]:
        Draft202012Validator.check_schema(definition["inputSchema"])
        assert definition["inputSchema"]["additionalProperties"] is False
        assert set(definition["annotations"]) == {
            "readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint",
        }
    read_only = {d["name"] for d in [*gsd, *knowledge] if d["annotations"]["readOnlyHint"]}
    assert read_only == {"catia_gsd_list_elements", "catia_gsd_set_active_geoset", "catia_list_relations"}
    by_name = {d["name"]: d for d in knowledge}
    assert by_name["catia_delete_relation"]["annotations"]["destructiveHint"] is True
    assert by_name["catia_create_parameter"]["inputSchema"]["properties"]["value"]["type"] == [
        "number", "string", "boolean",
    ]
