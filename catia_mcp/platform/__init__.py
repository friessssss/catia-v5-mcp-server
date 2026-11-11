"""3DEXPERIENCE platform web-services client (pure HTTP, no COM).

Layout:

- config       non-secret settings (environment, then platform.json)
- credentials  password storage and secret redaction
- session      3DPassport login, security context, CSRF token
- client       authenticated calls, retries, typed errors
- dseng        engineering items: search, expand, bulk fetch, representations
- internal     UI services: attribute read, measures, progressive expand
- derived      derived outputs: rules, locate, conversion jobs, download
- configuration  model versions, effectivity grammar, filter tokens
- fedsearch    federated search
- bom          bill of materials, enrichment cache, CSV
- cli          `catia-mcp platform-login` / `platform-logout`
"""

from catia_mcp.platform.client import PlatformClient
from catia_mcp.platform.config import PlatformConfig, load_config
from catia_mcp.platform.credentials import MemoryCredentialStore

__all__ = ["MemoryCredentialStore", "PlatformClient", "PlatformConfig", "load_config"]
