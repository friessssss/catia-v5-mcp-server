"""Derived outputs (dsdo): conversion rules, Locate, job submission, download.

Verified facts encoded here:

- rules nest under `derivedOutputRule`; `ruleType` is the trigger event
  (ondemand | promote | onXCADSave), `sourceType` is the object type;
- Locate needs complete referencedObject dicts (id, type, source,
  relativePath) and answers HTTP 500 for a batch without a 3DShape, so all
  representations of an item are always sent together;
- the file list key is spelled `derivedOutputfiles`;
- a job is submitted with `ruleID` (responses say `ruleId`), there is no job
  status API, and completion is inferred by running Locate again.

UNTESTED (no output existed on the tenant the notes come from): the file
entry field names, using the Locate node id as the output id, and the whole
download-ticket flow, for which the three documented variants are tried.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from catia_mcp.errors import InvalidArgument
from catia_mcp.platform.client import PlatformClient
from catia_mcp.platform.errors import PlatformHTTPError
from catia_mcp.platform.util import members, safe_id

DSDO = "/resources/v1/modeler/dsdo"
LOCATE_MASK = "dsmvdo:DerivedOutputsMask.AllDetails"
REFERENCED_KEYS = ("id", "type", "source", "relativePath")
_MAGIC = ((b"%PDF-", "pdf"), (b"ISO-10303", "step"), (b"PK\x03\x04", "zip"))


def rules(client: PlatformClient) -> list[dict[str, Any]]:
    payload = client.call("GET", f"{DSDO}/dsdo:DerivedOutputRules")
    out = []
    for rule in members(payload, "derivedOutputRule"):
        out.append(
            {
                "rule_id": rule.get("ruleId"),
                "trigger": rule.get("ruleType"),
                "source_type": rule.get("sourceType"),
                "source": rule.get("source"),
                "target": rule.get("target"),
                "state": rule.get("state"),
                "activation": rule.get("activation"),
                "category": rule.get("category"),
            }
        )
    return out


def select_rules(
    all_rules: list[dict[str, Any]],
    *,
    trigger: str | None = None,
    source_type: str | None = None,
    target: str | None = None,
) -> list[dict[str, Any]]:
    def keep(rule: dict[str, Any]) -> bool:
        if trigger and str(rule.get("trigger") or "").lower() != trigger.lower():
            return False
        if source_type and str(rule.get("source_type") or "").lower() != source_type.lower():
            return False
        return not target or str(rule.get("target") or "").upper().startswith(target.upper())

    return [rule for rule in all_rules if keep(rule)]


def referenced_object(value: dict[str, Any]) -> dict[str, Any]:
    """A complete referencedObject, or INVALID_ARGUMENT naming what is missing
    (the platform answers an incomplete one with a bare HTTP 400, and a null
    id with HTTP 500)."""
    if not isinstance(value, dict):
        raise InvalidArgument("referenced_object must be an object.")
    missing = [key for key in REFERENCED_KEYS if not value.get(key)]
    if missing:
        raise InvalidArgument(
            "A referenced object needs id, type, source and relativePath (take it whole from "
            f"catia_platform_list_representations). Missing: {', '.join(missing)}."
        )
    return {key: str(value[key]) for key in REFERENCED_KEYS}


def _files(node: dict[str, Any]) -> list[dict[str, Any]]:
    raw = node.get("derivedOutputfiles")
    if raw is None:
        raw = node.get("derivedOutputFiles") or []
    out = []
    for entry in raw or []:
        if isinstance(entry, dict) and isinstance(entry.get("derivedOutputFile"), dict):
            entry = entry["derivedOutputFile"]
        if isinstance(entry, dict):
            out.append(
                {
                    "file_id": entry.get("id"),
                    "format": entry.get("format"),
                    "filename": entry.get("filename"),
                    "checksum": entry.get("checksum"),
                    "is_sync": entry.get("isSync"),
                }
            )
    return out


def locate(client: PlatformClient, objects: list[dict[str, Any]]) -> dict[str, Any]:
    """Existing derived outputs of the given representations."""
    refs = [referenced_object(o) for o in objects]
    if not refs:
        raise InvalidArgument("Nothing to locate: the item has no addressable representation.")
    has_shape = any("3dshape" in r["type"].lower() for r in refs)
    try:
        payload = client.call(
            "POST",
            f"{DSDO}/dsdo:DerivedOutputs/Locate",
            params=[("$mask", LOCATE_MASK)],
            body={"referencedObject": refs},
            timeout=300.0,
        )
    except PlatformHTTPError as error:
        if getattr(error, "status_code", None) == 500 and not has_shape:
            raise PlatformHTTPError(
                "The platform cannot locate derived outputs for a batch without a 3D shape "
                "(HTTP 500, a known platform limit): an item whose only representation is a "
                "drawing cannot be probed this way."
            ) from None
        raise
    outputs = []
    for node in members(payload, "derivedOutputs"):
        target = node.get("referencedObject") or {}
        outputs.append(
            {
                "output_id": node.get("id"),
                "representation_id": target.get("id") or node.get("id"),
                "representation_type": target.get("type"),
                "files": _files(node),
            }
        )
    answered = {str(o["representation_id"]) for o in outputs}
    return {
        "outputs": outputs,
        "file_count": sum(len(o["files"]) for o in outputs),
        "unanswered_ids": [r["id"] for r in refs if r["id"] not in answered],
        "batch_had_3dshape": has_shape,
    }


def submit(client: PlatformClient, rule_id: str, target: dict[str, Any]) -> list[dict[str, Any]]:
    """Queue one conversion. Returns the created job(s); there is no status
    API, so poll with Locate."""
    if not rule_id:
        raise InvalidArgument("rule_id is required.")
    payload = client.call(
        "POST",
        f"{DSDO}/dsdo:DerivedOutputJobs",
        body={
            "conversionRequests": [
                # The request key really is `ruleID`; responses spell it `ruleId`.
                {"ruleID": str(rule_id), "referencedObject": referenced_object(target)}
            ]
        },
        timeout=300.0,
    )
    jobs = [
        {
            "job_id": job.get("id"),
            "name": job.get("name"),
            "title": job.get("title"),
            "target": job.get("target"),
            "status": job.get("status"),
        }
        for job in members(payload)
    ]
    if not jobs:
        raise PlatformHTTPError(
            "The platform accepted the conversion request but returned no job; treat the "
            "submission as not done and check with locate."
        )
    return jobs


def download(client: PlatformClient, output_id: str, file_id: str, dest: Path) -> dict[str, Any]:
    """Request a download ticket and fetch the file. UNTESTED against a live
    platform: the three documented ways to redeem the ticket are tried in
    order (bare URL, `?ticket=`, session cookies) and an HTML answer is
    never accepted as the file."""
    payload = client.call(
        "POST",
        f"{DSDO}/dsdo:DerivedOutputs/{safe_id(output_id, 'output_id')}"
        f"/dsdo:DerivedOutputFiles/{safe_id(file_id, 'file_id')}/DownloadTicket",
        body={},
        timeout=300.0,
    )
    data = (payload.get("data") if isinstance(payload, dict) else None) or {}
    if isinstance(data, list):
        data = data[0] if data else {}
    elements = data.get("dataelements") or {}
    ticket_url, ticket = elements.get("ticketURL"), elements.get("ticket")
    if not ticket_url:
        raise PlatformHTTPError(
            "The download-ticket response carries no ticketURL (this flow is untested "
            "against a live platform)."
        )
    client.redactor.add(str(ticket) if ticket else None, str(ticket_url))
    attempts: list[tuple[str, str, bool]] = [("ticket-url", str(ticket_url), False)]
    if ticket:
        joiner = "&" if "?" in str(ticket_url) else "?"
        attempts.append(("ticket-url-with-ticket", f"{ticket_url}{joiner}ticket={ticket}", False))
    attempts.append(("ticket-url-with-session", str(ticket_url), True))
    failures = []
    for label, url, with_session in attempts:
        try:
            got = client.fetch_file(url, dest, with_session=with_session)
        except PlatformHTTPError as error:
            failures.append(f"{label}: {error}")
            continue
        head = got.pop("head")
        return {
            "path": str(dest),
            "bytes": got["bytes"],
            "content_type": got["content_type"],
            "filename": elements.get("filename"),
            "variant": label,
            "detected_format": next((n for magic, n in _MAGIC if head.startswith(magic)), None),
        }
    raise PlatformHTTPError("No download variant returned a file. " + " | ".join(failures)[:600])
