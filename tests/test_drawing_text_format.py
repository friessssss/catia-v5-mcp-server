"""Offline tests for catia_mcp.drawing_text, the safe text layer.

The doubles (tests/fakes_drawing.py) model what was measured live on R428 SP6
(2026-11-10): a content write wipes every character property, substring
positions are 1-based, a start of 0 is the whole text and a position past the
end answers for the last character. They prove orchestration and the
position arithmetic, not live CATIA behaviour.
"""

from __future__ import annotations

import pytest

from catia_mcp import drawing_text as dt
from catia_mcp.errors import InvalidArgument, UnsupportedCapability
from tests.fakes_drawing import (
    DEFAULT_FONT,
    FAKE_TEXT_PROPERTIES,
    REAL_TEXT_PROPERTIES,
    FakeTypeLib,
    StubText,
    WipingTable,
    WipingText,
)

BORDER = FAKE_TEXT_PROPERTIES["catBorder"]
BOLD = FAKE_TEXT_PROPERTIES["catBold"]
DIAMOND = 5


@pytest.fixture(autouse=True)
def _fresh_enum_cache(monkeypatch):
    monkeypatch.delenv(dt.ENV_OVERRIDE, raising=False)
    dt.reset_cache()
    yield
    dt.reset_cache()


def note(text="SEE NOTE 5", **options) -> WipingText:
    return WipingText("Text.1", text, **options)


# ── the double itself models the finding ──


def test_double_wipes_on_content_write_and_is_one_based():
    text = note().style(10, 1, frame=DIAMOND)
    text.FrameType = 3
    assert text.framed() == "5"
    text.Text = "SEE NOTE 5"
    assert text.framed() == "" and text.FrameType == 3  # characters wiped, whole-text frame kept
    text.SetParameterOnSubString(BORDER, 3, 2, 1)
    assert text.framed() == "E "  # 1-based: characters 3 and 4
    text.SetParameterOnSubString(BORDER, 0, 0, 0)
    text.SetParameterOnSubString(BORDER, 0, 1, DIAMOND)  # a start of 0 is the whole text
    assert text.framed() == "SEE NOTE 5"
    text.SetParameterOnSubString(BORDER, 0, 0, 0)
    text.SetParameterOnSubString(BORDER, 10, 1, DIAMOND)
    assert text.GetParameterOnSubString(BORDER, 11, 1) == DIAMOND  # past the end: the last character
    assert text.GetParameterOnSubString(BORDER, 0, 0) == 0  # mixed
    text.SetParameterOnSubString(BORDER, 11, 1, 0)  # past the end: nothing, no error
    assert text.framed() == "5"
    with pytest.raises(RuntimeError):
        text.WrappingWidth  # noqa: B018 - the read raises on a default text


# ── CatTextProperty resolution ──


def test_property_values_come_from_the_type_library_not_from_constants():
    table = dt.property_table(note())
    assert table.source == dt.SOURCE_TYPELIB
    assert table.ids["bold"] == FAKE_TEXT_PROPERTIES["catBold"]
    assert table.ids["frame"] == BORDER
    assert table.ids["strikethrough"] == FAKE_TEXT_PROPERTIES["catStrikethrough"]
    assert table.ids["catKerning"] == FAKE_TEXT_PROPERTIES["catKerning"]  # unnamed members keep theirs
    # Not per-character values: never among the replayed ids.
    assert not {"catParagraph", "catPlain", "catAlignment", "catFontSize", "catFontName"} & set(table.ids)
    assert table.special["catparagraph"] == FAKE_TEXT_PROPERTIES["catParagraph"]

    dt.reset_cache()
    other = FakeTypeLib({"CatTextProperty": {"catBold": 7, "catBorder": 9}})
    assert dt.property_table(note(typelib=other)).ids == {"bold": 7, "frame": 9}


def test_environment_override_and_confirmed_defaults(monkeypatch):
    # The override corrects or adds members; the rest of the type library stays.
    monkeypatch.setenv(dt.ENV_OVERRIDE, "catBold=3, catBorder=12")
    table = dt.property_table(note())
    assert table.source == dt.SOURCE_ENV
    assert (table.ids["bold"], table.ids["frame"]) == (3, 12)
    assert table.ids["color"] == FAKE_TEXT_PROPERTIES["catColor"]
    assert table.ids["catKerning"] == FAKE_TEXT_PROPERTIES["catKerning"]
    assert set(table.members) == set(FAKE_TEXT_PROPERTIES)
    monkeypatch.setenv(dt.ENV_OVERRIDE, '{"catItalic": 4}')
    table = dt.property_table(note())
    assert table.ids["italic"] == 4 and table.ids["bold"] == BOLD
    monkeypatch.setenv(dt.ENV_OVERRIDE, "catBold=three")
    with pytest.raises(InvalidArgument):
        dt.property_table(note())
    monkeypatch.delenv(dt.ENV_OVERRIDE)
    dt.reset_cache()  # forget the type library read above
    # No type library: the values of the R428 SP6 type library (confirmed live).
    default = dt.property_table(note(typelib=None))
    assert default.source == dt.SOURCE_DEFAULT
    assert default.members == REAL_TEXT_PROPERTIES == dt.R428_TEXT_PROPERTIES
    assert (default.ids["bold"], default.ids["frame"], default.ids["color"]) == (0, 12, 10)
    assert default.special == {
        "catfontsize": 7, "catparagraph": 8, "catplain": 9, "catfontname": 11, "catalignment": 13,
    }
    # A member of a later release is reported, never replayed blindly.
    dt.reset_cache()
    later = dt.property_table(note(typelib=FakeTypeLib({"CatTextProperty": {"catBold": 1, "catSparkle": 2}})))
    assert later.ids == {"bold": 1} and later.unknown == {"catSparkle": 2}


# ── snapshot ──


def test_snapshot_coalesces_one_based_runs():
    text = note().style(1, 3, bold=1).style(10, 1, frame=DIAMOND, color=dt.color_to_code("#FF0000"))
    fmt = dt.snapshot_format(text)
    assert [(r["start"], r["length"], r["text"]) for r in fmt.runs()] == [
        (1, 3, "SEE"), (4, 6, " NOTE "), (10, 1, "5"),
    ]
    data = fmt.to_dict()
    assert data["runs"][0]["properties"] == {"bold": True}
    assert data["runs"][1]["properties"] == {}
    assert data["runs"][2]["properties"] == {"frame": "diamond", "color": "#FF0000"}
    assert data["whole_text"]["font_name"] == DEFAULT_FONT and data["whole_text"]["font_size"] == 3.5
    assert data["uniform"] is False and data["truncated"] is False
    assert data["enum_source"] == dt.SOURCE_TYPELIB and data["unsupported"] == []
    assert text.calls == [] and text.text_writes == 0  # a snapshot writes nothing


def test_snapshot_caps_long_texts_and_reports_missing_members():
    fmt = dt.snapshot_format(note("X" * 30).style(25, 2, bold=1), max_chars=10)
    assert (fmt.scanned, fmt.length, fmt.truncated) == (10, 30, True)
    stub = dt.snapshot_format(StubText("s", "abc"))
    assert "GetParameterOnSubString" in stub.missing and not stub.can_preserve
    assert stub.runs() == [{"start": 1, "length": 3, "text": "abc", "properties": {}}]
    reader_only = dt.snapshot_format(StubText("s", "abc"), read_only=True)
    assert all(member.startswith("Get") for member in reader_only.missing)


# ── apply_format: 1-based validation ──


def test_frame_lands_on_the_intended_character():
    """The diamond case: the '5' of 'SEE NOTE 5' is character 10 (1-based)."""
    text = note()
    report = dt.apply_format(text, 10, 1, {"frame": "diamond"})
    assert text.framed() == "5"
    assert text.calls == [("SetParameterOnSubString", BORDER, 10, 1, DIAMOND)]
    assert report["range"] == {"whole_text": False, "start": 10, "length": 1, "text": "5"}
    assert report["applied"] == [{"property": "frame", "value": "diamond", "verified": True}]
    # What a 0-based index (9) did live: the frame one character early.
    early = note()
    dt.apply_format(early, 9, 1, {"frame": "diamond"})
    assert early.framed() == " "


@pytest.mark.parametrize(("start", "length"), [(0, 1), (0, 0), (-1, 2), (1, 0), (10, 2), (11, 1), (1.5, 1), (True, 1)])
def test_bad_ranges_are_refused_before_any_write(start, length):
    text = note()
    with pytest.raises(InvalidArgument):
        dt.apply_format(text, start, length, {"bold": True})
    assert text.calls == []


def test_whole_text_is_an_explicit_option_not_a_magic_zero():
    text = note()
    report = dt.apply_format(text, properties={"bold": True, "font_size": 5}, whole_text=True)
    assert ("SetParameterOnSubString", BOLD, 0, 0, 1) in text.calls
    assert text.font_sizes == [(0, 0, 5.0)]
    assert all(text.at(i) == {"bold": 1, "size": 5.0} for i in range(1, 11))
    assert all(row["verified"] for row in report["applied"])
    with pytest.raises(InvalidArgument, match="not both"):
        dt.apply_format(text, 1, 2, {"bold": True}, whole_text=True)
    with pytest.raises(InvalidArgument, match="1-based"):
        dt.apply_format(text, None, None, {"bold": True})


def test_substring_lookup_is_one_based_and_refuses_ambiguity():
    assert dt.find_substring("SEE NOTE 5", "5") == (10, 1)
    assert dt.find_substring("NOTE 5 AND 5", "5", 2) == (12, 1)
    with pytest.raises(InvalidArgument, match="occurs 2 times"):
        dt.find_substring("NOTE 5 AND 5", "5")
    with pytest.raises(InvalidArgument, match="does not occur"):
        dt.find_substring("NOTE 5", "7")
    with pytest.raises(InvalidArgument):
        dt.find_substring("NOTE 5 AND 5", "5", 3)


def test_named_property_without_a_known_enum_value_is_typed_unsupported():
    # An enum that lacks catBold; the double itself answers to the usual ids.
    partial = FakeTypeLib({"CatTextProperty": {"catItalic": FAKE_TEXT_PROPERTIES["catItalic"]}})
    text = note(typelib=partial, ids=FAKE_TEXT_PROPERTIES)
    with pytest.raises(UnsupportedCapability, match="CATIA_MCP_CATTEXTPROPERTY"):
        dt.apply_format(text, 1, 3, {"bold": True})
    assert text.calls == []
    # A numeric id is explicit and allowed; fonts need no enum at all.
    report = dt.apply_format(text, 1, 3, {str(BOLD): 1, "font_name": "ISO"})
    assert text.at(1) == {"bold": 1, "font": "ISO"} and text.at(4) == {}
    assert [row["property"] for row in report["applied"]] == [str(BOLD), "font_name"]


def test_without_a_type_library_the_confirmed_r428_values_are_used():
    text = note(typelib=None)
    report = dt.apply_format(text, 10, 1, {"frame": "diamond", "bold": True})
    assert report["enum_source"] == dt.SOURCE_DEFAULT
    assert ("SetParameterOnSubString", 12, 10, 1, DIAMOND) in text.calls
    assert ("SetParameterOnSubString", 0, 10, 1, 1) in text.calls
    assert text.framed() == "5" and all(row["verified"] for row in report["applied"])


def test_stub_api_and_bad_properties_are_typed():
    with pytest.raises(UnsupportedCapability, match="SetParameterOnSubString"):
        dt.apply_format(StubText("s", "abc"), 1, 1, {"bold": True})
    text = note()
    for bad in ({}, {"sparkle": 1}, {"bold": "yes"}, {"frame": "hexagon"}, {"color": "red"}, {"font_size": 0}):
        with pytest.raises(InvalidArgument):
            dt.apply_format(text, 1, 1, bad)
    assert text.calls == [] and text.font_sizes == []


def test_a_property_that_does_not_take_is_reported_not_assumed():
    class Deaf(WipingText):
        def SetParameterOnSubString(self, param, start, length, value):
            self._span(start, length)  # accepted, silently ignored

    report = dt.apply_format(Deaf("T", "ABC"), 2, 1, {"bold": True})
    assert report["applied"] == [
        {"property": "bold", "value": True, "verified": False, "read_back": False, "read_back_at": 2}
    ]

    class Broken(WipingText):
        def SetParameterOnSubString(self, *args):
            raise RuntimeError("E_FAIL")

    report = dt.apply_format(Broken("T", "ABC"), 2, 1, {"bold": True})
    assert report["applied"] == [] and report["failed"][0]["error"] == "E_FAIL"


def test_colour_coding_matches_the_v5_reference_red():
    assert dt.color_to_code("#FF0000") == -16776961
    assert dt.code_to_color(-16776961) == "#FF0000"
    assert dt.color_to_code("#00000080") == 0x80 and dt.code_to_color(0x80) == "#00000080"


# ── set_text_preserving ──


@pytest.mark.parametrize("mapping", ["prefix", "proportional", "match"])
def test_content_write_keeps_a_framed_substring(mapping):
    text = note().style(10, 1, frame=DIAMOND).style(1, 3, bold=1)
    report = dt.set_text_preserving(text, "SEE NOTE 7", mapping)
    assert text.Text == "SEE NOTE 7" and text.text_writes == 1
    assert text.framed() == "7"  # the frame survived, on the same character
    assert text.at(1) == {"bold": 1} and text.at(4) == {}
    assert report["changed"] and report["wiped"] and report["format_preserved"] is True
    assert {"property": "frame", "start": 10, "length": 1, "value": "diamond"} in report["replayed"]
    assert report["not_replayed"] == []
    # every replay call is 1-based
    assert all(call[2] >= 1 for call in text.calls)


def test_match_mapping_follows_the_characters_that_moved():
    text = note("NOTE 5 APPLIES").style(6, 1, frame=DIAMOND)
    dt.set_text_preserving(text, "SEE NOTE 5 FIRST", "match")
    assert text.framed() == "5"
    by_position = note("NOTE 5 APPLIES").style(6, 1, frame=DIAMOND)
    dt.set_text_preserving(by_position, "SEE NOTE 5 FIRST", "prefix")
    assert by_position.framed() == "O"  # 'prefix' keeps character 6, wherever it now is


def test_growth_shrink_and_proportional():
    grown = note("NOTE 5").style(6, 1, frame=DIAMOND)
    dt.set_text_preserving(grown, "NOTE 12", "match")
    assert grown.framed() == "12"  # the replacement takes the format of what it replaced
    shrunk = note("NOTE 5 REV").style(8, 3, bold=1)
    report = dt.set_text_preserving(shrunk, "NOTE 5", "prefix")
    assert shrunk.Text == "NOTE 5" and report["format_preserved"] is True
    assert all(call[2] + call[3] - 1 <= 6 for call in shrunk.calls)  # never past the new end
    half = note("AAAABBBB").style(1, 4, bold=1)
    dt.set_text_preserving(half, "0123456789AB", "proportional")
    assert [bool(half.at(i)) for i in range(1, 13)] == [True] * 6 + [False] * 6


def test_whole_text_frame_is_put_back():
    text = note("5", wipe_frame_type=True)  # a content write that drops the frame
    text.FrameType = DIAMOND
    report = dt.set_text_preserving(text, "6")
    assert text.FrameType == DIAMOND
    assert report["whole_text_restored"] == {"FrameType": DIAMOND} and report["format_preserved"] is True
    # What R428 SP6 does (confirmed live): the whole-text frame survives.
    text = note("5")
    text.FrameType = DIAMOND
    report = dt.set_text_preserving(text, "6")
    assert text.FrameType == DIAMOND and report["whole_text_restored"] == {}


def test_explicit_runs_define_the_new_format():
    text = note().style(1, 3, bold=1)
    report = dt.set_text_preserving(
        text, "NOTE 9 APPLIES", "explicit",
        runs=[{"start": 6, "length": 1, "properties": {"frame": "diamond"}},
              {"whole_text": True, "properties": {"font_size": 2.5}}],
    )
    assert text.framed() == "9" and text.at(1) == {"size": 2.5}  # old bold is not carried over
    assert report["format_preserved"] is True
    with pytest.raises(InvalidArgument):  # range checked against the NEW text, before writing
        dt.set_text_preserving(note(), "AB", "explicit", runs=[{"start": 3, "length": 1, "properties": {"bold": True}}])
    with pytest.raises(InvalidArgument):
        dt.set_text_preserving(note(), "AB", "prefix", runs=[])
    with pytest.raises(InvalidArgument):
        dt.set_text_preserving(note(), "AB", "sideways")


def test_unchanged_content_writes_nothing():
    text = note().style(10, 1, frame=DIAMOND)
    report = dt.set_text_preserving(text, "SEE NOTE 5")
    assert report["changed"] is False and report["format_preserved"] is True
    assert text.text_writes == 0 and text.calls == [] and text.framed() == "5"


def test_stub_api_refuses_before_writing_unless_told_to_drop_the_format():
    stub = StubText("s", "abc")
    with pytest.raises(UnsupportedCapability, match="preserve_format=false") as error:
        dt.set_text_preserving(stub, "abd")
    assert stub.Text == "abc" and error.value.modified is False
    report = dt.set_text_preserving(stub, "abd", preserve=False)
    assert stub.Text == "abd" and report["format_preserved"] is None
    assert any("not put back" in w for w in report["warnings"])
    # the same choice on a capable text shows the wipe in the report
    text = note().style(10, 1, frame=DIAMOND)
    report = dt.set_text_preserving(text, "SEE NOTE 6", preserve=False)
    assert text.framed() == ""
    assert report["format_before"]["runs"][-1]["properties"] == {"frame": "diamond"}
    assert report["format_after"]["uniform"] is True


def test_replay_works_without_a_type_library():
    """No type library: the confirmed R428 values, by name, and a warning."""
    text = note(typelib=None).style(10, 1, frame=DIAMOND)
    report = dt.set_text_preserving(text, "SEE NOTE 8", "match")
    assert text.framed() == "8" and report["format_preserved"] is True
    assert report["enum_source"] == dt.SOURCE_DEFAULT
    assert report["replayed"] == [{"property": "frame", "start": 10, "length": 1, "value": "diamond"}]
    assert any("R428 SP6" in w for w in report["warnings"])


def test_lost_formatting_is_reported():
    class ForgetsFrames(WipingText):
        def SetParameterOnSubString(self, param, start, length, value):
            if param == BORDER:
                raise RuntimeError("E_FAIL")
            super().SetParameterOnSubString(param, start, length, value)

    text = ForgetsFrames("T", "SEE NOTE 5").style(10, 1, frame=DIAMOND).style(1, 3, bold=1)
    report = dt.set_text_preserving(text, "SEE NOTE 6")
    assert report["format_preserved"] is False
    assert report["not_replayed"] == [
        {"property": "frame", "start": 10, "length": 1, "value": "diamond", "reason": "E_FAIL"}
    ]
    assert text.at(1) == {"bold": 1}  # the rest was still put back

    class IgnoresBold(WipingText):
        def SetParameterOnSubString(self, param, start, length, value):
            if param != BOLD:
                super().SetParameterOnSubString(param, start, length, value)

    text = IgnoresBold("T", "ABC").style(1, 1, bold=1)
    report = dt.set_text_preserving(text, "ABD")
    assert report["format_preserved"] is False and "reads False" in report["not_replayed"][0]["reason"]


def test_truncated_scan_refuses_before_writing():
    """A snapshot that does not cover the whole text cannot be replayed:
    the write is refused, not done and then reported as a warning."""
    text = note("X" * 20).style(15, 2, bold=1)
    with pytest.raises(UnsupportedCapability, match="Nothing was written"):
        dt.set_text_preserving(text, "Y" * 20, max_chars=10)
    assert text.Text == "X" * 20 and text.text_writes == 0 and text.at(15) == {"bold": 1}
    # Explicit runs replace the old format, so nothing of it can be lost.
    report = dt.set_text_preserving(
        text, "Y" * 20, "explicit", max_chars=10,
        runs=[{"start": 18, "length": 2, "properties": {"bold": True}}],
    )
    assert text.at(18) == {"bold": 1} and text.at(15) == {}
    assert report["format_preserved"] is True and report["truncated"] is False
    # Without preservation the report is capped and says so.
    report = dt.set_text_preserving(note("X" * 20), "Y" * 20, preserve=False, max_chars=10)
    assert report["truncated"] is True and report["format_preserved"] is None


# ── table cells ──


def test_cell_write_keeps_the_cell_formatting():
    table = WipingTable("TitleBlock")
    table.SetCellString(1, 1, "DRAFT")
    cell = table.GetCellObject(1, 1).style(1, 5, font="DS ISO 1 (OpenType)", size=7.0, bold=1)
    report = dt.set_cell_preserving(table, 1, 1, "RELEASED", "match")
    assert table.GetCellString(1, 1) == "RELEASED"
    assert all(cell.at(i) == {"bold": 1, "font": "DS ISO 1 (OpenType)", "size": 7.0} for i in range(1, 9))
    assert report["wiped"] and report["format_preserved"] is True
    writes = len(table.writes)
    same = dt.set_cell_preserving(table, 1, 1, "RELEASED")
    assert same["changed"] is False and len(table.writes) == writes


def test_empty_cell_keeps_its_preset_font():
    class PresetCell(WipingText):
        """An empty title-block cell whose font is preset on the whole text."""

        preset = ("DS ISO 1 (OpenType)", 3.5)

        def GetFontName(self, start, length):
            return self.preset[0] if not self._chars else super().GetFontName(start, length)

    table = WipingTable("TitleBlock")
    table.cell_objects[(2, 2)] = PresetCell("cell22")
    report = dt.set_cell_preserving(table, 2, 2, "100200")
    assert table.cell_objects[(2, 2)].font_names == [(0, 0, "DS ISO 1 (OpenType)")]
    assert report["whole_text_restored"] == {"font_name": "DS ISO 1 (OpenType)"}


def test_table_without_cell_objects_is_typed_unsupported():
    class Plain:
        def __init__(self):
            self.cells = {}

        def SetCellString(self, r, c, s):
            self.cells[(r, c)] = s

        def GetCellString(self, r, c):
            return self.cells.get((r, c), "")

    plain = Plain()
    with pytest.raises(UnsupportedCapability, match="GetCellObject"):
        dt.set_cell_preserving(plain, 1, 1, "X")
    assert plain.cells == {}
    report = dt.set_cell_preserving(plain, 1, 1, "X", preserve=False)
    assert plain.cells == {(1, 1): "X"} and report["format_preserved"] is None


# ── anchors ──


def test_anchor_codes_prefer_the_type_library():
    assert dt.anchor_code(note(), "bottom_right") == (9, dt.SOURCE_TYPELIB)
    dt.reset_cache()
    assert dt.anchor_code(note(typelib=None), "Middle-Center") == (5, "v5_documented_unverified")
    assert dt.anchor_name(note(typelib=None), 5) == "middle_center"
    with pytest.raises(InvalidArgument):
        dt.anchor_code(note(), "centre")
