"""Isolation every test gets.

- Its own state directory: logs, PLM refusals, captures and API-doc caches
  must never leak between tests or into the developer's home.
- No 3DEXPERIENCE platform settings from the developer's shell. The platform
  client reads CATIA_MCP_3DX_* and the legacy X3D_* variables (URLs, user,
  password) from the process environment; with them set, a test that builds
  the server and calls a platform tool would log in to the real passport.
  Tests that need settings pass an explicit mapping or set them with
  monkeypatch.setenv.
"""

import os

import pytest

PLATFORM_ENV_PREFIXES = ("CATIA_MCP_3DX_", "X3D_")


@pytest.fixture(autouse=True)
def _isolated_state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("CATIA_MCP_HOME", str(tmp_path / "catia-mcp-home"))


@pytest.fixture(autouse=True)
def _no_platform_settings_from_the_shell(monkeypatch):
    for name in [n for n in os.environ if n.upper().startswith(PLATFORM_ENV_PREFIXES)]:
        monkeypatch.delenv(name)
