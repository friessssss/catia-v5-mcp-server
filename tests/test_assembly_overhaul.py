"""Assembly overhaul (0.4.0): structured listing with relative / absolute
positions, absolute placement with read-back, component removal, truthful V5
constraint schemas, engineering-connection read and the interference check.

The tool class is driven directly against in-memory doubles; nothing here
has run against a live CATIA (see the module docstring of
catia_mcp/tools/assembly.py for the UNVALIDATED LIVE list).
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from catia_mcp.connection import PLATFORM_3DX, PLATFORM_V5, CATIAConnection
from catia_mcp.errors import (
    AmbiguousTarget,
    CATIAToolError,
    InvalidArgument,
    ObjectNotFound,
    UnsupportedCapability,
)
from catia_mcp.tools.assembly import (
    CST_ANGLE,
    CST_DISTANCE,
    CST_ON,
    CST_REFERENCE,
    AssemblyTools,
    box_relation,
    combine_positions,
    transform_point,
    validate_position_matrix,
)
from tests.fakes import (
    App3DX,
    Coll,
    OpenService,
    PLMObject,
    SearchService,
    Selection,
    SystemService,
)

IDENTITY = [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0]
# 90 degrees about Z: X axis -> +Y, Y axis -> -X.
ROT_Z90 = [0, 1, 0, -1, 0, 0, 0, 0, 1]


# ── Doubles ──


class Position:
    """Instance position; `frozen` models a component CATIA will not move."""

    def __init__(self, matrix, frozen=False):
        self.matrix = [float(v) for v in matrix]
        self.frozen = frozen
        self.writes: list[list[float]] = []

    def _fill_GetComponents(self):
        return list(self.matrix)

    def SetComponents(self, matrix):
        self.writes.append(list(matrix))
        if not self.frozen:
            self.matrix = [float(v) for v in matrix]


def occurrence(name, title, matrix=IDENTITY, children=(), frozen=False, **reference_attrs):
    """VPMOccurrence -> VPMInstance (PLM_ExternalID, Position) -> VPMReference."""
    reference = PLMObject(V_Name=title, PLM_ExternalID=f"prd-{title}", **reference_attrs)
    instance = PLMObject(PLM_ExternalID=name)
    instance.Position = Position(matrix, frozen)
    instance.ReferenceInstanceOf = reference
    return SimpleNamespace(
        Name=name, InstanceOccurrenceOf=instance, Occurrences=Coll(list(children)), reference=reference
    )


class DeletingSelection(Selection):
    """Editor selection whose Delete removes the selected occurrences from
    whichever parent holds them (like Delete in the tree)."""

    def __init__(self, root, effective=True):
        super().__init__()
        self.root = root
        self.effective = effective
        self.deleted: list[str] = []

    def Delete(self):
        for item in list(self.items):
            self.deleted.append(item.Name)
            if self.effective:
                self._remove(self.root, item)
        self.items = []

    def _remove(self, parent, item):
        if item in parent.Occurrences.items:
            parent.Occurrences.items.remove(item)
            return
        for child in parent.Occurrences.items:
            self._remove(child, item)


def product_3dx(children, connections=None, delete_effective=True):
    app = App3DX()
    root_reference = PLMObject(V_Name="Rig", PLM_ExternalID="prd-Rig", owner="jane.doe", current="IN_WORK")
    if connections is not None:
        root_reference.GetItem = lambda kind: connections[kind]
    root = SimpleNamespace(
        Name="Rig",
        ReferenceRootOccurrenceOf=lambda: root_reference,
        Occurrences=Coll(list(children)),
    )
    editor = app.open_editor(root, "Rig A.1", {"PLMProductService": SimpleNamespace(RootOccurrence=root)})
    editor.Selection = DeletingSelection(root, delete_effective)
    return app, root, editor


def tools_on(app, platform=PLATFORM_3DX) -> AssemblyTools:
    conn = CATIAConnection(platform=platform)
    conn.app = app
    conn.platform = platform
    return AssemblyTools(conn)


class V5Constraints(Coll):
    def __init__(self, effective=True):
        super().__init__()
        self.effective = effective
        self.calls: list[tuple] = []

    def _add(self, *call):
        self.calls.append(call)
        constraint = SimpleNamespace(
            Name=f"Constraint.{len(self.items) + 1}", Dimension=SimpleNamespace(Value=0.0), Type=call[1]
        )
        if self.effective:
            self.items.append(constraint)
        return constraint

    def AddMonoEltCst(self, kind, reference):
        return self._add("mono", kind, reference)

    def AddBiEltCst(self, kind, first, second):
        return self._add("bi", kind, first, second)


class V5Products(Coll):
    def Remove(self, key):
        self.items.remove(self.Item(key))


def v5_component(name, part_number, matrix=IDENTITY, children=()):
    return SimpleNamespace(
        Name=name, PartNumber=part_number, Position=Position(matrix), Products=V5Products(list(children))
    )


def product_v5(children, constraints=None, technological=None, known_references=None):
    constraints = constraints if constraints is not None else V5Constraints()
    requested: list[str] = []

    def create_reference(path):
        requested.append(path)
        if known_references is not None and path not in known_references:
            raise RuntimeError("reference not found")
        return f"ref:{path}"

    def technological_object(name):
        if not technological or name not in technological:
            raise RuntimeError(f"no technological object {name}")
        return technological[name]

    product = SimpleNamespace(
        Name="Rig",
        PartNumber="Rig",
        Products=V5Products(list(children)),
        Connections=lambda kind: constraints,
        CreateReferenceFromName=create_reference,
        GetTechnologicalObject=technological_object,
        Update=lambda: None,
        requested=requested,
    )
    app = SimpleNamespace(
        Caption="CATIA V5",
        SystemService=SystemService(),
        ActiveDocument=SimpleNamespace(Product=product, Selection=Selection()),
        ActiveWindow=SimpleNamespace(ActiveViewer=SimpleNamespace(Reframe=lambda: None)),
    )
    return app, product, constraints


# ── Pure position math ──


def test_combine_positions_rotates_then_translates_the_child():
    parent = [*ROT_Z90, 100, 0, 0]
    child = [1, 0, 0, 0, 1, 0, 0, 0, 1, 10, 0, 0]
    combined = combine_positions(parent, child)
    assert combined[0:3] == [0, 1, 0]  # child X axis now points along +Y
    assert combined[9:] == [100, 10, 0]  # child origin (10,0,0) rotated to (0,10,0), then shifted
    assert transform_point(parent, [0, 5, 0]) == [95, 0, 0]
    assert combine_positions(IDENTITY, child) == child


@pytest.mark.parametrize(
    "matrix, reason",
    [
        ([1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0], "12 numbers"),
        ([2, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0], "unit vector"),
        ([1, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0], "perpendicular"),
        ([1, 0, 0, 0, 1, 0, 0, 0, -1, 0, 0, 0], "left-handed"),
        ([1, 0, 0, 0, 1, 0, 0, 0, 1, float("nan"), 0, 0], "finite"),
        ("not a matrix", "12 numbers"),
    ],
)
def test_position_matrix_must_be_a_rigid_right_handed_frame(matrix, reason):
    with pytest.raises(InvalidArgument, match=reason):
        validate_position_matrix(matrix)


def test_box_relation_never_reads_as_a_clash_verdict():
    a = {"min": [0, 0, 0], "max": [10, 10, 10]}
    overlap = box_relation(a, {"min": [5, 5, 5], "max": [20, 20, 20]}, 0)
    assert overlap["verdict"] == "boxes_overlap" and overlap["box_overlap_extent_mm"] == [5, 5, 5]
    apart = box_relation(a, {"min": [13, 14, 0], "max": [20, 20, 10]}, 0)
    assert apart["verdict"] == "boxes_separated" and apart["box_distance_mm"] == 5.0
    assert apart["possible_interference"] is False
    near = box_relation(a, {"min": [13, 14, 0], "max": [20, 20, 10]}, 6)
    assert near["verdict"] == "boxes_within_clearance" and near["possible_interference"] is True
    touch = box_relation(a, {"min": [10, 0, 0], "max": [20, 10, 10]}, 0)
    assert touch["verdict"] == "boxes_touch"
    assert all("clash" not in relation["verdict"] for relation in (overlap, apart, near, touch))


# ── catia_list_components ──


def nested_product():
    bolt = occurrence("Bolt.1", "Bolt", [1, 0, 0, 0, 1, 0, 0, 0, 1, 10, 0, 0], revision="A.1", current="RELEASED")
    sub = occurrence("Sub.1", "Sub", [*ROT_Z90, 100, 0, 0], children=[bolt])
    plate = occurrence("Plate.1", "Plate", [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 50])
    return product_3dx([sub, plate]), (sub, bolt, plate)


def test_list_components_is_structured_with_relative_and_absolute_positions():
    (app, _root, _editor), _ = nested_product()
    result = tools_on(app).execute("catia_list_components", {"max_depth": 5})
    assert result["ok"] and result["effects"]["modified"] is False
    data = result["data"]
    assert data["total"] == 3 and data["has_more"] is False
    rows = {row["path"]: row for row in data["components"]}
    assert list(rows) == ["Sub.1", "Sub.1/Bolt.1", "Plate.1"]  # pre-order

    sub = rows["Sub.1"]
    assert sub["depth"] == 1 and sub["kind"] == "sub-assembly"
    assert sub["child_count"] == 1 and sub["children"] == ["Bolt.1"]
    assert sub["reference"] == {"title": "Sub", "name": "prd-Sub"}
    assert sub["position_absolute"] == sub["position_relative"]

    bolt = rows["Sub.1/Bolt.1"]
    assert bolt["depth"] == 2 and bolt["parent_path"] == "Sub.1" and bolt["kind"] == "part"
    assert bolt["reference"] == {"title": "Bolt", "name": "prd-Bolt", "revision": "A.1", "maturity": "RELEASED"}
    assert bolt["position_relative"]["origin_mm"] == [10, 0, 0]
    # Parent rotated 90 deg about Z and shifted 100 in X: (10,0,0) -> (100,10,0).
    assert bolt["position_absolute"]["origin_mm"] == [100, 10, 0]
    assert bolt["position_absolute"]["matrix"][0:3] == [0, 1, 0]


def test_list_components_defaults_to_one_level_and_flags_the_cut():
    (app, _root, _editor), _ = nested_product()
    data = tools_on(app).execute("catia_list_components", {})["data"]
    assert [row["instance_name"] for row in data["components"]] == ["Sub.1", "Plate.1"]
    assert data["components"][0]["depth_truncated"] is True and data["depth_truncated"] is True


def test_list_components_pages_with_limit_and_offset():
    (app, _root, _editor), _ = nested_product()
    tools = tools_on(app)
    first = tools.execute("catia_list_components", {"max_depth": 5, "limit": 2})["data"]
    assert first["returned"] == 2 and first["has_more"] is True and first["next_offset"] == 2
    rest = tools.execute("catia_list_components", {"max_depth": 5, "limit": 2, "offset": 2})["data"]
    assert [row["path"] for row in rest["components"]] == ["Plate.1"]
    assert rest["has_more"] is False and rest["next_offset"] is None
    assert rest["components"][0]["index"] == 2


def test_list_components_of_an_empty_product_is_ok_and_empty():
    app, _root, _editor = product_3dx([])
    result = tools_on(app).execute("catia_list_components", {})
    assert result["ok"] and result["data"]["components"] == [] and result["data"]["total"] == 0
    assert "No components" in result["message"]


def test_unreadable_position_is_reported_per_row_not_invented():
    broken = occurrence("Odd.1", "Odd")
    del broken.InstanceOccurrenceOf.Position
    app, _root, _editor = product_3dx([broken])
    result = tools_on(app).execute("catia_list_components", {})
    row = result["data"]["components"][0]
    assert row["position_relative"] is None and row["position_absolute"] is None
    assert row["position_error"] and result["warnings"]


# ── catia_move_component ──


def test_absolute_placement_sets_the_full_matrix_and_reads_it_back():
    (app, _root, _editor), (_sub, _bolt, plate) = nested_product()
    target = [*ROT_Z90, 5, 6, 7]
    result = tools_on(app).execute(
        "catia_move_component", {"component_name": "Plate.1", "position_matrix": target}
    )
    position = plate.InstanceOccurrenceOf.Position
    assert position.writes == [[float(v) for v in target]]
    data = result["data"]
    assert result["ok"] and result["effects"]["modified"] is True
    assert data["mode"] == "absolute" and data["verified"] is True and data["frame"] == "assembly"
    assert data["position_before"]["origin_mm"] == [0, 0, 50]
    assert data["position_after"]["matrix"] == target


def test_placement_at_the_current_position_is_a_no_change_not_a_write():
    (app, _root, _editor), (_sub, _bolt, plate) = nested_product()
    current = list(plate.InstanceOccurrenceOf.Position.matrix)
    result = tools_on(app).execute(
        "catia_move_component", {"component_name": "Plate.1", "position_matrix": current}
    )
    assert result["ok"] and result["code"] == "NO_CHANGE" and result["effects"]["modified"] is False
    assert plate.InstanceOccurrenceOf.Position.writes == []
    idle = tools_on(app).execute("catia_move_component", {"component_name": "Plate.1"})
    assert idle["code"] == "NO_CHANGE" and "no translation or rotation" in idle["message"]


def test_relative_move_is_verified_and_nested_moves_warn():
    (app, _root, _editor), (_sub, bolt, _plate) = nested_product()
    result = tools_on(app).execute(
        "catia_move_component",
        {"component_name": "Sub.1/Bolt.1", "tx": 1, "ty": 2, "allow_nested": True},
    )
    assert bolt.InstanceOccurrenceOf.Position.matrix[9:] == [11, 2, 0]
    assert result["data"]["mode"] == "relative" and result["data"]["frame"] == "parent"
    assert result["data"]["depth"] == 2 and "sub-assembly" in result["warnings"][0]


def test_nested_move_is_refused_unless_explicitly_allowed():
    (app, _root, _editor), (_sub, bolt, plate) = nested_product()
    tools = tools_on(app)
    for name in ("Bolt.1", "Sub.1/Bolt.1"):
        with pytest.raises(InvalidArgument, match="allow_nested") as info:
            tools.execute("catia_move_component", {"component_name": name, "tx": 5})
        assert info.value.modified is False and "Sub.1" in str(info.value)
    assert bolt.InstanceOccurrenceOf.Position.writes == []
    # Top-level moves need no flag.
    tools.execute("catia_move_component", {"component_name": "Plate.1", "tx": 5})
    assert plate.InstanceOccurrenceOf.Position.matrix[9] == 5


def test_v5_nested_move_needs_the_same_explicit_flag():
    bolt = v5_component("Bolt.1", "Bolt")
    app, _product, _ = product_v5([v5_component("Sub.1", "Sub", children=[bolt])])
    tools = tools_on(app, PLATFORM_V5)
    with pytest.raises(InvalidArgument, match="allow_nested"):
        tools.execute("catia_move_component", {"component_name": "Bolt.1", "tx": 5})
    assert bolt.Position.writes == []
    result = tools.execute(
        "catia_move_component", {"component_name": "Bolt.1", "tx": 5, "allow_nested": True}
    )
    assert bolt.Position.matrix[9] == 5 and result["data"]["depth"] == 2


# ── Write guard on nested writes ──


def guarded_nested_product(**sub_reference_attrs):
    """Root owned by jane.doe and In Work; Bolt.2 sits inside Sub.1, whose
    reference carries `sub_reference_attrs`."""
    bolt = occurrence("Bolt.2", "Bolt", owner="jane.doe", current="IN_WORK")
    sub = occurrence("Sub.1", "Sub", children=[bolt], **sub_reference_attrs)
    plate = occurrence("Plate.1", "Plate")
    app, _root, editor = product_3dx([sub, plate])
    return app, editor, sub, bolt


def call_through_server(app, name, arguments):
    from catia_mcp.server import CATIAMCPServer

    async def body():
        server = CATIAMCPServer(platform="3dx")
        server.connection.app = app
        server.connection.platform = PLATFORM_3DX
        try:
            return await server.call_tool(name, arguments)
        finally:
            await server.close()

    return asyncio.run(body())


def test_write_target_names_the_sub_assembly_a_nested_write_edits():
    app, _editor, sub, _bolt = guarded_nested_product(owner="jane.doe", current="IN_WORK")
    tools = tools_on(app)
    nested = {"component_name": "Bolt.2", "tx": 5, "allow_nested": True}
    assert tools.write_target("catia_move_component", nested) is sub.reference
    assert tools.write_target("catia_remove_component", nested) is sub.reference
    # Top-level writes, refused nested calls and other tools use the active editor.
    assert tools.write_target("catia_move_component", {"component_name": "Plate.1", "tx": 5}) is None
    assert tools.write_target("catia_move_component", {"component_name": "Bolt.2", "tx": 5}) is None
    assert tools.write_target("catia_add_new_part", {}) is None
    v5_app_, _product, _ = product_v5([v5_component("Sub.1", "Sub", children=[v5_component("Bolt.2", "Bolt")])])
    assert tools_on(v5_app_, PLATFORM_V5).write_target("catia_move_component", nested) is None


def test_nested_write_with_an_unreadable_sub_assembly_reference_fails_closed():
    from catia_mcp.errors import WriteProtected

    app, _editor, sub, bolt = guarded_nested_product()
    sub.InstanceOccurrenceOf.ReferenceInstanceOf = None
    sub.InstanceOccurrenceOf.attributes["PLM_ExternalID"] = "Sub.1"
    with pytest.raises(WriteProtected, match="could not be read"):
        tools_on(app).write_target(
            "catia_move_component", {"component_name": "Sub.1/Bolt.2", "tx": 5, "allow_nested": True}
        )
    assert bolt.InstanceOccurrenceOf.Position.writes == []


@pytest.mark.parametrize(
    "sub_attrs, reason",
    [
        ({"owner": "jane.doe", "current": "RELEASED"}, "RELEASED"),
        ({"owner": "someone.else", "current": "IN_WORK"}, "someone.else"),
    ],
)
def test_nested_move_and_remove_are_write_protected_by_the_sub_assembly(monkeypatch, sub_attrs, reason):
    monkeypatch.setenv("CATIA_MCP_USER", "jane.doe")
    app, editor, sub, bolt = guarded_nested_product(**sub_attrs)
    moved = call_through_server(
        app, "catia_move_component", {"component_name": "Bolt.2", "tx": 5, "allow_nested": True}
    )
    assert moved.isError and moved.structuredContent["code"] == "WRITE_PROTECTED"
    assert reason in moved.structuredContent["message"]
    assert moved.structuredContent["effects"]["modified"] is False
    assert bolt.InstanceOccurrenceOf.Position.writes == []
    removed = call_through_server(
        app, "catia_remove_component", {"component_name": "Bolt.2", "allow_nested": True}
    )
    assert removed.isError and removed.structuredContent["code"] == "WRITE_PROTECTED"
    assert editor.Selection.deleted == [] and sub.Occurrences.Count == 1


def test_nested_write_proceeds_with_the_override_or_on_own_in_work_content(monkeypatch):
    monkeypatch.setenv("CATIA_MCP_USER", "jane.doe")
    arguments = {"component_name": "Bolt.2", "tx": 5, "allow_nested": True}
    app, _editor, _sub, bolt = guarded_nested_product(owner="jane.doe", current="RELEASED")
    overridden = call_through_server(
        app, "catia_move_component", {**arguments, "allow_protected_write": True}
    )
    assert not overridden.isError, overridden.structuredContent
    assert bolt.InstanceOccurrenceOf.Position.matrix[9] == 5

    app, _editor, _sub, bolt = guarded_nested_product(owner="jane.doe", current="IN_WORK")
    own = call_through_server(app, "catia_move_component", arguments)
    assert not own.isError, own.structuredContent
    assert bolt.InstanceOccurrenceOf.Position.matrix[9] == 5
    assert any("sub-assembly" in warning for warning in own.structuredContent["warnings"])

    # A top-level move is still guarded by the root in front, which is fine here.
    top = call_through_server(app, "catia_move_component", {"component_name": "Plate.1", "tx": 5})
    assert not top.isError, top.structuredContent


# ── catia_insert_existing_component ──


def source_object(_entity=None):
    return SimpleNamespace(ReferenceRootOccurrenceOf=lambda: SimpleNamespace(RepInstances=Coll()))


def insert_rig(entities, *, search=None, pastes_add=True):
    """Target assembly in front, a database holding `entities`, and a paste
    that adds one component (or nothing)."""
    app, root, editor = product_3dx([])
    editor.Selection = Selection()
    pastes: list[int] = []

    def on_paste(_selected, _clipboard):
        pastes.append(1)
        if pastes_add:
            root.Occurrences.append(occurrence("Bracket.1", "Bracket"))

    editor.Selection.on_paste = on_paste
    app.session_services["Search"] = search or SearchService(entities)
    opener = OpenService(app, source_object)
    app.session_services["PLMOpenService"] = opener
    return app, root, editor, opener, pastes


def bracket(**attrs):
    return PLMObject(V_Name="Bracket", PLM_ExternalID="prd-1", **attrs)


def test_insert_existing_closes_only_the_source_window_it_opened():
    app, _root, editor, opener, pastes = insert_rig([bracket(revision="A.1")])
    app.DisplayFileAlerts = True
    alerts_at_close: list[bool] = []
    open_new = opener._out_PLMOpen

    def open_and_watch_close(entity):
        source_editor = open_new(entity)
        window = app.ActiveWindow
        close = window.Close
        window.Close = lambda: (alerts_at_close.append(app.DisplayFileAlerts), close())
        return source_editor

    opener._out_PLMOpen = open_and_watch_close
    result = tools_on(app).execute("catia_insert_existing_component", {"title": "Bracket"})
    assert result["ok"] and "0 -> 1 children" in result["message"] and pastes == [1]
    # Closed with the file alerts off (no prompt can block), restored after.
    assert alerts_at_close == [False] and app.DisplayFileAlerts is True
    assert result["data"]["source_editor_closed"] is True
    assert result["data"]["source_was_already_open"] is False and result["warnings"] == []
    assert app.Windows.Item(2).closed is True and app.Windows.Item(1).closed is False
    assert app.ActiveEditor is editor


def test_insert_existing_does_not_close_target_when_open_yields_no_new_editor():
    app, root, _editor, opener, pastes = insert_rig([bracket(revision="A.1")])
    opener._out_PLMOpen = lambda entity: app.ActiveEditor  # no window opened
    with pytest.raises(CATIAToolError) as info:
        tools_on(app).execute("catia_insert_existing_component", {"title": "Bracket"})
    assert info.value.code == "NO_EFFECT" and info.value.modified is False
    assert "no window was closed" in str(info.value)
    assert app.Windows.Count == 1 and app.Windows.Item(1).closed is False
    assert pastes == [] and root.Occurrences.Count == 0


def test_insert_existing_leaves_already_open_source_editor_open():
    app, _root, editor, opener, _pastes = insert_rig([bracket(revision="A.1")])
    source_editor = app.open_editor(source_object(), "Bracket A.1")  # open, maybe with unsaved work
    app.Windows.Item(1).Activate()

    def activate_existing(_entity):
        app.Windows.Item(2).Activate()
        return source_editor

    opener._out_PLMOpen = activate_existing
    result = tools_on(app).execute("catia_insert_existing_component", {"title": "Bracket"})
    assert result["ok"] and "0 -> 1 children" in result["message"]
    assert app.Windows.Item(2).closed is False and app.Windows.Item(1).closed is False
    assert result["data"]["source_editor_closed"] is False
    assert result["data"]["source_was_already_open"] is True
    assert any("already open" in warning for warning in result["warnings"])
    assert app.ActiveEditor is editor


def test_insert_existing_failure_states_what_happened_to_the_source_editor():
    app, _root, _editor, _opener, pastes = insert_rig([bracket(revision="A.1")], pastes_add=False)
    with pytest.raises(CATIAToolError) as info:
        tools_on(app).execute("catia_insert_existing_component", {"title": "Bracket"})
    error = info.value
    assert error.code == "NO_EFFECT" and error.modified is None and pastes == [1]
    assert "source editor this call opened was closed" in str(error)
    assert error.data["source_editor_closed"] is True and error.data["children_after"] == 0
    assert app.Windows.Item(1).closed is False and app.Windows.Item(2).closed is True


def test_the_active_product_cannot_be_inserted_into_itself():
    app, root, _editor, opener, pastes = insert_rig(
        [PLMObject(V_Name="Rig", PLM_ExternalID="prd-Rig", revision="A.1")]
    )
    root.ReferenceRootOccurrenceOf().attributes["revision"] = "A.1"
    with pytest.raises(InvalidArgument, match="active product itself"):
        tools_on(app).execute("catia_insert_existing_component", {"plm_external_id": "prd-Rig"})
    assert opener.opened == [] and pastes == [] and app.Windows.Item(1).closed is False


def test_insert_existing_never_inserts_another_revision():
    app, root, _editor, opener, pastes = insert_rig([bracket(revision="B.1")])
    with pytest.raises(ObjectNotFound, match="B.1"):
        tools_on(app).execute(
            "catia_insert_existing_component", {"plm_external_id": "prd-1", "revision": "A.1"}
        )
    assert opener.opened == [] and pastes == [] and root.Occurrences.Count == 0
    result = tools_on(app).execute(
        "catia_insert_existing_component", {"plm_external_id": "prd-1", "revision": "B.1"}
    )
    assert result["data"]["revision_verified"] is True and result["data"]["source"]["revision"] == "B.1"


class PhysicalIdSearch(SearchService):
    """Session search that really filters by physical id: it answers only
    for `known_id`."""

    def __init__(self, results, known_id):
        super().__init__(results)
        self.all_results = list(results)
        self.known_id = known_id

    def Search(self):
        super().Search()
        hit = self.criteria[-1] == ("physicalid", self.known_id)
        self.DatabaseSearch.Results = Coll(self.all_results if hit else [])


PID = "0123456789ABCDEF0123456789ABCDEF"


def test_insert_existing_refuses_an_unverified_identity_unless_allowed():
    unreadable = [bracket()]  # neither physical id nor revision can be read back
    app, root, _editor, opener, pastes = insert_rig(unreadable, search=PhysicalIdSearch(unreadable, PID))
    with pytest.raises(UnsupportedCapability, match="allow_unverified") as info:
        tools_on(app).execute("catia_insert_existing_component", {"physical_id": PID})
    assert info.value.modified is False and info.value.data["source"]["name"] == "prd-1"
    assert opener.opened == [] and pastes == [] and root.Occurrences.Count == 0

    result = tools_on(app).execute(
        "catia_insert_existing_component", {"physical_id": PID, "allow_unverified": True}
    )
    assert result["ok"] and root.Occurrences.Count == 1
    assert result["data"]["physical_id_verified"] is False
    assert any("physical id cannot be read back" in warning for warning in result["warnings"])

    app, root, _editor, opener, pastes = insert_rig(unreadable)
    with pytest.raises(UnsupportedCapability, match="revision cannot be read back"):
        tools_on(app).execute(
            "catia_insert_existing_component", {"plm_external_id": "prd-1", "revision": "A.1"}
        )
    assert opener.opened == [] and pastes == []


def test_insert_existing_refuses_a_physical_id_search_that_does_not_filter():
    # The plain fake search ignores the criterion and returns its one object
    # for any id (stale criteria / criterion not understood).
    app, root, _editor, opener, pastes = insert_rig([bracket()])
    with pytest.raises(UnsupportedCapability, match="does not filter by physical id"):
        tools_on(app).execute(
            "catia_insert_existing_component", {"physical_id": PID, "allow_unverified": True}
        )
    assert opener.opened == [] and pastes == [] and root.Occurrences.Count == 0


def test_a_position_catia_does_not_apply_is_a_typed_no_effect():
    frozen = occurrence("Fixed.1", "Fixed", frozen=True)
    app, _root, _editor = product_3dx([frozen])
    with pytest.raises(CATIAToolError) as info:
        tools_on(app).execute("catia_move_component", {"component_name": "Fixed.1", "tx": 10})
    assert info.value.code == "NO_EFFECT" and info.value.modified is False
    assert "did not change" in str(info.value)


def test_move_arguments_are_validated_before_catia_is_touched():
    (app, _root, _editor), (_sub, _bolt, plate) = nested_product()
    tools = tools_on(app)
    with pytest.raises(InvalidArgument, match="cannot be combined"):
        tools.execute(
            "catia_move_component", {"component_name": "Plate.1", "position_matrix": IDENTITY, "tx": 1}
        )
    with pytest.raises(InvalidArgument, match="unit vector"):
        tools.execute(
            "catia_move_component",
            {"component_name": "Plate.1", "position_matrix": [3, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0]},
        )
    with pytest.raises(ObjectNotFound, match="Top-level components: Sub.1, Plate.1"):
        tools.execute("catia_move_component", {"component_name": "Nope.9", "tx": 1})
    assert plate.InstanceOccurrenceOf.Position.writes == []


def test_duplicate_instance_names_need_a_path():
    twin_a = occurrence("Bolt.1", "Bolt")
    twin_b = occurrence("Bolt.1", "Bolt")
    app, _root, _editor = product_3dx(
        [occurrence("Sub.1", "SubA", children=[twin_a]), occurrence("Sub.2", "SubB", children=[twin_b])]
    )
    tools = tools_on(app)
    with pytest.raises(AmbiguousTarget, match="path"):
        tools.execute("catia_move_component", {"component_name": "Bolt.1", "tz": 1})
    assert twin_a.InstanceOccurrenceOf.Position.writes == twin_b.InstanceOccurrenceOf.Position.writes == []


# ── catia_remove_component ──


def test_remove_component_deletes_the_occurrence_and_verifies_the_count():
    (app, root, editor), _ = nested_product()
    result = tools_on(app).execute("catia_remove_component", {"component_name": "Plate.1"})
    assert editor.Selection.deleted == ["Plate.1"]
    assert [c.Name for c in root.Occurrences.items] == ["Sub.1"]
    assert result["ok"] and result["effects"]["modified"] is True
    assert result["data"]["children_before"] == 2 and result["data"]["children_after"] == 1
    assert result["data"]["remaining"] == ["Sub.1"] and result["data"]["saved"] is False


def test_nested_removal_is_refused_unless_explicitly_allowed():
    (app, _root, editor), (sub, _bolt, _plate) = nested_product()
    tools = tools_on(app)
    with pytest.raises(InvalidArgument, match="allow_nested"):
        tools.execute("catia_remove_component", {"component_name": "Bolt.1"})
    assert editor.Selection.deleted == [] and sub.Occurrences.Count == 1
    result = tools.execute("catia_remove_component", {"component_name": "Bolt.1", "allow_nested": True})
    assert sub.Occurrences.Count == 0 and result["data"]["depth"] == 2 and result["warnings"]


def test_a_delete_that_removes_nothing_is_a_typed_no_effect():
    bolt = occurrence("Bolt.1", "Bolt")
    app, root, _editor = product_3dx([bolt], delete_effective=False)
    with pytest.raises(CATIAToolError) as info:
        tools_on(app).execute("catia_remove_component", {"component_name": "Bolt.1"})
    # A pending CATIA dialog could still apply the delete: the state is unknown.
    assert info.value.code == "NO_EFFECT" and info.value.modified is None
    assert root.Occurrences.Count == 1


def test_v5_remove_component_uses_products_remove():
    app, product, _ = product_v5([v5_component("Bolt.1", "Bolt"), v5_component("Nut.1", "Nut")])
    result = tools_on(app, PLATFORM_V5).execute("catia_remove_component", {"component_name": "Bolt.1"})
    assert [c.Name for c in product.Products.items] == ["Nut.1"]
    assert result["data"]["removed"] == "Bolt.1" and result["data"]["children_after"] == 1


# ── Constraints: truthful schemas, typed 3DEXPERIENCE refusal ──

CONSTRAINT_CALLS = [
    ("catia_fix_constraint", {"component_name": "A.1"}),
    ("catia_coincidence_constraint", {"component1": "A.1", "component2": "B.1", "element1": "e", "element2": "f"}),
    (
        "catia_offset_constraint",
        {"component1": "A.1", "component2": "B.1", "element1": "e", "element2": "f", "offset": 5},
    ),
    (
        "catia_angle_constraint",
        {"component1": "A.1", "component2": "B.1", "element1": "e", "element2": "f", "angle": 30},
    ),
]


@pytest.mark.parametrize("tool, arguments", CONSTRAINT_CALLS)
def test_v5_constraint_tools_are_typed_unsupported_on_3dexperience(tool, arguments):
    app = App3DX()  # no editor at all: the refusal comes before any COM call
    with pytest.raises(UnsupportedCapability) as info:
        tools_on(app).execute(tool, arguments)
    assert info.value.modified is False
    assert "catia_list_constraints" in str(info.value) and "catia_move_component" in str(info.value)
    assert app.SystemService.calls == []


def test_v5_only_file_insert_points_to_the_database_tool_on_3dexperience():
    with pytest.raises(UnsupportedCapability, match="catia_insert_existing_component") as info:
        tools_on(App3DX()).execute("catia_add_component", {"file_path": "C:/x.CATPart"})
    assert info.value.modified is False


def test_constraint_schemas_require_every_reference_they_advertise():
    definitions = {d["name"]: d for d in tools_on(App3DX()).get_tool_definitions()}
    for name in ("catia_coincidence_constraint", "catia_offset_constraint", "catia_angle_constraint"):
        schema = definitions[name]["inputSchema"]
        assert {"component1", "component2", "element1", "element2"} <= set(schema["required"])
    assert set(definitions["catia_fix_constraint"]["inputSchema"]["properties"]) == {"component_name"}


def test_v5_coincidence_consumes_both_geometry_references():
    app, product, constraints = product_v5([v5_component("A.1", "A"), v5_component("B.1", "B")])
    result = tools_on(app, PLATFORM_V5).execute(
        "catia_coincidence_constraint",
        {"component1": "A.1", "component2": "B.1", "element1": "Axis_A", "element2": "Rig/B.1/!Axis_B"},
    )
    assert product.requested == ["Rig/A.1/!Axis_A", "Rig/B.1/!Axis_B"]
    assert constraints.calls == [("bi", CST_ON, "ref:Rig/A.1/!Axis_A", "ref:Rig/B.1/!Axis_B")]
    assert result["data"]["elements"] == ["Axis_A", "Rig/B.1/!Axis_B"]
    assert result["data"]["constraints_after"] == 1 and result["effects"]["modified"] is True


def test_v5_fix_offset_and_angle_use_the_documented_constraint_types():
    app, product, constraints = product_v5([v5_component("A.1", "A"), v5_component("B.1", "B")])
    tools = tools_on(app, PLATFORM_V5)
    tools.execute("catia_fix_constraint", {"component_name": "A.1"})
    offset = tools.execute(*CONSTRAINT_CALLS[2])
    angle = tools.execute(*CONSTRAINT_CALLS[3])
    assert [(call[0], call[1]) for call in constraints.calls] == [
        ("mono", CST_REFERENCE),
        ("bi", CST_DISTANCE),
        ("bi", CST_ANGLE),
    ]
    assert product.requested[0] == "Rig/A.1/!Rig/A.1/"
    assert offset["data"]["value_mm"] == 5 and angle["data"]["value_deg"] == 30
    assert constraints.items[2].Dimension.Value == 30


def test_v5_constraint_on_an_unknown_reference_adds_nothing():
    app, _product, constraints = product_v5(
        [v5_component("A.1", "A"), v5_component("B.1", "B")], known_references={"Rig/A.1/!Good"}
    )
    tools = tools_on(app, PLATFORM_V5)
    with pytest.raises(ObjectNotFound, match="Publish the element") as info:
        tools.execute(
            "catia_coincidence_constraint",
            {"component1": "A.1", "component2": "B.1", "element1": "Good", "element2": "Missing"},
        )
    assert info.value.modified is False and constraints.calls == []
    with pytest.raises(ObjectNotFound, match="No top-level component named 'Z.9'"):
        tools.execute("catia_fix_constraint", {"component_name": "Z.9"})


def test_v5_constraint_that_adds_nothing_is_not_reported_as_success():
    app, _product, _constraints = product_v5(
        [v5_component("A.1", "A")], constraints=V5Constraints(effective=False)
    )
    with pytest.raises(CATIAToolError) as info:
        tools_on(app, PLATFORM_V5).execute("catia_fix_constraint", {"component_name": "A.1"})
    assert info.value.code == "NO_EFFECT"


# ── Engineering connections (read) ──


def test_engineering_connections_report_only_what_catia_answers():
    rich = SimpleNamespace(
        Name="Rigid.1",
        Type=4,
        AssemblyConstraints=Coll([SimpleNamespace(Name="Coincidence.1", Type=2, Mode=0)]),
    )
    bare = SimpleNamespace(Name="Revolute.2")
    app, _root, _editor = product_3dx([], connections={"CATEngConnections": Coll([rich, bare])})
    result = tools_on(app).execute("catia_list_constraints", {})
    data = result["data"]
    assert data["kind"] == "engineering_connections" and data["count"] == 2
    assert data["connections"][0] == {
        "index": 1,
        "name": "Rigid.1",
        "type": 4,
        "constraints": [{"name": "Coincidence.1", "type": 2, "mode": 0}],
    }
    assert data["connections"][1] == {"index": 2, "name": "Revolute.2"}
    assert set(data["fields_unavailable"]) == {"type", "status", "fixed", "constraints"}
    assert result["effects"]["modified"] is False and result["warnings"]


def test_unreachable_engineering_connections_are_typed_unsupported():
    app, _root, _editor = product_3dx([])  # root reference has no GetItem
    with pytest.raises(UnsupportedCapability, match="CATEngConnections"):
        tools_on(app).execute("catia_list_constraints", {})


def test_v5_constraints_are_listed_structured():
    constraints = V5Constraints()
    constraints.items.append(SimpleNamespace(Name="Fix.1", Type=0, Status=0))
    app, _product, _ = product_v5([], constraints=constraints)
    data = tools_on(app, PLATFORM_V5).execute("catia_list_constraints", {})["data"]
    assert data["constraints"] == [{"index": 1, "name": "Fix.1", "type": 0, "status": "resolved"}]


# ── catia_check_interference ──


def boxed(tools, boxes):
    """Give each component a part-frame box without a measuring session."""
    tools._part_of = lambda leaf: leaf.Name
    tools._local_box = lambda part: {**boxes[part], "truncated": False} if part in boxes else _no_box(part)
    return tools


def _no_box(part):
    raise UnsupportedCapability(f"no box for {part}")


UNIT_BOX = {"min": [0, 0, 0], "max": [10, 10, 10]}


def three_blocks():
    a = occurrence("A.1", "A")
    b = occurrence("B.1", "B", [1, 0, 0, 0, 1, 0, 0, 0, 1, 5, 0, 0])  # overlaps A
    c = occurrence("C.1", "C", [1, 0, 0, 0, 1, 0, 0, 0, 1, 100, 0, 0])  # far away
    return product_3dx([a, b, c])


def test_3dexperience_interference_is_a_labelled_bounding_box_precheck():
    app, _root, _editor = three_blocks()
    tools = boxed(tools_on(app), {"A.1": UNIT_BOX, "B.1": UNIT_BOX, "C.1": UNIT_BOX})
    result = tools.execute("catia_check_interference", {})
    data = result["data"]
    assert result["ok"] and result["code"] == "PRECHECK_ONLY" and result["effects"]["modified"] is False
    assert data["method"] == "bounding_box_precheck" and data["is_clash_result"] is False
    assert "NOT a clash result" in result["message"]
    assert any("PRE-CHECK ONLY" in warning for warning in result["warnings"])
    verdicts = {(p["a"], p["b"]): p["verdict"] for p in data["pairs"]}
    assert verdicts == {
        ("A.1", "B.1"): "boxes_overlap",
        ("A.1", "C.1"): "boxes_separated",
        ("B.1", "C.1"): "boxes_separated",
    }
    assert data["summary"]["possible_interference"] == 1 and data["scope"] == "all_pairs"
    boxes = {c["name"]: c for c in data["components"]}
    assert boxes["B.1"]["box_min_mm"] == [5, 0, 0] and boxes["B.1"]["box_max_mm"] == [15, 10, 10]
    assert not any("clash" in key for pair in data["pairs"] for key in pair)


def test_interference_between_two_named_components_uses_their_positions():
    bolt = occurrence("Bolt.1", "Bolt", [1, 0, 0, 0, 1, 0, 0, 0, 1, 10, 0, 0])
    sub = occurrence("Sub.1", "Sub", [*ROT_Z90, 100, 0, 0], children=[bolt])
    plate = occurrence("Plate.1", "Plate", [1, 0, 0, 0, 1, 0, 0, 0, 1, 95, 12, 0])
    app, _root, _editor = product_3dx([sub, plate])
    tools = boxed(tools_on(app), {"Bolt.1": UNIT_BOX, "Plate.1": UNIT_BOX})
    data = tools.execute(
        "catia_check_interference", {"component1": "Sub.1/Bolt.1", "component2": "Plate.1"}
    )["data"]
    assert data["scope"] == "pair" and len(data["pairs"]) == 1
    bolt_box = next(c for c in data["components"] if c["name"] == "Bolt.1")
    # Bolt frame: origin (100,10,0), X axis along +Y, Y axis along -X.
    assert bolt_box["box_min_mm"] == [90, 10, 0] and bolt_box["box_max_mm"] == [100, 20, 10]
    assert data["pairs"][0]["verdict"] == "boxes_overlap"


def test_clearance_reports_near_boxes_without_calling_them_interference_free():
    app, _root, _editor = three_blocks()
    tools = boxed(tools_on(app), {"A.1": UNIT_BOX, "C.1": UNIT_BOX})
    near = tools.execute(
        "catia_check_interference", {"component1": "A.1", "component2": "C.1", "clearance_mm": 95}
    )["data"]
    assert near["pairs"][0]["verdict"] == "boxes_within_clearance"
    assert near["pairs"][0]["box_distance_mm"] == 90


def test_unmeasurable_components_are_not_evaluated_and_never_passed():
    app, _root, _editor = three_blocks()
    tools = boxed(tools_on(app), {"A.1": UNIT_BOX, "B.1": UNIT_BOX})  # C.1 has no box
    result = tools.execute("catia_check_interference", {})
    pending = [p for p in result["data"]["pairs"] if p["verdict"] == "not_evaluated"]
    assert len(pending) == 2 and all(p["possible_interference"] is None for p in pending)
    assert result["data"]["summary"]["pairs_not_evaluated"] == 2
    assert any("not evaluated" in warning for warning in result["warnings"])

    nothing = boxed(tools_on(app), {})
    with pytest.raises(UnsupportedCapability, match="No interference check is possible") as info:
        nothing.execute("catia_check_interference", {})
    assert info.value.modified is False


def test_interference_arguments_are_validated():
    app, _root, _editor = three_blocks()
    tools = boxed(tools_on(app), {})
    with pytest.raises(InvalidArgument, match="component2 needs component1"):
        tools.execute("catia_check_interference", {"component2": "B.1"})
    with pytest.raises(InvalidArgument, match="same component"):
        tools.execute("catia_check_interference", {"component1": "A.1", "component2": "A.1"})
    with pytest.raises(ObjectNotFound, match="Top-level components: A.1, B.1, C.1"):
        tools.execute("catia_check_interference", {"component1": "Z.9", "component2": "A.1"})
    single, _root, _editor = product_3dx([occurrence("A.1", "A")])
    with pytest.raises(InvalidArgument, match="no pair"):
        tools_on(single).execute("catia_check_interference", {})


class Removable(Coll):
    def __init__(self, factory):
        super().__init__()
        self.factory = factory
        self.removed = 0

    def Add(self):
        item = self.factory()
        self.items.append(item)
        return item

    def Remove(self, index):
        self.items.pop(index - 1)
        self.removed += 1


def v5_clash_objects(conflicts, compute_fails=False):
    def new_clash():
        def compute():
            if compute_fails:
                raise RuntimeError("no SPA licence")

        return SimpleNamespace(Compute=compute, Conflicts=Coll(conflicts))

    clashes = Removable(new_clash)
    groups = Removable(lambda: SimpleNamespace(members=[], AddExplicit=lambda product: None))
    return {"Clashes": clashes, "Groups": groups}


def test_v5_clash_service_gives_a_real_clash_result_and_cleans_up():
    a, b = v5_component("A.1", "A"), v5_component("B.1", "B")
    conflict = SimpleNamespace(FirstProduct=a, SecondProduct=b, Type=0, Value=-2.5)
    technological = v5_clash_objects([conflict])
    app, _product, _ = product_v5([a, b], technological=technological)
    result = tools_on(app, PLATFORM_V5).execute(
        "catia_check_interference", {"component1": "A.1", "component2": "B.1"}
    )
    data = result["data"]
    assert result["code"] == "OK" and data["method"] == "v5_clash_service"
    assert data["is_clash_result"] is True and data["interference_found"] is True
    assert data["conflicts"] == [{"a": "A.1", "b": "B.1", "type": "clash", "value_mm": -2.5}]
    # The temporary analysis and both groups are gone: nothing left in the product.
    assert technological["Clashes"].Count == 0 and technological["Groups"].Count == 0
    assert result["effects"]["modified"] is False and result["warnings"] == []


def test_v5_clash_service_does_not_report_clean_when_conflict_type_is_unclassified():
    a, b = v5_component("A.1", "A"), v5_component("B.1", "B")
    conflicts = [
        SimpleNamespace(FirstProduct=a, SecondProduct=b, Type=7, Value=-1.0),
        SimpleNamespace(FirstProduct=a, SecondProduct=b, Value=-1.0),  # Type not readable
    ]
    technological = v5_clash_objects(conflicts)
    app, _product, _ = product_v5([a, b], technological=technological)
    result = tools_on(app, PLATFORM_V5).execute("catia_check_interference", {})
    data = result["data"]
    assert data["is_clash_result"] is True and data["interference_found"] is None
    assert data["summary"] == {"clash": 0, "contact": 0, "clearance": 0, "unclassified": 2}
    assert [row["type"] for row in data["conflicts"]] == ["unknown (7)", "unknown (None)"]
    assert [row["raw_type"] for row in data["conflicts"]] == [7, None]
    assert "2 conflict(s) of unrecognised type" in result["message"]
    assert any("could not classify" in w and "7" in w for w in result["warnings"])
    assert technological["Clashes"].Count == 0


def test_v5_clash_service_reports_a_clash_next_to_unclassified_conflicts():
    a, b = v5_component("A.1", "A"), v5_component("B.1", "B")
    conflicts = [
        SimpleNamespace(FirstProduct=a, SecondProduct=b, Type=0, Value=-1.0),
        SimpleNamespace(FirstProduct=a, SecondProduct=b, Type=9, Value=0.0),
    ]
    app, _product, _ = product_v5([a, b], technological=v5_clash_objects(conflicts))
    result = tools_on(app, PLATFORM_V5).execute("catia_check_interference", {})
    assert result["data"]["interference_found"] is True
    assert result["data"]["summary"]["unclassified"] == 1
    assert any("could not classify" in warning for warning in result["warnings"])


def test_v5_clash_service_with_only_classified_contacts_is_a_definite_no_clash():
    a, b = v5_component("A.1", "A"), v5_component("B.1", "B")
    conflicts = [SimpleNamespace(FirstProduct=a, SecondProduct=b, Type=1, Value=0.0)]
    app, _product, _ = product_v5([a, b], technological=v5_clash_objects(conflicts))
    result = tools_on(app, PLATFORM_V5).execute("catia_check_interference", {})
    assert result["data"]["interference_found"] is False and result["warnings"] == []
    assert result["data"]["summary"] == {"clash": 0, "contact": 1, "clearance": 0, "unclassified": 0}
    assert "unrecognised" not in result["message"]


def test_v5_without_a_usable_clash_service_falls_back_to_the_labelled_precheck():
    a, b = v5_component("A.1", "A"), v5_component("B.1", "B", [1, 0, 0, 0, 1, 0, 0, 0, 1, 50, 0, 0])
    app, _product, _ = product_v5([a, b], technological=v5_clash_objects([], compute_fails=True))
    tools = boxed(tools_on(app, PLATFORM_V5), {"A.1": UNIT_BOX, "B.1": UNIT_BOX})
    result = tools.execute("catia_check_interference", {})
    assert result["code"] == "PRECHECK_ONLY" and result["data"]["is_clash_result"] is False
    assert result["data"]["pairs"][0]["verdict"] == "boxes_separated"
    assert any("no SPA licence" in warning for warning in result["warnings"])


# ── Contract ──


def test_every_assembly_tool_is_annotated_closed_and_structured():
    definitions = tools_on(App3DX()).get_tool_definitions()
    names = [d["name"] for d in definitions]
    assert len(names) == len(set(names)) == 12
    assert {"catia_remove_component", "catia_check_interference"} <= set(names)
    for definition in definitions:
        assert definition["name"].startswith("catia_")
        assert definition["inputSchema"]["additionalProperties"] is False, definition["name"]
        hints = definition["annotations"]
        assert {"readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"} <= set(hints)
    hints = {d["name"]: d["annotations"] for d in definitions}
    assert hints["catia_remove_component"]["destructiveHint"] is True
    assert hints["catia_list_components"]["readOnlyHint"] is True
    assert hints["catia_list_constraints"]["readOnlyHint"] is True
    assert hints["catia_move_component"]["readOnlyHint"] is False
