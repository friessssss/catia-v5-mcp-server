"""Write guard: protect other people's and released content.

Field report 2026-11-02 (R428 SP6): in a shared 3DSpace the server writes to
whatever editor is in front, `catia_activate_document` matches partial
captions, and saving publishes to the shared collaborative space; safety
"depended on Claude checking which window was active before each delete,
not on the MCP". Before any modifying tool the server now reads the active
object's PLM owner and maturity and refuses when:

- the object belongs to another user (owner != this user), or
- its maturity is Frozen, Released or Obsolete,

unless the call passes `allow_protected_write: true`. A write tool may also
pass `target_id` (PLM_ExternalID or exact title, from catia_status or
catia_list_documents): the call is refused when the active editor shows
something else.

Content created in this session and not yet saved has no owner or maturity
yet; it counts as the user's own. On V5 (files, no PLM attributes) only the
target_id check applies.

On 3DEXPERIENCE a target is UNREADABLE when not one PLM attribute could be
read and at least one read failed with an error (or there was no object to
read at all): its owner and maturity are then unknown, not absent, and the
write is refused unless allow_protected_write is given. An attribute that
is merely absent (the object has no GetAttributeValue, or the read returns
nothing) does not make a target unreadable, so new unsaved content, whose
id and title read fine, stays writable.
"""

from __future__ import annotations

import logging
import os
import re
import time
from typing import Any

from catia_mcp.automation import resolves, safe_get
from catia_mcp.errors import TargetMismatch, WriteProtected

logger = logging.getLogger("catia_mcp.guard")

GUARD_ARGS = ("target_id", "allow_protected_write")

# Tools that write but never into existing content: they create or open
# content, or only change the view. Every other non-read-only tool is guarded.
EXEMPT = frozenset(
    {
        "catia_connect",
        "catia_disconnect",
        "catia_new_part",
        "catia_new_product",
        "catia_new_drawing",
        "catia_open_document",
        "catia_open_from_database",
        "catia_activate_document",
        "catia_close_document",  # guarded by the server when save=true
        "catia_export",  # writes a file, never the model or the database
        "catia_drawing_print",  # prints sheets to files; the drawing is unchanged
        "catia_drawing_export_pdf",  # writes a PDF file; the drawing is unchanged
        "catia_set_view",
        "catia_fit_all",
        "catia_screenshot",
    }
)

PROTECTED_STATES = {"frozen", "released", "obsolete"}

GUARD_SCHEMA = {
    "target_id": {
        "type": "string",
        "description": (
            "Optional safety check: PLM_ExternalID or exact title of the document "
            "this call must modify (from catia_status / catia_list_documents). The "
            "call is refused if the active CATIA window shows something else."
        ),
    },
    "allow_protected_write": {
        "type": "boolean",
        "description": (
            "Override the write guard for content owned by another user or in a "
            "Frozen/Released/Obsolete state. Only with the user's explicit consent."
        ),
    },
}


def _login_file() -> Any:
    from catia_mcp.paths import state_dir

    return state_dir() / "plm_login.txt"


# Learned login, cached per file path: the guard runs before every write and
# must not read the disk each time.
_LOGIN_TTL_S = 60.0
_login_cache: dict[str, tuple[float, str]] = {}


def learn_login(owner: str | None) -> None:
    """Remember the 3DEXPERIENCE login from the owner of content this server
    just created: it can differ from the Windows user name."""
    if not owner:
        return
    path = _login_file()
    try:
        path.write_text(owner.strip(), encoding="utf-8")
    except OSError:
        pass
    _login_cache.pop(str(path), None)


def _learned_login() -> str:
    path = _login_file()
    key = str(path)
    cached = _login_cache.get(key)
    now = time.monotonic()
    if cached is not None and now - cached[0] < _LOGIN_TTL_S:
        return cached[1]
    try:
        learned = path.read_text(encoding="utf-8").strip()
    except OSError:
        learned = ""
    if len(_login_cache) > 64:
        _login_cache.clear()
    _login_cache[key] = (now, learned)
    return learned


def current_user() -> str:
    """The 3DEXPERIENCE login to compare owners against: CATIA_MCP_USER, else
    the login learned from content this server created, else the Windows
    user name (they match on the field laptop)."""
    explicit = os.environ.get("CATIA_MCP_USER")
    if explicit:
        return explicit.strip()
    learned = _learned_login()
    return (learned or os.environ.get("USERNAME") or os.environ.get("USER") or "").strip()


def same_user(owner: str, user: str) -> bool:
    """Owner vs login, tolerant of DOMAIN\\user, user@domain and case."""

    def core(name: str) -> str:
        name = name.strip().lower().rsplit("\\", 1)[-1].split("@", 1)[0]
        return re.sub(r"[^a-z0-9]", "", name)

    return core(owner) == core(user)


def _read_attr(entity: Any, name: str) -> tuple[str | None, bool]:
    """(value, failed). `failed` is True when the read itself raised an
    error: the attribute is then unknown, not absent. An object without
    GetAttributeValue (not a PLM entity) is absent, not failed."""
    try:
        reader = entity.GetAttributeValue
    except AttributeError:
        return None, False
    except Exception:  # noqa: BLE001 -- reported through `failed`
        return None, True
    try:
        value = reader(name)
    except Exception:  # noqa: BLE001 -- reported through `failed`
        return None, True
    text = str(value).strip() if value is not None else ""
    return text or None, False


def _attr(entity: Any, name: str) -> str | None:
    return _read_attr(entity, name)[0]


_TARGET_ATTRIBUTES = (
    ("id", "PLM_ExternalID"),
    ("title", "V_Name"),
    ("owner", "owner"),
    ("state", "current"),
)


def _guard_editor(conn: Any) -> Any:
    """The active editor, read so that a failure is not mistaken for
    "nothing open" (CATIAConnection.editor_for_guard)."""
    reader = getattr(conn, "editor_for_guard", None)
    return reader() if callable(reader) else conn.active_editor


def _plm_candidates(conn: Any) -> tuple[Any, list[Any]]:
    """(active editor object, PLM entities that may carry its metadata, the
    product root reference first)."""
    editor = _guard_editor(conn)
    obj = safe_get(editor, "ActiveObject")
    candidates: list[Any] = []
    for service in ("PLMProductService", "PLMProductContext"):
        try:
            # Field-proven root path (report 2026-11-02): the 3D Part / product
            # reference that carries the owner, maturity and EIN.
            ref = editor.GetService(service).RootOccurrence.ReferenceRootOccurrenceOf
        except Exception:  # noqa: BLE001 -- 3D Shape and drawing editors have none
            ref = None
        if ref is not None:
            candidates.append(ref)
            break
    if obj is not None:
        if resolves(obj, "ReferenceRootOccurrenceOf"):
            ref = safe_get(obj, "ReferenceRootOccurrenceOf")
            if ref is not None:
                candidates.append(ref)
        candidates.append(obj)
        parent = safe_get(obj, "Parent")
        if parent is not None:
            candidates.append(parent)
    return obj, candidates


def active_target(conn: Any, entity: Any = None) -> dict[str, Any]:
    """What a write would land on: title, PLM id, owner and maturity. A tool
    that writes into another editor than the active one (a drawing found by
    title) passes that object's PLM `entity`."""
    if entity is not None:
        info: dict[str, Any] = {}
        failures = 0
        for key, attribute in _TARGET_ATTRIBUTES:
            info[key], failed = _read_attr(entity, attribute)
            failures += failed
        if getattr(conn, "is_3dx", False) and failures and not any(info.values()):
            info["unreadable"] = True
        info["title"] = info["title"] or str(safe_get(entity, "Name", "") or "") or None
        return info
    if not conn.is_3dx:
        doc = safe_get(conn.app, "ActiveDocument")
        return {
            "title": str(safe_get(doc, "Name", "") or "") or None,
            "id": str(safe_get(doc, "FullName", "") or "") or None,
            "owner": None,
            "state": None,
        }
    obj, candidates = _plm_candidates(conn)
    info = {"title": None, "id": None, "owner": None, "state": None}
    failures = 0
    for candidate in candidates:
        for key, attribute in _TARGET_ATTRIBUTES:
            value, failed = _read_attr(candidate, attribute)
            failures += failed
            if info[key] is None and value is not None:
                info[key] = value
        if info["id"] and info["owner"] and info["state"]:
            break
    if not candidates or (failures and not any(info.values())):
        # Nothing to read, or every read that was answered failed: owner
        # and maturity are unknown, which is not the same as absent.
        info["unreadable"] = True
    elif failures and not (info["owner"] or info["state"]):
        logger.warning(
            "Write guard: %d attribute read(s) failed on '%s'; owner and maturity "
            "were not read, the object is treated as new unsaved content",
            failures, info["id"] or info["title"],
        )
    if info["title"] is None:
        info["title"] = str(safe_get(obj, "Name", "") or "") or None
    info["caption"] = str(safe_get(safe_get(conn.app, "ActiveWindow"), "Caption", "") or "") or None
    return info


def target_identity(conn: Any) -> tuple | None:
    """Cheap identity of what the active 3DEXPERIENCE editor shows: the
    connection generation, the active window's caption (unique per window)
    and the in-work object's name. Three COM reads instead of the dozen or
    more active_target() makes. None when it cannot be read."""
    try:
        caption = str(conn.app.ActiveWindow.Caption)
        obj = conn.app.ActiveEditor.ActiveObject
        name = str(safe_get(obj, "Name", "") or "")
    except Exception:  # noqa: BLE001 -- no window / editor: do not cache
        return None
    return (getattr(conn, "generation", 0), caption, name)


def cacheable(target: dict[str, Any]) -> bool:
    """An unreadable target, or one of which nothing is known, is read
    again next time: a failed read must not be remembered as "no owner"."""
    if target.get("unreadable"):
        return False
    return any(target.get(key) for key in ("id", "owner", "state"))


class TargetCache:
    """active_target() per (connection generation, active editor identity)
    with a short TTL. A different window in front changes the identity, so
    a hand-made window switch is seen at once; the TTL bounds how long an
    owner or maturity change made in the same window can go unnoticed.
    V5 targets are never cached (two plain reads, field-validated path)."""

    def __init__(self, ttl_s: float = 2.0) -> None:
        self.ttl_s = ttl_s
        self._key: tuple | None = None
        self._at = 0.0
        self._target: dict[str, Any] | None = None
        self.hits = 0
        self.reads = 0

    def invalidate(self) -> None:
        self._key = None
        self._target = None

    def get(self, conn: Any) -> dict[str, Any]:
        if not getattr(conn, "is_3dx", False) or self.ttl_s <= 0:
            self.reads += 1
            return active_target(conn)
        key = target_identity(conn)
        now = time.monotonic()
        if (
            key is not None
            and key == self._key
            and self._target is not None
            and now - self._at < self.ttl_s
        ):
            self.hits += 1
            return dict(self._target)
        self.reads += 1
        target = active_target(conn)
        if key is not None and cacheable(target):
            self._key, self._at, self._target = key, now, dict(target)
        else:
            self.invalidate()
        return target


# Window captions carry the revision and window number after the title
# ("PART A:1", "PART A.1:2") and keep the old title after a rename (field
# report 2026-11-03).
_CAPTION_SUFFIX = re.compile(r"\s+[A-Z]{1,3}(?:\.\d+)?:\d+$")
_WINDOW_NUMBER = re.compile(r":\d+$")


def _caption_forms(caption: str | None) -> set[str]:
    if not caption:
        return set()
    text = caption.strip()
    return {text.lower(), _WINDOW_NUMBER.sub("", text).lower(), _CAPTION_SUFFIX.sub("", text).lower()}


def matches_target(target: dict[str, Any], target_id: str) -> bool:
    """target_id names the object by PLM id (stable), by title, or by window
    caption with or without its ' A:1' revision:window suffix."""
    wanted = target_id.strip()
    if target.get("id") and wanted.lower() == str(target["id"]).lower():
        return True
    names = _caption_forms(target.get("caption"))
    if target.get("title"):
        names.add(str(target["title"]).strip().lower())
    return wanted.lower() in names or _CAPTION_SUFFIX.sub("", wanted).lower() in names


def _norm(value: str | None) -> str:
    return re.sub(r"[\s_-]", "", (value or "").lower())


def check(
    conn: Any,
    tool: str,
    target_id: str | None,
    override: bool,
    target: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Raise when `tool` would modify a protected or unexpected object;
    return the target description otherwise (logged by the caller). Pass
    an already read `target` to avoid reading the attributes twice."""
    target = target if target is not None else active_target(conn)
    shown = target["title"] or target["id"] or "the active window"
    if target_id and not matches_target(target, target_id):
        raise TargetMismatch(
            f"{tool} was meant for '{target_id}', but the active CATIA window shows "
            f"'{shown}' (id {target['id'] or 'unknown'}). Nothing was changed. "
            "Activate the right window with catia_activate_document (it accepts the PLM "
            "id), then retry. Prefer the PLM id as target_id: titles change on rename."
        )
    if override:
        return target
    if target.get("unreadable"):
        raise WriteProtected(
            f"{tool} was not run: the owner and maturity of '{shown}' could not be "
            "read (the object it would modify could not be identified), so it may "
            "belong to someone else or be released. Nothing was changed. Check "
            "catia_status; pass allow_protected_write=true only if the user explicitly "
            "asked to modify what is in front."
        )
    owner = target["owner"]
    user = current_user()
    if owner and user and not same_user(owner, user):
        raise WriteProtected(
            f"'{shown}' is owned by {owner}, not {user}; {tool} would modify someone "
            "else's content in the shared database, so nothing was changed. Make a copy "
            "or ask the owner. Pass allow_protected_write=true only if the user "
            "explicitly asked to change it (set CATIA_MCP_USER if your 3DEXPERIENCE "
            "login differs from your Windows user name)."
        )
    if _norm(target["state"]) in PROTECTED_STATES:
        raise WriteProtected(
            f"'{shown}' is {target['state']}; {tool} would modify released or frozen "
            "content, so nothing was changed. Create a new revision first, or pass "
            "allow_protected_write=true only if the user explicitly asked for it."
        )
    return target


# catia_run_python audit: calls that delete, publish or move content.
_RISKY_CALL = re.compile(
    r"\.\s*(Delete|Remove|Save|SaveAs|PLMPropagate|Propagate|Paste|Close|Cut)\s*\(",
    re.IGNORECASE,
)


def risky_calls(code: str) -> list[str]:
    """Distinct risky member calls a script makes (static scan, for the log
    and the result's warnings)."""
    seen: list[str] = []
    for match in _RISKY_CALL.finditer(code):
        name = match.group(1)
        if name not in seen:
            seen.append(name)
    return seen

