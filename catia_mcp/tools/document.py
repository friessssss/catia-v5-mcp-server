"""Document management tools for CATIA V5 and CATIA 3DEXPERIENCE.

V5: create, open, save, close and list file-based documents (Part, Product,
Drawing). 3DEXPERIENCE: the same tools map onto PLM services: new content
through PLMNewService, save through PLMPropagateService (to the 3DSpace
database), and "documents" are the editors / windows open in the session.
Database search and open live in tools/plm.py.

Every tool returns a structured operation_result.

Unsaved changes: catia_close_document never drops work silently. It closes
without a flag only when the document is known to be clean (V5
Document.Saved; for a V5 product also every other open document, because
closing a product can unload its children: the refusal lists them, and
save=true saves only the product and names the others). On 3DEXPERIENCE no documented automation member reports
whether an editor's content is modified, so "clean" is never assumed there:
the caller must pass save=true or discard_changes=true, and the refusal
(UNSAVED_CHANGES) lists what is known to be unsaved (content that never
reached the database).

Save scope: a 3DEXPERIENCE save propagates every modified object loaded in
the editor. The preview and the save result name the loaded child references
(never-saved ones are certain to be written; protected ones are flagged).
"""

from __future__ import annotations

import os
import re
from typing import Any

from catia_mcp.automation import com_name, iter_items, resolves, safe_get
from catia_mcp.connection import CATIAConnection
from catia_mcp.errors import (
    AmbiguousTarget,
    CATIAToolError,
    InvalidArgument,
    ObjectNotFound,
    UnsavedChanges,
    UnsupportedCapability,
    after_mutation,
)
from catia_mcp.plm import (
    DEFAULT_PLM_TYPE_ENV,
    PART_TYPE_ENV,
    PRODUCT_TYPE_ENV,
    PLMSession,
    file_alerts_off,
)
from catia_mcp.results import operation_result
from catia_mcp.tools._contract import READ, WRITE, explicit, hints


def _mtime(path: str) -> int | None:
    """Modification time of an existing file, else None."""
    try:
        return os.stat(path).st_mtime_ns if os.path.isfile(path) else None
    except OSError:
        return None


def _same(a: Any, b: Any) -> bool:
    """COM identity (pywin32 compares the underlying IUnknown)."""
    try:
        return bool(a == b)
    except Exception:
        return a is b


DB_SAVE_NOTE = (
    "On 3DEXPERIENCE this writes to the shared 3DSpace database (visible to "
    "other users according to your collaborative space)."
)


_READ_ONLY = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

# Child references named individually in a save preview message (all of them
# are in data.children).
_NAMED_CHILDREN = 8


def _protected_state(state: str | None) -> bool:
    from catia_mcp import guard

    return re.sub(r"[\s_-]", "", (state or "").lower()) in guard.PROTECTED_STATES


# MCP hints of the tools whose definitions do not carry their own.
_HINTS = {
    "catia_connect": hints(False, idempotent=True),
    "catia_disconnect": hints(False, idempotent=True),
    "catia_new_part": WRITE,
    "catia_new_product": WRITE,
    # Saving publishes to the shared space on 3DEXPERIENCE / overwrites a file.
    "catia_save_document": hints(False, destructive=True),
    "catia_get_active_document_info": READ,
    "catia_activate_document": hints(False, idempotent=True),
}


class DocumentTools:
    """Tools for managing CATIA documents (V5) and editors (3DEXPERIENCE)."""

    def __init__(self, connection: CATIAConnection) -> None:
        self.conn = connection
        self.plm = PLMSession(connection)

    def get_tool_definitions(self) -> list[dict[str, Any]]:
        return explicit(self._tool_definitions(), _HINTS)

    def _tool_definitions(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "catia_connect",
                "description": (
                    "Attach to the running CATIA V5 or CATIA 3DEXPERIENCE session "
                    "(platform detected automatically) and report its version. Optional: "
                    "every CATIA tool attaches on its own. CATIA is launched only when "
                    "the server runs with CATIA_MCP_LAUNCH=1; otherwise start CATIA (and "
                    "log in on 3DEXPERIENCE) first."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                },
            },
            {
                "name": "catia_disconnect",
                "description": "Disconnect from CATIA (does not close CATIA).",
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                },
            },
            {
                "name": "catia_new_part",
                "description": (
                    "Create a new empty Part for single-body 3D modeling (sketches + "
                    "features). V5: a CATPart document. 3DEXPERIENCE: a 3D Part "
                    "(product + shape; drawable and insertable into assemblies) or, as "
                    "a last resort, a standalone 3D Shape (cannot be put on a drawing or "
                    "into an assembly), created in session only; nothing reaches the "
                    "database until catia_save_document. Sites often use customized "
                    "part types: if 3D Part creation is refused, ask the user to open "
                    "any 3D Part they made in the UI, then retry: the tool learns the "
                    "site's part type from it (and remembers a type that worked)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "Optional name (V5 part name; 3DEXPERIENCE title V_Name)",
                        },
                        "plm_type": {
                            "type": "string",
                            "description": (
                                "3DEXPERIENCE only: 'auto' (default), '3DPart', '3DShape', or "
                                "a site-customized PLM type name (e.g. 'XYZ_Part'). 'auto' "
                                "tries, skipping any type refused on this machine (each "
                                "refusal shows the user a licence dialog): the type that "
                                f"worked before, {PART_TYPE_ENV}, the customized type of any "
                                "3D Part open in the session, '3DPart', and finally a 3D "
                                f"Shape. {DEFAULT_PLM_TYPE_ENV}=3DShape on the server skips "
                                "the 3D Part attempts. An explicit type is always attempted "
                                "and never falls back."
                            ),
                        },
                    },
                },
            },
            {
                "name": "catia_new_product",
                "description": (
                    "Create a new empty Product (assembly). V5: a CATProduct document. "
                    "3DEXPERIENCE: a Physical Product (VPMReference or the site's "
                    "customized type). If creation is refused, ask the user to open any "
                    "Physical Product they made in the UI, then retry: the tool learns "
                    "the site's product type from it."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "Optional name for the product/assembly",
                        },
                        "plm_type": {
                            "type": "string",
                            "description": (
                                "3DEXPERIENCE only: 'auto' (default) or a PLM type name. "
                                "'auto' tries the type that worked before, "
                                f"{PRODUCT_TYPE_ENV}, the customized type of any Physical "
                                "Product open in the session, then 'VPMReference', skipping "
                                "types refused on this machine."
                            ),
                        },
                    },
                },
            },
            {
                "name": "catia_open_document",
                "description": (
                    "CATIA V5 only: open an existing document from an absolute file path "
                    "(.CATPart, .CATProduct, .CATDrawing). On 3DEXPERIENCE content lives "
                    "in the database: this tool fails with UNSUPPORTED_CAPABILITY without "
                    "touching CATIA; use catia_search_database / catia_open_from_database."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "file_path": {
                            "type": "string",
                            "description": "Absolute path of the CATIA V5 document to open",
                        },
                    },
                    "required": ["file_path"],
                    "additionalProperties": False,
                },
                "annotations": {
                    "title": "Open a V5 document file",
                    "readOnlyHint": False,
                    "destructiveHint": False,
                    "idempotentHint": False,
                    "openWorldHint": False,
                },
            },
            {
                "name": "catia_save_document",
                "description": (
                    "Save the active document. V5: Save, or Save As when file_path is "
                    "given. 3DEXPERIENCE: saves (propagates) the active editor's content "
                    "to the 3DSpace database; file_path is not accepted there (use "
                    "catia_export to write a file). It writes every modified object "
                    "loaded in that editor (also children), while the write guard only "
                    "checks the root object: use preview first. The preview and the "
                    "result list the loaded child references in data.children "
                    "(never_saved ones will be created; protected ones are flagged). "
                    + DB_SAVE_NOTE
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "file_path": {
                            "type": "string",
                            "description": "V5 only: new file path for Save As",
                        },
                        "preview": {
                            "type": "boolean",
                            "description": (
                                "Only report what would be written (title, PLM id, owner, "
                                "maturity, loaded children); save nothing. Use it before a "
                                "3DEXPERIENCE save: saving publishes to the shared "
                                "collaborative space."
                            ),
                        },
                    },
                },
            },
            {
                "name": "catia_close_document",
                "description": (
                    "Close the active document (V5) or the active editor window "
                    "(3DEXPERIENCE). Never drops work silently: a document with unsaved "
                    "changes, or whose state cannot be read (always the case on "
                    "3DEXPERIENCE), is only closed with save=true (save first; publishes "
                    "to the database on 3DEXPERIENCE) or discard_changes=true (lose the "
                    "changes). Otherwise it fails with UNSAVED_CHANGES and closes nothing. "
                    "V5 product: other open documents with unsaved changes (children the "
                    "close can unload) also cause the refusal and are listed; save=true "
                    "saves only the product itself and reports the others in "
                    "data.other_unsaved_documents. Ask the user which one they want."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "save": {
                            "type": "boolean",
                            "description": "Save before closing (default false)",
                            "default": False,
                        },
                        "discard_changes": {
                            "type": "boolean",
                            "description": (
                                "Close without saving and lose unsaved changes (default "
                                "false). Only with the user's explicit consent."
                            ),
                            "default": False,
                        },
                        # Declared here because this tool is exempt from the
                        # generic guard wiring; the server applies the guard
                        # (and consumes both) when save=true.
                        "target_id": {
                            "type": "string",
                            "description": (
                                "With save=true: PLM_ExternalID or exact title the save must "
                                "apply to; refused if another window is active."
                            ),
                        },
                        "allow_protected_write": {
                            "type": "boolean",
                            "description": (
                                "With save=true: override the write guard for content owned "
                                "by another user or Frozen/Released/Obsolete."
                            ),
                        },
                    },
                    "additionalProperties": False,
                },
                "annotations": {
                    "title": "Close the active document",
                    "readOnlyHint": False,
                    "destructiveHint": True,
                    "idempotentHint": False,
                    "openWorldHint": False,
                },
            },
            {
                "name": "catia_list_documents",
                "description": (
                    "List open documents (V5) or open editors (3DEXPERIENCE) with type, "
                    "title, PLM id, revision, maturity, is_active and is_modified. "
                    "is_modified is true / false on V5 (Document.Saved); on 3DEXPERIENCE "
                    "it is true for content never saved to the database and null "
                    "(unknown) otherwise, because no documented member reports it."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                "annotations": {"title": "List open documents", **_READ_ONLY},
            },
            {
                "name": "catia_get_active_document_info",
                "description": (
                    "Get detailed info about the active document / editor: name, type, "
                    "PLM attributes (3DEXPERIENCE), part bodies, features, geometrical "
                    "sets, components."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                },
            },
            {
                "name": "catia_activate_document",
                "description": (
                    "Bring an open document (V5, by name e.g. 'Part1.CATPart') or editor "
                    "window (3DEXPERIENCE, by PLM id, window caption or part of it) to the "
                    "front so the next tools act on it. Most tools act on the active one. "
                    "Prefer the PLM id (from catia_list_documents / catia_status): window "
                    "captions keep the old title after a rename."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": (
                                "PLM id, document name, title, or part of the window caption"
                            ),
                        },
                    },
                    "required": ["name"],
                },
            },
        ]


    def execute(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        match tool_name:
            case "catia_connect":
                return self._connection_result(tool_name, self.conn.connect())
            case "catia_disconnect":
                return self._connection_result(tool_name, self.conn.disconnect())
            case "catia_new_part":
                return self._new_part(arguments.get("name"), arguments.get("plm_type") or "auto")
            case "catia_new_product":
                return self._new_product(arguments.get("name"), arguments.get("plm_type") or "auto")
            case "catia_open_document":
                return self._open_document(arguments["file_path"])
            case "catia_save_document":
                return self._save_document(
                    arguments.get("file_path"), bool(arguments.get("preview", False))
                )
            case "catia_close_document":
                return self._close_document(
                    bool(arguments.get("save", False)), bool(arguments.get("discard_changes", False))
                )
            case "catia_list_documents":
                return self._list_documents()
            case "catia_get_active_document_info":
                return self._get_active_document_info()
            case "catia_activate_document":
                message, data = self._activate_details(arguments["name"])
                return self._ok("catia_activate_document", message, data, modified=False)
            case _:
                raise ValueError(f"Unknown document tool: {tool_name}")

    @staticmethod
    def _ok(
        tool: str,
        message: str,
        data: dict[str, Any],
        *,
        modified: bool | None,
        warnings: list[str] | None = None,
        code: str = "OK",
    ) -> dict[str, Any]:
        return operation_result(
            tool=tool, ok=True, code=code, message=message, data=data, modified=modified, warnings=warnings
        )

    def _connection_result(self, tool: str, message: str) -> dict[str, Any]:
        connected = bool(self.conn.is_connected)
        data: dict[str, Any] = {"connected": connected}
        if connected:
            data["platform"] = self.conn.platform
            data["platform_label"] = self.conn.platform_label
        return self._ok(tool, str(message), data, modified=False)

    # ── New ──

    def _new_part(self, name: str | None = None, plm_type: str = "auto") -> dict[str, Any]:
        self.conn.ensure_connected()
        if self.conn.is_3dx:
            return self._new_part_3dx(name, plm_type)
        if plm_type != "auto":
            raise InvalidArgument("plm_type applies to 3DEXPERIENCE only; omit it on CATIA V5.")
        docs = self.conn.documents
        doc = docs.Add("Part")
        warnings: list[str] = []
        rename_note = ""
        if name:
            try:
                doc.Part.Name = name
            except Exception as e:
                rename_note = f" (rename to '{name}' not supported by this CATIA version: {e})"
                warnings.append(rename_note.strip(" ()"))
        part_name = doc.Part.Name
        self.conn.refresh_display()
        return self._ok(
            "catia_new_part",
            f"Created new Part document: '{part_name}'{rename_note}",
            {
                "platform": "V5",
                "kind": "part",
                "name": str(part_name),
                "document": com_name(doc, str(part_name)),
                "requested_name": name,
                "saved": False,
            },
            modified=True,
            warnings=warnings,
        )

    def _new_part_3dx(self, name: str | None, plm_type: str) -> dict[str, Any]:
        # Refusals raise at once and are cached per connection (plm.py), so
        # a site without the 3D Part role no longer waits ~55 s per call.
        created, note = self.plm.create_part(plm_type)
        with after_mutation():
            part = self.conn.get_active_part()
            title = self._apply_title(name, part)
        self.conn.refresh_display()
        return self._ok(
            "catia_new_part",
            f"Created new {created} '{title}' in the session (not yet saved to the "
            f"database)." + (f" {note}" if note else ""),
            {
                "platform": "3DEXPERIENCE",
                "kind": "part",
                "created_type": created,
                "title": title,
                "requested_name": name,
                "object": self._active_summary(),
                "saved": False,
                "note": note or None,
            },
            modified=True,
            warnings=[note] if note else None,
        )

    def _active_summary(self) -> dict[str, Any]:
        """Normalized PLM summary of the active editor's object (best effort)."""
        try:
            plm_object = self.plm.plm_object_of(self.conn.active_object())
            return self.plm.summary(plm_object) if plm_object is not None else {}
        except Exception:
            return {}

    def _apply_title(self, name: str | None, part: Any) -> str:
        """Set V_Name on the new content: the reference (3D Part, product) or
        rep (3D Shape), plus the shape rep of a 3D Part."""
        active = self.conn.active_object()
        if name:
            targets = []
            plm_object = self.plm.plm_object_of(active)
            if plm_object is not None:
                targets.append(plm_object)
            rep = safe_get(part, "Parent") if part is not None else None
            if (
                rep is not None
                and resolves(rep, "SetAttributeValue")
                and not any(_same(rep, t) for t in targets)
            ):
                targets.append(rep)
            applied = [self.plm.set_title(t, name) for t in targets]
            if not any(applied):
                return f"{self.plm.title_of(active)} (title '{name}' could not be applied)"
        return self.plm.title_of(active)

    def _new_product(self, name: str | None = None, plm_type: str = "auto") -> dict[str, Any]:
        self.conn.ensure_connected()
        if self.conn.is_3dx:
            # Refused types are cached on disk (each refusal shows a licence
            # dialog) and never retried by 'auto'; see PLMSession.create_product.
            created, note = self.plm.create_product(plm_type)
            with after_mutation():
                title = self._apply_title(name, None)
            self.conn.refresh_display()
            label = "Physical Product" if created == "VPMReference" else f"Physical Product ({created})"
            return self._ok(
                "catia_new_product",
                f"Created new {label} '{title}' in the session (not yet saved)."
                + (f" {note}" if note else ""),
                {
                    "platform": "3DEXPERIENCE",
                    "kind": "product",
                    "created_type": created,
                    "title": title,
                    "requested_name": name,
                    "object": self._active_summary(),
                    "saved": False,
                    "note": note or None,
                },
                modified=True,
                warnings=[note] if note else None,
            )
        if plm_type != "auto":
            raise InvalidArgument("plm_type applies to 3DEXPERIENCE only; omit it on CATIA V5.")
        docs = self.conn.documents
        doc = docs.Add("Product")
        rename_note = ""
        if name:
            try:
                doc.Product.Name = name
            except Exception as e:
                rename_note = f" (rename to '{name}' not supported by this CATIA version: {e})"
            else:
                if doc.Product.Name != name:
                    rename_note = (
                        f" (requested name '{name}' was not applied by CATIA; "
                        f"kept '{doc.Product.Name}')"
                    )
        product_name = doc.Product.Name
        self.conn.refresh_display()
        return self._ok(
            "catia_new_product",
            f"Created new Product (assembly) document: '{product_name}'{rename_note}",
            {
                "platform": "V5",
                "kind": "product",
                "name": str(product_name),
                "document": com_name(doc, str(product_name)),
                "requested_name": name,
                "saved": False,
            },
            modified=True,
            warnings=[rename_note.strip(" ()")] if rename_note else None,
        )

    # ── Open ──

    def _open_document(self, file_path: str) -> dict[str, Any]:
        self.conn.ensure_connected()
        if self.conn.is_3dx:
            # Never Documents.Open on 3DEXPERIENCE: R428 still exposes a
            # compatibility Documents collection, and a file open there
            # either fails deep in COM or imports content the user did not
            # ask to bring into the database session.
            raise UnsupportedCapability(
                "catia_open_document opens CATIA V5 files; on 3DEXPERIENCE content lives "
                "in the 3DSpace database. Nothing was opened. Find the object with "
                "catia_search_database and open it with catia_open_from_database (by "
                "title, plm_external_id or physical_id). To bring a V5 file into the "
                "database, import it in the CATIA UI first."
            )
        # Refuse a missing file before Documents.Open: on a bad path it raises
        # a bare COM error (or a modal on some releases). CATIA resolves a
        # relative path against its own working directory, not the server's,
        # so a relative path is refused too. UNC and drive paths are checked
        # the same way; os.path.exists is False on a machine that cannot see them.
        if not os.path.isabs(file_path):
            raise InvalidArgument(
                f"file_path must be absolute (got {file_path!r}): CATIA resolves "
                "relative paths against its own working directory."
            )
        if not os.path.isfile(file_path):
            raise ObjectNotFound(
                f"File not found: {file_path}. Pass the full path of an existing "
                ".CATPart / .CATProduct / .CATDrawing visible from the machine running "
                "the server."
            )
        docs = self.conn.documents
        doc = docs.Open(file_path)
        with after_mutation():
            name = com_name(doc, os.path.basename(file_path))
            data = {
                "platform": "V5",
                "name": name,
                "path": str(safe_get(doc, "FullName", "") or file_path),
                "type": self._v5_type(doc),
            }
        return self._ok(
            "catia_open_document", f"Opened document: '{name}' from {file_path}", data, modified=False
        )

    # ── Modification state ──

    @staticmethod
    def _v5_type(doc: Any) -> str:
        if resolves(doc, "Part"):
            return "CATPart"
        if resolves(doc, "Product"):
            return "CATProduct"
        if resolves(doc, "Sheets"):
            return "CATDrawing"
        return "Other"

    @staticmethod
    def _v5_state(doc: Any) -> dict[str, Any]:
        """V5 Document.Saved: False when the document has unsaved changes."""
        saved = safe_get(doc, "Saved")
        if isinstance(saved, (bool, int)):
            return {"is_modified": not bool(saved), "is_modified_source": "Document.Saved"}
        return {"is_modified": None, "is_modified_source": None}

    def _editor_state(self, editor: Any, is_active: bool) -> dict[str, Any]:
        """Modification state of a 3DEXPERIENCE editor's content.

        No documented automation member reports it, so the answer is True
        (content that never reached the database, or the compatibility
        document says it is unsaved) or None (unknown); never False."""
        obj = safe_get(editor, "ActiveObject")
        plm_object = None
        if obj is not None:
            try:
                plm_object = self.plm.plm_object_of(obj)
            except Exception:
                plm_object = None
        if plm_object is not None and self.plm.never_saved(plm_object):
            return {
                "is_modified": True,
                "is_modified_source": "never saved to the database (no owner / maturity yet)",
            }
        if is_active:
            # UNVALIDATED LIVE: R428 exposes a compatibility document; its
            # Saved flag is only trusted when it says "unsaved".
            document = safe_get(self.conn.app, "ActiveDocument")
            if document is not None and safe_get(document, "Saved") is False:
                return {"is_modified": True, "is_modified_source": "ActiveDocument.Saved"}
        return {"is_modified": None, "is_modified_source": None}

    # ── Save ──

    def _save_target(self) -> dict[str, Any] | None:
        from catia_mcp import guard

        try:
            return guard.active_target(self.conn)
        except Exception:  # noqa: BLE001 -- description only
            return None

    def _describe_save_target(self, target: dict[str, Any] | None = None) -> str:
        if target is None:
            target = self._save_target()
        if target is None:
            return ""
        parts = [f"id {target['id'] or 'not yet in the database'}"]
        if target["owner"]:
            parts.append(f"owner {target['owner']}")
        if target["state"]:
            parts.append(f"maturity {target['state']}")
        return " (" + ", ".join(parts) + ")"

    def _save_scope(self) -> dict[str, Any]:
        """Child references loaded in the active 3DEXPERIENCE editor that a
        save also writes when they are modified. Read-only, best effort."""
        from catia_mcp import guard

        scope: dict[str, Any] = {
            "children": [],
            "children_complete": True,
            "never_saved": [],
            "protected": [],
            "available": False,
        }
        try:
            root = self.plm.root_occurrence_of(self.conn.active_editor)
            if root is None:
                scope["available"] = True  # 3D Shape / drawing: no children
                return scope
            rows, complete = self.plm.loaded_references(root)
        except Exception as error:  # noqa: BLE001 -- the preview must still answer
            scope["error"] = str(error)
            return scope
        user = guard.current_user()
        for row in rows:
            reasons = []
            owner = row.get("owner")
            if owner and user and not guard.same_user(str(owner), user):
                reasons.append(f"owned by {owner}")
            if _protected_state(row.get("maturity")):
                reasons.append(f"maturity {row['maturity']}")
            row["protected"] = "; ".join(reasons) or None
            row["write_state"] = (
                "never saved: will be created in the database"
                if row["never_saved"]
                else "written only if modified (modification state is not readable)"
            )
            label = str(row.get("title") or row.get("name") or "<unnamed>")
            if row["never_saved"]:
                scope["never_saved"].append(label)
            if row["protected"]:
                scope["protected"].append(f"{label} ({row['protected']})")
        scope.update(children=rows, children_complete=complete, available=True)
        return scope

    @staticmethod
    def _scope_text(scope: dict[str, Any]) -> str:
        if not scope["available"]:
            return " The loaded children could not be listed."
        children = scope["children"]
        if not children:
            return ""

        def named(labels: list[str]) -> str:
            shown = ", ".join(labels[:_NAMED_CHILDREN])
            return shown + (f", and {len(labels) - _NAMED_CHILDREN} more" if len(labels) > _NAMED_CHILDREN else "")

        text = (
            f" {len(children)} child reference(s) are loaded in this editor"
            + ("" if scope["children_complete"] else " (list truncated)")
            + "; a save also writes every modified one."
        )
        if scope["never_saved"]:
            text += f" Never saved, will be created: {named(scope['never_saved'])}."
        if scope["protected"]:
            text += f" Protected, written only if modified: {named(scope['protected'])}."
        return text

    @staticmethod
    def _scope_warnings(scope: dict[str, Any]) -> list[str]:
        warnings = []
        if not scope["available"]:
            warnings.append(
                "The child references loaded in this editor could not be listed"
                + (f" ({scope['error']})" if scope.get("error") else "")
                + "; the save scope beyond the root object is unknown."
            )
        if scope["protected"]:
            warnings.append(
                "Loaded children owned by another user or Frozen/Released/Obsolete: "
                + "; ".join(scope["protected"])
                + ". The write guard checks only the root object; a save writes these too "
                "if they were modified in this session."
            )
        if scope["children"]:
            warnings.append(
                "Which loaded children are modified cannot be read through the automation "
                "API: only never-saved children are certain to be written."
            )
        return warnings

    def _save_document(self, file_path: str | None = None, preview: bool = False) -> dict[str, Any]:
        tool = "catia_save_document"
        if self.conn.is_3dx:
            if file_path:
                raise InvalidArgument(
                    "3DEXPERIENCE has no Save As to a file: content is saved to the "
                    "database. Omit file_path to save, or use catia_export to write a "
                    "STEP/STL/... file."
                )
            title = self.plm.title_of(self.conn.active_object())
            target = self._save_target()
            details = self._describe_save_target(target)
            scope = self._save_scope()
            data: dict[str, Any] = {
                "platform": "3DEXPERIENCE",
                "preview": preview,
                "saved": False,
                "root": {"title": title, **(target or {})},
                "children": scope["children"],
                "children_complete": scope["children_complete"],
                "children_never_saved": scope["never_saved"],
                "children_protected": scope["protected"],
            }
            warnings = self._scope_warnings(scope)
            if preview:
                return self._ok(
                    tool,
                    f"Preview, nothing saved: saving would propagate '{title}'{details} and "
                    "the modified content loaded in its editor to the shared 3DEXPERIENCE "
                    "database, under your name." + self._scope_text(scope)
                    + " Call again without preview to save.",
                    data,
                    modified=False,
                    warnings=warnings,
                )
            self.plm.propagate()
            data["saved"] = True
            return self._ok(
                tool,
                f"Saved '{title}'{details} (active editor content) to the 3DEXPERIENCE "
                "database." + self._scope_text(scope),
                data,
                modified=True,
                warnings=warnings,
            )
        doc = self.conn.active_document
        others = self._v5_other_unsaved(doc)
        other_warning = (
            [
                "Other open documents have unsaved changes that this save does not write: "
                + ", ".join(others)
                + "."
            ]
            if others
            else []
        )
        if preview:
            where = file_path or str(safe_get(doc, "FullName", "") or "its current file")
            return self._ok(
                tool,
                f"Preview, nothing saved: would write '{com_name(doc)}' to {where}."
                + (f" Not written by this save (unsaved): {', '.join(others)}." if others else ""),
                {
                    "platform": "V5",
                    "preview": True,
                    "saved": False,
                    "document": com_name(doc),
                    "path": where,
                    **self._v5_state(doc),
                    "other_unsaved_documents": others,
                },
                modified=False,
                warnings=other_warning,
            )
        # DisplayFileAlerts=False: an overwrite / "save in a newer level"
        # prompt would otherwise block SaveAs/Save, and the worker with it.
        # With alerts off, SaveAs overwrites an existing file silently.
        if file_path:
            if not os.path.isabs(file_path):
                # The existence check below runs in the server's working
                # directory, CATIA's SaveAs in its own: refuse rather than
                # report a false failure (or write somewhere unexpected).
                raise InvalidArgument(
                    f"file_path must be absolute (got {file_path!r}): CATIA resolves "
                    "relative paths against its own working directory."
                )
            before_mtime = _mtime(file_path)
            with file_alerts_off(self.conn.app):
                doc.SaveAs(file_path)
            with after_mutation():
                # CATIA may append the document's extension to a bare path;
                # check the file it reports having written.
                written = str(safe_get(doc, "FullName", "") or file_path)
                if _mtime(written) is not None and _mtime(file_path) is None:
                    file_path = written
                after_mtime = _mtime(file_path)
                if after_mtime is None:
                    raise ObjectNotFound(
                        f"SaveAs returned but no file exists at {file_path}. CATIA may "
                        "have saved elsewhere (check the extension matches the document "
                        "type) or refused silently.",
                        modified=None,
                    )
            note = ""
            overwritten: bool | None = None
            warnings = list(other_warning)
            if before_mtime is not None:
                overwritten = after_mtime != before_mtime
                note = (
                    " (an existing file was overwritten)"
                    if overwritten
                    else " (warning: a file already existed there and its modification "
                    "time did not change, so the save could not be confirmed)"
                )
                if not overwritten:
                    warnings.append(
                        "A file already existed at the path and its modification time did "
                        "not change: the save could not be confirmed."
                    )
            return self._ok(
                tool,
                f"Document saved as: {file_path}{note}",
                {
                    "platform": "V5",
                    "preview": False,
                    "saved": True,
                    "save_confirmed": overwritten is not False,
                    "path": file_path,
                    "existing_file_overwritten": overwritten,
                    "other_unsaved_documents": others,
                },
                modified=True,
                warnings=warnings,
            )
        with file_alerts_off(self.conn.app):
            doc.Save()
        name = com_name(doc)
        return self._ok(
            tool,
            f"Document '{name}' saved",
            {
                "platform": "V5",
                "preview": False,
                "saved": True,
                "document": name,
                "path": str(safe_get(doc, "FullName", "") or "") or None,
                "other_unsaved_documents": others,
            },
            modified=True,
            warnings=other_warning,
        )

    def _v5_other_unsaved(self, active: Any) -> list[str]:
        """Names of other open V5 documents whose Saved flag is False (a
        Product save does not write its modified children)."""
        names: list[str] = []
        try:
            documents = list(iter_items(self.conn.app.Documents))
        except Exception:
            return names
        active_name = com_name(active, "")
        for document in documents:
            name = com_name(document, "")
            if not name or name == active_name:
                continue
            if self._v5_state(document)["is_modified"]:
                names.append(name)
        return names

    # ── Close ──

    def _close_document(self, save: bool = False, discard_changes: bool = False) -> dict[str, Any]:
        tool = "catia_close_document"
        if save and discard_changes:
            raise InvalidArgument(
                "save and discard_changes contradict each other: pass save=true to keep "
                "the changes or discard_changes=true to lose them."
            )
        if self.conn.is_3dx:
            return self._close_editor(save, discard_changes)
        doc = self.conn.active_document
        name = com_name(doc)
        state = self._v5_state(doc)
        # Closing a product unloads the child documents it loaded; with the
        # alerts off nothing would ask about their unsaved changes.
        # UNVALIDATED LIVE: which of the other documents the close unloads.
        others = self._v5_other_unsaved(doc) if self._v5_is_product(doc, name) else []
        if not save and not discard_changes and (state["is_modified"] is not False or others):
            dirty = (
                [{"name": name, "reason": "unsaved changes (Document.Saved is False)"}]
                if state["is_modified"]
                else []
            )
            dirty.extend(
                {
                    "name": other,
                    "reason": "unsaved changes in another open document (Document.Saved is "
                    "False); closing the product may unload it",
                }
                for other in others
            )
            self._refuse_close(name, {**state, "is_modified": True} if others else state, dirty)
        # Alerts off: Close on a modified document would otherwise ask
        # "save changes?" and block; with discard_changes the changes are dropped.
        with file_alerts_off(self.conn.app):
            if save:
                doc.Save()
            doc.Close()
        discarded = bool(discard_changes and state["is_modified"] is not False)
        warnings: list[str] = []
        if others and save:
            warnings.append(
                "Other open documents have unsaved changes that this save does not write: "
                + ", ".join(others)
                + ". If the closed product was the only thing keeping them loaded, those "
                "changes are lost; a document still listed by catia_list_documents can be "
                "activated and saved."
            )
        elif others:
            warnings.append(
                "Other open documents had unsaved changes that may be lost with the closed "
                "product (it can unload them): " + ", ".join(others) + "."
            )
        return self._ok(
            tool,
            f"Document '{name}' closed"
            + (" (saved)" if save else " (unsaved changes discarded)" if discarded else "")
            + (
                f"; {len(others)} other document(s) with unsaved changes were not saved"
                if others
                else ""
            ),
            {
                "platform": "V5",
                "closed": name,
                "saved": save,
                "changes_discarded": discarded if state["is_modified"] else (None if discarded else False),
                "was_modified": state["is_modified"],
                "was_modified_source": state["is_modified_source"],
                "other_unsaved_documents": others,
            },
            modified=bool(save),
            warnings=warnings,
        )

    @staticmethod
    def _v5_is_product(doc: Any, name: str) -> bool:
        """Whether a V5 document is a product (its close can unload children)."""
        return name.lower().endswith(".catproduct") or safe_get(doc, "Product") is not None

    def _refuse_close(self, title: str, state: dict[str, Any], dirty: list[dict[str, Any]]) -> None:
        data = {"document": title, "is_modified": state["is_modified"], "dirty": dirty}
        choice = (
            "Nothing was closed. Ask the user, then pass save=true to save first or "
            "discard_changes=true to close and lose the changes."
        )
        if state["is_modified"]:
            listing = "; ".join(f"{d['name']}: {d['reason']}" for d in dirty)
            raise UnsavedChanges(
                f"'{title}' has unsaved changes ({listing}). {choice}", data=data
            )
        raise UnsavedChanges(
            f"Whether '{title}' has unsaved changes cannot be read through the automation "
            f"API, so it is treated as possibly modified. {choice}",
            data=data,
        )

    def _close_editor(self, save: bool, discard_changes: bool) -> dict[str, Any]:
        tool = "catia_close_document"
        editor = self.conn.active_editor
        title = self.plm.title_of(self.conn.active_object())
        state = self._editor_state(editor, True)
        if not save and not discard_changes:
            dirty = []
            if state["is_modified"]:
                dirty.append({"name": title, "reason": state["is_modified_source"]})
            scope = self._save_scope()
            dirty.extend(
                {"name": label, "reason": "child never saved to the database"}
                for label in scope["never_saved"]
            )
            self._refuse_close(title, {**state, "is_modified": state["is_modified"] or (True if dirty else None)}, dirty)
        target = self._save_target()
        windows_before = self._window_count()
        if save:
            self.plm.propagate()
        try:
            with file_alerts_off(self.conn.app):
                self.conn.active_window.Close()
        except CATIAToolError:
            raise
        except Exception as error:
            if save:
                raise CATIAToolError(
                    f"'{title}' was saved to the database, but its window could not be "
                    f"closed ({error}).",
                    code="CLOSE_FAILED",
                    modified=True,
                ) from error
            raise
        windows_after = self._window_count()
        warnings: list[str] = []
        if windows_before is not None and windows_after is not None and windows_after >= windows_before:
            warnings.append(
                "The number of open windows did not decrease after Close: check "
                "catia_list_documents (CATIA may be showing a dialog)."
            )
        return self._ok(
            tool,
            f"Editor '{title}' closed"
            + (" (saved to the database first)" if save else " (unsaved changes discarded)"),
            {
                "platform": "3DEXPERIENCE",
                "closed": {"title": title, **(target or {})},
                "saved": save,
                "changes_discarded": None if save else (True if state["is_modified"] else None),
                "was_modified": state["is_modified"],
                "was_modified_source": state["is_modified_source"],
                "windows_before": windows_before,
                "windows_after": windows_after,
            },
            modified=bool(save),
            warnings=warnings,
        )

    def _window_count(self) -> int | None:
        try:
            return int(self.conn.app.Windows.Count)
        except Exception:
            return None

    # ── List / info / activate ──

    def _list_documents(self) -> dict[str, Any]:
        self.conn.ensure_connected()
        if self.conn.is_3dx:
            return self._list_editors()
        docs = self.conn.documents
        active_name = com_name(safe_get(self.conn.app, "ActiveDocument"), "")
        result = []
        for i in range(1, docs.Count + 1):
            doc = docs.Item(i)
            name = com_name(doc)
            row: dict[str, Any] = {
                "index": i,
                "name": name,
                "path": str(safe_get(doc, "FullName", "") or "") or None,
                "type": self._v5_type(doc),
                "is_active": bool(active_name) and name == active_name,
            }
            row.update(self._v5_state(doc))
            result.append(row)
        return self._ok(
            "catia_list_documents",
            f"{len(result)} document(s) open in CATIA" if result else "No documents open in CATIA",
            {"platform": "V5", "count": len(result), "documents": result},
            modified=False,
        )

    def _list_editors(self) -> dict[str, Any]:
        app = self.conn.app
        try:
            active = app.ActiveEditor
        except Exception:
            active = None
        editors = []
        for i, editor in enumerate(self.plm.editors(), start=1):
            obj = safe_get(editor, "ActiveObject")
            row: dict[str, Any] = {
                "index": i,
                "type": self.conn.classify(obj),
                "title": self.plm.title_of(obj) if obj is not None else None,
            }
            plm_object = self.plm.plm_object_of(obj) if obj is not None else None
            if plm_object is not None:
                values = self.plm.attributes(plm_object, ("PLM_ExternalID", "revision", "current", "owner"))
                row["id"] = values.get("PLM_ExternalID")
                row["revision"] = values.get("revision")
                row["maturity"] = values.get("current")
                row["owner"] = values.get("owner")
            try:
                is_active = bool(active is not None and editor == active)
            except Exception:
                is_active = False
            row["is_active"] = is_active
            row.update(self._editor_state(editor, is_active))
            editors.append(row)
        windows = []
        try:
            for window in iter_items(app.Windows):
                windows.append(str(safe_get(window, "Caption", "")))
        except Exception:
            pass
        warnings = []
        if any(row["is_modified"] is None for row in editors):
            warnings.append(
                "is_modified is null where the state cannot be read: 3DEXPERIENCE exposes no "
                "documented member for it. Treat those editors as possibly modified."
            )
        return self._ok(
            "catia_list_documents",
            f"{len(editors)} editor(s), {len(windows)} window(s) open in CATIA 3DEXPERIENCE"
            if editors or windows
            else "No editors open in CATIA 3DEXPERIENCE",
            {
                "platform": "3DEXPERIENCE",
                "count": len(editors),
                "editors": editors,
                "windows": windows,
            },
            modified=False,
            warnings=warnings,
        )

    def _get_active_document_info(self) -> dict[str, Any]:
        tool = "catia_get_active_document_info"
        if self.conn.is_3dx:
            info = self._active_info_3dx()
            return self._ok(tool, f"Active {info['type']} '{info['title']}'.", info, modified=False)
        doc = self.conn.active_document
        info: dict[str, Any] = {
            "platform": "V5",
            "name": doc.Name,
            "path": doc.FullName if hasattr(doc, "FullName") else "unsaved",
        }
        info.update(self._v5_state(doc))

        # Try Part document
        try:
            part = doc.Part
            info["type"] = "CATPart"
            info.update(self._part_summary(part))
            return self._ok(tool, f"Active CATPart '{info['name']}'.", info, modified=False)
        except Exception:
            pass

        # Try Product document
        try:
            product = doc.Product
            info["type"] = "CATProduct"
            info["product_name"] = product.Name
            info["part_number"] = product.PartNumber

            # List sub-products
            prods = product.Products
            children = []
            for i in range(1, prods.Count + 1):
                child = prods.Item(i)
                children.append({
                    "name": child.Name,
                    "part_number": child.PartNumber,
                })
            info["components"] = children
            return self._ok(tool, f"Active CATProduct '{info['name']}'.", info, modified=False)
        except Exception:
            pass

        info["type"] = "CATDrawing" if resolves(doc, "Sheets") else "Unknown"
        return self._ok(tool, f"Active {info['type']} document '{info['name']}'.", info, modified=False)

    def _part_summary(self, part: Any) -> dict[str, Any]:
        info: dict[str, Any] = {"part_name": part.Name}
        bodies = part.Bodies
        body_list = []
        for i in range(1, bodies.Count + 1):
            body = bodies.Item(i)
            shapes = []
            for j in range(1, body.Shapes.Count + 1):
                shapes.append(body.Shapes.Item(j).Name)
            body_list.append({
                "name": body.Name,
                "features": shapes,
            })
        info["bodies"] = body_list
        try:
            info["active_body"] = str(self.conn.get_active_part_body().Name)
        except Exception:
            pass

        # List geometrical sets (hybrid bodies)
        try:
            hbs = part.HybridBodies
            geo_sets = []
            for i in range(1, hbs.Count + 1):
                geo_sets.append(hbs.Item(i).Name)
            info["geometrical_sets"] = geo_sets
        except Exception:
            pass

        # Parameters count
        try:
            info["parameters_count"] = part.Parameters.Count
        except Exception:
            pass
        return info

    def _active_info_3dx(self) -> dict[str, Any]:
        obj = self.conn.active_object()
        kind = self.conn.classify(obj)
        info: dict[str, Any] = {
            "platform": "3DEXPERIENCE",
            "type": kind,
            "title": self.plm.title_of(obj),
        }
        plm_object = self.plm.plm_object_of(obj)
        if plm_object is not None:
            info["plm_attributes"] = self.plm.attributes(plm_object)
            info["id"] = info["plm_attributes"].get("PLM_ExternalID")
            info["maturity"] = info["plm_attributes"].get("current")
        try:
            info.update(self._editor_state(self.conn.active_editor, True))
        except Exception:
            info.update({"is_modified": None, "is_modified_source": None})
        if kind in ("part", "product"):
            try:
                part = self.conn.get_active_part()
                info.update(self._part_summary(part))
            except Exception as e:
                if kind == "part":
                    info["part_error"] = str(e)
        if kind == "product":
            try:
                root = self.conn.root_occurrence()
                info["components"] = [
                    self.plm.occurrence_name(c) for c in self.plm.child_occurrences(root)
                ]
            except Exception as e:
                info["components_error"] = str(e)
        if kind == "drawing":
            try:
                info["sheets"] = [com_name(s) for s in iter_items(obj.Sheets)]
            except Exception:
                pass
        return info

    def _activate_by_plm_id(self, windows: list[Any], plm_id: str) -> tuple[str, dict[str, Any]] | None:
        """Bring forward the window whose object has this PLM id. Windows do
        not expose their object's id, so each is activated and read in turn;
        the original window is restored when none matches. Captions keep the
        old title after a rename (field report 2026-11-03), ids do not change."""
        from catia_mcp import guard

        wanted = plm_id.strip().lower()
        if not wanted or " " in wanted:
            return None  # ids have no spaces: a title, not an id
        original = safe_get(self.conn.app, "ActiveWindow")
        for window in windows:
            try:
                window.Activate()
                target = guard.active_target(self.conn)
            except Exception:  # noqa: BLE001 -- e.g. a window with no PLM object
                continue
            if str(target.get("id") or "").lower() == wanted:
                caption = safe_get(window, "Caption", plm_id)
                return (
                    f"Window '{caption}' activated (PLM id {plm_id}){self._describe_save_target(target)}.",
                    {"window": str(caption), "matched_by": "plm_id", "target": target},
                )
        if original is not None:
            try:
                original.Activate()
            except Exception:  # noqa: BLE001 -- best effort
                pass
        return None

    def _activate_document(self, name: str) -> str:
        """Activate and return the human-readable message (see _activate_details)."""
        return self._activate_details(name)[0]

    def _activate_details(self, name: str) -> tuple[str, dict[str, Any]]:
        self.conn.ensure_connected()
        if not self.conn.is_3dx:
            docs = self.conn.documents
            try:
                doc = docs.Item(name)
            except Exception:
                names = ", ".join(com_name(d) for d in iter_items(docs))
                raise ObjectNotFound(f"No open document named '{name}'. Open: {names or 'none'}.")
            doc.Activate()
            return (
                f"Document '{doc.Name}' activated.",
                {"platform": "V5", "document": str(doc.Name), "matched_by": "document_name"},
            )
        app = self.conn.app
        windows = list(iter_items(app.Windows))
        captions = [str(safe_get(w, "Caption", "")) for w in windows]
        exact = [w for w, c in zip(windows, captions) if c == name] or [
            w for w, c in zip(windows, captions) if c.lower() == name.lower()
        ]
        if not exact:
            found = self._activate_by_plm_id(windows, name)
            if found is not None:
                found[1]["platform"] = "3DEXPERIENCE"
                return found
        matches = exact or [w for w, c in zip(windows, captions) if name.lower() in c.lower()]
        if not matches:
            raise ObjectNotFound(
                f"No 3DEXPERIENCE window matches '{name}' by caption or PLM id. Windows: "
                f"{', '.join(captions) or 'none'}."
            )
        if len(matches) > 1:
            raise AmbiguousTarget(
                f"'{name}' matches several windows: "
                + ", ".join(c for w, c in zip(windows, captions) if w in matches)
                + ". Pass more of the caption."
            )
        matches[0].Activate()
        caption = safe_get(matches[0], "Caption", name)
        # Name what is now in front, so the next write can be checked against
        # it (pass the id as target_id): a partial caption match can land on
        # a window the caller did not mean (field report 2026-11-02).
        how = "" if exact else f" (partial match of '{name}': check it is the intended one)"
        target = self._save_target()
        return (
            f"Window '{caption}' activated{how}{self._describe_save_target(target)}.",
            {
                "platform": "3DEXPERIENCE",
                "window": str(caption),
                "matched_by": "caption" if exact else "partial_caption",
                "target": target,
            },
        )
