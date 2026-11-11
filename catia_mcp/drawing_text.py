"""Safe text layer for DrawingText objects (texts and table cells).

What CATIA 3DEXPERIENCE does to text formatting, CONFIRMED LIVE on R428 SP6
(2026-11-10, probe kept outside the repository):

  1. Assigning ``DrawingText.Text`` (same or different content) WIPES every
     per-character property (bold, italic, overline, strikethrough,
     superscript, border, character ratio / spacing / kerning, a substring
     font size, ...). Whole-text attributes survive: FrameType,
     AnchorPosition, Angle, x, y, the whole-text font name and size.
  2. ``SetParameterOnSubString`` / ``GetParameterOnSubString`` positions are
     1-BASED: the first character is 1. A start of 0 with ANY count
     addresses the WHOLE text. Reading one position past the end returns the
     LAST character's value instead of failing, and writing there does
     nothing and raises nothing: this module therefore only ever reads and
     writes positions 1..len, and (0, 0) for the whole text.
  3. A line break is one position (the text string holds it as a newline).
  4. Not every CatTextProperty is a passive per-character value:
     catParagraph is an ACTION (setting it on a substring inserted a line
     break into the text and shifted every later position), catPlain does
     not read back, catAlignment applies to the whole paragraph, catFontName
     is an integer index and catFontSize is the size in 1/1000 mm (3500 for
     3.5 mm). None of these is snapshotted or replayed per character: line
     breaks are content, fonts go through Get/SetFontName and Get/SetFontSize
     (millimetres), the alignment is handled once for the whole text.
  5. Underline / overline and subscript / superscript are mutually exclusive.

Every text mutation of the drafting tools goes through this module:

    snapshot_format(text)                      per-character properties -> runs
    set_text_preserving(text, new, mapping)    write the content, replay the runs
    apply_format(text, start, length, props)   1-based range (or whole_text=True)

CatTextProperty values are read from the type library of the running CATIA
(``introspect.find_enum``) and matched by member NAME. When the type library
cannot be read, R428_TEXT_PROPERTIES (the values of the R428 SP6 type
library) are used. ``CATIA_MCP_CATTEXTPROPERTY`` (JSON object or
"catBold=1,catItalic=2") adds to or corrects either.

Still UNVERIFIED live: the colour encoding (catColor read 255 for black and
a write of 1 read back 255; packed RGBA with the alpha in the low byte fits
but is not established), SetFontName / SetFontSize on a SUBSTRING with real
values, characters outside the Basic Multilingual Plane, table cells. Every
write is read back and a mismatch is reported, never hidden; a missing
member is a typed UNSUPPORTED_CAPABILITY.
"""

from __future__ import annotations

import difflib
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any

from catia_mcp.automation import name_exists
from catia_mcp.drawing_model import TEXT_FRAME_ALIASES, TEXT_FRAMES, text_frame_name
from catia_mcp.errors import InvalidArgument, UnsupportedCapability

# ── property vocabulary ──

# Friendly property name -> CatTextProperty member names it may carry
# (case-insensitive). The VALUES come from the installation, never from here.
PROPERTY_MEMBERS: dict[str, tuple[str, ...]] = {
    "bold": ("catBold",),
    "italic": ("catItalic",),
    "underline": ("catUnderline",),
    "strikethrough": ("catStrikethrough", "catStrikeThru"),
    "overline": ("catOverline",),
    "superscript": ("catSuperscript",),
    "subscript": ("catSubscript",),
    "frame": ("catBorder",),
    "color": ("catColor",),
}
BOOLEAN_KEYS = frozenset(
    {"bold", "italic", "underline", "strikethrough", "overline", "superscript", "subscript"}
)
FONT_KEYS = ("font_name", "font_size")
FORMAT_KEYS = (*PROPERTY_MEMBERS, *FONT_KEYS)

TEXT_PROPERTY_ENUM = "CatTextProperty"
ENV_OVERRIDE = "CATIA_MCP_CATTEXTPROPERTY"

SOURCE_TYPELIB = "type_library"
SOURCE_ENV = "environment"
SOURCE_DEFAULT = "r428_confirmed_default"

# CatTextProperty as the R428 SP6 type library gives it (confirmed live,
# 2026-11-10). Used only when the type library of the running CATIA cannot
# be read; the live type library always wins.
R428_TEXT_PROPERTIES: dict[str, int] = {
    "catBold": 0, "catItalic": 1, "catUnderline": 2, "catOverline": 3, "catStrikethrough": 4,
    "catSubscript": 5, "catSuperscript": 6, "catFontSize": 7, "catParagraph": 8, "catPlain": 9,
    "catColor": 10, "catFontName": 11, "catBorder": 12, "catAlignment": 13, "catCharRatio": 14,
    "catCharSpacing": 15, "catKerning": 16,
}
# Members (lower case) that are passive per-character values: the ONLY ones
# snapshotted per character and replayed after a content write. A member this
# list does not know (a later release) is never replayed blindly: catParagraph
# showed that writing a "property" can change the text itself.
REPLAYABLE = frozenset({
    "catbold", "catitalic", "catunderline", "catoverline", "catstrikethrough", "catstrikethru",
    "catsubscript", "catsuperscript", "catcolor", "catborder", "catcharratio", "catcharspacing",
    "catkerning",
})
PARAGRAPH, PLAIN, ALIGNMENT = "catparagraph", "catplain", "catalignment"
FONT_MEMBERS = {"catfontname": "font_name", "catfontsize": "font_size"}
SPECIAL = frozenset({PARAGRAPH, PLAIN, ALIGNMENT, *FONT_MEMBERS})
# Setting one clears the other (confirmed live on R428 SP6).
EXCLUSIVE_PAIRS = (("underline", "overline"), ("subscript", "superscript"))
# catFontSize through Get/SetParameterOnSubString: 1/1000 mm.
FONT_SIZE_UNITS_PER_MM = 1000
# Per-character values that are the default, not formatting (lower-case key).
NON_ZERO_DEFAULTS: dict[str, int] = {"catcharratio": 100}
# GetParameterOnSubString(catAlignment, 0, 0) on a text of mixed alignment.
MIXED_ALIGNMENT = -1

MAPPINGS = ("prefix", "proportional", "match", "explicit")
# Cap of a READ (one COM round trip per character and property).
DEFAULT_MAX_CHARS = 400
# A content write with preservation scans the WHOLE text: a capped scan would
# drop every format past the cap. Above this ceiling the write is refused
# before anything changes.
WRITE_MAX_CHARS = 4000
# Properties a NEW character (inserted or appended) does not take from its
# neighbour: a frame around one flag number must not grow over added words.
NOT_INHERITED = ("frame",)

# Whole-text attributes snapshotted around a content write and put back when
# the write changed them. Confirmed live on R428 SP6 (2026-11-10): FrameType,
# AnchorPosition and Angle survive a content write. READING WrappingWidth
# raises there for a text without wrapping, so every read is guarded.
WHOLE_ATTRS = ("FrameType", "AnchorPosition", "Angle", "WrappingWidth")

# CatTextAnchorPosition as documented for V5 Drafting automation. Used only
# when the type library cannot be read; UNVERIFIED on R428, always read back.
ANCHOR_ENUM = "CatTextAnchorPosition"
ANCHOR_MEMBERS: dict[str, str] = {
    "top_left": "catTopLeft", "middle_left": "catMiddleLeft", "bottom_left": "catBottomLeft",
    "top_center": "catTopCenter", "middle_center": "catMiddleCenter", "bottom_center": "catBottomCenter",
    "top_right": "catTopRight", "middle_right": "catMiddleRight", "bottom_right": "catBottomRight",
}
ANCHORS_V5_DOCUMENTED: dict[str, int] = {
    "top_left": 1, "middle_left": 2, "bottom_left": 3,
    "top_center": 4, "middle_center": 5, "bottom_center": 6,
    "top_right": 7, "middle_right": 8, "bottom_right": 9,
}

_MISSING = object()


# ── CatTextProperty resolution ──


@dataclass(frozen=True)
class PropertyTable:
    """Property key -> CatTextProperty value, and where the values came from."""

    # Replayable per-character properties only (see REPLAYABLE).
    ids: dict[str, int]
    source: str
    # Every member of the enum, as the installation names it.
    members: dict[str, int] = field(default_factory=dict)
    # Lower-case member -> value of the members handled apart (SPECIAL).
    special: dict[str, int] = field(default_factory=dict)
    # Members this module does not know: reported, never replayed.
    unknown: dict[str, int] = field(default_factory=dict)

    def describe(self) -> dict[str, Any]:
        return {"source": self.source, "members": dict(self.members), "not_replayed": dict(self.unknown)}


def _friendly(member: str) -> str:
    low = member.lower()
    for key, names in PROPERTY_MEMBERS.items():
        if low in (n.lower() for n in names):
            return key
    return member


def _table_from_members(members: dict[str, int], source: str) -> PropertyTable:
    ids: dict[str, int] = {}
    special: dict[str, int] = {}
    unknown: dict[str, int] = {}
    for member, value in members.items():
        low = member.lower()
        if low in REPLAYABLE:
            ids.setdefault(_friendly(member), int(value))
        elif low in SPECIAL:
            special.setdefault(low, int(value))
        else:
            unknown[member] = int(value)
    return PropertyTable(
        ids=ids, source=source, members={k: int(v) for k, v in members.items()},
        special=special, unknown=unknown,
    )


def _parse_override(raw: str) -> dict[str, int]:
    raw = raw.strip()
    if not raw:
        return {}
    try:
        if raw.startswith("{"):
            return {str(k): int(v) for k, v in json.loads(raw).items()}
        pairs = [p.split("=", 1) for p in re.split(r"[,;]", raw) if p.strip()]
        return {k.strip(): int(v) for k, v in pairs}
    except (ValueError, TypeError, AttributeError) as error:
        raise InvalidArgument(
            f"{ENV_OVERRIDE} is not a JSON object or a 'catBold=1,catItalic=2' list: {error}"
        ) from None


def enum_from_typelib(obj: Any, enum_name: str) -> dict[str, int] | None:
    """Members of an enum of the object's own type library, or None when the
    object carries no COM type information (a stub, or no pywin32)."""
    if getattr(obj, "_oleobj_", None) is None:
        return None
    from catia_mcp.introspect import find_enum

    try:
        return find_enum([obj], enum_name)
    except Exception:  # noqa: BLE001 - type information is optional
        return None


_CACHE: dict[str, Any] = {}


def reset_cache() -> None:
    """Forget the enum tables read from the type library (tests, re-attach)."""
    _CACHE.clear()


def _cached_enum(obj: Any, enum_name: str) -> dict[str, int] | None:
    if enum_name in _CACHE:
        return _CACHE[enum_name]
    members = enum_from_typelib(obj, enum_name)
    if members:
        _CACHE[enum_name] = members
    return members or None


def property_table(text_obj: Any) -> PropertyTable:
    """The CatTextProperty table of this installation: the type library, else
    the values confirmed on R428 SP6. The environment override ADDS to or
    CORRECTS individual members of that base, it never replaces it."""
    raw = os.environ.get(ENV_OVERRIDE)
    override = _parse_override(raw) if raw and raw.strip() else {}
    members = _cached_enum(text_obj, TEXT_PROPERTY_ENUM)
    source = SOURCE_TYPELIB if members else SOURCE_DEFAULT
    members = members or R428_TEXT_PROPERTIES
    if not override:
        return _table_from_members(members, source)
    # Member names are matched case-insensitively; the override goes first
    # so that it also wins between two spellings of one property.
    canonical = {member.lower(): member for member in members}
    merged = {canonical.get(member.lower(), member): value for member, value in override.items()}
    for member, value in members.items():
        merged.setdefault(member, value)
    return _table_from_members(merged, SOURCE_ENV)


def anchor_code(text_obj: Any, anchor: str) -> tuple[int, str]:
    """(CatTextAnchorPosition value, source) for 'top_left' ... 'bottom_right'."""
    key = str(anchor or "").strip().lower().replace("-", "_").replace(" ", "_")
    if key not in ANCHOR_MEMBERS:
        raise InvalidArgument(f"Unknown anchor '{anchor}'. Use one of: {', '.join(ANCHOR_MEMBERS)}.")
    members = _cached_enum(text_obj, ANCHOR_ENUM) or {}
    wanted = ANCHOR_MEMBERS[key].lower()
    for member, value in members.items():
        if member.lower() == wanted:
            return int(value), SOURCE_TYPELIB
    return ANCHORS_V5_DOCUMENTED[key], "v5_documented_unverified"


def anchor_name(text_obj: Any, code: Any) -> str | None:
    try:
        number = int(code)
    except (TypeError, ValueError):
        return None
    members = _cached_enum(text_obj, ANCHOR_ENUM) or {}
    by_member = {v.lower(): k for k, v in ANCHOR_MEMBERS.items()}
    for member, value in members.items():
        if int(value) == number and member.lower() in by_member:
            return by_member[member.lower()]
    if not members:
        for key, value in ANCHORS_V5_DOCUMENTED.items():
            if value == number:
                return key
    return f"unknown({number})"


# ── value encoding ──


def color_to_code(value: Any) -> int:
    """'#RRGGBB' / '#RRGGBBAA' -> the signed 32-bit RGBA long of CATIA text
    colours (R<<24 | G<<16 | B<<8 | A; opaque red = -16776961, as in the V5
    DrawingTextProperties.Color reference).

    NOT ESTABLISHED on R428 SP6: live, catColor read 255 for default black
    and a write of 1 read back 255, which fits this packing (alpha forced to
    255) but does not prove it. Callers read the value back and report a
    mismatch; a replay copies the raw integer and needs no encoding."""
    if isinstance(value, bool):
        raise InvalidArgument(f"Invalid colour {value!r}: use '#RRGGBB'.")
    if isinstance(value, int):
        return value
    match = re.fullmatch(r"#?([0-9a-fA-F]{6})([0-9a-fA-F]{2})?", str(value).strip())
    if not match:
        raise InvalidArgument(f"Invalid colour {value!r}: use '#RRGGBB' (or '#RRGGBBAA').")
    unsigned = (int(match.group(1), 16) << 8) | int(match.group(2) or "FF", 16)
    return unsigned - (1 << 32) if unsigned >= (1 << 31) else unsigned


def code_to_color(code: Any) -> str | None:
    try:
        unsigned = int(code) & 0xFFFFFFFF
    except (TypeError, ValueError):
        return None
    rgb, alpha = unsigned >> 8, unsigned & 0xFF
    return f"#{rgb:06X}" if alpha == 0xFF else f"#{rgb:06X}{alpha:02X}"


def frame_to_code(value: Any) -> int:
    if isinstance(value, bool):
        raise InvalidArgument(f"Invalid frame {value!r}.")
    if isinstance(value, int):
        return value
    key = str(value or "").strip().lower()
    key = TEXT_FRAME_ALIASES.get(key, key)
    if key not in TEXT_FRAMES:
        names = sorted([*TEXT_FRAMES, *TEXT_FRAME_ALIASES])
        raise InvalidArgument(
            f"Unknown frame '{value}'. Use one of: {', '.join(names)} (or the integer "
            "CatTextFrameType code)."
        )
    return TEXT_FRAMES[key]


def _encode(key: str, value: Any) -> Any:
    if key == "font_name":
        name = str(value or "").strip()
        if not name:
            raise InvalidArgument("'font_name' must not be empty.")
        return name
    if key == "font_size":
        try:
            size = float(value)
        except (TypeError, ValueError):
            raise InvalidArgument(f"'font_size' must be a number, got {value!r}.") from None
        if not size > 0:
            raise InvalidArgument("'font_size' must be positive (mm).")
        return size
    if key in BOOLEAN_KEYS:
        if isinstance(value, bool) or value in (0, 1):
            return int(bool(value))
        raise InvalidArgument(f"'{key}' must be true or false, got {value!r}.")
    if key == "frame":
        return frame_to_code(value)
    if key == "color":
        return color_to_code(value)
    if isinstance(value, bool):
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError):
        raise InvalidArgument(f"Property '{key}' needs an integer value, got {value!r}.") from None


def public_value(key: str, value: Any) -> Any:
    """A raw property value as tools report it."""
    if value is None:
        return None
    if key in BOOLEAN_KEYS:
        return bool(value)
    if key == "frame":
        return text_frame_name(value)
    if key == "color":
        return code_to_color(value)
    return value


def _is_default(key: str, value: Any) -> bool:
    if key in FONT_KEYS:
        return False
    if key == "color":
        # 0 and opaque black (255, the live default): not worth a run.
        return value in (0, 255, None)
    if value == NON_ZERO_DEFAULTS.get(key.lower()):
        return True
    return not value


# ── low-level COM access ──


def _get_param(text_obj: Any, pid: int, start: int, length: int) -> int:
    return int(text_obj.GetParameterOnSubString(pid, start, length))


def font_size_to_param(size_mm: float) -> int:
    """Millimetres -> the catFontSize substring value (1/1000 mm: 3.5 -> 3500)."""
    return round(float(size_mm) * FONT_SIZE_UNITS_PER_MM)


def param_to_font_size(raw: Any) -> float:
    return round(int(raw) / FONT_SIZE_UNITS_PER_MM, 6)


def _size_param(text_obj: Any, table: PropertyTable, member: str) -> int | None:
    """The catFontSize id when the size has to go through the substring
    parameter because the text exposes no Get/SetFontSize, else None."""
    if name_exists(text_obj, member):
        return None
    twin = "GetParameterOnSubString" if member.startswith("Get") else "SetParameterOnSubString"
    return table.special.get("catfontsize") if name_exists(text_obj, twin) else None


def _read(
    text_obj: Any, table: PropertyTable, key: str, start: int, length: int, size_param: int | None = None
) -> Any:
    if key == "font_name":
        return str(text_obj.GetFontName(start, length))
    if key == "font_size":
        if size_param is not None:
            return param_to_font_size(_get_param(text_obj, size_param, start, length))
        return round(float(text_obj.GetFontSize(start, length)), 6)
    return _get_param(text_obj, table.ids[key], start, length)


def _write(text_obj: Any, pid: int | None, key: str, start: int, length: int, value: Any) -> None:
    if key == "font_name":
        text_obj.SetFontName(start, length, str(value))
    elif key == "font_size" and pid is not None:
        # No SetFontSize on this text: catFontSize, in 1/1000 mm.
        text_obj.SetParameterOnSubString(pid, start, length, font_size_to_param(value))
    elif key == "font_size":
        text_obj.SetFontSize(start, length, float(value))
    else:
        text_obj.SetParameterOnSubString(pid, start, length, int(value))


def content_of(text_obj: Any, reader: Any = None) -> str:
    value = reader() if reader is not None else text_obj.Text
    return "" if value is None else str(value)


def validate_range(
    text_length: int, start: Any = None, length: Any = None, whole_text: bool = False
) -> tuple[int, int]:
    """The (first character, count) pair to hand to CATIA.

    Character positions are 1-BASED (confirmed live on R428 SP6).
    ``whole_text=True`` gives CATIA's whole-text form (0, 0). A literal
    start of 0 is refused: CATIA takes a start of 0 with ANY count as the
    whole text, so a 0-based index would silently format everything. A range
    past the end is refused too: CATIA would silently do nothing."""
    if whole_text:
        if start is not None or length is not None:
            raise InvalidArgument("Pass either whole_text=true or start and length, not both.")
        return 0, 0
    if start is None or length is None:
        raise InvalidArgument("Pass start and length (1-based), or whole_text=true.")
    if isinstance(start, bool) or isinstance(length, bool):
        raise InvalidArgument("start and length must be integers.")
    try:
        first, count = int(start), int(length)
    except (TypeError, ValueError):
        raise InvalidArgument(f"start and length must be integers, got {start!r} and {length!r}.") from None
    if first != start or count != length:
        raise InvalidArgument(f"start and length must be integers, got {start!r} and {length!r}.")
    if first < 1:
        raise InvalidArgument(
            f"start={first} is invalid: character positions are 1-based (the first character "
            "is 1). Pass whole_text=true to address the whole text."
        )
    if count < 1:
        raise InvalidArgument(f"length={count} is invalid: it must be at least 1.")
    if first + count - 1 > text_length:
        raise InvalidArgument(
            f"Characters {first}..{first + count - 1} are outside the text, which has "
            f"{text_length} character(s)."
        )
    return first, count


def find_substring(content: str, substring: str, occurrence: Any = None) -> tuple[int, int]:
    """1-based (start, length) of `substring` in `content`. Without
    `occurrence` it must occur exactly once."""
    if not substring:
        raise InvalidArgument("'substring' must not be empty.")
    starts = [m.start() for m in re.finditer(re.escape(substring), content)]
    if not starts:
        raise InvalidArgument(f"{substring!r} does not occur in the text {content!r}.")
    if occurrence is None:
        if len(starts) > 1:
            raise InvalidArgument(
                f"{substring!r} occurs {len(starts)} times in {content!r} (at characters "
                f"{', '.join(str(s + 1) for s in starts)}): pass 'occurrence' or start and length."
            )
        index = 0
    else:
        if isinstance(occurrence, bool) or not isinstance(occurrence, int) or occurrence < 1:
            raise InvalidArgument(f"'occurrence' must be a positive integer, got {occurrence!r}.")
        if occurrence > len(starts):
            raise InvalidArgument(f"{substring!r} occurs only {len(starts)} time(s) in the text.")
        index = occurrence - 1
    return starts[index] + 1, len(substring)


# ── snapshot ──


@dataclass
class TextFormat:
    """Per-character format of a text at one moment."""

    text: str
    scanned: int
    chars: list[dict[str, Any]]
    whole: dict[str, Any]
    table: PropertyTable
    missing: list[str]
    unreadable: dict[str, str]
    # 1-based position of the first failed read of each unreadable key: 1 =
    # not readable on this text at all, more = readable until that character.
    unreadable_at: dict[str, int] = field(default_factory=dict)

    @property
    def length(self) -> int:
        return len(self.text)

    @property
    def truncated(self) -> bool:
        return self.scanned < self.length

    @property
    def keys(self) -> list[str]:
        seen: dict[str, None] = {}
        for row in self.chars:
            for key in row:
                seen.setdefault(key)
        return list(seen)

    @property
    def can_preserve(self) -> bool:
        """True when a content write can be followed by a faithful replay."""
        if "GetParameterOnSubString" in self.missing or "SetParameterOnSubString" in self.missing:
            return False
        if not self.scanned:
            return True
        return any(key not in FONT_KEYS for key in self.keys)

    def runs(self, compact: bool = True) -> list[dict[str, Any]]:
        """Adjacent characters with equal properties, 1-based."""
        out: list[dict[str, Any]] = []
        begin = 0
        for i in range(1, self.scanned + 1):
            if i < self.scanned and self.chars[i] == self.chars[begin]:
                continue
            raw = self.chars[begin]
            properties = {
                key: public_value(key, value)
                for key, value in raw.items()
                if not (compact and _is_default(key, value))
            }
            run: dict[str, Any] = {
                "start": begin + 1,
                "length": i - begin,
                "text": self.text[begin:i],
                "properties": properties,
            }
            if not compact:
                run["raw"] = dict(raw)
            out.append(run)
            begin = i
        return out

    def to_dict(self, compact: bool = True) -> dict[str, Any]:
        runs = self.runs(compact)
        whole: dict[str, Any] = {}
        if "FrameType" in self.whole:
            whole["frame"] = text_frame_name(self.whole["FrameType"])
            whole["frame_code"] = self.whole["FrameType"]
        for key in FONT_KEYS:
            if key in self.whole:
                whole[key] = self.whole[key]
            # One font for the whole text: say it once, not on every run.
            values = {row.get(key, _MISSING) for row in self.chars}
            if compact and len(values) == 1 and _MISSING not in values:
                whole[key] = next(iter(values))
                for run in runs:
                    run["properties"].pop(key, None)
        return {
            "length": self.length,
            "scanned": self.scanned,
            "truncated": self.truncated,
            "uniform": len(runs) <= 1,
            "runs": runs,
            "whole_text": whole,
            "enum_source": self.table.source,
            "unsupported": list(self.missing),
            # Properties whose read failed: absent from the runs, NOT default.
            "unreadable": dict(self.unreadable),
        }


_MEMBERS = (
    "GetParameterOnSubString", "SetParameterOnSubString",
    "GetFontName", "GetFontSize", "SetFontName", "SetFontSize",
)


def _read_whole(text_obj: Any, missing: list[str], table: PropertyTable | None = None) -> dict[str, Any]:
    whole: dict[str, Any] = {}
    # The alignment is a paragraph property: one whole-text read (0, 0), not
    # a per-character run (MIXED_ALIGNMENT when the paragraphs differ).
    pid = table.special.get(ALIGNMENT) if table is not None else None
    if pid is not None and "GetParameterOnSubString" not in missing:
        try:
            whole["alignment"] = _get_param(text_obj, pid, 0, 0)
        except Exception:  # noqa: BLE001, S110 - guarded COM read
            pass
    for attr in WHOLE_ATTRS:
        try:
            value = getattr(text_obj, attr)
        except Exception:  # noqa: BLE001, S112 - guarded COM read
            continue
        if callable(value) or value is None:
            continue
        try:
            whole[attr] = int(value) if attr in ("FrameType", "AnchorPosition") else float(value)
        except (TypeError, ValueError):
            continue
    # Whole-text form (0, 0): GetFontName / GetFontSize(0, 0) confirmed live
    # on R428 SP6 (the size in mm, also on a text of mixed sizes).
    if "GetFontName" not in missing:
        try:
            whole["font_name"] = str(text_obj.GetFontName(0, 0))
        except Exception:  # noqa: BLE001, S110 - guarded COM read
            pass
    if "GetFontSize" not in missing:
        try:
            whole["font_size"] = round(float(text_obj.GetFontSize(0, 0)), 6)
        except Exception:  # noqa: BLE001, S110 - guarded COM read
            pass
    return whole


def snapshot_format(
    text_obj: Any,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    table: PropertyTable | None = None,
    reader: Any = None,
    keys: list[str] | None = None,
    read_only: bool = False,
) -> TextFormat:
    """Read the format of every character (1-based GetParameterOnSubString /
    GetFontName / GetFontSize, one character at a time, positions 1..len
    only: 0 is the whole text and len+1 answers for the last character) of at most
    `max_chars` characters. Read-only; never raises for a missing member:
    `missing` and `unreadable` say what could not be read (a failed read is
    retried once; a key that still fails is dropped from EVERY row and
    `unreadable_at` holds the position of the failure). `read_only=True`
    does not even probe for the setters (a pure reader has no use for them;
    `can_preserve` is then meaningless)."""
    table = table or property_table(text_obj)
    content = content_of(text_obj, reader)
    scanned = min(len(content), max(0, int(max_chars)))
    members = [m for m in _MEMBERS if m.startswith("Get")] if read_only else _MEMBERS
    missing = [m for m in members if not name_exists(text_obj, m)]
    active = [] if "GetParameterOnSubString" in missing else [
        k for k in table.ids if keys is None or k in keys
    ]
    size_param = _size_param(text_obj, table, "GetFontSize")
    active += [
        k for k, member in (("font_name", "GetFontName"), ("font_size", "GetFontSize"))
        if (member not in missing or (k == "font_size" and size_param is not None))
        and (keys is None or k in keys)
    ]
    chars: list[dict[str, Any]] = []
    unreadable: dict[str, str] = {}
    unreadable_at: dict[str, int] = {}
    for pos in range(1, scanned + 1):
        row: dict[str, Any] = {}
        for key in list(active):
            try:
                row[key] = _read(text_obj, table, key, pos, 1, size_param)
            except Exception:  # noqa: BLE001 - guarded COM read, retried once
                # A busy server rejects single calls (RPC_E_CALL_REJECTED).
                try:
                    row[key] = _read(text_obj, table, key, pos, 1, size_param)
                except Exception as error:  # noqa: BLE001 - guarded COM read
                    unreadable[key] = str(error)
                    unreadable_at[key] = pos
                    active.remove(key)
        chars.append(row)
    for row in chars:
        for key in unreadable:
            row.pop(key, None)
    return TextFormat(
        text=content, scanned=scanned, chars=chars, whole=_read_whole(text_obj, missing, table),
        table=table, missing=missing, unreadable=unreadable, unreadable_at=unreadable_at,
    )


# ── mapping old characters onto new ones ──


def _inherit(row: dict[str, Any]) -> dict[str, Any]:
    """The format a NEW character takes from its neighbour: everything but
    the NOT_INHERITED properties, which are set to 'none' explicitly (so the
    replay also clears them where CATIA extended them itself)."""
    return {key: (0 if key in NOT_INHERITED else value) for key, value in row.items()}


def _map(
    old: list[dict[str, Any]], old_text: str, new_text: str, mapping: str, complete: bool
) -> tuple[list[dict[str, Any] | None], list[tuple[int, int, int]]]:
    """map_format plus the stretches of new characters: 0-based
    (start, length, index in the NEW text of the character they inherit from)."""
    n_old, n_new = len(old), len(new_text)
    if not n_old or not n_new:
        return [None] * n_new, []
    if mapping == "prefix":
        tail = _inherit(old[-1]) if complete else None
        spans = [(n_old, n_new - n_old, n_old - 1)] if complete and n_new > n_old else []
        return [old[i] if i < n_old else tail for i in range(n_new)], spans
    if mapping == "proportional":
        if not complete:
            return [old[i] if i < n_old else None for i in range(n_new)], []
        return [old[min(n_old - 1, i * n_old // n_new)] for i in range(n_new)], []
    if mapping == "match":
        target: list[dict[str, Any] | None] = [None] * n_new
        spans = []
        matcher = difflib.SequenceMatcher(None, old_text[:n_old], new_text, autojunk=False)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                for k in range(j2 - j1):
                    target[j1 + k] = old[i1 + k]
            elif tag == "replace":
                for k in range(j2 - j1):
                    target[j1 + k] = old[i1 + min(i2 - i1 - 1, k * (i2 - i1) // (j2 - j1))]
            elif tag == "insert":
                if i1 >= n_old and not complete:
                    continue
                # An insert sits between unchanged stretches: the character
                # before it (or, at the very start, the one after it).
                source = _inherit(old[i1 - 1] if i1 > 0 else old[0])
                for j in range(j1, j2):
                    target[j] = source
                spans.append((j1, j2 - j1, j1 - 1 if i1 > 0 else j2))
        return target, spans
    raise InvalidArgument(f"Unknown mapping '{mapping}'. Use one of: {', '.join(MAPPINGS)}.")


def map_format(
    old: list[dict[str, Any]], old_text: str, new_text: str, mapping: str, *, complete: bool = True
) -> list[dict[str, Any] | None]:
    """Format each character of `new_text` should carry, taken from `old`
    (the per-character format of `old_text`); None = leave as CATIA made it.

    prefix        character i keeps the format of old character i; characters
                  past the old end inherit from the last old character.
    proportional  run boundaries are scaled by new length / old length.
    match         unchanged stretches keep their format wherever they moved;
                  replaced stretches are scaled inside the replacement;
                  inserted characters inherit from the character before.
    Inheriting means font, weight, style and colour, never a frame
    (NOT_INHERITED): new characters next to a framed one are not framed.
    A line break is an ordinary character here (one position in CATIA too).
    `complete` is False when `old` covers only the head of the old text: then
    nothing is invented past it."""
    return _map(old, old_text, new_text, mapping, complete)[0]


def _diff_ops(
    target: list[dict[str, Any] | None], current: list[dict[str, Any]], keys: list[str]
) -> list[tuple[str, int, int, Any]]:
    """(key, 1-based start, length, value) writes that turn `current` into
    `target`, one per stretch of equal value."""
    ops: list[tuple[str, int, int, Any]] = []
    n = min(len(target), len(current))
    # Fonts first: a font change must not undo a property set before it.
    for key in sorted(keys, key=lambda k: (k not in FONT_KEYS, k)):
        i = 0
        while i < n:
            wanted = target[i].get(key, _MISSING) if target[i] is not None else _MISSING
            if wanted is _MISSING or current[i].get(key, _MISSING) == wanted:
                i += 1
                continue
            j = i + 1
            while (
                j < n
                and target[j] is not None
                and target[j].get(key, _MISSING) == wanted
                and current[j].get(key, _MISSING) != wanted
            ):
                j += 1
            ops.append((key, i + 1, j - i, wanted))
            i = j
    return ops


def _op_row(key: str, start: int, length: int, value: Any, **extra: Any) -> dict[str, Any]:
    return {"property": key, "start": start, "length": length, "value": public_value(key, value), **extra}


# ── explicit properties ──


def _refuse_special(table: PropertyTable, pid: int, asked: Any, whole: bool) -> None:
    """Refuse the CatTextProperty members that are not per-character values."""
    by_id = {value: low for low, value in table.special.items()}
    low = by_id.get(pid)
    if low == PARAGRAPH:
        raise InvalidArgument(
            f"'{asked}' is catParagraph, which is not a format: setting it INSERTS A LINE BREAK "
            "into the text (seen live on R428 SP6). Put the line break in the text itself "
            "(a newline in catia_drawing_edit_text). Nothing was written."
        )
    if low == PLAIN:
        raise InvalidArgument(
            f"'{asked}' is catPlain, which does not read back and whose effect is not "
            "established (live on R428 SP6 the other properties of the range were still set "
            "after it): it is not offered. Clear properties one by one (bold=false, "
            "frame='none', ...). Nothing was written."
        )
    if low in FONT_MEMBERS:
        raise InvalidArgument(
            f"'{asked}' is {low}: use '{FONT_MEMBERS[low]}' (a font name, or a size in mm; the "
            "raw catFontSize value is in 1/1000 mm and catFontName is an index). Nothing was written."
        )
    if low == ALIGNMENT and not whole:
        raise InvalidArgument(
            f"'{asked}' is catAlignment, which applies to whole paragraphs, not to a "
            "character range: pass it with whole_text=true. Nothing was written."
        )


def _resolve_properties(
    text_obj: Any, table: PropertyTable, properties: Any, whole: bool = False
) -> list[tuple[str, int | None, Any]]:
    """Validated [(key, CatTextProperty id or None for fonts, COM value)].
    Raises InvalidArgument / UnsupportedCapability before anything is written."""
    if not isinstance(properties, dict) or not properties:
        raise InvalidArgument(
            f"Pass at least one property to apply: {', '.join(FORMAT_KEYS)}."
        )
    resolved: list[tuple[str, int | None, Any]] = []
    for raw_key, value in properties.items():
        if value is None:
            continue
        key = str(raw_key).strip()
        low = key.lower()
        if low in FONT_KEYS:
            member = "SetFontName" if low == "font_name" else "SetFontSize"
            via = _size_param(text_obj, table, member) if low == "font_size" else None
            if not name_exists(text_obj, member) and via is None:
                raise UnsupportedCapability(f"This text exposes no {member}: '{low}' cannot be set.")
            resolved.append((low, via, _encode(low, value)))
            continue
        if not name_exists(text_obj, "SetParameterOnSubString"):
            raise UnsupportedCapability(
                "This text exposes no SetParameterOnSubString: character formatting is not "
                "available through automation on this release."
            )
        if low in PROPERTY_MEMBERS:
            if low not in table.ids:
                raise UnsupportedCapability(
                    f"The CatTextProperty value for '{low}' ({' / '.join(PROPERTY_MEMBERS[low])}) "
                    f"is unknown on this installation (enum source: {table.source}; members "
                    f"found: {', '.join(table.members) or 'none'}). Nothing was written. Read "
                    "the enum with catia_inspect_api (enum CatTextProperty) and either set "
                    f"{ENV_OVERRIDE}='catBold=<n>,...' (it adds to or corrects the members it "
                    "names; every other property is still read and replayed) or pass the "
                    "numeric id as the property key."
                )
            resolved.append((low, table.ids[low], _encode(low, value)))
            continue
        number = re.fullmatch(r"(?:param_)?(\d+)", low)
        if number:
            _refuse_special(table, int(number.group(1)), raw_key, whole)
            resolved.append((key, int(number.group(1)), _encode(key, value)))
            continue
        by_member = {m.lower(): (m, v) for m, v in table.members.items()}
        if low in by_member:
            member, pid = by_member[low]
            _refuse_special(table, pid, raw_key, whole)
            resolved.append((_friendly(member), pid, _encode(_friendly(member), value)))
            continue
        raise InvalidArgument(
            f"Unknown text property '{raw_key}'. Use one of: {', '.join(FORMAT_KEYS)}, a "
            "CatTextProperty member name of this installation "
            f"({', '.join(table.members) or 'none readable'}), or a numeric id."
        )
    if not resolved:
        raise InvalidArgument("Every property passed was null: nothing to apply.")
    switched_on = {key for key, _, value in resolved if value}
    for first, second in EXCLUSIVE_PAIRS:
        if first in switched_on and second in switched_on:
            raise InvalidArgument(
                f"'{first}' and '{second}' are mutually exclusive in CATIA (setting one clears "
                "the other): pass only one of them. Nothing was written."
            )
    return resolved


def normalise_runs(text_obj: Any, table: PropertyTable, runs: Any, text_length: int) -> list[dict[str, Any]]:
    """Validate explicit runs [{start, length, properties}] (1-based, or
    whole_text=true) against a text of `text_length` characters."""
    if not isinstance(runs, list) or not runs:
        raise InvalidArgument("'runs' must be a non-empty list of {start, length, properties}.")
    out = []
    for run in runs:
        if not isinstance(run, dict):
            raise InvalidArgument(f"Each run must be an object, got {run!r}.")
        unknown = set(run) - {"start", "length", "whole_text", "properties"}
        if unknown:
            raise InvalidArgument(f"Unknown run key(s) {sorted(unknown)}.")
        first, count = validate_range(
            text_length, run.get("start"), run.get("length"), bool(run.get("whole_text"))
        )
        out.append({
            "start": first, "length": count,
            "ops": _resolve_properties(text_obj, table, run.get("properties"), bool(run.get("whole_text"))),
        })
    return out


# ── apply ──


def apply_format(
    text_obj: Any,
    start: Any = None,
    length: Any = None,
    properties: dict[str, Any] | None = None,
    *,
    whole_text: bool = False,
    table: PropertyTable | None = None,
    reader: Any = None,
    max_verify_chars: int = DEFAULT_MAX_CHARS,
) -> dict[str, Any]:
    """Apply properties to characters start .. start+length-1 (1-BASED), or
    to the whole text with whole_text=True, then read every one back.

    Returns {"range", "applied": [...], "failed": [...], "enum_source"};
    each applied row carries "verified" (True, False, or None when it cannot
    be read back). Argument and capability problems raise before any write."""
    table = table or property_table(text_obj)
    content = content_of(text_obj, reader)
    first, count = validate_range(len(content), start, length, whole_text)
    ops = _resolve_properties(text_obj, table, properties, bool(whole_text))
    applied: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    if whole_text:
        positions = range(1, min(len(content), max_verify_chars) + 1)
    else:
        positions = range(first, min(first + count, first + max_verify_chars))
    for key, pid, value in ops:
        try:
            _write(text_obj, pid, key, first, count, value)
        except Exception as error:  # noqa: BLE001 - reported per property
            failed.append({"property": key, "value": public_value(key, value), "error": str(error)})
            continue
        row: dict[str, Any] = {"property": key, "value": public_value(key, value), "verified": None}
        getter = {"font_name": "GetFontName", "font_size": "GetFontSize"}.get(key, "GetParameterOnSubString")
        read_size = _size_param(text_obj, table, "GetFontSize") if key == "font_size" else None
        if name_exists(text_obj, getter) or read_size is not None:
            row["verified"] = True if positions else None
            for pos in positions:
                try:
                    if key == "font_name":
                        actual: Any = str(text_obj.GetFontName(pos, 1))
                    elif key == "font_size":
                        actual = _read(text_obj, table, key, pos, 1, read_size)
                    else:
                        actual = _get_param(text_obj, pid, pos, 1)
                except Exception as error:  # noqa: BLE001 - guarded COM read
                    row.update(verified=None, read_back_error=str(error))
                    break
                same = abs(actual - value) < 1e-6 if key == "font_size" else actual == value
                if not same:
                    row.update(verified=False, read_back=public_value(key, actual), read_back_at=pos)
                    break
        applied.append(row)
    return {
        "range": {
            "whole_text": bool(whole_text),
            "start": None if whole_text else first,
            "length": None if whole_text else count,
            "text": content if whole_text else content[first - 1:first - 1 + count],
        },
        "applied": applied,
        "failed": failed,
        "enum_source": table.source,
    }


# ── content write with replay ──


def _restore_alignment(text_obj: Any, before: TextFormat, report: dict[str, Any]) -> None:
    """The paragraph alignment after a content write. A text that had ONE
    alignment gets it back through the whole-text form (0, 0) when the write
    changed it; a text of mixed alignments is only reported (which paragraph
    carried which is not something a read gives back reliably). The
    whole-text catAlignment WRITE is unverified live: it is read back."""
    wanted = before.whole.get("alignment")
    pid = before.table.special.get(ALIGNMENT)
    if wanted is None or pid is None:
        return
    try:
        now = _get_param(text_obj, pid, 0, 0)
    except Exception:  # noqa: BLE001 - guarded COM read
        return
    if now == wanted:
        return
    if wanted == MIXED_ALIGNMENT:
        report["warnings"].append(
            "The paragraphs of this text had different alignments before the content write "
            "and no longer do: the alignment is a paragraph property and was not put back. "
            "Check the text with catia_screenshot."
        )
        return
    try:
        text_obj.SetParameterOnSubString(pid, 0, 0, wanted)
        back = _get_param(text_obj, pid, 0, 0)
    except Exception as error:  # noqa: BLE001 - reported
        report["whole_text_not_restored"]["alignment"] = {"wanted": wanted, "error": str(error)}
        return
    if back == wanted:
        report["whole_text_restored"]["alignment"] = wanted
    else:
        report["whole_text_not_restored"]["alignment"] = {"wanted": wanted, "read_back": back}


def _restore_whole(text_obj: Any, before: TextFormat, report: dict[str, Any]) -> None:
    _restore_alignment(text_obj, before, report)
    for attr in WHOLE_ATTRS:
        if attr not in before.whole:
            continue
        wanted = before.whole[attr]
        try:
            now = getattr(text_obj, attr)
            now = int(now) if isinstance(wanted, int) else float(now)
        except Exception:  # noqa: BLE001, S112 - guarded COM read
            continue
        if now == wanted:
            continue
        try:
            setattr(text_obj, attr, wanted)
            back = getattr(text_obj, attr)
            back = int(back) if isinstance(wanted, int) else float(back)
        except Exception as error:  # noqa: BLE001 - reported
            report["whole_text_not_restored"][attr] = {"wanted": wanted, "error": str(error)}
            continue
        if back == wanted:
            report["whole_text_restored"][attr] = wanted
        else:
            report["whole_text_not_restored"][attr] = {"wanted": wanted, "read_back": back}


def _restore_empty_font(text_obj: Any, before: TextFormat, report: dict[str, Any]) -> None:
    """An EMPTY text (a blank title-block cell) has no characters to
    snapshot; its whole-text font is put back when the write changed it."""
    for key, getter, setter in (
        ("font_name", "GetFontName", "SetFontName"), ("font_size", "GetFontSize", "SetFontSize"),
    ):
        wanted = before.whole.get(key)
        if not wanted or getter in before.missing or setter in before.missing:
            continue
        try:
            now = getattr(text_obj, getter)(0, 0)
            now = str(now) if key == "font_name" else round(float(now), 6)
        except Exception:  # noqa: BLE001, S112 - guarded COM read
            continue
        if now == wanted:
            continue
        try:
            getattr(text_obj, setter)(0, 0, wanted)
        except Exception as error:  # noqa: BLE001 - reported
            report["whole_text_not_restored"][key] = {"wanted": wanted, "error": str(error)}
        else:
            report["whole_text_restored"][key] = wanted


def _span(start: int, length: int) -> str:
    return f"{start}" if length == 1 else f"{start}..{start + length - 1}"


def _unreadable_text(unreadable: dict[str, str]) -> str:
    return "; ".join(f"{key}: {reason}" for key, reason in unreadable.items())


def set_text_preserving(
    text_obj: Any,
    new_string: str | None,
    mapping: str = "prefix",
    *,
    runs: Any = None,
    writer: Any = None,
    reader: Any = None,
    preserve: bool = True,
    max_chars: int | None = None,
    table: PropertyTable | None = None,
) -> dict[str, Any]:
    """Change a text's content without losing its formatting.

    Snapshots the per-character format, writes the content (``.Text =`` or
    the `writer` callable, e.g. DrawingTable.SetCellString or
    InsertAttributeLink for a cell), re-reads the format CATIA left, and
    writes back (1-based) every stretch that differs from what `mapping`
    says the new characters should carry. Then reads everything back.

    mapping: 'prefix' | 'proportional' | 'match' (see map_format) or
    'explicit' with `runs` = [{start, length, properties}] for the NEW text.
    preserve=False writes the content and reports the format before / after
    without replaying anything (an explicit choice, never the default).

    The WHOLE text is scanned (`max_chars` defaults to WRITE_MAX_CHARS, the
    ceiling of a preserving write; without preservation the report is capped
    at DEFAULT_MAX_CHARS).

    Raises UnsupportedCapability BEFORE writing when the old format cannot
    be read completely: no substring getters, a text longer than `max_chars`,
    or a property whose read fails part-way through the text. A property
    that cannot be read at all on this text does not block the write: it is
    listed under "unreadable" and format_preserved is False. An exception
    from the content write itself propagates unchanged. Returns a report
    (see keys below)."""
    if mapping not in MAPPINGS:
        raise InvalidArgument(f"Unknown mapping '{mapping}'. Use one of: {', '.join(MAPPINGS)}.")
    if (mapping == "explicit") != (runs is not None):
        raise InvalidArgument("'runs' and mapping='explicit' go together.")
    if new_string is None and writer is None:
        raise InvalidArgument("No new text was given.")
    table = table or property_table(text_obj)
    if max_chars is None:
        cap = WRITE_MAX_CHARS if preserve else DEFAULT_MAX_CHARS
    else:
        cap = max(0, int(max_chars))
    before = snapshot_format(text_obj, max_chars=cap, table=table, reader=reader)
    wanted_text = None if new_string is None else str(new_string)
    explicit = None
    if mapping == "explicit":
        if wanted_text is None:
            raise InvalidArgument("mapping='explicit' needs the new text to be known in advance.")
        explicit = normalise_runs(text_obj, table, runs, len(wanted_text))
    report: dict[str, Any] = {
        "changed": False,
        "text_before": before.text,
        "text_after": before.text,
        "mapping": mapping,
        "format_preserved": None,
        "wiped": False,
        "replayed": [],
        "not_replayed": [],
        "whole_text_restored": {},
        "whole_text_not_restored": {},
        "format_before": before.to_dict(),
        "format_after": before.to_dict(),
        "enum_source": table.source,
        # True when part of the new text was not scanned (never after a
        # preserving write: kept as a guard for the tools).
        "truncated": False,
        # Properties that could not be read: neither preserved nor verified.
        "unreadable": dict(before.unreadable),
        # New characters and the (new-text) character they took their font,
        # weight and colour from: [{start, length, from}], 1-based.
        "inherited": [],
        "warnings": [],
    }
    if writer is None and wanted_text == before.text and explicit is None:
        report["format_preserved"] = True
        return report

    if preserve and not before.can_preserve:
        gaps = ", ".join(m for m in before.missing if "ParameterOnSubString" in m)
        why = (
            f"it exposes no {gaps}" if gaps
            else "none of its character properties could be read"
            + (f" ({_unreadable_text(before.unreadable)})" if before.unreadable else "")
        )
        raise UnsupportedCapability(
            f"The formatting of this text cannot be read on this release ({why}), so it "
            "could not be put back after the content change, which wipes character "
            "formatting on 3DEXPERIENCE R428. Nothing was written. Pass "
            "preserve_format=false to write the content anyway and accept the loss."
        )
    # The old format is carried over (not with explicit runs): it must have
    # been read completely, or the write would silently drop the rest.
    if preserve and explicit is None:
        if before.truncated:
            raise UnsupportedCapability(
                f"This text has {before.length} characters; its formatting is read and put "
                f"back for at most {cap}, so everything after character {before.scanned} "
                "would be lost by the content change, which wipes character formatting on "
                "3DEXPERIENCE R428. Nothing was written. Pass explicit 'runs' for the new "
                "text, or preserve_format=false to write the content and accept the loss."
            )
        partial = {key: pos for key, pos in before.unreadable_at.items() if pos > 1}
        if partial:
            detail = "; ".join(
                f"'{key}' at character {pos} ({before.unreadable[key]})" for key, pos in partial.items()
            )
            raise UnsupportedCapability(
                f"Reading the formatting of this text failed part-way: {detail}. It could "
                "not be put back completely after the content change, which wipes character "
                "formatting on 3DEXPERIENCE R428. Nothing was written. Retry; if it fails "
                "again, pass explicit 'runs' for the new text, or preserve_format=false to "
                "write the content and accept the loss."
            )
        if before.unreadable:
            report["warnings"].append(
                "These character properties could not be read on this text, so they could "
                f"not be preserved: {_unreadable_text(before.unreadable)}."
            )
    if preserve and table.source == SOURCE_DEFAULT:
        report["warnings"].append(
            "CatTextProperty could not be read from the type library of this CATIA: the values "
            "confirmed on 3DEXPERIENCE R428 SP6 were used. Check format_after on another release."
        )

    if writer is not None:
        writer()
    else:
        text_obj.Text = wanted_text
    report["changed"] = True

    try:
        after_text = content_of(text_obj, reader)
    except Exception as error:  # noqa: BLE001 - guarded COM read
        after_text = wanted_text or ""
        report["warnings"].append(f"The new content could not be read back: {error}.")
    report["text_after"] = after_text
    if any(ord(ch) > 0xFFFF for ch in after_text + before.text):
        report["warnings"].append(
            "The text holds characters outside the Basic Multilingual Plane; CATIA counts "
            "those as two positions, so formatting after them may be shifted (unverified)."
        )
    if wanted_text is not None and after_text != wanted_text:
        report["warnings"].append(
            f"The content reads {after_text!r} after writing {wanted_text!r}."
        )

    _restore_whole(text_obj, before, report)
    if not preserve:
        current = snapshot_format(text_obj, max_chars=cap, table=table, reader=reader)
        report["format_after"] = current.to_dict()
        report["truncated"] = current.truncated
        report["warnings"].append(
            "preserve_format=false: the character formatting was not put back."
        )
        return report

    # The new text is scanned to its end, whatever its length: the replay and
    # its verification must cover every character that was written.
    post_cap = max(cap, len(after_text))
    keys = before.keys
    size_param = _size_param(text_obj, table, "SetFontSize")
    current = snapshot_format(text_obj, max_chars=post_cap, table=table, reader=reader, keys=keys or None)
    target: list[dict[str, Any] | None]
    if explicit is not None:
        ops = []
        target = [None] * current.scanned
        for run in explicit:
            first, count = run["start"], run["length"]
            if first and first + count - 1 > current.scanned:
                # CATIA silently ignores a range past the end: say so instead.
                for key, _pid, value in run["ops"]:
                    report["not_replayed"].append(_op_row(
                        key, first, count, value,
                        reason=f"outside the text, which has {current.scanned} character(s) after the write",
                    ))
                continue
            for key, pid, value in run["ops"]:
                ops.append((key, pid, first, count, value))
                span = range(current.scanned) if first == 0 else range(first - 1, min(first - 1 + count, current.scanned))
                for i in span:
                    target[i] = {**(target[i] or {}), key: value}
    else:
        if not before.scanned:
            _restore_empty_font(text_obj, before, report)
        target, spans = _map(
            before.chars, before.text[:before.scanned], after_text[:current.scanned],
            mapping, not before.truncated,
        )
        for start0, count, source0 in spans:
            report["inherited"].append({"start": start0 + 1, "length": count, "from": source0 + 1})
        _growth_warnings(before, target, spans, report)
        # Only passive per-character properties and the fonts ever reach
        # here (table.ids holds no catParagraph / catPlain / catAlignment).
        ops = [
            (key, size_param if key == "font_size" else table.ids.get(key), first, count, value)
            for key, first, count, value in _diff_ops(target, current.chars, keys)
        ]
    report["wiped"] = (bool(ops) and explicit is None) or bool(report["whole_text_restored"])
    for key, pid, first, count, value in ops:
        try:
            _write(text_obj, pid, key, first, count, value)
        except Exception as error:  # noqa: BLE001 - reported per stretch
            report["not_replayed"].append(_op_row(key, first, count, value, reason=str(error)))
        else:
            report["replayed"].append(_op_row(key, first, count, value))
    final = current
    # Properties whose state after the write could not be read: unverified.
    unverified = dict(current.unreadable)
    if ops:
        # Read back only the properties that were written (each read is a COM
        # round trip per character) and merge them into the post-write state.
        verify_keys = sorted({key for key, *_ in ops if key in table.ids or key in FONT_KEYS})
        reread = snapshot_format(
            text_obj, max_chars=post_cap, table=table, reader=reader, keys=verify_keys,
        )
        unverified = {
            **{k: v for k, v in current.unreadable.items() if k not in verify_keys},
            **reread.unreadable,
        }
        merged = [dict(row) for row in current.chars]
        for row, fresh in zip(merged, reread.chars):
            for key in verify_keys:
                row.pop(key, None)
            row.update(fresh)
        final = TextFormat(
            text=reread.text, scanned=min(reread.scanned, len(merged)),
            chars=merged[:reread.scanned], whole=_read_whole(text_obj, current.missing, table),
            table=table, missing=current.missing, unreadable=unverified,
            unreadable_at={
                k: pos for k, pos in {**current.unreadable_at, **reread.unreadable_at}.items()
                if k in unverified
            },
        )
        failed_already = {(r["property"], r["start"]) for r in report["not_replayed"]}
        checked = [key for key in verify_keys if key not in reread.unreadable]
        for key, first, count, value in _diff_ops(target, final.chars, checked):
            if (key, first) not in failed_already:
                actual = final.chars[first - 1].get(key)
                report["not_replayed"].append(
                    _op_row(key, first, count, value, reason=f"reads {public_value(key, actual)!r} after the write")
                )
    if unverified:
        report["warnings"].append(
            "These character properties could not be read back after the write, so their "
            f"state is not verified: {_unreadable_text(unverified)}."
        )
        for key, reason in unverified.items():
            report["unreadable"].setdefault(key, reason)
    report["truncated"] = current.truncated or final.truncated
    if report["truncated"]:
        report["warnings"].append(
            f"Only the first {final.scanned} of {final.length} characters were scanned; "
            "formatting beyond them was not preserved."
        )
    report["format_after"] = final.to_dict()
    report["format_preserved"] = (
        not report["not_replayed"]
        and not report["whole_text_not_restored"]
        and not report["truncated"]
        and not unverified
        and (explicit is not None or not before.unreadable)
    )
    return report


def _growth_warnings(
    before: TextFormat,
    target: list[dict[str, Any] | None],
    spans: list[tuple[int, int, int]],
    report: dict[str, Any],
) -> None:
    """Say where the mapping decided something a caller should look at: new
    characters next to a framed one (left unframed), and a frame that now
    covers more characters than before (a replaced stretch that grew)."""
    for start0, count, source0 in spans:
        source = target[source0] if 0 <= source0 < len(target) else None
        dropped = [key for key in NOT_INHERITED if source and source.get(key)]
        if dropped:
            report["warnings"].append(
                f"Characters {_span(start0 + 1, count)} are new: they took the font, weight "
                f"and colour of character {source0 + 1} but not its {' / '.join(dropped)}. "
                "Use catia_drawing_format_text (or 'runs') if they belong inside it."
            )
    for key in NOT_INHERITED:
        was = sum(1 for row in before.chars if row.get(key))
        now = sum(1 for row in target if row and row.get(key))
        if now > was:
            report["warnings"].append(
                f"The {key} now covers {now} character(s), {was} before the edit (a stretch "
                "carrying it was replaced by a longer one): check format_after, and narrow "
                "it with catia_drawing_format_text if that is not intended."
            )


def set_cell_preserving(
    table_obj: Any, row: int, column: int, new_string: str, mapping: str = "prefix", **options: Any
) -> dict[str, Any]:
    """DrawingTable.SetCellString(row, column, text) with the cell's format
    snapshotted before and replayed after (the cell is a DrawingText reached
    through GetCellObject)."""
    if not name_exists(table_obj, "GetCellObject"):
        if options.get("preserve", True):
            raise UnsupportedCapability(
                "This table exposes no GetCellObject, so the cell's formatting cannot be "
                "read and put back after SetCellString. Nothing was written. Pass "
                "preserve_format=false to write the cell anyway."
            )
        before = str(table_obj.GetCellString(row, column) or "")
        table_obj.SetCellString(row, column, new_string)
        return {
            "changed": True, "text_before": before, "text_after": new_string, "mapping": mapping,
            "format_preserved": None, "wiped": False, "replayed": [], "not_replayed": [],
            "whole_text_restored": {}, "whole_text_not_restored": {}, "format_before": None,
            "format_after": None, "enum_source": None, "truncated": False, "unreadable": {},
            "inherited": [],
            "warnings": ["preserve_format=false: the cell formatting was not read or put back."],
        }
    cell = table_obj.GetCellObject(row, column)

    def read() -> str:
        value = table_obj.GetCellString(row, column)
        return "" if value is None else str(value)

    before_text = read()
    if before_text == str(new_string) and options.get("runs") is None:
        return set_text_preserving(cell, new_string, mapping, reader=read, **options)
    return set_text_preserving(
        cell, new_string, mapping, reader=read,
        writer=lambda: table_obj.SetCellString(row, column, str(new_string)), **options,
    )
