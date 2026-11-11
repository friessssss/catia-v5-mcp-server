"""Structured model state and a change-detection fingerprint.

`collect()` reads, in one pass, what an agent needs to verify its work:
the active object, bodies with their feature tree, sketches, geometrical
sets, parameters, per-body volume, update status, and a product or drawing
summary. `fingerprint()` reads a cheaper subset and hashes it, so two
calls can tell whether the model changed in between (used by catia_undo /
catia_redo and catia_run_python).

Nothing here modifies CATIA. Every read is defensive: a member this
release does not expose becomes null, never an exception, and a section
that cannot be read is reported in `incomplete`.

What the fingerprint covers: the active object, body and geometrical-set
structure (names and types), sketch element and constraint counts,
parameter values (up to a cap), solid volume per body, product children,
drawing sheets/views with their text, dimension and table counts. What it
does NOT cover: colours and visibility, PLM attributes, the camera, text
content of drawing notes, and anything in another window. An unchanged
fingerprint therefore means "no structural, dimensional or volumetric
change seen", not "nothing at all changed".

UNVALIDATED LIVE on 3DEXPERIENCE: Part.IsInactive / Part.IsUpToDate,
Document.Saved, Parameters.RootParameterSet.DirectParameters and
Dimension.Unit.Symbol are V5-documented members read behind feature
detection.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import PurePath
from typing import Any

from catia_mcp.automation import iter_items, name_exists
from catia_mcp.introspect import type_name

V5_KINDS = {
    ".catpart": "part",
    ".catproduct": "product",
    ".catdrawing": "drawing",
    ".catprocess": "process",
    ".catanalysis": "analysis",
    ".catmaterial": "material",
}

FINGERPRINT_PARAMETER_CAP = 300
FINGERPRINT_ELEMENT_CAP = 2000
_GEOSET_DEPTH = 4
# Texts, dimensions and tables of a drawing whose content (not just count)
# goes into the fingerprint, and table cells read per table.
FINGERPRINT_DRAWING_CAP = 600
_FINGERPRINT_TABLE_CELLS = 200

# What a fingerprint of each kind does NOT see. An unchanged fingerprint
# proves nothing about these; callers must say so instead of "no change".
_BLIND_ALWAYS = [
    "colour, visibility and other graphic properties", "camera and window layout",
    "PLM attributes and maturity", "other open windows or documents",
]
FINGERPRINT_BLIND_SPOTS: dict[str, list[str]] = {
    "none": [],
    "part": [
        "feature activation (active / inactive)",
        "sketch geometry that moved without changing the element or constraint count",
        "feature definitions that leave names, parameter values and volume unchanged",
        *_BLIND_ALWAYS,
    ],
    "product": [
        "instance positions and constraints",
        "components below the first level of the tree",
        *_BLIND_ALWAYS,
    ],
    "drawing": [
        "text formatting (font, size, bold, frame of a text)",
        "dimension position and tolerance display",
        "generated view geometry, 2D geometry and dress-up",
        "annotations beyond the fingerprint cap (see `complete`)",
        *_BLIND_ALWAYS,
    ],
}


def blind_spots(kind: str) -> list[str]:
    """What the fingerprint of an object of `kind` does not cover."""
    return list(FINGERPRINT_BLIND_SPOTS.get(kind, _BLIND_ALWAYS))
_UNIT_SUFFIX = re.compile(r"^\s*[-+]?[\d.,]+(?:[eE][-+]?\d+)?\s*([^\d\s].*)$")

NO_3DX_DIRTY_FLAG = (
    "The 3DEXPERIENCE automation API documents no modified flag for editor content; "
    "treat unsaved state as unknown."
)


def _try(getter: Any, default: Any = None) -> Any:
    try:
        return getter()
    except Exception:  # noqa: BLE001 -- unreadable members are reported as null
        return default


def _text(value: Any) -> str | None:
    return None if value is None else str(value)


def _name(obj: Any) -> str:
    return str(_try(lambda: obj.Name, "<unnamed>"))


def _count(collection: Any) -> int:
    return int(_try(lambda: collection.Count, 0) or 0)


def _round(value: float | None) -> float | None:
    """Six significant digits: stable against measurement noise."""
    if value is None:
        return None
    return float(f"{float(value):.6g}")


def feature_type(obj: Any) -> str:
    """COM class name from type information (locale independent), else the
    tree name without its '.N' suffix, else 'unknown'."""
    name = type_name(obj)
    if name:
        return name
    stem = _name(obj).rsplit(".", 1)[0].strip()
    return stem if stem and stem != "<unnamed>" else "unknown"


def v5_kind(doc: Any) -> str:
    name = _try(lambda: str(doc.Name)) or ""
    kind = V5_KINDS.get(PurePath(name).suffix.lower())
    if kind:
        return kind
    # Unsaved or renamed documents: classify by member (name check only).
    for member, label in (("Part", "part"), ("Product", "product"), ("Sheets", "drawing")):
        if name_exists(doc, member):
            return label
    return "other"


def active_kind(conn: Any) -> str:
    """'part', 'product', 'drawing', 'other' or 'none' for what is in front."""
    if conn.is_3dx:
        obj = _try(conn.active_object)
        return "none" if obj is None else conn.classify(obj)
    doc = _try(lambda: conn.app.ActiveDocument)
    return "none" if doc is None else v5_kind(doc)


def dirty_flag(conn: Any) -> tuple[bool | None, str | None]:
    """(has unsaved changes, reason when unknown)."""
    if conn.is_3dx:
        return None, NO_3DX_DIRTY_FLAG
    doc = _try(lambda: conn.app.ActiveDocument)
    if doc is None:
        return None, "No active document."
    saved = _try(lambda: doc.Saved)
    if isinstance(saved, bool):
        return (not saved), None
    return None, "Document.Saved could not be read."


# ── Part ──


def _flag(part: Any, method: str, obj: Any) -> bool | None:
    value = _try(lambda: getattr(part, method)(obj))
    return value if isinstance(value, bool) else None


def _feature(part: Any, obj: Any) -> dict[str, Any]:
    inactive = _flag(part, "IsInactive", obj)
    up_to_date = _flag(part, "IsUpToDate", obj)
    return {
        "name": _name(obj),
        "type": feature_type(obj),
        "active": None if inactive is None else not inactive,
        "suppressed": inactive,
        "up_to_date": up_to_date,
        # CATIA reports no per-feature error text; a feature that is active
        # yet not up to date is the one an update stopped at (or is pending).
        "update_error": None if up_to_date is None else bool(not up_to_date and not inactive),
    }


def _sketch(sketch: Any, owner: str) -> dict[str, Any]:
    return {
        "name": _name(sketch),
        "in": owner,
        "geometry_count": _try(lambda: int(sketch.GeometricElements.Count)),
        "constraints_count": _try(lambda: int(sketch.Constraints.Count)),
    }


class _Budget:
    """Shared cap on listed tree elements, so a huge part stays readable."""

    def __init__(self, limit: int) -> None:
        self.left = max(0, limit)
        self.truncated = False

    def take(self) -> bool:
        if self.left <= 0:
            self.truncated = True
            return False
        self.left -= 1
        return True


def _body(part: Any, body: Any, budget: _Budget, main: str | None, in_work: str | None) -> dict[str, Any]:
    name = _name(body)
    features: list[dict[str, Any]] = []
    shapes = _try(lambda: body.Shapes)
    total = _count(shapes) if shapes is not None else 0
    for index in range(1, total + 1):
        if not budget.take():
            break
        shape = _try(lambda i=index: shapes.Item(i))
        if shape is not None:
            features.append(_feature(part, shape))
    sketches = [
        _sketch(s, name) for s in _try(lambda: list(iter_items(body.Sketches)), [])
    ]
    return {
        "name": name,
        "is_main_body": None if main is None else name == main,
        "in_work": None if in_work is None else name == in_work,
        "feature_count": total,
        "features": features,
        "sketches": sketches,
        "surface_elements_count": _try(lambda: int(body.HybridShapes.Count)),
    }


def _geoset(part: Any, geoset: Any, budget: _Budget, depth: int) -> dict[str, Any]:
    name = _name(geoset)
    elements: list[dict[str, Any]] = []
    shapes = _try(lambda: geoset.HybridShapes)
    total = _count(shapes) if shapes is not None else 0
    for index in range(1, total + 1):
        if not budget.take():
            break
        shape = _try(lambda i=index: shapes.Item(i))
        if shape is not None:
            elements.append(_feature(part, shape))
    info: dict[str, Any] = {
        "name": name,
        "element_count": total,
        "elements": elements,
        "sketches": [
            _sketch(s, name) for s in _try(lambda: list(iter_items(geoset.HybridSketches)), [])
        ],
        "sets": [],
    }
    if depth < _GEOSET_DEPTH:
        for child in _try(lambda: list(iter_items(geoset.HybridBodies)), []):
            info["sets"].append(_geoset(part, child, budget, depth + 1))
    return info


def _unit(param: Any, text: str | None) -> str | None:
    symbol = _try(lambda: param.Unit.Symbol)
    if isinstance(symbol, str) and symbol:
        return symbol
    match = _UNIT_SUFFIX.match(text or "")
    return match.group(1).strip() if match else None


def _parameter(param: Any, user: bool) -> dict[str, Any]:
    text = _try(lambda: param.ValueAsString())
    text = text if isinstance(text, str) else None
    value = _try(lambda: param.Value)
    if not isinstance(value, (bool, int, float, str)):
        value = _text(value)
    return {
        "name": _name(param),
        "value": value,
        "value_text": text,
        "unit": _unit(param, text),
        "user_defined": user,
    }


def parameters(part: Any, limit: int, name_filter: str | None = None) -> dict[str, Any]:
    """Up to `limit` parameters, the user's own (root parameter set) first.
    Dimension values are in the session's units (CATIA automation: mm and
    degrees); `unit` is the parameter's unit symbol when CATIA gives one."""
    listed: list[dict[str, Any]] = []
    seen: set[str] = set()
    needle = (name_filter or "").lower()
    collection = _try(lambda: part.Parameters)
    total = _count(collection) if collection is not None else 0
    truncated = False

    def add(param: Any, user: bool) -> None:
        nonlocal truncated
        name = _name(param)
        if name in seen or (needle and needle not in name.lower()):
            return
        if len(listed) >= limit:
            truncated = True
            return
        seen.add(name)
        listed.append(_parameter(param, user))

    if limit > 0 and collection is not None:
        direct = _try(lambda: collection.RootParameterSet.DirectParameters)
        for param in _try(lambda: list(iter_items(direct)), []) if direct is not None else []:
            add(param, True)
        for index in range(1, total + 1):
            if truncated:
                break
            param = _try(lambda i=index: collection.Item(i))
            if param is not None:
                add(param, False)
    elif total:
        truncated = True
    return {"total": total, "listed": len(listed), "truncated": truncated, "items": listed}


def part_state(
    conn: Any,
    part: Any,
    measurer: Any | None = None,
    *,
    max_features: int = 200,
    max_parameters: int = 50,
    parameter_filter: str | None = None,
    measure: bool = True,
    bounding_box: bool = False,
) -> dict[str, Any]:
    budget = _Budget(max_features)
    main = _text(_try(lambda: part.MainBody.Name))
    in_work = _text(_try(lambda: part.InWorkObject.Name))
    bodies_raw = _try(lambda: list(iter_items(part.Bodies)), [])
    bodies = [_body(part, b, budget, main, in_work) for b in bodies_raw]
    warnings: list[str] = []
    for raw, info in zip(bodies_raw, bodies):
        info["volume_mm3"] = None
        if measure and measurer is not None and info["feature_count"]:
            info["volume_mm3"] = _round(measurer.body_volume_mm3(part, raw))
        elif measure and not info["feature_count"]:
            info["volume_mm3"] = 0.0
        if bounding_box and measurer is not None and info["feature_count"]:
            from catia_mcp.measure import body_vertex_box, box_dims

            try:
                box = body_vertex_box(measurer, conn.hso, raw, is_3dx=conn.is_3dx)
                info["bounding_box_mm"] = {
                    "min": box["min"], "max": box["max"], "size": box_dims(box),
                    "method": "vertex sweep (exact for planar-faced solids)",
                    "truncated": box["truncated"],
                }
            except Exception as error:  # noqa: BLE001 -- reported, not fatal
                info["bounding_box_mm"] = None
                warnings.append(f"Bounding box of '{info['name']}' unavailable: {error}")
    geosets = [
        _geoset(part, g, budget, 1) for g in _try(lambda: list(iter_items(part.HybridBodies)), [])
    ]
    sketches = [s for b in bodies for s in b["sketches"]]

    def gather(nodes: list[dict[str, Any]]) -> None:
        for node in nodes:
            sketches.extend(node["sketches"])
            gather(node["sets"])

    gather(geosets)
    stale = [
        f["name"]
        for group in ([b["features"] for b in bodies] + _elements(geosets))
        for f in group
        if f["update_error"]
    ]
    part_up_to_date = _flag(part, "IsUpToDate", part)
    state: dict[str, Any] = {
        "name": _name(part),
        "in_work_object": in_work,
        "main_body": main,
        "bodies": bodies,
        "geometrical_sets": geosets,
        "sketches": sketches,
        "parameters": parameters(part, max_parameters, parameter_filter),
        "update": {
            "up_to_date": part_up_to_date,
            "features_not_up_to_date": stale,
            "note": (
                "CATIA exposes no update-error text to a read. Run catia_update_part "
                "(or catia_run_python with update=true) to get the error message of a "
                "failing update."
            ),
        },
        "tree_truncated": budget.truncated,
    }
    volumes = [b["volume_mm3"] for b in bodies if b["volume_mm3"] is not None]
    state["volume_mm3"] = _round(sum(volumes)) if volumes else None
    if warnings:
        state["warnings"] = warnings
    return state


def _elements(geosets: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    groups: list[list[dict[str, Any]]] = []
    for node in geosets:
        groups.append(node["elements"])
        groups.extend(_elements(node["sets"]))
    return groups


# ── Product and drawing summaries ──


def product_summary(conn: Any, max_children: int = 100) -> dict[str, Any] | None:
    """Root and first-level children of the active product structure."""
    if conn.is_3dx:
        root = _try(conn.root_occurrence)
        if root is None:
            return None
        children = _try(lambda: root.Occurrences)
    else:
        root = _try(lambda: conn.app.ActiveDocument.Product)
        if root is None:
            return None
        children = _try(lambda: root.Products)
    total = _count(children) if children is not None else 0
    listed: list[dict[str, Any]] = []
    for index in range(1, min(total, max_children) + 1):
        child = _try(lambda i=index: children.Item(i))
        if child is None:
            continue
        nested = _try(lambda c=child: c.Occurrences if conn.is_3dx else c.Products)
        listed.append({
            "name": _name(child),
            "part_number": _text(_try(lambda c=child: c.PartNumber)),
            "children_count": _count(nested) if nested is not None else 0,
        })
    return {
        "root": _name(root),
        "children_count": total,
        "children": listed,
        "children_truncated": total > len(listed),
    }


def drawing_root(conn: Any) -> Any | None:
    """The object holding Sheets: the 3DEXPERIENCE active object or the V5
    drawing document."""
    obj = _try(conn.active_object) if conn.is_3dx else _try(lambda: conn.app.ActiveDocument)
    if obj is not None and _try(lambda: obj.Sheets) is not None:
        return obj
    return None


def drawing_summary(conn: Any, max_views: int = 100) -> dict[str, Any] | None:
    root = drawing_root(conn)
    if root is None:
        return None
    active = _text(_try(lambda: root.Sheets.ActiveSheet.Name))
    sheets: list[dict[str, Any]] = []
    left = max_views
    truncated = False
    for sheet in _try(lambda: list(iter_items(root.Sheets)), []):
        views: list[dict[str, Any]] = []
        view_total = _try(lambda s=sheet: int(s.Views.Count), 0)
        for view in _try(lambda s=sheet: list(iter_items(s.Views)), []):
            if left <= 0:
                truncated = True
                break
            left -= 1
            views.append({
                "name": _name(view),
                "scale": _try(lambda v=view: float(v.Scale)),
                "texts_count": _try(lambda v=view: int(v.Texts.Count)),
                "dimensions_count": _try(lambda v=view: int(v.Dimensions.Count)),
                "tables_count": _try(lambda v=view: int(v.Tables.Count)),
            })
        name = _name(sheet)
        sheets.append({
            "name": name,
            "active": None if active is None else name == active,
            "scale": _try(lambda s=sheet: float(s.Scale)),
            "views_count": view_total,
            "views": views,
        })
    return {
        "name": _name(root),
        "standard": _text(_try(lambda: root.Standard)),
        "sheets": sheets,
        "views_truncated": truncated,
        "note": "Use catia_drawing_read for texts, tables, title block and dimension values.",
    }


# ── Active object ──


def active_object(conn: Any) -> dict[str, Any] | None:
    """Identity of what is in front: name, PLM id, type, owner, maturity,
    dirty. None when nothing is open."""
    kind = active_kind(conn)
    if kind == "none":
        return None
    from catia_mcp import guard

    target = _try(lambda: guard.active_target(conn)) or {}
    dirty, reason = dirty_flag(conn)
    info: dict[str, Any] = {
        "name": target.get("title"),
        "id": target.get("id"),
        "type": kind,
        "owner": target.get("owner"),
        "maturity": target.get("state"),
        "window": _text(_try(lambda: conn.app.ActiveWindow.Caption)),
        "dirty": dirty,
    }
    if dirty is None:
        info["dirty_unknown_reason"] = reason
    if not conn.is_3dx:
        info["path"] = target.get("id")
    return info


# ── Collect ──


def collect(
    conn: Any,
    measurer: Any | None = None,
    *,
    max_features: int = 200,
    max_parameters: int = 50,
    parameter_filter: str | None = None,
    measure: bool = True,
    bounding_box: bool = False,
) -> dict[str, Any]:
    """The full structured state of the active object (read-only)."""
    kind = active_kind(conn)
    state: dict[str, Any] = {
        "platform": conn.platform,
        "platform_label": conn.platform_label,
        "kind": kind,
        "active": active_object(conn),
        "part": None,
        "product": None,
        "drawing": None,
    }
    incomplete: list[str] = []
    if kind in {"part", "product"}:
        part = _try(conn.get_active_part)
        if part is not None:
            try:
                state["part"] = part_state(
                    conn, part, measurer,
                    max_features=max_features, max_parameters=max_parameters,
                    parameter_filter=parameter_filter, measure=measure,
                    bounding_box=bounding_box,
                )
            except Exception as error:  # noqa: BLE001 -- reported in the result
                incomplete.append(f"part: {error}")
        elif kind == "part":
            incomplete.append("part: the Part object could not be resolved")
    if kind == "product" or (kind == "part" and conn.is_3dx):
        state["product"] = product_summary(conn)
    if kind == "drawing":
        state["drawing"] = drawing_summary(conn)
        if state["drawing"] is None:
            incomplete.append("drawing: the sheets could not be read")
    state["incomplete"] = incomplete
    # Total solid volume of the active part, repeated at the top level so a
    # verification can read it without walking the tree.
    state["volume_mm3"] = state["part"]["volume_mm3"] if state["part"] else None
    print_ = fingerprint(conn, measurer, measure=measure)
    state["fingerprint"] = print_["fingerprint"]
    state["fingerprint_complete"] = print_["complete"]
    return state


# ── Fingerprint ──


def _capped(basis: dict[str, Any], used: list[int]) -> bool:
    used[0] += 1
    if used[0] > FINGERPRINT_ELEMENT_CAP:
        basis["complete"] = False
        return False
    return True


def _fp_geoset(geoset: Any, path: str, basis: dict[str, Any], used: list[int], depth: int) -> None:
    here = f"{path}/{_name(geoset)}"
    for shape in _try(lambda: list(iter_items(geoset.HybridShapes)), []):
        if not _capped(basis, used):
            return
        basis["features"].append([here, _name(shape), feature_type(shape)])
    for sketch in _try(lambda: list(iter_items(geoset.HybridSketches)), []):
        _fp_sketch(sketch, here, basis)
    if depth < _GEOSET_DEPTH:
        for child in _try(lambda: list(iter_items(geoset.HybridBodies)), []):
            _fp_geoset(child, here, basis, used, depth + 1)
    elif _try(lambda: int(geoset.HybridBodies.Count), 0):
        # Nested sets below the depth limit are not hashed: say so.
        basis["complete"] = False


def _fp_sketch(sketch: Any, owner: str, basis: dict[str, Any]) -> None:
    basis["sketches"].append([
        owner,
        _name(sketch),
        _try(lambda: int(sketch.GeometricElements.Count)),
        _try(lambda: int(sketch.Constraints.Count)),
    ])


def _fp_part(conn: Any, part: Any, measurer: Any | None, measure: bool, basis: dict[str, Any]) -> None:
    used = [0]
    basis["in_work"] = _text(_try(lambda: part.InWorkObject.Name))
    total_volume = 0.0
    measured = False
    for body in _try(lambda: list(iter_items(part.Bodies)), []):
        name = _name(body)
        shapes = _try(lambda b=body: list(iter_items(b.Shapes)), [])
        for shape in shapes:
            if not _capped(basis, used):
                break
            basis["features"].append([name, _name(shape), feature_type(shape)])
        for sketch in _try(lambda b=body: list(iter_items(b.Sketches)), []):
            _fp_sketch(sketch, name, basis)
        volume = None
        if measure and measurer is not None and shapes:
            volume = _round(measurer.body_volume_mm3(part, body))
            if volume is not None:
                total_volume += volume
                measured = True
        basis["bodies"].append([name, len(shapes), volume])
    for geoset in _try(lambda: list(iter_items(part.HybridBodies)), []):
        _fp_geoset(geoset, "", basis, used, 1)
    basis["volume_mm3"] = _round(total_volume) if measured else None
    collection = _try(lambda: part.Parameters)
    total = _count(collection) if collection is not None else 0
    basis["parameter_count"] = total
    for index in range(1, min(total, FINGERPRINT_PARAMETER_CAP) + 1):
        param = _try(lambda i=index: collection.Item(i))
        if param is None:
            continue
        text = _try(lambda p=param: p.ValueAsString())
        if not isinstance(text, str):
            text = _text(_try(lambda p=param: p.Value))
        basis["parameters"].append([_name(param), text])
    if total > FINGERPRINT_PARAMETER_CAP:
        basis["complete"] = False


def _fp_number(getter: Any) -> float | None:
    value = _try(getter)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(float(value), 4)


def _fp_drawing(root: Any, basis: dict[str, Any]) -> None:
    """Sheets, views and the content of their annotations: view name, scale,
    position and angle; each text's name, content and position; each
    dimension's name, value and value frame; each table's size, position and
    cell text. Counts alone would miss the edits drawings actually get
    (a changed note, a moved text or view, a dimension frame). Bounded by
    FINGERPRINT_DRAWING_CAP annotations; past it `complete` is False."""
    used = 0

    def take() -> bool:
        nonlocal used
        used += 1
        if used > FINGERPRINT_DRAWING_CAP:
            basis["complete"] = False
            return False
        return True

    sheets: list[Any] = []
    for sheet in _try(lambda: list(iter_items(root.Sheets)), []):
        views: list[Any] = []
        for view in _try(lambda s=sheet: list(iter_items(s.Views)), []):
            texts: list[Any] = []
            for text in _try(lambda v=view: list(iter_items(v.Texts)), []):
                if not take():
                    break
                texts.append([
                    _name(text), _text(_try(lambda t=text: t.Text)),
                    _fp_number(lambda t=text: t.x), _fp_number(lambda t=text: t.y),
                ])
            dimensions: list[Any] = []
            for dim in _try(lambda v=view: list(iter_items(v.Dimensions)), []):
                if not take():
                    break
                dimensions.append([
                    _name(dim), _fp_number(lambda d=dim: d.GetValue().Value),
                    _try(lambda d=dim: int(d.ValueFrame)),
                ])
            tables: list[Any] = []
            for table in _try(lambda v=view: list(iter_items(v.Tables)), []):
                if not take():
                    break
                rows = _try(lambda t=table: int(t.NumberOfRows), 0) or 0
                columns = _try(lambda t=table: int(t.NumberOfColumns), 0) or 0
                cells: list[Any] = []
                for index in range(min(rows * columns, _FINGERPRINT_TABLE_CELLS)):
                    row, column = index // columns + 1, index % columns + 1
                    cells.append(_text(_try(lambda t=table, r=row, c=column: t.GetCellString(r, c))))
                if rows * columns > _FINGERPRINT_TABLE_CELLS:
                    basis["complete"] = False
                tables.append([
                    _name(table), rows, columns,
                    _fp_number(lambda t=table: t.x), _fp_number(lambda t=table: t.y), cells,
                ])
            views.append([
                _name(view), _fp_number(lambda v=view: v.Scale),
                _fp_number(lambda v=view: v.xAxisData), _fp_number(lambda v=view: v.yAxisData),
                _fp_number(lambda v=view: v.x), _fp_number(lambda v=view: v.y),
                _fp_number(lambda v=view: v.Angle),
                _try(lambda v=view: int(v.Texts.Count)),
                _try(lambda v=view: int(v.Dimensions.Count)),
                _try(lambda v=view: int(v.Tables.Count)),
                texts, dimensions, tables,
            ])
        sheets.append([_name(sheet), _fp_number(lambda s=sheet: s.Scale), views])
    basis["drawing"] = sheets


def fingerprint(conn: Any, measurer: Any | None = None, *, measure: bool = True) -> dict[str, Any]:
    """Hash of the active object's observable state, for change detection.

    Returns {fingerprint, kind, complete, features, feature_count,
    volume_mm3, blind_to}. `features` lists 'owner/name' of every hashed
    feature so two fingerprints can be diffed with `diff_features`.
    `complete` is False when a cap was hit (very large models): an
    unchanged fingerprint is then weaker evidence. `blind_to` names what
    the fingerprint of this kind never covers: an unchanged fingerprint
    does not prove those unchanged. Never raises.
    """
    kind = _try(lambda: active_kind(conn), "none")
    basis: dict[str, Any] = {
        "kind": kind,
        "active": None,
        "in_work": None,
        "bodies": [],
        "features": [],
        "sketches": [],
        "parameters": [],
        "parameter_count": 0,
        "volume_mm3": None,
        "product": None,
        "drawing": None,
        "complete": True,
    }
    if kind != "none":
        if conn.is_3dx:
            basis["active"] = [
                _text(_try(lambda: conn.active_object().Name)),
                _text(_try(lambda: conn.app.ActiveWindow.Caption)),
            ]
        else:
            basis["active"] = [_text(_try(lambda: conn.app.ActiveDocument.Name))]
    if kind in {"part", "product"}:
        part = _try(conn.get_active_part)
        if part is not None:
            try:
                _fp_part(conn, part, measurer, measure, basis)
            except Exception:  # noqa: BLE001 -- a fingerprint never raises
                basis["complete"] = False
    if kind == "product":
        summary = _try(lambda: product_summary(conn, 500))
        if summary is not None:
            basis["product"] = [
                summary["root"], summary["children_count"],
                [[c["name"], c["children_count"]] for c in summary["children"]],
            ]
    if kind == "drawing":
        root = _try(lambda: drawing_root(conn))
        if root is not None:
            try:
                _fp_drawing(root, basis)
            except Exception:  # noqa: BLE001 -- a fingerprint never raises
                basis["complete"] = False
        else:
            basis["complete"] = False
    digest = hashlib.sha256(
        json.dumps(basis, sort_keys=True, default=str, ensure_ascii=True).encode("utf-8")
    ).hexdigest()[:20]
    return {
        "fingerprint": digest,
        "kind": kind,
        "complete": bool(basis["complete"]),
        "features": [f"{owner}/{name}" for owner, name, _ in basis["features"]],
        "feature_count": len(basis["features"]),
        "volume_mm3": basis["volume_mm3"],
        "blind_to": blind_spots(kind),
    }


def diff_features(before: dict[str, Any], after: dict[str, Any]) -> dict[str, list[str]]:
    """Features present in only one of two fingerprints."""
    old, new = set(before.get("features") or []), set(after.get("features") or [])
    return {"added": sorted(new - old), "removed": sorted(old - new)}


def changed(before: dict[str, Any], after: dict[str, Any]) -> bool:
    return before.get("fingerprint") != after.get("fingerprint")
