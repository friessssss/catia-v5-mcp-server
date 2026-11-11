"""Offline contract tests for the 0.4.0 Part Design overhaul: structured
results, geometry-effect postconditions, rollback of rejected features, the
bug fixes of the modeling audit and the new tools (edit, in-work object,
reorder, limits, thread, body transforms, copy).

Doubles from tests/fakes_modeling.py. They pin orchestration and
classification; none of the new COM call sequences is proven live.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from catia_mcp import topology
from catia_mcp.connection import PLATFORM_3DX, PLATFORM_V5, CATIAConnection
from catia_mcp.errors import CATIAToolError, InvalidArgument, ObjectNotFound, UnsupportedCapability
from catia_mcp.tools.part_design import PartDesignTools, classify_effect
from tests.fakes import Coll
from tests.fakes_modeling import PLATFORMS, ModelRig

_BOX = 240000.0


@pytest.fixture(params=PLATFORMS)
def rig(request) -> ModelRig:
    r = ModelRig(request.param)
    r.add_box()
    return r


def _factory(rig: ModelRig, method: str, name: str, delta: float = 0.0, fail: bool = False, **attrs):
    """Install ShapeFactory.<method> creating a feature whose update changes
    the body volume by `delta` (or raises when `fail`)."""
    created: list = []

    def add(*args):
        feature = SimpleNamespace(Name=name, args=args, **attrs)
        created.append(feature)
        rig.body.Shapes.append(feature)
        return feature

    def update(obj):
        if obj in created:
            if fail:
                raise RuntimeError("update error")
            rig.body.volume_mm3 += delta

    setattr(rig.part.ShapeFactory, method, add)
    rig.on_update = update
    return created


def _sketch(rig: ModelRig, name: str = "Sketch.1", **attrs) -> SimpleNamespace:
    sketch = SimpleNamespace(Name=name, **attrs)
    rig.body.Sketches.append(sketch)
    return sketch


# ── classification ──


def test_classify_effect():
    assert classify_effect("add", 100.0, 150.0) == "OK"
    assert classify_effect("add", 100.0, 100.0) == "FEATURE_NO_EFFECT"
    assert classify_effect("add", 100.0, 100.0 + 1e-6) == "FEATURE_NO_EFFECT"  # noise
    assert classify_effect("add", 100.0, 50.0) == "WRONG_GEOMETRY_EFFECT"
    assert classify_effect("remove", 100.0, 50.0) == "OK"
    assert classify_effect("remove", 100.0, 150.0) == "WRONG_GEOMETRY_EFFECT"
    assert classify_effect("change", 100.0, 100.0) == "FEATURE_NO_EFFECT"
    assert classify_effect("change", 100.0, 100.0, faces_before=6, faces_after=7) == "OK"
    assert classify_effect("change", 100.0, 90.0) == "OK"
    assert classify_effect("same", 100.0, 100.0) == "OK"
    assert classify_effect("same", 100.0, 101.0) == "WRONG_GEOMETRY_EFFECT"
    assert classify_effect("add", None, 100.0) == "UNVERIFIED"
    assert classify_effect("change", None, None, faces_before=6, faces_after=8) == "OK"


# ── postconditions on every material-changing feature ──

_FACE_TOOLS = [
    ("catia_shell", "AddNewShell", {"thickness": 2}, "faces_to_remove", "remove"),
    ("catia_draft", "AddNewDraft", {"angle": 3}, "face_name", "change"),
    ("catia_thickness", "AddNewThickness", {"offset": 1}, "face_name", "add"),
]


def _face_args(rig, args, key):
    token = rig.cells("faces", direction="+z")[0]["token"]
    return {**args, key: [token] if key == "faces_to_remove" else token}


@pytest.mark.parametrize(("tool", "method", "args", "key", "expect"), _FACE_TOOLS)
def test_face_features_report_effects_and_bump_the_generation(rig, tool, method, args, key, expect):
    delta = 500.0 if expect == "add" else -500.0
    created = _factory(rig, method, "Feature.1", delta)
    out = rig.call(tool, _face_args(rig, args, key))
    assert out["ok"] and out["code"] == "OK" and out["tool"] == tool
    assert out["data"]["feature"] == "Feature.1" and out["data"]["body"] == "PartBody"
    effects = out["data"]["effects"]
    assert effects["volume_before_mm3"] == _BOX and effects["volume_delta_mm3"] == delta
    assert effects["verified"] is True
    assert out["effects"]["topology_generation_after"] == 2
    assert rig.part.InWorkObject is rig.body and len(created) == 1


@pytest.mark.parametrize(("tool", "method", "args", "key", "expect"), _FACE_TOOLS)
def test_face_features_without_effect_fail_typed(rig, tool, method, args, key, expect):
    _factory(rig, method, "Feature.1", 0.0)
    with pytest.raises(CATIAToolError) as info:
        rig.call(tool, _face_args(rig, args, key))
    # The feature is in the tree: the model changed (live on R428 SP6, 2026-11-10).
    assert info.value.code == "FEATURE_NO_EFFECT" and info.value.modified is True
    assert info.value.data["feature_created"] is True
    assert info.value.data["next_actions"] == ["catia_delete_feature"]
    assert "Feature.1" in str(info.value) and "catia_delete_feature" in str(info.value)
    assert info.value.data["effects"]["volume_delta_mm3"] == 0.0
    assert topology.current_generation(rig.conn, rig.part) == 2  # the feature exists


@pytest.mark.parametrize(("tool", "method", "args", "key", "expect"), _FACE_TOOLS)
def test_face_features_rejected_by_catia_are_removed(rig, tool, method, args, key, expect):
    created = _factory(rig, method, "Feature.1", fail=True)
    with pytest.raises(CATIAToolError) as info:
        rig.call(tool, _face_args(rig, args, key))
    assert info.value.code == "UPDATE_FAILED"
    assert rig.deleted == created and created[0] not in rig.body.Shapes.items
    assert "removed from the tree" in str(info.value) and info.value.data["removed"] is True


def test_thickness_with_the_wrong_sign_is_wrong_geometry_effect(rig):
    _factory(rig, "AddNewThickness", "Thickness.1", -500.0)
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_thickness", _face_args(rig, {"offset": 1}, "face_name"))
    assert info.value.code == "WRONG_GEOMETRY_EFFECT"
    assert "removed material instead of adding it" in str(info.value)


def test_shell_refusing_an_extra_face_is_rolled_back_not_partially_reported(rig):
    faces = [c["token"] for c in rig.cells("faces", limit=2)]
    created: list = []

    def add_shell(ref, inside, outside):
        def refuse(ref):
            raise RuntimeError("not a valid face")

        shell = SimpleNamespace(Name="Shell.1", AddFaceToRemove=refuse)
        created.append(shell)
        return shell

    rig.part.ShapeFactory.AddNewShell = add_shell
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_shell", {"thickness": 2, "faces_to_remove": faces})
    assert info.value.code == "UPDATE_FAILED" and rig.deleted == created


def test_fillet_judged_by_volume_or_face_count(rig):
    edge = rig.cells("edges", limit=1)[0]["token"]
    created = _factory(rig, "AddNewSolidEdgeFilletWithConstantRadius", "EdgeFillet.1", 0.0)
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_fillet", {"radius": 2, "edges": [edge]})
    assert info.value.code == "FEATURE_NO_EFFECT"
    assert info.value.data["effects"]["face_count_before"] == 6

    edge = rig.cells("edges", limit=1)[0]["token"]
    rig.on_update = lambda obj: rig.body.faces.append(rig.body.faces[0]) if obj in created else None
    out = rig.call("catia_fillet", {"radius": 2, "edges": [edge]})  # volume same, one more face
    assert out["ok"] and out["data"]["effects"]["face_count_after"] == 7


def test_fillet_modes_and_argument_validation(rig):
    edges = [c["token"] for c in rig.cells("edges", limit=2)]
    faces = [c["token"] for c in rig.cells("faces", limit=2)]
    vertex = rig.cells("vertices", limit=1)[0]["token"]
    var = _factory(rig, "AddNewSolidEdgeFilletWithVaryingRadius", "EdgeFillet.1", -10.0,
                   AddEdgeToFillet=lambda ref, r: None, AddImposedVertex=lambda ref, r: None)
    out = rig.call("catia_fillet", {"radius": 2, "mode": "variable", "edges": edges,
                                    "vertex_radii": [{"vertex": vertex, "radius": 1}]})
    assert out["data"]["parameters"]["mode"] == "variable" and var[0].args[1:] == (1, 1, 2)
    assert [r["kind"] for r in out["data"]["topology_references"]] == ["edge", "edge", "vertex"]

    faces = [c["token"] for c in rig.cells("faces", limit=2)]
    ff = _factory(rig, "AddNewSolidFaceFillet", "FaceFillet.1", -10.0)
    out = rig.call("catia_fillet", {"radius": 2, "mode": "face_face", "faces": faces})
    assert out["data"]["type"] == "FaceFillet" and ff[0].args[2] == 2
    for bad in (
        {"radius": 2, "mode": "face_face"},
        {"radius": 2, "faces": ["Face.1", "Face.2"]},
        {"radius": 2, "mode": "variable", "edges": ["Edge.1"]},
        {"radius": 2, "vertex_radii": [{"vertex": "Vertex.1", "radius": 1}]},
        {"radius": 2, "edges": ["Edge.1"], "edge_name": "Edge.2"},
        {"radius": 2, "edges": ["Edge.1", "Edge.1"]},
    ):
        with pytest.raises(InvalidArgument):
            rig.call("catia_fillet", bad)


def test_3dx_chamfer_without_edges_uses_the_edge_route_not_the_feature_reference():
    r = ModelRig(PLATFORM_3DX)
    r.add_box()
    extra: list = []
    created = _factory(r, "AddNewChamfer", "Chamfer.1", -100.0, AddElementToChamfer=extra.append)
    out = r.call("catia_chamfer", {"length": 2})
    refs = [c.Reference for c in r.body.edges]
    assert created[0].args == (refs[0], 1, 0, 0, 2, 45) and extra == refs[1:]
    assert out["data"]["parameters"]["edge_count"] == 12
    assert "all 12 edges of the last feature" in out["message"]


def test_v5_chamfer_without_edges_keeps_the_feature_reference_and_length_length_mode():
    r = ModelRig(PLATFORM_V5)
    pad = r.add_box()
    created = _factory(r, "AddNewChamfer", "Chamfer.1", -100.0)
    r.call("catia_chamfer", {"length": 2, "mode": "length_length", "length2": 3})
    assert created[0].args == (pad, 1, 1, 0, 2, 3)
    with pytest.raises(InvalidArgument):
        r.call("catia_chamfer", {"length": 2, "mode": "length_length"})
    with pytest.raises(InvalidArgument):
        r.call("catia_chamfer", {"length": 2, "length2": 3})


def test_mirror_is_body_scoped_and_judged(rig):
    created = _factory(rig, "AddNewMirror", "Mirror.1", _BOX)
    out = rig.call("catia_mirror", {"plane": "yz"})
    assert created[0].args == ("plane-yz",) and out["data"]["parameters"]["scope"] == "body"
    assert out["data"]["effects"]["volume_delta_mm3"] == _BOX
    _factory(rig, "AddNewMirror", "Mirror.2", 0.0)
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_mirror", {"plane": "xy"})
    assert info.value.code == "FEATURE_NO_EFFECT"


def test_mirror_about_a_face_token(rig):
    face = rig.cells("faces", direction="+x")[0]
    created = _factory(rig, "AddNewMirror", "Mirror.1", _BOX)
    rig.call("catia_mirror", {"plane": face["token"]})
    assert created[0].args == (rig.body.faces[face["index"] - 1].Reference,)


def test_mirror_schema_no_longer_claims_feature_mirroring():
    tool = next(t for t in PartDesignTools(CATIAConnection()).get_tool_definitions() if t["name"] == "catia_mirror")
    assert "cannot mirror a single feature" in tool["description"]
    assert set(tool["inputSchema"]["properties"]) == {"plane", "rebind"}


def test_rect_pattern_is_judged_and_takes_edge_tokens_and_reverse_flags(rig):
    edges = [c["token"] for c in rig.cells("edges", limit=2)]
    created = _factory(rig, "AddNewRectPattern", "RectPattern.1", 3000.0)
    out = rig.call("catia_rect_pattern", {"dir1_count": 2, "dir1_spacing": 10, "dir1_edge": edges[0],
                                          "dir2_edge": edges[1], "dir1_reverse": True})
    args = created[0].args
    assert args[7:11] == (rig.body.edges[0].Reference, rig.body.edges[1].Reference, True, False)
    assert out["data"]["type"] == "RectPattern" and out["data"]["parameters"]["seed"] == "Pad.1"
    _factory(rig, "AddNewRectPattern", "RectPattern.2", 0.0)
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_rect_pattern", {"dir1_count": 2, "dir1_spacing": 10})
    assert info.value.code == "FEATURE_NO_EFFECT"
    with pytest.raises(InvalidArgument):
        rig.call("catia_rect_pattern", {"dir1_count": 1, "dir1_spacing": 10})


def test_3dx_circ_pattern_reuses_its_axis_line():
    r = ModelRig(PLATFORM_3DX)
    r.add_box()
    lines: list = []

    class Geosets(Coll):
        def Add(self):
            geoset = SimpleNamespace(Name="Geometrical Set.1", HybridShapes=Coll(), HybridBodies=Coll())
            geoset.AppendHybridShape = geoset.HybridShapes.append
            self.append(geoset)
            return geoset

    r.part.HybridBodies = Geosets()

    def add_line(a, b):
        line = SimpleNamespace(Name=f"Line.{len(lines) + 1}")
        lines.append(line)
        return line

    r.part.HybridShapeFactory = SimpleNamespace(
        AddNewPointCoord=lambda x, y, z: SimpleNamespace(Name="Point"), AddNewLinePtPt=add_line
    )
    _factory(r, "AddNewCircPattern", "CircPattern.1", 500.0)
    first = r.call("catia_circ_pattern", {"count": 4})
    second = r.call("catia_circ_pattern", {"count": 3, "feature_name": "Pad.1"})
    assert len(lines) == 1 and lines[0].Name == "MCP_Axis_Z_0_0_0"
    assert first["data"]["parameters"]["axis_line"] == second["data"]["parameters"]["axis_line"]


def test_sweep_reports_both_factory_errors_and_wrong_sign(rig):
    _sketch(rig, "Profile")
    _sketch(rig, "Spine")
    _factory(rig, "AddNewSlot", "Slot.1", 500.0)
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_slot", {"profile": "Profile", "center_curve": "Spine"})
    assert info.value.code == "WRONG_GEOMETRY_EFFECT"

    def boom(*a):
        raise RuntimeError("open profile")

    rig.part.ShapeFactory.AddNewRib = boom
    rig.part.ShapeFactory.AddNewRibFromRef = boom
    with pytest.raises(CATIAToolError, match="AddNewRib failed .* AddNewRibFromRef failed"):
        rig.call("catia_rib", {"profile": "Profile", "center_curve": "Spine"})


# ── pad / pocket / revolve ──


def _limit():
    return SimpleNamespace(LimitMode=0, LimitingElement=None, Dimension=SimpleNamespace(Value=0.0))


def _pad_factory(rig, delta=1000.0, **attrs):
    return _factory(rig, "AddNewPad", "Pad.2", delta, FirstLimit=_limit(), SecondLimit=_limit(), **attrs)


def test_default_sketch_is_the_last_closed_one_by_name_not_item_count(rig):
    stale = _sketch(rig, "Sketch.1")
    drawn = _sketch(rig, "Sketch.2")
    rig.body.Sketches.items.reverse()  # Item(Count) answers the previous sketch
    assert rig.body.Sketches.Item(2) is stale
    rig.conn.last_closed_sketch = "Sketch.2"  # what catia_close_sketch records
    created = _pad_factory(rig)
    out = rig.call("catia_pad", {"height": 10})
    assert created[0].args[0] is drawn and out["data"]["sketch"] == "Sketch.2"
    assert out["warnings"] == []


def test_default_sketch_by_position_is_flagged(rig):
    _sketch(rig, "Sketch.1")
    _pad_factory(rig)
    out = rig.call("catia_pad", {"height": 10})
    assert any("by position" in w and "Sketch.1" in w for w in out["warnings"])


def test_auto_closed_sketch_becomes_the_default_for_the_next_feature(rig):
    sketch = _sketch(rig, "Sketch.7", CloseEdition=lambda: None)
    rig.conn.open_sketch = sketch
    _pad_factory(rig)
    out = rig.call("catia_pad", {"height": 10})
    assert rig.conn.last_closed_sketch == "Sketch.7" and rig.conn.open_sketch is None
    assert any("was still open" in w for w in out["warnings"])


def test_pad_symmetric_contract_is_explicit(rig):
    _sketch(rig)
    created = _pad_factory(rig, IsSymmetric=False)
    out = rig.call("catia_pad", {"height": 10, "symmetric": True})
    assert created[0].IsSymmetric is True and created[0].args[1] == 10
    assert out["data"]["parameters"]["total_extent_mm"] == 20
    tool = next(t for t in rig.tools.get_tool_definitions() if t["name"] == "catia_pad")
    assert "total 2 x height" in tool["inputSchema"]["properties"]["symmetric"]["description"]
    with pytest.raises(InvalidArgument):
        rig.call("catia_pad", {"height": 10, "symmetric": True, "second_limit_mm": 5})


def test_pad_limit_types_second_limit_and_thin(rig):
    _sketch(rig)
    face = rig.cells("faces", direction="+z")[0]
    thin = [SimpleNamespace(Name="Part1\\PartBody\\Pad.2\\ThickThin1", Value=0.0)]
    rig.part.Parameters = SimpleNamespace(SubList=lambda feature, recursive: Coll(thin))
    created = _pad_factory(rig, IsThin=False)
    out = rig.call("catia_pad", {"limit_type": "up_to_surface", "limit_element": face["token"],
                                 "second_limit_mm": 5, "thin_thickness_mm": 2})
    pad = created[0]
    assert pad.FirstLimit.LimitMode == 4
    assert pad.FirstLimit.LimitingElement is rig.body.faces[face["index"] - 1].Reference
    assert pad.SecondLimit.Dimension.Value == 5 and pad.IsThin is True and thin[0].Value == 2
    assert out["data"]["parameters"]["limit_type"] == "up_to_surface" and "up to surface" in out["message"]


def test_pad_limit_validation_and_rejection(rig):
    _sketch(rig)
    for bad in ({}, {"limit_type": "up_to_plane"}, {"height": 5, "limit_element": "xy"},
                {"height": 5, "thin_thickness2_mm": 1}, {"height": 5, "second_limit_mm": 0}):
        with pytest.raises(InvalidArgument):
            rig.call("catia_pad", bad)
    created = _factory(rig, "AddNewPad", "Pad.2", 1000.0)  # no FirstLimit at all
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_pad", {"limit_type": "up_to_next"})
    assert info.value.code == "WRONG_GEOMETRY_EFFECT" and info.value.modified is True
    assert "catia_delete_feature" in str(info.value) and created


def test_pocket_adding_material_is_wrong_geometry_effect_and_depth_is_validated(rig):
    _sketch(rig)
    _factory(rig, "AddNewPocket", "Pocket.1", 500.0, DirectionOrientation=None)
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_pocket", {"depth": 5, "direction": "normal"})
    assert info.value.code == "WRONG_GEOMETRY_EFFECT"
    with pytest.raises(InvalidArgument):
        rig.call("catia_pocket", {"depth": 0})


def test_pocket_rejected_on_update_is_removed(rig):
    _sketch(rig)
    created = _factory(rig, "AddNewPocket", "Pocket.1", fail=True, DirectionOrientation=None)
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_pocket", {"depth": 5})
    assert info.value.code == "UPDATE_FAILED" and rig.deleted == created


def test_pocket_whose_flipped_side_catia_rejects_is_restored_not_deleted(rig):
    _sketch(rig)
    pockets: list = []

    def add(sketch, depth):
        pockets.append(SimpleNamespace(Name="Pocket.1", DirectionOrientation=None))
        return pockets[0]

    def update(obj):
        if obj in pockets and obj.DirectionOrientation == 1:
            raise RuntimeError("no material to remove")

    rig.part.ShapeFactory.AddNewPocket = add
    rig.on_update = update
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_pocket", {"depth": 5})
    assert info.value.code == "FEATURE_NO_EFFECT" and "in either direction" in str(info.value)
    assert pockets[0].DirectionOrientation == 0 and rig.deleted == []


def test_groove_is_judged_and_takes_the_sketch_h_axis(rig):
    items = {"VDirection": "v-dir", "HDirection": "h-dir"}
    axis = SimpleNamespace(Name="AbsoluteAxis", GetItem=items.__getitem__)
    _sketch(rig, GeometricElements=Coll([axis]))
    created = _factory(rig, "AddNewGroove", "Groove.1", -700.0, RevoluteAxis=None, FirstAngle=None)
    out = rig.call("catia_groove", {"angle": 90, "axis": "sketch_h"})
    assert created[0].RevoluteAxis == "h-dir" and created[0].FirstAngle == 90
    assert out["data"]["effects"]["volume_delta_mm3"] == -700.0
    _factory(rig, "AddNewGroove", "Groove.2", 0.0, RevoluteAxis=None, FirstAngle=None)
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_groove", {"sketch_name": "Sketch.1"})
    assert info.value.code == "FEATURE_NO_EFFECT"


def test_revolve_that_cannot_be_configured_is_removed(rig):
    _sketch(rig, GeometricElements=Coll())  # no AbsoluteAxis
    created = _factory(rig, "AddNewShaft", "Shaft.1", 100.0)
    with pytest.raises(CATIAToolError, match="could not be configured") as info:
        rig.call("catia_shaft", {})
    assert rig.deleted == created and info.value.modified is None


# ── in-work object ──


def test_solid_features_take_the_in_work_object_back_from_a_gsd_shape(rig):
    rig.part.InWorkObject = SimpleNamespace(Name="Extrude.1")  # what a GSD tool leaves
    _factory(rig, "AddNewMirror", "Mirror.1", _BOX)
    rig.call("catia_mirror", {"plane": "xy"})
    assert rig.part.InWorkObject is rig.body


def test_an_insertion_point_inside_the_body_is_kept(rig):
    pad = rig.body.Shapes.Item("Pad.1")
    rig.part.InWorkObject = pad
    _factory(rig, "AddNewMirror", "Mirror.1", _BOX)
    rig.call("catia_mirror", {"plane": "xy"})
    assert rig.part.InWorkObject is pad


def test_set_in_work_object_reads_back(rig):
    out = rig.call("catia_set_in_work_object", {"name": "Pad.1"})
    assert rig.part.InWorkObject is rig.body.Shapes.Item("Pad.1")
    assert out["data"] == {"in_work_object": "Pad.1", "active_body": "PartBody", "is_body": False}
    assert out["effects"]["topology_generation_after"] == 2  # the visible solid may differ
    with pytest.raises(ObjectNotFound):
        rig.call("catia_set_in_work_object", {"name": "Nope.1"})


# ── bodies and booleans ──


def _two_bodies(rig, delta=1000.0):
    tool = rig.add_body("Body.2")
    tool.set_box((0, 0, 40), (10, 10, 50), "Pad.2")
    tool.add_feature("Pad.2")
    rig.conn.set_active_body("Body.2")
    return tool, _factory(rig, "AddNewAdd", "Add.1", delta)


def test_boolean_makes_the_target_the_active_body_again(rig):
    tool, created = _two_bodies(rig)
    out = rig.call("catia_boolean", {"operation": "add", "body_name": "Body.2"})
    assert created[0].args == (tool,)
    assert rig.conn.get_active_part_body() is rig.body
    assert out["data"]["active_body"] == "PartBody" and out["data"]["effects"]["volume_delta_mm3"] == 1000.0


def test_boolean_without_effect_and_bad_operands(rig):
    _two_bodies(rig, delta=0.0)
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_boolean", {"operation": "add", "body_name": "Body.2"})
    assert info.value.code == "FEATURE_NO_EFFECT"
    with pytest.raises(InvalidArgument, match="main body"):
        rig.call("catia_boolean", {"operation": "add", "body_name": "PartBody", "target_body": "Body.2"})
    rig.part.Bodies.Item("Body.2").InBooleanOperation = True
    with pytest.raises(InvalidArgument, match="already used"):
        rig.call("catia_boolean", {"operation": "remove", "body_name": "Body.2"})


def test_copy_body_is_verified_by_the_new_body_and_its_volume(rig):
    from tests.fakes_modeling import SolidBody

    pasted: list = []

    def paste():
        copy = SolidBody("Body.2")
        copy.set_box((0, 0, 0), (100, 60, 40))
        copy.add_feature("Solid.1")
        rig.part.Bodies.append(copy)
        pasted.append(list(rig.selection.items))

    rig.selection.Paste = paste
    picked = SimpleNamespace(Name="user pick")
    rig.selection.Add(picked)
    out = rig.call("catia_copy_body", {"body_name": "PartBody", "new_name": "Mould"})
    assert pasted == [[rig.part]] and rig.selection.items == [picked]
    assert out["data"]["body"] == "Mould" and out["data"]["effects"]["verified"] is True
    assert rig.conn.get_active_part_body() is rig.body

    rig.selection.Paste = lambda: None
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_copy_body", {"body_name": "PartBody"})
    assert info.value.code == "FEATURE_NO_EFFECT"
    with pytest.raises(InvalidArgument):
        rig.call("catia_copy_body", {"body_name": "PartBody", "new_name": "Mould"})


def _translate_factory(rig, moves=True):
    created: list = []

    def add(distance):
        shape = SimpleNamespace(VectorType=None, Direction=None, DistanceValue=None)
        feature = SimpleNamespace(Name="Translate.1", HybridShape=shape)
        created.append(feature)
        return feature

    def update(obj):
        if obj in created and moves:
            shape = obj.HybridShape
            rig.body.cog = [rig.body.cog[i] + shape.Direction[i] * shape.DistanceValue for i in range(3)]

    rig.part.ShapeFactory.AddNewTranslate2 = add
    rig.part.HybridShapeFactory = SimpleNamespace(AddNewDirectionByCoord=lambda x, y, z: (x, y, z))
    rig.on_update = update
    return created


def test_translate_body_is_verified_by_the_centre_of_gravity(rig):
    created = _translate_factory(rig)
    out = rig.call("catia_translate_body", {"vector": [3, 0, 4]})
    assert created[0].HybridShape.DistanceValue == 5 and created[0].HybridShape.VectorType == 0
    effects = out["data"]["effects"]
    assert effects["verified"] is True and effects["cog_after_mm"] == [53.0, 30.0, 24.0]
    assert "Verified by the centre of gravity" in out["message"]


def test_translate_body_that_did_not_move_is_wrong_geometry_effect(rig):
    _translate_factory(rig, moves=False)
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_translate_body", {"vector": [0, 0, 10]})
    assert info.value.code == "WRONG_GEOMETRY_EFFECT"
    with pytest.raises(InvalidArgument):
        rig.call("catia_translate_body", {"vector": [0, 0, 0]})


def test_translate_body_unsupported_release_changes_nothing(rig):
    class Bare:
        def __getattr__(self, name):
            raise AttributeError(name)

    rig.part.ShapeFactory = Bare()
    with pytest.raises(UnsupportedCapability) as info:
        rig.call("catia_translate_body", {"vector": [1, 0, 0]})
    assert info.value.modified is False


def test_rotate_body_is_reversed_once_when_catia_turns_the_other_way(rig):
    created: list = []
    rig.part.HybridBodies = Coll([SimpleNamespace(
        Name="MCP_Construction", HybridBodies=Coll(),
        HybridShapes=Coll([SimpleNamespace(Name="MCP_Axis_Z_0_0_0")]),
    )])

    def add(axis_ref, angle):
        feature = SimpleNamespace(Name="Rotate.1", HybridShape=SimpleNamespace(AngleValue=angle))
        created.append(feature)
        return feature

    start = list(rig.body.cog)

    def update(obj):
        if obj in created:  # this CATIA turns clockwise for a positive angle
            rig.body.cog = PartDesignTools._rotated(start, [0, 0, 0], (0, 0, 1), -obj.HybridShape.AngleValue)

    rig.part.ShapeFactory.AddNewRotate2 = add
    rig.on_update = update
    out = rig.call("catia_rotate_body", {"angle_deg": 90})
    assert created[0].HybridShape.AngleValue == -90
    assert out["data"]["parameters"]["angle_applied_deg"] == -90
    assert out["data"]["effects"]["cog_after_mm"] == [-30.0, 50.0, 20.0]
    with pytest.raises(InvalidArgument):
        rig.call("catia_rotate_body", {"angle_deg": 0})


# ── thread ──


def _thread_factory(rig):
    created: list = []

    def add():
        thread = SimpleNamespace(
            Name="Thread.1", LateralFaceElement=None, LimitFaceElement=None, Side=0,
            Depth=SimpleNamespace(Value=0.0), Diameter=SimpleNamespace(Value=10.0),
            Pitch=SimpleNamespace(Value=1.5),
        )
        created.append(thread)
        return thread

    rig.part.ShapeFactory.AddNewThreadWithOutRef = add
    return created


def test_thread_on_a_cylindrical_face(rig):
    rig.drill()
    cylinder = rig.cells("faces", type="cylinder")[0]
    top = rig.cells("faces", type="plane", direction="+z")[0]
    created = _thread_factory(rig)
    out = rig.call("catia_thread", {"lateral_face": cylinder["token"], "limit_face": top["token"],
                                    "depth": 12, "pitch": 1.25, "left_handed": True})
    thread = created[0]
    assert thread.LateralFaceElement is rig.body.faces[0].Reference
    assert thread.Depth.Value == 12 and thread.Pitch.Value == 1.25 and thread.Side == 1
    assert out["data"]["parameters"] == {
        "depth_mm": 12.0, "diameter_mm": 10.0, "pitch_mm": 1.25, "left_handed": True, "reversed": False,
    }
    assert out["data"]["effects"]["volume_delta_mm3"] == 0.0


def test_thread_refuses_a_non_cylindrical_face_before_creating(rig):
    faces = rig.cells("faces", type="plane", limit=2)
    created = _thread_factory(rig)
    with pytest.raises(InvalidArgument, match="cylindrical") as info:
        rig.call("catia_thread", {"lateral_face": faces[0]["token"], "limit_face": faces[1]["token"], "depth": 5})
    assert created == [] and info.value.modified is False


# ── feature management ──


def test_delete_with_a_failing_update_is_an_error_not_a_success_string(rig):
    rig.body.add_feature("Pocket.1")

    def fail(obj):
        if obj is None:
            raise RuntimeError("Fillet.2 lost its edge")

    rig.on_update = fail
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_delete_feature", {"feature_name": "Pocket.1"})
    assert info.value.code == "UPDATE_FAILED" and info.value.modified is True
    assert "are now in error" in str(info.value)
    assert [s.Name for s in rig.body.Shapes.items] == ["Pad.1"]


def test_delete_reports_the_volume_and_handles_sketches_and_bodies(rig):
    pocket = rig.body.add_feature("Pocket.1")
    rig.on_update = lambda obj: setattr(rig.body, "volume_mm3", _BOX + 800.0)
    out = rig.call("catia_delete_feature", {"feature_name": "Pocket.1"})
    assert rig.deleted == [pocket] and out["data"]["effects"]["volume_delta_mm3"] == 800.0
    rig.on_update = None
    sketch = _sketch(rig, "Sketch.9")
    assert rig.call("catia_delete_feature", {"feature_name": "Sketch.9"})["ok"] and sketch in rig.deleted
    rig.add_body("Body.2")
    rig.conn.set_active_body("Body.2")
    rig.call("catia_delete_feature", {"feature_name": "Body.2"})
    assert rig.conn.get_active_part_body() is rig.body  # not the deleted body
    with pytest.raises(InvalidArgument):
        rig.call("catia_delete_feature", {"feature_name": "PartBody"})


def test_deactivate_with_a_failing_update_restores_the_previous_state(rig):
    state = {"inactive": False}
    rig.part.Inactivate = lambda f: state.update(inactive=True)
    rig.part.Activate = lambda f: state.update(inactive=False)
    rig.part.IsInactive = lambda f: state["inactive"]

    def update(obj):
        if state["inactive"]:
            raise RuntimeError("children in error")

    rig.on_update = update
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_set_feature_active", {"name": "Pad.1", "active": False})
    assert info.value.code == "UPDATE_FAILED" and info.value.modified is False
    assert state["inactive"] is False and info.value.data["restored"] is True
    again = rig.call("catia_set_feature_active", {"name": "Pad.1", "active": True})
    assert again["effects"]["modified"] is False and again["data"]["changed"] is False


def _editable_pad(rig):
    pad = rig.body.Shapes.Item("Pad.1")
    pad.FirstLimit = SimpleNamespace(Dimension=SimpleNamespace(Value=40.0))
    rig.on_update = lambda obj: setattr(rig.body, "volume_mm3", 6000.0 * pad.FirstLimit.Dimension.Value)
    return pad


def test_edit_feature_changes_a_parameter_with_read_back_and_effects(rig):
    pad = _editable_pad(rig)
    out = rig.call("catia_edit_feature", {"feature_name": "Pad.1", "parameter": "height", "value": 50})
    assert pad.FirstLimit.Dimension.Value == 50
    assert out["data"]["old_value"] == 40.0 and out["data"]["new_value"] == 50
    assert out["data"]["resolved_as"] == "FirstLimit.Dimension"
    assert out["data"]["effects"]["volume_delta_mm3"] == 60000.0
    same = rig.call("catia_edit_feature", {"feature_name": "Pad.1", "parameter": "FirstLimit.Dimension", "value": 50})
    assert same["effects"]["modified"] is False and "nothing changed" in same["message"]
    assert topology.current_generation(rig.conn, rig.part) == 2  # the no-op did not bump


def test_edit_feature_rolls_back_when_the_update_fails(rig):
    pad = _editable_pad(rig)

    def update(obj):
        if pad.FirstLimit.Dimension.Value > 100:
            raise RuntimeError("Pocket.1 no longer intersects")

    rig.on_update = update
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_edit_feature", {"feature_name": "Pad.1", "parameter": "first_limit", "value": 500})
    assert info.value.code == "UPDATE_FAILED" and info.value.modified is False
    assert pad.FirstLimit.Dimension.Value == 40.0 and "was restored" in str(info.value)


def test_edit_feature_unknown_parameter_and_knowledge_name(rig):
    _editable_pad(rig)
    angle = SimpleNamespace(Name="Part1\\PartBody\\Pad.1\\DraftAngle.1", Value=1.0)
    rig.part.Parameters = SimpleNamespace(SubList=lambda feature, recursive: Coll([angle]))
    with pytest.raises(InvalidArgument, match="DraftAngle.1"):
        rig.call("catia_edit_feature", {"feature_name": "Pad.1", "parameter": "wall", "value": 1})
    rig.call("catia_edit_feature", {"feature_name": "Pad.1", "parameter": "DraftAngle.1", "value": 3})
    assert angle.Value == 3
    with pytest.raises(ObjectNotFound):
        rig.call("catia_edit_feature", {"feature_name": "Nope", "parameter": "height", "value": 1})


def test_reorder_refuses_without_confirmation_and_changes_nothing(rig):
    rig.body.add_feature("Hole.1")
    rig.body.add_feature("EdgeFillet.1")
    with pytest.raises(UnsupportedCapability) as info:
        rig.call("catia_reorder_feature", {"feature_name": "EdgeFillet.1", "after": "Pad.1"})
    assert info.value.modified is False and "confirm_cut_paste" in str(info.value)
    same = rig.call("catia_reorder_feature", {"feature_name": "Hole.1", "after": "Pad.1"})
    assert same["data"]["changed"] is False


def test_reorder_by_cut_paste_is_read_back_from_the_feature_order(rig):
    rig.body.add_feature("Hole.1")
    fillet = rig.body.add_feature("EdgeFillet.1")
    shapes = rig.body.Shapes.items
    rig.selection.Cut = lambda: shapes.remove(rig.selection.items[0])
    rig.selection.Paste = lambda: shapes.insert(shapes.index(rig.selection.items[0]) + 1, fillet)
    out = rig.call("catia_reorder_feature",
                   {"feature_name": "EdgeFillet.1", "after": "Pad.1", "confirm_cut_paste": True})
    assert out["data"]["order"] == ["Pad.1", "EdgeFillet.1", "Hole.1"] and out["data"]["changed"] is True
    assert rig.part.InWorkObject is rig.body


def test_reorder_paste_refused_puts_the_feature_back_and_fails(rig):
    rig.body.add_feature("Hole.1")
    fillet = rig.body.add_feature("EdgeFillet.1")
    shapes = rig.body.Shapes.items
    rig.selection.Cut = lambda: shapes.remove(rig.selection.items[0])

    def paste():
        if rig.selection.items[0].Name == "Pad.1":
            raise RuntimeError("paste refused")
        shapes.append(fillet)

    rig.selection.Paste = paste
    with pytest.raises(CATIAToolError, match="pasted back at its previous position") as info:
        rig.call("catia_reorder_feature",
                 {"feature_name": "EdgeFillet.1", "after": "Pad.1", "confirm_cut_paste": True})
    assert info.value.modified is True and fillet in shapes


def test_list_features_across_bodies_with_status(rig):
    other = rig.add_body("Body.2")
    other.add_feature("Pad.2")
    rig.part.IsInactive = lambda shape: shape.Name == "Pad.2"
    rig.part.InWorkObject = rig.body
    out = rig.call("catia_list_features", {"body_name": "all"})
    assert [(f["name"], f["body"], f["active"]) for f in out["data"]["features"]] == [
        ("Pad.1", "PartBody", True), ("Pad.2", "Body.2", False),
    ]
    assert out["data"]["in_work_object"] == "PartBody"


def test_rename_keeps_a_renamed_active_body_active(rig):
    rig.add_body("Body.2")
    rig.conn.set_active_body("Body.2")
    out = rig.call("catia_rename_feature", {"name": "Body.2", "new_name": "Insert"})
    assert out["data"] == {"previous_name": "Body.2", "name": "Insert"}
    assert rig.conn.get_active_part_body().Name == "Insert"


# ── module contract ──


def test_every_tool_declares_annotations_and_a_closed_schema():
    defs = PartDesignTools(CATIAConnection()).get_tool_definitions()
    names = [d["name"] for d in defs]
    assert len(names) == len(set(names)) and all(n.startswith("catia_") for n in names)
    for d in defs:
        assert d["inputSchema"]["additionalProperties"] is False, d["name"]
        assert set(d["annotations"]) == {"readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"}
        assert set(d["inputSchema"]["required"]) <= set(d["inputSchema"]["properties"]), d["name"]
    read_only = {d["name"] for d in defs if d["annotations"]["readOnlyHint"]}
    assert read_only == {"catia_list_features", "catia_list_faces", "catia_list_edges", "catia_list_vertices"}
    destructive = {d["name"] for d in defs if d["annotations"]["destructiveHint"]}
    assert destructive == {"catia_delete_feature", "catia_reorder_feature"}
    by_name = {d["name"]: d for d in defs}
    for tool, key in (("catia_shell", "faces_to_remove"), ("catia_draft", "face_name"),
                      ("catia_thickness", "face_name")):
        assert key in by_name[tool]["inputSchema"]["required"]


def test_reset_session_state_forgets_tokens_and_the_last_closed_sketch(rig):
    token = rig.cells("faces", limit=1)[0]["token"]
    rig.conn.last_closed_sketch = "Sketch.1"
    rig.tools.reset_session_state()
    assert rig.conn.last_closed_sketch is None
    with pytest.raises(CATIAToolError) as info:
        topology.resolve(rig.conn, rig.part, token, "Face")
    assert info.value.code == "STALE_TOPOLOGY_TOKEN"


def test_shape_neutral_tools_do_not_invalidate_tokens(rig):
    token = rig.cells("faces", limit=1)[0]["token"]
    rig.call("catia_rename_feature", {"name": "Pad.1", "new_name": "Base"})
    rig.call("catia_set_active_body", {})
    assert topology.resolve(rig.conn, rig.part, token, "Face").token == token
