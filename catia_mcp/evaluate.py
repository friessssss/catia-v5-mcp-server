"""Out-parameter calls through SystemService.Evaluate.

Late-bound pywin32 passes Python values by value, so a member that returns
its result through an out-parameter (PLMNewService.PLMCreate, the
3DEXPERIENCE measurables' GetCOfG and DistanceMinTo) leaves it untouched.
These helpers run a small VBScript function inside CATIA that declares the
out variables locally and returns them; the same route the V5 measurement
code already uses for filled arrays.

Unlike the probes in automation.py, these helpers DO call the named method.
Every input value travels as an Evaluate parameter and is never spliced into
the script text; only the method name is, and it must be an identifier
chosen by the server, never by a caller.
"""

from __future__ import annotations

import re
from typing import Any

# CATScriptLanguage.CATVBScriptLanguage
_VBSCRIPT = 0
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _check_identifier(name: str) -> str:
    if not _IDENTIFIER.match(name or ""):
        raise ValueError(f"Not a valid automation member name: {name!r}")
    return name


def _signature(count: int) -> tuple[str, str]:
    names = [f"p{i}" for i in range(count)]
    return ", ".join(["o", *names]), ", ".join(names)


def call_out_object(app: Any, obj: Any, method: str, *in_args: Any) -> Any:
    """``obj.method(in_args..., r)`` where ``r`` is an out-parameter; return r."""
    _check_identifier(method)
    signature, args = _signature(len(in_args))
    call_args = f"{args}, r" if args else "r"
    code = (
        f"Public Function catia_mcp_obj({signature})\n"
        "    Dim r\n"
        f"    o.{method} {call_args}\n"
        "    If IsObject(r) Then\n"
        "        Set catia_mcp_obj = r\n"
        "    Else\n"
        "        catia_mcp_obj = r\n"
        "    End If\n"
        "End Function\n"
    )
    return app.SystemService.Evaluate(code, _VBSCRIPT, "catia_mcp_obj", [obj, *in_args])


def call_out_values(app: Any, obj: Any, method: str, n_out: int, *in_args: Any) -> list[Any]:
    """``obj.method(in_args..., r0, ..., rN)`` with scalar out-parameters."""
    _check_identifier(method)
    if n_out < 1:
        raise ValueError("n_out must be at least 1")
    signature, args = _signature(len(in_args))
    outs = ", ".join(f"r{i}" for i in range(n_out))
    call_args = ", ".join(part for part in (args, outs) if part)
    code = (
        f"Public Function catia_mcp_vals({signature})\n"
        f"    Dim {outs}\n"
        f"    o.{method} {call_args}\n"
        f"    catia_mcp_vals = Array({outs})\n"
        "End Function\n"
    )
    return list(app.SystemService.Evaluate(code, _VBSCRIPT, "catia_mcp_vals", [obj, *in_args]))
