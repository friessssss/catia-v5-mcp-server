"""Regression tests for the perception / safety review of 0.4.0:

* catia_run_python's read-only check is an allowlist (it decides whether the
  write guard, the health gate and the fingerprint apply);
* a script that exits the interpreter is a SCRIPT_ERROR, not a dead server;
* catia_dismiss_dialog presses OK only when it is provably the only choice,
  and never answers a dialog that waits on another one;
* a mock session never reads, pictures or clicks real CATIA windows;
* catia_undo / catia_redo do not report "nothing happened" for what the
  fingerprint cannot see, and the fingerprint covers drawing content.

Offline doubles only: nothing here validates live CATIA or the Win32 calls.
"""

from __future__ import annotations

import asyncio
import json
import sys
from types import SimpleNamespace

import pytest

from catia_mcp import guard, mock, model_state, winutil
from catia_mcp.connection import PLATFORM_3DX
from catia_mcp.errors import CATIAToolError, PermissionDenied
from catia_mcp.mock.model import Application
from catia_mcp.server import CATIAMCPServer
from catia_mcp.tools import export as export_module
from catia_mcp.tools import session as session_module
from catia_mcp.tools.diagnostics import DiagnosticsTools
from catia_mcp.tools.export import ExportTools
from catia_mcp.tools.introspection import IntrospectionTools, script_reads_only
from catia_mcp.tools.session import SessionTools, UiTools
from tests.fakes import App3DX, Coll, PLMObject
from tests.test_perception import (
    FakeApi,
    StubMeasurer,
    blocked_catia,
    connection,
    feature,
    v5_session,
)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("CATIA_MCP_HOME", str(tmp_path / "state"))
    for name in ("CATIA_MCP_DIALOG_ALLOW", "CATIA_MCP_UNDO_COMMAND", "CATIA_MCP_REDO_COMMAND",
                 "CATIA_MCP_USER", mock.ENV_VAR):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(session_module, "_HISTORY_SETTLE_S", ())
    monkeypatch.setattr(winutil, "_API", [None])
    mock.reset()
    yield tmp_path / "state"
    mock.reset()


def run_calls(server, calls):
    async def go():
        try:
            return [await server.call_tool(name, arguments) for name, arguments in calls]
        finally:
            await server.close()

    return asyncio.run(go())


# ── catia_run_python: the read-only check is an allowlist ──

WRITES = [
    # The tool description tells scripts to bind `result`.
    'result = part().Parameters.Item("L"); result.Value = 50.0',
    'session = part(); session.Name = "x"',
    'session = part(); session["x"] = 1',
    # Writers whose names match no "mutating" prefix.
    'part().Parameters.Item("L").ValuateFromString("10mm")',
    "part().Inactivate(x)",
    "catia.Quit()",
    "document().Undo()",
    "catia.Documents.Open(p)",
    'selection().Search("Name=*,all")',
    # Calls without a name.
    'getattr(part(), "Update")()',
    'getattr(selection(), "Delete")()',
    "(lambda o: o.Delete)(selection())()",
    'methodcaller("Delete")(selection())',
    "import operator",
    "from operator import methodcaller",
    # COM resolves member names without regard to case.
    "p = part(); p.update()",
    "s = selection(); s.clear()",
    # A name that is a list only some of the time.
    "xs = []\nxs = part()\nxs.clear()",
    "for xs in [part()]:\n    xs.clear()\nxs = []",
    # Calls made without a Call node.
    "min([1], key=part().Update)",
    "@part().Update\ndef f():\n    pass",
    "with part() as p:\n    pass",
    "print(1, file=document())",
    "sorted([part().Update], key=lambda f: f())",
    "[p.Update() for p in [part()]]",
    "del part().Name",
    "fill_array(part(), 'GetCoordinates', 3)",
    "vbscript('Sub CATMain()\\nEnd Sub')",
]

READS = [
    "result = part().Name",
    "result = [s.Name for s in part().Bodies]",
    "print(document().Name)",
    'session["k"] = 1',
    "xs = []; xs.append(part().Name); result = xs",
    'result = part().Parameters.Item("L").ValueAsString()',
    "d = {}\nfor p in part().Parameters:\n    d[p.Name] = p.Value\nresult = json.dumps(d)",
    'result = ", ".join(sorted((b.Name for b in part().Bodies), key=lambda n: n.lower()))',
    'result = editor().GetService("InertiaService") is not None',
    "result = time_left() > 0\ncheck_budget()",
]


@pytest.mark.parametrize("code", WRITES)
def test_scripts_that_can_write_are_never_classified_read_only(code):
    assert script_reads_only({"code": code}) is False


@pytest.mark.parametrize("code", READS)
def test_plain_reading_scripts_stay_read_only(code):
    assert script_reads_only({"code": code}) is True


def test_a_result_bound_write_is_stopped_by_the_write_guard(monkeypatch):
    """`result = <object>; result.<prop> = value` used to be exempt from the
    check and ran unguarded on Released content."""
    server = CATIAMCPServer(allow_scripts=True)
    server.connection.app = SimpleNamespace(Caption="CATIA R428")
    server.connection.platform = PLATFORM_3DX
    released = {"title": "PLACEHOLDER DRAWING", "id": "dwg-1", "owner": "other.user",
                "state": "RELEASED"}
    monkeypatch.setattr(guard, "active_target", lambda conn, entity=None: released)
    app = server.connection.app
    (write,) = run_calls(server, [
        ("catia_run_python", {"code": "result = catia\nresult.Caption = 'Renamed'"}),
    ])
    assert write.isError and write.structuredContent["code"] == "WRITE_PROTECTED"
    assert app.Caption == "CATIA R428"


def test_a_result_bound_write_is_reported_as_a_write_on_the_mock():
    server = CATIAMCPServer(allow_scripts=True)
    mock.install(server.connection, Application())
    arguments = {"code": "result = part()\nresult.Name = 'Renamed'\nresult = result.Name"}
    assert server._needs_guard("catia_run_python", arguments) is True
    assert server._mutates("catia_run_python", arguments) is True
    created, renamed = run_calls(server, [("catia_new_part", {"name": "Block"}),
                                          ("catia_run_python", arguments)])
    assert not created.isError and not renamed.isError, renamed.structuredContent
    envelope = renamed.structuredContent
    assert envelope["data"]["result"] == "Renamed"
    assert envelope["data"]["read_only_detected"] is False
    assert envelope["effects"]["modified"] is not False
    assert "model" in envelope["data"]  # fingerprinted before and after


def test_a_result_bound_write_is_blocked_while_session_health_is_unknown():
    server = CATIAMCPServer(allow_scripts=True)
    app = mock.install(server.connection, Application())
    created, = run_calls_keep(server, [("catia_new_part", {"name": "Block"})])
    assert not created.isError
    part = app.Editors.Item(1).ActiveObject
    name_before = part.Name
    server.health.call_timed_out("catia_pad", "op-1", True)
    blocked, read = run_calls(server, [
        ("catia_run_python", {"code": "result = part()\nresult.Name = 'Renamed'"}),
        ("catia_run_python", {"code": "result = part().Name"}),
    ])
    assert blocked.isError and blocked.structuredContent["code"] == "SESSION_STATE_UNKNOWN"
    assert part.Name == name_before
    assert not read.isError  # a real read still goes through


def run_calls_keep(server, calls):
    """Like run_calls, without closing the server (one event loop per call
    batch is fine: the server keeps no loop-bound state between them)."""
    async def go():
        return [await server.call_tool(name, arguments) for name, arguments in calls]

    return asyncio.run(go())


def test_read_only_run_that_dirties_the_document_is_reported_modified(monkeypatch):
    """Second opinion for the static check: the saved flag went from saved to
    modified during a script the check called read-only."""
    app, _part, conn = v5_session()
    tools = IntrospectionTools(conn, allow_scripts=True)
    tools._measurer = StubMeasurer()
    # A getter with a side effect, which no static check can see.
    app.GetAndTouch = lambda: setattr(app.ActiveDocument, "Saved", False)
    result = tools.execute("catia_run_python", {"code": "catia.GetAndTouch()"})
    assert result["data"]["read_only_detected"] is True
    assert result["effects"]["modified"] is True
    assert result["data"]["read_only_contradicted"] is True
    assert any("went from saved to modified" in w for w in result["warnings"])


# ── catia_run_python: a script cannot exit the server ──


@pytest.mark.parametrize(
    ("code", "named"),
    [
        ("raise SystemExit(3)", "SystemExit"),
        ("import sys\nsys.exit()", "SystemExit"),
        ("exit()", "SystemExit"),
        ("quit(2)", "SystemExit"),
        ("raise KeyboardInterrupt", "KeyboardInterrupt"),
        ("raise GeneratorExit", "GeneratorExit"),
    ],
)
def test_run_python_exit_is_a_script_error_not_a_server_exit(code, named):
    server = CATIAMCPServer(allow_scripts=True)
    mock.install(server.connection, Application())
    failed, status = run_calls(server, [("catia_run_python", {"code": code}),
                                        ("catia_status", {})])
    assert failed.isError and failed.structuredContent["code"] == "SCRIPT_ERROR"
    assert named in failed.structuredContent["message"]
    assert "server kept running" in failed.structuredContent["message"]
    assert not status.isError
    # site's exit()/quit() would close stdin, the stdio transport's input.
    assert not sys.stdin.closed


def test_run_python_exit_after_a_write_reports_the_change():
    _app, _part, conn = v5_session()
    tools = IntrospectionTools(conn, allow_scripts=True)
    tools._measurer = StubMeasurer()
    code = (
        "from types import SimpleNamespace\n"
        "part().MainBody.Shapes.append(SimpleNamespace(Name='Pocket.1'))\n"
        "import sys\n"
        "sys.exit(1)"
    )
    with pytest.raises(CATIAToolError) as caught:
        tools.execute("catia_run_python", {"code": code})
    error = caught.value
    assert error.code == "SCRIPT_ERROR" and error.modified is True
    assert "model CHANGED" in str(error) and "sys.exit()" in str(error)


def test_run_python_exit_inside_a_batch_is_a_failed_step():
    server = CATIAMCPServer(allow_scripts=True)
    mock.install(server.connection, Application())
    (batch,) = run_calls(server, [
        ("catia_batch", {"steps": [
            {"tool": "catia_run_python", "arguments": {"code": "raise SystemExit(2)"}},
        ]}),
    ])
    assert "SCRIPT_ERROR" in json.dumps(batch.structuredContent)


# ── catia_dismiss_dialog: OK only when it is provably the only choice ──


def one_dialog(title="Delete", cls="#32770"):
    api = FakeApi()
    api.add(1, "CATIA V5 - [Part1.CATPart]", "Afx:Main", enabled=False)
    api.add(2, title, cls, owner=1)
    return api


def test_dismiss_refuses_sole_ok_when_controls_truncated_by_count(monkeypatch):
    api = one_dialog()
    for index in range(299):
        api.static(1000 + index, 2, f"line {index}")
    api.button(22, 2, "OK")
    api.button(23, 2, "Cancel", ctrl_id=2)
    with pytest.raises(PermissionDenied):
        winutil.dismiss_dialog("Delete", "OK", api=api)
    assert api.clicked == []
    # Every button is found however many controls come first.
    (dialog,) = [w for w in winutil.catia_windows(api) if w["kind"] == "dialog"]
    assert [b["label"] for b in dialog["buttons"]] == ["OK", "Cancel"]
    # More statics than are read: OK alone is still not provably the only choice.
    lone = one_dialog()
    for index in range(winutil.MAX_CONTROLS + 1):
        lone.static(1000 + index, 2, f"line {index}")
    lone.button(22, 2, "OK")
    (listed,) = [w for w in winutil.catia_windows(lone) if w["kind"] == "dialog"]
    assert listed["controls_truncated"] is True
    with pytest.raises(PermissionDenied, match="could not all be read"):
        winutil.dismiss_dialog("Delete", "OK", api=lone)
    assert lone.clicked == []


def test_dismiss_refuses_sole_ok_when_children_exceed_the_scan_cap(monkeypatch):
    monkeypatch.setattr(winutil, "MAX_CHILDREN", 3)
    api = one_dialog()
    api.button(22, 2, "OK")
    for index in range(3):
        api.static(30 + index, 2, "text")
    api.button(40, 2, "Cancel", ctrl_id=2)  # beyond the cap: never classified
    with pytest.raises(PermissionDenied, match="could not all be read"):
        winutil.dismiss_dialog("Delete", "OK", api=api)
    assert api.clicked == []


class SlowTextApi(FakeApi):
    """Reading a static's text takes 0.3 s of a fake clock, as WM_GETTEXT
    does against a sluggish UI thread."""

    def __init__(self):
        super().__init__()
        self.now = 100.0

    def text(self, hwnd):
        if self.windows[hwnd]["cls"] == "Static":
            self.now += 0.3
        return super().text(hwnd)


def slow_dialog(monkeypatch, with_cancel):
    api = SlowTextApi()
    api.add(1, "CATIA V5 - [Part1.CATPart]", "Afx:Main", enabled=False)
    api.add(2, "Delete", "#32770", owner=1)
    api.button(22, 2, "OK")
    for index in range(11):
        api.static(30 + index, 2, "")
    if with_cancel:
        api.button(50, 2, "Cancel", ctrl_id=2)
    monkeypatch.setattr(winutil.time, "monotonic", lambda: api.now)
    monkeypatch.setattr(winutil.time, "sleep", lambda seconds: None)
    return api


def test_dismiss_refuses_sole_ok_when_time_budget_exhausted(monkeypatch):
    api = slow_dialog(monkeypatch, with_cancel=True)
    (dialog,) = [w for w in winutil.catia_windows(api) if w["kind"] == "dialog"]
    # Buttons are read before static text, so the late Cancel is not missed.
    assert [b["label"] for b in dialog["buttons"]] == ["OK", "Cancel"]
    assert dialog["controls_truncated"] is True
    with pytest.raises(PermissionDenied):
        winutil.dismiss_dialog("Delete", "OK", api=api)
    assert api.clicked == []
    # Cancel is not a sole-button rule: it still works on a truncated dialog.
    api.closes[50] = 2
    assert winutil.dismiss_dialog("Delete", "Cancel", api=api)["closed"] is True

    alone = slow_dialog(monkeypatch, with_cancel=False)
    with pytest.raises(PermissionDenied, match="could not all be read"):
        winutil.dismiss_dialog("Delete", "OK", api=alone)
    assert alone.clicked == []


def test_dismiss_refuses_sole_ok_with_unlabeled_owner_draw_button():
    api = one_dialog()
    api.static(21, 2, "Delete the selected elements?")
    api.button(22, 2, "OK")
    api.button(23, 2, "", style=0xB, ctrl_id=2)
    with pytest.raises(PermissionDenied, match="without a readable label"):
        winutil.dismiss_dialog("Delete", "OK", api=api)
    assert api.clicked == []
    assert winutil.match_rule("Delete", "OK", ["OK", ""]) is None
    assert winutil.match_rule("Delete", "OK", ["OK"], complete=False) is None
    assert winutil.match_rule("Delete", "Cancel", ["OK", "Cancel"], complete=False) is not None


def test_dismiss_refuses_sole_ok_with_unknown_child_controls():
    api = one_dialog()
    api.button(22, 2, "OK")
    api.add(23, "", "CATDlgPushButton", parent=2, top=False)
    with pytest.raises(PermissionDenied, match="other controls .1 other."):
        winutil.dismiss_dialog("Delete", "OK", api=api)
    assert api.clicked == []


def test_dismiss_refuses_sole_ok_on_a_non_standard_dialog_class():
    api = one_dialog(cls="CATDlgWindow")
    api.button(22, 2, "OK")
    with pytest.raises(PermissionDenied, match="not a standard dialog"):
        winutil.dismiss_dialog("Delete", "OK", api=api)
    assert api.clicked == []


def test_dismiss_still_presses_ok_on_a_plain_message_box():
    api = one_dialog("Update Error")
    api.static(21, 2, "Pad.1: the sketch is not closed.")
    api.button(22, 2, "OK", style=0x1)
    api.closes[22] = 2
    outcome = winutil.dismiss_dialog("Update Error", "OK", api=api)
    assert api.clicked == [22] and outcome["closed"] is True
    assert outcome["rule"]["sole_button_only"] is True


# ── catia_dismiss_dialog: never under another dialog ──


def stacked_dialogs():
    """'Pad Definition' is disabled because it owns the modal 'Update Error'."""
    api = FakeApi()
    api.add(6, "Update Error", "#32770", owner=5)
    api.static(61, 6, "The sketch is not closed.")
    api.button(62, 6, "OK", style=0x1)
    api.add(5, "Pad Definition", "#32770", owner=1, enabled=False)
    api.button(51, 5, "OK", ctrl_id=1)
    api.button(52, 5, "Cancel", ctrl_id=2)
    api.add(1, "CATIA V5 - [Part1.CATPart]", "Afx:Main", enabled=False)
    return api


def test_dismiss_refuses_disabled_dialog_under_modal_child():
    api = stacked_dialogs()
    with pytest.raises(CATIAToolError, match="waiting on 'Update Error'") as caught:
        winutil.dismiss_dialog("Pad Definition", "Cancel", api=api)
    assert caught.value.code == "INVALID_STATE" and api.clicked == []
    # The dialog on top is answered first; then the one below is reachable.
    api.closes[62] = 6
    outcome = winutil.dismiss_dialog("Update Error", "OK", api=api)
    assert outcome["closed"] is True
    assert outcome["remaining_dialogs"][0]["enabled"] is False
    api.windows[5]["enabled"] = True
    api.closes[52] = 5
    assert winutil.dismiss_dialog("Pad Definition", "Cancel", api=api)["closed"] is True
    assert api.clicked == [62, 52]


def test_dismiss_refuses_a_dialog_that_owns_another_even_if_still_enabled():
    api = stacked_dialogs()
    api.windows[5]["enabled"] = True
    with pytest.raises(CATIAToolError, match="Answer that dialog first"):
        winutil.dismiss_dialog("Pad Definition", "Cancel", api=api)
    assert api.clicked == []


def test_dismiss_refuses_a_disabled_dialog_with_no_visible_blocker():
    api = stacked_dialogs()
    del api.windows[6]
    api.order.remove(6)
    with pytest.raises(CATIAToolError, match="disabled and waiting on another window"):
        winutil.dismiss_dialog("Pad Definition", "Cancel", api=api)
    assert api.clicked == []


def test_dismiss_tool_reports_invalid_state_for_a_blocked_dialog(monkeypatch):
    api = stacked_dialogs()
    monkeypatch.setattr(winutil, "_API", [api])
    with pytest.raises(CATIAToolError) as caught:
        UiTools().execute("catia_dismiss_dialog", {"title": "Pad Definition", "button": "Cancel"})
    assert caught.value.code == "INVALID_STATE" and api.clicked == []
    listed = UiTools().execute("catia_get_ui_state", {})["data"]["dialogs"]
    assert {d["title"]: d["enabled"] for d in listed} == {
        "Update Error": True, "Pad Definition": False,
    }


# ── mock mode never looks at real CATIA windows ──


class SpyApi(FakeApi):
    def __init__(self):
        super().__init__()
        self.calls: list[str] = []

    def top_windows(self):
        self.calls.append("top_windows")
        return super().top_windows()

    def capture(self, hwnd):
        self.calls.append("capture")
        return super().capture(hwnd)

    def click(self, button):
        self.calls.append("click")
        return super().click(button)


def spy_on_real_catia(monkeypatch):
    source = blocked_catia()
    api = SpyApi()
    api.windows, api.order = source.windows, source.order
    monkeypatch.setattr(winutil, "_API", [api])
    return api


@pytest.fixture(params=["env", "installed"])
def mock_server(request, monkeypatch):
    """A server on the mock, both ways a mock session comes about."""
    api = spy_on_real_catia(monkeypatch)
    server = CATIAMCPServer(allow_scripts=True)
    if request.param == "env":
        monkeypatch.setenv(mock.ENV_VAR, "1")
    else:
        mock.install(server.connection, Application())
    return server, api


def test_mock_session_reports_no_real_dialogs_and_takes_no_window_picture(mock_server, isolated):
    server, api = mock_server
    status, diagnose, shot, script, batch = run_calls(server, [
        ("catia_status", {}),
        ("catia_diagnose", {}),
        ("catia_screenshot", {"mode": "window"}),
        ("catia_run_python", {"code": "result = 5", "screenshot_after": True}),
        ("catia_batch", {"steps": [{"tool": "catia_status", "arguments": {}}],
                         "final_screenshot": True}),
    ])
    assert api.calls == []
    data = status.structuredContent["data"]
    assert data["dialogs"] == [] and data["ui_blocked"] is not True
    assert data["dialogs_supported"] is False
    assert "mock" in data["dialogs_unsupported_reason"].lower()
    assert "offline mock session" in status.structuredContent["message"]
    perception = diagnose.structuredContent["data"]["perception"]
    assert perception["window_inspection"] is False and perception["open_dialogs"] == []
    assert shot.isError and shot.structuredContent["code"] == "UNSUPPORTED_CAPABILITY"
    for result in (status, diagnose, shot, script, batch):
        text = json.dumps(result.structuredContent) + "".join(
            getattr(block, "text", "") or "" for block in result.content
        )
        assert "Update Error" not in text and "Part1.CATPart" not in text
    captures = isolated / "captures"
    assert not captures.exists() or not list(captures.glob("*.png"))


def test_mock_env_switches_window_inspection_off_at_the_source(monkeypatch):
    api = spy_on_real_catia(monkeypatch)
    assert winutil.ui_state()["dialogs"]  # the fake "real CATIA" is visible...
    api.calls.clear()
    monkeypatch.setenv(mock.ENV_VAR, "1")  # ...until the mock is on
    assert winutil.get_api() is None
    state = winutil.ui_state(api)
    assert state["supported"] is False and "mock" in state["reason"].lower()
    assert winutil.catia_windows(api) == [] and winutil.catia_dialog_titles() == []
    for call in (lambda: winutil.dismiss_dialog("Update Error", "OK", api=api),
                 lambda: winutil.capture_catia_window(api)):
        with pytest.raises(CATIAToolError) as caught:
            call()
        assert caught.value.code == "UNSUPPORTED_CAPABILITY"
    assert api.calls == []


def test_module_level_probes_skip_a_mock_connection_without_the_env_switch(monkeypatch):
    api = spy_on_real_catia(monkeypatch)
    conn = CATIAMCPServer().connection
    mock.install(conn, Application())
    assert session_module.open_dialogs(conn)["dialogs"] == []
    assert DiagnosticsTools._perception_info(conn)["window_inspection"] is False
    monkeypatch.setattr(export_module, "window_image", lambda *a, **k: pytest.fail("captured"))
    with pytest.raises(CATIAToolError, match="offline mock session"):
        ExportTools(conn).capture({"mode": "window"})
    assert api.calls == []
    # A real connection on the same host is still probed.
    assert [d["title"] for d in session_module.open_dialogs(None)["dialogs"]] == [
        "Update Error", "Save",
    ]


# ── catia_undo / catia_redo: what the fingerprint cannot see is "unknown" ──


class DrawingApp(App3DX):
    """StartCommand('Undo') runs the queued reversal, like CATIA's history."""

    def __init__(self):
        super().__init__()
        self.commands: list[str] = []
        self.history: list = []

    def StartCommand(self, name):
        self.commands.append(name)
        if name == "Undo" and self.history:
            self.history.pop()()


def drawing_session():
    text = SimpleNamespace(Name="Text.1", Text="REVISED NOTE", x=10.0, y=20.0)
    value = SimpleNamespace(Value=25.0)
    dimension = SimpleNamespace(Name="Dimension.1", ValueFrame=1, GetValue=lambda: value)
    table = SimpleNamespace(Name="Table.1", NumberOfRows=1, NumberOfColumns=2, x=0.0, y=0.0,
                            cells=["A", "B"])
    table.GetCellString = lambda row, column: table.cells[(row - 1) * 2 + column - 1]
    view = SimpleNamespace(Name="Front view", Scale=1.0, xAxisData=100.0, yAxisData=50.0,
                           Angle=0.0, Texts=Coll([text]), Dimensions=Coll([dimension]),
                           Tables=Coll([table]))
    sheet = SimpleNamespace(Name="Sheet.1", Scale=1.0, Views=Coll([view]))
    sheets = Coll([sheet])
    sheets.ActiveSheet = sheet
    app = DrawingApp()
    app.open_editor(SimpleNamespace(Name="Drawing1", Sheets=sheets, Standard="ISO",
                                    Parent=PLMObject(V_Name="Drawing1")), "Drawing1")
    parts = SimpleNamespace(text=text, value=value, dimension=dimension, table=table, view=view)
    return app, connection(app, PLATFORM_3DX), parts


DRAWING_EDITS = {
    "text content": lambda p: setattr(p.text, "Text", "ORIGINAL NOTE"),
    "text position": lambda p: setattr(p.text, "x", 12.5),
    "dimension frame": lambda p: setattr(p.dimension, "ValueFrame", 0),
    "dimension value": lambda p: setattr(p.value, "Value", 30.0),
    "view position": lambda p: setattr(p.view, "xAxisData", 120.0),
    "table cell": lambda p: p.table.cells.__setitem__(1, "C"),
}


@pytest.mark.parametrize("edit", sorted(DRAWING_EDITS))
def test_fingerprint_sees_drawing_content_edits(edit):
    _app, conn, parts = drawing_session()
    before = model_state.fingerprint(conn)
    assert before["kind"] == "drawing" and before["complete"] is True
    assert before == model_state.fingerprint(conn)
    DRAWING_EDITS[edit](parts)
    assert model_state.changed(before, model_state.fingerprint(conn))


@pytest.mark.parametrize("edit", sorted(DRAWING_EDITS))
def test_undo_of_a_drawing_edit_is_seen_and_verified(edit):
    app, conn, parts = drawing_session()
    app.history.append(lambda: DRAWING_EDITS[edit](parts))
    result = SessionTools(conn).execute("catia_undo", {})
    assert result["ok"] is True and result["code"] == "OK"
    assert result["data"]["changed"] is True and result["data"]["verified"] is True
    assert result["data"]["steps_unverified"] == 0


def test_undo_with_no_visible_change_on_a_drawing_is_unknown_not_nothing():
    app, conn, parts = drawing_session()
    # Text formatting: applied by CATIA, outside the fingerprint.
    app.history.append(lambda: setattr(parts.text, "bold", False))
    result = SessionTools(conn).execute("catia_undo", {})
    assert result["ok"] is False and result["code"] == "NO_EFFECT"
    data = result["data"]
    assert data["verified"] is False and data["changed"] is None
    assert data["steps_issued"] == 1 and data["steps_applied"] == 0
    assert data["steps_unverified"] == 1
    assert any("formatting" in item for item in data["fingerprint_blind_to"])
    message = result["message"]
    assert "unknown" in message and "drawing" in message and "catia_drawing_read" in message
    assert "Do NOT repeat catia_undo" in message
    assert result["effects"]["modified"] is None
    assert any("catia_drawing_read" in action for action in result["recovery"]["next_actions"])


def test_multi_step_undo_says_the_last_issued_step_is_unverified():
    _app, part, conn = v5_session()
    part.MainBody.Shapes.append(feature("Pocket.1"))
    result = SessionTools(conn).execute("catia_undo", {"steps": 5})
    data = result["data"]
    assert data["steps_issued"] == 3 and data["steps_applied"] == 2
    assert data["steps_unverified"] == 1 and data["verified"] is True
    assert any("may still have been applied" in w and "2 step(s) were not issued" in w
               for w in result["warnings"])


def test_undo_with_nothing_open_is_a_definite_no_change():
    from tests.test_perception import V5App

    app = V5App(None)
    result = SessionTools(connection(app)).execute("catia_undo", {})
    assert result["code"] == "NO_EFFECT"
    assert result["data"]["changed"] is False and result["data"]["verified"] is False


def test_fingerprint_is_incomplete_when_geoset_nesting_is_cut():
    _app, part, conn = v5_session()

    def geoset(name, children=()):
        return SimpleNamespace(Name=name, HybridShapes=Coll(), HybridSketches=Coll(),
                               HybridBodies=Coll(list(children)))

    deepest = geoset("Level.6")
    chain = deepest
    for level in range(5, 1, -1):
        chain = geoset(f"Level.{level}", [chain])
    part.HybridBodies.items[0].HybridBodies = Coll([chain])
    assert model_state.fingerprint(conn)["complete"] is False
    # Within the depth limit the fingerprint stays complete.
    part.HybridBodies.items[0].HybridBodies = Coll([geoset("Level.2", [geoset("Level.3")])])
    assert model_state.fingerprint(conn)["complete"] is True


def test_fingerprint_names_its_blind_spots_per_kind():
    _app, _part, conn = v5_session()
    blind = model_state.fingerprint(conn)["blind_to"]
    assert any("activation" in item for item in blind)
    assert model_state.blind_spots("none") == []
    assert any("formatting" in item for item in model_state.blind_spots("drawing"))
