"""Live probe of DrawingText substring properties (frames, bold, colour, ...).

Settles a coworker's finding that the server must encode correctly:

  1. Are SetParameterOnSubString / GetParameterOnSubString positions 1-based
     (first character = 1) or 0-based? A frame meant for two letters landed
     one letter off in an earlier script.
  2. Does assigning DrawingText.Text wipe substring properties and the
     whole-text frame? Exactly which properties survive?
  3. Which CatTextProperty values can be set on a substring and read back?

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
PROBE_VERSION = 1
BORDER_NAME = re.compile(r"border|frame", re.IGNORECASE)
COLOR_NAME = re.compile(r"colou?r", re.IGNORECASE)
NUMERIC_PROBE_CODES = range(16)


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


def survived(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Which properties kept their value across an assignment."""
    whole = {
        key: before["whole_text"][key] == after["whole_text"][key]
        for key in before["whole_text"]
        if key != "Text"
    }
    substring = {
        name: before["substring"][name] == after["substring"][name] for name in before["substring"]
    }
    return {
        "whole_text": whole,
        "substring": substring,
        "lost": sorted([k for k, kept in whole.items() if not kept] + [k for k, kept in substring.items() if not kept]),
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
        y = 180.0 - 14.0 * self.row
        self.row += 1
        self.view.Texts.Add(label, 20.0, y)
        return self.view.Texts.Add(SAMPLE, 60.0, y)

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
        result: dict[str, Any] = {"frame_type_set": frame}
        for label, key, new_value in (
            ("T7", "same_content", None),
            ("T8", "changed_content", SAMPLE + "-2"),
        ):
            text = self.new_text(label)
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
                "survived": survived(before, after),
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


def conclude_base(rows: list[dict[str, Any]], length: int) -> dict[str, Any]:
    """Read the position base off the boundary cases.

    Reading uses the same indexing as writing, so the middle cases cannot
    tell the bases apart on their own; the boundaries can: position `length`
    exists only if counting starts at 1, position 0 only if it starts at 0.
    The visual check (which letters carry the frame) is the final word."""
    by_label = {row["label"]: row for row in rows}
    evidence = []
    last_ok = by_label["T4"]["set_error"] is None and by_label["T4"]["positions_changed"] == [length]
    zero_ok = by_label["T3"]["set_error"] is None and by_label["T3"]["positions_changed"] == [0]
    past_end_effect = bool(by_label["T5"]["positions_changed"])
    evidence.append(f"position {length} (last character if 1-based) addressable: {last_ok}")
    evidence.append(f"position 0 (first character if 0-based) addressable on its own: {zero_ok}")
    evidence.append(f"position {length + 1} (past the end either way) changed something: {past_end_effect}")
    if last_ok and not zero_ok:
        verdict = "1-based"
    elif zero_ok and not last_ok:
        verdict = "0-based"
    else:
        verdict = "inconclusive"
    return {
        "verdict_from_read_back": verdict,
        "evidence": evidence,
        "caveat": (
            "Derived from GetParameterOnSubString read-back only. Confirm with the visual "
            "check: in row T1 the frame is on 'CD' if positions are 1-based, on 'DE' if "
            "0-based; in row T2 on 'BC' if 1-based, on 'CD' if 0-based."
        ),
    }


def ask_visual(report: dict[str, Any]) -> None:
    """Ask the user which letters carry the frame; the drawing is the truth."""
    print()
    print("Look at the scratch drawing in CATIA. Each row has a label (T1, T2, ...) and")
    print(f"the text {SAMPLE}. Type the letters that have a frame around them")
    print("(for example CD), 'none', 'all', or just Enter to skip.")
    answers = {}
    for label, hint in (
        ("T1", "frame requested at start 3, count 2"),
        ("T2", "frame requested at start 2, count 2"),
        ("T3", "frame requested at start 0, count 1"),
        ("T4", f"frame requested at start {len(SAMPLE)}, count 1"),
        ("T7", "frame + properties, then Text assigned the SAME content: is any frame left?"),
        ("T8", "frame + properties, then Text assigned NEW content: is any frame left?"),
    ):
        try:
            answer = input(f"  {label} ({hint}): ").strip()
        except EOFError:
            break
        if answer:
            answers[label] = re.sub(r"[^A-Za-z0-9 ,-]", "", answer)[:40]
    report["visual_check"] = {"answers": answers, "asked": True}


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
    lines.append(f"Position base (read-back): {base.get('verdict_from_read_back', 'not measured')}")
    for row in (report.get("positions") or {}).get("cases", []):
        lines.append(
            f"  {row['label']} {row['call']}: changed positions {row['positions_changed']}"
            + (f" (error: {row['set_error'][:80]})" if row["set_error"] else "")
        )
    assignment = report.get("text_assignment") or {}
    for key in ("same_content", "changed_content"):
        if key in assignment:
            lost = assignment[key]["survived"]["lost"]
            lines.append(f"Text = <{key}>: lost {', '.join(lost) if lost else 'nothing'}")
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
