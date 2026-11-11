"""CATIA MCP tool modules (V5 and 3DEXPERIENCE).

The server's registry is `catia_mcp.server.TOOL_MODULES`; this package only
re-exports the module classes that ship with the runtime.
"""

from catia_mcp.tools.assembly import AssemblyTools
from catia_mcp.tools.diagnostics import DiagnosticsTools
from catia_mcp.tools.document import DocumentTools
from catia_mcp.tools.drawing import DraftingTools
from catia_mcp.tools.drawing_annotate import DrawingAnnotateTools
from catia_mcp.tools.drawing_read import DrawingReadTools
from catia_mcp.tools.export import ExportTools
from catia_mcp.tools.gsd import GSDTools
from catia_mcp.tools.introspection import IntrospectionTools
from catia_mcp.tools.knowledge import KnowledgeTools
from catia_mcp.tools.measurement import MeasurementTools
from catia_mcp.tools.meta import MetaTools
from catia_mcp.tools.part_design import PartDesignTools
from catia_mcp.tools.platform import PlatformTools
from catia_mcp.tools.plm import PLMTools
from catia_mcp.tools.session import SessionTools, UiTools
from catia_mcp.tools.sketcher import SketcherTools

__all__ = [
    "AssemblyTools",
    "DiagnosticsTools",
    "DocumentTools",
    "DraftingTools",
    "DrawingAnnotateTools",
    "DrawingReadTools",
    "ExportTools",
    "GSDTools",
    "IntrospectionTools",
    "KnowledgeTools",
    "MeasurementTools",
    "MetaTools",
    "PLMTools",
    "PartDesignTools",
    "PlatformTools",
    "SessionTools",
    "SketcherTools",
    "UiTools",
]
