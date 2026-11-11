"""Regression tests for four silent-loss defects of the safe text layer.

  1. texts longer than the read cap lost every format past it on an edit;
  2. a property whose read failed once was dropped from the snapshot, wiped
     and reported as preserved;
  3. CATIA_MCP_CATTEXTPROPERTY replaced the property table, narrowing what
     an edit preserves;
  4. text appended after a framed character inherited the frame.

In-memory doubles only (tests/fakes_drawing.py): these prove orchestration,
not live CATIA behaviour.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from catia_mcp import drawing_text as dt
from catia_mcp.errors import UnsupportedCapability
from tests.fakes import PLMObject, make_part
from tests.fakes_drawing import (
    FAKE_TEXT_PROPERTIES,
    REAL_TEXT_PROPERTIES,
    FakeTypeLib,
    WipingTable,
    WipingText,
)
from tests.test_drawing_overhaul import make_view, ok, setup

BORDER = FAKE_TEXT_PROPERTIES["catBorder"]
BOLD = FAKE_TEXT_PROPERTIES["catBold"]
DIAMOND = 5
RED = dt.color_to_code("#FF0000")


@pytest.fixture(autouse=True)
def _fresh_enum_cache(monkeypatch):
    monkeypatch.delenv(dt.ENV_OVERRIDE, raising=False)
    dt.reset_cache()
    yield
    dt.reset_cache()


def long_note(length: int = 468, flag_at: int = 461) -> WipingText:
    """A general-notes block with a framed flag number past character 400."""
    body = ("1. PLACEHOLDER GENERAL NOTE TEXT. " * 20)[:length]
    body = body[:flag_at - 1] + "5" + body[flag_at:]
    return WipingText("Text.1", body).style(flag_at, 1, frame=DIAMOND)


# ── 1. long texts ──


def test_long_text_keeps_formatting_past_character_400():
    text = long_note()
    edited = text.Text.replace("1. ", "1) ", 1)
    report = dt.set_text_preserving(text, edited, "match")
    assert text.Text == edited
    assert text.at(461) == {"frame": DIAMOND} and text.framed() == "5"
    assert report["format_preserved"] is True and report["truncated"] is False
    assert report["format_after"]["scanned"] == 468


def test_a_longer_new_text_is_scanned_to_its_end():
    text = WipingText("Text.1", "A" * 399 + "5").style(400, 1, frame=DIAMOND)
    report = dt.set_text_preserving(text, "PREFIX " + text.Text, "match")
    assert text.framed() == "5" and text.at(407) == {"frame": DIAMOND}
    assert report["format_preserved"] is True and report["format_after"]["truncated"] is False


def test_text_above_the_write_ceiling_is_refused_before_writing(monkeypatch):
    monkeypatch.setattr(dt, "WRITE_MAX_CHARS", 50)
    text = WipingText("Text.1", "X" * 60).style(55, 1, frame=DIAMOND)
    with pytest.raises(UnsupportedCapability, match="Nothing was written") as error:
        dt.set_text_preserving(text, "Y" * 60)
    assert text.Text == "X" * 60 and text.text_writes == 0 and text.framed() == "X"
    assert error.value.modified is False
    # the explicit opt-out still writes, and says so
    report = dt.set_text_preserving(text, "Y" * 60, preserve=False)
    assert text.Text == "Y" * 60 and report["format_preserved"] is None


def test_edit_text_tool_keeps_a_flag_frame_in_a_long_note():
    note = long_note()
    tools, *_ = setup(background=make_view("View.2", texts=[note]))
    edited = note.Text.replace("1. ", "1) ", 1)
    result = tools.execute("catia_drawing_edit_text", {"text_index": 1, "text": edited})
    data = ok(result)
    assert note.framed() == "5" and note.at(461) == {"frame": DIAMOND}
    assert data["content"]["format_preserved"] is True
    assert not any("characters were scanned" in w for w in result["warnings"])


def test_set_table_cell_tool_keeps_a_frame_in_a_long_cell():
    table = WipingTable("Notes")
    table.SetCellString(1, 1, "N" * 429 + "5" + "N" * 20)
    cell = table.GetCellObject(1, 1).style(430, 1, frame=DIAMOND)
    tools, *_ = setup(background=make_view("View.2", tables=[table]))
    result = tools.execute("catia_drawing_set_table_cell", {
        "row": 1, "column": 1, "text": "M" + "N" * 428 + "5" + "N" * 20,
    })
    data = ok(result)
    assert cell.framed() == "5" and cell.at(430) == {"frame": DIAMOND}
    assert data["cells"][0]["format_preserved"] is True
    assert "formatting kept" in result["message"]


def test_set_table_cell_never_says_kept_when_a_cell_was_not_preserved(monkeypatch):
    table = WipingTable("Notes")
    table.SetCellString(1, 1, "X" * 60)
    cell = table.GetCellObject(1, 1).style(55, 1, frame=DIAMOND)
    tools, *_ = setup(background=make_view("View.2", tables=[table]))
    monkeypatch.setattr(dt, "WRITE_MAX_CHARS", 50)
    with pytest.raises(UnsupportedCapability, match="Nothing was written"):
        tools.execute("catia_drawing_set_table_cell", {"row": 1, "column": 1, "text": "Y" * 60})
    assert table.GetCellString(1, 1) == "X" * 60 and cell.framed() == "X"
    result = tools.execute("catia_drawing_set_table_cell", {
        "row": 1, "column": 1, "text": "Y" * 60, "preserve_format": False,
    })
    assert "formatting kept" not in result["message"]

    # A truncated report must never pass as a success (defence in depth).
    from catia_mcp.tools.drawing import DraftingTools

    truncated = {
        "not_replayed": [], "whole_text_not_restored": {}, "truncated": True,
        "format_preserved": False, "format_after": {"scanned": 400, "length": 468},
    }
    lost = DraftingTools._lost(truncated)
    assert len(lost) == 1 and "400" in lost[0]
    # preserve_format=false is an explicit choice, not a loss to report
    assert DraftingTools._lost({**truncated, "format_preserved": None}) == []


def test_set_table_cell_does_not_say_kept_for_an_unreadable_property():
    cls = flaky(BORDER, 0, -1)
    table = WipingTable("Notes")
    table.cell_objects[(1, 1)] = cls("cell11", "REV A", table=table, cell=(1, 1)).style(5, 1, frame=DIAMOND, bold=1)
    tools, *_ = setup(background=make_view("View.2", tables=[table]))
    result = tools.execute("catia_drawing_set_table_cell", {"row": 1, "column": 1, "text": "REV B"})
    assert "formatting kept" not in result["message"]
    assert result["data"]["cells"][0]["format_preserved"] is False
    assert "frame" in result["data"]["cells"][0]["unreadable"]
    assert any("could not be read" in w for w in result["warnings"])


def test_link_attribute_tool_keeps_formatting_of_a_long_cell():
    value = "P" * 429 + "5" + "P" * 20
    reference = PLMObject(V_Name="100200 BRACKET", V_Description=value)
    table = WipingTable("TitleBlock")
    table.SetCellString(2, 2, "Q" * 429 + "5" + "Q" * 20)
    cell = table.GetCellObject(2, 2).style(430, 1, frame=DIAMOND)
    tools, conn, _, _ = setup(background=make_view("View.2", tables=[table]))
    root = SimpleNamespace(Name="root", ReferenceRootOccurrenceOf=lambda: reference)
    conn.app.open_editor(
        make_part("Shape", rep=PLMObject(V_Name="100200 BRACKET shape")), "100200 BRACKET",
        services={"PLMProductService": SimpleNamespace(RootOccurrence=root)},
    )
    conn.app.Windows.Item(1).Activate()
    data = ok(tools.execute("catia_drawing_link_attribute", {"attribute": "V_Description", "row": 2, "column": 2}))
    assert table.GetCellString(2, 2) == value
    assert cell.framed() == "5" and cell.at(430) == {"frame": DIAMOND}
    assert data["content"]["format_preserved"] is True


# ── 2. a read that fails during the snapshot ──


def flaky(param: int | None, position: int, failures: int, member: str = "GetParameterOnSubString"):
    """A WipingText whose read of one property at one position raises
    `failures` times (-1 = always; position 0 = at every position)."""

    class Flaky(WipingText):
        left = failures

        def _maybe_fail(self, start):
            if (position in (0, start)) and type(self).left != 0:
                type(self).left -= 1
                raise RuntimeError("RPC_E_CALL_REJECTED")

        def GetParameterOnSubString(self, p, start, length):
            if member == "GetParameterOnSubString" and p == param and length == 1:
                self._maybe_fail(start)
            return super().GetParameterOnSubString(p, start, length)

        def GetFontSize(self, start, length):
            if member == "GetFontSize" and length == 1:
                self._maybe_fail(start)
            return super().GetFontSize(start, length)

    return Flaky


def flag_note(cls) -> WipingText:
    return cls("Text.1", "NOTE 5 SEE X").style(6, 1, frame=DIAMOND, bold=1)


def test_a_transient_read_failure_is_retried_and_the_frame_survives():
    text = flag_note(flaky(BORDER, 7, 1))
    report = dt.set_text_preserving(text, "NOTE 5 SEE Y", "match")
    assert text.at(6) == {"frame": DIAMOND, "bold": 1}
    assert report["format_preserved"] is True and report["unreadable"] == {}


def test_a_persistent_mid_text_read_failure_refuses_before_writing():
    text = flag_note(flaky(BORDER, 7, -1))
    with pytest.raises(UnsupportedCapability, match="Nothing was written") as error:
        dt.set_text_preserving(text, "NOTE 5 SEE Y", "match")
    assert "frame" in str(error.value) and "character 7" in str(error.value)
    assert text.text_writes == 0 and text.Text == "NOTE 5 SEE X"
    assert text.at(6) == {"frame": DIAMOND, "bold": 1}
    # the caller can still accept the loss explicitly
    report = dt.set_text_preserving(text, "NOTE 5 SEE Y", preserve=False)
    assert text.Text == "NOTE 5 SEE Y" and report["format_preserved"] is None


def test_a_property_unreadable_everywhere_is_reported_not_called_preserved():
    text = flag_note(flaky(BORDER, 0, -1))
    report = dt.set_text_preserving(text, "NOTE 5 SEE Y", "match")
    assert text.Text == "NOTE 5 SEE Y" and text.at(6) == {"bold": 1}  # bold is still replayed
    assert report["format_preserved"] is False
    assert "frame" in report["unreadable"]
    assert any("frame" in w and "could not be read" in w for w in report["warnings"])


def test_font_size_read_failures_follow_the_same_rules():
    def sized(cls):
        return cls("Text.1", "NOTE 5 SEE X").style(6, 1, size=7.0)

    text = sized(flaky(None, 7, 1, "GetFontSize"))
    report = dt.set_text_preserving(text, "NOTE 5 SEE Y", "match")
    assert text.at(6) == {"size": 7.0} and report["format_preserved"] is True

    text = sized(flaky(None, 7, -1, "GetFontSize"))
    with pytest.raises(UnsupportedCapability, match="font_size"):
        dt.set_text_preserving(text, "NOTE 5 SEE Y", "match")
    assert text.text_writes == 0 and text.at(6) == {"size": 7.0}

    text = sized(flaky(None, 0, -1, "GetFontSize")).style(1, 4, bold=1)
    report = dt.set_text_preserving(text, "NOTE 5 SEE Y", "match")
    assert text.at(1) == {"bold": 1} and report["format_preserved"] is False
    assert "font_size" in report["unreadable"]


def test_a_mid_text_failure_is_not_hidden_without_a_type_library():
    cls = flaky(REAL_TEXT_PROPERTIES["catBorder"], 7, -1)
    text = cls("Text.1", "NOTE 5 SEE X", typelib=None).style(6, 1, frame=DIAMOND)
    with pytest.raises(UnsupportedCapability, match="Nothing was written"):
        dt.set_text_preserving(text, "NOTE 5 SEE Y", "match")
    assert text.text_writes == 0 and text.framed() == "5"


def test_a_read_only_snapshot_reports_the_unreadable_property():
    text = flag_note(flaky(BORDER, 7, -1))
    fmt = dt.snapshot_format(text, read_only=True)
    assert "frame" in fmt.unreadable and fmt.unreadable_at == {"frame": 7}
    data = fmt.to_dict()
    assert list(data["unreadable"]) == ["frame"]
    assert "RPC_E_CALL_REJECTED" in data["unreadable"]["frame"]
    assert dt.snapshot_format(flag_note(WipingText)).to_dict()["unreadable"] == {}


def test_edit_text_tool_refuses_a_text_with_a_failing_read():
    note = flag_note(flaky(BORDER, 7, -1))
    tools, *_ = setup(background=make_view("View.2", texts=[note]))
    with pytest.raises(UnsupportedCapability, match="preserve_format=false"):
        tools.execute("catia_drawing_edit_text", {"text_index": 1, "text": "NOTE 5 SEE Y"})
    assert note.Text == "NOTE 5 SEE X" and note.framed() == "5"


def test_edit_text_tool_surfaces_an_unreadable_property():
    note = flag_note(flaky(BORDER, 0, -1))
    tools, *_ = setup(background=make_view("View.2", texts=[note]))
    result = tools.execute("catia_drawing_edit_text", {"text_index": 1, "text": "NOTE 5 SEE Y"})
    assert result["data"]["content"]["format_preserved"] is False
    assert "frame" in result["data"]["content"]["unreadable"]
    assert any("could not be read" in w for w in result["warnings"])


# ── 3. the environment override merges ──


@pytest.mark.parametrize("with_typelib", [True, False])
def test_partial_override_does_not_narrow_preservation(monkeypatch, with_typelib):
    border = BORDER if with_typelib else REAL_TEXT_PROPERTIES["catBorder"]
    monkeypatch.setenv(dt.ENV_OVERRIDE, f"catBorder={border}")
    options = {} if with_typelib else {"typelib": None}
    text = WipingText("Text.1", "SEE NOTE 5", **options).style(10, 1, frame=DIAMOND).style(1, 3, bold=1, color=RED)
    report = dt.set_text_preserving(text, "SEE NOTE 7")
    assert text.framed() == "7"
    assert text.at(1) == {"bold": 1, "color": RED}
    assert report["enum_source"] == dt.SOURCE_ENV and report["format_preserved"] is True
    assert report["unreadable"] == {}
    written = [(call[1], call[2]) for call in text.calls]
    assert len(written) == len(set(written))  # no id replayed twice under two keys
    assert {"property": "frame", "start": 10, "length": 1, "value": "diamond"} in report["replayed"]


def test_override_merges_over_the_confirmed_defaults(monkeypatch):
    """No type library: the override corrects the R428 values it names and
    every other member keeps its confirmed value (no numeric scan: it would
    replay catParagraph, which inserts line breaks)."""
    monkeypatch.setenv(dt.ENV_OVERRIDE, f"catBorder={BORDER}")
    answers_to = {**REAL_TEXT_PROPERTIES, "catBorder": BORDER}  # this CATIA differs in one member
    table = dt.property_table(WipingText("T", "X", typelib=None, ids=answers_to))
    assert table.source == dt.SOURCE_ENV
    assert table.ids["frame"] == BORDER and table.ids["bold"] == REAL_TEXT_PROPERTIES["catBold"]
    assert table.members == {**REAL_TEXT_PROPERTIES, "catBorder": BORDER}
    assert not any(key.startswith("param_") for key in table.ids)
    text = WipingText("Text.1", "SEE NOTE 5", typelib=None, ids=answers_to).style(1, 3, bold=1)
    report = dt.set_text_preserving(text, "SEE NOTE 7")
    assert text.at(1) == {"bold": 1} and report["format_preserved"] is True


def test_override_corrects_a_wrong_type_library_value(monkeypatch):
    wrong = FakeTypeLib({"CatTextProperty": {**FAKE_TEXT_PROPERTIES, "catBold": 99}})
    monkeypatch.setenv(dt.ENV_OVERRIDE, f"catbold={BOLD}")  # member names are case-insensitive
    text = WipingText("Text.1", "SEE NOTE 5", typelib=wrong, ids=FAKE_TEXT_PROPERTIES)
    text.style(1, 3, bold=1).style(10, 1, frame=DIAMOND)
    table = dt.property_table(text)
    assert table.ids["bold"] == BOLD and table.ids["frame"] == BORDER
    assert table.members["catBold"] == BOLD and "catbold" not in table.members
    dt.set_text_preserving(text, "SEE NOTE 7")
    assert text.at(1) == {"bold": 1} and text.framed() == "7"


def test_unknown_named_property_hint_says_the_override_adds():
    text = WipingText("Text.1", "SEE NOTE 5", typelib=FakeTypeLib({"CatTextProperty": {"catItalic": 42}}))
    with pytest.raises(UnsupportedCapability, match="adds to") as error:
        dt.apply_format(text, 1, 3, {"bold": True})
    assert dt.ENV_OVERRIDE in str(error.value)


# ── 4. new characters do not inherit a frame ──


@pytest.mark.parametrize("mapping", ["match", "prefix"])
def test_appended_text_does_not_inherit_a_frame(mapping):
    text = WipingText("Text.1", "SEE FLAG 5").style(10, 1, frame=DIAMOND)
    report = dt.set_text_preserving(text, "SEE FLAG 5 ON SHEET 2", mapping)
    assert text.framed() == "5"
    assert report["format_preserved"] is True
    assert report["inherited"] == [{"start": 11, "length": 11, "from": 10}]
    assert any("11..21" in w and "frame" in w for w in report["warnings"])


def test_text_inserted_before_a_framed_first_character_is_not_framed():
    text = WipingText("Text.1", "5 PLACES").style(1, 1, frame=DIAMOND)
    report = dt.set_text_preserving(text, "SEE 5 PLACES", "match")
    assert text.framed() == "5"
    assert report["inherited"] == [{"start": 1, "length": 4, "from": 5}]


def test_appended_text_still_inherits_weight_and_font():
    text = WipingText("Text.1", "SEE FLAG 5").style(10, 1, frame=DIAMOND, bold=1, font="ISO", size=5.0)
    report = dt.set_text_preserving(text, "SEE FLAG 5 ON", "match")
    assert text.framed() == "5"
    assert all(text.at(i) == {"bold": 1, "font": "ISO", "size": 5.0} for i in (11, 12, 13))
    assert report["format_preserved"] is True
    # no frame next to the new characters: listed, but nothing to warn about
    plain = WipingText("Text.1", "NOTE").style(4, 1, bold=1)
    report = dt.set_text_preserving(plain, "NOTES", "match")
    assert plain.at(5) == {"bold": 1}
    assert report["inherited"] == [{"start": 5, "length": 1, "from": 4}]
    assert not any("frame" in w for w in report["warnings"])


def test_map_format_keeps_its_return_shape():
    old = [{"frame": DIAMOND, "bold": 1}]
    target = dt.map_format(old, "5", "5 X", "match")
    assert target == [{"frame": DIAMOND, "bold": 1}, {"frame": 0, "bold": 1}, {"frame": 0, "bold": 1}]
    assert old == [{"frame": DIAMOND, "bold": 1}]  # the source rows are not mutated
    assert dt.map_format(old, "5", "5 X", "prefix") == target


def test_a_replacement_that_widens_a_frame_is_flagged():
    text = WipingText("Text.1", "NOTE 5").style(6, 1, frame=DIAMOND)
    report = dt.set_text_preserving(text, "NOTE 12", "match")
    assert text.framed() == "12"  # the replacement takes the format of what it replaced
    assert any("frame" in w and "2 character(s)" in w for w in report["warnings"])


def test_edit_text_tool_does_not_extend_a_flag_frame_onto_appended_words():
    note = WipingText("Text.1", "SEE FLAG 5").style(10, 1, frame=DIAMOND)
    tools, *_ = setup(background=make_view("View.2", texts=[note]))
    result = tools.execute("catia_drawing_edit_text", {"text_index": 1, "text": "SEE FLAG 5 ON SHEET 2"})
    data = ok(result)
    assert note.framed() == "5"
    framed = [r for r in data["content"]["format_after"]["runs"] if r["properties"].get("frame")]
    assert [(r["start"], r["length"], r["text"]) for r in framed] == [(10, 1, "5")]
    assert data["content"]["inherited"] == [{"start": 11, "length": 11, "from": 10}]
    assert any("frame" in w for w in result["warnings"])
