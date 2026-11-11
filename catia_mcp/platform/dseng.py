"""Engineering items (dseng): search, get, expand, bulk fetch, representations.

Facts encoded here (each verified against a live R428 cloud tenant by the
notes this layer was built from; none re-verified from this code):

- search `$top` must be 1..1000; `totalItems` is the size of the page, not
  the grand total, so paging stops on a short page or a page with no new id;
- `current:"<STATE>"` filters by maturity; no date predicate works (HTTP 500);
- an unknown `$mask` gives a uniform HTTP 400 that looks like a syntax error;
- expand `type_filter_bo` / `type_filter_rel` are allowlists: any other type
  is dropped with its whole subtree, without an error;
- expand is truncated when `totalItems > len(member)` or `len(member) >= $top`;
- bulkfetch only answers for references dseng owns (HTTP 200 with fewer
  members for the rest);
- EngRepInstance needs the Details mask or `referencedObject` is absent.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from catia_mcp.errors import InvalidArgument, ObjectNotFound
from catia_mcp.platform.client import PlatformClient
from catia_mcp.platform.errors import PlatformHTTPError
from catia_mcp.platform.util import (
    chunks,
    members,
    normalize_ein,
    parse_platform_date,
    safe_id,
    unique,
)

ENG_ITEM = "/resources/v1/modeler/dseng/dseng:EngItem"
SEARCH_MASKS = (
    "dskern:Mask.Default",
    "dsmveng:EngItemMask.Common",
    "dsmveng:EngItemMask.Details",
    "dsmveng:EngItemMask.Config",
)
DETAILS_MASK = "dsmveng:EngItemMask.Details"
REP_MASK = "dsmveng:EngRepInstanceMask.Details"
INSTANCE_FILTERABLE_MASK = "dsmveng:EngInstanceMask.Filterable"
CONFIGURED_MASKS = ("dsmvcfg:ConfiguredDetails", "dsmvcfg:ConfiguredBasics", None)
MAX_TOP = 1000
EXPAND_TOP = 10000
BULKFETCH_CHUNK = 50
DEFAULT_BO_TYPES = ("VPMReference", "ElectricalGeometry", "ElectricalBranchGeometry")
DEFAULT_REL_TYPES = ("VPMInstance",)
MAX_SPLIT_DEPTH = 12
EXPAND_TIMEOUT_S = 300.0

# Predicates the notes record as HTTP 500 on this service.
_DATE_PREDICATE = re.compile(
    r"(?i)\[?\b(?:ds6w:)?(?:modified|created)\]?\s*(?::\s*\[|[<>])"
    r"|\bds6w:(?:lifecycle\.)?status\b"
)


def item_summary(member: dict[str, Any]) -> dict[str, Any]:
    """Stable keys from an EngItem member (any mask)."""
    reference = member.get("dseng:EnterpriseReference") or {}
    summary = {
        "id": member.get("id"),
        "name": member.get("name"),
        "title": member.get("title"),
        "type": member.get("type"),
        "revision": member.get("revision"),
        "state": member.get("state"),
        "owner": member.get("owner"),
        "modified": member.get("modified"),
        "created": member.get("created"),
        "description": member.get("description"),
        "ein": reference.get("partNumber") if isinstance(reference, dict) else None,
    }
    attributes = member.get("dseno:EnterpriseAttributes")
    if isinstance(attributes, dict):
        summary["enterprise_attributes"] = attributes
    return summary


def check_search(query: str, top: int, skip: int, mask: str) -> None:
    if not 1 <= top <= MAX_TOP:
        raise InvalidArgument(f"top must range from 1 to {MAX_TOP} (platform limit).")
    if skip < 0:
        raise InvalidArgument("skip must be 0 or more.")
    if mask not in SEARCH_MASKS:
        raise InvalidArgument(
            f"Unknown mask {mask!r}. Valid masks: {', '.join(SEARCH_MASKS)}. The platform "
            "answers an unknown mask with a generic HTTP 400."
        )
    if _DATE_PREDICATE.search(query):
        raise InvalidArgument(
            "Date, modified/created range and ds6w:status predicates are not supported by "
            "the EngItem search (the platform answers HTTP 500). Enumerate and filter on the "
            "returned `modified` value instead."
        )


def search(
    client: PlatformClient,
    query: str = "",
    *,
    state: str | None = None,
    top: int = 50,
    skip: int = 0,
    mask: str = DETAILS_MASK,
) -> dict[str, Any]:
    """One page. `state` alone becomes the verified `current:"STATE"`
    predicate; combined with a text query it is applied to the returned page
    (combining predicates server-side is not characterised)."""
    query = (query or "").strip()
    check_search(query, top, skip, mask)
    client_side_state = None
    if state:
        if query:
            client_side_state = state
        else:
            query = f'current:"{state.strip().upper()}"'
    if not query:
        raise InvalidArgument("Give a search text or a maturity state.")
    payload = client.call(
        "GET",
        f"{ENG_ITEM}/search",
        params=[("$searchStr", query), ("$top", top), ("$skip", skip), ("$mask", mask)],
        timeout=EXPAND_TIMEOUT_S,
    )
    raw = members(payload)
    items = [item_summary(m) for m in raw]
    if client_side_state:
        wanted = client_side_state.strip().upper()
        items = [i for i in items if str(i.get("state") or "").upper() == wanted]
    has_more = len(raw) >= top
    return {
        "items": items,
        "page_raw_count": len(raw),
        "top": top,
        "skip": skip,
        "has_more": has_more,
        "next_skip": skip + top if has_more else None,
        "state_filter": (
            "client-side on this page" if client_side_state else ("server" if state else None)
        ),
        "search_string": query,
    }


def search_all(
    client: PlatformClient,
    query: str = "",
    *,
    state: str | None = None,
    max_items: int = 5000,
    page_size: int = MAX_TOP,
    mask: str = DETAILS_MASK,
) -> dict[str, Any]:
    """Enumerate by `$skip`, ending on a short page or a page without a new
    id. `totalItems` is ignored on purpose."""
    seen: dict[str, dict[str, Any]] = {}
    skip = 0
    complete = False
    while len(seen) < max_items:
        page = search(client, query, state=state, top=page_size, skip=skip, mask=mask)
        fresh = 0
        for item in page["items"]:
            key = str(item.get("id"))
            if key not in seen:
                seen[key] = item
                fresh += 1
        if not page["has_more"] or (fresh == 0 and page["page_raw_count"] > 0):
            complete = True
            break
        skip += page_size
    items = list(seen.values())[:max_items]
    return {"items": items, "complete": complete, "truncated": not complete}


def get_item(client: PlatformClient, item_id: str, mask: str = DETAILS_MASK) -> dict[str, Any]:
    try:
        payload = client.call("GET", f"{ENG_ITEM}/{safe_id(item_id)}", params=[("$mask", mask)])
    except PlatformHTTPError as error:
        if getattr(error, "status_code", None) == 404:
            raise ObjectNotFound(f"No engineering item with id {item_id}.") from None
        raise
    found = members(payload) or ([payload] if isinstance(payload, dict) and "id" in payload else [])
    if not found:
        raise ObjectNotFound(f"No engineering item with id {item_id}.")
    return found[0]


def find(
    client: PlatformClient,
    *,
    name: str | None = None,
    ein: str | None = None,
    revision: str | None = None,
    state: str | None = None,
) -> list[dict[str, Any]]:
    """Candidates for an exact name or an EIN, newest modification first.

    A search hit proves nothing on its own: names repeat across revisions
    and the text index matches loosely, so hits are filtered on the exact
    name, or on the part number read back from the Details mask (leading
    zeros ignored)."""
    if bool(name) == bool(ein):
        raise InvalidArgument("Give exactly one of name or ein.")
    text = (name or ein or "").strip()
    page = search(client, text, top=50, mask=DETAILS_MASK)
    hits = []
    for item in page["items"]:
        if name and item.get("name") != text:
            continue
        if ein and normalize_ein(item.get("ein")) != normalize_ein(text):
            continue
        if revision and str(item.get("revision") or "").upper() != revision.strip().upper():
            continue
        if state and str(item.get("state") or "").upper() != state.strip().upper():
            continue
        hits.append(item)
    hits.sort(key=lambda i: parse_platform_date(i.get("modified")) or datetime.min, reverse=True)
    return hits


# ---------------------------------------------------------------------- expand


@dataclass
class Structure:
    """An expanded product structure, whichever service produced it.

    `paths` holds one entry per occurrence: interleaved
    [reference, instance, reference, ...] ids starting at the root."""

    root: str
    paths: list[list[str]] = field(default_factory=list)
    objects: dict[str, dict[str, Any]] = field(default_factory=dict)
    instances: dict[str, dict[str, Any]] = field(default_factory=dict)
    truncated: bool = False
    warnings: list[str] = field(default_factory=list)
    info: dict[str, Any] = field(default_factory=dict)

    def type_histogram(self) -> dict[str, int]:
        return dict(Counter(str(o.get("type") or "unknown") for o in self.objects.values()))


def _expand_once(
    client: PlatformClient,
    item_id: str,
    depth: int,
    bo_types: tuple[str, ...] | None,
    rel_types: tuple[str, ...] | None,
    top: int,
) -> Structure:
    body: dict[str, Any] = {"expandDepth": depth, "withPath": True}
    if bo_types:
        body["type_filter_bo"] = list(bo_types)
    if rel_types:
        body["type_filter_rel"] = list(rel_types)
    payload = client.call(
        "POST",
        f"{ENG_ITEM}/{safe_id(item_id)}/expand",
        params=[("$mask", "dskern:Mask.Default"), ("$top", top)],
        body=body,
        timeout=EXPAND_TIMEOUT_S,
    )
    raw = payload.get("member") if isinstance(payload, dict) else None
    if not isinstance(raw, list):
        raise PlatformHTTPError(
            "The expand answered without a member list; treating it as a failed call rather "
            "than an empty structure."
        )
    structure = Structure(root=item_id)
    rel = set(rel_types or ())
    for member in raw:
        if not isinstance(member, dict):
            continue
        if "Path" in member:
            path = [str(x) for x in member.get("Path") or []]
            if len(path) >= 3:
                structure.paths.append(path)
            continue
        kind = str(member.get("type") or "")
        if kind in rel or kind.endswith("Instance"):
            structure.instances[str(member.get("id"))] = member
        else:
            structure.objects[str(member.get("id"))] = member
    total = payload.get("totalItems")
    structure.truncated = (isinstance(total, int) and total > len(raw)) or len(raw) >= top
    structure.info = {"total_items": total, "member_count": len(raw), "top": top, "calls": 1}
    return structure


def expand(
    client: PlatformClient,
    item_id: str,
    *,
    depth: int = -1,
    include_types: tuple[str, ...] | None = DEFAULT_BO_TYPES,
    rel_types: tuple[str, ...] | None = DEFAULT_REL_TYPES,
    top: int = EXPAND_TOP,
    recover: bool = True,
    check_filtered: str = "children",
) -> Structure:
    """Public expand with truncation detection and divide-and-conquer
    recovery (a depth-1 expand, then one full expand per child reference,
    stitched onto the child's prefix).

    check_filtered: "none", "children" (one extra unfiltered depth-1 call
    naming the direct-child types the allowlist drops) or "full" (an extra
    unfiltered expand of the same depth)."""
    if depth == 0 or depth < -1:
        raise InvalidArgument("depth must be -1 (all levels) or a positive number of levels.")
    if check_filtered not in ("none", "children", "full"):
        raise InvalidArgument("check_filtered must be none, children or full.")
    calls = 0
    cache: dict[str, Structure] = {}

    def run(ref: str, level: int) -> Structure:
        nonlocal calls
        if ref in cache:
            return cache[ref]
        calls += 1
        result = _expand_once(client, ref, depth, include_types, rel_types, top)
        if result.truncated and recover and depth == -1:
            result = split(ref, level, result)
        cache[ref] = result
        return result

    def split(ref: str, level: int, partial: Structure) -> Structure:
        nonlocal calls
        if level >= MAX_SPLIT_DEPTH:
            partial.warnings.append(
                f"Expand of {ref} is still truncated after {MAX_SPLIT_DEPTH} levels of splitting."
            )
            return partial
        calls += 1
        first = _expand_once(client, ref, 1, include_types, rel_types, top)
        if first.truncated:
            partial.warnings.append(
                f"{ref} has more direct children than one expand returns ({top}); its "
                "structure is incomplete."
            )
            return partial
        merged = Structure(root=ref, objects=dict(first.objects), instances=dict(first.instances))
        for path in first.paths:
            prefix, child = path[:2], path[2]
            merged.paths.append(path[:3])
            sub = run(child, level + 1)
            merged.objects.update(sub.objects)
            merged.instances.update(sub.instances)
            merged.paths.extend(prefix + tail for tail in sub.paths)
            merged.truncated = merged.truncated or sub.truncated
            merged.warnings.extend(w for w in sub.warnings if w not in merged.warnings)
        return merged

    structure = run(item_id, 0)
    structure.paths = [list(p) for p in dict.fromkeys(tuple(p) for p in structure.paths)]
    structure.root = item_id
    structure.info = {
        **structure.info,
        "engine": "public",
        "calls": calls,
        "depth": depth,
        "recovered_by_splitting": calls > 1,
        "include_types": list(include_types) if include_types else None,
        "rel_types": list(rel_types) if rel_types else None,
    }
    if structure.truncated:
        structure.warnings.append(
            "The expand is TRUNCATED: the platform returned fewer members than exist. Expand "
            "sub-assemblies separately."
        )
    if include_types and check_filtered != "none":
        probe_depth = 1 if check_filtered == "children" else depth
        calls += 1
        unfiltered = _expand_once(client, item_id, probe_depth, None, None, top)
        kept = structure.type_histogram() if check_filtered == "full" else None
        dropped: Counter[str] = Counter()
        allowed = set(include_types)
        for key, obj in unfiltered.objects.items():
            kind = str(obj.get("type") or "unknown")
            if kind not in allowed and key != item_id:
                dropped[kind] += 1
        structure.info["filtered_out_types"] = dict(dropped)
        structure.info["filtered_out_scope"] = (
            "direct children only" if check_filtered == "children" else "all levels"
        )
        structure.info["filter_probe_truncated"] = unfiltered.truncated
        structure.info["calls"] = calls
        if kept is not None:
            structure.info["unfiltered_type_histogram"] = unfiltered.type_histogram()
        if dropped:
            listing = ", ".join(f"{k} x{v}" for k, v in sorted(dropped.items()))
            structure.warnings.append(
                f"The type allowlist dropped objects of other types ({listing}) together with "
                "everything beneath them. Pass include_types to keep them."
            )
    else:
        structure.info["filtered_out_types"] = None
    return structure


# ------------------------------------------------------------------ bulk fetch


def bulkfetch(
    client: PlatformClient,
    ids: list[str],
    *,
    mask: str = DETAILS_MASK,
    chunk: int = BULKFETCH_CHUNK,
) -> dict[str, Any]:
    """Details of many items. `missing` lists the ids the service did not
    answer for (it only serves references dseng owns)."""
    ids = unique(safe_id(i) for i in ids)
    found: dict[str, dict[str, Any]] = {}
    for part in chunks(ids, chunk):
        payload = client.call(
            "POST",
            f"{ENG_ITEM}/bulkfetch",
            params=[("$mask", mask)],
            body=list(part),
            timeout=EXPAND_TIMEOUT_S,
        )
        for member in members(payload):
            if member.get("id"):
                found[str(member["id"])] = member
    return {"items": found, "missing": [i for i in ids if i not in found], "requested": len(ids)}


# ------------------------------------------------------------- representations


def rep_kind(type_name: Any) -> str:
    text = str(type_name or "").lower()
    if "drawing" in text:
        return "drawing"
    if "3dshape" in text:
        return "3dshape"
    return "other"


def rep_instances(client: PlatformClient, item_id: str) -> list[dict[str, Any]]:
    """Representations (3D shapes, drawings) of an item. The Details mask is
    mandatory: the default mask omits referencedObject."""
    payload = client.call(
        "GET",
        f"{ENG_ITEM}/{safe_id(item_id)}/dseng:EngRepInstance",
        params=[("$mask", REP_MASK)],
    )
    reps = []
    for member in members(payload, "engRepInstance"):
        target = member.get("referencedObject") or {}
        reps.append(
            {
                "rep_instance_id": member.get("id"),
                "name": member.get("name"),
                "kind": rep_kind(target.get("type")),
                "addressable": bool(
                    target.get("id") and target.get("type") and target.get("relativePath")
                ),
                "referenced_object": {
                    "id": target.get("id") or target.get("identifier"),
                    "type": target.get("type"),
                    "source": target.get("source"),
                    "relativePath": target.get("relativePath"),
                }
                if target
                else None,
                "identifier": target.get("identifier"),
            }
        )
    return reps


# ------------------------------------------------------ instances / configured


def instances(
    client: PlatformClient, ref_id: str, *, page_size: int = 500, max_items: int = 20000
) -> dict[str, Any]:
    """Child instances with the effectivity flag, paged until a short page."""
    out: list[dict[str, Any]] = []
    skip = 0
    complete = False
    while len(out) < max_items:
        payload = client.call(
            "GET",
            f"{ENG_ITEM}/{safe_id(ref_id)}/dseng:EngInstance",
            params=[("$mask", INSTANCE_FILTERABLE_MASK), ("$top", page_size), ("$skip", skip)],
        )
        page = members(payload)
        for member in page:
            flag = str(member.get("hasEffectivity", "")).upper()
            out.append(
                {
                    "id": member.get("id"),
                    "name": member.get("name"),
                    "has_effectivity": True
                    if flag == "TRUE"
                    else False
                    if flag == "FALSE"
                    else None,
                }
            )
        if len(page) < page_size:
            complete = True
            break
        skip += page_size
    return {"instances": out[:max_items], "truncated": not complete}


def instance_effectivity(
    client: PlatformClient, ref_id: str, instance_id: str
) -> dict[str, Any] | None:
    """Effectivity expressions of one instance; None when the service answers
    404 (seen when the parent reference is not served by dseng)."""
    try:
        payload = client.call(
            "GET",
            f"{ENG_ITEM}/{safe_id(ref_id)}/dseng:EngInstance/{safe_id(instance_id)}/dscfg:Filterable",
        )
    except PlatformHTTPError as error:
        if getattr(error, "status_code", None) == 404:
            return None
        raise
    found = members(payload)
    content = (found[0].get("effectivityContent") if found else None) or {}
    return {
        "current_evolution": content.get("Effectivity_Current_Evolution") or "",
        "projected_evolution": content.get("Effectivity_Projected_Evolution") or "",
        "variant": content.get("Effectivity_Variant") or "",
    }


def configured(client: PlatformClient, item_id: str) -> dict[str, Any]:
    """Configuration context of an item (enabled criteria and attached Model)."""
    last: PlatformHTTPError | None = None
    for mask in CONFIGURED_MASKS:
        try:
            payload = client.call(
                "GET",
                f"{ENG_ITEM}/{safe_id(item_id)}/dscfg:Configured",
                params=[("$mask", mask)] if mask else None,
            )
        except PlatformHTTPError as error:
            if getattr(error, "status_code", None) in (400, 404):
                last = error
                continue
            raise
        found = members(payload) or ([payload] if isinstance(payload, dict) else [])
        record = found[0] if found else {}
        return {
            "mask": mask,
            "enabled_criteria": record.get("enabledCriteria"),
            "configuration_contexts": record.get("configurationCtxt"),
            "raw": record,
        }
    if last is not None:
        raise last
    return {"mask": None, "enabled_criteria": None, "configuration_contexts": None, "raw": {}}
