"""Platform client: configuration, credentials, login, retries, typed errors."""

from __future__ import annotations

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fakes_platform import (
    CONTEXT,
    OTHER_CONTEXT,
    PASSPORT,
    PASSPORT_HOST,
    PASSWORD,
    SPACE,
    SPACE_HOST,
    TENANT,
    USER,
    FakePlatform,
    make_client,
    make_config,
)

from catia_mcp.platform import config as config_module
from catia_mcp.platform.client import PlatformClient, encode_query
from catia_mcp.platform.config import load_config, write_file
from catia_mcp.platform.credentials import (
    REDACTOR,
    ChainCredentialStore,
    EnvCredentialStore,
    MemoryCredentialStore,
    Redactor,
    WinCredentialStore,
    credential_key,
    default_store,
)
from catia_mcp.platform.errors import (
    PlatformAuthRequired,
    PlatformForbidden,
    PlatformHTTPError,
    PlatformNotConfigured,
    PlatformTimeout,
)
from catia_mcp.platform.session import pick_security_context, security_contexts

ECHO = "/resources/v1/custom/echo"

# ---------------------------------------------------------------------- config


def test_config_env_wins_over_legacy_names_and_file():
    write_file({"space_url": "https://file-space.example/enovia", "user": "file.user"})
    env = {
        "CATIA_MCP_3DX_SPACE_URL": "https://new-space.example/enovia/",
        "X3D_ENOVIA": "https://old-space.example/enovia",
        "X3D_PASSPORT": "https://old-passport.example",
        "X3D_TENANT": "example-tenant",
        "X3D_SECURITY_CONTEXT": "ctx::Role.Org.Space",
        "CATIA_MCP_3DX_TIMEOUT": "120",
    }
    config = load_config(env)
    assert config.space_url == "https://new-space.example/enovia"
    assert config.passport_url == "https://old-passport.example"  # legacy name as fallback
    assert config.user == "file.user"  # platform.json as last resort
    assert config.tenant == "EXAMPLE-TENANT"  # upper-cased
    assert config.security_context == "Role.Org.Space"  # stored bare
    assert config.timeout_s == 120.0
    assert config.configured and config.require() is config


def test_config_space_url_gets_the_enovia_root_only_when_it_has_no_path():
    assert load_config({"CATIA_MCP_3DX_SPACE_URL": "https://s.example"}).space_url == (
        "https://s.example/enovia"
    )
    assert load_config({"CATIA_MCP_3DX_SPACE_URL": "https://s.example/3dspace"}).space_url == (
        "https://s.example/3dspace"
    )


def test_config_readonly_defaults_on_and_is_never_read_from_the_file(tmp_path):
    assert load_config({}).readonly is True
    assert load_config({"CATIA_MCP_3DX_READONLY": "0"}).readonly is False
    assert load_config({"CATIA_MCP_3DX_READONLY": "off"}).readonly is False
    assert load_config({"CATIA_MCP_3DX_READONLY": "yes"}).readonly is True
    config_module.config_path().write_text(json.dumps({"readonly": "0", "user": "u"}))
    assert load_config({}).readonly is True
    with pytest.raises(ValueError, match="Not a platform setting"):
        write_file({"readonly": "0"})
    with pytest.raises(ValueError, match="Not a platform setting"):
        write_file({"password": "x"})


def test_missing_config_is_platform_not_configured_and_names_the_settings():
    config = load_config({"CATIA_MCP_3DX_USER": "jane.doe"})
    assert config.missing == ["CATIA_MCP_3DX_SPACE_URL", "CATIA_MCP_3DX_PASSPORT_URL"]
    with pytest.raises(PlatformNotConfigured) as caught:
        config.require()
    assert caught.value.code == "PLATFORM_NOT_CONFIGURED"
    assert caught.value.modified is False
    assert "CATIA_MCP_3DX_SPACE_URL" in str(caught.value)


@pytest.mark.parametrize(
    "url",
    ["http://space.example/enovia", "ftp://space.example", "https://u:p@space.example/enovia"],
)
def test_config_refuses_plain_http_and_urls_with_credentials(url):
    with pytest.raises(PlatformNotConfigured):
        make_config(space_url=url).require()
    assert make_config(
        space_url="http://localhost:8080/enovia", passport_url="http://127.0.0.1"
    ).require()


def test_fedsearch_host_is_derived_from_the_space_host_unless_configured():
    assert (
        make_config().fedsearch_base == "https://example-tenant-eu1-fedsearch.3dexperience.example"
    )
    assert make_config(fedsearch_url="https://fs.example").fedsearch_base == "https://fs.example"
    assert make_config(space_url="https://onprem.example/3dspace").fedsearch_base == ""


def test_missing_ca_bundle_is_a_configuration_error(tmp_path):
    with pytest.raises(PlatformNotConfigured, match="CA_BUNDLE"):
        make_config(ca_bundle=str(tmp_path / "nope.pem")).require()


# ----------------------------------------------------------------- credentials


class FakeWin32Cred:
    CRED_TYPE_GENERIC = 1
    CRED_PERSIST_LOCAL_MACHINE = 2

    def __init__(self):
        self.vault = {}

    def CredWrite(self, cred, flags):
        self.vault[cred["TargetName"]] = cred

    def CredRead(self, target, kind):
        cred = self.vault[target]  # KeyError stands in for pywintypes.error
        return {**cred, "CredentialBlob": cred["CredentialBlob"].encode("utf-16-le")}

    def CredDelete(self, target, kind, flags):
        del self.vault[target]


def test_windows_credential_store_round_trip_with_a_fake_api():
    api = FakeWin32Cred()
    store = WinCredentialStore(api)
    key = credential_key(PASSPORT + "/", USER)
    assert key == credential_key(PASSPORT, USER)
    assert store.get(key) is None
    store.set(key, "pä55 wörd")
    assert api.vault[key]["UserName"] == USER
    assert store.get(key) == "pä55 wörd"
    assert store.delete(key) is True and store.delete(key) is False
    assert store.get(key) is None


def test_credential_chain_prefers_the_vault_and_falls_back_to_the_environment():
    vault = WinCredentialStore(FakeWin32Cred())
    chain = ChainCredentialStore([vault, EnvCredentialStore({"X3D_PASSWORD": "from-env"})])
    assert chain.get("k") == "from-env" and chain.source("k") == "environment"
    chain.set("k", "from-vault")
    assert chain.get("k") == "from-vault" and chain.source("k") == "windows-credential-manager"
    assert EnvCredentialStore({"CATIA_MCP_3DX_PASSWORD": "a", "X3D_PASSWORD": "b"}).get("k") == "a"


def test_default_store_without_pywin32_is_environment_only():
    store = default_store({})
    assert store.get("anything") is None
    if not store.persistent:  # macOS / Linux development machines
        with pytest.raises(NotImplementedError, match="CATIA_MCP_3DX_PASSWORD"):
            store.set("k", "v")


def test_redactor_scrubs_known_secrets_and_secret_looking_pairs():
    redactor = Redactor()
    redactor.add("hunter2-long", None, "ab")  # too-short values are not registered
    text = redactor.scrub(
        "GET https://x/y?ticket=ST-123-abcdef&tenant=T password=hunter2-long "
        "Cookie: JSESSIONID=abc123; ENO_CSRF_TOKEN: tok-9 TGT-55-zzzz ab"
    )
    for secret in ("ST-123-abcdef", "hunter2-long", "abc123", "tok-9", "TGT-55-zzzz"):
        assert secret not in text
    assert "tenant=T" in text and text.endswith(" ab")
    data = redactor.scrub_data({"a": ["x hunter2-long y"], "ticket count": 3})
    assert data == {"a": ["x [redacted] y"], "ticket count": 3}


# ----------------------------------------------------------------------- login


def test_security_context_selection_order():
    info = FakePlatform().user_info()
    assert security_contexts(info) == [CONTEXT, OTHER_CONTEXT]
    assert pick_security_context(info, "ctx::A.B.C") == "A.B.C"  # explicit override
    assert pick_security_context(info) == CONTEXT  # preferredcredentials
    del info["preferredcredentials"]
    info["collabspaces"].reverse()
    assert pick_security_context(info) == OTHER_CONTEXT  # first collabspace couple
    assert pick_security_context({}) == ""


def test_login_is_three_hops_with_a_manual_redirect_follow():
    client, fake = make_client()
    state = client.login()
    hops = [(r["method"], r["host"], r["path"]) for r in fake.requests]
    assert hops == [
        ("GET", PASSPORT_HOST, "/login"),
        ("POST", PASSPORT_HOST, "/login"),
        ("GET", SPACE_HOST, "/enovia/resources/modeler/pno/person"),
        ("GET", SPACE_HOST, "/enovia/resources/v1/application/CSRF"),
    ]
    post = fake.requests[1]
    service = post["query"]["service"][0]
    # The service URL has no /v1/ and carries the tenant.
    assert service.startswith(f"{SPACE}/resources/modeler/pno/person?current=true")
    assert f"tenant={TENANT}" in service and "select=preferredcredentials" in service
    assert post["body"] == {
        "lt": post["body"]["lt"],
        "username": USER,
        "password": PASSWORD,
        "rememberMe": "false",
    }
    assert PASSWORD not in post["raw_query"]
    assert "ticket=ST-" in fake.requests[2]["raw_query"]
    assert state["logged_in"] and state["security_context"] == CONTEXT
    assert state["available_security_contexts"] == [CONTEXT, OTHER_CONTEXT]
    assert state["login_name"] == USER
    assert not any(PASSWORD in str(v) for v in state.values())


def test_status_makes_no_network_call_and_reveals_no_secret():
    client, fake = make_client()
    status = client.status()
    assert status["configured"] and not status["logged_in"]
    assert status["credential_source"] == "memory" and fake.requests == []
    client.login()
    text = json.dumps(client.status())
    assert PASSWORD not in text and fake.csrf not in text and "sess-" not in text


def test_configured_and_session_security_context_override():
    client, _fake = make_client(security_context=OTHER_CONTEXT)
    assert client.login()["security_context"] == OTHER_CONTEXT
    state = client.login(security_context="ctx::Made.Up.Space")
    assert state["security_context"] == "Made.Up.Space"
    assert state["security_context_known_to_account"] is False


def test_missing_password_is_auth_required_before_any_request():
    client, fake = make_client(password=None)
    with pytest.raises(PlatformAuthRequired, match="platform-login") as caught:
        client.call("GET", ECHO)
    assert caught.value.code == "PLATFORM_AUTH_REQUIRED" and fake.requests == []


def test_rejected_credentials_never_echo_the_password():
    client, fake = make_client()
    fake.password = "something-else"
    with pytest.raises(PlatformAuthRequired, match="rejected") as caught:
        client.login()
    assert PASSWORD not in str(caught.value)
    assert not client.status()["logged_in"]


def test_sso_only_passport_and_non_member_account_are_auth_required():
    client, fake = make_client()
    fake.sso_only = True
    with pytest.raises(PlatformAuthRequired, match="SSO"):
        client.login()
    client, fake = make_client()
    fake.member = False
    with pytest.raises(PlatformAuthRequired, match="not a member"):
        client.login()


def test_login_redirect_to_a_foreign_host_is_not_followed():
    client, fake = make_client()

    def evil(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.host == PASSPORT_HOST:
            return httpx.Response(
                302, headers={"location": "https://evil.example/steal?ticket=ST-1-x"}
            )
        return fake.handler(request)

    client._transport = httpx.MockTransport(evil)
    with pytest.raises(PlatformAuthRequired, match="neither"):
        client.login()
    assert all(r["host"] != "evil.example" for r in fake.requests)


def test_not_configured_client_raises_before_any_request():
    fake = FakePlatform()
    client = PlatformClient(make_config(space_url=""), MemoryCredentialStore(), fake.transport())
    assert client.status()["configured"] is False
    with pytest.raises(PlatformNotConfigured):
        client.call("GET", ECHO)
    assert fake.requests == []


# -------------------------------------------------------------------- requests


def test_public_and_internal_families_spell_the_security_context_differently():
    client, fake = make_client()
    client.call("GET", ECHO, params={"$top": 5, "$mask": "dsmveng:EngItemMask.Details"})
    public = fake.requests[-1]
    assert public["headers"]["securitycontext"] == CONTEXT
    assert public["headers"]["eno_csrf_token"] == fake.csrf
    assert "x-requested-with" not in public["headers"]
    # everything is percent-encoded, `$` and `:` included
    assert (
        "%24top=5" in public["raw_query"] and "dsmveng%3AEngItemMask.Details" in public["raw_query"]
    )
    assert public["query"]["tenant"] == [TENANT]

    client.call("POST", "/cvservlet/fetch/v2", family="cvservlet", body={"physicalid": []})
    internal = fake.requests[-1]
    assert internal["headers"]["securitycontext"] == f"ctx::{CONTEXT}"
    assert internal["headers"]["x-requested-with"] == "XMLHttpRequest"
    assert internal["query"]["SecurityContext"] == [f"ctx::{CONTEXT}"]
    assert (
        "SecurityContext=ctx%3A%3AVPLMCreator.Company%20Name.Common%20Space"
        in internal["raw_query"]
    )
    assert internal["query"]["xrequestedwith"] == ["xmlhttprequest"]


def test_encode_query_drops_none_and_spells_booleans():
    assert encode_query([("a", None), ("b", True), ("c d", "x/y")]) == "b=true&c%20d=x%2Fy"


@pytest.mark.parametrize("mode", ["401", "redirect"])
def test_expired_session_triggers_exactly_one_transparent_relogin(mode):
    client, fake = make_client()
    fake.auth_failure = mode
    assert client.call("GET", ECHO)["echo"]["method"] == "GET"
    fake.expire_session()
    assert client.call("POST", ECHO, body={"x": 1})["echo"]["body"] == {"x": 1}
    assert fake.logins == 2
    assert len(fake.calls(ECHO, "POST")) == 2  # the 401, then the retry


def test_persistent_401_is_auth_required_after_one_relogin():
    client, fake = make_client()
    client.login()
    fake.queue(ECHO, httpx.Response(401), httpx.Response(401), httpx.Response(401))
    with pytest.raises(PlatformAuthRequired, match="after a fresh login") as caught:
        client.call("GET", ECHO)
    assert fake.logins == 2 and len(fake.calls(ECHO)) == 2
    assert caught.value.status_code == 401


def test_stale_csrf_token_is_refreshed_once_and_the_call_retried():
    client, fake = make_client()
    client.login()
    old = fake.csrf
    fake.expire_csrf()
    assert client.call("POST", ECHO, body={})["echo"]["method"] == "POST"
    posts = fake.calls(ECHO, "POST")
    assert [p["headers"]["eno_csrf_token"] for p in posts] == [old, fake.csrf]
    assert fake.csrf_fetches == 2 and fake.logins == 1


def test_persistent_403_is_platform_forbidden():
    client, fake = make_client()
    client.login()
    fake.queue(ECHO, httpx.Response(403, json={"error": "no licence"}), httpx.Response(403))
    with pytest.raises(PlatformForbidden) as caught:
        client.call("POST", ECHO, body={})
    assert caught.value.code == "PLATFORM_FORBIDDEN" and len(fake.calls(ECHO)) == 2


def test_gets_are_retried_with_backoff_and_posts_are_not():
    fake = FakePlatform()
    slept: list[float] = []
    client = PlatformClient(
        make_config(), MemoryCredentialStore(default=PASSWORD), fake.transport(), sleep=slept.append
    )
    client.login()
    fake.queue(ECHO, httpx.Response(503), httpx.Response(429, headers={"retry-after": "3"}))
    assert client.call("GET", ECHO)["echo"]["method"] == "GET"
    assert slept == [0.5, 3.0] and len(fake.calls(ECHO)) == 3

    fake.queue(ECHO, httpx.Response(503, json={"error": "busy"}))
    with pytest.raises(PlatformHTTPError, match="HTTP 503"):
        client.call("POST", ECHO, body={})
    assert len(fake.calls(ECHO, "POST")) == 1 and len(slept) == 2


def test_retries_are_bounded_and_http_500_is_never_retried():
    client, fake = make_client()
    client.login()
    fake.queue(ECHO, *[httpx.Response(503) for _ in range(5)])
    with pytest.raises(PlatformHTTPError, match="HTTP 503"):
        client.call("GET", ECHO)
    assert len(fake.calls(ECHO)) == 3  # one try plus two retries
    fake.queued.clear()
    fake.queue(ECHO, httpx.Response(500, json={"error": "bad predicate"}))
    with pytest.raises(PlatformHTTPError, match="bad predicate") as caught:
        client.call("GET", ECHO)
    assert caught.value.status_code == 500 and len(fake.calls(ECHO)) == 4


def _timing_out(fake: FakePlatform, times: int) -> httpx.MockTransport:
    left = {"n": times}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/custom/echo") and left["n"] > 0:
            left["n"] -= 1
            fake.requests.append({"method": request.method, "path": request.url.path, "host": "t"})
            raise httpx.ReadTimeout("slow", request=request)
        return fake.handler(request)

    return httpx.MockTransport(handler)


def test_timeouts_are_typed_and_say_whether_a_write_may_have_happened():
    fake = FakePlatform()
    client = PlatformClient(
        make_config(),
        MemoryCredentialStore(default=PASSWORD),
        _timing_out(fake, 99),
        sleep=lambda _s: None,
    )
    with pytest.raises(PlatformTimeout) as caught:
        client.call("GET", ECHO)
    assert caught.value.code == "PLATFORM_TIMEOUT" and caught.value.modified is False
    assert len(fake.calls(ECHO)) == 3  # GET: retried twice
    with pytest.raises(PlatformTimeout) as caught:
        client.call("POST", ECHO, body={})
    assert caught.value.modified is None  # a POST may have been processed
    assert len(fake.calls(ECHO, "POST")) == 1

    fake = FakePlatform()
    client = PlatformClient(
        make_config(),
        MemoryCredentialStore(default=PASSWORD),
        _timing_out(fake, 1),
        sleep=lambda _s: None,
    )
    assert client.call("GET", ECHO)["echo"]["method"] == "GET"  # one timeout, then fine


def test_empty_body_html_and_unexpected_redirect_are_errors_not_empty_results():
    client, fake = make_client()
    client.login()
    fake.queue(ECHO, httpx.Response(200, content=b""))
    with pytest.raises(PlatformHTTPError, match="empty body"):
        client.call("GET", ECHO)
    with pytest.raises(PlatformHTTPError, match="HTTP 404.*HTML error page"):
        client.call("GET", "/resources/v1/no/such/service")
    fake.queue(ECHO, httpx.Response(200, content=b"<html>login</html>"))
    with pytest.raises(PlatformHTTPError, match="HTML page instead of JSON"):
        client.call("GET", ECHO)
    fake.queue(ECHO, httpx.Response(302, headers={"location": "https://elsewhere.example/x"}))
    with pytest.raises(PlatformHTTPError, match="HTTP 302"):
        client.call("GET", ECHO)
    assert all(r["host"] in (SPACE_HOST, PASSPORT_HOST) for r in fake.requests)


def test_json_with_raw_control_characters_is_parsed():
    client, fake = make_client()
    client.login()
    fake.queue(ECHO, httpx.Response(200, content=b'{"description": "line one\nline two\ttab"}'))
    assert client.call("GET", ECHO) == {"description": "line one\nline two\ttab"}


def test_error_messages_are_scrubbed_of_session_secrets():
    client, fake = make_client()
    client.login()
    leak = f"token {fake.csrf} cookie {next(iter(fake.sessions))} pw {PASSWORD}"
    fake.queue(ECHO, httpx.Response(400, json={"error": leak}))
    with pytest.raises(PlatformHTTPError) as caught:
        client.call("GET", ECHO)
    message = str(caught.value)
    assert "[redacted]" in message
    for secret in (fake.csrf, PASSWORD, "sess-"):
        assert secret not in message


def test_no_secret_reaches_the_log(caplog):
    fake = FakePlatform()
    client = PlatformClient(
        make_config(),
        MemoryCredentialStore(default=PASSWORD),
        fake.transport(),
        sleep=lambda _s: None,
    )  # default redactor: the one the log filter uses
    with caplog.at_level(logging.DEBUG):
        client.call("GET", ECHO)
        fake.expire_session()
        client.call("POST", ECHO, body={})
        fake.queue(ECHO, httpx.Response(400, json={"error": f"bad {fake.csrf}"}))
        with pytest.raises(PlatformHTTPError):
            client.call("GET", ECHO)
        logging.getLogger("catia_mcp.platform").warning("debug dump ticket=ST-9-leak %s", fake.csrf)
    text = caplog.text
    assert "Platform login ok" in text and "GET /resources/v1/custom/echo -> 200" in text
    secrets = [PASSWORD, fake.csrf, "ST-9-leak", "fakeServiceTicket", "fakeLoginTicket"]
    secrets += list(fake.sessions)
    for secret in secrets:
        assert secret not in text, secret
    assert REDACTOR.scrub(PASSWORD) == "[redacted]"


def test_concurrent_calls_after_expiry_share_a_single_relogin():
    client, fake = make_client()
    client.login()
    fake.expire_session()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda i: client.call("GET", ECHO, params={"i": i}), range(24)))
    assert len(results) == 24 and all(r["echo"]["method"] == "GET" for r in results)
    assert fake.logins == 2


def test_logout_clears_the_session_and_the_next_call_logs_in_again():
    client, fake = make_client()
    client.login()
    client.logout()
    assert client.status()["logged_in"] is False
    client.call("GET", ECHO)
    assert fake.logins == 2


def test_download_host_allowlist():
    client, _fake = make_client(download_hosts=("files.cdn.example",))
    ok = client.download_host_allowed
    assert ok(f"https://{SPACE_HOST}/enovia/files/a.pdf")
    assert ok("https://example-tenant-eu1-fcs.3dexperience.example/t/abc")  # same parent domain
    assert ok("https://files.cdn.example/x")
    assert not ok("https://evil.example/x")
    assert not ok(f"http://{SPACE_HOST}/enovia/files/a.pdf")  # never plain http


def test_a_service_without_its_own_session_is_reached_by_a_manual_sso_round_trip():
    client, fake = make_client()
    fake.fedsearch_needs_sso = True
    body = {"query": "physicalid:X"}
    assert client.call(
        "POST", "/federated/search", family="fedsearch", target="fedsearch", body=body
    )
    fed = [
        (r["method"], bool(r["query"].get("ticket")))
        for r in fake.requests
        if "fedsearch" in r["host"]
    ]
    # redirected, ticket delivered by GET, then the original POST again
    assert fed == [("POST", False), ("GET", True), ("POST", False)]
    assert fake.logins == 1  # no second password login was needed
    assert all(r["host"].endswith(".3dexperience.example") for r in fake.requests)


def test_sso_round_trip_that_ends_on_the_login_page_falls_back_to_one_relogin():
    client, fake = make_client()
    fake.fedsearch_needs_sso = True
    fake.sso_enabled = False
    with pytest.raises(PlatformAuthRequired, match="after a fresh login"):
        client.call("POST", "/federated/search", family="fedsearch", target="fedsearch", body={})
    assert fake.logins == 2


def test_login_without_collabspace_does_not_leave_session_logged_in():
    client, fake = make_client()
    fake.user_info = lambda: {"name": USER}  # no credentials to build a context from
    for _ in range(2):
        with pytest.raises(PlatformAuthRequired, match="security context"):
            client.call("GET", ECHO)
        status = client.status()
        assert status["logged_in"] is False and status["security_context"] is None
        assert status["csrf_token_held"] is False and status["login_count"] == 0
        assert status["login_name"] is None
        assert len(client.session.http.cookies.jar) == 0
    # Nothing was ever sent to a service with an empty SecurityContext.
    assert fake.calls("/custom/echo") == [] and fake.csrf_fetches == 0
    assert fake.logins == 2  # each call tried a whole login again


def test_csrf_failure_during_login_rolls_back():
    client, fake = make_client()
    fake.queue("/application/CSRF", httpx.Response(500))
    with pytest.raises(PlatformAuthRequired, match="CSRF"):
        client.call("GET", ECHO)
    status = client.status()
    assert status["logged_in"] is False and status["login_count"] == 0
    assert len(client.session.http.cookies.jar) == 0 and fake.calls("/custom/echo") == []
    assert client.call("GET", ECHO)["echo"]["method"] == "GET"
    status = client.status()
    assert status["logged_in"] and status["csrf_token_held"] and status["login_count"] == 1
    assert fake.logins == 2


def test_failed_forced_relogin_drops_the_old_session_state():
    client, fake = make_client()
    client.login()
    fake.user_info = lambda: {"name": USER}
    with pytest.raises(PlatformAuthRequired):
        client.login(force=True)
    status = client.status()
    assert status["logged_in"] is False and status["security_context"] is None
    assert status["csrf_token_held"] is False


def test_context_reselection_failure_keeps_the_working_session():
    client, _fake = make_client()
    client.login()
    session = client.session
    session.user_info = {"name": USER}  # the account lost its credentials list
    session.config  # noqa: B018 -- configured, no override
    with pytest.raises(PlatformAuthRequired, match="security context"):
        session.login()
    assert session.security_context == CONTEXT  # not blanked by the failed selection


def test_concurrent_first_login_never_sends_without_context_or_csrf():
    client, fake = make_client(readonly=False)
    session = client.session
    in_csrf, release = threading.Event(), threading.Event()
    real = session._request_csrf

    def slow(context):
        in_csrf.set()
        assert release.wait(5)
        return real(context)

    session._request_csrf = slow
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(session.ensure)
        assert in_csrf.wait(5)
        # Mid-login: nothing is published yet, so nobody can skip the lock.
        assert session.logged_in is False and session.user_info is None
        assert session.csrf is None
        second = pool.submit(client.call, "POST", ECHO, body={"x": 1})
        time.sleep(0.05)
        assert fake.calls("/custom/echo") == []  # the POST waits for the login
        release.set()
        first.result(5)
        assert second.result(5)["echo"]["body"] == {"x": 1}
    sent = fake.calls("/custom/echo")
    assert len(sent) == 1
    assert sent[0]["headers"]["securitycontext"] == CONTEXT
    assert sent[0]["headers"]["eno_csrf_token"] == fake.csrf
    assert fake.csrf_fetches == 1 and fake.logins == 1
