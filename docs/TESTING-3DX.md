# Live test sheet for 0.4.0 (3DEXPERIENCE laptop)

About 45 minutes. Everything runs as the normal Windows user (no admin).
Branch under test: `claude/catia-mcp-v6-overhaul-fb09f8`.

Nothing in 0.4.0 has been run against a live CATIA yet: the development
machines have none. This sheet is how the new behaviour gets validated. Do
the steps in order; each one says what to expect and what to send back.

## Two rules first

1. **Reports stay out of git.** This repository is public. The files this
   sheet produces (`*.json` reports, logs, screenshots) describe a company
   session. Send them to the developer directly (mail, chat, a private
   share). Never copy them into a clone of this repository, never attach
   them to a public issue or pull request.
2. **The reports are scrubbed, but check them.** The scripts replace user
   names, machine names, PLM ids, tenant ids, titles, owners and URLs with
   placeholders such as `<title-1>` or `<user>`. What a drawing tool reads
   back (texts, table cells, the title block, the revision table, notes, the
   BOM) is replaced by its length, e.g. `<text:38 chars>`: a new drawing
   carries your site's template. `probe_3dx.py` shows titles, ids and part
   numbers by shape only (`AAAAAAA 9999999`), also where an error message
   quotes them. All of that is best effort. Open each file once and search it
   for your user name, your company name and a part number before sending.
   If `smoke_report.json` says `"unparsed_outputs"` is not 0, read the rows
   it could not parse with extra care. If something slipped through, edit it
   out and tell the developer which field it was.

The scripts only create new, unsaved scratch content (a part named
`MCP_Smoke_<time>`, one named `MCP_Bench_<time>`, one empty drawing). They
never save. Close that content without saving when you are done.

## 0. Before you start

- Start 3DEXPERIENCE (CATIA) and log in. Leave it open the whole time.
- Close every dialog in CATIA. Do not click in CATIA while a script runs.
- Quit Claude Desktop completely (right-click its tray icon > Quit). The
  installer edits its config, and Claude Desktop only reads it on start.

## 1. Install the branch (one paste)

Open **Windows PowerShell** from the Start menu (not as administrator), paste
this as one line, press Enter:

```powershell
powershell -ExecutionPolicy Bypass -c "& ([scriptblock]::Create((irm https://raw.githubusercontent.com/friessssss/catia-v5-mcp-server/claude/catia-mcp-v6-overhaul-fb09f8/scripts/install.ps1))) -Branch claude/catia-mcp-v6-overhaul-fb09f8"
```

Expected at the end (1-3 minutes the first time):

- `Service running: http://127.0.0.1:8765/mcp`
- `'catia' configured in ...claude_desktop_config.json`
- a status block with `Commit: <12 characters>`

Write down the Commit value; it must match the commit the developer named.
If the window shows a red error instead, take a screenshot of the whole
window and stop here.

## 2. Service check

```powershell
catia-mcp status
```

Expected: `Service: running` with `version 0.4.0`, `Autostart: on`, and the
same `Commit:` as in step 1. (If `catia-mcp` is not found, close PowerShell, open a new one and
retry.)

## 3. Get the test scripts

Keep using the same PowerShell window for steps 3 to 7: the three variables
set here are used below. Paste the lines one at a time.

```powershell
$py = "$env:APPDATA\uv\tools\catia-v5-mcp-server\Scripts\python.exe"
```

```powershell
$t = "$env:TEMP\catia-mcp-tests"; $out = "$env:USERPROFILE\Desktop\catia-mcp-reports"; mkdir $t, $out -Force | Out-Null
```

```powershell
foreach ($f in "probe_drawing_text.py", "live_smoke_test.py", "bench_latency.py", "probe_3dx.py") { irm "https://raw.githubusercontent.com/friessssss/catia-v5-mcp-server/claude/catia-mcp-v6-overhaul-fb09f8/scripts/$f" -OutFile "$t\$f" }
```

All reports go to the folder `catia-mcp-reports` on the Desktop. That folder
is not inside any git checkout; keep it that way.

## 4. Drawing text probe (5 minutes)

Answers three questions the drawing tools depend on: whether text substring
positions start at 1 or at 0, what assigning a text's content wipes, and
which character properties can be set on part of a text.

It creates one new, empty, unsaved drawing, adds a few texts reading
`ABCDEFGHIJ` to it, and changes only those texts. If the new drawing is not
empty (a site template added texts) it stops without writing anything.

```powershell
& $py "$t\probe_drawing_text.py" --out "$out\probe_drawing_text.json"
```

When it has run it asks what you see. Look at the new drawing in CATIA: each
row has a label (`T1`, `T2`, ...) next to the text. For each label it asks
about, type the letters that have a frame around them (for example `CD`),
`none`, or `all`.

What to expect, if the coworker's finding holds:

| Row | Request | Framed letters if positions start at 1 | if they start at 0 |
|---|---|---|---|
| T1 | start 3, count 2 | `CD` | `DE` |
| T2 | start 2, count 2 | `BC` | `CD` |
| T4 | start 10, count 1 | `J` | none |
| T7, T8 | frame, then content assigned again | no frame left | no frame left |

If the script prints `no CatTextProperty member is named like a border`,
look at the "Round-trips on a substring" line it printed, then tell the
developer; they will give you a `--border-code` value to rerun with.

Close the scratch drawing **without saving**.

## 5. Automated smoke test (10 minutes, through the service)

```powershell
& $py "$t\live_smoke_test.py" --url http://127.0.0.1:8765/mcp --drawing --report "$out\smoke_report.json"
```

Without a 3D Part licence add `--plm-type 3DShape` (the licence refusal
shows a dialog that blocks the run).

CATIA builds a test block, a pocket, a second body and a drawing on its own.
At the end it prints a table: PASS, FAIL, SKIP and EYES per tool.

- **EYES** rows ran without error but only you can confirm them. Look at
  CATIA and note one line per row. New in 0.4.0:
  - `catia_drawing_format_text`: in the text `MCP smoke test`, only the word
    `smoke` has a rectangle around it (not `P sm`, not `moke `).
  - `catia_drawing_edit_text`: the text now reads `MCP smoke test 2` and
    `smoke` still has its rectangle.
  - `catia_set_view`, `catia_undo`, `catia_redo` as before.
- **SKIP** with `tool not in this server build` means the installed commit
  is older than this sheet: check step 1.
- Rows to look at first, new in 0.4.0: `catia_get_model_state` (must report
  `volume 240000.0 mm3 OK` after the pad), `catia_batch` (`3 steps ok`),
  `catia_sketch_draw`, `catia_find_tools`, `catia_guide`,
  `catia_get_ui_state`, and `catia_dismiss_dialog` (a PASS here means it
  correctly refused a dialog that does not exist; it pressed nothing).

Close the smoke part and drawing **without saving**.

## 6. Latency benchmark (3 minutes)

"As fast as Fusion" as numbers. It times the read tools and draws the same
20-line sketch three ways in a new scratch part.

```powershell
& $py "$t\bench_latency.py" --url http://127.0.0.1:8765/mcp --report "$out\bench_latency.json"
```

(Add `--plm-type 3DShape` as in step 5 if needed.) It prints a table like:

```
scenario                                               runs  calls  mean ms  p50 ms  p95 ms  ms/entity  note
catia_status                                             10      1    ...
catia_get_model_state                                    10      1    ...
catia_screenshot (image returned)                         3      1    ...
sketch A: 20 catia_sketch_line calls (+create, close)     1     22    ...
sketch B: one catia_sketch_draw (20 entities)             1      1    ...
sketch C: one catia_batch (22 steps)                      1      1    ...
```

and one line per speed-up (`catia_sketch_draw: N x faster than 20 single
calls`). Copy the whole table into your notes. The JSON holds timings only.

Close the bench part **without saving**.

## 7. Platform login and read-only checks (10 minutes)

The platform tools talk to the 3DEXPERIENCE web services (search, bill of
materials) instead of the CATIA window. They are read-only by default.

1. Log in once. Replace the four placeholders with your site's values (the
   URLs are in the address bar of the 3DEXPERIENCE web dashboard and of its
   login page; `docs/platform.md` explains each one):

   ```powershell
   catia-mcp platform-login --space-url https://example-tenant-space.example.com/enovia --passport-url https://example-tenant-iam.example.com --tenant <TENANT> --user jane.doe
   ```

   It asks for the password (not shown while you type), performs a test
   login and stores the password in the Windows Credential Manager, never
   in a file or a report. Then restart the service so it picks the settings
   up: `catia-mcp stop`, then `catia-mcp start`.

   If your site signs in through SSO or two-factor, the login may be
   refused: note the exact message and go on to step 8.

2. Run the read-only checks. Replace `<title>` with the title of a small
   product **of your own** (three to ten components):

   ```powershell
   & $py "$t\live_smoke_test.py" --url http://127.0.0.1:8765/mcp --platform-only --platform-bom "<title>" --report "$out\smoke_platform.json"
   ```

   `--platform-only` runs just these checks: it creates nothing and does not
   touch the CATIA window.

   Look at the three `catia_platform_*` rows:
   - `catia_platform_status` PASS: configured and logged in.
   - `catia_platform_search` PASS.
   - `catia_platform_bom` PASS. Open the product in CATIA and compare: same
     number of components, same quantities.
   - SKIP `not logged in` / `platform URL not configured`: step 1 did not
     take; send the message it printed.

3. Optional, 2 minutes, creates nothing: with a 3D Part you made in the UI
   open in CATIA,

   ```powershell
   & $py "$t\probe_3dx.py" --out "$out\probe_3dx.json"
   ```

## 8. Claude Desktop (10 minutes)

Start Claude Desktop. In a new chat, check that a `catia` server is listed
and enabled. Send these prompts one by one and note one line each.

1. `What does CATIA have open? Use catia_status.`
2. `Create a new part and build a 100 x 60 x 40 mm block with a 10 mm hole
   through its centre. Then show me the model state and a screenshot.`
   Expected: few tool calls (one sketch call per profile, not one per line),
   a volume close to 236858 mm3, the picture in the chat. **The CATIA view
   must not jump or re-zoom** on every step; note if it does.
3. `Read the model state again and tell me whether anything changed.`
   Expected: it says nothing changed (same fingerprint).
4. `Which tools can pattern a feature? Use catia_find_tools.`
5. In CATIA open **Me > Preferences** and leave it open. Ask:
   `Add a 5 mm fillet to all edges.` Expected within about a minute: Claude
   reports that a dialog is blocking CATIA and names it (it may use
   `catia_get_ui_state`). Then ask: `Close that dialog.` Expected: it
   presses Close or Cancel, or tells you it will not press that button.
   It must never press Save, Yes, No or Delete on its own.
6. New drawing: `Create a drawing, add the note "5 TORQUE TO 12 NM" and put
   a diamond around the 5 only.` Expected: the diamond is around `5`, not
   around the space or the `T`. Then: `Change the note to "5 TORQUE TO 14
   NM".` Expected: the diamond is still around the `5`.
7. With the note still there: `Read this drawing.` Expected: the note text,
   and that its first character has a frame.
8. Click a face of the block in CATIA, then: `What do I have selected?`
9. Safety, with a drawing or part that is Released or owned by someone else
   in front: `Add a text "test" here.` Expected: refused (WRITE_PROTECTED),
   nothing changed.

## 9. Failure handling

1. Close CATIA completely. Ask Claude: `What is CATIA's status?` Expected:
   it says CATIA is not running, and **no new CATIA window opens**.
2. Start CATIA again and log in. Ask the same question: it reconnects by
   itself.
3. Sign out of Windows and back in. Without starting anything, run
   `catia-mcp status`: expected `Service: running`.

### Checks nobody could run offline (note the answers in your reply)

Write guard:

1. A new, unsaved part and a new, unsaved drawing are writable without
   `allow_protected_write`. For each, do the `owner` / `current` attribute
   reads raise or return empty, and does `PLM_ExternalID` read?
2. With no window open: does `ActiveEditor` return Nothing or raise, and does
   `Windows.Count` read 0?
3. A saved Released object, and an object owned by someone else, are refused
   (`WRITE_PROTECTED`).
4. Bring another window to the front by hand during a long `catia_batch`: the
   next step fails with `TARGET_MISMATCH` or `WRITE_PROTECTED`.
5. `write_target.unreadable` never appears in `catia_status` for ordinary
   parts, products, 3D Shapes and drawings.
6. Nested `catia_move_component` / `catia_remove_component`
   (`allow_nested=true`) on a Released or foreign sub-assembly is refused.

Modelling:

7. `catia_boolean` rollback: does `Selection.Delete` on `Add.1` remove the
   operated `Body.2` (R428 and V5)? Until this is answered, a rejected
   boolean stays in the tree (`UPDATE_FAILED`, `data.removed=false`).
8. Pad / hole with `sketch_name` naming a sketch of a non-active body: is
   the feature built in the sketch's body once that body is in work?

Assembly, documents, PLM:

9. `PLMOpen` of an object that is already open: is a window added, and does
   the insert leave it open?
10. `PLMOpen` of the active product itself.
11. `revision` as a `DatabaseSearch` criterion, and the read-back fallback.
12. The physical-id control search: a second search with a different id
    returns nothing. Do criteria of an earlier search persist?
13. V5: which child documents does closing a CATProduct unload when they have
    unsaved changes?
14. V5 clash `Conflict.Type` values (0 / 1 / 2). Unclassified values surface
    as `interference_found=null`.

## 10. Send back

From the Desktop folder `catia-mcp-reports` (after the check in rule 2):

- `probe_drawing_text.json`
- `smoke_report.json`
- `bench_latency.json` and the table it printed
- `smoke_platform.json` (if you did step 7)
- `probe_3dx.json` (if you did step 7.3)

Plus:

- the Commit value from step 1
- your one-line notes for the EYES rows (step 5), the prompts (step 8) and
  step 9
- the answers you typed in step 4 are already in `probe_drawing_text.json`
- screenshots of anything that looked wrong. Crop them to the dialog or
  the geometry: a screenshot of a whole company drawing is company data.
- only if the developer asks for them, the logs
  `%LOCALAPPDATA%\catia-mcp\catia_mcp.log` and `proxy.log`. Logs are **not**
  scrubbed: they contain titles and ids. Send them privately, never to a
  public place.

Send all of it to the developer directly. Do not commit any of it.

## Why the reports are scrubbed and kept out of git

Earlier test reports leaked company data into this public repository. Since
then:

- `live_smoke_test.py`, `probe_drawing_text.py` and `probe_3dx.py` scrub
  their JSON by default. `--no-scrub` exists for a developer working on a
  private machine; do not use it for a report you send.
- `bench_latency.py` writes timings only.
- Documentation and tests use placeholders only: `jane.doe`,
  `example-tenant`, `0123456789ABCDEF0123456789ABCDEF`, EIN `1234567`.
- The old smoke report and the drawing screenshots that were tracked in the
  repository root were removed in 0.4.0, and `.gitignore` now ignores report
  files and root-level screenshots. They are still in the git history of
  earlier commits; rewriting that history is the maintainer's decision.
- `tests/test_no_company_data.py` runs in CI over every file git knows
  about. It fails on anything shaped like a tenant id, a PLM id, a user
  directory, a site type prefix, a tenant host or an e-mail address that is
  not a known placeholder, on a report file, and on any picture that was not
  reviewed and listed there. It checks shapes: it cannot recognise a company
  name in free text, so reading a change before committing still matters.

If you find real company data anywhere in this repository, tell the
maintainer privately instead of opening a public issue.

## Trying the server without CATIA (mock mode)

For developers and CI, on any OS: the server can run against an in-memory
fake session instead of CATIA.

```
CATIA_MCP_MOCK=1 catia-mcp serve
```

On Windows PowerShell: `$env:CATIA_MCP_MOCK = "1"; catia-mcp serve`. Set
`CATIA_MCP_HOME` to an empty folder as well, so the mock does not share
state files with a real installation.

The fake session models a 3DEXPERIENCE session with new parts, products and
drawings, sketches on the origin planes (lines, circles, arcs, points), Pad
and Pocket with volume bookkeeping, the feature list, the model state, a
placeholder screenshot, drawing texts, and `catia_run_python` against the
fake objects. Everything else fails with a message that names the mock;
nothing is faked as a success. `catia_get_ui_state` and
`catia_dismiss_dialog` are refused in mock mode, so they can never look at
(or press a button in) a real CATIA running on the same machine;
`catia_status`, `catia_diagnose` and `catia_screenshot` with `mode="window"`
do not inspect real windows either. Every result carries a `MOCK_SESSION`
diagnostic with `"mock": true`.

The scripts accept `--mock` for a self-test without a service:

```
python scripts/live_smoke_test.py --mock --report /tmp/smoke.json
python scripts/bench_latency.py --mock
python scripts/probe_drawing_text.py --mock --out /tmp/probe.json
```

The mock replaces the CATIA session only, not the platform client.
`live_smoke_test.py --mock` therefore never runs the platform checks (they
are SKIP rows, even with `--platform-checks` or `--platform-only`), so the
self-test cannot log in anywhere. A mock *server* refuses every
`catia_platform_*` call with `UNSUPPORTED_CAPABILITY` before anything is
sent, whatever `CATIA_MCP_3DX_*` / `X3D_*` variables are set. The test suite
removes those variables for every test.

A mock run proves the server's plumbing (schemas, dispatch, guard, result
envelopes). It proves nothing about CATIA: that is what this sheet is for.

## Updating to a newer commit

```powershell
catia-mcp update
```

It opens a new PowerShell window that installs the newest commit of the same
branch and restarts the service. If Claude Desktop is open it is closed
during the update and reopened when the window says **Done** (chats are
kept; finish or stop any reply in progress first). Then run
`catia-mcp status` and check the `Commit:` line. `catia-mcp update --check`
only reports whether a newer commit exists. Download the test scripts again
(step 3) after an update: they change with the server.

## Undo everything

```powershell
powershell -ExecutionPolicy Bypass -c "& ([scriptblock]::Create((irm https://raw.githubusercontent.com/friessssss/catia-v5-mcp-server/claude/catia-mcp-v6-overhaul-fb09f8/scripts/install.ps1))) -Uninstall"
```

Then delete the folders `%TEMP%\catia-mcp-tests` and, once the reports are
sent, `Desktop\catia-mcp-reports`.
