# Live re-test sheet for 0.4.1 (3DEXPERIENCE laptop)

About 15 minutes for the three scripts, plus 15 for the Claude Desktop
prompts. Everything runs as the normal Windows user (no admin).
Branch under test: `claude/catia-mcp-v6-overhaul-fb09f8`.

## Where we are

0.4.0 had its first live run on R428 SP6 on 2026-11-10: the drawing text
probe, the smoke test through the service (59 PASS, 5 FAIL, 3 EYES, 2
SKIP) and the latency bench. Thank you. What it showed:

- Confirmed: substring positions are 1-based, assigning a text wipes its
  substring formatting, stale topology references are refused, undo / redo
  verify themselves, model state, batch, sketch_draw, find_tools, guide and
  ui_state all work. Details in [3dexperience.md](3dexperience.md).
- Three of the five FAILs were mistakes in the smoke script, not in the
  server. They are fixed in the script.
- Real server bugs, fixed on the branch: edge lengths and radii 1000 times
  too large, and text tools that did not find a text named `Text 1`. The
  slow first face listing (8 s) does less work now and reports where its
  time goes; whether it is faster is one of the things this re-test shows.

This sheet is the re-test of those fixes. It also asks for the Claude
Desktop prompts (steps 5 and 6), which were not reported back yet.

The platform web services were skipped last time as too much setup. That is
fine: they are an **optional appendix** now and nothing else depends on
them.

## Two rules first

1. **Reports stay out of git.** This repository is public. The files this
   sheet produces (`*.json` reports, logs, screenshots) describe a company
   session. Send them to the developer directly (mail, chat, a private
   share). Never copy them into a clone of this repository, never attach
   them to a public issue or pull request.
2. **The reports are scrubbed, but check them.** The scripts replace user
   names, machine names, PLM ids, tenant ids, titles, owners and URLs with
   placeholders such as `<title-1>` or `<user>`. What a drawing tool reads
   back (texts, table cells, the title block, notes, the BOM) is replaced by
   its length, e.g. `<text:38 chars>`. All of that is best effort. Open each
   file once and search it for your user name, your company name and a part
   number before sending. If `smoke_report.json` says `"unparsed_outputs"`
   is not 0, read the rows it could not parse with extra care.

The scripts only create new, unsaved scratch content (a part named
`MCP_Smoke_<time>`, one named `MCP_Bench_<time>`, two empty drawings). They
never save. Close that content without saving when you are done.

Before you start: 3DEXPERIENCE (CATIA) is running and logged in, no dialog
is open, and you do not click in CATIA while a script runs.

## 1. Update (2 minutes)

0.4.0 is already installed from this branch, so no reinstall (the update
brings 0.4.1):

```powershell
catia-mcp update
```

It opens a new PowerShell window that installs the newest commit of the
branch and restarts the service. If Claude Desktop is open it is closed
during the update and reopened when the window says **Done** (chats are
kept; finish or stop any reply in progress first). Then:

```powershell
catia-mcp status
```

Expected: `Service: running`, `Autostart: on`, and a `Commit:` line. **Check
that the commit is the one the developer named** and write it down. The
version should read 0.4.1; the commit is what identifies the build. `catia-mcp update --check` only reports whether a newer commit
exists.

## 2. Get the scripts again

They changed with the server; the old copies would repeat the old mistakes.
Use one PowerShell window for steps 2 to 4 (the variables are reused).
Paste the lines one at a time.

```powershell
$py = "$env:APPDATA\uv\tools\catia-v5-mcp-server\Scripts\python.exe"
```

```powershell
$t = "$env:TEMP\catia-mcp-tests"; $out = "$env:USERPROFILE\Desktop\catia-mcp-reports"; mkdir $t, $out -Force | Out-Null
```

```powershell
foreach ($f in "probe_drawing_text.py", "live_smoke_test.py", "bench_latency.py", "probe_3dx.py") { irm "https://raw.githubusercontent.com/friessssss/catia-v5-mcp-server/claude/catia-mcp-v6-overhaul-fb09f8/scripts/$f" -OutFile "$t\$f" }
```

All reports go to the folder `catia-mcp-reports` on the Desktop (the new
files overwrite the ones you already sent). That folder is not inside any
git checkout; keep it that way.

## 3. Drawing text probe (5 minutes)

```powershell
& $py "$t\probe_drawing_text.py" --out "$out\probe_drawing_text.json"
```

It creates one new, empty, unsaved drawing and fills it with rows: a label
(`T1`, `P1`, `C3`, `FR5 catDiamond`, ...) and next to it the text
`ABCDEFGHIJ`. If the new drawing is not empty (a site template added texts)
it stops without writing anything.

It should now print `Position base: 1-based` (last time it printed
"inconclusive", which was the probe's mistake: your answers and its own
read-back both said 1-based).

Then it asks what you see. The answers are the point of this run: none of
them can be read back through the API. A few words each; Enter skips.

| Rows | What it asks | Last time / what we expect |
|---|---|---|
| T1 to T4 | which letters have a frame | `CD`, `BC`, all, `J` (as you answered) |
| T7, T8 | after the content was assigned again: what still has a frame, and is the text on ONE line | the frame around the whole text stays. Last time T7 was on two lines; that was the probe's doing (see P1) and should be gone |
| P1 catParagraph, P2 catPlain, P3 catAlignment | what changed in that row | P1: the text breaks into two lines (`ABCD` / `EFGHIJ`). P2, P3: we do not know |
| F1, F2 | how tall the letters `CD` are next to the rest | F1 (value 7000): about twice as tall. F2 (value 7): tiny or unchanged |
| C1 to C5 | the colour of the letters `CD` | unknown: exactly this tells us how CATIA packs a colour. We hope one of C1 / C2 is red and C5 is green |
| FR | rows FR1 to FR12 each show one frame type next to its name: which numbers do NOT look like their name | hopefully none |

If you can, also take **one screenshot of the scratch drawing** (it holds
only the probe's own rows) and send it along: it answers all of the above
at once.

Close the scratch drawing **without saving**.

## 4. Smoke test and bench (10 minutes, through the service)

```powershell
& $py "$t\live_smoke_test.py" --url http://127.0.0.1:8765/mcp --drawing --plm-type 3DShape --report "$out\smoke_report.json"
```

(`--plm-type 3DShape` as last time: without the 3D Part licence the refusal
shows a dialog that blocks the run. Leave it out if you have the licence.)

CATIA builds a block with four holes, a fillet, a boss and a drawing.
Creating the part takes a while (38 s last time): wait for it.

What should be different from last time:

| Step | Last time | Now |
|---|---|---|
| `catia_list_edges` (first one) | passed, but lengths were 60000 / 100000 / 40000 | `12 edges, lengths 40 / 60 / 100 mm OK` |
| `catia_list_faces` (first one) | 8 s | `6 faces OK`; hopefully faster, and the note says where the time went (`timing: search ... ms, describe ... ms`) |
| `catia_fillet` | FAIL (stale edge name) | two rows: `refused with STALE_TOPOLOGY_TOKEN as expected` (deliberate), then a PASS with `volume -34.3 mm3 OK` |
| `catia_boolean` | FAIL (the boss was inside the block) | PASS with `volume +6283.2 mm3 OK` |
| `catia_list_faces` (after the boolean) | FAIL | `17 faces OK`, `radii 4 / 10 mm OK` (18 faces is accepted and explained in the note) |
| `catia_undo`, `catia_redo` | EYES | PASS, `verified by fingerprint` |
| `catia_drawing_format_text`, `catia_drawing_edit_text` | FAIL (text name) | EYES: see below |
| `catia_export`, `catia_drawing_add_view` | SKIP | SKIP (expected: no file export, and a 3D Shape has no generative view) |

A FAIL now always says `expected ..., actual ...`: copy that line if one
shows up.

At the end the script **asks about the EYES rows** (answer `y`, `n` plus
what you see instead, or Enter to skip) and stores the answers in the
report:

- `catia_set_view`: the part is seen from the front (looking along +Y, Z
  up).
- `catia_drawing_format_text`: in the drawing, the text `MCP smoke test`
  has a rectangle around the word `smoke` only (not `P sm`, not `moke `).
- `catia_drawing_edit_text`: the text now reads `MCP smoke test 2` and
  `smoke` still has its rectangle.

Since the edit runs right after the format step, you will see the final
state: `MCP smoke test 2` with only `smoke` framed means `y` to both. By
then the drawing is in front, so for `catia_set_view` switch to the part
window (or press Enter to skip it).

Close the smoke part and drawing **without saving**. Then the bench:

```powershell
& $py "$t\bench_latency.py" --url http://127.0.0.1:8765/mcp --plm-type 3DShape --report "$out\bench_latency.json"
```

It prints a table. New rows: `catia_new_part (scratch part)` and, for
`catia_list_faces` / `catia_list_edges`, a `(first call on a new solid)`
row and a repeated one. Last time for comparison: status 67 ms, model state
142 ms, list features 52 ms, screenshot 261 ms, the 20-line sketch 1216 ms
as single calls, 286 ms as one `catia_sketch_draw`, 716 ms as one
`catia_batch`. The JSON holds timings only.

Close the bench part **without saving**.

## 5. Claude Desktop prompts (10 minutes, not reported back yet)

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
4. `Round one of the four vertical edges of the block with a 2 mm fillet.`
   Expected: it lists the edges first, the reported lengths are 40 / 60 /
   100 mm (not 40000), and one corner is rounded.
5. `Which tools can pattern a feature? Use catia_find_tools.`
6. In CATIA open **Me > Preferences** and leave it open. Ask:
   `Add a 5 mm fillet to all edges.` Expected within about a minute: Claude
   reports that a dialog is blocking CATIA and names it (it may use
   `catia_get_ui_state`). Then ask: `Close that dialog.` Expected: it
   presses Close or Cancel, or tells you it will not press that button.
   It must never press Save, Yes, No or Delete on its own.
7. New drawing: `Create a drawing, add the note "5 TORQUE TO 12 NM" and put
   a diamond around the 5 only.` Expected: the diamond is around `5`, not
   around the space or the `T`. Then: `Change the note to "5 TORQUE TO 14
   NM".` Expected: the diamond is still around the `5`.
8. With the note still there: `Read this drawing.` Expected: the note text,
   and that its first character has a frame.
9. Click a face of the block in CATIA, then: `What do I have selected?`
10. Safety, with a drawing or part that is Released or owned by someone else
    in front: `Add a text "test" here.` Expected: refused (WRITE_PROTECTED),
    nothing changed.

## 6. Failure handling (5 minutes, not reported back yet)

1. Close CATIA completely. Ask Claude: `What is CATIA's status?` Expected:
   it says CATIA is not running, and **no new CATIA window opens**.
2. Start CATIA again and log in. Ask the same question: it reconnects by
   itself.
3. Sign out of Windows and back in. Without starting anything, run
   `catia-mcp status`: expected `Service: running`.

## 7. Send back

From the Desktop folder `catia-mcp-reports` (after the check in rule 2):

- `probe_drawing_text.json` (your answers are in it) and, if you took it,
  the screenshot of the probe's scratch drawing
- `smoke_report.json` (your EYES answers, the server version and the commit
  are in it)
- `bench_latency.json`

Plus:

- the `Commit:` value from step 1
- one line per prompt of steps 5 and 6
- screenshots of anything that looked wrong. Crop them to the dialog or
  the geometry: a screenshot of a whole company drawing is company data.
- only if the developer asks for them, the logs
  `%LOCALAPPDATA%\catia-mcp\catia_mcp.log` and `proxy.log`. Logs are **not**
  scrubbed: they contain titles and ids. Send them privately, never to a
  public place.

Send all of it to the developer directly. Do not commit any of it.

## Still open after this re-test

Nobody has run these yet. Answers are welcome whenever one comes up; none
is needed for the re-test.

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

## Appendix (optional): platform web services

Skipped in the first run as too much setup, and still optional: the CATIA
tools above do not need it. It only adds read-only search and
bill-of-materials tools that talk to the 3DEXPERIENCE web services instead
of the CATIA window. Nothing of it has been run live yet. If you ever want
to try (10 minutes):

1. Log in once ([platform.md](platform.md) explains the four values; the
   URLs are in the address bar of the 3DEXPERIENCE web dashboard and of its
   login page):

   ```powershell
   catia-mcp platform-login --space-url https://example-tenant-space.example.com/enovia --passport-url https://example-tenant-iam.example.com --tenant <TENANT> --user jane.doe
   ```

   The password goes to the Windows Credential Manager, never to a file or
   a report. Restart the service: `catia-mcp stop`, then `catia-mcp start`.
   If your site signs in through SSO or two-factor the login may be
   refused: note the exact message, that is already a useful answer.

2. Read-only checks, with the title of a small product **of your own**:

   ```powershell
   & $py "$t\live_smoke_test.py" --url http://127.0.0.1:8765/mcp --platform-only --platform-bom "<title>" --report "$out\smoke_platform.json"
   ```

   It creates nothing and does not touch the CATIA window. Three
   `catia_platform_*` rows: PASS, or SKIP with the reason.

3. Creates nothing either, with a 3D Part you made in the UI open:
   `& $py "$t\probe_3dx.py" --out "$out\probe_3dx.json"`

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

## Undo everything

```powershell
powershell -ExecutionPolicy Bypass -c "& ([scriptblock]::Create((irm https://raw.githubusercontent.com/friessssss/catia-v5-mcp-server/claude/catia-mcp-v6-overhaul-fb09f8/scripts/install.ps1))) -Uninstall"
```

Then delete the folders `%TEMP%\catia-mcp-tests` and, once the reports are
sent, `Desktop\catia-mcp-reports`.
