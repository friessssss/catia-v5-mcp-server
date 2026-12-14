"""CATIA 3DEXPERIENCE: catia_new_part, catia_get_inertia, catia_measure_distance.

The doubles emulate SystemService.Evaluate the way CATIA runs the helpers in
catia_mcp.evaluate: the script is parsed for ``o.<Method>`` and the call is
dispatched to ``_out_<Method>`` (object out-parameter) or ``_outs_<Method>``
(scalar out-parameters) on the target.
"""

import asyncio
import json
import re
from types import SimpleNamespace

import pytest

from catia_mcp.connection import CATIAConnection
from catia_mcp.errors import UnsupportedCapability, WrongDocumentType
from catia_mcp.evaluate import call_out_values
from catia_mcp.server import CATIAMCPServer
from catia_mcp.tools.document import DocumentTools
from catia_mcp.tools.measurement import MeasurementTools


@pytest.fixture(autouse=True)
def _no_platform_env(monkeypatch):
    monkeypatch.delenv("CATIA_MCP_PLATFORM", raising=False)


# ── Doubles ──


class Coll:
    def __init__(self, items=()):
        self.items = list(items)

    @property
    def Count(self):
        return len(self.items)

    def Item(self, key):
        if isinstance(key, int):
            return self.items[key - 1]
        for item in self.items:
            if getattr(item, "Name", None) == key:
                return item
        raise KeyError(key)


class PLMObject:
    def __init__(self, **attributes):
        self.attributes = dict(attributes)
        self.refuse_set = False

    def GetAttributeValue(self, name):
        return self.attributes[name]

    def SetAttributeValue(self, name, value):
        if self.refuse_set:
            raise RuntimeError("attribute is read-only")
        self.attributes[name] = value


class SystemService:
    """Evaluate double. Fails the test if an input value is spliced into
    the script text instead of being passed as a parameter."""

    def __init__(self):
        self.calls = []

    def Evaluate(self, code, language, function, params):
        target, *args = params
        method = re.search(r"o\.(\w+)", code).group(1)
        for value in args:
            if isinstance(value, str):
                assert value not in code, "input value spliced into the script"
        self.calls.append((function, method, args))
        if function == "catia_mcp_obj":
            return getattr(target, f"_out_{method}")(*args)
        if function == "catia_mcp_vals":
            return getattr(target, f"_outs_{method}")(*args)
        raise AssertionError(function)


def make_part(name="Shape1", title="Shape1"):
    body = SimpleNamespace(Name="PartBody", Shapes=Coll())
    part = SimpleNamespace(
        Name=name,
        ShapeFactory=SimpleNamespace(),
        MainBody=body,
        Bodies=Coll([body]),
        InWorkObject=None,
        Parent=PLMObject(V_Name=title),
        OriginElements=SimpleNamespace(PlaneXY="plane-xy", PlaneYZ="plane-yz", PlaneZX="plane-zx"),
        HybridBodies=Coll(),
        CreateReferenceFromObject=lambda obj: ("ref", obj),
    )
    return part


class Selection:
    def __init__(self, named=None):
        self.named = named or {}
        self.items = []

    def Clear(self):
        self.items = []

    def Search(self, query):
        name = re.match(r"Name=(.+),all", query).group(1)
        if name in self.named:
            self.items = [SimpleNamespace(Value=self.named[name])]

    @property
    def Count(self):
        return len(self.items)

    def Item(self, index):
        return self.items[index - 1]


class Editor:
    def __init__(self, active_object, services=None, named=None):
        self.ActiveObject = active_object
        self.Selection = Selection(named)
        self.services = services or {}

    def GetService(self, name):
        if name not in self.services:
            raise RuntimeError(f"no service {name}")
        return self.services[name]


class App3DX:
    Caption = "CATIA"

    def __init__(self, editor=None):
        self.SystemService = SystemService()
        self.Editors = Coll([editor] if editor else [])
        self.ActiveEditor = editor
        self.ActiveWindow = SimpleNamespace()
        self.DisplayFileAlerts = True
        self.session_services = {}

    def GetSessionService(self, name):
        if name not in self.session_services:
            raise RuntimeError(f"no session service {name}")
        return self.session_services[name]

    def open_editor(self, obj, services=None):
        editor = Editor(obj, services)
        self.Editors.items.append(editor)
        self.ActiveEditor = editor
        return editor


class NewService:
    """PLMNewService double. mode: 'ok', 'refuse', 'lose_out' (creates the
    editor but the out-parameter cannot be read), 'drawing'."""

    def __init__(self, app, mode="ok"):
        self.app = app
        self.mode = mode
        self.created = []
        self.alerts_during_call = None

    def _out_PLMCreate(self, plm_type):
        self.alerts_during_call = self.app.DisplayFileAlerts
        if self.mode == "refuse":
            raise RuntimeError("(Source: CATIAPLMNewService, Description: Operation not authorized)")
        self.created.append(plm_type)
        if self.mode == "drawing":
            return self.app.open_editor(SimpleNamespace(Sheets=Coll()))
        editor = self.app.open_editor(make_part("Shape2", title="3D Shape00012345"))
        if self.mode == "lose_out":
            raise RuntimeError("Type mismatch")
        return editor


def connected(app):
    conn = CATIAConnection()
    conn.app = app
    conn._attached()
    conn.ensure_connected = lambda: None
    assert conn.is_3dx
    return conn


def new_part_rig(mode="ok", with_open_part=True):
    existing = make_part("Shape1", title="My existing shape")
    app = App3DX(Editor(existing) if with_open_part else None)
    service = NewService(app, mode)
    app.session_services["PLMNewService"] = service
    return app, service, existing


# ── catia_new_part ──


def test_new_part_creates_a_3d_shape_through_plm_create():
    app, service, existing = new_part_rig()
    tools = DocumentTools(connected(app))
    out = tools.execute("catia_new_part", {})
    assert service.created == ["3DShape"]
    assert app.SystemService.calls == [("catia_mcp_obj", "PLMCreate", ["3DShape"])]
    assert "Created new 3D Shape '3D Shape00012345'" in out
    assert "not saved" in out
    assert service.alerts_during_call is False
    assert app.DisplayFileAlerts is True  # restored
    assert existing.Parent.attributes["V_Name"] == "My existing shape"


def test_new_part_applies_the_title_to_the_new_shape_only():
    app, _service, existing = new_part_rig()
    out = DocumentTools(connected(app)).execute("catia_new_part", {"name": "Bracket"})
    new_part = app.ActiveEditor.ActiveObject
    assert new_part.Parent.attributes["V_Name"] == "Bracket"
    assert existing.Parent.attributes["V_Name"] == "My existing shape"
    assert "'Bracket'" in out and "not applied" not in out


def test_title_that_cannot_be_set_is_reported_not_fatal(monkeypatch):
    app, _service, _ = new_part_rig()

    def open_locked(obj, services=None):
        obj.Parent.refuse_set = True
        return App3DX.open_editor(app, obj, services)

    monkeypatch.setattr(app, "open_editor", open_locked)
    out = DocumentTools(connected(app)).execute("catia_new_part", {"name": "Bracket"})
    assert "could not be applied" in out
    assert "Created new 3D Shape '3D Shape00012345'" in out


def test_refused_creation_is_typed_and_unmodified():
    app, _service, _ = new_part_rig(mode="refuse")
    with pytest.raises(UnsupportedCapability, match="Operation not authorized") as error:
        DocumentTools(connected(app)).execute("catia_new_part", {})
    assert error.value.modified is False
    assert app.DisplayFileAlerts is True


def test_lost_out_parameter_creates_but_leaves_every_title_alone():
    app, _service, existing = new_part_rig(mode="lose_out")
    out = DocumentTools(connected(app)).execute("catia_new_part", {"name": "Bracket"})
    assert "Created new 3D Shape '3D Shape00012345'" in out
    assert "was not applied" in out
    assert app.ActiveEditor.ActiveObject.Parent.attributes["V_Name"] == "3D Shape00012345"
    assert existing.Parent.attributes["V_Name"] == "My existing shape"


def test_returned_editor_without_a_part_never_touches_the_open_shape():
    """Review: PLMCreate returns a new editor that shows no Part while the
    focus stays on a shape that was already open."""
    app, service, existing = new_part_rig()

    def open_root_without_focus(plm_type):
        service.created.append(plm_type)
        editor = Editor(SimpleNamespace(Name="root"))
        app.Editors.items.append(editor)  # count grows, focus unchanged
        return editor

    service._out_PLMCreate = open_root_without_focus
    with pytest.raises(UnsupportedCapability, match="shows no Part") as error:
        DocumentTools(connected(app)).execute("catia_new_part", {"name": "Bracket"})
    assert error.value.modified is True
    assert existing.Parent.attributes["V_Name"] == "My existing shape"


def test_no_editor_and_no_new_editor_is_not_reported_as_created():
    """Review: an empty out-parameter with an unchanged count must not name
    the shape that was already open as the new one."""
    app, service, existing = new_part_rig()
    service._out_PLMCreate = lambda plm_type: None
    with pytest.raises(UnsupportedCapability, match="Could not confirm") as error:
        DocumentTools(connected(app)).execute("catia_new_part", {"name": "Bracket"})
    assert error.value.modified is None
    assert existing.Parent.attributes["V_Name"] == "My existing shape"


def test_unrecognised_failure_with_unchanged_count_is_unknown_not_unmodified():
    app, service, _ = new_part_rig()

    def type_mismatch(plm_type):
        raise RuntimeError("Type mismatch")

    service._out_PLMCreate = type_mismatch
    with pytest.raises(UnsupportedCapability, match="Could not confirm") as error:
        DocumentTools(connected(app)).execute("catia_new_part", {})
    assert error.value.modified is None


def test_refusal_with_unreadable_count_is_unknown():
    app, _service, _ = new_part_rig(mode="refuse")
    del app.Editors  # and there is no Windows collection either
    with pytest.raises(UnsupportedCapability) as error:
        DocumentTools(connected(app)).execute("catia_new_part", {})
    assert error.value.modified is None


def test_counts_from_different_collections_are_not_compared(monkeypatch):
    """Review: Editors before and Windows after must not read as growth."""
    app, _service, existing = new_part_rig(mode="lose_out")

    class Flaky:
        reads = 0

        @property
        def Count(self):
            Flaky.reads += 1
            if Flaky.reads > 1:
                raise RuntimeError("call rejected")
            return 1

    app.Editors = Flaky()
    app.Windows = Coll(["w1", "w2", "w3"])
    with pytest.raises(UnsupportedCapability, match="Could not confirm") as error:
        DocumentTools(connected(app)).execute("catia_new_part", {"name": "Bracket"})
    assert error.value.modified is None
    assert existing.Parent.attributes["V_Name"] == "My existing shape"


def test_new_object_without_a_part_is_reported_as_modified():
    app, _service, _ = new_part_rig(mode="drawing")
    with pytest.raises(UnsupportedCapability, match="shows no Part") as error:
        DocumentTools(connected(app)).execute("catia_new_part", {})
    assert error.value.modified is True


def test_missing_plm_new_service_is_unsupported():
    app = App3DX(None)
    with pytest.raises(UnsupportedCapability, match="PLMNewService") as error:
        DocumentTools(connected(app)).execute("catia_new_part", {})
    assert error.value.modified is False


def test_v5_new_part_is_unchanged():
    added = []

    def add(kind):
        added.append(kind)
        return SimpleNamespace(Part=SimpleNamespace(Name="Part1"))

    app = SimpleNamespace(
        Caption="CATIA V5",
        Documents=SimpleNamespace(Add=add),
        ActiveWindow=SimpleNamespace(),
        SystemService=SimpleNamespace(Evaluate=lambda *a: pytest.fail("Evaluate on V5")),
    )
    conn = CATIAConnection()
    conn.app = app
    conn._attached()
    conn.ensure_connected = lambda: None
    assert DocumentTools(conn).execute("catia_new_part", {}) == "Created new Part document: 'Part1'"
    assert added == ["Part"]


def test_new_part_schema_is_unchanged():
    definition = next(
        d for d in DocumentTools(CATIAConnection()).get_tool_definitions()
        if d["name"] == "catia_new_part"
    )
    assert definition["inputSchema"] == {
        "type": "object",
        "properties": {"name": {"type": "string", "description": "Optional name for the part"}},
    }


# ── Measurement doubles ──


class VolumeMeasurable:
    def GetVolume(self):
        return 2.4e-4  # m3: a 100 x 60 x 40 mm block

    def GetArea(self):
        return 0.0248  # m2

    def GetCOfG(self, *args):  # out-parameters: only reachable through Evaluate
        raise TypeError("out-parameters")

    def _outs_GetCOfG(self):
        return (0.0, 0.0, 20.0)  # mm


class BetweenMeasurable:
    def __init__(self, log):
        self.log = log

    def DistanceMinTo(self, *args):
        raise TypeError("out-parameters")

    def _outs_DistanceMinTo(self, other, axis):
        self.log.append((other, list(axis)))
        return (50.0, 0.0, 0.0, 0.0, 50.0, 0.0, 0.0)


class MeasurableService:
    def __init__(self, between=None, volume=None):
        self.requests = []
        self.between = between
        self.volume = volume or VolumeMeasurable()

    def GetMeasurable(self, target, code):
        self.requests.append((target, code))
        return {11: self.volume, 1: self.between}.get(code)


def measure_rig(named=None):
    part = make_part()
    log = []
    service = MeasurableService(between=BetweenMeasurable(log))
    editor = Editor(part, {"MeasurableService": service}, named=named)
    app = App3DX(editor)
    return MeasurementTools(connected(app)), part, service, log, app


# ── catia_get_inertia ──


def test_inertia_converts_volume_and_area_and_reads_cog_in_mm():
    tools, _part, service, _, app = measure_rig()
    result = json.loads(tools.execute("catia_get_inertia", {"density": 7850}))
    assert result["volume_mm3"] == 240000.0
    assert result["volume_cm3"] == 240.0
    assert result["area_mm2"] == 24800.0
    assert result["area_cm2"] == 248.0
    assert result["mass_g"] == pytest.approx(1884.0)
    assert result["center_of_gravity_mm"] == {"x": 0.0, "y": 0.0, "z": 20.0}
    assert result["mass_kg"] == pytest.approx(1.884)
    assert "unavailable" in result["inertia_matrix_kg_m2"]
    assert "R428" in result["units_note"]
    assert [code for _, code in service.requests] == [11]
    assert ("catia_mcp_vals", "GetCOfG", []) in app.SystemService.calls


def test_inertia_without_measurable_service_is_wrong_document_type():
    part = make_part()
    tools = MeasurementTools(connected(App3DX(Editor(part))))
    with pytest.raises(WrongDocumentType, match="MeasurableService") as error:
        tools.execute("catia_get_inertia", {})
    assert error.value.modified is False


def test_measurable_without_the_expected_member_is_refused():
    tools, _part, service, _, _ = measure_rig()
    service.volume = SimpleNamespace(Name="not a volume measurable")
    with pytest.raises(UnsupportedCapability, match="GetVolume"):
        tools.execute("catia_get_inertia", {})


# ── catia_measure_distance ──


def test_distance_between_named_elements_is_mm_with_closest_points():
    tools, _part, service, log, _ = measure_rig(named={"Point.1": "p1", "Point.2": "p2"})
    out = tools.execute("catia_measure_distance", {"element1": "Point.1", "element2": "Point.2"})
    assert "Minimum distance between 'Point.1' and 'Point.2': 50.0000 mm" in out
    assert "closest points (0, 0, 0) and (50, 0, 0) mm" in out
    assert service.requests == [(("ref", "p1"), 1)]
    assert log == [(("ref", "p2"), [0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1])]


def test_distance_falls_back_to_origin_planes_and_geometrical_sets():
    tools, _part, _service, log, _ = measure_rig(named={"Point.1": "p1"})
    tools.execute("catia_measure_distance", {"element1": "Point.1", "element2": "xy"})
    assert log[0][0] == ("ref", "plane-xy")


@pytest.mark.parametrize("name", ["Face.1", "Edge.3", "Vertex.2"])
def test_indexed_topology_is_refused_before_measuring(name):
    tools, _part, service, _, _ = measure_rig(named={"Point.1": "p1"})
    with pytest.raises(UnsupportedCapability, match="indexed topology") as error:
        tools.execute("catia_measure_distance", {"element1": "Point.1", "element2": name})
    assert error.value.modified is False
    assert service.requests == []


def test_v5_measurement_never_touches_the_editor(monkeypatch):
    from catia_mcp.tools import measurement

    measurable = SimpleNamespace(GetMinimumDistance=lambda ref: 35.0)
    spa = SimpleNamespace(GetMeasurable=lambda ref: measurable)
    conn = CATIAConnection()
    conn.app = SimpleNamespace(Caption="CATIA V5", ActiveDocument=SimpleNamespace(Part="p"))
    conn._attached()
    conn.ensure_connected = lambda: None
    tools = MeasurementTools(conn)
    monkeypatch.setattr(tools, "_spa_workbench", lambda: spa)
    monkeypatch.setattr(tools, "_resolve_reference", lambda part, name: name)
    monkeypatch.setattr(measurement, "_bound_measurable", lambda m: m)
    out = tools.execute("catia_measure_distance", {"element1": "Face.1", "element2": "Face.2"})
    assert out == "Minimum distance between 'Face.1' and 'Face.2': 35.0000 mm"


# ── Evaluate helpers ──


def test_out_parameter_helpers_refuse_non_identifiers_before_calling_catia():
    app = SimpleNamespace(SystemService=SimpleNamespace(Evaluate=lambda *a: pytest.fail("ran")))
    with pytest.raises(ValueError, match="member name"):
        call_out_values(app, object(), "GetCOfG x\nCATIA.Quit", 3)


# ── Server gate ──


@pytest.mark.parametrize(
    "tool, arguments, module",
    [
        ("catia_new_part", {}, "document_tools"),
        ("catia_get_inertia", {}, "measurement_tools"),
        ("catia_measure_distance", {"element1": "a", "element2": "b"}, "measurement_tools"),
        ("catia_set_parameter", {"name": "Length.1", "value": 5}, "measurement_tools"),
    ],
)
def test_ported_tools_reach_their_module_on_3dexperience(monkeypatch, tool, arguments, module):
    async def run():
        server = CATIAMCPServer()
        server.connection.app = App3DX(Editor(make_part()))
        server.connection.platform = "3dx"
        monkeypatch.setattr(server.connection, "ensure_connected", lambda: None)
        monkeypatch.setattr(getattr(server, module), "execute", lambda *a: "ran")
        try:
            result = await server.call_tool(tool, arguments)
            assert not result.isError and result.content[0].text == "ran"
        finally:
            await server.close()

    asyncio.run(run())


# ── Measurement edge cases (review) ──


def test_volume_falls_back_to_a_reference_to_the_body():
    tools, part, service, _, _ = measure_rig()
    volume = service.volume
    service.volume = None  # nothing for the body object itself

    def get(target, code):
        service.requests.append((target, code))
        return volume if isinstance(target, tuple) else None

    service.GetMeasurable = get
    result = json.loads(tools.execute("catia_get_inertia", {}))
    assert result["volume_mm3"] == 240000.0
    assert result["measured_on"] == "MeasurableService, reference to the body"
    assert service.requests[-1] == (("ref", part.MainBody), 11)


def test_scalar_exposed_as_out_parameter_is_read_through_evaluate():
    tools, _part, service, _, app = measure_rig()

    class OutVolume(VolumeMeasurable):
        def GetVolume(self, *args):
            raise TypeError("out-parameter")

        def _outs_GetVolume(self):
            return (2.4e-4,)

    service.volume = OutVolume()
    result = json.loads(tools.execute("catia_get_inertia", {}))
    assert result["volume_mm3"] == 240000.0
    assert ("catia_mcp_vals", "GetVolume", []) in app.SystemService.calls


def test_negative_distance_is_refused():
    tools, _part, service, _, _ = measure_rig(named={"A": "a", "B": "b"})
    service.between._outs_DistanceMinTo = lambda other, axis: (-1.0, 0, 0, 0, 0, 0, 0)
    with pytest.raises(UnsupportedCapability, match="DistanceMinTo returned"):
        tools.execute("catia_measure_distance", {"element1": "A", "element2": "B"})


def test_busy_catia_is_not_reported_as_missing_capability():
    from catia_mcp.automation import ProbeInconclusive

    tools, _part, service, _, _ = measure_rig()

    class Busy:
        class _oleobj_:
            @staticmethod
            def GetIDsOfNames(name):
                raise RuntimeError(-2147418111, "Call was rejected by callee.")

    service.volume = Busy()
    with pytest.raises(ProbeInconclusive):
        tools.execute("catia_get_inertia", {})


def test_failed_selection_search_is_reported_when_the_tree_lookup_misses():
    tools, _part, _service, _, app = measure_rig()

    def broken_search(query):
        raise RuntimeError("search scope rejected")

    app.ActiveEditor.Selection.Search = broken_search
    with pytest.raises(RuntimeError, match="search scope rejected"):
        tools.execute("catia_measure_distance", {"element1": "Pad.1", "element2": "xy"})


def test_failed_selection_search_still_finds_origin_planes():
    tools, _part, _service, log, app = measure_rig()

    def broken_search(query):
        raise RuntimeError("search scope rejected")

    app.ActiveEditor.Selection.Search = broken_search
    tools.execute("catia_measure_distance", {"element1": "xy", "element2": "yz"})
    assert log == [(("ref", "plane-yz"), [0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1])]
