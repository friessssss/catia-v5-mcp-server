"""Regressions from the first live run of release 0.4.0 on 3DEXPERIENCE R428
SP6 (2026-11-10). Synthetic geometry only; the doubles in
tests/fakes_modeling.py reproduce what that run showed:

- raw GetLength / GetRadius are mm while GetArea is m2 (0.4.0 multiplied the
  lengths by 1000: a 60 mm edge was listed as 60000, a 4 mm radius as 4000);
- the curve measurable gives no end points, so the unit cannot be confirmed
  on the edge alone;
- the first face listing of a session was slow and nothing said why;
- a feature left in the tree by FEATURE_NO_EFFECT reported modified=null.
"""

from __future__ import annotations

import pytest

from catia_mcp import topology
from catia_mcp.connection import PLATFORM_3DX, PLATFORM_V5
from catia_mcp.errors import CATIAToolError
from catia_mcp.measure import perimeter_scale
from tests.fakes_modeling import PLATFORMS, ModelRig, hole_cells
from tests.test_part_design_overhaul import _two_bodies

BLOCK = ((-50, -30, 0), (50, 30, 40))


def block(platform: str = PLATFORM_3DX, **options) -> ModelRig:
    rig = ModelRig(platform, **options)
    rig.add_box(*BLOCK)
    return rig


def timing(result: dict) -> dict:
    return next(d for d in result["diagnostics"] if d.get("kind") == "topology_timing")


# ── units ──


def test_r428_edge_lengths_are_mm_not_1000_times_too_large():
    rig = block()
    out = rig.call("catia_list_edges")
    cells = out["data"]["cells"]
    assert sorted({c["length_mm"] for c in cells}) == [40.0, 60.0, 100.0]
    # R428 gives no points on an edge: nothing is invented for them.
    assert all("start_mm" not in c and "centroid_mm" not in c for c in cells)
    assert all(c["type"] == "line" and "direction" in c for c in cells)
    assert out["warnings"] == []
    unit = timing(out)["length_unit"]
    assert unit["verified"] is True and unit["raw_to_mm"] == 1.0 and "vertices" in unit["basis"]


def test_r428_cylinder_radius_is_mm_with_areas_still_from_m2():
    rig = block()
    rig.drill(center_xy=(20.0, 0.0), radius=4.0, feature="Pocket.1")
    out = rig.call("catia_list_faces")
    bore = next(c for c in out["data"]["cells"] if c["type"] == "cylinder")
    assert bore["radius_mm"] == 4.0 and bore["area_mm2"] == pytest.approx(1005.309649)
    assert max(c["area_mm2"] for c in out["data"]["cells"]) == 6000.0
    assert out["warnings"] == [] and timing(out)["length_unit"]["verified"] is True
    assert len(rig.cells("faces", radius_mm=4.0)) == 1


@pytest.mark.parametrize("profile", ["mks", "mks_points"])
def test_a_release_with_metre_lengths_is_corrected_and_says_so(profile):
    # Not R428: raw lengths in metres. The platform default (mm) would list
    # 0.06 for a 60 mm edge; the vertex cross-check (or the edge's own end
    # points, when the release gives them) finds the unit instead.
    rig = block(profile=profile)
    rig.drill(center_xy=(20.0, 0.0), radius=4.0)
    out = rig.call("catia_list_edges")
    lines = [c for c in out["data"]["cells"] if c["type"] == "line"]
    assert sorted({c["length_mm"] for c in lines}) == [40.0, 60.0, 100.0]
    assert {c["radius_mm"] for c in out["data"]["cells"] if c["type"] == "circle"} == {4.0}
    assert any("metres" in w and "cross-checking" in w for w in out["warnings"])
    assert timing(out)["length_unit"]["raw_to_mm"] == 1000.0
    faces = rig.call("catia_list_faces", {"type": "cylinder"})
    assert [c["radius_mm"] for c in faces["data"]["cells"]] == [4.0]


def test_faces_listed_first_still_get_the_unit_checked_on_the_body():
    # A face listing has radii but no lengths: it looks at the body's edges
    # and vertices before reporting, whatever the release returns.
    for profile, scale in (("r428", 1.0), ("mks", 1000.0)):
        rig = block(profile=profile)
        rig.drill(center_xy=(20.0, 0.0), radius=4.0)
        out = rig.call("catia_list_faces", {"type": "cylinder"})
        assert [c["radius_mm"] for c in out["data"]["cells"]] == [4.0]
        unit = timing(out)["length_unit"]
        assert unit["verified"] is True and unit["raw_to_mm"] == scale


def test_a_body_whose_unit_cannot_be_checked_warns_on_every_platform():
    for platform in PLATFORMS:
        rig = ModelRig(platform)
        face, rims = hole_cells((0.0, 0.0), 5.0, 40.0, 0.0, "Shaft.1")
        rig.body.faces, rig.body.edges = [face], list(rims)
        rig.body.add_feature("Shaft.1")
        out = rig.call("catia_list_faces")
        assert out["data"]["cells"][0]["radius_mm"] == 5.0  # the platform default
        assert len(out["warnings"]) == 1 and "radius_mm" in out["warnings"][0]
        assert timing(out)["length_unit"]["verified"] is False
        # Served from the cache, the warning is still there.
        assert rig.call("catia_list_faces")["warnings"] == out["warnings"]


def test_the_unit_is_checked_once_per_session_not_per_listing():
    rig = block()
    first = rig.call("catia_list_edges")
    assert "unit_check_ms" in timing(first)
    rig.drill(center_xy=(20.0, 0.0), radius=4.0)
    topology.bump_generation(rig.conn, rig.part)
    again = rig.call("catia_list_edges")
    assert "unit_check_ms" not in timing(again)
    assert timing(again)["length_unit"]["verified"] is True


def test_perimeter_unit_is_bounded_by_the_planar_face_area():
    # 100 x 60 face: A = 6000 mm2, P = 320 mm.
    scale, basis = perimeter_scale(320.0, 6000.0, 1.0)
    assert scale == 1.0 and basis.startswith("raw mm; consistent")
    scale, basis = perimeter_scale(0.32, 6000.0, 1.0)
    assert scale == 1000.0 and basis.startswith("raw m;")
    assert perimeter_scale(320.0, None, 1.0) == (1.0, "raw assumed mm; not cross-checked against the face area")
    assert "unchecked" in perimeter_scale(1e-9, 6000.0, 1.0)[1]
    # The bound is a floor: it cannot prove metres for a value that passes
    # as mm, and a V5 metres default says so instead of claiming a check.
    assert perimeter_scale(320.0, 6000.0, 1000.0) == (1000.0, "raw assumed m; the face area cannot tell it from mm")


# ── speed ──


def test_basic_detail_skips_the_owning_feature_and_full_adds_it():
    rig = block()
    basic = rig.call("catia_list_faces")
    assert basic["data"]["detail"] == "basic"
    assert all("feature" not in c and "bbox_mm" not in c for c in basic["data"]["cells"])
    assert all({"token", "type", "area_mm2", "centroid_mm", "normal"} <= set(c) for c in basic["data"]["cells"])
    full = rig.call("catia_list_faces", {"detail": "full"})
    assert all(c["feature"] == "Pad.1" for c in full["data"]["cells"])
    # The feature filter reads the feature whatever the level.
    assert len(rig.cells("faces", feature="Pad.1")) == 6
    with pytest.raises(CATIAToolError):
        rig.call("catia_list_faces", {"detail": "everything"})


def test_tokens_of_a_basic_listing_stay_valid_after_a_full_one():
    rig = block()
    token = rig.cells("faces", direction="+z")[0]["token"]
    rig.call("catia_list_faces", {"detail": "full"})
    resolved = topology.resolve(rig.conn, rig.part, token, "Face")
    assert resolved.descriptor["normal"] == [0.0, 0.0, 1.0]


def test_listing_reports_phases_and_a_repeat_costs_no_measure_call():
    rig = block()
    first = rig.call("catia_list_faces")
    t = timing(first)
    assert t["cells"] == 6 and t["cached"] is False
    assert {"search_ms", "enumerate_ms", "describe_ms", "total_ms"} <= set(t)
    # Two typed measurables per planar face (surface, plane) plus the body
    # centre of gravity: no per-cell service fetch, no blind probing.
    assert t["measure_calls"]["get_measurable"] <= 2 * 6 + 2
    assert t["measure_calls"].get("get_service", 0) <= 1
    calls = rig.measurable_calls
    again = rig.call("catia_list_faces")
    assert timing(again)["cached"] is True and rig.measurable_calls == calls
    assert [c["token"] for c in again["data"]["cells"]] == [c["token"] for c in first["data"]["cells"]]


def test_array_reads_do_not_repeat_a_refused_calling_convention():
    # R428: GetCOfG takes scalars, GetPlane fills an array. The convention
    # that worked is tried first from the second cell on, so six faces cost
    # one wasted Evaluate per method at most, not one per face.
    rig = block()
    service = rig.app.SystemService
    rig.call("catia_list_faces")
    wasted = sum(1 for function, method, _ in service.calls if (function, method) in {
        ("catia_mcp_fill", "GetCOfG"), ("catia_mcp_out", "GetPlane"),
    })
    assert wasted <= 1


# ── honest failures ──


@pytest.mark.parametrize("platform", PLATFORMS)
def test_boolean_without_effect_says_the_feature_was_created(platform):
    rig = block(platform)
    _two_bodies(rig, delta=0.0)
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_boolean", {"operation": "add", "body_name": "Body.2"})
    error = info.value
    assert error.code == "FEATURE_NO_EFFECT" and "Add.1" in str(error)
    assert error.modified is True  # 'Add.1' is in the tree: the model changed
    assert error.data["feature"] == "Add.1" and error.data["feature_created"] is True
    assert error.data["removed"] is False
    assert error.data["next_actions"] == ["catia_delete_feature"]
    assert error.data["effects"]["volume_delta_mm3"] == 0.0
    # The solid's tokens are invalidated like after any other new feature.
    assert topology.current_generation(rig.conn, rig.part) == 2


def test_stale_reference_says_how_far_behind_and_how_to_select_again():
    rig = block()
    rig.call("catia_list_edges")
    for _ in range(2):
        topology.bump_generation(rig.conn, rig.part)
    rig.part.ShapeFactory.AddNewSolidEdgeFilletWithConstantRadius = lambda *a: pytest.fail("created")
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_fillet", {"radius": 2, "edge_name": "Edge.1"})
    error = info.value
    assert error.code == "STALE_TOPOLOGY_TOKEN" and error.modified is False
    assert "2 generation(s) behind" in str(error) and "direction" in str(error)
    assert error.data["listed_topology_generation"] == 1
    assert error.data["current_topology_generation"] == 3
    assert error.data["generations_behind"] == 2
    assert error.data["next_actions"] == ["catia_list_edges"] and "type" in error.data["lister_filters"]


def test_v5_metres_default_still_confirmed_on_the_edge_itself():
    rig = block(PLATFORM_V5)
    out = rig.call("catia_list_edges")
    assert sorted({c["length_mm"] for c in out["data"]["cells"]}) == [40.0, 60.0, 100.0]
    assert out["warnings"] == [] and "end points" in timing(out)["length_unit"]["basis"]


def test_a_failure_that_names_its_recovery_does_not_also_say_recovery_is_manual():
    from catia_mcp.results import operation_result

    def actions(**kw):
        result = operation_result(tool="catia_boolean", ok=False, code="FEATURE_NO_EFFECT", message="m", data={}, **kw)
        return result["recovery"]["next_actions"]

    # The tool knows the way out (the feature left in the tree is deleted).
    assert actions(modified=True, next_actions=["catia_delete_feature"]) == ["catia_delete_feature"]
    # No specific action: the generic lines stay.
    assert actions(modified=True) == ["Inspect partial model changes; recovery is manual"]
    assert actions(modified=None, next_actions=["catia_get_model_state"])[0].startswith("Inspect the CATIA model")
