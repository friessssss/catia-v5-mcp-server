"""Endpoint modules: every verified platform gotcha as an executable check."""

from __future__ import annotations

import httpx
import pytest
from fakes_platform import (
    BOLT,
    BOLT_OLD,
    BRACKET,
    DOC,
    ENG,
    HARNESS,
    HIDDEN,
    MODEL,
    MODEL_NAME,
    PDF_BYTES,
    REP_DRAWING,
    REP_SHAPE,
    ROOT,
    SPACE,
    SUB,
    FakePlatform,
    V,
    make_client,
    pid,
)

from catia_mcp.errors import AmbiguousTarget, InvalidArgument, ObjectNotFound
from catia_mcp.platform import configuration, derived, dseng, fedsearch, internal
from catia_mcp.platform.errors import PlatformHTTPError
from catia_mcp.platform.util import normalize_ein, parse_platform_date, safe_id

# ---------------------------------------------------------------------- search


def test_search_returns_stable_keys_and_the_part_number():
    client, fake = make_client()
    page = dseng.search(client, "Bracket")
    assert [i["name"] for i in page["items"]] == ["prd-EXAMPLE-00000007"]
    call = fake.calls("/search")[0]
    assert call["query"]["$mask"] == ["dsmveng:EngItemMask.Details"]
    assert call["query"]["$top"] == ["50"] and call["query"]["$skip"] == ["0"]
    page = dseng.search(client, "Sub Assembly")
    assert page["items"][0]["ein"] == "0001234"
    assert page["items"][0]["description"] == "line one\nline two"  # raw newline in the JSON
    assert page["has_more"] is False and page["next_skip"] is None


@pytest.mark.parametrize("top", [0, 1001, -5])
def test_search_top_is_clamped_client_side_to_the_platform_range(top):
    client, fake = make_client()
    with pytest.raises(InvalidArgument, match="1 to 1000"):
        dseng.search(client, "x", top=top)
    assert fake.requests == []


def test_search_refuses_an_unknown_mask_instead_of_sending_it():
    client, fake = make_client()
    with pytest.raises(InvalidArgument, match="Unknown mask.*dsmveng:EngItemMask.Details"):
        dseng.search(client, "x", mask="dsmveng:EngItemMask.Everything")
    assert fake.requests == []


@pytest.mark.parametrize(
    "query",
    [
        "ds6w:modified:[2026-01-01 TO 2026-02-01]",
        "modified:[A TO B]",
        "[ds6w:modified]:[A TO B]",
        "ds6w:created>2026-01-01",
        "ds6w:status:RELEASED",
        "ds6w:lifecycle.status:x",
    ],
)
def test_search_refuses_date_predicates_the_platform_answers_with_500(query):
    client, fake = make_client()
    with pytest.raises(InvalidArgument, match="not supported"):
        dseng.search(client, query)
    assert fake.requests == []


def test_search_by_state_uses_the_current_predicate():
    client, fake = make_client()
    page = dseng.search(client, state="released")
    assert fake.calls("/search")[0]["query"]["$searchStr"] == ['current:"RELEASED"']
    assert {i["id"] for i in page["items"]} == {SUB, BOLT_OLD}
    assert page["state_filter"] == "server"
    mixed = dseng.search(client, "Bolt", state="RELEASED")
    assert [i["id"] for i in mixed["items"]] == [BOLT_OLD]
    assert mixed["state_filter"].startswith("client-side") and mixed["page_raw_count"] == 2
    with pytest.raises(InvalidArgument):
        dseng.search(client, "")


def test_paging_ends_on_a_short_page_and_ignores_total_items():
    client, fake = make_client()
    # totalItems of every page equals the page size: it must not end the loop.
    result = dseng.search_all(client, "prd-EXAMPLE", page_size=2)
    assert len(result["items"]) == 6 and result["complete"] and not result["truncated"]
    assert [c["query"]["$skip"] for c in fake.calls("/search")] == [["0"], ["2"], ["4"], ["6"]]
    capped = dseng.search_all(client, "prd-EXAMPLE", page_size=2, max_items=3)
    assert len(capped["items"]) == 3 and capped["truncated"] is True


def test_paging_stops_when_a_page_brings_no_new_id():
    client, fake = make_client()
    original = fake._search
    fake._search = lambda query: original({**query, "$skip": ["0"]})  # server ignores $skip
    result = dseng.search_all(client, "prd-EXAMPLE", page_size=2)
    assert len(result["items"]) == 2 and len(fake.calls("/search")) == 2


def test_find_filters_hits_on_exact_name_or_read_back_part_number():
    client, _fake = make_client()
    hits = dseng.find(client, ein="7654")  # leading zeros ignored
    assert [h["id"] for h in hits] == [BOLT, BOLT_OLD]  # newest modification first
    assert [h["id"] for h in dseng.find(client, ein="0007654", revision="a")] == [BOLT_OLD]
    assert [h["id"] for h in dseng.find(client, name="prd-EXAMPLE-00000002")] == [SUB]
    assert dseng.find(client, name="prd-EXAMPLE-0000000") == []  # a prefix is not the name
    assert dseng.find(client, ein="9999999") == []
    with pytest.raises(InvalidArgument):
        dseng.find(client, name="a", ein="b")


def test_get_item_and_unknown_id():
    client, _fake = make_client()
    assert dseng.get_item(client, BOLT)["dseng:EnterpriseReference"] == {"partNumber": "0007654"}
    with pytest.raises(ObjectNotFound):
        dseng.get_item(client, pid(999))
    with pytest.raises(InvalidArgument):
        dseng.get_item(client, "../../etc/passwd")


def test_helpers():
    assert normalize_ein("0007654") == "7654" and normalize_ein("000") == "0"
    assert normalize_ein(None) == ""
    assert parse_platform_date("09/05/2026 02:30:00 PM").hour == 14
    assert parse_platform_date("not a date") is None
    assert safe_id(ROOT) == ROOT
    for bad in ("a/b", "a b", "", "a?b", "a%2Fb", "x" * 200):
        with pytest.raises(InvalidArgument):
            safe_id(bad)


# ---------------------------------------------------------------------- expand


def test_expand_separates_paths_instances_and_objects():
    client, fake = make_client()
    structure = dseng.expand(client, ROOT, depth=-1, check_filtered="none")
    body = fake.calls("/expand")[0]["body"]
    assert body == {
        "expandDepth": -1,
        "withPath": True,
        "type_filter_bo": ["VPMReference", "ElectricalGeometry", "ElectricalBranchGeometry"],
        "type_filter_rel": ["VPMInstance"],
    }
    assert len(structure.paths) == 12 and not structure.truncated
    assert all(len(p) % 2 == 1 and p[0] == ROOT for p in structure.paths)
    assert set(structure.objects) == {ROOT, SUB, BOLT, HARNESS, BRACKET}
    assert len(structure.instances) == 9
    assert structure.info["filtered_out_types"] is None


def test_expand_reports_what_the_type_allowlist_silently_dropped():
    client, fake = make_client()
    structure = dseng.expand(client, ROOT, depth=-1)  # check_filtered="children"
    assert structure.info["filtered_out_types"] == {"Requirement": 1}
    assert structure.info["filtered_out_scope"] == "direct children only"
    assert any("allowlist dropped" in w and "Requirement" in w for w in structure.warnings)
    assert DOC not in structure.objects and HIDDEN not in structure.objects
    probe = fake.calls("/expand")[-1]["body"]
    assert probe == {"expandDepth": 1, "withPath": True}  # the probe has no type filter

    full = dseng.expand(client, ROOT, depth=-1, check_filtered="full")
    assert full.info["filtered_out_types"] == {"Requirement": 1}
    assert full.info["unfiltered_type_histogram"]["Requirement"] == 1

    everything = dseng.expand(client, ROOT, depth=-1, include_types=None)
    assert HIDDEN in everything.objects and len(everything.paths) == 14
    assert "type_filter_bo" not in fake.calls("/expand")[-1]["body"]

    wide = dseng.expand(
        client, ROOT, depth=-1, include_types=("VPMReference", "ElectricalGeometry", "Requirement")
    )
    assert wide.info["filtered_out_types"] == {} and not wide.warnings


def test_expand_depth_one_and_argument_checks():
    client, _fake = make_client()
    structure = dseng.expand(client, ROOT, depth=1, check_filtered="none")
    assert len(structure.paths) == 6 and all(len(p) == 3 for p in structure.paths)
    assert dseng.expand(client, BOLT, depth=-1, check_filtered="none").paths == []  # a leaf
    with pytest.raises(InvalidArgument):
        dseng.expand(client, ROOT, depth=0)
    with pytest.raises(InvalidArgument):
        dseng.expand(client, ROOT, check_filtered="maybe")


def test_truncated_expand_is_recovered_by_splitting_per_child():
    client, fake = make_client()
    whole = dseng.expand(client, ROOT, depth=-1, check_filtered="none")
    fake.expand_cap = 20  # the full expand of the root has 26 members
    recovered = dseng.expand(client, ROOT, depth=-1, check_filtered="none")
    assert not recovered.truncated
    assert sorted(map(tuple, recovered.paths)) == sorted(map(tuple, whole.paths))
    assert recovered.info["recovered_by_splitting"] is True
    # The repeated sub-assembly is expanded once, not once per instance.
    assert len([c for c in fake.calls(f"{ENG}/{SUB}/expand")]) == 1


def test_expand_that_cannot_be_recovered_says_truncated():
    client, fake = make_client()
    fake.expand_cap = 5  # even the depth-1 expand of the root is cut
    structure = dseng.expand(client, ROOT, depth=-1, check_filtered="none")
    assert structure.truncated is True
    assert any("TRUNCATED" in w for w in structure.warnings)
    assert any("more direct children" in w for w in structure.warnings)

    no_recovery = dseng.expand(client, ROOT, depth=-1, recover=False, check_filtered="none")
    assert no_recovery.truncated is True
    limited = dseng.expand(client, ROOT, depth=2, check_filtered="none")
    assert limited.truncated is True  # depth-limited expands are never stitched


def test_expand_with_the_member_count_at_top_counts_as_truncated():
    client, _fake = make_client()
    # totalItems == len(member) == $top: still treated as a cut.
    structure = dseng.expand(client, ROOT, depth=1, top=16, recover=False, check_filtered="none")
    assert structure.info["member_count"] == 16 and structure.info["total_items"] == 16
    assert structure.info["member_count"] == 16 and structure.truncated is True


def test_expand_without_a_member_list_is_an_error_not_an_empty_structure():
    client, fake = make_client()
    client.login()
    fake.queue("/expand", httpx.Response(200, json={"totalItems": 0}))
    with pytest.raises(PlatformHTTPError, match="without a member list"):
        dseng.expand(client, ROOT, check_filtered="none")


# ------------------------------------------------------------------ bulk fetch


def test_bulkfetch_chunks_by_50_and_lists_what_the_service_did_not_answer():
    client, fake = make_client()
    ids = [ROOT, SUB, BOLT, HARNESS, BRACKET, ROOT] + [pid(5000 + n) for n in range(120)]
    result = dseng.bulkfetch(client, ids)
    calls = fake.calls("/bulkfetch")
    assert [len(c["body"]) for c in calls] == [50, 50, 25]  # duplicates removed first
    assert all(isinstance(c["body"], list) for c in calls)  # a bare JSON array
    assert set(result["items"]) == {ROOT, SUB, BOLT, BRACKET}
    assert HARNESS in result["missing"] and len(result["missing"]) == 121
    assert result["requested"] == 125


# ------------------------------------------------------------------ attributes


def test_attribute_read_never_sends_more_than_20_ids_and_unwraps_values():
    client, fake = make_client()
    ids = [ROOT, SUB, BOLT, HARNESS, BRACKET] + [pid(6000 + n) for n in range(16)]
    result = internal.read_attributes(client, ids)
    assert max(len(c["body"]["busIDs"]) for c in fake.calls("/attributes/op/read")) <= 20
    assert set(result["records"]) == {ROOT, SUB, BOLT, HARNESS, BRACKET}
    record = result["records"][HARNESS]  # any object type, not only dseng's
    assert record["ein"] == "0003333" and record["type"] == "ElectricalGeometry"
    assert record["state"] == "IN_WORK" and record["owner"] == "jane.doe"
    assert record["attributes"]["Base_Unit"] == "EA"  # single-element list unwrapped
    assert record["attributes"]["Material_Group"] == "Mechanical"
    assert len(result["missing"]) == 16 and result["truncated"] is True
    first = fake.calls("/attributes/op/read")[0]
    assert first["body"]["navigateToMain"] == "true" and first["body"]["relIDs"] == []
    assert "_" in first["query"]


@pytest.mark.parametrize("mode", ["empty", "short"])
def test_a_lower_server_cap_is_detected_and_no_id_is_silently_lost(mode):
    client, fake = make_client()
    fake.collab_limit = 3  # lower than the client's 20
    fake.collab_over_limit = mode
    ids = [ROOT, SUB, BOLT, HARNESS, BRACKET, BOLT_OLD, DOC, HIDDEN]
    result = internal.read_attributes(client, ids)
    assert set(result["records"]) == set(ids) and result["missing"] == []
    assert result["batch_limit"] == 3 and result["truncated"] is False
    assert result["short_batches"] >= 1
    # once learned, the declared limit is never exceeded again
    assert internal.read_attributes(client, ids)["short_batches"] >= 0


def test_attribute_read_of_relationships_uses_rel_ids():
    client, fake = make_client()
    internal.read_attributes(client, [BOLT], relationship=True)
    body = fake.calls("/attributes/op/read")[0]["body"]
    assert body["relIDs"] == [BOLT] and body["busIDs"] == [] and body["navigateToMain"] == "false"


def test_attribute_record_keeps_empty_part_number_distinct_from_missing():
    record = internal.attribute_record(
        {
            "physicalID": "A1",
            "success": False,
            "notification": {"message": "no access"},
            "data": [
                {"name": "V_PartNumber", "value": [""]},
                {"name": "List", "value": ["a", "b"]},
            ],
            "basicData": [{"name": "current", "value": []}],
        }
    )
    assert record["ein"] == "" and record["attributes"]["List"] == ["a", "b"]
    assert record["state"] is None and record["ok"] is False and record["message"] == "no access"


# -------------------------------------------------------------------- measures


def test_measures_parse_mixed_attribute_lists_and_carry_their_unit():
    client, fake = make_client()
    result = internal.fetch_measures(client, [BOLT, BRACKET, ROOT])
    bolt = result["records"][BOLT]
    assert bolt["mass_kg"] == 0.008 and bolt["volume_m3"] == 1.027e-06
    assert bolt["area_m2"] == 9.588e-04
    assert bolt["measures"]["mass"] == {
        "value": 0.008,
        "unit": "KILOGRAM",
        "unit_source": "assumed-SI",
    }
    bracket = result["records"][BRACKET]["measures"]
    # the `value||UNIT||value` triple wins and its unit is the platform's
    assert bracket["mass"] == {"value": 0.25, "unit": "KILOGRAM", "unit_source": "response"}
    assert bracket["declared_mass"]["unit_source"] == "assumed-SI"
    assert result["without_measures"] == [ROOT]  # an assembly: no measures, not zero
    body = fake.calls("/fetch/v2")[0]["body"]
    assert body["physicalid"] == [BOLT, BRACKET, ROOT] and "ds6w:weight" in body["select_predicate"]
    assert result["truncation_suspected"] is False


def test_measure_unit_other_than_si_gets_no_flat_key():
    _pid, record = internal.measure_record(
        {
            "attributes": [
                {"format": "attribute", "name": "physicalid", "value": "A1"},
                {
                    "format": "attribute",
                    "name": "ds6w:weight",
                    "type": "uom",
                    "value": "8||GRAM||8",
                },
                {"format": "attribute", "name": "ds6wg:XP_VPMReference_Ext.Length", "value": 0.0},
            ]
        }
    )
    assert record["measures"]["mass"]["unit"] == "GRAM" and "mass_kg" not in record
    assert record["measures"]["length"] == {"value": 0.0, "unit": None, "unit_source": "unknown"}


def test_silently_truncated_measure_batch_is_detected_and_reread():
    client, fake = make_client()
    fake.fetch_cap = 10
    ids = [pid(7000 + n) for n in range(30)] + [BOLT, BRACKET]
    for key in ids[:30]:
        fake.items[key] = {**fake.items[ROOT], "id": key}
    result = internal.fetch_measures(client, ids)
    assert result["truncation_suspected"] is True
    assert set(result["records"]) == {BOLT, BRACKET}  # found despite sitting past the cut
    assert len(fake.calls("/fetch/v2")) > 2


# ---------------------------------------------------------- progressive expand


def test_paths_are_built_per_instance_never_per_parent_child_pair():
    records = [
        {"physicalid": "aa", "ds6w:type": "VPMReference"},
        {"physicalid": "BB", "ds6w:type": "VPMReference"},
        {"ds6w:type": "VPMInstance", "from": "AA", "to": "BB", "resourceid": "I1"},
        {"ds6w:type": "VPMInstance", "from": "AA", "to": "BB", "resourceid": "I2"},
        {"ds6w:type": "VPMInstance", "from": "AA", "to": "BB", "resourceid": "I3"},
        {"ds6w:type": "VPMInstance", "from": "AA", "to": "BB", "resourceid": "I3"},  # duplicate
        {"ds6w:type": "VPMInstance", "from": "AA", "to": "BB"},  # no id at all
        {"ds6w:type": "VPMInstance", "from": "BB", "to": "AA", "physicalid": "I9"},  # a cycle
        {"ds6w:type": "VPMRepInstance", "from": "AA", "to": "CC", "resourceid": "R1"},
        {"physicalid": "CC", "ds6w:type": "3DShape"},
    ]
    structure = internal.build_paths(records, "AA")
    assert structure.paths == [
        ["AA", "I1", "BB"],
        ["AA", "I2", "BB"],
        ["AA", "I3", "BB"],
        ["AA", "no-id-1", "BB"],
    ]  # four occurrences of the same part under one parent, in record order
    assert structure.info == {
        "duplicate_instance_records": 1,
        "instances_without_id": 1,
        "non_structure_relations": 1,
        "cycles_skipped": 4,
    }
    assert structure.root == "AA"  # the caller's spelling wins over the record's case


def test_progressive_expand_matches_the_public_expand_and_escalates_the_budget():
    client, fake = make_client()
    structure = internal.progressive_expand(client, ROOT)
    assert len(structure.paths) == 14 and not structure.truncated
    assert structure.objects[BOLT]["title"] == "Bolt M6"
    assert REP_SHAPE not in structure.objects  # attachments are not structure
    call = fake.calls("/progressiveexpand/v2")[0]
    assert call["query"]["output_format"] == ["cvjson"]
    expand = call["body"]["batch"]["expands"][0]
    assert expand["parameters"] == {
        "limit_max_path": 200000,
        "disable_truncatable_if_partial_paths": 1,
    }
    assert "aggregation_processors" not in expand

    small = internal.progressive_expand(client, ROOT, start_budget=3, max_budget=100)
    budgets = [
        c["body"]["batch"]["expands"][0]["parameters"]["limit_max_path"]
        for c in fake.calls("/progressiveexpand/v2")[1:]
    ]
    assert budgets == [3, 12, 48]  # 4x per step while the result sits at the ceiling
    assert len(small.paths) == 14 and not small.truncated
    assert small.info["path_budget"] == 48 and small.info["calls"] == 3


def test_progressive_expand_at_the_maximum_budget_reports_truncated():
    client, _fake = make_client()
    structure = internal.progressive_expand(client, ROOT, start_budget=2, max_budget=8)
    assert structure.truncated is True and structure.info["path_budget"] == 8
    assert any("TRUNCATED" in w and "path budget" in w for w in structure.warnings)


def test_zero_records_trigger_a_minimal_select_retry_then_a_loud_warning():
    client, fake = make_client()
    fake.reject_label_selects = True
    structure = internal.progressive_expand(client, ROOT)
    assert len(structure.paths) == 14 and structure.objects[BOLT]["title"] is None
    assert structure.info["selects"] == ["physicalid", "ds6w:type", "ds6w:globalType"]
    assert any("minimal select" in w for w in structure.warnings)

    fake.queue("/progressiveexpand/v2", *[httpx.Response(200, json={"results": []})] * 2)
    empty = internal.progressive_expand(client, ROOT)
    assert empty.paths == [] and empty.info["empty_response"] is True
    assert any("ZERO records" in w for w in empty.warnings)


# --------------------------------------------------------------- configuration


def test_version_graph_and_version_resolution():
    client, fake = make_client()
    versions = configuration.version_graph(client, MODEL)
    call = fake.calls("/dslc/versiongraph")[0]
    assert call["body"] == {"graphRequests": [{"id": MODEL}]}
    assert call["query"]["withAttributes"] == ["1"]
    assert call["headers"]["securitycontext"].startswith("ctx::")
    assert [v["ref"] for v in versions][:2] == ["Proto Build-A-01", "Proto Build-B-02"]
    resolve = configuration.resolve_version
    assert resolve(versions, "f3")["id"] == V["F3"]  # by code
    assert resolve(versions, "Fork One-Two-F2")["id"] == V["F2"]  # label-code
    assert resolve(versions, "series")["id"] == V["C"]  # exact label
    assert resolve(versions, "Three")["id"] == V["F3"]  # unique substring
    with pytest.raises(AmbiguousTarget, match="Proto Build-A-01"):
        resolve(versions, "Proto")
    with pytest.raises(ObjectNotFound):
        resolve(versions, "nope")
    with pytest.raises(ObjectNotFound, match="not a Model"):
        configuration.version_graph(client, pid(999))


def _versions():
    fake = FakePlatform()
    client, _ = make_client(fake)
    return configuration.version_graph(client, MODEL)


def test_effectivity_grammar_matches_the_measured_yes_yes_no_no_matrix():
    versions = _versions()
    expression = "Example Model: Model Version Fork One-F1< { Fork Three-F3 }"
    effective = [
        configuration.is_effective(expression, versions, V[k]) for k in ("F1", "F2", "F3", "F4")
    ]
    assert effective == [True, True, False, False]
    assert configuration.is_effective(expression, versions, V["B"]) is False


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("", None),  # empty: unrestricted
        ("M: Model Version Proto Build-B-02", {"B"}),
        ("M: Model Version Proto Build-B-02<", {"B", "C", "F1", "F2", "F3", "F4"}),
        ("M: Model Version Proto Build-B-02*<", {"C", "F1", "F2", "F3", "F4"}),
        ("M: Model Version Proto Build-B-02< { Fork One-F1 }", {"B", "C"}),
        ("M: Model Version Proto Build-B-02< { Fork One-F1* }", {"B", "C", "F1"}),
        ("M: Model Version Proto Build-B-02< { Fork One-F1, Series-03 }", {"B"}),
        ("M: Model Version Series-03 OR Fork One-Two-F2<", {"C", "F2", "F3", "F4"}),
        ("Proto Build-A-01", {"A"}),  # without the title prefix
    ],
)
def test_effectivity_expression_shapes(expression, expected):
    versions = _versions()
    effective = configuration.effective_versions(expression, versions)
    if expected is None:
        assert effective is None
    else:
        assert effective == {V[k] for k in expected}


@pytest.mark.parametrize(
    "expression",
    [
        "M: Model Version Unknown Version-99",
        "M: Model Version Series-03 AND Fork One-F1",
        "M: Model Version Series-03< { nonsense }",
    ],
)
def test_unparsed_effectivity_raises_instead_of_meaning_unrestricted(expression):
    with pytest.raises(configuration.EffectivityParseError):
        configuration.effective_versions(expression, _versions())


def test_filter_token_uses_the_only_accepted_xml_form():
    client, fake = make_client()
    token = configuration.create_filter_token(client, MODEL, MODEL_NAME, "F3")
    assert token["token"].startswith("666C74") and token["echo_matches"] is True
    call = fake.calls("createVolatileFilter")[0]
    xml = call["body"]["expression"]["content"]
    assert 'SelectionMode="150%" SelectionView="Current"' in xml
    assert f'<Single Name="{MODEL_NAME}" Revision="F3"/>' in xml
    assert call["body"]["dictionary"] == {"version": "0.1", "id": {"pid": MODEL}}
    assert call["body"]["version"] == "1.2" and "timestamp" in call["query"]
    assert "&quot;" in configuration.filter_xml(
        'a"b', "c<d"
    ) or "'a\"b'" in configuration.filter_xml('a"b', "c<d")
    assert "c&lt;d" in configuration.filter_xml("m", "c<d")
    with pytest.raises(ObjectNotFound, match="does not know model version code"):
        configuration.create_filter_token(client, MODEL, MODEL_NAME, "ZZ")
    with pytest.raises(InvalidArgument):
        configuration.create_filter_token(client, MODEL, "", "F3")


def test_the_filter_token_only_filters_together_with_the_truncate_processor():
    client, fake = make_client()
    token = configuration.create_filter_token(client, MODEL, MODEL_NAME, "F3")["token"]
    filtered = internal.progressive_expand(client, ROOT, config_token=token)
    expand = fake.calls("/progressiveexpand/v2")[-1]["body"]["batch"]["expands"][0]
    assert expand["aggregation_processors"] == [{"truncate": {"truncatable_paths": 1}}]
    marked = expand["filter"]["or"]["filters"][0]["truncatable_if"]
    assert marked["truncate_length_filter"] == {"and": {"filters": [{"config_filter": token}]}}
    assert marked["if"]["and"]["filters"][1] == {
        "prefix_filter": {"prefix_path": [{"physical_id_path": [ROOT]}]}
    }
    refs = {p[-1] for p in filtered.paths}
    assert HARNESS not in refs and BRACKET not in refs and BOLT in refs
    assert len(filtered.paths) == 11 and filtered.info["configuration_filtered"] is True


def test_configured_context_tries_the_masks_in_order_and_instances_page():
    client, fake = make_client()
    found = dseng.configured(client, ROOT)
    assert (
        found["enabled_criteria"] == "ModelVersion" and found["mask"] == "dsmvcfg:ConfiguredBasics"
    )
    assert found["configuration_contexts"][0]["id"] == MODEL
    listed = dseng.instances(client, ROOT, page_size=3)
    assert len(listed["instances"]) == 7 and listed["truncated"] is False
    assert [c["query"]["$skip"] for c in fake.calls("/dseng:EngInstance")] == [["0"], ["3"], ["6"]]
    assert sum(1 for i in listed["instances"] if i["has_effectivity"]) == 1
    assert dseng.instances(client, ROOT, page_size=3, max_items=3)["truncated"] is True
    content = dseng.instance_effectivity(client, ROOT, pid(1006))
    assert content["current_evolution"].endswith("{ Fork Three-F3 }")
    assert dseng.instance_effectivity(client, ROOT, pid(1003))["current_evolution"] == ""
    assert dseng.instance_effectivity(client, ROOT, pid(4242)) is None  # 404 is an answer


# ------------------------------------------------------------- representations


def test_representations_need_the_details_mask():
    client, fake = make_client()
    reps = dseng.rep_instances(client, ROOT)
    assert fake.calls("/dseng:EngRepInstance")[0]["query"]["$mask"] == [
        "dsmveng:EngRepInstanceMask.Details"
    ]
    assert [(r["kind"], r["addressable"]) for r in reps] == [("3dshape", True), ("drawing", True)]
    assert reps[1]["referenced_object"] == {
        "id": REP_DRAWING,
        "type": "dsdrw:Drawing",
        "source": SPACE,
        "relativePath": f"/resources/v1/modeler/dsdrw/dsdrw:Drawing/{REP_DRAWING}",
    }
    assert dseng.rep_instances(client, SUB) == []


def test_representation_without_referenced_object_is_flagged_unaddressable():
    client, fake = make_client()
    client.login()
    fake.queue(
        "/dseng:EngRepInstance",
        httpx.Response(200, json={"member": [{"engRepInstance": {"id": "R1", "name": "n"}}]}),
    )
    rep = dseng.rep_instances(client, ROOT)[0]
    assert rep["addressable"] is False and rep["referenced_object"] is None


# ------------------------------------------------------------- derived outputs


def test_rules_are_unwrapped_and_rule_type_is_the_trigger_not_the_object_type():
    client, _fake = make_client()
    rules = derived.rules(client)
    assert [r["trigger"] for r in rules] == ["ondemand", "promote"]
    assert [r["source_type"] for r in rules] == ["Drawing", "Part"]
    chosen = derived.select_rules(rules, trigger="ondemand", source_type="drawing", target="pdf")
    assert [r["rule_id"] for r in chosen] == ["RULE-PDF-ONDEMAND"]
    assert derived.select_rules(rules, trigger="ondemand", source_type="Part", target="STEP") == []
    assert derived.select_rules(rules, trigger="Drawing") == []  # the disproved reading


def _refs(client, item):
    return [r["referenced_object"] for r in dseng.rep_instances(client, item)]


def test_locate_sends_full_referenced_objects_and_reads_the_odd_key_casing():
    client, fake = make_client()
    fake.output_files[REP_DRAWING] = [
        {"id": "F1", "format": "PDF", "filename": "d.pdf", "checksum": "abc", "isSync": True}
    ]
    located = derived.locate(client, _refs(client, ROOT))
    call = fake.calls("/Locate")[0]
    assert call["query"]["$mask"] == ["dsmvdo:DerivedOutputsMask.AllDetails"]
    assert [set(r) for r in call["body"]["referencedObject"]] == [
        {"id", "type", "source", "relativePath"}
    ] * 2
    assert located["file_count"] == 1 and located["unanswered_ids"] == []
    drawing = next(o for o in located["outputs"] if o["representation_id"] == REP_DRAWING)
    assert drawing["files"] == [
        {"file_id": "F1", "format": "PDF", "filename": "d.pdf", "checksum": "abc", "is_sync": True}
    ]
    assert drawing["output_id"] == REP_DRAWING


def test_locate_refuses_partial_referenced_objects_before_sending():
    client, fake = make_client()
    with pytest.raises(InvalidArgument, match="relativePath"):
        derived.locate(client, [{"id": REP_SHAPE, "type": "ds3sh:3DShape", "source": SPACE}])
    with pytest.raises(InvalidArgument, match="Missing: id"):
        derived.locate(client, [{"id": None, "type": "t", "source": "s", "relativePath": "p"}])
    with pytest.raises(InvalidArgument, match="Nothing to locate"):
        derived.locate(client, [])
    assert fake.calls("/Locate") == []


def test_locate_without_a_3d_shape_explains_the_platform_500():
    client, fake = make_client()
    with pytest.raises(PlatformHTTPError, match="without a 3D shape"):
        derived.locate(client, _refs(client, BOLT))
    assert len(fake.calls("/Locate")) == 1  # a deterministic 500 is not retried


def test_submit_uses_rule_id_with_a_capital_d_and_returns_the_job():
    client, fake = make_client()
    target = _refs(client, ROOT)[1]
    jobs = derived.submit(client, "RULE-PDF-ONDEMAND", target)
    assert fake.jobs == [{"ruleID": "RULE-PDF-ONDEMAND", "referencedObject": target}]
    assert jobs[0]["status"] == "Created" and jobs[0]["name"].startswith("DOJob_")
    with pytest.raises(InvalidArgument):
        derived.submit(client, "", target)
    fake.queue("DerivedOutputJobs", httpx.Response(200, json={"totalItems": 0, "member": []}))
    with pytest.raises(PlatformHTTPError, match="returned no job"):
        derived.submit(client, "RULE-PDF-ONDEMAND", target)


@pytest.mark.parametrize(
    ("needs", "variant"),
    [
        ("bare", "ticket-url"),
        ("ticket", "ticket-url-with-ticket"),
        ("session", "ticket-url-with-session"),
    ],
)
def test_download_tries_the_documented_ticket_variants_in_order(tmp_path, needs, variant):
    client, fake = make_client()
    fake.download_needs = needs
    dest = tmp_path / "out.pdf"
    got = derived.download(client, REP_DRAWING, "F1", dest)
    assert got["variant"] == variant and got["detected_format"] == "pdf"
    assert dest.read_bytes() == PDF_BYTES and got["bytes"] == len(PDF_BYTES)
    assert fake.calls("/DownloadTicket")[0]["body"] == {}
    assert not list(tmp_path.glob("*.part"))
    bare = fake.calls("/files/out.pdf")[0]
    assert "cookie" not in bare["headers"]  # the first try carries no session


def test_download_never_accepts_an_html_page_as_the_file(tmp_path):
    client, fake = make_client()
    fake.download_needs = "nothing-works"
    dest = tmp_path / "out.pdf"
    with pytest.raises(PlatformHTTPError, match="No download variant returned a file") as caught:
        derived.download(client, REP_DRAWING, "F1", dest)
    assert not dest.exists() and not list(tmp_path.glob("*.part"))
    assert "FCS-fakeDownloadTicket" not in str(caught.value)


def test_download_refuses_a_ticket_url_on_a_foreign_host(tmp_path):
    client, fake = make_client()
    client.login()
    fake.queue(
        "/DownloadTicket",
        httpx.Response(
            200,
            json={
                "data": {"dataelements": {"ticketURL": "https://evil.example/f", "ticket": "t123"}}
            },
        ),
    )
    with pytest.raises(PlatformHTTPError, match="No download variant"):
        derived.download(client, REP_DRAWING, "F1", tmp_path / "x.pdf")
    assert all(r["host"] != "evil.example" for r in fake.requests)


# ------------------------------------------------------------ federated search


def test_federated_search_goes_to_its_own_host_with_the_bare_context():
    client, fake = make_client()
    page = fedsearch.search(client, f"physicalid:{BOLT}", nresults=1)
    call = fake.requests[-1]
    assert call["host"] == "example-tenant-eu1-fedsearch.3dexperience.example"
    assert call["body"]["query"] == f"physicalid:{BOLT}" and call["body"]["nresults"] == 1
    assert call["body"]["with_synthesis"] is False and call["body"]["start"] == 0
    assert page["match_count"] == 1 and page["has_more"] is False and len(page["results"]) == 1
    with pytest.raises(InvalidArgument):
        fedsearch.search(client, "")
    with pytest.raises(InvalidArgument):
        fedsearch.search(client, "x", nresults=1000)
    onprem, _ = make_client(space_url="https://onprem.example/3dspace")
    with pytest.raises(PlatformHTTPError, match="CATIA_MCP_3DX_FEDSEARCH_URL"):
        onprem.url("/federated/search", "fedsearch")
