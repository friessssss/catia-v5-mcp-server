"""Shared element and topology resolution for Part tools (V5 and 3DEXPERIENCE).

Named elements: origin plane aliases, hybrid shapes and sketches in every
geometrical set (nested included), then sketches in solid bodies.

Topology: indexed Face.N / Edge.N / Vertex.N over the final shape of a body,
matching catia_list_faces / catia_list_edges. References come from the
selection's Reference property because CreateReferenceFromObject rejects
HSO-resolved topology cells (field-verified E_INVALIDARG on V5R20). Every
enumeration goes through search_final_topology so indices agree across tools;
the search root differs per platform (see there).
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from catia_mcp.automation import iter_items
from catia_mcp.connection import CATIAConnection
from catia_mcp.errors import InvalidArgument, ObjectNotFound

# Origin plane aliases
PLANE_MAP = {
    "xy": "PlaneXY",
    "yz": "PlaneYZ",
    "zx": "PlaneZX",
    "xz": "PlaneZX",  # alias
}

_TOPOLOGY = re.compile(r"^(Face|Edge|Vertex)\.(\d+)$")


def iter_geosets(hybrid_bodies: Any):
    """Yield all geometrical sets, including nested ones."""
    for i in range(1, hybrid_bodies.Count + 1):
        hb = hybrid_bodies.Item(i)
        yield hb
        try:
            yield from iter_geosets(hb.HybridBodies)
        except Exception:
            pass


def find_element(part: Any, name: str) -> Any:
    """Find a wireframe/surface element or sketch by its tree name."""
    key = name.lower()
    if key in PLANE_MAP:
        return getattr(part.OriginElements, PLANE_MAP[key])

    for hb in iter_geosets(part.HybridBodies):
        for collection in ("HybridShapes", "HybridSketches"):
            try:
                return getattr(hb, collection).Item(name)
            except Exception:
                pass

    bodies = part.Bodies
    for i in range(1, bodies.Count + 1):
        try:
            return bodies.Item(i).Sketches.Item(name)
        except Exception:
            pass

    raise ObjectNotFound(
        f"Element '{name}' not found in geometrical sets or body sketches. "
        "Use catia_gsd_list_elements to see available element names."
    )


def topology_match(name: str) -> tuple[str, int] | None:
    match = _TOPOLOGY.match(name or "")
    if not match:
        return None
    return match.group(1), int(match.group(2))


def topology_index(name: str, kind: str) -> int:
    match = topology_match(name)
    if not match or match[0] != kind:
        raise InvalidArgument(
            f"Expected an indexed name like '{kind}.1' (from "
            f"catia_list_faces / catia_list_edges), got '{name}'."
        )
    return match[1]


# A user selection larger than this is not restored after a topology search
# (one COM round trip per item each way).
SELECTION_RESTORE_LIMIT = 200


@contextmanager
def preserved_selection(sel: Any):
    """Give the caller the selection to search with, then put back what the
    user had selected.

    Topology enumeration runs ``Selection.Search``, which replaces the
    selection; every list/resolve call used to wipe what the user had picked
    in CATIA. The selected objects (``SelectedElement.Value``) are captured
    before and re-added after. UNVALIDATED LIVE: re-adding previously
    selected sub-elements (faces, edges) through ``Selection.Add``; anything
    CATIA refuses is skipped, and a selection of more than
    SELECTION_RESTORE_LIMIT items is cleared, not restored."""
    saved: list[Any] = []
    try:
        count = int(sel.Count)
        if 0 < count <= SELECTION_RESTORE_LIMIT:
            for i in range(1, count + 1):
                item = sel.Item(i)
                try:
                    value = getattr(item, "Value", item)
                except Exception:
                    continue
                if value is not None:
                    saved.append(value)
    except Exception:
        saved = []
    try:
        yield sel
    finally:
        try:
            sel.Clear()
        except Exception:
            pass
        for value in saved:
            try:
                sel.Add(value)
            except Exception:
                pass


def _search(sel: Any, root: Any, selection_type: str, *, probe: bool = False) -> int:
    """Select `root` and replace the selection with its `selection_type`
    cells. With `probe` (a selection type the release may not know, such as
    CGMEdge), a raising search counts as no hits; otherwise the COM error
    propagates as it always did (V5 and the generic types are unchanged)."""
    sel.Clear()
    sel.Add(root)
    try:
        sel.Search(f"Topology.{selection_type},sel")
    except Exception:
        if not probe:
            raise
        sel.Clear()
        return 0
    return sel.Count


@dataclass(frozen=True)
class SearchInfo:
    """How a body's cells were enumerated.

    coverage:
      final_solid        every cell of the body's final solid
      final_shape        CATIA V5: cells found from the last shape (the
                         cumulative solid; field-validated on V5R20)
      last_feature_only  3DEXPERIENCE edges of the last feature only
      body_generic       3DEXPERIENCE generic Edge search on the body, which
                         also returns sketch wire edges on R428
    """

    count: int
    root: str
    selection_type: str
    coverage: str
    note: str | None = None


_NOTE_BODY_CGM = (
    "Edges come from a CGMEdge search on the body, which is not yet validated "
    "live for a body with several features."
)
_NOTE_LAST_ONLY = (
    "Only the edges of the last feature are listed: the body-level CGMEdge search "
    "found none on this release."
)
_NOTE_GENERIC = (
    "Edges come from the generic Edge search on the body, which on R428 also "
    "returns sketch wire edges; fillets and chamfers on those fail."
)


def search_cells(
    sel: Any, body: Any, kind: str, last_shape: Any | None = None, *, is_3dx: bool
) -> SearchInfo:
    """Fill `sel` with the Face / Edge / Vertex cells of a body's final shape
    and say how they were found. The caller clears `sel`.

    CATIA V5: the search starts from the body's last shape (field-validated
    on V5R20) and runs on the body only when that finds nothing.

    3DEXPERIENCE faces and vertices: the search runs on the body, never on
    the last shape. Live on R428 SP6, a last-shape search returns only the
    cells that feature created (2 faces when the last feature is a Hole) or
    none at all (a boolean, Add.1), while the body search returns the final
    solid (14 faces for a block with 4 holes, 15 on the smoke block after a
    boolean). Falling back to the last shape would index a partial cell
    set, so there is no fallback. Confirmed again live on R428 SP6
    (2026-11-10): 6 faces after the pad, 14 after a pocket patterned four
    times and a boolean whose feature ('Add.1') was the last shape.

    3DEXPERIENCE edges: the generic ``Topology.Edge`` search on the body
    returned 16 edges for a 12-edge box on R428 SP6 (the extra hits are
    presumably the profile sketch's wire edges), and fillets built on them
    failed. Field-proven on R428 SP6 (2026-11-02 field report): selecting
    the Pad (the last shape) and searching ``Topology.CGMEdge,sel`` returns
    exactly the 12 solid edges, and those references fillet.

    - Body with ONE feature: ``CGMEdge`` on that feature (field-proven),
      then ``CGMEdge`` on the body, then ``Edge`` on the body.
    - Body with SEVERAL features: ``CGMEdge`` on the body first, so the
      edges of earlier features stay reachable after a hole or pocket (the
      last-shape search covers the last feature only, as it does for
      faces). UNVALIDATED LIVE. Then ``CGMEdge`` on the last shape (partial:
      coverage ``last_feature_only``), then ``Edge`` on the body.
    """
    if is_3dx and kind == "Edge":
        shape_count = int(body.Shapes.Count)
        if last_shape is None:
            last_shape = body.Shapes.Item(shape_count)
        if shape_count <= 1:
            attempts: tuple[tuple[Any, str, str, str, str | None], ...] = (
                (last_shape, "last_shape", "CGMEdge", "final_solid", None),
                (body, "body", "CGMEdge", "final_solid", _NOTE_BODY_CGM),
                (body, "body", "Edge", "body_generic", _NOTE_GENERIC),
            )
        else:
            attempts = (
                (body, "body", "CGMEdge", "final_solid", _NOTE_BODY_CGM),
                (last_shape, "last_shape", "CGMEdge", "last_feature_only", _NOTE_LAST_ONLY),
                (body, "body", "Edge", "body_generic", _NOTE_GENERIC),
            )
    elif is_3dx:
        attempts = ((body, "body", kind, "final_solid", None),)
    else:
        if last_shape is None:
            last_shape = body.Shapes.Item(body.Shapes.Count)
        attempts = (
            (last_shape, "last_shape", kind, "final_shape", None),
            (body, "body", kind, "final_solid", None),
        )
    used = attempts[-1]
    for attempt in attempts:
        root, _, selection_type = attempt[:3]
        used = attempt
        if _search(sel, root, selection_type, probe=selection_type == "CGMEdge"):
            break
    return SearchInfo(int(sel.Count), used[1], used[2], used[3], used[4])


def search_final_topology(
    sel: Any, body: Any, kind: str, last_shape: Any | None = None, *, is_3dx: bool
) -> int:
    """Fill `sel` with the cells of a body's final shape and return how many
    there are (see search_cells for the per-platform search order). The
    caller clears `sel`."""
    return search_cells(sel, body, kind, last_shape, is_3dx=is_3dx).count


def topology_references(conn: CATIAConnection, kind: str, body: Any | None = None) -> list[Any]:
    """Every Face / Edge / Vertex Reference of a body's final shape (default:
    the active body), in the order catia_list_faces / catia_list_edges and
    topology_reference index them. The user's selection is restored."""
    body = body if body is not None else conn.get_active_part_body()
    if body.Shapes.Count == 0:
        raise ObjectNotFound("The active body has no solid shape yet.")
    with preserved_selection(conn.hso) as sel:
        count = search_final_topology(sel, body, kind, is_3dx=conn.is_3dx)
        return [sel.Item(i).Reference for i in range(1, count + 1)]


def last_feature_edge_references(conn: CATIAConnection, body: Any | None = None) -> list[Any]:
    """Edge References of a body's LAST feature, for "fillet / chamfer every
    edge of the last feature".

    3DEXPERIENCE: ``CGMEdge`` on the last shape (field-proven on R428 SP6 for
    a Pad); when that finds nothing, the body enumeration of
    topology_references. CATIA V5: the last-shape enumeration, which is what
    topology_references already returns there."""
    body = body if body is not None else conn.get_active_part_body()
    if body.Shapes.Count == 0:
        raise ObjectNotFound("The active body has no solid shape yet.")
    if conn.is_3dx:
        last_shape = body.Shapes.Item(body.Shapes.Count)
        with preserved_selection(conn.hso) as sel:
            count = _search(sel, last_shape, "CGMEdge", probe=True)
            if count:
                return [sel.Item(i).Reference for i in range(1, count + 1)]
    return topology_references(conn, "Edge", body)


def topology_reference(conn: CATIAConnection, kind: str, index: int, body: Any | None = None) -> Any:
    """Resolve Face.N / Edge.N / Vertex.N on a body's final shape (default:
    the active body) to a Reference.

    An index that catia_list_faces / catia_list_edges listed in this session
    is checked like its token: when the solid changed since the listing, the
    index is refused with STALE_TOPOLOGY_TOKEN instead of silently naming
    whatever cell sits at that position now (catia_mcp.topology.resolve does
    the check; confirmed live on R428 SP6, 2026-11-10, for an 'Edge.1'
    listed two generations before a fillet asked for it). An index that was never listed has nothing to be checked
    against and is resolved by position, as before; callers that want the
    warning saying so call catia_mcp.topology.resolve themselves."""
    from catia_mcp import topology  # late: topology imports this module

    target = body if body is not None else conn.get_active_part_body()
    if target.Shapes.Count == 0:
        raise ObjectNotFound("The active body has no solid shape yet.")
    part = conn.get_active_part()
    return topology.resolve(conn, part, f"{kind}.{index}", kind, body=body).ref


def element_or_face_reference(conn: CATIAConnection, part: Any, name: str) -> Any:
    """Reference to a named element (plane, curve, sketch), to Face.N, or to
    a topology token from catia_list_faces / catia_list_edges.

    Tokens and indexed names go through catia_mcp.topology.resolve, so a
    reference listed before the shape changed is refused with
    STALE_TOPOLOGY_TOKEN instead of silently naming another cell."""
    from catia_mcp import topology  # late: topology imports this module

    if topology.is_token(name) or topology_match(name):
        return topology.resolve(conn, part, name).ref
    return part.CreateReferenceFromObject(find_element(part, name))


def body_by_name(part: Any, body_name: str) -> Any:
    bodies = part.Bodies
    try:
        return bodies.Item(body_name)
    except Exception:
        names = ", ".join(str(b.Name) for b in iter_items(bodies))
        raise ObjectNotFound(f"No body named '{body_name}'. Top-level bodies: {names or 'none'}.")
