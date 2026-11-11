"""A fake 3DEXPERIENCE platform for httpx.MockTransport.

It models the behaviours the platform client must survive, as recorded in
the notes the client was built from: the three-hop login, the two
SecurityContext spellings, CSRF, search paging whose totalItems is the page
size, expand allowlists and truncation, the silent 20-id attribute cap,
progressiveexpand's silent path budget, Locate's HTTP 500 without a 3D
shape, and JSON with raw control characters.

Every identifier here is a placeholder. Nothing comes from a real tenant.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlsplit

import httpx

from catia_mcp.platform.client import PlatformClient
from catia_mcp.platform.config import PlatformConfig
from catia_mcp.platform.credentials import MemoryCredentialStore, Redactor

SPACE_HOST = "example-tenant-eu1-space.3dexperience.example"
PASSPORT_HOST = "example-tenant-eu1.iam.3dexperience.example"
FEDSEARCH_HOST = "example-tenant-eu1-fedsearch.3dexperience.example"
SPACE = f"https://{SPACE_HOST}/enovia"
PASSPORT = f"https://{PASSPORT_HOST}"
TENANT = "EXAMPLE-TENANT"
USER = "jane.doe"
PASSWORD = "s3cret-Pa55word!"
CONTEXT = "VPLMCreator.Company Name.Common Space"
OTHER_CONTEXT = "VPLMViewer.Company Name.Other Space"
MODEL_NAME = "MV-EXAMPLE-00000001"
ENG = "/resources/v1/modeler/dseng/dseng:EngItem"
PDF_BYTES = b"%PDF-1.3 fake derived output\n"


def pid(n: int) -> str:
    return f"{n:032X}"


ROOT, SUB, BOLT, HARNESS, DOC, HIDDEN, BRACKET, BOLT_OLD = (pid(n) for n in range(1, 9))
MODEL = pid(100)
V = {name: pid(200 + i) for i, name in enumerate(["A", "B", "C", "F1", "F2", "F3", "F4"])}
REP_SHAPE, REP_DRAWING, REP_BOLT_DRAWING = pid(301), pid(302), pid(303)


def _item(n: str, name: str, title: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": n,
        "name": name,
        "title": title,
        "type": "VPMReference",
        "revision": "A",
        "state": "IN_WORK",
        "owner": USER,
        "modified": "09/01/2026 10:00:00 AM",
        "created": "08/01/2026 10:00:00 AM",
        "description": "",
        "ein": None,
        "attrs": {"Material_Group": "Mechanical", "Base_Unit": ["EA"]},
        "dseng": True,
        **extra,
    }


class FakePlatform:
    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {
            ROOT: _item(ROOT, "prd-EXAMPLE-00000001", "Top Assembly", ein="0001000"),
            SUB: _item(
                SUB,
                "prd-EXAMPLE-00000002",
                "Sub Assembly",
                ein="0001234",
                state="RELEASED",
                owner="john.roe",
                description="line one\nline two",
            ),
            BOLT: _item(
                BOLT,
                "prd-EXAMPLE-00000003",
                "Bolt M6",
                ein="0007654",
                revision="B",
                modified="09/05/2026 02:30:00 PM",
            ),
            BOLT_OLD: _item(
                BOLT_OLD, "prd-EXAMPLE-00000003", "Bolt M6 (old)", ein="0007654", state="RELEASED"
            ),
            HARNESS: _item(
                HARNESS,
                "elegeo-EXAMPLE-00000004",
                "Main Harness",
                ein="0003333",
                type="ElectricalGeometry",
                dseng=False,
            ),
            DOC: _item(DOC, "req-EXAMPLE-00000005", "Requirement", type="Requirement", dseng=False),
            HIDDEN: _item(HIDDEN, "prd-EXAMPLE-00000006", "Hidden Part", ein="0006666"),
            # dseng answers for it, but without a part number.
            BRACKET: _item(
                BRACKET, "prd-EXAMPLE-00000007", "Bracket", ein="0002222", dseng="noein"
            ),
        }
        self.children: dict[str, list[tuple[str, str]]] = {
            ROOT: [
                (pid(1001), SUB),
                (pid(1002), SUB),
                (pid(1003), BOLT),
                (pid(1004), BOLT),
                (pid(1005), BOLT),
                (pid(1006), HARNESS),
                (pid(1007), DOC),
            ],
            SUB: [(pid(1009), BOLT), (pid(1010), BOLT), (pid(1011), BRACKET)],
            DOC: [(pid(1008), HIDDEN)],
        }
        self.measures: dict[str, dict[str, Any]] = {
            BOLT: {"ds6w:weight": 0.008, "ds6w:volume": 1.027e-06, "ds6w:surface": 9.588e-04},
            BRACKET: {"ds6w:weight": "0.25||KILOGRAM||0.25", "ds6w:declaredWeight": 0.3},
        }
        self.reps: dict[str, list[dict[str, Any]]] = {
            ROOT: [
                self._rep(pid(401), REP_SHAPE, "ds3sh:3DShape", "ds3sh/ds3sh:3DShape"),
                self._rep(pid(402), REP_DRAWING, "dsdrw:Drawing", "dsdrw/dsdrw:Drawing"),
            ],
            BOLT: [self._rep(pid(403), REP_BOLT_DRAWING, "dsdrw:Drawing", "dsdrw/dsdrw:Drawing")],
        }
        self.rules = [
            {
                "ruleId": "RULE-PDF-ONDEMAND",
                "ruleType": "ondemand",
                "sourceType": "Drawing",
                "source": "CATDrawing",
                "target": "PDF (PDF_1_3)",
                "state": "RELEASED",
                "activation": "defaultactive",
                "category": "3DEXPERIENCE",
            },
            {
                "ruleId": "RULE-STEP-PROMOTE",
                "ruleType": "promote",
                "sourceType": "Part",
                "source": "CATPart",
                "target": "STEP (AP242E1)",
                "state": "RELEASED",
                "activation": "forcedactive",
                "category": "3DEXPERIENCE",
            },
        ]
        self.output_files: dict[str, list[dict[str, Any]]] = {}
        self.versions = [
            self._version("A", "Proto Build-A", "01", []),
            self._version("B", "Proto Build-B", "02", ["A"]),
            self._version("C", "Series", "03", ["B"]),
            self._version("F1", "Fork One", "F1", ["B"]),
            self._version("F2", "Fork One-Two", "F2", ["F1"]),
            self._version("F3", "Fork Three", "F3", ["F2"]),
            self._version("F4", "Fork Four", "F4", ["F3"]),
        ]
        # instances not effective for a model-version code
        self.config_excluded: dict[str, set[str]] = {"F3": {pid(1006), pid(1011)}}
        self.effectivity: dict[str, str] = {
            pid(1006): "Example Model: Model Version Fork One-F1< { Fork Three-F3 }"
        }

        # behaviour switches
        self.auth_failure = "401"  # or "redirect"
        self.password = PASSWORD
        self.sso_only = False
        self.member = True
        self.collab_limit = 20
        self.collab_over_limit = "empty"  # or "short"
        # attribute-reader answers that carry no usable record
        self.attributes_denied: set[str] = set()  # success: false, no data
        self.attributes_without_basic: set[str] = set()  # no basicData block
        self.attributes_dropped: set[str] = set()  # left out of a short HTTP 200
        self.expand_cap: int | None = None
        self.fetch_cap: int | None = None
        self.reject_label_selects = False
        self.download_needs = "bare"  # bare | ticket | session
        self.raw_newlines = True
        self.queued: dict[str, list[httpx.Response]] = {}
        self.fedsearch_needs_sso = False
        self.sso_enabled = True
        self.fed_sessions: set[str] = set()

        # session state
        self.sessions: set[str] = set()
        self.tickets: set[str] = set()
        self.login_tickets: set[str] = set()
        self.csrf = "csrf-token-1"
        self._n = 0
        self.logins = 0
        self.csrf_fetches = 0
        self.requests: list[dict[str, Any]] = []
        self.jobs: list[dict[str, Any]] = []

    # ------------------------------------------------------------- utilities

    @staticmethod
    def _rep(rep_instance: str, target: str, kind: str, path: str) -> dict[str, Any]:
        return {
            "id": rep_instance,
            "type": "VPMRepInstance",
            "name": f"rep-{target[-3:]}",
            "referencedObject": {
                "source": SPACE,
                "type": kind,
                "identifier": target,
                "id": target,
                "relativePath": f"/resources/v1/modeler/{path}/{target}",
            },
        }

    @staticmethod
    def _version(key: str, label: str, code: str, ancestors: list[str]) -> dict[str, Any]:
        return {
            "id": V[key],
            "label": label,
            "code": code,
            "maturity_nls": "In Work",
            "ancestors": [{"id": V[a]} for a in ancestors],
        }

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    def expire_session(self) -> None:
        self.sessions.clear()

    def expire_csrf(self) -> None:
        self._n += 1
        self.csrf = f"csrf-token-{self._n + 1}"

    def queue(self, path_part: str, *responses: httpx.Response) -> None:
        """Answer the next matching requests with these responses first."""
        self.queued.setdefault(path_part, []).extend(responses)

    def calls(self, path_part: str, method: str | None = None) -> list[dict[str, Any]]:
        return [
            r
            for r in self.requests
            if path_part in r["path"] and (method is None or r["method"] == method)
        ]

    def _json(self, payload: Any, status: int = 200, **headers: str) -> httpx.Response:
        text = json.dumps(payload)
        if self.raw_newlines:
            # The platform emits raw control characters inside strings.
            text = text.replace("\\n", "\n")
        return httpx.Response(
            status, content=text.encode(), headers={"content-type": "application/json", **headers}
        )

    @staticmethod
    def _html(status: int = 404) -> httpx.Response:
        return httpx.Response(
            status,
            content=b"<html><body>ENOVIA error page</body></html>",
            headers={"content-type": "text/html"},
        )

    # ---------------------------------------------------------------- handler

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = urlsplit(str(request.url))
        query = parse_qs(url.query, keep_blank_values=True)
        body: Any = None
        if request.content:
            try:
                body = json.loads(request.content)
            except ValueError:
                body = dict(parse_qsl(request.content.decode()))
        record = {
            "method": request.method,
            "host": url.hostname,
            "path": url.path,
            "query": query,
            "raw_query": url.query,
            "headers": dict(request.headers),
            "body": body,
        }
        self.requests.append(record)
        for part, responses in self.queued.items():
            if part in url.path and responses:
                return responses.pop(0)
        if url.hostname == PASSPORT_HOST:
            return self._passport(request, url, query, body)
        if url.hostname == SPACE_HOST:
            return self._space(request, url, query, body)
        if url.hostname == FEDSEARCH_HOST:
            return self._fedsearch(request, query, body)
        raise AssertionError(f"request to an unexpected host: {url.hostname}")

    # --------------------------------------------------------------- passport

    def _passport(self, request: httpx.Request, url: Any, query: dict, body: Any) -> httpx.Response:
        if url.path != "/login":
            return self._html()
        if request.method == "GET" and query.get("action") == ["get_auth_params"]:
            if self.sso_only:
                return self._json({"response": "sso"})
            self._n += 1
            lt = f"LT-{self._n}-fakeLoginTicket"
            self.login_tickets.add(lt)
            return self._json({"response": "login", "lt": lt})
        if request.method == "GET" and query.get("service") and self._cookie(request, "CASTGC"):
            # Single sign-on: a valid passport cookie earns a ticket at once.
            if not self.sso_enabled:
                return self._html(200)  # the login page
            self._n += 1
            ticket = f"ST-{self._n}-fakeSsoTicket"
            self.tickets.add(ticket)
            service = query["service"][0]
            joiner = "&" if "?" in service else "?"
            return httpx.Response(302, headers={"location": f"{service}{joiner}ticket={ticket}"})
        if request.method == "POST":
            service = (query.get("service") or [""])[0]
            ok = (
                isinstance(body, dict)
                and body.get("lt") in self.login_tickets
                and body.get("username") == USER
                and body.get("password") == self.password
                and body.get("rememberMe") == "false"
            )
            if not ok:
                return self._json({"response": "login", "errorMsgs": ["Invalid credentials"]})
            self._n += 1
            ticket = f"ST-{self._n}-fakeServiceTicket"
            self.tickets.add(ticket)
            return httpx.Response(
                302,
                headers={
                    "location": f"{service}&ticket={ticket}",
                    "set-cookie": f"CASTGC=TGT-{self._n}-fakeGrantingTicket; Path=/; Secure",
                },
            )
        return self._html()

    # ------------------------------------------------------------------ space

    def _cookie(self, request: httpx.Request, name: str) -> str | None:
        match = re.search(rf"{name}=([^;]+)", request.headers.get("cookie", ""))
        return match.group(1) if match else None

    def _space(self, request: httpx.Request, url: Any, query: dict, body: Any) -> httpx.Response:
        if not url.path.startswith("/enovia/"):
            return self._html()
        path = url.path[len("/enovia") :]
        if path.startswith("/files/"):
            return self._file(request, query)
        if path == "/resources/modeler/pno/person":
            ticket = (query.get("ticket") or [""])[0]
            if ticket in self.tickets:
                self.tickets.discard(ticket)
                if not self.member:
                    return self._json({"error": "not a member"}, 403)
                self._n += 1
                session = f"sess-{self._n}-fakeSessionCookie"
                self.sessions.add(session)
                self.logins += 1
                return self._json(
                    self.user_info(), **{"set-cookie": f"JSESSIONID={session}; Path=/"}
                )
        if self._cookie(request, "JSESSIONID") not in self.sessions:
            if self.auth_failure == "redirect":
                return httpx.Response(
                    302, headers={"location": f"{PASSPORT}/login?service={SPACE}/x"}
                )
            return self._json({"error": "unauthorized"}, 401)
        if query.get("tenant") != [TENANT]:
            return self._json({"error": "tenant missing"}, 400)
        if path == "/resources/v1/application/CSRF":
            self.csrf_fetches += 1
            return self._json({"csrf": {"name": "ENO_CSRF_TOKEN", "value": self.csrf}})
        if request.method != "GET" and request.headers.get("ENO_CSRF_TOKEN") != self.csrf:
            return self._json({"error": "CSRF token invalid"}, 403)

        header = request.headers.get("SecurityContext", "")
        internal = path.startswith(
            (
                "/cvservlet/",
                "/resources/v1/collabServices/",
                "/resources/v1/dslc/",
                "/resources/modeler/configuration/",
            )
        )
        if internal:
            if not header.startswith("ctx::") or query.get("xrequestedwith") != ["xmlhttprequest"]:
                return self._json({"error": "internal services need ctx:: and xrequestedwith"}, 400)
            if path.startswith("/cvservlet/") and query.get("SecurityContext") != [header]:
                return self._json({"error": "cvservlet needs SecurityContext in the query"}, 400)
        elif header.startswith("ctx::") or not header:
            return self._json({"error": "public services need the bare SecurityContext"}, 400)
        return self._route(request, path, query, body)

    def user_info(self) -> dict[str, Any]:
        role, org, space = CONTEXT.split(".")
        other_role, _, other_space = OTHER_CONTEXT.split(".")
        return {
            "name": USER,
            "email": "jane.doe@example.com",
            "preferredcredentials": {
                "role": {"name": role},
                "organization": {"name": org},
                "collabspace": {"name": space},
            },
            "collabspaces": [
                {
                    "name": space,
                    "couples": [{"role": {"name": role}, "organization": {"name": org}}],
                },
                {
                    "name": other_space,
                    "couples": [{"role": {"name": other_role}, "organization": {"name": org}}],
                },
            ],
        }

    def _route(self, request: httpx.Request, path: str, query: dict, body: Any) -> httpx.Response:
        method = request.method
        if path == "/resources/modeler/pno/person":
            return self._json(self.user_info())
        if path == f"{ENG}/search" and method == "GET":
            return self._search(query)
        if path == f"{ENG}/bulkfetch" and method == "POST":
            return self._bulkfetch(body)
        if path == "/resources/v1/collabServices/attributes/op/read" and method == "POST":
            return self._attributes(body)
        if path == "/cvservlet/fetch/v2" and method == "POST":
            return self._fetch(body)
        if path == "/cvservlet/progressiveexpand/v2" and method == "POST":
            return self._progressive(body, query)
        if path == "/resources/v1/dslc/versiongraph":
            if method != "POST":
                return self._json({"error": "method not allowed"}, 405)
            if not isinstance(body, dict) or "graphRequests" not in body:
                return self._json(
                    {"errorID": 400, "errorMessage": "Input JSON missing key: graphRequests."}, 400
                )
            if body["graphRequests"][0]["id"] != MODEL:
                return self._json({"graphs": [{"versions": []}]})
            return self._json({"graphs": [{"versions": self.versions}]})
        if path.endswith("/filteringServices/createVolatileFilter") and method == "POST":
            return self._volatile_filter(body)
        if path == f"/resources/v1/modeler/dspfl/dspfl:Model/{MODEL}":
            return self._json({"member": [{"id": MODEL, "name": MODEL_NAME, "title": "Example"}]})
        if path == "/resources/v1/modeler/dsdo/dsdo:DerivedOutputRules":
            return self._json(
                {
                    "totalItems": len(self.rules),
                    "member": [{"derivedOutputRule": r} for r in self.rules],
                }
            )
        if path == "/resources/v1/modeler/dsdo/dsdo:DerivedOutputs/Locate" and method == "POST":
            return self._locate(body)
        if path == "/resources/v1/modeler/dsdo/dsdo:DerivedOutputJobs":
            if method != "POST":
                return self._json({"error": "URI not Found."}, 404)
            return self._job(body)
        if path.endswith("/DownloadTicket") and method == "POST":
            return self._json(
                {
                    "success": True,
                    "statusCode": 200,
                    "data": {
                        "doid": path.split("/")[-4],
                        "dataelements": {
                            "ticketURL": f"{SPACE}/files/out.pdf",
                            "ticket": "FCS-fakeDownloadTicket-0001",
                            "filename": "out.pdf",
                        },
                    },
                }
            )
        match = re.fullmatch(rf"{re.escape(ENG)}/([^/]+)(/.*)?", path)
        if match:
            return self._item_route(match.group(1), match.group(2) or "", method, query, body)
        if path == "/resources/v1/custom/echo":
            return self._json({"echo": {"method": method, "query": query, "body": body}})
        if path == "/resources/v1/custom/big":
            return self._json({"blob": "x" * 5000})
        return self._html()

    # ----------------------------------------------------------------- dseng

    def _member(self, item: dict[str, Any], details: bool = True) -> dict[str, Any]:
        out = {
            k: item[k]
            for k in ("id", "name", "title", "type", "revision", "state", "owner", "modified")
        }
        out["created"] = item["created"]
        out["description"] = item["description"]
        if details:
            out["dseng:EnterpriseReference"] = (
                {"partNumber": item["ein"]} if item["ein"] and item["dseng"] is True else {}
            )
            out["dseno:EnterpriseAttributes"] = dict(item["attrs"])
        return out

    def _search(self, query: dict) -> httpx.Response:
        top = int((query.get("$top") or ["50"])[0])
        skip = int((query.get("$skip") or ["0"])[0])
        mask = (query.get("$mask") or ["dskern:Mask.Default"])[0]
        text = (query.get("$searchStr") or [""])[0]
        if not 1 <= top <= 1000:
            return self._json({"error": "top must range from 1 to 1000"}, 400)
        if not mask.startswith(("dskern:Mask.Default", "dsmveng:EngItemMask.")):
            return self._json({"error": "Bad Request"}, 400)
        if re.search(r"modified|created|ds6w:status", text):
            return self._json({"error": "Internal Server Error"}, 500)
        pool = [i for i in self.items.values() if i["type"] == "VPMReference"]
        state = re.fullmatch(r'current:"(.+)"', text)
        if state:
            hits = [i for i in pool if i["state"] == state.group(1)]
        else:
            low = text.lower()
            hits = [
                i
                for i in pool
                if low in i["name"].lower()
                or low in i["title"].lower()
                or low.lstrip("0") == str(i["ein"] or "").lstrip("0")
            ]
        page = hits[skip : skip + top]
        # totalItems is the number of members in this page, not the grand total.
        return self._json({"totalItems": len(page), "member": [self._member(i) for i in page]})

    def _bulkfetch(self, body: Any) -> httpx.Response:
        if not isinstance(body, list):
            return self._json({"error": "Bad Request"}, 400)
        members = []
        for key in body:
            item = self.items.get(key)
            if item and item["dseng"]:
                member = self._member(item)
                if item["dseng"] == "noein":
                    member["dseng:EnterpriseReference"] = {}
                members.append(member)
        return self._json({"totalItems": len(members), "member": members})

    def _item_route(
        self, key: str, rest: str, method: str, query: dict, body: Any
    ) -> httpx.Response:
        item = self.items.get(key)
        if rest == "/expand" and method == "POST":
            if item is None:
                return self._json({"error": "not found"}, 404)
            return self._expand(key, body, int((query.get("$top") or ["10000"])[0]))
        if item is None or not item["dseng"]:
            return self._json({"error": "URI not Found."}, 404)
        if rest == "" and method == "GET":
            return self._json({"totalItems": 1, "member": [self._member(item)]})
        if rest == "/dseng:EngRepInstance":
            detailed = query.get("$mask") == ["dsmveng:EngRepInstanceMask.Details"]
            members = []
            for rep in self.reps.get(key, []):
                rep = dict(rep)
                if not detailed:
                    rep.pop("referencedObject")
                members.append({"engRepInstance": rep})
            return self._json({"totalItems": len(members), "member": members})
        if rest == "/dseng:EngInstance":
            top = int((query.get("$top") or ["50"])[0])
            skip = int((query.get("$skip") or ["0"])[0])
            rows = [
                {
                    "id": inst,
                    "name": f"inst-{inst[-4:]}",
                    "hasEffectivity": "TRUE" if inst in self.effectivity else "FALSE",
                }
                for inst, _child in self.children.get(key, [])
            ]
            return self._json({"member": rows[skip : skip + top]})
        match = re.fullmatch(r"/dseng:EngInstance/([^/]+)/dscfg:Filterable", rest)
        if match:
            inst = match.group(1)
            if inst not in {i for i, _c in self.children.get(key, [])}:
                return self._json({"error": "URI not Found."}, 404)
            return self._json(
                {
                    "member": [
                        {
                            "effectivityContent": {
                                "Effectivity_Current_Evolution": self.effectivity.get(inst, ""),
                                "Effectivity_Projected_Evolution": "",
                                "Effectivity_Variant": "",
                            }
                        }
                    ]
                }
            )
        if rest == "/dscfg:Configured":
            if query.get("$mask") == ["dsmvcfg:ConfiguredDetails"]:
                return self._json({"error": "Bad Request"}, 400)
            return self._json(
                {
                    "member": [
                        {
                            "enabledCriteria": "ModelVersion",
                            "configurationCtxt": [{"id": MODEL, "type": "Model"}],
                        }
                    ]
                }
            )
        return self._json({"error": "URI not Found."}, 404)

    def _expand(self, root: str, body: Any, top: int) -> httpx.Response:
        body = body or {}
        depth = body.get("expandDepth", 1)
        allow_bo = body.get("type_filter_bo")
        allow_rel = body.get("type_filter_rel")
        objects: dict[str, dict[str, Any]] = {root: self._member(self.items[root], details=False)}
        instances: list[dict[str, Any]] = []
        paths: list[dict[str, Any]] = []

        def walk(path: list[str], level: int) -> None:
            if depth != -1 and level >= depth:
                return
            for inst, child in self.children.get(path[-1], []):
                kind = self.items[child]["type"]
                if allow_bo is not None and kind not in allow_bo:
                    continue  # dropped with its whole subtree, silently
                if allow_rel is not None and "VPMInstance" not in allow_rel:
                    continue
                objects.setdefault(child, self._member(self.items[child], details=False))
                instances.append({"id": inst, "type": "VPMInstance", "name": f"inst-{inst[-4:]}"})
                step = [*path, inst, child]
                paths.append({"Path": step})
                walk(step, level + 1)

        walk([root], 0)
        everything = [*objects.values(), *instances, *paths]
        cap = min(top, self.expand_cap) if self.expand_cap else top
        return self._json({"totalItems": len(everything), "member": everything[:cap]})

    # --------------------------------------------------------------- internal

    def _attributes(self, body: Any) -> httpx.Response:
        ids = list((body or {}).get("busIDs") or []) + list((body or {}).get("relIDs") or [])
        options = {"maxMultiSelectionLimit": str(self.collab_limit)}
        if len(ids) > self.collab_limit:
            if self.collab_over_limit == "empty":
                return self._json({"options": options, "results": []})
            ids = ids[: self.collab_limit]
        results = []
        for key in ids:
            item = self.items.get(key)
            if not item or key in self.attributes_dropped:
                continue
            if key in self.attributes_denied:
                results.append(
                    {
                        "physicalID": key,
                        "success": False,
                        "notification": {"message": "No read access"},
                    }
                )
                continue
            data = {
                "V_PartNumber": item["ein"] or "",
                "V_Name": item["title"],
                "V_description": item["description"],
                "PLM_ExternalID": item["name"],
                **item["attrs"],
            }
            basic = {
                "revision": item["revision"],
                "current": item["state"],
                "owner": item["owner"],
                "policy": "VPLM_SMB_Definition",
                "organization": "Company Name",
                "modified": item["modified"],
            }
            result = {
                "physicalID": key,
                "type": item["type"],
                "metatype": "businessobject",
                "success": True,
                "data": [
                    {"name": k, "value": v if isinstance(v, list) else [v]} for k, v in data.items()
                ],
                "basicData": [{"name": k, "value": [v]} for k, v in basic.items()],
            }
            if key in self.attributes_without_basic:
                del result["basicData"]
            results.append(result)
        return self._json({"options": options, "results": results})

    def _fetch(self, body: Any) -> httpx.Response:
        ids = list((body or {}).get("physicalid") or [])
        if self.fetch_cap is not None:
            ids = ids[: self.fetch_cap]
        results = []
        for key in ids:
            if key not in self.items:
                continue
            attributes: list[dict[str, Any]] = [
                {"format": "internal", "name": "resourceid", "type": "string", "value": key},
                {"format": "internal", "name": "preview_url", "type": "string", "value": "/p.png"},
                {"format": "attribute", "name": "physicalid", "type": "string", "value": key},
            ]
            for name, value in (self.measures.get(key) or {}).items():
                kind = "uom" if isinstance(value, str) else "double"
                attributes.append(
                    {"format": "attribute", "name": name, "type": kind, "value": value}
                )
            results.append({"sort": 0, "attributes": attributes})
        return self._json({"infos": {"nresults": len(results)}, "results": results})

    def _progressive(self, body: Any, query: dict) -> httpx.Response:
        if query.get("output_format") != ["cvjson"]:
            return self._html(200)
        expand = body["batch"]["expands"][0]
        root = expand["root"]["physical_id"]
        limit = expand["parameters"]["limit_max_path"]
        selects = body["outputs"]["select_object"]
        allowed = {"physicalid", "ds6w:type", "ds6w:globalType", "ds6w:label", "ds6w:identifier"}
        if self.reject_label_selects:
            allowed -= {"ds6w:label", "ds6w:identifier"}
        if not set(selects) <= allowed:
            return self._json({"infos": {"kind": "InstRef"}, "results": []})  # 200, zero records
        token = _find(expand.get("filter"), "config_filter")
        truncating = any("truncate" in p for p in expand.get("aggregation_processors") or [])
        excluded: set[str] = set()
        if token and truncating:  # the token alone only marks paths
            code = bytes.fromhex(token[6:]).decode()
            excluded = self.config_excluded.get(code, set())
        records: list[dict[str, Any]] = []
        seen_refs: set[str] = set()
        seen_instances: set[str] = set()
        count = 0

        def ref(key: str) -> None:
            if key in seen_refs:
                return
            seen_refs.add(key)
            item = self.items[key]
            record = {"physicalid": key.lower(), "ds6w:type": item["type"], "ds6w:globalType": "x"}
            if "ds6w:label" in selects:
                record["ds6w:label"] = item["title"]
                record["ds6w:identifier"] = item["name"]
            records.append(record)

        def walk(key: str) -> bool:
            nonlocal count
            for inst, child in self.children.get(key, []):
                if inst in excluded:
                    continue
                if count >= limit:
                    return False  # silent stop: no error, no flag
                count += 1
                if inst not in seen_instances:
                    seen_instances.add(inst)
                    records.append(
                        {"ds6w:type": "VPMInstance", "from": key, "to": child, "resourceid": inst}
                    )
                ref(child)
                if not walk(child):
                    return False
            return True

        ref(root)
        walk(root)
        # attachments are not structure
        records.append(
            {"ds6w:type": "VPMRepInstance", "from": root, "to": REP_SHAPE, "resourceid": pid(401)}
        )
        records.append({"physicalid": REP_SHAPE, "ds6w:type": "3DShape"})
        return self._json({"infos": {"kind": "InstRef"}, "execution_infos": {}, "results": records})

    def _volatile_filter(self, body: Any) -> httpx.Response:
        xml = body["expression"]["content"]
        code = re.search(r'Revision="([^"]+)"', xml).group(1)
        name = re.search(r'<Single Name="([^"]+)"', xml).group(1)
        known = {v["code"] for v in self.versions}
        if (
            'SelectionMode="150%"' not in xml
            or 'SelectionView="Current"' not in xml
            or name != MODEL_NAME
            or code not in known
            or body["dictionary"]["id"]["pid"] != MODEL
        ):
            return self._json({"error": f"Object ProductState {code} is not valid"}, 500)
        return self._json(
            {
                "filterBinaryForExpand": "666C74" + code.encode().hex().upper(),
                "filterExpression": [{"content": f"{name}-{code}"}],
            }
        )

    # ----------------------------------------------------------------- dsdo

    def _locate(self, body: Any) -> httpx.Response:
        refs = (body or {}).get("referencedObject") or []
        if any(r.get("id") is None for r in refs):
            return self._json({"error": "Internal Server Error"}, 500)
        if any(not all(r.get(k) for k in ("id", "type", "source", "relativePath")) for r in refs):
            return self._json({"error": "Bad Request"}, 400)
        if not any("3DShape" in r["type"] for r in refs):
            return self._json({"error": "Error in Get Derived Output Info"}, 500)
        members = [
            {
                "derivedOutputs": {
                    "id": r["id"],
                    "referencedObject": {
                        **r,
                        "source": "3DSpace",
                        "relativePath": r["relativePath"].lstrip("/"),
                    },
                    # capital O, lowercase f
                    "derivedOutputfiles": [
                        {"derivedOutputFile": f} for f in self.output_files.get(r["id"], [])
                    ],
                }
            }
            for r in refs
        ]
        return self._json({"totalItems": len(members), "member": members})

    def _job(self, body: Any) -> httpx.Response:
        request = ((body or {}).get("conversionRequests") or [{}])[0]
        if "ruleID" not in request or "referencedObject" not in request:
            return self._json({"error": "Bad Request"}, 400)
        self.jobs.append(request)
        return self._json(
            {
                "totalItems": 1,
                "member": [
                    {
                        "name": f"DOJob_rep_A_{len(self.jobs)}",
                        "id": pid(900 + len(self.jobs)),
                        "title": "job",
                        "target": "PDF",
                        "status": "Created",
                    }
                ],
            }
        )

    def _file(self, request: httpx.Request, query: dict) -> httpx.Response:
        has_session = self._cookie(request, "JSESSIONID") in self.sessions
        has_ticket = bool(query.get("ticket"))
        ok = (
            self.download_needs == "bare"
            or (self.download_needs == "ticket" and has_ticket)
            or (self.download_needs == "session" and has_session)
        )
        if not ok:
            return self._html(200)
        return httpx.Response(200, content=PDF_BYTES, headers={"content-type": "application/pdf"})

    # -------------------------------------------------------------- fedsearch

    def _fedsearch(self, request: httpx.Request, query: dict, body: Any) -> httpx.Response:
        if request.url.path != "/federated/search":
            return self._html()
        ticket = (query.get("ticket") or [""])[0]
        if ticket in self.tickets:
            self.tickets.discard(ticket)
            self.fed_sessions.add("fed-1-fakeFedCookie")
            return httpx.Response(
                405, headers={"set-cookie": "FEDSESSION=fed-1-fakeFedCookie; Path=/"}
            )
        if (
            self.fedsearch_needs_sso
            and self._cookie(request, "FEDSESSION") not in self.fed_sessions
        ):
            service = f"https://{FEDSEARCH_HOST}/federated/search"
            return httpx.Response(302, headers={"location": f"{PASSPORT}/login?service={service}"})
        if request.method != "POST":
            return self._html()
        if query.get("tenant") != [TENANT] or request.headers.get("SecurityContext") != CONTEXT:
            return self._json({"error": "bad request"}, 400)
        text = (body or {}).get("query", "")
        hits = []
        if text.startswith("physicalid:"):
            key = text.split(":", 1)[1].upper()
            if key in self.items:
                hits.append(
                    {"attributes": [{"name": "resourceid", "value": key}], "source": "3dspace"}
                )
        return self._json({"results": hits, "nmatch": len(hits)})


def _find(node: Any, key: str) -> Any:
    if isinstance(node, dict):
        if key in node:
            return node[key]
        for value in node.values():
            found = _find(value, key)
            if found is not None:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _find(value, key)
            if found is not None:
                return found
    return None


def make_config(**overrides: Any) -> PlatformConfig:
    values: dict[str, Any] = {
        "space_url": SPACE,
        "passport_url": PASSPORT,
        "tenant": TENANT,
        "user": USER,
        "timeout_s": 5.0,
        "readonly": True,
    }
    values.update(overrides)
    return PlatformConfig(**values)


def make_client(
    fake: FakePlatform | None = None, *, password: str | None = PASSWORD, **overrides: Any
) -> tuple[PlatformClient, FakePlatform]:
    """A client wired to a fake platform; never sleeps on retries."""
    fake = fake or FakePlatform()
    client = PlatformClient(
        make_config(**overrides),
        MemoryCredentialStore(default=password),
        fake.transport(),
        sleep=lambda _s: None,
        redactor=Redactor(),
    )
    return client, fake
