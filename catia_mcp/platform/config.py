"""Non-secret settings of the 3DEXPERIENCE platform client.

Sources, first match wins: CATIA_MCP_3DX_* environment variables, the
X3D_* names used by earlier scripts, then `platform.json` in the state
directory (written by `catia-mcp platform-login`). The password is never
read here: see catia_mcp.platform.credentials.

CATIA_MCP_3DX_READONLY is read from the environment only (default on), so
nothing that can write the state directory can switch platform writes on.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from catia_mcp.paths import state_dir
from catia_mcp.platform.errors import PlatformNotConfigured

CONFIG_FILE = "platform.json"
DEFAULT_TIMEOUT_S = 60.0

# setting -> environment names, in priority order.
ENV_NAMES: dict[str, tuple[str, ...]] = {
    "space_url": ("CATIA_MCP_3DX_SPACE_URL", "X3D_ENOVIA"),
    "passport_url": ("CATIA_MCP_3DX_PASSPORT_URL", "X3D_PASSPORT"),
    "fedsearch_url": ("CATIA_MCP_3DX_FEDSEARCH_URL",),
    "tenant": ("CATIA_MCP_3DX_TENANT", "X3D_TENANT"),
    "user": ("CATIA_MCP_3DX_USER", "X3D_USERNAME"),
    "security_context": ("CATIA_MCP_3DX_SECURITY_CONTEXT", "X3D_SECURITY_CONTEXT"),
    "timeout": ("CATIA_MCP_3DX_TIMEOUT",),
    "ca_bundle": ("CATIA_MCP_3DX_CA_BUNDLE",),
}
FILE_KEYS = tuple(ENV_NAMES)
REQUIRED = ("space_url", "passport_url", "user")
READONLY_ENV = "CATIA_MCP_3DX_READONLY"
DOWNLOAD_HOSTS_ENV = "CATIA_MCP_3DX_DOWNLOAD_HOSTS"
_FALSE = {"0", "false", "no", "off"}
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def config_path() -> Path:
    return state_dir() / CONFIG_FILE


def read_file() -> dict[str, str]:
    try:
        raw = json.loads(config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {k: str(v) for k, v in raw.items() if k in FILE_KEYS and v not in (None, "")}


def write_file(values: Mapping[str, Any]) -> Path:
    """Merge non-secret settings into platform.json (atomic replace)."""
    merged = read_file()
    for key, value in values.items():
        if key not in FILE_KEYS:
            raise ValueError(f"Not a platform setting: {key}")
        if value in (None, ""):
            merged.pop(key, None)
        else:
            merged[key] = str(value)
    path = config_path()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(merged, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)
    return path


def _clean_url(value: str, *, default_path: str = "") -> str:
    value = value.strip().rstrip("/")
    parts = urlsplit(value)
    if not parts.path and default_path:
        value += default_path
    return value


def _check_url(name: str, value: str) -> None:
    parts = urlsplit(value)
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("https", "http") or not host:
        raise PlatformNotConfigured(f"{name} is not an http(s) URL.")
    if parts.scheme == "http" and host not in _LOCAL_HOSTS:
        raise PlatformNotConfigured(
            f"{name} must use https: credentials are never sent over plain http."
        )
    if parts.username or parts.password or parts.query or parts.fragment:
        raise PlatformNotConfigured(
            f"{name} must be a bare base URL (no user info, query or fragment)."
        )


@dataclass(frozen=True)
class PlatformConfig:
    space_url: str = ""  # 3DSpace context root, e.g. https://<tenant>-<region>-space.../enovia
    passport_url: str = ""
    fedsearch_url: str = ""
    tenant: str = ""
    user: str = ""
    security_context: str = ""
    timeout_s: float = DEFAULT_TIMEOUT_S
    ca_bundle: str = ""
    readonly: bool = True
    download_hosts: tuple[str, ...] = ()

    @property
    def missing(self) -> list[str]:
        """Environment names of the required settings that are not set."""
        return [ENV_NAMES[key][0] for key in REQUIRED if not getattr(self, key)]

    @property
    def configured(self) -> bool:
        return not self.missing

    def require(self) -> PlatformConfig:
        if self.missing:
            raise PlatformNotConfigured(
                "The 3DEXPERIENCE platform client is not configured. Missing: "
                + ", ".join(self.missing)
                + ". Set them in the environment of the catia-mcp service (then restart it) "
                "or run `catia-mcp platform-login`. See docs/platform.md."
            )
        _check_url(ENV_NAMES["space_url"][0], self.space_url)
        _check_url(ENV_NAMES["passport_url"][0], self.passport_url)
        if self.fedsearch_url:
            _check_url(ENV_NAMES["fedsearch_url"][0], self.fedsearch_url)
        if self.ca_bundle and not Path(self.ca_bundle).is_file():
            raise PlatformNotConfigured(
                f"{ENV_NAMES['ca_bundle'][0]} does not point at a readable file."
            )
        return self

    @property
    def space_host(self) -> str:
        return (urlsplit(self.space_url).hostname or "").lower()

    @property
    def space_root_path(self) -> str:
        return urlsplit(self.space_url).path

    @property
    def passport_host(self) -> str:
        return (urlsplit(self.passport_url).hostname or "").lower()

    @property
    def fedsearch_base(self) -> str:
        """Configured federated-search base, else the 3DSpace host with
        `-space` replaced by `-fedsearch` (the cloud naming scheme)."""
        if self.fedsearch_url:
            return self.fedsearch_url
        parts = urlsplit(self.space_url)
        host = parts.hostname or ""
        if "-space" not in host:
            return ""
        netloc = host.replace("-space", "-fedsearch", 1)
        if parts.port:
            netloc += f":{parts.port}"
        return f"{parts.scheme}://{netloc}"

    @property
    def fedsearch_host(self) -> str:
        return (urlsplit(self.fedsearch_base).hostname or "").lower()

    def public(self) -> dict[str, Any]:
        """Settings safe to return from a tool (there are no secrets here)."""
        return {
            "space_url": self.space_url or None,
            "passport_url": self.passport_url or None,
            "fedsearch_url": self.fedsearch_base or None,
            "tenant": self.tenant or None,
            "user": self.user or None,
            "security_context_override": self.security_context or None,
            "timeout_s": self.timeout_s,
            "ca_bundle": self.ca_bundle or None,
            "readonly": self.readonly,
        }


def load_config(env: Mapping[str, str] | None = None) -> PlatformConfig:
    env = os.environ if env is None else env
    stored = read_file()

    def pick(key: str) -> str:
        for name in ENV_NAMES[key]:
            value = (env.get(name) or "").strip()
            if value:
                return value
        return stored.get(key, "").strip()

    try:
        timeout = float(pick("timeout") or DEFAULT_TIMEOUT_S)
    except ValueError:
        timeout = DEFAULT_TIMEOUT_S
    if not 1.0 <= timeout <= 3600.0:
        timeout = min(max(timeout, 1.0), 3600.0)
    space = pick("space_url")
    hosts = tuple(
        h.strip().lower() for h in (env.get(DOWNLOAD_HOSTS_ENV) or "").split(",") if h.strip()
    )
    return PlatformConfig(
        space_url=_clean_url(space, default_path="/enovia") if space else "",
        passport_url=_clean_url(pick("passport_url")),
        fedsearch_url=_clean_url(pick("fedsearch_url")),
        # The platform expects the tenant id upper-cased.
        tenant=pick("tenant").upper(),
        user=pick("user"),
        security_context=pick("security_context").removeprefix("ctx::"),
        timeout_s=timeout,
        ca_bundle=pick("ca_bundle"),
        readonly=(env.get(READONLY_ENV) or "").strip().lower() not in _FALSE,
        download_hosts=hosts,
    )
