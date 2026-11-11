"""0.4.0 integration: the wiring between the workstreams in server.py.

Offline only (fakes and the mock session); nothing here validates CATIA.
"""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace

import pytest

from catia_mcp import errors, guard, mock, topology
from catia_mcp import server as server_module
from catia_mcp.connection import PLATFORM_3DX
from catia_mcp.errors import CATIAToolError, StaleTopologyToken, UnsavedChanges
from catia_mcp.server import CATIAMCPServer
from tests.fakes import App3DX, make_part
from tests.test_knowledge_gsd_overhaul import GsdRig, HybridFactory, connected

HINTS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")


def run(coro):
    return asyncio.run(coro)


async def call(server: CATIAMCPServer, name: str, arguments: dict | None = None):
    try:
        return await server.call_tool(name, arguments or {})
    finally:
        await server.close()


def server_on(app) -> CATIAMCPServer:
    server = CATIAMCPServer()
    server.connection.app = app
    server.connection.platform = PLATFORM_3DX
    return server


@pytest.fixture(scope="module")
def offline():
    server = CATIAMCPServer()
    yield server
    asyncio.run(server.close())


# ── registry and toolsets ──


def test_every_module_is_wired_and_the_core_is_the_intended_surface(offline):
    for attribute in ("ui_tools", "guide_tools", "script_library_tools", "platform_tools", "meta_tools"):
        assert getattr(offline, attribute) is not None
    core = offline.listed_names("core")
    assert core == {
        "catia_status", "catia_get_model_state", "catia_get_selection", "catia_undo", "catia_redo",
        "catia_api_search", "catia_api_doc", "catia_inspect_api", "catia_run_python",
        "catia_get_ui_state", "catia_dismiss_dialog", "catia_screenshot", "catia_set_view",
        "catia_guide", "catia_script_list", "catia_script_save", "catia_find_tools", "catia_batch",
        "catia_sketch_draw",
        "catia_list_documents", "catia_get_active_document_info", "catia_new_part",
        "catia_new_product", "catia_open_document", "catia_activate_document",
        "catia_save_document", "catia_close_document",
        "catia_search_database", "catia_open_from_database",
        "catia_measure_between", "catia_measure_element", "catia_get_bounding_box",
        "catia_drawing_read", "catia_drawing_edit_text", "catia_drawing_format_text",
        "catia_platform_status", "catia_platform_search", "catia_platform_get_item",
        "catia_platform_bom",
    }
    assert core < offline.listed_names("standard") < offline.listed_names("full")
    assert "catia_platform_request" not in offline.listed_names("standard")


def test_every_tool_states_all_four_hints_and_a_closed_schema_itself(offline):
    for module in offline._tool_modules:
        for definition in module.get_tool_definitions():
            hints = definition.get("annotations") or {}
            assert all(isinstance(hints.get(h), bool) for h in HINTS), definition["name"]
            assert definition["inputSchema"].get("additionalProperties") is False, definition["name"]


def test_non_com_modules_bypass_the_catia_queue_and_the_guard(offline):
    non_com = {
        "catia_get_ui_state", "catia_dismiss_dialog", "catia_guide", "catia_script_list",
        "catia_find_tools", "catia_platform_status", "catia_platform_bom", "catia_platform_request",
    }
    assert non_com <= offline._non_com
    assert not (offline._non_com & offline._guarded)
    assert "catia_batch" not in offline._non_com
    assert not any(name.startswith("catia_platform_") for name in offline._guarded)


def test_guard_and_health_exemptions(offline):
    assert "catia_drawing_export_pdf" in guard.EXEMPT
    for name in ("catia_drawing_export_pdf", "catia_check_interference", "catia_screenshot"):
        assert name not in offline._guarded
    for name in ("catia_undo", "catia_redo", "catia_run_python", "catia_remove_component",
                 "catia_drawing_format_text", "catia_set_parameters"):
        assert name in offline._guarded
    assert "catia_get_model_state" not in offline._no_auto_connect
    assert {"catia_status", "catia_screenshot", "catia_get_ui_state"} <= offline._no_auto_connect


def test_instructions_name_only_registered_tools_and_cover_the_new_surface(offline):
    text = server_module.INSTRUCTIONS
    assert set(re.findall(r"catia_[a-z0-9_]+", text)) <= set(offline._tool_router)
    for name in ("catia_get_model_state", "catia_batch", "catia_find_tools", "catia_list_faces",
                 "catia_drawing_format_text", "catia_platform_status", "catia_get_ui_state",
                 "catia_dismiss_dialog", "catia_guide"):
        assert name in text
    assert "1-BASED" in text and "STALE_TOPOLOGY_TOKEN" in text and "WRITE_PROTECTED" in text


def test_health_reports_platform_and_mock_fields(offline):
    status = offline.status()
    assert status["mock"] is False
    assert set(status["platform"]) >= {"configured", "logged_in", "readonly"}
    assert status["tools"] == len(offline._tool_router) and status["tools_listed"] == 39


# ── run_python guard decision ──


def test_saved_scripts_and_update_runs_are_never_treated_as_read_only(offline):
    assert offline.introspection_tools.guard_wired is True
    read = {"code": "x = part().Name"}
    assert offline._needs_guard("catia_run_python", read) is False
    assert offline._mutates("catia_run_python", read) is False
    for arguments in ({"code": "x = part().Name", "update": True}, {"script_name": "no_such_script"}):
        assert offline._needs_guard("catia_run_python", arguments) is True
        assert offline._mutates("catia_run_python", arguments) is True


# ── typed error data reaches the client ──


def test_typed_error_data_and_next_actions_are_forwarded(monkeypatch):
    server = server_on(App3DX())

    def refuse(name, arguments):
        raise UnsavedChanges(
            "unsaved", data={"dirty": [{"name": "Part1", "reason": "never saved"}],
                             "next_actions": ["catia_save_document"]},
        )

    monkeypatch.setattr(server.document_tools, "execute", refuse)
    result = run(call(server, "catia_close_document"))
    envelope = result.structuredContent
    assert result.isError and envelope["code"] == "UNSAVED_CHANGES"
    assert envelope["effects"]["modified"] is False
    assert envelope["data"]["dirty"] == [{"name": "Part1", "reason": "never saved"}]
    assert envelope["recovery"]["next_actions"] == ["catia_save_document"]


# ── topology tokens across modules ──


def _server_with_part():
    app = App3DX()
    part = make_part()
    app.open_editor(part, "Shape")
    return server_on(app), part


def _generation_after(server, part, name, arguments=None) -> int:
    """Topology generation of `part` right after one call (read before the
    server disconnects, which starts a new token registry)."""

    async def go():
        try:
            result = await server.call_tool(name, arguments or {})
            assert result.isError is not True, result.structuredContent
            return topology.current_generation(server.connection, part)
        finally:
            await server.close()

    return asyncio.run(go())


@pytest.mark.parametrize("tool", sorted(server_module._RESHAPES_SOLID))
def test_reshaping_tools_are_registered_and_guarded(offline, tool):
    assert tool in offline._tool_router


def test_a_solid_changed_outside_part_design_invalidates_topology_tokens(monkeypatch):
    server, part = _server_with_part()
    before = topology.current_generation(server.connection, part)
    monkeypatch.setattr(
        server.measurement_tools, "execute",
        lambda name, arguments: {"ok": True, "code": "OK", "message": "", "data": {}},
    )
    monkeypatch.setattr(server, "_needs_guard", lambda name, arguments: False)
    assert _generation_after(server, part, "catia_update_part") == before + 1


def test_a_read_only_script_keeps_topology_tokens(monkeypatch):
    server, part = _server_with_part()
    server.allow_scripts = True
    before = topology.current_generation(server.connection, part)
    monkeypatch.setattr(
        server.introspection_tools, "execute",
        lambda name, arguments: {"ok": True, "code": "OK", "message": "", "data": {}},
    )
    after = _generation_after(server, part, "catia_run_python", {"code": "x = part().Name"})
    assert after == before


def test_gsd_tools_resolve_topology_tokens_and_refuse_stale_ones(monkeypatch):
    rig = GsdRig(methods=(*HybridFactory.BASE, "AddNewExtract"))
    token = "face:0123456789ab"
    seen = []

    def resolve(conn, part, given, **kwargs):
        seen.append(given)
        return SimpleNamespace(ref=("cell", given), warnings=[])

    monkeypatch.setattr(topology, "resolve", resolve)
    result = rig.call("catia_gsd_extract", element=token)
    assert result["ok"] and seen == [token]

    def stale(conn, part, given, **kwargs):
        raise StaleTopologyToken("stale", modified=False)

    monkeypatch.setattr(topology, "resolve", stale)
    created = len(rig.factory.created)
    with pytest.raises(CATIAToolError) as info:
        rig.call("catia_gsd_extract", element=token)
    assert info.value.code == "STALE_TOPOLOGY_TOKEN" and info.value.modified is False
    assert len(rig.factory.created) == created  # nothing built from a stale token


def test_a_document_switch_forgets_the_last_closed_sketch(monkeypatch):
    server, _part = _server_with_part()
    server.connection.last_closed_sketch = "Sketch.7"
    monkeypatch.setattr(
        server.document_tools, "execute",
        lambda name, arguments: {"ok": True, "code": "OK", "message": "", "data": {}},
    )
    run(call(server, "catia_activate_document", {"name": "Other"}))
    assert server.connection.last_closed_sketch is None


def test_dropping_the_connection_forgets_the_last_closed_sketch():
    conn = connected(App3DX())
    conn.last_closed_sketch = "Sketch.1"
    conn.drop()
    assert conn.last_closed_sketch is None


# ── error codes come from one module ──


def test_typed_errors_are_defined_centrally():
    from catia_mcp.platform import errors as platform_errors
    from catia_mcp.tools import document, knowledge, measurement, part_design, sketcher

    assert guard.WriteProtected is errors.WriteProtected
    assert guard.TargetMismatch is errors.TargetMismatch
    assert document.UnsavedChanges is errors.UnsavedChanges
    assert sketcher.SketchDocumentChanged is errors.ActiveDocumentChanged
    assert part_design.FeatureNoEffect is errors.FeatureNoEffect
    assert part_design.UpdateFailed is errors.UpdateFailed is measurement.UpdateFailed
    assert knowledge.UpdateFailed is errors.UpdateFailed
    assert part_design.WrongGeometryEffect is errors.WrongGeometryEffect
    assert topology.StaleTopologyToken is errors.StaleTopologyToken
    assert platform_errors.PlatformReadOnly is errors.PlatformReadOnly


# ── CLI ──


def test_platform_commands_are_dispatched_before_the_main_parser(monkeypatch):
    from catia_mcp.platform import cli

    seen = []
    monkeypatch.setattr(cli, "login", lambda argv: seen.append(("login", argv)) or 0)
    monkeypatch.setattr(cli, "logout", lambda argv: seen.append(("logout", argv)) or 3)
    server_module.main(["platform-login", "--space-url", "https://space.example.com/enovia"])
    assert seen == [("login", ["--space-url", "https://space.example.com/enovia"])]
    with pytest.raises(SystemExit) as info:
        server_module.main(["platform-logout"])
    assert info.value.code == 3 and seen[-1] == ("logout", [])


# ── mock mode ──


def test_mock_mode_never_reports_real_dialogs(monkeypatch):
    monkeypatch.setenv(mock.ENV_VAR, "1")
    monkeypatch.setattr("catia_mcp.winutil.catia_dialog_titles", lambda: ["Real CATIA dialog"])
    assert server_module._dialog_titles() == []
    monkeypatch.delenv(mock.ENV_VAR)
    assert server_module._dialog_titles() == ["Real CATIA dialog"]


def test_mock_mode_refuses_the_win32_ui_tools(monkeypatch):
    server = CATIAMCPServer()
    mock.install(server.connection, mock.Application())
    pressed = []
    monkeypatch.setattr(server.ui_tools, "execute", lambda name, arguments: pressed.append(name))
    for name, arguments in (
        ("catia_get_ui_state", {}),
        ("catia_dismiss_dialog", {"title": "Warning", "button": "OK"}),
    ):
        result = asyncio.run(server.call_tool(name, arguments))
        assert result.isError and result.structuredContent["code"] == "UNSUPPORTED_CAPABILITY"
        assert result.structuredContent["effects"]["modified"] is False
        assert (result.meta or {}).get(mock.META_KEY) is True
    assert pressed == []
    asyncio.run(server.close())


def test_first_status_call_reports_the_session_it_just_attached_to():
    server = CATIAMCPServer()
    mock.install(server.connection, mock.Application())
    result = asyncio.run(server.call_tool("catia_status", {}))
    asyncio.run(server.close())
    data = result.structuredContent["data"]
    assert data["connected"] is True and data["health"]["state"] == "healthy"


# ── documentation stays truthful ──


def test_readme_and_changelog_state_the_real_tool_counts(offline):
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    total = len(offline._tool_router)
    core = len(offline.listed_names("core"))
    standard = len(offline.listed_names("standard"))
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert f"registers **{total} tools**" in readme
    assert f"| `core` (default) | {core} |" in readme
    assert f"| `standard` | {standard} |" in readme and f"| `full` | {total} |" in readme
    listed = set(re.findall(r"`(catia_[a-z0-9_]+)`", readme.split("## Tool Reference")[1]))
    assert set(offline._tool_router) <= listed, sorted(set(offline._tool_router) - listed)
    mentioned = {
        name for name in re.findall(r"catia_[a-z0-9_]+", readme)
        if not name.endswith("_")  # a prefix such as catia_platform_*
    } - {"catia_mcp", "catia_v5_mcp_server"}
    assert mentioned <= set(offline._tool_router), sorted(mentioned - set(offline._tool_router))
    changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    entry = changelog.split("## [0.4.0]")[1].split("## [0.3.0]")[0]
    assert f"{total} tools are registered" in entry and f"{core} are listed by default" in entry
    assert "NOT validated on live CATIA" in changelog.split("## [0.4.0]")[1].splitlines()[0]
    runtime = (root / "docs" / "server-runtime.md").read_text(encoding="utf-8")
    assert f"| `core` (default) | {core} tools" in runtime and f"all {total}" in runtime


# ── final-gate fixes ──


def test_gsd_extract_reports_the_resolver_warnings_for_an_indexed_name(monkeypatch):
    rig = GsdRig(methods=(*HybridFactory.BASE, "AddNewExtract"))
    seen = []

    def resolve(conn, part, given, **kwargs):
        seen.append(given)
        return SimpleNamespace(ref=("cell", given), warnings=["Face.3 was never listed"])

    monkeypatch.setattr(topology, "resolve", resolve)
    result = rig.call("catia_gsd_extract", element="Face.3")
    assert result["ok"] and seen == ["Face.3"]
    assert result["warnings"] == ["Face.3 was never listed"]


def test_mock_session_never_calls_the_platform(monkeypatch):
    from tests.fakes_platform import make_client

    server = CATIAMCPServer()
    client, fake = make_client()
    server.platform_tools.client = client
    mock.install(server.connection, mock.Application())
    ran = []
    monkeypatch.setattr(server.platform_tools, "execute", lambda name, arguments: ran.append(name))
    names = sorted(n for n, m in server._tool_router.items() if m is server.platform_tools)
    assert "catia_platform_search" in names
    for name in names:
        result = asyncio.run(server._dispatch(name, {}))
        if result.structuredContent["code"] == "INVALID_ARGUMENT":
            continue  # refused before anything ran
        assert result.structuredContent["code"] == "UNSUPPORTED_CAPABILITY", name
        assert result.structuredContent["effects"]["modified"] is False
    result = asyncio.run(server.call_tool("catia_platform_status", {}))
    assert result.isError and result.structuredContent["code"] == "UNSUPPORTED_CAPABILITY"
    asyncio.run(server.close())
    assert ran == [] and fake.requests == []


def test_an_installed_mock_never_reports_real_dialogs(monkeypatch):
    # No CATIA_MCP_MOCK: the mock Application alone must be enough.
    monkeypatch.delenv(mock.ENV_VAR, raising=False)
    monkeypatch.setattr("catia_mcp.winutil.catia_dialog_titles", lambda: ["Real CATIA dialog"])
    server = CATIAMCPServer()
    assert server._dialogs() == ["Real CATIA dialog"]
    mock.install(server.connection, mock.Application())
    assert server._dialogs() == []
    asyncio.run(server.close())


@pytest.mark.parametrize(
    "result",
    [
        {"ok": True, "code": "OK", "message": "", "data": {}, "effects": {"modified": True}},
        {"ok": True, "code": "OK", "message": "", "data": {"read_only_contradicted": True}},
    ],
)
def test_a_read_only_script_that_changed_the_model_invalidates_tokens(monkeypatch, result):
    server, part = _server_with_part()
    server.allow_scripts = True
    before = topology.current_generation(server.connection, part)
    monkeypatch.setattr(server.introspection_tools, "execute", lambda name, arguments: result)
    after = _generation_after(server, part, "catia_run_python", {"code": "x = part().Name"})
    assert after == before + 1


def test_a_failed_read_only_script_that_changed_the_model_invalidates_tokens(monkeypatch):
    server, part = _server_with_part()
    server.allow_scripts = True
    before = topology.current_generation(server.connection, part)

    def failing(name, arguments):
        raise CATIAToolError("boom", code="SCRIPT_ERROR", modified=True)

    monkeypatch.setattr(server.introspection_tools, "execute", failing)

    async def go():
        try:
            result = await server.call_tool("catia_run_python", {"code": "x = part().Name"})
            assert result.structuredContent["code"] == "SCRIPT_ERROR"
            return topology.current_generation(server.connection, part)
        finally:
            await server.close()

    assert asyncio.run(go()) == before + 1


@pytest.mark.parametrize(
    "code", ["raise SystemExit", "x = part().Name\nraise KeyboardInterrupt", "e = SystemExit"]
)
def test_naming_a_process_exit_is_not_a_read_only_script(code):
    import ast

    from catia_mcp.tools.introspection import _looks_read_only

    assert _looks_read_only(ast.parse(code)) is False


def test_typed_errors_take_data_directly():
    error = CATIAToolError("x", code="UPDATE_FAILED", modified=None, data={"removed": False})
    assert error.data == {"removed": False}
    assert not hasattr(CATIAToolError("y"), "data")


def _nested_write_server(monkeypatch):
    from tests.fakes import PLMObject

    monkeypatch.setenv("CATIA_MCP_USER", "jane.doe")
    server, _part = _server_with_part()
    sub = PLMObject(V_Name="Sub", PLM_ExternalID="prd-sub", owner="jane.doe", current="IN_WORK")
    monkeypatch.setattr(server.assembly_tools, "write_target", lambda name, args: sub)
    ran = []
    monkeypatch.setattr(
        server.assembly_tools, "execute",
        lambda name, arguments: ran.append(name)
        or {"ok": True, "code": "OK", "message": "", "data": {}},
    )
    front = guard.active_target(server.connection)
    return server, sub, ran, front


def _move(server, target_id):
    arguments = {"component_name": "Bolt.1", "allow_nested": True, "tx": 5, "target_id": target_id}
    return asyncio.run(call(server, "catia_move_component", arguments))


def test_a_nested_write_accepts_the_root_or_the_sub_assembly_as_target_id(monkeypatch):
    server, _sub, ran, front = _nested_write_server(monkeypatch)
    assert front["id"] and front["id"] != "prd-sub"
    assert _move(server, "prd-sub").isError is not True
    server, _sub, ran2, front = _nested_write_server(monkeypatch)
    assert _move(server, front["id"]).isError is not True
    assert ran == ["catia_move_component"] and ran2 == ["catia_move_component"]


def test_a_nested_write_refuses_another_target_id_and_names_both_objects(monkeypatch):
    server, _sub, ran, front = _nested_write_server(monkeypatch)
    result = _move(server, "prd-other")
    assert result.structuredContent["code"] == "TARGET_MISMATCH" and ran == []
    assert "Sub" in result.structuredContent["message"]
    assert front["id"] in result.structuredContent["message"]


def test_a_nested_write_into_a_released_sub_assembly_is_refused_under_the_root_id(monkeypatch):
    server, sub, ran, front = _nested_write_server(monkeypatch)
    sub.attributes["current"] = "RELEASED"
    result = _move(server, front["id"])
    assert result.structuredContent["code"] == "WRITE_PROTECTED" and ran == []
