"""`catia-mcp platform-login` / `platform-logout` helpers."""

from __future__ import annotations

import io

import pytest
from fakes_platform import PASSPORT, PASSWORD, SPACE, TENANT, USER, FakePlatform

from catia_mcp.platform import cli
from catia_mcp.platform.config import config_path, load_config
from catia_mcp.platform.credentials import MemoryCredentialStore, credential_key

SETTINGS = ["--space-url", SPACE, "--passport-url", PASSPORT, "--tenant", TENANT, "--user", USER]
KEY = credential_key(PASSPORT, USER)


class Vault(MemoryCredentialStore):
    name = "test-vault"
    persistent = True


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("CATIA_MCP_3DX_SPACE_URL", "CATIA_MCP_3DX_PASSPORT_URL", "CATIA_MCP_3DX_USER"):
        monkeypatch.delenv(name, raising=False)
    for name in ("X3D_ENOVIA", "X3D_PASSPORT", "X3D_USERNAME", "X3D_PASSWORD"):
        monkeypatch.delenv(name, raising=False)


def test_login_verifies_then_stores_the_password_and_the_settings():
    fake, vault, out = FakePlatform(), Vault(), io.StringIO()
    prompts = []

    def prompt(text):
        prompts.append(text)
        return PASSWORD

    code = cli.login(SETTINGS, store=vault, prompt=prompt, transport=fake.transport(), out=out)
    assert code == 0 and vault.get(KEY) == PASSWORD and fake.logins == 1
    assert prompts == [f"3DEXPERIENCE password for {USER}: "]
    text = out.getvalue()
    assert "Logged in as jane.doe" in text and "test-vault" in text
    assert "Other security contexts" in text and PASSWORD not in text
    config = load_config({})  # the settings were persisted to platform.json
    assert config.space_url == SPACE and config.user == USER and config.tenant == TENANT
    stored = config_path().read_text()
    assert PASSWORD not in stored and "space_url" in stored


def test_login_with_a_wrong_password_stores_nothing():
    fake, vault, out = FakePlatform(), Vault(), io.StringIO()
    code = cli.login(
        SETTINGS,
        store=vault,
        prompt=lambda _t: "wrong-password",
        transport=fake.transport(),
        out=out,
    )
    assert code == 1 and vault.get(KEY) is None
    assert "PLATFORM_AUTH_REQUIRED" in out.getvalue() and "Nothing was stored" in out.getvalue()
    assert "wrong-password" not in out.getvalue()


def test_login_no_verify_empty_password_and_missing_settings():
    fake, vault, out = FakePlatform(), Vault(), io.StringIO()
    assert cli.login(["--user", USER], store=vault, prompt=lambda _t: "x", out=out) == 2
    assert "Not configured" in out.getvalue() and "CATIA_MCP_3DX_SPACE_URL" in out.getvalue()
    assert cli.login(SETTINGS, store=vault, prompt=lambda _t: "", out=out) == 1
    assert vault.get(KEY) is None
    code = cli.login(
        [*SETTINGS, "--no-verify"], store=vault, prompt=lambda _t: "unchecked", out=out
    )
    assert code == 0 and vault.get(KEY) == "unchecked" and fake.requests == []


def test_login_without_a_persistent_store_explains_the_environment_fallback():
    out = io.StringIO()
    code = cli.login(SETTINGS, store=MemoryCredentialStore(), prompt=lambda _t: PASSWORD, out=out)
    assert code == 2 and "CATIA_MCP_3DX_PASSWORD" in out.getvalue()


def test_logout_removes_the_stored_password():
    vault, out = Vault({KEY: PASSWORD}), io.StringIO()
    assert cli.logout([], store=vault, out=out) == 0  # nothing configured yet
    assert "nothing to remove" in out.getvalue() and vault.get(KEY) == PASSWORD
    cli.login([*SETTINGS, "--no-verify"], store=vault, prompt=lambda _t: PASSWORD, out=out)
    assert cli.logout([], store=vault, out=out) == 0 and vault.get(KEY) is None
    assert "Stored password removed" in out.getvalue()
    assert cli.logout([], store=vault, out=out) == 0
    assert "No stored password was found" in out.getvalue()
