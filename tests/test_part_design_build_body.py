"""Offline regression tests for two Part Design contracts:

- the body a profile-based feature is built in is the body it is measured
  and reported in (a sketch of another body, a sketch of a geometrical set,
  a sketch auto-closed after the active body changed);
- an UPDATE_FAILED rollback reports only what was read back from the tree,
  and a failed boolean is never deleted automatically.

Doubles from tests/fakes_modeling.py: the ShapeFactory here builds in
``part.InWorkObject`` like CATIA does. Nothing here proves live behaviour.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from catia_mcp.errors import CATIAToolError
from tests.fakes import Coll
from tests.fakes_modeling import PLATFORMS, ModelRig, SolidBody

_BOX = 240000.0


@pytest.fixture(params=PLATFORMS)
def rig(request) -> ModelRig:
    r = ModelRig(request.param)
    r.add_box()
    r.part.InWorkObject = r.body
    return r


def _inwork_factory(rig: ModelRig, method: str, name: str, delta: float, fail: bool = False, **attrs):
    """ShapeFactory.<method> that builds in the in-work object, as CATIA
    does: the feature lands in that body (or in the body owning the in-work
    feature) and its update changes THAT body's volume. `log` records the
    in-work object's name at creation time."""
    created: list = []
    log: list = []

    def owner_of(in_work):
        if isinstance(in_work, SolidBody):
            return in_work
        for body in rig.part.Bodies.items:
            if in_work in body.Shapes.items:
                return body
        return None

    def add(*args):
        in_work = rig.part.InWorkObject
        log.append(getattr(in_work, "Name", in_work))
        owner = owner_of(in_work)
        if owner is None:
            raise RuntimeError("E_FAIL: the in-work object is not a solid body")
        feature = SimpleNamespace(Name=name, args=args, owner=owner, sign=1, applied=0.0, **attrs)
        feature.Reverse = lambda: setattr(feature, "sign", -feature.sign)
        created.append(feature)
        owner.Shapes.append(feature)
        return feature

    def update(obj):
        for feature in created:
            if obj is not None and obj is not feature:
                continue
            if fail:
                raise RuntimeError("update error")
            # A reversed cut (sign -1) reaches no material.
            wanted = delta if feature.sign == 1 else 0.0
            feature.owner.volume_mm3 += wanted - feature.applied
            feature.applied = wanted

    setattr(rig.part.ShapeFactory, method, add)
    rig.on_update = update
    return created, log


def _other_body_sketch(rig: ModelRig, name: str = "Sketch.9", box: bool = False):
    body2 = rig.add_body("Body.2")
    if box:
        rig.add_box((0, 0, 0), (10, 10, 10), "Pad.5", body=body2)
    sketch = SimpleNamespace(Name=name)
    sketch.Parent = SimpleNamespace(Name="Sketches", Parent=body2)
    body2.Sketches.append(sketch)
    return body2, sketch


def _hole_attrs() -> dict:
    return {
        "Diameter": SimpleNamespace(Value=0.0),
        "BottomLimit": SimpleNamespace(LimitMode=0, Dimension=SimpleNamespace(Value=0.0)),
    }


# ── the build body ──


def test_pad_on_sketch_of_other_body_measures_that_body(rig):
    body2, _ = _other_body_sketch(rig)
    _, log = _inwork_factory(rig, "AddNewPad", "Pad.2", 500.0)
    out = rig.call("catia_pad", {"height": 5, "sketch_name": "Sketch.9"})
    assert out["ok"] and log == ["Body.2"]
    assert out["data"]["body"] == "Body.2" and out["data"]["sketch"] == "Sketch.9"
    effects = out["data"]["effects"]
    assert effects["volume_before_mm3"] == 0.0 and effects["volume_after_mm3"] == 500.0
    assert body2.volume_mm3 == 500.0 and rig.body.volume_mm3 == _BOX
    assert any("Body.2" in w and "PartBody" in w for w in out["warnings"])


def test_hole_on_sketch_of_other_body_is_not_reversed(rig):
    body2, _ = _other_body_sketch(rig, box=True)
    created, log = _inwork_factory(rig, "AddNewHoleFromSketch", "Hole.1", -50.0, **_hole_attrs())
    out = rig.call("catia_hole", {"diameter": 4, "depth": 5, "sketch_name": "Sketch.9"})
    assert out["ok"] and log == ["Body.2"]
    assert created[0].sign == 1 and out["data"]["parameters"]["reversed"] is False
    assert out["data"]["body"] == "Body.2"
    assert out["data"]["effects"]["volume_before_mm3"] == 1000.0
    assert out["data"]["effects"]["volume_delta_mm3"] == -50.0
    assert body2.volume_mm3 == 950.0


def test_pocket_on_sketch_of_other_body_is_not_flipped(rig):
    body2, _ = _other_body_sketch(rig, box=True)
    created, log = _inwork_factory(rig, "AddNewPocket", "Pocket.1", -100.0, DirectionOrientation=0)
    out = rig.call("catia_pocket", {"depth": 5, "sketch_name": "Sketch.9"})
    assert out["ok"] and log == ["Body.2"]
    assert out["data"]["body"] == "Body.2"
    assert out["data"]["parameters"]["direction_auto_flipped"] is False
    assert created[0].DirectionOrientation == 0
    assert out["data"]["effects"]["volume_delta_mm3"] == -100.0 and body2.volume_mm3 == 900.0


@pytest.mark.parametrize(("tool", "method"), [("catia_shaft", "AddNewShaft"), ("catia_groove", "AddNewGroove")])
def test_revolve_on_sketch_of_other_body_measures_that_body(rig, tool, method):
    body2, sketch = _other_body_sketch(rig, box=True)
    axis = SimpleNamespace(GetItem=lambda name: f"axis-{name}")
    sketch.GeometricElements = Coll([SimpleNamespace(Name="AbsoluteAxis", GetItem=axis.GetItem)])
    delta = 200.0 if tool == "catia_shaft" else -200.0
    _, log = _inwork_factory(rig, method, "Rev.1", delta, FirstAngle=0)
    out = rig.call(tool, {"sketch_name": "Sketch.9"})
    assert out["ok"] and log == ["Body.2"] and out["data"]["body"] == "Body.2"
    assert out["data"]["effects"]["volume_delta_mm3"] == delta
    assert body2.volume_mm3 == 1000.0 + delta and rig.body.volume_mm3 == _BOX


def test_pad_on_geoset_sketch_keeps_solid_body_in_work(rig):
    geoset = SimpleNamespace(
        Name="Geometrical Set.1", HybridShapes=Coll(), HybridSketches=Coll(), HybridBodies=Coll()
    )
    sketch = SimpleNamespace(Name="Sketch.9")
    sketch.Parent = SimpleNamespace(Name="HybridSketches", Parent=geoset)
    geoset.HybridSketches.append(sketch)
    rig.part.HybridBodies = Coll([geoset])
    rig.part.InWorkObject = geoset  # what a GSD tool leaves behind
    _, log = _inwork_factory(rig, "AddNewPad", "Pad.2", 500.0)
    out = rig.call("catia_pad", {"height": 5, "sketch_name": "Sketch.9"})
    assert log == ["PartBody"]  # never the geometrical set
    assert out["ok"] and out["data"]["body"] == "PartBody"
    assert out["data"]["effects"]["volume_before_mm3"] == _BOX
    assert out["data"]["effects"]["volume_delta_mm3"] == 500.0


def test_pad_after_auto_close_of_sketch_from_previous_body(rig):
    body2, sketch = _other_body_sketch(rig)
    sketch.CloseEdition = lambda: None
    rig.conn.open_sketch = sketch  # drawn while Body.2 was active; PartBody is active now
    _, log = _inwork_factory(rig, "AddNewPad", "Pad.2", 500.0)
    out = rig.call("catia_pad", {"height": 5})
    assert out["ok"] and log == ["Body.2"]
    assert out["data"]["body"] == "Body.2" and out["data"]["sketch"] == "Sketch.9"
    assert out["data"]["effects"]["volume_before_mm3"] == 0.0
    assert body2.volume_mm3 == 500.0 and rig.body.volume_mm3 == _BOX


def test_pad_on_sketch_of_the_active_body_is_unchanged(rig):
    sketch = SimpleNamespace(Name="Sketch.1")
    sketch.Parent = SimpleNamespace(Name="Sketches", Parent=rig.body)
    rig.body.Sketches.append(sketch)
    _, log = _inwork_factory(rig, "AddNewPad", "Pad.2", 500.0)
    out = rig.call("catia_pad", {"height": 5, "sketch_name": "Sketch.1"})
    assert out["ok"] and log == ["PartBody"] and out["data"]["body"] == "PartBody"
    assert out["warnings"] == []


# ── UPDATE_FAILED: only what was read back is reported ──


def test_boolean_update_failure_keeps_the_boolean_and_the_operated_body(rig):
    body2 = rig.add_body("Body.2")
    rig.add_box((0, 0, 0), (10, 10, 10), "Pad.5", body=body2)
    rig.conn.set_active_body("Body.2")
    created, _ = _inwork_factory(rig, "AddNewAdd", "Add.1", 1000.0, fail=True)
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_boolean", {"operation": "add", "body_name": "Body.2"})
    error = info.value
    assert error.code == "UPDATE_FAILED" and error.modified is None
    assert rig.deleted == []  # Selection.Delete was never called
    assert body2 in rig.part.Bodies.items and created[0] in rig.body.Shapes.items
    assert error.data["removed"] is False
    assert error.data["feature"] == "Add.1" and error.data["operated_body"] == "Body.2"
    assert error.data["body"] == "PartBody"
    text = str(error)
    assert "no broken feature is left behind" not in text
    assert "NOT deleted" in text and "catia_delete_feature" in text and "Body.2" in text
    # The consumed body must not stay the active one.
    assert rig.conn.get_active_part_body() is rig.body
    assert error.data["active_body"] == "PartBody"


def test_update_failed_removed_is_read_back(rig):
    sketch = SimpleNamespace(Name="Sketch.1")
    rig.body.Sketches.append(sketch)
    created, _ = _inwork_factory(rig, "AddNewPad", "Pad.2", 500.0, fail=True)
    rig.selection.Delete = lambda: None  # CATIA accepts the delete but removes nothing
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_pad", {"height": 5, "sketch_name": "Sketch.1"})
    error = info.value
    assert error.code == "UPDATE_FAILED"
    assert created[0] in rig.body.Shapes.items
    assert error.data["removed"] is False
    assert "removed from the tree" not in str(error)
    assert "catia_delete_feature" in str(error)


def test_update_failed_reports_removed_only_when_the_feature_is_gone(rig):
    sketch = SimpleNamespace(Name="Sketch.1")
    rig.body.Sketches.append(sketch)
    created, _ = _inwork_factory(rig, "AddNewPad", "Pad.2", 500.0, fail=True)
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_pad", {"height": 5, "sketch_name": "Sketch.1"})
    error = info.value
    assert created[0] not in rig.body.Shapes.items
    assert error.data["removed"] is True and error.data["sketch_kept"] is True
    assert error.data["sketch"] == "Sketch.1"
    assert "removed from the tree" in str(error)
    assert "'Sketch.1' was kept and can be reused" in str(error)


def test_update_failed_says_when_the_profile_sketch_went_with_the_feature(rig):
    sketch = SimpleNamespace(Name="Sketch.1")
    rig.body.Sketches.append(sketch)
    _inwork_factory(rig, "AddNewPad", "Pad.2", 500.0, fail=True)
    plain_delete = rig.selection.Delete

    def delete_with_sketch():
        plain_delete()
        rig.body.Sketches.items.remove(sketch)

    rig.selection.Delete = delete_with_sketch
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_pad", {"height": 5, "sketch_name": "Sketch.1"})
    error = info.value
    assert error.data["removed"] is True and error.data["sketch_kept"] is False
    assert "'Sketch.1'" in str(error) and "deleted" in str(error)
    assert "was kept" not in str(error) and "recreate it" in str(error)


def test_update_failed_removal_that_cannot_be_read_back_is_unknown(rig):
    # The feature lives where the tools cannot look it up (no body lists
    # it), so a Delete that did not raise proves nothing.
    rig.body.Sketches.append(SimpleNamespace(Name="Sketch.1"))
    created: list = []

    def add(*args):
        feature = SimpleNamespace(Name="Pad.2")
        created.append(feature)
        return feature

    def update(obj):
        if obj in created:
            raise RuntimeError("update error")

    rig.part.ShapeFactory.AddNewPad = add
    rig.on_update = update
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_pad", {"height": 5, "sketch_name": "Sketch.1"})
    error = info.value
    assert error.code == "UPDATE_FAILED" and error.data["removed"] is None
    assert "could not be verified" in str(error)
    assert "no broken feature is left behind" not in str(error)
