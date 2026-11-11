"""`catia-mcp platform-login` / `platform-logout`.

Plain functions for the server's command table: each takes the remaining
command-line arguments and returns a process exit code. The password is
read with getpass (never echoed, never an argument) and stored in the
Windows Credential Manager.
"""

from __future__ import annotations

import argparse
import getpass
import sys
from collections.abc import Callable, Sequence
from typing import Any

import httpx

from catia_mcp.errors import CATIAToolError
from catia_mcp.platform.client import PlatformClient
from catia_mcp.platform.config import load_config, write_file
from catia_mcp.platform.credentials import (
    CredentialStore,
    MemoryCredentialStore,
    credential_key,
    default_store,
)

_SETTINGS = (
    ("--space-url", "space_url", "3DSpace URL, e.g. https://<tenant>-<region>-space.../enovia"),
    ("--passport-url", "passport_url", "3DPassport URL"),
    ("--fedsearch-url", "fedsearch_url", "federated-search URL (optional)"),
    ("--tenant", "tenant", "tenant id (cloud)"),
    ("--user", "user", "3DEXPERIENCE login"),
    ("--security-context", "security_context", "Role.Organization.CollabSpace (optional)"),
    ("--ca-bundle", "ca_bundle", "PEM file with the CA certificates to trust (optional)"),
)


def _parser(prog: str, description: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=prog, description=description)
    for flag, _key, text in _SETTINGS:
        parser.add_argument(flag, help=text)
    return parser


def _apply_settings(args: argparse.Namespace) -> None:
    given = {
        key: getattr(args, key)
        for _flag, key, _text in _SETTINGS
        if getattr(args, key, None) not in (None, "")
    }
    if given:
        write_file(given)


def login(
    argv: Sequence[str] | None = None,
    *,
    store: CredentialStore | None = None,
    prompt: Callable[[str], str] = getpass.getpass,
    transport: httpx.BaseTransport | None = None,
    out: Any = None,
) -> int:
    """Store the platform password after checking that it logs in."""
    out = out or sys.stdout
    parser = _parser(
        "catia-mcp platform-login",
        "Store the 3DEXPERIENCE password for the platform tools (Windows Credential Manager).",
    )
    parser.add_argument(
        "--no-verify", action="store_true", help="store the password without a test login"
    )
    args = parser.parse_args(list(argv or []))
    try:
        _apply_settings(args)
        config = load_config().require()
    except (CATIAToolError, ValueError) as error:
        print(f"Not configured: {error}", file=out)
        return 2
    store = store or default_store()
    if not store.persistent:
        print(
            "No persistent credential store is available on this machine (Windows Credential "
            "Manager needs pywin32). Set CATIA_MCP_3DX_PASSWORD in the service environment "
            "instead.",
            file=out,
        )
        return 2
    password = prompt(f"3DEXPERIENCE password for {config.user}: ")
    if not password:
        print("No password entered; nothing stored.", file=out)
        return 1
    key = credential_key(config.passport_url, config.user)
    if not args.no_verify:
        client = PlatformClient(config, MemoryCredentialStore({key: password}), transport)
        try:
            state = client.login(force=True)
        except CATIAToolError as error:
            print(f"Login failed ({error.code}): {error}", file=out)
            print("Nothing was stored.", file=out)
            return 1
        finally:
            client.close()
        print(
            f"Logged in as {state.get('login_name')} with security context "
            f"{state.get('security_context')}.",
            file=out,
        )
        others = [
            c
            for c in state.get("available_security_contexts") or []
            if c != state.get("security_context")
        ]
        if others:
            print("Other security contexts: " + ", ".join(others[:20]), file=out)
    store.set(key, password)
    print(
        f"Password stored in {store.name}. Restart the service (catia-mcp stop / start) if "
        "you changed settings.",
        file=out,
    )
    return 0


def logout(
    argv: Sequence[str] | None = None,
    *,
    store: CredentialStore | None = None,
    out: Any = None,
) -> int:
    """Remove the stored platform password."""
    out = out or sys.stdout
    parser = argparse.ArgumentParser(
        prog="catia-mcp platform-logout", description="Remove the stored 3DEXPERIENCE password."
    )
    parser.parse_args(list(argv or []))
    config = load_config()
    if not (config.passport_url and config.user):
        print("No platform user is configured; nothing to remove.", file=out)
        return 0
    store = store or default_store()
    removed = store.delete(credential_key(config.passport_url, config.user))
    print(
        "Stored password removed."
        if removed
        else "No stored password was found (a password in CATIA_MCP_3DX_PASSWORD stays).",
        file=out,
    )
    return 0
