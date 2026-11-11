"""Drafting doubles that model what CATIA 3DEXPERIENCE R428 SP6 does to text
formatting, as measured live on 2026-11-10 (probe kept outside the repository):

  * positions are 1-BASED; a start of 0 with ANY count addresses the whole
    text; reading past the end returns the LAST character's value; setting
    past the end does nothing and raises nothing;
  * assigning DrawingText.Text (or DrawingTable.SetCellString, or
    InsertAttributeLink) WIPES every per-character property; whole-text
    FrameType, anchor, angle, position, font name and font size survive
    (`wipe_frame_type=True` keeps the older worst-case double), and the
    alignment of the first paragraph spreads over the whole text
    (`wipe_alignment=True` = a CATIA that would reset it instead);
  * catParagraph is an ACTION: setting it inserts a line break after the
    range; catPlain stores nothing; catAlignment covers whole paragraphs;
  * underline / overline and subscript / superscript are mutually exclusive;
  * catFontSize is the font size in 1/1000 mm (3.5 mm = 3500), catColor reads
    255 for black and keeps 255 in its low byte, catCharRatio defaults to 100,
    catFontName is an integer index (names go through Get/SetFontName);
  * reading WrappingWidth raises on a text that has none.

REAL_TEXT_PROPERTIES are the CatTextProperty values of the R428 type library.
The default (fake) type library deliberately exposes OTHER numbers
(FAKE_TEXT_PROPERTIES): the code under test must prefer the type library and
only fall back to the confirmed values for a text without type information
(`typelib=None`, which answers to the real numbers). In-memory only: these
prove orchestration, not live behaviour.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from tests.fakes import Coll

REAL_TEXT_PROPERTIES: dict[str, int] = {
    "catBold": 0, "catItalic": 1, "catUnderline": 2, "catOverline": 3, "catStrikethrough": 4,
    "catSubscript": 5, "catSuperscript": 6, "catFontSize": 7, "catParagraph": 8, "catPlain": 9,
    "catColor": 10, "catFontName": 11, "catBorder": 12, "catAlignment": 13, "catCharRatio": 14,
    "catCharSpacing": 15, "catKerning": 16,
}
FAKE_TEXT_PROPERTIES: dict[str, int] = {name: 41 + code for name, code in REAL_TEXT_PROPERTIES.items()}
FAKE_ANCHORS: dict[str, int] = {
    "catTopLeft": 1, "catMiddleLeft": 2, "catBottomLeft": 3, "catTopCenter": 4,
    "catMiddleCenter": 5, "catBottomCenter": 6, "catTopRight": 7, "catMiddleRight": 8,
    "catBottomRight": 9,
}
FRIENDLY: dict[str, str] = {
    "bold": "catBold", "italic": "catItalic", "underline": "catUnderline",
    "strikethrough": "catStrikethrough", "overline": "catOverline",
    "superscript": "catSuperscript", "subscript": "catSubscript", "frame": "catBorder",
    "color": "catColor", "kerning": "catKerning", "char_ratio": "catCharRatio",
    "char_spacing": "catCharSpacing", "alignment": "catAlignment",
}
DEFAULT_FONT = "Default Font"
DEFAULT_SIZE = 3.5
# Per-character values of a fresh text (everything else reads 0).
CHAR_DEFAULTS: dict[str, int] = {"catColor": 255, "catCharRatio": 100, "catFontName": 1}
EXCLUSIVE: dict[str, str] = {
    "catUnderline": "catOverline", "catOverline": "catUnderline",
    "catSubscript": "catSuperscript", "catSuperscript": "catSubscript",
}


class _EnumInfo:
    def __init__(self, members: dict[str, int]) -> None:
        self.members = list(members.items())

    def GetTypeAttr(self):
        return (None,) * 7 + (len(self.members),)

    def GetVarDesc(self, index):
        return SimpleNamespace(memid=index, value=self.members[index][1])

    def GetNames(self, memid):
        return (self.members[memid][0],)


class FakeTypeLib:
    """ITypeLib double holding enums only (what introspect.find_enum walks)."""

    def __init__(self, enums: dict[str, dict[str, int]]) -> None:
        self.enums = list(enums.items())

    def GetTypeInfoCount(self):
        return len(self.enums)

    def GetTypeInfoType(self, index):
        return 0  # TKIND_ENUM

    def GetDocumentation(self, index):
        return (self.enums[index][0], None, 0, None)

    def GetTypeInfo(self, index):
        return _EnumInfo(self.enums[index][1])


class FakeOle:
    def __init__(self, lib: FakeTypeLib) -> None:
        self.lib = lib

    def GetTypeInfo(self):
        return SimpleNamespace(GetContainingTypeLib=lambda: (self.lib, 0))


DRAFTING_TYPELIB = FakeTypeLib(
    {"CatTextProperty": FAKE_TEXT_PROPERTIES, "CatTextAnchorPosition": FAKE_ANCHORS}
)


class Leaders(Coll):
    def Add(self, x, y):
        leader = SimpleNamespace(x=x, y=y, HeadSymbol=0)
        self.append(leader)
        return leader


class WipingText:
    """DrawingText double (see the module docstring). `typelib=None` gives a
    text without COM type information, answering to the real R428 numbers."""

    def __init__(
        self, name: str = "Text.1", text: str = "", x: float = 0.0, y: float = 0.0, *,
        typelib: FakeTypeLib | None = DRAFTING_TYPELIB, wipe_frame_type: bool = False,
        wipe_alignment: bool = False,
        table: Any = None, cell: tuple[int, int] | None = None, ids: dict[str, int] | None = None,
    ) -> None:
        self.Name = name
        self.x, self.y = x, y
        self._whole_font, self._whole_size = DEFAULT_FONT, int(DEFAULT_SIZE * 1000)
        self._text = str(text)
        self._chars = [self._blank() for _ in self._text]
        self._frame = 0
        self.wipe_frame_type = wipe_frame_type
        self.wipe_alignment = wipe_alignment
        self.AnchorPosition = 1
        self.Angle = 0.0
        self._wrap: float | None = None
        self.Leaders = Leaders()
        self.text_writes = 0
        self.calls: list[tuple] = []
        self.font_sizes: list[tuple] = []
        self.font_names: list[tuple] = []
        self.links: list[tuple] = []
        self.table, self.cell = table, cell
        enum = dict(typelib.enums).get("CatTextProperty") if typelib is not None else None
        # `ids` = what this CATIA really answers to, when its type library lies.
        self.ids: dict[str, int] = dict(ids or (enum if enum is not None else REAL_TEXT_PROPERTIES))
        self._names = {code: member for member, code in self.ids.items()}
        if typelib is not None:
            self._oleobj_ = FakeOle(typelib)

    def _blank(self) -> dict[str, Any]:
        return {"font": self._whole_font, "catFontSize": self._whole_size, **CHAR_DEFAULTS}

    # ── content ──

    @property
    def Text(self) -> str:
        return self._text

    @Text.setter
    def Text(self, value: str) -> None:
        # Live: after the write the FIRST paragraph's alignment covered the
        # whole text (1 on 'ABCD', 0 on the rest before; 1 everywhere after).
        alignment = self._chars[0].get("catAlignment", 0) if self._chars else 0
        self._text = str(value)
        self._chars = [self._blank() for _ in self._text]  # the R428 wipe
        if alignment and not self.wipe_alignment:
            for char in self._chars:
                char["catAlignment"] = alignment
        if self.wipe_frame_type:
            self._frame = 0
        self.text_writes += 1

    @property
    def FrameType(self) -> int:
        return self._frame

    @FrameType.setter
    def FrameType(self, value: int) -> None:
        self._frame = int(value)

    @property
    def WrappingWidth(self) -> float:
        if self._wrap is None:
            raise RuntimeError("The method WrappingWidth failed")  # R428, default text
        return self._wrap

    @WrappingWidth.setter
    def WrappingWidth(self, value: float) -> None:
        self._wrap = float(value)

    # ── 1-based substring access, as measured ──

    def _span(self, start: int, length: int) -> range:
        """Characters a WRITE touches: start 0 = all, past the end = none."""
        total = len(self._chars)
        if start == 0:
            return range(total)
        if start < 0 or start > total:
            return range(0)
        return range(start - 1, min(start - 1 + max(int(length), 0), total))

    def _member(self, param: int) -> str:
        if param not in self._names:
            raise ValueError(f"E_INVALIDARG: unknown CatTextProperty {param}")
        return self._names[param]

    def _value(self, index: int, member: str) -> int:
        if member == "catParagraph":
            return int(self._text[index] == "\n")
        return int(self._chars[index].get(member, 0))

    def GetParameterOnSubString(self, param, start, length):
        member = self._member(param)
        total = len(self._chars)
        if not total or member == "catPlain":
            return 0
        if start == 0:  # whole-text value; a mixed text reads 0 (-1 for the alignment)
            values = {self._value(i, member) for i in range(total)}
            return values.pop() if len(values) == 1 else (-1 if member == "catAlignment" else 0)
        return self._value(min(max(int(start), 1), total) - 1, member)  # past the end: the last one

    def SetParameterOnSubString(self, param, start, length, value):
        member = self._member(param)
        self.calls.append(("SetParameterOnSubString", param, start, length, value))
        span = self._span(start, length)
        value = int(value)
        if member == "catPlain" or not len(span):
            return
        if member == "catParagraph":
            if value:  # an action: a line break after the range
                at = span[-1] + 1
                self._text = self._text[:at] + "\n" + self._text[at:]
                self._chars.insert(at, dict(self._chars[at - 1]))
            return
        if member == "catAlignment":  # paragraph-level
            first = self._text.rfind("\n", 0, span[0]) + 1
            end = self._text.find("\n", span[-1])
            span = range(first, len(self._chars) if end < 0 else end + 1)
        if member == "catColor":
            value = ((value & 0xFFFFFFFF) | 0xFF)
            value = value - (1 << 32) if value >= (1 << 31) else value
        for i in span:
            self._chars[i][member] = value
            if value and member in EXCLUSIVE:
                self._chars[i][EXCLUSIVE[member]] = 0

    def GetFontName(self, start, length):
        if start == 0 or not self._chars:
            return self._whole_font
        return self._chars[min(start, len(self._chars)) - 1]["font"]

    def SetFontName(self, start, length, name):
        self.font_names.append((start, length, name))
        if start == 0:
            self._whole_font = str(name)
        for i in self._span(start, length):
            self._chars[i]["font"] = str(name)

    def GetFontSize(self, start, length):
        if start == 0 or not self._chars:
            return self._whole_size / 1000.0  # the whole-text size, even on a mixed text
        return self._chars[min(start, len(self._chars)) - 1]["catFontSize"] / 1000.0

    def SetFontSize(self, start, length, size):
        self.font_sizes.append((start, length, size))
        if start == 0:
            self._whole_size = round(float(size) * 1000)
        for i in self._span(start, length):
            self._chars[i]["catFontSize"] = round(float(size) * 1000)

    def InsertAttributeLink(self, *args):
        self.links.append(args)
        self.Text = str(args[2].GetAttributeValue(args[4]))  # rewrites the content: wipes

    # ── test helpers (1-based, friendly names; no CATIA side effects) ──

    def style(self, start: int, length: int, **props: Any) -> WipingText:
        if (start, length) == (1, len(self._chars)):  # the whole text: its own font too
            self._whole_font = props.get("font", self._whole_font)
            if "size" in props:
                self._whole_size = round(float(props["size"]) * 1000)
        for key, value in props.items():
            for i in range(start - 1, start - 1 + length):
                if key == "font":
                    self._chars[i]["font"] = value
                elif key == "size":
                    self._chars[i]["catFontSize"] = round(float(value) * 1000)
                else:
                    self._chars[i][FRIENDLY[key]] = int(value)
        return self

    def raw(self, position: int, member: str) -> int:
        """Stored value of a CatTextProperty member at a 1-based position."""
        return self._value(position - 1, member)

    def at(self, position: int) -> dict[str, Any]:
        """Non-default format of the character at a 1-based position."""
        raw = self._chars[position - 1]
        out: dict[str, Any] = {}
        for key, member in FRIENDLY.items():
            value = raw.get(member, 0)
            if value != CHAR_DEFAULTS.get(member, 0):
                out[key] = value
        if raw["font"] != DEFAULT_FONT:
            out["font"] = raw["font"]
        if raw["catFontSize"] != int(DEFAULT_SIZE * 1000):
            out["size"] = raw["catFontSize"] / 1000.0
        return out

    def framed(self) -> str:
        """The characters carrying a frame, as a string."""
        return "".join(c for c, raw in zip(self._text, self._chars) if raw.get("catBorder", 0))


class StubText:
    """A DrawingText of an API without substring formatting."""

    def __init__(self, name: str = "Text.1", text: str = "") -> None:
        self.Name, self.Text = name, text
        self.x = self.y = 0.0
        self.font_sizes: list[tuple] = []

    def SetFontSize(self, *args):
        self.font_sizes.append(args)


class Texts(Coll):
    def __init__(self, items=None, **text_options: Any) -> None:
        super().__init__(items)
        self.counter = 100
        self.text_options = text_options

    def Add(self, text, x, y):
        self.counter += 1
        item = WipingText(f"Text {self.counter}", text, x, y, **self.text_options)  # R428: a space
        self.append(item)
        return item


class WipingTable:
    """DrawingTable double: SetCellString wipes the cell's formatting."""

    def __init__(
        self, name: str = "Table.1", rows: int = 3, cols: int = 2, x: float = 0.0, y: float = 0.0,
        row_height: float = 8.0, col_width: float = 40.0,
    ) -> None:
        self.Name, self.x, self.y = name, x, y
        self.NumberOfRows, self.NumberOfColumns = rows, cols
        self.row_height = row_height
        self.widths = {c: col_width for c in range(1, cols + 1)}
        self.cell_objects: dict[tuple[int, int], WipingText] = {}
        self.AnchorPoint = 0
        self.writes: list[tuple] = []

    def GetCellObject(self, r, c):
        return self.cell_objects.setdefault((r, c), WipingText(f"cell{r}{c}", table=self, cell=(r, c)))

    def SetCellString(self, r, c, s):
        self.writes.append((r, c, s))
        self.GetCellObject(r, c).Text = s

    def GetCellString(self, r, c):
        return self.cell_objects[(r, c)].Text if (r, c) in self.cell_objects else ""

    def SetColumnSize(self, c, w):
        self.widths[c] = w

    def GetColumnSize(self, c):
        return self.widths[c]

    def GetRowSize(self, r):
        return self.row_height

    @property
    def cells(self) -> dict[tuple[int, int], str]:
        return {key: cell.Text for key, cell in self.cell_objects.items() if cell.Text != ""}


class Tables(Coll):
    def __init__(self, items=None) -> None:
        super().__init__(items)
        self.calls: list[tuple] = []

    def Add(self, *args):
        self.calls.append(args)
        table = WipingTable(f"Table.{len(self.items) + 1}", args[2], args[3], args[0], args[1], args[4], args[5])
        self.append(table)
        return table
