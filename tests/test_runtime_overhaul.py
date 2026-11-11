"""0.4.0 runtime: owned COM queue, session health, non-COM dispatch,
structured results, strict schemas, toolsets, catia_find_tools and
catia_batch. Offline: no CATIA, COM doubles only."""

import asyncio
import json
import logging
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from mcp.types import CallToolRequest, CallToolRequestParams, ImageContent, TextContent

import catia_mcp.server as server_module
from catia_mcp import guard, health
from catia_mcp.com_thread import CANCELLED, DONE, ComWorker
from catia_mcp.connection import CATIAConnection
from catia_mcp.errors import (
    CallCancelled,
    CATIAToolError,
    InvalidArgument,
    ModalDialogBlocked,
    NoActiveDocument,
    PlatformAuthRequired,
    PlatformForbidden,
    PlatformHTTPError,
    PlatformNotConfigured,
    PlatformTimeout,
    SessionStateUnknown,
    StaleHandle,
    StaleTopologyToken,
    UpdateFailed,
    WrongGeometryEffect,
)
from catia_mcp.results import operation_result
from catia_mcp.server import CATIAMCPServer


def run(coro):
    return asyncio.run(coro)


class ComError(Exception):
    """Shape of pywintypes.com_error: the HRESULT is args[0]."""


_STRICT = {"type": "object", "properties": {}, "additionalProperties": False}
_RO = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
_RW = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False}


class HttpTools:
    """A module that never touches COM (like the platform REST client)."""

    uses_com = False
    CORE = ("catia_fake_http_read",)

    def __init__(self, connection):
        self.threads: list[str] = []

    def get_tool_definitions(self):
        return [
            {"name": "catia_fake_http_read", "description": "Read over HTTP.",
             "inputSchema": dict(_STRICT), "annotations": dict(_RO)},
            {"name": "catia_fake_http_write", "description": "Write over HTTP.",
             "inputSchema": dict(_STRICT), "annotations": dict(_RW)},
        ]

    def execute(self, tool_name, arguments):
        self.threads.append(threading.current_thread().name)
        if tool_name == "catia_fake_http_write":
            raise PlatformForbidden("not allowed")
        return operation_result(tool=tool_name, ok=True, code="OK", message="pong",
                                data={"n": 1}, modified=False)


class ComTools:
    """A COM module declaring its own registration sets."""

    CORE = ("catia_fake_read",)
    STANDARD = ("catia_fake_write",)
    NO_AUTO_CONNECT = ("catia_fake_offline",)
    DOCUMENT_SWITCH = ("catia_fake_switch",)
    GUARD_EXEMPT = ("catia_fake_switch", "catia_fake_offline")
    HEALTH_EXEMPT = ("catia_fake_offline",)

    def __init__(self, connection):
        self.calls: list[tuple[str, dict]] = []
        self.threads: list[str] = []
        self.behaviour: dict[str, object] = {}

    def get_tool_definitions(self):
        number = {"type": "object", "properties": {"size": {"type": "number"}},
                  "additionalProperties": False}
        return [
            {"name": "catia_fake_read", "description": "Read the fake model state.",
             "inputSchema": dict(_STRICT), "annotations": dict(_RO)},
            {"name": "catia_fake_write", "description": "Write a fake feature of a size.",
             "inputSchema": number, "annotations": dict(_RW)},
            {"name": "catia_fake_switch", "description": "Switch the fake document.",
             "inputSchema": dict(_STRICT), "annotations": dict(_RW)},
            {"name": "catia_fake_offline", "description": "Works without CATIA.",
             "inputSchema": dict(_STRICT), "annotations": dict(_RW)},
            {"name": "catia_fake_legacy", "description": "Legacy tool without annotations.",
             "inputSchema": {"type": "object", "properties": {"x": {"type": "integer"}}}},
        ]

    def execute(self, tool_name, arguments):
        self.calls.append((tool_name, dict(arguments)))
        self.threads.append(threading.current_thread().name)
        action = self.behaviour.get(tool_name)
        if callable(action):
            return action(arguments)
        if isinstance(action, BaseException):
            raise action
        if tool_name in self.behaviour:
            return action
        return f"{tool_name} done"


@pytest.fixture
def rig(monkeypatch):
    """A server with the fake modules appended to the registry, CATIA
    'attached' and auto-connect neutralised."""
    monkeypatch.setattr(
        server_module, "TOOL_MODULES",
        [*server_module.TOOL_MODULES, ("fake_tools", ComTools), ("fake_http_tools", HttpTools)],
    )
    monkeypatch.setattr(server_module, "_dialog_titles", list)
    server = CATIAMCPServer(allow_scripts=True)
    server.connection.app = SimpleNamespace(Caption="CATIA")
    server.connection.platform = "v5"
    monkeypatch.setattr(server.connection, "ensure_connected", lambda: None)
    return server


def blocking(started: threading.Event, release: threading.Event, result="released"):
    def action(arguments):
        started.set()
        assert release.wait(10)
        return result

    return action


def timing(result) -> dict:
    return next(d for d in result.structuredContent["diagnostics"] if d.get("kind") == "timing")


# ── 1. the COM work queue ──


def test_com_worker_cancels_only_calls_that_have_not_started():
    worker = ComWorker(name="catia-sta")
    started, release = threading.Event(), threading.Event()
    ran = []
    first = worker.submit(lambda: (started.set(), release.wait(5), ran.append("first"))[-1])
    second = worker.submit(lambda: ran.append("second"))
    assert started.wait(3)
    assert first.state == "executing" and second.state == "queued"
    assert worker.depth == 1
    assert first.cancel() is False  # executing: cannot be stopped
    assert second.cancel() is True and second.state == CANCELLED
    assert second.started.result(1) is False
    release.set()
    first.done.result(3)
    third = worker.submit(lambda: ran.append("third") or threading.current_thread().name)
    assert third.done.result(3) == "catia-sta_0"
    assert ran == ["first", "third"] and first.state == DONE
    worker.shutdown()
    with pytest.raises(RuntimeError):
        worker.submit(lambda: None)


def test_com_worker_runs_the_initializer_once_on_its_thread_and_survives_exceptions():
    seen = []
    worker = ComWorker(initializer=lambda: seen.append(threading.current_thread().name))

    def boom():
        raise ValueError("bad")

    failed = worker.submit(boom)
    with pytest.raises(ValueError):
        failed.done.result(3)
    assert worker.submit(lambda: 7).done.result(3) == 7
    assert seen == ["catia-sta_0"]
    worker.shutdown()


def test_queued_call_is_cancelled_on_queue_timeout_and_never_runs(rig):
    started, release = threading.Event(), threading.Event()

    async def body():
        rig.queue_timeout = 0.15
        rig.busy_grace = 60
        rig.fake_tools.behaviour["catia_fake_read"] = blocking(started, release)
        first = asyncio.create_task(rig.call_tool("catia_fake_read", {}))
        try:
            assert await asyncio.to_thread(started.wait, 3)
            second = await rig.call_tool("catia_fake_write", {"size": 1})
            content = second.structuredContent
            assert second.isError and content["code"] == "CALL_CANCELLED_NOT_STARTED"
            assert content["effects"]["modified"] is False
            assert content["data"]["call_state"] == "queued"
            assert content["data"]["busy_tool"] == "catia_fake_read"
            assert "never started" in content["message"]
            assert timing(second)["queued_ms"] >= 100
            release.set()
            assert not (await first).isError
            # The worker is free again, and the cancelled write still never ran.
            assert not (await rig.call_tool("catia_fake_read", {})).isError
            assert [name for name, _ in rig.fake_tools.calls] == ["catia_fake_read"] * 2
            assert rig.health.state == health.HEALTHY
        finally:
            release.set()
            await rig.close()

    run(body())


def test_client_cancel_of_a_queued_call_means_it_never_runs(rig):
    started, release = threading.Event(), threading.Event()

    async def body():
        rig.fake_tools.behaviour["catia_fake_read"] = blocking(started, release)
        first = asyncio.create_task(rig.call_tool("catia_fake_read", {}))
        try:
            assert await asyncio.to_thread(started.wait, 3)
            second = asyncio.create_task(rig.call_tool("catia_fake_write", {"size": 2}))
            await asyncio.sleep(0.05)
            second.cancel()
            with pytest.raises(asyncio.CancelledError):
                await second
            release.set()
            await first
            await rig.call_tool("catia_fake_read", {})
            assert "catia_fake_write" not in [name for name, _ in rig.fake_tools.calls]
        finally:
            release.set()
            await rig.close()

    run(body())


def test_timeout_clock_starts_when_the_call_starts_executing(rig):
    async def body():
        rig.call_timeout = 0.6
        rig.fake_tools.behaviour["catia_fake_read"] = lambda a: time.sleep(0.4) or "slow"
        try:
            # Queued behind 0.4 s of work, the second call would exceed 0.6 s
            # if its clock started at enqueue. It gets its full budget.
            first, second = await asyncio.gather(
                rig.call_tool("catia_fake_read", {}), rig.call_tool("catia_fake_read", {})
            )
            assert not first.isError and not second.isError
            assert timing(second)["queued_ms"] >= 300
            assert timing(second)["elapsed_ms"] >= 300
        finally:
            await rig.close()

    run(body())


def test_close_cancels_queued_calls(rig):
    started, release = threading.Event(), threading.Event()

    async def body():
        rig.fake_tools.behaviour["catia_fake_read"] = blocking(started, release)
        first = asyncio.create_task(rig.call_tool("catia_fake_read", {}))
        assert await asyncio.to_thread(started.wait, 3)
        queued = rig._com.submit(lambda: pytest.fail("ran after shutdown"), "late")
        release.set()
        await first
        cancelled_before = queued.state
        await rig.close()
        await rig.close()  # idempotent
        assert cancelled_before in ("queued", CANCELLED, DONE)

    run(body())
    # A call queued when close() starts is cancelled rather than run.
    worker = ComWorker()
    gate = threading.Event()
    worker.submit(gate.wait)
    late = worker.submit(lambda: pytest.fail("ran after shutdown"))
    worker.shutdown(wait=False)
    gate.set()
    assert late.state == CANCELLED


# ── 2. session health ──


def test_session_health_state_machine():
    clock = [0.0]
    state = health.SessionHealth(clock=lambda: clock[0])
    assert state.state == health.DISCONNECTED and state.allows_mutation
    state.connection_changed(True)
    assert state.state == health.HEALTHY
    # A slow read without a dialog does not latch.
    assert state.call_timed_out("catia_list_features", "op0", mutating=False) == health.HEALTHY
    assert state.call_timed_out("catia_pad", "op1", mutating=True) == health.UNKNOWN
    error = state.rejection("catia_pocket")
    assert isinstance(error, SessionStateUnknown) and error.modified is False
    assert "still running" in str(error)
    assert state.snapshot()["mutations_allowed"] is False
    # A read "succeeding" is only reported by the worker after the stuck call
    # returned; until then the latch holds and the stuck call's end is noted.
    clock[0] = 12.0
    state.call_finished("op1", True, "OK")
    assert state.state == health.UNKNOWN and state.call_running is False
    assert state.snapshot()["last_outcome"] == {
        "tool": "catia_pad", "operation_id": "op1", "ok": True, "code": "OK",
        "finished_after_s": 12.0,
    }
    assert state.read_succeeded("catia_status", connected=True) is True
    assert state.state == health.HEALTHY and state.rejection("catia_pocket") is None

    # With a dialog: blocked, and a read does not clear it while the dialog shows.
    assert state.call_timed_out("catia_pad", "op2", True, ["Update Error"]) == health.BLOCKED
    blocked = state.rejection("catia_pad")
    assert isinstance(blocked, ModalDialogBlocked) and "Update Error" in str(blocked)
    assert state.read_succeeded("catia_status", True, ["Update Error"]) is False
    assert state.state == health.BLOCKED
    state.call_finished("op2", False, "COM_ERROR")
    assert state.state == health.UNKNOWN  # the mutation's outcome was never seen
    # A read-only call blocked by a dialog clears itself when it returns.
    state.reset()
    assert state.call_timed_out("catia_status", "op3", False, ["Licence"]) == health.BLOCKED
    state.call_finished("op3", True, "OK")
    assert state.state == health.HEALTHY
    # A voluntary detach keeps the latch (the same CATIA is still there);
    # reattaching does not clear it either.
    state.call_timed_out("catia_pad", "op4", True)
    state.connection_changed(False)
    assert state.state == health.UNKNOWN and state.rejection("catia_pad") is not None
    state.connection_changed(True)
    assert state.state == health.UNKNOWN
    # Losing CATIA ends an unknown session.
    state.connection_changed(False, lost=True)
    assert state.state == health.DISCONNECTED and state.allows_mutation
    assert state.read_succeeded("catia_status", True) is False
    # The same for a blocked session.
    state.connection_changed(True)
    state.call_timed_out("catia_pad", "op5", True, ["Update Error"])
    state.connection_changed(False)
    assert state.state == health.BLOCKED and state.dialogs == ["Update Error"]
    state.connection_changed(False, lost=True)
    assert state.state == health.DISCONNECTED


def test_a_step_of_the_latching_batch_cannot_restore_health():
    state = health.SessionHealth()
    state.connection_changed(True)
    state.call_timed_out("catia_batch", "op", True)
    # A read that is a step of the batch that timed out proves nothing.
    assert state.read_succeeded("catia_fake_read", True, [], group_id="op") is False
    assert state.state == health.UNKNOWN and state.operation_id == "op"
    # A step of another batch, or a direct read, still restores.
    state.call_finished("op", True, "OK")
    assert state.snapshot()["last_outcome"]["operation_id"] == "op"
    assert state.read_succeeded("catia_fake_read", True, [], group_id="op") is False
    assert state.read_succeeded("catia_fake_read", True, [], group_id="other") is True
    # A latch caused by one step (interrupted write) is not cleared by a
    # later read step of the same batch.
    assert state.call_interrupted("catia_pad", "batch.1") == health.UNKNOWN
    assert state.call_running is False
    assert state.read_succeeded("catia_fake_read", True, [], group_id="batch") is False
    assert state.read_succeeded("catia_fake_read", True, []) is True
    assert state.call_interrupted("catia_pad", "op9", ["Update Error"]) == health.BLOCKED


def test_timed_out_mutation_latches_unknown_until_a_read_succeeds(rig):
    started, release = threading.Event(), threading.Event()

    async def body():
        rig.call_timeout = 0.15
        rig.busy_grace = 60
        rig.fake_tools.behaviour["catia_fake_write"] = blocking(started, release)
        try:
            assert rig.status()["status"] in (health.HEALTHY, health.DISCONNECTED)
            stuck = await rig.call_tool("catia_fake_write", {"size": 5})
            content = stuck.structuredContent
            assert content["code"] == "CATIA_TIMEOUT" and content["effects"]["modified"] is None
            assert content["data"]["call_state"] == "executing"
            assert content["data"]["session_health"]["state"] == health.UNKNOWN
            assert any("catia_status" in action for action in content["recovery"]["next_actions"])
            assert rig.status()["status"] == health.UNKNOWN
            assert rig.status()["health"]["call_running"] is True

            # Mutations are refused before anything is queued.
            refused = await rig.call_tool("catia_fake_write", {"size": 6})
            refusal = refused.structuredContent
            assert refusal["code"] == "SESSION_STATE_UNKNOWN"
            assert refusal["effects"]["modified"] is False
            assert refusal["data"]["failure_stage"] == "health"
            assert any("catia_get_ui_state" in a for a in refusal["recovery"]["next_actions"])
            # Health-exempt tools (view, dialog handling) are not refused.
            rig.call_timeout = 5
            release.set()
            assert not (await rig.call_tool("catia_fake_offline", {})).isError
            assert rig.health.state == health.UNKNOWN  # an exempt tool proves nothing
            assert rig.status()["health"]["last_outcome"]["code"] == "OK"
            assert rig.status()["health"]["call_running"] is False
            still = await rig.call_tool("catia_fake_write", {"size": 7})
            assert still.structuredContent["code"] == "SESSION_STATE_UNKNOWN"

            # A successful read after the stuck call returned restores health.
            read = await rig.call_tool("catia_fake_read", {})
            assert not read.isError and rig.status()["status"] == health.HEALTHY
            assert any(
                d.get("kind") == "session_health" and d.get("restored")
                for d in read.structuredContent["diagnostics"]
            )
            assert not (await rig.call_tool("catia_fake_write", {"size": 8})).isError
            sizes = [args.get("size") for name, args in rig.fake_tools.calls
                     if name == "catia_fake_write"]
            assert sizes == [5, 8]  # the refused writes never ran
        finally:
            release.set()
            await rig.close()

    run(body())


def test_write_queued_behind_a_timed_out_write_is_refused_when_its_turn_comes(rig):
    started, release = threading.Event(), threading.Event()

    async def body():
        rig.call_timeout = 0.15
        rig.busy_grace = 60
        rig.queue_timeout = 30
        rig.fake_tools.behaviour["catia_fake_write"] = blocking(started, release)
        try:
            first = asyncio.create_task(rig.call_tool("catia_fake_write", {"size": 1}))
            assert await asyncio.to_thread(started.wait, 3)
            second = asyncio.create_task(rig.call_tool("catia_fake_write", {"size": 2}))
            assert (await first).structuredContent["code"] == "CATIA_TIMEOUT"
            rig.call_timeout = 5
            release.set()
            result = await second
            assert result.structuredContent["code"] == "SESSION_STATE_UNKNOWN"
            assert result.structuredContent["effects"]["modified"] is False
            assert [a.get("size") for _, a in rig.fake_tools.calls] == [1]
        finally:
            release.set()
            await rig.close()

    run(body())


def test_dialog_during_timeout_blocks_and_failed_read_does_not_restore(rig, monkeypatch):
    started, release = threading.Event(), threading.Event()
    dialogs = ["Update Diagnosis"]

    async def body():
        monkeypatch.setattr(server_module, "_dialog_titles", lambda: list(dialogs))
        rig.call_timeout = 0.15
        rig.busy_grace = 60
        rig.fake_tools.behaviour["catia_fake_write"] = blocking(started, release)
        try:
            stuck = await rig.call_tool("catia_fake_write", {"size": 1})
            assert stuck.structuredContent["data"]["dialogs"] == dialogs
            assert "Update Diagnosis" in stuck.structuredContent["message"]
            assert rig.status()["status"] == health.BLOCKED
            refused = await rig.call_tool("catia_fake_write", {"size": 2})
            assert refused.structuredContent["code"] == "MODAL_DIALOG_BLOCKED"
            rig.call_timeout = 5
            release.set()
            # A read that fails re-establishes nothing.
            rig.fake_tools.behaviour["catia_fake_read"] = RuntimeError("still broken")
            assert (await rig.call_tool("catia_fake_read", {})).isError
            assert rig.health.state == health.UNKNOWN
            # A read that succeeds while the dialog is still up: blocked.
            rig.fake_tools.behaviour.pop("catia_fake_read")
            await rig.call_tool("catia_fake_read", {})
            assert rig.health.state == health.BLOCKED
            dialogs.clear()
            await rig.call_tool("catia_fake_read", {})
            assert rig.health.state == health.HEALTHY
        finally:
            release.set()
            await rig.close()

    run(body())


def test_timed_out_read_does_not_latch_and_claims_no_modification(rig):
    started, release = threading.Event(), threading.Event()

    async def body():
        rig.call_timeout = 0.1
        rig.fake_tools.behaviour["catia_fake_read"] = blocking(started, release)
        try:
            slow = await rig.call_tool("catia_fake_read", {})
            assert slow.structuredContent["code"] == "CATIA_TIMEOUT"
            assert slow.structuredContent["effects"]["modified"] is False
            assert rig.health.allows_mutation
        finally:
            release.set()
            await rig.close()

    run(body())


def test_lost_catia_reports_disconnected_health(rig):
    async def body():
        rig.fake_tools.behaviour["catia_fake_read"] = ComError(-2147023174, "unavailable")
        try:
            assert rig.status()["status"] == health.DISCONNECTED  # nothing ran yet
            await rig.call_tool("catia_fake_offline", {})
            assert rig.status()["status"] == health.HEALTHY
            lost = await rig.call_tool("catia_fake_read", {})
            assert lost.structuredContent["code"] == "CATIA_NOT_RUNNING"
            assert rig.status()["status"] == health.DISCONNECTED
            assert rig.status()["catia"]["connected"] is False
        finally:
            await rig.close()

    run(body())


def test_contract_error_codes_exist_as_typed_errors():
    expected = {
        CallCancelled: "CALL_CANCELLED_NOT_STARTED",
        StaleHandle: "STALE_HANDLE",
        StaleTopologyToken: "STALE_TOPOLOGY_TOKEN",
        UpdateFailed: "UPDATE_FAILED",
        WrongGeometryEffect: "WRONG_GEOMETRY_EFFECT",
        SessionStateUnknown: "SESSION_STATE_UNKNOWN",
        ModalDialogBlocked: "MODAL_DIALOG_BLOCKED",
        PlatformNotConfigured: "PLATFORM_NOT_CONFIGURED",
        PlatformAuthRequired: "PLATFORM_AUTH_REQUIRED",
        PlatformForbidden: "PLATFORM_FORBIDDEN",
        PlatformHTTPError: "PLATFORM_HTTP_ERROR",
        PlatformTimeout: "PLATFORM_TIMEOUT",
    }
    for cls, code in expected.items():
        error = cls("x")
        assert isinstance(error, CATIAToolError) and error.code == code
    # Detected before any change: modified=False. After the fact: unknown.
    assert StaleHandle("x").modified is False and PlatformForbidden("x").modified is False
    assert UpdateFailed("x").modified is None and WrongGeometryEffect("x").modified is None
    assert PlatformTimeout("x").modified is None
    assert UpdateFailed("x", modified=True).modified is True


# ── 3. non-COM dispatch ──


def test_non_com_tool_answers_while_catia_is_busy_and_never_on_the_sta_thread(rig, monkeypatch):
    started, release = threading.Event(), threading.Event()

    async def body():
        rig.busy_grace = 0.0
        monkeypatch.setattr(
            rig.connection, "ensure_connected", lambda: pytest.fail("non-COM tool connected")
        )
        monkeypatch.setattr(
            guard, "active_target", lambda *a, **k: pytest.fail("non-COM tool was guarded")
        )
        rig.fake_tools.behaviour["catia_fake_offline"] = blocking(started, release)
        stuck = asyncio.create_task(rig.call_tool("catia_fake_offline", {}))
        try:
            assert await asyncio.to_thread(started.wait, 3)
            await asyncio.sleep(0.02)
            assert rig._busy is not None and rig._busy[0] == "catia_fake_offline"
            # A COM tool fails fast...
            busy = await rig.call_tool("catia_fake_read", {})
            assert busy.structuredContent["code"] == "CATIA_BUSY"
            # ...while the non-COM tools answer, off the CATIA thread.
            pong = await rig.call_tool("catia_fake_http_read", {})
            assert not pong.isError and pong.structuredContent["data"] == {"n": 1}
            found = await rig.call_tool("catia_find_tools", {"query": "fake http"})
            assert not found.isError
            assert rig._busy[0] == "catia_fake_offline"  # the busy slot was not touched
            assert rig.fake_http_tools.threads
            assert all(name.startswith("catia-http") for name in rig.fake_http_tools.threads)
            # A non-COM write is neither guarded nor health-gated; its typed
            # failure keeps its code.
            rig.health.call_timed_out("catia_pad", "op", True)
            denied = await rig.call_tool("catia_fake_http_write", {})
            assert denied.structuredContent["code"] == "PLATFORM_FORBIDDEN"
            assert "target_id" not in rig._schemas["catia_fake_http_write"]["properties"]
        finally:
            release.set()
            await stuck
            await rig.close()
        assert all(name.startswith("catia-sta") for name in rig.fake_tools.threads)

    run(body())


def test_non_com_tools_answer_while_catia_is_not_running(monkeypatch):
    monkeypatch.setattr(
        server_module, "TOOL_MODULES",
        [*server_module.TOOL_MODULES, ("fake_http_tools", HttpTools)],
    )

    async def body():
        server = CATIAMCPServer()
        try:
            assert not (await server.call_tool("catia_fake_http_read", {})).isError
            assert not (await server.call_tool("catia_find_tools", {})).isError
            assert server.connection.app is None and not server._com.started
        finally:
            await server.close()

    run(body())


# ── 4. structured results everywhere ──


def test_string_json_none_and_content_results_all_carry_an_envelope(rig, caplog):
    async def body():
        tools = rig.fake_tools
        try:
            with caplog.at_level(logging.INFO, logger="catia_mcp"):
                text = await rig.call_tool("catia_fake_read", {})
            content = text.structuredContent
            assert text.content[0].text == "catia_fake_read done"  # text kept verbatim
            assert content["ok"] is True and content["code"] == "OK"
            assert content["message"] == "catia_fake_read done" and content["data"] == {}
            assert content["effects"]["modified"] is False
            assert content["tool"] == "catia_fake_read"
            assert {"queued_ms", "elapsed_ms"} <= set(timing(text))
            # The id is minted when the call starts and logged with it.
            start = next(r for r in caplog.records if r.getMessage().startswith("Tool call "))
            assert content["operation_id"] in start.getMessage()

            write = await rig.call_tool("catia_fake_write", {"size": 3})
            assert write.structuredContent["effects"]["modified"] is True

            tools.behaviour["catia_fake_read"] = '{"bodies": ["PartBody"], "count": 1}'
            obj = await rig.call_tool("catia_fake_read", {})
            assert obj.structuredContent["data"] == {"bodies": ["PartBody"], "count": 1}
            assert json.loads(obj.content[0].text) == {"bodies": ["PartBody"], "count": 1}

            tools.behaviour["catia_fake_read"] = '[{"name": "Pad.1"}]'
            array = await rig.call_tool("catia_fake_read", {})
            assert array.structuredContent["data"] == {"items": [{"name": "Pad.1"}]}

            tools.behaviour["catia_fake_read"] = "{not json"
            assert (await rig.call_tool("catia_fake_read", {})).structuredContent["data"] == {}

            tools.behaviour["catia_fake_read"] = None
            nothing = await rig.call_tool("catia_fake_read", {})
            assert not nothing.isError and nothing.structuredContent["ok"] is True
            assert nothing.structuredContent["warnings"]
            assert json.loads(nothing.content[0].text) == nothing.structuredContent

            image = ImageContent(type="image", data="AAAA", mimeType="image/png")
            tools.behaviour["catia_fake_read"] = [image]
            picture = await rig.call_tool("catia_fake_read", {})
            assert picture.content == [image]
            assert picture.structuredContent["data"]["content_types"] == ["image"]

            from mcp.types import CallToolResult

            tools.behaviour["catia_fake_read"] = CallToolResult(
                content=[image, TextContent(type="text", text="saved to C:/x.png")]
            )
            own_content = await rig.call_tool("catia_fake_read", {})
            assert own_content.content[0] == image and not own_content.isError
            assert own_content.structuredContent["message"] == "saved to C:/x.png"
            assert own_content.structuredContent["data"]["content_types"] == ["image", "text"]

            tools.behaviour["catia_fake_read"] = {"plain": "dict"}
            plain = await rig.call_tool("catia_fake_read", {})
            assert plain.structuredContent["data"] == {"plain": "dict"}

            # A tool's own envelope keeps its fields; the server stamps the id
            # and timing, and the text is single-line JSON of the same object.
            tools.behaviour["catia_fake_read"] = lambda a: operation_result(
                tool="catia_fake_read", ok=False, code="FEATURE_NO_EFFECT", message="nothing",
                data={"volume_delta_mm3": 0.0}, modified=False, operation_id="tool-made",
                diagnostics=[{"kind": "update"}],
            )
            own = await rig.call_tool("catia_fake_read", {})
            assert own.isError and own.structuredContent["code"] == "FEATURE_NO_EFFECT"
            assert own.structuredContent["operation_id"] != "tool-made"
            assert own.structuredContent["diagnostics"][0] == {"kind": "update"}
            assert json.loads(own.content[0].text) == own.structuredContent
            assert "\n" not in own.content[0].text
        finally:
            await rig.close()

    run(body())


# ── 5. truthful schemas, classification, annotations ──


def test_unknown_arguments_are_rejected_naming_the_valid_ones(rig, monkeypatch):
    async def body():
        monkeypatch.setattr(
            rig.connection, "ensure_connected", lambda: pytest.fail("COM accessed")
        )
        try:
            typo = await rig.call_tool("catia_fake_write", {"sizee": 3})
            content = typo.structuredContent
            assert content["code"] == "INVALID_ARGUMENT" and content["effects"]["modified"] is False
            assert "'sizee'" in content["message"]
            for valid in ("size", "target_id", "allow_protected_write"):
                assert valid in content["message"]
            # A legacy schema without additionalProperties is strict too.
            legacy = await rig.call_tool("catia_fake_legacy", {"x": 1, "y": 2})
            assert legacy.structuredContent["code"] == "INVALID_ARGUMENT"
            assert "'y'" in legacy.structuredContent["message"]
            # Guard arguments are not accepted where they would be ignored.
            read = await rig.call_tool("catia_fake_read", {"target_id": "prd-1"})
            assert read.structuredContent["code"] == "INVALID_ARGUMENT"
            wrong_type = await rig.call_tool("catia_fake_write", {"size": "big"})
            assert wrong_type.structuredContent["code"] == "INVALID_ARGUMENT"
            assert wrong_type.structuredContent["message"].startswith("size:")
            unknown = await rig.call_tool("catia_fake_wirte", {})
            assert unknown.structuredContent["code"] == "UNKNOWN_TOOL"
            assert "catia_fake_write" in unknown.structuredContent["data"]["suggestions"]
            assert rig.fake_tools.calls == []
        finally:
            await rig.close()

    run(body())


def test_every_effective_schema_is_closed_and_listed_as_such(rig):
    for name, schema in rig._schemas.items():
        assert "additionalProperties" in schema, name
    rig.toolset = "full"
    listed = {tool.name: tool for tool in rig.list_tools()}
    assert listed["catia_fake_legacy"].inputSchema["additionalProperties"] is False
    assert "target_id" in listed["catia_fake_legacy"].inputSchema["properties"]
    assert rig.list_tools()[0] is rig.list_tools()[0]  # built once
    run(rig.close())


class _Widget:
    pass


@pytest.mark.parametrize(
    ("error", "tool", "code", "modified"),
    [
        (AttributeError("'_Widget' object has no attribute 'nmae'"), "catia_fake_write",
         "INTERNAL_ERROR", None),
        (AttributeError("module 'catia_mcp.measure' has no attribute 'x'"), "catia_fake_read",
         "INTERNAL_ERROR", False),
        (TypeError("unsupported operand type(s) for +: 'int' and 'str'"), "catia_fake_write",
         "INTERNAL_ERROR", None),
        (AttributeError("<unknown>.AddNewPad"), "catia_fake_write", "UNSUPPORTED_CAPABILITY", None),
        (AttributeError("'CDispatch' object has no attribute 'AddNewPad'"), "catia_fake_write",
         "UNSUPPORTED_CAPABILITY", None),
        # A ValueError from a tool that may already have changed the model
        # must not claim the model is untouched.
        (ValueError("bad radius"), "catia_fake_write", "INVALID_ARGUMENT", None),
        (ValueError("bad radius"), "catia_fake_read", "INVALID_ARGUMENT", False),
        (RuntimeError("Exception occurred."), "catia_fake_read", "COM_ERROR", False),
        (InvalidArgument("typed"), "catia_fake_write", "INVALID_ARGUMENT", False),
    ],
)
def test_exception_classification_and_modified_claims(rig, error, tool, code, modified):
    async def body():
        rig.fake_tools.behaviour[tool] = error
        try:
            result = await rig.call_tool(tool, {})
            assert result.structuredContent["code"] == code
            assert result.structuredContent["effects"]["modified"] is modified
        finally:
            await rig.close()

    run(body())


def test_annotations_that_used_to_lie_are_fixed():
    server = CATIAMCPServer()
    fit = server._annotations["catia_fit_all"]
    assert fit["readOnlyHint"] is False and fit["destructiveHint"] is False
    assert "catia_fit_all" not in server._guarded  # still exempt from the guard
    assert not server._mutates("catia_fit_all", {})
    dims = server._annotations["catia_drawing_list_dimensions"]
    if "catia_drawing_list_dimensions" in server._guarded:
        # Unless its module made it a true read, the refreshing list is a write.
        assert dims["readOnlyHint"] is False
        assert server._mutates("catia_drawing_list_dimensions", {})
        assert not server._mutates("catia_drawing_list_dimensions", {"refresh": False})
    run(server.close())


# ── 6. per-call overhead ──


def test_liveness_is_probed_once_per_call_scope():
    conn = CATIAConnection()
    reads = []

    class App:
        @property
        def Caption(self):
            reads.append(1)
            return "CATIA"

    conn.app = App()
    with conn.call_scope():
        for _ in range(5):
            conn.ensure_connected()
        assert conn.is_connected
        with conn.call_scope():
            assert conn.is_connected
    assert len(reads) == 1 and conn.liveness_probes == 1
    # Outside a call every question is a real probe (unchanged behaviour).
    assert conn.is_connected and conn.is_connected
    assert len(reads) == 3
    # recheck() ignores the per-call cache and detects a dead CATIA.

    class Dead:
        @property
        def Caption(self):
            raise ComError(-2147023174, "unavailable")

    with conn.call_scope():
        assert conn.is_connected
        conn.app = Dead()
        assert conn.is_connected  # cached for this call
        assert conn.recheck() is False
        assert conn.app is None and not conn.is_connected


def test_server_probes_liveness_once_per_call_and_connect_does_not_coinitialize(monkeypatch):
    import catia_mcp.connection as connection_module

    reads = []

    class App:
        @property
        def Caption(self):
            reads.append(threading.current_thread().name)
            return "CATIA"

    monkeypatch.setattr(connection_module, "HAS_COM", True)
    monkeypatch.setattr(
        connection_module, "pythoncom",
        SimpleNamespace(CoInitialize=lambda: pytest.fail("redundant CoInitialize")),
        raising=False,
    )
    monkeypatch.setattr(
        connection_module, "win32com",
        SimpleNamespace(client=SimpleNamespace(GetActiveObject=lambda name: App())),
        raising=False,
    )
    monkeypatch.setattr(server_module, "TOOL_MODULES",
                        [*server_module.TOOL_MODULES, ("fake_tools", ComTools)])

    async def body():
        server = CATIAMCPServer()
        conn = server.connection

        def chatty(arguments):
            for _ in range(4):
                conn.ensure_connected()
            return "ok"

        server.fake_tools.behaviour["catia_fake_read"] = chatty
        try:
            assert not (await server.call_tool("catia_fake_read", {})).isError
            attach_reads = len(reads)
            assert not (await server.call_tool("catia_fake_read", {})).isError
            assert len(reads) - attach_reads == 1  # one probe for the whole second call
            assert all(name.startswith("catia-sta") for name in reads)
        finally:
            await server.close()

    run(body())


def test_refresh_display_redraws_without_moving_the_camera():
    conn = CATIAConnection()
    calls = []
    viewer = SimpleNamespace(Reframe=lambda: calls.append("Reframe"),
                             Update=lambda: calls.append("Update"))
    conn.app = SimpleNamespace(Caption="CATIA", ActiveWindow=SimpleNamespace(ActiveViewer=viewer))
    conn.refresh_display()
    assert calls == ["Update"]
    conn.reframe()
    assert calls == ["Update", "Reframe"]
    # A viewer without Update is tolerated and still never reframed.
    calls.clear()
    conn.app = SimpleNamespace(
        Caption="CATIA",
        ActiveWindow=SimpleNamespace(ActiveViewer=SimpleNamespace(Reframe=lambda: calls.append("R"))),
    )
    conn.refresh_display()
    assert calls == []


def _conn_3dx(caption="Part A:1", name="Part1"):
    app = SimpleNamespace(
        ActiveWindow=SimpleNamespace(Caption=caption),
        ActiveEditor=SimpleNamespace(ActiveObject=SimpleNamespace(Name=name)),
    )
    return SimpleNamespace(is_3dx=True, app=app, generation=1)


def test_target_cache_reads_once_per_editor_identity_within_the_ttl(monkeypatch):
    reads = []

    def fake_target(conn, entity=None):
        reads.append(conn.app.ActiveWindow.Caption)
        return {"id": "prd-1", "title": "A", "owner": "jane.doe", "state": "IN_WORK"}

    monkeypatch.setattr(guard, "active_target", fake_target)
    clock = [100.0]
    monkeypatch.setattr(guard.time, "monotonic", lambda: clock[0])
    cache = guard.TargetCache(ttl_s=2.0)
    conn = _conn_3dx()
    first = cache.get(conn)
    first["owner"] = "tampered"  # callers get copies
    assert cache.get(conn)["owner"] == "jane.doe"
    assert len(reads) == 1 and cache.hits == 1
    # Another window in front: a different identity, read again at once.
    conn.app.ActiveWindow.Caption = "Drawing1 A:1"
    cache.get(conn)
    assert len(reads) == 2
    # The TTL bounds staleness for the same window.
    clock[0] += 2.5
    cache.get(conn)
    assert len(reads) == 3
    cache.invalidate()
    cache.get(conn)
    assert len(reads) == 4
    # A reattach (new generation) is a new identity.
    conn.generation = 2
    cache.get(conn)
    assert len(reads) == 5
    # V5 and unreadable identities are never cached.
    v5 = SimpleNamespace(is_3dx=False, app=conn.app, generation=1)
    cache.get(v5), cache.get(v5)
    assert len(reads) == 7
    broken = SimpleNamespace(is_3dx=True, app=SimpleNamespace(), generation=1)
    assert guard.target_identity(broken) is None


def test_learned_login_is_cached_and_refreshed_by_learn_login(monkeypatch):
    monkeypatch.delenv("CATIA_MCP_USER", raising=False)
    monkeypatch.setenv("USERNAME", "jdoe")
    guard.learn_login("jane.doe")
    assert guard.current_user() == "jane.doe"
    path = guard._login_file()
    reads = []
    original = type(path).read_text

    def counting(self, *args, **kwargs):
        reads.append(1)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(type(path), "read_text", counting)
    assert [guard.current_user() for _ in range(5)] == ["jane.doe"] * 5
    assert reads == []  # served from the cache
    guard.learn_login("john.roe")
    assert guard.current_user() == "john.roe" and len(reads) == 1


def test_guard_fails_closed_on_3dexperience_when_the_target_is_unreadable(rig, monkeypatch):
    async def body():
        rig.connection.platform = "3dx"

        def unreadable(conn, entity=None):
            raise ComError(-2147467259, "Unspecified error")

        monkeypatch.setattr(guard, "active_target", unreadable)
        try:
            closed = await rig.call_tool("catia_fake_write", {"size": 1})
            content = closed.structuredContent
            assert content["code"] == "WRITE_PROTECTED" and content["effects"]["modified"] is False
            assert "could not be identified" in content["message"]
            assert rig.fake_tools.calls == []
            # Explicit consent lets it through.
            allowed = await rig.call_tool(
                "catia_fake_write", {"size": 1, "allow_protected_write": True}
            )
            assert not allowed.isError and rig.fake_tools.calls == [("catia_fake_write", {"size": 1})]
            # With target_id the mismatch is reported instead.
            named = await rig.call_tool("catia_fake_write", {"size": 1, "target_id": "prd-1"})
            assert named.structuredContent["code"] == "TARGET_MISMATCH"

            # Nothing open: nothing to protect, the tool itself decides.
            def nothing_open(conn, entity=None):
                raise NoActiveDocument("No active editor")

            monkeypatch.setattr(guard, "active_target", nothing_open)
            assert not (await rig.call_tool("catia_fake_write", {"size": 2})).isError

            # V5 keeps its behaviour: an unreadable target does not block.
            rig.connection.platform = "v5"
            monkeypatch.setattr(guard, "active_target", unreadable)
            assert not (await rig.call_tool("catia_fake_write", {"size": 3})).isError
        finally:
            await rig.close()

    run(body())


# ── 7. tool surface, registration ──


def test_default_toolset_is_core_and_tiers_nest(monkeypatch):
    monkeypatch.delenv("CATIA_MCP_TOOLSET", raising=False)
    server = CATIAMCPServer()
    assert server.toolset == "core"
    core = {tool.name for tool in server.list_tools()}
    assert {"catia_find_tools", "catia_batch", "catia_status", "catia_run_python"} <= core
    assert "catia_gsd_sweep" not in core and "catia_pad" not in core
    assert len(core) <= 45  # a small surface is the point
    server.toolset = "standard"
    standard = {tool.name for tool in server.list_tools()}
    server.toolset = "full"
    full = {tool.name for tool in server.list_tools()}
    assert core < standard < full == set(server._tool_router)
    assert "catia_pad" in standard and "catia_gsd_sweep" not in standard
    assert all(tool.annotations is not None for tool in server.list_tools())
    assert server.status()["tools"] == len(full)
    run(server.close())

    for value, expected in (("full", "full"), ("ALL", "full"), ("standard", "standard"),
                            ("nonsense", "core"), ("", "core")):
        monkeypatch.setenv("CATIA_MCP_TOOLSET", value)
        other = CATIAMCPServer()
        assert other.toolset == expected
        run(other.close())


def test_module_class_attributes_drive_registration(rig):
    assert "catia_fake_read" in rig.listed_names("core")
    assert "catia_fake_http_read" in rig.listed_names("core")
    assert "catia_fake_write" not in rig.listed_names("core")
    assert "catia_fake_write" in rig.listed_names("standard")
    assert "catia_fake_offline" in rig._no_auto_connect and "catia_status" in rig._no_auto_connect
    assert "catia_fake_switch" in rig._document_switch
    assert "catia_new_part" in rig._document_switch
    assert "catia_fake_switch" not in rig._guarded and "catia_fake_write" in rig._guarded
    assert "catia_fake_legacy" in rig._guarded  # name-derived, as before
    assert rig._non_com >= {"catia_fake_http_read", "catia_fake_http_write", "catia_find_tools"}
    assert "catia_batch" not in rig._non_com
    assert rig.fake_tools is rig._tool_modules[-2]
    run(rig.close())


def test_no_auto_connect_and_document_switch_from_module_attributes(rig, monkeypatch):
    async def body():
        connects = []
        monkeypatch.setattr(rig.connection, "ensure_connected", lambda: connects.append(1))
        resets = []
        monkeypatch.setattr(rig.sketcher_tools, "reset_session_state", lambda: resets.append(1))
        try:
            await rig.call_tool("catia_fake_offline", {})
            assert connects == [] and resets == []
            await rig.call_tool("catia_fake_switch", {})
            assert connects == [1] and resets == [1]
        finally:
            await rig.close()

    run(body())


def test_duplicate_tool_names_are_refused(monkeypatch):
    monkeypatch.setattr(
        server_module, "TOOL_MODULES",
        [*server_module.TOOL_MODULES, ("a_tools", HttpTools), ("b_tools", HttpTools)],
    )
    with pytest.raises(ValueError, match="Duplicate tool"):
        CATIAMCPServer()


def test_sdk_handler_calls_unlisted_tools_without_relisting(rig, caplog):
    async def body():
        listings = []
        original = rig.list_tools
        rig.list_tools = lambda: listings.append(1) or original()
        try:
            request = CallToolRequest(
                method="tools/call",
                params=CallToolRequestParams(name="catia_fake_write", arguments={"size": 1}),
            )
            with caplog.at_level(logging.WARNING):
                result = (await rig.server.request_handlers[CallToolRequest](request)).root
            assert not result.isError and result.structuredContent["tool"] == "catia_fake_write"
            assert listings == []
            assert not any("not listed" in record.getMessage() for record in caplog.records)
        finally:
            await rig.close()

    run(body())


def test_health_endpoint_payload_reports_state_queue_and_toolset(rig):
    status = rig.status()
    assert status["status"] in health.STATES
    assert status["health"]["mutations_allowed"] is True
    assert status["queued"] == 0 and status["toolset"] == "core"
    assert status["tools_listed"] < status["tools"]
    run(rig.close())


# ── 8. catia_find_tools ──


def find(rig, **arguments):
    async def body():
        return await rig.call_tool("catia_find_tools", arguments)

    return run(body())


def names_in(result) -> list[str]:
    return [tool["name"] for group in result.structuredContent["data"]["modules"]
            for tool in group["tools"]]


def test_find_tools_searches_every_tool_with_schemas(rig):
    try:
        hit = find(rig, query="fake feature size")
        assert not hit.isError and hit.structuredContent["effects"]["modified"] is False
        group = hit.structuredContent["data"]["modules"][0]
        assert group["module"] == "fake"
        tool = group["tools"][0]
        assert tool["name"] == "catia_fake_write" and tool["listed"] is False
        assert tool["write_guarded"] is True and tool["needs_catia"] is True
        assert tool["read_only"] is False
        assert {"size", "target_id"} <= set(tool["inputSchema"]["properties"])
        assert tool["inputSchema"]["additionalProperties"] is False

        # Name hits outrank description hits; unlisted tools are found.
        ranked = names_in(find(rig, query="sketch circle"))
        assert ranked[0] == "catia_sketch_circle"
        regex = names_in(find(rig, query=r"^catia_fake_(read|switch)$", regex=True))
        assert regex == ["catia_fake_read", "catia_fake_switch"]
        slim = find(rig, query="fake", include_schemas=False, max_results=2)
        assert slim.structuredContent["data"]["truncated"] is True
        assert slim.structuredContent["data"]["returned"] == 2
        assert slim.structuredContent["data"]["total"] >= 6
        assert "inputSchema" not in slim.structuredContent["data"]["modules"][0]["tools"][0]
        by_module = names_in(find(rig, module="fake_http"))
        assert by_module == ["catia_fake_http_read", "catia_fake_http_write"]

        none = find(rig, query="zzz-no-such-tool")
        assert not none.isError and none.structuredContent["data"]["total"] == 0

        catalogue = find(rig).structuredContent["data"]
        assert catalogue["total"] == len(rig._tool_router)
        assert catalogue["listed"] == len(rig.listed_names()) and catalogue["toolset"] == "core"
        modules = {group["module"]: group["tools"] for group in catalogue["modules"]}
        assert "catia_batch" in modules["meta"] and "catia_pad" in modules["part_design"]

        bad = find(rig, query="(", regex=True)
        assert bad.structuredContent["code"] == "INVALID_ARGUMENT"
        assert find(rig, module="nope").structuredContent["code"] == "INVALID_ARGUMENT"
        assert find(rig, querry="x").structuredContent["code"] == "INVALID_ARGUMENT"
    finally:
        run(rig.close())


# ── 9. catia_batch ──


def batch(rig, steps, **options):
    async def body():
        return await rig.call_tool("catia_batch", {"steps": steps, **options})

    return run(body())


def test_batch_runs_unlisted_tools_in_order_through_the_pipeline(rig):
    try:
        result = batch(rig, [
            {"tool": "catia_fake_write", "arguments": {"size": 1}},
            {"tool": "catia_fake_read"},
            {"tool": "catia_fake_http_read", "arguments": {}},
            {"tool": "catia_fake_write", "arguments": {"size": 2}},
        ])
        content = result.structuredContent
        assert not result.isError and content["code"] == "OK"
        assert content["effects"]["modified"] is True
        data = content["data"]
        assert data["steps_run"] == 4 and data["steps_failed"] == [] and data["stopped_at"] is None
        assert [s["tool"] for s in data["steps"]] == [
            "catia_fake_write", "catia_fake_read", "catia_fake_http_read", "catia_fake_write"]
        assert all(step["ok"] is True and step["code"] == "OK" for step in data["steps"])
        assert data["steps"][2]["data"] == {"n": 1}
        assert data["steps"][0]["message"] == "catia_fake_write done"
        # Each step has its own id under the batch's id.
        assert [s["operation_id"] for s in data["steps"]] == [
            f"{content['operation_id']}.{i}" for i in range(4)]
        assert rig.fake_tools.calls == [
            ("catia_fake_write", {"size": 1}), ("catia_fake_read", {}),
            ("catia_fake_write", {"size": 2})]
        assert all(name.startswith("catia-sta") for name in rig.fake_tools.threads)
        assert json.loads(result.content[0].text) == content
    finally:
        run(rig.close())


def test_batch_stops_on_error_and_reports_skipped_steps(rig):
    try:
        steps = [
            {"tool": "catia_fake_write", "arguments": {"size": 1}},
            {"tool": "catia_fake_write", "arguments": {"sizee": 2}},  # invalid: never runs
            {"tool": "catia_fake_write", "arguments": {"size": 3}},
        ]
        stopped = batch(rig, steps)
        content = stopped.structuredContent
        assert stopped.isError and content["code"] == "BATCH_STEP_FAILED"
        assert content["effects"]["modified"] is True  # step 0 was applied
        assert content["data"]["stopped_at"] == 1 and content["data"]["steps_run"] == 2
        codes = [step["code"] for step in content["data"]["steps"]]
        assert codes == ["OK", "INVALID_ARGUMENT", "SKIPPED"]
        assert content["data"]["steps"][2]["ok"] is None
        assert "'sizee'" in content["message"]
        assert rig.fake_tools.calls == [("catia_fake_write", {"size": 1})]

        rig.fake_tools.calls.clear()
        partial = batch(rig, steps, stop_on_error=False)
        content = partial.structuredContent
        assert partial.isError and content["code"] == "BATCH_PARTIAL"
        assert content["data"]["steps_failed"] == [1] and content["data"]["steps_run"] == 3
        assert [args["size"] for _, args in rig.fake_tools.calls] == [1, 3]

        # A failing step of unknown effect makes the batch's effect unknown.
        rig.fake_tools.behaviour["catia_fake_write"] = RuntimeError("COM blew up")
        unknown = batch(rig, [{"tool": "catia_fake_write", "arguments": {"size": 1}}])
        assert unknown.structuredContent["effects"]["modified"] is None
        assert unknown.structuredContent["data"]["steps"][0]["code"] == "COM_ERROR"
        rig.fake_tools.behaviour.clear()

        # No effect: a batch of reads modifies nothing.
        reads = batch(rig, [{"tool": "catia_fake_read"}])
        assert reads.structuredContent["effects"]["modified"] is False
    finally:
        run(rig.close())


def test_batch_rejects_bad_input_before_running_anything(rig):
    try:
        nested = batch(rig, [{"tool": "catia_fake_write", "arguments": {"size": 1}},
                             {"tool": "catia_batch", "arguments": {"steps": []}}])
        assert nested.structuredContent["code"] == "INVALID_ARGUMENT"
        assert "nested" in nested.structuredContent["message"]
        assert batch(rig, []).structuredContent["code"] == "INVALID_ARGUMENT"
        assert batch(rig, [{"arguments": {}}]).structuredContent["code"] == "INVALID_ARGUMENT"
        assert batch(rig, [{"tool": "x", "extra": 1}]).structuredContent["code"] == "INVALID_ARGUMENT"
        assert rig.fake_tools.calls == []
        unknown = batch(rig, [{"tool": "catia_no_such_tool"}])
        assert unknown.structuredContent["data"]["steps"][0]["code"] == "UNKNOWN_TOOL"
    finally:
        run(rig.close())


def test_batch_probes_catia_once_and_reads_the_write_target_once(rig, monkeypatch):
    try:
        rig.connection.platform = "3dx"
        targets = []

        def target(conn, entity=None):
            targets.append(1)
            return {"id": "prd-1", "title": "Bracket", "owner": None, "state": None}

        monkeypatch.setattr(guard, "active_target", target)
        probes = []

        class App:
            @property
            def Caption(self):
                probes.append(1)
                return "CATIA"

        rig.connection.app = App()
        monkeypatch.undo()  # restore the real ensure_connected ...
        monkeypatch.setattr(guard, "active_target", target)  # ... keep the target double
        # The same window stays in front for the whole batch.
        monkeypatch.setattr(guard, "target_identity", lambda conn: (1, "Bracket A:1", "Part1"))
        monkeypatch.setattr(server_module, "_dialog_titles", list)
        writes = [{"tool": "catia_fake_write", "arguments": {"size": n}} for n in range(5)]
        result = batch(rig, writes, steps_target_id="prd-1")
        assert not result.isError, result.structuredContent["message"]
        assert len(probes) == 1  # one liveness probe for five COM steps
        assert len(targets) == 1  # one guard evaluation for the one target
        # steps_target_id reached the guard and was stripped from the tool's arguments.
        assert rig.fake_tools.calls[0] == ("catia_fake_write", {"size": 0})

        mismatch = batch(rig, writes[:2], steps_target_id="prd-other")
        assert mismatch.structuredContent["data"]["steps"][0]["code"] == "TARGET_MISMATCH"
        assert mismatch.structuredContent["effects"]["modified"] is False

        # A document switch inside the batch invalidates the cached target.
        rig._forget_target()
        targets.clear()
        switched = batch(rig, [writes[0], {"tool": "catia_fake_switch"}, writes[1]])
        assert not switched.isError and len(targets) == 2
    finally:
        run(rig.close())


def test_batch_steps_respect_the_guard_and_session_health(rig, monkeypatch):
    try:
        rig.connection.platform = "3dx"
        monkeypatch.setattr(
            guard, "active_target",
            lambda conn, entity=None: {"id": "dwg-9", "title": "TEMPLATE", "owner": "other.user",
                                       "state": "RELEASED"},
        )
        monkeypatch.setenv("CATIA_MCP_USER", "jane.doe")
        protected = batch(rig, [{"tool": "catia_fake_write", "arguments": {"size": 1}}])
        step = protected.structuredContent["data"]["steps"][0]
        assert step["code"] == "WRITE_PROTECTED" and step["modified"] is False
        assert rig.fake_tools.calls == []

        # While the session is unknown a batch may read first, which restores
        # health, and then write in the same call.
        monkeypatch.setattr(
            guard, "active_target",
            lambda conn, entity=None: {"id": "prd-1", "title": "Mine", "owner": "jane.doe",
                                       "state": "IN_WORK"},
        )
        rig.health.connection_changed(True)
        rig.health.call_timed_out("catia_pad", "old-op", True)
        rig.health.call_finished("old-op", True, "OK")
        refused = batch(rig, [{"tool": "catia_fake_write", "arguments": {"size": 1}}])
        assert refused.structuredContent["data"]["steps"][0]["code"] == "SESSION_STATE_UNKNOWN"
        assert refused.structuredContent["data"]["steps"][0]["next_actions"]
        recovered = batch(rig, [{"tool": "catia_fake_read"},
                                {"tool": "catia_fake_write", "arguments": {"size": 2}}])
        assert not recovered.isError and rig.health.state == health.HEALTHY
    finally:
        run(rig.close())


def test_batch_of_non_com_steps_runs_off_the_catia_worker(rig):
    try:
        result = batch(rig, [{"tool": "catia_fake_http_read"},
                             {"tool": "catia_find_tools", "arguments": {"query": "fake"}}])
        assert not result.isError
        assert not rig._com.started  # the CATIA worker was never needed
        assert rig.fake_http_tools.threads[0].startswith("catia-http")
    finally:
        run(rig.close())


def test_batch_final_screenshot_appends_the_image(rig, monkeypatch):
    try:
        image = ImageContent(type="image", data="AAAA", mimeType="image/png")
        shots = []
        monkeypatch.setattr(rig.export_tools, "execute",
                            lambda name, arguments: shots.append(name) or [image])
        plain = batch(rig, [{"tool": "catia_fake_read"}])
        assert shots == [] and len(plain.content) == 1
        result = batch(rig, [{"tool": "catia_fake_read"}], final_screenshot=True)
        assert shots == ["catia_screenshot"]
        assert isinstance(result.content[0], TextContent) and result.content[1] == image
        assert json.loads(result.content[0].text) == result.structuredContent
        assert len(result.structuredContent["data"]["steps"]) == 1

        monkeypatch.setattr(rig.export_tools, "execute",
                            lambda name, arguments: (_ for _ in ()).throw(RuntimeError("no view")))
        failed = batch(rig, [{"tool": "catia_fake_read"}], final_screenshot=True)
        assert not failed.isError  # the steps succeeded; the picture is a warning
        assert any("final_screenshot" in warning for warning in failed.structuredContent["warnings"])
    finally:
        run(rig.close())


def test_timed_out_batch_with_a_write_latches_the_session(rig):
    started, release = threading.Event(), threading.Event()

    async def body():
        rig.call_timeout = 0.15
        rig.fake_tools.behaviour["catia_fake_write"] = blocking(started, release)
        try:
            stuck = await rig.call_tool(
                "catia_batch", {"steps": [{"tool": "catia_fake_write", "arguments": {"size": 1}}]}
            )
            assert stuck.structuredContent["code"] == "CATIA_TIMEOUT"
            assert stuck.structuredContent["effects"]["modified"] is None
            assert rig.health.state == health.UNKNOWN
        finally:
            release.set()
            await rig.close()

    run(body())


def test_meta_tools_definitions_follow_the_module_contract():
    from catia_mcp.tools.meta import MetaTools

    tools = MetaTools()
    assert tools.uses_com is False
    for definition in tools.get_tool_definitions():
        assert definition["name"].startswith("catia_")
        assert definition["inputSchema"]["additionalProperties"] is False
        assert {"readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"} <= set(
            definition["annotations"])
    with pytest.raises(InvalidArgument):
        tools.execute("catia_find_tools", {})  # no runtime attached


def test_instructions_describe_the_new_surface():
    text = server_module.INSTRUCTIONS
    for name in ("catia_find_tools", "catia_batch", "catia_status", "catia_get_model_state",
                 "catia_get_ui_state", "catia_dismiss_dialog", "catia_guide",
                 "SESSION_STATE_UNKNOWN", "MODAL_DIALOG_BLOCKED", "CALL_CANCELLED_NOT_STARTED"):
        assert name in text


# ── 10. review fixes (0.4.0) ──


def test_com_worker_never_hands_a_process_exit_to_the_waiter():
    worker = ComWorker()
    try:
        for raiser in (lambda: sys.exit(1), lambda: (_ for _ in ()).throw(KeyboardInterrupt())):
            error = worker.submit(raiser).done.exception(3)
            assert isinstance(error, Exception)  # asyncio re-raises anything else
            assert isinstance(error.__cause__, (SystemExit, KeyboardInterrupt))
        assert worker.submit(lambda: 7).done.result(3) == 7
    finally:
        worker.shutdown()


@pytest.mark.parametrize(
    ("tool", "error", "modified"),
    [
        ("catia_fake_write", SystemExit(3), None),
        ("catia_fake_write", KeyboardInterrupt(), None),
        ("catia_fake_read", SystemExit(0), False),
    ],
)
def test_tool_raising_a_process_exit_gets_an_envelope_and_the_server_lives(
    rig, tool, error, modified
):
    async def body():
        rig.fake_tools.behaviour[tool] = error
        try:
            result = await rig.call_tool(tool, {})
            content = result.structuredContent
            assert result.isError and content["code"] == "INTERNAL_ERROR"
            assert content["effects"]["modified"] is modified
            assert type(error).__name__ in content["message"]
            assert rig._busy is None
            rig.fake_tools.behaviour.pop(tool)
            assert not (await rig.call_tool("catia_fake_read", {})).isError
            # Inside a batch the step fails like any other.
            rig.fake_tools.behaviour[tool] = error
            batched = await rig.call_tool("catia_batch", {"steps": [{"tool": tool}]})
            assert batched.structuredContent["data"]["steps"][0]["code"] == "INTERNAL_ERROR"
        finally:
            await rig.close()

    run(body())


def test_non_com_tool_raising_system_exit_gets_an_envelope(rig, monkeypatch):
    async def body():
        def leave(name, arguments):
            raise SystemExit(2)

        monkeypatch.setattr(rig.fake_http_tools, "execute", leave)
        try:
            result = await rig.call_tool("catia_fake_http_read", {})
            assert result.structuredContent["code"] == "INTERNAL_ERROR"
            assert result.structuredContent["effects"]["modified"] is False
            assert not rig._com.started
        finally:
            await rig.close()

    run(body())


def _wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_read_step_of_a_timed_out_batch_does_not_restore_health(rig):
    started, release = threading.Event(), threading.Event()
    first = blocking(started, release)
    seen = []

    def write(arguments):
        seen.append(arguments.get("size"))
        return first(arguments) if len(seen) == 1 else "written"

    async def body():
        rig.call_timeout = 0.15
        rig.busy_grace = 60
        rig.fake_tools.behaviour["catia_fake_write"] = write
        try:
            stuck = await rig.call_tool("catia_batch", {"steps": [
                {"tool": "catia_fake_write", "arguments": {"size": 1}},
                {"tool": "catia_fake_read"},
                {"tool": "catia_fake_write", "arguments": {"size": 2}},
            ]})
            assert stuck.structuredContent["code"] == "CATIA_TIMEOUT"
            assert rig.health.state == health.UNKNOWN
            rig.call_timeout = 5
            release.set()
            assert await asyncio.to_thread(
                _wait_until, lambda: rig.health.snapshot().get("call_running") is False
            )
            # The batch ended unobserved: still unknown, its end is on record,
            # and nothing after the timeout was started.
            snapshot = rig.health.snapshot()
            assert snapshot["state"] == health.UNKNOWN
            assert snapshot["last_outcome"]["operation_id"] == stuck.structuredContent["operation_id"]
            assert [name for name, _ in rig.fake_tools.calls] == ["catia_fake_write"]
            refused = await rig.call_tool("catia_fake_write", {"size": 3})
            assert refused.structuredContent["code"] == "SESSION_STATE_UNKNOWN"
            # A read the client sees restores the session.
            assert not (await rig.call_tool("catia_fake_read", {})).isError
            assert rig.health.state == health.HEALTHY
            assert not (await rig.call_tool("catia_fake_write", {"size": 4})).isError
            assert seen == [1, 4]
        finally:
            release.set()
            await rig.close()

    run(body())


def _two_windows(rig, monkeypatch):
    """Document A (own, in work) and B (someone else's, released); `front`
    says which one the active window shows."""
    rig.connection.platform = "3dx"
    monkeypatch.setenv("CATIA_MCP_USER", "jane.doe")
    documents = {
        "A": {"id": "prd-A", "title": "Part A", "owner": "jane.doe", "state": "IN_WORK"},
        "B": {"id": "prd-B", "title": "Part B", "owner": "other.user", "state": "RELEASED"},
    }
    front = ["A"]
    reads = []

    def target(conn, entity=None):
        reads.append(front[0])
        return dict(documents[front[0]])

    monkeypatch.setattr(guard, "active_target", target)
    monkeypatch.setattr(guard, "target_identity", lambda conn: (1, f"Part {front[0]} A:1", "Part1"))

    def write(arguments):
        front[0] = "B"  # the user clicks another window while the step runs
        return "written"

    rig.fake_tools.behaviour["catia_fake_write"] = write
    return front, reads


def test_batch_rereads_the_target_when_the_front_window_changes(rig, monkeypatch):
    try:
        front, reads = _two_windows(rig, monkeypatch)
        writes = [{"tool": "catia_fake_write", "arguments": {"size": n}} for n in range(2)]
        result = batch(rig, writes, steps_target_id="prd-A")
        steps = result.structuredContent["data"]["steps"]
        assert steps[0]["code"] == "OK"
        assert steps[1]["code"] == "TARGET_MISMATCH" and steps[1]["modified"] is False
        assert rig.fake_tools.calls == [("catia_fake_write", {"size": 0})]
        assert reads == ["A", "B"]

        # Without steps_target_id the owner / maturity check still sees B.
        front[0] = "A"
        reads.clear()
        rig.fake_tools.calls.clear()
        unnamed = batch(rig, writes)
        steps = unnamed.structuredContent["data"]["steps"]
        assert steps[0]["code"] == "OK" and steps[1]["code"] == "WRITE_PROTECTED"
        assert len(rig.fake_tools.calls) == 1 and reads == ["A", "B"]
    finally:
        run(rig.close())


class _PlmObject:
    """PLM entity double: `attrs` answers, `failing` attribute names raise."""

    Name = "Part1"
    Parent = None

    def __init__(self, attrs=None, failing=(), error=None):
        self.attrs = dict(attrs or {})
        self.failing = set(failing)
        self.error = error

    def GetAttributeValue(self, name):
        if self.error is not None or name in self.failing:
            raise self.error or ComError(-2147467259, "Unspecified error")
        return self.attrs.get(name, "")


class _GuardEditor:
    def __init__(self, obj):
        self.ActiveObject = obj

    def GetService(self, name):
        raise ComError(-2147467259, "Unspecified error")  # a 3D Shape / drawing editor


class _GuardApp:
    Caption = "CATIA"

    def __init__(self, editor=None, editor_error=None, windows=1):
        self._editor, self._editor_error = editor, editor_error
        self.ActiveWindow = SimpleNamespace(Caption="Part A:1")
        self.Windows = SimpleNamespace(Count=windows)

    @property
    def ActiveEditor(self):
        if self._editor_error is not None:
            raise self._editor_error
        return self._editor


def _showing(rig, obj=None, **app):
    rig.connection.platform = "3dx"
    rig.connection.app = _GuardApp(None if obj is None else _GuardEditor(obj), **app)
    rig._forget_target()


def test_guard_fails_closed_when_the_real_reader_cannot_read_the_target(rig, monkeypatch):
    """No double of guard.active_target: the failures come from COM."""
    monkeypatch.setenv("CATIA_MCP_USER", "jane.doe")
    busy = ComError(-2147467259, "Unspecified error")

    async def body():
        try:
            # (a) every attribute read fails: owner and maturity are unknown.
            _showing(rig, _PlmObject(error=busy))
            closed = await rig.call_tool("catia_fake_write", {"size": 1})
            content = closed.structuredContent
            assert content["code"] == "WRITE_PROTECTED" and content["effects"]["modified"] is False
            assert "could not be" in content["message"]
            assert rig.fake_tools.calls == []
            assert rig._target_cache._target is None  # never remembered
            named = await rig.call_tool("catia_fake_write", {"size": 1, "target_id": "prd-1"})
            assert named.structuredContent["code"] == "TARGET_MISMATCH"
            in_batch = await rig.call_tool("catia_batch", {"steps": [
                {"tool": "catia_fake_write", "arguments": {"size": 1}}]})
            assert in_batch.structuredContent["data"]["steps"][0]["code"] == "WRITE_PROTECTED"
            assert rig.fake_tools.calls == []
            allowed = await rig.call_tool(
                "catia_fake_write", {"size": 1, "allow_protected_write": True}
            )
            assert not allowed.isError and len(rig.fake_tools.calls) == 1

            # (b) the editor itself cannot be read while a window is open.
            _showing(rig, editor_error=busy)
            refused = await rig.call_tool("catia_fake_write", {"size": 2})
            assert refused.structuredContent["code"] == "WRITE_PROTECTED"
            assert "could not be identified" in refused.structuredContent["message"]
            assert len(rig.fake_tools.calls) == 1

            # (c) nothing open: nothing to protect.
            _showing(rig)
            assert not (await rig.call_tool("catia_fake_write", {"size": 3})).isError
            _showing(rig, editor_error=busy, windows=0)
            assert not (await rig.call_tool("catia_fake_write", {"size": 4})).isError

            # (d) new unsaved content stays writable: attributes that read
            # as empty, or id and title readable while owner / maturity are not.
            _showing(rig, _PlmObject())
            assert not (await rig.call_tool("catia_fake_write", {"size": 5})).isError
            _showing(rig, _PlmObject({"PLM_ExternalID": "prd-new", "V_Name": "New part"},
                                     failing=("owner", "current")))
            assert not (await rig.call_tool("catia_fake_write", {"size": 6})).isError

            # (e) a readable target right after an unreadable one is read afresh.
            _showing(rig, _PlmObject(error=busy))
            assert (await rig.call_tool("catia_fake_write", {"size": 7})).isError
            rig.connection.app.ActiveEditor.ActiveObject.error = None
            rig.connection.app.ActiveEditor.ActiveObject.attrs = {
                "PLM_ExternalID": "prd-1", "owner": "other.user", "current": "RELEASED"}
            protected = await rig.call_tool("catia_fake_write", {"size": 8})
            assert protected.structuredContent["code"] == "WRITE_PROTECTED"
            assert "RELEASED" in protected.structuredContent["message"] or (
                "other.user" in protected.structuredContent["message"])

            # (f) V5 is unchanged: no PLM attributes, the write proceeds.
            rig.connection.platform = "v5"
            rig.connection.app = SimpleNamespace(Caption="CATIA")
            assert not (await rig.call_tool("catia_fake_write", {"size": 9})).isError
            sizes = [a.get("size") for _, a in rig.fake_tools.calls]
            assert sizes == [1, 3, 4, 5, 6, 9]
        finally:
            await rig.close()

    run(body())


def test_unreadable_target_is_flagged_and_not_cached():
    busy = ComError(-2147467259, "Unspecified error")
    app = _GuardApp(_GuardEditor(_PlmObject(error=busy)))
    conn = SimpleNamespace(is_3dx=True, app=app, generation=1,
                           active_editor=app.ActiveEditor)
    target = guard.active_target(conn)
    assert target["unreadable"] is True and target["owner"] is None
    with pytest.raises(guard.WriteProtected, match="could not be read"):
        guard.check(conn, "catia_pad", None, False, target)
    assert guard.check(conn, "catia_pad", None, True, target) is target
    cache = guard.TargetCache()
    cache.get(conn), cache.get(conn)
    assert cache.reads == 2 and cache.hits == 0 and cache._target is None
    # An object that is not a PLM entity at all (no GetAttributeValue) is
    # "absent", not "failed".
    plain = SimpleNamespace(Name="Part1", Parent=None)
    plain_app = _GuardApp(_GuardEditor(plain))
    plain_conn = SimpleNamespace(is_3dx=True, app=plain_app, generation=1,
                                 active_editor=plain_app.ActiveEditor)
    assert "unreadable" not in guard.active_target(plain_conn)
    # A named entity (a drawing found by title) follows the same rule.
    assert guard.active_target(conn, _PlmObject(error=busy))["unreadable"] is True
    assert "unreadable" not in guard.active_target(conn, _PlmObject({"V_Name": "Sheet"}))


def test_editor_for_guard_separates_nothing_open_from_a_failed_read(monkeypatch):
    conn = CATIAConnection()
    monkeypatch.setattr(conn, "ensure_connected", lambda: None)
    busy = ComError(-2147467259, "Unspecified error")
    editor = object()
    conn.app = _GuardApp(editor)
    assert conn.editor_for_guard() is editor
    conn.app = _GuardApp(None)
    with pytest.raises(NoActiveDocument):
        conn.editor_for_guard()
    conn.app = SimpleNamespace(Caption="CATIA")  # V5-like: no such member
    with pytest.raises(NoActiveDocument):
        conn.editor_for_guard()
    conn.app = _GuardApp(editor_error=busy, windows=0)
    with pytest.raises(NoActiveDocument):
        conn.editor_for_guard()
    conn.app = _GuardApp(editor_error=busy, windows=2)
    with pytest.raises(ComError):
        conn.editor_for_guard()


def _latch_unknown(rig):
    rig.health.connection_changed(True)
    rig.health.call_timed_out("catia_pad", "old-op", True)
    rig.health.call_finished("old-op", True, "OK")
    assert rig.health.state == health.UNKNOWN


def test_scripts_neither_bypass_nor_restore_a_latched_session(rig):
    async def body():
        calls = []
        rig.connection.app = SimpleNamespace(Caption="CATIA", Isolate=lambda: calls.append(1))
        _latch_unknown(rig)
        try:
            # Not provably a read: refused like any write while unknown.
            refused = await rig.call_tool("catia_run_python", {"code": "catia.Isolate()"})
            assert refused.structuredContent["code"] == "SESSION_STATE_UNKNOWN"
            assert calls == [] and rig.health.state == health.UNKNOWN
            # A pure read runs, but a script never restores the session.
            read = await rig.call_tool("catia_run_python", {"code": "result = catia.Caption"})
            assert not read.isError and read.structuredContent["data"]["result"] == "CATIA"
            assert read.structuredContent["effects"]["modified"] is False
            assert rig.health.state == health.UNKNOWN
            # A typed read tool does.
            assert not (await rig.call_tool("catia_fake_read", {})).isError
            assert rig.health.state == health.HEALTHY
            # Healthy: the unknown call runs, and is not reported as a read.
            ran = await rig.call_tool("catia_run_python", {"code": "catia.Isolate()"})
            assert not ran.isError and calls == [1]
            assert ran.structuredContent["effects"]["modified"] is None
            exited = await rig.call_tool("catia_run_python", {"code": "catia.Missing()"})
            assert exited.structuredContent["code"] == "SCRIPT_ERROR"
            assert exited.structuredContent["effects"]["modified"] is None
        finally:
            await rig.close()

    run(body())


def test_disconnect_does_not_clear_an_unknown_session(rig):
    started, release = threading.Event(), threading.Event()

    async def body():
        rig.call_timeout = 0.15
        rig.busy_grace = 60
        rig.fake_tools.behaviour["catia_fake_write"] = blocking(started, release)
        try:
            stuck = await rig.call_tool("catia_fake_write", {"size": 1})
            assert stuck.structuredContent["code"] == "CATIA_TIMEOUT"
            rig.call_timeout = 5
            release.set()
            rig.fake_tools.behaviour.pop("catia_fake_write")
            detached = await rig.call_tool("catia_disconnect", {})
            assert not detached.isError and rig.connection.app is None
            assert rig.connection.detached_by_user is True
            assert rig.health.state == health.UNKNOWN
            assert rig.status()["status"] == health.UNKNOWN
            refused = await rig.call_tool("catia_fake_write", {"size": 2})
            assert refused.structuredContent["code"] == "SESSION_STATE_UNKNOWN"
            assert [a.get("size") for _, a in rig.fake_tools.calls] == [1]
            # Attached again: still unknown until a read succeeds.
            rig.connection.app = SimpleNamespace(Caption="CATIA")
            assert rig.status()["status"] == health.UNKNOWN
            assert not (await rig.call_tool("catia_fake_read", {})).isError
            assert rig.health.state == health.HEALTHY
            assert rig.connection.detached_by_user is False
            assert not (await rig.call_tool("catia_fake_write", {"size": 3})).isError
        finally:
            release.set()
            await rig.close()

    run(body())


def test_busy_rejection_midway_through_a_write_is_not_reported_as_never_ran(rig):
    async def body():
        applied = []

        def half_done(arguments):
            applied.append("feature added")
            raise ComError(-2147418111, "Call was rejected by callee.", None, None)

        rig.fake_tools.behaviour["catia_fake_write"] = half_done
        try:
            result = await rig.call_tool("catia_fake_write", {"size": 1})
            content = result.structuredContent
            assert content["code"] == "CATIA_BUSY" and applied == ["feature added"]
            assert content["effects"]["modified"] is None
            assert content["data"]["call_state"] == "interrupted"
            assert "then retry" not in content["message"]
            assert "do NOT simply repeat" in content["message"]
            assert any("catia_get_model_state" in a for a in content["recovery"]["next_actions"])
            assert rig.connection.app is not None
            # Latched like a timed-out write: no blind retry.
            assert rig.health.state == health.UNKNOWN
            again = await rig.call_tool("catia_fake_write", {"size": 1})
            assert again.structuredContent["code"] == "SESSION_STATE_UNKNOWN"
            assert applied == ["feature added"]
            assert not (await rig.call_tool("catia_fake_read", {})).isError
            assert rig.health.state == health.HEALTHY
        finally:
            await rig.close()

    run(body())


def test_busy_rejection_of_a_read_reports_modified_false(rig):
    async def body():
        rig.fake_tools.behaviour["catia_fake_read"] = ComError(
            -2147418111, "Call was rejected by callee.", None, None)
        try:
            result = await rig.call_tool("catia_fake_read", {})
            content = result.structuredContent
            assert content["code"] == "CATIA_BUSY" and content["effects"]["modified"] is False
            assert content["data"]["call_state"] == "rejected"
            assert rig.health.allows_mutation
        finally:
            await rig.close()

    run(body())


def test_instructions_distinguish_busy_not_started_from_busy_midway():
    text = " ".join(server_module.INSTRUCTIONS.split())
    assert "CATIA_BUSY: the call never ran" not in text
    assert "CATIA_BUSY with modified=false" in text
    assert "CATIA_BUSY with modified=null" in text
