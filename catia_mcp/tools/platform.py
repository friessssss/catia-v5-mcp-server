"""3DEXPERIENCE platform tools: PLM data over the platform's web services.

Pure HTTP: these tools never touch COM, so they answer while CATIA is busy,
showing a dialog, or not running at all. They need the platform settings
(CATIA_MCP_3DX_* environment variables) and a password stored with
`catia-mcp platform-login`; the password is never a tool argument.

Every result that can be incomplete says so: `truncated`, `missing`,
`unresolved`, `filtered_out_types` and warnings. The platform's usual
failure mode is HTTP 200 with less data, so nothing here treats a short
answer as a complete one.

Nothing in this module has been run against a live platform from this code
base; see docs/platform.md for what the source notes verified.
"""

from __future__ import annotations

import json
import posixpath
import re
import time
from pathlib import Path
from typing import Any

from catia_mcp import guard
from catia_mcp.errors import AmbiguousTarget, InvalidArgument, ObjectNotFound
from catia_mcp.platform import bom, configuration, derived, dseng, fedsearch, internal
from catia_mcp.platform.client import PlatformClient
from catia_mcp.platform.credentials import MASK
from catia_mcp.platform.dseng import Structure
from catia_mcp.platform.errors import PlatformHTTPError, PlatformReadOnly
from catia_mcp.platform.util import safe_id
from catia_mcp.results import operation_result

STRUCTURE_TTL_S = 300.0
STRUCTURE_CACHE_SIZE = 4
READONLY_HINT = (
    "Platform writes are switched off (CATIA_MCP_3DX_READONLY is on, the default). Set "
    "CATIA_MCP_3DX_READONLY=0 in the catia-mcp service environment and restart it to allow "
    "them."
)
CONFIG_ACCURACY = (
    "Configuration-filtered structures use an undocumented UI service. Measured against "
    "the native export in the source notes: part presence was close but not exact, and "
    "occurrence counts matched for about 81% of part numbers. Verify quantities that matter."
)
_BLOCKED_REQUEST_PATHS = ("/resources/v1/application/csrf",)
_BAD_PATH = re.compile(r"[\s\\?#@%;]|\.\.|//|[\x00-\x1f]")
# One path segment of catia_platform_request: an allow-list, so nothing an
# HTTP stack or server rewrites ('.', '..', ';params', encodings) gets through.
_PATH_SEGMENT = re.compile(r"[A-Za-z0-9_.:$~+\-]+")
# Response fields that carry a CSRF/session token, by key and by the
# {"name": "ENO_CSRF_TOKEN", "value": ...} shape 3DSpace uses.
_TOKEN_KEY = re.compile(r"(?i)^(eno_csrf_token|csrf|csrftoken|securitytoken)$")
_TOKEN_NAME = re.compile(r"(?i)^(eno_csrf_token|securitytoken)$")
_TOKEN_TEXT = (
    # "csrf": {... "value": "<token>"   (the key first, the object after it)
    re.compile(
        r'(?is)("(?:eno_csrf_token|csrf|csrftoken|securitytoken)"\s*:\s*\{[^{}]*?'
        r'"value"\s*:\s*")[^"]*'
    ),
    # "name": "ENO_CSRF_TOKEN", ... "value": "<token>"
    re.compile(
        r'(?is)("name"\s*:\s*"(?:eno_csrf_token|securitytoken)"[^{}]*?"value"\s*:\s*")[^"]*'
    ),
    # "value": "<token>", ... "name": "ENO_CSRF_TOKEN"
    re.compile(
        r'(?is)("value"\s*:\s*")[^"]*("[^{}]*?"name"\s*:\s*"(?:eno_csrf_token|securitytoken)")'
    ),
)


def _mask_token_text(text: str) -> str:
    """Mask CSRF/session token values in response text that was not parsed."""
    for pattern in _TOKEN_TEXT:
        text = pattern.sub(
            lambda m: m.group(1) + MASK + (m.group(2) if m.lastindex == 2 else ""), text
        )
    return text


_TARGET = {
    "id": {
        "type": "string",
        "description": "Physical id of the engineering item (32 hex characters).",
    },
    "name": {
        "type": "string",
        "description": "Exact item name (PLM_ExternalID). Names repeat across revisions.",
    },
    "ein": {
        "type": "string",
        "description": "Enterprise Item Number (part number). Leading zeros are ignored.",
    },
    "revision": {
        "type": "string",
        "description": "Revision to pick when name or ein matches several objects.",
    },
}
_CONFIGURATION = {
    "type": "object",
    "description": (
        "Filter the structure to one Model Version (evolution effectivity). Switches to the "
        "internal expand service. Get model_id from catia_platform_configurations "
        "action=context and versions from action=versions."
    ),
    "properties": {
        "model_id": {"type": "string", "description": "Physical id of the Model."},
        "version": {
            "type": "string",
            "description": "Model version: its code, 'label-code', or label.",
        },
        "model_name": {
            "type": "string",
            "description": "Name of the Model; read from the platform when omitted.",
        },
    },
    "required": ["model_id", "version"],
    "additionalProperties": False,
}
_TYPES = {
    "type": "array",
    "items": {"type": "string"},
    "description": (
        "Object types to keep. This is an ALLOWLIST: any other type is dropped together "
        "with everything beneath it. Default: VPMReference, ElectricalGeometry, "
        "ElectricalBranchGeometry. Pass an empty array for no type filter."
    ),
}
_CURSOR = {
    "type": "string",
    "description": "next_cursor from the previous call, to get the next page.",
}


def _tool(
    name: str,
    title: str,
    description: str,
    properties: dict[str, Any],
    *,
    required: tuple[str, ...] = (),
    read_only: bool = True,
    idempotent: bool = True,
) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": list(required),
            "additionalProperties": False,
        },
        "annotations": {
            "title": title,
            "readOnlyHint": read_only,
            "destructiveHint": False,
            "idempotentHint": idempotent,
            "openWorldHint": True,
        },
    }


class PlatformTools:
    # Never touches COM: the runtime runs these on its HTTP pool and skips
    # auto-connect, the busy check and the COM write guard.
    uses_com = False
    CORE = (
        "catia_platform_status",
        "catia_platform_search",
        "catia_platform_get_item",
        "catia_platform_bom",
    )
    STANDARD = (
        "catia_platform_login",
        "catia_platform_expand",
        "catia_platform_list_representations",
        "catia_platform_derived_outputs",
        "catia_platform_configurations",
    )

    def __init__(self, connection: Any = None, client: PlatformClient | None = None) -> None:
        self.conn = connection  # unused: these tools never touch CATIA
        self.client = client or PlatformClient()
        self._structures: dict[str, tuple[float, Structure]] = {}

    # ------------------------------------------------------------ definitions

    def get_tool_definitions(self) -> list[dict[str, Any]]:
        return [
            _tool(
                "catia_platform_status",
                "3DEXPERIENCE platform status",
                "Is the 3DEXPERIENCE platform web-services client configured and logged in? "
                "Returns the configured hosts, user, read-only switch, where the password "
                "would come from (never the password) and, once logged in, the security "
                "context in use and the ones available. Makes no network call. Platform "
                "tools work without CATIA running.",
                {},
            ),
            _tool(
                "catia_platform_login",
                "Log in to the 3DEXPERIENCE platform",
                "Log in to 3DPassport/3DSpace with the stored credentials and select a "
                "security context. Other platform tools log in by themselves; call this to "
                "check the login, force a fresh one, or switch security context. The password "
                "is never an argument: it is stored with `catia-mcp platform-login`. Errors: "
                "PLATFORM_NOT_CONFIGURED, PLATFORM_AUTH_REQUIRED.",
                {
                    "security_context": {
                        "type": "string",
                        "description": "Role.Organization.CollabSpace to use for this session "
                        "(one of available_security_contexts).",
                    },
                    "force": {
                        "type": "boolean",
                        "description": "Log in again even if a session exists.",
                    },
                },
                read_only=False,
            ),
            _tool(
                "catia_platform_search",
                "Search engineering items",
                "Search engineering items (parts, products) in 3DSpace by free text (name, "
                "title, part number) and/or maturity state. Results are paged: pass "
                "next_cursor back as cursor. Date predicates are not supported by the "
                "platform. source=federated queries the 3DSearch index instead "
                "(field:value syntax, e.g. physicalid:<id>; lifecycle facets only).",
                {
                    "query": {"type": "string", "description": "Search text."},
                    "state": {
                        "type": "string",
                        "description": "Maturity state, e.g. RELEASED, IN_WORK, FROZEN "
                        "(items source only).",
                    },
                    "source": {
                        "type": "string",
                        "enum": ["items", "federated"],
                        "description": "items (default): engineering-item search.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 1000,
                        "description": "Page size (default 50; federated max 200).",
                    },
                    "cursor": _CURSOR,
                },
            ),
            _tool(
                "catia_platform_get_item",
                "Get an engineering item",
                "Read one engineering item by physical id, exact name, or part number (EIN) "
                "plus optional revision: name, title, revision, maturity state, owner, part "
                "number, enterprise attributes (read live, any object type) and optionally "
                "mass/volume/area. When a name or EIN matches several revisions the most "
                "recently modified is returned and the others are listed. Measures carry "
                "their unit and whether it was stated by the platform or assumed (SI).",
                {
                    **_TARGET,
                    "state": {
                        "type": "string",
                        "description": "Only match items in this maturity state.",
                    },
                    "include_attributes": {
                        "type": "boolean",
                        "description": "Read the attribute panel (default true).",
                    },
                    "include_measures": {
                        "type": "boolean",
                        "description": "Read mass, volume, area, length (default false).",
                    },
                },
            ),
            _tool(
                "catia_platform_expand",
                "Expand a product structure",
                "Expand the structure under an engineering item and return occurrence paths "
                "([reference, instance, reference, ...] ids from the root) plus the objects "
                "on them. Reports truncated=true when the platform returned less than "
                "exists, and filtered_out_types for what the type allowlist dropped. Paged "
                "by paths. Use catia_platform_bom for quantities and part numbers.",
                {
                    **_TARGET,
                    "depth": {
                        "type": "integer",
                        "minimum": -1,
                        "description": "Levels to expand: 1 = direct children (default), "
                        "-1 = all levels.",
                    },
                    "engine": {
                        "type": "string",
                        "enum": ["public", "internal"],
                        "description": "public (default): documented expand. internal: the "
                        "UI's expand service, needed for a configuration filter.",
                    },
                    "include_types": _TYPES,
                    "check_filtered": {
                        "type": "string",
                        "enum": ["none", "children", "full"],
                        "description": "How to find what the type allowlist drops (public "
                        "engine): children (default, one extra call), full, or none.",
                    },
                    "configuration": _CONFIGURATION,
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 5000,
                        "description": "Paths per page (default 200).",
                    },
                    "cursor": _CURSOR,
                    "refresh": {
                        "type": "boolean",
                        "description": "Expand again instead of paging the cached structure.",
                    },
                },
            ),
            _tool(
                "catia_platform_bom",
                "Bill of materials",
                "Multi-level bill of materials of an engineering item: level, path, part "
                "number (EIN), name, title, revision, state, quantity per parent and total "
                "quantity. form=indented (default) or flat. Optional configuration filter, "
                "enterprise attributes, mass/volume/area, and CSV export (utf-8-sig) to "
                "csv_path. Rows are paged; the CSV always holds all rows. Check `truncated` "
                "and the warnings before trusting quantities.",
                {
                    **_TARGET,
                    "form": {"type": "string", "enum": ["indented", "flat"]},
                    "depth": {
                        "type": "integer",
                        "minimum": -1,
                        "description": "-1 = all levels (default), or a number of levels.",
                    },
                    "engine": {"type": "string", "enum": ["public", "internal"]},
                    "include_types": _TYPES,
                    "configuration": _CONFIGURATION,
                    "enrich": {
                        "type": "string",
                        "enum": ["none", "ein", "attributes"],
                        "description": "ein (default): add part number, revision, state, "
                        "owner. attributes: also the enterprise attributes.",
                    },
                    "include_measures": {
                        "type": "boolean",
                        "description": "Add mass_kg, volume_m3, area_m2 where the platform "
                        "has them (many objects have none; absent is not zero).",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 2000,
                        "description": "Rows per page (default 200).",
                    },
                    "cursor": _CURSOR,
                    "csv_path": {
                        "type": "string",
                        "description": "Absolute path of a .csv file to write all rows to "
                        "(on the machine running the server).",
                    },
                    "overwrite": {
                        "type": "boolean",
                        "description": "Replace csv_path if it exists.",
                    },
                    "refresh": {
                        "type": "boolean",
                        "description": "Ignore the cached structure and enrichment cache.",
                    },
                    "cache_ttl_hours": {
                        "type": "number",
                        "minimum": 0,
                        "maximum": 720,
                        "description": "Maximum age of cached enrichment records (default "
                        "24; 0 = always read live).",
                    },
                },
            ),
            _tool(
                "catia_platform_list_representations",
                "List drawings and 3D shapes of an item",
                "List the representations attached to an engineering item: 3D shapes and "
                "drawings, each with the complete referenced_object needed by "
                "catia_platform_derived_outputs. An item without a drawing is normal.",
                {
                    **_TARGET,
                    "kind": {"type": "string", "enum": ["all", "drawing", "3dshape"]},
                },
            ),
            _tool(
                "catia_platform_derived_outputs",
                "Derived outputs (PDF/STEP conversions)",
                "Derived outputs of an item's representations. action=rules lists the "
                "tenant's conversion rules (trigger ondemand|promote|onXCADSave, source "
                "type, target format). action=locate lists existing output files of an "
                "item. action=submit queues an on-demand conversion job: a platform WRITE, "
                "refused while CATIA_MCP_3DX_READONLY is on, needs confirm=true, and is "
                "refused for content owned by someone else or Frozen/Released/Obsolete "
                "unless override_protection=true. There is no job status API: run locate "
                "again later. action=download saves an output file to dest_path (also "
                "refused in read-only mode; UNTESTED against a live platform).",
                {
                    "action": {
                        "type": "string",
                        "enum": ["rules", "locate", "submit", "download"],
                    },
                    **_TARGET,
                    "trigger": {
                        "type": "string",
                        "description": "rules: keep rules with this trigger "
                        "(ondemand, promote, onXCADSave).",
                    },
                    "source_type": {
                        "type": "string",
                        "description": "rules/submit: object type of the rule (Part, Drawing).",
                    },
                    "target_format": {
                        "type": "string",
                        "description": "rules/submit: target format prefix (PDF, STEP).",
                    },
                    "rule_id": {
                        "type": "string",
                        "description": "submit: rule to run (else chosen from source_type "
                        "and target_format among on-demand rules).",
                    },
                    "representation_id": {
                        "type": "string",
                        "description": "submit: id of the representation to convert, when "
                        "the item has several of the rule's source type.",
                    },
                    "confirm": {
                        "type": "boolean",
                        "description": "submit: must be true; without it the call only "
                        "previews what would be submitted.",
                    },
                    "override_protection": {
                        "type": "boolean",
                        "description": "submit: override the owner/maturity check. Only "
                        "with the user's explicit consent.",
                    },
                    "output_id": {"type": "string", "description": "download: from locate."},
                    "file_id": {"type": "string", "description": "download: from locate."},
                    "dest_path": {
                        "type": "string",
                        "description": "download: absolute path of the file to write.",
                    },
                    "overwrite": {
                        "type": "boolean",
                        "description": "download: replace dest_path if it exists.",
                    },
                },
                required=("action",),
                read_only=False,
                idempotent=False,
            ),
            _tool(
                "catia_platform_configurations",
                "Configurations and effectivity",
                "Configuration data. action=context: the configuration context (Model, "
                "enabled criteria) attached to an item. action=versions: the Model Versions "
                "of a Model (id, label, code, maturity, ancestors). action=instances: child "
                "instances of an item with their has_effectivity flag (paged). "
                "action=instance_effectivity: the effectivity expressions of one instance, "
                "evaluated against `version` when model_id and version are given. "
                "action=evaluate: which versions an effectivity expression is effective "
                "for. Use the `configuration` option of catia_platform_bom for a filtered "
                "structure.",
                {
                    "action": {
                        "type": "string",
                        "enum": [
                            "context",
                            "versions",
                            "instances",
                            "instance_effectivity",
                            "evaluate",
                        ],
                    },
                    **_TARGET,
                    "model_id": {"type": "string", "description": "Physical id of the Model."},
                    "version": {
                        "type": "string",
                        "description": "Model version: code, 'label-code' or label.",
                    },
                    "instance_id": {
                        "type": "string",
                        "description": "instance_effectivity: id of the instance under `id`.",
                    },
                    "expression": {
                        "type": "string",
                        "description": "evaluate: effectivity expression text.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 2000,
                        "description": "instances: page size (default 200).",
                    },
                    "cursor": _CURSOR,
                },
                required=("action",),
            ),
            _tool(
                "catia_platform_request",
                "Raw platform request (escape hatch)",
                "Send one request to the configured 3DSpace host for an endpoint the other "
                "platform tools do not cover. Only paths under /resources/ on that host; "
                "never another host. GET by default. Any other method is a platform WRITE: "
                "refused while CATIA_MCP_3DX_READONLY is on and needs confirm=true. "
                "Authentication headers are added by the server; the response is capped at "
                "max_chars.",
                {
                    "path": {
                        "type": "string",
                        "description": "Path under the 3DSpace root, starting with "
                        "/resources/ (no query string: use params).",
                    },
                    "method": {
                        "type": "string",
                        "enum": ["GET", "POST", "PUT", "PATCH", "DELETE"],
                    },
                    "params": {
                        "type": "object",
                        "description": "Query parameters (tenant is added automatically).",
                        "additionalProperties": {
                            "type": ["string", "number", "boolean", "array"],
                        },
                    },
                    "body": {"description": "JSON body for non-GET methods."},
                    "family": {
                        "type": "string",
                        "enum": ["public", "internal"],
                        "description": "public (default): bare SecurityContext header. "
                        "internal: the ctx:: form internal UI services expect.",
                    },
                    "confirm": {
                        "type": "boolean",
                        "description": "Required (true) for any method other than GET.",
                    },
                    "max_chars": {
                        "type": "integer",
                        "minimum": 200,
                        "maximum": 200000,
                        "description": "Response size cap (default 20000).",
                    },
                },
                required=("path",),
                read_only=False,
                idempotent=False,
            ),
        ]

    # --------------------------------------------------------------- dispatch

    def execute(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        args = dict(arguments or {})
        match tool_name:
            case "catia_platform_status":
                return self._status(tool_name, args)
            case "catia_platform_login":
                return self._login(tool_name, args)
            case "catia_platform_search":
                return self._search(tool_name, args)
            case "catia_platform_get_item":
                return self._get_item(tool_name, args)
            case "catia_platform_expand":
                return self._expand(tool_name, args)
            case "catia_platform_bom":
                return self._bom(tool_name, args)
            case "catia_platform_list_representations":
                return self._representations(tool_name, args)
            case "catia_platform_derived_outputs":
                return self._derived(tool_name, args)
            case "catia_platform_configurations":
                return self._configurations(tool_name, args)
            case "catia_platform_request":
                return self._request(tool_name, args)
            case _:
                raise ValueError(f"Unknown tool: {tool_name}")

    def health(self) -> dict[str, Any]:
        """Platform state for /health: no network I/O, no secrets."""
        status = self.client.status()
        return {
            key: status.get(key)
            for key in ("configured", "logged_in", "security_context", "readonly", "requests_sent")
        }

    # ---------------------------------------------------------------- helpers

    def _result(
        self,
        tool: str,
        message: str,
        data: dict[str, Any],
        *,
        ok: bool = True,
        code: str = "OK",
        modified: bool | None = False,
        warnings: list[str] | None = None,
        next_actions: list[str] | None = None,
    ) -> dict[str, Any]:
        redactor = self.client.redactor
        return operation_result(
            tool=tool,
            ok=ok,
            code=code,
            message=redactor.scrub(message),
            data=redactor.scrub_data(data),
            modified=modified,
            warnings=[redactor.scrub(w) for w in dict.fromkeys(warnings or [])],
            next_actions=next_actions,
        )

    @staticmethod
    def _only(args: dict[str, Any], action: str, allowed: tuple[str, ...]) -> None:
        extra = sorted(k for k, v in args.items() if k not in allowed and v is not None)
        if extra:
            raise InvalidArgument(
                f"action={action} does not use: {', '.join(extra)}. It takes: "
                f"{', '.join(a for a in allowed if a != 'action')}."
            )

    @staticmethod
    def _offset(args: dict[str, Any]) -> int:
        cursor = args.get("cursor")
        if cursor in (None, ""):
            return 0
        try:
            offset = int(str(cursor))
        except ValueError:
            offset = -1
        if offset < 0:
            raise InvalidArgument("cursor must be the next_cursor value of a previous call.")
        return offset

    @staticmethod
    def _limit(args: dict[str, Any], default: int, maximum: int) -> int:
        limit = args.get("limit", default)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= maximum:
            raise InvalidArgument(f"limit must be an integer from 1 to {maximum}.")
        return limit

    def _resolve(
        self, args: dict[str, Any]
    ) -> tuple[str, dict[str, Any] | None, list[dict[str, Any]], list[str]]:
        """(id, summary when found by search, other matches, warnings)."""
        given = [k for k in ("id", "name", "ein") if args.get(k)]
        if len(given) != 1:
            raise InvalidArgument("Give exactly one of id, name or ein.")
        if given[0] == "id":
            if args.get("revision"):
                raise InvalidArgument("revision only applies with name or ein.")
            return safe_id(args["id"]), None, [], []
        hits = dseng.find(
            self.client,
            name=args.get("name"),
            ein=args.get("ein"),
            revision=args.get("revision"),
            state=args.get("state"),
        )
        if not hits:
            raise ObjectNotFound(
                f"No engineering item with {given[0]} {args[given[0]]!r}"
                + (f" revision {args['revision']!r}" if args.get("revision") else "")
                + ". It may not exist, be mistyped, or sit in a collaborative space this "
                "security context cannot read."
            )
        warnings = []
        if len(hits) > 1:
            listing = ", ".join(
                f"{h.get('revision') or '?'} ({h.get('state') or '?'})" for h in hits[:10]
            )
            warnings.append(
                f"{len(hits)} objects match {given[0]} {args[given[0]]!r} (revisions: "
                f"{listing}). The most recently modified one is used; pass revision or id to "
                "choose."
            )
            if len({h.get("title") for h in hits}) > 1:
                warnings.append("The matching objects do not all have the same title.")
        return str(hits[0]["id"]), hits[0], hits[1:], warnings

    # ----------------------------------------------------------- status/login

    def _status(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        status = self.client.status()
        status["write_tools_enabled"] = not status["readonly"]
        if not status["configured"]:
            message = "Platform client is not configured: " + ", ".join(status["missing_settings"])
        elif status["logged_in"]:
            message = f"Logged in as {status.get('login_name')} ({status['security_context']})."
        elif status["credential_source"]:
            message = "Configured; not logged in yet (the next platform call logs in)."
        else:
            message = (
                "Configured, but no password is stored: run `catia-mcp platform-login` on the "
                "CATIA machine."
            )
        return self._result(tool, message, status)

    def _login(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        context = args.get("security_context")
        if context is not None and (not isinstance(context, str) or context.count(".") < 2):
            raise InvalidArgument("security_context must be Role.Organization.CollabSpace.")
        state = self.client.login(force=bool(args.get("force")), security_context=context)
        warnings = []
        if state.get("security_context_known_to_account") is False:
            warnings.append(
                "The security context in use is not among the ones the account lists; calls "
                "may be refused."
            )
        self._structures.clear()
        return self._result(
            tool,
            f"Logged in as {state.get('login_name')} with security context "
            f"{state.get('security_context')}.",
            state,
            warnings=warnings,
        )

    # ----------------------------------------------------------------- search

    def _search(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        source = args.get("source") or "items"
        offset = self._offset(args)
        limit = self._limit(args, 50, 1000)
        warnings: list[str] = []
        if source == "federated":
            if args.get("state"):
                raise InvalidArgument("state applies to the items source only.")
            if limit > fedsearch.MAX_RESULTS:
                raise InvalidArgument(f"limit is at most {fedsearch.MAX_RESULTS} for federated.")
            page = fedsearch.search(
                self.client, args.get("query") or "", start=offset, nresults=limit
            )
            data = {
                "source": "federated",
                "items": page["results"],
                "count": len(page["results"]),
                "match_count": page["match_count"],
                "has_more": page["has_more"],
                "next_cursor": str(page["next_start"]) if page["next_start"] is not None else None,
            }
            warnings.append(
                "The search index carries lifecycle facets only (no part number or enterprise "
                "attributes); read those with catia_platform_get_item."
            )
        elif source == "items":
            page = dseng.search(
                self.client,
                args.get("query") or "",
                state=args.get("state"),
                top=limit,
                skip=offset,
            )
            data = {
                "source": "items",
                "items": page["items"],
                "count": len(page["items"]),
                "has_more": page["has_more"],
                "next_cursor": str(page["next_skip"]) if page["next_skip"] is not None else None,
                "search_string": page["search_string"],
                "state_filter": page["state_filter"],
            }
            if page["state_filter"] and page["state_filter"] != "server":
                warnings.append(
                    "The state filter was applied to each page after the text search, so a "
                    "page can hold fewer items than limit while has_more is true."
                )
        else:
            raise InvalidArgument("source must be items or federated.")
        return self._result(
            tool,
            f"{data['count']} item(s)" + ("; more available." if data["has_more"] else "."),
            data,
            warnings=warnings,
        )

    # --------------------------------------------------------------- get item

    def _get_item(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        item_id, found, others, warnings = self._resolve(args)
        want_attributes = args.get("include_attributes", True) is not False
        want_measures = bool(args.get("include_measures"))
        item: dict[str, Any] | None = None
        try:
            item = dseng.item_summary(dseng.get_item(self.client, item_id))
        except (ObjectNotFound, PlatformHTTPError) as error:
            if isinstance(error, PlatformHTTPError) and getattr(error, "status_code", 0) not in (
                400,
                404,
            ):
                raise
            item = found  # not an engineering item dseng serves (e.g. electrical geometry)
        data: dict[str, Any] = {"id": item_id, "item": item, "other_matches": others}
        record = None
        if want_attributes or item is None:
            read = internal.read_attributes(self.client, [item_id])
            record = read["records"].get(item_id)
            if record is not None and not record["ok"]:
                warnings.append(f"The attribute reader reported: {record['message']}")
            if record is not None:
                data["attributes"] = record["attributes"]
                data["live"] = {
                    key: record[key]
                    for key in ("ein", "title", "name", "revision", "state", "owner", "modified")
                }
                data["type"] = record["type"]
            elif item is not None:
                warnings.append("The attribute reader returned nothing for this object.")
        if item is None and record is None:
            raise ObjectNotFound(
                f"No object with id {item_id} is readable with the current security context."
            )
        if want_measures:
            measured = internal.fetch_measures(self.client, [item_id])
            measure_record = measured["records"].get(item_id) or {}
            data["measures"] = measure_record.get("measures")
            data.update({k: v for k, v in measure_record.items() if k != "measures"})
            if data["measures"] is None:
                warnings.append(
                    "The platform holds no mass/volume/area for this object (assemblies and "
                    "many parts have none; this is not a zero)."
                )
            elif any(m["unit_source"] != "response" for m in data["measures"].values()):
                warnings.append(
                    "Units marked assumed-SI were not stated by the platform for this call."
                )
        label = (item or {}).get("name") or (record or {}).get("name") or item_id
        return self._result(tool, f"Read {label}.", data, warnings=warnings)

    # ------------------------------------------------------------- structures

    def _types(self, args: dict[str, Any], engine: str) -> tuple[str, ...] | None:
        types = args.get("include_types")
        if types is None:
            return dseng.DEFAULT_BO_TYPES if engine == "public" else None
        if not isinstance(types, list) or not all(isinstance(t, str) and t for t in types):
            raise InvalidArgument("include_types must be an array of type names.")
        return tuple(types) or None

    def _config_token(self, spec: Any, warnings: list[str]) -> dict[str, Any]:
        if not isinstance(spec, dict) or not spec.get("model_id") or not spec.get("version"):
            raise InvalidArgument("configuration needs model_id and version.")
        extra = sorted(set(spec) - {"model_id", "version", "model_name"})
        if extra:
            raise InvalidArgument(f"Unknown configuration field(s): {', '.join(extra)}.")
        versions = configuration.version_graph(self.client, spec["model_id"])
        version = configuration.resolve_version(versions, str(spec["version"]))
        name = spec.get("model_name") or configuration.model(self.client, spec["model_id"]).get(
            "name"
        )
        if not name:
            raise InvalidArgument(
                "The Model's name could not be read; pass configuration.model_name."
            )
        token = configuration.create_filter_token(
            self.client, spec["model_id"], str(name), version["code"]
        )
        if token["echo_matches"] is False:
            warnings.append(
                "The filter compiler's echo does not mention the requested version code; "
                "the filter may not be the one asked for."
            )
        return {
            "token": token["token"],
            "model_id": spec["model_id"],
            "model_name": name,
            "version": {k: version[k] for k in ("id", "label", "code", "ref", "maturity")},
            "echo": token["echo"],
        }

    def _structure(
        self, args: dict[str, Any], item_id: str, default_depth: int
    ) -> tuple[Structure, dict[str, Any] | None, list[str]]:
        depth = args.get("depth", default_depth)
        if isinstance(depth, bool) or not isinstance(depth, int) or depth == 0 or depth < -1:
            raise InvalidArgument("depth must be -1 (all levels) or a positive integer.")
        spec = args.get("configuration")
        engine = args.get("engine") or ("internal" if spec else "public")
        if engine not in ("public", "internal"):
            raise InvalidArgument("engine must be public or internal.")
        if spec and engine == "public":
            raise InvalidArgument(
                "The public expand has no configuration filter; use engine=internal (the "
                "default when configuration is given)."
            )
        check = args.get("check_filtered") or "children"
        if engine == "internal" and args.get("check_filtered") not in (None, "none"):
            raise InvalidArgument(
                "check_filtered applies to engine=public only (the internal expand has no "
                "server-side type filter)."
            )
        types = self._types(args, engine)
        key = json.dumps([item_id, depth, engine, types, check, spec], sort_keys=True, default=str)
        now = time.monotonic()
        cached = self._structures.get(key)
        if cached and not args.get("refresh") and now - cached[0] < STRUCTURE_TTL_S:
            structure, applied = cached[1], cached[1].info.get("configuration")
            return structure, applied, []
        warnings: list[str] = []
        applied = None
        if engine == "public":
            structure = dseng.expand(
                self.client, item_id, depth=depth, include_types=types, check_filtered=check
            )
        else:
            if spec:
                applied = self._config_token(spec, warnings)
            structure = internal.progressive_expand(
                self.client, item_id, config_token=applied["token"] if applied else None
            )
            if applied:
                applied = {k: v for k, v in applied.items() if k != "token"}
                structure.warnings.append(CONFIG_ACCURACY)
            else:
                structure.warnings.append(
                    "engine=internal without a configuration uses a request shape the source "
                    "notes did not record a result for; prefer engine=public."
                )
            if depth > 0:
                structure.paths = [p for p in structure.paths if len(p) <= 2 * depth + 1]
            if types:
                allowed = set(types)
                bad = {
                    k
                    for k, o in structure.objects.items()
                    if o.get("type") not in allowed and k != structure.root
                }
                dropped: dict[str, int] = {}
                for k in bad:
                    kind = str(structure.objects[k].get("type") or "unknown")
                    dropped[kind] = dropped.get(kind, 0) + 1
                structure.paths = [p for p in structure.paths if not bad.intersection(p[0::2])]
                structure.info["filtered_out_types"] = dropped
                structure.info["filtered_out_scope"] = "all levels (client-side)"
            structure.info["depth"] = depth
            structure.info["include_types"] = list(types) if types else None
        structure.info["configuration"] = applied
        structure.warnings = list(dict.fromkeys([*warnings, *structure.warnings]))
        self._structures[key] = (now, structure)
        while len(self._structures) > STRUCTURE_CACHE_SIZE:
            self._structures.pop(next(iter(self._structures)))
        return structure, applied, []

    def _expand(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        item_id, _found, _others, warnings = self._resolve(args)
        offset = self._offset(args)
        limit = self._limit(args, 200, 5000)
        structure, applied, _ = self._structure(args, item_id, 1)
        page = structure.paths[offset : offset + limit]
        refs = {structure.root, *(r for p in page for r in p[0::2])}
        more = offset + limit < len(structure.paths)
        data = {
            "root_id": structure.root,
            "truncated": structure.truncated,
            "path_count": len(structure.paths),
            "object_count": len(structure.objects),
            "returned": len(page),
            "next_cursor": str(offset + limit) if more else None,
            "paths": page,
            "objects": {
                k: {x: o.get(x) for x in ("name", "title", "type", "revision", "state")}
                for k, o in structure.objects.items()
                if k in refs
            },
            "type_histogram": structure.type_histogram(),
            "filtered_out_types": structure.info.get("filtered_out_types"),
            "configuration": applied,
            "expand": {k: v for k, v in structure.info.items() if k != "configuration"},
        }
        if not structure.paths:
            warnings.append("No children were returned: a leaf item, or nothing passed the filter.")
        return self._result(
            tool,
            f"{len(structure.paths)} occurrence path(s)"
            + (" (TRUNCATED)" if structure.truncated else "")
            + f"; returning {len(page)} from {offset}.",
            data,
            warnings=[*warnings, *structure.warnings],
        )

    def _bom(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        item_id, _found, _others, warnings = self._resolve(args)
        offset = self._offset(args)
        limit = self._limit(args, 200, 2000)
        form = args.get("form") or "indented"
        mode = args.get("enrich") or "ein"
        if form not in ("indented", "flat"):
            raise InvalidArgument("form must be indented or flat.")
        if mode not in ("none", "ein", "attributes"):
            raise InvalidArgument("enrich must be none, ein or attributes.")
        ttl_hours = args.get("cache_ttl_hours", 24)
        if isinstance(ttl_hours, bool) or not isinstance(ttl_hours, (int, float)) or ttl_hours < 0:
            raise InvalidArgument("cache_ttl_hours must be 0 or more.")
        csv_path = None
        if args.get("csv_path"):
            csv_path = bom.check_csv_path(args["csv_path"], bool(args.get("overwrite")))
        elif args.get("overwrite"):
            raise InvalidArgument("overwrite only applies with csv_path.")
        structure, applied, _ = self._structure(args, item_id, -1)
        warnings = [*warnings, *structure.warnings]
        if form == "indented":
            rows = bom.indented_rows(structure)
            chains = {tuple(p[0::2]) for p in structure.paths}
            orphans = len(chains) - (len(rows) - 1)
            if orphans > 0:
                warnings.append(
                    f"{orphans} structure row(s) have no parent row in the expand result and "
                    "are not listed (a sign of a truncated or inconsistent expand)."
                )
        else:
            rows = bom.flat_rows(structure)
        page = rows[offset : offset + limit]
        target_rows = rows if csv_path else page
        enrichment: dict[str, Any] = {"mode": mode}
        if mode != "none" and target_rows:
            cache = None
            if ttl_hours > 0:
                cache = bom.EnrichmentCache(self.client, ttl_s=float(ttl_hours) * 3600.0)
            got = bom.enrich(
                self.client,
                [r["reference_id"] for r in target_rows],
                cache=cache,
                refresh=bool(args.get("refresh")),
            )
            bom.apply_enrichment(target_rows, got["records"], attributes=mode == "attributes")
            enrichment.update(
                {
                    "cache_hits": got["cache_hits"],
                    "read_live": got["fetched"],
                    "unresolved_ids": got["unresolved"][:50],
                    "unresolved_count": len(got["unresolved"]),
                    "without_ein_count": sum(1 for r in target_rows if not r.get("ein")),
                }
            )
            if got["unresolved"]:
                warnings.append(
                    f"{len(got['unresolved'])} object(s) could not be enriched (the platform "
                    "did not confirm their part number and attributes); a blank part number "
                    "on those rows means unknown, not none. They are not cached."
                )
            if got["cache_hits"]:
                warnings.append(
                    f"{got['cache_hits']} row(s) use enrichment cached for up to {ttl_hours} h; "
                    "pass refresh=true to read owner, state and part number live."
                )
        if args.get("include_measures") and target_rows:
            measured = internal.fetch_measures(
                self.client, list(dict.fromkeys(r["reference_id"] for r in target_rows))
            )
            bom.apply_measures(target_rows, measured["records"])
            enrichment["with_measures_count"] = len(measured["records"])
            enrichment["measure_truncation_suspected"] = measured["truncation_suspected"]
            warnings.append(
                "Measures exist for only part of the objects; a row without them is unknown, "
                "not zero. Units are SI as stated or assumed per value."
            )
        exported = bom.write_csv(rows, csv_path) if csv_path else None
        more = offset + limit < len(rows)
        data = {
            "root_id": structure.root,
            "form": form,
            "truncated": structure.truncated,
            "row_count": len(rows),
            "returned": len(page),
            "next_cursor": str(offset + limit) if more else None,
            "rows": page,
            "configuration": applied,
            "enrichment": enrichment,
            "csv": exported,
            "filtered_out_types": structure.info.get("filtered_out_types"),
            "expand": {k: v for k, v in structure.info.items() if k != "configuration"},
        }
        return self._result(
            tool,
            f"BOM with {len(rows)} row(s)"
            + (" (TRUNCATED structure)" if structure.truncated else "")
            + (f"; CSV written to {exported['path']}" if exported else "")
            + ".",
            data,
            warnings=warnings,
        )

    # -------------------------------------------------------- representations

    def _representations(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        item_id, _found, _others, warnings = self._resolve(args)
        kind = args.get("kind") or "all"
        if kind not in ("all", "drawing", "3dshape"):
            raise InvalidArgument("kind must be all, drawing or 3dshape.")
        reps = dseng.rep_instances(self.client, item_id)
        counts: dict[str, int] = {}
        for rep in reps:
            counts[rep["kind"]] = counts.get(rep["kind"], 0) + 1
        shown = [r for r in reps if kind == "all" or r["kind"] == kind]
        if any(not r["addressable"] for r in reps):
            warnings.append(
                "Some representations came back without a complete referenced object and "
                "cannot be used for derived outputs."
            )
        if not counts.get("drawing"):
            warnings.append(
                "No drawing is attached as a representation. That is common; a drawing can "
                "also exist as a separate object that is not linked here."
            )
        return self._result(
            tool,
            f"{len(shown)} representation(s).",
            {
                "id": item_id,
                "representations": shown,
                "count": len(shown),
                "counts_by_kind": counts,
            },
            warnings=warnings,
        )

    # --------------------------------------------------------- derived outputs

    def _require_writable(self, what: str) -> None:
        if self.client.config.readonly:
            raise PlatformReadOnly(f"{what} is a platform write. {READONLY_HINT}")

    def _write_guard(self, item_id: str, allow: bool) -> dict[str, Any]:
        """REST-side counterpart of the COM write guard: refuse content owned
        by another user or in a protected maturity state."""
        read = internal.read_attributes(self.client, [item_id])
        record = read["records"].get(item_id) or {}
        owner = record.get("owner")
        state = record.get("state")
        # A record without both an owner and a maturity state is not a read:
        # the service answers success=false, or leaves basicData out, for
        # content it will not describe. That must not pass as "unprotected".
        readable = (
            record.get("ok") is True
            and isinstance(owner, str)
            and bool(owner.strip())
            and isinstance(state, str)
            and bool(state.strip())
        )
        info = self.client.session.user_info or {}
        logins = [n for n in (info.get("name"), self.client.config.user) if n]
        target = {"owner": owner, "state": state, "checked": readable}
        if allow:
            return target
        if not readable:
            reason = record.get("message")
            raise guard.WriteProtected(
                "The owner and maturity of the item could not be read"
                + (f" (the platform answered: {reason})" if reason else "")
                + ", so the write was refused. Pass override_protection=true only with the "
                "user's consent."
            )
        if state.strip().lower() in guard.PROTECTED_STATES:
            raise guard.WriteProtected(
                f"The item is {state}; platform writes to Frozen/Released/Obsolete content "
                "need override_protection=true (only with the user's explicit consent)."
            )
        if not any(guard.same_user(owner, login) for login in logins):
            raise guard.WriteProtected(
                "The item belongs to another user; platform writes to it need "
                "override_protection=true (only with the user's explicit consent)."
            )
        return target

    def _derived(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        action = args.get("action")
        target_keys = ("id", "name", "ein", "revision")
        if action == "rules":
            self._only(args, action, ("action", "trigger", "source_type", "target_format"))
            all_rules = derived.rules(self.client)
            shown = derived.select_rules(
                all_rules,
                trigger=args.get("trigger"),
                source_type=args.get("source_type"),
                target=args.get("target_format"),
            )
            warnings = []
            if not any(r["trigger"] == "ondemand" for r in all_rules):
                warnings.append(
                    "The tenant has no on-demand rule: conversions only run on their trigger "
                    "event (e.g. promote) and cannot be submitted from here."
                )
            return self._result(
                tool,
                f"{len(shown)} of {len(all_rules)} rule(s).",
                {"rules": shown, "count": len(shown), "total": len(all_rules)},
                warnings=warnings,
            )
        if action == "locate":
            self._only(args, action, ("action", *target_keys))
            item_id, _f, _o, warnings = self._resolve(args)
            reps = dseng.rep_instances(self.client, item_id)
            usable = [r["referenced_object"] for r in reps if r["addressable"]]
            if not usable:
                return self._result(
                    tool,
                    "The item has no addressable representation, so it has no derived outputs "
                    "to locate.",
                    {"id": item_id, "outputs": [], "file_count": 0, "representations": len(reps)},
                    warnings=warnings,
                )
            # All representations go in one call: a batch without the 3D
            # shape is answered with HTTP 500.
            located = derived.locate(self.client, usable)
            if located["unanswered_ids"]:
                warnings.append(
                    f"The platform did not answer for {len(located['unanswered_ids'])} "
                    "representation(s)."
                )
            if not located["file_count"]:
                warnings.append(
                    "No output file exists yet. A submitted conversion can take long and has "
                    "no status API; run locate again later."
                )
            return self._result(
                tool,
                f"{located['file_count']} derived output file(s).",
                {"id": item_id, **located},
                warnings=warnings,
            )
        if action == "submit":
            self._only(
                args,
                action,
                (
                    "action",
                    *target_keys,
                    "source_type",
                    "target_format",
                    "rule_id",
                    "representation_id",
                    "confirm",
                    "override_protection",
                ),
            )
            self._require_writable("Submitting a conversion job")
            return self._submit(tool, args)
        if action == "download":
            self._only(args, action, ("action", "output_id", "file_id", "dest_path", "overwrite"))
            self._require_writable("Downloading a derived output (it requests a download ticket)")
            for key in ("output_id", "file_id", "dest_path"):
                if not args.get(key):
                    raise InvalidArgument(f"download needs {key}.")
            dest = Path(str(args["dest_path"])).expanduser()
            if not dest.is_absolute() or not dest.parent.is_dir():
                raise InvalidArgument("dest_path must be an absolute path in an existing folder.")
            if dest.exists() and not args.get("overwrite"):
                raise InvalidArgument(f"{dest} already exists; pass overwrite=true to replace it.")
            got = derived.download(self.client, args["output_id"], args["file_id"], dest)
            return self._result(
                tool,
                f"Downloaded {got['bytes']} bytes to {got['path']}.",
                got,
                warnings=[
                    (
                        "The download flow has not been validated against a live platform; check "
                        "the file opens (detected_format)."
                    )
                ],
            )
        raise InvalidArgument("action must be rules, locate, submit or download.")

    def _submit(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        item_id, _f, _o, warnings = self._resolve(args)
        all_rules = derived.rules(self.client)
        if args.get("rule_id"):
            chosen = [r for r in all_rules if str(r["rule_id"]) == str(args["rule_id"])]
            if not chosen:
                raise ObjectNotFound("No derived-output rule has that rule_id (see action=rules).")
        else:
            if not (args.get("source_type") and args.get("target_format")):
                raise InvalidArgument("submit needs rule_id, or source_type and target_format.")
            chosen = derived.select_rules(
                all_rules,
                trigger="ondemand",
                source_type=args["source_type"],
                target=args["target_format"],
            )
            if not chosen:
                raise ObjectNotFound(
                    "The tenant has no on-demand rule for that source type and target format "
                    "(see action=rules); the conversion cannot be requested."
                )
            if len(chosen) > 1:
                raise AmbiguousTarget(
                    f"{len(chosen)} on-demand rules match; pass rule_id (see action=rules)."
                )
        rule = chosen[0]
        if str(rule.get("trigger") or "").lower() != "ondemand":
            warnings.append(
                f"The rule's trigger is {rule.get('trigger')!r}, not ondemand; the platform "
                "may refuse it."
            )
        wanted_kind = (
            "drawing" if "draw" in str(rule.get("source_type") or "").lower() else "3dshape"
        )
        reps = [r for r in dseng.rep_instances(self.client, item_id) if r["addressable"]]
        if args.get("representation_id"):
            wanted = str(args["representation_id"])
            reps = [
                r
                for r in reps
                if wanted in (str(r["referenced_object"]["id"]), str(r["rep_instance_id"]))
            ]
        else:
            reps = [r for r in reps if r["kind"] == wanted_kind]
        if not reps:
            raise ObjectNotFound(
                f"The item has no {wanted_kind} representation to convert (see "
                "catia_platform_list_representations)."
            )
        if len(reps) > 1:
            raise AmbiguousTarget(
                f"The item has {len(reps)} matching representations; pass representation_id."
            )
        target = reps[0]["referenced_object"]
        checked = self._write_guard(item_id, bool(args.get("override_protection")))
        plan = {
            "id": item_id,
            "rule": rule,
            "representation": reps[0],
            "item_owner": checked["owner"],
            "item_state": checked["state"],
            # False only with override_protection: owner/maturity were unreadable.
            "protection_checked": checked["checked"],
        }
        if args.get("confirm") is not True:
            return self._result(
                tool,
                "Nothing was submitted: pass confirm=true to queue this conversion job.",
                {"submitted": False, "would_submit": plan},
                ok=False,
                code="CONFIRMATION_REQUIRED",
                warnings=warnings,
                next_actions=["Ask the user, then call again with confirm=true"],
            )
        jobs = derived.submit(self.client, str(rule["rule_id"]), target)
        warnings.append(
            "There is no job status API. Run action=locate later to see whether the file "
            "exists; the source notes never observed a job complete."
        )
        return self._result(
            tool,
            f"Queued {len(jobs)} conversion job(s).",
            {"submitted": True, "jobs": jobs, **plan},
            modified=True,
            warnings=warnings,
        )

    # ---------------------------------------------------------- configurations

    def _configurations(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        action = args.get("action")
        target_keys = ("id", "name", "ein", "revision")
        if action == "context":
            self._only(args, action, ("action", *target_keys))
            item_id, _f, _o, warnings = self._resolve(args)
            found = dseng.configured(self.client, item_id)
            return self._result(
                tool,
                f"Enabled criteria: {found['enabled_criteria'] or 'none reported'}.",
                {"id": item_id, **found},
                warnings=warnings,
            )
        if action == "versions":
            self._only(args, action, ("action", "model_id", "version"))
            if not args.get("model_id"):
                raise InvalidArgument("versions needs model_id (see action=context).")
            versions = configuration.version_graph(self.client, args["model_id"])
            data: dict[str, Any] = {"model_id": args["model_id"], "versions": versions}
            if args.get("version"):
                data["resolved"] = configuration.resolve_version(versions, str(args["version"]))
            data["count"] = len(versions)
            return self._result(tool, f"{len(versions)} model version(s).", data)
        if action == "instances":
            self._only(args, action, ("action", *target_keys, "limit", "cursor"))
            item_id, _f, _o, warnings = self._resolve(args)
            offset, limit = self._offset(args), self._limit(args, 200, 2000)
            listed = dseng.instances(self.client, item_id)
            rows = listed["instances"]
            page = rows[offset : offset + limit]
            more = offset + limit < len(rows)
            if listed["truncated"]:
                warnings.append("The instance list is truncated at the client's cap.")
            return self._result(
                tool,
                f"{len(rows)} instance(s), {sum(1 for r in rows if r['has_effectivity'])} with "
                "effectivity.",
                {
                    "id": item_id,
                    "instances": page,
                    "count": len(rows),
                    "returned": len(page),
                    "truncated": listed["truncated"],
                    "next_cursor": str(offset + limit) if more else None,
                },
                warnings=warnings,
            )
        if action == "instance_effectivity":
            self._only(args, action, ("action", "id", "instance_id", "model_id", "version"))
            if not args.get("id") or not args.get("instance_id"):
                raise InvalidArgument("instance_effectivity needs id (the parent) and instance_id.")
            content = dseng.instance_effectivity(self.client, args["id"], args["instance_id"])
            if content is None:
                raise ObjectNotFound(
                    "The platform has no effectivity record for that instance under that "
                    "parent (HTTP 404; seen when the parent is not an engineering item)."
                )
            data = {"id": args["id"], "instance_id": args["instance_id"], **content}
            expression = content["current_evolution"] or content["projected_evolution"]
            data["expression_used"] = expression
            data["unrestricted"] = not expression
            warnings = []
            if content["variant"]:
                warnings.append("Variant effectivity is present and is not evaluated here.")
            if args.get("model_id") and args.get("version"):
                versions = configuration.version_graph(self.client, args["model_id"])
                version = configuration.resolve_version(versions, str(args["version"]))
                data["version"] = version["ref"]
                data["effective"] = configuration.is_effective(expression, versions, version["id"])
            elif args.get("model_id") or args.get("version"):
                raise InvalidArgument("Give both model_id and version to evaluate.")
            return self._result(tool, "Read the instance effectivity.", data, warnings=warnings)
        if action == "evaluate":
            self._only(args, action, ("action", "expression", "model_id", "version"))
            if args.get("expression") is None or not args.get("model_id"):
                raise InvalidArgument("evaluate needs expression and model_id.")
            versions = configuration.version_graph(self.client, args["model_id"])
            effective = configuration.effective_versions(str(args["expression"]), versions)
            data = {
                "unrestricted": effective is None,
                "effective_versions": [
                    v["ref"] for v in versions if effective is None or v["id"] in effective
                ],
            }
            if args.get("version"):
                version = configuration.resolve_version(versions, str(args["version"]))
                data["version"] = version["ref"]
                data["effective"] = effective is None or version["id"] in effective
            return self._result(
                tool,
                "Evaluated the expression.",
                data,
                warnings=[
                    (
                        "A path is in a configuration only if every instance on it is effective; "
                        "this evaluates one expression. Starred excluded versions follow an "
                        "untested reading of the grammar."
                    )
                ],
            )
        raise InvalidArgument(
            "action must be context, versions, instances, instance_effectivity or evaluate."
        )

    # ---------------------------------------------------------------- request

    def _mask_tokens(self, value: Any) -> Any:
        """A copy of a parsed response with every CSRF/session token value
        masked, wherever the server put it. The values are also handed to
        the redactor, so a repeat elsewhere in the result is masked too."""
        redactor = self.client.redactor

        def secret(text: Any) -> str:
            if isinstance(text, str) and len(text) >= 8:
                redactor.add(text)
            return MASK

        def hide(item: Any) -> Any:
            if isinstance(item, dict):
                return {k: hide(v) for k, v in item.items()}
            if isinstance(item, list):
                return [hide(v) for v in item]
            return secret(item) if isinstance(item, (str, int, float)) else item

        def walk(item: Any) -> Any:
            if isinstance(item, list):
                return [walk(v) for v in item]
            if not isinstance(item, dict):
                return item
            named = isinstance(item.get("name"), str) and _TOKEN_NAME.match(item["name"])
            out = {}
            for key, child in item.items():
                if isinstance(key, str) and _TOKEN_KEY.match(key):
                    if isinstance(child, dict):
                        out[key] = {k: hide(v) if k != "name" else v for k, v in child.items()}
                    else:
                        out[key] = hide(child)
                elif named and key == "value":
                    out[key] = hide(child)
                else:
                    out[key] = walk(child)
            return out

        return walk(value)

    def _request(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        method = str(args.get("method") or "GET").upper()
        if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            raise InvalidArgument("method must be GET, POST, PUT, PATCH or DELETE.")
        path = args.get("path")
        if (
            not isinstance(path, str)
            or not path.startswith("/resources/")
            or _BAD_PATH.search(path)
        ):
            raise InvalidArgument(
                "path must start with /resources/ and be a plain path on the configured "
                "3DSpace host: no scheme or host, no query string (use params), no '.' or "
                "'..' segment, '//', '%', '@', ';', backslash or whitespace."
            )
        segments = path.split("/")[1:]
        if segments[-1] == "":
            segments.pop()  # one trailing slash
        if not all(_PATH_SEGMENT.fullmatch(seg) and seg.strip(".") for seg in segments):
            raise InvalidArgument(
                "Each segment of path may hold only letters, digits and _ . : $ ~ + -, and "
                "may not be '.' or '..' (the HTTP stack would rewrite the path)."
            )
        # Compare what is actually sent, not the text that was typed.
        if posixpath.normpath(path).lower() in _BLOCKED_REQUEST_PATHS:
            raise InvalidArgument("That endpoint returns a session secret and is not exposed.")
        family = args.get("family") or "public"
        if family not in ("public", "internal"):
            raise InvalidArgument("family must be public or internal.")
        params = args.get("params") or {}
        if not isinstance(params, dict):
            raise InvalidArgument("params must be an object.")
        for key, value in params.items():
            values = value if isinstance(value, list) else [value]
            if any(isinstance(v, (dict, list)) or v is None for v in values):
                raise InvalidArgument(f"params.{key} must be a scalar or an array of scalars.")
        max_chars = args.get("max_chars", 20000)
        if (
            isinstance(max_chars, bool)
            or not isinstance(max_chars, int)
            or not (200 <= max_chars <= 200000)
        ):
            raise InvalidArgument("max_chars must be an integer from 200 to 200000.")
        body = args.get("body")
        if method == "GET":
            if body is not None:
                raise InvalidArgument("A GET request takes no body.")
            if args.get("confirm") is not None:
                raise InvalidArgument("confirm only applies to non-GET methods.")
        else:
            self._require_writable(f"A {method} request")
            if args.get("confirm") is not True:
                return self._result(
                    tool,
                    f"Nothing was sent: a {method} request needs confirm=true.",
                    {"sent": False, "method": method, "path": path},
                    ok=False,
                    code="CONFIRMATION_REQUIRED",
                    next_actions=["Ask the user, then call again with confirm=true"],
                )
        response = self.client.send(method, path, family=family, params=params, body=body)
        text = response.text
        data: dict[str, Any] = {
            "sent": True,
            "method": method,
            "path": path,
            "host": self.client.config.space_host,
            "status": response.status_code,
            "content_type": response.headers.get("content-type"),
            "total_chars": len(text),
            "truncated": len(text) > max_chars,
        }
        warnings = []
        parsed = None
        if not data["truncated"]:
            try:
                parsed = self.client.decode(response, f"{method} {path}")
            except PlatformHTTPError as error:
                warnings.append(_mask_token_text(str(error)))  # it quotes the body
        if parsed is not None:
            data["body"] = self._mask_tokens(parsed)
        else:
            # Mask on the whole text, then cut: a token must not survive
            # because the cut fell between its key and its value.
            data["body_text"] = _mask_token_text(self.client.redactor.scrub(text))[:max_chars]
        if data["truncated"]:
            warnings.append(
                f"The response has {len(text)} characters; only the first {max_chars} are "
                "returned. Narrow the request or raise max_chars."
            )
        return self._result(
            tool,
            f"{method} {path} -> HTTP {response.status_code}.",
            data,
            modified=method != "GET",
            warnings=warnings,
        )
