"""3DPassport (CAS) login, security context and CSRF token.

Login is a three-hop flow with a manual redirect follow:

1. GET  {passport}/login?action=get_auth_params      -> {"response": "login", "lt": ...}
2. POST {passport}/login?service=<3DSpace person URL> (form: lt, username, password)
        -> 30x whose Location carries `ticket=`
3. GET  <Location> on the same cookie jar             -> the person JSON (user info)

The security context is `<role>.<organization>.<collabspace>`, chosen as:
explicit override, then preferredcredentials, then the first collabspace
couple. Public REST takes it bare; internal UI services take `ctx::<ctx>`
(cvservlet additionally as a query parameter).

Thread-safe: one lock guards login and CSRF state, and a generation counter
makes concurrent 401s trigger a single re-login. A login is published only
when it is complete (user, security context and CSRF token together), so a
caller that skips the lock never sees a half-built session; a login that
fails part-way leaves the session logged out.
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

import httpx

from catia_mcp.platform.config import PlatformConfig
from catia_mcp.platform.credentials import (
    CredentialStore,
    Redactor,
    credential_key,
    platform_logger,
)
from catia_mcp.platform.errors import (
    PlatformAuthRequired,
    PlatformHTTPError,
    PlatformTimeout,
)

logger = platform_logger()

PERSON_PATH = "/resources/modeler/pno/person"
CSRF_PATH = "/resources/v1/application/CSRF"
LOGIN_TIMEOUT_S = 60.0
MAX_LOGIN_REDIRECTS = 5

# How each service family spells the security context.
FAMILIES = ("public", "internal", "cvservlet", "fedsearch")


def parse_json(text: str) -> Any:
    """The platform emits raw control characters inside JSON strings."""
    return json.loads(text, strict=False)


def security_contexts(user_info: dict[str, Any]) -> list[str]:
    """Every role.organization.collabspace the account may use, preferred first."""
    found: list[str] = []

    def add(role: Any, org: Any, space: Any) -> None:
        names = [(x or {}).get("name") if isinstance(x, dict) else x for x in (role, org, space)]
        if all(names):
            ctx = ".".join(str(n) for n in names)
            if ctx not in found:
                found.append(ctx)

    preferred = user_info.get("preferredcredentials") or {}
    if isinstance(preferred, dict):
        add(preferred.get("role"), preferred.get("organization"), preferred.get("collabspace"))
    for space in user_info.get("collabspaces") or []:
        if not isinstance(space, dict):
            continue
        for couple in space.get("couples") or []:
            if isinstance(couple, dict):
                add(couple.get("role"), couple.get("organization"), space.get("name"))
    return found


def pick_security_context(user_info: dict[str, Any], override: str = "") -> str:
    if override:
        return override.removeprefix("ctx::")
    available = security_contexts(user_info)
    return available[0] if available else ""


class PlatformSession:
    def __init__(
        self,
        config: PlatformConfig,
        credentials: CredentialStore,
        http: httpx.Client,
        redactor: Redactor,
    ) -> None:
        self.config = config
        self.credentials = credentials
        self.http = http
        self.redactor = redactor
        self._lock = threading.RLock()
        self.generation = 0
        self.login_count = 0
        self.user_info: dict[str, Any] | None = None
        self.security_context = ""
        self.context_override = ""
        self.csrf: str | None = None
        self.logged_in_at: float | None = None

    # ------------------------------------------------------------------ state

    @property
    def logged_in(self) -> bool:
        """True only for a complete session. Read without the lock, so every
        part is checked: a login in progress or a half-failed one is not a
        session to send requests with."""
        return self.user_info is not None and bool(self.security_context) and self.csrf is not None

    def describe(self) -> dict[str, Any]:
        logged_in = self.logged_in
        info = (self.user_info or {}) if logged_in else {}
        available = security_contexts(info)
        return {
            "logged_in": logged_in,
            "login_name": info.get("name"),
            "security_context": self.security_context or None,
            "security_context_known_to_account": (
                self.security_context in available if logged_in else None
            ),
            "available_security_contexts": available,
            "logged_in_at_epoch_s": self.logged_in_at,
            "login_count": self.login_count,
            "csrf_token_held": self.csrf is not None,
        }

    def logout(self) -> None:
        with self._lock:
            self._reset()

    def _reset(self) -> None:
        """Drop every piece of session state (lock held). The generation
        moves on so a caller holding an older one does not act on it."""
        self.user_info = None  # first: it is the flag read without the lock
        self.http.cookies.clear()
        self.security_context = ""
        self.csrf = None
        self.logged_in_at = None
        self.generation += 1

    # ------------------------------------------------------------------ login

    def ensure(self) -> None:
        if self.logged_in:
            return
        with self._lock:
            if not self.logged_in:
                self._login()

    def login(self, *, force: bool = False, security_context: str | None = None) -> None:
        with self._lock:
            if security_context is not None:
                self.context_override = security_context.removeprefix("ctx::").strip()
            if force or not self.logged_in:
                self._login()
            else:
                self.security_context = self._choose_context(self.user_info or {})

    def relogin(self, seen_generation: int) -> None:
        """Log in again unless another thread already did since the caller
        saw the failure."""
        with self._lock:
            if self.generation == seen_generation:
                self._login()

    def refresh_csrf(self, seen_token: str | None) -> None:
        with self._lock:
            if self.csrf == seen_token:
                self.csrf = self._request_csrf(self.security_context)

    def follow_sso(self, location: str) -> bool:
        """Complete a CAS single-sign-on round trip by hand.

        A service that has no session of its own yet (federated search, or
        3DSpace after its own cookie expired) redirects to 3DPassport, which
        redirects straight back with a service ticket while the passport
        cookie is still valid. Redirects are never followed automatically,
        so the chain is walked here, GET only and only across the configured
        hosts. True when a ticket was delivered back to a service host."""
        config = self.config
        allowed = {config.space_host, config.passport_host, config.fedsearch_host} - {""}
        url = location
        with self._lock:
            for _ in range(MAX_LOGIN_REDIRECTS):
                host = (urlsplit(url).hostname or "").lower()
                if host not in allowed:
                    return False
                self.redactor.add(*_ticket_values(url))
                try:
                    response = self._get(url)
                except (PlatformTimeout, PlatformHTTPError):
                    return False
                delivered = host != config.passport_host and "ticket=" in url
                target = response.headers.get("location")
                if response.status_code in (301, 302, 303, 307, 308) and target:
                    url = urljoin(url, target)
                    if delivered and (urlsplit(url).hostname or "").lower() == config.passport_host:
                        return False  # bounced straight back: the ticket was refused
                    continue
                if delivered:
                    self._remember_cookies()
                return delivered
        return False

    def _password(self) -> str:
        key = credential_key(self.config.passport_url, self.config.user)
        password = self.credentials.get(key)
        if not password:
            raise PlatformAuthRequired(
                "No stored 3DEXPERIENCE password for the configured user. Run "
                "`catia-mcp platform-login` on the CATIA machine (it stores the password in "
                "Windows Credential Manager); the password is never a tool argument."
            )
        self.redactor.add(password, quote(password, safe=""))
        return password

    def _get(self, url: str, **kwargs: Any) -> httpx.Response:
        try:
            return self.http.request(
                kwargs.pop("method", "GET"), url, timeout=LOGIN_TIMEOUT_S, **kwargs
            )
        except httpx.TimeoutException as error:
            raise PlatformTimeout(
                f"Timed out during platform login ({type(error).__name__}).", modified=False
            ) from None
        except httpx.HTTPError as error:
            raise PlatformHTTPError(
                self.redactor.scrub(f"Platform login could not connect: {error}")
            ) from None

    def _login(self) -> None:
        """Log in from scratch (lock held). Nothing is published until the
        user info, the security context and the CSRF token all exist; any
        failure on the way leaves the session logged out with an empty
        cookie jar."""
        password = self._password()
        self.user_info = None  # first: concurrent callers now wait on the lock
        self.http.cookies.clear()
        self.csrf = None
        started = time.monotonic()
        try:
            info = self._authenticate(password)
            context = self._choose_context(info)
            self._remember_cookies()
            token = self._request_csrf(context)
        except BaseException:
            self._reset()
            raise
        self.security_context = context
        self.csrf = token
        self.logged_in_at = time.time()
        self.generation += 1
        self.login_count += 1
        self.user_info = info  # last: this completes `logged_in`
        logger.info(
            "Platform login ok in %.1fs (login %d)", time.monotonic() - started, self.login_count
        )

    def _authenticate(self, password: str) -> dict[str, Any]:
        """The three passport hops; returns the person JSON."""
        config = self.config

        # Hop 1: login ticket.
        response = self._get(f"{config.passport_url}/login?action=get_auth_params")
        try:
            params = parse_json(response.text)
        except ValueError:
            params = None
        if response.status_code != 200 or not isinstance(params, dict):
            raise PlatformAuthRequired(
                f"3DPassport did not return login parameters (HTTP {response.status_code}). "
                "Check CATIA_MCP_3DX_PASSPORT_URL."
            )
        lt = params.get("lt")
        if params.get("response") != "login" or not lt:
            raise PlatformAuthRequired(
                "3DPassport did not offer a password login (response="
                f"{params.get('response')!r}). The tenant may require SSO or two-factor "
                "authentication, which a scripted login cannot complete."
            )
        self.redactor.add(str(lt))

        # Hop 2: credentials. The service URL has no /v1/ on purpose.
        service = (
            f"{config.space_url}{PERSON_PATH}"
            "?current=true&select=collabspaces&select=preferredcredentials"
        )
        if config.tenant:
            service += f"&tenant={quote(config.tenant, safe='')}"
        response = self._get(
            f"{config.passport_url}/login?service={quote(service, safe='')}",
            method="POST",
            data={
                "lt": lt,
                "username": config.user,
                "password": password,
                "rememberMe": "false",
            },
        )
        location = response.headers.get("location", "")
        if response.status_code not in (301, 302, 303) or "ticket=" not in location:
            raise PlatformAuthRequired(
                "3DPassport rejected the stored credentials (HTTP "
                f"{response.status_code}, no service ticket). Check the user name, store the "
                "password again with `catia-mcp platform-login`, and note that SSO or "
                "two-factor accounts cannot log in this way."
            )
        self.redactor.add(*_ticket_values(location))

        # Hop 3: follow the ticket redirect by hand, never off the two hosts.
        url = urljoin(f"{config.passport_url}/", location)
        for _ in range(MAX_LOGIN_REDIRECTS):
            host = (urlsplit(url).hostname or "").lower()
            if host not in (config.space_host, config.passport_host):
                raise PlatformAuthRequired(
                    "The login redirect points at a host that is neither the configured "
                    f"3DSpace nor 3DPassport host ({host or 'none'}); not following it."
                )
            response = self._get(url)
            if response.status_code in (301, 302, 303, 307, 308) and response.headers.get(
                "location"
            ):
                url = urljoin(url, response.headers["location"])
                continue
            break
        try:
            info = parse_json(response.text) if response.status_code // 100 == 2 else None
        except ValueError:
            info = None
        if isinstance(info, list) and info:
            info = info[0]
        if not isinstance(info, dict):
            raise PlatformAuthRequired(
                f"3DPassport accepted the credentials but 3DSpace refused the session (HTTP "
                f"{response.status_code}). The usual cause is an account that is not a member "
                "of this platform, or a wrong CATIA_MCP_3DX_SPACE_URL / CATIA_MCP_3DX_TENANT."
            )
        return info

    def _choose_context(self, user_info: dict[str, Any]) -> str:
        """The security context to use; raises without touching the session
        when the account offers none."""
        context = pick_security_context(
            user_info, self.context_override or self.config.security_context
        )
        if not context:
            raise PlatformAuthRequired(
                "The account has no collaborative-space credentials, so no security context "
                "can be selected. Set CATIA_MCP_3DX_SECURITY_CONTEXT "
                "(Role.Organization.CollabSpace)."
            )
        return context

    def _remember_cookies(self) -> None:
        self.redactor.add(*[cookie.value for cookie in self.http.cookies.jar if cookie.value])

    def _request_csrf(self, context: str) -> str:
        """Ask 3DSpace for a CSRF token under `context`; stores nothing on
        the session (the caller publishes it)."""
        url = f"{self.config.space_url}{CSRF_PATH}"
        if self.config.tenant:
            url += f"?tenant={quote(self.config.tenant, safe='')}"
        response = self._get(
            url, headers={"SecurityContext": context, "Accept": "application/json"}
        )
        token = None
        if response.status_code == 200:
            try:
                token = ((parse_json(response.text) or {}).get("csrf") or {}).get("value")
            except (ValueError, AttributeError):
                token = None
        if not token:
            raise PlatformAuthRequired(
                f"3DSpace did not issue a CSRF token (HTTP {response.status_code}). The "
                "session may have expired or the security context may be invalid."
            )
        token = str(token)
        self.redactor.add(token)
        self._remember_cookies()
        return token

    # ---------------------------------------------------------------- headers

    def headers(self, family: str) -> dict[str, str]:
        """Request headers for one service family (see module docstring)."""
        if family not in FAMILIES:
            raise ValueError(f"Unknown service family: {family}")
        ctx = self.security_context
        headers = {"Accept": "application/json"}
        if family in ("public", "fedsearch"):
            headers["SecurityContext"] = ctx
        else:
            headers["SecurityContext"] = f"ctx::{ctx}"
            headers["X-Requested-With"] = "XMLHttpRequest"
        if self.csrf:
            headers["ENO_CSRF_TOKEN"] = self.csrf
        return headers

    def query(self, family: str) -> list[tuple[str, str]]:
        """Query parameters every call of this family carries."""
        params: list[tuple[str, str]] = []
        if self.config.tenant:
            params.append(("tenant", self.config.tenant))
        if family == "cvservlet":
            params.append(("SecurityContext", f"ctx::{self.security_context}"))
        if family in ("internal", "cvservlet"):
            params.append(("xrequestedwith", "xmlhttprequest"))
        return params


def _ticket_values(location: str) -> list[str]:
    values = []
    for part in urlsplit(location).query.split("&"):
        if part.startswith("ticket="):
            values.append(part[len("ticket=") :])
    return values
