"""Offline contract tests for topology tokens (catia_mcp.topology) and the
face / edge / vertex list tools.

Geometric doubles from tests/fakes_modeling.py. They pin the server-side
contract (descriptors, filters, generation scoping, stale rejection before
mutation, opt-in rebinding, selection preservation, 3DEXPERIENCE edge
coverage); they do not prove live CATIA behaviour.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from catia_mcp import topology
from catia_mcp.connection import PLATFORM_3DX, PLATFORM_V5
from catia_mcp.errors import CATIAToolError, InvalidArgument, ObjectNotFound
from catia_mcp.references import (
    element_or_face_reference,
    preserved_selection,
    search_cells,
    topology_reference,
)
from tests.fakes import Coll, Selection
from tests.fakes_modeling import PLATFORMS, ModelRig, box_cells


@pytest.fixture(params=PLATFORMS)
def rig(request) -> ModelRig:
    r = ModelRig(request.param)
    r.add_box()
    return r


def _shell_factory(rig: ModelRig, removes: float = 1000.0):
    """AddNewShell that records its face reference and removes material."""
    seen: list = []

    def add_shell(ref, inside, outside):
        shell = SimpleNamespace(Name="Shell.1", faces=[ref])
        shell.AddFaceToRemove = shell.faces.append
        seen.append(shell)
        return shell

    def update(obj):
        if obj in seen:
            rig.body.volume_mm3 -= removes

    rig.part.ShapeFactory.AddNewShell = add_shell
    rig.on_update = update
    return seen


# ── descriptors ──


def test_faces_carry_token_and_geometry(rig):
    out = rig.call("catia_list_faces", {"detail": "full"})
    data = out["data"]
    assert out["ok"] and out["effects"]["modified"] is False
    assert data["count"] == 6 and data["returned"] == 6 and data["body"] == "PartBody"
    assert data["normals"] == "outward_from_body_centroid"
    top = next(c for c in data["cells"] if c["normal"] == [0.0, 0.0, 1.0])
    assert top["type"] == "plane" and top["area_mm2"] == 6000.0
    assert top["centroid_mm"] == [50.0, 30.0, 40.0]
    assert top["feature"] == "Pad.1"
    assert topology.is_token(top["token"]) and top["name"] == f"Face.{top['index']}"


def test_normals_are_oriented_outward_whatever_side_getplane_gives():
    for platform in PLATFORMS:
        r = ModelRig(platform)
        r.body.set_box((0, 0, 0), (100, 60, 40), flipped=True)
        r.body.add_feature("Pad.1")
        normals = sorted(tuple(c["normal"]) for c in r.cells("faces"))
        assert normals == sorted(
            [(-1.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, -1.0, 0.0), (0.0, 1.0, 0.0),
             (0.0, 0.0, -1.0), (0.0, 0.0, 1.0)]
        )


def test_edges_and_vertices_carry_geometry(rig):
    edges = rig.cells("edges")
    assert len(edges) == 12
    assert sorted({e["length_mm"] for e in edges}) == [40.0, 60.0, 100.0]
    assert all(e["type"] == "line" and "direction" in e for e in edges)
    # End points come from the V5 measurable; R428's curve measurable has none.
    assert all(("start_mm" in e) == (rig.platform == PLATFORM_V5) for e in edges)
    vertices = rig.cells("vertices")
    assert len(vertices) == 8 and vertices[0]["point_mm"] == [0.0, 0.0, 0.0]


def test_cylinder_and_circle_descriptors(rig):
    rig.drill(radius=5.0)
    faces = rig.cells("faces", type="cylinder", detail="full")
    assert len(faces) == 1
    assert faces[0]["radius_mm"] == 5.0 and faces[0]["axis_direction"] == [0.0, 0.0, 1.0]
    assert faces[0]["feature"] == "Hole.1"
    circles = rig.cells("edges", type="circle")
    assert len(circles) == 2 and {c["radius_mm"] for c in circles} == {5.0}
    assert sorted(c["center_mm"][2] for c in circles) == [0.0, 40.0]


def test_v5_length_unit_is_calibrated_on_a_straight_edge():
    # A release whose Length already reads in mm: the chord between the end
    # points (mm) decides, so nothing is multiplied by 1000.
    r = ModelRig(PLATFORM_V5, length_scale=1.0)
    r.add_box()
    out = r.call("catia_list_edges")
    assert sorted({e["length_mm"] for e in out["data"]["cells"]}) == [40.0, 60.0, 100.0]
    assert out["warnings"] == []


def test_unmeasurable_cells_still_get_tokens_without_invented_geometry():
    r = ModelRig(PLATFORM_3DX)
    r.body.faces = [SimpleNamespace(Reference=f"face-{i}") for i in range(3)]
    r.body.add_feature("Pad.1")
    cells = r.cells("faces")
    assert [set(c) for c in cells] == [{"token", "name", "index", "type"}] * 3
    assert all(c["type"] == "surface" for c in cells)


def test_include_geometry_false_returns_tokens_only(rig):
    cells = rig.cells("faces", include_geometry=False)
    assert all(set(c) <= {"token", "name", "index", "feature"} for c in cells)


def test_bbox_on_request(rig):
    edge = rig.cells("edges", include_bbox=True, limit=1)[0]
    if rig.platform == PLATFORM_V5:
        assert edge["bbox_mm"] == {"min": [0.0, 0.0, 0.0], "max": [0.0, 0.0, 40.0]}
    else:  # no points on an R428 edge, so no box is invented
        assert "bbox_mm" not in edge


def test_empty_body_lists_nothing():
    r = ModelRig(PLATFORM_3DX)
    out = r.call("catia_list_faces")
    assert out["ok"] and out["data"]["count"] == 0 and out["data"]["cells"] == []


def test_owning_features_are_parsed_from_the_brep_name():
    name = "Selection_RSur:(Face:(Brp:(Pad.1;0:(Brp:(Sketch.1;1)));None:();Cf11:());Pad.1_ResultOUT)"
    assert topology.owning_features(name) == ["Pad.1", "Sketch.1"]
    assert topology.owning_features("cgm-edge-1") == [] and topology.owning_features(None) == []


# ── filters ──


def test_filters_pick_the_top_face_deterministically(rig):
    cells = rig.cells("faces", type="plane", direction="+z")
    assert len(cells) == 1 and cells[0]["centroid_mm"][2] == 40.0
    assert len(rig.cells("faces", direction="z")) == 2  # bare axis: either side
    assert len(rig.cells("faces", direction=[0, 0, -1])) == 1
    assert len(rig.cells("faces", direction="-z", direction_sense="either")) == 2
    by_height = rig.cells("faces", sort_by="z", descending=True, limit=1)
    assert by_height[0]["token"] == cells[0]["token"]  # same generation, same token


def test_filters_by_size_feature_point_and_pick(rig):
    assert rig.cells("faces", pick="largest")[0]["area_mm2"] == 6000.0
    assert rig.cells("faces", pick="smallest")[0]["area_mm2"] == 2400.0
    assert len(rig.cells("faces", min_size=3000)) == 4
    assert len(rig.cells("edges", direction="z")) == 4
    assert len(rig.cells("edges", max_size=40)) == 4
    near = rig.cells("edges", near_point=[0, 0, 20], max_distance_mm=1)
    if rig.platform == PLATFORM_V5:
        assert len(near) == 1 and near[0]["distance_mm"] == 0.0
    else:  # R428 edges carry no position: a position filter drops them
        assert near == []
    near_face = rig.cells("faces", near_point=[50, 30, 40], max_distance_mm=1)
    assert len(near_face) == 1 and near_face[0]["distance_mm"] == 0.0
    assert len(rig.cells("faces", feature="Pad.1")) == 6
    assert rig.cells("faces", feature="Hole.9") == []
    rig.drill()
    assert len(rig.cells("faces", feature="Hole.1")) == 1
    assert len(rig.cells("edges", radius_mm=5.0)) == 2


def test_filter_cells_is_pure_and_validates():
    cells = [
        {"index": 1, "area_mm2": 5.0, "centroid_mm": [0, 0, 0], "normal": [0, 0, 1.0]},
        {"index": 2, "area_mm2": 9.0, "centroid_mm": [0, 0, 5], "normal": [0, 0, -1.0]},
        {"index": 3},
    ]
    kept, warnings = topology.filter_cells(cells, direction="+z", normals_oriented=False)
    assert [c["index"] for c in kept] == [1, 2] and warnings  # unoriented: either sense, said so
    kept, _ = topology.filter_cells(cells, sort_by="size", descending=True)
    assert [c["index"] for c in kept] == [2, 1, 3]  # cells without the key go last
    assert "distance_mm" not in cells[0]  # the input is not mutated
    for bad in ({"pick": "widest"}, {"sort_by": "colour"}, {"max_distance_mm": 1.0},
                {"direction": "up"}, {"direction": [0, 0, 0]}, {"near_point": [1, 2]}):
        with pytest.raises(InvalidArgument):
            topology.filter_cells(cells, **bad)


# ── generation scoping ──


def test_token_resolves_to_its_cell_and_is_reported(rig):
    top = rig.cells("faces", direction="+z")[0]
    seen = _shell_factory(rig)
    out = rig.call("catia_shell", {"thickness": 2, "faces_to_remove": [top["token"]]})
    assert seen[0].faces == [rig.body.faces[top["index"] - 1].Reference]
    assert out["data"]["topology_references"] == [
        {"given": top["token"], "kind": "face", "name": top["name"], "token": top["token"], "rebound": False}
    ]
    effects = out["effects"]
    assert effects["topology_generation_after"] == effects["topology_generation_before"] + 1


def test_stale_token_is_refused_before_any_mutation(rig):
    top = rig.cells("faces", direction="+z")[0]
    seen = _shell_factory(rig)
    rig.call("catia_shell", {"thickness": 2, "faces_to_remove": [top["token"]]})
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_shell", {"thickness": 1, "faces_to_remove": [top["token"]]})
    error = info.value
    assert error.code == "STALE_TOPOLOGY_TOKEN" and error.modified is False
    assert "catia_list_faces" in str(error) and "rebind='by_descriptor'" in str(error)
    assert error.data["current_topology_generation"] == 2
    assert len(seen) == 1  # the second shell was never created
    # A refused call changes nothing, so the generation does not move either.
    assert topology.current_generation(rig.conn, rig.part) == 2


def test_legacy_name_is_checked_against_the_generation_it_was_listed_in(rig):
    top = rig.cells("faces", direction="+z")[0]
    seen = _shell_factory(rig)
    rig.call("catia_shell", {"thickness": 2, "faces_to_remove": [top["name"]]})  # listed: no warning
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_shell", {"thickness": 1, "faces_to_remove": [top["name"]]})
    assert info.value.code == "STALE_TOPOLOGY_TOKEN" and len(seen) == 1


def test_legacy_name_never_listed_works_with_a_warning(rig):
    seen = _shell_factory(rig)
    out = rig.call("catia_shell", {"thickness": 2, "faces_to_remove": ["Face.6"]})
    assert seen[0].faces == [rig.body.faces[5].Reference]
    assert any("was not listed in this session" in w for w in out["warnings"])
    with pytest.raises(ObjectNotFound):
        rig.call("catia_shell", {"thickness": 2, "faces_to_remove": ["Face.99"]})


def test_change_outside_the_tools_is_caught_by_the_fingerprint(rig):
    top = rig.cells("faces", direction="+z")[0]
    rig.drill()  # the user (or a script) changed the solid: no generation bump
    _shell_factory(rig)
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_shell", {"thickness": 2, "faces_to_remove": [top["token"]]})
    assert info.value.code == "STALE_TOPOLOGY_TOKEN"
    assert "changed outside the modeling tools" in str(info.value)


def test_unknown_malformed_and_wrong_kind_references(rig):
    edge = rig.cells("edges", limit=1)[0]
    _shell_factory(rig)
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_shell", {"thickness": 2, "faces_to_remove": ["face:0123456789ab"]})
    assert info.value.code == "STALE_TOPOLOGY_TOKEN" and info.value.modified is False
    for bad in (edge["token"], "Edge.1", "top face"):
        with pytest.raises(InvalidArgument):
            rig.call("catia_shell", {"thickness": 2, "faces_to_remove": [bad]})


def test_reconnect_forgets_every_token(rig):
    top = rig.cells("faces", direction="+z")[0]
    rig.conn.generation += 1  # CATIA was reattached
    with pytest.raises(CATIAToolError) as info:
        topology.resolve(rig.conn, rig.part, top["token"], "Face")
    assert info.value.code == "STALE_TOPOLOGY_TOKEN"


def test_token_of_another_body_is_refused_for_a_feature_of_the_active_body(rig):
    other = rig.add_body("Body.2")
    other.set_box((0, 0, 100), (10, 10, 110), "Pad.2")
    other.add_feature("Pad.2")
    face = rig.cells("faces", body_name="Body.2", limit=1)[0]
    seen = _shell_factory(rig)
    with pytest.raises(InvalidArgument, match="belongs to body 'Body.2'"):
        rig.call("catia_shell", {"thickness": 1, "faces_to_remove": [face["token"]]})
    # The legacy index listed for Body.2 must not silently land on PartBody.
    with pytest.raises(InvalidArgument, match="was listed for body 'Body.2'"):
        rig.call("catia_shell", {"thickness": 1, "faces_to_remove": [face["name"]]})
    assert seen == []


# ── rebind ──


def test_rebind_by_descriptor_refinds_the_same_face_after_indices_shift(rig):
    top = rig.cells("faces", direction="+z", type="plane")[0]
    side = rig.cells("faces", direction="+x")[0]
    seen = _shell_factory(rig)
    rig.call("catia_shell", {"thickness": 2, "faces_to_remove": [top["token"]]})
    rig.drill()  # every face index shifts by one; the top face loses area
    assert rig.body.faces[side["index"]].geometry  # the +x face is unchanged, now one index later
    out = rig.call(
        "catia_shell",
        {"thickness": 1, "faces_to_remove": [side["token"]], "rebind": "by_descriptor"},
    )
    assert seen[1].faces == [rig.body.faces[side["index"]].Reference]
    reference = out["data"]["topology_references"][0]
    assert reference["rebound"] is True and reference["name"] == f"Face.{side['index'] + 1}"
    assert reference["token"] != side["token"] and topology.is_token(reference["token"])
    assert any("rebound by descriptor" in w for w in out["warnings"])


def test_rebind_refuses_when_the_geometry_no_longer_matches(rig):
    top = rig.cells("faces", direction="+z", type="plane")[0]
    seen = _shell_factory(rig)
    rig.call("catia_shell", {"thickness": 2, "faces_to_remove": [top["token"]]})
    for face in rig.body.faces:  # the top face changed size
        if face.geometry["normal"] == [0.0, 0.0, 1.0]:
            face.geometry["area"] = 5000.0
    with pytest.raises(CATIAToolError) as info:
        rig.call(
            "catia_shell",
            {"thickness": 1, "faces_to_remove": [top["token"]], "rebind": "by_descriptor"},
        )
    assert info.value.code == "STALE_TOPOLOGY_TOKEN" and info.value.modified is False
    assert "found 0 matching" in str(info.value) and len(seen) == 1


def test_rebind_needs_a_unique_match_and_recorded_geometry(rig):
    cells = rig.cells("faces", include_geometry=False)
    topology.bump_generation(rig.conn, rig.part)
    with pytest.raises(CATIAToolError, match="no geometry was recorded"):
        topology.resolve(rig.conn, rig.part, cells[0]["token"], "Face",
                         rebind="by_descriptor", measurer=rig.tools.measure)
    with pytest.raises(InvalidArgument):
        topology.resolve(rig.conn, rig.part, cells[0]["token"], "Face", rebind="nearest")


def test_descriptor_matching_rules():
    face = {"type": "plane", "area_mm2": 6000.0, "centroid_mm": [50, 30, 40], "normal": [0, 0, 1.0]}
    assert topology.descriptor_matches(face, dict(face))
    assert topology.descriptor_matches(face, {**face, "normal": [0, 0, -1.0]})  # sign is heuristic
    assert not topology.descriptor_matches(face, {**face, "area_mm2": 6000.5})
    assert not topology.descriptor_matches(face, {**face, "centroid_mm": [50, 30, 40.01]})
    assert not topology.descriptor_matches(face, {**face, "type": "cylinder"})
    assert not topology.descriptor_matches({"type": "plane"}, {"type": "plane"})  # nothing compared
    assert not topology.descriptor_matches({}, face)
    edge = {"type": "line", "length_mm": 40.0, "start_mm": [0, 0, 0], "end_mm": [0, 0, 40]}
    assert topology.descriptor_matches(edge, {**edge, "start_mm": [0, 0, 40], "end_mm": [0, 0, 0]})
    assert not topology.descriptor_matches(edge, {**edge, "end_mm": [0, 1, 40]})


# ── selection, references, edge coverage ──


def test_listing_and_resolving_restore_the_users_selection(rig):
    picked = SimpleNamespace(Name="user pick")
    rig.selection.Add(picked)
    top = rig.cells("faces", direction="+z")[0]
    assert rig.selection.items == [picked]
    topology.resolve(rig.conn, rig.part, top["token"], "Face")
    assert rig.selection.items == [picked]
    topology_reference(rig.conn, "Edge", 1)
    assert rig.selection.items == [picked]


def test_preserved_selection_restores_even_when_the_search_raises():
    sel = Selection()
    sel.Add("a")
    with pytest.raises(RuntimeError), preserved_selection(sel) as inner:
        inner.Clear()
        inner.Add("searched")
        raise RuntimeError("search failed")
    assert sel.items == ["a"]


def test_element_or_face_reference_accepts_tokens_and_rejects_stale_ones(rig):
    top = rig.cells("faces", direction="+z")[0]
    ref = element_or_face_reference(rig.conn, rig.part, top["token"])
    assert ref is rig.body.faces[top["index"] - 1].Reference
    topology.bump_generation(rig.conn, rig.part)
    with pytest.raises(CATIAToolError) as info:
        element_or_face_reference(rig.conn, rig.part, top["token"])
    assert info.value.code == "STALE_TOPOLOGY_TOKEN"


def test_3dx_edges_of_earlier_features_stay_reachable_after_a_hole():
    r = ModelRig(PLATFORM_3DX)
    r.add_box()
    r.drill()
    out = r.call("catia_list_edges")
    assert out["data"]["count"] == 14  # 12 box edges + 2 rims, not the 2 rims only
    assert out["data"]["coverage"] == "final_solid"
    assert any("not yet validated live" in w for w in out["warnings"])


def test_3dx_edge_fallback_says_it_covers_the_last_feature_only():
    r = ModelRig(PLATFORM_3DX)
    r.add_box()
    r.drill()
    r.body.cgm_on_body = False  # a release whose body-level CGMEdge search finds nothing
    out = r.call("catia_list_edges")
    assert out["data"]["count"] == 2 and out["data"]["coverage"] == "last_feature_only"
    assert any("Only the edges of the last feature" in w for w in out["warnings"])


def test_3dx_single_feature_body_keeps_the_field_proven_last_shape_search():
    body = SimpleNamespace(
        Shapes=Coll([SimpleNamespace(Name="Pad.1", topology={"CGMEdge": ["e"] * 12})]),
        topology={"CGMEdge": ["b"] * 99, "Edge": ["g"] * 16},
    )
    info = search_cells(Selection(), body, "Edge", is_3dx=True)
    assert (info.count, info.root, info.selection_type, info.coverage) == (12, "last_shape", "CGMEdge", "final_solid")


def test_3dx_generic_edge_fallback_is_flagged():
    faces, edges, _ = box_cells((0, 0, 0), (1, 1, 1))
    body = SimpleNamespace(
        Shapes=Coll([SimpleNamespace(Name="Pad.1"), SimpleNamespace(Name="Hole.1")]),
        topology={"Edge": edges + faces[:4]},
    )
    info = search_cells(Selection(), body, "Edge", is_3dx=True)
    assert info.count == 16 and info.coverage == "body_generic" and "sketch wire edges" in info.note


# ── V5 length unit: the order of the cells must not change their values ──


def _mm_rig_with_hole() -> ModelRig:
    """A V5 whose Length / Radius already read in mm, box plus a drilled R5
    hole: the cylinder face and the two rim circles are enumerated FIRST."""
    r = ModelRig(PLATFORM_V5, length_scale=1.0)
    r.add_box()
    r.drill()
    return r


def _round_bar(r: ModelRig, name: str = "PartBody"):
    """A body with no straight edge: one cylindrical face, two rim circles."""
    from tests.fakes_modeling import hole_cells

    body = r.body if name == "PartBody" else r.add_body(name)
    face, rims = hole_cells((0.0, 0.0), 5.0, 40.0, 0.0, "Shaft.1")
    body.faces, body.edges = [face], list(rims)
    body.add_feature("Shaft.1")
    return body


def test_v5_mm_unit_faces_listed_before_edges():
    r = _mm_rig_with_hole()
    out = r.call("catia_list_faces", {"type": "cylinder"})
    assert [c["radius_mm"] for c in out["data"]["cells"]] == [5.0]
    assert out["warnings"] == []
    assert len(r.cells("faces", radius_mm=5)) == 1
    # The edges listed afterwards agree with the face.
    assert {c["radius_mm"] for c in r.cells("edges", type="circle")} == {5.0}


def test_v5_mm_unit_circles_before_first_line_edge():
    r = _mm_rig_with_hole()
    out = r.call("catia_list_edges")
    cells = out["data"]["cells"]
    assert [c["type"] for c in cells[:2]] == ["circle", "circle"]  # described before any line
    for circle in cells[:2]:
        assert circle["radius_mm"] == 5.0
        assert circle["length_mm"] == pytest.approx(31.415927, abs=1e-5)
    assert sorted({c["length_mm"] for c in cells[2:]}) == [40.0, 60.0, 100.0]
    assert out["warnings"] == []
    assert all("_raw" not in c for c in cells)
    # ... and the face listed afterwards agrees.
    assert [c["radius_mm"] for c in r.cells("faces", type="cylinder")] == [5.0]


def test_v5_metre_unit_is_unchanged_whatever_the_order():
    r = ModelRig(PLATFORM_V5)  # Length / Radius in metres
    r.add_box()
    r.drill()
    faces = r.call("catia_list_faces", {"type": "cylinder"})
    assert [c["radius_mm"] for c in faces["data"]["cells"]] == [5.0] and faces["warnings"] == []
    edges = r.call("catia_list_edges")
    assert {c["radius_mm"] for c in edges["data"]["cells"] if c["type"] == "circle"} == {5.0}
    assert edges["warnings"] == []


def test_v5_face_listing_warns_when_unit_unverifiable():
    r = ModelRig(PLATFORM_V5)
    _round_bar(r)
    out = r.call("catia_list_faces")
    assert [c["radius_mm"] for c in out["data"]["cells"]] == [5.0]  # metres assumed
    assert len(out["warnings"]) == 1 and "confirm the unit" in out["warnings"][0]
    # Served from the cache, the listing is still flagged.
    again = r.call("catia_list_faces")
    assert len(again["warnings"]) == 1 and "confirm the unit" in again["warnings"][0]
    edges = r.call("catia_list_edges")
    assert any("confirm the unit" in w for w in edges["warnings"])


def test_v5_listing_measured_with_an_unconfirmed_unit_is_not_served_once_it_proves_wrong():
    r = ModelRig(PLATFORM_V5, length_scale=1.0)  # readings are mm
    r.add_box()
    bar = _round_bar(r, "Body.2")
    r.conn.set_active_body("Body.2")
    first = r.call("catia_list_faces")
    # Nothing on this body confirms the unit: metres are assumed, and said so.
    assert first["data"]["cells"][0]["radius_mm"] == 5000.0
    assert any("confirm the unit" in w for w in first["warnings"])
    r.conn.set_active_body(None)
    assert r.call("catia_list_edges")["warnings"] == []  # the box confirms: mm
    r.conn.set_active_body("Body.2")
    second = r.call("catia_list_faces")
    assert second["data"]["cells"][0]["radius_mm"] == 5.0 and second["warnings"] == []
    assert bar.faces  # same body, same generation: only the unit changed
    # The token issued first still names its cell.
    token = first["data"]["cells"][0]["token"]
    assert topology.resolve(r.conn, r.part, token, "Face").ref is bar.faces[0].Reference


def test_3dx_listing_never_carries_unit_bookkeeping():
    r = ModelRig(PLATFORM_3DX)
    _round_bar(r)
    out = r.call("catia_list_faces")
    assert all("_raw" not in c for c in out["data"]["cells"])
    # No straight edge to cross-check the unit on: since the R428 SP6 run of
    # 2026-11-10 (lengths 1000 times too large, silently) that is said on
    # 3DEXPERIENCE too, with its own wording.
    assert len(out["warnings"]) == 1 and "R428 SP6" in out["warnings"][0]
    assert "metres" not in out["warnings"][0]


# ── legacy indices through references.topology_reference ──


def test_topology_reference_refuses_a_listed_index_after_the_shape_changed(rig):
    top = rig.cells("faces", direction="+z")[0]
    listed = topology_reference(rig.conn, "Face", top["index"])
    assert listed is rig.body.faces[top["index"] - 1].Reference
    rig.drill()  # every index shifts by one
    topology.bump_generation(rig.conn, rig.part)
    with pytest.raises(CATIAToolError) as info:
        topology_reference(rig.conn, "Face", top["index"])
    assert info.value.code == "STALE_TOPOLOGY_TOKEN" and info.value.modified is False


def test_topology_reference_of_an_unlisted_index_still_resolves_by_position(rig):
    assert topology_reference(rig.conn, "Edge", 3) is rig.body.edges[2].Reference
    with pytest.raises(ObjectNotFound):
        topology_reference(rig.conn, "Edge", 13)


def test_gsd_extract_refuses_a_legacy_index_listed_before_the_shape_changed(rig):
    from catia_mcp.tools.gsd import GSDTools
    from tests.test_knowledge_gsd_overhaul import HybridBodies, HybridFactory

    rig.part.HybridBodies = HybridBodies(rig.part, ())
    rig.part.HybridShapeFactory = factory = HybridFactory((*HybridFactory.BASE, "AddNewExtract"))
    gsd = GSDTools(rig.conn)
    top = rig.cells("faces", direction="+z")[0]
    rig.drill()
    topology.bump_generation(rig.conn, rig.part)
    built = len(factory.created)
    with pytest.raises(CATIAToolError) as info:
        gsd.execute("catia_gsd_extract", {"element": top["name"]})
    assert info.value.code == "STALE_TOPOLOGY_TOKEN" and info.value.modified is False
    assert len(factory.created) == built  # nothing extracted from the wrong face
