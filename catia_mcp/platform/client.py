"""HTTP client for the 3DEXPERIENCE platform web services.

One sync httpx client and one cookie jar per PlatformClient. Behaviour that
callers rely on:

- TLS is verified against the OS trust store (ssl.create_default_context) or
  CATIA_MCP_3DX_CA_BUNDLE; proxies come from the environment (trust_env).
- Redirects are never followed automatically and no request ever goes to a
  host other than the configured 3DSpace, 3DPassport and federated-search
  hosts.
- A redirect to 3DPassport is first answered by walking the single-sign-on
  round trip by hand; if that does not restore the session, or on a 401, one
  transparent re-login follows. 403 triggers one CSRF refresh. A second failure is PLATFORM_AUTH_REQUIRED /
  PLATFORM_FORBIDDEN.
- Only GETs are retried (transport errors and 429/502/503/504, bounded,
  exponential backoff). HTTP 500 is not retried: on this platform it is
  usually a deterministic answer (bad predicate, Locate without a 3DShape).
- JSON is parsed with strict=False. An empty 200 body and an HTML body are
  errors, never an empty result.
"""

from __future__ import annotations

import os
import ssl
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

import httpx

from catia_mcp.platform.config import PlatformConfig, load_config
from catia_mcp.platform.credentials import (
    REDACTOR,
    CredentialStore,
    Redactor,
    credential_key,
    default_store,
    platform_logger,
)
from catia_mcp.platform.errors import (
    PlatformAuthRequired,
    PlatformForbidden,
    PlatformHTTPError,
    PlatformTimeout,
)
from catia_mcp.platform.session import PlatformSession, parse_json

logger = platform_logger()

USER_AGENT = "catia-mcp-platform-client"
RETRY_STATUS = frozenset({429, 502, 503, 504})
MAX_RETRIES = 2
BACKOFF_S = 0.5
MAX_BACKOFF_S = 8.0
Params = Mapping[str, Any] | Iterable[tuple[str, Any]] | None


def encode_query(pairs: Iterable[tuple[str, Any]]) -> str:
    """Percent-encode everything (`$`, `:` included), as the reference
    scripts' HTTP library did for the calls recorded as working."""
    return "&".join(
        f"{quote(str(key), safe='')}={quote(_text(value), safe='')}"
        for key, value in pairs
        if value is not None
    )


def _text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _pairs(params: Params) -> list[tuple[str, Any]]:
    if params is None:
        return []
    items = params.items() if isinstance(params, Mapping) else params
    out: list[tuple[str, Any]] = []
    for key, value in items:
        if isinstance(value, (list, tuple)):
            out.extend((key, v) for v in value)
        else:
            out.append((key, value))
    return out


def build_http_client(
    config: PlatformConfig, transport: httpx.BaseTransport | None = None
) -> httpx.Client:
    common: dict[str, Any] = {
        "follow_redirects": False,
        "timeout": httpx.Timeout(config.timeout_s, connect=min(config.timeout_s, 15.0)),
        "headers": {"User-Agent": USER_AGENT},
    }
    if transport is not None:
        return httpx.Client(transport=transport, **common)
    context = (
        ssl.create_default_context(cafile=config.ca_bundle)
        if config.ca_bundle
        else ssl.create_default_context()
    )
    return httpx.Client(verify=context, trust_env=True, **common)


class PlatformClient:
    def __init__(
        self,
        config: PlatformConfig | None = None,
        credentials: CredentialStore | None = None,
        transport: httpx.BaseTransport | None = None,
        *,
        sleep: Callable[[float], None] = time.sleep,
        redactor: Redactor | None = None,
    ) -> None:
        self._config = config
        self._credentials = credentials
        self._transport = transport
        self._sleep = sleep
        self.redactor = redactor or REDACTOR
        self._lock = threading.Lock()
        self._http: httpx.Client | None = None
        self._session: PlatformSession | None = None
        self.request_count = 0

    # ---------------------------------------------------------------- wiring

    @property
    def config(self) -> PlatformConfig:
        if self._config is None:
            self._config = load_config()
        return self._config

    @property
    def credentials(self) -> CredentialStore:
        if self._credentials is None:
            self._credentials = default_store()
        return self._credentials

    @property
    def session(self) -> PlatformSession:
        with self._lock:
            if self._session is None:
                config = self.config.require()
                self._http = build_http_client(config, self._transport)
                self._session = PlatformSession(config, self.credentials, self._http, self.redactor)
            return self._session

    def credential_source(self) -> str | None:
        """Where the password would come from, without revealing it."""
        config = self.config
        if not (config.passport_url and config.user):
            return None
        key = credential_key(config.passport_url, config.user)
        store = self.credentials
        if hasattr(store, "source"):
            return store.source(key)
        return store.name if store.get(key) else None

    def status(self) -> dict[str, Any]:
        """No network I/O: safe for /health."""
        config = self.config
        data: dict[str, Any] = {
            "configured": config.configured,
            "missing_settings": config.missing,
            **config.public(),
            "credential_source": self.credential_source(),
            "logged_in": False,
            "security_context": None,
            "requests_sent": self.request_count,
        }
        if self._session is not None:
            data.update(self._session.describe())
        return data

    def login(self, *, force: bool = False, security_context: str | None = None) -> dict[str, Any]:
        self.session.login(force=force, security_context=security_context)
        return self.session.describe()

    def logout(self) -> None:
        if self._session is not None:
            self._session.logout()

    def close(self) -> None:
        with self._lock:
            if self._http is not None:
                self._http.close()
            self._http = None
            self._session = None

    # --------------------------------------------------------------- requests

    def url(self, path: str, target: str = "space") -> str:
        config = self.config.require()
        if target == "space":
            base = config.space_url
        elif target == "fedsearch":
            base = config.fedsearch_base
            if not base:
                raise PlatformHTTPError(
                    "No federated-search host is known: set CATIA_MCP_3DX_FEDSEARCH_URL."
                )
        else:
            raise ValueError(f"Unknown target: {target}")
        if not path.startswith("/"):
            raise ValueError("path must start with /")
        return base + path

    def _fail(self, cls: type, message: str, *, status: int | None = None, **kwargs: Any):
        error = cls(self.redactor.scrub(message), **kwargs)
        error.status_code = status
        return error

    def send(
        self,
        method: str,
        path: str,
        *,
        family: str = "public",
        params: Params = None,
        body: Any = None,
        timeout: float | None = None,
        target: str = "space",
    ) -> httpx.Response:
        """One authenticated call; returns the 2xx response."""
        method = method.upper()
        session = self.session
        base_url = self.url(path, target)
        allowed_host = (urlsplit(base_url).hostname or "").lower()
        relogged = csrf_refreshed = sso_tried = False
        attempt = 0
        label = f"{method} {path}"
        while True:
            session.ensure()
            generation, token = session.generation, session.csrf
            headers = session.headers(family)
            query = encode_query(session.query(family) + _pairs(params))
            url = f"{base_url}?{query}" if query else base_url
            kwargs: dict[str, Any] = {"headers": headers}
            if body is not None:
                kwargs["json"] = body
            if timeout is not None:
                kwargs["timeout"] = httpx.Timeout(timeout, connect=min(timeout, 15.0))
            started = time.monotonic()
            self.request_count += 1
            try:
                response = session.http.request(method, url, **kwargs)
            except httpx.TimeoutException as error:
                if method == "GET" and attempt < MAX_RETRIES:
                    attempt += 1
                    self._backoff(attempt)
                    continue
                raise self._fail(
                    PlatformTimeout,
                    f"{label} timed out ({type(error).__name__}) after "
                    f"{time.monotonic() - started:.0f}s."
                    + ("" if method == "GET" else " The platform may still have processed it."),
                    modified=False if method == "GET" else None,
                ) from None
            except httpx.HTTPError as error:
                if method == "GET" and attempt < MAX_RETRIES:
                    attempt += 1
                    self._backoff(attempt)
                    continue
                raise self._fail(
                    PlatformHTTPError,
                    f"{label} failed before a response arrived: {type(error).__name__}: {error}",
                    modified=False if method == "GET" else None,
                ) from None
            status = response.status_code
            logger.info("%s -> %d in %.2fs", label, status, time.monotonic() - started)
            if (response.url.host or "").lower() != allowed_host:  # pragma: no cover -- guard
                raise self._fail(PlatformHTTPError, f"{label} was answered by another host.")
            if self._auth_lost(response):
                location = response.headers.get("location")
                if location and not sso_tried:
                    sso_tried = True
                    if session.follow_sso(urljoin(url, location)):
                        continue
                if relogged:
                    raise self._fail(
                        PlatformAuthRequired,
                        f"{label} still answers HTTP {status} after a fresh login. The account "
                        "may lack access with the current security context.",
                        status=status,
                    )
                relogged = True
                sso_tried = False
                session.relogin(generation)
                continue
            if status == 403:
                if csrf_refreshed:
                    raise self._fail(
                        PlatformForbidden,
                        f"{label} is forbidden (HTTP 403 with a fresh CSRF token): the security "
                        f"context lacks the access or licence. {_snippet(response)}",
                        status=status,
                    )
                csrf_refreshed = True
                session.refresh_csrf(token)
                continue
            if method == "GET" and status in RETRY_STATUS and attempt < MAX_RETRIES:
                attempt += 1
                self._backoff(attempt, response.headers.get("retry-after"))
                continue
            if status >= 300:
                raise self._fail(
                    PlatformHTTPError,
                    f"{label} returned HTTP {status}. {_snippet(response)}",
                    status=status,
                )
            return response

    def call(self, method: str, path: str, **kwargs: Any) -> Any:
        """One authenticated call; returns the decoded JSON body."""
        response = self.send(method, path, **kwargs)
        return self.decode(response, f"{method.upper()} {path}")

    def decode(self, response: httpx.Response, label: str) -> Any:
        text = response.text
        if not text.strip():
            raise self._fail(
                PlatformHTTPError,
                f"{label} returned HTTP {response.status_code} with an empty body: the platform "
                "rejected the request envelope without saying so.",
                status=response.status_code,
            )
        if "html" in response.headers.get("content-type", "").lower() or text.lstrip()[:1] == "<":
            raise self._fail(
                PlatformHTTPError,
                f"{label} returned an HTML page instead of JSON: the path is wrong for this "
                "platform, or the session was sent to a login page.",
                status=response.status_code,
            )
        try:
            return parse_json(text)
        except ValueError:
            raise self._fail(
                PlatformHTTPError,
                f"{label} returned a body that is not JSON: {text[:200]}",
                status=response.status_code,
            ) from None

    def _auth_lost(self, response: httpx.Response) -> bool:
        if response.status_code == 401:
            return True
        if response.status_code in (301, 302, 303, 307, 308):
            location = response.headers.get("location", "")
            host = (urlsplit(location).hostname or "").lower()
            return host == self.config.passport_host or "/login" in location.lower()
        return False

    def _backoff(self, attempt: int, retry_after: str | None = None) -> None:
        delay = BACKOFF_S * (2 ** (attempt - 1))
        if retry_after:
            try:
                delay = max(delay, float(retry_after))
            except ValueError:
                pass
        self._sleep(min(delay, MAX_BACKOFF_S))

    # --------------------------------------------------------------- download

    def download_host_allowed(self, url: str) -> bool:
        """A ticket URL may live on a file-store host; accept the 3DSpace
        host, hosts under its parent domain, and CATIA_MCP_3DX_DOWNLOAD_HOSTS."""
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        config = self.config
        if parts.scheme != "https" and host not in ("localhost", "127.0.0.1"):
            return False
        if host == config.space_host or host in config.download_hosts:
            return True
        parent = config.space_host.split(".", 1)[-1]
        return parent.count(".") >= 1 and host.endswith("." + parent)

    def fetch_file(
        self, url: str, dest: Any, *, with_session: bool, max_bytes: int = 2 * 1024**3
    ) -> dict[str, Any]:
        """GET a file to `dest` (a pathlib.Path). Without the session it uses
        a cookie-less client so nothing leaks to a file-store host."""
        if not self.download_host_allowed(url):
            raise self._fail(
                PlatformHTTPError,
                "The download URL points at a host outside the platform's domain "
                f"({urlsplit(url).hostname}). Add it to CATIA_MCP_3DX_DOWNLOAD_HOSTS if it is "
                "the tenant's file store.",
            )
        same_host = (urlsplit(url).hostname or "").lower() == self.config.space_host
        if with_session and not same_host:
            raise self._fail(
                PlatformHTTPError, "Session cookies are only ever sent to the 3DSpace host."
            )
        client = (
            self.session.http if with_session else build_http_client(self.config, self._transport)
        )
        tmp = dest.with_name(dest.name + ".part")
        try:
            with client.stream("GET", url, timeout=httpx.Timeout(900.0, connect=15.0)) as response:
                content_type = response.headers.get("content-type", "")
                if response.status_code != 200 or "html" in content_type.lower():
                    raise self._fail(
                        PlatformHTTPError,
                        f"Download answered HTTP {response.status_code} "
                        f"({content_type or 'no content type'}).",
                        status=response.status_code,
                    )
                size = 0
                head = b""
                with open(tmp, "wb") as handle:
                    for chunk in response.iter_bytes():
                        size += len(chunk)
                        if size > max_bytes:
                            raise self._fail(PlatformHTTPError, "Download exceeds the size cap.")
                        if len(head) < 16:
                            head += chunk[: 16 - len(head)]
                        handle.write(chunk)
            if size == 0:
                raise self._fail(PlatformHTTPError, "Download returned an empty file.")
            os.replace(tmp, dest)
        except httpx.TimeoutException:
            raise self._fail(PlatformTimeout, "Download timed out.", modified=False) from None
        except httpx.HTTPError as error:
            raise self._fail(
                PlatformHTTPError, f"Download failed: {type(error).__name__}"
            ) from None
        finally:
            if not with_session:
                client.close()
            try:
                tmp.unlink()
            except OSError:
                pass
        return {"bytes": size, "content_type": content_type, "head": head}


def _snippet(response: httpx.Response) -> str:
    text = response.text.strip()
    if not text:
        return "(empty body)"
    if text[:1] == "<":
        return "(HTML error page: usually a wrong path)"
    return "Body: " + " ".join(text[:300].split())
