"""Registry-wide contract tests: every tool the server registers.

The server is built offline (no CATIA, no COM) and each tool is checked for:
name, description, a valid input schema, required inputs that exist,
annotations, cross-references to tools that exist, and -- statically, by
reading the owning module's source -- that every input the schema advertises
is actually consumed by the implementation (an advertised input the code
never reads is a lie to the model calling the tool).

Exceptions live in tests/schema_contract_allowlist.json, each with a reason:

- `legacy_tools`: names registered before 0.4.0. Only they may still rely on
  name-derived annotations and omit `additionalProperties: false`; every tool
  added since must set both explicitly.
- `ignored_inputs`: justified, permanent exceptions to the consumed-input check.
- `in_flight`: known violations another 0.4.0 workstream is fixing. They are
  reported as xfail(strict=False). INTEGRATOR: when the tree is integrated,
  delete the fixed entries (an XPASS in the summary names them) so the
  checks become hard failures again.
"""

from __future__ import annotations

import ast
import inspect
import json
import re
from functools import cache
from pathlib import Path
from typing import Any

import pytest
from jsonschema import ValidationError, validate
from jsonschema.validators import validator_for

ALLOWLIST_PATH = Path(__file__).with_name("schema_contract_allowlist.json")
ALLOWLIST: dict[str, Any] = json.loads(ALLOWLIST_PATH.read_text(encoding="utf-8"))
LEGACY_TOOLS: frozenset[str] = frozenset(ALLOWLIST["legacy_tools"])
IGNORED_INPUTS: dict[str, dict[str, str]] = ALLOWLIST["ignored_inputs"]
IN_FLIGHT: dict[str, Any] = ALLOWLIST["in_flight"]

NAME = re.compile(r"^catia_[a-z][a-z0-9]*(_[a-z0-9]+)*$")
MENTION = re.compile(r"\bcatia_[a-z0-9_]+\*?")
HINTS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")

# Names this release promises (0.4.0). Not registered yet = in-flight work.
RELEASE_TOOLS = (
    "catia_get_model_state",
    "catia_get_ui_state",
    "catia_dismiss_dialog",
    "catia_guide",
    "catia_find_tools",
    "catia_batch",
    "catia_sketch_draw",
    "catia_drawing_format_text",
    "catia_platform_status",
    "catia_platform_search",
    "catia_platform_bom",
)


class Registry:
    """The offline server and its raw tool definitions."""

    def __init__(self, monkeypatch_env: dict[str, str] | None = None) -> None:
        from catia_mcp import guard
        from catia_mcp import server as server_module

        self.guard = guard
        self.server_module = server_module
        self.server = server_module.CATIAMCPServer()
        self.owners: dict[str, Any] = dict(self.server._tool_router)
        self.definitions: dict[str, dict[str, Any]] = {}
        for module in self.server._tool_modules:
            for definition in module.get_tool_definitions():
                self.definitions[definition["name"]] = definition
        previous = self.server.toolset
        self.server.toolset = "full"
        try:
            self.listed = {tool.name: tool for tool in self.server.list_tools()}
        finally:
            self.server.toolset = previous
        # One worker thread per server: release it, nothing ran on it.
        self.server._executor.shutdown(wait=False)


def _build() -> tuple[Registry | None, str | None]:
    try:
        return Registry(), None
    except Exception as error:  # noqa: BLE001
        import traceback

        return None, f"{type(error).__name__}: {error}\n{traceback.format_exc()}"


REGISTRY, BUILD_ERROR = _build()
TOOL_NAMES: list[str] = sorted(REGISTRY.definitions) if REGISTRY else []


def _in_flight(kind: str, key: str) -> str | None:
    """Reason when (kind, key) is a known in-flight violation."""
    entry = IN_FLIGHT.get(kind, {})
    if isinstance(entry, dict):
        return entry.get(key)
    return None


def _xfail_if_in_flight(kind: str, key: str) -> None:
    reason = _in_flight(kind, key)
    if reason:
        pytest.xfail(f"in flight ({kind}: {key}): {reason} INTEGRATOR: remove this allowlist entry.")


def _xfail_if_only_release_tools(unknown: list[str], where: str) -> None:
    """A reference to a 0.4.0 tool whose module is not wired yet is in-flight
    work, not a stale reference."""
    if unknown and set(unknown) <= set(RELEASE_TOOLS):
        pytest.xfail(
            f"in flight: {where} mentions release tools that are not registered yet: "
            f"{unknown}. INTEGRATOR: wire their modules into server.py."
        )


def tool_cases() -> list[Any]:
    return [pytest.param(name, id=name) for name in TOOL_NAMES]


# ── the registry as a whole ──


def test_server_builds_offline():
    assert REGISTRY is not None, f"CATIAMCPServer() could not be built offline:\n{BUILD_ERROR}"
    assert len(TOOL_NAMES) >= 100, f"only {len(TOOL_NAMES)} tools registered"


def test_allowlist_file_is_well_formed():
    assert set(ALLOWLIST) >= {"legacy_tools", "ignored_inputs", "in_flight"}
    assert len(LEGACY_TOOLS) == len(ALLOWLIST["legacy_tools"]), "duplicate legacy tool names"
    for tool, inputs in IGNORED_INPUTS.items():
        for name, reason in inputs.items():
            assert isinstance(reason, str) and len(reason) >= 20, (
                f"ignored_inputs[{tool}][{name}] needs a real justification"
            )
    for kind, entries in IN_FLIGHT.items():
        if kind.startswith("_"):
            continue
        assert isinstance(entries, dict), kind
        for key, reason in entries.items():
            assert isinstance(reason, str) and reason, f"in_flight[{kind}][{key}] needs a reason"


@pytest.mark.skipif(REGISTRY is None, reason="server did not build")
def test_allowlist_names_only_registered_tools():
    """A stale exception hides nothing but rots: remove entries for tools
    that were renamed or removed."""
    known = set(TOOL_NAMES)
    stale = sorted(set(IGNORED_INPUTS) - known)
    assert not stale, f"ignored_inputs lists tools that are not registered: {stale}"
    stale = sorted(
        key.split(".")[0]
        for kind in ("ignored_inputs", "annotations", "schema")
        for key in IN_FLIGHT.get(kind, {})
        if key.split(".")[0] not in known
    )
    removed_ok = set(IN_FLIGHT.get("removed_legacy_tools", {}))
    assert not stale, f"in_flight lists tools that are not registered: {stale}"
    missing = sorted(LEGACY_TOOLS - known - removed_ok)
    assert not missing, (
        f"legacy tools no longer registered: {missing}. A removal or rename is a breaking "
        "change: record it in in_flight.removed_legacy_tools with the reason (and in the "
        "CHANGELOG), or restore the tool."
    )


@pytest.mark.skipif(REGISTRY is None, reason="server did not build")
def test_every_registered_tool_is_listed_with_the_full_toolset():
    assert set(REGISTRY.listed) == set(REGISTRY.owners) == set(TOOL_NAMES)


@pytest.mark.skipif(REGISTRY is None, reason="server did not build")
@pytest.mark.parametrize(
    "set_name", ["CORE_TOOLS", "_NO_AUTO_CONNECT", "_DOCUMENT_SWITCH", "_CREATES_CONTENT", "_SCRIPT_TOOLS"]
)
def test_server_tool_sets_name_registered_tools(set_name):
    names = getattr(REGISTRY.server_module, set_name, None)
    if names is None:
        pytest.skip(f"server.{set_name} does not exist in this build")
    unknown = sorted(set(names) - set(TOOL_NAMES))
    if unknown:
        _xfail_if_in_flight("stale_set_members", set_name)
    assert not unknown, f"server.{set_name} names tools that are not registered: {unknown}"


@pytest.mark.skipif(REGISTRY is None, reason="server did not build")
def test_guard_exemptions_name_registered_tools():
    unknown = sorted(set(REGISTRY.guard.EXEMPT) - set(TOOL_NAMES))
    if unknown:
        _xfail_if_in_flight("stale_set_members", "guard.EXEMPT")
    assert not unknown, f"guard.EXEMPT names tools that are not registered: {unknown}"


def _unknown_mentions(text: str, known: set[str]) -> list[str]:
    unknown = []
    for mention in MENTION.findall(text or ""):
        if mention.endswith(("*", "_")):
            prefix = mention.rstrip("*")
            if not any(name.startswith(prefix) for name in known):
                unknown.append(mention)
        elif mention not in known and mention != "catia_mcp":
            unknown.append(mention)
    return sorted(set(unknown))


@pytest.mark.skipif(REGISTRY is None, reason="server did not build")
def test_server_instructions_mention_only_registered_tools():
    instructions = getattr(REGISTRY.server_module, "INSTRUCTIONS", "") or ""
    unknown = _unknown_mentions(instructions, set(TOOL_NAMES))
    if unknown:
        _xfail_if_only_release_tools(unknown, "the server instructions")
        _xfail_if_in_flight("unknown_mentions", "INSTRUCTIONS")
    assert not unknown, f"the server instructions tell the model to call unregistered tools: {unknown}"


@pytest.mark.skipif(REGISTRY is None, reason="server did not build")
@pytest.mark.parametrize("name", RELEASE_TOOLS)
def test_release_tools_are_registered(name):
    if name not in TOOL_NAMES:
        pytest.xfail(
            f"in flight: {name} is promised for 0.4.0 but not registered yet. INTEGRATOR: "
            "wire its module into server.py."
        )
    assert name in REGISTRY.listed


@pytest.mark.skipif(REGISTRY is None, reason="server did not build")
def test_modules_declare_uses_com_as_a_bool_when_they_declare_it():
    for module in REGISTRY.server._tool_modules:
        flag = getattr(module, "uses_com", True)
        assert isinstance(flag, bool), f"{type(module).__name__}.uses_com must be a bool"


# ── every tool ──


@pytest.mark.parametrize("name", tool_cases())
def test_name_and_description(name):
    definition = REGISTRY.definitions[name]
    assert NAME.match(name), f"{name}: tool names are catia_ + lower snake case"
    assert len(name) <= 64, f"{name}: longer than 64 characters"
    description = definition.get("description")
    assert isinstance(description, str) and len(description.strip()) >= 20, (
        f"{name}: the description is missing or too short to guide a model"
    )


@pytest.mark.parametrize("name", tool_cases())
def test_input_schema_is_a_valid_object_schema(name):
    for schema in (REGISTRY.definitions[name]["inputSchema"], REGISTRY.listed[name].inputSchema):
        assert isinstance(schema, dict)
        validator_for(schema).check_schema(schema)
        assert schema.get("type") == "object", f"{name}: inputSchema.type must be 'object'"
        properties = schema.get("properties", {})
        assert isinstance(properties, dict), f"{name}: properties must be an object"
        for key, spec in properties.items():
            assert isinstance(spec, dict) and spec, f"{name}.{key}: empty property schema"


@pytest.mark.parametrize("name", tool_cases())
def test_required_inputs_are_declared_properties(name):
    for path, schema in _object_schemas(REGISTRY.definitions[name]["inputSchema"]):
        required = schema.get("required", [])
        assert isinstance(required, list) and len(set(required)) == len(required), f"{name}{path}"
        missing = sorted(set(required) - set(schema.get("properties", {})))
        assert not missing, f"{name}{path}: required but not declared: {missing}"


@pytest.mark.parametrize("name", tool_cases())
def test_defaults_satisfy_their_own_schema(name):
    for path, schema in _object_schemas(REGISTRY.definitions[name]["inputSchema"]):
        for key, spec in schema.get("properties", {}).items():
            if isinstance(spec, dict) and "default" in spec:
                try:
                    validate(spec["default"], spec)
                except ValidationError as error:
                    pytest.fail(f"{name}{path}.{key}: default {spec['default']!r} is invalid: {error.message}")


@pytest.mark.parametrize("name", tool_cases())
def test_listed_annotations_are_present_and_consistent(name):
    tool = REGISTRY.listed[name]
    annotations = tool.annotations
    assert annotations is not None, f"{name}: no annotations in tools/list"
    assert isinstance(annotations.readOnlyHint, bool), f"{name}: readOnlyHint must be set"
    assert annotations.openWorldHint is not None, f"{name}: openWorldHint must be set"
    if annotations.readOnlyHint:
        assert not annotations.destructiveHint, f"{name}: read-only and destructive at once"
        assert name not in REGISTRY.server._guarded, f"{name}: read-only tools are not write-guarded"
    else:
        assert isinstance(annotations.destructiveHint, bool), f"{name}: destructiveHint must be set"
    guard_args = set(REGISTRY.guard.GUARD_ARGS)
    listed_properties = set(tool.inputSchema.get("properties", {}))
    if name in REGISTRY.server._guarded:
        assert guard_args <= listed_properties, f"{name}: guarded but lists no target_id"
    else:
        assert not (guard_args & listed_properties), f"{name}: lists guard inputs but is not guarded"


@pytest.mark.parametrize("name", tool_cases())
def test_new_tools_set_annotations_and_closed_schemas_explicitly(name):
    """0.4.0 module contract. Tools that existed before it are exempt until
    they are migrated (remove them from legacy_tools as they are)."""
    definition = REGISTRY.definitions[name]
    explicit = definition.get("annotations") or {}
    complete = all(isinstance(explicit.get(hint), bool) for hint in HINTS)
    closed = definition["inputSchema"].get("additionalProperties") is False
    if name in LEGACY_TOOLS:
        if not (complete and closed):
            pytest.skip("legacy tool: annotations/additionalProperties not migrated yet")
        return
    if not (complete and closed):
        _xfail_if_in_flight("annotations", name)
    assert complete, f"{name}: a new tool must set all of {HINTS} explicitly; got {explicit}"
    assert closed, f"{name}: a new tool must set inputSchema.additionalProperties to false"


@pytest.mark.parametrize("name", tool_cases())
def test_description_mentions_only_registered_tools(name):
    unknown = _unknown_mentions(REGISTRY.definitions[name].get("description", ""), set(TOOL_NAMES))
    schema_text = json.dumps(REGISTRY.definitions[name]["inputSchema"])
    unknown += [m for m in _unknown_mentions(schema_text, set(TOOL_NAMES)) if m not in unknown]
    if unknown:
        _xfail_if_only_release_tools(unknown, name)
        _xfail_if_in_flight("unknown_mentions", name)
    assert not unknown, f"{name}: refers to tools that are not registered: {unknown}"


# ── advertised inputs are consumed (static) ──


def _object_schemas(schema: Any, path: str = "") -> list[tuple[str, dict[str, Any]]]:
    """Every sub-schema that declares properties, with its path."""
    found: list[tuple[str, dict[str, Any]]] = []
    if not isinstance(schema, dict):
        return found
    if isinstance(schema.get("properties"), dict):
        found.append((path, schema))
        for key, spec in schema["properties"].items():
            found.extend(_object_schemas(spec, f"{path}.{key}"))
    if "items" in schema:
        items = schema["items"]
        for item in items if isinstance(items, list) else [items]:
            found.extend(_object_schemas(item, f"{path}[]"))
    for keyword in ("anyOf", "oneOf", "allOf"):
        for option in schema.get(keyword, []) or []:
            found.extend(_object_schemas(option, path))
    for keyword in ("$defs", "definitions"):
        for key, spec in (schema.get(keyword) or {}).items():
            found.extend(_object_schemas(spec, f"{path}#{key}"))
    return found


def advertised_inputs(schema: dict[str, Any]) -> list[str]:
    """Dotted names of every property a schema advertises, nested ones included."""
    names = []
    for path, sub in _object_schemas(schema):
        for key in sub["properties"]:
            names.append(f"{path}.{key}".lstrip("."))
    return sorted(set(names))


_DEFINITION_FUNCTIONS = re.compile(r"(tool_)?definitions?$|schema", re.IGNORECASE)


class _References(ast.NodeVisitor):
    """Names a module can consume an input by.

    Counted: string constants used in code (subscripts, call arguments,
    comparisons, tuples iterated over, match patterns), parameter names and
    keyword-argument names (inputs passed on as **arguments).

    Not counted: strings that only appear as data inside dict literals
    (schema declarations, wherever they are written), and anything inside a
    function that builds tool definitions. Entering a call, subscript or
    comparison inside a dict counts again: {"x": args["x"]} consumes x.
    """

    def __init__(self) -> None:
        self.names: set[str] = set()
        self._data_depth = 0

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        if _DEFINITION_FUNCTIONS.search(node.name):
            return
        for arg in [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]:
            self.names.add(arg.arg)
        self.generic_visit(node)

    visit_AsyncFunctionDef = visit_FunctionDef  # type: ignore[assignment]

    def visit_Dict(self, node: ast.Dict) -> None:
        self._data_depth += 1
        self.generic_visit(node)
        self._data_depth -= 1

    def _code(self, node: ast.AST) -> None:
        depth, self._data_depth = self._data_depth, 0
        self.generic_visit(node)
        self._data_depth = depth

    visit_Call = visit_Subscript = visit_Compare = visit_Attribute = _code
    visit_JoinedStr = visit_Lambda = visit_IfExp = visit_BoolOp = _code

    def visit_keyword(self, node: ast.keyword) -> None:
        if node.arg:
            self.names.add(node.arg)
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str) and self._data_depth == 0:
            self.names.add(node.value)

    def visit_MatchValue(self, node: ast.MatchValue) -> None:
        self._code(node)


def references_in_source(source: str) -> set[str]:
    visitor = _References()
    visitor.visit(ast.parse(source))
    return visitor.names


def _package_imports(tree: ast.Module, package: str) -> set[str]:
    """Dotted names of the same-package modules a module imports."""
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            if node.module == package or node.module.startswith(package + "."):
                modules.add(node.module)
                modules.update(f"{node.module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Import):
            modules.update(a.name for a in node.names if a.name.startswith(package + "."))
    return modules


@cache
def _file_references(path: str) -> tuple[frozenset[str], frozenset[str]]:
    source = Path(path).read_text(encoding="utf-8")
    tree = ast.parse(source)
    visitor = _References()
    visitor.visit(tree)
    return frozenset(visitor.names), frozenset(_package_imports(tree, "catia_mcp"))


@cache
def module_references(path: str) -> frozenset[str]:
    """References in a tool module and in the catia_mcp helper modules it
    imports directly (a tool may parse its inputs in a shared helper)."""
    import importlib.util

    names, imports = _file_references(path)
    collected = set(names)
    for dotted in imports:
        try:
            spec = importlib.util.find_spec(dotted)
        except (ImportError, ValueError):
            continue
        origin = getattr(spec, "origin", None)
        if origin and origin.endswith(".py") and "catia_mcp" in origin and origin != path:
            if Path(origin).name == "server.py":
                continue
            collected |= _file_references(origin)[0]
    return frozenset(collected)


def unconsumed_inputs(name: str) -> list[str]:
    definition = REGISTRY.definitions[name]
    owner = REGISTRY.owners[name]
    path = inspect.getsourcefile(type(owner))
    assert path, f"{name}: no source file for {type(owner).__name__}"
    references = module_references(path)
    allowed = set(IGNORED_INPUTS.get(name, {}))
    missing = []
    for dotted in advertised_inputs(definition["inputSchema"]):
        leaf = dotted.rsplit(".", 1)[-1].replace("[]", "")
        if dotted in allowed or leaf in allowed or leaf in REGISTRY.guard.GUARD_ARGS:
            continue
        if leaf not in references:
            missing.append(dotted)
    return missing


@pytest.mark.parametrize("name", tool_cases())
def test_every_advertised_input_is_consumed(name):
    missing = unconsumed_inputs(name)
    known = {m for m in missing if _in_flight("ignored_inputs", f"{name}.{m}")}
    unexpected = sorted(set(missing) - known)
    assert not unexpected, (
        f"{name} advertises inputs its module ({type(REGISTRY.owners[name]).__name__}) never "
        f"reads: {unexpected}. Consume them, remove them from the schema, or add a justified "
        f"entry to {ALLOWLIST_PATH.name} (ignored_inputs)."
    )
    if known:
        reasons = "; ".join(f"{m}: {_in_flight('ignored_inputs', f'{name}.{m}')}" for m in sorted(known))
        pytest.xfail(f"in flight, ignored inputs ({reasons}). INTEGRATOR: remove these allowlist entries.")


@pytest.mark.skipif(REGISTRY is None, reason="server did not build")
def test_in_flight_ignored_inputs_are_still_violations():
    """An in-flight entry that no longer fails is done: delete it, so the
    check is enforced again."""
    fixed = []
    for key in IN_FLIGHT.get("ignored_inputs", {}):
        tool, _, dotted = key.partition(".")
        if tool in REGISTRY.definitions and dotted not in unconsumed_inputs(tool):
            fixed.append(key)
    if fixed:
        pytest.xfail(
            f"INTEGRATOR: these in_flight.ignored_inputs entries are fixed, delete them: {fixed}"
        )


# ── the static check itself ──


def test_reference_scan_separates_schema_data_from_code():
    source = '''
SHARED = {"declared_only": {"type": "number"}, "required": ["declared_in_list"]}

class Tools:
    def get_tool_definitions(self):
        return [{"name": "t", "inputSchema": {"properties": {"inside_definitions": {}}}}]

    def execute(self, tool_name, arguments):
        match tool_name:
            case "matched_name":
                pass
        a = arguments["subscripted"]
        b = arguments.get("got", 1)
        if "compared" in arguments:
            pass
        for key in ("looped_a", "looped_b"):
            arguments.get(key)
        payload = {"data_key": arguments["nested_in_dict"]}
        return self._run(**arguments), helper(keyword_name=1)

    def _run(self, parameter_name=None, *, kw_only_name=None):
        return f"{parameter_name['fstring_key']}"
'''
    names = references_in_source(source)
    assert {
        "subscripted", "got", "compared", "looped_a", "looped_b", "nested_in_dict",
        "parameter_name", "kw_only_name", "keyword_name", "matched_name", "fstring_key",
    } <= names
    assert not {"declared_only", "declared_in_list", "inside_definitions", "data_key"} & names


def test_advertised_inputs_walks_nested_objects_and_arrays():
    schema = {
        "type": "object",
        "properties": {
            "entities": {
                "type": "array",
                "items": {"type": "object", "properties": {"kind": {}, "at": {"properties": {"x": {}}}}},
            },
            "mode": {"anyOf": [{"type": "object", "properties": {"deep": {}}}, {"type": "string"}]},
        },
    }
    assert advertised_inputs(schema) == [
        "entities", "entities[].at", "entities[].at.x", "entities[].kind", "mode", "mode.deep",
    ]


def test_unknown_mentions_understands_prefixes_and_wildcards():
    known = {"catia_pad", "catia_gsd_point"}
    text = "Use catia_pad, any catia_gsd_* tool or catia_gsd_ tools; never catia_nope or catia_zzz_*."
    assert _unknown_mentions(text, known) == ["catia_nope", "catia_zzz_*"]
