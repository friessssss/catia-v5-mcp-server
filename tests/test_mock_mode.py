"""Offline mock mode (catia_mcp.mock): the fake session itself, and the core
loop run end to end through CATIAMCPServer on any OS.

These tests prove the mock and the server's orchestration against it. They
prove nothing about live CATIA. Effects are asserted on the mock's own state
(body volume, feature count), not on result wording, so they keep passing
while tool results move from prose to structured envelopes.

Tests marked xfail(strict=False) need wiring that lives in files this module
does not own (connection.py / server.py). INTEGRATOR: once the wiring from
catia_mcp/mock/__init__.py is in, they pass; remove the marks then.
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
from typing import Any

import pytest
from mcp.types import CallToolResult, TextContent

from catia_mcp import mock
from catia_mcp.automation import call_fill_array, call_out_object
from catia_mcp.mock import image
from catia_mcp.mock.model import Application, MockError, Profile
from catia_mcp.results import operation_result
from catia_mcp.server import CATIAMCPServer

WIRING_CONNECT = (
    "INTEGRATOR: CATIAConnection.connect() must return mock.attach(self) when "
    "mock.enabled() (before the HAS_COM check); remove this xfail once wired."
)
WIRING_LABEL = (
    "INTEGRATOR: CATIAMCPServer.call_tool must pass results through "
    "mock.label_call_result when mock.is_mock(self.connection); remove this xfail once wired."
)
WIRING_HEALTH = (
    "INTEGRATOR: CATIAMCPServer.status() must include **mock.health(self.connection); "
    "remove this xfail once wired."
)


@pytest.fixture(autouse=True)
def _fresh_mock_session():
    mock.reset()
    yield
    mock.reset()


# ── harness ──


class Session:
    """A server attached to a private mock Application."""

    def __init__(self, install: bool = True) -> None:
        self.server = CATIAMCPServer(allow_scripts=True)
        self.app: Application | None = None
        if install:
            self.app = mock.install(self.server.connection, Application())

    def run(self, calls: list[tuple[str, dict[str, Any]]]) -> list[CallToolResult]:
        async def go() -> list[CallToolResult]:
            try:
                return [await self.server.call_tool(name, args) for name, args in calls]
            finally:
                await self.server.close()

        return asyncio.run(go())

    def has(self, tool: str) -> bool:
        return tool in self.server._tool_router


def text_of(result: CallToolResult) -> str:
    return "\n".join(getattr(block, "text", "") or "" for block in result.content)


def code_of(result: CallToolResult) -> str | None:
    structured = result.structuredContent or {}
    if "code" in structured:
        return structured["code"]
    try:
        return json.loads(text_of(result)).get("code")
    except ValueError:
        return None


def main_body(app: Application) -> Any:
    part = app.Editors.Item(1).ActiveObject
    if not hasattr(part, "MainBody"):
        reference = part.ReferenceRootOccurrenceOf
        part = reference.RepInstances.Item(1).ReferenceInstanceOf.GetItem("Part")
    return part.MainBody


BLOCK = [
    ("catia_new_part", {"name": "Mock block"}),
    ("catia_create_sketch", {"plane": "xy"}),
    ("catia_sketch_centered_rectangle", {"width": 100, "height": 60}),
    ("catia_close_sketch", {}),
    ("catia_pad", {"height": 40}),
]


# ── the switch and the session ──


@pytest.mark.parametrize(
    ("value", "expected"),
    [("1", True), ("true", True), ("YES", True), (" on ", True), ("0", False), ("", False), ("no", False)],
)
def test_enabled_reads_the_environment_switch(value, expected):
    assert mock.enabled({mock.ENV_VAR: value}) is expected


def test_enabled_is_false_when_the_variable_is_absent():
    assert mock.enabled({}) is False


def test_attach_connects_to_the_process_wide_session_and_survives_a_disconnect():
    server = CATIAMCPServer()
    conn = server.connection
    before = conn.generation
    message = mock.attach(conn)
    assert "mock" in message.lower() and mock.ENV_VAR in message
    assert conn.is_connected and conn.is_3dx and conn.generation == before + 1
    assert mock.is_mock(conn) and mock.is_mock(conn.app)
    first = conn.app
    assert "already" in mock.attach(conn).lower()
    conn.disconnect()
    assert not mock.is_mock(conn)
    mock.attach(conn)
    assert conn.app is first, "the mock session outlives a disconnect, like a real CATIA"
    mock.reset()
    conn.disconnect()
    mock.attach(conn)
    assert conn.app is not first
    asyncio.run(server.close())


def test_is_mock_is_false_for_other_objects():
    assert mock.is_mock(object()) is False
    assert mock.is_mock(None) is False
    assert mock.health(CATIAMCPServer().connection) == {"mock": False}


# ── labelling ──


def test_label_result_adds_one_mock_diagnostic():
    result = operation_result(tool="t", ok=True, code="OK", message="m", data={}, modified=False)
    mock.label_result(result)
    mock.label_result(result)
    entries = [d for d in result["diagnostics"] if d.get("code") == mock.DIAGNOSTIC_CODE]
    assert len(entries) == 1 and entries[0]["mock"] is True
    assert "no real CATIA" in entries[0]["message"]


def test_label_result_keeps_existing_diagnostics():
    result = operation_result(
        tool="t", ok=False, code="X", message="m", data={}, modified=None,
        diagnostics=[{"code": "OTHER"}],
    )
    mock.label_result(result)
    assert [d["code"] for d in result["diagnostics"]] == ["OTHER", mock.DIAGNOSTIC_CODE]


@pytest.mark.parametrize("indent", [2, None])
def test_label_call_result_marks_structured_content_and_its_text_mirror(indent):
    payload = operation_result(tool="t", ok=True, code="OK", message="m", data={"a": 1}, modified=False)
    result = CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload, indent=indent))],
        structuredContent=payload,
        isError=False,
    )
    mock.label_call_result(result)
    assert result.meta == {mock.META_KEY: True}
    assert result.structuredContent["diagnostics"][-1]["mock"] is True
    mirrored = json.loads(result.content[0].text)
    assert mirrored == result.structuredContent
    assert ("\n" in result.content[0].text) is (indent is not None)


def test_label_call_result_marks_plain_text_results_in_meta_only():
    result = CallToolResult(content=[TextContent(type="text", text="Pad created")])
    mock.label_call_result(result)
    assert result.meta[mock.META_KEY] is True
    assert result.content[0].text == "Pad created"
    assert result.structuredContent is None


# ── placeholder images ──


def test_placeholder_jpeg_is_a_baseline_jpeg_with_the_requested_size():
    data = image.placeholder_jpeg("x", 64, 48)
    assert data[:2] == b"\xff\xd8" and data[-2:] == b"\xff\xd9"
    sof = data.index(b"\xff\xc0")
    assert int.from_bytes(data[sof + 5 : sof + 7], "big") == 48
    assert int.from_bytes(data[sof + 7 : sof + 9], "big") == 64
    assert b"not a CATIA capture" in data


def test_placeholder_bmp_header_matches_its_length():
    data = image.placeholder_bmp(0, 32, 16)
    assert data[:2] == b"BM"
    assert int.from_bytes(data[2:6], "little") == len(data)
    assert int.from_bytes(data[18:22], "little") == 32


def test_captures_differ_from_one_another_and_unknown_formats_fail(tmp_path):
    app = Application()
    app.create("3DShape")
    viewer = app.ActiveWindow.ActiveViewer
    first, second = tmp_path / "a.jpg", tmp_path / "b.jpg"
    viewer.CaptureToFile(5, str(first))
    viewer.CaptureToFile(5, str(second))
    assert first.read_bytes() != second.read_bytes()
    viewer.CaptureToFile(4, str(tmp_path / "c.bmp"))
    assert (tmp_path / "c.bmp").read_bytes()[:2] == b"BM"
    with pytest.raises(RuntimeError, match="JPEG .* and BMP"):
        viewer.CaptureToFile(2, str(tmp_path / "d.tif"))
    assert not (tmp_path / "d.tif").exists()


# ── the model ──


def _open_sketch(app: Application):
    app.create("3DShape")
    part = app.ActiveEditor.ActiveObject
    sketch = part.MainBody.Sketches.Add(part.CreateReferenceFromObject(part.OriginElements.PlaneXY))
    return part, sketch, sketch.OpenEdition()


def test_profile_area_of_a_rectangle_with_a_round_hole():
    _part, sketch, factory = _open_sketch(Application())
    for x1, y1, x2, y2 in [(0, 0, 100, 0), (100, 0, 100, 60), (100, 60, 0, 60), (0, 60, 0, 0)]:
        factory.CreateLine(x1, y1, x2, y2)
    factory.CreateClosedCircle(50, 30, 10)
    profile = Profile(sketch)
    assert profile.problem() is None
    assert profile.area_mm2 == pytest.approx(6000 - math.pi * 100)


def test_profile_area_of_a_slot_integrates_its_arcs():
    """A 20 mm long, 8 mm wide slot: a 20 x 8 rectangle plus one full disc of radius 4."""
    _part, sketch, factory = _open_sketch(Application())
    factory.CreateLine(0, -4, 20, -4)
    factory.CreateCircle(20, 0, 4, -math.pi / 2, math.pi / 2)
    factory.CreateLine(20, 4, 0, 4)
    factory.CreateCircle(0, 0, 4, math.pi / 2, 3 * math.pi / 2)
    profile = Profile(sketch)
    assert profile.problem() is None and len(profile.loops) == 1
    assert profile.area_mm2 == pytest.approx(160 + math.pi * 16)


def test_profile_area_does_not_depend_on_the_order_or_direction_of_edges():
    _part, sketch, factory = _open_sketch(Application())
    factory.CreateLine(0, 4, 20, 4)
    factory.CreateCircle(0, 0, 4, math.pi / 2, 3 * math.pi / 2)
    factory.CreateCircle(20, 0, 4, -math.pi / 2, math.pi / 2)
    factory.CreateLine(20, -4, 0, -4)
    assert Profile(sketch).area_mm2 == pytest.approx(160 + math.pi * 16)


def test_a_spline_makes_the_profile_open_instead_of_guessing_its_area():
    _part, sketch, factory = _open_sketch(Application())
    points = [factory.CreatePoint(x, y) for x, y in ((0, 0), (5, 5), (10, 0))]
    factory.CreateSpline(points)
    factory.CreateLine(10, 0, 0, 0)
    assert "not closed" in Profile(sketch).problem()


def test_profile_reports_open_contours_and_ignores_construction_geometry():
    _part, sketch, factory = _open_sketch(Application())
    assert "empty" in Profile(sketch).problem()
    factory.CreateLine(0, 0, 10, 0)
    assert "not closed" in Profile(sketch).problem()
    point = factory.CreatePoint(5, 5)
    assert point.Construction is True
    sketch.GeometricElements.Item("Line.1").Construction = True
    factory.CreateClosedCircle(0, 0, 1)
    assert Profile(sketch).problem() is None


def test_pad_and_pocket_volume_bookkeeping_and_update_failure():
    part, sketch, factory = _open_sketch(Application())
    factory.CreateClosedCircle(0, 0, 10)
    pad = part.ShapeFactory.AddNewPad(sketch, 20)
    with pytest.raises(MockError, match="still in edition"):
        part.UpdateObject(pad)
    sketch.CloseEdition()
    part.UpdateObject(pad)
    body = part.MainBody
    assert body.volume_mm3() == pytest.approx(math.pi * 100 * 20)
    pad.IsSymmetric = True
    assert body.volume_mm3() == pytest.approx(math.pi * 100 * 40)
    pocket = part.ShapeFactory.AddNewPocket(sketch, 1e6)
    assert pocket.Name == "Pocket.1"
    assert body.volume_mm3() == 0.0, "a pocket never removes more than the body holds"


def test_a_stale_factory_is_rejected_after_close_edition():
    _part, sketch, factory = _open_sketch(Application())
    sketch.CloseEdition()
    with pytest.raises(MockError, match="stale factory"):
        factory.CreateLine(0, 0, 1, 1)
    with pytest.raises(MockError, match="not in edition"):
        sketch.CloseEdition()


def test_unmodelled_members_fail_loudly_or_do_not_exist():
    app = Application()
    part, _sketch, factory = _open_sketch(app)
    with pytest.raises(MockError, match="does not model ShapeFactory.AddNewHoleFromSketch"):
        part.ShapeFactory.AddNewHoleFromSketch(None, 1)
    with pytest.raises(MockError, match="does not model Factory2D.CreateEllipse"):
        factory.CreateEllipse(0, 0, 1, 0, 2, 1)
    assert not hasattr(part.ShapeFactory, "Thing")
    assert not hasattr(app, "Documents"), "3DEXPERIENCE has no Documents collection here"
    with pytest.raises(MockError, match="Topology"):
        app.ActiveEditor.Selection.Search("Topology.Face,sel")
    with pytest.raises(MockError, match="UI command 'Undo'"):
        app.StartCommand("Undo")
    with pytest.raises(MockError, match="session service 'Search'"):
        app.GetSessionService("Search")


def test_selection_search_by_name_and_delete():
    app = Application()
    part, sketch, factory = _open_sketch(app)
    factory.CreateClosedCircle(0, 0, 5)
    sketch.CloseEdition()
    pad = part.ShapeFactory.AddNewPad(sketch, 5)
    selection = app.ActiveEditor.Selection
    selection.Search("Name=Pad.1,all")
    assert selection.Count == 1 and selection.Item(1).Value is pad
    selection.Delete()
    assert part.MainBody.Shapes.Count == 0 and selection.Count == 0
    selection.Search("Name=Nothing,all")
    assert selection.Count == 0


def test_evaluate_dispatches_the_automation_helpers_and_nothing_else():
    app = Application()
    editor = call_out_object(app, app.GetSessionService("PLMNewService"), "PLMCreate", "3DShape")
    assert editor is app.ActiveEditor
    part = editor.ActiveObject
    sketch = part.MainBody.Sketches.Add(part.CreateReferenceFromObject(part.OriginElements.PlaneYZ))
    assert call_fill_array(app, sketch, "GetAbsoluteAxisData", 9) == [0, 0, 0, 0, 1, 0, 0, 0, 1]
    with pytest.raises(MockError, match="out-parameter call"):
        call_fill_array(app, sketch, "GetNothing", 3)
    with pytest.raises(MockError, match="script engine"):
        app.SystemService.Evaluate("Function CATMain()\nEnd Function", 0, "CATMain", [])


def test_plm_create_models_the_four_standard_types_and_refuses_others():
    app = Application()
    shape = app.create("3DShape").ActiveObject
    assert shape.Parent.GetCustomType() == "3DShape"
    root = app.create("3DPart").ActiveObject
    reference = root.ReferenceRootOccurrenceOf
    assert reference.RepInstances.Item(1).ReferenceInstanceOf.GetItem("Part").MainBody.Name == "PartBody"
    assert app.ActiveEditor.GetService("PLMProductService").RootOccurrence is root
    product = app.create("VPMReference").ActiveObject
    assert product.ReferenceRootOccurrenceOf.RepInstances.Count == 0
    drawing = app.create("Drawing").ActiveObject
    assert drawing.Sheets.ActiveSheet.Views.Count == 2
    assert app.Editors.Count == 4 and app.Windows.Count == 4
    with pytest.raises(MockError, match="PLMCreate failed"):
        app.create("Site_Custom_Part")
    assert app.Editors.Count == 4
    ids = {w.Caption for w in app.Windows}
    assert len(ids) == 4
    with pytest.raises(MockError):
        reference.GetAttributeValue("owner")


def test_closing_a_window_activates_the_previous_one():
    app = Application()
    first = app.create("3DShape")
    app.create("Drawing")
    app.ActiveWindow.Close()
    assert app.ActiveEditor is first and app.Windows.Count == 1
    app.ActiveWindow.Close()
    assert app.ActiveEditor is None and app.ActiveWindow is None


def test_drawing_text_behaves_like_r428_sp6():
    """What the first live run measured on R428 SP6 (2026-11-10), so that a
    --mock run exercises the same rules as CATIA."""
    app = Application()
    view = app.create("Drawing").ActiveObject.Sheets.ActiveSheet.Views.ActiveView
    text = view.Texts.Add("ABCDEFGHIJ", 10, 20)
    assert text.Name == "Text 1"  # a space, not 'Text.1'
    enum = app.mock_enums["CatTextProperty"]
    assert (enum["catBold"], enum["catFontSize"], enum["catParagraph"], enum["catBorder"]) == (0, 7, 8, 12)
    assert app.mock_enums["CatTextFrameType"]["catCustom"] == 12
    border = enum["catBorder"]

    def read(code):
        return [text.GetParameterOnSubString(code, p, 1) for p in range(12)]

    # 1-based; a read at 0 is the whole text (0 when mixed).
    text.SetParameterOnSubString(border, 3, 2, 1)
    assert read(border) == [0, 0, 0, 1, 1, 0, 0, 0, 0, 0, 0, 0]
    assert text.GetParameterOnSubString(border, 0, 0) == 0
    # A read past the end answers for the last character; a write there does nothing.
    text.SetParameterOnSubString(border, 3, 2, 0)
    text.SetParameterOnSubString(border, 10, 1, 1)
    assert read(border) == [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1, 1]
    text.SetParameterOnSubString(border, 10, 1, 0)
    text.SetParameterOnSubString(border, 11, 1, 1)
    assert read(border) == [0] * 12
    # A start of 0 is the whole text whatever the count.
    text.SetParameterOnSubString(border, 0, 1, 1)
    assert read(border) == [1] * 12 and text.GetParameterOnSubString(border, 0, 0) == 1
    # Defaults that are not formatting; the font size parameter is 1/1000 mm.
    assert text.GetParameterOnSubString(enum["catColor"], 3, 1) == 255
    text.SetParameterOnSubString(enum["catColor"], 3, 1, 1)  # the low byte stays 255
    assert text.GetParameterOnSubString(enum["catColor"], 3, 1) == 255
    assert text.GetParameterOnSubString(enum["catCharRatio"], 3, 1) == 100
    assert text.GetParameterOnSubString(enum["catFontSize"], 3, 2) == 3500
    assert text.GetFontSize(3, 1) == 3.5
    # Setting one of an exclusive pair clears the other.
    text.SetParameterOnSubString(enum["catUnderline"], 3, 2, 1)
    text.SetParameterOnSubString(enum["catOverline"], 3, 2, 1)
    assert text.GetParameterOnSubString(enum["catUnderline"], 3, 1) == 0
    # catPlain does not read back.
    text.SetParameterOnSubString(enum["catPlain"], 3, 2, 1)
    assert text.GetParameterOnSubString(enum["catPlain"], 3, 2) == 0
    # WrappingWidth cannot be read on a text that has none.
    with pytest.raises(MockError, match="WrappingWidth"):
        _ = text.WrappingWidth
    # A content write wipes the per-character properties; the whole-text
    # frame and font survive.
    text.FrameType = 5
    text.SetFontSize(0, 0, 7.0)
    text.SetParameterOnSubString(enum["catBold"], 3, 2, 1)
    text.Text = "ABCDEFGHIJ"
    assert read(border) == [0] * 12 and read(enum["catBold"]) == [0] * 12
    assert text.FrameType == 5 and text.GetFontSize(0, 0) == 7.0
    assert text.GetParameterOnSubString(enum["catFontSize"], 0, 0) == 7000
    # catParagraph is an action: a line break after the range.
    text.SetParameterOnSubString(enum["catParagraph"], 3, 2, 1)
    assert text.Text == "ABCD\nEFGHIJ"
    view.Texts.Remove(1)
    assert view.Texts.Count == 0


# ── the core loop through the server ──


def test_status_reports_the_mock_session_before_any_content():
    session = Session()
    (result,) = session.run([("catia_status", {})])
    assert not result.isError
    data = result.structuredContent["data"]
    assert data["connected"] is True and data["platform"] == "3dx"
    assert "mock" in data["caption"].lower()
    assert result.structuredContent["effects"]["modified"] is False


def test_core_loop_builds_a_block_with_the_expected_volume():
    session = Session()
    results = session.run([*BLOCK, ("catia_list_features", {})])
    for (name, _args), result in zip([*BLOCK, ("catia_list_features", {})], results):
        assert not result.isError, f"{name}: {text_of(result)}"
    body = main_body(session.app)
    assert body.volume_mm3() == pytest.approx(240000.0)
    assert [shape.Name for shape in body.Shapes] == ["Pad.1"]
    assert "Pad.1" in text_of(results[-1])
    assert body.Sketches.Item(1).in_edition is False


def test_a_pad_on_an_open_profile_fails_and_leaves_no_feature():
    session = Session()
    results = session.run(
        [
            *BLOCK,
            ("catia_create_sketch", {"plane": "xy"}),
            ("catia_sketch_line", {"x1": 0, "y1": 0, "x2": 5, "y2": 5}),
            ("catia_close_sketch", {}),
            ("catia_pad", {"height": 5}),
        ]
    )
    failed = results[-1]
    assert failed.isError
    assert code_of(failed) == "UPDATE_FAILED"
    body = main_body(session.app)
    assert [shape.Name for shape in body.Shapes] == ["Pad.1"], "the broken pad must not stay in the tree"
    assert body.volume_mm3() == pytest.approx(240000.0)


def test_read_only_calls_do_not_change_the_mock_model():
    session = Session()
    results = session.run(
        [
            *BLOCK,
            ("catia_status", {}),
            ("catia_list_features", {}),
            ("catia_run_python", {"code": "result = [s.Name for s in body().Shapes]"}),
        ]
    )
    assert not any(r.isError for r in results), [text_of(r) for r in results if r.isError]
    python = results[-1].structuredContent
    assert python["data"]["result"] == ["Pad.1"]
    assert python["effects"]["modified"] is False
    part = main_body(session.app).part
    assert part.MainBody.Shapes.Count == 1
    assert session.app.Editors.Count == 1


def test_run_python_can_drive_the_fake_and_reports_script_errors():
    session = Session()
    results = session.run(
        [
            ("catia_new_part", {"plm_type": "3DShape"}),
            (
                "catia_run_python",
                {
                    "code": (
                        "p = part()\n"
                        "s = p.MainBody.Sketches.Add(p.CreateReferenceFromObject(p.OriginElements.PlaneXY))\n"
                        "f = s.OpenEdition()\n"
                        "f.CreateClosedCircle(0, 0, 10)\n"
                        "s.CloseEdition()\n"
                        "pad = p.ShapeFactory.AddNewPad(s, 10)\n"
                        "p.UpdateObject(pad)\n"
                        "result = pad.Name"
                    )
                },
            ),
            ("catia_run_python", {"code": "part().ShapeFactory.AddNewShell(None, 1, 0)"}),
        ]
    )
    assert not results[0].isError, text_of(results[0])
    assert results[1].structuredContent["data"]["result"] == "Pad.1"
    assert main_body(session.app).volume_mm3() == pytest.approx(math.pi * 1000)
    assert results[2].isError and code_of(results[2]) == "SCRIPT_ERROR"
    assert "mock CATIA does not model ShapeFactory.AddNewShell" in text_of(results[2])


def test_screenshot_returns_a_placeholder_image(tmp_path):
    session = Session()
    target = tmp_path / "shot.jpg"
    results = session.run([*BLOCK, ("catia_screenshot", {"file_path": str(target)})])
    shot = results[-1]
    assert not shot.isError, text_of(shot)
    images = [block for block in shot.content if getattr(block, "type", None) == "image"]
    assert images and images[0].mimeType == "image/jpeg"
    raw = base64.b64decode(images[0].data)
    assert raw[:2] == b"\xff\xd8" and b"mock viewer placeholder" in raw
    assert target.read_bytes()[:2] == b"\xff\xd8"


def test_what_the_mock_cannot_do_fails_instead_of_faking_success():
    session = Session()
    results = session.run(
        [
            *BLOCK,
            ("catia_fillet", {"radius": 2, "edge_name": "Edge.1"}),
            ("catia_undo", {}),
        ]
    )
    fillet, undo = results[-2], results[-1]
    assert fillet.isError and "mock" in text_of(fillet).lower()
    assert undo.isError and "mock" in text_of(undo).lower()
    assert [shape.Name for shape in main_body(session.app).Shapes] == ["Pad.1"]


def test_invalid_arguments_are_rejected_before_the_mock_is_touched():
    session = Session()
    results = session.run([*BLOCK, ("catia_pad", {"height": -5})])
    assert results[-1].isError and code_of(results[-1]) == "INVALID_ARGUMENT"
    assert main_body(session.app).Shapes.Count == 1


def test_drawing_text_can_be_added_and_read_back():
    session = Session()
    results = session.run(
        [
            ("catia_new_drawing", {}),
            ("catia_drawing_add_text", {"text": "MOCK NOTE", "x": 10, "y": 10}),
            ("catia_drawing_read", {}),
        ]
    )
    assert not any(r.isError for r in results), [text_of(r) for r in results if r.isError]
    drawing = session.app.ActiveEditor.ActiveObject
    texts = [t.Text for view in drawing.Sheets.ActiveSheet.Views for t in view.Texts]
    assert texts == ["MOCK NOTE"]
    assert "MOCK NOTE" in text_of(results[-1])


def test_model_state_tool_runs_against_the_mock():
    session = Session()
    if not session.has("catia_get_model_state"):
        asyncio.run(session.server.close())
        pytest.xfail(
            "INTEGRATOR: catia_get_model_state is not registered yet (another workstream); "
            "this test needs no change once it is."
        )
    results = session.run([*BLOCK, ("catia_get_model_state", {})])
    state = results[-1]
    assert not state.isError, text_of(state)
    assert "Pad.1" in text_of(state)
    assert state.structuredContent["effects"]["modified"] is False


# ── wiring owned by other files ──


def test_environment_switch_connects_the_server_to_the_mock(monkeypatch):
    monkeypatch.setenv(mock.ENV_VAR, "1")
    session = Session(install=False)
    results = session.run([("catia_status", {}), ("catia_new_part", {"plm_type": "3DShape"})])
    data = results[0].structuredContent["data"]
    assert data["connected"] is True, data
    assert "mock" in data["caption"].lower()
    assert not results[1].isError, text_of(results[1])
    assert mock.session().Editors.Count == 1


def test_without_the_switch_the_server_does_not_use_the_mock(monkeypatch):
    monkeypatch.delenv(mock.ENV_VAR, raising=False)
    session = Session(install=False)
    (result,) = session.run([("catia_status", {})])
    data = result.structuredContent["data"]
    if data["connected"]:
        pytest.skip("a real CATIA session is attached on this machine")
    assert mock._session is None, "no mock session may be created without the switch"


def test_every_result_of_a_mock_session_is_labelled():
    session = Session()
    results = session.run([("catia_status", {}), *BLOCK, ("catia_pad", {"height": -1})])
    for result in results:
        assert (result.meta or {}).get(mock.META_KEY) is True
        if result.structuredContent:
            codes = [d.get("code") for d in result.structuredContent["diagnostics"]]
            assert mock.DIAGNOSTIC_CODE in codes
            assert json.loads(text_of(result)) == result.structuredContent


def test_health_reports_mock_mode():
    session = Session()
    assert session.server.status().get("mock") is True
    session.run([])
