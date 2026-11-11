"""Live smoke test against a running CATIA V5 or CATIA 3DEXPERIENCE session.

Runs the MCP tools in-process (exactly as an MCP client would call them) on a
throw-away part and checks measurable postconditions against known geometry:
a 100 x 60 x 40 mm block must measure 240000 mm3 and a 100/60/40 bounding
box. That check also settles the volume/area unit convention on
3DEXPERIENCE, which offline tests cannot establish.

Nothing is saved unless --save is passed (on 3DEXPERIENCE, saving writes to
the shared 3DSpace database). The part is left open for inspection.

With --url the same steps go through the running background service
(`catia-mcp serve`, installed by `catia-mcp install`) over Streamable HTTP,
exactly like Claude Code reaches it; that exercises the service, its
timeouts and the image transport end to end.

Steps marked EYES ran without error but their effect cannot be checked from
the tool result (view orientation, which letters carry a frame). At the end
the script asks about each one ("did CATIA show ...? y/n"): a yes turns the
row into PASS, a no into FAIL, Enter leaves it EYES. The answers are stored
in the report (--no-ask skips the questions).

Expected values come from first principles, not from a previous run: the
block is x -50..50, y -30..30, z 0..40 mm; four blind holes of radius 4 are
cut 20 mm deep from z = 0 at (20, 0), (0, 20), (-20, 0), (0, -20); one
vertical corner edge is filleted with radius 2; a boss of radius 10 on the
Z axis is padded 60 mm from z = 0, so 20 mm of it stands proud of the top.
Every failed postcondition says "expected ..., actual ...".

First live run (R428 SP6, 2026-11-10, server 0.4.0): 59 PASS, 5 FAIL. Three
of the FAILs were this script's own mistakes and are fixed here: a fillet on
an edge name listed before the solid changed (the server rightly answered
STALE_TOPOLOGY_TOKEN), a boss that lay entirely inside the block (the
boolean rightly answered FEATURE_NO_EFFECT), and the hard-coded text name
'Text.1' (R428 names a new text 'Text 1').

Tools a server build does not have (UNKNOWN_TOOL) are SKIP rows, so the same
script runs against older servers.

The JSON report is scrubbed by default: user, host and home directory names,
PLM ids, titles, owners, window captions, e-mail addresses and URLs are
replaced with placeholders, and the content a drawing tool returns (texts,
table cells, title block, revision table, notes, BOM) is replaced by its
length (--no-scrub keeps everything). Scrubbing is best effort. Reports stay
out of git either way: this repository is public.

--mock never contacts the 3DEXPERIENCE platform: the platform checks are SKIP
rows there, whatever CATIA_MCP_3DX_* / X3D_* variables the shell holds.

Usage (Windows, CATIA started and, for 3DEXPERIENCE, logged in):
    python scripts/live_smoke_test.py
    python scripts/live_smoke_test.py --drawing --report smoke_report.json
    python scripts/live_smoke_test.py --drawing --plm-type 3DShape   (no 3D Part licence)
    python scripts/live_smoke_test.py --url http://127.0.0.1:8765/mcp  (via the service)
    python scripts/live_smoke_test.py --platform-checks   (also the read-only platform tools)
    python scripts/live_smoke_test.py --platform-only --platform-bom "<title>"   (only those)
    python scripts/live_smoke_test.py --no-ask    (do not ask about the EYES rows)
    python scripts/live_smoke_test.py --mock      (offline: the fake session, no CATIA)
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import getpass
import json
import math
import os
import re
import socket
import sys
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable
from typing import Any

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

BLOCK = (100.0, 60.0, 40.0)
SCRIPT_VERSION = 2
# The four blind holes: radius, depth (cut from z = 0 upwards) and distance of
# their axes from the Z axis.
HOLE_RADIUS, HOLE_DEPTH, HOLE_OFFSET = 4.0, 20.0, 20.0
# One vertical corner edge of the block (40 mm long) is rounded.
FILLET_RADIUS = 2.0
# The boss: a cylinder on the Z axis from z = 0 to z = 60. Radius 10 stays
# clear of the holes (which reach in to 16 mm from the axis); the block ends
# at z = 40, so a 20 mm stub is the only material the boolean can add.
BOSS_RADIUS, BOSS_HEIGHT = 10.0, 60.0
BOSS_PROUD = BOSS_HEIGHT - BLOCK[2]
FILLET_VOLUME = -(4.0 - math.pi) / 4.0 * FILLET_RADIUS**2 * BLOCK[2]
BOSS_ADDED_VOLUME = math.pi * BOSS_RADIUS**2 * BOSS_PROUD
# Faces: block 6 + 4 holes x (wall + floor) + fillet 1 + boss wall + boss top.
FACES_BLOCK = 6
FACES_AFTER_PATTERN = FACES_BLOCK + 4 * 2
FACES_AFTER_FILLET = FACES_AFTER_PATTERN + 1
FACES_AFTER_BOSS = FACES_AFTER_FILLET + 2
# Characters of each tool output kept in the report. The scrubber reads the
# whole output first: a cut JSON document cannot be parsed, and its titles and
# ids would then pass unseen.
OUTPUT_LIMIT = 4000


class _Loop:
    """One event loop on a background thread for the whole run: the HTTP
    client session must live on a single loop, and the in-process server's
    worker thread is reused across calls."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

    def run(self, coro: Awaitable[Any], timeout: float | None = None) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def stop(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)


class InProcess:
    """Tools called on a CATIAMCPServer built in this process."""

    mode = "in-process"

    def __init__(self, platform: str, use_mock: bool = False) -> None:
        from catia_mcp.server import CATIAMCPServer

        self.server = CATIAMCPServer(platform, allow_scripts=True)
        if use_mock:
            from catia_mcp import mock

            mock.install(self.server.connection, mock.Application())
            self.mode = "in-process mock (no CATIA)"

    async def open(self) -> None:
        return None

    async def call(self, name: str, args: dict[str, Any]) -> Any:
        return await self.server.call_tool(name, args)

    async def schemas(self) -> dict[str, dict[str, Any]]:
        """Input schema of every registered tool (listed or not)."""
        return {name: dict(schema) for name, schema in self.server._schemas.items()}

    async def server_info(self) -> dict[str, Any]:
        return pick_server_info(self.server.status())

    def is_3dx(self, _connect_text: str) -> bool:
        return bool(self.server.connection.is_3dx)

    def platform(self, _connect_text: str) -> str:
        return self.server.connection.platform_label

    async def close(self) -> None:
        await self.server.close()


class OverHttp:
    """Tools called through the background service (MCP Streamable HTTP).

    The MCP client's context managers use anyio cancel scopes, which must be
    entered and exited in the same task, so one long-lived task owns the
    session and serves calls from a queue."""

    mode = "http"

    def __init__(self, url: str, token: str | None) -> None:
        self.url = url
        self.headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._queue: asyncio.Queue[tuple[str, dict[str, Any] | None, asyncio.Future] | None] | None = None
        self._task: asyncio.Task | None = None
        self._initialize_version: str | None = None

    async def open(self) -> None:
        self._queue = asyncio.Queue()
        ready: asyncio.Future = asyncio.get_running_loop().create_future()
        self._task = asyncio.create_task(self._serve(ready))
        await ready

    async def _serve(self, ready: asyncio.Future) -> None:
        import httpx
        from mcp import ClientSession

        try:
            async with contextlib.AsyncExitStack() as stack:
                try:  # mcp >= 1.28 renamed the client and takes an httpx client
                    from mcp.client.streamable_http import streamable_http_client

                    # No read timeout: a CATIA call may legitimately take
                    # minutes; the service's CATIA_MCP_CALL_TIMEOUT bounds it.
                    client = await stack.enter_async_context(
                        httpx.AsyncClient(
                            headers=self.headers, timeout=httpx.Timeout(None, connect=10.0)
                        )
                    )
                    streams = await stack.enter_async_context(
                        streamable_http_client(self.url, http_client=client)
                    )
                except ImportError:  # older SDKs
                    from mcp.client.streamable_http import streamablehttp_client

                    streams = await stack.enter_async_context(
                        streamablehttp_client(self.url, headers=self.headers)
                    )
                session = await stack.enter_async_context(ClientSession(streams[0], streams[1]))
                info = await session.initialize()
                server = getattr(info, "serverInfo", None)
                self._initialize_version = getattr(server, "version", None)
                print(
                    f"Connected to {self.url}: {getattr(server, 'name', '?')} "
                    f"{getattr(server, 'version', '?')}"
                )
                ready.set_result(None)
                assert self._queue is not None
                while (item := await self._queue.get()) is not None:
                    name, args, future = item
                    try:
                        if args is None:  # a tools/list request
                            listed = await session.list_tools()
                            future.set_result(
                                {tool.name: dict(tool.inputSchema or {}) for tool in listed.tools}
                            )
                        else:
                            future.set_result(await session.call_tool(name, args))
                    except Exception as e:  # noqa: BLE001
                        future.set_exception(e)
                    except BaseException:
                        # The session's task group was cancelled (service went
                        # away mid-call): resolve the waiting caller, whose
                        # result() has no timeout, before unwinding.
                        future.set_exception(RuntimeError("the HTTP client session ended"))
                        raise
        except BaseException as e:
            if not ready.done():
                ready.set_exception(e if isinstance(e, Exception) else RuntimeError(str(e)))
            else:
                raise

    async def _request(self, name: str, args: dict[str, Any] | None) -> Any:
        assert self._queue is not None and self._task is not None
        if self._task.done():
            raise RuntimeError("the HTTP client session has ended")
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        await self._queue.put((name, args, future))
        return await future

    async def call(self, name: str, args: dict[str, Any]) -> Any:
        return await self._request(name, args)

    async def schemas(self) -> dict[str, dict[str, Any]]:
        """Input schema of every LISTED tool (a core toolset hides the rest;
        tool_schema() then asks catia_find_tools)."""
        return await self._request("tools/list", None)

    async def server_info(self) -> dict[str, Any]:
        """Version and commit of the running service, from its /health probe
        (which never calls CATIA). Loopback only, no proxy."""
        import httpx

        info: dict[str, Any] = {}
        try:
            async with httpx.AsyncClient(
                headers=self.headers, timeout=5.0, trust_env=False
            ) as client:
                response = await client.get(health_url(self.url))
            if response.status_code == 200:
                info = pick_server_info(response.json())
            else:
                info = {"health_error": f"HTTP {response.status_code}"}
        except Exception as e:  # noqa: BLE001 -- the header is best effort
            info = {"health_error": type(e).__name__}
        if not info.get("version") and self._initialize_version:
            info["version"] = self._initialize_version
        return info

    def is_3dx(self, connect_text: str) -> bool:
        return "3DEXPERIENCE" in connect_text

    def platform(self, connect_text: str) -> str:
        if "3DEXPERIENCE" in connect_text:
            return "CATIA 3DEXPERIENCE"
        return "CATIA V5" if "V5" in connect_text else "unknown"

    async def close(self) -> None:
        if self._queue is not None and self._task is not None and not self._task.done():
            await self._queue.put(None)
            await self._task


def health_url(mcp_url: str) -> str:
    """The service's /health probe next to its /mcp endpoint."""
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(mcp_url)
    return urlunsplit((parts.scheme, parts.netloc, "/health", "", ""))


# Only these /health fields go into the report header: the payload also holds
# the window caption and the log path, which name the site and the user.
_SERVER_INFO_KEYS = ("version", "commit", "toolset", "tools", "tools_listed")


def pick_server_info(health: Any) -> dict[str, Any]:
    if not isinstance(health, dict):
        return {}
    return {key: health[key] for key in _SERVER_INFO_KEYS if health.get(key) is not None}


def _text_of(result: Any) -> str:
    parts = [getattr(item, "text", "") for item in (result.content or [])]
    return "\n".join(p for p in parts if p)


def _images_of(result: Any) -> list[Any]:
    return [item for item in (result.content or []) if getattr(item, "type", None) == "image"]


def payload_of(text: str) -> Any:
    """The tool's data whether it answered with a bare JSON document (older
    servers) or with the structured result envelope ({ok, code, data, ...})."""
    data = json.loads(text)
    if isinstance(data, dict) and "ok" in data and isinstance(data.get("data"), dict):
        return data["data"]
    return data


def find_key(data: Any, key: str) -> Any:
    """First value stored under `key` anywhere in a JSON document."""
    if isinstance(data, dict):
        if key in data:
            return data[key]
        for value in data.values():
            found = find_key(value, key)
            if found is not None:
                return found
    elif isinstance(data, list):
        for value in data:
            found = find_key(value, key)
            if found is not None:
                return found
    return None


# ── report scrubbing ──

# Keys whose string values identify a person, a site or its data.
SENSITIVE_KEYS = re.compile(
    r"^(owner|user|login|originator|person|organi[sz]ation|project|collab_?space|"
    r"collaborative_?space|security_?context|tenant|title|v_name|plm_externalid|plm_id|id|"
    r"physical_?id|caption|active_window|windows|part_?number|v_partnumber|ein|"
    r"part_name|document|document_name|drawing_name|product_name|root|parent|"
    r"description|v_description|email|host|url|path|file_path|preview_path|log)$",
    re.IGNORECASE,
)
# "name" is sensitive only next to one of these (a document, not a feature).
_NAME_SIBLINGS = re.compile(
    r"^(title|caption|plm_externalid|plm_id|owner|path|revision|maturity|current|v_name)$",
    re.IGNORECASE,
)
# Values never worth hiding.
_SAFE_VALUE = re.compile(
    r"^(|none|null|true|false|unknown|in_work|released|frozen|obsolete|private|"
    r"part|product|drawing|other|3dx|v5|[a-z]|\d+(\.\d+)?)$",
    re.IGNORECASE,
)
_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "<email>"),
    (re.compile(r"https?://(?!127\.0\.0\.1|localhost)[^\s\"'<>)]+", re.IGNORECASE), "<url>"),
    (re.compile(r"\b[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\b"), "<uuid>"),
    (re.compile(r"\b[0-9A-Fa-f]{32}\b"), "<hex32>"),
    # PLM ids embed the tenant id (one to three letters, then digits) or a
    # plain number: prd-R1132100123456-00012345, 3sh-AB000012345-00012345.
    (re.compile(r"\b[A-Za-z0-9]{2,6}-[A-Z]{0,3}\d{6,}-\d{4,}\b"), "<plm-id>"),
    (re.compile(r"\b[A-Z]{1,3}\d{9,}\b"), "<tenant>"),
    (re.compile(r"(?i)([A-Z]:\\+Users\\+)[^\\\"'\s]+"), r"\1<user>"),
    (re.compile(r"(/(?:Users|home)/)[^/\"'\s]+"), r"\1<user>"),
    (re.compile(r"(?<![\d.])\d{10,}(?![\d.])"), "<digits>"),
)

# Drawing tools return the drawing's CONTENT: free text that no key list or
# pattern can recognise (a title block, general notes, a BOM). In their
# results every string is replaced by its length unless it is structure.
_DRAWING_TOOL = re.compile(r"^catia_drawing_")
# Everything beneath these keys is content, whatever its own key is.
_DRAWING_CONTENT_KEYS = re.compile(
    r"^(text|old_text|new_text|previous_text|substring|raw|value|values|content|contents|"
    r"cells|rows|fields|title_block|revision_table|revisions|notes|note|bom|annotations|"
    r"detail|details|layouts|sources|label|labels|description)$",
    re.IGNORECASE,
)
# Outside content, strings under these keys say where and how, not what.
_DRAWING_STRUCTURE_KEYS = re.compile(
    r"^(name|view|view_name|sheet|sheet_name|text_name|table_name|role|kind|type|frame|"
    r"anchor|paper_size|orientation|projection|coords|enum_source|font_name|status|"
    r"standard|unit|units|mode|direction|plane|code|tool|operation_id)$",
    re.IGNORECASE,
)
# A quoted token in a message that is a CATIA default name (Text.7), an
# identifier with an underscore (text_name, param_N) or a lower-case word.
_QUOTED = re.compile(r"'([^'\n]{1,400})'")
_QUOTED_NAME = re.compile(r"^(?:[A-Za-z]+\.\d+|[A-Za-z0-9]*_[A-Za-z0-9_]*|[a-z][a-z0-9]*)$")
_NOT_JSON = object()


def _parse_json(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return _NOT_JSON


def _machine_strings() -> list[tuple[str, str]]:
    def safe(fn: Callable[[], str]) -> str:
        try:
            return fn() or ""
        except Exception:  # noqa: BLE001
            return ""

    pairs = [
        (os.path.expanduser("~"), "<home>"),
        (os.environ.get("USERNAME") or os.environ.get("USER") or "", "<user>"),
        (safe(getpass.getuser), "<user>"),
        (os.environ.get("CATIA_MCP_USER") or "", "<user>"),
        (os.environ.get("COMPUTERNAME") or "", "<host>"),
        (safe(socket.gethostname), "<host>"),
        (os.environ.get("USERDOMAIN") or "", "<domain>"),
        (os.environ.get("USERDNSDOMAIN") or "", "<domain>"),
    ]
    return [(value, label) for value, label in pairs if len(value) >= 3 and value not in ("~", "/")]


class Scrubber:
    """Replaces identifying strings in a smoke report with placeholders.

    Four passes: the content of drawing-tool results (texts, table cells,
    title block, notes, BOM: replaced by <text:N chars>), values found under
    sensitive JSON keys anywhere in the tool outputs (each distinct value
    gets a stable placeholder such as <title-2>, so repeated references stay
    recognisable), this machine's user / host / home strings, and patterns
    (e-mail, URL, PLM id, tenant id, uuid, Windows user directory, long digit
    runs). Strings containing one of the `keep` markers (the smoke run's own
    object names) are left alone."""

    def __init__(self, keep: tuple[str, ...] = ()) -> None:
        self.keep = tuple(k for k in keep if k)
        self.learned: dict[str, str] = {}
        self._counters: dict[str, int] = {}
        self.drawing_strings_redacted = 0

    def _kept(self, value: str) -> bool:
        return any(marker in value for marker in self.keep)

    def _learn_value(self, key: str, value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                self._learn_value(key, item)
            return
        if not isinstance(value, str):
            return
        text = value.strip()
        if len(text) < 3 or _SAFE_VALUE.match(text) or self._kept(text) or text in self.learned:
            return
        label = key.lower()
        self._counters[label] = self._counters.get(label, 0) + 1
        self.learned[text] = f"<{label}-{self._counters[label]}>"

    def learn(self, data: Any) -> None:
        if isinstance(data, dict):
            named_document = any(_NAME_SIBLINGS.match(str(k)) for k in data)
            for key, value in data.items():
                if SENSITIVE_KEYS.match(str(key)) or (named_document and str(key).lower() == "name"):
                    self._learn_value(str(key), value)
                self.learn(value)
        elif isinstance(data, list):
            for item in data:
                self.learn(item)

    def learn_text(self, text: str) -> bool:
        """Learn from a tool output. False when the output looks like JSON
        but cannot be read, i.e. the key-based pass saw nothing of it; prose
        is not JSON and has no keys to learn from."""
        data = _parse_json(text)
        if data is _NOT_JSON:
            return not text.lstrip().startswith(("{", "["))
        self.learn(data)
        return True

    # ── drawing content ──

    def _shape(self, value: str, found: list[str]) -> str:
        self.drawing_strings_redacted += 1
        found.append(value)
        return f"<text:{len(value)} chars>"

    def _redact_drawing(self, data: Any, key: str, in_content: bool, found: list[str]) -> Any:
        if isinstance(data, dict):
            return {
                name: self._redact_drawing(
                    value, str(name), in_content or bool(_DRAWING_CONTENT_KEYS.match(str(name))), found
                )
                for name, value in data.items()
            }
        if isinstance(data, list):
            return [self._redact_drawing(item, key, in_content, found) for item in data]
        if not isinstance(data, str) or self._kept(data):
            return data
        if in_content:
            # Even a number is content here (a part number in a BOM cell).
            return data if len(data.strip()) < 3 else self._shape(data, found)
        if _DRAWING_STRUCTURE_KEYS.match(key) or _SAFE_VALUE.match(data.strip()):
            return data
        return self._shape(data, found)

    def _redact_quoted(self, text: str, found: list[str]) -> str:
        def replace(match: re.Match[str]) -> str:
            quoted = match.group(1)
            if self._kept(quoted) or _QUOTED_NAME.match(quoted) or quoted.startswith("<text:"):
                return match.group(0)
            return f"'{self._shape(quoted, found)}'"

        return _QUOTED.sub(replace, text)

    def _redact_message(self, data: Any, secrets: list[str], found: list[str]) -> Any:
        """Strings around a drawing result (message, warnings, diagnostics):
        the content redacted from the data, and anything else they quote."""
        if isinstance(data, dict):
            return {name: self._redact_message(value, secrets, found) for name, value in data.items()}
        if isinstance(data, list):
            return [self._redact_message(item, secrets, found) for item in data]
        if not isinstance(data, str):
            return data
        for secret in secrets:
            data = data.replace(secret, f"<text:{len(secret)} chars>")
        return self._redact_quoted(data, found)

    def drawing_output(self, text: str) -> str:
        """A drawing tool's output with its content replaced by lengths."""
        found: list[str] = []
        document = _parse_json(text)
        if document is _NOT_JSON:
            return self._redact_quoted(text, found)
        if isinstance(document, dict) and "ok" in document and "data" in document:
            data = self._redact_drawing(document["data"], "data", False, found)
            secrets = sorted({s for s in found if len(s.strip()) >= 3}, key=len, reverse=True)
            document = {
                name: data if name == "data" else self._redact_message(value, secrets, found)
                for name, value in document.items()
            }
        else:
            document = self._redact_drawing(document, "", False, found)
        return json.dumps(document, ensure_ascii=False)

    def output(self, tool: str, text: str) -> str:
        """One row's tool output, scrubbed (the whole output, before it is cut)."""
        if text and _DRAWING_TOOL.match(tool):
            text = self.drawing_output(text)
        return self.text(text)

    def text(self, value: str) -> str:
        if not value:
            return value
        protected: dict[str, str] = {}
        for index, marker in enumerate(self.keep):
            for token in set(re.findall(rf"[\w.-]*{re.escape(marker)}[\w.-]*", value)):
                sentinel = f"\x00{index}:{len(protected)}\x00"
                protected[sentinel] = token
                value = value.replace(token, sentinel)
        for original, placeholder in sorted(self.learned.items(), key=lambda pair: -len(pair[0])):
            value = value.replace(original, placeholder)
            escaped = json.dumps(original)[1:-1]
            if escaped != original:
                value = value.replace(escaped, placeholder)
        for original, placeholder in sorted(set(_machine_strings()), key=lambda pair: -len(pair[0])):
            value = re.sub(re.escape(original), placeholder, value, flags=re.IGNORECASE)
            escaped = json.dumps(original)[1:-1]
            if escaped != original:
                value = value.replace(escaped, placeholder)
        for pattern, placeholder in _PATTERNS:
            value = pattern.sub(placeholder, value)
        for sentinel, token in protected.items():
            value = value.replace(sentinel, token)
        return value

    def value(self, data: Any) -> Any:
        if isinstance(data, str):
            return self.text(data)
        if isinstance(data, list):
            return [self.value(item) for item in data]
        if isinstance(data, dict):
            return {key: self.value(item) for key, item in data.items()}
        return data


def scrub_report(report: dict[str, Any], keep: tuple[str, ...]) -> dict[str, Any]:
    """A scrubbed copy of a smoke report (see Scrubber)."""
    scrubber = Scrubber(keep)
    rows = [row for row in report.get("results", []) if isinstance(row, dict)]
    unparsed = 0
    for row in rows:
        if not scrubber.learn_text(str(row.get("output", ""))):
            unparsed += 1
        scrubber.learn(row.get("args", {}))
    cleaned: dict[str, Any] = {}
    for name, value in report.items():
        if name in ("server", "script"):
            # Version, commit hash and tool counts: nothing to scrub, and a
            # commit hash must not be mistaken for a digit run.
            cleaned[name] = value
            continue
        if name != "results":
            cleaned[name] = scrubber.value(value)
            continue
        cleaned[name] = []
        for row in rows:
            scrubbed_row = {}
            for field, content in row.items():
                if field == "output" and isinstance(content, str):
                    # Scrub the whole output, then cut it.
                    scrubbed_row[field] = scrubber.output(str(row.get("tool", "")), content)[:OUTPUT_LIMIT]
                else:
                    scrubbed_row[field] = scrubber.value(content)
            cleaned[name].append(scrubbed_row)
    note = (
        "Best effort: titles, ids, owners, captions, user/host names, e-mail addresses "
        "and URLs were replaced with placeholders, and the content of drawing-tool results "
        "(texts, table cells, title block, notes, BOM) by its length. Skim the file before "
        "sharing it, and never commit it to the repository."
    )
    if unparsed:
        note += (
            f" WARNING: {unparsed} output(s) looked like JSON but could not be read "
            "(unparsed_outputs), so titles and ids in them were only matched by pattern: "
            "read those rows before sharing."
        )
    cleaned["scrubbed"] = {
        "enabled": True,
        "values_replaced": len(scrubber.learned),
        "drawing_strings_redacted": scrubber.drawing_strings_redacted,
        "unparsed_outputs": unparsed,
        "note": note,
    }
    return cleaned


def cut_outputs(report: dict[str, Any]) -> dict[str, Any]:
    """A copy of an unscrubbed report with each output cut to OUTPUT_LIMIT."""
    cut = dict(report)
    cut["results"] = [
        {**row, "output": row["output"][:OUTPUT_LIMIT]} if isinstance(row.get("output"), str) else row
        for row in report.get("results", [])
    ]
    return cut


# ── adaptive arguments for tools whose schema this script reads at run time ──

Shape = tuple[str, tuple[float, ...]]


def _variants(items: dict[str, Any]) -> list[dict[str, Any]]:
    options = items.get("oneOf") or items.get("anyOf")
    return [o for o in options if isinstance(o, dict)] if options else [items]


def _entity(variant: dict[str, Any], kind: str, values: tuple[float, ...]) -> dict[str, Any] | None:
    properties = variant.get("properties") or {}
    entity: dict[str, Any] = {}
    for name, spec in properties.items():
        if not isinstance(spec, dict):
            continue
        if spec.get("const") == kind or kind in (spec.get("enum") or []):
            entity[name] = kind
            break
    else:
        tagged = [n for n in ("type", "kind", "shape", "entity") if n in properties]
        if tagged and (properties[tagged[0]].get("const") or properties[tagged[0]].get("enum")):
            return None  # this variant is for another kind of entity
        if tagged:
            entity[tagged[0]] = kind
    names = set(properties)
    if kind == "line":
        x1, y1, x2, y2 = values
        if {"x1", "y1", "x2", "y2"} <= names:
            entity.update(x1=x1, y1=y1, x2=x2, y2=y2)
        elif {"start", "end"} <= names:
            entity.update(start=[x1, y1], end=[x2, y2])
        elif {"from", "to"} <= names:
            entity.update({"from": [x1, y1], "to": [x2, y2]})
        elif "points" in names:
            entity["points"] = [[x1, y1], [x2, y2]]
        else:
            return None
    elif kind == "circle":
        cx, cy, radius = values
        if {"cx", "cy", "radius"} <= names:
            entity.update(cx=cx, cy=cy, radius=radius)
        elif {"center", "radius"} <= names:
            entity.update(center=[cx, cy], radius=radius)
        elif {"x", "y", "radius"} <= names:
            entity.update(x=cx, y=cy, radius=radius)
        else:
            return None
    else:
        return None
    return entity


def build_sketch_draw_args(schema: dict[str, Any], shapes: list[Shape], plane: str = "xy") -> dict[str, Any] | None:
    """Arguments for catia_sketch_draw built from its input schema, or None
    when the schema has a shape this script does not understand (then pass
    the arguments yourself with --sketch-draw-args)."""
    properties = schema.get("properties") or {}
    array_key = next(
        (k for k, spec in properties.items() if isinstance(spec, dict) and spec.get("type") == "array"),
        None,
    )
    if array_key is None:
        return None
    items = properties[array_key].get("items")
    if not isinstance(items, dict):
        return None
    entities = []
    for kind, values in shapes:
        built = next(
            (e for e in (_entity(v, kind, values) for v in _variants(items)) if e is not None), None
        )
        if built is None:
            return None
        entities.append(built)
    args: dict[str, Any] = {array_key: entities}
    if "plane" in properties:
        args["plane"] = plane
    missing = set(schema.get("required") or []) - set(args)
    return None if missing else args


def find_tool_schema(data: Any, name: str) -> dict[str, Any] | None:
    """The input schema of `name` inside a catia_find_tools result."""
    if isinstance(data, dict):
        if data.get("name") == name:
            for key in ("inputSchema", "input_schema", "schema"):
                if isinstance(data.get(key), dict):
                    return data[key]
        for value in data.values():
            found = find_tool_schema(value, name)
            if found is not None:
                return found
    elif isinstance(data, list):
        for value in data:
            found = find_tool_schema(value, name)
            if found is not None:
                return found
    return None


class Runner:
    def __init__(self, backend: InProcess | OverHttp, loop: _Loop) -> None:
        self.backend = backend
        self.loop = loop
        self.rows: list[dict[str, Any]] = []
        self._schemas: dict[str, dict[str, Any]] | None = None

    def tool_schema(self, name: str) -> dict[str, Any] | None:
        """Input schema of a tool: from tools/list, else from
        catia_find_tools (a core toolset does not list every tool)."""
        if self._schemas is None:
            try:
                self._schemas = self.loop.run(self.backend.schemas(), timeout=60)
            except Exception:  # noqa: BLE001
                self._schemas = {}
        if name in self._schemas:
            return self._schemas[name]
        try:
            result = self.loop.run(
                self.backend.call("catia_find_tools", {"query": name, "include_schemas": True})
            )
            if result.isError:
                return None
            schema = find_tool_schema(json.loads(_text_of(result)), name)
        except Exception:  # noqa: BLE001
            return None
        if schema is not None:
            self._schemas[name] = schema
        return schema

    def skip(self, name: str, note: str) -> None:
        """Record a step that was not run."""
        self.rows.append(
            {"tool": name, "args": {}, "ok": False, "status": "SKIP", "seconds": 0.0,
             "note": note, "output": ""}
        )
        print(f"[SKIP] {name} {note}")

    def fail(self, name: str, note: str, args: dict[str, Any] | None = None) -> None:
        """Record a step that could not be attempted because an earlier one
        did not deliver what it needs (never a silent omission)."""
        self.rows.append(
            {"tool": name, "args": args or {}, "ok": False, "status": "FAIL", "seconds": 0.0,
             "note": note, "output": ""}
        )
        print(f"[FAIL] {name} {note}")

    def call(
        self,
        name: str,
        args: dict[str, Any] | None = None,
        check: Callable[[str], str | None] | None = None,
        allow_unsupported: bool = False,
        check_result: Callable[[Any], str | None] | None = None,
        eyes: str | None = None,
        expect_code: str | None = None,
        skip_codes: dict[str, str] | None = None,
        verified_by: Callable[[str], str | None] | None = None,
    ) -> tuple[bool, str]:
        """Run one tool and record a row. Never raises: a transport or
        server exception is a FAIL row, so one broken step cannot end the
        run. `check` gets the text, `check_result` the whole CallToolResult
        (for image content). `eyes` marks a step whose effect only a human
        can confirm in the CATIA window. `expect_code` makes a failure with
        that code the PASS condition (a refusal the step is there to see);
        `skip_codes` maps failure codes to the reason they are a SKIP.
        `verified_by` reads the result of an `eyes` step: when it returns a
        note, the tool proved the effect itself and the row is a PASS."""
        started = time.perf_counter()
        code = None
        try:
            result = self.loop.run(self.backend.call(name, args or {}))
        except Exception as e:  # noqa: BLE001
            result = None
            text = f"{type(e).__name__}: {e}"
            ok = False
        else:
            text = _text_of(result)
            ok = not result.isError
            if result.isError:
                code = (result.structuredContent or {}).get("code")
                if code is None:
                    match = re.search(r'"code": ?"([A-Z_]+)"', text)
                    code = match.group(1) if match else None
        note = ""
        if ok and (check is not None or check_result is not None):
            try:
                if check is not None:
                    note = check(text) or ""
                if check_result is not None:
                    note = " ".join(filter(None, [note, check_result(result) or ""]))
            except AssertionError as e:
                ok, note = False, f"postcondition failed: {e}"
            except Exception as e:  # noqa: BLE001
                ok, note = False, f"postcondition error: {type(e).__name__}: {e}"
        if code == "FEATURE_NO_EFFECT":
            note = "expected the feature to change the solid, actual: FEATURE_NO_EFFECT"
        if expect_code is not None and result is not None:
            if code == expect_code:
                ok, note = True, f"refused with {expect_code} as expected"
            elif ok:
                ok, note = False, f"expected the refusal {expect_code}, actual: the call succeeded"
            else:
                note = f"expected the refusal {expect_code}, actual: {code or 'an uncoded error'}"
        status = "PASS" if ok else "FAIL"
        if not ok and allow_unsupported and code == "UNSUPPORTED_CAPABILITY":
            status, note = "SKIP", "unsupported on this platform (expected)"
        if not ok and code == "UNKNOWN_TOOL":
            status, note = "SKIP", "tool not in this server build"
        if not ok and skip_codes and code in skip_codes:
            status, note = "SKIP", skip_codes[code]
        proof = None
        if ok and eyes and verified_by is not None:
            try:
                proof = verified_by(text)
            except Exception:  # noqa: BLE001 -- no proof: a human looks
                proof = None
        if ok and eyes and proof:
            note = " ".join(filter(None, [note, proof]))
        elif ok and eyes:
            status, note = "EYES", " ".join(filter(None, [note, f"check in CATIA: {eyes}"]))
        row = {
            "tool": name,
            "args": args or {},
            "ok": ok,
            "status": status,
            "seconds": round(time.perf_counter() - started, 2),
            "note": note,
            # Whole: the report writer scrubs it first and cuts it after.
            "output": text,
        }
        if code:
            row["code"] = code
        if status == "EYES":
            row["eyes"] = eyes
        if result is not None:
            images = _images_of(result)
            if images:
                row["images"] = [
                    {"mimeType": i.mimeType, "base64_chars": len(i.data or "")} for i in images
                ]
        self.rows.append(row)
        print(f"[{status}] {name} {json.dumps(args or {})[:80]} {note}")
        if status == "FAIL":
            print("       " + text.replace("\n", "\n       ")[:1200])
        return ok, text


def check_volume(text: str) -> str:
    volume = find_key(payload_of(text), "volume_mm3")
    expected = BLOCK[0] * BLOCK[1] * BLOCK[2]
    assert isinstance(volume, (int, float)), f"expected a volume of {expected} mm3, actual {volume!r}"
    ratio = volume / expected
    assert abs(ratio - 1) < 0.01, (
        f"expected a volume of {expected} mm3, actual {volume} (ratio {ratio:g}; 1e-9 or 1e9 "
        "means the unit convention differs on this platform)"
    )
    return f"volume {volume:.1f} mm3 OK"


def check_removed(text: str) -> str:
    assert "removed" in text.lower(), (
        "expected the result to report removed material, actual: no removal reported"
    )
    return "material removed"


def check_volume_delta(expected: float, what: str, tolerance: float = 0.02):
    """The feature's own before/after measurement (effects.volume_delta_mm3)
    against the value computed from the geometry. A result that carries no
    delta (older servers) passes with a note."""

    def check(text: str) -> str:
        try:
            delta = find_key(payload_of(text), "volume_delta_mm3")
        except ValueError:
            delta = None
        if not isinstance(delta, (int, float)):
            return "no volume_delta_mm3 in the result (not checked)"
        assert abs(delta - expected) <= max(abs(expected) * tolerance, 0.5), (
            f"expected a volume change of {expected:+.1f} mm3 ({what}), actual {delta:+.1f} mm3"
        )
        return f"volume {delta:+.1f} mm3 OK ({what})"

    return check


def cells_of(text: str) -> list[dict[str, Any]] | None:
    """The faces / edges a listing tool returned: data.cells (0.4.0), or the
    older 'faces' / 'edges' keys, or a bare list."""
    try:
        data = payload_of(text)
    except ValueError:
        return None
    if isinstance(data, dict):
        data = next(
            (data[key] for key in ("cells", "faces", "edges") if isinstance(data.get(key), list)),
            None,
        )
    if not isinstance(data, list):
        return None
    return [cell for cell in data if isinstance(cell, dict)]


def cell_ref(cell: dict[str, Any]) -> str | None:
    """What to pass back to a tool for this cell: its token, else its name."""
    for key in ("token", "name"):
        value = cell.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _parallel(direction: Any, axis: tuple[float, float, float]) -> bool:
    if not isinstance(direction, (list, tuple)) or len(direction) != 3:
        return False
    try:
        dot = sum(float(a) * b for a, b in zip(direction, axis))
        norm = math.sqrt(sum(float(a) ** 2 for a in direction))
    except (TypeError, ValueError):
        return False
    return norm > 0 and abs(abs(dot) / norm - 1.0) < 1e-3


def pick_edge(
    cells: list[dict[str, Any]] | None, axis: tuple[float, float, float] = (0.0, 0.0, 1.0)
) -> dict[str, Any] | None:
    """The straight edge parallel to `axis` that is longest; the lowest
    index wins a tie. On the smoke block that is one of the four vertical
    corner edges (40 mm), whichever units the lengths are reported in, and
    never a 20 mm seam of a hole."""
    candidates = [
        cell for cell in cells or []
        if cell.get("type") == "line"
        and _parallel(cell.get("direction"), axis)
        and isinstance(cell.get("length_mm"), (int, float))
        and cell_ref(cell)
    ]
    if not candidates:
        return None
    return min(
        candidates,
        key=lambda cell: (-round(float(cell["length_mm"]), 3), cell.get("index") or 0),
    )


def check_block_edges(text: str) -> str:
    """The untouched block has 12 straight edges: 4 each of 100, 60 and 40 mm.
    (The first live run of 0.4.0 reported them 1000 times too long.)"""
    cells = cells_of(text)
    assert cells is not None, "expected a list of edges under data.cells, actual: none found"
    assert len(cells) == 12, f"expected 12 edges on the block, actual {len(cells)}"
    lengths = [cell.get("length_mm") for cell in cells]
    if not all(isinstance(length, (int, float)) for length in lengths):
        return "12 edges (no length_mm in the listing; lengths not checked)"
    got = sorted(round(float(length), 3) for length in lengths)
    expected = sorted([BLOCK[2]] * 4 + [BLOCK[1]] * 4 + [BLOCK[0]] * 4)
    assert all(abs(a - b) < 0.01 for a, b in zip(got, expected)), (
        f"expected edge lengths 4 x {BLOCK[2]:g}, 4 x {BLOCK[1]:g} and 4 x {BLOCK[0]:g} mm, "
        f"actual {sorted(set(got))} (a factor of 1000 is a unit error in the server)"
    )
    return "12 edges, lengths 40 / 60 / 100 mm OK"


def _near(got: Any, expected: tuple[float, ...], tolerance: float) -> bool:
    if not isinstance(got, (list, tuple)) or len(got) != len(expected):
        return False
    try:
        return all(abs(float(a) - b) <= tolerance for a, b in zip(got, expected))
    except (TypeError, ValueError):
        return False


def find_face(
    cells: list[dict[str, Any]], kind: str, centroid: tuple[float, float, float],
    area: float, tolerance: float = 0.1, area_tolerance: float = 0.5,
) -> dict[str, Any] | None:
    for cell in cells:
        if (
            cell.get("type") == kind
            and _near(cell.get("centroid_mm"), centroid, tolerance)
            and isinstance(cell.get("area_mm2"), (int, float))
            and abs(float(cell["area_mm2"]) - area) <= area_tolerance
        ):
            return cell
    return None


def check_face_count(expected: int, why: str, tolerated: dict[int, str] | None = None):
    """Exactly `expected` faces (computed from the features built so far)."""

    def check(text: str) -> str:
        cells = cells_of(text)
        assert cells is not None, "expected a list of faces under data.cells, actual: none found"
        if tolerated and len(cells) in tolerated:
            return f"{len(cells)} faces ({tolerated[len(cells)]}; first principles say {expected})"
        assert len(cells) == expected, f"expected {expected} faces ({why}), actual {len(cells)}"
        return f"{len(cells)} faces OK"

    return check


def topology_timing_note(text: str) -> str:
    """Where a face / edge listing spent its time, from the server's
    'topology_timing' diagnostics entry (absent on older servers). Kept in
    the row's note because long outputs are cut before their diagnostics."""
    try:
        document = json.loads(text)
    except ValueError:
        return ""
    diagnostics = document.get("diagnostics") if isinstance(document, dict) else None
    entry = next(
        (d for d in diagnostics or [] if isinstance(d, dict) and d.get("kind") == "topology_timing"),
        None,
    )
    if entry is None:
        return ""
    parts = [
        f"{key[:-3]} {entry[key]:g} ms"
        for key in ("search_ms", "enumerate_ms", "describe_ms", "unit_check_ms", "orient_ms", "total_ms")
        if isinstance(entry.get(key), (int, float))
    ]
    if entry.get("cached"):
        parts.append("served from the cache")
    unit = entry.get("length_unit")
    if isinstance(unit, dict) and "verified" in unit:
        parts.append(
            f"length unit raw {unit.get('raw_unit')} "
            + ("cross-checked" if unit.get("verified") else "NOT cross-checked")
        )
    return "timing: " + ", ".join(parts) if parts else ""


def with_timing(check: Callable[[str], str | None]) -> Callable[[str], str]:
    """`check`, with the listing's per-phase timing appended to its note."""

    def checked(text: str) -> str:
        note = check(text) or ""
        return "; ".join(filter(None, [note, topology_timing_note(text)]))

    return checked


def check_final_solid(text: str) -> str:
    """After the boolean: the face count, the boss faces and the hole radii.

    New faces: the boss wall (cylinder, z 40..60, centroid on its axis at
    z = 50, area 2 pi r h) and the boss top (disc at z = 60, area pi r^2).
    The block's top face keeps its centroid on the Z axis within a few
    microns (a disc is removed around the axis, a 0.86 mm2 corner sliver by
    the fillet)."""
    note = check_face_count(
        FACES_AFTER_BOSS,
        "block 6 + 4 holes x 2 + fillet 1 + boss wall and top 2",
        tolerated={
            FACES_AFTER_BOSS + 1: (
                "one more than expected: CATIA kept the boss's bottom disc at z = 0 as "
                "its own face instead of merging it into the block's bottom face"
            )
        },
    )(text)
    cells = cells_of(text) or []
    if not any("centroid_mm" in cell and "area_mm2" in cell for cell in cells):
        return note + " (no centroids / areas in the listing; faces not checked one by one)"
    top_z = BLOCK[2] + BOSS_PROUD
    wall_area = 2 * math.pi * BOSS_RADIUS * BOSS_PROUD
    disc_area = math.pi * BOSS_RADIUS**2
    wall = find_face(cells, "cylinder", (0.0, 0.0, BLOCK[2] + BOSS_PROUD / 2), wall_area)
    assert wall is not None, (
        f"expected a cylinder face of {wall_area:.1f} mm2 centred at (0, 0, "
        f"{BLOCK[2] + BOSS_PROUD / 2:g}) (the boss above the block), actual: none; cylinders "
        f"listed: {[(c.get('centroid_mm'), c.get('area_mm2')) for c in cells if c.get('type') == 'cylinder']}"
    )
    top = find_face(cells, "plane", (0.0, 0.0, top_z), disc_area)
    assert top is not None, (
        f"expected a plane face of {disc_area:.1f} mm2 at (0, 0, {top_z:g}) (the boss top), "
        f"actual: none; highest face centroid z = "
        f"{max((c.get('centroid_mm') or [0, 0, 0])[2] for c in cells):g}"
    )
    block_top_area = BLOCK[0] * BLOCK[1] - disc_area - (4.0 - math.pi) / 4.0 * FILLET_RADIUS**2
    block_top = find_face(cells, "plane", (0.0, 0.0, BLOCK[2]), block_top_area, tolerance=0.05)
    assert block_top is not None, (
        f"expected the block's top face at z = {BLOCK[2]:g} with {block_top_area:.1f} mm2 "
        "(6000 minus the boss disc and the fillet corner), actual: no such face"
    )
    notes = [note, "boss wall, boss top and block top found"]
    # Radii (the first live run of 0.4.0 reported them 1000 times too large).
    hole_area = 2 * math.pi * HOLE_RADIUS * HOLE_DEPTH
    holes = [
        cell for cell in cells
        if cell.get("type") == "cylinder"
        and isinstance(cell.get("area_mm2"), (int, float))
        and abs(float(cell["area_mm2"]) - hole_area) <= 0.5
    ]
    assert len(holes) == 4, (
        f"expected 4 hole walls of {hole_area:.1f} mm2 each, actual {len(holes)}"
    )
    measured = [(HOLE_RADIUS, cell.get("radius_mm")) for cell in holes]
    measured.append((BOSS_RADIUS, wall.get("radius_mm")))
    if all(isinstance(got, (int, float)) for _want, got in measured):
        wrong = [(want, got) for want, got in measured if abs(float(got) - want) > 0.01]
        assert not wrong, (
            f"expected radius_mm {HOLE_RADIUS:g} on the holes and {BOSS_RADIUS:g} on the boss, "
            f"actual {sorted({round(float(got), 3) for _want, got in measured})} "
            "(a factor of 1000 is a unit error in the server)"
        )
        notes.append("radii 4 / 10 mm OK")
    return ", ".join(notes)


def feature_name(text: str, default: str) -> str:
    try:
        named = find_key(payload_of(text), "feature") or find_key(payload_of(text), "name")
        if isinstance(named, str) and named:
            return named
    except ValueError:
        pass
    match = re.search(r"'([^']+)'", text)
    return match.group(1) if match else default


def text_name_of(text: str, default: str | None = "Text.1") -> str | None:
    """Name of the drawing text a catia_drawing_add_text result reports:
    data.name (R428 names a new text 'Text 1', with a space; V5 'Text.1'),
    or data.text_name. Never assume the name: the first live run did, and
    both follow-up steps failed with OBJECT_NOT_FOUND."""
    try:
        data = payload_of(text)
        if isinstance(data, dict):
            for key in ("text_name", "name"):
                named = data.get(key)
                if isinstance(named, str) and named:
                    return named
            named = find_key(data, "text_name")
            if isinstance(named, str) and named:
                return named
    except ValueError:
        pass
    match = re.search(r"\b(?:Text|Texte)[ .]\d+\b", text)
    return match.group(0) if match else default


def check_bbox(text: str) -> str:
    dims = find_key(payload_of(text), "dimensions")
    got = sorted([dims["length_x"], dims["length_y"], dims["length_z"]])
    assert all(abs(a - b) < 0.01 for a, b in zip(got, sorted(BLOCK))), (
        f"expected a bounding box of {sorted(BLOCK)} mm, actual {got}"
    )
    return f"bbox {got} OK"


def check_distance(expected: float):
    def check(text: str) -> str:
        got = None
        try:
            value = find_key(payload_of(text), "distance_mm")
            got = float(value) if isinstance(value, (int, float)) else None
        except ValueError:
            pass
        if got is None:
            match = re.search(r": ([-\d.]+) mm", text)
            assert match, f"expected a distance of {expected} mm, actual: no distance in the result"
            got = float(match.group(1))
        assert abs(got - expected) < 0.01, f"expected a distance of {expected} mm, actual {got} mm"
        return f"distance {got} mm OK"

    return check


def check_faces(minimum: int):
    def check(text: str) -> str:
        faces = cells_of(text)
        assert faces is not None, (
            f"expected at least {minimum} faces under data.cells, actual: no face list in the result"
        )
        assert len(faces) >= minimum, f"expected at least {minimum} faces, actual {len(faces)}"
        return f"{len(faces)} faces"

    return check


def check_image(result: Any) -> str:
    images = _images_of(result)
    assert images, "expected the screenshot as MCP image content, actual: no image in the result"
    image = images[0]
    mime = getattr(image, "mimeType", "") or ""
    assert mime.startswith("image/"), f"expected an image/* content type, actual {mime!r}"
    raw = base64.b64decode(image.data or "")
    assert len(raw) > 1000, f"expected an image of more than 1000 bytes, actual {len(raw)} bytes"
    return f"{mime} {len(raw) // 1024} KB"


def check_python_result(text: str) -> str:
    value = payload_of(text).get("result")
    assert isinstance(value, str) and value, f"expected the part name as result, actual {value!r}"
    return "part().Name returned a name"


def check_search_hits(text: str) -> str:
    assert "AddNewPad" in text, "expected a hit mentioning AddNewPad, actual: none"
    return "AddNewPad found"


def check_model_state(expected_volume: float | None):
    def check(text: str) -> str:
        state = payload_of(text)
        assert isinstance(state, dict) and state, "expected a model state, actual: empty result"
        notes = [f"kind {state.get('kind')}"]
        if expected_volume is not None:
            volume = state.get("volume_mm3")
            assert isinstance(volume, (int, float)), (
                f"expected volume_mm3 = {expected_volume}, actual {volume!r}"
            )
            assert abs(volume / expected_volume - 1) < 0.01, (
                f"expected a volume of {expected_volume} mm3, actual {volume} mm3"
            )
            notes.append(f"volume {volume:.1f} mm3 OK")
        if state.get("fingerprint"):
            notes.append("fingerprint present")
        return ", ".join(notes)

    return check


def check_mentions(needle: str):
    def check(text: str) -> str:
        assert needle in text, f"expected the result to mention {needle}, actual: it does not"
        return f"{needle} found"

    return check


def check_batch(text: str) -> str:
    data = payload_of(text)
    steps = find_key(data, "steps") or find_key(data, "results")
    assert isinstance(steps, list) and steps, (
        "expected per-step results in the batch result, actual: none"
    )
    failed = [s for s in steps if isinstance(s, dict) and s.get("ok") is False]
    assert not failed, (
        f"expected all {len(steps)} batch steps to succeed, actual {len(failed)} failed: "
        + "; ".join(f"step {s.get('index')} {s.get('tool')}: {s.get('code')}" for s in failed)[:300]
    )
    return f"{len(steps)} steps ok"


def check_not_blocked(text: str) -> str:
    state = payload_of(text)
    if state.get("supported") is False:
        return "UI state is not supported on this OS"
    assert not state.get("blocked"), (
        "expected no blocking dialog, actual: catia_get_ui_state reports one"
    )
    return f"{len(state.get('dialogs') or [])} dialog(s), not blocked"


def summary_table(rows: list[dict[str, Any]]) -> str:
    """One line per tool: how often it passed, failed, was skipped or needs eyes."""
    order: list[str] = []
    counts: dict[str, dict[str, int]] = {}
    for row in rows:
        if row["tool"] not in counts:
            order.append(row["tool"])
            counts[row["tool"]] = {"PASS": 0, "FAIL": 0, "SKIP": 0, "EYES": 0}
        counts[row["tool"]][row["status"]] += 1
    width = max([len(t) for t in order] + [4])
    lines = [f"{'tool'.ljust(width)}  PASS  FAIL  SKIP  EYES", "-" * (width + 26)]
    for tool in order:
        c = counts[tool]
        flag = "  <-- FAIL" if c["FAIL"] else ""
        lines.append(
            f"{tool.ljust(width)}  {c['PASS']:>4}  {c['FAIL']:>4}  {c['SKIP']:>4}  "
            f"{c['EYES']:>4}{flag}"
        )
    return "\n".join(lines)


# Platform (3DSpace web services) checks need a configured, logged-in
# platform session; without one they are skipped, not failed.
PLATFORM_SKIPS = {
    "PLATFORM_NOT_CONFIGURED": "3DEXPERIENCE platform URL not configured (see docs/TESTING-3DX.md)",
    "PLATFORM_AUTH_REQUIRED": "not logged in to the 3DEXPERIENCE platform",
    "INVALID_ARGUMENT": "this script does not know the tool's arguments in this build",
}
ARGUMENT_SKIP = {"INVALID_ARGUMENT": "this script does not know the tool's arguments in this build"}


def sketch_circle(run: Runner, plane: str, circle: tuple[float, float, float], draw_args: Any) -> None:
    """One circle in a new sketch: through catia_sketch_draw when the server
    has it and its schema is understood, else with single calls."""
    schema = run.tool_schema("catia_sketch_draw")
    if schema is None:
        run.skip("catia_sketch_draw", "tool not in this server build; drawing with single calls")
    else:
        args = draw_args or build_sketch_draw_args(schema, [("circle", circle)], plane)
        if args is None:
            run.skip(
                "catia_sketch_draw",
                "cannot build its arguments from its schema; pass --sketch-draw-args",
            )
        else:
            if "plane" not in (schema.get("properties") or {}):
                run.call("catia_create_sketch", {"plane": plane})
            ok, _ = run.call("catia_sketch_draw", args)
            if ok:
                return
    run.call("catia_create_sketch", {"plane": plane})
    run.call("catia_sketch_circle", {"cx": circle[0], "cy": circle[1], "radius": circle[2]})
    run.call("catia_close_sketch")


def fillet_steps(run: Runner, stale_ref: str | None) -> None:
    """One deliberate stale-token refusal, then a fillet on a CURRENT token.

    `stale_ref` is an edge token listed before the pocket and the pattern
    changed the solid. Passing it must be refused with STALE_TOPOLOGY_TOKEN
    and change nothing (confirmed live on R428 SP6, 2026-11-10). The real
    fillet lists the edges again and rounds one vertical corner edge of the
    block: all four are 40 mm long and equivalent, so the volume removed is
    (1 - pi/4) r^2 x 40 whichever one the listing puts first."""
    if stale_ref and stale_ref.startswith("edge:"):
        run.call(
            "catia_fillet",
            {"radius": FILLET_RADIUS, "edge_name": stale_ref},
            expect_code="STALE_TOPOLOGY_TOKEN",
        )
    else:
        run.skip(
            "catia_fillet",
            "stale-token refusal not tested: the first catia_list_edges gave no edge token",
        )
    ok, edges_text = run.call("catia_list_edges")
    edge = pick_edge(cells_of(edges_text)) if ok else None
    if edge is None:
        run.fail(
            "catia_fillet",
            "expected a straight edge parallel to Z in a fresh catia_list_edges (a corner "
            "edge of the block), actual: " + ("none listed" if ok else "the listing failed"),
        )
        return
    run.call(
        "catia_fillet",
        {"radius": FILLET_RADIUS, "edge_name": cell_ref(edge)},
        check=check_volume_delta(FILLET_VOLUME, "radius 2 on one 40 mm corner edge"),
    )


def boss_steps(run: Runner, draw_args: Any) -> None:
    """A second body that really protrudes, added to the main body.

    The first live run drew the boss on the zx plane and padded it 10 mm:
    it lay entirely inside the block and the boolean rightly answered
    FEATURE_NO_EFFECT. This boss is a circle of radius 10 on the xy plane at
    the origin, padded 60 mm like the block's own pad (z 0..60): 20 mm stand
    proud of the 40 mm block, clear of the four holes."""
    run.call("catia_add_body", {"name": "Boss"})
    sketch_circle(run, "xy", (0.0, 0.0, BOSS_RADIUS), draw_args)
    run.call(
        "catia_pad",
        {"height": BOSS_HEIGHT},
        check=check_volume_delta(
            math.pi * BOSS_RADIUS**2 * BOSS_HEIGHT, "the whole boss, alone in its body"
        ),
    )
    run.call("catia_set_active_body")
    run.call(
        "catia_boolean",
        {"operation": "add", "body_name": "Boss"},
        check=check_volume_delta(
            BOSS_ADDED_VOLUME, "pi x 10^2 x the 20 mm of the boss above the block"
        ),
    )
    # Topology must stay reachable when the last feature is a boolean.
    run.call("catia_list_faces", check=with_timing(check_final_solid))


def drawing_text_steps(run: Runner) -> None:
    """Add a text, frame one word of it, edit it: every later step uses the
    name the add step RETURNED (data.name)."""
    ok, text_result = run.call(
        "catia_drawing_add_text", {"text": "MCP smoke test", "x": 20, "y": 20}
    )
    name = text_name_of(text_result, default=None) if ok else None
    if name is None:
        for tool in ("catia_drawing_format_text", "catia_drawing_edit_text"):
            run.fail(
                tool,
                "expected catia_drawing_add_text to return the new text's name in "
                "data.name, actual: " + ("no name in its result" if ok else "it failed"),
            )
        return
    # Substring formatting: frame the word "smoke" only. Positions are
    # 1-based in CATIA; a frame on "P sm" or "moke " is the off-by-one.
    run.call(
        "catia_drawing_format_text",
        {"text_name": name, "substring": "smoke", "frame": "rectangle"},
        skip_codes=ARGUMENT_SKIP,
        eyes="only the word 'smoke' of the text 'MCP smoke test' has a frame",
    )
    # Editing the content must keep that frame (assigning Text wipes
    # substring properties unless the tool re-applies them).
    run.call(
        "catia_drawing_edit_text",
        {"text_name": name, "text": "MCP smoke test 2"},
        skip_codes=ARGUMENT_SKIP,
        eyes="the text now reads 'MCP smoke test 2' and 'smoke' still has its frame",
    )


def undo_verified(key: str, feature: str):
    """A note when catia_undo / catia_redo proved its own effect by the
    model fingerprint (confirmed live on R428 SP6); None leaves it to eyes."""

    def proof(text: str) -> str | None:
        data = payload_of(text)
        if not isinstance(data, dict) or data.get("verified") is not True:
            return None
        if data.get("changed") is not True:
            return None
        listed = data.get(key)
        if not isinstance(listed, list) or not any(feature in str(item) for item in listed):
            return None
        return f"verified by fingerprint: {key} names {feature}"

    return proof


def check_listed(name: str, present: bool):
    def check(text: str) -> str:
        found = name in text
        assert found == present, (
            f"expected {name} to be {'listed' if present else 'gone'}, actual: "
            f"{'listed' if found else 'not listed'}"
        )
        return f"{name} {'listed' if present else 'gone'}"

    return check


# ── EYES rows: ask the operator ──

_ANSWER_CHARS = re.compile(r"[^A-Za-z0-9 ,.'()/+-]")


def ask_eyes(rows: list[dict[str, Any]], ask: Callable[[str], str] = input) -> dict[str, Any]:
    """Ask about every EYES row and record the answer in the row.

    y / yes turns the row into PASS, n / no (optionally followed by what was
    seen instead) into FAIL, Enter leaves it EYES. Anything else is kept as
    the operator's remark and the row stays EYES for the developer to read."""
    eyes = [row for row in rows if row.get("status") == "EYES"]
    summary = {"asked": bool(eyes), "rows": len(eyes), "confirmed": 0, "rejected": 0, "unanswered": 0}
    if not eyes:
        return summary
    print()
    print("Look at CATIA. For each line answer y (yes, that is what I see), n (no; you may")
    print("add what you see instead, e.g. 'n frame is on moke'), or Enter to skip.")
    for number, row in enumerate(eyes, 1):
        prompt = row.get("eyes") or row.get("note") or ""
        try:
            raw = ask(f"  {number}/{len(eyes)} {row['tool']}: {prompt}? ")
        except (EOFError, KeyboardInterrupt):
            summary["unanswered"] += len(eyes) - number + 1
            break
        answer = _ANSWER_CHARS.sub("", raw or "").strip()[:120]
        word, _, remark = answer.partition(" ")
        if word.lower() in ("y", "yes"):
            row["status"], row["ok"] = "PASS", True
            row["operator"] = {"answer": "yes", "remark": remark.strip()}
            row["note"] = f"operator confirmed: {prompt}"
            summary["confirmed"] += 1
        elif word.lower() in ("n", "no"):
            row["status"], row["ok"] = "FAIL", False
            row["operator"] = {"answer": "no", "remark": remark.strip()}
            row["note"] = f"expected: {prompt}; operator saw: {remark.strip() or 'something else'}"
            summary["rejected"] += 1
        else:
            row["operator"] = {"answer": "unanswered", "remark": answer}
            summary["unanswered"] += 1
    return summary


def can_ask(no_ask: bool, mock: bool) -> bool:
    stdin = sys.stdin
    return not no_ask and not mock and stdin is not None and stdin.isatty()


MOCK_PLATFORM_NOTE = (
    "not run against the mock: a mock run never logs in to the 3DEXPERIENCE platform "
    "(run without --mock on the CATIA machine)"
)


def platform_checks(run: Runner, bom_target: str | None, query: str, mock: bool = False) -> None:
    """Read-only checks of the platform (web-service) tools.

    The mock replaces the CATIA session only; the platform tools would still
    read the real URLs and password from the environment and log in. A mock
    run is the offline self-test, so there they are SKIP rows."""
    if mock:
        for tool in ("catia_platform_status", "catia_platform_search", "catia_platform_bom"):
            run.skip(tool, MOCK_PLATFORM_NOTE)
        return
    run.call("catia_platform_status", skip_codes=PLATFORM_SKIPS)
    run.call("catia_platform_search", {"query": query}, skip_codes=PLATFORM_SKIPS)
    if bom_target:
        schema = run.tool_schema("catia_platform_bom") or {}
        properties = schema.get("properties") or {}
        key = next((k for k in ("name", "title", "target", "query") if k in properties), None)
        if key is None:
            run.skip("catia_platform_bom", "cannot tell which argument names the product")
        else:
            run.call("catia_platform_bom", {key: bom_target}, skip_codes=PLATFORM_SKIPS)
    else:
        run.skip("catia_platform_bom", "pass --platform-bom <title of a product you own>")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--platform", default="auto", help="auto, v5 or 3dx (in-process runs only)"
    )
    parser.add_argument("--save", action="store_true", help="save the test part at the end")
    parser.add_argument("--drawing", action="store_true", help="also test drafting tools")
    parser.add_argument(
        "--plm-type",
        choices=["auto", "3DPart", "3DShape"],
        default="auto",
        help=(
            "3DEXPERIENCE only: type of the test part. 3DShape skips the 3D Part attempt, "
            "whose licence refusal shows a modal dialog that blocks the run"
        ),
    )
    parser.add_argument("--report", default="smoke_report.json", help="JSON report path")
    parser.add_argument(
        "--url",
        help=(
            "Call the tools through a running service instead of in-process, e.g. "
            "http://127.0.0.1:8765/mcp (start it with: catia-mcp start)"
        ),
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("CATIA_MCP_TOKEN"),
        help="Bearer token for --url (default: CATIA_MCP_TOKEN)",
    )
    parser.add_argument(
        "--no-scrub",
        action="store_true",
        help="keep user names, ids and titles in the report (default: replaced by placeholders)",
    )
    parser.add_argument(
        "--platform-checks",
        action="store_true",
        help="also run the read-only 3DEXPERIENCE platform (web service) tools",
    )
    parser.add_argument(
        "--platform-only",
        action="store_true",
        help="run only the platform checks: creates nothing, does not need the CATIA window",
    )
    parser.add_argument(
        "--platform-bom",
        help="title of a product of your own for the read-only catia_platform_bom check",
    )
    parser.add_argument(
        "--platform-query",
        help="search text for the catia_platform_search check (default: the smoke part's name)",
    )
    parser.add_argument(
        "--sketch-draw-args",
        help="JSON file with the catia_sketch_draw arguments (if the script cannot build them)",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="in-process run against the offline fake session (tests this script, not CATIA)",
    )
    parser.add_argument(
        "--no-ask",
        action="store_true",
        help="do not ask about the EYES rows at the end (they stay EYES in the report)",
    )
    args = parser.parse_args(argv)
    report_path = os.path.abspath(args.report)
    draw_args = None
    if args.sketch_draw_args:
        with open(args.sketch_draw_args, encoding="utf-8") as fh:
            draw_args = json.load(fh)

    loop = _Loop()
    backend: InProcess | OverHttp = (
        OverHttp(args.url, args.token) if args.url else InProcess(args.platform, args.mock)
    )
    try:
        loop.run(backend.open(), timeout=60)
    except Exception as e:  # noqa: BLE001
        print(f"Cannot reach {args.url}: {type(e).__name__}: {e}")
        print("Is the service running? Check with: catia-mcp status")
        loop.stop()
        return 2
    run = Runner(backend, loop)
    try:
        server = loop.run(backend.server_info(), timeout=15)
    except Exception as e:  # noqa: BLE001 -- the header is best effort
        server = {"health_error": type(e).__name__}
    print(f"Server: version {server.get('version', '?')}, commit {server.get('commit') or 'unknown'}")
    stamp = time.strftime("%Y%m%d_%H%M%S")
    connect_text = ""
    is_3dx = False
    platform = "unknown"
    volume = BLOCK[0] * BLOCK[1] * BLOCK[2]
    try:
        if args.platform_only:
            platform = "3DEXPERIENCE platform (web services)"
            platform_checks(
                run, args.platform_bom, args.platform_query or f"MCP_Smoke_{stamp}", mock=args.mock
            )
            return 1 if any(r["status"] == "FAIL" for r in run.rows) else 0
        ok, connect_text = run.call("catia_connect")
        if not ok and not args.mock:
            return 2
        if args.mock:
            # The fake session is attached already; it is always 3DEXPERIENCE.
            connect_text = connect_text if ok else "CATIA 3DEXPERIENCE (mock)"
        is_3dx = backend.is_3dx(connect_text)
        platform = backend.platform(connect_text)
        run.call("catia_status")
        run.call("catia_diagnose")
        # 0.4.0 discovery and UI tools: none of them touches the model.
        run.call("catia_guide", skip_codes=ARGUMENT_SKIP)
        run.call("catia_find_tools", {"query": "sketch circle"},
                 check=check_mentions("catia_sketch_circle"))
        run.call("catia_get_ui_state", check=check_not_blocked)
        # No dialog has this title: the refusal proves the tool looks dialogs
        # up by exact title and presses nothing else.
        run.call(
            "catia_dismiss_dialog",
            {"title": f"MCP smoke: no such dialog {stamp}", "button": "Close"},
            expect_code="OBJECT_NOT_FOUND",
            allow_unsupported=True,
        )
        part_args = {"name": f"MCP_Smoke_{stamp}"}
        if args.plm_type != "auto":
            part_args["plm_type"] = args.plm_type
        ok, _ = run.call("catia_new_part", part_args)
        if not ok:
            print("Cannot create a part; stopping. See catia_diagnose output above.")
            return 3
        run.call("catia_get_active_document_info")
        run.call("catia_status")
        run.call("catia_get_model_state", check=check_model_state(None))
        # Solid: 100 x 60 x 40 block.
        run.call("catia_create_sketch", {"plane": "xy"})
        run.call("catia_sketch_centered_rectangle", {"width": BLOCK[0], "height": BLOCK[1]})
        run.call("catia_close_sketch")
        run.call("catia_pad", {"height": BLOCK[2]})
        run.call("catia_get_model_state", check=check_model_state(volume))
        run.call("catia_get_inertia", check=check_volume)
        run.call("catia_get_bounding_box", check=check_bbox)
        run.call(
            "catia_list_faces",
            check=with_timing(check_face_count(FACES_BLOCK, "a block has 6 faces")),
        )
        _, first_edges = run.call("catia_list_edges", check=with_timing(check_block_edges))
        # Kept for the deliberate stale-token step after the solid changed.
        first_cells = cells_of(first_edges) or []
        stale_ref = cell_ref(first_cells[0]) if first_cells else None
        run.call("catia_measure_element", {"element": "Face.1"})
        run.call("catia_measure_distance", {"element1": "Face.1", "element2": "Face.2"})

        # Material removal with volume verification, then a circular
        # pattern of it (before any geometrical set exists: V5 refuses
        # circular patterns in parts holding GSD geometry). The pocket's
        # sketch is drawn in ONE catia_batch call when the server has it.
        batch_ok, _ = run.call(
            "catia_batch",
            {
                "steps": [
                    {"tool": "catia_create_sketch", "arguments": {"plane": "xy"}},
                    {"tool": "catia_sketch_circle", "arguments": {"cx": 20, "cy": 0, "radius": 4}},
                    {"tool": "catia_close_sketch", "arguments": {}},
                ]
            },
            check=check_batch,
        )
        if not batch_ok:
            run.call("catia_create_sketch", {"plane": "xy"})
            run.call("catia_sketch_circle", {"cx": 20, "cy": 0, "radius": 4})
            run.call("catia_close_sketch")
        _, pocket_text = run.call("catia_pocket", {"depth": HOLE_DEPTH}, check=check_removed)
        pocket = feature_name(pocket_text, "Pocket.1")
        hole_volume = math.pi * HOLE_RADIUS**2 * HOLE_DEPTH
        run.call(
            "catia_circ_pattern",
            {"count": 4, "feature_name": pocket},
            check=check_volume_delta(-3 * hole_volume, "three more holes"),
        )
        fillet_steps(run, stale_ref)
        run.call("catia_list_features")

        # Bodies and booleans. The boss profile goes through catia_sketch_draw
        # (several entities in one call) when the server has it.
        boss_steps(run, draw_args)
        run.call("catia_measure_element", {"element": "Face.1"})

        # GSD.
        run.call("catia_gsd_create_geoset", {"name": "Smoke_GSD"})
        run.call("catia_gsd_point", {"x": 0, "y": 0, "z": 60, "name": "P1"})
        run.call("catia_gsd_point", {"x": 50, "y": 0, "z": 60, "name": "P2"})
        run.call("catia_gsd_line", {"point1": "P1", "point2": "P2", "name": "L1"})
        run.call("catia_gsd_point_on_curve", {"curve": "L1", "ratio": 0.5, "name": "Mid"})
        run.call("catia_gsd_plane_offset", {"base_plane": "xy", "offset": 70, "name": "Top70"})
        run.call("catia_gsd_list_elements")
        run.call("catia_measure_distance", {"element1": "P1", "element2": "P2"},
                 check=check_distance(50.0))
        run.call("catia_measure_distance", {"element1": "P1", "element2": "Top70"},
                 check=check_distance(10.0))

        # Knowledgeware.
        run.call("catia_create_parameter", {"name": "SmokeThickness", "type": "length", "value": 5})
        run.call("catia_get_parameters", {"filter": "SmokeThickness"})

        # View, screenshot, export.
        run.call("catia_set_view", {"view": "isometric"})
        run.call("catia_fit_all")
        shot = os.path.join(tempfile.gettempdir(), f"mcp_smoke_{stamp}.jpg")
        run.call("catia_screenshot", {"file_path": shot}, check_result=check_image)
        # Fusion-parity: the agent sees the model. The picture must come back
        # as MCP image content, not only as a file path.
        run.call("catia_screenshot", {"view": "isometric"}, check_result=check_image)
        run.call(
            "catia_set_view",
            {"view": "front"},
            eyes="the view looks along +Y with Z pointing up (CATIA's Front view)",
        )
        run.call("catia_get_selection")
        step = os.path.join(tempfile.gettempdir(), f"mcp_smoke_{stamp}.stp")
        run.call("catia_export", {"file_path": step}, allow_unsupported=True)

        # API discovery.
        run.call("catia_inspect_api", {"path": "part.ShapeFactory", "filter": "AddNewPad"})
        if is_3dx:
            run.call("catia_get_plm_attributes")
            run.call("catia_inspect_api", {"path": "editor.GetService(\"MeasurableService\")"})
        run.call("catia_run_python", {"code": "result = part().Name"}, check=check_python_result)
        # The first search decompiles the installation's CHM; allow it time.
        run.call("catia_api_search", {"query": "AddNewPad"}, check=check_search_hits)

        # Undo / redo on a throw-away feature. The tools verify themselves by
        # the model fingerprint (confirmed live on R428 SP6: features_removed /
        # features_added name the point); a human looks only when a result
        # carries no such proof.
        probe_ok, _ = run.call("catia_gsd_point", {"x": 0, "y": 0, "z": 90, "name": "UndoProbe"})
        if probe_ok:
            run.call(
                "catia_undo",
                eyes="point UndoProbe disappeared from the tree",
                verified_by=undo_verified("features_removed", "UndoProbe"),
            )
            run.call("catia_gsd_list_elements", check=check_listed("UndoProbe", False))
            run.call(
                "catia_redo",
                eyes="point UndoProbe is back in the tree",
                verified_by=undo_verified("features_added", "UndoProbe"),
            )
            run.call("catia_gsd_list_elements", check=check_listed("UndoProbe", True))
        else:
            for tool in ("catia_undo", "catia_redo"):
                run.fail(tool, "expected the throw-away point UndoProbe to undo, actual: "
                               "it could not be created")

        if args.drawing:
            part_title = None
            if is_3dx:
                try:
                    info = payload_of(run.call("catia_get_active_document_info")[1])
                    part_title = info.get("title") if isinstance(info, dict) else None
                except ValueError:
                    part_title = None
            run.call("catia_new_drawing")
            view_args = {"plane": "xy"}
            if part_title:
                view_args["part_name"] = part_title
            # On 3DEXPERIENCE generative views project product instances; a
            # standalone 3D Shape (the fallback without a 3D Part licence) has
            # none, which the tool reports as UNSUPPORTED_CAPABILITY.
            view_ok, _ = run.call(
                "catia_drawing_add_view", view_args, allow_unsupported=is_3dx
            )
            if view_ok:
                run.call("catia_drawing_projection_view", {"direction": "right"})
            drawing_text_steps(run)
            run.call("catia_drawing_list_views")
            run.call("catia_drawing_read")

        if args.platform_checks:
            platform_checks(
                run, args.platform_bom, args.platform_query or f"MCP_Smoke_{stamp}", mock=args.mock
            )

        if args.save:
            run.call("catia_save_document")
    finally:
        if isinstance(backend, InProcess) and not args.platform_only:
            # Read before close(): disconnecting resets the detected platform.
            platform = backend.platform(connect_text)
        try:
            loop.run(backend.close(), timeout=30)
        except Exception as e:  # noqa: BLE001
            print(f"(closing the {backend.mode} backend failed: {e})")
        loop.stop()
        eyes_summary: dict[str, Any] = {"asked": False}
        if can_ask(args.no_ask, args.mock):
            eyes_summary = ask_eyes(run.rows)
        failed = [r for r in run.rows if r["status"] == "FAIL"]
        report = {
            "script": {
                "name": "live_smoke_test",
                "version": SCRIPT_VERSION,
                "date": time.strftime("%Y-%m-%d"),
            },
            "server": server,
            "eyes": eyes_summary,
            "platform": platform,
            "mode": backend.mode,
            "url": args.url,
            "passed": sum(r["status"] == "PASS" for r in run.rows),
            "skipped": sum(r["status"] == "SKIP" for r in run.rows),
            "needs_eyes": sum(r["status"] == "EYES" for r in run.rows),
            "failed": len(failed),
            "results": run.rows,
        }
        if args.no_scrub:
            report = cut_outputs(report)
            report["scrubbed"] = {"enabled": False}
        else:
            # The run's own object names stay readable.
            report = scrub_report(report, keep=("MCP_Smoke_", "mcp_smoke_", "MCP smoke", "Smoke_GSD"))
        with open(report_path, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2, ensure_ascii=False)
        print("\n" + summary_table(run.rows))
        print(
            f"\n{platform} ({backend.mode}): {report['passed']} passed, "
            f"{report['skipped']} skipped, {report['needs_eyes']} need eyes, "
            f"{report['failed']} failed."
        )
        if report["needs_eyes"]:
            print("EYES rows left unanswered: look at CATIA and tell the developer what you saw.")
        print(f"JSON report written to: {report_path}")
        if args.no_scrub:
            print("NOT scrubbed (--no-scrub): the report may name users, titles and ids.")
        else:
            print("Scrubbed (best effort): skim it before sharing. Never commit it to git.")
            if report["scrubbed"]["unparsed_outputs"]:
                print(
                    f"WARNING: {report['scrubbed']['unparsed_outputs']} output(s) could not be read "
                    "as JSON and were only pattern-scrubbed: read those rows before sharing."
                )
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
