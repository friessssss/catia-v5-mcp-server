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
from typing import ClassVar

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
    assert smoke.check_faces(1)('{"ok": true, "data": {"cells": [{"n": 1}]}}') == "1 faces"
    with pytest.raises(AssertionError, match=r"expected at least 3 faces, actual 1"):
        smoke.check_faces(3)('{"ok": true, "data": {"cells": [{"n": 1}]}}')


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
    assert by_tool["catia_list_edges"][0]["status"] == "FAIL"
    assert "mock" in by_tool["catia_list_edges"][0]["output"].lower()
    # ... and a step that depends on it is a FAIL row saying why, not left out.
    fillet = [row for row in by_tool["catia_fillet"] if row["status"] == "FAIL"]
    assert fillet and "expected" in fillet[0]["note"] and "actual" in fillet[0]["note"]
    # The header names the server build that was tested, and nothing else of /health.
    assert set(report["server"]) <= {"version", "commit", "toolset", "tools", "tools_listed"}
    assert report["server"]["version"] and report["script"]["version"] >= 2
    assert report["eyes"] == {"asked": False}, "a mock run never prompts"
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
    assert set(range(1, 11)) <= set(cases["T6"]["positions_changed"])
    lost = report["text_assignment"]["same_content"]["survived"]["lost"]
    # The mock follows R428 SP6: per-character properties are lost, the
    # whole-text frame survives.
    assert "catBorder" in lost
    assert report["text_assignment"]["same_content"]["survived"]["whole_text"]["FrameType"] is True
    assert report["text_assignment"]["same_content"]["survived"]["whole_text"]["GetFontSize_0_0"] is True
    assert report["version"] == 2 and report["position_base"]["verdict"] == "1-based"
    assert [row["label"] for row in report["colour"]["cases"]] == ["C1", "C2", "C3", "C4", "C5"]
    assert report["frame_catalogue"] and all(row["label"].startswith("FR") for row in report["frame_catalogue"])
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
    # The pattern of the first live run (R428 SP6), which version 1 of the
    # probe called inconclusive: a set at 10 reads back at 10 AND 11 (the read
    # past the end mirrors the last character) and start 0 changes everything.
    live = probe.conclude_base(rows([10, 11], list(range(12))), 10)
    assert live["verdict_from_read_back"] == "1-based" and live["verdict"] == "1-based"
    assert any(f.startswith("reads past the end mirror the last character") for f in live["findings"])
    assert any(f.startswith("start 0 = whole text for any count") for f in live["findings"])
    assert any("ignored without an error" in f for f in live["findings"])
    # A set at 10 that changed some OTHER position proves nothing.
    assert probe.conclude_base(rows([9, 10], []), 10)["verdict_from_read_back"] == "inconclusive"


def test_position_base_verdict_folds_in_what_the_operator_saw(probe):
    def rows(last, zero):
        table = {"T3": list(zero), "T4": list(last)}
        return [{"label": label, "set_error": None, "positions_changed": table.get(label, [])}
                for label in ("T1", "T2", "T3", "T4", "T5", "T6")]

    live_rows = rows([10, 11], list(range(12)))
    seen = probe.conclude_base(live_rows, 10, {"T1": "CD", "T2": "BC", "T3": "ALL", "T4": "J"})
    assert seen["verdict"] == "1-based" and seen["verdict_from_visual"] == "1-based"
    # Eyes decide when the read-back cannot ...
    only_eyes = probe.conclude_base(rows([], []), 10, {"T1": "d, e"})
    assert only_eyes["verdict_from_read_back"] == "inconclusive" and only_eyes["verdict"] == "0-based"
    # ... a disagreement is reported, never averaged away ...
    clash = probe.conclude_base(live_rows, 10, {"T1": "DE"})
    assert clash["verdict"].startswith("contradictory")
    assert probe.conclude_base(live_rows, 10, {"T1": "CD", "T2": "CD"})["verdict_from_visual"] == "contradictory"
    # ... and an answer that fits neither base is evidence, not a vote.
    odd = probe.conclude_base(live_rows, 10, {"T1": "none"})
    assert odd["verdict_from_visual"] == "not given" and odd["verdict"] == "1-based"
    assert any("fits neither base" in line for line in odd["evidence"])


# ── the probe against a fake text that behaves like R428 SP6 did ──

# Public API constants, as read from the type library on R428 SP6.
R428_TEXT_PROPERTY = {
    "catBold": 0, "catItalic": 1, "catUnderline": 2, "catOverline": 3, "catStrikethrough": 4,
    "catSubscript": 5, "catSuperscript": 6, "catFontSize": 7, "catParagraph": 8, "catPlain": 9,
    "catColor": 10, "catFontName": 11, "catBorder": 12, "catAlignment": 13, "catCharRatio": 14,
    "catCharSpacing": 15, "catKerning": 16,
}
R428_FRAME_TYPE = {
    "catNone": 0, "catRectangle": 1, "catSquare": 2, "catCircle": 3, "catScoredCircle": 4,
    "catDiamond": 5, "catTriangle": 6, "catRightFlag": 7, "catLeftFlag": 8, "catBothFlag": 9,
    "catOblong": 10, "catEllipse": 11, "catCustom": 12,
}
_DEFAULTS = {7: 3500, 10: 255, 11: 1, 14: 100}


class R428Text:
    """DrawingText as the first live run showed it.

    Positions are 1-based; start 0 is the whole text whatever the count; a
    set that starts past the end is ignored; a read past the end mirrors
    the last character; a read at 0 answers for the whole text (0 when the
    characters differ). Assigning Text resets every substring property and
    keeps the whole-text ones. catParagraph inserts a line break after the
    range; catPlain does not hold a value. Font size on a substring is in
    thousandths of a millimetre."""

    def __init__(self, name: str, text: str, x: float, y: float) -> None:
        self.Name = name
        self._text = text
        self.x, self.y = x, y
        self.FrameType = 0
        self.AnchorPosition = 1
        self.Angle = 0.0
        self._size = 3.5
        self._runs: dict[int, list[int]] = {}

    @property
    def WrappingWidth(self):
        raise RuntimeError("The method WrappingWidth failed")

    @property
    def Text(self) -> str:
        return self._text

    @Text.setter
    def Text(self, value: str) -> None:
        self._text = str(value)
        self._runs = {}

    def _default(self, code: int) -> int:
        return int(self._size * 1000) if code == 7 else _DEFAULTS.get(code, 0)

    def _run(self, code: int) -> list[int]:
        run = self._runs.setdefault(code, [])
        run.extend([self._default(code)] * (len(self._text) - len(run)))
        del run[len(self._text):]
        return run

    def SetParameterOnSubString(self, code: int, first: int, count: int, value: int) -> None:
        length = len(self._text)
        if first == 0:
            positions = range(1, length + 1)
        elif first > length:
            return
        else:
            positions = range(first, min(first + count, length + 1))
        if code == 9:
            return
        if code == 8 and value:
            cut = positions[-1]
            self._text = self._text[:cut] + "\n" + self._text[cut:]
            for other in self._runs.values():
                other.insert(cut, other[cut - 1])
            self._run(8)[cut] = 1
            return
        run = self._run(code)
        for position in positions:
            run[position - 1] = value

    def GetParameterOnSubString(self, code: int, first: int, count: int) -> int:
        run = self._run(code)
        length = len(run)
        if first == 0:
            chosen = run
        elif first > length:
            chosen = run[-1:]
        else:
            chosen = run[first - 1:first - 1 + max(count, 1)]
        return chosen[0] if len(set(chosen)) == 1 else 0

    def GetFontName(self, _first: int, _count: int) -> str:
        return "Example Sans"

    def GetFontSize(self, first: int, count: int) -> float:
        if first == 0:
            return self._size
        return self.GetParameterOnSubString(7, first, count) / 1000.0

    def SetFontSize(self, _first: int, _count: int, size: float) -> None:
        self._size = float(size)
        self._runs.pop(7, None)


class _R428Texts:
    def __init__(self) -> None:
        self.items: list[R428Text] = []

    @property
    def Count(self) -> int:
        return len(self.items)

    def Add(self, text: str, x: float, y: float) -> R428Text:
        self.items.append(R428Text(f"Text {len(self.items) + 1}", text, x, y))
        return self.items[-1]


@pytest.fixture
def r428_probe(probe):
    view = type("View", (), {})()
    view.Texts = _R428Texts()
    app = type("App", (), {})()
    app.mock_enums = {"CatTextProperty": R428_TEXT_PROPERTY, "CatTextFrameType": R428_FRAME_TYPE}
    conn = type("Conn", (), {"app": app})()
    made = probe.Probe(conn, view, None, None)
    made.report = {}
    made.properties = made.enums(made.new_text("T0"))
    return made


def test_probe_reads_the_live_position_pattern_as_one_based(probe, r428_probe):
    r428_probe.positions()
    cases = {row["label"]: row["positions_changed"] for row in r428_probe.report["positions"]["cases"]}
    assert cases == {"T1": [3, 4], "T2": [2, 3], "T3": list(range(12)), "T4": [10, 11],
                     "T5": [], "T6": list(range(12))}, "the fake answers like the live run"
    base = r428_probe.report["position_base"]
    assert base["verdict"] == "1-based" and len(base["findings"]) == 3
    # The operator's answers of that run agree.
    report = dict(r428_probe.report)
    answers = iter(["CD", "BC", "ALL", "J"])
    probe.ask_visual(report, lambda _prompt: next(answers, ""))
    assert report["visual_check"]["answers"] == {"T1": "CD", "T2": "BC", "T3": "ALL", "T4": "J"}
    assert report["position_base"]["verdict_from_visual"] == "1-based"
    assert "Position base: 1-based (read-back: 1-based; operator: 1-based)" in probe.summary(report)


def test_assignment_test_no_longer_breaks_the_line_and_judges_only_what_held(probe, r428_probe):
    r428_probe.assignment(r428_probe.properties)
    result = r428_probe.report["text_assignment"]
    assert result["not_applied_here"] == ["catAlignment", "catParagraph", "catPlain"]
    for key, content in (("same_content", "ABCDEFGHIJ"), ("changed_content", "ABCDEFGHIJ-2")):
        case = result[key]
        assert not any("Paragraph" in name or "Plain" in name or "Alignment" in name
                       for name in case["applied_before"])
        assert case["text_changed_by_properties"] is False
        assert case["before"]["whole_text"]["Text"] == "ABCDEFGHIJ", "one line: no break was inserted"
        assert case["after"]["whole_text"]["Text"] == content
        outcome = case["survived"]
        # Substring properties are wiped, whole-text ones survive (live).
        assert {"catBold", "catBorder", "catFontSize", "catKerning"} <= set(outcome["lost"])
        assert not set(outcome["lost"]) & {"FrameType", "AnchorPosition", "Angle", "x", "y"}
        assert {"FrameType", "GetFontSize_0_0", "GetFontName_0_0"} <= set(outcome["kept"])
        # Colour and font name were "set" to the value they already had...
        assert "catFontName" in outcome["never_held"] and "catFontName" not in outcome["kept"]
    # ... while everything that held is either lost or kept, never both.
    assert not set(outcome["lost"]) & set(outcome["kept"])


def test_layout_properties_are_probed_alone_and_the_line_break_is_reported(probe, r428_probe):
    r428_probe.layout_properties(r428_probe.properties)
    rows = {row["name"]: row for row in r428_probe.report["layout_properties"]}
    assert [row["label"] for row in rows.values()] == ["P1", "P2", "P3"]
    paragraph = rows["catParagraph"]
    assert paragraph["text_before"] == "ABCDEFGHIJ" and paragraph["text_after"] == "ABCD\nEFGHIJ"
    assert paragraph["line_break_inserted"] is True and paragraph["text_changed"] is True
    assert rows["catPlain"]["text_changed"] is False and rows["catPlain"]["read_back_3_2"] == 0
    assert rows["catAlignment"]["line_break_inserted"] is False
    assert "P1 catParagraph(8) alone: INSERTED A LINE BREAK" in probe.summary(r428_probe.report)
    labels = [text.Text for text in r428_probe.view.Texts.items if text.Text.startswith("P")]
    assert labels == ["P1 catParagraph", "P2 catPlain", "P3 catAlignment"]
    # The shared round-trip text stays on one line too.
    r428_probe.round_trips(r428_probe.properties)
    tested = [row["name"] for row in r428_probe.report["property_round_trip"]]
    assert "catParagraph" not in tested and "catBold" in tested
    shared = next(t for t in reversed(r428_probe.view.Texts.items) if t.Text.startswith("ABCDEFGHIJ"))
    assert shared.Text == "ABCDEFGHIJ"


def test_value_encoding_probes(probe, r428_probe):
    r428_probe.font_size(r428_probe.properties)
    f1, f2 = r428_probe.report["font_size"]["cases"]
    assert f1["substring_value_before"] == 3500 and f1["whole_text_GetFontSize_mm"] == 3.5
    assert f1["value_per_mm_before"] == 1000.0, "thousandths of a millimetre"
    assert f1["GetFontSize_3_2_after_mm"] == 7.0 and f2["GetFontSize_3_2_after_mm"] == 0.007

    r428_probe.colours(r428_probe.properties)
    colours = r428_probe.report["colour"]["cases"]
    assert [(row["label"], row["value_set_hex"]) for row in colours] == [
        ("C1", "0xFF0000FF"), ("C2", "0xFF0000FF"), ("C3", "0x00FF0000"),
        ("C4", "0xFFFF0000"), ("C5", "0x00FF00FF"),
    ]
    assert all(row["value_before"] == 255 and row["set_error"] is None for row in colours)
    assert len({id(t) for t in r428_probe.view.Texts.items}) == len(r428_probe.view.Texts.items)

    r428_probe.frame_catalogue()
    frames = r428_probe.report["frame_catalogue"]
    assert [row["frame_type"] for row in frames] == list(range(1, 13))
    assert frames[0]["name"] == "catRectangle" and frames[-1]["name"] == "catCustom"
    assert all(row["read_back"] == row["frame_type"] for row in frames)
    catalogue = [t for t in r428_probe.view.Texts.items if t.FrameType]
    assert len(catalogue) == 12, "one text per frame type"

    asked = [label for label, _question in probe.visual_questions(r428_probe.report)]
    assert asked[-8:] == ["F1", "F2", "C1", "C2", "C3", "C4", "C5", "FR"]


def test_probe_rows_wrap_into_columns_instead_of_running_off_the_sheet(probe, r428_probe):
    for index in range(40):
        r428_probe.new_text(f"R{index}")
    ys = [text.y for text in r428_probe.view.Texts.items]
    assert min(ys) >= 180.0 - probe.ROW_PITCH * (probe.ROWS_PER_COLUMN - 1) > 0
    assert len({(text.x, text.y) for text in r428_probe.view.Texts.items}) == len(ys)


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
    # The two slow calls of the first live run are rows now (38 s and 8 s there).
    assert rows["catia_new_part (scratch part)"]["runs"] == 1
    assert rows["catia_new_part (scratch part)"]["mean_ms"] > 0
    for tool in ("catia_list_faces", "catia_list_edges"):
        cold, warm = rows[f"{tool} (first call on a new solid)"], rows[tool]
        # The mock has no topology: both are honest n/a rows there.
        assert cold["runs"] == 1 or cold["note"].startswith("n/a"), cold
        assert warm["runs"] == 2 or warm["note"].startswith("n/a"), warm
    order = [row["scenario"].split(":")[0] for row in report["rows"]]
    assert order.index("catia_new_part (scratch part)") < order.index("catia_status")
    assert order.index("catia_list_edges") < order.index("sketch A"), "sketches still come last"
    out = capsys.readouterr().out
    assert "MOCK RUN" in out and "close it WITHOUT saving" in out
    assert json.dumps(report).count("MCP_Bench") == 0, "the report holds timings only"


def test_bench_read_only_creates_nothing(bench, capsys):
    assert bench.main(["--mock", "--read-only", "--repeat", "1", "--screenshots", "0"]) == 0
    out = capsys.readouterr().out
    assert "Scratch part" not in out and "sketch A" not in out
    assert "catia_new_part" not in out and "catia_list_faces" not in out


def test_bench_times_the_first_topology_listing_apart_from_repeats(bench):
    class Backend:
        mode = "fake"

        def __init__(self) -> None:
            self.calls: list[str] = []

        async def call(self, name, args):
            self.calls.append(name)
            return _Result(_ok(name, {}))

    loop = bench._Loop()
    try:
        backend = Backend()
        run = bench.Bench(backend, loop)
        run.topology(3)
    finally:
        loop.stop()
    assert backend.calls[:4] == ["catia_create_sketch", "catia_sketch_centered_rectangle",
                                 "catia_close_sketch", "catia_pad"]
    assert backend.calls[4:] == ["catia_list_faces"] * 4 + ["catia_list_edges"] * 4
    rows = {row["scenario"]: row for row in run.rows}
    assert rows["catia_list_faces (first call on a new solid)"]["runs"] == 1
    assert rows["catia_list_faces (first call on a new solid)"]["note"] == "cold"
    assert rows["catia_list_faces"]["runs"] == 3 and rows["catia_list_edges"]["runs"] == 3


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


# ── the smoke flow against a fake that models the first live run (R428 SP6) ──
#
# The 0.4.0 smoke script failed three steps through its own mistakes. This
# fake answers the way the live server did (synthetic names and tokens), so
# the fixed flow is exercised end to end and the old one would fail again.


class _Result:
    def __init__(self, payload: dict) -> None:
        self.isError = not payload.get("ok", True)
        self.structuredContent = payload
        self.content = [type("Text", (), {"type": "text", "text": json.dumps(payload)})()]


def _ok(tool: str, data: dict, **effects) -> dict:
    # Like the live envelope: a feature's measurements are in data.effects too.
    if "volume_delta_mm3" in effects:
        data = {**data, "effects": dict(effects)}
    return {"ok": True, "code": "OK", "tool": tool, "message": "", "data": data,
            "effects": {"modified": bool(effects), **effects}}


def _refusal(tool: str, code: str, message: str = "") -> dict:
    return {"ok": False, "code": code, "tool": tool, "message": message, "data": {},
            "effects": {"modified": False}}


class R428Fake:
    """Backend with the behaviour the live run showed.

    - Edge tokens belong to a topology generation; a token (or legacy
      Edge.N name) of an older generation is refused with
      STALE_TOPOLOGY_TOKEN and nothing changes.
    - A boolean add of a body that lies inside the main body answers
      FEATURE_NO_EFFECT.
    - Listings return data.cells; a new drawing text is named 'Text 1'.
    The solid is the smoke block after the four holes (generation 4)."""

    mode = "fake R428"
    DRAW_SCHEMA: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "plane": {"type": "string"},
            "entities": {"type": "array", "items": {
                "type": "object",
                "properties": {"type": {"enum": ["line", "circle"]}, "cx": {}, "cy": {}, "radius": {},
                               "x1": {}, "y1": {}, "x2": {}, "y2": {}},
            }},
        },
        "required": ["entities"],
    }

    def __init__(self, unit_factor: float = 1.0, merge_coplanar: bool = True) -> None:
        self.generation = 4
        self.unit_factor = unit_factor  # 1000.0 reproduces the 0.4.0 unit bug
        self.merge_coplanar = merge_coplanar
        self.calls: list[tuple[str, dict]] = []
        self.filleted = False
        self.boss: dict | None = None      # {"plane", "radius", "height"}
        self.boss_added = False
        self.pending_circle: dict | None = None
        self.active_body = "PartBody"
        self.texts: list[str] = []

    # geometry of the fake solid
    def _edges(self) -> list[dict]:
        cells = []
        for index in range(1, 13):
            direction, length = [([0.0, 0.0, 1.0], 40.0), ([0.0, -1.0, 0.0], 60.0),
                                 ([-1.0, 0.0, 0.0], 100.0)][index % 3]
            cells.append({"token": f"edge:g{self.generation}n{index:02d}", "name": f"Edge.{index}",
                          "index": index, "type": "line", "direction": direction,
                          "length_mm": length * self.unit_factor})
        # Hole rims, and a 20 mm seam that must never be picked.
        cells.append({"token": f"edge:g{self.generation}seam", "name": "Edge.13", "index": 13,
                      "type": "line", "direction": [0.0, 0.0, 1.0], "length_mm": 20.0 * self.unit_factor})
        cells.append({"token": f"edge:g{self.generation}rim", "name": "Edge.14", "index": 14,
                      "type": "circle", "radius_mm": 4.0 * self.unit_factor})
        return cells

    def _faces(self) -> list[dict]:
        import math

        def plane(centroid, area):
            return {"type": "plane", "centroid_mm": centroid, "area_mm2": area}

        disc = math.pi * 100.0 if self.boss_added else 0.0
        sliver = (4.0 - math.pi) if self.filleted else 0.0
        faces = [
            plane([0.0, -30.0, 20.0], 4000.0), plane([50.0, 0.0, 20.0], 2400.0),
            plane([0.0, 30.0, 20.0], 4000.0), plane([-50.0, 0.0, 20.0], 2400.0),
            plane([0.0, 0.0, 40.0], 6000.0 - disc - sliver),
            plane([0.0, 0.0, 0.0], 6000.0 - 4 * math.pi * 16.0 - sliver),
        ]
        for x, y in ((20.0, 0.0), (0.0, 20.0), (-20.0, 0.0), (0.0, -20.0)):
            faces.append(plane([x, y, 20.0], math.pi * 16.0))
            faces.append({"type": "cylinder", "centroid_mm": [x, y, 10.0],
                          "area_mm2": 2 * math.pi * 4.0 * 20.0, "radius_mm": 4.0 * self.unit_factor})
        if self.filleted:
            faces.append({"type": "cylinder", "centroid_mm": [49.4, 29.4, 20.0],
                          "area_mm2": math.pi * 40.0, "radius_mm": 2.0 * self.unit_factor})
        if self.boss_added:
            faces.append({"type": "cylinder", "centroid_mm": [0.0, 0.0, 50.0],
                          "area_mm2": 2 * math.pi * 10.0 * 20.0, "radius_mm": 10.0 * self.unit_factor})
            faces.append(plane([0.0, 0.0, 60.0], math.pi * 100.0))
            if not self.merge_coplanar:
                faces.append(plane([0.0, 0.0, 0.0], math.pi * 100.0))
        return [{"token": f"face:g{self.generation}n{i}", "name": f"Face.{i}", "index": i, **face}
                for i, face in enumerate(faces, 1)]

    def _answer(self, name: str, args: dict) -> dict:
        import math

        if name == "catia_list_edges":
            cells = self._edges()
            return _ok(name, {"kind": "edge", "topology_generation": self.generation,
                              "count": len(cells), "cells": cells})
        if name == "catia_list_faces":
            cells = self._faces()
            return _ok(name, {"kind": "face", "topology_generation": self.generation,
                              "count": len(cells), "cells": cells})
        if name == "catia_fillet":
            ref = args.get("edge_name", "")
            current = {c["token"] for c in self._edges()}
            if ref not in current:
                return _refusal(name, "STALE_TOPOLOGY_TOKEN", f"Topology reference '{ref}' is stale")
            if not ref[-2:].isdigit() or int(ref[-2:]) % 3 != 0:
                return _refusal(name, "INVALID_ARGUMENT", "not a 40 mm corner edge of the block")
            self.filleted = True
            self.generation += 1
            return _ok(name, {"feature": "EdgeFillet.1"}, volume_delta_mm3=-(4 - math.pi) * 40.0)
        if name == "catia_add_body":
            self.active_body = args["name"]
            return _ok(name, {"body": args["name"]}, modified=True)
        if name == "catia_sketch_draw":
            circle = args["entities"][0]
            self.pending_circle = {"plane": args.get("plane"), **circle}
            return _ok(name, {"sketch": "Sketch.3"}, modified=True)
        if name == "catia_pad":
            circle = self.pending_circle or {}
            self.boss = {"plane": circle.get("plane"), "radius": circle.get("radius"),
                         "height": args["height"]}
            self.generation += 1
            return _ok(name, {"feature": "Pad.2"},
                       volume_delta_mm3=math.pi * circle["radius"] ** 2 * args["height"])
        if name == "catia_set_active_body":
            self.active_body = "PartBody"
            return _ok(name, {"active_body": "PartBody"})
        if name == "catia_boolean":
            boss = self.boss or {}
            proud = (boss.get("height") or 0) - 40.0 if boss.get("plane") == "xy" else 0.0
            if proud <= 0:
                return _refusal(name, "FEATURE_NO_EFFECT", "added no material")
            self.boss_added = True
            self.generation += 1
            return _ok(name, {"feature": "Add.1"},
                       volume_delta_mm3=math.pi * boss["radius"] ** 2 * proud)
        if name == "catia_drawing_add_text":
            self.texts.append(f"Text {len(self.texts) + 1}")
            return _ok(name, {"view": "View.2", "name": self.texts[-1], "text": args["text"]},
                       modified=True)
        if name in ("catia_drawing_format_text", "catia_drawing_edit_text"):
            if args.get("text_name") not in self.texts:
                return _refusal(name, "OBJECT_NOT_FOUND",
                                f"No text named '{args.get('text_name')}'. Texts: {', '.join(self.texts)}.")
            return _ok(name, {"name": args["text_name"]}, modified=True)
        return _refusal(name, "UNKNOWN_TOOL")

    async def call(self, name: str, args: dict) -> _Result:
        self.calls.append((name, dict(args)))
        return _Result(self._answer(name, args))

    async def schemas(self) -> dict:
        return {"catia_sketch_draw": self.DRAW_SCHEMA}


@pytest.fixture
def fake_run(smoke):
    loop = smoke._Loop()
    made: list = []

    def make(**kwargs):
        backend = R428Fake(**kwargs)
        run = smoke.Runner(backend, loop)
        made.append(run)
        return run, backend

    yield make
    loop.stop()


def _statuses(run) -> list[tuple[str, str]]:
    return [(row["tool"], row["status"]) for row in run.rows]


def test_the_fake_reproduces_the_three_script_failures_of_the_first_live_run(smoke, fake_run):
    # What 0.4.0's script did: a pre-pocket edge name, a boss inside the
    # block, a hard-coded text name. Each is refused, as it was live.
    run, _backend = fake_run()
    run.call("catia_fillet", {"radius": 2, "edge_name": "Edge.1"})
    run.call("catia_sketch_draw", {"plane": "zx", "entities": [{"type": "circle", "cx": 30.0, "cy": 20.0, "radius": 5.0}]})
    run.call("catia_pad", {"height": 10})
    run.call("catia_boolean", {"operation": "add", "body_name": "Boss"})
    run.call("catia_drawing_add_text", {"text": "note", "x": 0, "y": 0})
    run.call("catia_drawing_format_text", {"text_name": "Text.1", "substring": "o", "frame": "rectangle"})
    codes = [row.get("code") for row in run.rows]
    assert codes == ["STALE_TOPOLOGY_TOKEN", None, None, "FEATURE_NO_EFFECT", None, "OBJECT_NOT_FOUND"]
    assert "expected" in run.rows[3]["note"] and "FEATURE_NO_EFFECT" in run.rows[3]["note"]


def test_fillet_lists_edges_again_and_keeps_one_deliberate_stale_step(smoke, fake_run):
    run, backend = fake_run()
    stale = "edge:g2n01"  # listed two topology generations ago
    smoke.fillet_steps(run, stale)
    assert _statuses(run) == [("catia_fillet", "PASS"), ("catia_list_edges", "PASS"), ("catia_fillet", "PASS")]
    assert run.rows[0]["code"] == "STALE_TOPOLOGY_TOKEN"
    assert run.rows[0]["note"] == "refused with STALE_TOPOLOGY_TOKEN as expected"
    used = run.rows[2]["args"]["edge_name"]
    assert used == "edge:g4n03", "the first 40 mm vertical edge of the CURRENT listing, by token"
    assert "-34.3 mm3 OK" in run.rows[2]["note"]
    assert backend.filleted


def test_fillet_edge_choice_ignores_units_seams_and_curves(smoke):
    for factor in (1.0, 1000.0):  # 0.4.0 reported lengths 1000 times too long
        cells = R428Fake(unit_factor=factor)._edges()
        assert smoke.pick_edge(cells)["name"] == "Edge.3"
    assert smoke.pick_edge([]) is None and smoke.pick_edge(None) is None
    assert smoke.pick_edge([{"type": "circle", "token": "edge:x", "length_mm": 99.0}]) is None
    assert smoke.pick_edge([{"type": "line", "direction": [1, 0, 0], "length_mm": 9.0, "token": "edge:x"}]) is None


def test_a_stale_token_that_is_accepted_is_a_failure(smoke, fake_run):
    run, backend = fake_run()
    current = backend._edges()[2]["token"]
    smoke.fillet_steps(run, current)  # not stale at all: the refusal cannot happen
    assert run.rows[0]["status"] == "FAIL"
    assert run.rows[0]["note"] == "expected the refusal STALE_TOPOLOGY_TOKEN, actual: the call succeeded"


def test_without_a_token_the_stale_step_is_skipped_and_a_missing_edge_is_a_fail(smoke, fake_run):
    run, backend = fake_run()
    backend._edges = lambda: [{"token": "edge:rim", "type": "circle", "index": 1}]
    smoke.fillet_steps(run, "Edge.1")
    assert _statuses(run) == [("catia_fillet", "SKIP"), ("catia_list_edges", "PASS"), ("catia_fillet", "FAIL")]
    assert "expected a straight edge parallel to Z" in run.rows[2]["note"]


def test_boss_protrudes_and_the_boolean_and_faces_match_first_principles(smoke, fake_run):
    import math

    run, backend = fake_run()
    smoke.fillet_steps(run, "edge:g2n01")
    del run.rows[:]
    smoke.boss_steps(run, None)
    assert [status for _tool, status in _statuses(run)] == ["PASS"] * 6, run.rows
    drawn = next(args for name, args in backend.calls if name == "catia_sketch_draw")
    assert drawn == {"plane": "xy", "entities": [{"type": "circle", "cx": 0.0, "cy": 0.0, "radius": 10.0}]}
    boolean = next(row for row in run.rows if row["tool"] == "catia_boolean")
    assert f"{math.pi * 100 * 20:+.1f} mm3 OK" in boolean["note"]  # +6283.2
    faces = run.rows[-1]
    assert faces["tool"] == "catia_list_faces" and faces["note"].startswith("17 faces OK")
    assert "radii 4 / 10 mm OK" in faces["note"]
    # The constants are derived, not copied from a run.
    assert smoke.FACES_AFTER_BOSS == 6 + 4 * 2 + 1 + 2
    assert smoke.BOSS_ADDED_VOLUME == pytest.approx(6283.185, abs=0.01)
    assert smoke.FILLET_VOLUME == pytest.approx(-34.336, abs=0.01)
    # The boss stays clear of the holes and inside the block's footprint.
    assert smoke.BOSS_RADIUS < smoke.HOLE_OFFSET - smoke.HOLE_RADIUS
    assert smoke.BOSS_RADIUS < min(smoke.BLOCK[0], smoke.BLOCK[1]) / 2
    assert smoke.BOSS_HEIGHT - smoke.BLOCK[2] == 20.0


def test_final_solid_check_names_expected_and_actual(smoke, fake_run):
    # No boss on the solid: the face count is the first thing reported.
    run, backend = fake_run()
    with pytest.raises(AssertionError, match=r"expected 17 faces \(.*\), actual 14"):
        smoke.check_final_solid(json.dumps(backend._answer("catia_list_faces", {})))
    # A boss whose bottom disc CATIA does not merge: accepted, and said.
    run, backend = fake_run(merge_coplanar=False)
    smoke.fillet_steps(run, None)
    smoke.boss_steps(run, None)
    assert run.rows[-1]["status"] == "PASS" and "18 faces (one more than expected" in run.rows[-1]["note"]
    # The 0.4.0 unit error on radius_mm is caught.
    run, backend = fake_run(unit_factor=1000.0)
    smoke.fillet_steps(run, None)
    smoke.boss_steps(run, None)
    assert run.rows[-1]["status"] == "FAIL"
    assert "expected radius_mm 4 on the holes and 10 on the boss, actual [4000.0, 10000.0]" in run.rows[-1]["note"]


def test_block_edge_check_catches_the_unit_error_of_the_first_live_run(smoke):
    def listing(factor):
        lengths = [60.0, 60.0, 100.0, 40.0, 100.0, 60.0, 40.0, 60.0, 100.0, 40.0, 100.0, 40.0]
        cells = [{"token": f"edge:{i}", "type": "line", "length_mm": length * factor}
                 for i, length in enumerate(lengths)]
        return json.dumps({"ok": True, "data": {"cells": cells}})

    assert smoke.check_block_edges(listing(1.0)) == "12 edges, lengths 40 / 60 / 100 mm OK"
    with pytest.raises(AssertionError, match=r"expected edge lengths .* actual \[40000.0, 60000.0, 100000.0\]"):
        smoke.check_block_edges(listing(1000.0))


def test_drawing_text_steps_use_the_name_the_add_step_returned(smoke, fake_run):
    run, _backend = fake_run()
    smoke.drawing_text_steps(run)
    assert _statuses(run) == [("catia_drawing_add_text", "PASS"), ("catia_drawing_format_text", "EYES"),
                              ("catia_drawing_edit_text", "EYES")]
    assert [row["args"].get("text_name") for row in run.rows[1:]] == ["Text 1", "Text 1"]
    assert smoke.text_name_of('{"ok": true, "data": {"name": "Text 1", "text": "x"}}') == "Text 1"
    assert smoke.text_name_of("Text 'Text 12' added") == "Text 12"
    assert smoke.text_name_of("no name here", default=None) is None


def test_drawing_text_steps_fail_loudly_without_a_name(smoke, fake_run):
    run, backend = fake_run()
    original = backend._answer
    backend._answer = lambda name, args: (
        _ok(name, {"view": "View.2"}) if name == "catia_drawing_add_text" else original(name, args)
    )
    smoke.drawing_text_steps(run)
    assert [status for _tool, status in _statuses(run)] == ["PASS", "FAIL", "FAIL"]
    assert "data.name" in run.rows[1]["note"]


def test_undo_is_a_pass_when_the_tool_verified_itself_and_eyes_otherwise(smoke):
    proof = smoke.undo_verified("features_removed", "UndoProbe")
    verified = {"ok": True, "data": {"verified": True, "changed": True,
                                     "features_removed": ["/Set_A/UndoProbe"]}}
    assert proof(json.dumps(verified)) == "verified by fingerprint: features_removed names UndoProbe"
    for data in ({"verified": False, "changed": True, "features_removed": ["/Set_A/UndoProbe"]},
                 {"verified": True, "changed": None, "features_removed": []},
                 {"verified": True, "changed": True, "features_removed": ["/Set_A/Other"]}):
        assert proof(json.dumps({"ok": True, "data": data})) is None

    class Undo:
        def __init__(self, data):
            self.data = data

        async def call(self, name, args):
            return _Result(_ok(name, self.data, modified=True))

    loop = smoke._Loop()
    try:
        for data, status in ((verified["data"], "PASS"), ({"changed": None}, "EYES")):
            run = smoke.Runner(Undo(data), loop)
            run.call("catia_undo", eyes="point UndoProbe disappeared from the tree", verified_by=proof)
            assert run.rows[0]["status"] == status
    finally:
        loop.stop()
    assert run.rows[0]["eyes"] == "point UndoProbe disappeared from the tree"


def test_eyes_rows_are_asked_and_come_back_answered(smoke, capsys):
    rows = [
        {"tool": "catia_set_view", "status": "EYES", "ok": True, "note": "check in CATIA: front", "eyes": "front view"},
        {"tool": "catia_pad", "status": "PASS", "ok": True, "note": ""},
        {"tool": "catia_drawing_format_text", "status": "EYES", "ok": True, "note": "", "eyes": "only 'smoke' framed"},
        {"tool": "catia_drawing_edit_text", "status": "EYES", "ok": True, "note": "", "eyes": "frame kept"},
        {"tool": "catia_undo", "status": "EYES", "ok": True, "note": "", "eyes": "point gone"},
    ]
    answers = iter(["y", "n frame is on <moke>;", "", "looks odd"])
    prompts: list[str] = []

    def ask(prompt: str) -> str:
        prompts.append(prompt)
        return next(answers)

    summary = smoke.ask_eyes(rows, ask)
    assert summary == {"asked": True, "rows": 4, "confirmed": 1, "rejected": 1, "unanswered": 2}
    assert [row["status"] for row in rows] == ["PASS", "PASS", "FAIL", "EYES", "EYES"]
    assert rows[0]["operator"] == {"answer": "yes", "remark": ""}
    assert rows[2]["operator"] == {"answer": "no", "remark": "frame is on moke"}
    assert rows[2]["note"] == "expected: only 'smoke' framed; operator saw: frame is on moke"
    assert rows[4]["operator"] == {"answer": "unanswered", "remark": "looks odd"}
    assert "1/4 catia_set_view: front view?" in prompts[0]
    assert "operator" not in rows[1]
    assert smoke.ask_eyes([rows[1]], ask) == {"asked": False, "rows": 0, "confirmed": 0,
                                               "rejected": 0, "unanswered": 0}
    # Never in a mock run, with --no-ask, or without a terminal (the test runner).
    assert smoke.can_ask(no_ask=False, mock=True) is False
    assert smoke.can_ask(no_ask=True, mock=False) is False


def test_report_header_takes_only_version_fields_from_health(smoke):
    health = {"service": "catia-mcp", "version": "9.9.9", "commit": "0123456789abcdef0123",
              "toolset": "core", "tools": 5, "tools_listed": 3, "log": "C:/Users/jane.doe/log.txt",
              "catia": {"caption": "site caption"}, "pid": 1}
    assert smoke.pick_server_info(health) == {"version": "9.9.9", "commit": "0123456789abcdef0123",
                                             "toolset": "core", "tools": 5, "tools_listed": 3}
    assert smoke.pick_server_info(None) == {}
    assert smoke.health_url("http://127.0.0.1:8765/mcp") == "http://127.0.0.1:8765/health"
    # The scrubber leaves the header alone (a commit hash is not a digit run).
    report = {"server": {"commit": "12345678901234abcdef"}, "script": {"version": 2}, "results": []}
    assert smoke.scrub_report(report, keep=())["server"] == {"commit": "12345678901234abcdef"}


def test_listing_rows_carry_the_per_phase_timing_in_their_note(smoke):
    """A long listing is cut before its diagnostics: the phases of the
    server's 'topology_timing' entry are kept in the note instead."""
    body = {
        "ok": True, "code": "OK", "data": {"cells": [{"type": "plane"}] * 6},
        "diagnostics": [
            {"kind": "timing", "elapsed_ms": 900.0},
            {
                "kind": "topology_timing", "cached": False, "search_ms": 700.5, "enumerate_ms": 20.0,
                "describe_ms": 150.0, "unit_check_ms": 25.0, "total_ms": 895.5,
                "length_unit": {"raw_unit": "mm", "verified": True},
            },
        ],
    }
    check = smoke.with_timing(smoke.check_face_count(6, "a block has 6 faces"))
    note = check(json.dumps(body))
    assert note.startswith("6 faces OK; timing: search 700.5 ms, enumerate 20 ms, describe 150 ms")
    assert "unit_check 25 ms" in note and "total 895.5 ms" in note
    assert note.endswith("length unit raw mm cross-checked")
    # An older server has no such entry: the note is the check's own.
    del body["diagnostics"][1]
    assert check(json.dumps(body)) == "6 faces OK"
    # A failing postcondition still fails.
    body["data"]["cells"] = body["data"]["cells"][:5]
    with pytest.raises(AssertionError, match="expected 6 faces"):
        check(json.dumps(body))
