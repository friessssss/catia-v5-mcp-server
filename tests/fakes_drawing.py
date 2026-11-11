"""Drafting doubles that model what CATIA 3DEXPERIENCE R428 does to text
formatting (live finding, kept outside the repository):

  * assigning DrawingText.Text (or DrawingTable.SetCellString, or
    InsertAttributeLink) WIPES every per-character property, and here also
    the whole-text frame, the worst case;
  * Get/SetParameterOnSubString, Get/SetFontName and Get/SetFontSize take
    1-BASED positions; (0, 0) is the whole text; a start of 0 with a
    non-zero length, or a range past the end, raises.

The CatTextProperty numbers below are deliberately NOT CATIA's: the code
under test must read them from the (fake) type library, never hard-code
them. In-memory only: these prove orchestration, not live behaviour.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from tests.fakes import Coll

FAKE_TEXT_PROPERTIES: dict[str, int] = {
    "catBold": 41, "catItalic": 42, "catUnderline": 43, "catStrikeThru": 44,
    "catOverline": 45, "catSuperscript": 46, "catSubscript": 47, "catBorder": 48,
    "catColor": 49, "catKerning": 50,
}
FAKE_ANCHORS: dict[str, int] = {
    "catTopLeft": 1, "catMiddleLeft": 2, "catBottomLeft": 3, "catTopCenter": 4,
    "catMiddleCenter": 5, "catBottomCenter": 6, "catTopRight": 7, "catMiddleRight": 8,
    "catBottomRight": 9,
}
FRIENDLY: dict[str, str] = {
    "bold": "catBold", "italic": "catItalic", "underline": "catUnderline",
    "strikethrough": "catStrikeThru", "overline": "catOverline",
    "superscript": "catSuperscript", "subscript": "catSubscript", "frame": "catBorder",
    "color": "catColor", "kerning": "catKerning",
}
DEFAULT_FONT = "Default Font"
DEFAULT_SIZE = 3.5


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
    """DrawingText double: content writes wipe formatting, positions are
    1-based. `typelib=None` gives a text without COM type information."""

    def __init__(
        self, name: str = "Text.1", text: str = "", x: float = 0.0, y: float = 0.0, *,
        typelib: FakeTypeLib | None = DRAFTING_TYPELIB, wipe_frame_type: bool = True,
        table: Any = None, cell: tuple[int, int] | None = None,
    ) -> None:
        self.Name = name
        self.x, self.y = x, y
        self._text = str(text)
        self._chars = [self._blank() for _ in self._text]
        self._frame = 0
        self.wipe_frame_type = wipe_frame_type
        self.AnchorPosition = 1
        self.Angle = 0.0
        self.WrappingWidth = 0.0
        self.Leaders = Leaders()
        self.text_writes = 0
        self.calls: list[tuple] = []
        self.font_sizes: list[tuple] = []
        self.font_names: list[tuple] = []
        self.links: list[tuple] = []
        self.table, self.cell = table, cell
        if typelib is not None:
            self._oleobj_ = FakeOle(typelib)

    @staticmethod
    def _blank() -> dict[Any, Any]:
        return {"font": DEFAULT_FONT, "size": DEFAULT_SIZE}

    # ── content ──

    @property
    def Text(self) -> str:
        return self._text

    @Text.setter
    def Text(self, value: str) -> None:
        self._text = str(value)
        self._chars = [self._blank() for _ in self._text]  # the R428 wipe
        if self.wipe_frame_type:
            self._frame = 0
        self.text_writes += 1

    @property
    def FrameType(self) -> int:
        return self._frame

    @FrameType.setter
    def FrameType(self, value: int) -> None:
        self._frame = int(value)

    # ── 1-based substring access ──

    def _span(self, start: int, length: int) -> range:
        if start == 0 and length == 0:
            return range(len(self._chars))
        if start < 1:
            raise ValueError(f"E_INVALIDARG: position {start} with length {length} (positions are 1-based)")
        if length < 1 or start + length - 1 > len(self._chars):
            raise ValueError(f"E_INVALIDARG: {start}+{length} is outside a text of {len(self._chars)}")
        return range(start - 1, start - 1 + length)

    @staticmethod
    def _param(param: int) -> int:
        if param not in FAKE_TEXT_PROPERTIES.values():
            raise ValueError(f"E_INVALIDARG: unknown CatTextProperty {param}")
        return param

    def GetParameterOnSubString(self, param, start, length):
        span = self._span(start, length)
        self._param(param)
        return self._chars[span[0]].get(param, 0) if len(span) else 0

    def SetParameterOnSubString(self, param, start, length, value):
        span = self._span(start, length)
        self._param(param)
        self.calls.append(("SetParameterOnSubString", param, start, length, value))
        for i in span:
            self._chars[i][param] = int(value)

    def GetFontName(self, start, length):
        span = self._span(start, length)
        return self._chars[span[0]]["font"] if len(span) else DEFAULT_FONT

    def SetFontName(self, start, length, name):
        self.font_names.append((start, length, name))
        for i in self._span(start, length):
            self._chars[i]["font"] = str(name)

    def GetFontSize(self, start, length):
        span = self._span(start, length)
        return self._chars[span[0]]["size"] if len(span) else DEFAULT_SIZE

    def SetFontSize(self, start, length, size):
        self.font_sizes.append((start, length, size))
        for i in self._span(start, length):
            self._chars[i]["size"] = float(size)

    def InsertAttributeLink(self, *args):
        self.links.append(args)
        self.Text = str(args[2].GetAttributeValue(args[4]))  # rewrites the content: wipes

    # ── test helpers (1-based, friendly names) ──

    def style(self, start: int, length: int, **props: Any) -> WipingText:
        for key, value in props.items():
            for i in range(start - 1, start - 1 + length):
                if key in ("font", "size"):
                    self._chars[i][key] = value
                else:
                    self._chars[i][FAKE_TEXT_PROPERTIES[FRIENDLY[key]]] = int(value)
        return self

    def at(self, position: int) -> dict[str, Any]:
        """Non-default format of the character at a 1-based position."""
        raw = self._chars[position - 1]
        out: dict[str, Any] = {}
        for key, member in FRIENDLY.items():
            value = raw.get(FAKE_TEXT_PROPERTIES[member], 0)
            if value:
                out[key] = value
        if raw["font"] != DEFAULT_FONT:
            out["font"] = raw["font"]
        if raw["size"] != DEFAULT_SIZE:
            out["size"] = raw["size"]
        return out

    def framed(self) -> str:
        """The characters carrying a frame, as a string."""
        border = FAKE_TEXT_PROPERTIES["catBorder"]
        return "".join(c for c, raw in zip(self._text, self._chars) if raw.get(border, 0))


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
        item = WipingText(f"Text.{self.counter}", text, x, y, **self.text_options)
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
