"""Offline contract tests for the 0.4.0 perception and agent-loop tools:
model state and fingerprint, UI state and dialog dismissal (Win32 behind a
fake API), verified undo/redo, catia_run_python's post-run summary / saved
scripts / time budget, screenshot size, window mode and camera restore, the
guide, the script library and the background API-docs index.

Everything runs against in-memory doubles. They prove the orchestration and
the safety rules (what is read, compared, refused, returned); they prove
nothing about live CATIA or about the real Win32 calls.
"""

from __future__ import annotations

import base64
import json
import struct
import threading
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.types import CallToolResult, ImageContent, TextContent, Tool

from catia_mcp import apidocs, guide, model_state, scripts_library, winutil
from catia_mcp.connection import PLATFORM_3DX, PLATFORM_V5, CATIAConnection
from catia_mcp.errors import (
    AmbiguousTarget,
    CATIAToolError,
    InvalidArgument,
    ObjectNotFound,
    PermissionDenied,
    UnsupportedCapability,
)
from catia_mcp.guide import GuideTools
from catia_mcp.scripts_library import ScriptLibraryTools
from catia_mcp.tools import export as export_module
from catia_mcp.tools import introspection as introspection_module
from catia_mcp.tools import session as session_module
from catia_mcp.tools.diagnostics import DiagnosticsTools
from catia_mcp.tools.export import ExportTools, fit_box
from catia_mcp.tools.introspection import IntrospectionTools, script_reads_only
from catia_mcp.tools.session import SessionTools, UiTools
from tests.fakes import App3DX, Coll, PLMObject, Selection

JPEG_BYTES = b"\xff\xd8\xff\xe0fake-jpeg\xff\xd9"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("CATIA_MCP_HOME", str(tmp_path / "state"))
    for name in ("CATIA_MCP_API_CHM", "CATIA_MCP_DIALOG_ALLOW", "CATIA_MCP_UNDO_COMMAND",
                 "CATIA_MCP_REDO_COMMAND", "CATIA_MCP_SCRIPT_BUDGET_S", "CATIA_MCP_USER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(export_module, "_FILE_WAIT_S", 0.0)
    monkeypatch.setattr(export_module, "_STALE_RETRY_WAITS_S", (0.0,))
    monkeypatch.setattr(session_module, "_HISTORY_SETTLE_S", ())
    # No Win32 on the test host unless a test installs a fake API.
    monkeypatch.setattr(winutil, "_API", [None])
    return tmp_path / "state"


# ── CATIA doubles ──


def feature(name):
    return SimpleNamespace(Name=name)


def sketch(name, geometry=4, constraints=2):
    return SimpleNamespace(
        Name=name,
        GeometricElements=SimpleNamespace(Count=geometry),
        Constraints=SimpleNamespace(Count=constraints),
    )


def parameter(name, value, text, unit=None):
    param = SimpleNamespace(Name=name, Value=value, ValueAsString=lambda: text)
    if unit:
        param.Unit = SimpleNamespace(Symbol=unit)
    return param


class FakePart:
    """A Part with one body (Sketch.1, Pad.1), one geometrical set and
    parameters. Update() fails when `update_error` is set."""

    def __init__(self, name="Part1"):
        self.Name = name
        self.MainBody = SimpleNamespace(
            Name="PartBody",
            Shapes=Coll([feature("Pad.1")]),
            Sketches=Coll([sketch("Sketch.1")]),
        )
        self.Bodies = Coll([self.MainBody])
        geoset = SimpleNamespace(
            Name="Construction",
            HybridShapes=Coll([feature("Point.1"), feature("Line.1")]),
            HybridSketches=Coll(),
            HybridBodies=Coll(),
        )
        self.HybridBodies = Coll([geoset])
        user = parameter("Part1\\Width", 100.0, "100mm", "mm")
        self.Parameters = Coll([
            parameter("Part1\\PartBody\\Pad.1\\FirstLimit\\Length", 40.0, "40mm", "mm"),
            user,
            parameter("Part1\\Material", "Steel", "Steel"),
        ])
        self.Parameters.RootParameterSet = SimpleNamespace(DirectParameters=Coll([user]))
        self.InWorkObject = self.MainBody
        self.Parent = PLMObject(V_Name=name, PLM_ExternalID=f"rep-{name}")
        self.inactive: set[str] = set()
        self.stale: set[str] = set()
        self.update_error: str | None = None
        self.updates = 0

    def IsInactive(self, obj):
        return obj.Name in self.inactive

    def IsUpToDate(self, obj):
        if obj is self:
            return not self.stale
        return obj.Name not in self.stale

    def Update(self):
        self.updates += 1
        if self.update_error:
            raise RuntimeError(self.update_error)


class FakeViewpoint:
    def __init__(self):
        self.sight = [0.0, 1.0, 0.0]
        self.up = [0.0, 0.0, 1.0]
        self.origin = [10.0, 20.0, 30.0]
        self.Zoom = 2.0
        self.FocusDistance = 500.0

    def PutSightDirection(self, v):
        self.sight = list(v)

    def PutUpDirection(self, v):
        self.up = list(v)

    def PutOrigin(self, v):
        self.origin = list(v)

    # Out-parameter reads, as tests.fakes.SystemService dispatches them.
    def _fill_GetSightDirection(self):
        return list(self.sight)

    def _fill_GetUpDirection(self):
        return list(self.up)

    def _fill_GetOrigin(self):
        return list(self.origin)


class FakeViewer:
    def __init__(self, viewpoint=True):
        if viewpoint:
            self.Viewpoint3D = FakeViewpoint()
        self.calls: list[tuple] = []
        self.captured_sight = None

    def Reframe(self):
        self.calls.append(("Reframe",))
        if hasattr(self, "Viewpoint3D"):
            self.Viewpoint3D.Zoom = 9.0
            self.Viewpoint3D.origin = [0.0, 0.0, 0.0]

    def Update(self):
        self.calls.append(("Update",))

    def CaptureToFile(self, fmt, path):
        self.calls.append(("CaptureToFile", fmt, path))
        if hasattr(self, "Viewpoint3D"):
            self.captured_sight = list(self.Viewpoint3D.sight)
        Path(path).write_bytes(JPEG_BYTES + str(len(self.calls)).encode())


class V5App:
    """V5 Application double. StartCommand('Undo') pops the last feature of
    the main body and 'Redo' puts it back, like a one-feature history."""

    Caption = "CATIA V5"

    def __init__(self, part=None, with_script_engine=True):
        from tests.fakes import SystemService

        self.part = part
        self.viewer = FakeViewer()
        self.ActiveWindow = SimpleNamespace(Caption="Part1.CATPart", ActiveViewer=self.viewer)
        self.Windows = SimpleNamespace(Count=1)
        self.Documents = SimpleNamespace(Count=1 if part else 0)
        self.SystemConfiguration = SimpleNamespace(Version=5, Release=30, ServicePack=4)
        self.FullName = "C:/CATIA/win_b64/code/bin/CNEXT.exe"
        if with_script_engine:
            self.SystemService = SystemService()
        self.commands: list[str] = []
        self.undone: list = []
        self.history_enabled = True
        if part is not None:
            self.ActiveDocument = SimpleNamespace(
                Name="Part1.CATPart", FullName="C:/w/Part1.CATPart", Part=part,
                Selection=Selection(), Saved=True,
            )

    def GetWorkbenchId(self):
        return "PrtCfg"

    def StartCommand(self, name):
        self.commands.append(name)
        if not self.history_enabled or self.part is None:
            return
        shapes = self.part.MainBody.Shapes.items
        if name == "Undo" and shapes:
            self.undone.append(shapes.pop())
        elif name == "Redo" and self.undone:
            shapes.append(self.undone.pop())


class StubMeasurer:
    """Volume = 1000 mm3 per feature of the body."""

    def body_volume_mm3(self, part, body):
        return 1000.0 * body.Shapes.Count

    def reset_session_state(self):
        self.reset = True


def connection(app, platform=PLATFORM_V5):
    conn = CATIAConnection(platform=platform)
    conn.app = app
    conn.platform = platform
    return conn


def v5_session(part=None, **kwargs):
    part = part if part is not None else FakePart()
    app = V5App(part, **kwargs)
    conn = connection(app)
    return app, part, conn


# ── Win32 double ──


class FakeApi:
    """Windows as dicts keyed by hwnd; z-order is `order` (topmost first)."""

    def __init__(self):
        self.windows: dict[int, dict] = {}
        self.order: list[int] = []
        self.exes = {100: "cnext.exe", 200: "notepad.exe"}
        self.fg = 0
        self.clicked: list[int] = []
        self.closes: dict[int, int] = {}
        self.pixels: dict[int, bytes] = {}

    def add(self, hwnd, title="", cls="Afx", pid=100, owner=0, enabled=True, visible=True,
            style=0, ex_style=0, rect=(0, 0, 100, 50), parent=0, ctrl_id=0, top=True):
        self.windows[hwnd] = {
            "title": title, "cls": cls, "pid": pid, "owner": owner, "enabled": enabled, "visible": visible,
            "style": style, "ex_style": ex_style, "rect": rect, "parent": parent, "ctrl_id": ctrl_id,
            "children": [],
        }
        if top:
            self.order.append(hwnd)
        elif parent:
            self.windows[parent]["children"].append(hwnd)
        return hwnd

    def button(self, hwnd, parent, label, enabled=True, style=0, ctrl_id=1):
        return self.add(hwnd, label, "Button", parent=parent, enabled=enabled, style=style,
                        ctrl_id=ctrl_id, top=False)

    def static(self, hwnd, parent, text):
        return self.add(hwnd, text, "Static", parent=parent, top=False)

    def top_windows(self):
        return list(self.order)

    def children(self, hwnd):
        return list(self.windows[hwnd]["children"])

    def text(self, hwnd):
        return self.windows[hwnd]["title"]

    def class_name(self, hwnd):
        return self.windows[hwnd]["cls"]

    def is_visible(self, hwnd):
        return hwnd in self.windows and self.windows[hwnd]["visible"]

    def is_enabled(self, hwnd):
        return self.windows[hwnd]["enabled"]

    def is_window(self, hwnd):
        return hwnd in self.windows

    def is_minimized(self, hwnd):
        return self.windows[hwnd].get("minimized", False)

    def pid(self, hwnd):
        return self.windows[hwnd]["pid"]

    def exe_name(self, pid):
        return self.exes.get(pid, "")

    def owner(self, hwnd):
        return self.windows[hwnd]["owner"]

    def parent(self, hwnd):
        return self.windows[hwnd]["parent"]

    def foreground(self):
        return self.fg

    def style(self, hwnd):
        return self.windows[hwnd]["style"]

    def ex_style(self, hwnd):
        return self.windows[hwnd]["ex_style"]

    def ctrl_id(self, hwnd):
        return self.windows[hwnd]["ctrl_id"]

    def rect(self, hwnd):
        return self.windows[hwnd]["rect"]

    def click(self, button):
        self.clicked.append(button)
        dialog = self.closes.get(button)
        if dialog is not None:
            del self.windows[dialog]
            self.order.remove(dialog)
        return True

    def capture(self, hwnd):
        left, top, right, bottom = self.rect(hwnd)
        width, height = right - left, bottom - top
        pixel = self.pixels.get(hwnd, b"\x00\x00\x00\xff")
        return width, height, pixel * (width * height), "PrintWindow"


def blocked_catia():
    """Main window disabled by a modal 'Update Error' dialog (OK only), plus a
    'Save' prompt (Yes/No/Cancel), a floating toolbar and another app."""
    api = FakeApi()
    api.add(1, "CATIA V5 - [Part1.CATPart]", "Afx:Main", enabled=False, rect=(0, 0, 40, 30))
    api.add(2, "Update Error", "#32770", owner=1, rect=(10, 10, 30, 20))
    api.static(21, 2, "Pad.1: the sketch is not closed.")
    api.button(22, 2, "OK", style=0x1, ctrl_id=1)
    api.add(3, "Save", "#32770", owner=1, rect=(30, 20, 50, 40))
    api.static(31, 3, "Do you want to save the changes?")
    api.button(32, 3, "&Yes", ctrl_id=6)
    api.button(33, 3, "&No", ctrl_id=7)
    api.button(34, 3, "Cancel", ctrl_id=2)
    api.add(4, "Sketcher", "Afx:Tool", owner=1, ex_style=0x80, rect=(35, 0, 40, 5))
    api.add(9, "Untitled - Notepad", "Notepad", pid=200)
    api.fg = 2
    api.closes = {22: 2, 34: 3}
    return api


@pytest.fixture
def win(monkeypatch):
    api = blocked_catia()
    monkeypatch.setattr(winutil, "_API", [api])
    return api


# ── winutil: reading windows ──


def test_ui_state_off_windows_reports_unsupported_and_never_raises():
    state = winutil.ui_state()
    assert state["supported"] is False and state["dialogs"] == []
    assert state["blocked"] is None and "Windows only" in state["reason"]
    assert winutil.catia_dialog_titles() == []
    assert winutil.catia_windows() == []


def test_ui_state_lists_catia_dialogs_with_text_buttons_and_modality(win):
    state = winutil.ui_state()
    assert state["supported"] and state["catia_running"] and state["blocked"] is True
    assert [w["title"] for w in state["main_windows"]] == ["CATIA V5 - [Part1.CATPart]"]
    assert state["tool_windows_count"] == 1 and "tool_windows" not in state
    update, save = state["dialogs"]
    assert update["title"] == "Update Error" and update["class"] == "#32770"
    assert update["modal"] is True and update["foreground"] is True
    assert update["static_text"] == ["Pad.1: the sketch is not closed."]
    assert update["buttons"] == [{"label": "OK", "enabled": True, "default": True, "hwnd": 22}]
    assert update["controls_readable"] is True
    assert [b["label"] for b in save["buttons"]] == ["&Yes", "&No", "Cancel"]
    # Another application's windows are never listed.
    assert all("Notepad" not in w["title"] for w in winutil.catia_windows())
    assert winutil.catia_dialog_titles() == ["Update Error", "Save"]
    assert len(winutil.ui_state(include_tool_windows=True)["tool_windows"]) == 1


def test_dialog_without_win32_controls_is_listed_as_unreadable(win):
    win.add(5, "Licence Manager", "CATDlgWindow", owner=1)
    dialog = next(d for d in winutil.ui_state()["dialogs"] if d["title"] == "Licence Manager")
    assert dialog["controls_readable"] is False and dialog["buttons"] == []


def test_edit_fields_are_counted_and_only_read_on_request_never_passwords(win):
    win.add(51, "jane.doe", "Edit", parent=3, top=False)
    win.add(52, "secret", "Edit", parent=3, top=False, style=0x20)
    save = winutil.ui_state()["dialogs"][1]
    assert save["control_counts"]["edit"] == 2 and save["fields"] == []
    save = winutil.ui_state(include_field_values=True)["dialogs"][1]
    assert save["fields"] == [{"type": "edit", "value": "jane.doe"}]


def test_unblocked_session_is_not_blocked():
    api = FakeApi()
    api.add(1, "CATIA V5", "Afx:Main")
    state = winutil.ui_state(api)
    assert state["blocked"] is False and state["dialogs"] == []


# ── winutil: allowlist ──


def test_builtin_allowlist_is_acknowledge_close_cancel_only():
    assert winutil.match_rule("Update Error", "OK", ["OK"]) is not None
    # OK that makes a choice (another button exists) is not an acknowledgement.
    assert winutil.match_rule("Replace file", "OK", ["OK", "Cancel"]) is None
    assert winutil.match_rule("Pad Definition", "Cancel", ["OK", "Cancel", "Preview"]) is not None
    assert winutil.match_rule("Parameters", "&Close", ["Close"]) is not None
    for label in ("Save", "&Yes", "No", "Delete", "Overwrite", "Yes to All", "Don't Save",
                  "Replace", "Save As..."):
        assert winutil.match_rule("Anything", label, [label]) is None, label
    # No similarity guessing: near misses are refused.
    for label in ("Okay", "Closed", "Cancel all", "O K"):
        assert winutil.match_rule("Anything", label, [label]) is None, label


def test_env_allowlist_adds_pairs_but_never_destructive_buttons(monkeypatch):
    monkeypatch.setenv(
        "CATIA_MCP_DIALOG_ALLOW",
        "^Replace file=OK; ^Licen[cs]e.*=Continue ;Save=Yes;broken;(=OK",
    )
    rules, rejected = winutil.env_rules()
    assert [(r.title, r.button) for r in rules] == [
        ("^Replace file", "ok"), ("^Licen[cs]e.*", "continue"),
    ]
    assert len(rejected) == 3 and any("never pressed" in r for r in rejected)
    assert winutil.match_rule("Replace file", "OK", ["OK", "Cancel"]).source == (
        "CATIA_MCP_DIALOG_ALLOW"
    )
    assert winutil.match_rule("License request", "Continue", ["Continue", "Abort"]) is not None
    assert winutil.match_rule("Other", "Continue", ["Continue"]) is None
    assert winutil.match_rule("Save", "Yes", ["Yes", "No"]) is None


# ── winutil: dismissing ──


def test_dismiss_presses_allowlisted_button_and_reports_remaining(win):
    outcome = winutil.dismiss_dialog("update error", "ok")
    assert win.clicked == [22]
    assert outcome["pressed"] and outcome["closed"] and outcome["button"] == "OK"
    assert outcome["rule"]["sole_button_only"] is True
    assert [d["title"] for d in outcome["remaining_dialogs"]] == ["Save"]


def test_dismiss_refuses_destructive_buttons_and_presses_nothing(win):
    for label in ("Yes", "No"):
        with pytest.raises(PermissionDenied, match="Allowed here: Cancel"):
            winutil.dismiss_dialog("Save", label)
    assert win.clicked == []
    assert winutil.dismiss_dialog("Save", "Cancel")["closed"] is True
    assert win.clicked == [34]


def test_dismiss_requires_exact_title_and_existing_button(win):
    with pytest.raises(ObjectNotFound, match="Open dialogs: 'Update Error'; 'Save'"):
        winutil.dismiss_dialog("Update", "OK")  # a prefix is not the title
    with pytest.raises(ObjectNotFound, match="has no button 'Close'"):
        winutil.dismiss_dialog("Update Error", "Close")
    with pytest.raises(InvalidArgument):
        winutil.dismiss_dialog("Update Error", "")
    assert win.clicked == []


def test_dismiss_ambiguous_title_needs_hwnd(win):
    win.add(6, "Update Error", "#32770", owner=1)
    win.button(61, 6, "OK")
    win.closes[61] = 6
    with pytest.raises(AmbiguousTarget, match="hwnd 2, 6"):
        winutil.dismiss_dialog("Update Error", "OK")
    assert winutil.dismiss_dialog("Update Error", "OK", hwnd=6)["closed"] is True
    assert win.clicked == [61]


def test_dismiss_reports_dialog_that_stays_open(win):
    win.closes.pop(22)
    outcome = winutil.dismiss_dialog("Update Error", "OK", timeout_s=0.0)
    assert outcome["pressed"] is True and outcome["closed"] is False
    assert len(outcome["remaining_dialogs"]) == 2


def test_dismiss_disabled_button_and_off_windows(win, monkeypatch):
    win.windows[22]["enabled"] = False
    with pytest.raises(CATIAToolError, match="disabled"):
        winutil.dismiss_dialog("Update Error", "OK")
    monkeypatch.setattr(winutil, "_API", [None])
    with pytest.raises(UnsupportedCapability):
        winutil.dismiss_dialog("Update Error", "OK")


# ── winutil: capture ──


def _png_rows(png: bytes):
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = struct.unpack(">II", png[16:24])
    pos, idat = 8, b""
    while pos < len(png):
        (length,) = struct.unpack(">I", png[pos:pos + 4])
        tag = png[pos + 4:pos + 8]
        body = png[pos + 8:pos + 8 + length]
        (crc,) = struct.unpack(">I", png[pos + 8 + length:pos + 12 + length])
        assert crc == zlib.crc32(tag + body) & 0xFFFFFFFF
        if tag == b"IDAT":
            idat += body
        pos += 12 + length
    raw = zlib.decompress(idat)
    stride = 1 + width * 3
    return width, height, [raw[r * stride + 1:(r + 1) * stride] for r in range(height)]


def test_bgra_to_png_writes_a_valid_rgb_png():
    # 2x1: blue pixel then red pixel, in BGRA.
    png = winutil.bgra_to_png(2, 1, b"\xff\x00\x00\xff" + b"\x00\x00\xff\xff")
    width, height, rows = _png_rows(png)
    assert (width, height) == (2, 1)
    assert rows[0] == b"\x00\x00\xff" + b"\xff\x00\x00"
    with pytest.raises(ValueError):
        winutil.bgra_to_png(2, 2, b"\x00" * 4)


def test_window_capture_composites_dialogs_over_the_main_window(win):
    win.pixels = {1: b"\x10\x10\x10\xff", 2: b"\x00\x00\xff\xff", 3: b"\x00\xff\x00\xff"}
    shot = winutil.capture_catia_window()
    # Union of main (0,0)-(40,30) and the Save dialog reaching (50,40).
    assert (shot["width"], shot["height"]) == (50, 40)
    assert next(w["title"] for w in shot["windows"]) == "CATIA V5 - [Part1.CATPart]"
    assert shot["methods"] == ["PrintWindow"]

    def pixel(x, y):
        offset = (y * shot["width"] + x) * 4
        return shot["bgra"][offset:offset + 4]

    assert pixel(1, 1) == b"\x10\x10\x10\xff"      # main window
    assert pixel(15, 15) == b"\x00\x00\xff\xff"    # modal dialog on top of it
    assert pixel(45, 35) == b"\x00\xff\x00\xff"    # dialog outside the main window
    assert pixel(45, 5) == b"\x00\x00\x00\x00"     # nothing there


def test_window_capture_errors(win, monkeypatch):
    win.windows[1]["minimized"] = True
    with pytest.raises(CATIAToolError, match="minimized"):
        winutil.capture_catia_window()
    empty = FakeApi()
    with pytest.raises(ObjectNotFound):
        winutil.capture_catia_window(empty)
    monkeypatch.setattr(winutil, "_API", [None])
    with pytest.raises(UnsupportedCapability):
        winutil.capture_catia_window()


# ── UI tools ──


def test_ui_tools_are_declared_no_com_and_schema_strict():
    tools = UiTools()
    assert UiTools.uses_com is False
    names = [d["name"] for d in tools.get_tool_definitions()]
    assert names == ["catia_get_ui_state", "catia_dismiss_dialog"]
    assert set(UiTools.GUARD_EXEMPT) == set(names) == set(UiTools.NO_AUTO_CONNECT)


def test_get_ui_state_tool_off_windows_is_ok_and_unsupported():
    result = UiTools().execute("catia_get_ui_state", {})
    assert result["ok"] is True and result["data"]["supported"] is False
    assert result["data"]["workbench_id"] is None and result["effects"]["modified"] is False
    result = UiTools().execute("catia_get_ui_state", {"screenshot": True})
    assert isinstance(result, dict) and any("Windows only" in w for w in result["warnings"])


def test_get_ui_state_tool_reports_blocking_dialog_and_optional_workbench(win):
    tools = UiTools()
    result = tools.execute("catia_get_ui_state", {})
    assert result["data"]["blocked"] is True
    assert "1 modal" not in result["message"] and "2 modal" in result["message"]
    assert result["data"]["workbench_id"] is None and "workbench_reason" in result["data"]
    tools.com_state_provider = lambda: {"workbench_id": "PrtCfg", "active_command": None}
    assert tools.execute("catia_get_ui_state", {})["data"]["workbench_id"] == "PrtCfg"

    def busy():
        raise RuntimeError("COM busy")

    tools.com_state_provider = busy
    assert tools.execute("catia_get_ui_state", {})["data"]["workbench_id"] is None
    # The module-level function is the same call, for callers off the queue.
    assert session_module.get_ui_state({})["data"]["blocked"] is True


def test_get_ui_state_screenshot_returns_png_of_the_window(win, monkeypatch):
    monkeypatch.setattr(export_module, "_pillow", lambda: None)
    result = UiTools().execute("catia_get_ui_state", {"screenshot": True})
    assert isinstance(result, CallToolResult) and result.isError is False
    assert isinstance(result.content[0], TextContent)
    image = result.content[1]
    assert isinstance(image, ImageContent) and image.mimeType == "image/png"
    width, height, _ = _png_rows(base64.b64decode(image.data))
    data = result.structuredContent["data"]
    assert data["screenshot"]["captured_size"] == [width, height] == [50, 40]


def test_dismiss_tool_results(win):
    tools = UiTools()
    ok = tools.execute("catia_dismiss_dialog", {"title": "Update Error", "button": "OK"})
    assert ok["ok"] is True and ok["data"]["closed"] is True
    assert ok["effects"]["modified"] is None  # what CATIA does once unblocked is not observed
    assert [d["title"] for d in ok["data"]["remaining_dialogs"]] == ["Save"]
    with pytest.raises(PermissionDenied):
        tools.execute("catia_dismiss_dialog", {"title": "Save", "button": "Yes"})
    with pytest.raises(InvalidArgument):
        tools.execute("catia_dismiss_dialog", {"title": "Save", "button": "Cancel", "hwnd": "3"})
    win.closes.pop(34)
    original = winutil.dismiss_dialog

    def fast(title, button, hwnd=None, **kwargs):
        return original(title, button, hwnd, timeout_s=0.0)

    winutil.dismiss_dialog, restore = fast, original
    try:
        stuck = tools.execute("catia_dismiss_dialog", {"title": "Save", "button": "Cancel"})
    finally:
        winutil.dismiss_dialog = restore
    assert stuck["ok"] is False and stuck["code"] == "DIALOG_STILL_OPEN"


def test_dismiss_tool_off_windows_is_typed_unsupported():
    with pytest.raises(UnsupportedCapability):
        UiTools().execute("catia_dismiss_dialog", {"title": "x", "button": "Close"})


# ── Model state ──


def test_collect_part_state_structure():
    _app, part, conn = v5_session()
    part.inactive.add("Line.1")
    part.stale.add("Pad.1")
    state = model_state.collect(conn, StubMeasurer())
    assert state["platform"] == PLATFORM_V5 and state["kind"] == "part"
    active = state["active"]
    assert active["name"] == "Part1.CATPart" and active["type"] == "part"
    assert active["dirty"] is False and active["id"] == "C:/w/Part1.CATPart"
    body = state["part"]["bodies"][0]
    assert body["name"] == "PartBody" and body["is_main_body"] and body["in_work"]
    assert body["features"] == [{
        "name": "Pad.1", "type": "Pad", "active": True, "suppressed": False,
        "up_to_date": False, "update_error": True,
    }]
    assert body["volume_mm3"] == 1000.0 and state["part"]["volume_mm3"] == 1000.0
    assert state["volume_mm3"] == 1000.0
    assert body["sketches"] == [
        {"name": "Sketch.1", "in": "PartBody", "geometry_count": 4, "constraints_count": 2}
    ]
    geoset = state["part"]["geometrical_sets"][0]
    assert [e["name"] for e in geoset["elements"]] == ["Point.1", "Line.1"]
    line = geoset["elements"][1]
    assert line["suppressed"] is True and line["active"] is False and line["update_error"] is False
    assert state["part"]["sketches"][0]["name"] == "Sketch.1"
    assert state["part"]["in_work_object"] == "PartBody"
    update = state["part"]["update"]
    assert update["up_to_date"] is False and update["features_not_up_to_date"] == ["Pad.1"]
    params = state["part"]["parameters"]
    assert params["total"] == 3 and not params["truncated"]
    assert params["items"][0] == {
        "name": "Part1\\Width", "value": 100.0, "value_text": "100mm", "unit": "mm",
        "user_defined": True,
    }
    assert params["items"][2]["unit"] is None and params["items"][2]["value"] == "Steel"
    assert state["incomplete"] == [] and len(state["fingerprint"]) == 20


def test_collect_respects_limits_and_filter():
    _app, part, conn = v5_session()
    part.MainBody.Shapes.items.extend(feature(f"Hole.{i}") for i in range(1, 6))
    state = model_state.collect(conn, None, max_features=3, max_parameters=1, measure=False)
    body = state["part"]["bodies"][0]
    assert body["feature_count"] == 6 and len(body["features"]) == 3
    assert state["part"]["tree_truncated"] is True and body["volume_mm3"] is None
    assert state["part"]["parameters"]["truncated"] is True
    filtered = model_state.parameters(part, 10, "material")
    assert [p["name"] for p in filtered["items"]] == ["Part1\\Material"]
    assert model_state.parameters(part, 0)["items"] == []


def test_collect_tolerates_parts_without_optional_members():
    """tests.fakes.make_part has no IsInactive / IsUpToDate / Parameters:
    unknown flags are null, nothing raises."""
    from tests.fakes import make_part

    app = App3DX()
    part = make_part("Shape1")
    part.MainBody.Shapes.append(feature("Pad.1"))
    app.open_editor(part, "Shape1 window")
    state = model_state.collect(connection(app, PLATFORM_3DX), None)
    assert state["kind"] == "part" and state["active"]["dirty"] is None
    assert "no modified flag" in state["active"]["dirty_unknown_reason"]
    item = state["part"]["bodies"][0]["features"][0]
    assert item["active"] is None and item["up_to_date"] is None and item["update_error"] is None
    assert state["part"]["parameters"]["total"] == 0
    assert state["active"]["id"] == "rep-Shape1"


def test_collect_nothing_open_and_drawing_summary():
    conn = connection(V5App(None))
    state = model_state.collect(conn, None)
    assert state["kind"] == "none" and state["active"] is None and state["part"] is None
    assert state["volume_mm3"] is None

    view = SimpleNamespace(
        Name="Front view", Scale=0.5, Texts=SimpleNamespace(Count=3),
        Dimensions=SimpleNamespace(Count=7), Tables=SimpleNamespace(Count=1),
    )
    sheet = SimpleNamespace(Name="Sheet.1", Scale=1.0, Views=Coll([view]))
    sheets = Coll([sheet])
    sheets.ActiveSheet = sheet
    app = App3DX()
    app.open_editor(SimpleNamespace(Name="Drawing1", Sheets=sheets, Standard="ISO",
                                    Parent=PLMObject(V_Name="Drawing1")), "Drawing1")
    conn = connection(app, PLATFORM_3DX)
    state = model_state.collect(conn, None)
    assert state["kind"] == "drawing" and state["part"] is None
    drawing = state["drawing"]
    assert drawing["standard"] == "ISO" and drawing["sheets"][0]["active"] is True
    assert drawing["sheets"][0]["views"] == [{
        "name": "Front view", "scale": 0.5, "texts_count": 3, "dimensions_count": 7,
        "tables_count": 1,
    }]
    before = model_state.fingerprint(conn)
    view.Texts.Count = 4
    assert model_state.changed(before, model_state.fingerprint(conn))


def test_fingerprint_is_stable_and_detects_each_kind_of_change():
    _app, part, conn = v5_session()
    measurer = StubMeasurer()
    first = model_state.fingerprint(conn, measurer)
    assert first == model_state.fingerprint(conn, measurer)
    assert first["kind"] == "part" and first["complete"] is True
    assert first["features"] == ["PartBody/Pad.1", "/Construction/Point.1", "/Construction/Line.1"]
    assert first["volume_mm3"] == 1000.0

    def differs(mutate, undo):
        mutate()
        changed = model_state.changed(first, model_state.fingerprint(conn, measurer))
        undo()
        assert model_state.fingerprint(conn, measurer)["fingerprint"] == first["fingerprint"]
        return changed

    shapes = part.MainBody.Shapes.items
    assert differs(lambda: shapes.append(feature("Pocket.1")), shapes.pop)
    pad = shapes[0]
    assert differs(lambda: setattr(pad, "Name", "Base"), lambda: setattr(pad, "Name", "Pad.1"))
    length = part.Parameters.items[0]
    original = length.ValueAsString
    assert differs(lambda: setattr(length, "ValueAsString", lambda: "45mm"),
                   lambda: setattr(length, "ValueAsString", original))
    geometry = part.MainBody.Sketches.items[0].GeometricElements
    assert differs(lambda: setattr(geometry, "Count", 5), lambda: setattr(geometry, "Count", 4))

    class Bigger(StubMeasurer):
        def body_volume_mm3(self, part, body):
            return 1234.5

    assert model_state.changed(first, model_state.fingerprint(conn, Bigger()))


def test_fingerprint_diff_and_never_raises():
    _app, part, conn = v5_session()
    before = model_state.fingerprint(conn)
    part.MainBody.Shapes.append(feature("Pocket.1"))
    part.HybridBodies.items[0].HybridShapes.items.pop()
    after = model_state.fingerprint(conn)
    assert model_state.diff_features(before, after) == {
        "added": ["PartBody/Pocket.1"], "removed": ["/Construction/Line.1"],
    }
    broken = CATIAConnection(platform=PLATFORM_V5)
    broken.app = SimpleNamespace()
    broken.platform = PLATFORM_V5
    assert model_state.fingerprint(broken)["kind"] == "none"


def test_get_model_state_tool():
    _app, part, conn = v5_session()
    tools = SessionTools(conn)
    tools.measurer = StubMeasurer()
    result = tools.execute("catia_get_model_state", {})
    assert result["ok"] and result["code"] == "OK" and result["effects"]["modified"] is False
    assert "1 body(ies), 1 feature(s), volume 1000.0 mm3" in result["message"]
    data = result["data"]
    assert data["volume_mm3"] == 1000.0 and data["kind"] == "part"
    quick = tools.execute("catia_get_model_state", {"fingerprint_only": True})
    assert quick["data"]["fingerprint"] == data["fingerprint"]
    assert set(quick["data"]) == {
        "platform", "kind", "fingerprint", "fingerprint_complete", "feature_count", "volume_mm3",
    }
    part.stale.add("Pad.1")
    assert "NOT up to date: Pad.1" in tools.execute("catia_get_model_state", {})["message"]
    limited = tools.execute("catia_get_model_state", {"max_features": 1, "max_parameters": 0})
    assert any("truncated" in w for w in limited["warnings"])
    with pytest.raises(InvalidArgument):
        tools.execute("catia_get_model_state", {"max_features": 0})
    empty = SessionTools(connection(V5App(None))).execute("catia_get_model_state", {})
    assert empty["ok"] and empty["data"]["kind"] == "none"
    assert empty["message"] == "Nothing is open in CATIA."


def test_session_tools_reset_forgets_measurement_codes():
    tools = SessionTools(CATIAConnection())
    tools.measurer = StubMeasurer()
    tools.reset_session_state()
    assert tools.measurer.reset is True


# ── Status ──


def test_status_reports_dirty_workbench_dialogs_and_health(win):
    app, _part, conn = v5_session()
    app.ActiveDocument.Saved = False
    tools = SessionTools(conn)
    tools.health_provider = lambda: {"state": "blocked", "reason": "a dialog is open"}
    result = tools.execute("catia_status", {})
    data = result["data"]
    assert data["dirty"] is True and data["workbench_id"] == "PrtCfg"
    assert data["active_command"] is None and data["active_command_reason"]
    assert data["ui_blocked"] is True and data["dialogs_supported"] is True
    assert data["dialogs"][0] == {
        "hwnd": 2, "title": "Update Error", "class": "#32770", "modal": True, "enabled": True,
        "static_text": ["Pad.1: the sketch is not closed."], "buttons": ["OK"],
        "controls_readable": True,
    }
    assert data["health"]["state"] == "blocked"
    assert "2 CATIA dialog(s) open (CATIA is blocked)" in result["message"]
    assert "Session health: blocked" in result["message"]


def test_status_without_health_or_win32_and_on_3dx():
    app = App3DX()
    from tests.fakes import make_part

    app.open_editor(make_part("Shape1"), "Shape1 window")
    data = SessionTools(connection(app, PLATFORM_3DX)).execute("catia_status", {})["data"]
    assert data["health"] is None and data["dialogs"] == [] and data["ui_blocked"] is None
    assert data["dirty"] is None and "no modified flag" in data["dirty_unknown_reason"]
    assert data["workbench_id"] is None and "GetWorkbenchId" in data["workbench_reason"]


def test_status_not_connected_still_reports_dialogs(win, monkeypatch):
    conn = CATIAConnection(platform="v5")
    monkeypatch.setattr(conn, "ensure_connected", lambda: (_ for _ in ()).throw(RuntimeError("down")))
    tools = SessionTools(conn)
    tools.health_provider = lambda: (_ for _ in ()).throw(RuntimeError("no health"))
    data = tools.execute("catia_status", {})["data"]
    assert data["connected"] is False and data["health"] is None
    assert [d["title"] for d in data["dialogs"]] == ["Update Error", "Save"]


# ── Undo / redo ──


def test_undo_and_redo_are_verified_by_fingerprint():
    app, _part, conn = v5_session()
    tools = SessionTools(conn)
    tools.measurer = StubMeasurer()
    undo = tools.execute("catia_undo", {})
    assert app.commands == ["Undo"]
    assert undo["ok"] is True and undo["code"] == "OK" and undo["effects"]["modified"] is True
    data = undo["data"]
    assert data["changed"] is True and data["steps_applied"] == 1 and data["steps_issued"] == 1
    assert data["features_removed"] == ["PartBody/Pad.1"] and data["features_added"] == []
    assert data["volume_before_mm3"] == 1000.0 and data["volume_after_mm3"] is None
    assert data["can_redo"] is True and data["can_undo"] is None
    assert undo["diagnostics"][0]["validated_live"] is False

    redo = tools.execute("catia_redo", {})
    assert redo["ok"] and redo["data"]["features_added"] == ["PartBody/Pad.1"]
    assert redo["data"]["can_undo"] is True and redo["data"]["can_redo"] is None
    assert redo["data"]["fingerprint_after"] == data["fingerprint_before"]


def test_undo_counts_applied_steps_and_stops_when_history_is_empty():
    app, part, conn = v5_session()
    part.MainBody.Shapes.append(feature("Pocket.1"))
    tools = SessionTools(conn)
    result = tools.execute("catia_undo", {"steps": 5})
    # Two features to undo, then one command that changes nothing: stop.
    assert app.commands == ["Undo"] * 3
    assert result["ok"] is True
    assert result["data"]["steps_applied"] == 2 and result["data"]["steps_issued"] == 3
    assert any("Only 2 of 5" in w for w in result["warnings"])


def test_undo_no_effect_is_not_success():
    app, _part, conn = v5_session()
    app.history_enabled = False
    result = SessionTools(conn).execute("catia_undo", {})
    assert result["ok"] is False and result["code"] == "NO_EFFECT"
    assert result["effects"]["modified"] is None and result["data"]["steps_applied"] == 0
    assert "CATIA_MCP_UNDO_COMMAND" in result["message"]


def test_undo_command_name_override_and_missing_start_command(monkeypatch):
    app, _part, conn = v5_session()
    monkeypatch.setenv("CATIA_MCP_UNDO_COMMAND", "Annuler")
    result = SessionTools(conn).execute("catia_undo", {})
    assert app.commands == ["Annuler"] and result["data"]["command"] == "Annuler"
    assert result["code"] == "NO_EFFECT"  # the double only knows 'Undo'

    bare = connection(SimpleNamespace(Caption="CATIA V5"))
    with pytest.raises(UnsupportedCapability, match="StartCommand"):
        SessionTools(bare).execute("catia_undo", {})


# ── API docs: background index ──


def _docs_install(tmp_path, monkeypatch, release: threading.Event | None = None):
    install = tmp_path / "B428" / "win_b64" / "code" / "bin"
    install.mkdir(parents=True)
    (install / "DSYAutomation.chm").write_bytes(b"chm-bytes")
    monkeypatch.setattr(apidocs.shutil, "which", lambda name: "hh.exe" if name == "hh.exe" else None)

    def fake_run(command, **kwargs):
        if release is not None:
            assert release.wait(10)
        dest = Path(command[2])
        (dest / "ShapeFactory.htm").write_text(
            "<title>ShapeFactory (Object)</title>Func AddNewPad(Sketch iSketch)", encoding="utf-8"
        )

    app = App3DX()
    app.FullName = str(install / "3DEXPERIENCE.exe")
    tools = SessionTools(connection(app, PLATFORM_3DX))
    tools.docs.runner = fake_run
    return tools


def test_api_search_answers_index_building_instead_of_blocking(tmp_path, monkeypatch):
    release = threading.Event()
    tools = _docs_install(tmp_path, monkeypatch, release)
    try:
        first = tools.execute("catia_api_search", {"query": "AddNewPad", "wait_seconds": 0})
        assert first["ok"] is False and first["code"] == "INDEX_BUILDING"
        assert first["effects"]["modified"] is False
        assert first["data"]["index"]["state"] == "building"
        assert first["data"]["index"]["phase"] == "extracting"
        doc = tools.execute("catia_api_doc", {"page": "ShapeFactory (Object)", "wait_seconds": 0})
        assert doc["code"] == "INDEX_BUILDING"
        # Only one build runs however often the tool is called.
        assert sum(t.name == "catia-apidocs" for t in threading.enumerate()) == 1
    finally:
        release.set()
    done = tools.execute("catia_api_search", {"query": "AddNewPad", "wait_seconds": 10})
    assert done["ok"] and done["data"]["results"][0]["title"] == "ShapeFactory (Object)"
    assert done["data"]["index_state"] == "ready"
    assert tools.execute("catia_api_doc", {"page": "ShapeFactory (Object)"})["ok"]


def test_api_search_rejects_bad_regex_before_starting_a_build(tmp_path, monkeypatch):
    tools = _docs_install(tmp_path, monkeypatch)
    with pytest.raises(InvalidArgument):
        tools.execute("catia_api_search", {"query": "(unclosed"})
    assert tools.docs.progress()["state"] == "idle"


def test_api_docs_failed_build_falls_back_to_type_libraries_then_raises_cleanly(tmp_path, monkeypatch):
    chm = tmp_path / "DSYAutomation.chm"
    chm.write_bytes(b"ITSF")
    monkeypatch.setenv("CATIA_MCP_API_CHM", str(chm))
    monkeypatch.setattr(apidocs, "_extract_commands", lambda c, d: [["hh.exe", "-decompile", str(d), str(c)]])
    docs = apidocs.ApiDocs(runner=lambda *a, **k: None)  # writes no pages
    with pytest.raises(UnsupportedCapability, match="no HTML pages"):
        docs.ensure_async(None, None, wait_s=10)
    # The failure was consumed: the next call starts over instead of hanging.
    with pytest.raises(UnsupportedCapability):
        docs.ensure_async(None, list, wait_s=10)


def test_build_index_reports_progress(tmp_path):
    for i in range(3):
        (tmp_path / f"p{i}.htm").write_text(f"<title>P{i}</title>x", encoding="utf-8")
    seen = []
    index = apidocs.build_index(tmp_path, lambda done, total: seen.append((done, total)))
    assert len(index) == 3 and seen[0] == (1, 3) and seen[-1] == (3, 3)
    assert not list(tmp_path.glob("*.partial"))


# ── catia_run_python ──


def scripted(part=None, **kwargs):
    app, part, conn = v5_session(part, **kwargs)
    tools = IntrospectionTools(conn, allow_scripts=True)
    tools._measurer = StubMeasurer()
    return app, part, conn, tools


def test_run_python_read_only_script_is_modified_false_without_fingerprinting(monkeypatch):
    _app, _part, _conn, tools = scripted()
    monkeypatch.setattr(tools, "_fingerprint", lambda: pytest.fail("no fingerprint for a read"))
    result = tools.execute("catia_run_python", {"code": "print(part().Name)\npart().Name"})
    assert result["ok"] and result["effects"]["modified"] is False
    assert result["data"]["result"] == "Part1" and result["data"]["stdout"] == "Part1\n"
    assert "model" not in result["data"] and result["data"]["read_only_detected"] is True


def test_run_python_reports_what_a_modifying_script_changed():
    _app, _part, _conn, tools = scripted()
    code = (
        "from types import SimpleNamespace\n"
        "part().MainBody.Shapes.append(SimpleNamespace(Name='Pocket.1'))\n"
        "result = part().MainBody.Shapes.Count"
    )
    result = tools.execute("catia_run_python", {"code": code})
    assert result["ok"] and result["effects"]["modified"] is True
    model = result["data"]["model"]
    assert model["changed"] is True and model["features_added"] == ["PartBody/Pocket.1"]
    assert model["feature_count_before"] == 3 and model["feature_count_after"] == 4
    assert model["volume_before_mm3"] == 1000.0 and model["volume_after_mm3"] == 2000.0
    assert result["data"]["result"] == 2 and result["data"]["read_only_detected"] is False


def test_run_python_unchanged_model_is_false_only_when_the_document_stayed_saved():
    app, _part, _conn, tools = scripted()
    code = "selection().Clear()"  # looks modifying, changes nothing the fingerprint sees
    saved = tools.execute("catia_run_python", {"code": code})
    assert saved["data"]["model"]["changed"] is False
    assert saved["effects"]["modified"] is False  # V5: Saved before and after
    app.ActiveDocument.Saved = False
    dirty = tools.execute("catia_run_python", {"code": code})
    assert dirty["effects"]["modified"] is None
    skipped = tools.execute("catia_run_python", {"code": code, "verify": False})
    assert "model" not in skipped["data"] and skipped["effects"]["modified"] is None


def test_run_python_update_flag_reports_update_failure_with_data():
    _app, part, _conn, tools = scripted()
    ok = tools.execute("catia_run_python", {"code": "x = 1", "update": True})
    assert part.updates == 1 and ok["ok"] and ok["data"]["update"]["ok"] is True
    assert "model" in ok["data"]  # update=true is never treated as read-only

    part.update_error = "Pad.1: the profile is open"
    code = (
        "from types import SimpleNamespace\n"
        "part().MainBody.Shapes.append(SimpleNamespace(Name='Pocket.1'))\nprint('added')"
    )
    failed = tools.execute("catia_run_python", {"code": code, "update": True})
    assert failed["ok"] is False and failed["code"] == "UPDATE_FAILED"
    assert "the profile is open" in failed["message"]
    assert failed["effects"]["modified"] is True and failed["data"]["stdout"] == "added\n"
    assert failed["data"]["update"] == {
        "requested": True, "performed": True, "ok": False, "error": "Pad.1: the profile is open",
    }

    none_open = IntrospectionTools(connection(V5App(None)), allow_scripts=True)
    result = none_open.execute("catia_run_python", {"code": "1", "update": True})
    assert result["ok"] and result["data"]["update"]["performed"] is False


def test_run_python_error_states_whether_the_model_changed():
    _app, _part, _conn, tools = scripted()
    code = (
        "from types import SimpleNamespace\n"
        "part().MainBody.Shapes.append(SimpleNamespace(Name='Pocket.1'))\nraise ValueError('boom')"
    )
    with pytest.raises(CATIAToolError) as caught:
        tools.execute("catia_run_python", {"code": code})
    assert caught.value.code == "SCRIPT_ERROR" and caught.value.modified is True
    assert "The model CHANGED" in str(caught.value) and "boom" in str(caught.value)

    with pytest.raises(CATIAToolError) as caught:
        tools.execute("catia_run_python", {"code": "selection().Clear()\nraise ValueError('x')"})
    assert caught.value.modified is None and "No model change was seen" in str(caught.value)

    with pytest.raises(CATIAToolError) as caught:
        tools.execute("catia_run_python", {"code": "print(1/0)"})
    assert caught.value.modified is False  # provably read-only

    with pytest.raises(InvalidArgument, match="syntax"):
        tools.execute("catia_run_python", {"code": "def ("})


def test_run_python_time_budget_stops_a_runaway_loop():
    _app, _part, _conn, tools = scripted()
    code = "n = 0\nprint('started')\nwhile True:\n    n += 1"
    with pytest.raises(CATIAToolError) as caught:
        tools.execute("catia_run_python", {"code": code, "time_budget_s": 0.2})
    assert caught.value.code == "SCRIPT_TIMEOUT"
    assert "started" in str(caught.value) and "0.2 s" in str(caught.value)
    import sys

    assert sys.gettrace() is None  # the tracer never outlives the call
    # An `except Exception` inside the loop does not swallow the stop.
    stubborn = "while True:\n    try:\n        x = 1\n    except Exception:\n        pass"
    with pytest.raises(CATIAToolError) as caught:
        tools.execute("catia_run_python", {"code": stubborn, "time_budget_s": 0.2})
    assert caught.value.code == "SCRIPT_TIMEOUT"


def test_run_python_budget_helpers_default_and_validation(monkeypatch):
    _app, _part, _conn, tools = scripted()
    result = tools.execute("catia_run_python", {"code": "result = time_left() > 0\ncheck_budget()"})
    assert result["data"]["result"] is True and result["data"]["time_budget_s"] == 120.0
    unlimited = tools.execute("catia_run_python", {"code": "time_left()", "time_budget_s": 0})
    assert unlimited["data"]["result"] is None and unlimited["data"]["time_budget_s"] is None
    monkeypatch.setenv("CATIA_MCP_SCRIPT_BUDGET_S", "7")
    assert introspection_module.default_budget_s() == 7.0
    monkeypatch.setenv("CATIA_MCP_SCRIPT_BUDGET_S", "junk")
    assert introspection_module.default_budget_s() == 120.0
    for bad in (-1, 99999, "fast", True):
        with pytest.raises(InvalidArgument):
            tools.execute("catia_run_python", {"code": "1", "time_budget_s": bad})


def test_run_python_screenshot_after_returns_the_image_in_the_same_result():
    app, _part, _conn, tools = scripted()
    result = tools.execute(
        "catia_run_python", {"code": "selection().Paste()", "screenshot_after": True}
    )
    assert isinstance(result, CallToolResult) and result.isError is False
    assert isinstance(result.content[0], TextContent)
    assert isinstance(result.content[1], ImageContent)
    envelope = result.structuredContent
    assert envelope["tool"] == "catia_run_python" and envelope["ok"]
    assert envelope["data"]["screenshot"]["mode"] == "viewer"
    # The picture shows the view as it is: the camera is not moved.
    assert ("Reframe",) not in app.viewer.calls
    # An image result is audited here (the server audits plain results only).
    assert any("Script called Paste" in w for w in envelope["warnings"])


def test_run_python_screenshot_failure_does_not_lose_the_script_result():
    app, _part, _conn, tools = scripted()
    app.ActiveWindow = SimpleNamespace(Caption="Tree only")
    result = tools.execute("catia_run_python", {"code": "result = 5", "screenshot_after": True})
    assert isinstance(result, dict) and result["ok"] and result["data"]["result"] == 5
    assert any("screenshot_after failed" in w for w in result["warnings"])


def test_run_python_runs_a_saved_script_with_args():
    _app, _part, conn, tools = scripted()
    scripts_library.save("count-features", "result = part().MainBody.Shapes.Count + args['extra']",
                         "Counts features")
    result = tools.execute("catia_run_python", {"script_name": "count-features", "args": {"extra": 10}})
    assert result["ok"] and result["data"]["result"] == 11
    assert result["data"]["script"]["name"] == "count-features"
    with pytest.raises(ObjectNotFound, match="Saved scripts: count-features"):
        tools.execute("catia_run_python", {"script_name": "missing"})
    with pytest.raises(InvalidArgument, match="not both"):
        tools.execute("catia_run_python", {"code": "1", "script_name": "count-features"})
    with pytest.raises(InvalidArgument, match="'code'"):
        tools.execute("catia_run_python", {})
    with pytest.raises(InvalidArgument, match="args must be an object"):
        tools.execute("catia_run_python", {"code": "1", "args": [1]})
    disabled = IntrospectionTools(conn, allow_scripts=False)
    with pytest.raises(PermissionDenied):
        disabled.execute("catia_run_python", {"script_name": "count-features"})


def test_read_only_check_allows_harmless_builtins_unless_rebound():
    import ast

    def reads_only(code):
        return introspection_module._looks_read_only(ast.parse(code))

    assert reads_only("print(sorted(set(n for n in names)))")
    assert reads_only("for b in reversed(items):\n    print(b)")
    # Rebinding the name makes the call unknown again.
    assert not reads_only("print = part().Update\nprint()")
    assert not reads_only("def set(x):\n    x.Delete()\nset(obj)")
    assert not reads_only("from tools import remove as print\nprint(obj)")
    # Still conservative about real writes.
    assert not reads_only("part().Update()") and not reads_only("obj.Name = 'x'")
    assert not reads_only("vbscript('...')") and not reads_only("exec('1')")


def test_script_reads_only_sees_saved_scripts_and_update():
    scripts_library.save("reader", "print(part().Name)")
    scripts_library.save("writer", "part().Update()")
    assert script_reads_only({"code": "print(part().Name)"}) is True
    assert script_reads_only({"code": "part().Update()"}) is False
    assert script_reads_only({"script_name": "reader"}) is True
    assert script_reads_only({"script_name": "writer"}) is False
    assert script_reads_only({"code": "print(1)", "update": True}) is False
    assert script_reads_only({"script_name": "missing"}) is False
    assert script_reads_only({}) is False
    assert script_reads_only({"code": "def ("}) is False


def test_saved_writer_script_is_guarded_by_the_module_until_the_server_is_wired(monkeypatch):
    """A server that decides from `code` alone sees no code for a saved
    script and skips its write guard: the module must not run a writing
    script on someone else's content then."""
    from catia_mcp import guard
    from tests.fakes import make_part

    monkeypatch.setenv("CATIA_MCP_USER", "jane.doe")
    app = App3DX()
    part = make_part("Shape1", PLMObject(V_Name="Shape1", PLM_ExternalID="rep-1", owner="john.roe"))
    app.open_editor(part, "Shape1 window")
    tools = IntrospectionTools(connection(app, PLATFORM_3DX), allow_scripts=True)
    scripts_library.save("writer", "part().Update()\nresult = 'ran'")
    scripts_library.save("reader", "result = part().Name")

    with pytest.raises(guard.WriteProtected):
        tools.execute("catia_run_python", {"script_name": "writer"})
    with pytest.raises(guard.WriteProtected):
        tools.execute("catia_run_python", {"code": "x = 1", "update": True})
    assert tools.execute("catia_run_python", {"script_name": "reader"})["data"]["result"] == "Shape1"
    # Inline writing code: the server guards it, the module does not repeat it.
    assert tools.execute("catia_run_python", {"code": "part().Update()"})["ok"]
    # Once the server uses script_reads_only(), the module steps aside.
    tools.guard_wired = True
    assert tools.execute("catia_run_python", {"script_name": "writer"})["data"]["result"] == "ran"


def test_unwired_module_guard_fails_closed_on_an_unreadable_3dx_target(monkeypatch):
    from catia_mcp import guard
    from catia_mcp.errors import NoActiveDocument
    from tests.fakes import make_part

    app = App3DX()
    app.open_editor(make_part("Shape1"), "Shape1 window")
    tools = IntrospectionTools(connection(app, PLATFORM_3DX), allow_scripts=True)
    update = {"code": "x = 1", "update": True}

    def unreadable(conn, entity=None):
        raise RuntimeError("ActiveEditor failed")

    monkeypatch.setattr(guard, "active_target", unreadable)
    with pytest.raises(guard.WriteProtected):
        tools.execute("catia_run_python", update)

    def nothing_open(conn, entity=None):
        raise NoActiveDocument("nothing open")

    monkeypatch.setattr(guard, "active_target", nothing_open)
    tools._self_guard(update, False)  # nothing open: nothing to protect


def test_reset_session_state_drops_only_stale_com_proxies():
    _app, _part, _conn, tools = scripted()
    proxy = SimpleNamespace(_oleobj_=object())
    tools._session.update({
        "body": proxy, "nested": {"refs": [1, proxy]}, "count": 3, "names": ["a", "b"],
    })
    tools.reset_session_state()
    assert tools._session == {"count": 3, "names": ["a", "b"]}
    assert tools._measurer.reset is True
    result = tools.execute("catia_run_python", {"code": "sorted(session)"})
    assert result["data"]["result"] == ["count", "names"]
    assert any("body, nested" in w for w in result["warnings"])
    assert tools.execute("catia_run_python", {"code": "1"})["warnings"] == []


def test_run_python_definition_is_strict_and_annotated():
    definition = next(
        d for d in IntrospectionTools(CATIAConnection()).get_tool_definitions()
        if d["name"] == "catia_run_python"
    )
    schema = definition["inputSchema"]
    assert schema["additionalProperties"] is False and "required" not in schema
    assert set(schema["properties"]) == {
        "code", "script_name", "args", "update", "screenshot_after", "verify", "time_budget_s",
    }
    assert definition["annotations"]["destructiveHint"] is True
    Tool(**definition)


# ── Screenshot ──


def shot(result):
    envelope = result.structuredContent
    images = [c for c in result.content if isinstance(c, ImageContent)]
    return (images[0] if images else None), envelope["data"], envelope["warnings"]


def test_screenshot_restores_the_users_camera_by_default(tmp_path):
    app, _part, conn = v5_session()
    viewpoint = app.viewer.Viewpoint3D
    result = ExportTools(conn).execute(
        "catia_screenshot", {"file_path": str(tmp_path / "a.jpg"), "view": "top"}
    )
    _, info, warnings = shot(result)
    # Captured looking down, with everything fitted ...
    assert app.viewer.captured_sight == [0.0, 0.0, -1.0]
    assert ("Reframe",) in app.viewer.calls
    # ... and the user's camera is back afterwards.
    assert viewpoint.sight == [0.0, 1.0, 0.0] and viewpoint.up == [0.0, 0.0, 1.0]
    assert viewpoint.origin == [10.0, 20.0, 30.0] and viewpoint.Zoom == 2.0
    assert info["camera_changed"] is True and info["camera_restored"] is True
    assert warnings == []


def test_screenshot_restore_camera_false_leaves_the_captured_view(tmp_path):
    app, _part, conn = v5_session()
    result = ExportTools(conn).execute(
        "catia_screenshot",
        {"file_path": str(tmp_path / "a.jpg"), "view": "top", "restore_camera": False},
    )
    assert app.viewer.Viewpoint3D.sight == [0.0, 0.0, -1.0]
    assert shot(result)[1]["camera_restored"] is False


def test_screenshot_that_does_not_move_the_camera_does_not_read_it(tmp_path):
    app, _part, conn = v5_session()
    result = ExportTools(conn).execute(
        "catia_screenshot", {"file_path": str(tmp_path / "a.jpg"), "fit": False}
    )
    _, info, _ = shot(result)
    assert info["camera_changed"] is False and info["camera_restored"] is None
    assert app.SystemService.calls == []


def test_screenshot_warns_when_the_camera_cannot_be_saved(tmp_path):
    _app, _part, conn = v5_session(with_script_engine=False)
    result = ExportTools(conn).execute("catia_screenshot", {"file_path": str(tmp_path / "a.jpg")})
    _, info, warnings = shot(result)
    assert info["camera_restored"] is False
    assert any("could not be read before the capture" in w for w in warnings)


def test_screenshot_camera_is_restored_even_when_the_capture_fails(tmp_path):
    app, _part, conn = v5_session()
    app.viewer.CaptureToFile = lambda fmt, path: None  # writes nothing
    with pytest.raises(CATIAToolError, match="wrote no new image"):
        ExportTools(conn).execute(
            "catia_screenshot", {"file_path": str(tmp_path / "a.jpg"), "view": "top"}
        )
    assert app.viewer.Viewpoint3D.sight == [0.0, 1.0, 0.0]


class _SizedImage:
    """PIL.Image stand-in with resize, 800x600 source."""

    def __init__(self, size=(800, 600)):
        self.size = size

    @classmethod
    def open(cls, source):
        return cls()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def convert(self, mode):
        return self

    def resize(self, size):
        return _SizedImage(tuple(size))

    def thumbnail(self, size):
        self.size = (min(self.size[0], size[0]), min(self.size[1], size[1]))

    def save(self, target, format=None, **kwargs):
        target.write(b"img")


def test_fit_box_keeps_aspect_ratio():
    assert fit_box((800, 600), 400, None) == (400, 300)
    assert fit_box((800, 600), None, 300) == (400, 300)
    assert fit_box((800, 600), 400, 400) == (400, 300)
    assert fit_box((800, 600), 1600, 4096) == (1600, 1200)  # an explicit size may upsample
    assert fit_box((800, 600), None, None) == (800, 600)


def test_screenshot_explicit_size_resamples_with_pillow(tmp_path, monkeypatch):
    monkeypatch.setattr(export_module, "_pillow", lambda: _SizedImage)
    _app, _part, conn = v5_session()
    result = ExportTools(conn).execute(
        "catia_screenshot", {"file_path": str(tmp_path / "a.jpg"), "width": 400, "height": 400}
    )
    _, info, warnings = shot(result)
    assert info["returned_image"]["size"] == [400, 300] and info["requested_size"] == [400, 400]
    assert warnings == [] and "returned 400x300 px" in result.structuredContent["message"]


def test_screenshot_explicit_size_without_pillow_warns_and_validates(tmp_path, monkeypatch):
    monkeypatch.setattr(export_module, "_pillow", lambda: None)
    app, _part, conn = v5_session()
    tools = ExportTools(conn)
    result = tools.execute("catia_screenshot", {"file_path": str(tmp_path / "a.jpg"), "width": 640})
    _, info, warnings = shot(result)
    assert info["returned_image"]["size"] is None
    assert any("need Pillow" in w for w in warnings)
    captures = len(app.viewer.calls)
    for bad in ({"width": 31}, {"height": 4097}, {"width": "wide"}, {"width": True},
                {"mode": "screen"}):
        with pytest.raises(InvalidArgument):
            tools.execute("catia_screenshot", {"file_path": str(tmp_path / "b.jpg"), **bad})
    assert len(app.viewer.calls) == captures


def test_screenshot_window_mode_is_typed_unsupported_off_windows(tmp_path):
    app, _part, conn = v5_session()
    with pytest.raises(UnsupportedCapability, match="Windows only"):
        ExportTools(conn).execute("catia_screenshot", {"mode": "window"})
    assert app.viewer.calls == []


def test_screenshot_window_mode_captures_dialogs_without_touching_com(tmp_path, win, monkeypatch):
    monkeypatch.setattr(export_module, "_pillow", lambda: None)
    tools = ExportTools(CATIAConnection())  # not connected: window mode needs no COM
    target = tmp_path / "whole.jpg"
    result = tools.execute("catia_screenshot", {"mode": "window", "file_path": str(target)})
    image, info, warnings = shot(result)
    assert image.mimeType == "image/png"
    saved = tmp_path / "whole.png"
    assert info["path"] == str(saved) and saved.read_bytes()[:4] == b"\x89PNG"
    assert info["mode"] == "window" and info["captured_size"] == [50, 40]
    assert next(w["title"] for w in info["windows"]) == "CATIA V5 - [Part1.CATPart]"
    assert {"Update Error", "Save"} <= {w["title"] for w in info["windows"]}
    assert info["camera_changed"] is False and info["capture_methods"] == ["PrintWindow"]
    assert any("saved as .png" in w for w in warnings)
    for extra in ({"view": "top"}, {"fit": True}, {"zoom": 2}):
        with pytest.raises(InvalidArgument, match="mode='window'"):
            tools.execute("catia_screenshot", {"mode": "window", **extra})


def test_stale_capture_is_refreshed_and_recaptured_once(tmp_path):
    _app, _part, conn = v5_session()
    app = conn.app
    tools = ExportTools(conn)
    frames = iter([b"same", b"same", b"fresh", b"fresh", b"fresh"])
    app.viewer.CaptureToFile = lambda fmt, path: Path(path).write_bytes(next(frames))
    args = {"file_path": str(tmp_path / "a.jpg"), "fit": False, "return_image": False}
    first = shot(tools.execute("catia_screenshot", args))[1]
    assert "recaptured" not in first
    (tmp_path / "a.jpg").unlink()
    second = shot(tools.execute("catia_screenshot", args))[1]
    assert second["recaptured"] is True and "possibly_stale" not in second
    assert (tmp_path / "a.jpg").read_bytes() == b"fresh"
    (tmp_path / "a.jpg").unlink()
    third = tools.execute("catia_screenshot", args)
    info, warnings = shot(third)[1], shot(third)[2]
    assert info["possibly_stale"] is True and any("byte-identical" in w for w in warnings)


def test_screenshot_result_still_indexes_like_the_old_content_list(tmp_path):
    """In-process callers written before 0.4.0 read result[-1].text as the
    flat capture facts; the wire content carries the envelope only once."""
    _app, _part, conn = v5_session()
    result = ExportTools(conn).execute(
        "catia_screenshot", {"file_path": str(tmp_path / "p.gif")}
    )
    assert isinstance(result, CallToolResult)
    assert len(result) == 2 and isinstance(result[0], ImageContent)
    legacy = json.loads(result[-1].text)
    assert legacy["path"].endswith("p.jpg") and legacy["mode"] == "viewer"
    assert any("Unknown image extension" in w for w in legacy["warnings"])
    assert len(result.content) == 2 and isinstance(result.content[0], TextContent)
    assert json.loads(result.content[0].text)["data"]["path"] == legacy["path"]


# ── Guide ──


def test_guide_lists_topics_and_reads_one():
    tools = GuideTools()
    assert GuideTools.uses_com is False
    listing = tools.execute("catia_guide", {})
    topics = [t["topic"] for t in listing["data"]["topics"]]
    assert listing["ok"] and listing["effects"]["modified"] is False
    for expected in ("workflow", "out_parameters", "plm_save", "write_guard", "topology",
                     "drawing", "drawing_text", "dialogs", "scripting", "recipe_part",
                     "recipe_drawing_annotate", "recipe_platform_open"):
        assert expected in topics
    assert all(t["summary"] and t["title"] for t in listing["data"]["topics"])
    topic = tools.execute("catia_guide", {"topic": "out_parameters"})
    assert "fill_array" in topic["data"]["body"] and "out_object" in topic["data"]["body"]
    with pytest.raises(ObjectNotFound, match="Topics: workflow"):
        tools.execute("catia_guide", {"topic": "nope"})


def test_guide_carries_the_two_live_verified_drawing_text_rules():
    body = guide.get_topic("drawing_text")["body"]
    flat = " ".join(body.split())
    assert "wipes every substring property" in flat
    assert "positions are 1-based: the first character is 1, not 0" in flat
    description = GuideTools().get_tool_definitions()[0]["description"]
    assert "1-based" in description and "wipes" in description


def test_guide_drawing_text_records_what_the_first_live_run_confirmed():
    # R428 SP6, 2026-11-10 (scripts/probe_drawing_text.py + the smoke run).
    topic = guide.get_topic("drawing_text")
    flat = " ".join(topic["body"].split())
    assert "confirmed live on R428 SP6 (2026-11-10)" in flat
    assert "relayed" not in flat and "by a field user" not in flat
    # Whole-text properties survive the assignment; only substring ones go.
    assert "whole-text properties survive" in flat and "FrameType" in flat
    # start 0 is the whole text whatever the count; past-the-end reads mirror.
    assert "start=0 addresses the whole text whatever the length" in flat
    assert "mirrors the last character" in flat
    # catParagraph is not a flag: it inserts a line break.
    assert "catParagraph" in flat and "inserts a line break" in flat
    # New texts are 'Text N' with a space on R428: never assume 'Text.1'.
    assert "'Text 1'" in flat and "data.name" in flat
    # Font size on a substring is in thousandths of a millimetre.
    assert "3500" in flat and "3.5 mm" in flat
    # The enum values are public API constants, listed so a script needs no lookup.
    for member in ("catBold 0", "catFontSize 7", "catParagraph 8", "catColor 10", "catBorder 12",
                   "catAlignment 13", "catKerning 16", "catRectangle 1", "catCircle 3",
                   "catOblong 10", "catCustom 12"):
        assert member in flat, member
    # What is still open is said, not implied.
    assert "colour" in flat.lower() and "not yet known" in flat


def test_guide_topology_and_workflow_carry_the_live_confirmations():
    topology = " ".join(guide.get_topic("topology")["body"].split())
    assert "STALE_TOPOLOGY_TOKEN" in topology and "confirmed live on R428 SP6 (2026-11-10)" in topology
    workflow = " ".join(guide.get_topic("workflow")["body"].split())
    assert "confirmed live on R428 SP6 (2026-11-10)" in workflow
    part = " ".join(guide.get_topic("recipe_part")["body"].split())
    assert "catia_sketch_draw" in part and "4.3x" in part


def test_guide_search():
    tools = GuideTools()
    hits = tools.execute("catia_guide", {"search": "ByRef"})["data"]["matches"]
    assert next(h["topic"] for h in hits) == "out_parameters" and hits[0]["matching_lines"]
    assert tools.execute("catia_guide", {"search": "zzz-nothing"})["data"]["matches"] == []
    both = tools.execute("catia_guide", {"search": "target_id Released"})["data"]["matches"]
    assert "write_guard" in [h["topic"] for h in both]


def test_guide_only_names_tools_that_exist():
    """Every tool in a recipe must be registered: by the server when it can
    be built offline, plus this workstream's own modules."""
    known: set[str] = set()
    conn = CATIAConnection()
    for module in (SessionTools(conn), UiTools(), GuideTools(), ScriptLibraryTools(),
                   IntrospectionTools(conn), ExportTools(conn), DiagnosticsTools(conn)):
        known.update(d["name"] for d in module.get_tool_definitions())
    try:
        from catia_mcp.server import CATIAMCPServer

        known.update(CATIAMCPServer()._tool_router)
    except Exception as error:  # noqa: BLE001 -- server.py is another workstream's file
        pytest.skip(f"the server cannot be built offline right now: {error}")
    missing = sorted(guide.referenced_tools() - known)
    assert not missing, f"the guide names tools that are not registered: {missing}"


# ── Script library ──


def test_script_library_round_trip(isolated):
    tools = ScriptLibraryTools()
    assert ScriptLibraryTools.uses_com is False
    saved = tools.execute("catia_script_save", {
        "name": "list-bodies", "code": "print([b.Name for b in part().Bodies])",
        "description": "Lists the bodies of the active part. Proven on R428.",
    })
    assert saved["ok"] and saved["data"]["replaced"] is False
    assert saved["data"]["read_only_detected"] is True and saved["data"]["risky_calls"] == []
    assert Path(saved["data"]["path"]).parent == isolated / "scripts"
    tools.execute("catia_script_save", {"name": "cleanup", "code": "selection().Delete()"})

    listing = tools.execute("catia_script_list", {})["data"]
    assert [s["name"] for s in listing["scripts"]] == ["cleanup", "list-bodies"]
    assert "code" not in listing["scripts"][0] and listing["scripts"][0]["risky_calls"] == ["Delete"]
    assert tools.execute("catia_script_list", {"query": "R428"})["data"]["count"] == 1

    loaded = tools.execute("catia_script_load", {"name": "list-bodies"})["data"]
    assert loaded["code"] == "print([b.Name for b in part().Bodies])"

    deleted = tools.execute("catia_script_delete", {"name": "cleanup"})
    assert deleted["ok"] and deleted["effects"]["modified"] is False
    assert tools.execute("catia_script_list", {})["data"]["count"] == 1
    with pytest.raises(ObjectNotFound):
        tools.execute("catia_script_delete", {"name": "cleanup"})
    with pytest.raises(ObjectNotFound, match="Saved scripts: list-bodies"):
        tools.execute("catia_script_load", {"name": "cleanup"})


def test_script_save_refuses_overwrite_bad_names_and_bad_code():
    tools = ScriptLibraryTools()
    tools.execute("catia_script_save", {"name": "a", "code": "x = 1", "description": "one"})
    with pytest.raises(CATIAToolError) as caught:
        tools.execute("catia_script_save", {"name": "a", "code": "x = 2"})
    assert caught.value.code == "ALREADY_EXISTS"
    assert scripts_library.load("a")["code"] == "x = 1"
    replaced = tools.execute("catia_script_save", {"name": "a", "code": "x = 2", "overwrite": True})
    assert replaced["data"]["replaced"] is True and scripts_library.load("a")["code"] == "x = 2"
    assert any("No description" in w for w in replaced["warnings"])
    for bad in ("../evil", "a/b", "", ".hidden", "a b", "x" * 65, "trailing.", "a..b"):
        with pytest.raises(InvalidArgument):
            tools.execute("catia_script_save", {"name": bad, "code": "x = 1"})
    with pytest.raises(InvalidArgument, match="syntax"):
        tools.execute("catia_script_save", {"name": "b", "code": "def ("})
    with pytest.raises(InvalidArgument, match="empty"):
        tools.execute("catia_script_save", {"name": "b", "code": "   "})
    assert [s["name"] for s in scripts_library.list_scripts()] == ["a"]


def test_script_library_writes_need_scripts_enabled_reads_do_not():
    scripts_library.save("a", "x = 1")
    tools = ScriptLibraryTools(allow_scripts=False)
    with pytest.raises(PermissionDenied):
        tools.execute("catia_script_save", {"name": "b", "code": "x = 1"})
    with pytest.raises(PermissionDenied):
        tools.execute("catia_script_delete", {"name": "a"})
    assert tools.execute("catia_script_list", {})["data"]["count"] == 1
    assert tools.execute("catia_script_load", {"name": "a"})["data"]["code"] == "x = 1"


def test_script_library_reports_a_corrupt_entry(isolated):
    scripts_library.save("good", "x = 1")
    (isolated / "scripts" / "bad.json").write_text("{not json", encoding="utf-8")
    names = {s["name"]: s for s in scripts_library.list_scripts()}
    assert names["bad"] == {"name": "bad", "unreadable": True}
    with pytest.raises(CATIAToolError) as caught:
        scripts_library.load("bad")
    assert caught.value.code == "SCRIPT_STORE_ERROR"


# ── Diagnostics ──


def test_diagnose_is_structured_and_reports_perception(win):
    app, part, conn = v5_session()
    app.ActiveDocument.GetWorkbench = lambda name: SimpleNamespace()
    part.ShapeFactory = SimpleNamespace(AddNewPad=lambda: None)
    part.HybridShapeFactory = SimpleNamespace()
    result = DiagnosticsTools(conn).execute("catia_diagnose", {})
    assert result["ok"] and result["code"] == "OK" and result["effects"]["modified"] is False
    data = result["data"]
    assert data["catia"]["release"] == 30 and "AddNewPad" in data["factories"]["shape_factory"]["exposed_methods"]
    perception = data["perception"]
    assert perception["window_inspection"] is True and perception["ui_blocked"] is True
    assert perception["open_dialogs"][0] == {"title": "Update Error", "modal": True, "buttons": ["OK"]}
    assert {"title_pattern": ".*", "button": "ok", "sole_button_only": True,
            "source": "builtin"} in perception["dialog_allowlist"]
    assert data["notes"]


# ── Definitions: the module contract ──


def test_new_and_changed_tools_declare_annotations_and_strict_schemas():
    from jsonschema import Draft202012Validator

    conn = CATIAConnection()
    expected = {
        "catia_status", "catia_get_model_state", "catia_get_selection", "catia_undo",
        "catia_redo", "catia_api_search", "catia_api_doc", "catia_get_ui_state",
        "catia_dismiss_dialog", "catia_guide", "catia_script_save", "catia_script_list",
        "catia_script_load", "catia_script_delete", "catia_run_python", "catia_screenshot",
        "catia_export", "catia_set_view", "catia_fit_all", "catia_diagnose",
    }
    seen: dict[str, dict] = {}
    for module in (SessionTools(conn), UiTools(), GuideTools(), ScriptLibraryTools(),
                   IntrospectionTools(conn), ExportTools(conn), DiagnosticsTools(conn)):
        for definition in module.get_tool_definitions():
            seen[definition["name"]] = definition
    assert expected <= set(seen)
    hints = {"readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"}
    for name in expected:
        definition = seen[name]
        assert name.startswith("catia_")
        assert definition["inputSchema"]["additionalProperties"] is False, name
        assert hints <= set(definition["annotations"]), name
        Draft202012Validator.check_schema(definition["inputSchema"])
        Tool(**definition)
    read_only = {n for n in expected if seen[n]["annotations"]["readOnlyHint"]}
    assert read_only == {
        "catia_status", "catia_get_model_state", "catia_get_selection", "catia_api_search",
        "catia_api_doc", "catia_get_ui_state", "catia_guide", "catia_script_list",
        "catia_script_load", "catia_screenshot", "catia_diagnose",
    }


def test_no_com_modules_and_core_declarations():
    assert UiTools.uses_com is False and GuideTools.uses_com is False
    assert ScriptLibraryTools.uses_com is False
    assert getattr(SessionTools, "uses_com", True) is True
    assert "catia_get_model_state" in SessionTools.CORE
    assert set(SessionTools.NO_AUTO_CONNECT) == {"catia_status", "catia_api_search", "catia_api_doc"}
    assert "catia_guide" in GuideTools.CORE and "catia_get_ui_state" in UiTools.CORE
    # Declared names must exist in the module that declares them.
    for cls, module in ((SessionTools, SessionTools(CATIAConnection())), (UiTools, UiTools()),
                        (GuideTools, GuideTools()), (ScriptLibraryTools, ScriptLibraryTools()),
                        (ExportTools, ExportTools(CATIAConnection())),
                        (IntrospectionTools, IntrospectionTools(CATIAConnection()))):
        names = {d["name"] for d in module.get_tool_definitions()}
        for attribute in ("CORE", "NO_AUTO_CONNECT", "GUARD_EXEMPT", "HEALTH_EXEMPT"):
            assert set(getattr(cls, attribute, ())) <= names, (cls.__name__, attribute)


def test_results_are_json_serialisable():
    _app, _part, conn = v5_session()
    tools = SessionTools(conn)
    for name, arguments in (("catia_status", {}), ("catia_get_model_state", {}),
                            ("catia_undo", {})):
        json.dumps(tools.execute(name, arguments))
    json.dumps(GuideTools().execute("catia_guide", {"topic": "workflow"}))
    json.dumps(UiTools().execute("catia_get_ui_state", {}))
