"""Document management tools for CATIA V5.

Create, open, save, close, and list documents (Part, Product, Drawing).
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Any

from catia_mcp.automation import safe_get
from catia_mcp.connection import CATIAConnection
from catia_mcp.errors import CATIAToolError, UnsupportedCapability
from catia_mcp.evaluate import call_out_object

# The only PLM type this server creates on 3DEXPERIENCE. A 3D Shape was
# created this way live on R428 SP6; a 3D Part was refused there for lack of
# a licence, with a modal dialog that blocks the session until dismissed.
_3DX_PART_TYPE = "3DShape"

_3DX_SHAPE_NOTE = (
    " It is not saved to the database: save it from the CATIA UI (this server "
    "cannot save on 3DEXPERIENCE yet). A standalone 3D Shape cannot be inserted "
    "into a Physical Product or put on a drawing."
)


def _editor_count(app: Any) -> tuple[str, int] | None:
    """Number of open editors (or windows), with the collection it came from."""
    for collection in ("Editors", "Windows"):
        try:
            return collection, int(getattr(app, collection).Count)
        except Exception:  # noqa: BLE001 -- best-effort count
            continue
    return None


def _count_grew(before: tuple[str, int] | None, after: tuple[str, int] | None) -> bool:
    """True only when both counts come from the same collection and rose."""
    return (
        before is not None
        and after is not None
        and before[0] == after[0]
        and after[1] > before[1]
    )


# Error texts CATIA gives when PLMCreate is refused (observed on R428 SP6).
_REFUSAL_MARKERS = ("not authorized", "plmcreate failed")


def _is_refusal(error: Exception) -> bool:
    text = str(error).lower()
    return any(marker in text for marker in _REFUSAL_MARKERS)


def _refusal_summary(error: Exception) -> str:
    """The Description line of a CATIA script error, else the error text."""
    text = str(error).replace("\\n", "\n")
    for line in text.splitlines():
        if "Description:" in line:
            return line.split("Description:", 1)[1].strip().rstrip(")").strip()
    return text if len(text) <= 300 else text[:297] + "..."


@contextmanager
def _file_alerts_off(app: Any):
    """Silence CATIA's file alert dialogs for the duration of a call."""
    previous = safe_get(app, "DisplayFileAlerts")
    changed = False
    if previous is not None:
        try:
            app.DisplayFileAlerts = False
            changed = True
        except Exception:  # noqa: BLE001 -- optional setting
            changed = False
    try:
        yield
    finally:
        if changed:
            try:
                app.DisplayFileAlerts = previous
            except Exception:  # noqa: BLE001 -- best-effort restore
                pass


class DocumentTools:
    """Tools for managing CATIA V5 documents."""

    def __init__(self, connection: CATIAConnection) -> None:
        self.conn = connection

    def get_tool_definitions(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "catia_connect",
                "description": (
                    "Connect to CATIA V5. Attaches to a running instance or launches a new one. "
                    "Must be called before any other CATIA tool."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                },
            },
            {
                "name": "catia_disconnect",
                "description": "Disconnect from CATIA V5 (does not close CATIA).",
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                },
            },
            {
                "name": "catia_new_part",
                "description": (
                    "Create a new empty Part document in CATIA V5. "
                    "A Part is used for single-body 3D modeling (sketches + features). "
                    "On CATIA 3DEXPERIENCE it creates a 3D Shape in the session, "
                    "not saved to the database; this can take tens of seconds."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "Optional name for the part",
                        },
                    },
                },
            },
            {
                "name": "catia_new_product",
                "description": (
                    "Create a new empty Product (assembly) document in CATIA V5. "
                    "A Product is used to assemble multiple Parts together."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "Optional name for the product/assembly",
                        },
                    },
                },
            },
            {
                "name": "catia_open_document",
                "description": "Open an existing CATIA document from a file path (.CATPart, .CATProduct, .CATDrawing).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "file_path": {
                            "type": "string",
                            "description": "Full path to the CATIA document to open",
                        },
                    },
                    "required": ["file_path"],
                },
            },
            {
                "name": "catia_save_document",
                "description": "Save the active CATIA document. Optionally save to a new path (Save As).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "file_path": {
                            "type": "string",
                            "description": "Optional new file path for Save As",
                        },
                    },
                },
            },
            {
                "name": "catia_close_document",
                "description": "Close the active CATIA document.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "save": {
                            "type": "boolean",
                            "description": "Whether to save before closing (default: false)",
                            "default": False,
                        },
                    },
                },
            },
            {
                "name": "catia_list_documents",
                "description": "List all open documents in CATIA V5 with their types and paths.",
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                },
            },
            {
                "name": "catia_get_active_document_info",
                "description": (
                    "Get detailed info about the active CATIA document: "
                    "name, type, path, part bodies, features, etc."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                },
            },
        ]

    def execute(self, tool_name: str, arguments: dict[str, Any]) -> str:
        match tool_name:
            case "catia_connect":
                return self.conn.connect()
            case "catia_disconnect":
                return self.conn.disconnect()
            case "catia_new_part":
                return self._new_part(arguments.get("name"))
            case "catia_new_product":
                return self._new_product(arguments.get("name"))
            case "catia_open_document":
                return self._open_document(arguments["file_path"])
            case "catia_save_document":
                return self._save_document(arguments.get("file_path"))
            case "catia_close_document":
                return self._close_document(arguments.get("save", False))
            case "catia_list_documents":
                return self._list_documents()
            case "catia_get_active_document_info":
                return self._get_active_document_info()
            case _:
                raise ValueError(f"Unknown document tool: {tool_name}")

    def _new_part(self, name: str | None = None) -> str:
        self.conn.ensure_connected()
        if self.conn.is_3dx:
            return self._new_part_3dx(name)
        docs = self.conn.documents
        doc = docs.Add("Part")
        rename_note = ""
        if name:
            try:
                doc.Part.Name = name
            except Exception as e:
                rename_note = f" (rename to '{name}' not supported by this CATIA version: {e})"
        part_name = doc.Part.Name
        self.conn.refresh_display()
        return f"Created new Part document: '{part_name}'{rename_note}"

    def _new_part_3dx(self, name: str | None) -> str:
        """Create a 3D Shape through PLMNewService.PLMCreate.

        PLMCreate returns the new editor through an out-parameter, so the
        call runs inside CATIA (evaluate.call_out_object). Only that returned
        editor is trusted to hold the new shape; the title is applied to it
        and to nothing else. When the out-parameter is lost, a higher editor
        count shows that something was created, but not which editor holds
        it, so the title is not applied.
        """
        app = self.conn.app
        try:
            service = self.conn.session_service("PLMNewService")
        except Exception as error:
            raise UnsupportedCapability(
                f"PLMNewService is not available ({error}). Nothing was created.",
                modified=False,
            ) from error

        before = _editor_count(app)
        editor = None
        failure: Exception | None = None
        with _file_alerts_off(app):
            try:
                editor = call_out_object(app, service, "PLMCreate", _3DX_PART_TYPE)
            except Exception as error:  # noqa: BLE001 -- classified below
                failure = error
        after = _editor_count(app)
        grew = _count_grew(before, after)

        if editor is not None:
            part = safe_get(editor, "ActiveObject")
            if part is None or self.conn.classify(part) != "part":
                raise UnsupportedCapability(
                    f"PLMCreate('{_3DX_PART_TYPE}') opened an editor that shows no Part. "
                    "The new object is open and unsaved in the session.",
                    modified=True,
                )
            return self._finish_new_shape(part, name, identified=True)

        if not grew:
            if failure is not None and _is_refusal(failure) and before is not None and after == before:
                raise UnsupportedCapability(
                    "CATIA 3DEXPERIENCE refused to create a 3D Shape (PLMCreate: "
                    f"{_refusal_summary(failure)}). Check that you are logged in, a "
                    "collaborative space is selected and your role may create content. "
                    "Nothing was created.",
                    modified=False,
                ) from failure
            detail = f"PLMCreate: {_refusal_summary(failure)}" if failure else (
                "PLMCreate returned no editor"
            )
            raise UnsupportedCapability(
                f"Could not confirm that a 3D Shape was created ({detail}). Check the "
                "open editors in CATIA before retrying.",
                modified=None,
            ) from failure

        # The editor count went up but the out-parameter was lost: a new
        # object exists. The active editor most likely shows it, but that
        # cannot be proven, so its title is left alone.
        try:
            part = self.conn.get_active_part()
        except CATIAToolError as error:
            raise UnsupportedCapability(
                f"PLMCreate('{_3DX_PART_TYPE}') opened a new editor, but no Part could be "
                f"read from the active one ({error}). The new object is open and unsaved "
                "in the session.",
                modified=True,
            ) from error
        return self._finish_new_shape(part, name, identified=False)

    def _finish_new_shape(self, part: Any, name: str | None, *, identified: bool) -> str:
        rep_reference = safe_get(part, "Parent")
        note = ""
        if name:
            if not identified:
                note = (
                    f" Title '{name}' was not applied: CATIA did not return the new "
                    "editor, so the new 3D Shape could not be told apart from one that "
                    "was already open."
                )
            else:
                try:
                    rep_reference.SetAttributeValue("V_Name", name)
                except Exception as error:  # noqa: BLE001 -- reported in the note
                    note = f" Title '{name}' could not be applied ({error})."
        try:
            title = rep_reference.GetAttributeValue("V_Name")
        except Exception:  # noqa: BLE001 -- fall back to the Part name
            title = None
        title = str(title or safe_get(part, "Name", "<unnamed>"))
        if name and not note and title != name:
            note = f" Requested title '{name}' was not applied by CATIA; it is '{title}'."
        if not identified:
            note += " The active editor was taken to show the new 3D Shape."
        self.conn.refresh_display()
        return f"Created new 3D Shape '{title}' in the 3DEXPERIENCE session.{_3DX_SHAPE_NOTE}{note}"

    def _new_product(self, name: str | None = None) -> str:
        self.conn.ensure_connected()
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
        return f"Created new Product (assembly) document: '{product_name}'{rename_note}"

    def _open_document(self, file_path: str) -> str:
        self.conn.ensure_connected()
        docs = self.conn.documents
        doc = docs.Open(file_path)
        return f"Opened document: '{doc.Name}' from {file_path}"

    def _save_document(self, file_path: str | None = None) -> str:
        doc = self.conn.active_document
        if file_path:
            doc.SaveAs(file_path)
            return f"Document saved as: {file_path}"
        else:
            doc.Save()
            return f"Document '{doc.Name}' saved"

    def _close_document(self, save: bool = False) -> str:
        doc = self.conn.active_document
        name = doc.Name
        if save:
            doc.Save()
        doc.Close()
        return f"Document '{name}' closed" + (" (saved)" if save else "")

    def _list_documents(self) -> str:
        self.conn.ensure_connected()
        docs = self.conn.documents
        result = []
        for i in range(1, docs.Count + 1):
            doc = docs.Item(i)
            doc_info = {
                "name": doc.Name,
                "path": doc.FullName if hasattr(doc, "FullName") else "unsaved",
            }
            # Detect document type
            try:
                _ = doc.Part
                doc_info["type"] = "CATPart"
            except Exception:
                try:
                    _ = doc.Product
                    doc_info["type"] = "CATProduct"
                except Exception:
                    doc_info["type"] = "Other"
            result.append(doc_info)

        if not result:
            return "No documents open in CATIA"
        return json.dumps(result, indent=2, ensure_ascii=False)

    def _get_active_document_info(self) -> str:
        doc = self.conn.active_document
        info: dict[str, Any] = {
            "name": doc.Name,
            "path": doc.FullName if hasattr(doc, "FullName") else "unsaved",
        }

        # Try Part document
        try:
            part = doc.Part
            info["type"] = "CATPart"
            info["part_name"] = part.Name

            # List bodies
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

            return json.dumps(info, indent=2, ensure_ascii=False)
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
            return json.dumps(info, indent=2, ensure_ascii=False)
        except Exception:
            pass

        info["type"] = "Unknown"
        return json.dumps(info, indent=2, ensure_ascii=False)
