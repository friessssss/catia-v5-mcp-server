# 3DEXPERIENCE platform tools (web services)

The `catia_platform_*` tools read PLM data straight from the 3DEXPERIENCE
platform over HTTPS: search, item attributes, product structure, bills of
materials, representations, derived outputs and configurations. They do not
use CATIA at all, so they answer while CATIA is busy, showing a dialog, or
closed.

> **Validation status.** This layer was built from a set of working notes and
> scripts written against one R428 cloud tenant. Where those notes verified an
> endpoint, the table below says so. **Nothing in this code base has been run
> against a live platform yet**: the tests use a fake platform
> (`tests/fakes_platform.py`). Work through the [live validation
> checklist](#live-validation-checklist) before relying on a tool.

## Setup

### 1. Settings

Set these in the environment of the `catia-mcp` service (it reads the
environment at start: `catia-mcp stop`, then `catia-mcp start` after a change),
or pass them once to `catia-mcp platform-login`, which saves the non-secret
ones to `platform.json` in the state directory.

| Variable | Required | Meaning |
|---|---|---|
| `CATIA_MCP_3DX_SPACE_URL` | yes | 3DSpace root, e.g. `https://<tenant>-<region>-space.3dexperience.3ds.com/enovia`. `/enovia` is appended when the URL has no path. |
| `CATIA_MCP_3DX_PASSPORT_URL` | yes | 3DPassport root, e.g. `https://<tenant>-<region>.iam.3dexperience.3ds.com` or `https://<region>-ds-iam.3dexperience.3ds.com/3DPassport`. |
| `CATIA_MCP_3DX_USER` | yes | Platform login. |
| `CATIA_MCP_3DX_TENANT` | cloud | Tenant id (sent upper-cased as `tenant=`). Leave unset on premises. |
| `CATIA_MCP_3DX_SECURITY_CONTEXT` | no | `Role.Organization.CollabSpace`. Default: the account's preferred credentials, else its first collaborative space. |
| `CATIA_MCP_3DX_FEDSEARCH_URL` | no | Federated-search root. Default: the 3DSpace host with `-space` replaced by `-fedsearch`. |
| `CATIA_MCP_3DX_TIMEOUT` | no | Default request timeout in seconds (60). Long calls (expand, bulk reads) use their own longer timeouts. |
| `CATIA_MCP_3DX_CA_BUNDLE` | no | PEM file of CA certificates to trust instead of the operating system's store. |
| `CATIA_MCP_3DX_READONLY` | no | On by default. Set to `0` to allow platform writes (conversion jobs, downloads, non-GET raw requests). Read from the environment only, never from `platform.json`. |
| `CATIA_MCP_3DX_DOWNLOAD_HOSTS` | no | Comma-separated extra hosts a download ticket may point at (the tenant's file store), when it is outside the 3DSpace host's parent domain. |

The older names `X3D_ENOVIA`, `X3D_PASSPORT`, `X3D_TENANT`, `X3D_USERNAME`,
`X3D_SECURITY_CONTEXT` and `X3D_PASSWORD` are accepted as fallbacks.

URLs must be `https` (plain `http` only for `localhost`). TLS is verified
against the operating system's trust store, so a corporate TLS-inspecting
proxy whose root is installed in Windows works without extra settings.
Proxies are taken from the environment.

### 2. Password

```
catia-mcp platform-login --space-url https://... --passport-url https://... --tenant <TENANT> --user jane.doe
```

It asks for the password (not echoed), performs a test login, prints the
security context it would use, and stores the password in **Windows
Credential Manager** (generic credential `catia-mcp:3dx:<passport>:<user>`).
`catia-mcp platform-logout` removes it. `--no-verify` stores without a test
login.

Without pywin32 (non-Windows machines) there is no persistent store: put the
password in `CATIA_MCP_3DX_PASSWORD` in the service environment. Prefer the
credential manager on Windows: a user environment variable sits in the
registry in plain text.

The password is **never** a tool argument and never appears in a result, an
error or a log line. Passwords, CAS tickets, session cookies and CSRF tokens
are scrubbed from everything this layer returns or logs.

Accounts that require single sign-on or two-factor authentication cannot log
in with a scripted password login; the tools report `PLATFORM_AUTH_REQUIRED`.

### 3. Check

Call `catia_platform_status` (no network), then `catia_platform_login`.

## Tools

All tools return the standard result envelope. `data` carries the values;
`warnings` carries everything that makes the answer incomplete.

| Tool | What it does | Writes? |
|---|---|---|
| `catia_platform_status` | Configured? Logged in? Security context, read-only switch. No network call, no secrets. | no |
| `catia_platform_login` | Log in with the stored credentials; optionally switch security context or force a fresh login. | session only |
| `catia_platform_search` | Engineering-item search by text and/or maturity state, paged (`cursor`). `source=federated` queries the 3DSearch index. | no |
| `catia_platform_get_item` | One item by `id`, exact `name`, or `ein` (+ `revision`): attributes read live, optional mass/volume/area. | no |
| `catia_platform_expand` | Structure under an item as occurrence paths; `truncated` and `filtered_out_types` say what is missing. | no |
| `catia_platform_bom` | Multi-level BOM (indented or flat) with part numbers and quantities, optional configuration filter, attributes, measures, CSV export. | local CSV only |
| `catia_platform_list_representations` | Drawings and 3D shapes attached to an item. | no |
| `catia_platform_derived_outputs` | `rules`, `locate` (reads); `submit` a conversion job and `download` a file (writes). | submit, download |
| `catia_platform_configurations` | Configuration context, model versions, instance effectivity, expression evaluation. | no |
| `catia_platform_request` | Escape hatch: one request to `/resources/...` on the configured 3DSpace host. GET by default. | non-GET |

### Error codes

`PLATFORM_NOT_CONFIGURED` (settings missing), `PLATFORM_AUTH_REQUIRED` (no
stored password, rejected login, session cannot be re-established),
`PLATFORM_FORBIDDEN` (HTTP 403 with a fresh CSRF token: access or licence),
`PLATFORM_HTTP_ERROR` (any other failed call, an empty body, an HTML page),
`PLATFORM_TIMEOUT`, `PLATFORM_READONLY` (a write while read-only),
`CONFIRMATION_REQUIRED` (a write without `confirm=true`), `WRITE_PROTECTED`
(someone else's or Frozen/Released/Obsolete content), plus the usual
`INVALID_ARGUMENT`, `OBJECT_NOT_FOUND` and `AMBIGUOUS_TARGET`.

### Writes

Three things are platform writes, all refused while
`CATIA_MCP_3DX_READONLY` is on (the default):

- `catia_platform_derived_outputs action=submit` queues a server-side
  conversion job. It needs `confirm=true` (without it the call returns a
  preview of what would be submitted) and is refused when the item is owned by
  another user or is Frozen/Released/Obsolete, unless
  `override_protection=true`. If the owner and maturity cannot be read, the
  call is refused. This is the REST counterpart of the COM write guard and
  uses the same owner comparison and protected-state list.
- `catia_platform_derived_outputs action=download` requests a download ticket
  and writes a local file.
- `catia_platform_request` with any method other than GET; it needs
  `confirm=true`.

### Paging and caps

- Search: `limit` 1 to 1000 (platform limit), `next_cursor` for the next page.
- Expand and BOM: the structure is expanded once and kept in memory for five
  minutes; `cursor` pages through it without calling the platform again.
  `refresh=true` expands again.
- BOM enrichment reads only the rows of the returned page, unless `csv_path`
  is given: then every row is enriched and written.
- Enrichment records (part number, revision, state, owner, attributes) are
  cached on disk in `<state dir>/platform-cache/` for `cache_ttl_hours`
  (default 24). `refresh=true` or `cache_ttl_hours=0` reads live. Measures are
  never cached. An object is cached only once its part number is confirmed
  (bulkfetch returned one, or the attribute reader answered for it). Anything
  else is listed in `unresolved_ids` and read again on the next call, so a
  blank part number on such a row means "unknown", not "none".
- `catia_platform_request` caps the response at `max_chars`. Each path
  segment may hold only letters, digits and `_ . : $ ~ + -`; `.` and `..`
  segments, `;`, `%`, `//` and query strings are refused before anything is
  sent. The CSRF endpoint is not exposed, and CSRF/security-token values in a
  response body are masked.

## Platform behaviour worth knowing

The platform's usual failure is **HTTP 200 with less data than asked for**,
not an error. Every item below is handled in code and covered by a test.

1. **Login is three hops.** Get login parameters, post the credentials with
   redirects off, then follow the ticket redirect by hand on the same cookie
   jar. A 200 answer to the post, or a redirect without a ticket, means the
   credentials were rejected. A failure on the last hop usually means the
   account is not a member of the platform.
2. **The security context has two spellings.** Public REST takes
   `SecurityContext: Role.Org.Space`; internal UI services take
   `ctx::Role.Org.Space`, and the `cvservlet` services want it in the query
   string too. The organization can be a default-looking literal such as
   "Company Name": it is the real value.
3. **CSRF.** A token is fetched after login and sent on every call. Its
   lifetime is unknown, so an HTTP 403 triggers one refresh and one retry.
4. **Search `$top` is 1 to 1000** and **`totalItems` is the size of the page**,
   not the grand total. Paging ends on a short page or a page without a new id.
5. **No date predicate works** on the item search (HTTP 500), nor
   `ds6w:status`. The client refuses them up front. Filter on the returned
   `modified` value instead.
6. **An unknown `$mask` gives a generic HTTP 400** that reads like a query
   error. Only known masks are sent.
7. **Expand type filters are allowlists.** A type that is not named is dropped
   with everything beneath it, silently. The tools report
   `filtered_out_types`; pass `include_types` (or `[]` for no filter).
8. **Expand truncates at `$top`.** Detected by `totalItems > members` or a
   full page; recovered by expanding each child separately and stitching the
   paths. If the direct children alone exceed the limit, the result says
   `truncated: true`.
9. **Bulk fetch only serves references the engineering service owns.** Other
   types (electrical geometry, 3D shapes, drawings) and some references come
   back missing or without a part number; the BOM falls back to the attribute
   reader for those.
10. **The attribute reader accepts 20 ids per call.** More returns HTTP 200
    with an empty or short result. The client never sends more than the
    declared limit, splits and retries a short batch, and lists whatever is
    still unanswered. Every value arrives wrapped in a one-element list.
11. **Measures** (mass, volume, area) come from a different internal service.
    Its attribute lists mix real attributes with internal entries. Values come
    as numbers, sometimes also as `value||UNIT||value`; when no unit is given
    the SI unit is assumed and marked `unit_source: assumed-SI`. Only part of
    the objects have measures, and some that show a volume in the native client
    return none: absent is unknown, never zero. Centre of gravity and inertia
    are not available here.
12. **The internal expand stops silently at its path budget.** The client
    starts at 200,000 paths and multiplies by four, up to 2,000,000, while the
    result sits at the ceiling; at the maximum it reports `truncated: true`.
    Splitting per child cannot recover this kind of truncation.
13. **Paths are built per instance id.** Keying edges by (parent, child)
    collapses repeated instances and undercounts quantities, mostly fasteners.
    Instances without an id get placeholders, and both cases are counted.
14. **An unsupported select on the internal expand returns HTTP 200 with zero
    records.** The client retries once with the minimal select list and warns
    loudly if the answer is still empty.
15. **A configuration filter token only marks paths.** The `truncate`
    aggregation processor is what removes them; without it the output does not
    depend on the configuration.
16. **Only one filter form is accepted**: selection mode `150%`, view
    `Current`, Model *name* and version *code*. An unknown code is HTTP 500.
17. **Representations need the Details mask**, or `referencedObject` is absent.
18. **Derived-output rules**: `ruleType` is the trigger (`ondemand`, `promote`,
    `onXCADSave`); `sourceType` is the object type.
19. **Locate** needs complete referenced objects (id, type, source,
    relativePath) and answers HTTP 500 for a batch without a 3D shape, so all
    representations of an item are sent together. An item whose only
    representation is a drawing cannot be probed. The file list key is spelled
    `derivedOutputfiles`.
20. **Jobs** are submitted with `ruleID` (responses say `ruleId`). There is no
    job status service: run `locate` again later.
21. **JSON contains raw control characters**; it is parsed leniently.
22. **Identity is part number plus revision.** Names repeat across revisions
    and titles repeat across drawings. Part numbers lose leading zeros in
    spreadsheets, so they are compared with zeros stripped.

### Accuracy of configuration-filtered structures

The configured BOM uses an undocumented UI service. In the source notes,
compared with a same-day native export: part presence was close but not exact
(a low-teens number of parts unexplained out of about four thousand) and
occurrence counts matched exactly for about 81% of part numbers. Causes were
not fully resolved (multiple revisions of an assembly existing as separate
nodes, root scope, stale exports). Two practical consequences:

- choose the root deliberately: expanding a container that holds prototype
  branches over-includes by thousands of parts whatever the filter;
- treat quantities from a configured BOM as needing a check.

## Verified by the notes vs untested

"Verified" means the source notes record it working against a live R428 cloud
tenant. It does **not** mean this implementation has been run there.

| Area | Status in the notes | In this code |
|---|---|---|
| CAS login, security-context selection, CSRF fetch | Verified | Implemented, fake-tested |
| Re-login on 401 / redirect to passport, CSRF refresh on 403 | Not covered (no expiry handling existed) | Designed here, **untested live** |
| Single-sign-on round trip when a service (federated search) redirects to 3DPassport | Implicit (the scripts' HTTP library followed redirects) | Walked by hand across the configured hosts only; **untested live** |
| Concurrent requests on one session | Not covered | Lock around login/CSRF; **untested live** |
| Item search, masks, paging, maturity predicate | Verified | Implemented |
| Combining a text query with a state predicate | Not covered | Done client-side per page |
| `dseng:EngItem/{id}` (get) | Referenced only | **Untested** response shape |
| Public expand, truncation, split recovery | Verified | Implemented |
| Expand without type filters (the filter probe) | Used as a diagnostic | Implemented |
| Bulk fetch (50 per call) | Verified; server cap unknown | Implemented |
| Attribute reader, 20-id cap, `relIDs` | Verified | Implemented |
| Measures service, mixed lists, unit triple | Verified; batch size disputed (500 worked in one note, unknown in another) | 200 per call with a truncation probe; **untested live** |
| Internal expand with a filter token and truncate processor | Verified | Implemented |
| Internal expand **without** a token (`engine=internal`, no configuration) | No result recorded | **Untested** request shape |
| Version graph, filter compiler, filter XML | Verified | Implemented |
| Model name from `dspfl:Model/{id}` | Root resource verified; `name` field assumed | **Untested**; pass `configuration.model_name` if it fails |
| Effectivity grammar | Verified, except starred excluded versions | Implemented; starred leaf **untested** |
| `dscfg:Configured`, instance list, instance effectivity | Verified | Implemented |
| Representations (Details mask) | Verified | Implemented |
| Derived-output rules, Locate envelope, job submission | Verified | Implemented |
| Locate file entry fields, output id for download | **Untested** (no output existed) | Implemented as documented |
| Conversion job completing | Never observed | Not waited for |
| Download ticket and file retrieval | **Untested** in every respect | Three variants tried; **untested** |
| Federated search by `physicalid:` | Verified | Implemented; other query fields untested |
| Windows Credential Manager storage | n/a | **Untested on Windows** (fake API in tests) |
| On-premises platforms (no tenant, other context root) | Not covered | **Untested** |

## Live validation checklist

Run on the CATIA machine with a low-privilege account first. Record the
result of each line; anything that differs is a bug to report with the tool
result (it contains no secrets).

Setup and session
- [ ] `catia-mcp platform-login` with a correct password: prints the login and security context, stores the password.
- [ ] Same with a wrong password: "Login failed", nothing stored.
- [ ] Windows Credential Manager shows the `catia-mcp:3dx:...` entry; `catia-mcp platform-logout` removes it.
- [ ] `catia_platform_status` before any call: configured, not logged in, no network.
- [ ] `catia_platform_login`: `available_security_contexts` matches the account; switching context works.
- [ ] Leave the service idle past the session lifetime, then search: one transparent re-login (see `login_count` in status).
- [ ] After a long idle, a POST-based tool (e.g. get_item) succeeds: CSRF refresh works.
- [ ] `catia_platform_search source=federated query=physicalid:<id>` right after login: answers without a second password login.
- [ ] Search the log file for the password, `ticket=`, `ENO_CSRF_TOKEN` values and cookie values: none present.
- [ ] Behind the corporate proxy: TLS verifies without `CATIA_MCP_3DX_CA_BUNDLE`.

Search and items
- [ ] Search by text; by `state=RELEASED`; page with `cursor` past 1000 results without duplicates.
- [ ] `get_item` by id, by name, by EIN with and without leading zeros, by EIN + revision.
- [ ] `get_item` on an electrical geometry id returns attributes.
- [ ] `get_item include_measures=true` on a part with known mass: value and unit agree with the native client.

Structure and BOM
- [ ] `expand` depth 1 and -1 on a small assembly: path count equals the tree in the native client.
- [ ] `expand` on an assembly with non-allowlisted children: `filtered_out_types` names them.
- [ ] `expand` on a structure larger than 10,000 members: `recovered_by_splitting` true, not truncated.
- [ ] `bom` indented: quantities of a repeated fastener equal the native count.
- [ ] `bom` with `csv_path`: file opens in Excel with correct characters; part numbers keep leading zeros when imported as text.
- [ ] `bom` twice: second call reports cache hits; `refresh=true` reads live.
- [ ] `bom include_measures=true` on more than 200 parts: `measure_truncation_suspected` false and spot-checked values present.
- [ ] `bom` with `enrich=attributes` on more than 20 non-engineering objects: none unresolved.

Configuration
- [ ] `configurations action=context` on a configured product returns the Model id.
- [ ] `configurations action=versions` lists the model versions with codes.
- [ ] `configurations action=instance_effectivity` on a known restricted instance returns the expression; `evaluate` agrees with the native filter for two versions.
- [ ] `bom` with `configuration`: compare per-part-number occurrence counts with a same-day native export of the same root and version.
- [ ] `expand engine=internal` without a configuration: returns the same paths as `engine=public` (untested request shape).

Representations and derived outputs
- [ ] `list_representations` on a part with a drawing: both listed, both addressable.
- [ ] `derived_outputs action=rules`: matches the tenant's rules.
- [ ] `derived_outputs action=locate` on a part with an existing output: file fields (`file_id`, `format`, `filename`) populated.
- [ ] With read-only on: `submit` and `download` answer `PLATFORM_READONLY`.
- [ ] With read-only off, on a test part you own: `submit` without confirm previews; with confirm returns a job; `locate` later shows the file.
- [ ] `submit` on a Released part or someone else's part: `WRITE_PROTECTED` without `override_protection`.
- [ ] `download`: which variant worked (`variant` in the result), and the file opens.

Escape hatch
- [ ] `request` GET on a known resource works; a path outside `/resources/` or a full URL is refused; a POST is refused while read-only.
