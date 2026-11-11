"""Per-tool latency of the CATIA MCP server, measured through its HTTP service.

"As fast as Fusion" needs a number. This script times, as an MCP client sees
them (request sent to result received):

  - catia_new_part (the scratch part: on 3DEXPERIENCE this creates content
    in the database session and is by far the slowest call);
  - cheap reads: catia_status, catia_get_model_state, catia_list_features;
  - catia_screenshot (image returned in the result);
  - catia_list_faces / catia_list_edges on a 100 x 60 x 40 block: the FIRST
    listing after the solid changed, then repeated listings;
  - the same 20-line sketch drawn three ways:
      A. 20 separate catia_sketch_line calls (plus create / close),
      B. one catia_sketch_draw call with 20 entities,
      C. one catia_batch call wrapping the 22 single steps.

Measured on R428 SP6 through the HTTP service (2026-11-10, server 0.4.0):
catia_status 67 ms, catia_get_model_state 142 ms, catia_list_features 52 ms,
catia_screenshot 261 ms; the 20-line sketch took 1216 ms as single calls,
286 ms as one catia_sketch_draw (4.3x) and 716 ms as one catia_batch (1.7x).
The smoke run of the same day saw catia_new_part take 38 s and the first
catia_list_faces 8 s, which is why both are rows here now.

It prints a table and can write the numbers to JSON. Tools a server build
does not have are reported as "n/a", so it runs against older servers.

What it changes: the sketch scenarios need a part, so the script creates one
NEW, UNSAVED scratch part ("MCP_Bench_<time>"), pads one block and draws
three sketches in it. It never saves and never touches other content. Close the scratch part
without saving afterwards. --read-only skips that and times only the reads,
against whatever is active.

Usage (Windows PowerShell, service running: catia-mcp status):
    & "$env:APPDATA\\uv\\tools\\catia-v5-mcp-server\\Scripts\\python.exe" bench_latency.py
    ... bench_latency.py --url http://127.0.0.1:8765/mcp --repeat 20
    ... bench_latency.py --read-only
    ... bench_latency.py --plm-type 3DShape        (no 3D Part licence)
    ... bench_latency.py --report bench_latency.json
    ... bench_latency.py --mock      (offline self-test: the fake session, in-process;
                                      measures the server's own overhead, not CATIA)

live_smoke_test.py must sit in the same folder (it provides the MCP client).
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from typing import Any

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    from live_smoke_test import (
        InProcess,
        OverHttp,
        _Loop,
        _text_of,
        build_sketch_draw_args,
        find_tool_schema,
    )
except ImportError as error:  # pragma: no cover - depends on how the file was fetched
    raise SystemExit(
        "bench_latency.py needs live_smoke_test.py in the same folder "
        f"(download both from scripts/). {error}"
    ) from error

DEFAULT_URL = "http://127.0.0.1:8765/mcp"
LINES = 20


def zigzag(count: int = LINES) -> list[tuple[float, float, float, float]]:
    """`count` connected line segments (an open zigzag), in mm."""
    return [(5.0 * i, 10.0 * (i % 2), 5.0 * (i + 1), 10.0 * ((i + 1) % 2)) for i in range(count)]


def percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = fraction * (len(ordered) - 1)
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


class Bench:
    def __init__(self, backend: Any, loop: Any) -> None:
        self.backend = backend
        self.loop = loop
        self.rows: list[dict[str, Any]] = []
        self._schemas: dict[str, dict[str, Any]] | None = None

    # ── calls ──

    def call(self, name: str, args: dict[str, Any] | None = None) -> tuple[float, bool, str | None, str]:
        """(milliseconds, ok, failure code, text) of one tool call."""
        started = time.perf_counter()
        try:
            result = self.loop.run(self.backend.call(name, args or {}))
        except Exception as error:  # noqa: BLE001 -- a transport failure is a failed sample
            return (time.perf_counter() - started) * 1000.0, False, type(error).__name__, str(error)
        elapsed = (time.perf_counter() - started) * 1000.0
        text = _text_of(result)
        code = None
        if result.isError:
            code = (result.structuredContent or {}).get("code")
            if code is None:
                try:
                    code = json.loads(text).get("code")
                except (ValueError, AttributeError):
                    code = "ERROR"
        return elapsed, not result.isError, code, text

    def schema(self, name: str) -> dict[str, Any] | None:
        if self._schemas is None:
            try:
                self._schemas = self.loop.run(self.backend.schemas(), timeout=60)
            except Exception:  # noqa: BLE001 -- treated as "no schema known"
                self._schemas = {}
        if name in self._schemas:
            return self._schemas[name]
        _ms, ok, _code, text = self.call("catia_find_tools", {"query": name, "include_schemas": True})
        if not ok:
            return None
        try:
            found = find_tool_schema(json.loads(text), name)
        except ValueError:
            return None
        if found is not None:
            self._schemas[name] = found
        return found

    # ── rows ──

    def record(
        self,
        scenario: str,
        samples: list[float],
        *,
        mcp_calls: int,
        entities: int | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        row: dict[str, Any] = {
            "scenario": scenario,
            "runs": len(samples),
            "mcp_calls_per_run": mcp_calls,
            "entities": entities,
            "note": note,
        }
        if samples:
            row.update(
                mean_ms=round(statistics.fmean(samples), 1),
                p50_ms=round(percentile(samples, 0.5), 1),
                p95_ms=round(percentile(samples, 0.95), 1),
                min_ms=round(min(samples), 1),
                max_ms=round(max(samples), 1),
            )
            if entities:
                row["ms_per_entity"] = round(statistics.fmean(samples) / entities, 1)
        self.rows.append(row)
        return row

    def not_available(self, scenario: str, why: str) -> None:
        self.rows.append({"scenario": scenario, "runs": 0, "mcp_calls_per_run": 0,
                          "entities": None, "note": f"n/a: {why}"})

    def repeat(self, scenario: str, name: str, args: dict[str, Any], count: int, warmup: int = 1) -> None:
        """Time `count` calls of one tool after `warmup` untimed calls."""
        for _ in range(warmup):
            _ms, ok, code, _text = self.call(name, args)
            if not ok:
                reason = "tool not in this server build" if code == "UNKNOWN_TOOL" else f"failed: {code}"
                self.not_available(scenario, reason)
                return
        samples = []
        failures = 0
        for _ in range(count):
            ms, ok, _code, _text = self.call(name, args)
            if ok:
                samples.append(ms)
            else:
                failures += 1
        note = f"{failures} call(s) failed" if failures else ""
        if samples:
            self.record(scenario, samples, mcp_calls=1, note=note)
        else:
            self.not_available(scenario, "every call failed")

    def once(self, scenario: str, name: str, args: dict[str, Any], note: str = "") -> bool:
        """Time ONE call (a cold or one-off cost that a warm-up would hide)."""
        ms, ok, code, text = self.call(name, args)
        if not ok:
            reason = "tool not in this server build" if code == "UNKNOWN_TOOL" else f"failed: {code}"
            if code != "UNKNOWN_TOOL":
                print(f"{name} failed ({code}): {text[:300]}")
            self.not_available(scenario, reason)
            return False
        self.record(scenario, [ms], mcp_calls=1, note=note)
        return True

    # ── topology listings ──

    def topology(self, count: int) -> None:
        """catia_list_faces / catia_list_edges on a fresh 100 x 60 x 40 block:
        the first listing after the shape changed (the server has nothing
        cached for that solid), then `count` repeats."""
        built = True
        for name, args in (
            ("catia_create_sketch", {"plane": "xy"}),
            ("catia_sketch_centered_rectangle", {"width": 100.0, "height": 60.0}),
            ("catia_close_sketch", {}),
            ("catia_pad", {"height": 40.0}),
        ):
            _ms, ok, code, text = self.call(name, args)
            if not ok:
                print(f"{name} failed ({code}): {text[:300]}")
                if name != "catia_close_sketch":
                    self.call("catia_close_sketch")
                built = False
                break
        for tool in ("catia_list_faces", "catia_list_edges"):
            first = f"{tool} (first call on a new solid)"
            if not built:
                self.not_available(first, "could not build the block")
                self.not_available(tool, "could not build the block")
                continue
            if self.once(first, tool, {}, note="cold"):
                self.repeat(tool, tool, {}, count, warmup=0)
            else:
                self.not_available(tool, "the first call failed")

    # ── sketch scenarios ──

    def sketch_single_calls(self, lines: list[tuple[float, float, float, float]]) -> None:
        total = 0.0
        per_line: list[float] = []
        ms, ok, code, _ = self.call("catia_create_sketch", {"plane": "xy"})
        if not ok:
            self.not_available("sketch A: single calls", f"catia_create_sketch failed: {code}")
            return
        total += ms
        for x1, y1, x2, y2 in lines:
            ms, ok, code, _ = self.call("catia_sketch_line", {"x1": x1, "y1": y1, "x2": x2, "y2": y2})
            if not ok:
                self.call("catia_close_sketch")
                self.not_available("sketch A: single calls", f"catia_sketch_line failed: {code}")
                return
            total += ms
            per_line.append(ms)
        ms, _ok, _code, _ = self.call("catia_close_sketch")
        total += ms
        self.record(
            f"sketch A: {len(lines)} catia_sketch_line calls (+create, close)",
            [total],
            mcp_calls=len(lines) + 2,
            entities=len(lines),
            note=f"one line: p50 {percentile(per_line, 0.5):.1f} ms",
        )

    def sketch_draw(self, lines: list[tuple[float, float, float, float]], override: Any) -> None:
        scenario = f"sketch B: one catia_sketch_draw ({len(lines)} entities)"
        schema = self.schema("catia_sketch_draw")
        if schema is None:
            self.not_available(scenario, "tool not in this server build")
            return
        args = override or build_sketch_draw_args(schema, [("line", line) for line in lines], "xy")
        if args is None:
            self.not_available(scenario, "cannot build its arguments from its schema; pass --sketch-draw-args")
            return
        total = 0.0
        calls = 1
        if "plane" not in (schema.get("properties") or {}):
            ms, ok, code, _ = self.call("catia_create_sketch", {"plane": "xy"})
            if not ok:
                self.not_available(scenario, f"catia_create_sketch failed: {code}")
                return
            total += ms
            calls += 1
        ms, ok, code, text = self.call("catia_sketch_draw", args)
        total += ms
        # Not timed: leave no sketch in edition whatever the tool did.
        self.call("catia_close_sketch")
        if not ok:
            print(f"catia_sketch_draw failed ({code}): {text[:400]}")
            self.not_available(scenario, f"failed: {code}")
            return
        self.record(scenario, [total], mcp_calls=calls, entities=len(lines))

    def sketch_batch(self, lines: list[tuple[float, float, float, float]]) -> None:
        scenario = f"sketch C: one catia_batch ({len(lines) + 2} steps)"
        steps: list[dict[str, Any]] = [{"tool": "catia_create_sketch", "arguments": {"plane": "xy"}}]
        steps += [
            {"tool": "catia_sketch_line", "arguments": {"x1": x1, "y1": y1, "x2": x2, "y2": y2}}
            for x1, y1, x2, y2 in lines
        ]
        steps.append({"tool": "catia_close_sketch", "arguments": {}})
        ms, ok, code, text = self.call("catia_batch", {"steps": steps})
        if not ok:
            reason = "tool not in this server build" if code == "UNKNOWN_TOOL" else f"failed: {code}"
            if code != "UNKNOWN_TOOL":
                print(f"catia_batch failed ({code}): {text[:400]}")
            self.call("catia_close_sketch")
            self.not_available(scenario, reason)
            return
        self.record(scenario, [ms], mcp_calls=1, entities=len(lines))


def table(rows: list[dict[str, Any]]) -> str:
    headers = ["scenario", "runs", "calls", "mean ms", "p50 ms", "p95 ms", "ms/entity", "note"]
    body = []
    for row in rows:
        def cell(key: str, row: dict[str, Any] = row) -> str:
            value = row.get(key)
            return "-" if value is None else f"{value:.1f}" if isinstance(value, float) else str(value)

        body.append([
            row["scenario"], str(row["runs"]), str(row["mcp_calls_per_run"]),
            cell("mean_ms"), cell("p50_ms"), cell("p95_ms"), cell("ms_per_entity"), row.get("note", ""),
        ])
    widths = [max(len(headers[i]), *(len(line[i]) for line in body)) if body else len(headers[i])
              for i in range(len(headers))]
    widths[-1] = len(headers[-1])

    def fmt(line: list[str]) -> str:
        cells = [line[0].ljust(widths[0])] + [line[i].rjust(widths[i]) for i in range(1, 7)] + [line[7]]
        return "  ".join(cells).rstrip()

    return "\n".join([fmt(headers), "-" * (sum(widths) + 2 * 7), *(fmt(line) for line in body)])


def speedups(rows: list[dict[str, Any]]) -> list[str]:
    """How much faster B and C are than A, when all were measured."""
    by_letter = {row["scenario"][7]: row for row in rows if row["scenario"].startswith("sketch ")}
    base = by_letter.get("A", {}).get("mean_ms")
    lines = []
    for letter, label in (("B", "catia_sketch_draw"), ("C", "catia_batch")):
        value = by_letter.get(letter, {}).get("mean_ms")
        if base and value:
            lines.append(f"{label}: {base / value:.1f}x faster than {LINES} single calls "
                         f"({base:.0f} ms -> {value:.0f} ms)")
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--url", default=DEFAULT_URL, help=f"service URL (default {DEFAULT_URL})")
    parser.add_argument("--token", default=os.environ.get("CATIA_MCP_TOKEN"), help="bearer token")
    parser.add_argument("--repeat", type=int, default=10, help="timed calls per read tool (default 10)")
    parser.add_argument("--screenshots", type=int, default=3, help="timed screenshots (default 3)")
    parser.add_argument("--read-only", action="store_true", help="skip the sketch scenarios; create nothing")
    parser.add_argument("--plm-type", choices=["auto", "3DPart", "3DShape"], default="auto",
                        help="3DEXPERIENCE: type of the scratch part")
    parser.add_argument("--sketch-draw-args", help="JSON file with the catia_sketch_draw arguments")
    parser.add_argument("--report", help="also write the numbers to this JSON file")
    parser.add_argument("--mock", action="store_true",
                        help="in-process against the offline fake session (server overhead only)")
    args = parser.parse_args(argv)
    if args.repeat < 1 or args.screenshots < 0:
        parser.error("--repeat must be at least 1 and --screenshots at least 0")
    override = None
    if args.sketch_draw_args:
        with open(args.sketch_draw_args, encoding="utf-8") as handle:
            override = json.load(handle)

    loop = _Loop()
    backend = InProcess("auto", True) if args.mock else OverHttp(args.url, args.token)
    try:
        loop.run(backend.open(), timeout=60)
    except Exception as error:  # noqa: BLE001 -- reported to the user
        print(f"Cannot reach {args.url}: {type(error).__name__}: {error}")
        print("Is the service running? Check with: catia-mcp status")
        loop.stop()
        return 2
    bench = Bench(backend, loop)
    created = None
    try:
        _ms, ok, code, text = bench.call("catia_status")
        if not ok:
            print(f"catia_status failed ({code}): {text[:300]}")
            return 2
        if not args.read_only:
            created = f"MCP_Bench_{time.strftime('%Y%m%d_%H%M%S')}"
            part_args: dict[str, Any] = {"name": created}
            if args.plm_type != "auto":
                part_args["plm_type"] = args.plm_type
            ms, ok, code, text = bench.call("catia_new_part", part_args)
            if not ok:
                print(f"Cannot create the scratch part ({code}): {text[:300]}")
                print("Run with --read-only to time the read tools only.")
                return 3
            bench.record("catia_new_part (scratch part)", [ms], mcp_calls=1, note="one call")
        bench.repeat("catia_status", "catia_status", {}, args.repeat)
        bench.repeat("catia_get_model_state", "catia_get_model_state", {}, args.repeat)
        bench.repeat("catia_list_features", "catia_list_features", {}, args.repeat)
        if args.screenshots:
            bench.repeat("catia_screenshot (image returned)", "catia_screenshot", {}, args.screenshots)
        if not args.read_only:
            bench.topology(args.repeat)
            lines = zigzag()
            bench.sketch_single_calls(lines)
            bench.sketch_draw(lines, override)
            bench.sketch_batch(lines)
    finally:
        try:
            loop.run(backend.close(), timeout=30)
        except Exception as error:  # noqa: BLE001 -- nothing left to do with it
            print(f"(closing the {backend.mode} backend failed: {error})")
        loop.stop()

    print()
    print(f"Mode: {backend.mode}" + ("" if args.mock else f" at {args.url}"))
    if args.mock:
        print("MOCK RUN: these numbers are the server's own overhead, not CATIA latency.")
    print(table(bench.rows))
    for line in speedups(bench.rows):
        print(line)
    if created:
        print(f"\nScratch part '{created}' is open and unsaved: close it WITHOUT saving.")
    if args.report:
        report = {
            "bench": "bench_latency",
            "version": 2,
            "date": time.strftime("%Y-%m-%d"),
            "mode": backend.mode,
            "mock": bool(args.mock),
            "lines_per_sketch": LINES,
            "rows": bench.rows,
            "speedups": speedups(bench.rows),
        }
        with open(args.report, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2)
        print(f"Numbers written to: {os.path.abspath(args.report)} (timings only; no titles or ids)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
