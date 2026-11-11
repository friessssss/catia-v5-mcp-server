"""BOM builder: rows, quantities, enrichment cache, CSV."""

from __future__ import annotations

import csv
import json
import time

import pytest
from fakes_platform import BOLT, BRACKET, HARNESS, ROOT, SUB, make_client, pid

from catia_mcp.errors import InvalidArgument
from catia_mcp.platform import bom, dseng, internal
from catia_mcp.platform.dseng import Structure


def _structure(client):
    return dseng.expand(client, ROOT, depth=-1, check_filtered="none")


def test_indented_rows_roll_quantities_up_per_parent():
    client, _fake = make_client()
    rows = bom.indented_rows(_structure(client))
    table = [(r["level"], r["title"], r["quantity"], r["total_quantity"]) for r in rows]
    assert table == [
        (0, "Top Assembly", 1, 1),
        (1, "Sub Assembly", 2, 2),
        (2, "Bolt M6", 2, 4),  # 2 per sub-assembly, 2 sub-assemblies
        (2, "Bracket", 1, 2),
        (1, "Bolt M6", 3, 3),
        (1, "Main Harness", 1, 1),
    ]
    sub = rows[1]
    assert sub["path"] == [ROOT, SUB] and sub["parent_id"] == ROOT
    assert sub["instance_ids"] == [pid(1001), pid(1002)] and sub["instance_count"] == 2
    assert sub["revision"] == "A" and sub["state"] == "RELEASED" and sub["ein"] is None
    assert rows[2]["path"] == [ROOT, SUB, BOLT]
    assert not any(r["quantity_varies"] for r in rows)
    assert [r["title"] for r in bom.indented_rows(_structure(client), max_level=1)] == [
        "Top Assembly",
        "Sub Assembly",
        "Bolt M6",
        "Main Harness",
    ]


def test_flat_rows_count_every_occurrence():
    client, _fake = make_client()
    rows = {r["reference_id"]: r for r in bom.flat_rows(_structure(client))}
    assert {k: r["quantity"] for k, r in rows.items()} == {SUB: 2, BOLT: 7, BRACKET: 2, HARNESS: 1}
    assert rows[BOLT]["used_in_count"] == 2 and ROOT not in rows


def test_repeated_instances_are_counted_not_collapsed():
    # The bug the notes record: 83 rows instead of 2,849 for one fastener.
    records = [
        {"ds6w:type": "VPMInstance", "from": "A", "to": "B", "resourceid": f"I{n}"}
        for n in range(40)
    ]
    structure = internal.build_paths(records, "A")
    rows = bom.indented_rows(structure)
    assert rows[1]["quantity"] == 40 and rows[1]["instance_count"] == 40
    assert (
        len(rows[1]["instance_ids"]) == bom.MAX_INSTANCE_IDS
    )  # the id list is capped, not the count
    assert bom.flat_rows(structure)[0]["quantity"] == 40


def test_quantity_that_differs_between_parent_occurrences_is_flagged():
    structure = Structure(
        root="A",
        paths=[
            ["A", "i1", "S"],
            ["A", "i2", "S"],
            ["A", "i1", "S", "j1", "P"],
            ["A", "i1", "S", "j2", "P"],
            ["A", "i2", "S", "j1", "P"],
        ],
    )
    row = bom.indented_rows(structure)[2]
    assert row["quantity"] == 2 and row["total_quantity"] == 3 and row["quantity_varies"] is True


def test_enrichment_uses_bulkfetch_then_the_attribute_reader():
    client, fake = make_client()
    got = bom.enrich(client, [SUB, BOLT, BRACKET, HARNESS, pid(4040)])
    assert got["records"][SUB]["source"] == "bulkfetch" and got["records"][SUB]["ein"] == "0001234"
    # bulkfetch answered without a part number: read again through the attribute reader
    assert got["records"][BRACKET]["source"] == "collabServices"
    assert got["records"][BRACKET]["ein"] == "0002222"
    # not a dseng reference at all
    assert got["records"][HARNESS]["ein"] == "0003333"
    assert got["records"][HARNESS]["attributes"] == {
        "Material_Group": "Mechanical",
        "Base_Unit": "EA",
    }
    assert got["unresolved"] == [pid(4040)] and got["fetched"] == 5 and got["cache_hits"] == 0
    assert fake.calls("/attributes/op/read")[0]["body"]["busIDs"] == [BRACKET, HARNESS, pid(4040)]

    rows = bom.indented_rows(_structure(client))
    bom.apply_enrichment(rows, got["records"], attributes=True)
    by_title = {r["title"]: r for r in rows}
    assert by_title["Bracket"]["ein"] == "0002222" and by_title["Bracket"]["owner"] == "jane.doe"
    assert by_title["Top Assembly"]["ein"] is None  # not enriched: stays unknown
    assert by_title["Main Harness"]["attributes"]["Material_Group"] == "Mechanical"


def test_enrichment_cache_has_a_ttl_replaces_whole_records_and_is_per_platform():
    client, fake = make_client()
    cache = bom.EnrichmentCache(client, ttl_s=3600)
    bom.enrich(client, [SUB, BOLT], cache=cache)
    assert cache.path.is_file() and cache.path.parent.name == "platform-cache"
    assert not list(cache.path.parent.glob("*.tmp"))  # written atomically
    calls = len(fake.requests)

    again = bom.enrich(client, [SUB, BOLT], cache=bom.EnrichmentCache(client, ttl_s=3600))
    assert again["cache_hits"] == 2 and again["fetched"] == 0 and len(fake.requests) == calls

    fake.items[SUB]["owner"] = "new.owner"
    fake.items[SUB]["state"] = "OBSOLETE"
    stale = bom.enrich(client, [SUB], cache=bom.EnrichmentCache(client, ttl_s=3600))
    assert stale["records"][SUB]["owner"] == "john.roe"  # within the TTL: cached
    fresh = bom.enrich(client, [SUB], cache=bom.EnrichmentCache(client, ttl_s=3600), refresh=True)
    assert fresh["records"][SUB]["owner"] == "new.owner"
    assert fresh["records"][SUB]["state"] == "OBSOLETE"  # the whole record was replaced

    raw = json.loads(cache.path.read_text())
    raw[SUB]["_refreshed"] = time.time() - 7200
    cache.path.write_text(json.dumps(raw))
    expired = bom.enrich(client, [SUB], cache=bom.EnrichmentCache(client, ttl_s=3600))
    assert expired["cache_hits"] == 0 and expired["fetched"] == 1

    other, _ = make_client(tenant="OTHER-TENANT")
    assert bom.EnrichmentCache(other).path != cache.path


def test_cached_empty_part_number_is_an_answer_and_a_corrupt_cache_is_ignored():
    client, fake = make_client()
    fake.items[BOLT]["ein"] = None
    cache = bom.EnrichmentCache(client)
    first = bom.enrich(client, [BOLT], cache=cache)
    assert first["records"][BOLT]["ein"] == ""  # asked, got nothing
    calls = len(fake.requests)
    second = bom.enrich(client, [BOLT], cache=bom.EnrichmentCache(client))
    assert second["cache_hits"] == 1 and len(fake.requests) == calls
    rows = [{"reference_id": BOLT, "ein": None, "title": "t"}]
    bom.apply_enrichment(rows, second["records"], attributes=False)
    assert rows[0]["ein"] == ""

    cache.path.write_text("{ not json")
    assert bom.enrich(client, [BOLT], cache=bom.EnrichmentCache(client))["cache_hits"] == 0


def test_csv_is_utf8_sig_with_union_columns_and_neutralised_formulas(tmp_path):
    client, _fake = make_client()
    rows = bom.indented_rows(_structure(client))
    got = bom.enrich(client, [r["reference_id"] for r in rows])
    bom.apply_enrichment(rows, got["records"], attributes=True)
    bom.apply_measures(rows, internal.fetch_measures(client, [BOLT, BRACKET])["records"])
    rows[1]["title"] = "=HYPERLINK(1) café"
    path = bom.check_csv_path(str(tmp_path / "bom.csv"), overwrite=False)
    info = bom.write_csv(rows, path)
    raw = path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf") and info["encoding"] == "utf-8-sig"
    with open(path, newline="", encoding="utf-8-sig") as handle:
        table = list(csv.DictReader(handle))
    assert len(table) == 6 and info["rows"] == 6
    assert table[1]["title"] == "'=HYPERLINK(1) café"
    assert table[1]["ein"] == "0001234"  # leading zeros survive as text
    assert table[2]["path"] == f"{ROOT}/{SUB}/{BOLT}" and table[2]["quantity"] == "2"
    assert table[2]["mass_kg"] == "0.008" and table[0]["mass_kg"] == ""
    assert table[2]["Base_Unit"] == "EA" and "Material_Group" in info["columns"]
    assert not list(tmp_path.glob("*.part"))


def test_csv_path_checks(tmp_path):
    (tmp_path / "there.csv").write_text("x")
    for bad in ("relative.csv", str(tmp_path / "out.txt"), str(tmp_path / "nodir" / "a.csv")):
        with pytest.raises(InvalidArgument):
            bom.check_csv_path(bad, overwrite=False)
    with pytest.raises(InvalidArgument, match="already exists"):
        bom.check_csv_path(str(tmp_path / "there.csv"), overwrite=False)
    assert bom.check_csv_path(str(tmp_path / "there.csv"), overwrite=True).name == "there.csv"


@pytest.mark.parametrize("answer", ["dropped", "denied"])
def test_enrichment_does_not_cache_or_hide_an_unanswered_attribute_read(answer):
    # Bulkfetch gives the bracket no part number; the attribute reader then
    # answers a short HTTP 200 (or success=false). "Never answered" must not
    # be stored as "asked and has no part number".
    client, fake = make_client()
    getattr(fake, f"attributes_{answer}").add(BRACKET)
    got = bom.enrich(client, [BRACKET, BOLT], cache=bom.EnrichmentCache(client))
    assert got["unresolved"] == [BRACKET]
    record = got["records"][BRACKET]
    assert record["title"] == "Bracket" and record["ein"] is None
    assert record["source"] == "bulkfetch"
    getattr(fake, f"attributes_{answer}").clear()
    before = len(fake.requests)
    again = bom.enrich(client, [BRACKET, BOLT], cache=bom.EnrichmentCache(client))
    assert again["cache_hits"] == 1 and again["unresolved"] == []  # only the bolt was cached
    assert len(fake.requests) > before
    assert again["records"][BRACKET]["ein"] == "0002222"
    assert again["records"][BRACKET]["source"] == "collabServices"
    third = bom.enrich(client, [BRACKET, BOLT], cache=bom.EnrichmentCache(client))
    assert third["cache_hits"] == 2  # a confirmed answer is cached


def test_enrichment_caches_a_confirmed_blank_part_number():
    client, fake = make_client()
    fake.items[SUB]["ein"] = None
    got = bom.enrich(client, [SUB], cache=bom.EnrichmentCache(client))
    assert got["unresolved"] == [] and not got["records"][SUB]["ein"]
    assert got["records"][SUB]["source"] == "collabServices"
    assert bom.enrich(client, [SUB], cache=bom.EnrichmentCache(client))["cache_hits"] == 1


def test_cache_does_not_serve_a_blank_bulkfetch_record_written_earlier():
    client, _fake = make_client()
    cache = bom.EnrichmentCache(client)
    cache.put(BRACKET, {"id": BRACKET, "ein": None, "source": "bulkfetch"})
    cache.put(BOLT, {"id": BOLT, "ein": "0001111", "source": "bulkfetch"})
    cache.save()
    fresh = bom.EnrichmentCache(client)
    assert fresh.get(BRACKET) is None and fresh.get(BOLT)["ein"] == "0001111"
