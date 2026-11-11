"""Typed failures of the 3DEXPERIENCE platform web-services layer.

The five PLATFORM_* codes live in catia_mcp.errors; this module re-exports
them together with the two that only the platform tools raise.
"""

from __future__ import annotations

from catia_mcp.errors import (
    CATIAToolError,
    PlatformAuthRequired,
    PlatformForbidden,
    PlatformHTTPError,
    PlatformNotConfigured,
    PlatformReadOnly,
    PlatformTimeout,
    PlatformTruncated,
)

__all__ = [
    "CATIAToolError",
    "PlatformAuthRequired",
    "PlatformForbidden",
    "PlatformHTTPError",
    "PlatformNotConfigured",
    "PlatformReadOnly",
    "PlatformTimeout",
    "PlatformTruncated",
]
