"""Offline tests for the 0.4.0 drafting overhaul.

Regression tests for the live R428 finding (a content write wipes character
formatting; substring positions are 1-based) at tool level, and tests for
the tools added with it: catia_drawing_format_text, catia_drawing_set_view,
catia_drawing_update, catia_drawing_add_isometric_view, sheet management,
catia_drawing_export_pdf, formatting runs in catia_drawing_read and the
read-merge-write of catia_drawing_set_dimension_text.

In-memory doubles only (tests/fakes_drawing.py): these prove orchestration
and position arithmetic, not live CATIA behaviour.
"""

from __future__ import annotations

import asyncio
import math
from pathlib import Path
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator

from catia_mcp import drawing_text
from catia_mcp.connection import PLATFORM_3DX, PLATFORM_V5, CATIAConnection
from catia_mcp.errors import (
    CATIAToolError,
    InvalidArgument,
    ObjectNotFound,
    UnsupportedCapability,
)
from catia_mcp.tools.drawing import DraftingTools
from catia_mcp.tools.drawing_annotate import DrawingAnnotateTools
from catia_mcp.tools.drawing_read import DrawingReadTools
from tests.fakes import App3DX, Coll, PLMObject, Selection, SystemService, make_part
from tests.fakes_drawing import (
    FAKE_TEXT_PROPERTIES,
    FakeTypeLib,
    StubText,
    Tables,
    Texts,
    WipingTable,
    WipingText,
)

BORDER = FAKE_TEXT_PROPERTIES["catBorder"]
DIAMOND = 5
PDF = b"%PDF-1.7\n1 0 obj << /Type /Page /MediaBox [0 0 3370 2384] /Font << >> >> endobj\n%%EOF"


@pytest.fixture(autouse=True)
def _fresh_enum_cache(monkeypatch):
    monkeypatch.delenv(drawing_text.ENV_OVERRIDE, raising=False)
    drawing_text.reset_cache()
    yield
    drawing_text.reset_cache()


# ── doubles ──


class DimValue:
    def __init__(self, prefix="", suffix="", texts=("", "", "", ""), readable=True) -> None:
        self.current_ps = (prefix, suffix)
        self.current_bault = tuple(texts)
        self.readable = readable
        self.writes: list[tuple] = []

    def SetPSText(self, index, prefix, suffix):
        self.writes.append(("SetPSText", index, prefix, suffix))
        self.current_ps = (prefix, suffix)

    def SetBaultText(self, index, *texts):
        self.writes.append(("SetBaultText", index, *texts))
        self.current_bault = tuple(texts)

    def _outs_GetPSText(self, index):
        if not self.readable:
            raise RuntimeError("GetPSText unavailable")
        return list(self.current_ps)

    def _outs_GetBaultText(self, index):
        if not self.readable:
            raise RuntimeError("GetBaultText unavailable")
        return list(self.current_bault)


class Dim:
    def __init__(self, name: str, value: DimValue) -> None:
        self.Name, self.value = name, value

    def GetValue(self):
        return self.value


class PlainBehavior:
    """GenerativeBehavior of a release without DefineIsometricView."""

    def __init__(self) -> None:
        self.updates = 0
        self.forced = 0
        self.Document = None
        self.isometric: list[tuple] = []

    def Update(self):
        self.updates += 1

    def ForceUpdate(self):
        self.forced += 1


class Behavior(PlainBehavior):
    def DefineIsometricView(self, *vectors):
        self.isometric.append(vectors)


def make_view(name, *, texts=(), tables=(), dims=(), ox=0.0, oy=0.0, scale=1.0, angle=0.0,
              generative=False, **extra):
    view = SimpleNamespace(
        Name=name, x=0.0, y=0.0, xAxisData=ox, yAxisData=oy, Scale=scale, Angle=angle,
        Texts=Texts(list(texts)), Tables=Tables(list(tables)), Dimensions=Coll(list(dims)),
        GeometricElements=Coll(), LockStatus=False, FrameVisualization=True,
    )
    if generative:
        view.GenerativeBehavior = Behavior()
        view.IsGenerative = lambda: True
    for key, value in extra.items():
        setattr(view, key, value)
    return view


class Sheet:
    def __init__(self, name, views=None, owner=None) -> None:
        self.Name = name
        self.Views = SheetViews(views if views is not None else [make_view("View.1"), make_view("View.2")])
        self.PaperSize, self.Orientation, self.ProjectionMethod, self.Scale = 2, 1, 1, 1.0
        self.owner = owner

    def Activate(self):
        self.owner.ActiveSheet = self

    def GetPaperWidth(self):
        return 1189.0

    def GetPaperHeight(self):
        return 841.0


class SheetViews(Coll):
    """Views of a sheet; Add creates a generative-capable view (V5 route)."""

    isometric = True

    def Add(self, name):
        view = make_view(name, generative=True)
        view.GenerativeBehavior = Behavior() if self.isometric else PlainBehavior()
        self.append(view)
        return view

    def Remove(self, key):
        """By 1-based index, or by name (the FIRST view of that name)."""
        if isinstance(key, int):
            del self.items[key - 1]
            return
        self.items.remove(next(v for v in self.items if v.Name == key))


class Sheets(Coll):
    def __init__(self, sheets) -> None:
        super().__init__(sheets)
        for sheet in sheets:
            sheet.owner = self
        self.ActiveSheet = sheets[0]

    def Add(self, name):
        sheet = Sheet(name, owner=self)
        self.append(sheet)
        self.ActiveSheet = sheet  # CATIA activates a new sheet
        return sheet

    def Remove(self, index):
        gone = self.items.pop(index - 1)
        if self.ActiveSheet is gone:
            self.ActiveSheet = self.items[0]


class DeletingSelection(Selection):
    def __init__(self, sheets) -> None:
        super().__init__()
        self.sheets = sheets
        self.deleted: list = []

    def Delete(self):
        for obj in self.items:
            for sheet in self.sheets.items:
                for view in sheet.Views.items:
                    for coll in (view.Texts, view.Tables, view.Dimensions):
                        if obj in coll.items:
                            coll.items.remove(obj)
            self.deleted.append(obj)
        self.items = []


def setup(*user_views, sheets=None, background=None):
    """A 3DEXPERIENCE drawing; returns (DraftingTools, connection, sheets, editor)."""
    if sheets is None:
        views = [make_view("View.1"), background or make_view("View.2"), *user_views]
        sheets = [Sheet("Sheet.1", views)]
    collection = Sheets(sheets)
    app = App3DX()
    rep = PLMObject(V_Name="100200 BRACKET DWG", PLM_ExternalID="dwg-1")
    drawing = SimpleNamespace(Name="100200 BRACKET DWG", Sheets=collection, Parent=rep)
    editor = app.open_editor(drawing, "100200 BRACKET DWG A.1")
    editor.Selection = DeletingSelection(collection)
    conn = CATIAConnection(platform=PLATFORM_3DX)
    conn.app = app
    conn.platform = PLATFORM_3DX
    return DraftingTools(conn), conn, collection, editor


def setup_v5(sheets, *, parts=("Bracket.CATPart",), export=None):
    """A CATIA V5 drawing document (and open parts)."""
    collection = Sheets(sheets)
    document = SimpleNamespace(Name="100200.CATDrawing", Sheets=collection, Selection=Selection())
    if export is not None:
        document.ExportData = export
    docs = [document, *[SimpleNamespace(Name=name) for name in parts]]
    app = SimpleNamespace(
        Caption="CATIA V5", ActiveDocument=document, Documents=Coll(docs), SystemService=SystemService(),
    )
    conn = CATIAConnection(platform=PLATFORM_V5)
    conn.app = app
    conn.platform = PLATFORM_V5
    return DraftingTools(conn), conn, collection, document


def ok(result: dict) -> dict:
    assert result["ok"] is True and result["code"] == "OK", result
    return result["data"]


# ── definitions ──

NEW_TOOLS = {
    "catia_drawing_format_text", "catia_drawing_set_view", "catia_drawing_update",
    "catia_drawing_add_isometric_view", "catia_drawing_add_sheet", "catia_drawing_activate_sheet",
    "catia_drawing_rename_sheet", "catia_drawing_delete_sheet", "catia_drawing_export_pdf",
}
RESTRUCTURED = {
    "catia_drawing_add_text", "catia_drawing_add_table", "catia_drawing_set_sheet",
    "catia_drawing_move_view", "catia_drawing_move_dimension", "catia_drawing_delete_dimension",
    "catia_drawing_set_dimension_text", "catia_drawing_set_table_cell", "catia_drawing_edit_text",
    "catia_drawing_link_attribute",
}


def test_new_and_restructured_tools_declare_annotations_and_closed_schemas():
    conn = CATIAConnection(platform=PLATFORM_3DX)
    definitions = [
        *DraftingTools(conn).get_tool_definitions(),
        *DrawingAnnotateTools(conn).get_tool_definitions(),
        *DrawingReadTools(conn).get_tool_definitions(),
    ]
    by_name = {d["name"]: d for d in definitions}
    assert len(by_name) == len(definitions)
    assert NEW_TOOLS | RESTRUCTURED <= set(by_name)
    closed = NEW_TOOLS | RESTRUCTURED | {
        "catia_drawing_read", "catia_drawing_add_flag", "catia_drawing_add_datum",
        "catia_drawing_add_fcf", "catia_drawing_set_dimension_frame",
    }
    for name in closed:
        definition = by_name[name]
        Draft202012Validator.check_schema(definition["inputSchema"])
        assert definition["inputSchema"]["additionalProperties"] is False, name
        assert {"readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"} <= set(
            definition["annotations"]
        ), name
        assert name.startswith("catia_")
    assert by_name["catia_drawing_delete_sheet"]["annotations"]["destructiveHint"] is True
    assert by_name["catia_drawing_delete_dimension"]["annotations"]["destructiveHint"] is True
    assert by_name["catia_drawing_read"]["annotations"]["readOnlyHint"] is True
    # 1-based positions are part of the schema, not only of the prose.
    props = by_name["catia_drawing_format_text"]["inputSchema"]["properties"]
    assert props["start"]["minimum"] == 1 and "whole_text" in props and "substring" in props
    # Write tools can target a sheet other than the active one.
    for name in RESTRUCTURED - {"catia_drawing_set_sheet"} | {"catia_drawing_format_text", "catia_drawing_set_view"}:
        assert "sheet" in by_name[name]["inputSchema"]["properties"], name


# ── the headline bug: edit_text must not wipe formatting ──


def test_edit_text_keeps_a_framed_substrings_frame():
    note = WipingText("Text.1", "SEE NOTE 5").style(10, 1, frame=DIAMOND).style(1, 3, bold=1)
    tools, *_ = setup(background=make_view("View.2", texts=[note]))
    result = tools.execute("catia_drawing_edit_text", {"text_index": 1, "text": "SEE NOTE 7"})
    data = ok(result)
    assert note.Text == "SEE NOTE 7"
    assert note.framed() == "7" and note.at(1) == {"bold": 1}
    assert data["content"]["wiped_by_catia"] is True and data["content"]["format_preserved"] is True
    assert {"property": "frame", "start": 10, "length": 1, "value": "diamond"} in data["content"]["replayed"]
    assert data["format"]["runs"][-1] == {
        "start": 10, "length": 1, "text": "7", "properties": {"frame": "diamond"},
    }
    assert result["effects"]["modified"] is True


def test_edit_text_frame_follows_the_number_when_the_sentence_changes():
    note = WipingText("Text.1", "NOTE 5 APPLIES").style(6, 1, frame=DIAMOND)
    tools, *_ = setup(background=make_view("View.2", texts=[note]))
    ok(tools.execute("catia_drawing_edit_text", {"text_name": "Text.1", "text": "SEE NOTE 5 FIRST"}))
    assert note.framed() == "5"
    # 'prefix' is available for callers that want positional behaviour.
    ok(tools.execute("catia_drawing_edit_text", {
        "text_name": "Text.1", "text": "NOTE 5 APPLIES", "format_mapping": "prefix",
    }))
    assert note.framed() == "P"  # still character 10, whatever is there now


def test_edit_text_restores_the_whole_text_frame_of_a_flag():
    flag = WipingText("Text.9", "5", wipe_frame_type=True)  # a content write that drops it
    flag.FrameType = DIAMOND
    front = make_view("Front View", texts=[flag])
    tools, *_ = setup(front)
    data = ok(tools.execute("catia_drawing_edit_text", {"view_name": "Front View", "text_index": 1, "text": "6"}))
    assert (flag.Text, flag.FrameType) == ("6", DIAMOND)
    assert data["content"]["whole_text_restored"] == {"FrameType": DIAMOND}


def test_edit_text_with_explicit_runs_and_controls():
    note = WipingText("Text.1", "OLD").style(1, 3, bold=1)
    tools, *_ = setup(background=make_view("View.2", texts=[note]))
    data = ok(tools.execute("catia_drawing_edit_text", {
        "text_index": 1, "text": "SEE NOTE 12",
        "runs": [{"start": 10, "length": 2, "properties": {"frame": "diamond"}}],
        "font_size": 5, "anchor": "middle_center", "angle": 90, "wrapping_width": 40,
        "x": 12.5, "y": 7.0, "name": "General note",
    }))
    assert note.framed() == "12" and note.at(1) == {"size": 5.0}
    assert (note.x, note.y, note.Name) == (12.5, 7.0, "General note")
    assert note.AnchorPosition == 5 and note.WrappingWidth == 40.0
    assert math.isclose(note.Angle, math.pi / 2)
    assert data["controls"]["anchor_code_source"] == drawing_text.SOURCE_TYPELIB
    assert data["controls"]["angle_deg"] == 90.0
    assert data["changed"] == ["content", "x", "y", "controls", "format"]


def test_edit_text_refuses_on_an_api_without_substring_formatting():
    stub = StubText("Text.1", "DRAFT")
    tools, *_ = setup(background=make_view("View.2", texts=[stub]))
    with pytest.raises(UnsupportedCapability, match="preserve_format=false") as error:
        tools.execute("catia_drawing_edit_text", {"text_index": 1, "text": "RELEASED"})
    assert stub.Text == "DRAFT" and error.value.modified is False
    # moving it needs no formatting support
    ok(tools.execute("catia_drawing_edit_text", {"text_index": 1, "x": 5, "y": 6}))
    assert (stub.x, stub.y) == (5.0, 6.0)
    # the explicit opt-out writes the content and says the format was not kept
    result = tools.execute("catia_drawing_edit_text", {"text_index": 1, "text": "RELEASED", "preserve_format": False})
    assert ok(result)["content"]["format_preserved"] is None
    assert stub.Text == "RELEASED" and any("not put back" in w for w in result["warnings"])


def test_edit_text_no_effect_and_lost_formatting_are_not_reported_as_success():
    note = WipingText("Text.1", "SEE NOTE 5").style(10, 1, frame=DIAMOND)
    tools, *_ = setup(background=make_view("View.2", texts=[note]))
    same = tools.execute("catia_drawing_edit_text", {"text_index": 1, "text": "SEE NOTE 5"})
    assert same["ok"] and same["effects"]["modified"] is False and note.text_writes == 0

    class ForgetsFrames(WipingText):
        def SetParameterOnSubString(self, param, start, length, value):
            raise RuntimeError("E_FAIL")

    lossy = ForgetsFrames("Text.1", "SEE NOTE 5").style(10, 1, frame=DIAMOND)
    tools, *_ = setup(background=make_view("View.2", texts=[lossy]))
    result = tools.execute("catia_drawing_edit_text", {"text_index": 1, "text": "SEE NOTE 6"})
    assert result["ok"] is False and result["code"] == "WRONG_GEOMETRY_EFFECT"
    assert result["effects"]["modified"] is True
    assert "frame='diamond' on characters 10..10" in result["message"]
    assert result["data"]["content"]["not_replayed"][0]["property"] == "frame"

    with pytest.raises(InvalidArgument):
        tools.execute("catia_drawing_edit_text", {"text_index": 1})
    with pytest.raises(InvalidArgument):
        tools.execute("catia_drawing_edit_text", {"text_index": 1, "text": "X", "format_mapping": "diagonal"})


def test_edit_text_through_the_server_returns_a_structured_envelope():
    from catia_mcp.server import CATIAMCPServer

    note = WipingText("Text.1", "SEE NOTE 5").style(10, 1, frame=DIAMOND)
    _, conn, _, _ = setup(background=make_view("View.2", texts=[note]))

    async def go():
        server = CATIAMCPServer()
        server.connection.app = conn.app
        server.connection.platform = PLATFORM_3DX
        try:
            return await server.call_tool("catia_drawing_edit_text", {"text_index": 1, "text": "SEE NOTE 8"})
        finally:
            await server.close()

    result = asyncio.run(go())
    assert not result.isError, result.content[0].text
    envelope = result.structuredContent
    assert envelope["tool"] == "catia_drawing_edit_text" and envelope["code"] == "OK"
    assert envelope["data"]["content"]["format_preserved"] is True and note.framed() == "8"


# ── table cells ──


def title_block() -> WipingTable:
    table = WipingTable("TitleBlock", rows=3, cols=2)
    table.SetCellString(1, 1, "DRAFT")
    table.GetCellObject(1, 1).style(1, 5, font="DS ISO 1 (OpenType)", size=7.0, bold=1)
    table.SetCellString(2, 1, "REV A")
    table.GetCellObject(2, 1).style(5, 1, frame=1, color=drawing_text.color_to_code("#FF0000"))
    return table


def test_set_table_cell_keeps_cell_formatting():
    table = title_block()
    tools, *_ = setup(background=make_view("View.2", tables=[table]))
    result = tools.execute("catia_drawing_set_table_cell", {
        "row": 1, "column": 1, "text": "RELEASED", "cells": [{"row": 2, "column": 1, "text": "REV B"}],
    })
    data = ok(result)
    first, second = table.GetCellObject(1, 1), table.GetCellObject(2, 1)
    assert all(first.at(i) == {"bold": 1, "font": "DS ISO 1 (OpenType)", "size": 7.0} for i in range(1, 9))
    assert second.framed() == "B" and second.at(5)["color"] == drawing_text.color_to_code("#FF0000")
    assert [c["read_back"] for c in data["cells"]] == ["RELEASED", "REV B"]
    assert all(c["wiped_by_catia"] and c["format_preserved"] for c in data["cells"])
    assert data["cells"][1]["format_after"]["runs"][-1]["properties"] == {"frame": "rectangle", "color": "#FF0000"}


def test_set_table_cell_no_effect_bad_cells_and_unsupported_tables():
    table = title_block()
    tools, *_ = setup(background=make_view("View.2", tables=[table]))
    writes = len(table.writes)
    same = tools.execute("catia_drawing_set_table_cell", {"row": 1, "column": 1, "text": "DRAFT"})
    assert same["ok"] and same["effects"]["modified"] is False and len(table.writes) == writes
    for bad in ({"row": 9, "column": 1, "text": "x"}, {"text": "x"}, {"row": 1, "column": 1}, {}):
        with pytest.raises(InvalidArgument):
            tools.execute("catia_drawing_set_table_cell", bad)
    assert len(table.writes) == writes

    class StubTable(WipingTable):
        def GetCellObject(self, r, c):
            return self.cell_objects.setdefault((r, c), StubText(f"cell{r}{c}"))

        def SetCellString(self, r, c, s):
            self.GetCellObject(r, c).Text = s

    old = StubTable("Old", rows=1, cols=1)
    tools, *_ = setup(background=make_view("View.2", tables=[old]))
    with pytest.raises(UnsupportedCapability):
        tools.execute("catia_drawing_set_table_cell", {"row": 1, "column": 1, "text": "x"})
    assert old.GetCellString(1, 1) == ""
    ok(tools.execute("catia_drawing_set_table_cell", {"row": 1, "column": 1, "text": "x", "preserve_format": False}))
    assert old.GetCellString(1, 1) == "x"


def test_link_attribute_keeps_the_cell_formatting():
    reference = PLMObject(V_Name="100200 BRACKET", V_PartNumber="1234567")
    table = WipingTable("TitleBlock")
    table.SetCellString(2, 2, "XXXXXXX")
    cell = table.GetCellObject(2, 2).style(1, 7, font="DS ISO 1 (OpenType)", size=5.0, bold=1)
    tools, conn, _, _ = setup(background=make_view("View.2", tables=[table]))
    root = SimpleNamespace(Name="root", ReferenceRootOccurrenceOf=lambda: reference)
    conn.app.open_editor(
        make_part("Shape", rep=PLMObject(V_Name="100200 BRACKET shape")), "100200 BRACKET",
        services={"PLMProductService": SimpleNamespace(RootOccurrence=root)},
    )
    conn.app.Windows.Item(1).Activate()  # the drawing is the active editor again
    data = ok(tools.execute("catia_drawing_link_attribute", {"attribute": "V_PartNumber", "row": 2, "column": 2}))
    assert cell.links == [(0, 0, reference, "VPMReference", "V_PartNumber")]
    assert data["shown"] == "1234567" and data["content"]["wiped_by_catia"] is True
    assert all(cell.at(i) == {"font": "DS ISO 1 (OpenType)", "size": 5.0, "bold": 1} for i in range(1, 8))


# ── dimension texts: omitted parts are preserved ──


def dimension_tools(value: DimValue):
    section = make_view("Section A-A", dims=[Dim("Dim.7", value)])
    tools, *_ = setup(section)
    return tools


TARGET = {"view_name": "Section A-A", "dimension_index": 1}


def test_set_dimension_text_preserves_omitted_parts():
    value = DimValue(prefix="M", suffix="", texts=("2X", "x1.0 - 6H", "", "TYP"))
    tools = dimension_tools(value)
    result = tools.execute("catia_drawing_set_dimension_text", {**TARGET, "suffix": " THRU", "after": "x1.0 - 6H THRU"})
    data = ok(result)
    assert value.writes == [
        ("SetPSText", 1, "M", " THRU"),  # the prefix 'M' was NOT blanked
        ("SetBaultText", 1, "2X", "x1.0 - 6H THRU", "", "TYP"),  # before / lower kept
    ]
    assert data["kept"] == {"prefix": "M", "before": "2X", "lower": "TYP"}
    assert data["before"]["ps"] == {"prefix": "M", "suffix": ""}
    assert data["after"]["bault"] == {"before": "2X", "after": "x1.0 - 6H THRU", "upper": "", "lower": "TYP"}


def test_set_dimension_text_clears_only_what_is_passed_empty_and_skips_no_ops():
    value = DimValue(prefix="M", suffix="H7", texts=("2X", "", "", ""))
    tools = dimension_tools(value)
    ok(tools.execute("catia_drawing_set_dimension_text", {**TARGET, "suffix": ""}))
    assert value.writes == [("SetPSText", 1, "M", "")] and value.current_bault == ("2X", "", "", "")
    same = tools.execute("catia_drawing_set_dimension_text", {**TARGET, "prefix": "M", "before": "2X"})
    assert same["ok"] and same["effects"]["modified"] is False and len(value.writes) == 1
    with pytest.raises(InvalidArgument):
        tools.execute("catia_drawing_set_dimension_text", dict(TARGET))


def test_set_dimension_text_refuses_to_blank_what_it_cannot_read():
    value = DimValue(prefix="M", readable=False)
    tools = dimension_tools(value)
    with pytest.raises(UnsupportedCapability, match="would blank suffix") as error:
        tools.execute("catia_drawing_set_dimension_text", {**TARGET, "prefix": "Ø"})
    assert value.writes == [] and error.value.modified is False
    # a complete group needs no read
    result = tools.execute("catia_drawing_set_dimension_text", {**TARGET, "prefix": "Ø", "suffix": ""})
    assert ok(result)["changed"] is True and value.writes == [("SetPSText", 1, "Ø", "")]
    assert any("could not be read back" in w for w in result["warnings"])


def test_set_dimension_text_that_does_not_take_fails_typed():
    value = DimValue()
    value.SetPSText = lambda *args: None  # silently ignored
    tools = dimension_tools(value)
    with pytest.raises(CATIAToolError) as error:
        tools.execute("catia_drawing_set_dimension_text", {**TARGET, "prefix": "M"})
    assert error.value.code == "WRONG_GEOMETRY_EFFECT" and error.value.modified is None


# ── catia_drawing_format_text ──


def test_format_text_by_substring_range_and_whole_text():
    note = WipingText("Text.1", "SEE NOTE 5 AND NOTE 5")
    tools, *_ = setup(background=make_view("View.2", texts=[note]))
    data = ok(tools.execute("catia_drawing_format_text", {
        "text_index": 1, "substring": "5", "occurrence": 2, "frame": "diamond",
    }))
    assert [i for i in range(1, 22) if note.at(i)] == [21]
    assert data["range"] == {"whole_text": False, "start": 21, "length": 1, "text": "5"}
    assert data["runs"][-1] == {"start": 21, "length": 1, "text": "5", "properties": {"frame": "diamond"}}

    ok(tools.execute("catia_drawing_format_text", {"text_index": 1, "start": 1, "length": 3, "bold": True, "color": "#FF0000"}))
    assert note.at(1) == {"bold": 1, "color": -16776961} and note.at(4) == {}
    result = tools.execute("catia_drawing_format_text", {"text_index": 1, "whole_text": True, "font_name": "ISO", "font_size": 2.5})
    assert ok(result)["format"]["whole_text"]["font_name"] == "ISO"
    assert note.font_names == [(0, 0, "ISO")] and note.font_sizes == [(0, 0, 2.5)]
    assert note.text_writes == 0  # formatting never rewrites the content


def test_format_text_rejects_zero_based_and_ambiguous_addressing():
    note = WipingText("Text.1", "SEE NOTE 5")
    tools, *_ = setup(background=make_view("View.2", texts=[note]))
    for bad in (
        {"start": 0, "length": 1},  # 0-based start
        {"start": 10, "length": 2},  # past the end
        {"start": 1},  # no length
        {"whole_text": True, "start": 1, "length": 1},  # two ways at once
        {"substring": "NOTE", "start": 5, "length": 4},
        {"substring": "E"},  # occurs three times
        {"occurrence": 2, "whole_text": True},
        {},
    ):
        with pytest.raises(InvalidArgument):
            tools.execute("catia_drawing_format_text", {"text_index": 1, "bold": True, **bad})
    with pytest.raises(InvalidArgument):
        tools.execute("catia_drawing_format_text", {"text_index": 1, "whole_text": True})  # no property
    with pytest.raises(InvalidArgument):
        tools.execute("catia_drawing_format_text", {"whole_text": True, "bold": True})  # no target
    with pytest.raises(ObjectNotFound):
        tools.execute("catia_drawing_format_text", {"text_name": "Nope", "whole_text": True, "bold": True})
    assert note.calls == []


def test_format_text_on_a_table_cell_and_raw_properties():
    table = title_block()
    tools, *_ = setup(background=make_view("View.2", tables=[table]))
    data = ok(tools.execute("catia_drawing_format_text", {
        "table_name": "TitleBlock", "row": 1, "column": 1, "substring": "DR", "underline": True,
        "raw_properties": {"catKerning": 2},
    }))
    cell = table.GetCellObject(1, 1)
    assert cell.at(1)["underline"] == 1 and cell.at(1)["kerning"] == 2 and "underline" not in cell.at(3)
    assert data["target"] == "cell (1, 1) of table 'TitleBlock'"
    with pytest.raises(InvalidArgument):
        tools.execute("catia_drawing_format_text", {"row": 9, "column": 1, "whole_text": True, "bold": True})


def test_format_text_without_enum_values_or_setters_is_unsupported_and_wrong_effect_is_typed():
    # A type library without catBold: the property cannot be named there.
    nameless = WipingText("Text.1", "ABC", typelib=FakeTypeLib({"CatTextProperty": {"catItalic": 42}}))
    tools, *_ = setup(background=make_view("View.2", texts=[nameless, StubText("Text.2", "ABC")]))
    with pytest.raises(UnsupportedCapability, match="CatTextProperty"):
        tools.execute("catia_drawing_format_text", {"text_index": 1, "whole_text": True, "bold": True})
    with pytest.raises(UnsupportedCapability):
        tools.execute("catia_drawing_format_text", {"text_index": 2, "whole_text": True, "bold": True})
    assert nameless.calls == []
    drawing_text.reset_cache()  # one CATIA has one type library: forget the partial one

    class Deaf(WipingText):
        def SetParameterOnSubString(self, param, start, length, value):
            pass

    tools, *_ = setup(background=make_view("View.2", texts=[Deaf("Text.1", "ABC")]))
    result = tools.execute("catia_drawing_format_text", {"text_index": 1, "start": 2, "length": 1, "bold": True})
    assert result["ok"] is False and result["code"] == "WRONG_GEOMETRY_EFFECT"
    assert "bold reads False at character 2" in result["message"]


# ── add_text / add_flag ──


def test_add_text_with_controls_runs_and_a_named_sheet():
    second = Sheet("Sheet.2", [make_view("View.1"), make_view("View.2"), make_view("Detail B", ox=100.0, oy=50.0, scale=2.0)])
    tools, _, sheets, _ = setup(sheets=[Sheet("Sheet.1"), second])
    result = tools.execute("catia_drawing_add_text", {
        "text": "SEE NOTE 5", "x": 120, "y": 70, "coords": "sheet", "view_name": "Detail B", "sheet": "Sheet.2",
        "font_size": 5, "frame": "rectangle", "anchor": "bottom_left", "angle": 45, "wrapping_width": 60,
        "leader": {"x": 140, "y": 90}, "name": "Callout",
        "runs": [{"start": 10, "length": 1, "properties": {"frame": "diamond", "bold": True}}],
    })
    data = ok(result)
    text = second.Views.Item(3).Texts.items[-1]
    assert sheets.ActiveSheet.Name == "Sheet.1"  # written without activating the sheet
    assert (text.x, text.y) == (10.0, 10.0) and data["position"]["sheet_x"] == 120.0
    assert text.FrameType == 1 and text.AnchorPosition == 3 and text.WrappingWidth == 60.0
    assert math.isclose(text.Angle, math.pi / 4) and text.Name == "Callout"
    assert [(leader.x, leader.y) for leader in text.Leaders.items] == [(20.0, 20.0)]
    assert text.framed() == "5" and text.at(10) == {"bold": 1, "frame": DIAMOND, "size": 5.0}
    assert text.text_writes == 0  # content first, formatting after, never rewritten
    assert data["sheet"] == "Sheet.2" and data["controls"]["leader"]["leaders"] == 1
    with pytest.raises(ObjectNotFound):
        tools.execute("catia_drawing_add_text", {"text": "x", "x": 0, "y": 0, "sheet": "Sheet.9"})


def test_add_text_validates_first_and_removes_the_text_when_styling_fails():
    front = make_view("Front View")
    tools, _, _, editor = setup(front)
    for bad in (
        {"text": ""}, {"text": "AB", "runs": [{"start": 0, "length": 1, "properties": {"bold": True}}]},
        {"text": "AB", "runs": [{"start": 2, "length": 2, "properties": {"bold": True}}]},
        {"text": "AB", "anchor": "centre"}, {"text": "AB", "frame": "hexagon"}, {"text": "AB", "font_size": -1},
        {"text": "AB", "leader": {"x": 1}},
    ):
        with pytest.raises(InvalidArgument):
            tools.execute("catia_drawing_add_text", {"x": 0, "y": 0, **bad})
    assert front.Texts.Count == 0

    # an enum without catBold: 'bold' cannot be named
    front.Texts.text_options = {"typelib": FakeTypeLib({"CatTextProperty": {"catItalic": 42}})}
    with pytest.raises(UnsupportedCapability) as error:
        tools.execute("catia_drawing_add_text", {"text": "AB", "x": 0, "y": 0, "format": {"bold": True}})
    assert error.value.modified is False and "removed again" in str(error.value)
    assert front.Texts.Count == 0 and len(editor.Selection.deleted) == 1


def test_add_flag_frames_only_the_intended_characters():
    """The misplaced diamond: frame the '5' of a longer note, 1-based."""
    front = make_view("Front View", ox=10.0, oy=10.0)
    _, conn, _, _ = setup(front)
    annotate = DrawingAnnotateTools(conn)
    data = ok(annotate.execute("catia_drawing_add_flag", {
        "view_name": "Front View", "text": "SEE NOTE 5", "sheet_x": 30, "sheet_y": 40, "frame_text": "5",
    }))
    text = front.Texts.items[-1]
    assert text.framed() == "5" and text.FrameType == 0  # not the whole text
    assert ("SetParameterOnSubString", BORDER, 10, 1, DIAMOND) in text.calls
    assert data["framed"] == {"whole_text": False, "start": 10, "length": 1, "text": "5"}
    assert data["format"]["runs"][-1]["properties"] == {"frame": "diamond"}

    ok(annotate.execute("catia_drawing_add_flag", {
        "view_name": "Front View", "text": "NOTE 12 APPLIES", "sheet_x": 30, "sheet_y": 50,
        "frame_start": 6, "frame_length": 2, "shape": "circle",
    }))
    assert front.Texts.items[-1].framed() == "12"
    # the whole text still uses the field-proven FrameType
    ok(annotate.execute("catia_drawing_add_flag", {"view_name": "Front View", "text": "5", "sheet_x": 1, "sheet_y": 1, "frame_text": "5"}))
    assert front.Texts.items[-1].FrameType == DIAMOND and front.Texts.items[-1].calls == []

    count = front.Texts.Count
    for bad in ({"frame_start": 0, "frame_length": 1}, {"frame_text": "7"}, {"frame_text": "E"},
                {"frame_text": "5", "frame_start": 10, "frame_length": 1}, {"frame_text": "5", "shape": "none"}):
        with pytest.raises(InvalidArgument):
            annotate.execute("catia_drawing_add_flag", {"view_name": "Front View", "text": "SEE NOTE 5", "sheet_x": 1, "sheet_y": 1, **bad})
    assert front.Texts.Count == count


def test_add_flag_range_frame_that_cannot_be_applied_is_rolled_back():
    front = make_view("Front View")
    front.Texts.text_options = {"typelib": FakeTypeLib({"CatTextProperty": {"catBold": 41}})}  # no catBorder
    _, conn, _, editor = setup(front)
    with pytest.raises(UnsupportedCapability) as error:
        DrawingAnnotateTools(conn).execute("catia_drawing_add_flag", {
            "view_name": "Front View", "text": "SEE NOTE 5", "sheet_x": 1, "sheet_y": 1, "frame_text": "5",
        })
    assert error.value.modified is False and front.Texts.Count == 0 and len(editor.Selection.deleted) == 1


# ── catia_drawing_read shows formatting, so a wipe is visible ──


def read_texts(conn, **args):
    result = DrawingReadTools(conn).execute("catia_drawing_read", {"sections": ["texts", "tables"], **args})
    assert result["ok"] and result["effects"]["modified"] is False
    return result


def test_drawing_read_returns_formatting_runs_and_shows_a_wipe():
    note = WipingText("Text.1", "SEE NOTE 5").style(10, 1, frame=DIAMOND)
    table = title_block()
    tools, conn, _, _ = setup(background=make_view("View.2", texts=[note], tables=[table]))
    before = read_texts(conn, view="background")["data"]["texts"][0]["texts"][0]
    assert before["format"]["runs"][-1] == {"start": 10, "length": 1, "text": "5", "properties": {"frame": "diamond"}}
    assert before["anchor"] == "top_left" and before["leaders"] == 0 and before["angle_deg"] == 0.0
    assert note.calls == [] and note.text_writes == 0

    tools.execute("catia_drawing_edit_text", {"text_index": 1, "text": "SEE NOTE 6", "preserve_format": False})
    after = read_texts(conn, view="background")["data"]["texts"][0]["texts"][0]
    assert after["format"]["uniform"] is True and after["format"]["runs"][0]["properties"] == {}

    cells = read_texts(conn, include_cell_formatting=True)["data"]["tables"][1]["tables"][0]["cell_formats"]
    assert {(c["row"], c["column"]) for c in cells} == {(1, 1), (2, 1)}
    assert cells[0]["format"]["whole_text"]["font_name"] == "DS ISO 1 (OpenType)"
    off = read_texts(conn, include_formatting=False)["data"]["texts"][1]["texts"][0]
    assert "format" not in off


def test_drawing_read_caps_formatting_and_says_so(monkeypatch):
    import catia_mcp.tools.drawing_read as read_module

    long_note = WipingText("Text.1", "N" * 50).style(40, 5, bold=1)
    stub = StubText("Text.2", "PLAIN")
    _, conn, _, _ = setup(background=make_view("View.2", texts=[long_note, stub, WipingText("Text.3", "LATER")]))
    result = read_texts(conn, format_max_chars=10)
    rows = result["data"]["texts"][1]["texts"]
    assert rows[0]["format"]["scanned"] == 10 and rows[0]["format"]["truncated"] is True
    assert rows[1]["format"]["scanned"] == 0 and "no formatting getters" in rows[1]["format"]["skipped"]
    monkeypatch.setattr(read_module, "FORMAT_BUDGET_CHARS", 10)
    result = read_texts(conn, format_max_chars=10)
    assert "budget" in result["data"]["texts"][1]["texts"][2]["format"]["skipped"]
    assert any("budget" in w for w in result["warnings"])
    with pytest.raises(InvalidArgument):
        DrawingReadTools(conn).execute("catia_drawing_read", {"format_max_chars": 0})


# ── views ──


def test_set_view_scale_lock_angle_name_and_update():
    front = make_view("Front View", generative=True)
    tools, *_ = setup(front)
    result = tools.execute("catia_drawing_set_view", {
        "view_name": "Front View", "scale": 0.5, "lock": True, "angle": 90, "name": "FRONT", "frame_visible": False,
    })
    data = ok(result)
    assert (front.Scale, front.LockStatus, front.Name, front.FrameVisualization) == (0.5, True, "FRONT", False)
    assert math.isclose(front.Angle, math.pi / 2)
    assert data["changed"][-1] == "lock"  # locked last
    assert data["before"]["scale"] == 1.0 and data["after"] == {
        "name": "FRONT", "x_mm": 0.0, "y_mm": 0.0, "scale": 0.5, "angle_deg": 90.0,
        "locked": True, "frame_visible": False,
    }
    assert front.GenerativeBehavior.updates == 1 and data["updated_with"] == "DrawingView.GenerativeBehavior.Update"
    same = tools.execute("catia_drawing_set_view", {"view_name": "FRONT", "scale": 0.5, "lock": True})
    assert same["ok"] and same["effects"]["modified"] is False


def test_set_view_failure_paths():
    front = make_view("Front View")
    del front.LockStatus
    tools, *_ = setup(front, make_view("Top View"))
    with pytest.raises(UnsupportedCapability, match="LockStatus") as error:
        tools.execute("catia_drawing_set_view", {"view_name": "Front View", "scale": 2, "lock": True})
    assert front.Scale == 1.0 and error.value.modified is False  # nothing changed
    for bad in ({}, {"scale": 0}, {"lock": "yes"}, {"name": " "}, {"name": "Top View"}):
        with pytest.raises(InvalidArgument):
            tools.execute("catia_drawing_set_view", {"view_name": "Front View", **bad})
    with pytest.raises(ObjectNotFound):
        tools.execute("catia_drawing_set_view", {"view_name": "Nope", "scale": 2})

    class Sticky(SimpleNamespace):
        def __setattr__(self, key, value):
            if key == "Scale" and "Scale" in self.__dict__:
                return
            super().__setattr__(key, value)

    stuck = Sticky(Name="Stuck", x=0.0, y=0.0, Scale=1.0, Angle=0.0, Texts=Texts(), Tables=Tables(), Dimensions=Coll())
    tools, *_ = setup(stuck)
    with pytest.raises(CATIAToolError) as error:
        tools.execute("catia_drawing_set_view", {"view_name": "Stuck", "scale": 2})
    assert error.value.code == "WRONG_GEOMETRY_EFFECT"


def test_update_view_sheet_drawing_and_fallbacks():
    front, top = make_view("Front View", generative=True), make_view("Top View", generative=True)
    tools, conn, sheets, _ = setup(front, top)
    data = ok(tools.execute("catia_drawing_update", {"view_name": "Front View", "force": True}))
    assert (front.GenerativeBehavior.forced, front.GenerativeBehavior.updates) == (1, 0)
    assert data["scope"] == "view" and data["method"] == "DrawingView.GenerativeBehavior.ForceUpdate"

    # No sheet-level call on this double: the views are regenerated one by one.
    result = tools.execute("catia_drawing_update", {"scope": "sheet"})
    data = ok(result)
    assert data["method"] == "per view" and data["per_view"]["views_updated"] == ["Front View", "Top View"]
    assert (front.GenerativeBehavior.updates, top.GenerativeBehavior.updates) == (1, 1)

    drawing = conn.app.ActiveEditor.ActiveObject
    calls = []
    drawing.Update = lambda: calls.append("drawing")
    assert ok(tools.execute("catia_drawing_update", {}))["method"] == "Drawing.Update" and calls == ["drawing"]
    sheets.Item(1).ForceUpdate = lambda: calls.append("sheet force")
    assert ok(tools.execute("catia_drawing_update", {"sheet": "Sheet.1", "force": True}))["method"] == "DrawingSheet.ForceUpdate"

    for bad in ({"scope": "view"}, {"scope": "page"}, {"scope": "drawing", "sheet": "Sheet.1"},
                {"scope": "sheet", "view_name": "Front View"}):
        with pytest.raises(InvalidArgument):
            tools.execute("catia_drawing_update", bad)


def test_update_without_any_update_call_is_unsupported():
    tools, *_ = setup(make_view("Sketch View"))  # no GenerativeBehavior, no Update
    with pytest.raises(CATIAToolError) as error:
        tools.execute("catia_drawing_update", {"view_name": "Sketch View"})
    assert error.value.code == "UNSUPPORTED_CAPABILITY" and error.value.modified is False
    with pytest.raises(CATIAToolError) as error:
        tools.execute("catia_drawing_update", {})
    assert error.value.code == "UNSUPPORTED_CAPABILITY"


def test_isometric_vectors_match_the_v5_reference_example():
    vectors = DraftingTools._isometric_vectors("+x+y+z")
    assert [round(v, 3) for v in vectors] == [-0.707, 0.707, 0.0, -0.408, -0.408, 0.816]
    for corner in ("-x+y+z", "+x-y-z", "-x-y-z"):
        h, v = DraftingTools._isometric_vectors(corner)[:3], DraftingTools._isometric_vectors(corner)[3:]
        assert math.isclose(sum(a * b for a, b in zip(h, v)), 0.0, abs_tol=1e-6)  # orthogonal
        assert math.isclose(sum(c * c for c in h), 1.0, abs_tol=1e-6) and v[2] > 0  # unit, Z up
    with pytest.raises(InvalidArgument):
        DraftingTools._isometric_vectors("top")


def test_add_isometric_view_on_v5_and_rollback():
    sheet = Sheet("Sheet.1")
    tools, *_ = setup_v5([sheet])
    data = ok(tools.execute("catia_drawing_add_isometric_view", {"x": 500, "y": 250, "scale": 0.5}))
    view = sheet.Views.items[-1]
    assert view.Name == "Isometric View" and (view.x, view.y, view.Scale) == (500.0, 250.0, 0.5)
    assert view.GenerativeBehavior.Document.Name == "Bracket.CATPart"
    assert [round(v, 3) for v in view.GenerativeBehavior.isometric[0]] == [-0.707, 0.707, 0.0, -0.408, -0.408, 0.816]
    assert view.GenerativeBehavior.updates == 1
    assert data["route"] == "GenerativeBehavior.DefineIsometricView" and data["views_on_sheet"] == 3

    sheet.Views.isometric = False  # a release without DefineIsometricView
    with pytest.raises(CATIAToolError) as error:
        tools.execute("catia_drawing_add_isometric_view", {})
    assert error.value.code == "UNSUPPORTED_CAPABILITY" and error.value.modified is False
    assert sheet.Views.Count == 3  # the empty view was removed again
    with pytest.raises(InvalidArgument):
        tools.execute("catia_drawing_add_isometric_view", {"view_from": "above"})


def test_add_isometric_view_on_3dexperience_refuses_an_unknown_factory_before_creating():
    tools, conn, sheets, _ = setup()
    sheets.Item(1).Views.DrawingDefineGenView = SimpleNamespace()  # no type information
    root = SimpleNamespace(Name="root", ReferenceRootOccurrenceOf=lambda: PLMObject(V_Name="100200 BRACKET"))
    conn.app.open_editor(
        make_part("Shape", rep=PLMObject(V_Name="100200 BRACKET shape")), "100200 BRACKET",
        services={"PLMProductService": SimpleNamespace(RootOccurrence=root)},
    )
    conn.app.Windows.Item(1).Activate()
    with pytest.raises(UnsupportedCapability, match="DefineIsometricView"):
        tools.execute("catia_drawing_add_isometric_view", {})
    assert sheets.Item(1).Views.Count == 2


# ── sheets ──


def test_sheet_add_activate_rename_delete():
    tools, _, sheets, _ = setup()
    data = ok(tools.execute("catia_drawing_add_sheet", {"name": "Details", "paper_size": "A3", "orientation": "landscape"}))
    added = sheets.Item(2)
    assert (added.Name, added.PaperSize, added.Orientation) == ("Details", 5, 1)
    assert data["sheets"] == ["Sheet.1", "Details"] and data["active_sheet"] == "Details"

    kept = ok(tools.execute("catia_drawing_add_sheet", {"activate": False}))
    assert kept["sheet"] == "Sheet.3" and kept["active_sheet"] == "Details"  # previous one put back

    ok(tools.execute("catia_drawing_activate_sheet", {"sheet": "Sheet.1"}))
    assert sheets.ActiveSheet.Name == "Sheet.1"
    again = tools.execute("catia_drawing_activate_sheet", {"sheet": "Sheet.1"})
    assert again["ok"] and again["effects"]["modified"] is False

    assert ok(tools.execute("catia_drawing_rename_sheet", {"sheet": "Details", "new_name": "Sections"}))["previous"] == "Details"
    assert sheets.Item(2).Name == "Sections"
    with pytest.raises(InvalidArgument):
        tools.execute("catia_drawing_rename_sheet", {"sheet": "Sections", "new_name": "Sheet.1"})
    with pytest.raises(InvalidArgument):
        tools.execute("catia_drawing_add_sheet", {"name": "Sheet.1"})
    with pytest.raises(ObjectNotFound):
        tools.execute("catia_drawing_activate_sheet", {"sheet": "Nope"})

    deleted = ok(tools.execute("catia_drawing_delete_sheet", {"sheet": "Sections"}))
    assert deleted["sheets"] == ["Sheet.1", "Sheet.3"] and deleted["deleted_content"]["user_views"] == 0


def test_delete_sheet_is_guarded():
    busy = Sheet("Sheet.2", [make_view("View.1"), make_view("View.2", texts=[WipingText("T", "NOTE")]), make_view("Front View")])
    tools, _, sheets, _ = setup(sheets=[Sheet("Sheet.1"), busy])
    with pytest.raises(CATIAToolError) as error:
        tools.execute("catia_drawing_delete_sheet", {"sheet": "Sheet.2"})
    assert error.value.code == "SHEET_NOT_EMPTY" and error.value.modified is False and sheets.Count == 2
    assert "1 user views" in str(error.value) and "1 texts" in str(error.value)
    ok(tools.execute("catia_drawing_delete_sheet", {"sheet": "Sheet.2", "allow_non_empty": True}))
    assert [s.Name for s in sheets.items] == ["Sheet.1"]
    with pytest.raises(InvalidArgument, match="only sheet"):
        tools.execute("catia_drawing_delete_sheet", {"sheet": "Sheet.1"})
    with pytest.raises(InvalidArgument):
        tools.execute("catia_drawing_delete_sheet", {})


def test_sheet_calls_missing_on_a_release_are_unsupported():
    tools, conn, _, _ = setup()
    drawing = conn.app.ActiveEditor.ActiveObject
    sheet = SimpleNamespace(Name="Sheet.1", Views=Coll([make_view("View.1"), make_view("View.2")]))
    other = SimpleNamespace(Name="Sheet.2", Views=Coll([make_view("View.1"), make_view("View.2")]))
    plain = Coll([sheet, other])
    plain.ActiveSheet = sheet
    drawing.Sheets = plain  # no Add / Remove / Activate
    for name, args in (
        ("catia_drawing_add_sheet", {}), ("catia_drawing_delete_sheet", {"sheet": "Sheet.2"}),
        ("catia_drawing_activate_sheet", {"sheet": "Sheet.2"}),
    ):
        with pytest.raises(UnsupportedCapability):
            tools.execute(name, args)
    assert plain.Count == 2


def test_write_tools_reach_a_named_sheet_without_activating_it():
    table = title_block()
    dim_value = DimValue(prefix="M")
    second = Sheet("Sheet.2", [
        make_view("View.1"), make_view("View.2", tables=[table], texts=[WipingText("Text.1", "A")]),
        make_view("Front View", dims=[Dim("Dim.1", dim_value)]),
    ])
    tools, _, sheets, _ = setup(sheets=[Sheet("Sheet.1"), second])
    ok(tools.execute("catia_drawing_set_table_cell", {"sheet": "Sheet.2", "row": 3, "column": 2, "text": "X"}))
    ok(tools.execute("catia_drawing_edit_text", {"sheet": "Sheet.2", "text_index": 1, "text": "B"}))
    ok(tools.execute("catia_drawing_set_dimension_text", {"sheet": "Sheet.2", "view_name": "Front View", "dimension_index": 1, "suffix": "H7"}))
    ok(tools.execute("catia_drawing_move_view", {"sheet": "Sheet.2", "view_name": "Front View", "x": 100, "y": 50}))
    front = second.Views.Item(3)
    assert table.GetCellString(3, 2) == "X" and second.Views.Item(2).Texts.Item(1).Text == "B"
    assert dim_value.current_ps == ("M", "H7") and (front.x, front.y) == (100.0, 50.0)
    assert sheets.ActiveSheet.Name == "Sheet.1"
    with pytest.raises(ObjectNotFound):  # the active sheet has no such view
        tools.execute("catia_drawing_move_view", {"view_name": "Front View", "x": 1, "y": 1})


# ── PDF export ──


def test_export_pdf_reports_capabilities_honestly_on_3dexperience(tmp_path):
    tools, _, sheets, _ = setup()
    probe = tools.execute("catia_drawing_export_pdf", {"probe_only": True})
    assert ok(probe)["capabilities"] == {"export_data": False, "print_to_file": False}
    assert probe["effects"]["modified"] is False
    target = tmp_path / "out.pdf"
    with pytest.raises(UnsupportedCapability, match="no ExportData") as error:
        tools.execute("catia_drawing_export_pdf", {"file_path": str(target)})
    assert error.value.modified is False and not target.exists()

    sheets.Item(1).PrintToFile = lambda path: Path(path).write_bytes(PDF)
    with pytest.raises(UnsupportedCapability, match="allow_print_fallback"):
        tools.execute("catia_drawing_export_pdf", {"file_path": str(target)})
    DraftingTools._PRINT_POLL, poll = 0.0, DraftingTools._PRINT_POLL
    try:
        result = tools.execute("catia_drawing_export_pdf", {"file_path": str(target), "allow_print_fallback": True})
    finally:
        DraftingTools._PRINT_POLL = poll
    data = ok(result)
    assert data["route"] == "DrawingSheet.PrintToFile" and data["experimental"] is True
    assert target.exists() and result["effects"]["modified"] is False and result["warnings"]


def test_export_pdf_through_exportdata_on_v5(tmp_path, monkeypatch):
    monkeypatch.setattr(DraftingTools, "_PRINT_POLL", 0.0)
    exported = []

    def export(path, fmt):
        exported.append((path, fmt))
        with open(path, "wb") as handle:
            handle.write(PDF)

    tools, *_ = setup_v5([Sheet("Sheet.1")], export=export)
    target = tmp_path / "sub" / "bracket.pdf"
    result = tools.execute("catia_drawing_export_pdf", {"file_path": str(target)})
    data = ok(result)
    assert exported == [(str(target), "pdf")] and data["route"] == "ExportData"
    assert data["files"][0]["pdf"] is True and data["files"][0]["text_layer"] is True
    assert result["effects"]["modified"] is False
    with pytest.raises(InvalidArgument, match="already exists"):
        tools.execute("catia_drawing_export_pdf", {"file_path": str(target)})
    ok(tools.execute("catia_drawing_export_pdf", {"file_path": str(target), "overwrite": True}))
    for bad in ({}, {"file_path": "relative.pdf"}, {"file_path": str(tmp_path / "x.dxf")}):
        with pytest.raises(InvalidArgument):
            tools.execute("catia_drawing_export_pdf", bad)


def test_export_pdf_failures_are_typed(tmp_path, monkeypatch):
    monkeypatch.setattr(DraftingTools, "_PRINT_POLL", 0.0)

    def refuses(path, fmt):
        raise RuntimeError("licence")

    tools, *_ = setup_v5([Sheet("Sheet.1")], export=refuses)
    with pytest.raises(CATIAToolError, match="licence") as error:
        tools.execute("catia_drawing_export_pdf", {"file_path": str(tmp_path / "a.pdf")})
    assert error.value.modified is False
    tools, *_ = setup_v5([Sheet("Sheet.1")], export=lambda path, fmt: None)  # returns, writes nothing
    with pytest.raises(CATIAToolError) as error:
        tools.execute("catia_drawing_export_pdf", {"file_path": str(tmp_path / "b.pdf"), "timeout": 0})
    assert error.value.code == "FEATURE_NO_EFFECT"


# ── other restructured tools ──


def test_add_table_is_structured_and_refuses_cells_that_do_not_fit():
    front = make_view("Front View")
    tools, *_ = setup(front)
    data = ok(tools.execute("catia_drawing_add_table", {
        "x": 5, "y": 6, "rows": 2, "columns": 2, "cells": [["ITEM", "QTY"], ["1", ""]], "column_widths": [10, 20],
    }))
    table = front.Tables.items[-1]
    assert table.cells == {(1, 1): "ITEM", (1, 2): "QTY", (2, 1): "1"} and table.widths == {1: 10.0, 2: 20.0}
    assert [c["read_back"] for c in data["cells"]] == ["ITEM", "QTY", "1"]
    for bad in ({"cells": [["a", "b", "c"]]}, {"cells": [["a"], ["b"], ["c"]]}, {"column_widths": [1, 2, 3]}, {"rows": 0}):
        with pytest.raises(InvalidArgument):
            tools.execute("catia_drawing_add_table", {"x": 0, "y": 0, "rows": 2, "columns": 2, **bad})
    assert front.Tables.Count == 1


def test_missing_drawing_is_a_typed_error_on_v5():
    conn = CATIAConnection(platform=PLATFORM_V5)
    conn.app = SimpleNamespace(Caption="CATIA V5", ActiveDocument=None, Documents=Coll([]))
    conn.platform = PLATFORM_V5
    with pytest.raises(ObjectNotFound):
        DraftingTools(conn).execute("catia_drawing_edit_text", {"text_index": 1, "x": 1})


def test_font_read_back_mismatch_is_a_warning_because_the_getter_is_the_unverified_side():
    class OddGetter(WipingText):
        def GetFontSize(self, start, length):
            return 0.0  # a getter that does not report what the proven setter wrote

    note = OddGetter("Text.1", "DRAFT")
    tools, *_ = setup(background=make_view("View.2", texts=[note]))
    result = tools.execute("catia_drawing_edit_text", {"text_index": 1, "font_size": 7})
    assert result["ok"] and note.font_sizes == [(0, 0, 7.0)]
    assert any("font getters are unverified" in w for w in result["warnings"])
    result = tools.execute("catia_drawing_format_text", {"text_index": 1, "whole_text": True, "font_size": 5})
    assert result["ok"] and any("font_size reads 0.0" in w for w in result["warnings"])


def test_add_text_com_failure_removes_the_text_and_reports_what_happened():
    class BrokenFrame(WipingText):
        FrameType = property(lambda self: 0, lambda self, value: (_ for _ in ()).throw(RuntimeError("E_FAIL")))

    front = make_view("Front View")
    front.Texts.Add = lambda text, x, y: front.Texts.append(BrokenFrame("Text.1", text, x, y)) or front.Texts.items[-1]
    tools, _, _, editor = setup(front)
    with pytest.raises(CATIAToolError, match="removed again") as error:
        tools.execute("catia_drawing_add_text", {"text": "5", "x": 0, "y": 0, "frame": "diamond"})
    assert error.value.modified is False and front.Texts.Count == 0 and len(editor.Selection.deleted) == 1

    plain = make_view("Plain View")
    plain.Texts.Add = lambda text, x, y: plain.Texts.append(StubText("Text.1", text)) or plain.Texts.items[-1]
    tools, *_ = setup(plain)
    with pytest.raises(UnsupportedCapability, match="Leaders"):
        tools.execute("catia_drawing_add_text", {"text": "5", "x": 0, "y": 0, "leader": {"x": 1, "y": 1}})
    assert plain.Texts.Count == 0
    # a plain text needs none of it
    assert ok(tools.execute("catia_drawing_add_text", {"text": "5", "x": 1, "y": 2}))["format"] is None


def test_detail_sheet_needs_adddetail_and_3dx_export_uses_an_exporting_active_document(tmp_path, monkeypatch):
    monkeypatch.setattr(DraftingTools, "_PRINT_POLL", 0.0)
    tools, conn, sheets, _ = setup()
    with pytest.raises(UnsupportedCapability, match="AddDetail"):
        tools.execute("catia_drawing_add_sheet", {"detail": True})
    assert sheets.Count == 1
    sheets.AddDetail = sheets.Add
    assert ok(tools.execute("catia_drawing_add_sheet", {"detail": True, "name": "Symbols"}))["detail"] is True

    # A 3DEXPERIENCE release whose ActiveDocument exports while the drawing is active.
    conn.app.ActiveDocument = SimpleNamespace(ExportData=lambda path, fmt: Path(path).write_bytes(PDF))
    probe = ok(tools.execute("catia_drawing_export_pdf", {"probe_only": True}))
    assert probe["capabilities"]["export_data"] is True
    data = ok(tools.execute("catia_drawing_export_pdf", {"file_path": str(tmp_path / "dx.pdf")}))
    assert data["route"] == "ExportData" and (tmp_path / "dx.pdf").exists()
