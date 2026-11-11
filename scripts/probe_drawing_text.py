"""Live probe of DrawingText substring properties (frames, bold, colour, ...).

Settles a coworker's finding that the server must encode correctly:

  1. Are SetParameterOnSubString / GetParameterOnSubString positions 1-based
     (first character = 1) or 0-based? A frame meant for two letters landed
     one letter off in an earlier script.
  2. Does assigning DrawingText.Text wipe substring properties and the
     whole-text frame? Exactly which properties survive?
  3. Which CatTextProperty values can be set on a substring and read back?

First live run (R428 SP6, 2026-11-10) settled 1 and 2: positions are
1-based; start 0 addresses the WHOLE text whatever the count; a read one
past the end mirrors the last character (which fooled version 1 of this
probe into printing "inconclusive"); assigning Text wipes the substring
properties and keeps the whole-text ones (FrameType, anchor, angle,
position, font). It also showed that catParagraph is not a harmless flag:
setting it INSERTS A LINE BREAK after the range. Version 2 therefore

  - reasons about the position base from those patterns and folds in what
    the operator sees;
  - no longer applies catParagraph / catPlain / catAlignment in the
    "apply everything, then assign Text" test, and probes each of the three
    on a text of its own (rows P1..P3);
  - probes value encodings: font size (rows F1, F2), colour as packed RGBA
    (rows C1..C5) and every whole-text frame type (rows FR1..FR12).

SAFETY. The probe works only in a NEW, UNSAVED drawing that it creates
itself. It never opens, edits, saves or closes anything else, and it never
saves the scratch drawing. If it cannot prove that a new drawing editor
appeared, it stops before writing anything. When it is done the scratch
drawing stays open so you can look at it: close it WITHOUT saving.

The JSON report contains no titles, ids, user or machine names: only
positions, property codes, values and CATIA error texts.

Usage (Windows PowerShell; CATIA started and, on 3DEXPERIENCE, logged in):
    & "$env:APPDATA\\uv\\tools\\catia-v5-mcp-server\\Scripts\\python.exe" probe_drawing_text.py
    ... probe_drawing_text.py --out C:\\temp\\probe_drawing_text.json
    ... probe_drawing_text.py --border-code 8 --border-value 1   (if the enum cannot be read)
    ... probe_drawing_text.py --no-ask      (do not ask what you see in the drawing)
The questions at the end matter: which letters carry a frame, which row is
red and how tall the letters are cannot be read back through the API.
    ... probe_drawing_text.py --mock        (offline self-test against the fake session)

Send the JSON file (default: Desktop\\probe_drawing_text.json) back to the
developer. Do not commit it to the repository.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import socket
import sys
import time
import traceback
from collections.abc import Callable
from typing import Any

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

SAMPLE = "ABCDEFGHIJ"
PROBE_VERSION = 2
BORDER_NAME = re.compile(r"border|frame", re.IGNORECASE)
COLOR_NAME = re.compile(r"colou?r", re.IGNORECASE)
FONT_SIZE_NAME = re.compile(r"font_?size", re.IGNORECASE)
# Properties that change the LAYOUT of the text, not the look of a run.
# Live on R428 SP6 catParagraph inserted a line break; they are probed one by
# one on their own texts and kept out of the assignment test.
LAYOUT_NAME = re.compile(r"paragraph|plain|alignment", re.IGNORECASE)
NUMERIC_PROBE_CODES = range(17)
ROWS_PER_COLUMN = 12
ROW_PITCH = 14.0
COLUMN_PITCH = 150.0
# Pure red (and one green) in each plausible packing of a colour into the
# integer SetParameterOnSubString takes. The default read back live was 255,
# which is opaque black if the packing is 0xRRGGBBAA. COM longs are signed,
# so the 0xFF...... values are tried in both spellings. The green row tells
# 0xRRGGBBAA (green) from 0x00RRGGBB (magenta).
COLOUR_CANDIDATES: tuple[tuple[str, str, int], ...] = (
    ("C1", "red as 0xRRGGBBAA, signed 32-bit", -16776961),
    ("C2", "red as 0xRRGGBBAA, unsigned", 4278190335),
    ("C3", "red as 0x00RRGGBB", 16711680),
    ("C4", "red as 0xAARRGGBB, signed 32-bit", -65536),
    ("C5", "green as 0xRRGGBBAA (magenta if 0x00RRGGBB)", 16711935),
)


# ── small helpers ──


def attempt(fn: Callable[[], Any]) -> Any:
    """The call's value, or {'error': text}; never raises."""
    try:
        value = fn()
    except Exception as error:  # noqa: BLE001
        return {"error": f"{type(error).__name__}: {error}"}
    if isinstance(value, (bool, int, float, str)) or value is None:
        return value
    return str(value)


def failed(value: Any) -> bool:
    return isinstance(value, dict) and "error" in value


def scrub_text(text: str) -> str:
    """Remove this machine's user, host and home directory from a string."""
    replacements: list[tuple[str, str]] = []
    home = os.path.expanduser("~")
    if home and home not in ("~", "/", "\\"):
        replacements.append((home, "<HOME>"))
        replacements.append((home.replace("\\", "\\\\"), "<HOME>"))
    for value, label in (
        (os.environ.get("USERNAME") or os.environ.get("USER") or "", "<USER>"),
        (_safe(getpass.getuser), "<USER>"),
        (os.environ.get("COMPUTERNAME") or "", "<HOST>"),
        (_safe(socket.gethostname), "<HOST>"),
        (os.environ.get("USERDOMAIN") or "", "<DOMAIN>"),
        (os.environ.get("USERDNSDOMAIN") or "", "<DOMAIN>"),
    ):
        if value and len(value) >= 3:
            replacements.append((value, label))
    for value, label in sorted(set(replacements), key=lambda pair: -len(pair[0])):
        text = re.sub(re.escape(value), label, text, flags=re.IGNORECASE)
    return text


def _safe(fn: Callable[[], str]) -> str:
    try:
        return fn() or ""
    except Exception:  # noqa: BLE001
        return ""


def default_out() -> str:
    home = os.path.expanduser("~")
    for desktop in (os.path.join(home, "Desktop"), os.path.join(home, "OneDrive", "Desktop")):
        if os.path.isdir(desktop):
            return os.path.join(desktop, "probe_drawing_text.json")
    return os.path.abspath("probe_drawing_text.json")


# ── session and scratch drawing ──


def open_session(use_mock: bool) -> Any:
    from catia_mcp.connection import CATIAConnection

    conn = CATIAConnection(launch=False)
    if use_mock:
        from catia_mcp import mock

        mock.install(conn, mock.Application())
    else:
        conn.connect()
    return conn


def _editor_count(conn: Any) -> int | None:
    app = conn.app
    for collection in ("Editors", "Documents", "Windows"):
        try:
            return int(getattr(app, collection).Count)
        except Exception:  # noqa: BLE001, S112
            continue
    return None


def create_scratch_drawing(conn: Any) -> tuple[Any, Any]:
    """Create a new unsaved drawing and return (drawing root, a view of it).

    Raises RuntimeError, before any write, unless a new editor/document
    demonstrably appeared and the active object is a drawing."""
    before = _editor_count(conn)
    if conn.is_3dx:
        from catia_mcp.plm import PLMSession

        PLMSession(conn).create("Drawing")
        drawing = conn.active_object()
    else:
        drawing = conn.documents.Add("Drawing")
    after = _editor_count(conn)
    if before is None or after is None or after != before + 1:
        raise RuntimeError(
            f"could not prove that a new drawing was created (windows before/after: "
            f"{before}/{after}); nothing was written"
        )
    sheets = drawing.Sheets
    sheet = sheets.ActiveSheet
    views = sheet.Views
    try:
        view = views.ActiveView
    except Exception:  # noqa: BLE001
        view = None
    if view is None:
        view = views.Item(1)
    texts = view.Texts
    if int(texts.Count) != 0:
        raise RuntimeError(
            "the new drawing's view already holds texts (a site template?); the probe "
            "only works in an empty view, nothing was written"
        )
    return drawing, view


def read_enum(conn: Any, objects: list[Any], name: str) -> tuple[dict[str, int] | None, str]:
    """An enum from the installation's type library (never from memory)."""
    mock_enums = getattr(conn.app, "mock_enums", None)
    if isinstance(mock_enums, dict):
        return (dict(mock_enums[name]), "mock placeholder values") if name in mock_enums else (
            None, "not in the mock")
    try:
        from catia_mcp.introspect import find_enum

        values = find_enum([*objects, conn.app], name)
    except Exception as error:  # noqa: BLE001
        return None, f"unreadable: {type(error).__name__}: {error}"
    if not values:
        return None, "not found in the type libraries of the text or the application"
    return {str(k): int(v) for k, v in values.items()}, "type library"


# ── measurements ──


def position_map(text: Any, code: int, length: int) -> dict[str, Any]:
    """GetParameterOnSubString(code, position, 1) for positions 0..length+1,
    plus the whole-text form (0, 0)."""
    values = {
        str(position): attempt(lambda p=position: text.GetParameterOnSubString(code, p, 1))
        for position in range(length + 2)
    }
    return {
        "per_position": values,
        "whole_text_0_0": attempt(lambda: text.GetParameterOnSubString(code, 0, 0)),
    }


def set_positions(result_map: dict[str, Any], baseline: dict[str, Any]) -> list[int]:
    """Positions whose value differs from the untouched baseline."""
    changed = []
    for position, value in result_map["per_position"].items():
        if not failed(value) and value != baseline["per_position"].get(position):
            changed.append(int(position))
    return changed


def letters(positions: list[int], base: int) -> str:
    """The sample's letters at positions counted from `base` (1 or 0)."""
    return "".join(SAMPLE[p - base] for p in positions if 0 <= p - base < len(SAMPLE))


def whole_text_snapshot(text: Any) -> dict[str, Any]:
    return {
        "Text": attempt(lambda: text.Text),
        "FrameType": attempt(lambda: text.FrameType),
        "AnchorPosition": attempt(lambda: text.AnchorPosition),
        "Angle": attempt(lambda: text.Angle),
        "WrappingWidth": attempt(lambda: text.WrappingWidth),
        "x": attempt(lambda: text.x),
        "y": attempt(lambda: text.y),
        "GetFontName_0_0": attempt(lambda: text.GetFontName(0, 0)),
        "GetFontSize_0_0": attempt(lambda: text.GetFontSize(0, 0)),
    }


def full_snapshot(text: Any, properties: dict[str, int], length: int) -> dict[str, Any]:
    return {
        "whole_text": whole_text_snapshot(text),
        "substring": {name: position_map(text, code, length) for name, code in properties.items()},
    }


def survived(
    before: dict[str, Any], after: dict[str, Any], untouched: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Which properties kept their value across an assignment.

    `untouched` is the snapshot taken before anything was applied: a
    substring property whose map never left it (`never_held`: the set was
    ignored or undone by a later one, e.g. subscript by superscript) cannot
    be said to have survived, although it compares equal."""
    whole = {
        key: before["whole_text"][key] == after["whole_text"][key]
        for key in before["whole_text"]
        if key != "Text"
    }
    substring = {
        name: before["substring"][name] == after["substring"][name] for name in before["substring"]
    }
    never_held = sorted(
        name for name in before["substring"]
        if untouched is not None and before["substring"][name] == untouched["substring"].get(name)
    )
    return {
        "whole_text": whole,
        "substring": substring,
        "lost": sorted([k for k, kept in whole.items() if not kept] + [k for k, kept in substring.items() if not kept]),
        "never_held": never_held,
        "kept": sorted(
            [k for k, kept in whole.items() if kept]
            + [k for k, kept in substring.items() if kept and k not in never_held]
        ),
    }


class Probe:
    def __init__(self, conn: Any, view: Any, border_code: int | None, border_value: int | None) -> None:
        self.conn = conn
        self.view = view
        self.row = 0
        self.report: dict[str, Any] = {}
        self.border_code = border_code
        self.border_value = border_value

    def new_text(self, label: str) -> Any:
        """A fresh sample text, with a small label text to its left so the
        user can tell the rows apart in the drawing."""
        column, line = divmod(self.row, ROWS_PER_COLUMN)
        x = 20.0 + COLUMN_PITCH * column
        y = 180.0 - ROW_PITCH * line
        self.row += 1
        self.view.Texts.Add(label, x, y)
        return self.view.Texts.Add(SAMPLE, x + 40.0, y)

    # ── enums ──

    def enums(self, sample_text: Any) -> dict[str, int]:
        properties, source = read_enum(self.conn, [sample_text], "CatTextProperty")
        frames, frame_source = read_enum(self.conn, [sample_text], "CatTextFrameType")
        self.report["enums"] = {
            "CatTextProperty": {"values": properties, "source": source},
            "CatTextFrameType": {"values": frames, "source": frame_source},
        }
        if properties is None:
            properties = {f"code_{code}": code for code in NUMERIC_PROBE_CODES}
            self.report["enums"]["CatTextProperty"]["probed_instead"] = (
                f"numeric codes {NUMERIC_PROBE_CODES.start}..{NUMERIC_PROBE_CODES.stop - 1}; "
                "names unknown"
            )
        if self.border_code is None:
            named = [code for name, code in properties.items() if BORDER_NAME.search(name)]
            self.border_code = named[0] if named else None
        if self.border_value is None:
            rectangle = [
                code for name, code in (frames or {}).items() if re.search("rect", name, re.IGNORECASE)
            ]
            self.border_value = rectangle[0] if rectangle else 1
        self.report["border"] = {
            "property_code": self.border_code,
            "value": self.border_value,
            "note": (
                None if self.border_code is not None else
                "no CatTextProperty member is named like a border/frame; rerun with "
                "--border-code N (see the round-trip table for candidates)"
            ),
        }
        return properties

    # ── experiment 1: position base ──

    def positions(self) -> None:
        code, value = self.border_code, self.border_value
        if code is None:
            self.report["positions"] = {"skipped": "border property code unknown"}
            return
        length = len(SAMPLE)
        cases = [
            ("T1", "one_based_start_3_count_2", 3, 2),
            ("T2", "zero_based_start_2_count_2", 2, 2),
            ("T3", "start_0_count_1", 0, 1),
            ("T4", f"start_{length}_count_1", length, 1),
            ("T5", f"start_{length + 1}_count_1", length + 1, 1),
            ("T6", "whole_text_0_0", 0, 0),
        ]
        rows = []
        for label, name, start, count in cases:
            text = self.new_text(label)
            baseline = position_map(text, code, length)
            outcome = attempt(
                lambda text=text, start=start, count=count: text.SetParameterOnSubString(
                    code, start, count, value
                )
            )
            after = position_map(text, code, length)
            changed = set_positions(after, baseline)
            rows.append(
                {
                    "label": label,
                    "case": name,
                    "call": f"SetParameterOnSubString({code}, {start}, {count}, {value})",
                    "set_error": outcome["error"] if failed(outcome) else None,
                    "read_back_range": attempt(
                        lambda text=text, start=start, count=count: text.GetParameterOnSubString(
                            code, start, count
                        )
                    ),
                    "positions_changed": changed,
                    "letters_if_positions_are_1_based": letters(changed, 1),
                    "letters_if_positions_are_0_based": letters(changed, 0),
                    "before": baseline,
                    "after": after,
                }
            )
        self.report["positions"] = {"sample": SAMPLE, "length": length, "cases": rows}
        self.report["position_base"] = conclude_base(rows, length)

    # ── experiment 2: what assigning Text wipes ──

    def assignment(self, properties: dict[str, int]) -> None:
        length = len(SAMPLE)
        frames = (self.report["enums"]["CatTextFrameType"]["values"] or {})
        frame = next((v for k, v in frames.items() if re.search("rect", k, re.IGNORECASE)), 1)
        applied_properties = {
            name: code for name, code in properties.items() if not LAYOUT_NAME.search(name)
        }
        result: dict[str, Any] = {
            "frame_type_set": frame,
            "not_applied_here": sorted(set(properties) - set(applied_properties)),
            "not_applied_reason": (
                "layout properties: catParagraph inserted a line break on R428 SP6; "
                "see layout_properties (rows P1..)"
            ),
        }
        properties = applied_properties
        for label, key, new_value in (
            ("T7", "same_content", None),
            ("T8", "changed_content", SAMPLE + "-2"),
        ):
            text = self.new_text(label)
            untouched = full_snapshot(text, properties, length)
            applied: dict[str, Any] = {
                "FrameType": attempt(lambda text=text: setattr(text, "FrameType", frame)),
                "SetFontSize_0_0_7": attempt(lambda text=text: text.SetFontSize(0, 0, 7.0)),
            }
            for name, code in properties.items():
                value = self.border_value if code == self.border_code else 1
                applied[f"substring_{name}_3_2"] = attempt(
                    lambda text=text, code=code, value=value: text.SetParameterOnSubString(
                        code, 3, 2, value
                    )
                )
            before = full_snapshot(text, properties, length)
            content = before["whole_text"]["Text"] if new_value is None else new_value
            assigned = attempt(lambda text=text, content=content: setattr(text, "Text", content))
            after = full_snapshot(text, properties, length)
            result[key] = {
                "label": label,
                "applied_before": {k: (v if failed(v) else "ok") for k, v in applied.items()},
                "assignment_error": assigned["error"] if failed(assigned) else None,
                "text_changed_by_properties": untouched["whole_text"]["Text"] != before["whole_text"]["Text"],
                "survived": survived(before, after, untouched),
                "before": before,
                "after": after,
            }
        self.report["text_assignment"] = result

    # ── experiment 3: which properties round-trip ──

    def round_trips(self, properties: dict[str, int]) -> None:
        length = len(SAMPLE)
        rows = []
        text = self.new_text("T9")
        for name, code in properties.items():
            if LAYOUT_NAME.search(name):
                # Would break the shared text into lines for every later
                # member (it did on R428 SP6); see layout_properties.
                continue
            if code == self.border_code:
                candidates = [self.border_value]
            elif COLOR_NAME.search(name):
                candidates = [255, 1]
            else:
                candidates = [1]
            row: dict[str, Any] = {"name": name, "code": code, "attempts": []}
            row["initial_3_2"] = attempt(lambda code=code: text.GetParameterOnSubString(code, 3, 2))
            for value in candidates:
                set_result = attempt(
                    lambda code=code, value=value: text.SetParameterOnSubString(code, 3, 2, value)
                )
                read = attempt(lambda code=code: text.GetParameterOnSubString(code, 3, 2))
                per_position = position_map(text, code, length)["per_position"]
                row["attempts"].append(
                    {
                        "value_set": value,
                        "set_error": set_result["error"] if failed(set_result) else None,
                        "read_back_3_2": read,
                        "round_trips": (not failed(set_result)) and read == value,
                        "positions_holding_value": [
                            int(p) for p, v in per_position.items() if v == value
                        ],
                    }
                )
                # Put the property back so later members start clean.
                attempt(lambda code=code: text.SetParameterOnSubString(code, 3, 2, 0))
            row["round_trips"] = any(a["round_trips"] for a in row["attempts"])
            rows.append(row)
        self.report["property_round_trip"] = rows

    # ── experiment 4: layout properties, one text each ──

    def layout_properties(self, properties: dict[str, int]) -> None:
        """catParagraph / catPlain / catAlignment, each alone on its own
        text: does setting it change the CONTENT (a line break) or the
        layout of the whole line rather than the two characters asked for?"""
        length = len(SAMPLE)
        rows = []
        layout = [(name, code) for name, code in properties.items() if LAYOUT_NAME.search(name)]
        for number, (name, code) in enumerate(layout, 1):
            label = f"P{number}"
            text = self.new_text(f"{label} {name}")
            text_before = attempt(lambda text=text: text.Text)
            baseline = position_map(text, code, length)
            outcome = attempt(
                lambda text=text, code=code: text.SetParameterOnSubString(code, 3, 2, 1)
            )
            text_after = attempt(lambda text=text: text.Text)
            after = position_map(text, code, length + 1)
            rows.append(
                {
                    "label": label,
                    "name": name,
                    "code": code,
                    "call": f"SetParameterOnSubString({code}, 3, 2, 1)",
                    "set_error": outcome["error"] if failed(outcome) else None,
                    "text_before": text_before,
                    "text_after": text_after,
                    "text_changed": text_before != text_after,
                    "line_break_inserted": (
                        isinstance(text_after, str) and isinstance(text_before, str)
                        and text_after.count("\n") > text_before.count("\n")
                    ),
                    "read_back_3_2": attempt(
                        lambda text=text, code=code: text.GetParameterOnSubString(code, 3, 2)
                    ),
                    "positions_changed": set_positions(after, baseline),
                    "before": baseline,
                    "after": after,
                }
            )
        self.report["layout_properties"] = rows or {
            "skipped": "no CatTextProperty member is named paragraph / plain / alignment"
        }

    # ── experiment 5: value encodings ──

    def font_size(self, properties: dict[str, int]) -> None:
        """Which integer means which height? Live on R428 SP6 a 3.5 mm text
        read 3500 on a substring (and 7000 after SetFontSize 7.0): thousandths
        of a millimetre. F1 sets 7000 on 'CD', F2 sets 7."""
        code = next((c for n, c in properties.items() if FONT_SIZE_NAME.search(n)), None)
        if code is None:
            self.report["font_size"] = {"skipped": "no CatTextProperty member is named like font size"}
            return
        rows = []
        for label, value in (("F1", 7000), ("F2", 7)):
            text = self.new_text(f"{label} size={value}")
            whole_mm = attempt(lambda text=text: text.GetFontSize(0, 0))
            initial = attempt(lambda text=text: text.GetParameterOnSubString(code, 3, 2))
            outcome = attempt(
                lambda text=text, value=value: text.SetParameterOnSubString(code, 3, 2, value)
            )
            rows.append(
                {
                    "label": label,
                    "call": f"SetParameterOnSubString({code}, 3, 2, {value})",
                    "set_error": outcome["error"] if failed(outcome) else None,
                    "whole_text_GetFontSize_mm": whole_mm,
                    "substring_value_before": initial,
                    "value_per_mm_before": (
                        round(initial / whole_mm, 3)
                        if isinstance(initial, (int, float)) and isinstance(whole_mm, (int, float))
                        and not isinstance(initial, bool) and whole_mm else None
                    ),
                    "substring_value_after": attempt(
                        lambda text=text: text.GetParameterOnSubString(code, 3, 2)
                    ),
                    "GetFontSize_3_2_after_mm": attempt(lambda text=text: text.GetFontSize(3, 2)),
                    "whole_text_GetFontSize_after_mm": attempt(lambda text=text: text.GetFontSize(0, 0)),
                }
            )
        self.report["font_size"] = {"property_code": code, "cases": rows}

    def colours(self, properties: dict[str, int]) -> None:
        """Pure red in each plausible packing, on 'CD' of its own text. The
        read-back cannot say which packing is right (CATIA may store any
        integer): the operator says which row is red."""
        code = next((c for n, c in properties.items() if COLOR_NAME.search(n)), None)
        if code is None:
            self.report["colour"] = {"skipped": "no CatTextProperty member is named like colour"}
            return
        rows = []
        for label, meaning, value in COLOUR_CANDIDATES:
            text = self.new_text(label)
            initial = attempt(lambda text=text: text.GetParameterOnSubString(code, 3, 2))
            outcome = attempt(
                lambda text=text, value=value: text.SetParameterOnSubString(code, 3, 2, value)
            )
            rows.append(
                {
                    "label": label,
                    "meaning": meaning,
                    "value_set": value,
                    "value_set_hex": f"0x{value & 0xFFFFFFFF:08X}",
                    "set_error": outcome["error"] if failed(outcome) else None,
                    "value_before": initial,
                    "read_back_3_2": attempt(
                        lambda text=text: text.GetParameterOnSubString(code, 3, 2)
                    ),
                    "read_back_whole_text": attempt(
                        lambda text=text: text.GetParameterOnSubString(code, 0, 0)
                    ),
                }
            )
        self.report["colour"] = {"property_code": code, "cases": rows}

    def frame_catalogue(self) -> None:
        """Every whole-text frame type on a text of its own, labelled with
        the number and the type library's name, for the operator to compare."""
        frames = self.report["enums"]["CatTextFrameType"]["values"] or {}
        names = {int(value): name for name, value in frames.items()}
        codes = sorted(code for code in names if code > 0) or list(range(1, 13))
        rows = []
        for code in codes:
            name = names.get(code, "unnamed")
            text = self.new_text(f"FR{code} {name}")
            outcome = attempt(lambda text=text, code=code: setattr(text, "FrameType", code))
            rows.append(
                {
                    "label": f"FR{code}",
                    "frame_type": code,
                    "name": name,
                    "set_error": outcome["error"] if failed(outcome) else None,
                    "read_back": attempt(lambda text=text: text.FrameType),
                }
            )
        self.report["frame_catalogue"] = rows


# What the operator types for "which letters have a frame", per row, and
# the position base each answer proves.
_VISUAL_EVIDENCE = {
    "T1": {"CD": "1-based", "DE": "0-based"},
    "T2": {"BC": "1-based", "CD": "0-based"},
}


def _letters_answer(answer: Any) -> str:
    return re.sub(r"[^A-Z]", "", str(answer or "").upper())


def conclude_base(
    rows: list[dict[str, Any]], length: int, visual: dict[str, str] | None = None
) -> dict[str, Any]:
    """The position base, from the read-back patterns and the operator's eyes.

    Reading uses the same indexing as writing, so the middle cases (T1, T2)
    cannot tell the bases apart by read-back; the boundaries can:

    - T4 sets one character at position `length`. Counting from 1 that is
      the last character, and it changes. Counting from 0 it is past the
      end, and nothing changes. A read at `length + 1` MIRRORS the last
      character on R428 SP6, so "T4 changed [length, length + 1]" is the
      1-based pattern too (version 1 of this probe demanded exactly
      [length] and called the live result inconclusive).
    - T3 sets start 0, count 1. Counting from 0 that is the first character
      alone. On R428 SP6 it changed EVERY position: start 0 means the whole
      text whatever the count, so 0 is not a character position.

    The operator's answers for T1 / T2 (which letters carry the frame) are
    independent evidence and are folded in; a contradiction is reported as
    such, never averaged away."""
    by_label = {row["label"]: row for row in rows}

    def changed(label: str) -> list[int]:
        row = by_label.get(label) or {}
        return [] if row.get("set_error") else list(row.get("positions_changed") or [])

    all_characters = set(range(1, length + 1))
    t3, t4, t5 = changed("T3"), changed("T4"), changed("T5")
    last_ok = length in t4 and set(t4) <= {length, length + 1}
    past_end_mirrors = t4 == [length, length + 1]
    zero_alone = t3 == [0]
    zero_is_whole_text = all_characters <= set(t3)
    past_end_set_ignored = not t5
    evidence = [
        f"position {length} (last character if 1-based) addressable: {last_ok}"
        + (f" (changed positions {t4})" if t4 else ""),
        f"position 0 (first character if 0-based) addressable on its own: {zero_alone}",
        f"start 0 with count 1 changed the whole text: {zero_is_whole_text}",
        (f"a set at position {length + 1} (past the end either way) changed something: "
        f"{not past_end_set_ignored}"),
    ]
    if last_ok and not zero_alone:
        read_back = "1-based"
    elif zero_alone and not last_ok:
        read_back = "0-based"
    else:
        read_back = "inconclusive"

    findings = []
    if past_end_mirrors:
        findings.append(
            f"reads past the end mirror the last character: after a set at position {length} "
            f"only, GetParameterOnSubString at {length + 1} returns the same value"
        )
    if zero_is_whole_text:
        findings.append(
            "start 0 = whole text for any count: SetParameterOnSubString(code, 0, 1, value) "
            "changed every character, exactly like (0, 0)"
        )
    if past_end_set_ignored and by_label.get("T5", {}).get("set_error") is None and "T5" in by_label:
        findings.append(
            f"a set that starts past the end (position {length + 1}) is ignored without an error"
        )

    votes = []
    for label, table in _VISUAL_EVIDENCE.items():
        seen = _letters_answer((visual or {}).get(label))
        if seen in table:
            votes.append(table[seen])
            evidence.append(f"operator saw the frame on '{seen}' in row {label}: {table[seen]}")
        elif seen:
            evidence.append(f"operator saw the frame on '{seen}' in row {label}: fits neither base")
    last_seen = _letters_answer((visual or {}).get("T4"))
    if last_seen == SAMPLE[-1]:
        votes.append("1-based")
        evidence.append(f"operator saw the frame on '{last_seen}' in row T4: 1-based")
    if not votes:
        from_visual = "not given"
    elif len(set(votes)) == 1:
        from_visual = votes[0]
    else:
        from_visual = "contradictory"

    decided = {read_back, from_visual} - {"inconclusive", "not given"}
    if "contradictory" in decided or len(decided) > 1:
        verdict = "contradictory: read-back and the operator disagree; look at the drawing again"
    elif decided:
        verdict = decided.pop()
    else:
        verdict = "inconclusive"
    return {
        "verdict": verdict,
        "verdict_from_read_back": read_back,
        "verdict_from_visual": from_visual,
        "evidence": evidence,
        "findings": findings,
        "caveat": (
            "In row T1 the frame is on 'CD' if positions are 1-based, on 'DE' if 0-based; "
            "in row T2 on 'BC' if 1-based, on 'CD' if 0-based."
        ),
    }


def visual_questions(report: dict[str, Any]) -> list[tuple[str, str]]:
    """(row label, question) for everything only eyes can settle."""
    questions = [
        ("T1", "letters with a frame (requested: start 3, count 2)"),
        ("T2", "letters with a frame (requested: start 2, count 2)"),
        ("T3", "letters with a frame (requested: start 0, count 1)"),
        ("T4", f"letters with a frame (requested: start {len(SAMPLE)}, count 1)"),
        ("T7", ("frame + properties, then Text assigned the SAME content: what still has a frame? "
               "Is the text on one line?")),
        ("T8", "frame + properties, then Text assigned NEW content: what still has a frame?"),
    ]
    layout = report.get("layout_properties")
    for row in layout if isinstance(layout, list) else []:
        questions.append((row["label"], f"{row['name']} set on CD: what changed? (e.g. 'two lines', 'nothing')"))
    if isinstance(report.get("font_size"), dict) and "cases" in report["font_size"]:
        questions.append(("F1", "value 7000 on CD: how tall are CD next to the rest? (same / twice / tiny / huge)"))
        questions.append(("F2", "value 7 on CD: how tall are CD next to the rest? (same / twice / tiny / huge)"))
    if isinstance(report.get("colour"), dict) and "cases" in report["colour"]:
        for label, _meaning, _value in COLOUR_CANDIDATES:
            questions.append((label, "colour of the letters CD (red / green / blue / magenta / black / other)"))
    if report.get("frame_catalogue"):
        questions.append(
            ("FR", ("rows FR1.. show each frame type with its name: type the numbers whose frame "
                   "does NOT look like its name (Enter if all match)"))
        )
    return questions


def ask_visual(report: dict[str, Any], ask: Callable[[str], str] = input) -> None:
    """Ask the operator what the drawing shows; the drawing is the truth."""
    print()
    print("Look at the scratch drawing in CATIA. Each row has a label (T1, T2, ...) and")
    print(f"the text {SAMPLE}. Answer in a few words (for example CD, none, all), or")
    print("press Enter to skip a question.")
    answers = {}
    for label, hint in visual_questions(report):
        try:
            answer = ask(f"  {label} ({hint}): ").strip()
        except EOFError:
            break
        if answer:
            answers[label] = re.sub(r"[^A-Za-z0-9 ,-]", "", answer)[:60]
    report["visual_check"] = {"answers": answers, "asked": True}
    cases = (report.get("positions") or {}).get("cases")
    if cases:
        report["position_base"] = conclude_base(cases, len(SAMPLE), answers)


def run(conn: Any, args: argparse.Namespace) -> dict[str, Any]:
    app = conn.app
    config = attempt(lambda: app.SystemConfiguration)
    report: dict[str, Any] = {
        "probe": "probe_drawing_text",
        "version": PROBE_VERSION,
        "date": time.strftime("%Y-%m-%d"),
        "mock": bool(getattr(app, "mock", False)),
        "catia": {
            "platform": conn.platform_label,
            "version": attempt(lambda: app.SystemConfiguration.Version) if not failed(config) else config,
            "release": attempt(lambda: app.SystemConfiguration.Release),
            "service_pack": attempt(lambda: app.SystemConfiguration.ServicePack),
        },
        "sample": SAMPLE,
        "visual_check": {"asked": False, "answers": {}},
    }
    _drawing, view = create_scratch_drawing(conn)
    report["scratch_drawing"] = "created new, unsaved; left open (close it without saving)"
    probe = Probe(conn, view, args.border_code, args.border_value)
    probe.report = report
    steps: list[tuple[str, Callable[[], None]]] = []
    first = probe.new_text("T0")
    properties = probe.enums(first)
    steps.append(("positions", probe.positions))
    steps.append(("text_assignment", lambda: probe.assignment(properties)))
    steps.append(("property_round_trip", lambda: probe.round_trips(properties)))
    steps.append(("layout_properties", lambda: probe.layout_properties(properties)))
    steps.append(("font_size", lambda: probe.font_size(properties)))
    steps.append(("colour", lambda: probe.colours(properties)))
    steps.append(("frame_catalogue", probe.frame_catalogue))
    for name, step in steps:
        try:
            step()
        except Exception:  # noqa: BLE001
            report.setdefault("step_errors", {})[name] = traceback.format_exc(limit=6)
    report["texts_created"] = attempt(lambda: int(view.Texts.Count))
    return report


def summary(report: dict[str, Any]) -> str:
    lines = []
    base = report.get("position_base") or {}
    lines.append(
        f"Position base: {base.get('verdict', 'not measured')} "
        f"(read-back: {base.get('verdict_from_read_back', 'not measured')}; "
        f"operator: {base.get('verdict_from_visual', 'not given')})"
    )
    for finding in base.get("findings", []):
        lines.append(f"  finding: {finding}")
    for row in (report.get("positions") or {}).get("cases", []):
        lines.append(
            f"  {row['label']} {row['call']}: changed positions {row['positions_changed']}"
            + (f" (error: {row['set_error'][:80]})" if row["set_error"] else "")
        )
    assignment = report.get("text_assignment") or {}
    for key in ("same_content", "changed_content"):
        if key in assignment:
            outcome = assignment[key]["survived"]
            lost = outcome["lost"]
            lines.append(f"Text = <{key}>: lost {', '.join(lost) if lost else 'nothing'}")
            lines.append(f"  kept {', '.join(outcome.get('kept', [])) or 'nothing'}")
            if outcome.get("never_held"):
                lines.append(f"  never held (cannot be judged): {', '.join(outcome['never_held'])}")
    layout = report.get("layout_properties")
    for row in layout if isinstance(layout, list) else []:
        effect = (
            "INSERTED A LINE BREAK" if row["line_break_inserted"]
            else "changed the text content" if row["text_changed"]
            else f"content unchanged; positions reading differently: {row['positions_changed']}"
        )
        lines.append(f"{row['label']} {row['name']}({row['code']}) alone: {effect}")
    font = report.get("font_size")
    for row in (font or {}).get("cases", []) if isinstance(font, dict) else []:
        lines.append(
            f"{row['label']} {row['call']}: {row['whole_text_GetFontSize_mm']} mm read "
            f"{row['substring_value_before']} before; after: {row['substring_value_after']} "
            f"(GetFontSize(3, 2) = {row['GetFontSize_3_2_after_mm']})"
        )
    colour = report.get("colour")
    for row in (colour or {}).get("cases", []) if isinstance(colour, dict) else []:
        lines.append(
            f"{row['label']} {row['meaning']} = {row['value_set']}: "
            + (f"error {str(row['set_error'])[:60]}" if row["set_error"] else f"read back {row['read_back_3_2']}")
        )
    frames = report.get("frame_catalogue") or []
    if frames:
        refused = [f"{r['frame_type']} {r['name']}" for r in frames if r["set_error"] or r["read_back"] != r["frame_type"]]
        lines.append(
            f"Frame types set on FR rows: {len(frames) - len(refused)} of {len(frames)} accepted"
            + (f"; refused or changed: {', '.join(refused)}" if refused else "")
        )
    trips = report.get("property_round_trip") or []
    good = [f"{r['name']}({r['code']})" for r in trips if r["round_trips"]]
    bad = [f"{r['name']}({r['code']})" for r in trips if not r["round_trips"]]
    lines.append(f"Round-trips on a substring: {', '.join(good) or 'none'}")
    lines.append(f"Does not round-trip: {', '.join(bad) or 'none'}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--out", default=default_out(), help="JSON report path")
    parser.add_argument("--border-code", type=int, help="CatTextProperty code of the substring border/frame")
    parser.add_argument("--border-value", type=int, help="value to set for the border (a frame type code)")
    parser.add_argument("--no-ask", action="store_true", help="do not ask what the drawing shows")
    parser.add_argument("--mock", action="store_true", help="run against the offline fake session")
    args = parser.parse_args(argv)

    report: dict[str, Any] = {"probe": "probe_drawing_text", "version": PROBE_VERSION}
    try:
        conn = open_session(args.mock)
        report = run(conn, args)
        if not args.no_ask and not args.mock and sys.stdin is not None and sys.stdin.isatty():
            ask_visual(report)
    except Exception:  # noqa: BLE001
        report["fatal"] = traceback.format_exc(limit=8)

    text = scrub_text(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    with open(args.out, "w", encoding="utf-8") as handle:
        handle.write(text + "\n")

    print()
    if "fatal" in report:
        print("Probe stopped early:", scrub_text(report["fatal"].strip().splitlines()[-1]))
    else:
        print(scrub_text(summary(report)))
        print("\nThe scratch drawing is still open: look at it, then close it WITHOUT saving.")
    print(f"JSON written to: {args.out}")
    print("Send that file to the developer. Do not commit it to the repository.")
    return 1 if "fatal" in report else 0


if __name__ == "__main__":
    sys.exit(main())
