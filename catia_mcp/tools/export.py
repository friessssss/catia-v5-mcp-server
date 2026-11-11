"""Export tools for CATIA V5 and CATIA 3DEXPERIENCE.

Export to STEP, IGES, STL, 3DXML, and other formats.
Also includes screenshot capture and view control, which use the
Window/Viewer API shared by both platforms.

3DEXPERIENCE content lives in the database, not in documents, and its
automation API documents no file export for it (DSYAutomation.chm R428 has
no ExportData). catia_export tries Document.ExportData where the
installation still exposes a compatibility document; when there is none, or
CATIA refuses the call (live-observed on R428 SP6 for a 3D Shape), it
reports UNSUPPORTED_CAPABILITY with the manual route. On both platforms an
export only succeeds once the output file is verified on disk.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import os
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from mcp.types import CallToolResult, ImageContent, TextContent

from catia_mcp import winutil
from catia_mcp.automation import call_fill_array, name_exists, safe_get
from catia_mcp.connection import CATIAConnection
from catia_mcp.errors import CATIAToolError, InvalidArgument, UnsupportedCapability
from catia_mcp.paths import state_dir
from catia_mcp.results import operation_result

_MANUAL_EXPORT_3DX = (
    "Use CATIA's Export command (Action bar / 3DEXPERIENCE menu > Export, STEP needs "
    "the exchange licence, e.g. ST1). catia_screenshot works on 3DEXPERIENCE."
)

# CATIA export format identifiers
FORMAT_MAP = {
    "step": "stp",
    "stp": "stp",
    "iges": "igs",
    "igs": "igs",
    "stl": "stl",
    "3dxml": "3dxml",
    "wrl": "wrl",
    "vrml": "wrl",
    "pdf": "pdf",
    "cgr": "cgr",
}


# CatCaptureFormat: 2 = TIFF, 4 = BMP, 5 = JPEG (no PNG in CATIA V5).
_CAPTURE_FORMATS = {".jpg": 5, ".jpeg": 5, ".bmp": 4, ".tif": 2, ".tiff": 2}
_KEEP_CAPTURES = 50

# Field report 2026-11-04: after a scripted Viewpoint2D zoom, fit=false
# captures came back byte-identical three times while the drawing had
# changed. There is no fixed settle sleep any more: the viewer is refreshed
# (Viewer.Update, RefreshDisplay toggle; UNVERIFIED live as a cure) and the
# capture is taken at once. Only when the bytes equal the previous capture
# is it refreshed and recaptured, once per entry of the tuple below after
# waiting that long, stopping at the first image that differs. One retry
# after 1 s is the recipe the field report was written against.
_STALE_RETRY_WAITS_S: tuple[float, ...] = (1.0,)
# How long CaptureToFile's output may take to appear on disk before the
# capture counts as failed (polled, not slept).
_FILE_WAIT_S = 0.5
_SIZE_MIN, _SIZE_MAX = 32, 4096

Vec = tuple[float, float, float]


def _norm(v: Any) -> Vec:
    try:
        x, y, z = (float(c) for c in v)
    except Exception as e:
        raise InvalidArgument(f"A direction must be three numbers [x, y, z], got {v!r}") from e
    length = math.sqrt(x * x + y * y + z * z)
    if length < 1e-9:
        raise InvalidArgument("A direction vector must not be zero.")
    return (x / length, y / length, z / length)


def _dot(a: Vec, b: Vec) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def orthogonal_up(sight: Vec, up: Any = None) -> Vec:
    """`up` projected onto the plane normal to `sight` (Gram-Schmidt).
    Default up is +Z, or +Y when looking along Z."""
    s = _norm(sight)
    if up is None:
        up = (0.0, 0.0, 1.0) if abs(s[2]) < 0.999 else (0.0, 1.0, 0.0)
    u = _norm(up)
    d = _dot(u, s)
    projected = (u[0] - d * s[0], u[1] - d * s[1], u[2] - d * s[2])
    if math.sqrt(_dot(projected, projected)) < 1e-6:
        raise InvalidArgument("The up vector must not be parallel to the sight direction.")
    return _norm(projected)


def _clean(v: Vec) -> Vec:
    return tuple(0.0 if abs(c) < 1e-12 else round(c, 12) for c in v)  # type: ignore[return-value]


def _build_presets() -> dict[str, tuple[Vec, Vec]]:
    # CATIA is Z-up. A view looks along `sight`; the camera sits at -sight.
    # front: camera at -Y looking +Y. These vectors follow the usual Z-up
    # convention and still need live confirmation against CATIA's own view
    # toolbar buttons (CATIA's Front button may look along X instead).
    presets: dict[str, tuple[Vec, Vec]] = {
        "front": ((0.0, 1.0, 0.0), (0.0, 0.0, 1.0)),
        "back": ((0.0, -1.0, 0.0), (0.0, 0.0, 1.0)),
        "left": ((1.0, 0.0, 0.0), (0.0, 0.0, 1.0)),
        "right": ((-1.0, 0.0, 0.0), (0.0, 0.0, 1.0)),
        "top": ((0.0, 0.0, -1.0), (0.0, 1.0, 0.0)),
        "bottom": ((0.0, 0.0, 1.0), (0.0, -1.0, 0.0)),
    }
    iso = _norm((-1, -1, -1))
    presets["isometric"] = (iso, orthogonal_up(iso))
    # Corner isometrics: the camera sits at the named corner and looks at
    # the origin. Camera x: right = +X; y: front = -Y; z: top = +Z.
    for fb, cy in (("front", -1), ("back", 1)):
        for lr, cx in (("left", -1), ("right", 1)):
            for tb, cz in (("top", 1), ("bottom", -1)):
                sight = _norm((-cx, -cy, -cz))
                presets[f"iso_{fb}_{lr}_{tb}"] = (sight, orthogonal_up(sight))
    return {name: (_clean(s), _clean(u)) for name, (s, u) in presets.items()}


VIEW_PRESETS: dict[str, tuple[Vec, Vec]] = _build_presets()


def resolve_view(view: str | None, sight: Any, up: Any) -> tuple[str, Vec, Vec]:
    """(label, sight, up) from a preset name or explicit vectors."""
    if sight is not None:
        s = _norm(sight)
        return "custom", _clean(s), _clean(orthogonal_up(s, up))
    if view is None:
        raise InvalidArgument("Pass a 'view' preset or an explicit 'sight' vector.")
    if view not in VIEW_PRESETS:
        raise InvalidArgument(
            f"Unknown view '{view}'. Presets: {', '.join(VIEW_PRESETS)}"
        )
    s, u = VIEW_PRESETS[view]
    return view, s, u


def _fmt(v: Vec) -> str:
    return "(" + ", ".join(f"{c:.3g}" for c in v) + ")"


def _int_arg(arguments: dict[str, Any], name: str, default: int, lo: int, hi: int) -> int:
    value = arguments.get(name)
    if value is None:
        return default
    try:
        number = int(value)
    except (TypeError, ValueError) as e:
        raise InvalidArgument(f"{name} must be an integer, got {value!r}.") from e
    if not lo <= number <= hi:
        raise InvalidArgument(f"{name} must be between {lo} and {hi}.")
    return number


def _pillow() -> Any:
    """PIL.Image when Pillow is installed (optional dependency), else None."""
    try:
        from PIL import Image  # type: ignore[import-not-found]
    except ImportError:
        return None
    return Image


def _captures_dir() -> Path:
    path = state_dir() / "captures"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _prune_captures(keep: int) -> None:
    """Keep only the newest default captures so the folder cannot grow forever."""
    try:
        files = sorted(
            (p for p in _captures_dir().glob("capture-*") if p.is_file()),
            key=lambda p: p.stat().st_mtime_ns,
            reverse=True,
        )
        for old in files[keep:]:
            old.unlink(missing_ok=True)
    except OSError:
        pass


def fit_box(size: tuple[int, int], width: int | None, height: int | None) -> tuple[int, int]:
    """Largest size with the image's aspect ratio that fits the requested
    width and/or height (either may be omitted). May be larger than the
    source: an explicit size is honoured by resampling."""
    source_w, source_h = max(1, int(size[0])), max(1, int(size[1]))
    scales = []
    if width:
        scales.append(width / source_w)
    if height:
        scales.append(height / source_h)
    scale = min(scales) if scales else 1.0
    return max(1, round(source_w * scale)), max(1, round(source_h * scale))


def _encode_image(
    path: Any, max_size: int, box: tuple[int | None, int | None] | None = None
) -> tuple[str, str, list[int] | None]:
    """(base64 data, mime type, [width, height] or None) for an image file
    (or a file-like object holding a PNG). With Pillow: resampled to fit
    `box` (width, height) when given, else downscaled to max_size. Without
    Pillow the bytes are returned unchanged (JPEG/PNG only)."""
    image_module = _pillow()
    is_png = not isinstance(path, Path) or path.suffix.lower() == ".png"
    if image_module is None:
        mime = "image/png" if is_png else "image/jpeg"
        raw = path.read_bytes() if isinstance(path, Path) else path.getvalue()
        return base64.b64encode(raw).decode("ascii"), mime, None
    with image_module.open(path) as img:
        img = img.convert("RGB")
        if box and (box[0] or box[1]):
            img = img.resize(fit_box(img.size, box[0], box[1]))
        else:
            img.thumbnail((max_size, max_size))
        buf = io.BytesIO()
        if is_png:
            img.save(buf, format="PNG", optimize=True)
            mime = "image/png"
        else:
            img.save(buf, format="JPEG", quality=85)
            mime = "image/jpeg"
        return base64.b64encode(buf.getvalue()).decode("ascii"), mime, list(img.size)


def image_result(envelope: dict[str, Any], images: list[Any]) -> CallToolResult:
    """An envelope plus image blocks as one tool result: the JSON text block
    first (the server re-stamps it), then the images."""
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(envelope, ensure_ascii=False)), *images],
        structuredContent=envelope,
        isError=envelope.get("ok") is not True,
    )


class ScreenshotResult(CallToolResult):
    """catia_screenshot's result: the envelope as structuredContent, with
    the JSON text block first and the image after it.

    Before 0.4.0 the tool returned a bare list [image, text] whose text was
    the flat capture facts. In-process callers written against that (the
    smoke scripts, older tests) index the result, so indexing still answers
    with that list view: result[0] is the image (when returned) and
    result[-1] a text block holding data plus warnings. The wire content is
    not affected."""

    def _legacy(self) -> list[Any]:
        envelope = self.structuredContent or {}
        info = dict(envelope.get("data") or {})
        if envelope.get("warnings"):
            info["warnings"] = list(envelope["warnings"])
        images = [block for block in self.content if isinstance(block, ImageContent)]
        return [*images, TextContent(type="text", text=json.dumps(info))]

    def __getitem__(self, index: Any) -> Any:
        return self._legacy()[index]

    def __len__(self) -> int:
        return len(self._legacy())


def window_image(
    max_size: int = 1600,
    box: tuple[int | None, int | None] | None = None,
    save_to: Path | None = None,
) -> tuple[ImageContent, dict[str, Any]]:
    """PNG of the whole CATIA window with its dialogs (Win32 PrintWindow /
    BitBlt, no COM call), as an image block plus facts about it. Raises
    UnsupportedCapability off Windows. UNVALIDATED LIVE."""
    shot = winutil.capture_catia_window()
    png = winutil.bgra_to_png(shot["width"], shot["height"], shot["bgra"])
    if save_to is not None:
        save_to.write_bytes(png)
    data, mime, size = _encode_image(io.BytesIO(png), max_size, box)
    info: dict[str, Any] = {
        "captured_size": [shot["width"], shot["height"]],
        "windows": shot["windows"],
        "capture_methods": shot["methods"],
        "returned_image": {"mime_type": mime, "size": size or [shot["width"], shot["height"]]},
    }
    if shot["skipped"]:
        info["windows_not_captured"] = shot["skipped"]
    return ImageContent(type="image", data=data, mimeType=mime), info


class ExportTools:
    """Tools for exporting CATIA data to external formats."""

    CORE = ("catia_screenshot", "catia_set_view")
    # mode='window' needs no CATIA connection; mode='viewer' attaches itself.
    NO_AUTO_CONNECT = ("catia_screenshot",)
    # They move the camera or write an image file, never CATIA content.
    GUARD_EXEMPT = ("catia_export", "catia_screenshot", "catia_set_view", "catia_fit_all")
    # Looking at CATIA must stay possible while the session is latched.
    HEALTH_EXEMPT = ("catia_screenshot", "catia_set_view", "catia_fit_all")

    def __init__(self, connection: CATIAConnection) -> None:
        self.conn = connection
        # SHA-256 of the previous capture of this server session, to catch
        # a stale viewer (an image byte-identical to the last one).
        self._last_capture_digest: str | None = None

    def get_tool_definitions(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "catia_export",
                "description": (
                    "Export the active document to a file. "
                    "Supported formats: STEP (.stp), IGES (.igs), STL (.stl), "
                    "3DXML (.3dxml), VRML (.wrl), PDF (2D drawings). Succeeds only "
                    "when the file is verified on disk. On 3DEXPERIENCE this works "
                    "only where the installation exposes a document whose ExportData "
                    "CATIA accepts; otherwise it fails with UNSUPPORTED_CAPABILITY "
                    "and CATIA's Export command is the route (needs the exchange "
                    "licence, e.g. ST1 for STEP)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "file_path": {
                            "type": "string",
                            "description": (
                                "Output file path. The format is determined by the extension. "
                                "Example: 'C:/export/my_part.stp'"
                            ),
                        },
                        "format": {
                            "type": "string",
                            "description": (
                                "Export format (optional if file extension is provided). "
                                "One of: step, iges, stl, 3dxml, vrml"
                            ),
                            "enum": ["step", "iges", "stl", "3dxml", "vrml"],
                        },
                    },
                    "required": ["file_path"],
                    "additionalProperties": False,
                },
                "annotations": {
                    "title": "Export the active document to a file",
                    "readOnlyHint": False,
                    "destructiveHint": False,
                    "idempotentHint": True,
                    "openWorldHint": False,
                },
            },
            {
                "name": "catia_screenshot",
                "description": (
                    "Take a picture of CATIA and return it to you as an image. "
                    "mode='viewer' (default) captures the active 3D or drawing view: "
                    "optionally orient it first ('view', same presets as "
                    "catia_set_view) and fit all geometry ('fit', default true). "
                    "restore_camera (default true) puts the user's camera back after "
                    "the capture, so looking does not disturb their view; pass false to "
                    "leave the view as captured. mode='window' captures the whole CATIA "
                    "window with its dialogs and panels through Windows itself "
                    "(PrintWindow/BitBlt, no CATIA call, Windows only: "
                    "UNSUPPORTED_CAPABILITY elsewhere); it takes no view/fit/origin/zoom. "
                    "width / height (32-4096 px) set the size of the returned image: "
                    "CATIA captures at the viewer's pixel size, so the picture is "
                    "resampled to fit inside the box, aspect ratio kept (needs Pillow; "
                    "without it the native size is returned with a warning). Without "
                    "them the image is only downscaled to max_size. file_path is "
                    "optional (default: a fresh file in the server's captures folder); "
                    "its extension picks the format: .jpg, .bmp, .tif, or .png (viewer "
                    "PNG needs Pillow, else .jpg; window mode always writes .png). The "
                    "file on disk keeps the captured size. Fails if no new file appears "
                    "on disk. With fit=false a capture byte-identical to the previous "
                    "one is retried after another refresh and flagged 'possibly_stale' "
                    "if still identical. For drawings (2D viewers), 'origin' [x, y] and "
                    "'zoom' set the 2D viewpoint before capture (fit then defaults to "
                    "false). The result's data reports path, bytes, returned_image "
                    "size, camera_restored and warnings."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "mode": {
                            "type": "string",
                            "enum": ["viewer", "window"],
                            "default": "viewer",
                            "description": (
                                "'viewer': the active view (CATIA's own capture). "
                                "'window': the whole CATIA window including dialogs "
                                "(Windows only)."
                            ),
                        },
                        "width": {
                            "type": "integer",
                            "minimum": _SIZE_MIN,
                            "maximum": _SIZE_MAX,
                            "description": "Width in px of the returned image (aspect ratio kept).",
                        },
                        "height": {
                            "type": "integer",
                            "minimum": _SIZE_MIN,
                            "maximum": _SIZE_MAX,
                            "description": "Height in px of the returned image (aspect ratio kept).",
                        },
                        "restore_camera": {
                            "type": "boolean",
                            "default": True,
                            "description": (
                                "Put the camera back after a capture that changed it "
                                "(view, fit, origin, zoom). Default true."
                            ),
                        },
                        "file_path": {
                            "type": "string",
                            "description": (
                                "Optional output path, e.g. 'C:/shots/part.jpg'. "
                                "Default: <state dir>/captures/capture-<time>.jpg"
                            ),
                        },
                        "view": {
                            "type": "string",
                            "description": "Optional view preset applied before capture",
                            "enum": list(VIEW_PRESETS),
                        },
                        "fit": {
                            "type": "boolean",
                            "description": (
                                "Fit all geometry before capture (default true; false "
                                "when origin or zoom is given)"
                            ),
                            "default": True,
                        },
                        "origin": {
                            "type": "array",
                            "items": {"type": "number"},
                            "minItems": 2,
                            "maxItems": 2,
                            "description": (
                                "2D viewers only (drawings): viewpoint origin [x, y] in "
                                "sheet mm, set with Viewpoint2D.PutOrigin before capture"
                            ),
                        },
                        "zoom": {
                            "type": "number",
                            "exclusiveMinimum": 0,
                            "description": (
                                "2D viewers only (drawings): Viewpoint2D.Zoom set before "
                                "capture"
                            ),
                        },
                        "return_image": {
                            "type": "boolean",
                            "description": (
                                "Return the image content (default true). False returns "
                                "only the path and size."
                            ),
                            "default": True,
                        },
                        "max_size": {
                            "type": "integer",
                            "description": (
                                "Longest side in px of the returned image (default 1280; "
                                "applied only when Pillow is installed). The file on disk "
                                "is never resized."
                            ),
                            "default": 1280,
                            "minimum": 64,
                            "maximum": 4096,
                        },
                    },
                    "additionalProperties": False,
                },
                "annotations": {
                    "title": "Screenshot CATIA",
                    "readOnlyHint": True,
                    "destructiveHint": False,
                    "idempotentHint": True,
                    "openWorldHint": False,
                },
            },
            {
                "name": "catia_set_view",
                "description": (
                    "Orient the 3D view (CATIA is Z-up). Presets: front, back, left, "
                    "right, top, bottom, isometric and the 8 corner isometrics "
                    "iso_<front|back>_<left|right>_<top|bottom>. Or pass explicit "
                    "'sight' (look direction) and optional 'up' vectors. Fits all "
                    "geometry unless fit=false. Use catia_screenshot with 'view' to "
                    "orient and look in one call."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "view": {
                            "type": "string",
                            "description": "View preset",
                            "enum": list(VIEW_PRESETS),
                        },
                        "sight": {
                            "type": "array",
                            "items": {"type": "number"},
                            "minItems": 3,
                            "maxItems": 3,
                            "description": "Explicit sight direction [x, y, z] (overrides view)",
                        },
                        "up": {
                            "type": "array",
                            "items": {"type": "number"},
                            "minItems": 3,
                            "maxItems": 3,
                            "description": (
                                "Explicit up direction; made orthogonal to sight. "
                                "Default: +Z (or +Y when looking along Z)"
                            ),
                        },
                        "fit": {
                            "type": "boolean",
                            "description": "Fit all geometry after orienting (default true)",
                            "default": True,
                        },
                    },
                    "additionalProperties": False,
                },
                "annotations": {
                    "title": "Set the CATIA view orientation",
                    "readOnlyHint": False,
                    "destructiveHint": False,
                    "idempotentHint": True,
                    "openWorldHint": False,
                },
            },
            {
                "name": "catia_fit_all",
                "description": (
                    "Fit all geometry in the current 3D view (zoom to fit). Changes the "
                    "user's camera, never the model."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                "annotations": {
                    "title": "Zoom the CATIA view to fit",
                    "readOnlyHint": False,
                    "destructiveHint": False,
                    "idempotentHint": True,
                    "openWorldHint": False,
                },
            },
        ]

    def execute(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        match tool_name:
            case "catia_export":
                return self._export(arguments["file_path"], arguments.get("format"))
            case "catia_screenshot":
                return self._screenshot(arguments)
            case "catia_set_view":
                return self._set_view_tool(arguments)
            case "catia_fit_all":
                return self._fit_all()
            case _:
                raise ValueError(f"Unknown export tool: {tool_name}")

    def _export_target(self) -> Any:
        if not self.conn.is_3dx:
            return self.conn.active_document
        app = self.conn.app
        doc = safe_get(app, "ActiveDocument") if name_exists(app, "ActiveDocument") else None
        if doc is not None and name_exists(doc, "ExportData"):
            return doc
        raise UnsupportedCapability(
            "3DEXPERIENCE automation exposes no file export for database content on "
            "this installation (no document with ExportData). " + _MANUAL_EXPORT_3DX
        )

    def _export(self, file_path: str, fmt: str | None = None) -> str:
        self.conn.ensure_connected()
        doc = self._export_target()

        # Determine format from extension if not specified
        if fmt is None:
            ext = os.path.splitext(file_path)[1].lstrip(".").lower()
            fmt = ext

        fmt_key = fmt.lower()
        if fmt_key not in FORMAT_MAP:
            supported = ", ".join(sorted(set(FORMAT_MAP.keys())))
            raise ValueError(
                f"Unsupported export format: '{fmt}'. Supported: {supported}"
            )

        # Ensure output directory exists
        output_dir = os.path.dirname(file_path)
        if output_dir and not os.path.exists(output_dir):
            os.makedirs(output_dir, exist_ok=True)

        # An overwritten file must be rewritten, not merely present.
        before = os.path.getmtime(file_path) if os.path.exists(file_path) else None

        try:
            doc.ExportData(file_path, FORMAT_MAP[fmt_key])
        except Exception as e:
            if not self.conn.is_3dx:
                raise
            raise UnsupportedCapability(
                f"CATIA refused ExportData ({e}). The 3DEXPERIENCE automation reference "
                "documents no file export for database content. " + _MANUAL_EXPORT_3DX
            ) from e

        if not os.path.exists(file_path) or (
            before is not None and os.path.getmtime(file_path) <= before
        ):
            raise CATIAToolError(
                f"ExportData returned without error but wrote no file at {file_path}. "
                "Check the format licence and the path, then retry."
            )

        size_bytes = os.path.getsize(file_path)
        if size_bytes > 1024 * 1024:
            size_info = f" ({size_bytes / (1024*1024):.1f} MB)"
        elif size_bytes > 1024:
            size_info = f" ({size_bytes / 1024:.1f} KB)"
        else:
            size_info = f" ({size_bytes} bytes)"

        return f"Exported to {file_path}{size_info} (format: {fmt_key.upper()})"

    # ── View and capture ──

    def _viewer(self) -> Any:
        self.conn.ensure_connected()
        try:
            return self.conn.active_window.ActiveViewer
        except Exception as e:
            raise CATIAToolError(
                f"CATIA has no active 3D viewer ({e}). Open or activate a part, "
                "product or 3D editor window first."
            ) from e

    @staticmethod
    def _apply_view(viewer: Any, sight: Vec, up: Vec) -> None:
        viewpoint = viewer.Viewpoint3D
        viewpoint.PutSightDirection(list(sight))
        viewpoint.PutUpDirection(list(up))

    def _set_view_tool(self, arguments: dict[str, Any]) -> str:
        label, sight, up = resolve_view(
            arguments.get("view"), arguments.get("sight"), arguments.get("up")
        )
        viewer = self._viewer()
        self._apply_view(viewer, sight, up)
        if arguments.get("fit", True):
            viewer.Reframe()
        return (
            f"View set to: {label} (sight {_fmt(sight)}, up {_fmt(up)}). "
            "Verify with catia_screenshot."
        )

    def _refresh(self, viewer: Any) -> list[str]:
        """Force a redraw before capturing; returns what was done.

        Viewer.Update is documented on V5 Viewer; the RefreshDisplay toggle
        (Application property) re-enables display refresh. Both are best
        effort and UNVERIFIED as a cure for stale captures on R428."""
        done: list[str] = []
        if name_exists(viewer, "Update"):
            try:
                viewer.Update()
                done.append("Viewer.Update")
            except Exception:  # noqa: BLE001, S110 -- redraw is best effort
                pass
        app = self.conn.app
        if app is not None and name_exists(app, "RefreshDisplay"):
            toggled = False
            try:
                app.RefreshDisplay = False
                toggled = True
            except Exception:  # noqa: BLE001, S110 -- redraw is best effort
                pass
            finally:
                # Never leave display refresh off, whatever happened above:
                # the capture (and the user's session) needs it on.
                try:
                    app.RefreshDisplay = True
                except Exception:  # noqa: BLE001
                    toggled = False
                    done.append("RefreshDisplay could not be re-enabled")
            if toggled:
                done.append("RefreshDisplay toggled")
        return done

    # ── Camera save / restore ──

    def _save_camera(self, viewer: Any) -> dict[str, Any] | None:
        """The viewer's camera, or None when it cannot be read. The Get*
        methods fill ByRef arrays, so they go through CATIA's script engine.
        UNVALIDATED LIVE (Viewpoint3D.GetSightDirection / GetUpDirection /
        GetOrigin, Viewpoint2D.GetOrigin are the V5-documented members)."""
        app = self.conn.app
        try:
            if name_exists(viewer, "Viewpoint3D"):
                viewpoint = viewer.Viewpoint3D
                return {
                    "kind": "3d",
                    "viewpoint": viewpoint,
                    "sight": call_fill_array(app, viewpoint, "GetSightDirection", 3),
                    "up": call_fill_array(app, viewpoint, "GetUpDirection", 3),
                    "origin": call_fill_array(app, viewpoint, "GetOrigin", 3),
                    "zoom": safe_get(viewpoint, "Zoom"),
                    "focus": safe_get(viewpoint, "FocusDistance"),
                }
            if name_exists(viewer, "Viewpoint2D"):
                viewpoint = viewer.Viewpoint2D
                return {
                    "kind": "2d",
                    "viewpoint": viewpoint,
                    "origin": call_fill_array(app, viewpoint, "GetOrigin", 2),
                    "zoom": safe_get(viewpoint, "Zoom"),
                }
        except Exception:  # noqa: BLE001 -- reported as "camera not restored"
            return None
        return None

    def _restore_camera(self, viewer: Any, camera: dict[str, Any]) -> bool:
        viewpoint = camera["viewpoint"]
        try:
            if camera["kind"] == "3d":
                viewpoint.PutSightDirection(list(camera["sight"]))
                viewpoint.PutUpDirection(list(camera["up"]))
                viewpoint.PutOrigin(list(camera["origin"]))
                if isinstance(camera.get("focus"), (int, float)):
                    viewpoint.FocusDistance = camera["focus"]
            else:
                viewpoint.PutOrigin(list(camera["origin"]))
            if isinstance(camera.get("zoom"), (int, float)):
                viewpoint.Zoom = camera["zoom"]
            if name_exists(viewer, "Update"):
                viewer.Update()
        except Exception:  # noqa: BLE001 -- reported in the result
            return False
        return True

    @staticmethod
    def _apply_2d(viewer: Any, origin: Any, zoom: Any) -> dict[str, Any]:
        """Field-proven on R428 SP6 (field report 2026-11-04):
        ActiveWindow.ActiveViewer.Viewpoint2D.PutOrigin([x, y]) and .Zoom."""
        viewpoint = safe_get(viewer, "Viewpoint2D") if name_exists(viewer, "Viewpoint2D") else None
        if viewpoint is None:
            raise UnsupportedCapability(
                "origin/zoom apply to 2D viewers only (drawing windows); the active "
                "viewer has no Viewpoint2D. For 3D views use 'view' and 'fit'."
            )
        applied: dict[str, Any] = {}
        if origin is not None:
            viewpoint.PutOrigin([float(origin[0]), float(origin[1])])
            applied["origin"] = [float(origin[0]), float(origin[1])]
        if zoom is not None:
            viewpoint.Zoom = float(zoom)
            read = safe_get(viewpoint, "Zoom")
            applied["zoom"] = float(read) if isinstance(read, (int, float)) else float(zoom)
        return applied

    @staticmethod
    def _parse_2d(arguments: dict[str, Any]) -> tuple[Any, Any]:
        origin = arguments.get("origin")
        zoom = arguments.get("zoom")
        if origin is not None:
            try:
                ok = len(origin) == 2 and all(math.isfinite(float(v)) for v in origin)
            except (TypeError, ValueError):
                ok = False
            if not ok:
                raise InvalidArgument("origin must be [x, y] (two finite numbers).")
        if zoom is not None:
            try:
                ok = math.isfinite(float(zoom)) and float(zoom) > 0
            except (TypeError, ValueError):
                ok = False
            if not ok:
                raise InvalidArgument("zoom must be a finite number greater than 0.")
        if (origin is not None or zoom is not None) and arguments.get("view"):
            raise InvalidArgument("'view' is a 3D preset; it cannot be combined with origin/zoom.")
        if (origin is not None or zoom is not None) and arguments.get("fit") is True:
            raise InvalidArgument(
                "fit=true would reframe and undo origin/zoom; omit fit or pass fit=false."
            )
        return origin, zoom

    @staticmethod
    def _digest(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def _capture_checked(self, viewer: Any, path: Path, fit: bool, info: dict[str, Any]) -> None:
        """Capture; with fit=false, when the bytes equal the previous capture
        of this session, refresh and recapture until the image differs or
        the retries are used up."""
        self._capture(viewer, path)
        digest = self._digest(path)
        if not fit and digest == self._last_capture_digest:
            info["recaptured"] = True
            for wait in _STALE_RETRY_WAITS_S:
                self._refresh(viewer)
                time.sleep(wait)
                self._capture(viewer, path)
                digest = self._digest(path)
                if digest != self._last_capture_digest:
                    break
            if digest == self._last_capture_digest:
                info["possibly_stale"] = True
                info.setdefault("warnings", []).append(
                    "Possibly stale: the image is byte-identical to the previous capture "
                    "even after a refresh and recapture. If the view changed since, "
                    "retry with fit=true (always current in field use)."
                )
        self._last_capture_digest = digest

    @staticmethod
    def _size_args(arguments: dict[str, Any]) -> tuple[int | None, int | None]:
        sizes: list[int | None] = []
        for name in ("width", "height"):
            value = arguments.get(name)
            if value is None:
                sizes.append(None)
                continue
            if isinstance(value, bool) or not isinstance(value, int):
                raise InvalidArgument(f"{name} must be an integer number of pixels.")
            if not _SIZE_MIN <= value <= _SIZE_MAX:
                raise InvalidArgument(f"{name} must be between {_SIZE_MIN} and {_SIZE_MAX}.")
            sizes.append(value)
        return sizes[0], sizes[1]

    def _screenshot(self, arguments: dict[str, Any]) -> CallToolResult:
        info, image = self.capture(arguments)
        warnings = info.pop("warnings", [])
        size = (info.get("returned_image") or {}).get("size")
        message = f"Captured {info['mode']} to {info['path']}"
        if size:
            message += f" (returned {size[0]}x{size[1]} px)"
        envelope = operation_result(
            tool="catia_screenshot", ok=True, code="OK", message=message + ".",
            data=info, modified=False, warnings=warnings,
        )
        plain = image_result(envelope, [image] if image is not None else [])
        return ScreenshotResult(
            content=plain.content, structuredContent=envelope, isError=False
        )

    def capture(self, arguments: dict[str, Any]) -> tuple[dict[str, Any], ImageContent | None]:
        """Take the picture catia_screenshot describes: (facts, image block
        or None). Shared with catia_run_python's screenshot_after."""
        mode = arguments.get("mode") or "viewer"
        if mode not in ("viewer", "window"):
            raise InvalidArgument("mode must be 'viewer' or 'window'.")
        box = self._size_args(arguments)
        max_size = _int_arg(arguments, "max_size", 1280, 64, 4096)
        if mode == "window":
            return self._capture_window(arguments, box, max_size)
        return self._capture_viewer(arguments, box, max_size)

    def _capture_window(
        self, arguments: dict[str, Any], box: tuple[int | None, int | None], max_size: int
    ) -> tuple[dict[str, Any], ImageContent | None]:
        given = [
            name for name in ("view", "origin", "zoom")
            if arguments.get(name) is not None
        ]
        if arguments.get("fit") is True:
            given.append("fit")
        if given:
            raise InvalidArgument(
                f"mode='window' captures what is on screen; it does not take {', '.join(given)}. "
                "Orient with catia_set_view first, or use mode='viewer'."
            )
        from catia_mcp import mock

        if mock.enabled() or mock.is_mock(self.conn):
            # Before any path is computed or file written: the picture would
            # show a real CATIA on this machine, labelled as mock output.
            raise UnsupportedCapability(
                "mode='window' captures real CATIA windows; the offline mock session "
                "has none. Use mode='viewer'."
            )
        if winutil.get_api() is None:
            raise UnsupportedCapability(
                "mode='window' captures through the Win32 API (PrintWindow/BitBlt), which "
                "exists on Windows only. Use mode='viewer'."
            )
        warnings: list[str] = []
        requested = arguments.get("file_path")
        if requested:
            path = Path(requested)
            if path.suffix.lower() != ".png":
                path = path.with_suffix(".png")
                warnings.append("mode='window' writes PNG; saved as .png")
        else:
            path = _captures_dir() / f"capture-{time.strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:6]}.png"
        path = path.absolute()
        path.parent.mkdir(parents=True, exist_ok=True)
        image, shot = window_image(max_size, box, save_to=path)
        if (box[0] or box[1]) and _pillow() is None:
            warnings.append("width/height need Pillow on the server; returned at the captured size.")
        info: dict[str, Any] = {
            "mode": "window",
            "path": str(path),
            "view": None,
            "bytes": path.stat().st_size,
            "camera_changed": False,
            "camera_restored": None,
            **shot,
        }
        if box[0] or box[1]:
            info["requested_size"] = [box[0], box[1]]
        if not requested:
            _prune_captures(keep=_KEEP_CAPTURES)
        if warnings:
            info["warnings"] = warnings
        return info, (image if arguments.get("return_image", True) else None)

    def _capture_viewer(
        self, arguments: dict[str, Any], box: tuple[int | None, int | None], max_size: int
    ) -> tuple[dict[str, Any], ImageContent | None]:
        view = arguments.get("view")
        origin_2d, zoom_2d = self._parse_2d(arguments)
        uses_2d = origin_2d is not None or zoom_2d is not None
        fit = arguments.get("fit", not uses_2d)
        return_image = arguments.get("return_image", True)
        restore = arguments.get("restore_camera", True)
        orientation = resolve_view(view, None, None) if view else None

        requested = arguments.get("file_path")
        if requested:
            path = Path(requested)
        else:
            path = _captures_dir() / f"capture-{time.strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:6]}.jpg"
        path = path.absolute()
        path.parent.mkdir(parents=True, exist_ok=True)

        has_pil = _pillow() is not None
        ext = path.suffix.lower()
        warnings: list[str] = []
        convert_to_png = False
        if ext == ".png":
            if has_pil:
                # CATIA cannot write PNG: capture lossless BMP, convert below.
                convert_to_png = True
            else:
                path = path.with_suffix(".jpg")
                ext = ".jpg"
                warnings.append("CATIA cannot capture PNG and Pillow is not installed; saved as .jpg")
        elif ext not in _CAPTURE_FORMATS:
            path = path.with_suffix(".jpg")
            ext = ".jpg"
            warnings.append("Unknown image extension; saved as .jpg")
        if (box[0] or box[1]) and not has_pil:
            warnings.append(
                "width/height need Pillow on the server (pip install Pillow); the image "
                "is returned at the viewer's size."
            )

        viewer = self._viewer()
        changes_camera = bool(orientation is not None or fit or uses_2d)
        camera = self._save_camera(viewer) if (restore and changes_camera) else None
        info: dict[str, Any] = {
            "mode": "viewer",
            "path": str(path),
            "view": orientation[0] if orientation else None,
        }
        image: ImageContent | None = None
        try:
            applied_2d = self._apply_2d(viewer, origin_2d, zoom_2d) if uses_2d else None
            if orientation is not None:
                self._apply_view(viewer, orientation[1], orientation[2])
            if fit:
                viewer.Reframe()
            # Force a redraw so the image shows the current state, not the
            # previous frame.
            refreshed = self._refresh(viewer)
            if applied_2d is not None:
                info["viewpoint_2d"] = applied_2d
            if convert_to_png:
                # A private intermediate name: <name>.bmp may be a user's own file
                # next to the requested PNG and must not be overwritten or deleted.
                capture_path = path.with_name(f"{path.stem}.{uuid4().hex[:8]}.capture.bmp")
                try:
                    self._capture_checked(viewer, capture_path, fit, info)
                    with _pillow().open(capture_path) as img:
                        img.save(path, format="PNG")
                finally:
                    capture_path.unlink(missing_ok=True)
            else:
                self._capture_checked(viewer, path, fit, info)

            info["bytes"] = path.stat().st_size
            info["refresh"] = refreshed
            if return_image:
                image_path = path
                if path.suffix.lower() in (".bmp", ".tif", ".tiff") and not has_pil:
                    # BMP/TIFF are not image types MCP clients render; without
                    # Pillow to convert, capture a JPEG preview next to the file.
                    image_path = path.with_name(path.stem + ".preview.jpg")
                    self._capture(viewer, image_path)
                    info["preview_path"] = str(image_path)
                data, mime, size = _encode_image(image_path, max_size, box)
                info["returned_image"] = {"mime_type": mime, "size": size}
                image = ImageContent(type="image", data=data, mimeType=mime)
        finally:
            info["camera_changed"] = changes_camera
            if not changes_camera:
                info["camera_restored"] = None
            elif not restore:
                info["camera_restored"] = False
            elif camera is None:
                info["camera_restored"] = False
                warnings.append(
                    "The camera could not be read before the capture, so it was not "
                    "restored: the user's view now shows the captured orientation/zoom. "
                    "Pass fit=false and no view to capture without moving the camera."
                )
            else:
                info["camera_restored"] = self._restore_camera(viewer, camera)
                if not info["camera_restored"]:
                    warnings.append("Restoring the camera failed; the view was left as captured.")
        if box[0] or box[1]:
            info["requested_size"] = [box[0], box[1]]
        if warnings:
            info.setdefault("warnings", []).extend(warnings)
        if not requested:
            _prune_captures(keep=_KEEP_CAPTURES)
        return info, image

    @staticmethod
    def _capture(viewer: Any, path: Path) -> None:
        """CaptureToFile and verify a new, non-empty file landed on disk
        (polled briefly: the write is not guaranteed to be synchronous)."""
        before = path.stat().st_mtime_ns if path.exists() else None
        viewer.CaptureToFile(_CAPTURE_FORMATS[path.suffix.lower()], str(path))

        def landed() -> bool:
            return path.exists() and path.stat().st_size > 0 and (
                before is None or path.stat().st_mtime_ns > before
            )

        deadline = time.monotonic() + _FILE_WAIT_S
        while not landed():
            if time.monotonic() >= deadline:
                raise CATIAToolError(
                    f"CaptureToFile returned without error but wrote no new image at {path}. "
                    "Make sure a 3D window is active and visible (not minimized), then retry."
                )
            time.sleep(0.05)

    def _fit_all(self) -> str:
        self._viewer().Reframe()
        return "View fitted to all geometry"
