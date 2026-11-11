# CATIA V5 & 3DEXPERIENCE MCP Server

> Connect AI agents to Dassault Systemes CATIA V5 and CATIA 3DEXPERIENCE (V6) via the Model Context Protocol (MCP) — works with Claude, Cursor, Windsurf, Cline, VS Code, Codex and any MCP-compatible client.

[![Release](https://img.shields.io/github/v/release/daiemon12/catia-v5-mcp-server)](https://github.com/daiemon12/catia-v5-mcp-server/releases)
[![CI](https://github.com/daiemon12/catia-v5-mcp-server/actions/workflows/ci.yml/badge.svg)](https://github.com/daiemon12/catia-v5-mcp-server/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Clones](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/daiemon12/catia-v5-mcp-server/main/traffic/badge-clones.json)](traffic/clones.json)
[![Views](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/daiemon12/catia-v5-mcp-server/main/traffic/badge-views.json)](traffic/views.json)

The first open-source MCP server for CATIA V5, now also driving CATIA on the 3DEXPERIENCE platform. Drive parametric CAD modeling, measurement, drawing export and COM automation in natural language, from any AI agent that speaks MCP. The platform is detected when the server connects; the same tools work on both.

Install it once and it runs in the background, like Autodesk's Fusion MCP: a
local endpoint at `http://127.0.0.1:8765/mcp` shared by every client, that
attaches to CATIA whenever you start it. The agent can see the model
(`catia_screenshot` returns the picture from any view direction), run Python
against the live CATIA API, search the installation's own API reference, and
undo its mistakes.

![Repository traffic](traffic/chart.png)

> **0.4.x status.** 0.4.0 is a large overhaul (runtime, perception, topology
> tokens, drawing text, assemblies, platform web services). It had its
> **first live run on 3DEXPERIENCE R428 SP6 on 2026-11-10**: the smoke test
> through the HTTP service gave 59 PASS and 5 FAIL (plus 3 rows that need
> eyes and 2 expected skips). Three of the five
> failures were mistakes of the test script; the real ones (edge lengths and
> radii 1000 times too large, a text-name lookup) are fixed in 0.4.1, and
> the slow first face listing is instrumented and trimmed but its cause is
> not yet known. **0.4.1 has not been re-run live yet**. V5 and the
> platform web services have not been run live at all. What is confirmed and
> what is not: [docs/3dexperience.md](docs/3dexperience.md) and the
> [changelog](CHANGELOG.md); the re-test sheet is
> [docs/TESTING-3DX.md](docs/TESTING-3DX.md).

### Measured on R428 SP6

Through the HTTP service, 2026-11-10 (`scripts/bench_latency.py` and the
smoke run; timings depend on the machine and the session):

| Call | Time |
|------|------|
| `catia_status` | 67 ms |
| `catia_get_model_state` | 142 ms |
| `catia_list_features` | 52 ms |
| `catia_screenshot` (image returned) | 261 ms |
| 20-line sketch as 20 single calls | 1216 ms |
| the same as one `catia_sketch_draw` | 286 ms (4.3x faster) |
| the same as one `catia_batch` | 716 ms (1.7x faster) |
| `catia_new_part` (3D Shape created in the database session) | 38 s |
| first `catia_list_faces` on a new solid (0.4.0) | 8 s |

## What it does

The server registers **198 tools**. By default it lists a core of
39 (like Fusion's MCP: look, verify, script, find, batch) and keeps
the rest one call away through `catia_find_tools` and `catia_batch`. An agent
can:

- **See and verify** — `catia_status` (with session health),
  `catia_get_model_state` (tree, bodies, volume, update errors and a
  fingerprint for cheap change detection), screenshots returned as images,
  `catia_get_ui_state` / `catia_dismiss_dialog` for CATIA dialogs even while
  CATIA is blocked, verified `catia_undo` / `catia_redo`
- **Script and discover** — `catia_run_python` against the live COM objects
  (post-run model diff, saved scripts, optional update and screenshot),
  the installation's own automation reference (`catia_api_search`,
  `catia_api_doc`, `catia_inspect_api`), and `catia_guide` for recipes and
  3DEXPERIENCE pitfalls
- **Documents and PLM** — new Part / Product, open, save (with a preview of
  what a 3DEXPERIENCE save would write), close with an explicit
  save-or-discard choice; database search and open by title, external id or
  physical id; PLM attributes; product tree
- **Platform web services** — search items, read attributes, expand
  structures and build BOMs straight from 3DSpace over HTTPS, without CATIA
  ([docs/platform.md](docs/platform.md)); read-only by default
- **Sketch** — a whole sketch in one call (`catia_sketch_draw`: lines,
  rectangles, circles, arcs, slots, polygons, splines, constraints and
  dimensions by element id), plus project / intersect / offset / mirror / trim
- **Part Design** — Pad, Pocket, Shaft, Groove, Rib, Slot, Fillet, Chamfer,
  Hole, Thread, Shell, Draft, Thickness, patterns, Mirror, bodies, booleans,
  translate / rotate / copy body, edit a feature parameter, reorder; each
  feature is checked against the measured volume
- **Faces and edges by token** — `catia_list_faces` / `catia_list_edges` /
  `catia_list_vertices` return an opaque token per cell with its geometry
  (type, size, centroid, normal or axis); a token listed before the solid
  changed is refused instead of silently naming another face
- **Generative Shape Design** — wireframe, loft, sweep, extrude, revolve,
  fill, blend, offset, join, split, trim, transforms, extract, boundary,
  extrapolate, thick / close surface
- **Assembly** — component list with positions, move by matrix, remove,
  insert from the database, V5 constraints, interference check (V5 clash
  service; bounding-box pre-check on 3DEXPERIENCE)
- **Measure and parametrize** — distance and angle between references,
  per-element measures, inertia, bounding box, parameters (single or batch
  edits with read-back), formulas, design tables
- **Drawings** — read a whole drawing including text formatting; views,
  sheets, dimensions, tables, flags, datums, feature control frames;
  `catia_drawing_edit_text` keeps character formatting and
  `catia_drawing_format_text` frames or restyles part of a text; PDF export
  where the installation supports it
- **Export** — STEP, IGES, STL, 3DXML, VRML on V5 (file export of database
  content is not available through 3DEXPERIENCE automation)

Results are structured (`ok`, `code`, `message`, `data`,
`effects.modified`), CATIA calls are queued on one worker, and writes into
the shared 3DEXPERIENCE database are guarded by owner and maturity. See
[docs/server-runtime.md](docs/server-runtime.md).

## Requirements

- **Windows** (COM automation is Windows-only)
- **CATIA V5** installed and licensed (R2016+), **or CATIA on the 3DEXPERIENCE platform** (the native app, started and logged in; see [CATIA 3DEXPERIENCE (V6)](#catia-3dexperience-v6))
- **Python 3.10+** (the installer brings its own Python 3.13 through uv; nothing to install by hand)
- Any **MCP client**: Claude Desktop, Claude Code, Cursor, Windsurf, Cline, VS Code (Copilot/MCP), Codex CLI, ChatGPT via an HTTP bridge, and others

### Compatibility notes (field reports)

- **V5R20 (2010)**: core workflow confirmed working end to end (document
  management, sketcher, Part Design pad creation, GSD geometrical sets,
  views, screenshots). An initial report of `ShapeFactory.AddNewPad` being
  missing turned out to be a **stale pywin32 `gen_py` cache**, not the
  release: clearing the cache restored the methods (see Troubleshooting).
  Measurement notes for R20: volume, area and parameters work directly;
  array-returning measures go through the SystemService.Evaluate detour
  (proven there for GetPlane; GetCOG and GetPoint use the same route and
  the same mm coordinate convention). The inertia matrix (Inertia object)
  and the vertex-sweep bounding box await live confirmation.
- **V5-6 2020**: full tool surface in active use by contributors.
- **Working alongside the agent**: a contributor reports dimensioning and
  testing by hand in the same CATIA session while an agent runs tools in
  the background, for a whole night, without conflicts. The automation
  layer is nearly invisible to the interactive user. The one thing to
  avoid is switching the active document while a tool call is in flight,
  since most tools resolve "the active document" at call time.

`catia_measure_distance` accepts tree names (`Pad.1`, `Sketch.2`) and indexed
topology (`Face.N` / `Edge.N` from `catia_list_faces` / `catia_list_edges`).
The topology path follows a V5R20 field diagnosis (selection Reference
property instead of `CreateReferenceFromObject`, which rejects HSO topology)
and awaits live confirmation on real CATIA; reports welcome.

Reports from other releases are welcome, open an issue with your CATIA version
and the tool results (the `catia_diagnose` tool output is the ideal payload).

## CATIA 3DEXPERIENCE (V6)

The server drives CATIA on the 3DEXPERIENCE platform through the same COM
ProgID (`CATIA.Application`) and the same tools. The platform is detected when
the server attaches (override with `--platform 3dx|v5` or the
`CATIA_MCP_PLATFORM` environment variable). What changes underneath:

| Concept | CATIA V5 | CATIA 3DEXPERIENCE |
|---------|----------|--------------------|
| Active content | `ActiveDocument.Part` | `ActiveEditor.ActiveObject` (3D Shape level) or root occurrence → `RepInstances` → `GetItem("Part")` (3D Part level) |
| New part / product / drawing | `Documents.Add` | `PLMNewService.PLMCreate` ("3DPart" or "3DShape", "VPMReference", "Drawing") |
| Open | file path | `catia_search_database` / `catia_open_from_database` (Search + PLMOpen) |
| Save | file Save / Save As | `PLMPropagateService` (writes to the shared 3DSpace database) |
| Selection | `Document.Selection` | `Editor.Selection` |
| Measure | `SPAWorkbench` | `MeasurableService` / `InertiaService` editor services |
| Assembly | `Products`, constraints | occurrences / instances; insert by copy-paste; engineering connections are not scriptable |
| Drawing views | `GenerativeBehavior` | `DrawingDefineGenView` factory, bound from the live type information |

Part Design, GSD, sketcher and knowledgeware tools use the same factory APIs
on both platforms once the Part is resolved. What does not port, and why,
is listed in [docs/3dexperience.md](docs/3dexperience.md): file export of
database content, assembly constraints, face-driven drawing views, and
scripted creation of 3D Parts / Physical Products on sites without the
matching licence (the server falls back to a 3D Shape and says so).

**Validation status.** The 3DEXPERIENCE paths were built from the published
3DEXPERIENCE automation object model and field-reported macros, and are
covered by offline contract tests. The live smoke test passes on
3DEXPERIENCE R428 SP6 (51 passed, 2 expected skips: STEP export and drawing
a standalone 3D Shape); other releases are not yet validated. Run
`python scripts/live_smoke_test.py` on your machine (it builds and measures
a throw-away part, saves nothing; add `--plm-type 3DShape` without the 3D
Part licence) and report the JSON it writes, together with `catia_diagnose`
output. That result is for 0.3.0. 0.4.0 had its first live run on the same
release on 2026-11-10 (59 PASS, 5 FAIL of which 3 were the script's own; see
the status note at the top); the 0.4.1 fixes are waiting for the re-test in
[docs/TESTING-3DX.md](docs/TESTING-3DX.md). When a tool reports `UNSUPPORTED_CAPABILITY`, `catia_inspect_api`
shows what your release exposes.

## 3DEXPERIENCE platform web services

The `catia_platform_*` tools read the 3DSpace database over HTTPS (search,
attributes, structure, BOM, representations, configurations) without going
through CATIA, so they answer while CATIA is busy or closed. They are
read-only unless `CATIA_MCP_3DX_READONLY=0`. Set up once on the machine that
runs the service:

```bat
catia-mcp platform-login --space-url https://<tenant>-<region>-space.example.com/enovia --passport-url https://<tenant>-<region>.iam.example.com --tenant <TENANT> --user jane.doe
catia-mcp stop
catia-mcp start
```

The password is asked for once and kept in the Windows Credential Manager; it
is never a tool argument and never logged. Settings, behaviour and the live
checklist: [docs/platform.md](docs/platform.md). **Nothing in this layer has
been run against a live tenant yet.**

## Quick Install (Recommended)

On the Windows machine that runs CATIA, open **PowerShell** and run (no
administrator rights needed):

```powershell
powershell -ExecutionPolicy Bypass -c "irm https://raw.githubusercontent.com/friessssss/catia-v5-mcp-server/main/scripts/install.ps1 | iex"
```

That one line:

1. installs [uv](https://docs.astral.sh/uv/) in your profile if it is missing, and the server with its own Python 3.13;
2. runs `catia-mcp install`, which starts the background service now and at every logon (`http://127.0.0.1:8765/mcp`, health at `http://127.0.0.1:8765/health`);
3. adds a `catia` server to Claude Desktop (through `catia-mcp proxy`) and, if the CLI is installed, to Claude Code (`claude mcp add --scope user --transport http catia http://127.0.0.1:8765/mcp`);
4. prints `catia-mcp status`.

Then restart Claude Desktop, start CATIA (on 3DEXPERIENCE: from the launcher,
logged in), and ask: *"Create a new CATIA part with a 100 x 60 x 40 mm block
and show me a screenshot."* Re-run the same line to upgrade.

Day to day:

```bat
catia-mcp status      :: running? version and commit, CATIA connection, busy call, log path
catia-mcp stop        :: stop the service (autostart brings it back at logon)
catia-mcp start       :: start it again
catia-mcp uninstall   :: remove autostart and the Claude client entries
```

Install a test branch with `-Branch` (from a checkout: `scripts\install.cmd -Branch my-branch`;
from the web: see [docs/background-service.md](docs/background-service.md)),
and remove everything with `scripts\install.cmd -Uninstall`. How the service
works, logs, timeouts, environment variables and troubleshooting:
[docs/background-service.md](docs/background-service.md).

## Connecting other MCP clients

Clients that speak Streamable HTTP connect straight to the service at
`http://127.0.0.1:8765/mcp`. Clients that only launch local commands run
`catia-mcp proxy`, a stdio bridge to the same service (it starts the service
if needed). Use the absolute path of `catia-mcp.exe`
(`%USERPROFILE%\.local\bin\catia-mcp.exe`) if the client does not see your PATH.

<details>
<summary><b>Claude Code</b> (done by the installer)</summary>

```bash
claude mcp add --scope user --transport http catia http://127.0.0.1:8765/mcp
```
</details>

<details>
<summary><b>Claude Desktop</b> (done by the installer)</summary>

`%APPDATA%\Claude\claude_desktop_config.json` (Microsoft Store build:
`%LOCALAPPDATA%\Packages\Claude_<id>\LocalCache\Roaming\Claude\claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "catia": {
      "command": "C:\\Users\\you\\AppData\\Roaming\\uv\\tools\\catia-v5-mcp-server\\Scripts\\python.exe",
      "args": ["-m", "catia_mcp", "proxy"]
    }
  }
}
```
</details>

<details>
<summary><b>Cursor</b></summary>

`~/.cursor/mcp.json` (or `.cursor/mcp.json` in your project):

```json
{
  "mcpServers": {
    "catia": { "url": "http://127.0.0.1:8765/mcp" }
  }
}
```
</details>

<details>
<summary><b>VS Code (GitHub Copilot / native MCP)</b></summary>

`.vscode/mcp.json`:

```json
{
  "servers": {
    "catia": { "type": "http", "url": "http://127.0.0.1:8765/mcp" }
  }
}
```
</details>

<details>
<summary><b>Windsurf, Cline, Codex CLI and other stdio-only hosts</b></summary>

Configure a stdio server named `catia` with command `catia-mcp` and args
`["proxy"]`. Windsurf (`~/.codeium/windsurf/mcp_config.json`) and Cline:

```json
{
  "mcpServers": {
    "catia": { "command": "catia-mcp", "args": ["proxy"] }
  }
}
```

Codex CLI (`~/.codex/config.toml`):

```toml
[mcp_servers.catia]
command = "catia-mcp"
args = ["proxy"]
```
</details>

<details>
<summary><b>ChatGPT (desktop / web)</b></summary>

ChatGPT only connects to remote MCP servers over public HTTPS with OAuth,
which this server does not provide. Use a desktop or CLI client.
</details>

### Without the background service (classic stdio)

The server still runs as a plain stdio process started by the client, as in
0.2.x. Each client then has its own CATIA connection, and nothing runs when
no client is open.

```bash
git clone https://github.com/friessssss/catia-v5-mcp-server.git
cd catia-v5-mcp-server
pip install -e ".[images]"
```

```json
{
  "mcpServers": {
    "catia": {
      "command": "python",
      "args": ["-m", "catia_mcp"]
    }
  }
}
```

Claude Code: `claude mcp add catia python -- -m catia_mcp`. `setup.sh` is
deprecated; it now calls `scripts/install.ps1`.

### Remote use: agent on a Mac or another machine

CATIA only runs on Windows, but the agent does not have to. Reach the
service on the CATIA machine (local PC or cloud workstation) from a Mac with
Claude Code, Cursor, VS Code or Claude Desktop, through an SSH tunnel to the
loopback service, or by serving on the network with a token:

```bat
catia-mcp stop
catia-mcp --new-token
set CATIA_MCP_TOKEN=<token>
catia-mcp serve --host 0.0.0.0
```

The server refuses to listen beyond localhost without a token, disables the
script tools there unless `--allow-scripts` is given, and should be reached
through a private network such as Tailscale or an SSH tunnel, never the open
internet. Full setup and client configurations:
[docs/remote-access.md](docs/remote-access.md).

### Start CATIA

The server attaches to the CATIA you are running and detects whether it is
CATIA V5 or CATIA 3DEXPERIENCE; no connect call is needed. If CATIA is not
running, tools fail with `CATIA_NOT_RUNNING` until you start it (on
3DEXPERIENCE: from the launcher, logged in to your platform and
collaborative space). Set `CATIA_MCP_LAUNCH=1` to let a tool call launch
CATIA V5 instead (requires `cnext.exe /regserver`).

Server options: `--platform auto|v5|3dx` (or `CATIA_MCP_PLATFORM`) forces
the platform. The script tools (`catia_run_python`, `catia_run_script`) are
on for stdio and loopback, off for a server listening on the network unless
`--allow-scripts`; `--no-scripts` or `CATIA_MCP_ALLOW_SCRIPTS=0` disables
them. All environment variables are listed in
[docs/background-service.md](docs/background-service.md#environment-variables).

## Usage Examples

Once configured, just talk to your AI agent:

### Create a simple part
> "Create a new CATIA part. Draw a 100x60mm rectangle centered at the origin on the XY plane, then extrude it 40mm."

### Design a bracket
> "Design a mounting bracket: start with a 120x80mm base plate, 5mm thick. Add 4 M6 mounting holes at the corners with 10mm edge distance. Then add two vertical ribs 30mm tall."

### Parametric modification
> "Show me all parameters of the active part. Then change the pad height to 60mm."

### Export for manufacturing
> "Export the current part to STEP format at C:/export/bracket.stp and take a screenshot of the isometric view."

### Assembly
> "Create a new assembly. Add the bracket from C:/parts/bracket.CATPart and the base from C:/parts/base.CATPart. Fix the base, then create a coincidence constraint between the two."

### 3DEXPERIENCE
> "Find the 3D Part titled 'Bracket' in the database, open revision B.1, add a 2 mm fillet on the edge I selected, measure its mass, and show me what a save would write."

## Architecture

```
catia-v5-mcp-server/
├── catia_mcp/
│   ├── server.py            # MCP server: registry, toolsets, dispatch, guard, envelopes
│   ├── com_thread.py        # The single CATIA STA worker and its queue
│   ├── health.py            # Session health (healthy / blocked / unknown / disconnected)
│   ├── connection.py        # COM connection + V5 / 3DEXPERIENCE platform layer
│   ├── guard.py             # Write guard (owner, maturity, target_id)
│   ├── errors.py            # Typed tool failures (the stable error codes)
│   ├── results.py           # Structured result envelope
│   ├── model_state.py       # Model state and change fingerprint
│   ├── topology.py          # Face / edge / vertex tokens
│   ├── references.py        # Named element and topology resolution
│   ├── measure.py           # Measurement backend (SPAWorkbench / MeasurableService)
│   ├── drawing_text.py      # Drawing text formatting: snapshot, replay, 1-based ranges
│   ├── plm.py               # 3DEXPERIENCE PLM services over COM
│   ├── platform/            # 3DEXPERIENCE web-services client (HTTP, no COM)
│   ├── mock/                # Offline in-memory session (CATIA_MCP_MOCK=1)
│   ├── guide.py             # catia_guide topics
│   ├── scripts_library.py   # Saved catia_run_python scripts
│   ├── apidocs.py           # Search the installed automation reference (CHM)
│   ├── introspect.py        # Live type-library reading (members, enums)
│   ├── automation.py        # COM helpers (out-parameters via SystemService.Evaluate)
│   ├── winutil.py           # CATIA windows and dialogs through Win32 (ctypes)
│   ├── http_transport.py    # Streamable HTTP endpoint (/mcp, /health, token)
│   ├── service.py           # Background service: install, autostart, status, stop
│   ├── proxy.py             # stdio <-> HTTP bridge for Claude Desktop
│   ├── paths.py             # Per-user state dir and log (%LOCALAPPDATA%\catia-mcp)
│   └── tools/               # One module per area: session, document, plm, platform,
│                            # sketcher, part_design, gsd, measurement, knowledge,
│                            # assembly, drawing, drawing_read, drawing_annotate,
│                            # export, introspection, diagnostics, meta
├── scripts/
│   ├── install.ps1 / .cmd   # One-shot installer (uv + catia-mcp install)
│   ├── live_smoke_test.py   # Live end-to-end test (in-process or via --url)
│   ├── probe_drawing_text.py# Live probe of drawing text formatting behaviour
│   ├── bench_latency.py     # Call latency: single calls vs sketch_draw vs batch
│   └── probe_3dx.py         # What this 3DEXPERIENCE installation exposes
├── tests/                   # Offline suite (COM doubles, HTTP fake, mock session)
├── docs/
├── pyproject.toml
└── requirements.txt
```

### How it works

```
AI agents (Claude Code, Cursor, ...)        Claude Desktop
    │ Streamable HTTP                            │ stdio
    │ 127.0.0.1:8765/mcp                         ▼
    │                                     catia-mcp proxy
    ▼                                            │ HTTP
catia-mcp serve (background service) ◄───────────┘
    │
    ▼
catia_mcp/server.py (MCP Server)
    │
    │ Tool routing
    ▼
catia_mcp/tools/*.py (Tool modules)
    │
    │ connection.py: platform layer (active Part, selection, services)
    │ win32com.client (COM Automation)
    ▼
CATIA V5 Application  |  CATIA 3DEXPERIENCE (native app)
```

1. The MCP client sends tool calls to the background service (HTTP, or stdio
   through the proxy; or stdio straight to a client-launched server)
2. The server routes each call to the appropriate tool module
3. Each tool module asks the platform layer for the active Part, body,
   selection or service, then drives CATIA via COM on one serialized
   STA worker thread
4. Results (structured JSON, text, images) are returned to the agent; a call
   that outlives `CATIA_MCP_CALL_TIMEOUT` returns `CATIA_TIMEOUT`, a call
   still queued after `CATIA_MCP_QUEUE_TIMEOUT` is cancelled without ever
   running, and new calls fail fast with `CATIA_BUSY` while CATIA is stuck
   on a dialog. Tools that do not need CATIA (UI state, guide, find,
   platform web services) run on a separate pool and answer meanwhile

## Tool Reference

The server registers **198 tools**. `tools/list` returns one of three sets, chosen with
`CATIA_MCP_TOOLSET`:

| Toolset | Listed | What |
|---|---|---|
| `core` (default) | 39 | status, model state, UI state, screenshot, view, Python, guide, API search, undo/redo, selection, document lifecycle, PLM search/open, measurement, drawing read and text, find, batch, `catia_sketch_draw`, platform status/search/item/BOM |
| `standard` | 129 | core plus sketcher, Part Design, assembly, measurement, knowledgeware, export, PLM and the platform read tools |
| `full` | 198 | everything, including surfaces (GSD) and the drawing write tools |

Every tool is callable by name whatever is listed. `catia_find_tools` searches all of
them and returns their schemas; `catia_batch` runs several in one call. The names below
come from the registry (**bold** = in the core set); schemas and descriptions are in
`tools/list` and `catia_find_tools`. Tools work on both platforms unless their
description says V5 or 3DEXPERIENCE only.

### Session and verification (7)

Status with session health, one-call model state with a change fingerprint, selection, verified undo/redo, the installation's API reference.

**`catia_status`**, **`catia_get_model_state`**, **`catia_get_selection`**, **`catia_undo`**, **`catia_redo`**, **`catia_api_search`**, **`catia_api_doc`**

### CATIA windows and dialogs (Win32, no COM) (2)

Answers while CATIA is blocked. Only OK (when it is the sole button), Close and Cancel can be pressed.

**`catia_get_ui_state`**, **`catia_dismiss_dialog`**

### View, screenshots, export (4)

Screenshots come back as images; the camera is restored afterwards by default.

`catia_export`, **`catia_screenshot`**, **`catia_set_view`**, `catia_fit_all`

### Scripting and API discovery (3)

The escape hatch. Script tools are on for stdio and loopback, off on a network bind unless started with `--allow-scripts`.

**`catia_inspect_api`**, **`catia_run_python`**, `catia_run_script`

### Saved scripts (4)

Proven `catia_run_python` snippets kept in the state directory (`<state dir>/scripts`).

**`catia_script_save`**, **`catia_script_list`**, `catia_script_load`, `catia_script_delete`

### Guide (1)

Built-in recipes and 3DEXPERIENCE pitfalls (workflow, out-parameters, saving, write guard, topology, drawing text, dialogs, scripting, units).

**`catia_guide`**

### Find and batch (2)

How the unlisted tools are reached.

**`catia_find_tools`**, **`catia_batch`**

### Documents and editors (10)

`catia_open_document` is V5 only; `catia_close_document` needs `save=true` or `discard_changes=true` unless the document is known clean (V5).

`catia_connect`, `catia_disconnect`, **`catia_new_part`**, **`catia_new_product`**, **`catia_open_document`**, **`catia_save_document`**, **`catia_close_document`**, **`catia_list_documents`**, **`catia_get_active_document_info`**, **`catia_activate_document`**

### 3DEXPERIENCE database over COM (6)

Search, open by title / `plm_external_id` / `physical_id`, attributes, product tree.

**`catia_search_database`**, **`catia_open_from_database`**, `catia_get_plm_attributes`, `catia_set_plm_attributes`, `catia_assign_part_number`, `catia_get_product_tree`

### 3DEXPERIENCE platform web services (HTTP, no CATIA) (10)

Read-only by default. Setup: [docs/platform.md](docs/platform.md).

**`catia_platform_status`**, `catia_platform_login`, **`catia_platform_search`**, **`catia_platform_get_item`**, `catia_platform_expand`, **`catia_platform_bom`**, `catia_platform_list_representations`, `catia_platform_derived_outputs`, `catia_platform_configurations`, `catia_platform_request`

### Sketcher (14)

`catia_sketch_draw` creates, draws, constrains and closes a sketch in one call; elements are addressed by id.

**`catia_sketch_draw`**, `catia_create_sketch`, `catia_open_sketch`, `catia_close_sketch`, `catia_sketch_line`, `catia_sketch_rectangle`, `catia_sketch_centered_rectangle`, `catia_sketch_circle`, `catia_sketch_arc`, `catia_sketch_spline`, `catia_sketch_point`, `catia_sketch_constraint`, `catia_sketch_operation`, `catia_sketch_get_geometry`

### Part Design (36)

Features are judged by measured volume (`FEATURE_NO_EFFECT`, `WRONG_GEOMETRY_EFFECT`); faces and edges are addressed by topology tokens.

`catia_pad`, `catia_pocket`, `catia_shaft`, `catia_groove`, `catia_fillet`, `catia_chamfer`, `catia_hole`, `catia_thread`, `catia_rect_pattern`, `catia_circ_pattern`, `catia_user_pattern`, `catia_mirror`, `catia_shell`, `catia_draft`, `catia_thickness`, `catia_scale_body`, `catia_translate_body`, `catia_rotate_body`, `catia_copy_body`, `catia_delete_feature`, `catia_edit_feature`, `catia_set_in_work_object`, `catia_reorder_feature`, `catia_list_features`, `catia_list_edges`, `catia_list_faces`, `catia_list_vertices`, `catia_rib`, `catia_slot`, `catia_add_body`, `catia_set_active_body`, `catia_boolean`, `catia_rename_feature`, `catia_set_feature_active`, `catia_set_visibility`, `catia_set_color`

### Generative Shape Design (35)

Wireframe and surfaces; elements go to the `GSD_Set` geometrical set unless another is chosen.

`catia_gsd_create_geoset`, `catia_gsd_set_active_geoset`, `catia_gsd_list_elements`, `catia_gsd_point`, `catia_gsd_line`, `catia_gsd_plane_offset`, `catia_gsd_plane_3points`, `catia_gsd_spline`, `catia_gsd_circle`, `catia_gsd_project`, `catia_gsd_intersection`, `catia_gsd_multi_section_surface`, `catia_gsd_sweep`, `catia_gsd_extrude`, `catia_gsd_revolve`, `catia_gsd_fill`, `catia_gsd_blend`, `catia_gsd_offset_surface`, `catia_gsd_join`, `catia_gsd_split`, `catia_gsd_trim`, `catia_gsd_symmetry`, `catia_gsd_thick_surface`, `catia_gsd_close_surface`, `catia_gsd_translate`, `catia_gsd_rotate`, `catia_gsd_point_on_curve`, `catia_gsd_extract`, `catia_gsd_shape_fillet`, `catia_gsd_plane_point_normal`, `catia_gsd_plane_angle`, `catia_gsd_line_point_direction`, `catia_gsd_offset_curve`, `catia_gsd_boundary`, `catia_gsd_extrapolate`

### Measurement and parameters (10)

`catia_measure_distance`, **`catia_measure_between`**, `catia_get_inertia`, **`catia_get_bounding_box`**, `catia_get_parameters`, `catia_set_parameter`, `catia_set_parameters`, `catia_delete_parameter`, `catia_update_part`, **`catia_measure_element`**

### Knowledgeware (5)

`catia_create_parameter`, `catia_set_formula`, `catia_list_relations`, `catia_delete_relation`, `catia_create_design_table`

### Assembly (12)

Constraint tools and `catia_add_component` are V5 only (typed `UNSUPPORTED_CAPABILITY` on 3DEXPERIENCE). `catia_check_interference` is a real clash result on V5 (`data.interference_found` is null when a conflict type is not recognised; see `data.summary.unclassified`) and a labelled bounding-box pre-check elsewhere. `catia_move_component` and `catia_remove_component` need `allow_nested=true` for an instance inside a sub-assembly; the write guard then checks that sub-assembly, and `target_id` may name it or the active root. `catia_insert_existing_component` reports `data.revision_verified` and `data.source_was_already_open`, takes `allow_unverified`, never closes a window it did not open and refuses to insert a product into itself.

`catia_add_component`, `catia_add_new_part`, `catia_insert_existing_component`, `catia_remove_component`, `catia_fix_constraint`, `catia_coincidence_constraint`, `catia_offset_constraint`, `catia_angle_constraint`, `catia_move_component`, `catia_list_components`, `catia_list_constraints`, `catia_check_interference`

### Drawings: read (1)

**`catia_drawing_read`**

### Drawings: views, sheets, dimensions, text, tables (31)

Content edits keep character formatting; text positions are 1-based.

`catia_new_drawing`, `catia_drawing_list_view_geometry`, `catia_drawing_add_dimension`, `catia_drawing_generate_dimensions`, `catia_drawing_list_dimensions`, `catia_drawing_projection_view`, `catia_drawing_section_view`, `catia_drawing_detail_view`, `catia_drawing_list_views`, `catia_drawing_add_view`, `catia_drawing_apply_template`, `catia_drawing_print`, `catia_drawing_add_text`, `catia_drawing_add_table`, `catia_drawing_set_sheet`, `catia_drawing_move_view`, `catia_drawing_move_dimension`, `catia_drawing_delete_dimension`, `catia_drawing_set_dimension_text`, `catia_drawing_set_table_cell`, **`catia_drawing_edit_text`**, **`catia_drawing_format_text`**, `catia_drawing_link_attribute`, `catia_drawing_set_view`, `catia_drawing_update`, `catia_drawing_add_isometric_view`, `catia_drawing_add_sheet`, `catia_drawing_activate_sheet`, `catia_drawing_rename_sheet`, `catia_drawing_delete_sheet`, `catia_drawing_export_pdf`

### Drawings: flags, datums, feature control frames (4)

`catia_drawing_set_dimension_frame`, `catia_drawing_add_flag`, `catia_drawing_add_datum`, `catia_drawing_add_fcf`

### Diagnostics (1)

`catia_diagnose`

## Troubleshooting

### Structured tool errors and cancellation

Every result carries `structuredContent` with `ok`, `code`, `message`,
`operation_id`, `tool`, `data`, `effects` (`modified` is true, false or
null for unknown), `diagnostics` (timing), `warnings` and `recovery`.
Failures set MCP `isError=true`. Clients should read `isError` and `code`,
not match error text. Arguments a tool does not declare are rejected with
`INVALID_ARGUMENT`.

| Area | Codes |
|---|---|
| Request | `INVALID_ARGUMENT`, `UNKNOWN_TOOL`, `PERMISSION_DENIED`, `AMBIGUOUS_TARGET`, `OBJECT_NOT_FOUND` |
| Session | `CATIA_NOT_RUNNING`, `CATIA_BUSY`, `CATIA_TIMEOUT`, `CALL_CANCELLED_NOT_STARTED`, `SESSION_STATE_UNKNOWN`, `MODAL_DIALOG_BLOCKED`, `TOOL_TIMEOUT` |
| Documents | `NO_ACTIVE_DOCUMENT`, `WRONG_DOCUMENT_TYPE`, `ACTIVE_DOCUMENT_CHANGED`, `UNSAVED_CHANGES`, `CLOSE_FAILED` |
| Write guard | `WRITE_PROTECTED`, `TARGET_MISMATCH` |
| Modelling | `UPDATE_FAILED`, `FEATURE_NO_EFFECT`, `WRONG_GEOMETRY_EFFECT`, `STALE_TOPOLOGY_TOKEN`, `CONSTRAINT_FAILED`, `PARAMETER_DRIVEN`, `VALUE_NOT_APPLIED`, `MEASUREMENT_FAILED`, `ASSOCIATION_FAILED`, `NO_EFFECT`, `UNEXPECTED_EFFECT`, `NO_CHANGE` (ok), `PRECHECK_ONLY` (ok) |
| Drawings | `SHEET_NOT_EMPTY`, `ATTRIBUTE_EMPTY`, `ATTRIBUTE_WRITE_REFUSED` |
| Scripts | `SCRIPT_ERROR`, `SCRIPT_TIMEOUT`, `SCRIPT_STORE_ERROR`, `ALREADY_EXISTS`, `INDEX_BUILDING` |
| Dialogs | `DIALOG_STILL_OPEN`, `INVALID_STATE` |
| Batch | `BATCH_STEP_FAILED`, `BATCH_PARTIAL` |
| Platform | `PLATFORM_NOT_CONFIGURED`, `PLATFORM_AUTH_REQUIRED`, `PLATFORM_FORBIDDEN`, `PLATFORM_HTTP_ERROR`, `PLATFORM_TIMEOUT`, `PLATFORM_READONLY`, `PLATFORM_TRUNCATED`, `CONFIRMATION_REQUIRED` |
| Other | `UNSUPPORTED_CAPABILITY`, `COM_ERROR`, `INTERNAL_ERROR`, `TOOL_ERROR` |

An ordinary exception does not block the next call. Cancelling a request
does not cancel a COM operation that already started: the worker finishes it
before taking the next call, and cancellation does not prove rollback. A
call cancelled while still queued never runs. After a write times out, the
session is `unknown` (or `blocked` when a dialog is open) and further writes
are refused until a read succeeds (`catia_run_python` and `catia_disconnect`
do not count). `SystemExit` / `KeyboardInterrupt` from a script or a tool
become `SCRIPT_ERROR` / `INTERNAL_ERROR`; the server keeps running. See
[runtime behavior and recovery](docs/server-runtime.md).

### `CATIA_NOT_RUNNING`
CATIA is not started, not logged in (3DEXPERIENCE), or closed during the
call. Start it and retry; the server reattaches by itself. To let a call
launch CATIA V5, set `CATIA_MCP_LAUNCH=1`.

### Trying the server without CATIA

`CATIA_MCP_MOCK=1 catia-mcp serve` (any OS) drives an in-memory fake
3DEXPERIENCE session instead of CATIA: new part, sketch, pad, pocket, model
state, placeholder screenshots, drawing texts. Every result is labelled
`MOCK_SESSION`; anything not modelled fails and says so. In mock mode (the
variable, or a mock Application installed on the connection) `catia_status`,
`catia_diagnose`, `catia_screenshot` with `mode="window"`,
`catia_get_ui_state` and `catia_dismiss_dialog` never inspect real CATIA
windows, and the `catia_platform_*` tools are refused
(`UNSUPPORTED_CAPABILITY`) instead of reaching the real platform. It
exercises the server's plumbing and proves nothing about CATIA. Point `CATIA_MCP_HOME` at
a scratch folder while using it.

### `CATIA_BUSY` / `CATIA_TIMEOUT`
CATIA is stuck in an earlier call, almost always on a modal dialog (licence
refusal, update error, "save changes?"). `CATIA_TIMEOUT` means a call ran
longer than `CATIA_MCP_CALL_TIMEOUT` (600 s); it may still finish inside
CATIA, so inspect the model before repeating a write. `CATIA_BUSY` with
`data.call_state="not_queued"` means a new call was refused because the
worker has been stuck longer than `CATIA_MCP_BUSY_GRACE` (30 s);
`"rejected"` means CATIA refused a read, or a call before the tool ran (both
`modified=false`); `"interrupted"` means CATIA refused a call partway
through a write: `modified` is null, the session is latched like a timeout,
and the model must be re-read before the write is repeated. Both messages name the open CATIA dialogs when
found. `catia_get_ui_state` lists the open dialogs even while CATIA is
blocked, and `catia_dismiss_dialog` can press OK (when it is the only
button), Close or Cancel. Close the dialog, then call `catia_status`: after
a timed-out write, modifying tools are refused (`SESSION_STATE_UNKNOWN` /
`MODAL_DIALOG_BLOCKED`) until a read succeeds. A call that waited
`CATIA_MCP_QUEUE_TIMEOUT` (60 s) in the queue is cancelled and returns
`CALL_CANCELLED_NOT_STARTED`: it never ran. `catia-mcp status` shows the
stuck call.

### The background service is not reachable
Run `catia-mcp status`. If it is not running: `catia-mcp start`, then read
`%LOCALAPPDATA%\catia-mcp\catia_mcp.log`. Port conflicts, the Claude
Desktop config location and PATH problems are covered in
[docs/background-service.md](docs/background-service.md#troubleshooting).

### "AttributeError" on methods that should exist (AddNewPad, etc.)
A stale pywin32 COM cache is the most common cause, confirmed in the field:
methods that genuinely exist stop resolving. Delete the generated bindings
cache and restart the server:
```
%LOCALAPPDATA%\Temp\gen_py\        (or %TEMP%\gen_py\)
```
Close CATIA and stop the server (`catia-mcp stop`) first, delete the whole `gen_py` folder, then
restart. Run `catia_diagnose` to verify which APIs resolve afterwards.

### "pywin32 is not installed"
The installer brings pywin32. For a manual install:
```bash
pip install "pywin32>=311"
```
This server requires Windows to drive CATIA. Agents on macOS or Linux connect
to it remotely (see Remote use); the offline test suite runs anywhere.

### "Failed to connect to CATIA"
1. Make sure CATIA is running (3DEXPERIENCE: started from the launcher and logged in); the server no longer launches CATIA unless `CATIA_MCP_LAUNCH=1`
2. CATIA V5: register CATIA as COM server: navigate to `C:\Program Files\Dassault Systemes\B<version>\<os>\code\bin\` and run `cnext.exe /regserver`
3. With both V5 and 3DEXPERIENCE installed, `CATIA.Application` points to whichever registered last; start only the one you want, or re-register it
4. Check that no modal dialog is blocking CATIA

### "No active document" / "No active editor"
Create or open content first: `catia_new_part`, `catia_open_document` (V5) or
`catia_open_from_database` (3DEXPERIENCE).

### 3DEXPERIENCE: "Operation not authorized" when creating content
Scripted creation of 3D Parts and Physical Products needs a licence/role many
sites do not grant. `catia_new_part` falls back to a 3D Shape; for products,
create them in the UI or open an existing one. See
[docs/3dexperience.md](docs/3dexperience.md).

### COM ByRef array limitations
Some measurement methods may not work with late binding. If you encounter issues, try using `pycatia` as an alternative backend (contribution welcome).

## Contributing

This project is open-source. See [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines. Contributions welcome:

- **Drafting** extras: frames and title-block generators, BOM automation
- **pycatia backend** as alternative to raw win32com
- **3DEXPERIENCE live reports**: `scripts/live_smoke_test.py` results (add
  `--url http://127.0.0.1:8765/mcp` to test through the background service)
  and `catia_diagnose` output from your release

## Services and support

The server is free and MIT licensed. If your company runs CATIA V5 and
wants to go further, the maintainer is available for paid work:

- **Custom tools**: new MCP tools for your workflows (drawing frames and
  title blocks, BOM automation, Knowledgeware templates, batch exports).
- **Macro modernization**: turning legacy VBA/CATScript macros into
  agent-callable tools, or auditing them before migration.
- **Pilot and training**: a one-day workshop on agent-driven CATIA
  automation, followed by a pilot on one of your real parts.
- **Priority support**: a dedicated channel and response times for teams
  running the server in production.

Contact: open a discussion on GitHub, join the
[Discord](https://discord.gg/S6Yq6kFaa), or reach the maintainer on
[LinkedIn](https://www.linkedin.com/in/adam-m-hamdi/). Sponsorship
through GitHub Sponsors keeps the free version maintained.

## License

MIT

## Credits

Inspired by:
- [SolidWorks-MCP](https://github.com/Sam-Of-The-Arth/SolidWorks-MCP)
- [freecad-mcp](https://github.com/contextform/freecad-mcp)
- [abaqus-mcp-server](https://github.com/jianzhichun/abaqus-mcp-server)
- [pycatia](https://github.com/evereux/pycatia)
