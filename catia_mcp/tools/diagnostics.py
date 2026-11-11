"""Diagnostics tool for CATIA V5 and CATIA 3DEXPERIENCE installations.

Reports the exact CATIA release, and probes which automation APIs the
running installation currently resolves. Installations differ: old
releases lack some APIs entirely, and configurations without certain
products/licenses (including floating licenses currently in use by
others) may not expose or honor factory creation methods. The probes
test COM name resolution under the server's late-bound dispatch; a
method that resolves can still fail at call time if a license is
missing, so treat results as strong hints, not proof. This tool turns "what CATIA do you have and what
works on it" into a single call whose JSON output can be pasted into a
compatibility report or GitHub issue.

On 3DEXPERIENCE it additionally probes the session services (create, open,
save, search), the editor services (measure, inertia, product, drawing) and
reads the CATMeasurableType enum from the installation's type library.

The report also says what the perception tools can do on this host: whether
window inspection (Win32) is available, which CATIA dialogs are open, and
whether Pillow is installed for image resizing.
"""

from __future__ import annotations

import importlib.metadata
import os
import sys
from typing import Any

from catia_mcp.automation import safe_get
from catia_mcp.connection import CATIAConnection
from catia_mcp.introspect import find_enum
from catia_mcp.results import operation_result

# Factory methods probed on an active Part document. These lists mirror
# the methods the real tools call, so a probe that fails here fails the
# same way in the corresponding tool.
_SHAPE_FACTORY_METHODS = [
    "AddNewPad",
    "AddNewPocket",
    "AddNewShaft",
    "AddNewGroove",
    "AddNewSolidEdgeFilletWithConstantRadius",
    "AddNewChamfer",
    "AddNewHole",
    "AddNewRectPattern",
    "AddNewCircPattern",
    "AddNewMirror",
    "AddNewShell",
    "AddNewDraft",
    "AddNewThickness",
    "AddNewThickSurface",
    "AddNewCloseSurface",
    "AddNewRib",
    "AddNewSlot",
    "AddNewAdd",
    "AddNewRemove",
    "AddNewIntersect",
    "AddNewAssemble",
    "AddNewUserPattern",
    "AddNewHoleFromSketch",
]

_HYBRID_SHAPE_FACTORY_METHODS = [
    "AddNewPointCoord",
    "AddNewLinePtPt",
    "AddNewPlaneOffset",
    "AddNewPlane3Points",
    "AddNewSpline",
    "AddNewCircleCtrRad",
    "AddNewDirectionByCoord",
    "AddNewProject",
    "AddNewIntersection",
    "AddNewLoft",
    "AddNewSweepExplicit",
    "AddNewExtrude",
    "AddNewRevol",
    "AddNewFill",
    "AddNewBlend",
    "AddNewOffset",
    "AddNewJoin",
    "AddNewHybridSplit",
    "AddNewHybridTrim",
    "AddNewSymmetry",
    "AddNewTranslate",
    "AddNewRotate",
    "AddNewPointOnCurveFromPercent",
    "AddNewExtract",
    "AddNewFilletBiTangent",
]

_SESSION_SERVICES_3DX = ["PLMNewService", "PLMOpenService", "PLMPropagateService", "Search"]
_EDITOR_SERVICES_3DX = [
    "MeasurableService",
    "InertiaService",
    "PLMProductService",
    "PLMProductContext",
    "CATDrawingGenService",
    "DrawingService",
]


class DiagnosticsTools:
    """Diagnostics for the running CATIA installation."""

    def __init__(self, connection: CATIAConnection) -> None:
        self.conn = connection

    def get_tool_definitions(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "catia_diagnose",
                "description": (
                    "Diagnose the running CATIA installation (V5 or 3DEXPERIENCE): "
                    "detected platform, exact version, release and service pack, "
                    "Python/pywin32 environment (with the server log path), and a probe "
                    "of which automation APIs (Part Design ShapeFactory, GSD HybridShapeFactory, measurement; on "
                    "3DEXPERIENCE also PLM session and editor services) are actually "
                    "exposed. Run this first when tools fail with "
                    "UNSUPPORTED_CAPABILITY, and include its output when "
                    "reporting compatibility issues. Probing factories requires "
                    "an active Part; without one, only application-level info is "
                    "reported. Also reports the perception capabilities of this host "
                    "(window/dialog inspection, open dialogs, Pillow). Read-only: the "
                    "probes resolve member names and never invoke a creation method. "
                    "The report is in data (python, catia, plm / workbenches, factories, "
                    "perception, notes)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                "annotations": {
                    "title": "Diagnose the CATIA installation",
                    "readOnlyHint": True,
                    "destructiveHint": False,
                    "idempotentHint": True,
                    "openWorldHint": False,
                },
            },
        ]

    def execute(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        match tool_name:
            case "catia_diagnose":
                return self._diagnose()
            case _:
                raise ValueError(f"Unknown diagnostics tool: {tool_name}")

    def _diagnose(self) -> dict[str, Any]:
        self.conn.ensure_connected()
        app = self.conn.app

        report: dict[str, Any] = {"python": self._python_info(app)}
        report["catia"] = self._catia_info(app)
        report["catia"]["platform"] = self.conn.platform_label
        if self.conn.is_3dx:
            report["plm"] = self._plm_probe(app)
            report["factories"] = self._factory_probe()
        else:
            report["workbenches"] = self._workbench_probe()
            report["factories"] = self._factory_probe()
        report["perception"] = self._perception_info(self.conn)
        report["notes"] = self._notes(report)
        catia = report["catia"]
        release = catia.get("release")
        return operation_result(
            tool="catia_diagnose",
            ok=True,
            code="OK",
            message=(
                f"{catia['platform']}"
                + (f" R{release}" if release is not None else "")
                + f": {len(report['notes'])} note(s). " + report["notes"][0]
            ),
            data=report,
            modified=False,
        )

    @staticmethod
    def _perception_info(conn: Any = None) -> dict[str, Any]:
        """What catia_get_ui_state / catia_screenshot can do on this host.
        Win32 only: no COM call. A mock session (CATIA_MCP_MOCK, or `conn`
        attached to a mock Application) is never probed: the windows found
        would belong to a real CATIA on the same machine."""
        info: dict[str, Any] = {}
        try:
            from catia_mcp import mock, winutil

            if mock.enabled() or (conn is not None and mock.is_mock(conn)):
                return {
                    "window_inspection": False,
                    "window_inspection_reason": winutil.MOCK_REASON,
                    "ui_blocked": None,
                    "open_dialogs": [],
                }
            state = winutil.ui_state()
            info["window_inspection"] = state["supported"]
            if not state["supported"]:
                info["window_inspection_reason"] = state.get("reason")
            info["ui_blocked"] = state["blocked"]
            info["open_dialogs"] = [
                {"title": d["title"], "modal": d.get("modal"),
                 "buttons": [b["label"] for b in d.get("buttons", [])]}
                for d in state["dialogs"]
            ]
            rules, rejected = winutil.env_rules()
            info["dialog_allowlist"] = [r.describe() for r in winutil.builtin_rules() + rules]
            if rejected:
                info["dialog_allowlist_rejected"] = rejected
        except Exception as e:  # noqa: BLE001 -- a diagnosis reports, it does not fail
            info["window_inspection"] = False
            info["window_inspection_reason"] = str(e)
        try:
            info["pillow_version"] = importlib.metadata.version("Pillow")
        except Exception:  # noqa: BLE001 -- optional dependency
            info["pillow_version"] = None
        return info

    def _python_info(self, app: Any) -> dict[str, Any]:
        info: dict[str, Any] = {
            "python_version": sys.version.split()[0],
            "com_binding": type(app).__name__,
        }
        try:
            # The distribution metadata carries the real release (e.g. "311");
            # win32com.__build__ is often missing and read as the fallback.
            info["pywin32_version"] = importlib.metadata.version("pywin32")
        except Exception:
            pass
        try:
            from catia_mcp import paths

            info["state_dir"] = str(paths.state_dir())
            info["log_path"] = str(paths.log_path())
        except Exception as e:
            info["log_path"] = f"unavailable: {e}"
        try:
            import win32com

            info["pywin32_build"] = getattr(
                win32com, "__build__", info.get("pywin32_version", "unknown")
            )
            gen_path = getattr(win32com, "__gen_path__", None)
            if gen_path:
                info["gen_py_cache"] = gen_path
                try:
                    info["gen_py_entries"] = len(os.listdir(gen_path))
                except Exception:
                    pass
        except Exception:
            info["pywin32_build"] = "unavailable"
        return info

    def _catia_info(self, app: Any) -> dict[str, Any]:
        info: dict[str, Any] = {}
        try:
            info["caption"] = app.Caption
        except Exception:
            pass
        try:
            conf = app.SystemConfiguration
            info["version"] = conf.Version
            info["release"] = conf.Release
            info["service_pack"] = conf.ServicePack
        except Exception as e:
            info["system_configuration_error"] = str(e)
        try:
            info["full_name"] = app.FullName
        except Exception:
            pass
        return info

    def _workbench_probe(self) -> dict[str, str]:
        # GetWorkbench is a Document method in the V5 automation model, so
        # probing needs an open document. SPAWorkbench is what the
        # measurement tools rely on. Note that "PartDesign" is NOT a valid
        # GetWorkbench id: Part Design is reached through Part.ShapeFactory,
        # so a GetWorkbench("PartDesign") failure proves nothing.
        try:
            doc = self.conn.active_document
        except Exception:
            doc = None
        if doc is None:
            return {
                "skipped": (
                    "No active document. Open or create one, then run "
                    "catia_diagnose again to probe workbenches."
                )
            }
        probes = {}
        for wb in ("SPAWorkbench",):
            try:
                doc.GetWorkbench(wb)
                probes[wb] = "available"
            except Exception as e:
                probes[wb] = f"unavailable: {e}"
        return probes

    def _plm_probe(self, app: Any) -> dict[str, Any]:
        probe: dict[str, Any] = {}
        services = {}
        for name in _SESSION_SERVICES_3DX:
            try:
                services[name] = "available" if app.GetSessionService(name) is not None else "none"
            except Exception as e:
                services[name] = f"unavailable: {e}"
        probe["session_services"] = services
        try:
            editor = app.ActiveEditor
        except Exception:
            editor = None
        if editor is None:
            probe["editor"] = "No active editor: create or open content, then re-run."
            return probe
        obj = safe_get(editor, "ActiveObject")
        probe["active_object"] = self.conn.classify(obj)
        editor_services = {}
        for name in _EDITOR_SERVICES_3DX:
            try:
                editor_services[name] = "available" if editor.GetService(name) is not None else "none"
            except Exception as e:
                editor_services[name] = f"unavailable: {e}"
        probe["editor_services"] = editor_services
        try:
            measure_service = editor.GetService("MeasurableService")
            enum = find_enum([measure_service, app], "CATMeasurableType")
            probe["CATMeasurableType"] = enum or "not found in the type library"
        except Exception as e:
            probe["CATMeasurableType"] = f"unavailable: {e}"
        return probe

    def _factory_probe(self) -> dict[str, Any]:
        result: dict[str, Any] = {}

        doc = None
        part = None
        try:
            doc = self.conn.active_document
            part = self.conn.get_active_part()
        except Exception:
            pass
        if part is None:
            result["skipped"] = (
                "No active Part. Create or open a Part (V5 CATPart, 3DEXPERIENCE 3D "
                "Part or 3D Shape), then run catia_diagnose again to probe the factories."
            )
            return result

        result["shape_factory"] = self._probe_methods(
            part, "ShapeFactory", _SHAPE_FACTORY_METHODS
        )
        result["hybrid_shape_factory"] = self._probe_methods(
            part, "HybridShapeFactory", _HYBRID_SHAPE_FACTORY_METHODS
        )
        if not self.conn.is_3dx:
            result["measurable"] = self._measurable_probe(doc, part)
        return result

    def _measurable_probe(self, doc: Any, part: Any) -> dict[str, Any]:
        # Old releases miss parts of the Measurable API (field-confirmed on
        # V5R20: GetBoundingBox, GetInertia and minimum distance are absent
        # while Volume/Area/GetCOG work). Probe method-name resolution only;
        # Volume/Area are properties, so reading them would invoke a
        # measurement and is deliberately not done here.
        probe: dict[str, Any] = {}
        try:
            try:
                spa = doc.GetWorkbench("SPAWorkbench")
            except AttributeError:
                spa = self.conn.app.GetWorkbench("SPAWorkbench")
            body = part.Bodies.Item(1)
            ref = part.CreateReferenceFromObject(body)
            measurable = spa.GetMeasurable(ref)
        except Exception as e:
            probe["measurable"] = f"unavailable: {e}"
            return probe
        probe["measurable"] = "available"
        missing = []
        exposed = []
        for m in ("GetCOG", "GetBoundingBox", "GetInertia", "GetMinimumDistance"):
            try:
                getattr(measurable, m)
                exposed.append(m)
            except AttributeError:
                missing.append(m)
            except Exception:
                exposed.append(m)
        probe["exposed_methods"] = exposed
        probe["missing_methods"] = missing
        return probe

    def _probe_methods(
        self, part: Any, factory_attr: str, methods: list[str]
    ) -> dict[str, Any]:
        probe: dict[str, Any] = {}
        try:
            factory = getattr(part, factory_attr)
        except Exception as e:
            probe["factory"] = f"unavailable: {e}"
            return probe

        probe["factory"] = "available"
        exposed: list[str] = []
        missing: list[str] = []
        errored: dict[str, str] = {}
        for m in methods:
            # getattr resolution mirrors how the real tools reach these
            # methods under late-bound dispatch (it does not invoke them).
            try:
                getattr(factory, m)
                exposed.append(m)
            except AttributeError:
                missing.append(m)
            except Exception as e:
                errored[m] = str(e)
        probe["exposed_methods"] = exposed
        probe["missing_methods"] = missing
        if errored:
            probe["errored_methods"] = errored
        return probe

    def _notes(self, report: dict[str, Any]) -> list[str]:
        notes: list[str] = []
        factories = report.get("factories", {})
        labels = {
            "shape_factory": ("ShapeFactory", "Part Design (MD2/PD1 level)"),
            "hybrid_shape_factory": (
                "HybridShapeFactory",
                "Generative Shape Design (GS1/GSD level)",
            ),
        }
        for key, (name, lic) in labels.items():
            probe = factories.get(key, {})
            status = probe.get("factory", "")
            if status.startswith("unavailable"):
                notes.append(
                    f"{name} itself is not reachable on this installation "
                    f"({status}). The corresponding tools will fail."
                )
            elif probe.get("missing_methods"):
                notes.append(
                    f"{name} exists but some creation methods did not "
                    "resolve. Field-confirmed first suspect: a stale "
                    "pywin32 gen_py cache (close CATIA and the server, "
                    "delete the %TEMP%\\gen_py folder, restart, re-run "
                    "catia_diagnose). Otherwise the " + lic + " license "
                    "may not be active right now (floating licenses come "
                    "and go during the day) or the release predates the "
                    "API. Check Tools > Options > Licensing and compare "
                    "two catia_diagnose runs."
                )
            if probe.get("errored_methods"):
                notes.append(
                    f"Some {name} probes errored (neither exposed nor "
                    "cleanly missing); include this report in a GitHub "
                    "issue."
                )
        meas = factories.get("measurable", {})
        if meas.get("missing_methods"):
            missing = ", ".join(meas["missing_methods"])
            notes.append(
                "The Measurable API lacks " + missing + " on this release "
                "(known on V5R20). The corresponding measurement tools "
                "will return UNSUPPORTED_CAPABILITY; volume, area and "
                "center of gravity still work."
            )
        wb = report.get("workbenches", {})
        for wb_name, status in wb.items():
            if wb_name != "skipped" and str(status).startswith("unavailable"):
                notes.append(
                    f"{wb_name} is unavailable; measurement tools "
                    "(distance, inertia, bounding box) will fail."
                )
        plm = report.get("plm")
        if plm:
            for name, status in plm.get("session_services", {}).items():
                if str(status).startswith("unavailable"):
                    notes.append(
                        f"Session service {name} is unavailable: the matching tools "
                        "(new/open/save/search) will fail. Check that you are logged in "
                        "to the platform."
                    )
            for name, status in plm.get("editor_services", {}).items():
                if name in ("MeasurableService", "InertiaService") and str(status).startswith("unavailable"):
                    notes.append(f"{name} is unavailable for the active object: measurement tools will fail.")
            notes.append(
                "3DEXPERIENCE: creating a 3D Part or Physical Product from automation "
                "needs an extra licence/role on many sites (3D Shape and Drawing always "
                "work); STEP export needs the exchange licence. The full automation "
                "reference is DSYAutomation.chm in win_b64\\code\\bin of the "
                "installation; catia_inspect_api reads the same API live."
            )
        release = report.get("catia", {}).get("release")
        if isinstance(release, int) and release < 26 and not self.conn.is_3dx:
            notes.append(
                f"CATIA release R{release} is older than the project's "
                "tested baseline (R2016 = R26). Core document/sketch/GSD "
                "tools are known to work on V5R20, but expect gaps; please "
                "report your results in a GitHub issue."
            )
        if not notes:
            notes.append("No compatibility concern detected by the probes.")
        return notes
