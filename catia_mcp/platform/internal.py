"""Internal (undocumented) UI services: attribute read, measures, progressive expand.

These are the services the 3DEXPERIENCE web UI itself calls. They are not a
published API and may change between releases. Verified facts encoded here:

- collabServices attribute read accepts at most `maxMultiSelectionLimit`
  (20) ids; more is answered with HTTP 200 and an empty or short `results`;
- every attribute value is wrapped in a single-element list;
- cvservlet fetch returns attribute lists that mix `format: attribute` with
  `format: internal` entries, and measures as `double` and/or a
  `value||UNIT||value` triple;
- progressiveexpand stops silently at `limit_max_path`; splitting per child
  cannot recover that, only a bigger budget can;
- a path must be built per instance id: keying edges by (parent, child)
  collapses repeated instances and undercounts quantities;
- an unsupported `select_*` name returns HTTP 200 with zero records.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from catia_mcp.platform.client import PlatformClient
from catia_mcp.platform.dseng import Structure
from catia_mcp.platform.util import chunks, now_ms, safe_id, unique

ATTRIBUTES_PATH = "/resources/v1/collabServices/attributes/op/read"
FETCH_PATH = "/cvservlet/fetch/v2"
PROGRESSIVE_EXPAND_PATH = "/cvservlet/progressiveexpand/v2"
ATTRIBUTE_BATCH = 20
MEASURE_BATCH = 200
MEASURE_PROBE = 20
ATTRIBUTES_TIMEOUT_S = 180.0
FETCH_TIMEOUT_S = 600.0
PROGRESSIVE_TIMEOUT_S = 3600.0
START_PATH_BUDGET = 200_000
MAX_PATH_BUDGET = 2_000_000
BUDGET_FACTOR = 4

BASIC_KEYS = ("revision", "current", "owner", "policy", "organization", "modified")
# predicate -> (result key, assumed unit when the response carries none)
MEASURE_PREDICATES: dict[str, tuple[str, str | None]] = {
    "ds6w:weight": ("mass", "KILOGRAM"),
    "ds6w:declaredWeight": ("declared_mass", "KILOGRAM"),
    "ds6w:volume": ("volume", "METER3"),
    "ds6w:surface": ("area", "METER2"),
    "ds6wg:XP_VPMReference_Ext.Length": ("length", None),
}
# unit name -> suffix of the flat convenience key (mass_kg, volume_m3, ...)
_SI_SUFFIX = {"KILOGRAM": "kg", "METER3": "m3", "METER2": "m2", "METER": "m"}
SELECT_OBJECT = ["physicalid", "ds6w:type", "ds6w:globalType", "ds6w:label", "ds6w:identifier"]
SELECT_MINIMAL = ["physicalid", "ds6w:type", "ds6w:globalType"]
GRAPHS: dict[str, dict[str, Any] | None] = {
    "viewer": {
        "descending_condition": {"uql": "availability:2"},
        "descending_condition_object": {
            "uql": '[ds6w:globaltype]:"ds6w:Document" OR [ds6w:globaltype]:"ds6w:Part"'
        },
        "descending_condition_relation": {
            "uql": 'NOT (flattenedtaxonomies:"reltypes/XCADBaseDependency")'
        },
    },
    "parts": {
        "descending_condition_object": {"uql": '[ds6w:globaltype]:"ds6w:Part"'},
        "descending_condition_relation": {
            "uql": 'NOT (flattenedtaxonomies:"reltypes/XCADBaseDependency")'
        },
    },
    "none": None,
}


# ------------------------------------------------------------------ attributes


def _unwrap(value: Any) -> Any:
    if isinstance(value, list):
        if len(value) == 1:
            return value[0]
        if not value:
            return None
    return value


def _named(items: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for item in items or []:
        if isinstance(item, dict) and item.get("name"):
            out[str(item["name"])] = _unwrap(item.get("value"))
    return out


def attribute_record(result: dict[str, Any]) -> dict[str, Any]:
    data = _named(result.get("data"))
    basic = _named(result.get("basicData"))
    notification = result.get("notification") or {}
    success = result.get("success")
    return {
        "id": result.get("physicalID") or result.get("physicalid") or result.get("id"),
        "type": result.get("type"),
        "ok": success is not False and str(success).lower() != "false",
        "message": notification.get("message") if isinstance(notification, dict) else None,
        "ein": data.get("V_PartNumber"),
        "title": data.get("V_Name"),
        "name": data.get("PLM_ExternalID"),
        "description": data.get("V_description"),
        "revision": basic.get("revision"),
        "state": basic.get("current"),
        "owner": basic.get("owner"),
        "organization": basic.get("organization"),
        "modified": basic.get("modified"),
        "attributes": data,
        "basic": basic,
    }


def read_attributes(
    client: PlatformClient, ids: list[str], *, relationship: bool = False
) -> dict[str, Any]:
    """Attributes of any object type by physical id (or of relationships).

    The batch cap is enforced here. A batch that comes back short is split
    and retried, and whatever is still unanswered is listed in `missing`, so
    a short HTTP 200 never passes as a complete answer."""
    ids = unique(safe_id(i) for i in ids)
    records: dict[str, dict[str, Any]] = {}
    limit = ATTRIBUTE_BATCH
    calls = 0
    short_batches = 0

    def read(batch: list[str]) -> list[dict[str, Any]]:
        nonlocal limit, calls
        calls += 1
        body: dict[str, Any] = {
            "lIds": [],
            "relIDs": batch if relationship else [],
            "busIDs": [] if relationship else batch,
            "plmparameters": "false",
            "attributes": "true",
            "navigateToMain": "false" if relationship else "true",
            "readonly": "false",
            "debug_properties": "",
            "runUXBL": "true",
            "ignoreKernelAccessChecks": "false",
            "metrics": {
                "UXName": "Properties",
                "client_app_domain": "3DEXPERIENCE 3DDashboard",
                "client_app_name": "ENOSCEN_AP",
            },
        }
        payload = client.call(
            "POST",
            ATTRIBUTES_PATH,
            family="internal",
            params=[("_", now_ms())],
            body=body,
            timeout=ATTRIBUTES_TIMEOUT_S,
        )
        if not isinstance(payload, dict):
            return []
        declared = (payload.get("options") or {}).get("maxMultiSelectionLimit")
        try:
            if declared is not None and 0 < int(declared) < limit:
                limit = int(declared)
        except (TypeError, ValueError):
            pass
        return [r for r in payload.get("results") or [] if isinstance(r, dict)]

    def take(batch: list[str]) -> None:
        nonlocal short_batches
        if len(batch) > limit:
            for part in chunks(batch, limit):
                take(list(part))
            return
        wanted = {b.upper(): b for b in batch}
        got = 0
        for result in read(batch):
            record = attribute_record(result)
            key = wanted.get(str(record["id"] or "").upper())
            if key is None and len(batch) == 1:
                key = batch[0]  # a relationship read answers with the object reached
            if key is not None and key not in records:
                record["requested_id"] = key
                records[key] = record
                got += 1
        if got < len(batch):
            short_batches += 1
            rest = [b for b in batch if b not in records]
            if len(batch) > 1:
                if len(rest) > limit:  # the server lowered its cap mid-flight
                    take(rest)
                else:
                    half = max(1, len(rest) // 2)
                    take(rest[:half])
                    if rest[half:]:
                        take(rest[half:])

    pending = list(ids)
    while pending:
        batch, pending = pending[:limit], pending[limit:]
        take(batch)
    missing = [i for i in ids if i not in records]
    return {
        "records": records,
        "missing": missing,
        "requested": len(ids),
        "batch_limit": limit,
        "calls": calls,
        "short_batches": short_batches,
        "truncated": bool(missing),
    }


# -------------------------------------------------------------------- measures


def parse_measure(entries: list[dict[str, Any]], assumed_unit: str | None) -> dict[str, Any] | None:
    """Prefer the `value||UNIT||value` triple; fall back to the double with
    the unit marked as assumed."""
    number = None
    for entry in entries:
        value = entry.get("value")
        if isinstance(value, str) and "||" in value:
            parts = value.split("||")
            try:
                return {"value": float(parts[0]), "unit": parts[1], "unit_source": "response"}
            except (ValueError, IndexError):
                continue
        if number is None and not isinstance(value, bool):
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
    if number is None:
        return None
    return {
        "value": number,
        "unit": assumed_unit,
        "unit_source": "assumed-SI" if assumed_unit else "unknown",
    }


def measure_record(result: dict[str, Any]) -> tuple[str | None, dict[str, Any]]:
    by_name: dict[str, list[dict[str, Any]]] = {}
    for entry in result.get("attributes") or []:
        if isinstance(entry, dict) and entry.get("name"):
            by_name.setdefault(str(entry["name"]), []).append(entry)
    pid = None
    for name in ("physicalid", "resourceid"):
        for entry in by_name.get(name, []):
            if entry.get("value"):
                pid = str(entry["value"])
                break
        if pid:
            break
    record: dict[str, Any] = {"measures": {}}
    for predicate, (key, assumed) in MEASURE_PREDICATES.items():
        parsed = parse_measure(by_name.get(predicate, []), assumed)
        if parsed is None:
            continue
        record["measures"][key] = parsed
        suffix = _SI_SUFFIX.get(str(parsed["unit"] or "").upper())
        if suffix:
            record[f"{key}_{suffix}"] = parsed["value"]
    return pid, record


def fetch_measures(
    client: PlatformClient, ids: list[str], *, batch: int = MEASURE_BATCH
) -> dict[str, Any]:
    """Mass, declared mass, volume, area and length by physical id.

    Not every object has a record (assemblies have no measures), so a short
    answer is ambiguous. A sample of the unanswered ids is asked again in a
    small batch: if any of them answers then, the big batch was truncated
    and all unanswered ids are re-read in small batches."""
    ids = unique(safe_id(i) for i in ids)
    records: dict[str, dict[str, Any]] = {}
    calls = 0

    def read(part: list[str]) -> None:
        nonlocal calls
        calls += 1
        payload = client.call(
            "POST",
            FETCH_PATH,
            family="cvservlet",
            body={
                "label": f"catia-mcp-{now_ms()}",
                "locale": "en",
                "tenant": client.config.tenant,
                "unescape_slashes_in_attribute_values": True,
                "physicalid": part,
                "select_predicate": ["physicalid", *MEASURE_PREDICATES],
            },
            timeout=FETCH_TIMEOUT_S,
        )
        wanted = {p.upper(): p for p in part}
        for result in (payload.get("results") if isinstance(payload, dict) else None) or []:
            if not isinstance(result, dict):
                continue
            pid, record = measure_record(result)
            key = wanted.get(str(pid or "").upper())
            if key is None and len(part) == 1:
                key = part[0]
            if key is not None:
                records[key] = record

    def drain(part: list[str]) -> None:
        """Read, and read the unanswered rest again for as long as that
        brings new records (a server that answers only a prefix)."""
        pending = part
        while pending:
            before = len(records)
            read(pending)
            pending = [p for p in pending if p not in records]
            if len(records) == before:
                break

    for part in chunks(ids, batch):
        read(list(part))
    unanswered = [i for i in ids if i not in records]
    truncation_suspected = False
    if unanswered and len(ids) > MEASURE_PROBE:
        # Sample evenly: a cut-off batch loses its tail, not its head.
        step = max(1, len(unanswered) // MEASURE_PROBE)
        probe = unique([*unanswered[::step][: MEASURE_PROBE - 1], unanswered[-1]])
        read(probe)
        if any(p in records for p in probe):
            truncation_suspected = True
            for part in chunks([i for i in unanswered if i not in records], MEASURE_PROBE):
                drain(list(part))
    without = [i for i in ids if i not in records or not records[i]["measures"]]
    return {
        "records": {k: v for k, v in records.items() if v["measures"]},
        "without_measures": without,
        "requested": len(ids),
        "calls": calls,
        "truncation_suspected": truncation_suspected,
    }


# ---------------------------------------------------------- progressive expand


def expand_body(
    root: str, limit: int, *, config_token: str | None, graph: str, select_object: list[str]
) -> dict[str, Any]:
    prefix = {"prefix_filter": {"prefix_path": [{"physical_id_path": [root]}]}}
    expand: dict[str, Any] = {
        "label": f"catia-mcp-{now_ms()}",
        "root": {"physical_id": root},
        "parameters": {"limit_max_path": limit, "disable_truncatable_if_partial_paths": 1},
    }
    if config_token:
        # The UI's "truncatable" form. The token only marks paths: the
        # truncate processor is what removes them.
        expand["filter"] = {
            "or": {
                "filters": [
                    {
                        "truncatable_if": {
                            "truncate_length_filter": {
                                "and": {"filters": [{"config_filter": config_token}]}
                            },
                            "if": {"and": {"filters": [{"all": 1}, prefix]}},
                        }
                    }
                ]
            }
        }
        expand["aggregation_processors"] = [{"truncate": {"truncatable_paths": 1}}]
    else:
        expand["filter"] = {"and": {"filters": [{"all": 1}, prefix]}}
    if GRAPHS[graph] is not None:
        expand["graph"] = GRAPHS[graph]
    return {
        "batch": {"expands": [expand]},
        "outputs": {
            "select_object": select_object,
            "select_relation": ["physicalid", "ds6w:type", "ds6w:globalType"],
        },
    }


def build_paths(
    records: list[dict[str, Any]],
    root: str,
    *,
    rel_types: tuple[str, ...] = ("VPMInstance",),
    max_paths: int = MAX_PATH_BUDGET + 1,
) -> Structure:
    """Flat cvjson records -> one interleaved path per occurrence.

    Children are keyed by instance id, never by (parent, child). A repeated
    instance id is skipped, a missing one gets a placeholder (both counted),
    and a reference already on the trail is not descended into again."""
    structure = Structure(root=root)
    case: dict[str, str] = {root.upper(): root}

    def norm(value: Any) -> str:
        text = str(value)
        return case.setdefault(text.upper(), text)

    children: dict[str, list[tuple[str, str]]] = {}
    seen_instances: set[str] = set()
    counters = Counter()
    for record in records:
        if not isinstance(record, dict):
            continue
        kind = str(record.get("ds6w:type") or record.get("type") or "")
        if record.get("from") and record.get("to"):
            if kind not in rel_types:
                counters["non_structure_relations"] += 1
                continue
            raw_id = record.get("resourceid") or record.get("physicalid")
            if raw_id:
                instance = norm(raw_id)
                if instance.upper() in seen_instances:
                    counters["duplicate_instance_records"] += 1
                    continue
            else:
                counters["instances_without_id"] += 1
                instance = f"no-id-{counters['instances_without_id']}"
            seen_instances.add(instance.upper())
            parent, child = norm(record["from"]), norm(record["to"])
            children.setdefault(parent, []).append((instance, child))
            structure.instances[instance] = {"id": instance, "type": kind}
            continue
        key = record.get("physicalid") or record.get("resourceid")
        if not key or "Instance" in kind:
            continue
        structure.objects[norm(key)] = {
            "id": norm(key),
            "type": kind or None,
            "name": record.get("ds6w:identifier"),
            "title": record.get("ds6w:label"),
            "global_type": record.get("ds6w:globalType"),
        }
    root = norm(root)
    structure.root = root
    stack: list[tuple[list[str], frozenset[str]]] = [([root], frozenset({root}))]
    # Iterative DFS, children pushed in reverse so paths come out in record order.
    while stack:
        path, trail = stack.pop()
        if len(path) > 1:
            structure.paths.append(path)
            if len(structure.paths) >= max_paths:
                structure.truncated = True
                break
        for instance, child in reversed(children.get(path[-1], [])):
            if child in trail:
                counters["cycles_skipped"] += 1
                continue
            stack.append(([*path, instance, child], trail | {child}))
    # Attachments (3D shapes, drawings) come back as records too: keep only
    # what the structure reaches.
    reached = {root, *(ref for path in structure.paths for ref in path[0::2])}
    structure.objects = {k: v for k, v in structure.objects.items() if k in reached}
    structure.info = dict(counters)
    return structure


def progressive_expand(
    client: PlatformClient,
    root_id: str,
    *,
    config_token: str | None = None,
    graph: str = "viewer",
    start_budget: int = START_PATH_BUDGET,
    max_budget: int = MAX_PATH_BUDGET,
) -> Structure:
    """Expand through the UI's own service, escalating the path budget while
    the result sits at the ceiling (4x per step up to max_budget)."""
    root_id = safe_id(root_id)
    if graph not in GRAPHS:
        raise ValueError(f"graph must be one of {', '.join(GRAPHS)}")
    budget = max(1, int(start_budget))
    calls = 0
    select = SELECT_OBJECT
    notes: list[str] = []
    while True:
        calls += 1
        payload = client.call(
            "POST",
            PROGRESSIVE_EXPAND_PATH,
            family="cvservlet",
            params=[("output_format", "cvjson")],
            body=expand_body(
                root_id, budget, config_token=config_token, graph=graph, select_object=select
            ),
            timeout=PROGRESSIVE_TIMEOUT_S,
        )
        records = (payload.get("results") if isinstance(payload, dict) else None) or []
        if not records and select is not SELECT_MINIMAL:
            # Zero records is how the service reports a select it dislikes.
            select = SELECT_MINIMAL
            notes.append(
                "The service returned no records with name/title selects; retried with the "
                "minimal select list."
            )
            continue
        structure = build_paths(records, root_id)
        at_ceiling = len(structure.paths) >= budget
        if at_ceiling and budget < max_budget:
            budget = min(budget * BUDGET_FACTOR, max_budget)
            continue
        break
    structure.truncated = structure.truncated or at_ceiling
    structure.warnings.extend(notes)
    if not records:
        structure.warnings.append(
            "The service returned ZERO records. That is not proof of an empty structure: it "
            "is also how it answers a rejected request or an object the account cannot read."
        )
    if structure.truncated:
        structure.warnings.append(
            f"The expand is TRUNCATED: {len(structure.paths)} paths reached the path budget "
            f"({budget}). Everything later in depth-first order is missing; expand a smaller "
            "root."
        )
    if structure.info.get("instances_without_id"):
        structure.warnings.append(
            f"{structure.info['instances_without_id']} instance records had no id; "
            "placeholder ids were used."
        )
    structure.info.update(
        {
            "engine": "internal",
            "calls": calls,
            "path_budget": budget,
            "record_count": len(records),
            "configuration_filtered": bool(config_token),
            "graph": graph,
            "empty_response": not records,
            "selects": list(select),
        }
    )
    return structure
