"""Tool discovery and batching.

MCP clients can only call tools the server lists, and the default list
(CATIA_MCP_TOOLSET=core) is deliberately small. These two tools reach
everything else:

- catia_find_tools searches every registered tool (listed or not) and
  returns names, descriptions and full input schemas.
- catia_batch runs an ordered list of {tool, arguments} steps in one MCP
  call. Each step goes through the same pipeline as a direct call (schema
  validation, session health, write guard), so it is both the way to call
  an unlisted tool and the way to cut round trips.

The module never touches COM itself. catia_find_tools runs off the CATIA
worker; catia_batch runs on it when any step needs CATIA.
"""

from __future__ import annotations

import re
from typing import Any

from catia_mcp.errors import InvalidArgument
from catia_mcp.results import operation_result

MAX_BATCH_STEPS = 50
BATCH = "catia_batch"
FIND = "catia_find_tools"

_READ_ONLY = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}


def _first_sentence(text: str, limit: int = 160) -> str:
    text = " ".join(str(text or "").split())
    cut = re.search(r"(?<=[.!?])\s", text)
    short = text[: cut.start()] if cut else text
    return short if len(short) <= limit else short[: limit - 3] + "..."


class MetaTools:
    """catia_find_tools and catia_batch."""

    uses_com = False
    # catia_batch runs on the CATIA worker when a step needs COM.
    USES_COM = (BATCH,)
    CORE = (FIND, BATCH)
    # The batch itself needs no CATIA and writes nothing: its steps attach
    # and are guarded one by one.
    NO_AUTO_CONNECT = (BATCH,)
    GUARD_EXEMPT = (BATCH,)

    def __init__(self, connection: Any = None, runtime: Any = None) -> None:
        self.conn = connection
        self.runtime = runtime

    @classmethod
    def from_server(cls, server: Any) -> MetaTools:
        return cls(server.connection, server)

    def get_tool_definitions(self) -> list[dict[str, Any]]:
        return [
            {
                "name": FIND,
                "description": (
                    "Search ALL tools of this server, including the ones not in the "
                    "listed toolset, by keyword or regular expression over names and "
                    "descriptions. Returns each match's name, description, hints and "
                    "full input schema, grouped by module. Call a tool you found "
                    "through catia_batch (any tool, listed or not). Without query and "
                    "module it returns the catalogue: every module with its tool names. "
                    "Answers while CATIA is busy or closed."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": (
                                "Space-separated keywords (every one must occur in the "
                                "name or description, case-insensitive), or a regular "
                                "expression when regex=true. Example: 'sketch circle'."
                            ),
                        },
                        "regex": {
                            "type": "boolean",
                            "description": "Treat query as a regular expression (default false)",
                            "default": False,
                        },
                        "module": {
                            "type": "string",
                            "description": (
                                "Only tools of this module (name from the catalogue, "
                                "case-insensitive substring, e.g. 'sketcher')"
                            ),
                        },
                        "include_schemas": {
                            "type": "boolean",
                            "description": "Include each match's input schema (default true)",
                            "default": True,
                        },
                        "max_results": {
                            "type": "integer",
                            "description": "Maximum matches returned (default 15)",
                            "default": 15,
                            "minimum": 1,
                            "maximum": 100,
                        },
                    },
                    "additionalProperties": False,
                },
                "annotations": {"title": "Find tools", **_READ_ONLY},
            },
            {
                "name": BATCH,
                "description": (
                    "Run an ordered list of tool calls in ONE request: "
                    "steps=[{tool, arguments}, ...]. Any tool of this server may be a "
                    "step, including tools that are not listed (find them with "
                    "catia_find_tools). Every step is validated, health-checked and "
                    "write-guarded exactly like a direct call; CATIA is probed once and "
                    "the write target is read once per target for the whole batch. "
                    "Stops at the first failing step unless stop_on_error=false; steps "
                    "after a stop are reported as skipped and were not run. Returns one "
                    "result per step (ok, code, message, data, modified). Not atomic: "
                    "steps already done stay done. A step may not be catia_batch."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "steps": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": MAX_BATCH_STEPS,
                            "description": "Tool calls, run in this order",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "tool": {"type": "string", "description": "Tool name"},
                                    "arguments": {
                                        "type": "object",
                                        "description": "That tool's arguments (default {})",
                                    },
                                },
                                "required": ["tool"],
                                "additionalProperties": False,
                            },
                        },
                        "stop_on_error": {
                            "type": "boolean",
                            "description": (
                                "Stop at the first failing step (default true). With "
                                "false every step runs regardless of earlier failures."
                            ),
                            "default": True,
                        },
                        "steps_target_id": {
                            "type": "string",
                            "description": (
                                "Applied as target_id to every write-guarded step that "
                                "does not set its own: PLM_ExternalID or exact title of "
                                "the document the batch must modify. A guarded step is "
                                "refused (TARGET_MISMATCH) if another window is in front."
                            ),
                        },
                        "final_screenshot": {
                            "type": "boolean",
                            "description": (
                                "Append a catia_screenshot of the view after the last "
                                "step that ran (default false)"
                            ),
                            "default": False,
                        },
                    },
                    "required": ["steps"],
                    "additionalProperties": False,
                },
                "annotations": {
                    "title": "Run a batch of tool calls",
                    "readOnlyHint": False,
                    "destructiveHint": True,
                    "idempotentHint": False,
                    "openWorldHint": False,
                },
            },
        ]

    def execute(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        if self.runtime is None:
            raise InvalidArgument(f"{tool_name} needs the server runtime; it is not attached.")
        match tool_name:
            case "catia_find_tools":
                return self._find(arguments)
            case "catia_batch":
                return self._batch(arguments)
            case _:
                raise ValueError(f"Unknown tool: {tool_name}")

    # ── catia_find_tools ──

    def _find(self, args: dict[str, Any]) -> dict[str, Any]:
        catalog: list[dict[str, Any]] = self.runtime.tool_catalog()
        query = str(args.get("query") or "").strip()
        module = str(args.get("module") or "").strip().lower()
        include_schemas = args.get("include_schemas", True) is not False
        limit = int(args.get("max_results", 15))
        if module:
            catalog = [tool for tool in catalog if module in tool["module"].lower()]
            if not catalog:
                names = sorted({tool["module"] for tool in self.runtime.tool_catalog()})
                raise InvalidArgument(
                    f"No module matches '{args.get('module')}'. Modules: {', '.join(names)}."
                )
        if not query and not module:
            groups: dict[str, list[str]] = {}
            for tool in catalog:
                groups.setdefault(tool["module"], []).append(tool["name"])
            return operation_result(
                tool=FIND,
                ok=True,
                code="OK",
                message=(
                    f"{len(catalog)} tools in {len(groups)} modules. Search with query "
                    "or pass module to get schemas."
                ),
                data={
                    "total": len(catalog),
                    "listed": sum(1 for tool in catalog if tool["listed"]),
                    "toolset": self.runtime.toolset,
                    "modules": [
                        {"module": name, "tools": tools} for name, tools in groups.items()
                    ],
                },
                modified=False,
            )
        scored = self._score(catalog, query, bool(args.get("regex")))
        total = len(scored)
        shown = scored[:limit]
        groups_out: dict[str, list[dict[str, Any]]] = {}
        for tool in shown:
            entry: dict[str, Any] = {
                "name": tool["name"],
                "description": tool["description"]
                if include_schemas
                else _first_sentence(tool["description"]),
                "listed": tool["listed"],
                "read_only": tool["read_only"],
                "write_guarded": tool["guarded"],
                "needs_catia": tool["uses_com"],
            }
            if include_schemas:
                entry["inputSchema"] = tool["inputSchema"]
            groups_out.setdefault(tool["module"], []).append(entry)
        if total == 0:
            message = f"No tool matches '{query}'. Try fewer or other keywords."
        else:
            message = f"{total} tool(s) match" + (
                f"; showing the best {len(shown)}." if total > len(shown) else "."
            ) + " Call them directly when listed, otherwise through catia_batch."
        return operation_result(
            tool=FIND,
            ok=True,
            code="OK",
            message=message,
            data={
                "query": query or None,
                "total": total,
                "returned": len(shown),
                "truncated": total > len(shown),
                "modules": [
                    {"module": name, "tools": tools} for name, tools in groups_out.items()
                ],
            },
            modified=False,
        )

    @staticmethod
    def _score(catalog: list[dict[str, Any]], query: str, regex: bool) -> list[dict[str, Any]]:
        """Matches, best first: name hits outrank description hits; the
        registration order breaks ties."""
        if not query:
            return list(catalog)
        ranked: list[tuple[int, int, dict[str, Any]]] = []
        if regex:
            try:
                pattern = re.compile(query, re.IGNORECASE)
            except re.error as error:
                raise InvalidArgument(f"query is not a valid regular expression: {error}") from error
            for index, tool in enumerate(catalog):
                if pattern.search(tool["name"]):
                    ranked.append((0, index, tool))
                elif pattern.search(tool["description"]):
                    ranked.append((1, index, tool))
        else:
            words = [word for word in re.split(r"[\s,]+", query.lower()) if word]
            for index, tool in enumerate(catalog):
                name = tool["name"].lower()
                text = tool["description"].lower()
                if not all(word in name or word in text for word in words):
                    continue
                misses = sum(1 for word in words if word not in name)
                ranked.append((misses, index, tool))
        ranked.sort(key=lambda item: (item[0], item[1]))
        return [tool for _, _, tool in ranked]

    # ── catia_batch ──

    def _batch(self, args: dict[str, Any]) -> Any:
        steps = args.get("steps") or []
        stop_on_error = args.get("stop_on_error", True) is not False
        target_id = args.get("steps_target_id")
        for index, step in enumerate(steps):
            if step.get("tool") == BATCH:
                raise InvalidArgument(
                    f"steps[{index}]: catia_batch cannot be nested. Nothing was run."
                )
        reports: list[dict[str, Any]] = []
        extra_content: list[Any] = []
        failed: list[int] = []
        modified: bool | None = False
        stopped_at: int | None = None
        for index, step in enumerate(steps):
            name = step["tool"]
            if stopped_at is not None:
                reports.append(
                    {"index": index, "tool": name, "ok": None, "code": "SKIPPED",
                     "message": f"Not run: step {stopped_at} failed.", "modified": False}
                )
                continue
            report, content = self.runtime.run_batch_step(
                index, name, dict(step.get("arguments") or {}), target_id
            )
            reports.append(report)
            extra_content.extend(content)
            step_modified = report.get("modified")
            if step_modified is None:
                modified = None
            elif step_modified and modified is not None:
                modified = True
            if report.get("ok") is not True:
                failed.append(index)
                if stop_on_error:
                    stopped_at = index
        warnings: list[str] = []
        if args.get("final_screenshot"):
            report, content = self.runtime.run_batch_step(
                len(steps), "catia_screenshot", {}, None
            )
            if report.get("ok") is True and content:
                extra_content.extend(content)
            else:
                warnings.append(f"final_screenshot failed: {report.get('message')}")
        ran = sum(1 for report in reports if report["code"] != "SKIPPED")
        if not failed:
            ok, code = True, "OK"
            message = f"All {ran} step(s) succeeded."
        elif stop_on_error:
            ok, code = False, "BATCH_STEP_FAILED"
            first = reports[failed[0]]
            message = (
                f"Step {failed[0]} ({first['tool']}) failed with {first['code']}: "
                f"{first['message']} {failed[0]} earlier step(s) were applied and stay "
                f"applied; {len(steps) - ran} later step(s) were not run."
            )
        else:
            ok, code = False, "BATCH_PARTIAL"
            message = (
                f"{len(failed)} of {ran} step(s) failed (steps {failed}); the others "
                "were applied."
            )
        envelope = operation_result(
            tool=BATCH,
            ok=ok,
            code=code,
            message=message,
            data={
                "steps": reports,
                "steps_total": len(steps),
                "steps_run": ran,
                "steps_failed": failed,
                "stopped_at": stopped_at,
            },
            modified=modified,
            warnings=warnings,
        )
        if extra_content:
            return self.runtime.envelope_with_content(envelope, extra_content)
        return envelope
