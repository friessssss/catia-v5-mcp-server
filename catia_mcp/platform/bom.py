"""Bill of materials from an expanded structure.

Rows are keyed by the chain of reference ids from the root, never by name:
names repeat across revisions and titles repeat across drawings. The stable
identity of a part is its Enterprise Item Number (EIN) plus revision.

- indented form: one row per distinct reference under each parent, with
  `quantity` = instances under one occurrence of that parent and
  `total_quantity` = occurrences in the whole structure;
- flat form: one row per reference with its total occurrence count.

Enrichment (EIN, enterprise attributes, owner) is cached on disk per
platform with a TTL. Lessons from the cache this replaces: whole records
are replaced, never patched field by field; an empty EIN is a cached answer
("asked, got nothing"), different from a missing record; the file is written
atomically. Measures are cheap and are never cached.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import time
from collections import Counter
from pathlib import Path
from typing import Any

from catia_mcp.errors import InvalidArgument
from catia_mcp.paths import state_dir
from catia_mcp.platform import dseng, internal
from catia_mcp.platform.client import PlatformClient
from catia_mcp.platform.dseng import Structure

CACHE_DIR = "platform-cache"
DEFAULT_TTL_S = 24 * 3600.0
BASE_COLUMNS = (
    "level",
    "path",
    "reference_id",
    "instance_id",
    "ein",
    "name",
    "title",
    "revision",
    "state",
    "type",
    "quantity",
    "total_quantity",
)
MAX_INSTANCE_IDS = 25


# ------------------------------------------------------------------------ rows


def _describe(structure: Structure, ref: str) -> dict[str, Any]:
    obj = structure.objects.get(ref) or {}
    return {
        "reference_id": ref,
        "ein": None,
        "name": obj.get("name"),
        "title": obj.get("title"),
        "revision": obj.get("revision"),
        "state": obj.get("state"),
        "type": obj.get("type"),
    }


def indented_rows(structure: Structure, max_level: int | None = None) -> list[dict[str, Any]]:
    """Depth-first rows, children directly under their parent."""
    occurrences: dict[tuple[str, ...], dict[tuple[str, ...], list[str]]] = {}
    order: dict[tuple[str, ...], list[tuple[str, ...]]] = {}
    for path in structure.paths:
        refs, insts = tuple(path[0::2]), tuple(path[1::2])
        if len(refs) < 2 or len(insts) != len(refs) - 1:
            continue
        if refs not in occurrences:
            occurrences[refs] = {}
            order.setdefault(refs[:-1], []).append(refs)
        # group by the parent occurrence (the instance chain above this one)
        occurrences[refs].setdefault(insts[:-1], []).append(insts[-1])
    rows: list[dict[str, Any]] = []
    root = (structure.root,)
    rows.append(
        {
            "level": 0,
            "path": list(root),
            "instance_id": None,
            "instance_ids": [],
            "instance_count": 0,
            "parent_id": None,
            **_describe(structure, structure.root),
            "quantity": 1,
            "total_quantity": 1,
            "quantity_varies": False,
        }
    )
    stack = [chain for chain in reversed(order.get(root, []))]
    while stack:
        chain = stack.pop()
        level = len(chain) - 1
        groups = occurrences[chain]
        counts = [len(set(ids)) for ids in groups.values()]
        all_ids = list(dict.fromkeys(i for ids in groups.values() for i in ids))
        rows.append(
            {
                "level": level,
                "path": list(chain),
                "instance_id": all_ids[0] if all_ids else None,
                "instance_ids": all_ids[:MAX_INSTANCE_IDS],
                "instance_count": len(all_ids),
                "parent_id": chain[-2],
                **_describe(structure, chain[-1]),
                "quantity": max(counts),
                "total_quantity": sum(counts),
                # True when occurrences of the parent do not all hold the
                # same number of this child (possible in a filtered structure).
                "quantity_varies": len(set(counts)) > 1,
            }
        )
        if max_level is None or level < max_level:
            stack.extend(reversed(order.get(chain, [])))
    return rows


def flat_rows(structure: Structure) -> list[dict[str, Any]]:
    """One row per reference: total occurrences and the number of distinct
    parents it is used in. The root is not a row."""
    totals: Counter[str] = Counter()
    parents: dict[str, set[str]] = {}
    first_level: dict[str, int] = {}
    seen: set[tuple[str, ...]] = set()
    for path in structure.paths:
        key = tuple(path)
        if len(path) < 3 or key in seen:
            continue
        seen.add(key)
        ref = path[-1]
        totals[ref] += 1
        parents.setdefault(ref, set()).add(path[-3])
        first_level.setdefault(ref, (len(path) - 1) // 2)
    return [
        {
            "level": first_level[ref],
            "path": [ref],
            "instance_id": None,
            "instance_ids": [],
            "instance_count": count,
            "parent_id": None,
            **_describe(structure, ref),
            "quantity": count,
            "total_quantity": count,
            "used_in_count": len(parents[ref]),
            "quantity_varies": False,
        }
        for ref, count in totals.items()
    ]


# ------------------------------------------------------------------ enrichment


class EnrichmentCache:
    """pid -> whole enrichment record, one JSON file per platform."""

    def __init__(self, client: PlatformClient, ttl_s: float = DEFAULT_TTL_S) -> None:
        config = client.config
        digest = hashlib.sha256(f"{config.space_url}|{config.tenant}".encode()).hexdigest()[:16]
        self.path = state_dir() / CACHE_DIR / f"enrichment-{digest}.json"
        self.ttl_s = ttl_s
        self._records: dict[str, dict[str, Any]] | None = None
        self.dirty = False

    def _load(self) -> dict[str, dict[str, Any]]:
        if self._records is None:
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = {}
            self._records = raw if isinstance(raw, dict) else {}
        return self._records

    def get(self, pid: str) -> dict[str, Any] | None:
        record = self._load().get(pid)
        if not isinstance(record, dict):
            return None
        if time.time() - float(record.get("_refreshed") or 0) > self.ttl_s:
            return None
        if record.get("source") == "bulkfetch" and not record.get("ein"):
            # Bulkfetch alone never establishes "has no part number"; such an
            # entry was written before the attribute reader confirmed it.
            return None
        return record

    def put(self, pid: str, record: dict[str, Any]) -> None:
        self._load()[pid] = {**record, "_refreshed": time.time()}
        self.dirty = True

    def save(self) -> None:
        if not self.dirty or self._records is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._records), encoding="utf-8")
        os.replace(tmp, self.path)
        self.dirty = False


def _from_bulkfetch(member: dict[str, Any]) -> dict[str, Any]:
    summary = dseng.item_summary(member)
    return {
        "id": summary["id"],
        "type": summary["type"],
        "ein": summary["ein"],
        "name": summary["name"],
        "title": summary["title"],
        "revision": summary["revision"],
        "state": summary["state"],
        "owner": summary["owner"],
        "modified": summary["modified"],
        "attributes": summary.get("enterprise_attributes") or {},
        "source": "bulkfetch",
    }


def _from_attributes(record: dict[str, Any]) -> dict[str, Any]:
    skip = {"V_PartNumber", "V_Name", "PLM_ExternalID", "V_description"}
    return {
        "id": record["requested_id"],
        "type": record["type"],
        "ein": record["ein"],
        "name": record["name"],
        "title": record["title"],
        "revision": record["revision"],
        "state": record["state"],
        "owner": record["owner"],
        "modified": record["modified"],
        "attributes": {k: v for k, v in record["attributes"].items() if k not in skip},
        "source": "collabServices",
    }


def enrich(
    client: PlatformClient,
    ids: list[str],
    *,
    cache: EnrichmentCache | None = None,
    refresh: bool = False,
) -> dict[str, Any]:
    """EIN, revision, state, owner and enterprise attributes for many ids.

    bulkfetch first (50 per call); whatever it does not answer, or answers
    without a part number, goes to the attribute reader (20 per call), which
    serves every object type.

    An id counts as resolved only when bulkfetch gave a part number or the
    attribute reader answered for it. Anything else is listed in
    `unresolved` and never cached: its bulkfetch fields (if any) stay in
    `records` for display, but a blank part number there means "not
    confirmed", not "has none"."""
    ids = list(dict.fromkeys(ids))
    records: dict[str, dict[str, Any]] = {}
    todo = []
    for pid in ids:
        cached = None if (refresh or cache is None) else cache.get(pid)
        if cached is not None:
            records[pid] = cached
        else:
            todo.append(pid)
    cache_hits = len(records)
    unresolved: list[str] = []
    if todo:
        fetched = dseng.bulkfetch(client, todo)
        second = []
        for pid in todo:
            member = fetched["items"].get(pid)
            record = _from_bulkfetch(member) if member else None
            if record is None or not record["ein"]:
                second.append(pid)
            if record is not None:
                records[pid] = record
        if second:
            read = internal.read_attributes(client, second)
            answered = set()
            for pid, raw in read["records"].items():
                if raw["ok"]:
                    records[pid] = _from_attributes(raw)
                    answered.add(pid)
            unresolved = [pid for pid in second if pid not in answered]
        if cache is not None:
            unconfirmed = set(unresolved)
            for pid in todo:
                if pid in records and pid not in unconfirmed:
                    cache.put(pid, records[pid])
            cache.save()
    return {
        "records": records,
        "unresolved": unresolved,
        "cache_hits": cache_hits,
        "fetched": len(todo),
    }


def apply_enrichment(
    rows: list[dict[str, Any]],
    records: dict[str, dict[str, Any]],
    *,
    attributes: bool,
) -> None:
    for row in rows:
        record = records.get(row["reference_id"])
        if not record:
            continue
        for key in ("ein", "name", "title", "revision", "state", "type"):
            if record.get(key) not in (None, ""):
                row[key] = record[key]
            elif key == "ein" and record.get("ein") == "":
                row["ein"] = ""
        row["owner"] = record.get("owner")
        if attributes:
            row["attributes"] = record.get("attributes") or {}


def apply_measures(rows: list[dict[str, Any]], measures: dict[str, dict[str, Any]]) -> None:
    for row in rows:
        record = measures.get(row["reference_id"])
        if record:
            row["measures"] = record["measures"]
            for key, value in record.items():
                if key != "measures":
                    row[key] = value


# ------------------------------------------------------------------------- csv


def _cell(value: Any) -> Any:
    if isinstance(value, list):
        value = "|".join(str(v) for v in value)
    elif isinstance(value, dict):
        value = json.dumps(value, ensure_ascii=False)
    # Neutralise spreadsheet formulas coming from platform text.
    if isinstance(value, str) and value[:1] in ("=", "+", "@", "\t", "\r"):
        return "'" + value
    return "" if value is None else value


def check_csv_path(path_text: str, overwrite: bool) -> Path:
    path = Path(str(path_text)).expanduser()
    if not path.is_absolute():
        raise InvalidArgument("csv_path must be an absolute path.")
    if path.suffix.lower() != ".csv":
        raise InvalidArgument("csv_path must end in .csv.")
    if not path.parent.is_dir():
        raise InvalidArgument(f"The folder {path.parent} does not exist.")
    if path.exists() and not overwrite:
        raise InvalidArgument(f"{path} already exists; pass overwrite=true to replace it.")
    return path


def write_csv(rows: list[dict[str, Any]], path: Path) -> dict[str, Any]:
    """utf-8-sig so Excel opens it with the right encoding. Attribute and
    measure columns are the union over all rows."""
    attribute_names = sorted({k for row in rows for k in (row.get("attributes") or {})})
    measure_names = sorted(
        {k for row in rows for k in row if k.endswith(("_kg", "_m3", "_m2", "_m"))}
    )
    extra = ["used_in_count"] if any("used_in_count" in row for row in rows) else []
    header = [*BASE_COLUMNS, *extra, *measure_names, *attribute_names]
    tmp = path.with_name(path.name + ".part")
    with open(tmp, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        for row in rows:
            attributes = row.get("attributes") or {}
            line = [
                _cell("/".join(row["path"]) if c == "path" else row.get(c)) for c in BASE_COLUMNS
            ]
            line += [_cell(row.get(c)) for c in extra]
            line += [_cell(row.get(c)) for c in measure_names]
            line += [_cell(attributes.get(c)) for c in attribute_names]
            writer.writerow(line)
    os.replace(tmp, path)
    return {"path": str(path), "rows": len(rows), "columns": header, "encoding": "utf-8-sig"}
