"""Generation-scoped topology tokens with geometric descriptors.

CATIA's automation API has no durable face/edge identity: cells are reached
by running a selection search on a body and taking the Nth hit. An index
listed before a feature was added names a different cell afterwards. This
module is the server-side abstraction over that:

- ``list_cells`` enumerates a body's faces / edges / vertices and returns,
  per cell, an opaque token plus what an agent needs to choose one without
  guessing: type, area or length, centroid, normal / axis / direction,
  radius, optional bounding box and the owning feature when CATIA's
  reference name reveals it.
- Tokens are scoped to (part, body, topology generation). Every
  shape-changing tool calls ``bump_generation``; a token from an older
  generation is refused with STALE_TOPOLOGY_TOKEN before anything is
  created. It is never silently mapped to the same index.
- ``resolve(..., rebind="by_descriptor")`` re-finds a stale cell by its
  recorded geometry, only on request and only when exactly one current
  cell matches within tolerance.
- Legacy ``Face.N`` / ``Edge.N`` strings keep working. When the server
  listed that body they are checked like the token of that listing;
  otherwise they resolve by index with a warning.

Changes made outside the tools that bump the generation (the user editing
in CATIA, catia_run_python, other tool modules) are caught by a cheap
fingerprint taken at listing time: the body's feature count and the cell
count.

Confirmed live on R428 SP6 (2026-11-10), on a 100 x 60 x 40 mm block with a
4 mm pocket patterned four times: tokens, face descriptors (type, area_mm2,
centroid_mm, outward normal; cylinders with axis_direction and radius),
edge type and direction, feature attribution from the generic name
('Pad.1', 'Pocket.1', 'CircPattern.1_ResultOUT'), and the stale rejection
of an 'Edge.1' listed two generations earlier, before anything was created.
What that run also showed, and this module now models:

- The 3DEXPERIENCE scalar lengths (curve GetLength, cylinder GetRadius) are
  already mm, unlike the area (m2). Release 0.4.0 converted them from
  metres and listed 60 mm edges as 60000 and 4 mm radii as 4000. The
  platform default is now mm, and it is no longer trusted blindly: the unit
  is cross-checked against vertex coordinates (see CellDescriber
  .calibrate_from_body), a contradiction is corrected with a warning, and a
  listing whose unit could not be checked says so.
- The R428 curve measurable exposes no GetPointsOnCurve / GetCOG: edges
  there carry no start_mm / end_mm / centroid_mm, so the unit cannot be
  confirmed on the edge alone (the reason the wrong factor went unnoticed).
- The first catia_list_faces of the session took 8 s for 6 faces; later
  listings cost about 0.1 s per cell. list_cells therefore reports where
  the time went (diagnostics kind 'topology_timing') and does less per
  cell by default.

Still not run live: CATIA V5 descriptors (member names from the V5
automation reference), cones, spheres, circular edges on 3DEXPERIENCE,
per-cell bounding boxes, rebind='by_descriptor'. Whatever cannot be read is
left out of the descriptor: a descriptor is never invented.
"""

from __future__ import annotations

import math
import re
import secrets
import time
from bisect import bisect_left
from dataclasses import dataclass, field
from typing import Any

from catia_mcp.automation import call_fill_array, call_out_values, name_exists, safe_get
from catia_mcp.errors import InvalidArgument, ObjectNotFound, StaleTopologyToken
from catia_mcp.references import (
    SearchInfo,
    preserved_selection,
    search_cells,
    topology_match,
)

KINDS = ("Face", "Edge", "Vertex")
REBIND_MODES = ("none", "by_descriptor")

# Cells measured per listing; the rest still get a token, without geometry.
MAX_DESCRIBED = 400
# Vertices measured per face for an optional face bounding box.
FACE_BOX_VERTEX_CAP = 32
# Edges looked at, at most, to find one straight edge that confirms the raw
# length unit before a face listing reports radii.
CALIBRATION_EDGE_PROBES = 24
# Body vertices measured, at most, to cross-check the raw length unit.
CALIBRATION_VERTEX_CAP = 200
# The two units a raw scalar length can be in, as factors to mm.
LENGTH_SCALES = (1.0, 1000.0)
# Relative agreement asked of a raw length and a distance between vertices.
_UNIT_TOLERANCE = 1e-5
DETAIL_LEVELS = ("basic", "full")
# Descriptor bookkeeping key (never stored or returned): the raw scalar
# readings and the unit scale they were converted with.
_RAW = "_raw"
# Rebind tolerances.
REBIND_TOLERANCE_MM = 1e-3
REBIND_TOLERANCE_DEG = 0.1
_MAX_TOKENS = 20000

_TOKEN = re.compile(r"^(face|edge|vertex):[0-9a-f]{12}$")
_BREP_FEATURE = re.compile(r"Brp:\(([^;:()]+)")

# CatMeasurableName (V5 automation reference).
_V5_GEOMETRY = {
    3: "surface",
    4: "cylinder",
    5: "sphere",
    6: "cone",
    7: "plane",
    8: "curve",
    9: "circle",
    10: "line",
    11: "point",
}

_AXES = {
    "x": (1.0, 0.0, 0.0),
    "y": (0.0, 1.0, 0.0),
    "z": (0.0, 0.0, 1.0),
}


# ── vectors ──


def _sub(a: list[float], b: list[float]) -> list[float]:
    return [a[i] - b[i] for i in range(3)]


def _dot(a: list[float], b: list[float]) -> float:
    return sum(a[i] * b[i] for i in range(3))


def _cross(a: list[float], b: list[float]) -> list[float]:
    return [
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    ]


def _norm(a: list[float]) -> float:
    return math.sqrt(_dot(a, a))


def _unit(a: list[float]) -> list[float] | None:
    length = _norm(a)
    if not math.isfinite(length) or length < 1e-12:
        return None
    return [v / length for v in a]


def _angle_deg(a: list[float], b: list[float], *, signed: bool) -> float | None:
    ua, ub = _unit(a), _unit(b)
    if ua is None or ub is None:
        return None
    cos = max(-1.0, min(1.0, _dot(ua, ub)))
    if not signed:
        cos = abs(cos)
    return math.degrees(math.acos(cos))


def _round(values: list[float], digits: int = 6) -> list[float]:
    return [round(float(v), digits) + 0.0 for v in values]


def parse_direction(value: Any) -> tuple[list[float], bool]:
    """A direction argument: [x, y, z], or 'x' / '+z' / '-y'. Returns the unit
    vector and whether the caller gave a sense: a vector or a signed axis
    does, a bare axis name ('z') means either way."""
    if isinstance(value, str):
        text = value.strip().lower()
        sign = 1.0
        signed = False
        if text[:1] in "+-" and len(text) == 2:
            sign = -1.0 if text[0] == "-" else 1.0
            signed = True
            text = text[1:]
        if text not in _AXES:
            raise InvalidArgument(
                "direction must be [x, y, z] or one of 'x', 'y', 'z', '+x', '-x', "
                "'+y', '-y', '+z', '-z'."
            )
        return [sign * c for c in _AXES[text]], signed
    if isinstance(value, (list, tuple)) and len(value) == 3:
        try:
            vector = [float(c) for c in value]
        except (TypeError, ValueError):
            raise InvalidArgument("direction components must be numbers.") from None
        unit = _unit(vector)
        if unit is None:
            raise InvalidArgument("direction must not be the zero vector.")
        return unit, True
    raise InvalidArgument("direction must be [x, y, z] or an axis name such as '+z'.")


# ── registry ──


@dataclass
class CellRecord:
    token: str
    kind: str
    part_key: str
    body: str
    generation: int
    index: int
    count: int
    fingerprint: tuple[Any, ...]
    descriptor: dict[str, Any] = field(default_factory=dict)
    brep: str | None = None

    @property
    def name(self) -> str:
        return f"{self.kind}.{self.index}"


@dataclass
class Listing:
    generation: int
    fingerprint: tuple[Any, ...]
    count: int
    tokens: list[str]
    geometry: bool
    bbox: bool
    info: SearchInfo
    normals: str
    # Whether the owning feature was read from the generic names.
    features: bool = True
    # The raw-length scale the listing's length_mm / radius_mm were converted
    # with while the unit was NOT confirmed (CATIA V5); None when the unit
    # was confirmed or the listing holds no such value.
    unverified_scale: float | None = None


class TopologyRegistry:
    """Tokens and listings of one CATIA connection generation."""

    def __init__(self, connection_generation: int) -> None:
        self.connection_generation = connection_generation
        self._generations: dict[str, int] = {}
        self._tokens: dict[str, CellRecord] = {}
        self._listings: dict[tuple[str, str, str], Listing] = {}

    def generation(self, part_key: str) -> int:
        return self._generations.get(part_key, 1)

    def bump(self, part_key: str) -> int:
        value = self.generation(part_key) + 1
        self._generations[part_key] = value
        return value

    def record(self, token: str) -> CellRecord | None:
        return self._tokens.get(token)

    def listing(self, part_key: str, body: str, kind: str) -> Listing | None:
        return self._listings.get((part_key, body, kind))

    def listed_bodies(self, part_key: str, kind: str, generation: int) -> list[str]:
        return [
            body
            for (key, body, listed_kind), listing in self._listings.items()
            if key == part_key and listed_kind == kind and listing.generation == generation
        ]

    def store(self, part_key: str, body: str, kind: str, listing: Listing, records: list[CellRecord]) -> None:
        # Tokens of an earlier listing stay in the table: within a generation
        # they still name their cells, and across generations they are what
        # rebind='by_descriptor' starts from.
        self._listings[(part_key, body, kind)] = listing
        for record in records:
            self._tokens[record.token] = record
        if len(self._tokens) > _MAX_TOKENS:
            self._prune()

    def forget(self, part_key: str, body: str, kind: str) -> None:
        self._listings.pop((part_key, body, kind), None)

    def _prune(self) -> None:
        live = {token for listing in self._listings.values() for token in listing.tokens}
        for token in [t for t in self._tokens if t not in live]:
            del self._tokens[token]
            if len(self._tokens) <= _MAX_TOKENS // 2:
                break


def registry(conn: Any) -> TopologyRegistry:
    """The connection's token registry. A reconnect (new connection
    generation) starts an empty one, so tokens from a previous CATIA session
    are unknown and refused."""
    current = int(getattr(conn, "generation", 0) or 0)
    found = getattr(conn, "_topology_registry", None)
    if not isinstance(found, TopologyRegistry) or found.connection_generation != current:
        found = TopologyRegistry(current)
        try:
            conn._topology_registry = found
        except Exception:  # noqa: BLE001 - a read-only connection double
            pass
    return found


def reset(conn: Any) -> None:
    """Forget every token and listing (CATIA reconnect, document switch)."""
    try:
        conn._topology_registry = None
    except Exception:  # noqa: BLE001
        pass


def part_key(conn: Any, part: Any) -> str:
    keyer = getattr(conn, "part_key", None)
    if keyer is None:
        from catia_mcp.connection import CATIAConnection

        keyer = CATIAConnection.part_key
    return str(keyer(part))


def current_generation(conn: Any, part: Any | None = None) -> int:
    part = part if part is not None else conn.get_active_part()
    return registry(conn).generation(part_key(conn, part))


def bump_generation(conn: Any, part: Any | None = None) -> int:
    """Invalidate every topology token of a part. Call after anything that
    may have changed a solid's shape (feature created, edited, deleted,
    deactivated, reordered; parameter or sketch edit followed by an update)."""
    part = part if part is not None else conn.get_active_part()
    return registry(conn).bump(part_key(conn, part))


def is_token(value: Any) -> bool:
    return isinstance(value, str) and bool(_TOKEN.match(value))


def body_fingerprint(body: Any) -> tuple[Any, ...]:
    """What is compared with the listing to notice a change made outside
    the tools that bump the generation: the body's feature count (with the
    cell count, checked separately). Feature names are left out on purpose:
    renaming a feature does not change the solid."""
    try:
        return (int(body.Shapes.Count),)
    except Exception:
        return (None,)


def _body_name(body: Any) -> str:
    return str(safe_get(body, "Name", "?"))


# ── descriptors ──


def _brep_name(ref: Any) -> str | None:
    for member in ("DisplayName", "Name"):
        value = safe_get(ref, member)
        if isinstance(value, str) and value:
            return value
    return None


def owning_features(brep: str | None) -> list[str]:
    """Feature names found in a CATIA generic (BRep) reference name, e.g.
    'Selection_RSur:(Face:(Brp:(Pad.1;0:(Brp:(Sketch.1;1)));None:();...)' ->
    ['Pad.1', 'Sketch.1']. The first one is the feature that produced the
    cell. Empty when the name has no such structure."""
    if not brep:
        return []
    names: list[str] = []
    for name in _BREP_FEATURE.findall(brep):
        name = name.strip()
        if name and name not in names:
            names.append(name)
    return names


class CellDescriber:
    """Reads geometric descriptors of topology References through the
    platform's measurables. Every read is optional: a member the release
    does not expose just leaves its field out."""

    def __init__(self, measurer: Any) -> None:
        self.measurer = measurer
        self.conn = measurer.conn
        # Raw length unit of scalar measures (Length, Radius). The platform
        # default is a starting point only: mm on 3DEXPERIENCE (confirmed
        # live on R428 SP6, 2026-11-10: GetLength 60 for a 60 mm edge,
        # GetRadius 4 for a 4 mm cylinder), metres on CATIA V5 (like the
        # field-confirmed Area and Volume; unverified for lengths). It is
        # confirmed or corrected against coordinates, which are mm on both
        # platforms: a straight edge's end points when the measurable gives
        # them, else the body's vertices (calibrate_from_body).
        default = getattr(measurer, "raw_length_to_mm", None)
        if default not in LENGTH_SCALES:
            default = 1.0 if self.conn.is_3dx else 1000.0
        self.default_length_scale = float(default)
        self._length_scale = self.default_length_scale
        self._length_calibrated = False
        # How the unit was confirmed, for the diagnostics.
        self.length_unit_basis = "platform default, not cross-checked"
        # 3DEXPERIENCE: CATMeasurableType code that worked per extra kind,
        # and how many full probes found none (see _typed).
        self._codes: dict[str, int] = {}
        self._misses: dict[str, int] = {}

    @property
    def length_unit_verified(self) -> bool:
        return self._length_calibrated

    @property
    def length_scale(self) -> float:
        """Factor from a raw Length / Radius reading to mm, as known now."""
        return self._length_scale

    @property
    def length_unit_corrected(self) -> bool:
        """The cross-check contradicted the platform default."""
        return self._length_calibrated and self._length_scale != self.default_length_scale

    def _confirm(self, scale: float, basis: str) -> None:
        self._length_scale = scale
        self._length_calibrated = True
        self.length_unit_basis = basis

    def unit_report(self) -> dict[str, Any]:
        return {
            "raw_unit": "mm" if self._length_scale == 1.0 else "m",
            "raw_to_mm": self._length_scale,
            "verified": self._length_calibrated,
            "basis": self.length_unit_basis,
            "platform_default_raw_to_mm": self.default_length_scale,
        }

    def _note_raw(self, d: dict[str, Any], field: str, value: float, scale: float) -> None:
        raw = d.setdefault(_RAW, {"scale": scale})
        raw[field] = value

    def finalize(self, d: dict[str, Any]) -> dict[str, Any]:
        """Drop the bookkeeping of a descriptor from _describe and, when
        the length unit was calibrated AFTER the descriptor was read,
        convert its length_mm / radius_mm again with the unit known now.
        The unit is confirmed on the first straight edge met, so cells
        described before it would otherwise keep the default factor."""
        raw = d.pop(_RAW, None)
        if raw and raw.get("scale") != self._length_scale:
            for field_name in ("length", "radius"):
                value = raw.get(field_name)
                if value is not None:
                    d[f"{field_name}_mm"] = round(value * self._length_scale, 6)
        return d

    def calibrate_on_edge_v5(self, ref: Any) -> bool:
        """Confirm the raw length unit on one CATIA V5 edge Reference when
        it is a straight edge; True once the unit is confirmed."""
        if self._length_calibrated:
            return True
        try:
            m = self.measurer.v5_measurable(ref)
        except Exception:
            return False
        try:
            geometry = _V5_GEOMETRY.get(int(m.GeometryName))
        except Exception:
            geometry = None
        if geometry not in (None, "line"):
            return False
        read = self._array(m, "GetDirection", 3)
        if not read or _unit(read) is None:
            return False
        points = self._array(m, "GetPointsOnCurve", 9)
        if not points:
            return False
        self._calibrate(self._scalar(m, ("Length",)), points[0:3], points[6:9])
        return self._length_calibrated

    def calibrate_from_body_edges_v5(self, body: Any) -> bool:
        """Confirm the raw length unit on a straight edge of `body` (CATIA
        V5), for a face listing: faces carry radii but nothing to check
        their unit against. At most CALIBRATION_EDGE_PROBES edges are
        looked at; the result is kept for the describer's lifetime."""
        if self._length_calibrated:
            return True
        return any(self.calibrate_on_edge_v5(ref) for ref in self._edge_refs(body))

    def _edge_refs(self, body: Any) -> list[Any]:
        refs: list[Any] = []
        try:
            with preserved_selection(self.conn.hso) as sel:
                info = search_cells(sel, body, "Edge", is_3dx=self.conn.is_3dx)
                for i in range(1, min(info.count, CALIBRATION_EDGE_PROBES) + 1):
                    refs.append(sel.Item(i).Reference)
        except Exception:
            return []
        return refs

    def _vertex_points(self, body: Any) -> list[list[float]]:
        """Coordinates (mm) of up to CALIBRATION_VERTEX_CAP body vertices."""
        refs: list[Any] = []
        try:
            with preserved_selection(self.conn.hso) as sel:
                info = search_cells(sel, body, "Vertex", is_3dx=self.conn.is_3dx)
                for i in range(1, min(info.count, CALIBRATION_VERTEX_CAP) + 1):
                    refs.append(sel.Item(i).Reference)
        except Exception:
            return []
        points: list[list[float]] = []
        for ref in refs:
            try:
                point = [float(v) for v in self.measurer.point_mm(ref)]
            except Exception:
                continue
            if len(point) == 3 and all(math.isfinite(v) for v in point):
                points.append(point)
        return points

    def calibrate_from_body(self, body: Any, kind: str, descriptors: list[dict[str, Any]]) -> bool:
        """Cross-check the raw length unit against the body's vertices and
        keep the result for the describer's lifetime. True once confirmed.

        Vertex coordinates are mm on both platforms (field-confirmed), and a
        raw length is in mm or in metres. Evidence, each exact:

        - a straight edge joins two vertices, so its length times the right
          factor equals the distance between two of the body's vertices;
        - a circular edge's vertex lies one radius from its centre;
        - a vertex on a cylindrical face lies one radius from its axis
          (when the measurable gives a point on the axis).

        Each raw value votes for every factor it matches; a wrong factor
        only matches when two vertex distances happen to be in ratio 1000.
        One factor with votes and the other with none decides; so does a
        three-to-one majority. An edge listing uses the lengths it just
        read; a face listing reads up to CALIBRATION_EDGE_PROBES edges and
        stops at the first that decides. Costs one vertex search plus one
        point measure per vertex, once per CATIA session.

        This is the check release 0.4.0 lacked on 3DEXPERIENCE: there the
        curve measurable gives no end points (live on R428 SP6), nothing
        challenged the metres default, and every length was 1000 times too
        large."""
        if self._length_calibrated:
            return True
        if kind == "Face" and not self.conn.is_3dx and self.calibrate_from_body_edges_v5(body):
            return True
        points = self._vertex_points(body)
        if not points:
            return False
        pairs = sorted(
            _norm(_sub(a, b)) for i, a in enumerate(points) for b in points[i + 1:]
        )
        votes = dict.fromkeys(LENGTH_SCALES, 0)

        def near(values: list[float], target: float) -> bool:
            if target <= 1e-9:
                return False
            tolerance = max(1e-6, _UNIT_TOLERANCE * target)
            at = bisect_left(values, target - tolerance)
            return at < len(values) and values[at] <= target + tolerance

        def vote_line(raw: float | None) -> None:
            if raw is None or raw <= 0:
                return
            for scale in LENGTH_SCALES:
                if near(pairs, raw * scale):
                    votes[scale] += 1

        def vote_radial(d: dict[str, Any]) -> None:
            raw = (d.get(_RAW) or {}).get("radius")
            if raw is None or raw <= 0:
                return
            if d.get("center_mm"):
                distances = sorted(_norm(_sub(p, d["center_mm"])) for p in points)
            elif d.get("axis_origin_mm") and d.get("axis_direction"):
                origin, axis = d["axis_origin_mm"], d["axis_direction"]
                distances = sorted(_norm(_cross(_sub(p, origin), axis)) for p in points)
            else:
                return
            for scale in LENGTH_SCALES:
                if near(distances, raw * scale):
                    votes[scale] += 1

        def decided() -> float | None:
            low, high = votes[LENGTH_SCALES[0]], votes[LENGTH_SCALES[1]]
            if low and (not high or low >= 3 * high):
                return LENGTH_SCALES[0]
            if high and (not low or high >= 3 * low):
                return LENGTH_SCALES[1]
            return None

        seen: set[float] = set()
        for d in descriptors:
            raw = d.get(_RAW) or {}
            if d.get("type") == "line" and raw.get("length") not in seen and len(seen) < 64:
                seen.add(raw.get("length"))
                vote_line(raw.get("length"))
            if "radius" in raw:
                vote_radial(d)
        scale = decided()
        if scale is None and kind == "Face":
            for ref in self._edge_refs(body):
                d = self._describe("Edge", ref)
                if self._length_calibrated:  # the edge gave its own end points
                    return True
                if d.get("type") == "line":
                    vote_line((d.get(_RAW) or {}).get("length"))
                else:
                    vote_radial(d)
                scale = decided()
                if scale is not None:
                    break
        if scale is None:
            return False
        self._confirm(
            scale,
            f"raw lengths matched distances between the body's vertices "
            f"({votes[scale]} match(es) as {'mm' if scale == 1.0 else 'm'}, "
            f"{votes[LENGTH_SCALES[0] if scale != LENGTH_SCALES[0] else LENGTH_SCALES[1]]} "
            "as the other unit)",
        )
        return True

    # generic readers

    def _array(self, obj: Any, method: str, count: int) -> list[float] | None:
        if not name_exists(obj, method):
            return None
        reader = getattr(self.measurer, "read_array", None)
        if reader is not None:
            # Tries first the calling convention that last worked for this
            # method: each failed attempt is a wasted Evaluate round trip.
            try:
                return reader(obj, method, count)
            except Exception:
                return None
        app = self.conn.app
        try:
            return call_fill_array(app, obj, method, count)
        except Exception:
            pass
        try:
            return [float(v) for v in call_out_values(app, obj, method, count)]
        except Exception:
            return None

    def _scalar(self, obj: Any, names: tuple[str, ...]) -> float | None:
        try:
            value = float(self.measurer.scalar(obj, names))
        except Exception:
            return None
        return value if math.isfinite(value) else None

    def _calibrate(self, raw_length: float | None, start: list[float], end: list[float]) -> None:
        if self._length_calibrated or raw_length is None or raw_length <= 0:
            return
        chord = _norm(_sub(end, start))
        if chord <= 1e-9:
            return
        for scale in LENGTH_SCALES:
            if abs(raw_length * scale - chord) <= max(1e-6, 1e-6 * chord):
                self._confirm(
                    scale, "a straight edge's length equals the distance between its end points"
                )
                return

    # 3DEXPERIENCE typed measurables

    def _typed(self, ref: Any, kind: str, members: tuple[str, ...]) -> Any | None:
        """MeasurableService.GetMeasurable(ref, code) for `kind`, or None.

        volume / surface / point / plane / curve go through
        measure.Measurer. The others (cylinder, cone, sphere, line, circle)
        are looked up here by the members this module reads: by
        CATMeasurableType name when the enum is readable, else by probing
        the type codes. A code that worked is reused. Blind probing (enum
        unreadable) costs up to 16 calls per cell, so within one listing it
        stops for a kind after _BLIND_PROBE_LIMIT cells in a row gave
        nothing (start_listing resets the count)."""
        if kind in ("volume", "surface", "point", "plane", "curve"):
            try:
                return self.measurer.measurable_3dx(ref, kind)
            except Exception:
                return None
        try:
            getter = getattr(self.measurer, "_service", None)
            service = getter() if getter else self.conn.editor_service("MeasurableService")
        except Exception:
            return None
        named = False
        if kind in self._codes:
            codes = [self._codes[kind]]
        else:
            try:
                codes = list(self.measurer._candidate_codes(service, kind))
                enum = getattr(self.measurer, "_enum", None) or {}
                named = any(kind in str(key).lower() for key in enum)
            except Exception:
                codes = list(range(16))
            if not named and self._misses.get(kind, 0) >= self._BLIND_PROBE_LIMIT:
                return None
        for code in codes:
            try:
                measurable = service.GetMeasurable(ref, code)
            except Exception:
                continue
            if measurable is not None and any(name_exists(measurable, m) for m in members):
                self._codes[kind] = code
                self._misses.pop(kind, None)
                return measurable
        if kind not in self._codes:
            self._misses[kind] = self._misses.get(kind, 0) + 1
        return None

    _BLIND_PROBE_LIMIT = 8

    def start_listing(self) -> None:
        self._misses.clear()

    # per kind

    def describe(self, kind: str, ref: Any) -> dict[str, Any]:
        """Descriptor of one cell, converted with the length unit known
        now. A listing uses _describe and finalizes after its last cell."""
        return self.finalize(self._describe(kind, ref))

    def _describe(self, kind: str, ref: Any) -> dict[str, Any]:
        try:
            if kind == "Vertex":
                return {"type": "point", "point_mm": _round(self.measurer.point_mm(ref))}
            if self.conn.is_3dx:
                return self._face_3dx(ref) if kind == "Face" else self._edge_3dx(ref)
            return self._face_v5(ref) if kind == "Face" else self._edge_v5(ref)
        except Exception:
            return {}

    def _plane_fields(self, d: dict[str, Any], plane: list[float] | None) -> bool:
        if not plane or len(plane) < 9:
            return False
        normal = _unit(_cross(plane[3:6], plane[6:9]))
        if normal is None:
            return False
        d["type"] = "plane"
        d["plane_origin_mm"] = _round(plane[0:3])
        d["normal"] = _round(normal)
        return True

    def _axis_fields(self, d: dict[str, Any], m: Any, scale: float) -> bool:
        axis = self._array(m, "GetAxis", 3)
        direction = _unit(axis) if axis else None
        if direction is None:
            return False
        d["axis_direction"] = _round(direction)
        points = self._array(m, "GetPointsOnAxis", 9)
        if points:
            d["axis_origin_mm"] = _round(points[3:6])
        radius = self._scalar(m, ("GetRadius", "Radius"))
        if radius is not None and radius > 0:
            d["radius_mm"] = round(radius * scale, 6)
            self._note_raw(d, "radius", radius, scale)
        return True

    def _center_fields(self, d: dict[str, Any], m: Any, scale: float) -> bool:
        center = self._array(m, "GetCenter", 3)
        if not center:
            return False
        d["center_mm"] = _round(center)
        radius = self._scalar(m, ("GetRadius", "Radius"))
        if radius is not None and radius > 0:
            d["radius_mm"] = round(radius * scale, 6)
            self._note_raw(d, "radius", radius, scale)
        return True

    def _face_v5(self, ref: Any) -> dict[str, Any]:
        m = self.measurer.v5_measurable(ref)
        d: dict[str, Any] = {}
        try:
            geometry = _V5_GEOMETRY.get(int(m.GeometryName))
        except Exception:
            geometry = None
        area = self._scalar(m, ("Area",))
        if area is not None:
            d["area_mm2"] = round(area * 1e6, 6)
        cog = self._array(m, "GetCOG", 3)
        if cog:
            d["centroid_mm"] = _round(cog)
        scale = self._length_scale
        if geometry in (None, "plane") and self._plane_fields(d, self._array(m, "GetPlane", 9)):
            return d
        if geometry in (None, "cylinder", "cone") and self._axis_fields(d, m, scale):
            d["type"] = geometry or "cylinder"
            return d
        if geometry in (None, "sphere") and self._center_fields(d, m, scale):
            d["type"] = "sphere"
            return d
        d["type"] = geometry or "surface"
        return d

    def _curve_points(self, d: dict[str, Any], m: Any) -> tuple[list[float], list[float]] | None:
        points = self._array(m, "GetPointsOnCurve", 9)
        if not points:
            return None
        start, middle, end = points[0:3], points[3:6], points[6:9]
        d["start_mm"] = _round(start)
        d["end_mm"] = _round(end)
        d["centroid_mm"] = _round(middle)
        return start, end

    def _edge_common(self, d: dict[str, Any], geometry: str | None, raw_length: float | None,
                     m_points: Any, line: Any, circle: Any) -> dict[str, Any]:
        """`line` and `circle` are callables returning the measurable to ask
        (or None): the circle one is only called for an edge that is not a
        line, so a straight edge costs no circle probe."""
        ends = self._curve_points(d, m_points) if m_points is not None else None
        direction = None
        m_line = line() if geometry in (None, "line") else None
        if m_line is not None:
            read = self._array(m_line, "GetDirection", 3)
            direction = _unit(read) if read else None
        if direction is not None:
            d["type"] = "line"
            d["direction"] = _round(direction)
            if ends:
                self._calibrate(raw_length, *ends)
        scale = self._length_scale
        if raw_length is not None:
            d["length_mm"] = round(raw_length * scale, 6)
            self._note_raw(d, "length", raw_length, scale)
        m_circle = circle() if direction is None and geometry in (None, "circle") else None
        if m_circle is not None and self._center_fields(d, m_circle, scale):
            d["type"] = "circle"
            axis = self._array(m_circle, "GetAxis", 3)
            unit = _unit(axis) if axis else None
            if unit is not None:
                d["axis_direction"] = _round(unit)
        d.setdefault("type", geometry or "curve")
        if "centroid_mm" not in d and m_points is not None:
            cog = self._array(m_points, "GetCOG", 3)
            if cog:
                d["centroid_mm"] = _round(cog)
        return d

    def _edge_v5(self, ref: Any) -> dict[str, Any]:
        m = self.measurer.v5_measurable(ref)
        try:
            geometry = _V5_GEOMETRY.get(int(m.GeometryName))
        except Exception:
            geometry = None
        return self._edge_common(
            {}, geometry, self._scalar(m, ("Length",)), m, lambda: m, lambda: m
        )

    def _face_3dx(self, ref: Any) -> dict[str, Any]:
        d: dict[str, Any] = {}
        surface = self._typed(ref, "surface", ("GetArea", "Area"))
        if surface is not None:
            area = self._scalar(surface, ("GetArea", "Area"))
            if area is not None:
                d["area_mm2"] = round(area * 1e6, 6)
            for method in ("GetCOG", "GetCOfG"):
                cog = self._array(surface, method, 3)
                if cog:
                    d["centroid_mm"] = _round(cog)
                    break
        try:
            plane = self.measurer.plane(ref)
        except Exception:
            plane = None
        if self._plane_fields(d, plane):
            return d
        scale = self._length_scale
        for kind in ("cylinder", "cone"):
            m = self._typed(ref, kind, ("GetAxis",))
            if m is not None and self._axis_fields(d, m, scale):
                d["type"] = kind
                return d
        m = self._typed(ref, "sphere", ("GetCenter",))
        if m is not None and self._center_fields(d, m, scale):
            d["type"] = "sphere"
            return d
        d["type"] = "surface"
        return d

    def _edge_3dx(self, ref: Any) -> dict[str, Any]:
        curve = self._typed(ref, "curve", ("GetLength", "Length"))
        raw_length = self._scalar(curve, ("GetLength", "Length")) if curve is not None else None
        return self._edge_common(
            {},
            None,
            raw_length,
            curve,
            lambda: self._typed(ref, "line", ("GetDirection",)),
            lambda: self._typed(ref, "circle", ("GetCenter",)),
        )

    def face_box(self, value: Any) -> dict[str, Any] | None:
        """Vertex box of one face: select the face cell, search its vertices,
        measure each. Exact for planar faces. UNVALIDATED LIVE (not in the
        R428 SP6 smoke run of 2026-11-10); detail='full' / include_bbox only."""
        if value is None:
            return None
        refs: list[Any] = []
        try:
            with preserved_selection(self.conn.hso) as sel:
                sel.Clear()
                sel.Add(value)
                sel.Search("Topology.Vertex,sel")
                count = int(sel.Count)
                if count == 0 or count > FACE_BOX_VERTEX_CAP:
                    return None
                refs = [sel.Item(i).Reference for i in range(1, count + 1)]
            points = [self.measurer.point_mm(ref) for ref in refs]
        except Exception:
            return None
        return _box(points)


def _box(points: list[list[float]]) -> dict[str, Any] | None:
    if not points:
        return None
    return {
        "min": _round([min(p[i] for p in points) for i in range(3)]),
        "max": _round([max(p[i] for p in points) for i in range(3)]),
    }


def _orient_normals(descriptors: list[dict[str, Any]], body_cog: list[float] | None) -> str:
    """Point planar-face normals away from the body's centre of gravity.
    GetPlane gives two in-plane axes whose cross product has no defined
    side, so without the centre of gravity the sign is arbitrary. Exact for
    convex solids, a heuristic otherwise."""
    if body_cog is None:
        return "unoriented"
    for d in descriptors:
        normal = d.get("normal")
        point = d.get("plane_origin_mm") or d.get("centroid_mm")
        if not normal or not point:
            continue
        if _dot(normal, _sub(point, body_cog)) < 0:
            d["normal"] = _round([-c for c in normal])
    return "outward_from_body_centroid"


# ── listing ──


_UNIT_WARNING = (
    "length_mm / radius_mm were converted from metres like the field-confirmed area and "
    "volume; no straight edge was available to confirm the unit."
)
_UNIT_WARNING_3DX = (
    "length_mm / radius_mm were read as mm, the unit confirmed live on 3DEXPERIENCE R428 "
    "SP6, but could not be cross-checked on this body (no straight edge between two of "
    "its vertices): on another release they could be off by a factor of 1000. Compare "
    "one with catia_measure_distance before relying on them."
)


def _unit_warning(conn: Any) -> str:
    return _UNIT_WARNING_3DX if conn.is_3dx else _UNIT_WARNING


def _corrected_warning(describer: CellDescriber) -> str:
    unit = "mm" if describer.length_scale == 1.0 else "metres"
    assumed = "mm" if describer.default_length_scale == 1.0 else "metres"
    return (
        f"This CATIA returns raw lengths and radii in {unit}, not the {assumed} assumed for "
        "this platform: length_mm / radius_mm were converted with the unit found by "
        f"cross-checking against vertex coordinates ({describer.length_unit_basis})."
    )


def _public_cell(record: CellRecord) -> dict[str, Any]:
    cell: dict[str, Any] = {"token": record.token, "name": record.name, "index": record.index}
    cell.update({k: v for k, v in record.descriptor.items() if k != "plane_origin_mm"})
    features = owning_features(record.brep)
    if features:
        cell["feature"] = features[0]
        if len(features) > 1:
            cell["related_features"] = features[1:]
    return cell


def list_cells(
    conn: Any,
    measurer: Any,
    part: Any,
    body: Any,
    kind: str,
    *,
    geometry: bool = True,
    bbox: bool = False,
    features: bool = True,
) -> dict[str, Any]:
    """Enumerate the cells of a body's final shape and issue a token for
    each. Returns {"cells": [...], "records": [...], "generation", "info",
    "normals", "warnings", "timing"}. Geometry is measured once per (body,
    kind, generation) and reused by later calls.

    `features=False` skips reading each cell's generic name (the owning
    feature; one COM read per cell) and `bbox=False` the per-cell boxes:
    the tools' detail='basic'. `timing` says where the call spent its time
    (milliseconds per phase, and how many measure-service calls)."""
    if kind not in KINDS:
        raise InvalidArgument(f"Unknown topology kind '{kind}'.")
    reg = registry(conn)
    key = part_key(conn, part)
    body_name = _body_name(body)
    generation = reg.generation(key)
    warnings: list[str] = []
    started = time.perf_counter()
    timing: dict[str, Any] = {"kind": "topology_timing", "cells": 0, "cached": False}
    counters_before = dict(getattr(measurer, "counters", None) or {})

    def lap(phase: str, since: float) -> float:
        now = time.perf_counter()
        timing[phase] = round(timing.get(phase, 0.0) + (now - since) * 1000.0, 1)
        return now

    def finish_timing(describer: Any) -> dict[str, Any]:
        timing["total_ms"] = round((time.perf_counter() - started) * 1000.0, 1)
        counters = getattr(measurer, "counters", None) or {}
        calls = {
            name: counters.get(name, 0) - counters_before.get(name, 0)
            for name in sorted(counters)
            if counters.get(name, 0) != counters_before.get(name, 0)
        }
        if calls:
            timing["measure_calls"] = calls
        if kind != "Vertex" and geometry:
            timing["length_unit"] = describer.unit_report()
        return timing

    describer = getattr(measurer, "_cell_describer", None)
    if not isinstance(describer, CellDescriber) or describer.measurer is not measurer:
        describer = CellDescriber(measurer)
        try:
            measurer._cell_describer = describer
        except Exception:  # noqa: BLE001
            pass

    raw: list[tuple[Any, Any, str | None]] = []
    mark = time.perf_counter()
    with preserved_selection(conn.hso) as sel:
        info = search_cells(sel, body, kind, is_3dx=conn.is_3dx)
        mark = lap("search_ms", mark)
        fingerprint = body_fingerprint(body)
        previous = reg.listing(key, body_name, kind)
        if (
            previous is not None
            and previous.unverified_scale is not None
            and describer.length_unit_verified
        ):
            if previous.unverified_scale == describer.length_scale:
                # Confirmed since, and it is the factor that was used.
                previous.unverified_scale = None
            else:
                # Measured with a factor that has since proved wrong:
                # never serve those lengths / radii again.
                reg.forget(key, body_name, kind)
                previous = None
        reuse = (
            previous is not None
            and previous.generation == generation
            and previous.fingerprint == fingerprint
            and previous.count == info.count
            and (previous.geometry or not geometry)
            and (previous.bbox or not bbox)
            and (previous.features or not features)
        )
        if not reuse:
            # The selected object is only needed for a face box, the generic
            # name only for the owning feature: neither is read otherwise.
            for i in range(1, info.count + 1):
                item = sel.Item(i)
                ref = item.Reference
                raw.append((
                    ref,
                    safe_get(item, "Value") if bbox and kind == "Face" else None,
                    _brep_name(ref) if features else None,
                ))
            mark = lap("enumerate_ms", mark)
    if info.note:
        warnings.append(info.note)
    timing["cells"] = info.count

    if reuse:
        records = [reg.record(token) for token in previous.tokens]
        records = [r for r in records if r is not None]
        if len(records) == previous.count:
            if geometry and previous.unverified_scale is not None:
                warnings.append(_unit_warning(conn))
            timing["cached"] = True
            return {
                "cells": [_public_cell(r) for r in records],
                "records": records,
                "generation": generation,
                "info": info,
                "normals": previous.normals,
                "warnings": warnings,
                "timing": finish_timing(describer),
            }
        # Some tokens were pruned from the table: enumerate again.
        reg.forget(key, body_name, kind)
        return list_cells(
            conn, measurer, part, body, kind, geometry=geometry, bbox=bbox, features=features
        )

    describer.start_listing()
    descriptors: list[dict[str, Any]] = []
    scope = getattr(measurer, "service_scope", None)
    with scope() if scope is not None else _no_scope():
        mark = time.perf_counter()
        for position, (ref, value, _) in enumerate(raw):
            d: dict[str, Any] = {}
            if geometry and position < MAX_DESCRIBED:
                d = describer._describe(kind, ref)
                if bbox:
                    if kind == "Face":
                        box = describer.face_box(value)
                    elif kind == "Edge" and "start_mm" in d:
                        box = _box([d["start_mm"], d["centroid_mm"], d["end_mm"]])
                        if box and d.get("type") != "line":
                            box["approximate"] = True
                    else:
                        box = None
                    if box:
                        d["bbox_mm"] = box
            descriptors.append(d)
        mark = lap("describe_ms", mark)
        # The raw length unit (metres, or already mm) is never taken on
        # trust: it is confirmed on a straight edge's own end points when
        # the measurable gives them (CATIA V5), else against the body's
        # vertices (3DEXPERIENCE R428 gives no end points). Either way
        # every cell is converted with the unit known AFTER the whole
        # listing, so the order of the cells does not change their values.
        if (
            geometry
            and kind != "Vertex"
            and not describer.length_unit_verified
            and any(_RAW in d for d in descriptors)
        ):
            describer.calibrate_from_body(body, kind, descriptors)
            mark = lap("unit_check_ms", mark)
    # A contradiction of the live-confirmed 3DEXPERIENCE unit is announced.
    # On CATIA V5 the metres default was never more than an assumption, so
    # finding mm there is the check doing its job: timing.length_unit says it.
    if conn.is_3dx and describer.length_unit_corrected and any(_RAW in d for d in descriptors):
        warnings.append(_corrected_warning(describer))
    descriptors = [describer.finalize(d) for d in descriptors]
    if geometry and len(raw) > MAX_DESCRIBED:
        warnings.append(
            f"Geometry was measured for the first {MAX_DESCRIBED} of {len(raw)} cells only."
        )

    normals = "not_applicable"
    if kind == "Face" and geometry:
        cog = None
        if any("normal" in d for d in descriptors):
            try:
                cog = [float(v) for v in measurer.cog_mm(part, body)]
            except Exception:
                cog = None
            mark = lap("orient_ms", mark)
        normals = _orient_normals(descriptors, cog)
        if normals == "unoriented" and any("normal" in d for d in descriptors):
            warnings.append(
                "Face normals are not oriented (the body's centre of gravity could not "
                "be measured): their sign is arbitrary."
            )
    unverified_scale: float | None = None
    if (
        geometry
        and not describer.length_unit_verified
        and any("length_mm" in d or "radius_mm" in d for d in descriptors)
    ):
        unverified_scale = describer.length_scale
        warnings.append(_unit_warning(conn))

    records = [
        CellRecord(
            token=f"{kind.lower()}:{secrets.token_hex(6)}",
            kind=kind,
            part_key=key,
            body=body_name,
            generation=generation,
            index=position + 1,
            count=len(raw),
            fingerprint=fingerprint,
            descriptor=descriptors[position],
            brep=raw[position][2],
        )
        for position in range(len(raw))
    ]
    reg.store(
        key,
        body_name,
        kind,
        Listing(
            generation=generation,
            fingerprint=fingerprint,
            count=len(raw),
            tokens=[r.token for r in records],
            geometry=geometry,
            bbox=bbox,
            info=info,
            normals=normals,
            features=features,
            unverified_scale=unverified_scale,
        ),
        records,
    )
    return {
        "cells": [_public_cell(r) for r in records],
        "records": records,
        "generation": generation,
        "info": info,
        "normals": normals,
        "warnings": warnings,
        "timing": finish_timing(describer),
    }


class _no_scope:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: object) -> None:
        return None


# ── filters (pure) ──


def _cell_vector(cell: dict[str, Any]) -> tuple[list[float] | None, bool]:
    """(vector, has_sense): a planar face's normal has a sense; axes and
    edge directions do not."""
    if cell.get("normal"):
        return cell["normal"], True
    for key in ("direction", "axis_direction"):
        if cell.get(key):
            return cell[key], False
    return None, False


def _size(cell: dict[str, Any]) -> float | None:
    for key in ("area_mm2", "length_mm"):
        if cell.get(key) is not None:
            return float(cell[key])
    return None


def _position(cell: dict[str, Any]) -> list[float] | None:
    for key in ("centroid_mm", "point_mm", "center_mm"):
        if cell.get(key):
            return cell[key]
    return None


_SORT_KEYS = ("index", "size", "x", "y", "z", "distance", "radius")


def filter_cells(
    cells: list[dict[str, Any]],
    *,
    cell_type: str | None = None,
    feature: str | None = None,
    near_point: list[float] | None = None,
    max_distance_mm: float | None = None,
    direction: Any = None,
    direction_sense: str | None = None,
    angle_tolerance_deg: float = 1.0,
    normals_oriented: bool = True,
    min_size: float | None = None,
    max_size: float | None = None,
    radius_mm: float | None = None,
    pick: str | None = None,
    sort_by: str | None = None,
    descending: bool = False,
    limit: int | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Filter and order listed cells. Returns (cells, warnings). A filter
    that needs a descriptor drops the cells that do not have it."""
    warnings: list[str] = []
    out = [dict(c) for c in cells]
    if cell_type:
        out = [c for c in out if c.get("type") == cell_type]
    if feature:
        out = [
            c for c in out
            if c.get("feature") == feature or feature in (c.get("related_features") or [])
        ]
    if min_size is not None:
        out = [c for c in out if (_size(c) is not None and _size(c) >= min_size)]
    if max_size is not None:
        out = [c for c in out if (_size(c) is not None and _size(c) <= max_size)]
    if radius_mm is not None:
        tolerance = max(1e-6, 1e-6 * abs(radius_mm))
        out = [
            c for c in out
            if c.get("radius_mm") is not None and abs(c["radius_mm"] - radius_mm) <= tolerance
        ]
    if direction is not None:
        vector, given_sense = parse_direction(direction)
        sense = direction_sense or ("same" if given_sense else "either")
        if sense not in ("same", "either"):
            raise InvalidArgument("direction_sense must be 'same' or 'either'.")
        if sense == "same" and not normals_oriented:
            warnings.append(
                "Face normals are not oriented, so 'direction' matched either sense."
            )
            sense = "either"
        kept = []
        for c in out:
            cell_vector, has_sense = _cell_vector(c)
            if cell_vector is None:
                continue
            angle = _angle_deg(cell_vector, vector, signed=has_sense and sense == "same")
            if angle is not None and angle <= angle_tolerance_deg:
                kept.append(c)
        out = kept
    if near_point is not None:
        if len(near_point) != 3:
            raise InvalidArgument("near_point must be [x, y, z] in mm.")
        target = [float(v) for v in near_point]
        kept = []
        for c in out:
            position = _position(c)
            if position is None:
                continue
            c["distance_mm"] = round(_norm(_sub(position, target)), 6)
            if max_distance_mm is None or c["distance_mm"] <= max_distance_mm:
                kept.append(c)
        out = kept
        if sort_by is None and pick is None:
            sort_by = "distance"
    elif max_distance_mm is not None:
        raise InvalidArgument("max_distance_mm needs near_point.")

    if pick is not None:
        if pick not in ("largest", "smallest"):
            raise InvalidArgument("pick must be 'largest' or 'smallest'.")
        sized = [c for c in out if _size(c) is not None]
        if sized:
            chosen = (max if pick == "largest" else min)(sized, key=lambda c: (_size(c), -c["index"]))
            out = [chosen]
        else:
            out = []
    elif sort_by:
        if sort_by not in _SORT_KEYS:
            raise InvalidArgument(f"sort_by must be one of: {', '.join(_SORT_KEYS)}.")

        def key(c: dict[str, Any]) -> float | None:
            if sort_by == "index":
                return float(c["index"])
            if sort_by == "size":
                return _size(c)
            if sort_by == "distance":
                return c.get("distance_mm")
            if sort_by == "radius":
                return c.get("radius_mm")
            position = _position(c)
            return None if position is None else position["xyz".index(sort_by)]

        sortable = [c for c in out if key(c) is not None]
        rest = [c for c in out if key(c) is None]
        sortable.sort(key=lambda c: (key(c), c["index"]), reverse=descending)
        out = sortable + rest
    if limit is not None:
        out = out[: max(0, int(limit))]
    return out, warnings


# ── resolution ──


@dataclass
class Resolved:
    ref: Any
    kind: str
    given: str
    index: int
    body: str
    token: str | None = None
    descriptor: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    rebound: bool = False


def _close(a: float, b: float, absolute: float) -> bool:
    return abs(a - b) <= max(absolute, 1e-6 * max(abs(a), abs(b)))


def descriptor_matches(
    old: dict[str, Any], new: dict[str, Any], *, tolerance_mm: float = REBIND_TOLERANCE_MM
) -> bool:
    """Whether two descriptors describe the same cell geometry. Every field
    the old descriptor has must exist in the new one and agree; at least one
    position and (for faces and edges) one size must have been compared."""
    if not old or not new:
        return False
    if old.get("type") and new.get("type") and old["type"] != new["type"]:
        return False
    compared_position = compared_size = False
    for key in ("area_mm2", "length_mm", "radius_mm"):
        if key in old:
            if key not in new:
                return False
            absolute = tolerance_mm * (max(1.0, math.sqrt(abs(old[key]))) if key == "area_mm2" else 1.0)
            if not _close(float(old[key]), float(new[key]), absolute):
                return False
            compared_size = compared_size or key != "radius_mm"
    for key in ("centroid_mm", "point_mm", "center_mm", "axis_origin_mm"):
        if key in old:
            if key not in new:
                return False
            if _norm(_sub(old[key], new[key])) > tolerance_mm:
                return False
            compared_position = compared_position or key != "axis_origin_mm"
    if "start_mm" in old:
        if "start_mm" not in new or "end_mm" not in new or "end_mm" not in old:
            return False
        same = (
            _norm(_sub(old["start_mm"], new["start_mm"])) <= tolerance_mm
            and _norm(_sub(old["end_mm"], new["end_mm"])) <= tolerance_mm
        )
        swapped = (
            _norm(_sub(old["start_mm"], new["end_mm"])) <= tolerance_mm
            and _norm(_sub(old["end_mm"], new["start_mm"])) <= tolerance_mm
        )
        if not (same or swapped):
            return False
        compared_position = True
    for key in ("normal", "direction", "axis_direction"):
        if key in old:
            if key not in new:
                return False
            angle = _angle_deg(old[key], new[key], signed=False)
            if angle is None or angle > REBIND_TOLERANCE_DEG:
                return False
    if old.get("type") == "point":
        return compared_position
    return compared_position and compared_size


_LISTER_FILTERS = {
    "Face": "type, feature, direction, near_point, radius_mm, min_size / max_size, pick, "
    "sort_by + limit; e.g. the top face is type='plane', direction='+z', sort_by='z', "
    "descending=true, limit=1",
    "Edge": "type, feature, direction, near_point, radius_mm, min_size / max_size, pick, "
    "sort_by + limit; e.g. the vertical edges are type='line', direction='z'",
    "Vertex": "near_point, max_distance_mm, sort_by + limit",
}


def _stale(
    message: str, given: str, kind: str, generation: int, listed_generation: int | None = None
) -> StaleTopologyToken:
    """STALE_TOPOLOGY_TOKEN, raised before anything is created. Confirmed
    live on R428 SP6 (2026-11-10): a fillet on an 'Edge.1' listed at
    generation 2 was refused at generation 4, with nothing changed."""
    lister = {"Face": "catia_list_faces", "Edge": "catia_list_edges", "Vertex": "catia_list_vertices"}[kind]
    behind = None
    if listed_generation is not None and generation > listed_generation:
        behind = generation - listed_generation
    lag = (
        f" It is {behind} generation(s) behind: the solid changed {behind} time(s) since "
        "the listing, so its index may now name another cell."
        if behind
        else ""
    )
    error = StaleTopologyToken(
        f"Topology reference '{given}' is stale: {message}.{lag} Nothing was changed. Call "
        f"{lister} again and use a current token (its filters select the same cell again "
        f"without guessing an index: {_LISTER_FILTERS[kind]}), or pass "
        "rebind='by_descriptor' to re-find the same cell by its recorded geometry.",
        modified=False,
    )
    error.data = {
        "current_topology_generation": generation,
        "next_actions": [lister],
        "lister_filters": _LISTER_FILTERS[kind],
    }
    if listed_generation is not None:
        error.data["listed_topology_generation"] = listed_generation
        error.data["generations_behind"] = behind or 0
    return error


def _find_body(part: Any, name: str) -> Any | None:
    try:
        return part.Bodies.Item(name)
    except Exception:
        return None


def _resolve_record(conn: Any, part: Any, record: CellRecord, given: str) -> tuple[Any | None, str | None]:
    """(reference, None) for a record that still names its cell, else
    (None, why it is stale)."""
    reg = registry(conn)
    generation = reg.generation(record.part_key)
    if record.generation != generation:
        return None, (
            f"it was listed at topology generation {record.generation} and the solid has "
            f"changed since (generation {generation})"
        )
    body = _find_body(part, record.body)
    if body is None:
        return None, f"body '{record.body}' no longer exists"
    with preserved_selection(conn.hso) as sel:
        info = search_cells(sel, body, record.kind, is_3dx=conn.is_3dx)
        if info.count != record.count or body_fingerprint(body) != record.fingerprint:
            return None, (
                f"body '{record.body}' changed outside the modeling tools since it was "
                f"listed ({record.count} {record.kind.lower()}s then, {info.count} now)"
            )
        ref = sel.Item(record.index).Reference
    if record.brep:
        now = _brep_name(ref)
        if now and now != record.brep:
            return None, "the cell at that position is no longer the one that was listed"
    return ref, None


def _rebind(
    conn: Any, part: Any, measurer: Any, record: CellRecord, given: str, reason: str, tolerance_mm: float
) -> Resolved:
    generation = registry(conn).generation(record.part_key)
    if measurer is None or not record.descriptor:
        raise _stale(
            f"{reason}; it cannot be rebound because no geometry was recorded for it",
            given, record.kind, generation,
        )
    body = _find_body(part, record.body)
    if body is None:
        raise _stale(f"body '{record.body}' no longer exists", given, record.kind, generation)
    listed = list_cells(
        conn, measurer, part, body, record.kind, geometry=True, features=bool(record.brep)
    )
    matches = [
        r for r in listed["records"]
        if descriptor_matches(record.descriptor, r.descriptor, tolerance_mm=tolerance_mm)
    ]
    if len(matches) > 1 and record.brep:
        same_name = [r for r in matches if r.brep == record.brep]
        if len(same_name) == 1:
            matches = same_name
    if len(matches) != 1:
        raise _stale(
            f"{reason}; rebinding by descriptor found {len(matches)} matching "
            f"{record.kind.lower()}(s) instead of exactly one",
            given, record.kind, generation,
        )
    match = matches[0]
    ref, why = _resolve_record(conn, part, match, given)
    if ref is None:
        raise _stale(f"{reason}; the rebound cell could not be resolved ({why})", given, record.kind, generation)
    return Resolved(
        ref=ref,
        kind=record.kind,
        given=given,
        index=match.index,
        body=match.body,
        token=match.token,
        descriptor=match.descriptor,
        warnings=[
            (
                f"'{given}' was stale ({reason}) and was rebound by descriptor to "
                f"{match.name} (token {match.token})."
            )
        ],
        rebound=True,
    )


def resolve(
    conn: Any,
    part: Any,
    given: str,
    kind: str | None = None,
    *,
    body: Any | None = None,
    rebind: str = "none",
    measurer: Any | None = None,
    expect_body: str | None = None,
    tolerance_mm: float = REBIND_TOLERANCE_MM,
) -> Resolved:
    """Resolve a topology token or a legacy 'Face.N' / 'Edge.N' / 'Vertex.N'
    name to a Reference, before any mutation.

    Raises STALE_TOPOLOGY_TOKEN (modified=False) for a token of an older
    generation, an unknown token, or a body that changed since the listing;
    INVALID_ARGUMENT for a malformed reference, the wrong cell kind, or a
    cell of another body than `expect_body`; OBJECT_NOT_FOUND for an index
    out of range."""
    if rebind not in REBIND_MODES:
        raise InvalidArgument("rebind must be 'none' or 'by_descriptor'.")
    reg = registry(conn)
    key = part_key(conn, part)
    generation = reg.generation(key)
    record: CellRecord | None = None
    warnings: list[str] = []

    if is_token(given):
        token_kind = given.split(":", 1)[0].capitalize()
        if kind and token_kind != kind:
            raise InvalidArgument(f"'{given}' is a {token_kind.lower()} token; a {kind.lower()} is needed.")
        kind = token_kind
        record = reg.record(given)
        if record is None:
            raise _stale(
                "the token is unknown to this session (CATIA was reconnected, or the "
                "token was never issued)", given, kind, generation,
            )
        if record.part_key != key:
            raise _stale("it belongs to another part than the active one", given, kind, generation)
    else:
        legacy = topology_match(given)
        if not legacy or (kind and legacy[0] != kind):
            wanted = (kind or "face").lower()
            raise InvalidArgument(
                f"Expected a {wanted} token from catia_list_{wanted}s or an indexed name "
                f"like '{kind or 'Face'}.1', got '{given}'."
            )
        kind, index = legacy
        target_body = body if body is not None else conn.get_active_part_body()
        body_name = _body_name(target_body)
        listing = reg.listing(key, body_name, kind)
        if listing is not None:
            if index < 1 or index > listing.count:
                if listing.generation == generation:
                    raise ObjectNotFound(
                        f"{given} is out of range: body '{body_name}' exposed {listing.count} "
                        f"{kind.lower()}(s) when it was listed."
                    )
                raise _stale(
                    f"it was listed at topology generation {listing.generation} and the "
                    f"solid has changed since (generation {generation})", given, kind, generation,
                    listing.generation,
                )
            record = reg.record(listing.tokens[index - 1])
        if record is None:
            elsewhere = [b for b in reg.listed_bodies(key, kind, generation) if b != body_name]
            if elsewhere and body is None:
                raise InvalidArgument(
                    f"{given} was listed for body {', '.join(repr(b) for b in elsewhere)}, but it "
                    f"would be resolved on the active body '{body_name}', where {kind.lower()} "
                    "indices differ. Use the token from the listing, or make that body active "
                    "with catia_set_active_body and list again."
                )
            if int(target_body.Shapes.Count) == 0:
                raise ObjectNotFound(f"Body '{body_name}' has no solid shape yet.")
            with preserved_selection(conn.hso) as sel:
                info = search_cells(sel, target_body, kind, is_3dx=conn.is_3dx)
                if index < 1 or index > info.count:
                    raise ObjectNotFound(
                        f"{kind}.{index} is out of range: the final shape exposes "
                        f"{info.count} {kind.lower()}(s). Use catia_list_faces / "
                        "catia_list_edges to enumerate valid indices."
                    )
                ref = sel.Item(index).Reference
            if expect_body and body_name != expect_body:
                raise InvalidArgument(
                    f"{given} resolves on body '{body_name}', but this feature is built in "
                    f"body '{expect_body}'."
                )
            lister = {"Face": "faces", "Edge": "edges", "Vertex": "vertices"}[kind]
            warnings.append(
                f"'{given}' is an index that was not listed in this session, so it could not "
                f"be checked against the current topology; prefer a token from catia_list_{lister}."
            )
            if info.note:
                warnings.append(info.note)
            return Resolved(ref=ref, kind=kind, given=given, index=index, body=body_name, warnings=warnings)

    if expect_body and record.body != expect_body:
        raise InvalidArgument(
            f"'{given}' belongs to body '{record.body}', but this feature is built in the "
            f"active body '{expect_body}'. Make '{record.body}' active with "
            "catia_set_active_body first."
        )
    ref, reason = _resolve_record(conn, part, record, given)
    if ref is None:
        if rebind == "by_descriptor":
            return _rebind(conn, part, measurer, record, given, reason or "stale", tolerance_mm)
        raise _stale(reason or "stale", given, kind, generation, record.generation)
    return Resolved(
        ref=ref,
        kind=kind,
        given=given,
        index=record.index,
        body=record.body,
        token=record.token,
        descriptor=record.descriptor,
        warnings=warnings,
    )
