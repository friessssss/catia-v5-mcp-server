"""Password storage and secret redaction for the platform client.

The password is never a tool argument and never logged. It is read from the
Windows Credential Manager (written by `catia-mcp platform-login`), else from
the CATIA_MCP_3DX_PASSWORD environment variable (X3D_PASSWORD as a fallback
name). Tests inject MemoryCredentialStore.

`Redactor` scrubs passwords, CAS tickets, cookies and CSRF tokens out of
every log line, error message and tool result of this layer.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import threading
from collections.abc import Iterable, Mapping
from typing import Any, Protocol

PASSWORD_ENV = ("CATIA_MCP_3DX_PASSWORD", "X3D_PASSWORD")
TARGET_PREFIX = "catia-mcp:3dx"
MASK = "[redacted]"


class CredentialStore(Protocol):
    name: str
    persistent: bool

    def get(self, key: str) -> str | None: ...
    def set(self, key: str, password: str) -> None: ...
    def delete(self, key: str) -> bool: ...


def credential_key(passport_url: str, user: str) -> str:
    """One stored password per (passport, user)."""
    return f"{TARGET_PREFIX}:{passport_url.rstrip('/').lower()}:{user}"


class MemoryCredentialStore:
    """In-process store for tests and for a password given on stdin."""

    name = "memory"
    persistent = False

    def __init__(self, initial: Mapping[str, str] | None = None, default: str | None = None):
        self._items = dict(initial or {})
        self._default = default

    def get(self, key: str) -> str | None:
        return self._items.get(key, self._default)

    def set(self, key: str, password: str) -> None:
        self._items[key] = password

    def delete(self, key: str) -> bool:
        return self._items.pop(key, None) is not None


class EnvCredentialStore:
    """Read-only fallback: the password from the service's environment."""

    name = "environment"
    persistent = False

    def __init__(self, env: Mapping[str, str] | None = None):
        self._env = os.environ if env is None else env

    def get(self, key: str) -> str | None:
        for name in PASSWORD_ENV:
            value = self._env.get(name)
            if value:
                return value
        return None

    def set(self, key: str, password: str) -> None:
        raise NotImplementedError("The environment store is read-only.")

    def delete(self, key: str) -> bool:
        return False


class WinCredentialStore:
    """Windows Credential Manager (generic credential) through win32cred."""

    name = "windows-credential-manager"
    persistent = True

    def __init__(self, api: Any = None):
        if api is None:
            import win32cred

            api = win32cred
        self._api = api

    def get(self, key: str) -> str | None:
        try:
            cred = self._api.CredRead(key, self._api.CRED_TYPE_GENERIC)
        except Exception:  # noqa: BLE001 -- pywintypes.error when absent
            return None
        blob = cred.get("CredentialBlob")
        if isinstance(blob, bytes):
            try:
                blob = blob.decode("utf-16-le")
            except UnicodeDecodeError:
                blob = blob.decode("utf-8", "replace")
        return blob or None

    def set(self, key: str, password: str) -> None:
        self._api.CredWrite(
            {
                "Type": self._api.CRED_TYPE_GENERIC,
                "TargetName": key,
                "UserName": key.rsplit(":", 1)[-1],
                "CredentialBlob": password,
                "Comment": "catia-mcp 3DEXPERIENCE platform login",
                "Persist": self._api.CRED_PERSIST_LOCAL_MACHINE,
            },
            0,
        )

    def delete(self, key: str) -> bool:
        try:
            self._api.CredDelete(key, self._api.CRED_TYPE_GENERIC, 0)
        except Exception:  # noqa: BLE001 -- not stored
            return False
        return True


class ChainCredentialStore:
    """First store that has the password wins; writes go to the first
    persistent store."""

    def __init__(self, stores: Iterable[CredentialStore]):
        self.stores = list(stores)

    @property
    def name(self) -> str:
        return "+".join(store.name for store in self.stores)

    @property
    def persistent(self) -> bool:
        return any(store.persistent for store in self.stores)

    def source(self, key: str) -> str | None:
        for store in self.stores:
            if store.get(key):
                return store.name
        return None

    def get(self, key: str) -> str | None:
        for store in self.stores:
            value = store.get(key)
            if value:
                return value
        return None

    def set(self, key: str, password: str) -> None:
        for store in self.stores:
            if store.persistent:
                store.set(key, password)
                return
        raise NotImplementedError(
            "No persistent credential store on this machine (Windows Credential Manager "
            "needs pywin32). Set CATIA_MCP_3DX_PASSWORD in the service environment instead."
        )

    def delete(self, key: str) -> bool:
        deleted = [store.delete(key) for store in self.stores if store.persistent]
        return any(deleted)


def default_store(env: Mapping[str, str] | None = None) -> ChainCredentialStore:
    stores: list[CredentialStore] = []
    with contextlib.suppress(Exception):  # no pywin32 (macOS/Linux, tests)
        stores.append(WinCredentialStore())
    stores.append(EnvCredentialStore(env))
    return ChainCredentialStore(stores)


# key=value pairs whose value is a secret, in URLs, form bodies, headers and
# JSON. The value runs to the next delimiter.
_KV = re.compile(
    r"(?i)(\b(?:ticket|lt|password|passwd|pwd|eno_csrf_token|csrf|securitytoken|castgc|"
    r"jsessionid|serverid|authorization|cookie|set-cookie)\b\"?\s*[=:]\s*\"?)"
    r"([^\s&;,\"'}<>]+)"
)
_CAS = re.compile(r"\b(?:ST|TGT|LT)-[A-Za-z0-9._\-]{4,}")


class Redactor:
    """Scrubs known secret values and secret-looking key=value pairs."""

    def __init__(self) -> None:
        self._secrets: list[str] = []
        self._lock = threading.Lock()

    def add(self, *values: str | None) -> None:
        with self._lock:
            for value in values:
                # Very short values would mask unrelated text.
                if value and len(value) >= 4 and value not in self._secrets:
                    self._secrets.append(value)
            del self._secrets[:-200]

    def scrub(self, text: Any) -> str:
        text = text if isinstance(text, str) else str(text)
        with self._lock:
            secrets = sorted(self._secrets, key=len, reverse=True)
        for secret in secrets:
            text = text.replace(secret, MASK)
        text = _KV.sub(lambda m: m.group(1) + MASK, text)
        return _CAS.sub(MASK, text)

    def scrub_data(self, value: Any) -> Any:
        """Scrub every string inside a JSON-like value (known secrets only:
        business data keeps words such as 'ticket: 12')."""
        with self._lock:
            secrets = sorted(self._secrets, key=len, reverse=True)
        if not secrets:
            return value

        def walk(item: Any) -> Any:
            if isinstance(item, str):
                for secret in secrets:
                    if secret in item:
                        item = item.replace(secret, MASK)
                return item
            if isinstance(item, dict):
                return {walk(k): walk(v) for k, v in item.items()}
            if isinstance(item, (list, tuple)):
                return [walk(v) for v in item]
            return item

        return walk(value)


REDACTOR = Redactor()


# Loggers of the HTTP stack: a logger's filter does not cover its children.
_HTTP_LOGGERS = (
    "httpx",
    "httpcore",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.proxy",
)


class RedactingFilter(logging.Filter):
    """Last line of defence on the platform logger."""

    def __init__(self, redactor: Redactor = REDACTOR):
        super().__init__()
        self._redactor = redactor

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 -- malformed log call
            return True
        record.msg = self._redactor.scrub(message)
        record.args = ()
        return True


def platform_logger() -> logging.Logger:
    """The logger every platform module uses. httpx logs each request URL at
    INFO, and the login redirect URL carries the CAS service ticket, so the
    same filter is put on the httpx loggers too."""
    logger = logging.getLogger("catia_mcp.platform")
    for name in ("", *_HTTP_LOGGERS):
        target = logging.getLogger(name) if name else logger
        if not any(isinstance(f, RedactingFilter) for f in target.filters):
            target.addFilter(RedactingFilter())
    return logger


def install_log_redaction(root: logging.Logger | None = None) -> int:
    """Put the redacting filter on every handler of the root logger, so no
    library's log line can carry a session secret to the log file. Call it
    after logging is configured. Returns the number of handlers covered."""
    root = root or logging.getLogger()
    for handler in root.handlers:
        if not any(isinstance(f, RedactingFilter) for f in handler.filters):
            handler.addFilter(RedactingFilter())
    return len(root.handlers)
