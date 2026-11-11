"""Window inspection that needs no COM call (safe while CATIA is blocked).

Everything here talks to Win32 through ctypes only: enumerating CATIA's
top-level windows and dialogs, reading their static text and button labels,
pressing an allowlisted button and capturing the whole CATIA window
(dialogs included). None of it touches the automation (COM) API, so it
keeps answering while CATIA sits in a modal dialog and every COM call is
refused.

Off Windows every entry point degrades to "not supported": `get_api()`
returns None, `ui_state()` reports supported=False and the mutating or
capturing functions raise UnsupportedCapability.

The Win32 calls are isolated behind `Win32Api` so the logic (what counts as
a dialog, which button may be pressed, how windows are composited) is unit
tested offline with a fake API. The ctypes bindings themselves and CATIA's
real window classes are UNVALIDATED LIVE: CATIA draws some panels with its
own toolkit or an embedded browser, whose buttons are not Win32 child
windows. Such a dialog is still listed (title, class, modal) with
controls_readable=false.
"""

from __future__ import annotations

import os
import re
import struct
import sys
import time
import zlib
from dataclasses import dataclass
from typing import Any

from catia_mcp.errors import (
    AmbiguousTarget,
    CATIAToolError,
    InvalidArgument,
    ObjectNotFound,
    PermissionDenied,
    UnsupportedCapability,
)

_CATIA_EXES = {"cnext.exe", "3dexperience.exe"}
DIALOG_CLASS = "#32770"
# At most this many child windows have their text read; every child up to
# MAX_CHILDREN is still classified (class and style only, which never wait
# on CATIA), so no push button is overlooked because text came first.
MAX_CONTROLS = 300
MAX_CHILDREN = 5000
MAX_TEXT = 500
# Reading a control's text can wait on the window's thread: stop reading one
# dialog's controls after this long so a sluggish CATIA cannot stall the call.
CONTROLS_BUDGET_S = 2.0

# Window styles (winuser.h)
_WS_EX_TOOLWINDOW = 0x00000080
_BS_TYPEMASK = 0x0000000F
_BS_PUSH = {0x0, 0x1, 0xB}  # PUSHBUTTON, DEFPUSHBUTTON, OWNERDRAW
_BS_CHECK = {0x2, 0x3, 0x5, 0x6}
_BS_RADIO = {0x4, 0x9}
_BS_GROUPBOX = 0x7
_ES_PASSWORD = 0x0020


def catia_exe_names() -> set[str]:
    """Executable names treated as CATIA. CATIA_MCP_EXE_NAMES adds more
    (comma separated), for renamed launchers."""
    names = set(_CATIA_EXES)
    for extra in os.environ.get("CATIA_MCP_EXE_NAMES", "").split(","):
        if extra.strip():
            names.add(extra.strip().lower())
    return names


# ── Win32 access (ctypes; Windows only) ──


class Win32Api:
    """Thin ctypes wrapper. Every method is a plain Win32 read except
    click() and capture(). Handles are plain ints."""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        self._ct = ctypes
        self._wt = wintypes
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        self._exe_by_pid: dict[int, str] = {}
        self._declare()

    def _declare(self) -> None:
        ct, wt, u, g, k = self._ct, self._wt, self.user32, self.gdi32, self.kernel32
        # Declared so 64-bit handles are not truncated to C int.
        long_ptr = ct.c_ssize_t
        u.EnumWindows.argtypes = [self._enum_proc, wt.LPARAM]
        u.EnumWindows.restype = wt.BOOL
        u.EnumChildWindows.argtypes = [wt.HWND, self._enum_proc, wt.LPARAM]
        u.EnumChildWindows.restype = wt.BOOL
        u.GetWindowTextLengthW.argtypes = [wt.HWND]
        u.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ct.c_int]
        u.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ct.c_int]
        u.IsWindowVisible.argtypes = [wt.HWND]
        u.IsWindowEnabled.argtypes = [wt.HWND]
        u.IsWindow.argtypes = [wt.HWND]
        u.IsIconic.argtypes = [wt.HWND]
        u.IsHungAppWindow.argtypes = [wt.HWND]
        u.GetWindowThreadProcessId.argtypes = [wt.HWND, ct.POINTER(wt.DWORD)]
        u.GetWindowThreadProcessId.restype = wt.DWORD
        u.GetWindow.argtypes = [wt.HWND, wt.UINT]
        u.GetWindow.restype = wt.HWND
        u.GetParent.argtypes = [wt.HWND]
        u.GetParent.restype = wt.HWND
        u.GetForegroundWindow.restype = wt.HWND
        u.GetWindowLongW.argtypes = [wt.HWND, ct.c_int]
        u.GetWindowLongW.restype = wt.LONG
        u.GetDlgCtrlID.argtypes = [wt.HWND]
        u.GetWindowRect.argtypes = [wt.HWND, ct.POINTER(wt.RECT)]
        u.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        u.PostMessageW.restype = wt.BOOL
        u.SendMessageTimeoutW.argtypes = [
            wt.HWND, wt.UINT, wt.WPARAM, ct.c_void_p, wt.UINT, wt.UINT,
            ct.POINTER(ct.c_size_t),
        ]
        u.SendMessageTimeoutW.restype = long_ptr
        u.GetWindowDC.argtypes = [wt.HWND]
        u.GetWindowDC.restype = wt.HDC
        u.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
        u.PrintWindow.argtypes = [wt.HWND, wt.HDC, wt.UINT]
        u.PrintWindow.restype = wt.BOOL
        g.CreateCompatibleDC.argtypes = [wt.HDC]
        g.CreateCompatibleDC.restype = wt.HDC
        g.CreateCompatibleBitmap.argtypes = [wt.HDC, ct.c_int, ct.c_int]
        g.CreateCompatibleBitmap.restype = wt.HBITMAP
        g.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
        g.SelectObject.restype = wt.HGDIOBJ
        g.DeleteObject.argtypes = [wt.HGDIOBJ]
        g.DeleteDC.argtypes = [wt.HDC]
        g.BitBlt.argtypes = [
            wt.HDC, ct.c_int, ct.c_int, ct.c_int, ct.c_int, wt.HDC, ct.c_int, ct.c_int, wt.DWORD,
        ]
        g.BitBlt.restype = wt.BOOL
        g.GetDIBits.argtypes = [
            wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ct.c_void_p, ct.c_void_p, wt.UINT,
        ]
        k.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        k.OpenProcess.restype = wt.HANDLE
        k.CloseHandle.argtypes = [wt.HANDLE]
        k.QueryFullProcessImageNameW.argtypes = [
            wt.HANDLE, wt.DWORD, wt.LPWSTR, ct.POINTER(wt.DWORD),
        ]

    def _enumerate(self, parent: int | None) -> list[int]:
        found: list[int] = []

        def visit(hwnd: Any, _: Any) -> bool:
            found.append(int(hwnd or 0))
            return len(found) < 5000

        callback = self._enum_proc(visit)
        if parent is None:
            self.user32.EnumWindows(callback, 0)
        else:
            self.user32.EnumChildWindows(parent, callback, 0)
        return [h for h in found if h]

    def top_windows(self) -> list[int]:
        """Top-level windows, topmost first (EnumWindows z-order)."""
        return self._enumerate(None)

    def children(self, hwnd: int) -> list[int]:
        """Every descendant window of hwnd."""
        return self._enumerate(hwnd)

    def text(self, hwnd: int) -> str:
        """Caption of a window or control. GetWindowText first (answers from
        the window structure even when the owner is busy); WM_GETTEXT with a
        short abort-if-hung timeout for controls that keep their own text."""
        ct = self._ct
        length = int(self.user32.GetWindowTextLengthW(hwnd))
        if length > 0:
            buffer = ct.create_unicode_buffer(min(length, 4096) + 1)
            self.user32.GetWindowTextW(hwnd, buffer, len(buffer))
            if buffer.value:
                return buffer.value
        buffer = ct.create_unicode_buffer(1024)
        result = ct.c_size_t(0)
        # WM_GETTEXT = 0x000D, SMTO_ABORTIFHUNG = 0x0002
        done = self.user32.SendMessageTimeoutW(
            hwnd, 0x000D, len(buffer), ct.cast(buffer, ct.c_void_p), 0x0002, 200,
            ct.byref(result),
        )
        return buffer.value if done else ""

    def class_name(self, hwnd: int) -> str:
        buffer = self._ct.create_unicode_buffer(256)
        self.user32.GetClassNameW(hwnd, buffer, 256)
        return buffer.value

    def is_visible(self, hwnd: int) -> bool:
        return bool(self.user32.IsWindowVisible(hwnd))

    def is_enabled(self, hwnd: int) -> bool:
        return bool(self.user32.IsWindowEnabled(hwnd))

    def is_window(self, hwnd: int) -> bool:
        return bool(self.user32.IsWindow(hwnd))

    def is_minimized(self, hwnd: int) -> bool:
        return bool(self.user32.IsIconic(hwnd))

    def pid(self, hwnd: int) -> int:
        pid = self._wt.DWORD(0)
        self.user32.GetWindowThreadProcessId(hwnd, self._ct.byref(pid))
        return int(pid.value)

    def exe_name(self, pid: int) -> str:
        """Lower-case executable file name of a process ('' when unreadable)."""
        if pid in self._exe_by_pid:
            return self._exe_by_pid[pid]
        name = ""
        # PROCESS_QUERY_LIMITED_INFORMATION: enough for the image name.
        handle = self.kernel32.OpenProcess(0x1000, False, pid)
        if handle:
            try:
                size = self._wt.DWORD(1024)
                buffer = self._ct.create_unicode_buffer(size.value)
                if self.kernel32.QueryFullProcessImageNameW(
                    handle, 0, buffer, self._ct.byref(size)
                ):
                    name = buffer.value.rsplit("\\", 1)[-1].lower()
            finally:
                self.kernel32.CloseHandle(handle)
        self._exe_by_pid[pid] = name
        return name

    def owner(self, hwnd: int) -> int:
        return int(self.user32.GetWindow(hwnd, 4) or 0)  # GW_OWNER

    def parent(self, hwnd: int) -> int:
        return int(self.user32.GetParent(hwnd) or 0)

    def foreground(self) -> int:
        return int(self.user32.GetForegroundWindow() or 0)

    def style(self, hwnd: int) -> int:
        return int(self.user32.GetWindowLongW(hwnd, -16)) & 0xFFFFFFFF  # GWL_STYLE

    def ex_style(self, hwnd: int) -> int:
        return int(self.user32.GetWindowLongW(hwnd, -20)) & 0xFFFFFFFF  # GWL_EXSTYLE

    def ctrl_id(self, hwnd: int) -> int:
        return int(self.user32.GetDlgCtrlID(hwnd))

    def rect(self, hwnd: int) -> tuple[int, int, int, int]:
        rect = self._wt.RECT()
        if not self.user32.GetWindowRect(hwnd, self._ct.byref(rect)):
            return (0, 0, 0, 0)
        return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))

    def click(self, button: int) -> bool:
        """Press a button without waiting for its handler: WM_COMMAND
        (BN_CLICKED) posted to its parent, which is what a real click sends,
        or BM_CLICK posted to the button when it has no control id. Posting
        never blocks this process when the handler opens another dialog."""
        parent = self.parent(button)
        control = self.ctrl_id(button)
        if parent and control > 0:
            # WM_COMMAND = 0x0111; wParam = MAKEWPARAM(id, BN_CLICKED=0)
            return bool(self.user32.PostMessageW(parent, 0x0111, control & 0xFFFF, button))
        return bool(self.user32.PostMessageW(button, 0x00F5, 0, 0))  # BM_CLICK

    def capture(self, hwnd: int) -> tuple[int, int, bytes, str]:
        """(width, height, top-down BGRA bytes, method) of one window.
        PrintWindow with PW_RENDERFULLCONTENT (captures composited and
        hardware-drawn content even when the window is covered), else a
        BitBlt of the window DC (shows whatever is on screen there)."""
        ct, wt, u, g = self._ct, self._wt, self.user32, self.gdi32
        left, top, right, bottom = self.rect(hwnd)
        width, height = right - left, bottom - top
        if width <= 0 or height <= 0:
            raise CATIAToolError("The window has no visible area to capture.")
        window_dc = u.GetWindowDC(hwnd)
        if not window_dc:
            raise CATIAToolError("GetWindowDC failed; the window cannot be captured.")
        memory_dc = g.CreateCompatibleDC(window_dc)
        bitmap = g.CreateCompatibleBitmap(window_dc, width, height)
        previous = g.SelectObject(memory_dc, bitmap)
        try:
            method = "PrintWindow"
            # PrintWindow sends a message the window must answer: on a window
            # that is not responding it would block this thread, so copy what
            # the desktop last composed for it instead.
            hung = bool(u.IsHungAppWindow(hwnd))
            if hung or not u.PrintWindow(hwnd, memory_dc, 0x2):  # PW_RENDERFULLCONTENT
                method = "BitBlt (window not responding)" if hung else "BitBlt"
                if not g.BitBlt(memory_dc, 0, 0, width, height, window_dc, 0, 0, 0x00CC0020):
                    raise CATIAToolError("Neither PrintWindow nor BitBlt could capture the window.")

            class BitmapInfoHeader(ct.Structure):
                _fields_ = [  # noqa: RUF012 -- ctypes layout
                    ("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
                    ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                    ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG),
                    ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
                    ("biClrImportant", wt.DWORD),
                ]

            header = BitmapInfoHeader()
            header.biSize = ct.sizeof(BitmapInfoHeader)
            header.biWidth = width
            header.biHeight = -height  # top-down rows
            header.biPlanes = 1
            header.biBitCount = 32
            buffer = ct.create_string_buffer(width * height * 4)
            g.SelectObject(memory_dc, previous)
            rows = g.GetDIBits(memory_dc, bitmap, 0, height, buffer, ct.byref(header), 0)
            if rows != height:
                raise CATIAToolError("GetDIBits returned an incomplete image.")
            return width, height, buffer.raw, method
        finally:
            g.SelectObject(memory_dc, previous)
            g.DeleteObject(bitmap)
            g.DeleteDC(memory_dc)
            u.ReleaseDC(hwnd, window_dc)


_API: list[Any] = []


MOCK_REASON = (
    "Offline mock session (CATIA_MCP_MOCK): real CATIA windows are not inspected, "
    "captured or clicked."
)
_WINDOWS_ONLY = "Window inspection uses the Win32 API and works on Windows only."


def _mock_mode() -> bool:
    from catia_mcp import mock  # lazy: mock imports nothing from here

    return mock.enabled()


def unavailable_reason() -> str | None:
    """Why window inspection is off (None when it is available)."""
    if _mock_mode():
        return MOCK_REASON
    return None if get_api() is not None else _WINDOWS_ONLY


def get_api() -> Any | None:
    """The process-wide Win32Api, or None off Windows / when ctypes cannot
    load user32. Always None in mock mode: a mock run must never read,
    picture or click the windows of a real CATIA on the same machine."""
    if _mock_mode():
        return None
    if _API:
        return _API[0]
    api = None
    if sys.platform == "win32":
        try:
            api = Win32Api()
        except Exception:  # noqa: BLE001 -- no window inspection on this host
            api = None
    _API.append(api)
    return api


# ── Reading windows ──


def _clean(text: str) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "..."


def normalize_label(label: str) -> str:
    """Button label as compared by the allowlist: accelerator '&' and a
    trailing ellipsis removed, whitespace collapsed, lower case."""
    text = str(label or "").replace("&&", "\0").replace("&", "").replace("\0", "&")
    text = " ".join(text.split()).rstrip(".").rstrip("…").strip()
    return text.lower()


def _safe(call: Any, default: Any) -> Any:
    try:
        return call()
    except Exception:  # noqa: BLE001 -- a vanished window reads as empty
        return default


_TEXT_KINDS = {"static", "edit", "richedit20w", "richedit50w"}


def _controls(api: Any, hwnd: int, include_field_values: bool) -> dict[str, Any]:
    """Controls of one dialog. Two passes, so that a slow or huge dialog can
    never hide a button: first every child is classified by class and style
    (no message is sent, nothing waits on CATIA's UI thread), then text is
    read under the time budget, button labels first. `controls_truncated`
    is true whenever a child was not classified or a text was not read."""
    static_text: list[str] = []
    buttons: list[dict[str, Any]] = []
    fields: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    children = _safe(lambda: api.children(hwnd), [])
    truncated = len(children) > MAX_CHILDREN
    entries: list[tuple[int, str, int]] = []
    for child in children[:MAX_CHILDREN]:
        if not _safe(lambda c=child: api.is_visible(c), False):
            continue
        kind = _safe(lambda c=child: api.class_name(c), "").lower()
        entries.append((child, kind, _safe(lambda c=child: api.style(c), 0)))

    deadline = time.monotonic() + CONTROLS_BUDGET_S
    unread = 0

    def read(child: int) -> str:
        nonlocal unread
        if time.monotonic() > deadline:
            unread += 1
            return ""
        return _clean(_safe(lambda: api.text(child), ""))

    labels = {child: read(child) for child, kind, _ in entries if kind == "button"}
    texts_read = 0
    for child, kind, style in entries:
        if kind == "button":
            button_type = style & _BS_TYPEMASK
            label = labels[child]
            if button_type in _BS_PUSH:
                buttons.append({
                    "label": label,
                    "enabled": bool(_safe(lambda c=child: api.is_enabled(c), False)),
                    "default": button_type == 0x1,
                    "hwnd": child,
                })
            elif button_type == _BS_GROUPBOX:
                if label:
                    static_text.append(label)
            else:
                name = "checkbox" if button_type in _BS_CHECK else (
                    "radio" if button_type in _BS_RADIO else "button_other"
                )
                counts[name] = counts.get(name, 0) + 1
                if label:
                    fields.append({"type": name, "label": label})
            continue
        if kind in _TEXT_KINDS:
            wanted = kind == "static" or (include_field_values and not style & _ES_PASSWORD)
            text = ""
            if wanted:
                if texts_read >= MAX_CONTROLS:
                    truncated = True
                else:
                    texts_read += 1
                    text = read(child)
            if kind == "static":
                if text:
                    static_text.append(text)
            else:
                counts["edit"] = counts.get("edit", 0) + 1
                if wanted:
                    fields.append({"type": "edit", "value": text})
        elif kind:
            key = {"combobox": "combobox", "listbox": "listbox",
                   "syslistview32": "list", "systreeview32": "tree"}.get(kind, "other")
            counts[key] = counts.get(key, 0) + 1
    return {
        "static_text": static_text,
        "buttons": buttons,
        "fields": fields,
        "control_counts": counts,
        "controls_readable": bool(static_text or buttons or fields or counts),
        "controls_truncated": truncated or unread > 0,
    }


def _root_owner(api: Any, hwnd: int) -> int:
    seen = {hwnd}
    current = hwnd
    for _ in range(16):
        owner = _safe(lambda c=current: api.owner(c), 0)
        if not owner or owner in seen:
            break
        seen.add(owner)
        current = owner
    return current


def catia_windows(
    api: Any | None = None, *, include_controls: bool = True, include_field_values: bool = False
) -> list[dict[str, Any]]:
    """Visible top-level windows of CATIA processes, topmost first.

    kind: 'main' (unowned, titled), 'dialog' (class #32770 or an owned
    window) or 'tool_window' (owned WS_EX_TOOLWINDOW: floating toolbars and
    palettes). A dialog is modal when the window it is owned by is disabled:
    that is what blocks CATIA and its automation API.
    """
    api = None if _mock_mode() else (api if api is not None else get_api())
    if api is None:
        return []
    exes = catia_exe_names()
    # Process ids are reused: never trust a name cached by an earlier listing.
    cache = getattr(api, "_exe_by_pid", None)
    if isinstance(cache, dict):
        cache.clear()
    foreground = _safe(api.foreground, 0)
    windows: list[dict[str, Any]] = []
    for hwnd in _safe(api.top_windows, []):
        if not _safe(lambda h=hwnd: api.is_visible(h), False):
            continue
        pid = _safe(lambda h=hwnd: api.pid(h), 0)
        if _safe(lambda p=pid: api.exe_name(p), "") not in exes:
            continue
        cls = _safe(lambda h=hwnd: api.class_name(h), "")
        owner = _safe(lambda h=hwnd: api.owner(h), 0)
        title = _clean(_safe(lambda h=hwnd: api.text(h), ""))
        tool = bool(_safe(lambda h=hwnd: api.ex_style(h), 0) & _WS_EX_TOOLWINDOW)
        if cls == DIALOG_CLASS or (owner and not tool):
            kind = "dialog"
        elif owner:
            kind = "tool_window"
        elif title:
            kind = "main"
        else:
            continue  # untitled unowned helper windows
        info: dict[str, Any] = {
            "hwnd": hwnd,
            "title": title,
            "class": cls,
            "kind": kind,
            "pid": pid,
            "enabled": bool(_safe(lambda h=hwnd: api.is_enabled(h), False)),
            "foreground": hwnd == foreground,
            "owner_hwnd": owner or None,
            "rect": list(_safe(lambda h=hwnd: api.rect(h), (0, 0, 0, 0))),
        }
        if kind == "dialog":
            root = _root_owner(api, hwnd)
            info["modal"] = (
                not _safe(lambda r=root: api.is_enabled(r), True) if root != hwnd else None
            )
            if include_controls:
                info.update(_controls(api, hwnd, include_field_values))
        windows.append(info)
    return windows


def ui_state(
    api: Any | None = None, *, include_tool_windows: bool = False,
    include_field_values: bool = False,
) -> dict[str, Any]:
    """CATIA's windows and dialogs, read through Win32 only (no COM)."""
    api = None if _mock_mode() else (api if api is not None else get_api())
    if api is None:
        return {
            "supported": False,
            "reason": unavailable_reason() or _WINDOWS_ONLY,
            "catia_running": None,
            "main_windows": [],
            "dialogs": [],
            "blocked": None,
        }
    windows = catia_windows(api, include_field_values=include_field_values)
    mains = [w for w in windows if w["kind"] == "main"]
    dialogs = [w for w in windows if w["kind"] == "dialog"]
    tools = [w for w in windows if w["kind"] == "tool_window"]
    state: dict[str, Any] = {
        "supported": True,
        "catia_running": bool(windows),
        "main_windows": mains,
        "dialogs": dialogs,
        "tool_windows_count": len(tools),
        # A disabled main window means a modal dialog owns the input: COM
        # calls are refused until it is answered.
        "blocked": any(not w["enabled"] for w in mains) or any(d.get("modal") for d in dialogs),
    }
    if include_tool_windows:
        state["tool_windows"] = tools
    return state


def catia_dialog_titles() -> list[str]:
    """Titles of visible dialog windows (#32770 or owned popups) belonging to
    a CATIA process. Empty off Windows or when nothing is found."""
    try:
        windows = catia_windows(include_controls=False)
    except Exception:  # noqa: BLE001 -- a hint only
        return []
    return [w["title"] for w in windows if w["kind"] == "dialog" and w["title"]][:5]


# ── Dismissing a dialog (allowlist only) ──

# Labels that decide something about the user's data. Never pressed, whatever
# the allowlist or CATIA_MCP_DIALOG_ALLOW says.
_DENIED_WORDS = re.compile(
    r"(?<![a-z])(save|yes|no|delete|overwrite|replace|remove|discard|erase|propagate|publish|"
    r"ja|nein|speichern|löschen|loeschen|ersetzen|oui|non|enregistrer|supprimer|remplacer)"
    r"(?![a-z])"
)
_ACK = {"ok"}
_CLOSE = {"close", "schließen", "schliessen", "fermer"}
_CANCEL = {"cancel", "abbrechen", "annuler"}


@dataclass(frozen=True)
class AllowRule:
    """One permitted (dialog title pattern, button) pair."""

    title: str
    button: str
    sole_button_only: bool = False
    source: str = "builtin"

    def describe(self) -> dict[str, Any]:
        return {
            "title_pattern": self.title,
            "button": self.button,
            "sole_button_only": self.sole_button_only,
            "source": self.source,
        }


def builtin_rules() -> list[AllowRule]:
    rules = [AllowRule(".*", label, sole_button_only=True) for label in sorted(_ACK)]
    rules += [AllowRule(".*", label) for label in sorted(_CLOSE | _CANCEL)]
    return rules


def env_rules(value: str | None = None) -> tuple[list[AllowRule], list[str]]:
    """Rules from CATIA_MCP_DIALOG_ALLOW: 'title regex=Button' pairs separated
    by ';' (e.g. '^Update Diagnosis=Close;^Licen[cs]e.*=OK'). Returns the rules
    and the entries that were rejected, with the reason."""
    raw = os.environ.get("CATIA_MCP_DIALOG_ALLOW", "") if value is None else value
    rules: list[AllowRule] = []
    rejected: list[str] = []
    for entry in raw.split(";"):
        entry = entry.strip()
        if not entry:
            continue
        pattern, sep, button = entry.rpartition("=")
        label = normalize_label(button)
        if not sep or not pattern.strip() or not label:
            rejected.append(f"{entry!r}: expected 'title regex=Button'")
            continue
        try:
            re.compile(pattern.strip())
        except re.error as error:
            rejected.append(f"{entry!r}: invalid regex ({error})")
            continue
        if _DENIED_WORDS.search(label):
            rejected.append(f"{entry!r}: '{button.strip()}' is never pressed automatically")
            continue
        rules.append(AllowRule(pattern.strip(), label, source="CATIA_MCP_DIALOG_ALLOW"))
    return rules, rejected


def allow_rules() -> list[AllowRule]:
    return builtin_rules() + env_rules()[0]


def match_rule(
    title: str, button: str, push_buttons: list[str], rules: list[AllowRule] | None = None,
    *, complete: bool = True,
) -> AllowRule | None:
    """The rule allowing `button` on a dialog titled `title`, else None.
    Exact label comparison after normalisation; no similarity matching.

    A sole_button_only rule applies only when `button` is the one push
    button of the dialog (a button without a readable label counts as
    another choice) and `complete` is true: the caller could read every
    control, so "no other choice" is known and not just not seen."""
    label = normalize_label(button)
    if not label or _DENIED_WORDS.search(label):
        return None
    normalized = [normalize_label(p) for p in push_buttons]
    sole = normalized.count(label) == len(normalized) <= 1
    for rule in rules if rules is not None else allow_rules():
        if rule.button != label:
            continue
        if not re.search(rule.title, title or "", re.IGNORECASE):
            continue
        if rule.sole_button_only and not (sole and complete):
            continue
        return rule
    return None


# Controls that offer a choice or input besides the push buttons. 'other' is
# any child of a class this module does not know: where a button drawn by
# CATIA's own toolkit would land.
_INTERACTIVE_COUNTS = (
    "button_other", "checkbox", "radio", "edit", "combobox", "listbox", "list", "tree", "other",
)


def sole_choice_doubts(dialog: dict[str, Any], button: str) -> list[str]:
    """Reasons why `button` cannot be shown to be the dialog's only choice
    (empty when it can). Fail closed: an 'OK only' message is a standard
    dialog whose controls were all read, with one labeled push button and
    nothing else to interact with."""
    label = normalize_label(button)
    doubts: list[str] = []
    if dialog.get("controls_truncated"):
        doubts.append("its controls could not all be read (too many, or CATIA answered too slowly)")
    if dialog.get("class") != DIALOG_CLASS:
        doubts.append(
            f"it is not a standard dialog (window class {dialog.get('class')!r}), so it "
            "may draw buttons Win32 cannot see"
        )
    labels = [normalize_label(b.get("label", "")) for b in dialog.get("buttons", [])]
    if any(not text for text in labels):
        doubts.append("it has a push button without a readable label")
    if sum(1 for text in labels if text == label) > 1:
        doubts.append(f"it has more than one '{button}' button")
    counts = dialog.get("control_counts") or {}
    seen = [f"{counts[key]} {key}" for key in _INTERACTIVE_COUNTS if counts.get(key)]
    if seen:
        doubts.append("it has other controls (" + ", ".join(seen) + ")")
    return doubts


def _blockers(dialog: dict[str, Any], windows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Visible dialogs owned, directly or through other windows, by
    `dialog`: while one is open, `dialog` is waiting on it. In z-order
    (topmost first), as `windows` is."""
    owners = {w["hwnd"]: w.get("owner_hwnd") for w in windows}
    found: list[dict[str, Any]] = []
    for window in windows:
        if window["kind"] != "dialog" or window["hwnd"] == dialog["hwnd"]:
            continue
        current = owners.get(window["hwnd"])
        for _ in range(16):
            if not current:
                break
            if current == dialog["hwnd"]:
                found.append(window)
                break
            current = owners.get(current)
    return found


def _public(dialog: dict[str, Any]) -> dict[str, Any]:
    return {
        "hwnd": dialog["hwnd"],
        "title": dialog["title"],
        "modal": dialog.get("modal"),
        # False: the dialog is itself waiting on another one and cannot be
        # answered (by the user or by catia_dismiss_dialog) until that closes.
        "enabled": dialog.get("enabled"),
        "buttons": [b["label"] for b in dialog.get("buttons", [])],
        "static_text": dialog.get("static_text", []),
    }


def dismiss_dialog(
    title: str,
    button: str,
    hwnd: int | None = None,
    *,
    api: Any | None = None,
    timeout_s: float = 2.0,
) -> dict[str, Any]:
    """Press `button` on the CATIA dialog titled exactly `title`.

    Raises UnsupportedCapability off Windows, ObjectNotFound when no such
    dialog or button exists, AmbiguousTarget when several dialogs share the
    title and no hwnd picks one, PermissionDenied when the pair is not
    allowlisted (or OK cannot be shown to be the only choice), INVALID_STATE
    when the dialog is disabled or waiting on another dialog. Returns what
    was pressed, whether the dialog went away and the dialogs still open.
    """
    if _mock_mode():
        raise UnsupportedCapability(MOCK_REASON)
    api = api if api is not None else get_api()
    if api is None:
        raise UnsupportedCapability(
            "Dialogs are read and dismissed through the Win32 API, which exists on "
            "Windows only."
        )
    wanted = " ".join(str(title or "").split()).lower()
    label = normalize_label(button)
    if not wanted and hwnd is None:
        raise InvalidArgument("Pass the dialog 'title' (exactly as catia_get_ui_state lists it).")
    if not label:
        raise InvalidArgument("Pass the 'button' label to press, e.g. 'Close'.")
    windows = catia_windows(api)
    dialogs = [w for w in windows if w["kind"] == "dialog"]
    listed = [_public(d) for d in dialogs]
    matches = [
        d for d in dialogs
        if (hwnd is None or d["hwnd"] == hwnd) and (not wanted or d["title"].lower() == wanted)
    ]
    if not matches:
        raise ObjectNotFound(
            f"No open CATIA dialog titled '{title}'"
            + (f" with hwnd {hwnd}" if hwnd is not None else "")
            + ". Open dialogs: "
            + ("; ".join(repr(d["title"]) for d in listed) or "none")
            + ". Titles must match exactly (case-insensitive); read them with "
            "catia_get_ui_state."
        )
    if len(matches) > 1:
        raise AmbiguousTarget(
            f"{len(matches)} open dialogs are titled '{title}' (hwnd "
            + ", ".join(str(d["hwnd"]) for d in matches)
            + "). Pass 'hwnd' from catia_get_ui_state to pick one."
        )
    dialog = matches[0]
    # A disabled dialog, or one that owns another open dialog, is waiting on
    # that dialog. Windows blocks the user's input to it; a posted WM_COMMAND
    # would still be processed and cancel it from under the dialog on top.
    blockers = _blockers(dialog, windows)
    if blockers or not dialog["enabled"]:
        if blockers:
            first = next((b for b in blockers if b["enabled"]), blockers[0])
            reason = (
                f"it is waiting on '{first['title']}' (hwnd {first['hwnd']}). Answer "
                "that dialog first"
            )
        else:
            reason = (
                "it is disabled and waiting on another window. Re-read "
                "catia_get_ui_state and answer the topmost enabled dialog first"
            )
        raise CATIAToolError(
            f"Dialog '{dialog['title']}' cannot be answered now: {reason}.",
            code="INVALID_STATE",
        )
    push = dialog.get("buttons", [])
    labels = [b["label"] for b in push]
    target = [b for b in push if normalize_label(b["label"]) == label]
    if not target:
        raise ObjectNotFound(
            f"Dialog '{dialog['title']}' has no button '{button}'. Its buttons: "
            + (", ".join(repr(name) for name in labels) or "none readable through Win32")
            + "."
        )
    doubts = sole_choice_doubts(dialog, button)
    rule = match_rule(dialog["title"], button, labels, complete=not doubts)
    if rule is None:
        allowed = sorted({
            b["label"] for b in push
            if match_rule(dialog["title"], b["label"], labels, complete=not doubts)
        })
        only_choice = match_rule(dialog["title"], button, [button])
        other_labeled = [
            b["label"] for b in push if normalize_label(b["label"]) not in ("", label)
        ]
        if (doubts and not other_labeled and only_choice is not None
                and only_choice.sole_button_only):
            raise PermissionDenied(
                f"'{target[0]['label']}' on '{dialog['title']}' is pressed automatically "
                "only on a message that offers no other choice, and that cannot be shown "
                "for this dialog: " + "; ".join(doubts) + ". "
                + (f"Allowed here: {', '.join(allowed)}. " if allowed else "")
                + "Ask the user to answer it in CATIA (catia_get_ui_state with "
                "screenshot=true shows it)."
            )
        raise PermissionDenied(
            f"Pressing '{button}' on '{dialog['title']}' is not allowed: only "
            "non-destructive choices are pressed automatically (OK on a message with no "
            "other choice, Close, Cancel, plus pairs the user listed in "
            "CATIA_MCP_DIALOG_ALLOW; never Save/Yes/No/Delete/Overwrite). "
            + (f"Allowed here: {', '.join(allowed)}. " if allowed else "Nothing is allowed here. ")
            + "Ask the user to answer this dialog in CATIA."
        )
    if not target[0]["enabled"]:
        raise CATIAToolError(
            f"Button '{target[0]['label']}' on '{dialog['title']}' is disabled.",
            code="INVALID_STATE",
        )
    posted = bool(api.click(target[0]["hwnd"]))
    closed = False
    deadline = time.monotonic() + max(0.0, timeout_s)
    while posted:
        gone = not _safe(lambda: api.is_window(dialog["hwnd"]), False) or not _safe(
            lambda: api.is_visible(dialog["hwnd"]), False
        )
        if gone:
            closed = True
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    remaining = [_public(w) for w in catia_windows(api) if w["kind"] == "dialog"]
    return {
        "pressed": posted,
        "closed": closed,
        "dialog": _public(dialog),
        "button": target[0]["label"],
        "rule": rule.describe(),
        "remaining_dialogs": remaining,
    }


# ── Whole-window capture ──


def bgra_to_png(width: int, height: int, bgra: bytes) -> bytes:
    """Encode top-down 32-bit BGRA pixels as an RGB PNG (stdlib only)."""
    if width <= 0 or height <= 0 or len(bgra) < width * height * 4:
        raise ValueError("pixel buffer does not match the image size")
    stride = width * 4
    raw = bytearray()
    for row in range(height):
        line = bgra[row * stride:(row + 1) * stride]
        rgb = bytearray(width * 3)
        rgb[0::3] = line[2::4]
        rgb[1::3] = line[1::4]
        rgb[2::3] = line[0::4]
        raw.append(0)  # filter type: none
        raw += rgb

    def chunk(tag: bytes, payload: bytes) -> bytes:
        body = tag + payload
        return struct.pack(">I", len(payload)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
        + chunk(b"IEND", b"")
    )


def _paste(canvas: bytearray, canvas_width: int, canvas_height: int, x: int, y: int,
           width: int, height: int, pixels: bytes) -> None:
    """Copy a BGRA image into the canvas at (x, y), clipped to the canvas."""
    x0, y0 = max(x, 0), max(y, 0)
    x1, y1 = min(x + width, canvas_width), min(y + height, canvas_height)
    if x1 <= x0 or y1 <= y0:
        return
    for row in range(y0, y1):
        src = ((row - y) * width + (x0 - x)) * 4
        dst = (row * canvas_width + x0) * 4
        canvas[dst:dst + (x1 - x0) * 4] = pixels[src:src + (x1 - x0) * 4]


def capture_catia_window(
    api: Any | None = None, *, include_dialogs: bool = True
) -> dict[str, Any]:
    """Picture of CATIA's main window with its open dialogs composited at
    their screen positions. Makes no COM call, so it works while CATIA is
    blocked by the very dialog you need to see.

    Returns {width, height, bgra, windows, methods}. Raises
    UnsupportedCapability off Windows and ObjectNotFound when CATIA shows no
    main window.
    """
    if _mock_mode():
        raise UnsupportedCapability(MOCK_REASON + " Use mode='viewer'.")
    api = api if api is not None else get_api()
    if api is None:
        raise UnsupportedCapability(
            "mode='window' captures through the Win32 API (PrintWindow/BitBlt), which "
            "exists on Windows only. Use mode='viewer'."
        )
    windows = catia_windows(api, include_controls=False)
    mains = [w for w in windows if w["kind"] == "main"]
    if not mains:
        raise ObjectNotFound(
            "No visible CATIA main window was found (is CATIA running in this Windows "
            "session?)."
        )

    def area(window: dict[str, Any]) -> int:
        left, top, right, bottom = window["rect"]
        return max(0, right - left) * max(0, bottom - top)

    main = max(mains, key=area)
    if _safe(lambda: api.is_minimized(main["hwnd"]), False):
        raise CATIAToolError(
            "The CATIA window is minimized, so there is nothing to capture. Restore it "
            "in Windows, then retry.",
            code="INVALID_STATE",
        )
    targets = [main]
    if include_dialogs:
        # EnumWindows lists topmost first: paint bottom-up so the dialog in
        # front ends up on top.
        targets += [w for w in reversed(windows) if w["kind"] in {"dialog", "tool_window"}]
    shots: list[tuple[dict[str, Any], int, int, bytes, str]] = []
    skipped: list[str] = []
    for window in targets:
        try:
            width, height, pixels, method = api.capture(window["hwnd"])
        except Exception as error:  # a dialog that cannot be drawn is reported
            if window is main:
                raise
            skipped.append(f"{window['title'] or window['class']}: {error}")
            continue
        shots.append((window, width, height, pixels, method))
    left = min(s[0]["rect"][0] for s in shots)
    top = min(s[0]["rect"][1] for s in shots)
    right = max(s[0]["rect"][0] + s[1] for s in shots)
    bottom = max(s[0]["rect"][1] + s[2] for s in shots)
    canvas_width, canvas_height = right - left, bottom - top
    if canvas_width * canvas_height > 64_000_000:
        raise CATIAToolError("The CATIA windows span too large an area to capture in one image.")
    canvas = bytearray(canvas_width * canvas_height * 4)
    for window, width, height, pixels, _ in shots:
        _paste(canvas, canvas_width, canvas_height, window["rect"][0] - left,
               window["rect"][1] - top, width, height, pixels)
    return {
        "width": canvas_width,
        "height": canvas_height,
        "bgra": bytes(canvas),
        "windows": [
            {"title": s[0]["title"], "kind": s[0]["kind"], "hwnd": s[0]["hwnd"]} for s in shots
        ],
        "methods": sorted({s[4] for s in shots}),
        "skipped": skipped,
    }
