"""PlatformTools: schemas, results, paging, read-only refusal, the escape hatch."""

from __future__ import annotations

import csv
import json
import logging

import httpx
import pytest
from fakes_platform import (
    BOLT,
    BOLT_OLD,
    BRACKET,
    CONTEXT,
    HARNESS,
    MODEL,
    OTHER_CONTEXT,
    PASSWORD,
    PDF_BYTES,
    REP_DRAWING,
    ROOT,
    SPACE_HOST,
    SUB,
    USER,
    FakePlatform,
    make_client,
    make_config,
    pid,
)

from catia_mcp import guard
from catia_mcp.errors import AmbiguousTarget, CATIAToolError, InvalidArgument, ObjectNotFound
from catia_mcp.platform.client import PlatformClient
from catia_mcp.platform.credentials import MemoryCredentialStore
from catia_mcp.platform.errors import (
    PlatformAuthRequired,
    PlatformHTTPError,
    PlatformNotConfigured,
    PlatformReadOnly,
)
from catia_mcp.results import is_envelope
from catia_mcp.tools.platform import PlatformTools


class Untouchable:
    """Stands in for the CATIA connection: any use is a test failure."""

    def __getattr__(self, name):
        raise AssertionError(f"platform tools must not touch the CATIA connection ({name})")


def make_tools(fake: FakePlatform | None = None, **overrides):
    client, fake = make_client(fake, **overrides)
    return PlatformTools(Untouchable(), client), fake


def run(tools: PlatformTools, tool: str, /, **arguments):
    result = tools.execute(f"catia_platform_{tool}", arguments)
    assert is_envelope(result) and result["tool"] == f"catia_platform_{tool}"
    json.dumps(result)  # every result is plain JSON
    return result


# ------------------------------------------------------------------- contract


def test_tool_definitions_follow_the_module_contract():
    tools = PlatformTools()
    assert PlatformTools.uses_com is False
    definitions = tools.get_tool_definitions()
    names = [d["name"] for d in definitions]
    assert names == [
        "catia_platform_status",
        "catia_platform_login",
        "catia_platform_search",
        "catia_platform_get_item",
        "catia_platform_expand",
        "catia_platform_bom",
        "catia_platform_list_representations",
        "catia_platform_derived_outputs",
        "catia_platform_configurations",
        "catia_platform_request",
    ]
    read_only = {d["name"] for d in definitions if d["annotations"]["readOnlyHint"]}
    assert read_only == set(names) - {
        "catia_platform_login",
        "catia_platform_derived_outputs",
        "catia_platform_request",
    }
    for definition in definitions:
        schema = definition["inputSchema"]
        assert schema["type"] == "object" and schema["additionalProperties"] is False
        assert set(definition["annotations"]) == {
            "title",
            "readOnlyHint",
            "destructiveHint",
            "idempotentHint",
            "openWorldHint",
        }
        assert definition["annotations"]["openWorldHint"] is True
        assert set(schema["required"]) <= set(schema["properties"])
        assert len(definition["description"]) > 60
        # the password is never a tool argument
        assert not any("password" in key.lower() for key in schema["properties"])
        json.dumps(definition)
    with pytest.raises(ValueError, match="Unknown tool"):
        tools.execute("catia_platform_nope", {})


def test_missing_config_status_is_readable_and_calls_are_platform_not_configured(monkeypatch):
    for name in ("CATIA_MCP_3DX_SPACE_URL", "X3D_ENOVIA", "CATIA_MCP_3DX_PASSPORT_URL"):
        monkeypatch.delenv(name, raising=False)
    tools = PlatformTools(Untouchable())  # default client: environment + state dir
    status = run(tools, "status")
    assert status["ok"] and status["data"]["configured"] is False
    assert "CATIA_MCP_3DX_SPACE_URL" in status["data"]["missing_settings"]
    assert status["data"]["readonly"] is True and status["effects"]["modified"] is False
    for name, arguments in (
        ("login", {}),
        ("search", {"query": "x"}),
        ("bom", {"id": ROOT}),
        ("request", {"path": "/resources/v1/x"}),
    ):
        with pytest.raises(PlatformNotConfigured) as caught:
            tools.execute(f"catia_platform_{name}", arguments)
        assert caught.value.code == "PLATFORM_NOT_CONFIGURED" and caught.value.modified is False
    assert tools.health() == {
        "configured": False,
        "logged_in": False,
        "security_context": None,
        "readonly": True,
        "requests_sent": 0,
    }


def test_status_and_login_report_the_session_without_secrets():
    tools, fake = make_tools()
    before = run(tools, "status")
    assert before["data"]["configured"] and not before["data"]["logged_in"]
    assert before["data"]["credential_source"] == "memory" and fake.requests == []
    logged = run(tools, "login")
    assert logged["data"]["security_context"] == CONTEXT and logged["data"]["login_name"] == USER
    assert logged["data"]["available_security_contexts"] == [CONTEXT, OTHER_CONTEXT]
    switched = run(tools, "login", security_context=OTHER_CONTEXT)
    assert switched["data"]["security_context"] == OTHER_CONTEXT and fake.logins == 1
    run(tools, "login", force=True)
    assert fake.logins == 2
    after = run(tools, "status")
    assert after["data"]["logged_in"] and after["data"]["write_tools_enabled"] is False
    with pytest.raises(InvalidArgument):
        tools.execute("catia_platform_login", {"security_context": "not-a-context"})


def test_login_without_stored_password_is_auth_required():
    tools, _fake = make_tools(password=None)
    assert "platform-login" in run(tools, "status")["message"]
    with pytest.raises(PlatformAuthRequired):
        tools.execute("catia_platform_search", {"query": "Bolt"})


def test_no_secret_in_any_result_or_log_line(caplog):
    fake = FakePlatform()
    client = PlatformClient(
        make_config(),
        MemoryCredentialStore(default=PASSWORD),
        fake.transport(),
        sleep=lambda _s: None,
    )
    tools = PlatformTools(Untouchable(), client)
    results = []
    with caplog.at_level(logging.DEBUG):
        results.append(run(tools, "login"))
        results.append(run(tools, "status"))
        results.append(run(tools, "search", query="Bolt"))
        results.append(run(tools, "get_item", id=BOLT, include_measures=True))
        results.append(run(tools, "bom", id=ROOT))
        results.append(run(tools, "request", path="/resources/v1/custom/echo"))
        results.append(run(tools, "request", path="/resources/modeler/pno/person"))
    blob = json.dumps(results) + caplog.text
    secrets = [PASSWORD, fake.csrf, "fakeServiceTicket", "fakeLoginTicket", "fakeGrantingTicket"]
    for secret in [*secrets, *fake.sessions]:
        assert secret not in blob, secret


# --------------------------------------------------------------------- search


def test_search_pages_with_a_cursor():
    tools, fake = make_tools()
    first = run(tools, "search", query="prd-EXAMPLE", limit=4)
    assert first["data"]["count"] == 4 and first["data"]["has_more"]
    assert first["data"]["next_cursor"] == "4"
    second = run(tools, "search", query="prd-EXAMPLE", limit=4, cursor="4")
    assert second["data"]["count"] == 2 and second["data"]["next_cursor"] is None
    ids = [i["id"] for i in first["data"]["items"] + second["data"]["items"]]
    assert len(set(ids)) == 6
    assert fake.calls("/search")[-1]["query"]["$skip"] == ["4"]
    released = run(tools, "search", state="RELEASED")
    assert {i["id"] for i in released["data"]["items"]} == {SUB, BOLT_OLD}
    mixed = run(tools, "search", query="Bolt", state="RELEASED")
    assert any("state filter was applied" in w for w in mixed["warnings"])


def test_search_argument_errors_are_typed_and_send_nothing():
    tools, fake = make_tools()
    for arguments in (
        {"query": "x", "limit": 0},
        {"query": "x", "limit": 5000},
        {"query": "x", "cursor": "abc"},
        {"query": "x", "cursor": "-1"},
        {"query": "ds6w:modified:[A TO B]"},
        {"query": "x", "source": "elsewhere"},
        {"query": "x", "source": "federated", "state": "RELEASED"},
        {"query": "x", "source": "federated", "limit": 500},
        {},
    ):
        with pytest.raises(InvalidArgument):
            tools.execute("catia_platform_search", arguments)
    assert fake.calls("/search") == [] and fake.calls("/federated") == []


def test_federated_search_source():
    tools, _fake = make_tools()
    result = run(tools, "search", query=f"physicalid:{BOLT}", source="federated")
    assert result["data"]["count"] == 1 and result["data"]["match_count"] == 1
    assert any("lifecycle facets only" in w for w in result["warnings"])


# ------------------------------------------------------------------- get item


def test_get_item_by_id_reads_live_attributes_and_measures():
    tools, _fake = make_tools()
    result = run(tools, "get_item", id=BOLT, include_measures=True)
    data = result["data"]
    assert data["item"]["ein"] == "0007654" and data["live"]["owner"] == USER
    assert data["attributes"]["Base_Unit"] == "EA"
    assert data["mass_kg"] == 0.008 and data["measures"]["volume"]["unit"] == "METER3"
    assert any("assumed-SI" in w for w in result["warnings"])
    assert result["effects"]["modified"] is False
    assembly = run(tools, "get_item", id=ROOT, include_measures=True, include_attributes=False)
    assert assembly["data"]["measures"] is None and "attributes" not in assembly["data"]
    assert any("not a zero" in w for w in assembly["warnings"])


def test_get_item_by_ein_picks_the_newest_revision_and_lists_the_others():
    tools, _fake = make_tools()
    result = run(tools, "get_item", ein="7654")
    assert result["data"]["id"] == BOLT
    assert [o["id"] for o in result["data"]["other_matches"]] == [BOLT_OLD]
    assert any("2 objects match" in w and "revision" in w for w in result["warnings"])
    assert any("same title" in w for w in result["warnings"])
    exact = run(tools, "get_item", ein="0007654", revision="A")
    assert exact["data"]["id"] == BOLT_OLD and exact["warnings"] == []
    by_name = run(tools, "get_item", name="prd-EXAMPLE-00000002")
    assert by_name["data"]["id"] == SUB


def test_get_item_serves_object_types_dseng_does_not_own():
    tools, _fake = make_tools()
    result = run(tools, "get_item", id=HARNESS)
    assert result["data"]["item"] is None and result["data"]["type"] == "ElectricalGeometry"
    assert result["data"]["live"]["ein"] == "0003333"


def test_get_item_not_found_and_bad_target():
    tools, _fake = make_tools()
    with pytest.raises(ObjectNotFound, match="cannot read|readable"):
        tools.execute("catia_platform_get_item", {"id": pid(9999)})
    with pytest.raises(ObjectNotFound, match="mistyped"):
        tools.execute("catia_platform_get_item", {"ein": "9999999"})
    for arguments in ({}, {"id": ROOT, "name": "x"}, {"id": ROOT, "revision": "A"}, {"id": "a/b"}):
        with pytest.raises(InvalidArgument):
            tools.execute("catia_platform_get_item", arguments)


# --------------------------------------------------------------------- expand


def test_expand_defaults_to_direct_children_and_reports_filtered_types():
    tools, _fake = make_tools()
    result = run(tools, "expand", id=ROOT)
    data = result["data"]
    assert data["path_count"] == 6 and data["truncated"] is False and data["returned"] == 6
    assert data["filtered_out_types"] == {"Requirement": 1}
    assert data["type_histogram"]["ElectricalGeometry"] == 1
    assert data["objects"][SUB] == {
        "name": "prd-EXAMPLE-00000002",
        "title": "Sub Assembly",
        "type": "VPMReference",
        "revision": "A",
        "state": "RELEASED",
    }
    assert any("allowlist dropped" in w for w in result["warnings"])
    wide = run(tools, "expand", id=ROOT, depth=-1, include_types=[])
    assert wide["data"]["path_count"] == 14 and wide["data"]["filtered_out_types"] is None
    leaf = run(tools, "expand", id=BOLT)
    assert leaf["data"]["path_count"] == 0 and any("leaf" in w for w in leaf["warnings"])


def test_expand_pages_from_one_cached_structure():
    tools, fake = make_tools()
    first = run(tools, "expand", id=ROOT, depth=-1, limit=5, check_filtered="none")
    calls = len(fake.calls("/expand"))
    assert first["data"]["returned"] == 5 and first["data"]["next_cursor"] == "5"
    assert set(first["data"]["objects"]) <= {ROOT, SUB, BOLT, BRACKET, HARNESS}
    rest = run(tools, "expand", id=ROOT, depth=-1, limit=50, cursor="5", check_filtered="none")
    assert rest["data"]["returned"] == 7 and rest["data"]["next_cursor"] is None
    assert len(fake.calls("/expand")) == calls  # paged from the cache
    run(tools, "expand", id=ROOT, depth=-1, limit=5, check_filtered="none", refresh=True)
    assert len(fake.calls("/expand")) == calls + 1


def test_truncated_expand_is_never_reported_as_complete():
    tools, fake = make_tools()
    fake.expand_cap = 5
    result = run(tools, "expand", id=ROOT, depth=-1, check_filtered="none")
    assert result["data"]["truncated"] is True and "TRUNCATED" in result["message"]
    assert any("TRUNCATED" in w for w in result["warnings"])
    bom = run(tools, "bom", id=ROOT, refresh=True)
    assert bom["data"]["truncated"] is True and "TRUNCATED" in bom["message"]


def test_expand_engine_and_configuration_argument_rules():
    tools, _fake = make_tools()
    spec = {"model_id": MODEL, "version": "F3"}
    for arguments in (
        {"id": ROOT, "depth": 0},
        {"id": ROOT, "engine": "magic"},
        {"id": ROOT, "engine": "public", "configuration": spec},
        {"id": ROOT, "engine": "internal", "check_filtered": "full"},
        {"id": ROOT, "configuration": {"model_id": MODEL}},
        {"id": ROOT, "configuration": {**spec, "extra": 1}},
        {"id": ROOT, "include_types": "VPMReference"},
        {"id": ROOT, "limit": 99999},
    ):
        with pytest.raises(InvalidArgument):
            tools.execute("catia_platform_expand", arguments)
    with pytest.raises(AmbiguousTarget):
        tools.execute(
            "catia_platform_expand", {"id": ROOT, "configuration": {**spec, "version": "Proto"}}
        )


def test_internal_engine_applies_depth_and_types_client_side():
    tools, _fake = make_tools()
    result = run(tools, "expand", id=ROOT, engine="internal", depth=1)
    assert result["data"]["path_count"] == 7 and result["data"]["expand"]["engine"] == "internal"
    assert any("prefer engine=public" in w for w in result["warnings"])
    typed = run(
        tools, "expand", id=ROOT, engine="internal", depth=-1, include_types=["VPMReference"]
    )
    assert typed["data"]["filtered_out_types"] == {"ElectricalGeometry": 1, "Requirement": 1}
    assert typed["data"]["path_count"] == 11  # the Requirement's subtree went with it


# ------------------------------------------------------------------------ bom


def test_bom_rows_are_enriched_and_paged():
    tools, fake = make_tools()
    result = run(tools, "bom", id=ROOT, limit=4)
    data = result["data"]
    assert data["row_count"] == 6 and data["returned"] == 4 and data["next_cursor"] == "4"
    table = [(r["level"], r["ein"], r["quantity"], r["total_quantity"]) for r in data["rows"]]
    assert table == [
        (0, "0001000", 1, 1),
        (1, "0001234", 2, 2),
        (2, "0007654", 2, 4),
        (2, "0002222", 1, 2),
    ]
    assert data["enrichment"]["read_live"] == 4  # only the page was enriched
    assert data["enrichment"]["unresolved_count"] == 0 and data["csv"] is None
    assert "attributes" not in data["rows"][0]
    rest = run(tools, "bom", id=ROOT, limit=4, cursor="4", enrich="attributes")
    assert [r["ein"] for r in rest["data"]["rows"]] == ["0007654", "0003333"]
    assert rest["data"]["rows"][1]["attributes"]["Material_Group"] == "Mechanical"
    assert any("cached" in w for w in rest["warnings"])  # the bolt came from the cache
    plain = run(tools, "bom", id=ROOT, enrich="none")
    assert plain["data"]["rows"][1]["ein"] is None and len(fake.calls("/expand")) == 2


def test_bom_flat_form_and_measures():
    tools, _fake = make_tools()
    result = run(tools, "bom", id=ROOT, form="flat", include_measures=True)
    rows = {r["ein"]: r for r in result["data"]["rows"]}
    assert rows["0007654"]["quantity"] == 7 and rows["0007654"]["mass_kg"] == 0.008
    assert rows["0002222"]["measures"]["mass"]["unit_source"] == "response"
    assert "mass_kg" not in rows["0001234"]
    assert result["data"]["enrichment"]["with_measures_count"] == 2
    assert any("unknown, not zero" in w for w in result["warnings"])


def test_bom_cache_ttl_zero_reads_live_and_refresh_bypasses_the_cache():
    tools, fake = make_tools()
    run(tools, "bom", id=ROOT)
    fake.items[SUB]["state"] = "OBSOLETE"
    cached = run(tools, "bom", id=ROOT)
    assert cached["data"]["rows"][1]["state"] == "RELEASED"
    assert cached["data"]["enrichment"]["cache_hits"] == 5
    live = run(tools, "bom", id=ROOT, cache_ttl_hours=0)
    assert live["data"]["rows"][1]["state"] == "OBSOLETE"
    assert live["data"]["enrichment"]["cache_hits"] == 0
    assert run(tools, "bom", id=ROOT, refresh=True)["data"]["enrichment"]["cache_hits"] == 0


def test_bom_reports_objects_it_could_not_enrich():
    tools, fake = make_tools()
    fake.collab_limit = 0  # the attribute reader answers nothing
    fake.items[BRACKET]["dseng"] = False
    result = run(tools, "bom", id=ROOT)
    assert result["data"]["enrichment"]["unresolved_count"] == 2  # bracket and harness
    assert any("could not be enriched" in w for w in result["warnings"])
    blank = [r for r in result["data"]["rows"] if r["reference_id"] in (BRACKET, HARNESS)]
    assert all(r["ein"] is None for r in blank)


def test_bom_counts_a_part_number_the_attribute_reader_never_confirmed():
    # Bulkfetch answers the bracket without a part number and the attribute
    # reader then says nothing about it: that is unresolved, not "no number".
    tools, fake = make_tools()
    fake.attributes_dropped.add(BRACKET)
    result = run(tools, "bom", id=ROOT)
    enrichment = result["data"]["enrichment"]
    assert BRACKET in enrichment["unresolved_ids"]
    assert any("could not be enriched" in w for w in result["warnings"])
    row = next(r for r in result["data"]["rows"] if r["reference_id"] == BRACKET)
    assert row["ein"] is None and row["title"] == "Bracket"
    fake.attributes_dropped.clear()
    again = run(tools, "bom", id=ROOT)
    row = next(r for r in again["data"]["rows"] if r["reference_id"] == BRACKET)
    assert row["ein"] == "0002222" and again["data"]["enrichment"]["unresolved_count"] == 0


def test_bom_csv_export_holds_every_row(tmp_path):
    tools, _fake = make_tools()
    target = tmp_path / "bom.csv"
    result = run(tools, "bom", id=ROOT, limit=2, csv_path=str(target), enrich="attributes")
    assert result["data"]["returned"] == 2 and result["data"]["csv"]["rows"] == 6
    assert str(target) in result["message"]
    with open(target, newline="", encoding="utf-8-sig") as handle:
        table = list(csv.DictReader(handle))
    assert [row["ein"] for row in table] == [
        "0001000",
        "0001234",
        "0007654",
        "0002222",
        "0007654",
        "0003333",
    ]
    assert table[2]["level"] == "2" and table[2]["Material_Group"] == "Mechanical"
    with pytest.raises(InvalidArgument, match="already exists"):
        tools.execute("catia_platform_bom", {"id": ROOT, "csv_path": str(target)})
    run(tools, "bom", id=ROOT, csv_path=str(target), overwrite=True)
    for arguments in (
        {"id": ROOT, "csv_path": "relative.csv"},
        {"id": ROOT, "overwrite": True},
        {"id": ROOT, "form": "tree"},
        {"id": ROOT, "enrich": "all"},
        {"id": ROOT, "cache_ttl_hours": -1},
    ):
        with pytest.raises(InvalidArgument):
            tools.execute("catia_platform_bom", arguments)


def test_configuration_filtered_bom():
    tools, fake = make_tools()
    result = run(
        tools,
        "bom",
        id=ROOT,
        configuration={"model_id": MODEL, "version": "Fork Three"},
        include_types=["VPMReference", "ElectricalGeometry"],
    )
    data = result["data"]
    titles = [r["title"] for r in data["rows"]]
    assert titles == ["Top Assembly", "Sub Assembly", "Bolt M6", "Bolt M6"]  # harness, bracket out
    assert data["configuration"]["version"]["code"] == "F3"
    assert data["configuration"]["model_name"] == "MV-EXAMPLE-00000001"
    assert "token" not in data["configuration"]
    assert data["expand"]["engine"] == "internal" and data["expand"]["path_budget"] == 200000
    assert data["expand"]["configuration_filtered"] is True
    assert any("81%" in w for w in result["warnings"])  # honest accuracy statement
    assert data["rows"][1]["state"] == "RELEASED"  # revision/state come from enrichment
    assert len(fake.calls("createVolatileFilter")) == 1
    with pytest.raises(ObjectNotFound):
        tools.execute(
            "catia_platform_bom",
            {"id": ROOT, "configuration": {"model_id": MODEL, "version": "ZZ"}},
        )


# ------------------------------------------------------------ representations


def test_list_representations():
    tools, _fake = make_tools()
    result = run(tools, "list_representations", id=ROOT)
    assert result["data"]["counts_by_kind"] == {"3dshape": 1, "drawing": 1}
    assert result["warnings"] == []
    drawings = run(tools, "list_representations", id=ROOT, kind="drawing")
    assert [r["referenced_object"]["id"] for r in drawings["data"]["representations"]] == [
        REP_DRAWING
    ]
    none = run(tools, "list_representations", name="prd-EXAMPLE-00000002")
    assert none["data"]["count"] == 0 and any("common" in w for w in none["warnings"])
    with pytest.raises(InvalidArgument):
        tools.execute("catia_platform_list_representations", {"id": ROOT, "kind": "pdf"})


# ------------------------------------------------------------ derived outputs


def test_derived_rules_and_locate_are_reads_allowed_in_readonly_mode():
    tools, fake = make_tools()
    rules = run(tools, "derived_outputs", action="rules", trigger="ondemand")
    assert [r["rule_id"] for r in rules["data"]["rules"]] == ["RULE-PDF-ONDEMAND"]
    assert rules["data"]["total"] == 2
    located = run(tools, "derived_outputs", action="locate", id=ROOT)
    assert located["data"]["file_count"] == 0 and located["data"]["batch_had_3dshape"]
    assert any("run locate again later" in w for w in located["warnings"])
    # all representations of the item travel in one call
    assert len(fake.calls("/Locate")[0]["body"]["referencedObject"]) == 2
    nothing = run(tools, "derived_outputs", action="locate", id=SUB)
    assert nothing["data"]["outputs"] == [] and fake.calls("/Locate")[1:] == []
    with pytest.raises(PlatformHTTPError, match="without a 3D shape"):
        tools.execute("catia_platform_derived_outputs", {"action": "locate", "id": BOLT})


def test_derived_actions_reject_arguments_they_do_not_use():
    tools, _fake = make_tools()
    for arguments in (
        {"action": "rules", "id": ROOT},
        {"action": "locate", "id": ROOT, "confirm": True},
        {"action": "nope"},
        {},
    ):
        with pytest.raises(InvalidArgument):
            tools.execute("catia_platform_derived_outputs", arguments)


SUBMIT = {"action": "submit", "id": ROOT, "source_type": "Drawing", "target_format": "PDF"}


def test_submit_and_download_are_refused_in_readonly_mode(tmp_path):
    tools, fake = make_tools()  # readonly is the default
    with pytest.raises(PlatformReadOnly, match="CATIA_MCP_3DX_READONLY") as caught:
        tools.execute("catia_platform_derived_outputs", {**SUBMIT, "confirm": True})
    assert caught.value.code == "PLATFORM_READONLY" and caught.value.modified is False
    with pytest.raises(PlatformReadOnly):
        tools.execute(
            "catia_platform_derived_outputs",
            {
                "action": "download",
                "output_id": "A",
                "file_id": "B",
                "dest_path": str(tmp_path / "f"),
            },
        )
    assert fake.jobs == [] and fake.requests == []  # refused before any network call


def test_submit_needs_confirm_and_previews_without_it():
    tools, fake = make_tools(readonly=False)
    preview = run(tools, "derived_outputs", **SUBMIT)
    assert preview["ok"] is False and preview["code"] == "CONFIRMATION_REQUIRED"
    assert preview["effects"]["modified"] is False and fake.jobs == []
    plan = preview["data"]["would_submit"]
    assert plan["rule"]["rule_id"] == "RULE-PDF-ONDEMAND"
    assert plan["representation"]["referenced_object"]["id"] == REP_DRAWING
    assert plan["item_owner"] == USER and plan["item_state"] == "IN_WORK"
    assert "confirm=true" in preview["recovery"]["next_actions"][-1]

    done = run(tools, "derived_outputs", **SUBMIT, confirm=True)
    assert done["ok"] and done["effects"]["modified"] is True
    assert done["data"]["jobs"][0]["status"] == "Created"
    assert fake.jobs[0]["ruleID"] == "RULE-PDF-ONDEMAND"
    assert fake.jobs[0]["referencedObject"]["id"] == REP_DRAWING
    assert any("no job status API" in w for w in done["warnings"])


def test_submit_respects_owner_and_maturity_like_the_com_write_guard():
    tools, fake = make_tools(readonly=False)
    fake.reps[SUB] = [fake._rep(pid(410), pid(310), "dsdrw:Drawing", "dsdrw/dsdrw:Drawing")]
    arguments = {**SUBMIT, "id": SUB, "confirm": True}
    with pytest.raises(guard.WriteProtected, match="RELEASED") as caught:
        tools.execute("catia_platform_derived_outputs", arguments)
    assert caught.value.code == "WRITE_PROTECTED" and fake.jobs == []
    fake.items[SUB]["state"] = "IN_WORK"  # still someone else's
    with pytest.raises(guard.WriteProtected, match="another user"):
        tools.execute("catia_platform_derived_outputs", arguments)
    fake.collab_limit = 0  # owner and state cannot be read: fail closed
    with pytest.raises(guard.WriteProtected, match="could not be read"):
        tools.execute("catia_platform_derived_outputs", arguments)
    assert fake.jobs == []
    done = run(tools, "derived_outputs", **arguments, override_protection=True)
    assert done["ok"] and len(fake.jobs) == 1


@pytest.mark.parametrize(
    "unreadable",
    ["denied", "no_basic", "empty_owner", "empty_state", "blank_state"],
)
def test_submit_fails_closed_when_the_attribute_record_has_no_owner_or_state(unreadable):
    # A record that exists but carries no owner or maturity is not a readable
    # one: SUB is RELEASED and someone else's, and must stay protected.
    tools, fake = make_tools(readonly=False)
    fake.reps[SUB] = [fake._rep(pid(410), pid(310), "dsdrw:Drawing", "dsdrw/dsdrw:Drawing")]
    if unreadable == "denied":
        fake.attributes_denied.add(SUB)
    elif unreadable == "no_basic":
        fake.attributes_without_basic.add(SUB)
    elif unreadable == "empty_owner":
        fake.items[SUB]["owner"] = ""
    elif unreadable == "empty_state":
        fake.items[SUB]["state"] = ""
    else:
        fake.items[SUB]["state"] = "  "
    arguments = {**SUBMIT, "id": SUB}
    with pytest.raises(guard.WriteProtected, match="could not be read") as caught:
        tools.execute("catia_platform_derived_outputs", {**arguments, "confirm": True})
    assert caught.value.code == "WRITE_PROTECTED" and fake.jobs == []
    with pytest.raises(guard.WriteProtected, match="could not be read"):  # the preview too
        tools.execute("catia_platform_derived_outputs", arguments)
    preview = run(tools, "derived_outputs", **arguments, override_protection=True)
    assert preview["code"] == "CONFIRMATION_REQUIRED" and fake.jobs == []
    assert preview["data"]["would_submit"]["protection_checked"] is False
    done = run(tools, "derived_outputs", **arguments, confirm=True, override_protection=True)
    assert done["ok"] and len(fake.jobs) == 1


def test_submit_reports_a_readable_item_as_checked():
    tools, _fake = make_tools(readonly=False)
    preview = run(tools, "derived_outputs", **SUBMIT)
    assert preview["data"]["would_submit"]["protection_checked"] is True


def test_submit_rule_and_representation_selection_failures():
    tools, fake = make_tools(readonly=False)
    cases = [
        (
            {**SUBMIT, "source_type": "Part", "target_format": "STEP"},
            ObjectNotFound,
        ),  # promote only
        ({"action": "submit", "id": ROOT}, InvalidArgument),
        ({"action": "submit", "id": ROOT, "rule_id": "NOPE"}, ObjectNotFound),
        ({**SUBMIT, "id": HARNESS}, PlatformHTTPError),  # not an engineering item
        ({**SUBMIT, "representation_id": pid(777)}, ObjectNotFound),
    ]
    for arguments, error in cases:
        with pytest.raises(error):
            tools.execute("catia_platform_derived_outputs", {**arguments, "confirm": True})
    fake.reps[ROOT].append(fake._rep(pid(411), pid(311), "dsdrw:Drawing", "dsdrw/dsdrw:Drawing"))
    with pytest.raises(AmbiguousTarget, match="representation_id"):
        tools.execute("catia_platform_derived_outputs", {**SUBMIT, "confirm": True})
    chosen = run(tools, "derived_outputs", **SUBMIT, representation_id=pid(311), confirm=True)
    assert chosen["data"]["representation"]["referenced_object"]["id"] == pid(311)
    fake.rules.append({**fake.rules[0], "ruleId": "RULE-PDF-2"})
    with pytest.raises(AmbiguousTarget, match="rule_id"):
        tools.execute(
            "catia_platform_derived_outputs",
            {**SUBMIT, "representation_id": pid(311), "confirm": True},
        )
    assert len(fake.jobs) == 1


def test_download_writes_the_file_when_writes_are_enabled(tmp_path):
    tools, _fake = make_tools(readonly=False)
    target = tmp_path / "drawing.pdf"
    arguments = {"action": "download", "output_id": REP_DRAWING, "file_id": "F1"}
    result = run(tools, "derived_outputs", **arguments, dest_path=str(target))
    assert target.read_bytes() == PDF_BYTES and result["data"]["detected_format"] == "pdf"
    assert result["effects"]["modified"] is False
    assert any("not been validated" in w for w in result["warnings"])
    with pytest.raises(InvalidArgument, match="already exists"):
        tools.execute("catia_platform_derived_outputs", {**arguments, "dest_path": str(target)})
    for bad in ({**arguments}, {**arguments, "dest_path": "rel.pdf"}):
        with pytest.raises(InvalidArgument):
            tools.execute("catia_platform_derived_outputs", bad)


# ------------------------------------------------------------- configurations


def test_configuration_actions():
    tools, _fake = make_tools()
    context = run(tools, "configurations", action="context", id=ROOT)
    assert context["data"]["enabled_criteria"] == "ModelVersion"
    assert context["data"]["configuration_contexts"][0]["id"] == MODEL
    versions = run(tools, "configurations", action="versions", model_id=MODEL, version="F2")
    assert (
        versions["data"]["count"] == 7 and versions["data"]["resolved"]["ref"] == "Fork One-Two-F2"
    )
    listed = run(tools, "configurations", action="instances", id=ROOT, limit=3)
    assert listed["data"]["count"] == 7 and listed["data"]["next_cursor"] == "3"
    effectivity = run(
        tools,
        "configurations",
        action="instance_effectivity",
        id=ROOT,
        instance_id=pid(1006),
        model_id=MODEL,
        version="F4",
    )
    assert effectivity["data"]["effective"] is False and not effectivity["data"]["unrestricted"]
    free = run(
        tools, "configurations", action="instance_effectivity", id=ROOT, instance_id=pid(1003)
    )
    assert free["data"]["unrestricted"] is True and "effective" not in free["data"]
    evaluated = run(
        tools,
        "configurations",
        action="evaluate",
        model_id=MODEL,
        expression="M: Model Version Fork One-F1< { Fork Three-F3 }",
        version="F2",
    )
    assert evaluated["data"]["effective_versions"] == ["Fork One-F1", "Fork One-Two-F2"]
    assert evaluated["data"]["effective"] is True


def test_configuration_action_errors():
    tools, _fake = make_tools()
    cases = [
        ({"action": "versions"}, InvalidArgument),
        ({"action": "versions", "model_id": MODEL, "id": ROOT}, InvalidArgument),
        ({"action": "instance_effectivity", "id": ROOT}, InvalidArgument),
        ({"action": "instance_effectivity", "id": ROOT, "instance_id": pid(4242)}, ObjectNotFound),
        (
            {
                "action": "instance_effectivity",
                "id": ROOT,
                "instance_id": pid(1006),
                "version": "F2",
            },
            InvalidArgument,
        ),
        ({"action": "evaluate", "model_id": MODEL}, InvalidArgument),
        ({"action": "evaluate", "model_id": MODEL, "expression": "garbage here"}, InvalidArgument),
        ({"action": "other"}, InvalidArgument),
    ]
    for arguments, error in cases:
        with pytest.raises(error):
            tools.execute("catia_platform_configurations", arguments)


# -------------------------------------------------------------------- request


def test_request_get_goes_only_to_the_space_host_under_resources():
    tools, fake = make_tools()
    result = run(tools, "request", path="/resources/v1/custom/echo", params={"a": "b", "c": [1, 2]})
    assert result["data"]["host"] == SPACE_HOST and result["data"]["status"] == 200
    assert result["data"]["body"]["echo"]["query"]["c"] == ["1", "2"]
    assert result["effects"]["modified"] is False
    call = fake.calls("/custom/echo")[0]
    assert call["host"] == SPACE_HOST and call["headers"]["securitycontext"] == CONTEXT
    with pytest.raises(PlatformHTTPError, match="HTTP 405"):  # sent with the ctx:: spelling
        tools.execute(
            "catia_platform_request",
            {"path": "/resources/v1/dslc/versiongraph", "family": "internal"},
        )
    assert fake.requests[-1]["headers"]["securitycontext"] == f"ctx::{CONTEXT}"
    assert {r["host"] for r in fake.requests} <= {
        SPACE_HOST,
        "example-tenant-eu1.iam.3dexperience.example",
    }


@pytest.mark.parametrize(
    "path",
    [
        "https://evil.example/resources/v1/x",
        "//evil.example/resources/v1/x",
        "/resources/../cvservlet/x",
        "/resources//evil.example/x",
        "/resources/v1/x?tenant=other",
        "/resources/v1/x#frag",
        "/resources/v1/x@evil.example",
        "/resources/v1/%2e%2e/x",
        "/resources/v1/a b",
        "/resources\\v1",
        "/cvservlet/fetch/v2",
        "/enovia/resources/v1/x",
        "resources/v1/x",
        "/resources/v1/application/CSRF",
        "/resources/v1/application/csrf/",
        "/resources/v1/application/./CSRF",
        "/resources/./v1/application/CSRF",
        "/resources/v1/application/CSRF/.",
        "/resources/v1/application/CSRF;a=1",
        "/resources/v1/./x",
        "/resources/v1/x/.",
        "/resources/v1/x;jsessionid=1",
        "/resources/v1/x//",
        "/resources/v1/a|b",
        "",
    ],
)
def test_request_refuses_other_hosts_and_paths_outside_resources(path):
    tools, fake = make_tools()
    with pytest.raises(InvalidArgument):
        tools.execute("catia_platform_request", {"path": path})
    assert fake.requests == []


def test_request_accepts_ordinary_segments_and_one_trailing_slash():
    tools, fake = make_tools()
    with pytest.raises(PlatformHTTPError, match="HTTP 404"):  # sent, not refused
        tools.execute("catia_platform_request", {"path": "/resources/v1/custom/echo/"})
    assert fake.calls("/custom/echo/")
    with pytest.raises(PlatformHTTPError, match="HTTP 404"):  # sent, not refused
        tools.execute(
            "catia_platform_request",
            {"path": "/resources/v1/modeler/dseng/dseng:EngItem/ABC-1.2_x~y/$mask"},
        )
    assert fake.calls("dseng:EngItem")


@pytest.mark.parametrize(
    "payload",
    [
        {"csrf": {"name": "ENO_CSRF_TOKEN", "value": "some-new-token"}},
        {"wrapped": [{"name": "ENO_CSRF_TOKEN", "value": "some-new-token"}]},
        {"ENO_CSRF_TOKEN": "some-new-token"},
        {"data": {"SecurityToken": "some-new-token"}},
        {"csrf": "some-new-token", "note": "issued some-new-token just now"},
        {"csrf": {"value": "abc"}},  # too short for the redactor's value list
    ],
)
def test_request_never_returns_a_csrf_token_value(payload):
    tools, fake = make_tools()
    fake.queue("/custom/echo", fake._json(payload))
    result = run(tools, "request", path="/resources/v1/custom/echo")
    text = json.dumps(result)
    assert "some-new-token" not in text and '"abc"' not in text
    assert "[redacted]" in text


def test_request_masks_a_csrf_token_in_a_truncated_or_unparsed_body():
    tools, fake = make_tools()
    body = {"csrf": {"name": "ENO_CSRF_TOKEN", "value": "some-new-token"}, "pad": "x" * 600}
    fake.queue("/custom/echo", fake._json(body))
    cut = run(tools, "request", path="/resources/v1/custom/echo", max_chars=200)
    assert cut["data"]["truncated"] and "some-new-token" not in json.dumps(cut)
    spaced = json.dumps({"value": "some-new-token", "name": "ENO_CSRF_TOKEN"}, indent=2)
    fake.queue("/custom/echo", httpx.Response(200, content=(spaced + " trailing").encode()))
    odd = run(tools, "request", path="/resources/v1/custom/echo")
    assert "body_text" in odd["data"] and odd["warnings"]
    assert "some-new-token" not in json.dumps(odd)


def test_request_keeps_business_values_that_only_look_like_a_token_field():
    tools, fake = make_tools()
    fake.queue("/custom/echo", fake._json({"items": [{"name": "Colour", "value": "blue-ish"}]}))
    result = run(tools, "request", path="/resources/v1/custom/echo")
    assert result["data"]["body"]["items"][0]["value"] == "blue-ish"


def test_request_non_get_needs_readonly_off_and_confirm():
    tools, fake = make_tools()
    body = {"path": "/resources/v1/custom/echo", "method": "POST", "body": {"x": 1}}
    with pytest.raises(PlatformReadOnly):
        tools.execute("catia_platform_request", {**body, "confirm": True})
    assert fake.requests == []

    tools, fake = make_tools(readonly=False)
    refused = run(tools, "request", **body)
    assert refused["ok"] is False and refused["code"] == "CONFIRMATION_REQUIRED"
    assert refused["data"]["sent"] is False and fake.calls("/custom/echo") == []
    sent = run(tools, "request", **body, confirm=True)
    assert sent["ok"] and sent["data"]["body"]["echo"]["body"] == {"x": 1}
    assert sent["effects"]["modified"] is True
    for arguments in (
        {"path": "/resources/v1/custom/echo", "body": {}},
        {"path": "/resources/v1/custom/echo", "confirm": True},
        {"path": "/resources/v1/custom/echo", "method": "TRACE"},
        {"path": "/resources/v1/custom/echo", "family": "cvservlet"},
        {"path": "/resources/v1/custom/echo", "params": {"a": {"b": 1}}},
        {"path": "/resources/v1/custom/echo", "params": "a=b"},
        {"path": "/resources/v1/custom/echo", "max_chars": 5},
    ):
        with pytest.raises(InvalidArgument):
            tools.execute("catia_platform_request", arguments)


def test_request_caps_large_responses_and_surfaces_http_errors():
    tools, fake = make_tools()
    big = run(tools, "request", path="/resources/v1/custom/big", max_chars=300)
    assert big["data"]["truncated"] is True and big["data"]["total_chars"] > 5000
    assert len(big["data"]["body_text"]) == 300 and "body" not in big["data"]
    assert any("only the first 300" in w for w in big["warnings"])
    whole = run(tools, "request", path="/resources/v1/custom/big")
    assert whole["data"]["truncated"] is False and len(whole["data"]["body"]["blob"]) == 5000
    with pytest.raises(PlatformHTTPError, match="HTTP 404") as caught:
        tools.execute("catia_platform_request", {"path": "/resources/v1/no/such"})
    assert isinstance(caught.value, CATIAToolError)
    fake.queue("/custom/echo", httpx.Response(200, content=b"plain text"))
    odd = run(tools, "request", path="/resources/v1/custom/echo")
    assert odd["data"]["body_text"] == "plain text" and odd["warnings"]
