"""The live-validation scripts (scripts/*.py), tested offline.

The scripts are meant for the Windows laptop with CATIA. What can be proven
here is their own machinery: report scrubbing, schema-driven arguments, the
position-base reasoning of the drawing-text probe, and that each script runs
end to end against the fake session (--mock). None of this is evidence about
live CATIA.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

from catia_mcp import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


def load(name: str) -> ModuleType:
    """Import scripts/<name>.py (scripts/ is not a package)."""
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def smoke() -> ModuleType:
    return load("live_smoke_test")


@pytest.fixture(scope="module")
def probe() -> ModuleType:
    return load("probe_drawing_text")


@pytest.fixture(scope="module")
def bench() -> ModuleType:
    load("live_smoke_test")
    return load("bench_latency")


@pytest.fixture(autouse=True)
def _fresh_mock_session():
    mock.reset()
    yield
    mock.reset()


# ── report scrubbing ──


def _row(tool: str, output: object, args: dict | None = None) -> dict:
    text = output if isinstance(output, str) else json.dumps(output)
    return {"tool": tool, "args": args or {}, "ok": True, "status": "PASS", "note": "", "output": text}


def test_scrub_replaces_values_of_identifying_keys_everywhere(smoke):
    status = {
        "ok": True,
        "data": {
            "caption": "3DEXPERIENCE R2024x - jane.doe",
            "active": {"title": "BRACKET LEFT A.1", "name": "BRACKET LEFT", "kind": "part"},
            "write_target": {
                "id": "prd-R1132100123456-00012345",
                "title": "BRACKET LEFT",
                "owner": "jane.doe",
                "state": "IN_WORK",
                "user": "jane.doe",
            },
        },
    }
    prose = "Pad 'Pad.1' created in 'BRACKET LEFT' (owner jane.doe), volume 240000.0 mm3."
    report = {
        "platform": "CATIA 3DEXPERIENCE",
        "results": [_row("catia_status", status), _row("catia_pad", prose)],
    }
    cleaned = smoke.scrub_report(report, keep=("MCP_Smoke_",))
    text = json.dumps(cleaned)
    for secret in ("jane.doe", "BRACKET LEFT", "R1132100123456", "00012345"):
        assert secret not in text, secret
    assert "Pad.1" in text and "240000.0" in text and "IN_WORK" in text
    assert cleaned["scrubbed"]["enabled"] is True and cleaned["scrubbed"]["values_replaced"] >= 3
    scrubbed_status = json.loads(cleaned["results"][0]["output"])["data"]
    assert scrubbed_status["write_target"]["owner"] == scrubbed_status["write_target"]["user"], (
        "the same value keeps the same placeholder"
    )
    assert scrubbed_status["active"]["kind"] == "part"
    assert report["results"][0]["output"] != cleaned["results"][0]["output"], "the input is not mutated"
    assert "jane.doe" in report["results"][0]["output"]


def test_scrub_keeps_the_runs_own_object_names_and_feature_names(smoke):
    info = {
        "title": "MCP_Smoke_20261110_101500",
        "plm_attributes": {"V_Name": "MCP_Smoke_20261110_101500", "PLM_ExternalID": "prd-12345678-00000042"},
        "bodies": [{"name": "PartBody", "features": ["Pad.1", "Pocket.1"]}],
    }
    cleaned = smoke.scrub_report({"results": [_row("catia_get_active_document_info", info)]},
                                 keep=("MCP_Smoke_",))
    out = json.loads(cleaned["results"][0]["output"])
    assert out["title"] == "MCP_Smoke_20261110_101500"
    assert out["bodies"] == [{"name": "PartBody", "features": ["Pad.1", "Pocket.1"]}]
    assert "12345678" not in cleaned["results"][0]["output"]


@pytest.mark.parametrize(
    ("raw", "gone", "kept"),
    [
        ("mail jane.doe@example.com now", "jane.doe@example.com", "<email>"),
        ("see https://example-tenant.example.com/3dspace/x?y=1 ok", "example-tenant", "<url>"),
        ("id 0123456789ABCDEF0123456789ABCDEF.", "0123456789ABCDEF0123456789ABCDEF", "<hex32>"),
        (r"saved C:\\Users\\jane.doe\\Desktop\\a.jpg", "jane.doe", "<user>"),
        ("saved /Users/janedoe/Desktop/a.jpg", "janedoe", "/Users/<user>/Desktop/a.jpg"),
        ("tenant R1132100999999 here", "R1132100999999", "<tenant>"),
        ("tenant AB000012345 here", "AB000012345", "<tenant>"),
        ("Opened prd-AB000012345-00012345 now", "AB000012345", "<plm-id>"),
        ("Opened 3sh-AB000012345-00012345 now", "00012345", "<plm-id>"),
        ("serial 12345678901 end", "12345678901", "<digits>"),
    ],
)
def test_scrub_patterns(smoke, raw, gone, kept):
    cleaned = smoke.Scrubber().text(raw)
    assert gone not in cleaned and kept in cleaned


def test_scrub_leaves_measurements_and_loopback_urls_alone(smoke):
    raw = "volume 238994.7 mm3 at http://127.0.0.1:8765/mcp, 1234567.5 mm2"
    assert smoke.Scrubber().text(raw) == raw


def test_scrub_replaces_this_machines_user_and_home(smoke, monkeypatch, tmp_path):
    monkeypatch.setenv("USERNAME", "jane.doe")
    monkeypatch.setenv("COMPUTERNAME", "WS-EXAMPLE-01")
    monkeypatch.setenv("HOME", str(tmp_path / "homedir"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "homedir"))
    cleaned = smoke.Scrubber().text(f"JANE.DOE on ws-example-01 wrote {tmp_path / 'homedir' / 'x.json'}")
    assert "jane.doe" not in cleaned.lower() and "ws-example-01" not in cleaned.lower()
    assert "homedir" not in cleaned


def test_scrub_learns_from_outputs_longer_than_the_stored_limit(smoke):
    # The key-based pass reads the whole output; the report keeps a cut copy.
    payload = {
        "ok": True,
        "data": {
            "title": "BRACKET LEFT",
            "owner": "jane.doe",
            "plm": {"PLM_ExternalID": "prd-AB000012345-00012345"},
            "features": [f"Pad.{n}" for n in range(1, 900)],
        },
    }
    row = _row("catia_get_model_state", payload)
    assert len(row["output"]) > smoke.OUTPUT_LIMIT
    late = _row("catia_pad", "Pad created in 'BRACKET LEFT' for jane.doe")
    cleaned = smoke.scrub_report({"results": [row, late]}, keep=())
    text = json.dumps(cleaned)
    for secret in ("BRACKET LEFT", "jane.doe", "AB000012345", "00012345"):
        assert secret not in text, secret
    assert len(cleaned["results"][0]["output"]) <= smoke.OUTPUT_LIMIT
    assert cleaned["scrubbed"]["unparsed_outputs"] == 0
    assert len(row["output"]) > smoke.OUTPUT_LIMIT, "the input is not mutated"


def test_scrub_reports_outputs_whose_json_it_could_not_read(smoke):
    broken = '{"ok": true, "data": {"title": "BRACKET LEFT", "owner": "jane.d'
    cleaned = smoke.scrub_report({"results": [_row("catia_status", broken), _row("catia_fit_all", "View fitted")]},
                                 keep=())
    assert cleaned["scrubbed"]["unparsed_outputs"] == 1, "prose is not counted, cut JSON is"
    assert "catia_status" in cleaned["scrubbed"]["note"] or "unparsed" in cleaned["scrubbed"]["note"]


DRAWING_READ = {
    "ok": True,
    "code": "OK",
    "tool": "catia_drawing_read",
    "message": "Read texts of 'SHEET METAL COVER', sheet 'Sheet.1'. Text 'ACME CORP PROPRIETARY AND CONFIDENTIAL' kept.",
    "data": {
        "drawing": {"name": "SHEET METAL COVER", "title": "SHEET METAL COVER", "plm_id": "drw-AB000012345-00000007"},
        "sheet": "Sheet.1",
        "sheets": [{"name": "Sheet.1", "active": True, "paper_size": "A3", "orientation": "landscape"}],
        "texts": [
            {
                "view": "Background View",
                "texts": [
                    {
                        "index": 1,
                        "name": "Text.5",
                        "text": "ACME CORP PROPRIETARY AND CONFIDENTIAL",
                        "frame": "none",
                        "kind": "other",
                        "format": {
                            "runs": [{"start": 1, "length": 9, "text": "ACME CORP", "properties": {}}],
                            "whole_text": {"font_name": "Mock Sans", "font_size": 3.5},
                        },
                    },
                    {"index": 2, "name": "Text.6", "text": "MCP smoke test 2", "frame": "rectangle"},
                ],
            }
        ],
        "tables": [{"view": "Background View", "tables": [{"name": "Table.1", "cells": [["DRAWN", "J SMITH"]]}]}],
        "title_block": {
            "found": True,
            "fields": {"company": "ACME CORP", "drawn_by": "J SMITH", "name": "COVER PLATE"},
            "detail": [{"name": "Text.9", "raw": "DWG NO 7654321"}],
        },
        "revision_table": [{"rev": "B", "description": "WAS 12.5 FOR ACME CORP", "by": "J SMITH"}],
        "notes": {"notes": [{"number": 1, "text": "DEBURR PER ACME CORP SPEC 44"}], "flags": []},
        "bom": [{"item": 1, "part_number": "7654321", "description": "COVER PLATE"}],
        "unknown_future_field": "ACME CORP HEADQUARTERS",
    },
    "warnings": [],
}


def test_scrub_redacts_drawing_text_and_table_cells(smoke):
    report = {"results": [_row("catia_drawing_read", DRAWING_READ)]}
    cleaned = smoke.scrub_report(report, keep=("MCP smoke",))
    text = json.dumps(cleaned)
    for secret in ("ACME", "J SMITH", "PROPRIETARY", "COVER", "7654321", "DEBURR", "WAS 12.5", "HEADQUARTERS"):
        assert secret not in text, secret
    data = json.loads(cleaned["results"][0]["output"])["data"]
    texts = data["texts"][0]["texts"]
    # Structure stays readable: which text, where, how long, how it is framed.
    assert texts[0]["name"] == "Text.5" and texts[0]["frame"] == "none" and texts[0]["index"] == 1
    assert texts[0]["text"] == "<text:38 chars>"
    assert texts[0]["format"]["runs"][0] == {"start": 1, "length": 9, "text": "<text:9 chars>", "properties": {}}
    assert texts[0]["format"]["whole_text"] == {"font_name": "Mock Sans", "font_size": 3.5}
    assert texts[1]["text"] == "MCP smoke test 2", "the run's own text is kept"
    assert data["tables"][0]["tables"][0]["cells"] == [["<text:5 chars>", "<text:7 chars>"]]
    assert data["sheets"][0] == {"name": "Sheet.1", "active": True, "paper_size": "A3", "orientation": "landscape"}
    assert data["title_block"]["found"] is True
    assert set(data["title_block"]["fields"]) == {"company", "drawn_by", "name"}
    assert all(value.startswith("<text:") for value in data["title_block"]["fields"].values())
    assert data["revision_table"][0]["rev"] == "B"
    assert cleaned["scrubbed"]["drawing_strings_redacted"] >= 10


def test_scrub_redacts_quoted_content_in_a_drawing_tools_prose(smoke):
    prose = "Text 'Text.7' in view 'Front view' changed from 'ACME CORP DRAFT' to 'MCP smoke test 2'"
    cleaned = smoke.scrub_report({"results": [_row("catia_drawing_edit_text", prose)]}, keep=("MCP smoke",))
    out = cleaned["results"][0]["output"]
    assert "ACME" not in out
    assert "'Text.7'" in out and "'MCP smoke test 2'" in out


def test_scrub_does_not_redact_values_of_tools_that_are_not_drawing_tools(smoke):
    inertia = {"ok": True, "data": {"value": "238994.7 mm3", "text": "Pad.1", "rows": ["PartBody"]}}
    cleaned = smoke.scrub_report({"results": [_row("catia_get_inertia", inertia)]}, keep=())
    assert json.loads(cleaned["results"][0]["output"]) == inertia


def test_no_scrub_and_scrub_are_both_recorded_in_the_report(smoke, tmp_path):
    for flag, expected in (([], True), (["--no-scrub"], False)):
        report = tmp_path / f"smoke{len(flag)}.json"
        smoke.main(["--mock", "--report", str(report), *flag])
        assert json.loads(report.read_text(encoding="utf-8"))["scrubbed"]["enabled"] is expected


def test_probe_3dx_scrub_masks_titles_ids_and_part_numbers_but_keeps_types():
    probe_3dx = load("probe_3dx")
    assert probe_3dx.mask("prd-12345678-00001234") == "aaa-99999999-99999999"
    assert probe_3dx.mask("Bracket LEFT 7") == "Aaaaaaa AAAA 9"
    assert probe_3dx.mask(42) == 42
    report = {
        "editors": [
            {
                "title": "BRACKET LEFT",
                "kind": "3D Part",
                "root_reference": {
                    "type_name": "VPMReference",
                    "GetCustomType": {"value": "XYZ_Part"},
                    "attributes": {
                        "V_Name": {"value": "BRACKET LEFT"},
                        "PLM_ExternalID": {"value": "prd-12345678-00001234"},
                        "V_PartNumber": {"value": "1234567"},
                        "V_usage": {"value": "3DPart"},
                        "revision": {"error": "KeyError: revision"},
                    },
                },
            }
        ],
        "discovery": {"value": {"part": [{"type": "XYZ_Part", "source": "BRACKET LEFT"}]}},
        "api_search": {"PLMCreate": {"hits": [{"title": "PLMNewService (Object)"}], "source": "chm"}},
    }
    cleaned = probe_3dx.scrub(report)
    text = json.dumps(cleaned)
    for secret in ("BRACKET", "12345678", "1234567"):
        assert secret not in text, secret
    attributes = cleaned["editors"][0]["root_reference"]["attributes"]
    assert attributes["V_PartNumber"] == {"value": "9999999", "masked": True}
    assert attributes["V_usage"] == {"value": "3DPart"}
    assert attributes["revision"] == {"error": "KeyError: revision"}
    assert cleaned["editors"][0]["root_reference"]["GetCustomType"] == {"value": "XYZ_Part"}
    assert cleaned["discovery"]["value"]["part"][0] == {"type": "XYZ_Part", "source": "AAAAAAA AAAA"}
    assert cleaned["api_search"] == report["api_search"], "documentation titles are not user content"
    assert report["editors"][0]["title"] == "BRACKET LEFT", "the input is not mutated"


SECRET = "BRACKET LEFT 1234567"


class _Reference:
    def __init__(self, parent=None):
        self.Parent = parent

    def GetAttributeValue(self, name):
        if name in ("V_Name", "PLM_ExternalID", "V_PartNumber"):
            return SECRET
        if name == "V_usage":
            return "3DPart"
        raise KeyError(name)

    def GetCustomType(self):
        return "XYZ_Part"


class _Editor:
    def __init__(self, active_object, root=None):
        self.ActiveObject = active_object
        self.root = root


class _ProbeConn:
    def __init__(self, kinds, parts=()):
        self.kinds = kinds
        self.parts = dict(parts)

    def classify(self, obj):
        return self.kinds.get(id(obj), "other")

    def part_from_reference(self, reference):
        return self.parts.get(id(reference))


class _ProbePlm:
    def __init__(self, references=None, title_error=None):
        self.references = references or {}
        self.title_error = title_error

    def title_of(self, _obj):
        if self.title_error:
            raise RuntimeError(self.title_error)
        return SECRET

    def root_occurrence_of(self, editor):
        return editor.root

    def root_reference(self, editor):
        return self.references.get(id(editor.root))

    def label_of(self, _reference):
        return SECRET

    def child_occurrences(self, _root):
        return ["child-occurrence"]

    def reference_of(self, _child):
        return _Reference()


def _probed_report(probe_3dx, title_error=None):
    """A report built by the real probe_editor(), not written by hand: one
    3D Part with a root reference, one standalone 3D Shape, one Drawing."""
    part, shape, drawing = object(), _Reference(parent=_Reference()), object()
    root, root_reference = object(), _Reference()
    editors = [_Editor(part, root), _Editor(shape), _Editor(drawing)]
    conn = _ProbeConn(
        {id(part): "part", id(shape): "part", id(drawing): "drawing"},
        parts={id(root_reference): _Reference(parent=_Reference())},
    )
    plm = _ProbePlm({id(root): root_reference}, title_error)
    rows = [probe_3dx.probe_editor(conn, plm, i, editor) for i, editor in enumerate(editors, start=1)]
    assert [row.get("kind") for row in rows] == ["3D Part", "3D Shape (standalone)", "Drawing"]
    return {
        "catia": {"caption": probe_3dx.attempt(lambda: f"3DEXPERIENCE - {SECRET}")},
        "editors": [
            *rows,
            {"index": 4, "error": f"Traceback (most recent call last):\n  ...\nKeyError: '{SECRET}'"},
        ],
        "discovery": {"value": {"part": [{"type": "XYZ_Part", "source": SECRET}]}},
        "api_search": {"PLMCreate": {"hits": [{"title": "PLMNewService (Object)"}], "source": "chm"}},
        "try_create": [{"type": "XYZ_Part", "ok": False, "error": f"com_error: cannot derive from '{SECRET.lower()}'"}],
        "fatal": f"Traceback (most recent call last):\n  ...\nRuntimeError: no editor for {SECRET}",
    }


def test_probe_3dx_scrub_of_a_report_built_by_the_real_probe_leaves_no_title():
    probe_3dx = load("probe_3dx")
    report = _probed_report(probe_3dx)
    assert report["editors"][0]["active_object"]["title"] == {"value": SECRET}, "the shape the probe produces"
    assert json.dumps(report).count(SECRET) > 10
    cleaned = probe_3dx.scrub(json.loads(json.dumps(report, default=str)))
    text = json.dumps(cleaned)
    assert "BRACKET" not in text.upper() and "1234567" not in text
    masked = probe_3dx.mask(SECRET)
    for row in cleaned["editors"][:3]:
        assert row["active_object"]["title"] == {"value": masked}
    assert cleaned["editors"][0]["title"] == masked
    assert cleaned["editors"][0]["components"][0]["title"] == masked
    # What the probe is for is kept.
    assert [row["active_object"]["classified"] for row in cleaned["editors"][:3]] == ["part", "part", "drawing"]
    reference = cleaned["editors"][0]["root_reference"]
    assert reference["GetCustomType"] == {"value": "XYZ_Part"}
    assert reference["attributes"]["V_usage"] == {"value": "3DPart"}
    assert reference["attributes"]["V_Name"] == {"value": masked, "masked": True}
    assert "KeyError" in reference["attributes"]["revision"]["error"]
    assert cleaned["api_search"] == report["api_search"]
    # Error text keeps its wording; only the title inside it is replaced.
    assert cleaned["editors"][3]["error"].endswith(f"KeyError: '{masked}'")
    assert cleaned["fatal"].endswith(f"RuntimeError: no editor for {masked}")
    assert cleaned["try_create"][0]["error"] == f"com_error: cannot derive from '{probe_3dx.mask(SECRET.lower())}'"
    assert cleaned["try_create"][0]["type"] == "XYZ_Part"
    assert cleaned["catia"]["caption"] == {"value": f"3DEXPERIENCE - {masked}"}


def test_probe_3dx_scrub_keeps_a_title_error_readable_without_the_title():
    probe_3dx = load("probe_3dx")
    report = _probed_report(probe_3dx, title_error=f"V_Name of '{SECRET}' is not readable")
    cleaned = probe_3dx.scrub(json.loads(json.dumps(report, default=str)))
    title = cleaned["editors"][2]["active_object"]["title"]
    assert title == {"error": f"RuntimeError: V_Name of '{probe_3dx.mask(SECRET)}' is not readable"}
    assert "BRACKET" not in json.dumps(cleaned).upper()


# ── result helpers ──


def test_payload_of_unwraps_the_result_envelope_and_plain_json(smoke):
    assert smoke.payload_of('{"ok": true, "code": "OK", "data": {"volume_mm3": 5}}') == {"volume_mm3": 5}
    assert smoke.payload_of('{"volume_mm3": 5}') == {"volume_mm3": 5}
    assert smoke.payload_of("[1, 2]") == [1, 2]
    with pytest.raises(ValueError):
        smoke.payload_of("Pad created")


def test_checks_accept_old_and_new_result_shapes(smoke):
    assert "OK" in smoke.check_volume('{"volume_mm3": 240000.0}')
    assert "OK" in smoke.check_volume('{"ok": true, "data": {"bodies": [{"volume_mm3": 240000.0}]}}')
    with pytest.raises(AssertionError, match="unit convention"):
        smoke.check_volume('{"volume_mm3": 0.00024}')
    assert "OK" in smoke.check_distance(50.0)("Distance P1 - P2: 50.0 mm")
    assert "OK" in smoke.check_distance(50.0)('{"ok": true, "data": {"distance_mm": 50.0}}')
    assert smoke.check_faces(2)('[{"n": 1}, {"n": 2}]') == "2 faces"
    assert smoke.check_faces(1)('{"ok": true, "data": {"faces": [{"n": 1}]}}') == "1 faces"
    with pytest.raises(AssertionError):
        smoke.check_batch('{"ok": true, "data": {"steps": [{"ok": true}, {"ok": false, "code": "X"}]}}')
    assert smoke.check_batch('{"ok": true, "data": {"steps": [{"ok": true}]}}') == "1 steps ok"
    assert smoke.text_name_of("Text 'Text.7' added to view 'Front view'") == "Text.7"
    assert smoke.text_name_of('{"ok": true, "data": {"text_name": "Note A"}}') == "Note A"


# ── schema-driven arguments ──


FLAT_ITEMS = {
    "type": "object",
    "properties": {
        "type": {"type": "string", "enum": ["line", "circle", "point"]},
        "x1": {}, "y1": {}, "x2": {}, "y2": {}, "cx": {}, "cy": {}, "radius": {},
    },
    "required": ["type"],
}
VARIANT_ITEMS = {
    "oneOf": [
        {"type": "object", "properties": {"kind": {"const": "circle"}, "center": {}, "radius": {}}},
        {"type": "object", "properties": {"kind": {"const": "line"}, "start": {}, "end": {}}},
    ]
}


def test_sketch_draw_arguments_follow_a_flat_schema(smoke):
    schema = {
        "type": "object",
        "properties": {"plane": {"type": "string"}, "entities": {"type": "array", "items": FLAT_ITEMS}},
        "required": ["entities"],
    }
    args = smoke.build_sketch_draw_args(schema, [("line", (0, 0, 5, 5)), ("circle", (1, 2, 3))], "zx")
    assert args == {
        "plane": "zx",
        "entities": [
            {"type": "line", "x1": 0, "y1": 0, "x2": 5, "y2": 5},
            {"type": "circle", "cx": 1, "cy": 2, "radius": 3},
        ],
    }


def test_sketch_draw_arguments_follow_a_one_of_schema(smoke):
    schema = {"type": "object", "properties": {"shapes": {"type": "array", "items": VARIANT_ITEMS}}}
    args = smoke.build_sketch_draw_args(schema, [("line", (0, 0, 5, 5)), ("circle", (1, 2, 3))])
    assert args == {
        "shapes": [
            {"kind": "line", "start": [0, 0], "end": [5, 5]},
            {"kind": "circle", "center": [1, 2], "radius": 3},
        ]
    }


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "properties": {"script": {"type": "string"}}},
        {"type": "object", "properties": {"entities": {"type": "array", "items": {"type": "string"}}}},
        {"type": "object", "properties": {"entities": {"type": "array", "items": {
            "type": "object", "properties": {"type": {"enum": ["line"]}, "polar": {}}}}}},
        {"type": "object", "required": ["entities", "sketch_id"],
         "properties": {"sketch_id": {}, "entities": {"type": "array", "items": FLAT_ITEMS}}},
    ],
)
def test_sketch_draw_arguments_are_not_guessed_for_unknown_schemas(smoke, schema):
    assert smoke.build_sketch_draw_args(schema, [("line", (0, 0, 5, 5))]) is None


def test_find_tool_schema_reads_a_find_tools_result(smoke):
    result = {"data": {"modules": [{"tools": [
        {"name": "catia_pad", "inputSchema": {"a": 1}},
        {"name": "catia_sketch_draw", "input_schema": {"b": 2}},
    ]}]}}
    assert smoke.find_tool_schema(result, "catia_sketch_draw") == {"b": 2}
    assert smoke.find_tool_schema(result, "catia_nope") is None


# ── the scripts end to end against the fake session ──


def test_smoke_script_runs_against_the_mock_and_reports_honestly(smoke, tmp_path, capsys):
    report_path = tmp_path / "smoke.json"
    exit_code = smoke.main(["--mock", "--drawing", "--platform-checks", "--report", str(report_path)])
    report = json.loads(report_path.read_text(encoding="utf-8"))
    by_tool: dict[str, list[dict]] = {}
    for row in report["results"]:
        by_tool.setdefault(row["tool"], []).append(row)
    assert "mock" in report["mode"]
    # The block is built and measured.
    assert by_tool["catia_pad"][0]["status"] == "PASS"
    assert any("240000.0 mm3 OK" in r["note"] for r in by_tool["catia_get_inertia"])
    # What the mock cannot do is a FAIL row, never a silent pass.
    assert by_tool["catia_fillet"][0]["status"] == "FAIL"
    assert "mock" in by_tool["catia_fillet"][0]["output"].lower()
    assert exit_code == 1 and report["failed"] > 0
    # Tools a build lacks are SKIP rows; the row count matches the summary.
    statuses = {row["status"] for row in report["results"]}
    assert statuses <= {"PASS", "FAIL", "SKIP", "EYES"}
    assert report["passed"] + report["failed"] + report["skipped"] + report["needs_eyes"] == len(report["results"])
    for tool in ("catia_platform_status", "catia_platform_search", "catia_platform_bom"):
        assert by_tool[tool][0]["status"] == "SKIP", tool
    # Every JSON output was read by the key-based scrub pass, and stored cut.
    assert report["scrubbed"]["unparsed_outputs"] == 0
    assert all(len(row["output"]) <= smoke.OUTPUT_LIMIT for row in report["results"])
    assert len(by_tool["catia_find_tools"][0]["output"]) == smoke.OUTPUT_LIMIT, "a long output is still cut"
    assert "Never commit" in capsys.readouterr().out


def test_platform_only_run_touches_no_catia_tool(smoke, tmp_path):
    report_path = tmp_path / "platform.json"
    smoke.main(["--mock", "--platform-only", "--report", str(report_path)])
    report = json.loads(report_path.read_text(encoding="utf-8"))
    tools = [row["tool"] for row in report["results"]]
    assert tools == ["catia_platform_status", "catia_platform_search", "catia_platform_bom"]
    assert [row["status"] for row in report["results"]] == ["SKIP"] * 3, "a mock run never logs in"
    assert all("mock" in row["note"] for row in report["results"])


PLATFORM_ENV = {
    "X3D_ENOVIA": "https://space.example.invalid/3dspace",
    "X3D_PASSPORT": "https://passport.example.invalid/iam",
    "X3D_USERNAME": "jane.doe",
    "X3D_PASSWORD": "not-a-real-password",
    "CATIA_MCP_3DX_SPACE_URL": "https://space.example.invalid/3dspace",
    "CATIA_MCP_3DX_PASSPORT_URL": "https://passport.example.invalid/iam",
    "CATIA_MCP_3DX_USER": "jane.doe",
    "CATIA_MCP_3DX_PASSWORD": "not-a-real-password",
}


@pytest.mark.parametrize("flags", [["--platform-only", "--platform-bom", "Some product"],
                                   ["--platform-checks"]])
def test_mock_run_never_logs_in_to_a_configured_platform(smoke, tmp_path, monkeypatch, flags):
    # A developer who has the real platform variables in the shell runs the
    # offline self-test: nothing may be sent to the passport.
    import socket

    for name, value in PLATFORM_ENV.items():
        monkeypatch.setenv(name, value)
    attempts: list[object] = []

    def no_network(*args, **_kwargs):
        attempts.append(args[:1])
        raise AssertionError(f"a mock run tried to reach the network: {args[:1]}")

    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    report_path = tmp_path / "platform.json"
    smoke.main(["--mock", "--report", str(report_path), *flags])
    report = json.loads(report_path.read_text(encoding="utf-8"))
    rows = [row for row in report["results"] if row["tool"].startswith("catia_platform_")]
    assert [row["tool"] for row in rows] == [
        "catia_platform_status", "catia_platform_search", "catia_platform_bom",
    ]
    assert [row["status"] for row in rows] == ["SKIP"] * 3
    assert attempts == []
    assert "PLATFORM_HTTP_ERROR" not in json.dumps(report)
    assert "not-a-real-password" not in json.dumps(report)


def test_the_suite_never_sees_platform_settings_of_the_developers_shell():
    import os

    leaked = [name for name in os.environ if name.startswith(("CATIA_MCP_3DX_", "X3D_"))]
    assert leaked == [], "tests/conftest.py must remove the platform variables for every test"


def test_unknown_tools_are_skipped_not_failed(smoke):
    loop = smoke._Loop()
    backend = smoke.InProcess("auto", True)
    run = smoke.Runner(backend, loop)
    try:
        ok, _ = run.call("catia_tool_from_the_future", {})
        expected_ok, _ = run.call("catia_pad", {"height": -1}, expect_code="INVALID_ARGUMENT")
        unexpected_ok, _ = run.call("catia_status", {}, expect_code="OBJECT_NOT_FOUND")
        skipped_ok, _ = run.call("catia_pad", {"height": -1}, skip_codes={"INVALID_ARGUMENT": "why"})
    finally:
        loop.run(backend.close(), timeout=30)
        loop.stop()
    assert ok is False and run.rows[0]["status"] == "SKIP"
    assert expected_ok is True and run.rows[1]["status"] == "PASS"
    assert unexpected_ok is False and run.rows[2]["status"] == "FAIL"
    assert skipped_ok is False and run.rows[3]["status"] == "SKIP" and run.rows[3]["note"] == "why"


def test_drawing_text_probe_runs_against_the_mock(probe, tmp_path, capsys):
    out = tmp_path / "probe.json"
    assert probe.main(["--mock", "--no-ask", "--out", str(out)]) == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["mock"] is True and "fatal" not in report and "step_errors" not in report
    assert report["position_base"]["verdict_from_read_back"] == "1-based"
    cases = {row["label"]: row for row in report["positions"]["cases"]}
    assert cases["T1"]["positions_changed"] == [3, 4]
    assert cases["T1"]["letters_if_positions_are_1_based"] == "CD"
    assert cases["T1"]["letters_if_positions_are_0_based"] == "DE"
    assert cases["T6"]["positions_changed"] == list(range(1, 11))
    lost = report["text_assignment"]["same_content"]["survived"]["lost"]
    assert "FrameType" in lost and "catBorder" in lost
    assert report["text_assignment"]["same_content"]["survived"]["whole_text"]["GetFontSize_0_0"] is True
    assert all(row["round_trips"] for row in report["property_round_trip"])
    assert report["enums"]["CatTextProperty"]["source"] == "mock placeholder values"
    assert "close it WITHOUT saving" in capsys.readouterr().out


def test_drawing_text_probe_refuses_a_view_that_is_not_empty(probe):
    from catia_mcp.connection import CATIAConnection

    conn = CATIAConnection(launch=False)
    app = mock.install(conn, mock.Application())
    original = app.create

    def create_with_template_text(plm_type: str):
        editor = original(plm_type)
        editor.ActiveObject.Sheets.ActiveSheet.Views.ActiveView.Texts.Add("SITE TITLE BLOCK", 0, 0)
        return editor

    app.create = create_with_template_text
    with pytest.raises(RuntimeError, match="nothing was written"):
        probe.create_scratch_drawing(conn)
    texts = app.ActiveEditor.ActiveObject.Sheets.ActiveSheet.Views.ActiveView.Texts
    assert texts.Count == 1


def test_position_base_verdict_from_boundary_cases(probe):
    def rows(last, zero, past=()):
        table = {"T3": list(zero), "T4": list(last), "T5": list(past)}
        return [
            {"label": label, "set_error": None, "positions_changed": table.get(label, [])}
            for label in ("T1", "T2", "T3", "T4", "T5", "T6")
        ]

    assert probe.conclude_base(rows([10], []), 10)["verdict_from_read_back"] == "1-based"
    assert probe.conclude_base(rows([], [0]), 10)["verdict_from_read_back"] == "0-based"
    assert probe.conclude_base(rows([10], [0]), 10)["verdict_from_read_back"] == "inconclusive"
    assert probe.conclude_base(rows([], []), 10)["verdict_from_read_back"] == "inconclusive"


def test_probe_report_text_is_scrubbed_of_this_machine(probe, monkeypatch):
    monkeypatch.setenv("USERNAME", "jane.doe")
    monkeypatch.setenv("COMPUTERNAME", "WS-EXAMPLE-01")
    cleaned = probe.scrub_text('{"error": "C:\\\\Users\\\\jane.doe on WS-EXAMPLE-01 failed"}')
    assert "jane.doe" not in cleaned and "WS-EXAMPLE-01" not in cleaned


def test_bench_runs_against_the_mock_and_reports_numbers(bench, tmp_path, capsys):
    report_path = tmp_path / "bench.json"
    assert bench.main(["--mock", "--repeat", "2", "--screenshots", "1", "--report", str(report_path)]) == 0
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["mock"] is True
    rows = {row["scenario"].split(":")[0]: row for row in report["rows"]}
    assert rows["catia_status"]["runs"] == 2 and rows["catia_status"]["mean_ms"] > 0
    single = rows["sketch A"]
    assert single["mcp_calls_per_run"] == 22 and single["entities"] == 20
    for letter in ("sketch B", "sketch C"):
        row = rows[letter]
        assert row["runs"] == 1 or row["note"].startswith("n/a"), row
    out = capsys.readouterr().out
    assert "MOCK RUN" in out and "close it WITHOUT saving" in out
    assert json.dumps(report).count("MCP_Bench") == 0, "the report holds timings only"


def test_bench_read_only_creates_nothing(bench, capsys):
    assert bench.main(["--mock", "--read-only", "--repeat", "1", "--screenshots", "0"]) == 0
    out = capsys.readouterr().out
    assert "Scratch part" not in out and "sketch A" not in out


def test_bench_helpers(bench):
    lines = bench.zigzag(4)
    assert len(lines) == 4
    assert all(lines[i][2:] == lines[i + 1][:2] for i in range(3)), "segments are connected"
    assert bench.percentile([1.0], 0.95) == 1.0
    assert bench.percentile([1.0, 2.0, 3.0], 0.5) == 2.0
    rows = [
        {"scenario": "sketch A: x", "mean_ms": 100.0},
        {"scenario": "sketch B: y", "mean_ms": 20.0},
        {"scenario": "sketch C: z", "note": "n/a: missing"},
    ]
    assert bench.speedups(rows) == ["catia_sketch_draw: 5.0x faster than 20 single calls (100 ms -> 20 ms)"]
    assert "n/a: missing" in bench.table(
        [{"scenario": "sketch C: z", "runs": 0, "mcp_calls_per_run": 0, "note": "n/a: missing"}]
    )
