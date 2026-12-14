"""Measurement on CATIA 3DEXPERIENCE through the editor's MeasurableService.

3DEXPERIENCE has no SPAWorkbench. ``Editor.GetService("MeasurableService")``
``.GetMeasurable(target, CATMeasurableType)`` returns a typed measurable.
GetMeasurable hands back whatever type is asked for, whatever the element,
so each measurable is checked for the member it must expose before use.

Units, observed on R428 SP6 against a 100 x 60 x 40 mm block: GetVolume is
m3 (240000 mm3), a face's GetArea is m2, GetCOfG and DistanceMinTo are mm.
The body's total area through the volume measurable is assumed to be m2 as
well; it was not checked against a known value. Other releases are
unvalidated.
"""

from __future__ import annotations

import inspect
import math
from typing import Any

from catia_mcp.automation import ProbeInconclusive, name_exists
from catia_mcp.errors import UnsupportedCapability, WrongDocumentType
from catia_mcp.evaluate import call_out_values

M2_TO_MM2 = 1e6
M3_TO_MM3 = 1e9

UNIT_NOTE = (
    "CATIA 3DEXPERIENCE: volume and area converted from m3 and m2, coordinates "
    "and distances read in mm, as observed on R428 SP6; other releases are "
    "unvalidated."
)

# CATMeasurableType values read from the R428 SP6 type library. A release
# that numbers them differently is caught by the member check below.
MEASURABLE_VOLUME = 11
MEASURABLE_BETWEEN = 1

# Origin and X, Y, Z axes of the part's own frame, for DistanceMinTo.
_IDENTITY_AXIS = (0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)


def read_scalar(app: Any, measurable: Any, names: tuple[str, ...]) -> float:
    """A scalar exposed as a property, a zero-argument method, or a method
    with one out-parameter, under the first of *names* that exists."""
    for name in names:
        try:
            value = getattr(measurable, name)
        except AttributeError:
            continue
        if inspect.ismethod(value) or inspect.isfunction(value):
            try:
                return float(value())
            except Exception:  # noqa: BLE001 -- retried as an out-parameter
                return float(call_out_values(app, measurable, name, 1)[0])
        return float(value)
    raise UnsupportedCapability(f"None of {', '.join(names)} is exposed.", modified=False)


class Measure3DX:
    """Measurements on the active 3DEXPERIENCE editor; one per tool call."""

    def __init__(self, conn: Any) -> None:
        self.conn = conn
        self.app = conn.app
        editor = conn.active_editor
        try:
            self.service = editor.GetService("MeasurableService")
        except Exception as error:
            raise WrongDocumentType(
                f"The active editor offers no MeasurableService ({error}). Activate the "
                "3D Part or 3D Shape editor. Nothing was changed.",
                modified=False,
            ) from error

    def measurable(self, target: Any, code: int, member: str) -> Any:
        measurable = self.service.GetMeasurable(target, code)
        if measurable is None or not name_exists(measurable, member):
            raise UnsupportedCapability(
                f"GetMeasurable(type {code}) gave no measurable exposing {member}: this "
                "release may number CATMeasurableType differently from R428. Nothing "
                "was changed.",
                modified=False,
            )
        return measurable

    def body_volume_measurable(self, part: Any, body: Any) -> tuple[Any, str]:
        """The volume measurable of *body*: on the body itself, else on a
        Reference to it."""
        errors = []
        for label, make in (
            ("body", lambda: body),
            ("reference to the body", lambda: part.CreateReferenceFromObject(body)),
        ):
            try:
                return self.measurable(make(), MEASURABLE_VOLUME, "GetVolume"), label
            except ProbeInconclusive:
                raise  # CATIA busy: not a missing capability
            except Exception as error:  # noqa: BLE001 -- next target
                errors.append(f"{label}: {error}")
        raise UnsupportedCapability(
            "No volume measurable for the active body (" + "; ".join(errors) + ").",
            modified=False,
        )

    def center_of_gravity_mm(self, measurable: Any) -> list[float]:
        # R428 exposes GetCOfG(x, y, z) with scalar out-parameters, in mm.
        values = [float(v) for v in call_out_values(self.app, measurable, "GetCOfG", 3)]
        if len(values) != 3:
            raise RuntimeError(f"GetCOfG returned {len(values)} values, expected 3")
        return values

    def min_distance(self, ref1: Any, ref2: Any) -> dict[str, Any]:
        """Minimum distance between two references of the active part, in mm,
        with the closest point on each, expressed in the part's frame."""
        between = self.measurable(ref1, MEASURABLE_BETWEEN, "DistanceMinTo")
        values = [
            float(v)
            for v in call_out_values(
                self.app, between, "DistanceMinTo", 7, ref2, list(_IDENTITY_AXIS)
            )
        ]
        if len(values) != 7 or not all(math.isfinite(v) for v in values) or values[0] < 0:
            raise UnsupportedCapability(
                f"DistanceMinTo returned {values!r}. Nothing was changed.", modified=False
            )
        return {"distance_mm": values[0], "point1_mm": values[1:4], "point2_mm": values[4:7]}
