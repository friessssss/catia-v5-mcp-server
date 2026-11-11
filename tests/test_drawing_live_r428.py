"""Regression tests for what the first live run on CATIA 3DEXPERIENCE R428
SP6 (2026-11-10) established about drawing texts. The measurements stay
outside the repository; every value here is synthetic.

The doubles (tests/fakes_drawing.py) model the measured behaviour:
  * positions are 1-based, a start of 0 is the whole text, a position past
    the end answers for the last character and a write there does nothing;
  * a content write wipes per-character properties, whole-text ones survive;
  * catParagraph inserts a line break, catPlain stores nothing, catAlignment
    is paragraph-level; underline/overline and sub/superscript are exclusive;
  * catFontSize is in 1/1000 mm; catColor keeps 255 in its low byte;
  * reading WrappingWidth raises on a default text;
  * a new text is named 'Text 1' (with a space).
They prove the orchestration against that model, not live CATIA.
"""

from __future__ import annotations

import pytest

from catia_mcp import drawing_model
from catia_mcp import drawing_text as dt
from catia_mcp.errors import AmbiguousTarget, InvalidArgument, ObjectNotFound
from tests.fakes_drawing import FAKE_TEXT_PROPERTIES, REAL_TEXT_PROPERTIES, WipingText
from tests.test_drawing_overhaul import make_view, ok, setup

DIAMOND = 5
NOT_PER_CHARACTER = ("catParagraph", "catPlain", "catAlignment", "catFontSize", "catFontName")


@pytest.fixture(autouse=True)
def _fresh_enum_cache(monkeypatch):
    monkeypatch.delenv(dt.ENV_OVERRIDE, raising=False)
    dt.reset_cache()
    yield
    dt.reset_cache()


class Watched(WipingText):
    """Records every substring read as (member, start, length)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.reads: list[tuple[str, int, int]] = []

    def GetParameterOnSubString(self, param, start, length):
        self.reads.append((self._names.get(param, str(param)), start, length))
        return super().GetParameterOnSubString(param, start, length)

    def GetFontName(self, start, length):
        self.reads.append(("GetFontName", start, length))
        return super().GetFontName(start, length)

    def GetFontSize(self, start, length):
        self.reads.append(("GetFontSize", start, length))
        return super().GetFontSize(start, length)


def written(text: WipingText) -> list[tuple[str, int, int, int]]:
    """(member, start, length, value) of every SetParameterOnSubString call."""
    return [(text._names[call[1]], call[2], call[3], call[4]) for call in text.calls]


# ── positions: 1..len only, never 0, never len+1 ──


@pytest.mark.parametrize("typelib", ["fake", None])
@pytest.mark.parametrize("mapping", ["match", "prefix"])
def test_a_frame_on_the_last_character_survives_an_edit(mapping, typelib):
    options = {} if typelib else {"typelib": None}
    text = Watched("Text 1", "SEE NOTE 5", **options).style(10, 1, frame=DIAMOND)
    report = dt.set_text_preserving(text, "USE NOTE 5", mapping)
    assert text.Text == "USE NOTE 5" and text.framed() == "5"
    assert report["format_preserved"] is True and report["not_replayed"] == []
    assert ("catBorder", 10, 1, DIAMOND) in written(text)
    # Per-character reads stay inside the text; (0, 0) is the only other form.
    for member, start, length in text.reads:
        assert (start, length) == (0, 0) or (1 <= start <= 10 and length == 1), (member, start, length)
    # Every write addresses characters 1..len, or the whole text as (0, 0).
    for member, start, length, _ in written(text):
        assert (start, length) == (0, 0) or (start >= 1 and start + length - 1 <= 10), (member, start)


def test_the_last_character_is_not_confused_with_the_position_past_the_end():
    """Reading len+1 answers for the last character on R428: a scan that ran
    one too far would see a frame on a character that does not exist."""
    text = WipingText("Text 1", "ABCDEFGHIJ").style(10, 1, frame=1)
    assert text.GetParameterOnSubString(FAKE_TEXT_PROPERTIES["catBorder"], 11, 1) == 1
    fmt = dt.snapshot_format(text)
    assert fmt.scanned == 10 and len(fmt.chars) == 10
    assert [(r["start"], r["length"]) for r in fmt.runs()] == [(1, 9), (10, 1)]


def test_a_start_of_zero_or_a_range_past_the_end_never_reaches_catia():
    text = WipingText("Text 1", "ABCDEFGHIJ")
    for start, length in ((0, 1), (0, 0), (11, 1), (10, 2), (1, 0)):
        with pytest.raises(InvalidArgument):
            dt.apply_format(text, start, length, {"bold": True})
    assert text.calls == []
    dt.apply_format(text, 3, 2, {"frame": "rectangle"})
    assert text.framed() == "CD"  # what the operator saw for (catBorder, 3, 2, 1)
    dt.apply_format(text, 10, 1, {"bold": True})
    assert text.at(10)["bold"] == 1 and "bold" not in text.at(9)


def test_an_explicit_run_past_the_text_catia_actually_kept_is_reported():
    """A write past the end does nothing and raises nothing on R428."""
    text = WipingText("Text 1", "ABCDEF")
    report = dt.set_text_preserving(
        text, "ABCDEF", "explicit",
        runs=[{"start": 5, "length": 2, "properties": {"bold": True}}],
        writer=lambda: setattr(text, "Text", "ABC"),  # CATIA kept less than was written
    )
    assert report["format_preserved"] is False
    assert report["not_replayed"][0]["property"] == "bold" and "outside the text" in report["not_replayed"][0]["reason"]
    assert written(text) == []


# ── what is replayed ──


@pytest.mark.parametrize("typelib", ["fake", None])
def test_replay_never_emits_paragraph_plain_or_per_character_alignment(typelib):
    options = {} if typelib else {"typelib": None}
    text = Watched("Text 1", "FIRST LINE\nSECOND", **options)
    text.style(1, 5, bold=1, italic=1).style(12, 6, underline=1, color=dt.color_to_code("#FF0000"))
    text.style(17, 1, frame=DIAMOND, kerning=2, char_ratio=80, char_spacing=3)
    report = dt.set_text_preserving(text, "FIRST LINE\nSECOND ONE", "match")
    assert report["format_preserved"] is True and text.Text == "FIRST LINE\nSECOND ONE"
    members = {member for member, *_ in written(text)}
    assert members and not members & set(NOT_PER_CHARACTER)
    # Never read per character either: a snapshot must not hold them.
    assert not [r for r in text.reads if r[0] in NOT_PER_CHARACTER and r[1:] != (0, 0)]
    table = dt.property_table(text)
    assert not set(table.ids.values()) & {text.ids[m] for m in NOT_PER_CHARACTER}
    # The passive properties, spacing included, are back on the right characters.
    assert text.at(1) == {"bold": 1, "italic": 1}
    assert text.at(17) == {
        "underline": 1, "color": dt.color_to_code("#FF0000"), "frame": DIAMOND, "kerning": 2,
        "char_ratio": 80, "char_spacing": 3,
    }


def test_a_line_break_is_one_position_and_formatting_stays_on_its_characters():
    text = WipingText("Text 1", "NOTE\n5 APPLIES").style(6, 1, frame=DIAMOND).style(8, 7, bold=1)
    report = dt.set_text_preserving(text, "A NOTE\n5 APPLIES", "match")
    assert text.Text == "A NOTE\n5 APPLIES" and text.framed() == "5"
    assert [i for i in range(1, len(text.Text) + 1) if text.at(i).get("bold")] == list(range(10, 17))
    assert report["format_preserved"] is True
    runs = report["format_after"]["runs"]
    assert {"start": 8, "length": 1, "text": "5", "properties": {"frame": "diamond"}} in runs
    # A line break added by the edit shifts what follows by exactly one.
    text = WipingText("Text 1", "AB 5").style(4, 1, frame=DIAMOND)
    dt.set_text_preserving(text, "AB\n\n5", "match")
    assert text.framed() == "5" and text.Text.count("\n") == 2
    assert "catParagraph" not in {member for member, *_ in written(text)}
    assert dt.find_substring("NOTE\n5", "5") == (6, 1)


def test_paragraph_and_plain_are_refused_by_name_and_by_number_before_any_write():
    for options in ({}, {"typelib": None}):
        dt.reset_cache()
        text = WipingText("Text 1", "ABCDEFGHIJ", **options)
        for member in ("catParagraph", "catPlain"):
            for key in (member, member.lower(), str(text.ids[member]), f"param_{text.ids[member]}"):
                with pytest.raises(InvalidArgument, match="Nothing was written"):
                    dt.apply_format(text, 3, 2, {key: 1})
                with pytest.raises(InvalidArgument):
                    dt.set_text_preserving(
                        text, "ABCDEFGHIJ", "explicit", runs=[{"start": 3, "length": 2, "properties": {key: 1}}]
                    )
        for key, friendly in (("catFontSize", "font_size"), ("catFontName", "font_name")):
            with pytest.raises(InvalidArgument, match=friendly):
                dt.apply_format(text, 3, 2, {key: 1})
        assert text.calls == [] and text.Text == "ABCDEFGHIJ" and text.text_writes == 0


def test_the_double_shows_why_paragraph_must_not_be_replayed():
    text = WipingText("Text 1", "ABCDEFGHIJ")
    text.SetParameterOnSubString(text.ids["catParagraph"], 3, 2, 1)
    assert text.Text == "ABCD\nEFGHIJ"  # the line break CATIA inserted, positions shifted
    text.SetParameterOnSubString(text.ids["catPlain"], 3, 2, 1)
    assert text.GetParameterOnSubString(text.ids["catPlain"], 3, 2) == 0  # does not read back


def test_alignment_is_paragraph_level_and_only_set_for_the_whole_text():
    text = WipingText("Text 1", "ONE\nTWO")
    with pytest.raises(InvalidArgument, match="whole_text"):
        dt.apply_format(text, 1, 2, {"catAlignment": 1})
    assert text.calls == []
    report = dt.apply_format(text, properties={"catAlignment": 1}, whole_text=True)
    assert report["applied"][0]["verified"] is True
    assert all(text.at(i)["alignment"] == 1 for i in range(1, 8))
    # Live, one alignment for the whole text survives a content write: it is
    # read back and nothing is written.
    text.calls.clear()
    report = dt.set_text_preserving(text, "ONE\nTWO\nTHREE")
    assert report["whole_text_restored"] == {} and report["format_preserved"] is True
    assert written(text) == [] and all(text.at(i)["alignment"] == 1 for i in range(1, 14))
    # A CATIA that reset it instead: put back once, as (0, 0), after the wipe.
    reset = WipingText("Text 1", "ONE\nTWO", wipe_alignment=True)
    dt.apply_format(reset, properties={"catAlignment": 1}, whole_text=True)
    reset.calls.clear()
    report = dt.set_text_preserving(reset, "ONE\nTWO\nTHREE")
    assert report["whole_text_restored"] == {"alignment": 1} and report["format_preserved"] is True
    assert written(reset) == [("catAlignment", 0, 0, 1)]
    # Mixed alignments are not guessed back: a warning, nothing written.
    mixed = WipingText("Text 1", "ONE\nTWO")
    mixed.SetParameterOnSubString(mixed.ids["catAlignment"], 2, 1, 1)
    assert [mixed.at(i).get("alignment", 0) for i in range(1, 8)] == [1, 1, 1, 1, 0, 0, 0]
    assert mixed.GetParameterOnSubString(mixed.ids["catAlignment"], 0, 0) == dt.MIXED_ALIGNMENT
    mixed.calls.clear()
    report = dt.set_text_preserving(mixed, "ONE\nTWO!")
    assert any("alignment" in w for w in report["warnings"])
    assert "catAlignment" not in {member for member, *_ in written(mixed)}


def test_underline_overline_and_sub_superscript_exclude_each_other():
    text = WipingText("Text 1", "ABCDEF")
    for pair in ({"underline": True, "overline": True}, {"subscript": True, "superscript": True}):
        with pytest.raises(InvalidArgument, match="mutually exclusive"):
            dt.apply_format(text, 1, 2, pair)
    assert text.calls == []
    dt.apply_format(text, 1, 3, {"underline": True})
    dt.apply_format(text, 2, 1, {"overline": True, "underline": False})
    assert text.at(1) == {"underline": 1} and text.at(2) == {"overline": 1}  # the later one cleared the earlier
    dt.apply_format(text, 5, 2, {"subscript": True})
    dt.apply_format(text, 6, 1, {"superscript": True})
    assert text.at(5) == {"subscript": 1} and text.at(6) == {"superscript": 1}
    # A replay puts both back where they were, without one clearing the other.
    report = dt.set_text_preserving(text, "ABCDEF!")
    assert report["format_preserved"] is True
    assert [text.at(i) for i in (1, 2, 3, 5, 6)] == [
        {"underline": 1}, {"overline": 1}, {"underline": 1}, {"subscript": 1}, {"superscript": 1},
    ]


# ── value encodings ──


def test_a_substring_font_size_of_3_5_mm_round_trips_as_3500():
    text = WipingText("Text 1", "ABCDEFGHIJ")
    dt.apply_format(text, properties={"font_size": 7}, whole_text=True)
    assert text.font_sizes == [(0, 0, 7.0)]  # the field-proven whole-text form
    report = dt.apply_format(text, 3, 2, {"font_size": 3.5})
    assert report["applied"] == [{"property": "font_size", "value": 3.5, "verified": True}]
    assert [text.raw(i, "catFontSize") for i in (2, 3, 4, 5)] == [7000, 3500, 3500, 7000]
    assert text.GetFontSize(0, 0) == 7.0  # the whole-text size, also on a mixed text
    # The substring size is wiped by a content write and comes back, in mm.
    report = dt.set_text_preserving(text, "ABCDEFGHIJ-2")
    assert [text.raw(i, "catFontSize") for i in (2, 3, 4, 5, 12)] == [7000, 3500, 3500, 7000, 7000]
    assert {"property": "font_size", "start": 3, "length": 2, "value": 3.5} in report["replayed"]
    assert report["format_preserved"] is True
    assert "catFontSize" not in {member for member, *_ in written(text)}  # never the raw id as well
    assert (dt.font_size_to_param(3.5), dt.param_to_font_size(3500)) == (3500, 3.5)


def test_font_size_goes_through_the_parameter_in_thousandths_without_the_font_methods():
    class NoFontSize(WipingText):
        GetFontSize = property(lambda self: (_ for _ in ()).throw(AttributeError("GetFontSize")))
        SetFontSize = property(lambda self: (_ for _ in ()).throw(AttributeError("SetFontSize")))

    text = NoFontSize("Text 1", "ABCDEF")
    report = dt.apply_format(text, 3, 2, {"font_size": 3.5})
    assert written(text) == [("catFontSize", 3, 2, 3500)]
    assert report["applied"][0]["verified"] is True
    fmt = dt.snapshot_format(text)
    assert [row["font_size"] for row in fmt.chars] == [3.5] * 6
    text.style(5, 1, size=5.0)
    report = dt.set_text_preserving(text, "ABCDEFG")
    assert text.raw(5, "catFontSize") == 5000 and report["format_preserved"] is True


def test_default_values_are_not_reported_as_formatting():
    """catColor 255, catCharRatio 100 and the font size are what a plain text
    reads: a full snapshot of it is one run without properties."""
    text = WipingText("Text 1", "PLAIN", typelib=None)
    assert text.raw(1, "catColor") == 255 and text.raw(1, "catCharRatio") == 100
    data = dt.snapshot_format(text).to_dict()
    assert data["uniform"] is True and data["runs"][0]["properties"] == {}
    assert data["whole_text"]["font_size"] == 3.5 and data["unreadable"] == {}
    text.style(2, 1, char_ratio=80)
    assert dt.snapshot_format(text).to_dict()["runs"][1]["properties"] == {"catCharRatio": 80}


def test_a_colour_that_does_not_read_back_is_reported_not_hidden():
    """Live, a catColor write of 1 read back 255: the encoding is not
    established, so the read-back decides."""
    text = WipingText("Text 1", "ABC")
    report = dt.apply_format(text, 1, 1, {"color": 1})
    assert report["applied"][0]["verified"] is False and report["applied"][0]["read_back_at"] == 1
    assert text.raw(1, "catColor") == 255
    tools, *_ = setup(background=make_view("View.2", texts=[WipingText("Text 1", "ABC")]))
    result = tools.execute("catia_drawing_format_text", {"text_index": 1, "start": 1, "length": 1, "raw_properties": {"catColor": 1}})
    assert result["ok"] is False and result["code"] == "WRONG_GEOMETRY_EFFECT"
    # The assumed packing (alpha in the low byte) does read back on the double.
    report = dt.apply_format(text, 2, 1, {"color": "#FF0000"})
    assert report["applied"][0]["verified"] is True


def test_text_frame_names_follow_the_type_library():
    assert drawing_model.TEXT_FRAMES == {
        "none": 0, "rectangle": 1, "square": 2, "circle": 3, "scored_circle": 4, "diamond": 5,
        "triangle": 6, "right_flag": 7, "left_flag": 8, "both_flag": 9, "oblong": 10, "ellipse": 11,
        "custom": 12,
    }
    assert drawing_model.text_frame_name(6) == "triangle" and dt.frame_to_code("flag") == 5
    assert dt.R428_TEXT_PROPERTIES == REAL_TEXT_PROPERTIES


# ── WrappingWidth ──


def test_an_unreadable_wrapping_width_does_not_break_reads_or_writes():
    text = WipingText("Text 1", "SEE NOTE 5").style(10, 1, frame=DIAMOND)
    with pytest.raises(RuntimeError):
        text.WrappingWidth  # noqa: B018
    fmt = dt.snapshot_format(text)
    assert "WrappingWidth" not in fmt.whole and fmt.whole["FrameType"] == 0
    report = dt.set_text_preserving(text, "SEE NOTE 6")
    assert report["format_preserved"] is True and report["whole_text_not_restored"] == {}

    class NeverReadable(WipingText):
        WrappingWidth = property(
            lambda self: (_ for _ in ()).throw(RuntimeError("The method WrappingWidth failed")),
            lambda self, value: setattr(self, "_wrap_set", value),
        )

    stubborn = NeverReadable("Text 1", "A LONG NOTE")
    front = make_view("Front View", texts=[text, stubborn])
    tools, *_ = setup(front)
    data = ok(tools.execute("catia_drawing_edit_text", {
        "view_name": "Front View", "text_index": 2, "wrapping_width": 40,
    }))
    assert stubborn._wrap_set == 40
    result = tools.execute("catia_drawing_edit_text", {"view_name": "Front View", "text_index": 2, "wrapping_width": 30})
    assert result["ok"] is True and any("could not be read back" in w for w in result["warnings"])
    assert data is not None
    # catia_drawing_read reports null, not a failure.
    from catia_mcp.tools.drawing_read import DrawingReadTools

    read = DrawingReadTools(tools.conn).execute("catia_drawing_read", {"include": ["texts"]})
    rows = [t for group in read["data"]["texts"] for t in group["texts"]]
    assert rows and all(row["wrapping_width"] is None for row in rows) and read["ok"] is True


# ── names: 'Text 1' on R428 ──


def test_match_name_is_exact_first_then_unique_loose():
    names = ["Text 1", "Text.2", "text_3", "Text 3"]
    assert drawing_model.match_name(names, "Text.1") == (0, ["Text 1"])
    assert drawing_model.match_name(names, "TEXT_2") == (1, ["Text.2"])
    assert drawing_model.match_name(names, "Text 3") == (3, ["Text 3"])  # exact wins over loose
    assert drawing_model.match_name(names, "Text.3") == (None, ["text_3", "Text 3"])
    assert drawing_model.match_name(names, "Text 9") == (None, [])
    assert drawing_model.match_name(names, "Text  1") == (None, [])  # not a wildcard


def test_text_tools_reach_a_text_named_with_a_space_by_dotted_name_or_index():
    """The live failure: add_text returned 'Text 1', format_text and
    edit_text were then called with 'Text.1' and answered OBJECT_NOT_FOUND."""
    tools, *_ = setup()
    added = ok(tools.execute("catia_drawing_add_text", {"text": "SMOKE TEST NOTE", "x": 20, "y": 20}))
    assert " " in added["name"] and "." not in added["name"]
    dotted = added["name"].replace(" ", ".")
    data = ok(tools.execute("catia_drawing_format_text", {"text_name": dotted, "substring": "TEST", "frame": "rectangle"}))
    assert data["range"]["text"] == "TEST"
    data = ok(tools.execute("catia_drawing_edit_text", {"text_name": dotted.lower(), "text": "SMOKE TEST NOTE 2"}))
    assert data["content"]["text_after"] == "SMOKE TEST NOTE 2"
    text = tools._find_text({"text_name": added["name"]})[1]
    assert text.framed() == "TEST"  # the frame survived the edit
    ok(tools.execute("catia_drawing_format_text", {"text_index": 1, "whole_text": True, "bold": True}))
    assert text.at(1)["bold"] == 1
    # name and index together must agree
    ok(tools.execute("catia_drawing_format_text", {"text_index": 1, "text_name": dotted, "whole_text": True, "italic": True}))
    with pytest.raises(InvalidArgument, match="number 1"):
        tools.execute("catia_drawing_format_text", {"text_index": 2, "text_name": dotted, "whole_text": True, "bold": True})


def test_loose_names_that_match_several_objects_are_ambiguous_and_missing_ones_list_what_exists():
    texts = [WipingText("Note 1", "A"), WipingText("Note.1", "B"), WipingText("NOTE_1", "C")]
    tools, *_ = setup(background=make_view("View.2", texts=texts))
    ok(tools.execute("catia_drawing_edit_text", {"text_name": "Note.1", "text": "B2"}))  # exact
    assert [t.Text for t in texts] == ["A", "B2", "C"]
    with pytest.raises(AmbiguousTarget) as error:
        tools.execute("catia_drawing_edit_text", {"text_name": "note 1", "text": "X"})
    assert all(repr(t.Name) in str(error.value) for t in texts) and "index" in str(error.value)
    with pytest.raises(ObjectNotFound, match="Note 1, Note.1, NOTE_1"):
        tools.execute("catia_drawing_edit_text", {"text_name": "Note 7", "text": "X"})
    assert [t.Text for t in texts] == ["A", "B2", "C"]


def test_views_and_tables_are_found_loosely_too():
    from tests.fakes_drawing import WipingTable

    front = make_view("Front View", texts=[WipingText("Text 1", "A")], tables=[WipingTable("Table 1")])
    twin = [make_view("Side View"), make_view("side_view")]
    tools, *_ = setup(front, *twin)
    assert tools._find_view("front_view") is front and tools._find_view("FRONT.VIEW") is front
    assert tools._find_view("Side View") is twin[0]  # exact
    with pytest.raises(AmbiguousTarget):
        tools._find_view("SIDE VIEW")
    with pytest.raises(ObjectNotFound):
        tools._find_view("Top View")
    assert tools._find_table({"view_name": "Front View", "table_name": "Table.1"})[1].Name == "Table 1"
