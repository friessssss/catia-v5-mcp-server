"""PLM tools: 3DEXPERIENCE database search/open, PLM attributes, product tree.

Database search and open, and PLM attributes, exist only on 3DEXPERIENCE.
The product tree works on both platforms (V5 Products recursion,
3DEXPERIENCE occurrence recursion).

Every tool returns a structured operation_result. Objects are described with
the same normalized keys everywhere (PLMSession.summary): title (V_Name),
name (PLM_ExternalID), revision, maturity ('current'), owner, modified,
part_number (V_PartNumber) and physical_id, each only when readable.

Opening is deterministic: catia_open_from_database takes exactly one of
title, plm_external_id or physical_id, so a hit of the platform web-services
search can be opened in the CATIA session without guessing. Opening by
physical id is UNVALIDATED LIVE (see PLMSession.find_by_physical_id).

Not provided, because no documented automation service is known for them:
where-used, revision families (search by PLM_ExternalID lists the revisions
the session can see), maturity changes. Maturity is read-only ('current').
"""

from __future__ import annotations

import time
from typing import Any

from catia_mcp.automation import com_name, iter_items, name_exists, safe_get
from catia_mcp.connection import PLATFORM_3DX, CATIAConnection
from catia_mcp.errors import CATIAToolError, InvalidArgument, UnsupportedCapability, after_mutation
from catia_mcp.plm import STANDARD_ATTRIBUTES, PLMSession, TreeNode, custom_type_of, walk_tree
from catia_mcp.results import operation_result

# The Enterprise Item Number (EIN) lives in V_PartNumber on the 3D Part's root
# VPMReference (field-proven on R428 SP6, 2026-11-02 field report: the title
# block link to "VPMReference" / "V_PartNumber" showed the EIN the user
# assigned in the UI).
PART_NUMBER_ATTRIBUTE = "V_PartNumber"

# UNVERIFIED: English UI names of the 3DEXPERIENCE command that assigns an
# Enterprise Item Number, tried with Application.StartCommand. No automation
# API for EIN assignment is known; the 2026-11-02 field report says the user
# had to assign it in the UI. scripts/probe_3dx.py searches the API docs for
# it; pass `command` to catia_assign_part_number with the name the UI shows.
EIN_COMMAND_CANDIDATES = (
    "Assign Enterprise Item Number",
    "Enterprise Item Number",
    "Assign EIN",
)
# How long catia_assign_part_number watches V_PartNumber after StartCommand.
EIN_POLL_S = 3.0
EIN_POLL_STEP_S = 0.5
_sleep = time.sleep

_TARGETS = ("auto", "part", "shape")
_TARGET_HELP = (
    "Which PLM object: 'auto' (default: the root 3D Part / Physical Product "
    "reference when the active editor has one, else the 3D Shape / drawing), "
    "'part' (the root reference: title, V_PartNumber / EIN, revision), or "
    "'shape' (the 3D Shape representation)"
)

_TYPE_HELP = (
    "Database type: 'VPMReference' (Physical Product / 3D Part, default), "
    "'3DShape', 'Drawing', or another type name of your data model"
)



_READ_ONLY = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": True,
}

# Stated in every result that wrote V_PartNumber: the write is confirmed in
# the session only.
EIN_UNVERIFIED_WARNING = (
    "V_PartNumber (Enterprise Item Number) write semantics are UNVERIFIED on a live "
    "3DEXPERIENCE site: the value was read back in the session, but whether the "
    "site's numbering service accepts, replaces or rejects it at save time is not "
    "confirmed. Verify after catia_save_document, or assign the EIN in the CATIA UI."
)


class PLMTools:
    """3DEXPERIENCE PLM database tools plus a cross-platform product tree."""

    def __init__(self, connection: CATIAConnection) -> None:
        self.conn = connection
        self.plm = PLMSession(connection)

    def get_tool_definitions(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "catia_search_database",
                "description": (
                    "3DEXPERIENCE only: search the 3DSpace database through the CATIA "
                    "session by title (V_Name) or another attribute; '*' works as a "
                    "wildcard. Returns structured rows: index, title, name "
                    "(PLM_ExternalID), revision, maturity, owner, modified, part_number "
                    "and physical_id where readable. Searching PLM_ExternalID lists the "
                    "revisions of one object. Read-only."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Value to match, e.g. 'Bracket*'"},
                        "type": {"type": "string", "description": _TYPE_HELP},
                        "attribute": {
                            "type": "string",
                            "description": "Attribute to match (default 'V_Name' = title; 'PLM_ExternalID' = name)",
                        },
                        "max_results": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 200,
                            "description": "Maximum rows returned (default 25)",
                        },
                        "offset": {
                            "type": "integer",
                            "minimum": 0,
                            "description": "Rows to skip (paging; default 0). 'index' stays the "
                            "1-based position in the full result, usable with catia_open_from_database.",
                        },
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
                "annotations": {"title": "Search the 3DSpace database", **_READ_ONLY},
            },
            {
                "name": "catia_open_from_database",
                "description": (
                    "3DEXPERIENCE only: open an object from the 3DSpace database in a new "
                    "editor (session search + PLMOpen). Pass exactly one of: 'title' "
                    "(V_Name, or the value of 'attribute'), 'plm_external_id' (exact name, "
                    "e.g. the 'name' of a platform search hit) or 'physical_id' (32 hex, "
                    "the platform 'physicalid'; UNVALIDATED on a live site, falls back to a "
                    "typed error naming plm_external_id). Several matches fail with "
                    "AMBIGUOUS_TARGET until 'revision' or the 1-based 'index' from "
                    "catia_search_database picks one. A requested revision is checked "
                    "against the object's read-back revision: another revision is never "
                    "opened (OBJECT_NOT_FOUND names the revisions found), and "
                    "data.revision_verified=false plus a warning says when the revision "
                    "could not be read back. A physical id is accepted when it reads back "
                    "from the object (data.physical_id_verified=true), or, unread, as the "
                    "single result of a search that a control search shows to filter by "
                    "physical id (physical_id_verified=false plus a warning)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "description": "Title (V_Name) or value of 'attribute'"},
                        "plm_external_id": {
                            "type": "string",
                            "description": "Exact PLM_ExternalID (name), no wildcards",
                        },
                        "physical_id": {
                            "type": "string",
                            "pattern": "^[0-9A-Fa-f]{32}$",
                            "description": "3DSpace physical id (32 hex characters)",
                        },
                        "type": {"type": "string", "description": _TYPE_HELP},
                        "attribute": {
                            "type": "string",
                            "description": "With 'title' only: attribute to match (default 'V_Name')",
                        },
                        "revision": {"type": "string", "description": "Optional revision to pick, e.g. 'A.1'"},
                        "index": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "1-based result index when several objects match",
                        },
                    },
                    "additionalProperties": False,
                },
                "annotations": {
                    "title": "Open from the 3DSpace database",
                    "readOnlyHint": False,
                    "destructiveHint": False,
                    "idempotentHint": False,
                    "openWorldHint": True,
                },
            },
            {
                "name": "catia_get_plm_attributes",
                "description": (
                    "3DEXPERIENCE only: read PLM attributes (title V_Name, name "
                    "PLM_ExternalID, part number / EIN V_PartNumber, revision, maturity "
                    "'current', description, owner, ...) of the active editor's content. "
                    "In a 3D Part editor 'auto' reads the 3D Part itself (root reference), "
                    "not its inner 3D Shape. Reports which object was read; data.maturity "
                    "always carries the maturity state when it is readable."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "names": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Attribute names to read (default: the standard set)",
                        },
                        "target": {"type": "string", "enum": list(_TARGETS), "description": _TARGET_HELP},
                    },
                    "additionalProperties": False,
                },
                "annotations": {
                    "title": "Read PLM attributes",
                    "readOnlyHint": True,
                    "destructiveHint": False,
                    "idempotentHint": True,
                    "openWorldHint": False,
                },
            },
            {
                "name": "catia_set_plm_attributes",
                "description": (
                    "3DEXPERIENCE only: set PLM attributes (e.g. V_Name title, "
                    "V_description, custom attributes) of the active editor's content "
                    "('target' as in catia_get_plm_attributes). Values are read back. "
                    "Changes stay in session until catia_save_document; the data model "
                    "and your role decide which attributes are writable. V_PartNumber "
                    "(the Enterprise Item Number) is usually assigned by the site's "
                    "numbering service: if CATIA refuses it or the read-back is "
                    "unchanged, this fails with UNSUPPORTED_CAPABILITY; when it is "
                    "accepted the result carries a warning that the write is UNVERIFIED "
                    "beyond the session read-back."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "attributes": {
                            "type": "object",
                            "additionalProperties": {"type": ["string", "number", "boolean"]},
                            "description": "Attribute name -> value, e.g. {\"V_description\": \"Rev B bracket\"}",
                        },
                        "target": {"type": "string", "enum": list(_TARGETS), "description": _TARGET_HELP},
                    },
                    "required": ["attributes"],
                    "additionalProperties": False,
                },
                "annotations": {
                    "title": "Set PLM attributes",
                    "readOnlyHint": False,
                    "destructiveHint": True,
                    "idempotentHint": True,
                    "openWorldHint": False,
                },
            },
            {
                "name": "catia_assign_part_number",
                "description": (
                    "3DEXPERIENCE only: give the active 3D Part (or Physical Product) a "
                    "part number / Enterprise Item Number (V_PartNumber on its root "
                    "reference). With part_number: writes it and verifies by read-back "
                    "(UNSUPPORTED_CAPABILITY when the site forbids writing it). Without: "
                    "UNVERIFIED, starts the UI command that assigns an EIN "
                    "(Application.StartCommand) and reports whether a number appeared; "
                    "if CATIA opens a dialog, the user must complete it, then read the "
                    "number with catia_get_plm_attributes target='part'. An existing "
                    "number is never replaced unless part_number is given. Results that "
                    "wrote a number carry an UNVERIFIED warning."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "part_number": {
                            "type": "string",
                            "description": "Number to write; omit to run the EIN assignment command",
                        },
                        "command": {
                            "type": "string",
                            "description": (
                                "Exact English UI command name to start instead of the "
                                "built-in guesses (" + ", ".join(EIN_COMMAND_CANDIDATES) + ")"
                            ),
                        },
                    },
                    "additionalProperties": False,
                },
                "annotations": {
                    "title": "Assign part number / EIN",
                    "readOnlyHint": False,
                    "destructiveHint": False,
                    "idempotentHint": False,
                    "openWorldHint": True,
                },
            },
            {
                "name": "catia_get_product_tree",
                "description": (
                    "Product structure of the active product as a flat, pre-order list of "
                    "nodes with paging: index, depth, path ('SubAssembly.1/Bolt.2'), "
                    "parent_path, child_count, and per platform V5 name / part_number or "
                    "3DEXPERIENCE instance, title, name (PLM_ExternalID), revision, "
                    "maturity, kind. Bound the answer with max_depth and limit; continue "
                    "with offset = data.next_offset while data.has_more. No positions "
                    "(use catia_list_components for transforms). Read-only."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "max_depth": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 50,
                            "description": "Deepest level listed (1 = direct children; default 10). "
                            "Nodes cut off here report depth_truncated.",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 1000,
                            "description": "Maximum nodes returned (default 200)",
                        },
                        "offset": {
                            "type": "integer",
                            "minimum": 0,
                            "description": "Pre-order nodes to skip (default 0)",
                        },
                    },
                    "additionalProperties": False,
                },
                "annotations": {
                    "title": "Product tree",
                    "readOnlyHint": True,
                    "destructiveHint": False,
                    "idempotentHint": True,
                    "openWorldHint": False,
                },
            },
        ]

    def execute(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        match tool_name:
            case "catia_search_database":
                return self._search(arguments)
            case "catia_open_from_database":
                return self._open(arguments)
            case "catia_get_plm_attributes":
                return self._get_attributes(arguments.get("names"), arguments.get("target") or "auto")
            case "catia_set_plm_attributes":
                return self._set_attributes(arguments["attributes"], arguments.get("target") or "auto")
            case "catia_assign_part_number":
                return self._assign_part_number(arguments.get("part_number"), arguments.get("command"))
            case "catia_get_product_tree":
                return self._product_tree(
                    int(arguments.get("max_depth", 10)),
                    int(arguments.get("limit", 200)),
                    int(arguments.get("offset", 0)),
                )
            case _:
                raise ValueError(f"Unknown PLM tool: {tool_name}")

    # ── Search / open ──

    def _search(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        self.conn.require_platform(PLATFORM_3DX, "catia_search_database")
        base_type = args.get("type") or "VPMReference"
        attribute = args.get("attribute") or "V_Name"
        limit = int(args.get("max_results", 25))
        offset = int(args.get("offset", 0))
        entities = self.plm.search(args["query"], base_type, attribute)
        window = entities[offset: offset + limit]
        rows = [self.plm.summary(e, i) for i, e in enumerate(window, start=offset + 1)]
        end = offset + len(rows)
        has_more = end < len(entities)
        return operation_result(
            tool="catia_search_database",
            ok=True,
            code="OK",
            message=(
                f"{len(entities)} {base_type} object(s) match {attribute}='{args['query']}'; "
                f"returned {len(rows)}" + (f" from offset {offset}" if offset else "") + "."
            ),
            data={
                "query": args["query"],
                "type": base_type,
                "attribute": attribute,
                "total": len(entities),
                "returned": len(rows),
                "offset": offset,
                "has_more": has_more,
                "next_offset": end if has_more else None,
                "results": rows,
            },
            modified=False,
        )

    def _open(self, args: dict[str, Any]) -> dict[str, Any]:
        self.conn.ensure_connected()
        self.conn.require_platform(PLATFORM_3DX, "catia_open_from_database")
        base_type = args.get("type") or "VPMReference"
        entity, matched_by, verified = self.plm.resolve_entity(args, base_type)
        summary = self.plm.summary(entity)
        editors_before = self.plm.editor_count()
        self.plm.open_entity(entity)
        with after_mutation():
            obj = self.conn.active_object()
            kind = self.conn.classify(obj)
            title = self.plm.title_of(obj)
        editors_after = self.plm.editor_count()
        warnings: list[str] = []
        if matched_by == "physical_id" and not verified:
            warnings.append(
                "The physical id could not be read back from the object: it was opened as "
                "the single result of the physical-id search. Check data.opened."
            )
        revision = args.get("revision")
        revision_verified = self.plm.revision_matches(entity, revision) is True if revision else None
        if revision and not revision_verified:
            warnings.append(
                f"Revision {revision} could not be read back from the opened object (the "
                "search was restricted to it, but the object does not answer its "
                "revision). Confirm data.opened before relying on it."
            )
        if editors_before is not None and editors_after is not None and editors_after <= editors_before:
            warnings.append(
                "The number of open editors did not increase: the object may already have "
                "been open (its editor is now active)."
            )
        data: dict[str, Any] = {
            "opened": summary,
            "matched_by": matched_by,
            "type": base_type,
            "editor": {"type": kind, "title": title},
            "editors_before": editors_before,
            "editors_after": editors_after,
        }
        if matched_by == "physical_id":
            data["physical_id_verified"] = bool(verified)
        if revision:
            data["revision_verified"] = revision_verified
        return operation_result(
            tool="catia_open_from_database",
            ok=True,
            code="OK",
            message=(
                f"Opened {kind} '{title}' ("
                + ", ".join(f"{k}={v}" for k, v in summary.items())
                + ") in a new editor."
            ),
            data=data,
            modified=False,
            warnings=warnings,
        )

    # ── Attribute target ──

    def _target(self, target: str) -> tuple[Any, dict[str, Any]]:
        """(PLM object, description) for target 'auto' | 'part' | 'shape'."""
        if target not in _TARGETS:
            raise InvalidArgument(f"target must be one of {', '.join(_TARGETS)}; got {target!r}.")
        active = self.conn.active_object()
        is_drawing = self.conn.classify(active) == "drawing"
        if target in ("auto", "part") and not is_drawing:
            # Field-proven on R428 SP6 (2026-11-02 field report):
            # ActiveEditor.GetService("PLMProductService").RootOccurrence
            # .ReferenceRootOccurrenceOf is the 3D Part itself.
            reference = self.plm.root_reference()
            if reference is not None:
                level = "3D Part" if self.conn.part_from_reference(reference) is not None else "Physical Product"
                return reference, self._describe_target(reference, f"{level} (root reference)")
        if target == "part":
            raise UnsupportedCapability(
                "The active editor has no root 3D Part / Physical Product reference (it "
                "shows a standalone 3D Shape or a drawing), so there is no part number to "
                "read or write. Activate the 3D Part's editor with catia_activate_document."
            )
        if target == "shape":
            part = self.conn.get_active_part()
            rep = safe_get(part, "Parent")
            if rep is None or not name_exists(rep, "GetAttributeValue"):
                raise UnsupportedCapability("Could not reach the 3D Shape representation of the active part.")
            return rep, self._describe_target(rep, "3D Shape (representation)")
        plm_object = self.plm.plm_object_of_active()
        level = "Drawing (representation)" if is_drawing else "3D Shape (representation)"
        if self.plm.reference_of(active) is not None:
            level = "Physical Product (reference)"
        return plm_object, self._describe_target(plm_object, level)

    def _describe_target(self, obj: Any, level: str) -> dict[str, Any]:
        info: dict[str, Any] = {"level": level, "title": self.plm.label_of(obj)}
        custom = custom_type_of(obj)
        if custom:
            info["type"] = custom
        else:
            from catia_mcp.introspect import type_name

            interface = type_name(obj)
            if interface:
                info["type"] = interface
        return info

    def _get_attributes(self, names: list[str] | None, target: str = "auto") -> dict[str, Any]:
        self.conn.ensure_connected()
        self.conn.require_platform(PLATFORM_3DX, "catia_get_plm_attributes")
        plm_object, read_from = self._target(target)
        wanted = list(names) if names else list(STANDARD_ATTRIBUTES)
        values = self.plm.attributes(plm_object, wanted)
        missing = [n for n in wanted if n not in values]
        maturity = values.get("current")
        if maturity is None and "current" not in wanted:
            maturity = self.plm.attribute(plm_object, "current")
        data: dict[str, Any] = {
            "read_from": read_from,
            "attributes": values,
            "unavailable": missing,
            "maturity": maturity,
        }
        warnings: list[str] = []
        if PART_NUMBER_ATTRIBUTE in missing and read_from["level"].startswith("3D Part"):
            data["note"] = (
                "V_PartNumber is empty: no Enterprise Item Number is assigned yet "
                "(catia_assign_part_number, or 'Assign Enterprise Item Number' in the UI)."
            )
        if maturity is None:
            warnings.append(
                "No maturity ('current') is readable: the content was never saved to the "
                "database, or this object type carries none."
            )
        return operation_result(
            tool="catia_get_plm_attributes",
            ok=True,
            code="OK",
            message=(
                f"Read {len(values)} of {len(wanted)} attribute(s) from {read_from['level']} "
                f"'{read_from['title']}'" + (f" (maturity {maturity})." if maturity else ".")
            ),
            data=data,
            modified=False,
            warnings=warnings,
        )

    def _set_attributes(self, attributes: dict[str, Any], target: str = "auto") -> dict[str, Any]:
        self.conn.ensure_connected()
        self.conn.require_platform(PLATFORM_3DX, "catia_set_plm_attributes")
        if not attributes:
            raise InvalidArgument("attributes must name at least one attribute.")
        plm_object, written_to = self._target(target)
        applied, failed, differs, previous = {}, {}, {}, {}
        part_number_error: str | None = None
        for name, value in attributes.items():
            before = self.plm.attribute(plm_object, name)
            try:
                plm_object.SetAttributeValue(name, value)
            except Exception as e:  # noqa: BLE001 -- optional COM member probe
                failed[name] = str(e)
                if name == PART_NUMBER_ATTRIBUTE:
                    part_number_error = f"CATIA refused the write ({e})"
                continue
            after = self.plm.attribute(plm_object, name)
            applied[name] = after
            previous[name] = before
            if _text(after) != _text(value):
                differs[name] = {"requested": value, "read_back": after}
                if name == PART_NUMBER_ATTRIBUTE and _text(after) == _text(before):
                    part_number_error = f"the read-back value is unchanged ({before!r})"
        if part_number_error is not None:
            applied.pop(PART_NUMBER_ATTRIBUTE, None)
            # Every name left in `applied` was accepted by SetAttributeValue,
            # including those whose read-back differs: the model may have changed.
            others = list(applied)
            raise UnsupportedCapability(
                f"V_PartNumber could not be set on {written_to['title']}: {part_number_error}. "
                "Enterprise Item Numbers are usually assigned by the site's numbering "
                "service: ask the user to run 'Assign Enterprise Item Number' on the 3D "
                "Part in the CATIA UI, then read it with catia_get_plm_attributes "
                "target='part'."
                + (f" Other attributes were written: {', '.join(others)}." if others else ""),
                modified=bool(others),
            )
        if not applied:
            raise CATIAToolError(
                "No attribute could be set: "
                + "; ".join(f"{k}: {v}" for k, v in failed.items())
                + ". The attribute may be read-only for your role, or not part of this type.",
                code="ATTRIBUTE_WRITE_REFUSED",
                modified=False,
            )
        changed = [n for n in applied if _text(applied[n]) != _text(previous[n])]
        warnings: list[str] = []
        if PART_NUMBER_ATTRIBUTE in applied:
            warnings.append(EIN_UNVERIFIED_WARNING)
        if failed:
            warnings.append("Not written (CATIA refused): " + ", ".join(failed) + ".")
        if differs:
            warnings.append(
                "Read-back differs from the requested value for: " + ", ".join(differs) + "."
            )
        data: dict[str, Any] = {
            "written_to": written_to,
            "applied": applied,
            "previous": previous,
            "changed": changed,
            "failed": failed,
            "read_back_differs": differs,
            "saved": False,
            "note": "Changes are in session only until catia_save_document.",
        }
        return operation_result(
            tool="catia_set_plm_attributes",
            ok=True,
            code="OK" if changed else "NO_CHANGE",
            message=(
                f"Set {', '.join(applied)} on {written_to['level']} '{written_to['title']}'"
                + ("" if changed else " (values were already set; nothing changed)")
                + ". In session only until catia_save_document."
            ),
            data=data,
            modified=bool(changed),
            warnings=warnings,
        )

    # ── Part number / EIN ──

    def _assign_part_number(self, part_number: str | None, command: str | None) -> dict[str, Any]:
        self.conn.ensure_connected()
        self.conn.require_platform(PLATFORM_3DX, "catia_assign_part_number")
        reference, target = self._target("part")
        current = self.plm.attribute(reference, PART_NUMBER_ATTRIBUTE)
        if part_number is not None:
            if not str(part_number).strip():
                raise InvalidArgument("part_number must not be empty; omit it to run the EIN command.")
            self._set_attributes({PART_NUMBER_ATTRIBUTE: str(part_number).strip()}, "part")
            value = self.plm.attribute(reference, PART_NUMBER_ATTRIBUTE)
            changed = _text(value) != _text(current)
            return operation_result(
                tool="catia_assign_part_number",
                ok=True,
                code="OK",
                message=(
                    f"V_PartNumber of {target['title']} is now '{value}' (read back; was "
                    f"{current!r}). In session only until catia_save_document."
                ),
                data={
                    "part": target,
                    "part_number": value,
                    "previous": current,
                    "method": "SetAttributeValue",
                    "verified_in_session": True,
                    "verified_after_save": False,
                },
                modified=changed,
                warnings=[EIN_UNVERIFIED_WARNING],
            )
        if current:
            return operation_result(
                tool="catia_assign_part_number",
                ok=True,
                code="OK",
                message=f"{target['title']} already has V_PartNumber '{current}'; nothing was changed.",
                data={"part": target, "part_number": current, "method": None},
                modified=False,
            )
        app = self.conn.app
        if not name_exists(app, "StartCommand"):
            raise UnsupportedCapability(
                "This CATIA session exposes no Application.StartCommand, and no automation "
                "API assigns an Enterprise Item Number. Ask the user to run 'Assign "
                "Enterprise Item Number' on the 3D Part in the CATIA UI."
            )
        # UNVERIFIED on R428: whether any of these English command names exists,
        # and whether StartCommand raises for an unknown one (V5 ignores unknown
        # names silently). The first name StartCommand accepts is the only one
        # issued, so a dialog it opens is never stacked with another command.
        names = [command.strip()] if command and command.strip() else list(EIN_COMMAND_CANDIDATES)
        issued: str | None = None
        errors: dict[str, str] = {}
        for name in names:
            try:
                app.StartCommand(name)
            except Exception as e:  # noqa: BLE001 -- optional COM member probe
                errors[name] = str(e)
                continue
            issued = name
            break
        if issued is None:
            raise UnsupportedCapability(
                "No EIN assignment command could be started ("
                + "; ".join(f"'{k}': {v}" for k, v in errors.items())
                + "). Ask the user to run 'Assign Enterprise Item Number' on the 3D Part in "
                "the CATIA UI, or pass the exact command name as 'command'.",
            )
        value = None
        waited = 0.0
        while True:
            value = self.plm.attribute(reference, PART_NUMBER_ATTRIBUTE)
            if value or waited >= EIN_POLL_S:
                break
            _sleep(EIN_POLL_STEP_S)
            waited += EIN_POLL_STEP_S
        data = {"part": target, "command": issued, "tried": names, "part_number": value, "verified": bool(value)}
        if errors:
            data["command_errors"] = errors
        if value:
            return operation_result(
                tool="catia_assign_part_number",
                ok=True,
                code="OK",
                message=(
                    f"Started '{issued}'; {target['title']} now has V_PartNumber '{value}' "
                    "(read back). In session only until catia_save_document."
                ),
                data=data,
                modified=True,
                warnings=[
                    (
                        "The EIN command name and its behaviour are UNVERIFIED on a live "
                        "site; the number was only read back in the session."
                    ),
                ],
            )
        return operation_result(
            tool="catia_assign_part_number",
            ok=True,
            code="PENDING_USER_ACTION",
            message=(
                f"Started CATIA command '{issued}' (UNVERIFIED command name), but no "
                f"V_PartNumber appeared within {EIN_POLL_S:g} s. If a dialog opened in "
                "CATIA, ask the user to complete it, then read the number with "
                "catia_get_plm_attributes target='part'. If nothing opened, the command "
                "name is wrong for this release: ask the user to run 'Assign Enterprise "
                "Item Number' in the UI (or pass its exact name as 'command')."
            ),
            data=data,
            modified=None,
            warnings=["StartCommand uses English command names; a localized UI may ignore them silently."],
        )

    # ── Product tree ──

    def _product_tree(self, max_depth: int, limit: int = 200, offset: int = 0) -> dict[str, Any]:
        self.conn.ensure_connected()
        if self.conn.is_3dx:
            root = self.conn.root_occurrence()
            reference = self.plm.reference_of(root)
            root_info: dict[str, Any] = self.plm.summary(reference) if reference is not None else {}
            nodes, stats = walk_tree(
                root, self.plm.child_occurrences, max_depth=max_depth, offset=offset, limit=limit
            )
            rows = [self._occurrence_row(node) for node in nodes]
            platform = "3DEXPERIENCE"
        else:
            product = self.conn.get_active_product()
            root_info = {
                "name": com_name(product),
                "part_number": str(safe_get(product, "PartNumber", "")),
            }
            nodes, stats = walk_tree(
                product, _v5_children, max_depth=max_depth, offset=offset, limit=limit
            )
            rows = [self._product_row(node) for node in nodes]
            platform = "V5"
        warnings: list[str] = []
        if stats["scan_cap_reached"]:
            warnings.append(
                f"The walk stopped after {stats['scanned']} nodes; 'total' is unknown. "
                "Lower max_depth or page with offset."
            )
        return operation_result(
            tool="catia_get_product_tree",
            ok=True,
            code="OK",
            message=(
                f"{stats['returned']} node(s) from offset {offset}"
                + (f" of {stats['total']}" if stats["total"] is not None else "")
                + f", max depth {max_depth}"
                + ("; more available (data.next_offset)." if stats["has_more"] else ".")
            ),
            data={"platform": platform, "root": root_info, **stats, "nodes": rows},
            modified=False,
            warnings=warnings,
        )

    def _node_label(self, node: TreeNode) -> str:
        if "label" not in node.cache:
            node.cache["label"] = (
                self.plm.occurrence_name(node.obj) if self.conn.is_3dx else com_name(node.obj)
            )
        return node.cache["label"]

    def _node_path(self, node: TreeNode) -> tuple[str, str | None]:
        parents = [self._node_label(a) for a in node.ancestors()]
        return "/".join([*parents, self._node_label(node)]), ("/".join(parents) or None)

    def _base_row(self, node: TreeNode) -> dict[str, Any]:
        path, parent_path = self._node_path(node)
        return {"index": node.index, "depth": node.depth, "path": path, "parent_path": parent_path}

    def _occurrence_row(self, node: TreeNode) -> dict[str, Any]:
        row = self._base_row(node)
        row["instance"] = self._node_label(node)
        reference = self.plm.occurrence_reference(node.obj)
        if reference is not None:
            summary = self.plm.summary(reference)
            for key in ("title", "name", "revision", "maturity", "physical_id"):
                if key in summary:
                    row[key] = summary[key]
        row["kind"] = "sub-assembly" if node.child_count else "part"
        row["child_count"] = node.child_count
        row["depth_truncated"] = node.depth_truncated
        return row

    def _product_row(self, node: TreeNode) -> dict[str, Any]:
        row = self._base_row(node)
        row["name"] = self._node_label(node)
        row["part_number"] = str(safe_get(node.obj, "PartNumber", ""))
        row["child_count"] = node.child_count
        row["depth_truncated"] = node.depth_truncated
        return row


def _v5_children(product: Any) -> list[Any]:
    try:
        return list(iter_items(product.Products))
    except Exception:  # noqa: BLE001 -- optional COM member probe
        return []


def _text(value: Any) -> str:
    """Comparable text of an attribute value (None reads as empty)."""
    return "" if value is None else str(value).strip()
