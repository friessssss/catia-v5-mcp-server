"""Configuration: Model versions, effectivity expressions, filter tokens.

How the platform models it (verified by the notes): one Model is the
configuration context; configurations are Model Versions forming a DAG;
content is filtered by evolution effectivity carried on instances.

The working recipe for a configuration-filtered structure is
`create_filter_token` + `internal.progressive_expand(config_token=...)`: the
token only marks paths and the truncate processor removes them.

Measured accuracy of that recipe against the native export, from the notes:
presence close (a low-teens number of parts unexplained out of about four
thousand), occurrence counts exact for about 81% of part numbers. It is not
a proven reproduction of the native export.
"""

from __future__ import annotations

import re
from typing import Any
from xml.sax.saxutils import quoteattr

from catia_mcp.errors import AmbiguousTarget, InvalidArgument, ObjectNotFound
from catia_mcp.platform.client import PlatformClient
from catia_mcp.platform.errors import PlatformHTTPError
from catia_mcp.platform.util import now_ms, safe_id

VERSION_GRAPH_PATH = "/resources/v1/dslc/versiongraph"
VOLATILE_FILTER_PATH = "/resources/modeler/configuration/filteringServices/createVolatileFilter"
MODEL_PATH = "/resources/v1/modeler/dspfl/dspfl:Model"
PREFIX_MARK = "Model Version"


class EffectivityParseError(InvalidArgument):
    """The expression does not fit the known grammar. Never treated as
    'unrestricted' silently."""

    code = "INVALID_ARGUMENT"


# ----------------------------------------------------------------- the graph


def version_graph(client: PlatformClient, model_id: str) -> list[dict[str, Any]]:
    payload = client.call(
        "POST",
        VERSION_GRAPH_PATH,
        family="internal",
        params=[
            ("withThumbnail", 0),
            ("withIsLastVersion", 0),
            ("withAttributes", 1),
            ("withCopyFrom", 1),
        ],
        body={"graphRequests": [{"id": safe_id(model_id, "model_id")}]},
    )
    graphs = payload.get("graphs") if isinstance(payload, dict) else None
    raw = (graphs[0].get("versions") if graphs and isinstance(graphs[0], dict) else None) or []
    versions = []
    for version in raw:
        if not isinstance(version, dict) or not version.get("id"):
            continue
        label, code = str(version.get("label") or ""), str(version.get("code") or "")
        versions.append(
            {
                "id": str(version["id"]),
                "label": label,
                "code": code,
                "ref": f"{label}-{code}",
                "maturity": version.get("maturity_nls"),
                "ancestors": [
                    str(a["id"])
                    for a in version.get("ancestors") or []
                    if isinstance(a, dict) and a.get("id")
                ],
            }
        )
    if not versions:
        raise ObjectNotFound(
            f"The version graph of {model_id} is empty: it is not a Model, or the account "
            "cannot read it."
        )
    return versions


def resolve_version(versions: list[dict[str, Any]], text: str) -> dict[str, Any]:
    """By code, then `label-code`, then exact label, then a unique label
    substring. Ambiguity is an error listing the candidates."""
    wanted = (text or "").strip()
    if not wanted:
        raise InvalidArgument("A model version (code or label) is required.")
    low = wanted.lower()
    for test in (
        lambda v: v["code"].lower() == low,
        lambda v: v["ref"].lower() == low,
        lambda v: v["label"].lower() == low,
        lambda v: low in v["label"].lower(),
    ):
        hits = [v for v in versions if test(v)]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise AmbiguousTarget(
                f"Model version {wanted!r} is ambiguous: " + ", ".join(v["ref"] for v in hits[:12])
            )
    raise ObjectNotFound(
        f"No model version matches {wanted!r}. Known: " + ", ".join(v["ref"] for v in versions[:30])
    )


def descendants(versions: list[dict[str, Any]], version_id: str) -> set[str]:
    """The version and everything derived from it."""
    kids: dict[str, list[str]] = {}
    for version in versions:
        for parent in version["ancestors"]:
            kids.setdefault(parent, []).append(version["id"])
    found, stack = set(), [version_id]
    while stack:
        current = stack.pop()
        if current not in found:
            found.add(current)
            stack.extend(kids.get(current, []))
    return found


# -------------------------------------------------------- effectivity grammar
#
#   <ModelTitle> ": Model Version " <term> [" OR " <term>]...
#   term := <ref>                      that version only
#         | <ref> "<"                  that version and all its descendants
#         | <ref> "<" "{" <ref>, ... "}"   descendants minus each leaf's subtree
#   ref  := "<label>-<code>" ["*"]
#
# A starred root is excluded itself; a starred leaf is itself included but
# still cuts its descendants (that starred-leaf reading is UNTESTED).


def parse_effectivity(expression: str, versions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Terms of an expression. Labels contain spaces and hyphens, so known
    `label-code` strings are replaced by sentinels (longest first) before
    tokenising. Anything left unparsed raises EffectivityParseError."""
    text = (expression or "").strip()
    if not text:
        return []
    if PREFIX_MARK in text:
        text = text.split(PREFIX_MARK, 1)[1]
    by_token: dict[str, dict[str, Any]] = {}
    for index, version in enumerate(sorted(versions, key=lambda v: len(v["ref"]), reverse=True)):
        token = f"\x00{index}\x00"
        by_token[token] = version
        text = text.replace(version["ref"], token)
    ref = r"(\x00\d+\x00)\s*(\*?)"
    term_re = re.compile(rf"^\s*{ref}\s*(?:(<)\s*(?:\{{(.*)\}})?)?\s*$", re.DOTALL)
    terms = []
    for chunk in re.split(r"\bOR\b", text):
        match = term_re.match(chunk)
        if not match:
            raise EffectivityParseError(
                "Cannot parse the effectivity expression term "
                f"{_restore(chunk, by_token).strip()!r} (unknown model version or grammar)."
            )
        token, star, open_ended, leaves_text = match.groups()
        leaves = []
        if leaves_text is not None:
            for part in leaves_text.split(","):
                leaf = re.match(rf"^\s*{ref}\s*$", part)
                if not leaf:
                    raise EffectivityParseError(
                        "Cannot parse the excluded version "
                        f"{_restore(part, by_token).strip()!r} in the effectivity expression."
                    )
                leaves.append({"id": by_token[leaf.group(1)]["id"], "starred": bool(leaf.group(2))})
        terms.append(
            {
                "root": by_token[token]["id"],
                "root_starred": bool(star),
                "open_ended": bool(open_ended),
                "leaves": leaves,
            }
        )
    return terms


def _restore(text: str, by_token: dict[str, dict[str, Any]]) -> str:
    for token, version in by_token.items():
        text = text.replace(token, version["ref"])
    return text


def effective_versions(expression: str, versions: list[dict[str, Any]]) -> set[str] | None:
    """Ids of the versions the expression is effective for; None when the
    expression is empty (unrestricted)."""
    terms = parse_effectivity(expression, versions)
    if not terms:
        return None
    effective: set[str] = set()
    for term in terms:
        if not term["open_ended"]:
            selected = set() if term["root_starred"] else {term["root"]}
        else:
            selected = descendants(versions, term["root"])
            if term["root_starred"]:
                selected.discard(term["root"])
            for leaf in term["leaves"]:
                cut = descendants(versions, leaf["id"])
                if leaf["starred"]:
                    cut.discard(leaf["id"])
                selected -= cut
        effective |= selected
    return effective


def is_effective(expression: str, versions: list[dict[str, Any]], version_id: str) -> bool:
    effective = effective_versions(expression, versions)
    return True if effective is None else version_id in effective


# ---------------------------------------------------------------- filter token


def filter_xml(model_name: str, revision_code: str) -> str:
    """The only filter form the platform accepts: selection mode 150%, view
    Current, and the (Model name, version code) pair."""
    name, code = quoteattr(model_name), quoteattr(revision_code)
    return (
        '<CfgFilterExpression xmlns:xs="http://www.w3.org/2001/XMLSchema-instance" '
        'xmlns="urn:com:dassault_systemes:config" '
        'xs:schemaLocation="urn:com:dassault_systemes:config CfgFilterExpression.xsd">'
        '<FilterSelection SelectionMode="150%" SelectionView="Current">'
        f'<Context HolderType="Model" HolderName={name}>'
        f'<TreeSeries Type="ProductState" Name={name}>'
        f"<Single Name={name} Revision={code}/>"
        "</TreeSeries></Context></FilterSelection></CfgFilterExpression>"
    )


def model(client: PlatformClient, model_id: str) -> dict[str, Any]:
    payload = client.call("GET", f"{MODEL_PATH}/{safe_id(model_id, 'model_id')}")
    found = payload.get("member") if isinstance(payload, dict) else None
    record = found[0] if isinstance(found, list) and found else payload
    return record if isinstance(record, dict) else {}


def create_filter_token(
    client: PlatformClient, model_id: str, model_name: str, revision_code: str
) -> dict[str, Any]:
    """Compile a volatile configuration filter. Nothing persistent is created."""
    if not model_name or not revision_code:
        raise InvalidArgument("The Model name and the model-version code are both required.")
    try:
        payload = client.call(
            "POST",
            VOLATILE_FILTER_PATH,
            family="internal",
            params=[("timestamp", now_ms())],
            body={
                "version": "1.2",
                "output": {"targetFormat": "TXT"},
                "expression": {
                    "version": "0.1",
                    "format": "xml",
                    "content": filter_xml(model_name, revision_code),
                },
                "dictionary": {"version": "0.1", "id": {"pid": safe_id(model_id, "model_id")}},
            },
            timeout=180.0,
        )
    except PlatformHTTPError as error:
        if getattr(error, "status_code", None) == 500:
            raise ObjectNotFound(
                f"The platform does not know model version code {revision_code!r} of Model "
                f"{model_name!r} (HTTP 500 from the filter compiler). Use the version `code` "
                "and the Model `name`, not display labels."
            ) from None
        raise
    token = payload.get("filterBinaryForExpand") if isinstance(payload, dict) else None
    if not token:
        raise PlatformHTTPError("The filter compiler returned no filter token.")
    echo = " ".join(
        str(e.get("content") or "")
        for e in (payload.get("filterExpression") or [])
        if isinstance(e, dict)
    ).strip()
    return {
        "token": str(token),
        "echo": echo or None,
        "echo_matches": (revision_code in echo) if echo else None,
    }
