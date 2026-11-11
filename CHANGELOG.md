# Changelog

All notable changes to this project are documented here.

## [0.4.1] — live fixes (Unreleased; fixes not yet re-run live)

0.4.0 had its first live run on 3DEXPERIENCE R428 SP6 on 2026-11-10:
`scripts/probe_drawing_text.py`, `scripts/live_smoke_test.py --drawing
--plm-type 3DShape` through the HTTP service (59 PASS, 5 FAIL, 3 EYES, 2
expected SKIP) and `scripts/bench_latency.py`. This entry records what that
run confirmed, what it showed to be wrong, and what was changed. The
changes themselves were made offline and are waiting for the re-test in
docs/TESTING-3DX.md. The package version is 0.4.1 (`catia-mcp status` and
the smoke report header show it next to the commit).

### Confirmed live on R428 SP6 (2026-11-10)
- **Substring positions are 1-based.** `SetParameterOnSubString(code, 3, 2)`
  on `ABCDEFGHIJ` changed positions 3 and 4 and the operator saw the frame
  on `CD`; (2, 2) framed `BC`; (10, 1) framed `J`.
- **Start 0 is the whole text for any count**: (0, 1) changed every
  character, like (0, 0). A set starting past the end is ignored without an
  error.
- **Reads past the end mirror the last character**; a read at 0 answers for
  the whole text.
- **Assigning `DrawingText.Text` wipes substring properties** (bold, italic,
  overline, strikethrough, superscript, font size, border, character ratio,
  spacing, kerning), also when the same content is assigned. **Whole-text
  properties survive**: `FrameType`, anchor, angle, position, font name and
  whole-text font size.
- **`catParagraph` inserts a line break** after the range it is set on.
  `catPlain` does not hold a value.
- **Enum values** (public automation constants, read from the type
  library). `CatTextProperty`: catBold 0, catItalic 1, catUnderline 2,
  catOverline 3, catStrikethrough 4, catSubscript 5, catSuperscript 6,
  catFontSize 7, catParagraph 8, catPlain 9, catColor 10, catFontName 11,
  catBorder 12, catAlignment 13, catCharRatio 14, catCharSpacing 15,
  catKerning 16. `CatTextFrameType`: catNone 0, catRectangle 1, catSquare 2,
  catCircle 3, catScoredCircle 4, catDiamond 5, catTriangle 6,
  catRightFlag 7, catLeftFlag 8, catBothFlag 9, catOblong 10, catEllipse 11,
  catCustom 12. `catFontSize` on a substring is in thousandths of a
  millimetre (3500 for 3.5 mm).
- **New texts are named `Text N`** with a space (`Text 1`), not `Text.1`.
- **Stale topology tokens are refused**: an edge reference listed before a
  pocket and a pattern was refused by `catia_fillet` with
  `STALE_TOPOLOGY_TOKEN`, nothing created.
- `catia_boolean` answers `FEATURE_NO_EFFECT` for a body that adds no
  material.
- **Undo / redo verified by fingerprint**: `verified: true`, the point named
  in `features_removed` / `features_added`.
- PASS: `catia_get_model_state` (240000 mm3, fingerprint), `catia_batch`,
  `catia_sketch_draw`, `catia_find_tools`, `catia_guide`,
  `catia_get_ui_state`, `catia_dismiss_dialog` refusing an unknown title,
  screenshots as image content, GSD, parameters, API inspection and search,
  `catia_run_python`. A standalone 3D Shape still gets no generative view
  and file export is still refused (both expected SKIPs).
- Timings through the HTTP service: `catia_status` 67 ms,
  `catia_get_model_state` 142 ms, `catia_list_features` 52 ms,
  `catia_screenshot` 261 ms; a 20-line sketch 1216 ms as 20 single calls,
  286 ms as one `catia_sketch_draw` (4.3x), 716 ms as one `catia_batch`
  (1.7x). `catia_new_part` took 38 s (3D Shape created in the database
  session).

### What the first live run got wrong
- **Units**: `length_mm` of edges and `radius_mm` of cylinders in the
  topology listings were 1000 times too large (60000 for a 60 mm edge, 4000
  for a 4 mm radius). Areas, volumes, centroids and distances were right.
- **Slow first face listing**: the first `catia_list_faces` on a new solid
  took 8 s for six faces. Trimmed and instrumented, not proven fixed (see
  below).
- **Text name lookup**: `catia_drawing_format_text` and
  `catia_drawing_edit_text` did not find a text unless given its exact R428
  name (`Text 1`); the lookup is now tolerant of the `Text.1` spelling.

### Changed in the server
- **Lengths on 3DEXPERIENCE are read as mm.** Raw `GetLength`, `GetRadius`
  and `GetPerimeter` are already mm on R428 SP6 while area and volume are
  MKS; `catia_list_edges`, `catia_list_faces` and `catia_measure_element`
  no longer multiply them by 1000. The unit is cross-checked where the
  geometry allows it (edge lengths and radii against the body's vertices,
  once per session; a planar face's perimeter against its area) and a
  listing whose unit could not be checked says so in `warnings`.
  `diagnostics` carries a `topology_timing` entry (search, enumerate,
  describe, unit check, measure calls, `length_unit`).
- **`catia_list_faces` / `catia_list_edges` take `detail`**: `"basic"`
  (default: token, type, area or length, centroid, normal / axis, radius)
  or `"full"` (adds `feature`, `related_features`, `bbox_mm`). The
  `feature` filter still works with either. Fewer round trips per cell;
  the cause of the 8 s first listing is NOT identified (it needs CATIA),
  the timing entry is there to show it on the next run. R428 edges carry
  no `start_mm` / `end_mm` / `centroid_mm`: select them by type, direction
  and length.
- **`FEATURE_NO_EFFECT` / `WRONG_GEOMETRY_EFFECT` report `effects.modified:
  true`** when the feature stays in the tree, with `data.feature`,
  `feature_created`, `removed: false` and `catia_delete_feature` as the
  next action (the generic "recovery is manual" line is dropped when a
  tool names its own way out).
- **`STALE_TOPOLOGY_TOKEN`** says how many generations behind the reference
  is (`generations_behind`, `listed_topology_generation`, `lister_filters`).
- **Drawing text replay is an allow-list.** Only passive per-character
  properties are snapshotted and replayed (bold, italic, underline,
  overline, strikethrough, sub / superscript, colour, border, character
  ratio / spacing, kerning). `catParagraph` and `catPlain` are refused by
  name and by number; `catAlignment` only with `whole_text=true`;
  `catFontSize` / `catFontName` go through `font_size` (mm) / `font_name`.
  The numeric scan / `param_N` fallback is gone: without a type library the
  confirmed R428 values are used (`enum_source: "r428_confirmed_default"`).
  Underline + overline or subscript + superscript in one call is refused.
- **Text, view, table and dimension names are matched tolerantly**
  (`Text.1` finds `Text 1`): exact first, then a unique match ignoring case
  with `.`, space and `_` equivalent; several matches are
  `AMBIGUOUS_TARGET`.
- A `wrapping_width` that cannot be read back after it is set is a warning,
  not an error (the read raises on R428 for a text without wrapping).
- **`--mock` drawing texts behave like R428 SP6** (1-based, start 0 = whole
  text, the mirror past the end, `Text N` names, whole-text frame kept on a
  content write, `catParagraph` line break, the real enum values).

### Fixed in the live-test scripts
- Face / edge listing rows of the smoke report carry the server's per-phase
  timing in their note.
- `scripts/live_smoke_test.py` (three of the five FAILs were its own):
  - the fillet used an `Edge.1` listed before the solid changed. It now
    lists the edges again and fillets a current token (a vertical corner
    edge of the block, chosen by direction and length), and keeps one
    deliberate stale-token step whose PASS condition is the
    `STALE_TOPOLOGY_TOKEN` refusal;
  - the boss lay entirely inside the block. It is now a radius-10 cylinder
    on the Z axis padded 60 mm, so 20 mm stand proud; the boolean must add
    pi x 10^2 x 20 = 6283.2 mm3 and the solid must have 17 faces (block 6 +
    4 holes x 2 + fillet 1 + boss wall and top), with the boss faces checked
    by centroid and area;
  - the drawing steps hard-coded `Text.1`; they use `data.name` returned by
    `catia_drawing_add_text`;
  - the face-count check read `data.faces`; listings return `data.cells`.
  - New checks: the block's edges are 40 / 60 / 100 mm and the hole and
    boss radii 4 / 10 mm (catches the unit error), the pattern removes
    three more holes, undo / redo are PASS when the tool verified itself.
  - Every failed postcondition says "expected ..., actual ...". EYES rows
    are asked at the end and stored answered (`--no-ask` to skip). The
    report header records the server version and commit from `/health`.
- `scripts/probe_drawing_text.py` (version 2):
  - the position-base verdict printed "inconclusive" on data that proves
    1-based. It now reasons from the patterns above, folds in the
    operator's answers and reports the mirror and start-0 findings;
  - `catParagraph`, `catPlain` and `catAlignment` are no longer applied in
    the "apply everything, then assign Text" test (the paragraph break is
    why the operator saw two lines); each is probed alone on its own text;
  - properties that never held a value are no longer reported as
    "survived";
  - new value probes: font size (7000 and 7 on a substring), colour (pure
    red in each plausible packed encoding, one text each), every frame type
    1..12 on its own labelled text.
- `scripts/bench_latency.py` (version 2) also times `catia_new_part` and the
  first / repeated `catia_list_faces` and `catia_list_edges` on a block.

### Docs
- docs/TESTING-3DX.md is now the re-test sheet (`catia-mcp update`, scripts,
  the Claude Desktop prompts not reported yet); the platform web-services
  setup moved to an optional appendix (it was skipped as too much setup).
- `catia_guide` topic `drawing_text`, docs/3dexperience.md and the README
  carry the confirmed facts, the enum tables and the measured timings.

### Still not validated live
- The fixes of this entry, and the corrected smoke flow from the fillet on.
  `catia_drawing_format_text` and `catia_drawing_edit_text` have never got
  past the name lookup on live CATIA: the snapshot / replay path has only
  run against doubles.
- The vertex cross-check of the length unit (one vertex search and one
  point measure per vertex, at most 200, once per session), whether the
  first face listing is faster, and `catia_measure_element` on an edge or a
  circle (only faces were measured live).
- The EYES rows of the smoke test: view orientation, the frame on one word,
  and whether an edit puts it back.
- The colour packing of `catColor` (a set of 1 was ignored; default 255),
  `catPlain` / `catAlignment` semantics, the frame-type catalogue, the same
  text rules inside table cells.
- `rebind="by_descriptor"`, a real blocking dialog, the assembly rework,
  every V5 path of 0.4.0, and all of the platform web services (not set up).
- Everything else in the "Not validated live" list of 0.4.0 that is not
  named under "Confirmed live" above.

## [0.4.0] — Unreleased (NOT validated on live CATIA when written; first live run 2026-11-10, see 0.4.1)

An overhaul of the runtime, the agent loop and most tool modules, plus a
new 3DEXPERIENCE web-services layer. **Everything in this entry was built
and tested offline** (COM doubles, an HTTP fake, an in-memory mock session).
Its first live run (3DEXPERIENCE R428 SP6, 2026-11-10) is recorded under
0.4.1 above, with what it confirmed and what it showed to be wrong; V5 and
the platform layer have not been run live. The unvalidated assumptions are
listed at the end of this entry. 198 tools are registered (147 in 0.3.0); 39 are listed by default.

### Changed (breaking)
- **Default toolset is `core`.** `tools/list` returns 39 tools instead of
  all of them. Every tool stays callable by name; `catia_find_tools` searches
  all 198 and `catia_batch` runs several in one call. Set
  `CATIA_MCP_TOOLSET=standard` (129) or `full` (198) for the old behaviour.
- **Structured results.** Every result has a `structuredContent` envelope
  (`ok`, `code`, `message`, `data`, `effects.modified`, `warnings`,
  `diagnostics` with timing, `recovery`). Most tools now put their data in
  `data` instead of returning prose or a bare JSON string.
- **Unknown arguments are rejected** with `INVALID_ARGUMENT` naming the valid
  ones (they were silently ignored). Guard arguments (`target_id`,
  `allow_protected_write`) exist only on guarded tools.
- **`/health`**: `status` is the session health (`healthy`, `blocked`,
  `unknown`, `disconnected`) instead of `ok`; new `health`, `queued`,
  `tools_listed`, `platform` and `mock` fields.
- **Error codes**: `FEATURE_UPDATE_FAILED` is now `UPDATE_FAILED` everywhere.
  Python-object `AttributeError` and any `TypeError` map to `INTERNAL_ERROR`
  (were `UNSUPPORTED_CAPABILITY` / `COM_ERROR`).
- **`catia_close_document`** refuses with `UNSAVED_CHANGES` unless the
  document is known clean (V5 only) or `save=true` / `discard_changes=true`
  is passed. On 3DEXPERIENCE one of the two is always required.
- **`catia_open_document`** is V5 only; on 3DEXPERIENCE it fails with
  `UNSUPPORTED_CAPABILITY` and points to `catia_open_from_database`.
- **Assembly**: the V5 coincidence / offset / angle constraint tools require
  `element1` / `element2` (the old calls built a constraint between two
  products with the wrong type code). On 3DEXPERIENCE the constraint tools
  and `catia_add_component` fail typed before any COM call.
  `catia_get_product_tree` returns flat paged rows instead of a nested tree;
  `catia_list_components` and `catia_list_documents` have new row shapes.
- **Topology**: `catia_list_faces` / `catia_list_edges` return an envelope
  with `data.cells` (token, geometry) instead of a list of index / name.
- **Sketcher**: rectangles share corner points and get H/V constraints;
  `catia_sketch_get_geometry` reports `type` as a name (`geometric_type` is
  the raw enum).
- **Measurement**: `catia_get_bounding_box` `data.method` is a code (the
  prose moved to `method_note`).
- **GSD**: without `catia_gsd_set_active_geoset`, elements go to a `GSD_Set`
  geometrical set (created if absent), not to the part's first set.
- **Drawings**: `catia_drawing_set_dimension_text` keeps omitted parts (`""`
  clears); `catia_drawing_edit_text`, `catia_drawing_set_table_cell` and
  `catia_drawing_link_attribute` refuse with `UNSUPPORTED_CAPABILITY` when the
  formatting cannot be read, unless `preserve_format=false`;
  `catia_drawing_add_table` rejects cells or widths that do not fit.
- **Patterns**: a 1x1 rectangular pattern and a circular pattern of 1 are
  `INVALID_ARGUMENT`. A shell face CATIA refuses rolls the shell back.
- `catia_fit_all` and `catia_drawing_list_dimensions` are no longer annotated
  read-only. `refresh_display()` no longer reframes the view.

### Added
- **Runtime** (docs/server-runtime.md): a CATIA work queue on one STA worker
  with `CATIA_MCP_QUEUE_TIMEOUT` (a queued call that times out or is
  cancelled never runs: `CALL_CANCELLED_NOT_STARTED`); session health (a
  timed-out write latches `unknown` / `blocked` and writes are refused with
  `SESSION_STATE_UNKNOWN` / `MODAL_DIALOG_BLOCKED` until a read succeeds);
  a separate pool for tools that do not use COM; one liveness probe per
  call; a cached write target (`CATIA_MCP_GUARD_TTL`); the write guard fails
  closed on 3DEXPERIENCE when the target cannot be read; `operation_id` and
  timing on every result.
- **`catia_find_tools`** and **`catia_batch`** (ordered steps in one call,
  each validated, health-gated and guarded; `BATCH_STEP_FAILED` /
  `BATCH_PARTIAL`).
- **Perception**: `catia_get_model_state` (tree, bodies, volumes, sketches,
  parameters, update status, fingerprint); `catia_get_ui_state` and
  `catia_dismiss_dialog` (Win32 only, work while CATIA is blocked; only a
  sole OK, Close, Cancel and `CATIA_MCP_DIALOG_ALLOW` pairs can be pressed,
  never Save / Yes / No / Delete); `catia_undo` / `catia_redo` verified by
  fingerprint (`NO_EFFECT` instead of a claimed success); `catia_status`
  with dirty flag, dialogs and session health; `catia_screenshot` with
  `width` / `height`, `mode=window` and camera restore; `catia_guide`;
  saved scripts (`catia_script_save` / `list` / `load` / `delete`);
  `catia_run_python` with `script_name`, `args`, `update`,
  `screenshot_after`, a post-run model diff and a cooperative time budget;
  API-reference index built in the background (`INDEX_BUILDING`).
- **Topology tokens** (`catia_mcp/topology.py`): faces, edges and vertices
  listed with an opaque token and geometric descriptors, filters, and
  `rebind="by_descriptor"`. A token of a changed solid is refused with
  `STALE_TOPOLOGY_TOKEN` before anything is created. Accepted by Part
  Design, measurement, sketch supports and operations, and GSD references.
- **Part Design**: geometry-effect postconditions on every feature
  (`FEATURE_NO_EFFECT`, `WRONG_GEOMETRY_EFFECT`, volumes in `data.effects`);
  failed updates remove the rejected feature (`UPDATE_FAILED`);
  `catia_list_vertices`, `catia_edit_feature`, `catia_set_in_work_object`,
  `catia_reorder_feature` (gated cut/paste), `catia_thread`,
  `catia_translate_body`, `catia_rotate_body`, `catia_copy_body`; pad /
  pocket limit types, second limit and thin; variable and face-face fillets;
  multi-edge fillet / chamfer.
- **Sketcher**: `catia_sketch_draw` (create, draw entities, constrain,
  close in one call), `catia_sketch_operation` (project, intersect, corner,
  offset, mirror, trim), `catia_open_sketch`; element ids; 16 constraint
  types addressed by id; the open sketch is bound to its part
  (`ACTIVE_DOCUMENT_CHANGED`).
- **Measurement and knowledge**: `catia_measure_between` (distance and
  angle), `catia_set_parameters` (all-or-nothing), `catia_delete_parameter`;
  parameter edits read back, refuse formula-driven parameters
  (`PARAMETER_DRIVEN`) and revert on a failed update; exact bounding box
  through measure extremes on 3DEXPERIENCE with a checked fallback.
- **GSD**: plane through point + normal, plane at angle, line
  point-direction, offset curve, boundary, extrapolate; thick / close
  surface judged by volume; the in-work object is restored after every
  element.
- **Assembly, documents, PLM over COM**: `catia_remove_component`,
  `catia_check_interference` (V5 clash service; labelled bounding-box
  pre-check `PRECHECK_ONLY` elsewhere), absolute placement by matrix with
  read-back, open / insert by `plm_external_id` or `physical_id`, search
  paging, save preview naming loaded children.
- **Drawings**: a text layer (`catia_mcp/drawing_text.py`) that snapshots
  and replays character formatting around content writes, with 1-based
  ranges; `catia_drawing_format_text`, `catia_drawing_set_view`,
  `catia_drawing_update`, `catia_drawing_add_isometric_view`, sheet add /
  activate / rename / delete, `catia_drawing_export_pdf`;
  `catia_drawing_read` returns formatting runs; write tools take `sheet`.
- **3DEXPERIENCE platform web services** (`catia_mcp/platform/`, ten
  `catia_platform_*` tools, docs/platform.md): search, item attributes,
  structure expand, BOM with CSV export, representations, derived outputs,
  configurations and a raw request tool, over HTTPS without CATIA. Read-only
  unless `CATIA_MCP_3DX_READONLY=0`. `catia-mcp platform-login` /
  `platform-logout` keep the password in the Windows Credential Manager;
  secrets are scrubbed from logs, errors and results.
- **Mock mode**: `CATIA_MCP_MOCK=1` serves an in-memory 3DEXPERIENCE session
  (part, sketch, pad, pocket, model state, drawing texts) on any OS; every
  result is labelled `MOCK_SESSION` and `/health` reports `mock: true`.
  The platform tools and the Win32 window tools are refused in mock mode.
- Scripts: `scripts/probe_drawing_text.py`, `scripts/bench_latency.py`;
  `live_smoke_test.py` and `probe_3dx.py` scrub their reports by default and
  cover the new tools. The smoke report scrubs each whole tool output before
  cutting it to 4000 characters (a cut JSON document used to skip the
  title / owner / id pass), replaces what drawing tools read back (texts,
  table cells, title block, revision table, notes, BOM) by its length,
  recognises tenant ids with any one-to-three-letter prefix, and reports
  `unparsed_outputs`. `probe_3dx.py` masks a title wherever it sits under a
  title key (the active object's title was kept before) and wherever an
  error text, a traceback or the caption quotes it. Both stay best effort.
- `live_smoke_test.py --mock` never runs the platform checks (SKIP rows):
  with platform variables in the shell, the offline self-test used to attempt
  a real login. The test suite removes `CATIA_MCP_3DX_*` / `X3D_*` for every
  test.
- `tests/test_no_company_data.py`: a gate over every tracked and new file
  for shapes of site data (tenant and PLM ids, user directories, site type
  prefixes, tenant hosts, e-mail addresses), report files and unreviewed
  pictures.
- Environment: `CATIA_MCP_QUEUE_TIMEOUT`, `CATIA_MCP_GUARD_TTL`,
  `CATIA_MCP_SCRIPT_BUDGET_S`, `CATIA_MCP_DIALOG_ALLOW`,
  `CATIA_MCP_UNDO_COMMAND`, `CATIA_MCP_REDO_COMMAND`, `CATIA_MCP_EXE_NAMES`,
  `CATIA_MCP_CATTEXTPROPERTY`, `CATIA_MCP_MOCK`, `CATIA_MCP_3DX_*`.

### Fixed
- `catia_drawing_edit_text` no longer wipes character formatting (frames,
  bold, colour on a substring) when it changes the content.
- The default profile of a feature is the sketch closed last, by name, not
  `Sketches.Item(Count)`.
- A sketch left open in one document is closed before another document is
  used, and never becomes the default profile there.
- Topology searches restore the user's selection.
- `catia_run_python` no longer treats `print()` as a write.

### Removed
- `smoke_report_before_fixes.json` and the drawing screenshots in the
  repository root (`y145_*`, `bezel_drawing.png`, `test_part_drawing*`):
  they came from a company session and showed its identifiers and title
  block. `.gitignore` now ignores `smoke_report*.json`, the probe and
  benchmark reports and root-level `*.png` / `*.jpg`. **They remain in the
  history of earlier commits**; whether to rewrite that history is an open
  decision for the maintainer.

### Review round (behaviour after the review fixes)
These replace what the sections above say where they differ.
- **`CATIA_BUSY` has three meanings**, told apart by `data.call_state`:
  `not_queued` (the worker was busy; the call never started) and `rejected`
  (CATIA refused a read, or a call before the tool ran) carry
  `effects.modified=false`; `interrupted` (CATIA refused a COM call partway
  through a write) carries `modified=null` and latches the session
  `unknown` / `blocked` like a timeout. Do not repeat an interrupted write
  without re-reading the model.
- **Session health**: a voluntary `catia_disconnect` no longer ends a
  `blocked` / `unknown` session (only a CATIA that went away does).
  `catia_run_python` and a read step of the batch that timed out never
  restore health; the remaining steps of a timed-out batch are reported
  `CALL_CANCELLED_NOT_STARTED`.
- **Write guard**: an unreadable 3DEXPERIENCE target is refused
  (`WRITE_PROTECTED`) instead of being treated as new content, and
  `catia_status` can show `write_target.unreadable`. New unsaved content
  (id or title readable, no owner, no maturity) stays writable. Inside a
  `catia_batch` the target is read again whenever another window comes to
  the front between steps. A nested assembly write is checked against the
  sub-assembly it edits; `target_id` may name that sub-assembly or the
  active root.
- **`SystemExit` / `KeyboardInterrupt`** raised by a tool or a script never
  stop the server: `SCRIPT_ERROR` for a script (with its output and the
  fingerprint-based `modified`), `INTERNAL_ERROR` for any other tool. New
  `com_thread.CallAborted` carries such an exception to the waiter.
- **`catia_run_python` read-only detection is a static allowlist**: reads,
  getters spelled the CATIA way, pure builtins and the script's own
  containers. Anything else (attribute assignment, other method calls,
  imports, `def`, naming `SystemExit`) is guarded, fingerprinted and never
  reported `modified=false` unseen. A script judged read-only that changed
  the model (`effects.modified=true` or `data.read_only_contradicted`)
  invalidates topology tokens like a writing script.
- **`catia_undo` / `catia_redo`** return `changed=null`, `verified=false`
  when no change was seen but the fingerprint could not have seen it, with
  `steps_unverified` and `fingerprint_blind_to`. `model_state.fingerprint()`
  returns a `blind_to` key and now covers drawing text, dimension and table
  content.
- **`catia_dismiss_dialog`** presses OK only when it can be shown to be the
  only choice, and returns `INVALID_STATE` for a dialog that waits on
  another one.
- **Mock mode** (`CATIA_MCP_MOCK`, or a mock Application installed on the
  connection): `catia_status`, `catia_diagnose`, `catia_screenshot`
  `mode="window"`, `catia_get_ui_state`, `catia_dismiss_dialog` and the
  timeout / busy hints never inspect real CATIA windows, and every
  `catia_platform_*` tool is refused with `UNSUPPORTED_CAPABILITY` (the
  mock replaces CATIA only; the platform client would reach the real
  tenant).
- **Part Design**: `UPDATE_FAILED` no longer always means "removed from the
  tree". `data.removed` is true / false / null from a read-back;
  sketch-based features add `data.sketch` and `data.sketch_kept`; a rejected
  `catia_boolean` is kept in the tree (`data.removed=false`) until the
  rollback is validated live. A profile feature on a sketch of another body
  is built, measured and reported in that body, with a warning. V5 face
  listings can carry the warning "no straight edge was available to confirm
  the unit".
- **GSD**: `catia_gsd_extract` resolves tokens and indexed names
  (`Face.3`) through the topology resolver and reports its warnings (an
  index that was never listed).
- **Sketcher**: arc entities of `catia_sketch_draw` report `start_mm` /
  `end_mm` in the caller's sense, with `reversed`, `ccw_start_mm` and
  `ccw_end_mm` for a clockwise arc. A refused rectangle dimension returns
  `ok=false`, `CONSTRAINT_FAILED` with `data.failed_dimensions` instead of
  raising; `catia_sketch_rectangle` / `catia_sketch_centered_rectangle` fail
  with `CONSTRAINT_FAILED` (was `COM_ERROR`) and error data. Composite
  entities can report `connected: false` with `unconnected_ends`.
- **Drawing text**: a preserving write scans the whole text, up to 4000
  characters, and refuses a longer one (it used to scan 400). New keys:
  `content.truncated`, `content.unreadable`, `content.inherited`,
  `cells[].unreadable`, `cells[].inherited` and the format `unreadable`.
  Inserted or appended characters no longer inherit a frame.
  `CATIA_MCP_CATTEXTPROPERTY` adds to or corrects single `CatTextProperty`
  members; the rest still come from the type library or the numeric scan.
- **Assembly, documents, PLM**: `catia_move_component` /
  `catia_remove_component` need `allow_nested=true` for an instance inside a
  sub-assembly. `catia_insert_existing_component`: new `allow_unverified`,
  `data.revision_verified`, `data.source_was_already_open`; it never closes
  a window it did not open and refuses self-insertion.
  `catia_open_from_database`: `data.revision_verified`; another revision
  than the one asked for is never opened (`OBJECT_NOT_FOUND`); a physical id
  that cannot be read back needs a filtering control search.
  `catia_close_document` on a V5 product refuses, or reports, other unsaved
  documents (`data.other_unsaved_documents`). `catia_check_interference`:
  `data.interference_found` may be null and `data.summary.unclassified`
  counts conflicts of an unknown type.
- **Platform**: the derived-output submit plan has a `protection_checked`
  field; `catia_platform_request` has stricter path-segment rules.
- `CATIAToolError` takes `data=` directly.

### Integration notes
- Typed errors live in `catia_mcp/errors.py` only; a typed error's `data`
  and `next_actions` now reach the client in the failure envelope.
- Tools outside Part Design that can reshape a solid (parameter and relation
  edits, part update, GSD thick / close surface, reopening a sketch, undo /
  redo, scripts that are not read-only or that changed the model anyway)
  invalidate the part's topology tokens.
- Every tool definition states all four MCP hints and
  `additionalProperties: false` itself.
- `ruff check catia_mcp tests scripts` is clean. Sixteen COM modules are
  exempt from the broad-except rules through `per-file-ignores` in
  pyproject.toml; that list is debt to work down, not a clean bill.

### Not built, or known gaps
- Twelve older drawing tools (views, dimensions, template, print, new
  drawing), `catia_export`, `catia_inspect_api` and `catia_run_script` still
  return prose or JSON text; the server wraps it in an envelope whose `data`
  may be empty.
- Pillow is still an optional extra; without it screenshots are not resized.
- Platform tools are not gated separately when the service listens beyond
  loopback: whoever holds the bearer token acts with the stored platform
  login (read-only by default).
- Implicit per-session state (open sketch, active body, script session) is
  shared between HTTP clients.
- No where-used, revision list, maturity change, recent-documents tool,
  drawing GD&T through `DrawingGDTs`, view delete, or assembly constraints on
  3DEXPERIENCE: no documented automation route is known.
- `catia_reorder_feature` is a cut/paste workaround behind
  `confirm_cut_paste=true`.

### Not validated live (written before the first live run; see 0.4.1 for what R428 SP6 has confirmed since)
- **Runtime**: the lazily started STA worker and message filter; attaching
  without `CoInitialize` in `connect()`; `ActiveViewer.Update()` as the
  redraw; one liveness probe per call; the cached write target and the
  fail-closed guard on real content (a new unsaved part must stay writable);
  session-health latching and recovery with a real modal dialog; queue and
  busy timings against real operations; `catia_batch` against CATIA.
- **Perception**: every Win32 binding in `winutil.py`; whether CATIA dialogs
  expose child controls at all; the dismiss click; localized button labels;
  `mode=window` capture of the OpenGL viewer; `StartCommand("Undo")`;
  fingerprint coverage and cost on large models; camera save / restore;
  screenshots without the former settle delay; the script time budget on
  the STA thread; the background CHM build.
- **Topology and Part Design**: edge search rooted at the body on
  3DEXPERIENCE; geometric descriptors and their units on both platforms;
  outward normals; rebind tolerances; selection restore; every new limit
  type, fillet mode, thread, body transform and copy; the reorder recipe;
  pad `symmetric` meaning the height on each side.
- **Sketcher**: element names as stable ids; shared end points; constraint
  type codes other than length; the `equal` emulation; ellipse, slot and
  spline factory signatures; the computed corner / offset / mirror / trim.
- **Measurement, knowledge, GSD**: measure-extremes bounding box; direction
  and axis reads behind the angle; parameter unit strings and
  `OptionalRelation`; relation removal and restore; the new GSD factory
  signatures; `GSD_Set` as the default set.
- **Assembly, documents, PLM**: absolute placement and its read-back; the
  computed absolute positions; removal through the selection (and whether it
  raises a dialog); `physicalid` as a search criterion; the never-saved
  heuristic; closing with `discard_changes`; the V5 clash service and
  constraint references; the bounding-box pre-check frame.
- **Drawings**: `CatTextProperty` names and values; 1-based positions and
  per-character reads; what a `Text` assignment and `SetCellString` wipe;
  frame codes on a character range; colour encoding; anchor, angle and
  wrapping members; `GetPSText`; view lock / scale / angle; the update
  calls; isometric views; sheet management; working on a non-active sheet;
  PDF export; the cost of reading formatting per character. Run
  `scripts/probe_drawing_text.py` first.
- **Platform**: everything. No request from this code has reached a real
  tenant: the CAS login, re-login and CSRF refresh, TLS behind a corporate
  proxy, the credential store, paging and caps, truncation recovery,
  configuration filtering, derived outputs and downloads.
- **Mock**: its model of CATIA (what a text assignment wipes, enum values,
  caption behaviour) is an assumption, not an observation.

## [0.3.0] — Unreleased (pending live validation on 3DEXPERIENCE R428)

### Added
- **Background service, Fusion-MCP style.** `catia-mcp install` registers a
  per-user service that starts at logon (HKCU Run key, no admin rights;
  windowless `pythonw -m catia_mcp serve`), starts it now on
  `http://127.0.0.1:8765/mcp`, adds a `catia` server to Claude Desktop
  (classic and MSIX configs, through `catia-mcp proxy`, `.bak` kept) and to
  Claude Code (`claude mcp add --scope user --transport http`). New commands:
  `serve`, `proxy` (stdio bridge that starts the service when needed),
  `start`, `stop`, `status`, `uninstall`; `catia-mcpw` is the windowless
  launcher. `/health` reports version, commit, PID, uptime, calls, the busy
  call and the CATIA connection without touching COM. One instance per port.
- `scripts/install.ps1` (and `install.cmd`): one-line installer for a Windows
  laptop without admin rights: uv, a private Python 3.13,
  `uv tool install` from GitHub (`-Branch` for test branches), then
  `catia-mcp install` and `catia-mcp status`; `-Uninstall` removes it all.
  Guide: docs/background-service.md.
- Fusion-parity tools: `catia_run_python` (Python against the live COM
  objects, returns output and a `result`), `catia_screenshot` returns the
  picture as MCP image content with an optional view preset, `catia_set_view`
  with Z-up presets including 8 corner isometrics and explicit sight/up
  vectors, `catia_status`, `catia_get_selection`, `catia_undo` /
  `catia_redo`, `catia_api_search` / `catia_api_doc` over the installation's
  own automation reference (CHM). `CATIA_MCP_TOOLSET=core` lists only that
  core surface.
- Per-call timeout (`CATIA_MCP_CALL_TIMEOUT`, 600 s) returning
  `CATIA_TIMEOUT`, and `CATIA_BUSY` fast-fail (`CATIA_MCP_BUSY_GRACE`, 30 s)
  while CATIA is stuck, both naming open CATIA dialogs.
- Optional `images` extra (Pillow) for screenshot downscaling and PNG.
- `scripts/live_smoke_test.py --url` runs the live test through the service
  over HTTP; new steps for status, image screenshots, selection, Python,
  API search and undo/redo (`EYES` rows for a human to confirm), and a
  per-tool PASS/FAIL table.

- **Field report 2026-11-02 (first real use on R428 SP6).** Recipes that
  worked live through `catia_run_python` are now built in:
  - Drafting: `catia_drawing_set_sheet` (paper size, orientation,
    projection), `catia_drawing_move_view`, `catia_drawing_move_dimension`,
    `catia_drawing_delete_dimension`, `catia_drawing_set_dimension_text`,
    `catia_drawing_set_table_cell`, `catia_drawing_edit_text`,
    `catia_drawing_link_attribute` (title block cell -> part attribute such
    as the EIN `V_PartNumber`; says clearly when it is still empty) and
    `catia_drawing_apply_template` (copy a database template's background,
    title block and revision table). `catia_new_drawing` takes paper size,
    orientation and projection.
  - `catia_hole` threads: `thread_standard`, `designation` (e.g. M6),
    `thread_depth`, `through_all`; read back, tap drill reported.
  - Rectangle sketches add length constraints (`dimensions`, default on) so
    drawings can generate them.
  - 3D Part creation learns the site's part type: from a previously working
    type (`plm_types.json`), `CATIA_MCP_PART_TYPE`, or the customized type of
    any 3D Part open in CATIA; same for Physical Products
    (`CATIA_MCP_PRODUCT_TYPE`). `catia_new_part` accepts any type name.
  - PLM attribute tools read/write the root 3D Part (`target`), including
    `V_PartNumber`; `catia_assign_part_number` sets or requests an EIN
    (unverified on R428).
  - `catia_run_python` helpers for ByRef/array out-parameters:
    `fill_array`, `out_values`, `out_object`, `vbscript`.
  - `scripts/probe_3dx.py`: read-only probe of the site's PLM types, EIN
    attributes and API docs, to settle what automation may create.
- **Write guard** (the report's safety review): modifying tools refuse
  content owned by another user or Frozen/Released/Obsolete
  (`WRITE_PROTECTED`, override `allow_protected_write`), accept `target_id`
  and refuse when another window is in front (`TARGET_MISMATCH`);
  `catia_run_python` is guarded and reports Delete/Save/Paste calls;
  `catia_save_document` has `preview` and names what it writes;
  `catia_activate_document` reports partial matches and the activated
  object's id, owner and maturity; `catia_status` shows `write_target`.
  Drafting tools tell the guard which drawing they really write
  (`write_target`), close-with-save and view-regenerating dimension
  listings are guarded, export is not. The 3DEXPERIENCE login is learned
  from content the server creates (`plm_login.txt`; `CATIA_MCP_USER`
  overrides) and owners match across DOMAIN\\user / user@domain forms.
- `catia-mcp update` (and `--check`): reinstall the newest commit of the
  installed branch; the installer closes and reopens Claude Desktop.

- **Field reports 2026-11-03/04 (drawing sessions on R428 SP6).**
  - `catia_drawing_read`: one read-only call returns a drawing's structure:
    sheets, views (scale, axis origin), notes in order, tables with cells,
    title block for both template layouts (value below or beside the
    label), revision table, BOM, dimensions with value, type, frame,
    precision and texts, balloons, flags, datum features and FCF tables.
  - Annotations in sheet millimetres (axis-origin conversion built in):
    `catia_drawing_set_dimension_frame` (basic = rectangle 5, not circle 1;
    precision), `catia_drawing_add_flag` (diamond 5 / circle 3),
    `catia_drawing_add_datum`, `catia_drawing_add_fcf`; text tools accept
    `coords: "sheet"`.
  - `catia_drawing_print`: per-sheet print to file (the only 3DX route;
    warns that Microsoft Print to PDF can be image-only / Letter).
  - `catia_scale_body` (Affinity with the AxisOrigin raw PROPERTYPUT);
    `catia_get_inertia` / `catia_get_bounding_box` take `body_name` or "all".
  - `catia_activate_document` and `target_id` accept the PLM id (titles and
    captions change on rename; captions' ` A:1` suffixes are tolerated).
  - `catia_run_python` reports `modified: false` for scripts with no
    assignment or modifying call, and such read-only scripts may read
    Released or other users' drawings (pre-checks).
### Changed
- The server attaches only to a running CATIA; tools fail with
  `CATIA_NOT_RUNNING` until it is started, and reattach by themselves after
  CATIA restarts. `CATIA_MCP_LAUNCH=1` restores launching CATIA V5.
- Script tools (`catia_run_python`, `catia_run_script`) are on by default
  for stdio and loopback, off when listening beyond loopback unless
  `--allow-scripts`; `--no-scripts` / `CATIA_MCP_ALLOW_SCRIPTS=0` disable them.
- The HTTP transport is stateless with JSON responses, so a service or CATIA
  restart never strands a client on an expired session.
- Logs and state moved to `%LOCALAPPDATA%\catia-mcp` (`CATIA_MCP_HOME`
  overrides), rotating `catia_mcp.log`.
- pywin32 >= 311; httpx and uvicorn declared directly; CI adds Python 3.13
  and lints the service modules. `setup.sh` is deprecated in favour of
  `scripts/install.ps1`.

### Fixed
- `catia_set_view` used Y-up vectors in Z-up CATIA ('front' showed the top);
  presets now follow Z-up with orthogonal up vectors (to confirm live).
- `catia_screenshot` ignored width/height while reporting them, never
  checked the file and returned only a path; it now verifies the capture
  and returns the image.
- `catia_new_part` (3DEXPERIENCE) retried a refused 3D Part up to three
  times (55 s live); a CATIA refusal now stops at once, is remembered per
  connection (`CATIA_MCP_DEFAULT_PLM_TYPE` skips it), and file alerts are
  suppressed around PLMCreate/PLMOpen. `catia_add_new_part` fails fast with
  the cached refusal.
- Licence dialogs on every new part (live R428): a refused 3D Part raised
  "Execution error ... Unspecified error", which was not recognised as a
  refusal, so it was retried and never remembered. Script-engine execution
  errors now count as refusals, any failed 'auto' attempt is remembered, and
  refusals persist on disk for 30 days (`plm_refusals.json` in the state
  folder), so the dialog appears at most once per machine. A refused
  Physical Product is not retried either.
- `catia_drawing_apply_template` pasted the background twice while
  reporting one copy: the copy list is deduplicated, counts re-read and
  verified, surplus removed; title block / revision tables kept in the
  template's main view are copied and anchored; repeats need
  `allow_repeat`.
- Screenshots after a scripted zoom could be stale: the viewer is refreshed
  and an identical capture is retaken; 2D `origin` / `zoom` options.
- Volume of a pasted (non-main) body on 3DEXPERIENCE; ZX/YZ front views
  get an orientation hint; generate_dimensions says plainly that edge-picked
  dimensions must be placed in the UI.
- 3DEXPERIENCE fillets: `AddNewSolidEdgeFilletWithConstantRadius` failed
  on every edge reference; edges now come from the field-proven
  `Topology.CGMEdge` search, shared by `catia_list_edges` (12 edges on a box,
  not 16) and `catia_fillet`.
- `catia_drawing_generate_dimensions` honours `view_name`, reports every
  dimension it created on every view, drops hole internals (drill-point
  angle, tap drill, duplicate depths) by default, and angles are degrees.
- Section views no longer end in '-'; projection views name the sheet's
  projection method. A failed hole reports its sketch points (CATIA deletes
  the absorbed sketch with it); a smooth hole resets threads carried over
  from the previous hole.
- Fillet, chamfer, pad, shaft, groove and hole delete a feature whose update
  fails (`FEATURE_UPDATE_FAILED`) instead of leaving it broken in the tree;
  inputs are validated first.
- Pad sets symmetric/reverse through the parameter fallback and verifies the
  added volume (`FEATURE_NO_EFFECT`); a hole type CATIA rejects is
  `WRONG_GEOMETRY_EFFECT` instead of a silent simple hole.
- Solid features auto-close a sketch still in edition first.
- Bad input and missing objects are `INVALID_ARGUMENT` / `OBJECT_NOT_FOUND`
  instead of `COM_ERROR`; Python attribute errors on empty values are
  `INTERNAL_ERROR` instead of `UNSUPPORTED_CAPABILITY`.
- `catia_list_features` reported every type as 'unknown'.
- `catia_get_inertia` returns the InertiaService centre of gravity in mm and
  keeps 6 significant figures in the inertia matrix.
- Drawing tools accept 'main' / 'background' view aliases; list_views adds a
  role per view.
- CATIA V5 save/close no longer blocks on an overwrite prompt
  (`DisplayFileAlerts`); open/save refuse relative paths.
- COM runtime: the worker thread is a proper STA with an OLE message filter,
  so calls CATIA rejects while busy are retried (then `CATIA_BUSY`) instead
  of dropping the connection; module caches reset after CATIA restarts;
  disconnect no longer uninitialises COM under live proxies; shutdown is
  bounded when CATIA is stuck.

### Added
- **CATIA 3DEXPERIENCE (V6) support (123 tools total).** The server detects
  CATIA V5 or CATIA 3DEXPERIENCE on connect (`--platform` /
  `CATIA_MCP_PLATFORM` to force it) and the same tools drive both. A
  platform layer resolves the active Part (3D Shape level ActiveObject, or
  root occurrence -> RepInstances -> GetItem("Part") at 3D Part level), the
  editor selection, and the PLM services: new content via PLMNewService
  (3D Part, falling back to 3D Shape when the licence refuses it), save via
  PLMPropagateService, measurement via MeasurableService / InertiaService
  with CATMeasurableType read from the installation's type library.
  Assemblies use occurrences and instance positions; components are
  inserted by copy-paste under the root, verified by the child count.
  Drawings use DrawingRoot and the DrawingDefineGenView factory, bound from
  live type information. Not available on 3DEXPERIENCE, with explicit
  UNSUPPORTED_CAPABILITY: file export of database content, assembly
  constraints (engineering connections), face-driven drawing views. Built
  from the public object model and field macros, covered by offline
  contract tests; live smoke test passing on 3DEXPERIENCE R428 SP6, other
  releases unvalidated (docs/3dexperience.md).
- 3DEXPERIENCE PLM tools: `catia_search_database`,
  `catia_open_from_database` (refuses ambiguous matches),
  `catia_get_plm_attributes`, `catia_set_plm_attributes`,
  `catia_insert_existing_component`; `catia_get_product_tree` and
  `catia_activate_document` on both platforms.
- Part Design: `catia_rib`, `catia_slot` (removal verified), `catia_add_body`,
  `catia_set_active_body`, `catia_boolean` (add/remove/intersect/assemble),
  `catia_rename_feature`, `catia_set_feature_active`,
  `catia_set_visibility`, `catia_set_color`. `catia_create_sketch` takes a
  `support` (plane element or planar `Face.N`).
- GSD: `catia_gsd_translate`, `catia_gsd_rotate`,
  `catia_gsd_point_on_curve`, `catia_gsd_extract`, `catia_gsd_shape_fillet`.
- `catia_measure_element`, `catia_drawing_list_views`.
- API discovery: `catia_inspect_api` reads members, parameter names/kinds
  and enum values from the live type library (read-only);
  `catia_run_script` runs VBScript in CATIA, disabled unless the server is
  started with `--allow-scripts`.
- Typed failure codes (`WRONG_DOCUMENT_TYPE`, `NO_ACTIVE_DOCUMENT`,
  `OBJECT_NOT_FOUND`, `AMBIGUOUS_TARGET`, `PERMISSION_DENIED`, ...) with
  `effects.modified=false` when nothing was touched.
- `scripts/live_smoke_test.py`: builds and measures a throw-away part on a
  live V5 or 3DEXPERIENCE session and writes a JSON report.

### Fixed
- First live 3DEXPERIENCE run (R428 SP6) fixes; the smoke test went from
  46 passed / 4 failed to 51 passed / 2 expected skips / 0 failed:
  - `catia_measure_distance` (3DEXPERIENCE): measured through a V5-style
    `GetMinimumDistance` that no measurable exposes, so it always failed. It
    now uses `MeasurableBetween.DistanceMinTo` with the other element's axis
    system, returns mm (live: 50 mm and 10 mm on known geometry) and reports
    the closest points.
  - Topology after a boolean: `Face.N` / `Edge.N` / `Vertex.N` were searched
    from the body's last shape only, which exposes no cells on 3DEXPERIENCE
    when it is a boolean (`Add.1`), so `catia_list_faces`, measurements and
    the bounding box found nothing. One shared helper now falls back to the
    body when the last shape yields nothing; a non-empty enumeration (all
    field-validated V5 cases) is unchanged. (On 3DEXPERIENCE the helper now
    always searches the body; see the R428 findings below.)
  - Drawing views (3DEXPERIENCE): `DrawingDefineGenView` arguments were
    bound by kind from a guessed signature and never matched the real one
    (anchor first; style, update flag and view properties last), and the
    kind binding could put a detail circle centre into the view anchor.
    Arguments are now bound by parameter name from the type library, view
    properties come from `CATDrawingGenService`, and front views project the
    product's root occurrence. Live: front and projection views created; a
    standalone 3D Shape, which CATIA silently refuses to project, now fails
    with `UNSUPPORTED_CAPABILITY` before anything is created. Section
    profile types use the documented `CatOffsetSectionProfile` /
    `CatAlignedSectionProfile` there.
  - `catia_export`: a refused `ExportData` on 3DEXPERIENCE was a generic
    `COM_ERROR`; it is now `UNSUPPORTED_CAPABILITY` with the manual route. On
    both platforms an export succeeds only when the output file is written
    (a missing or stale file used to be reported as exported).
  - Drawing view lookups (`no user view yet`, unknown view name) are
    `OBJECT_NOT_FOUND` with `modified=false` instead of `COM_ERROR` with
    unknown modification; a factory call that creates no view is
    `FEATURE_NO_EFFECT` with `modified=false`.
  - `catia_get_inertia` centre of gravity (3DEXPERIENCE): called V5's
    `GetCOG`, which R428 measurables do not have; it now uses `GetCOfG`
    (live: (0, 0.0016, 20.17) mm on the smoke solid).
  - `catia_drawing_add_view` (3DEXPERIENCE): a 3D Part edited at shape level
    shows its 3D Shape in the editor, so the part's own title was not found;
    `part_name` now also matches the enclosing product's title, and the
    result names the product actually projected.
  - `scripts/live_smoke_test.py`: the report's platform was read after
    disconnecting ("platform not detected yet"); the projection view no
    longer runs (and fails) when the front view was not created; new
    `--plm-type` option, known-distance and topology-after-boolean checks.
- Further live findings on 3DEXPERIENCE R428 SP6 (B428_Cloud):
  - `catia_hole`: `AddNewHoleFromSketch` ignores its depth there (live: the
    bottom limit read 10 mm after asking for 20). The depth is now set on
    `BottomLimit.Dimension` and read back on both platforms; a depth that
    does not take fails with `WRONG_GEOMETRY_EFFECT`. A hole that drilled
    into air (sketched on the XY plane at the pad's bottom face, volume
    unchanged) was reported as "Hole created". The tool now measures the body
    volume before and after and reports the removed volume. A hole that
    removes nothing is reversed once and measured again; if it still removes
    nothing, the call fails with `FEATURE_NO_EFFECT` and `modified` unknown
    (the hole stays in the tree). A non-positive diameter or depth is now
    `INVALID_ARGUMENT` before anything is created.
  - `catia_user_pattern` (3DEXPERIENCE): a user pattern of a
    sketch-positioned Hole was created, rejected by CATIA on update, removed
    again and reported as a generic `COM_ERROR`. `DSYAutomation.chm` R428
    types `UserPattern.AnchorPoint` only as `CATIABase`, with no
    `SetAnchorPoint` and no recipe. A Hole seed is now refused with
    `UNSUPPORTED_CAPABILITY` before anything is created, and the message
    points to `catia_pocket`. Other seeds, and V5, are unchanged.
  - Topology (3DEXPERIENCE): a search from the last shape returns only the
    cells that feature created (2 faces when the last feature is a Hole).
    `catia_list_faces` / `catia_list_edges`, `Face.N` / `Edge.N` /
    `Vertex.N` resolution, measurements and the bounding box therefore saw
    a fragment of the solid. On 3DEXPERIENCE the search now always runs on
    the body (live: 14 faces for a block with 4 holes). V5 keeps the
    field-validated last-shape search with its body fallback.
  - Documented in docs/3dexperience.md, with no tool affected: R428 silently
    ignores `DrawingRoot.Standard = "ASME"`, commits DrawingGDT reference
    cells only when they are read back, and composes section view labels as
    prefix + ident + "-" + ident + suffix.
- `catia_move_component` and `catia_list_components` (V5): Position
  components were read with a Python list that late-bound COM never fills,
  so positions listed as 0 and a move wrote a zero rotation matrix. They are
  now read through SystemService.Evaluate, and rotations are applied to the
  component's axes about its own origin (the previous composition was
  transposed).
- `catia_pocket`, `catia_slot` and `catia_rib`: a feature that changed no
  material returned text starting with `FEATURE_NO_EFFECT:` as an ordinary
  result, so MCP `isError` was false and the call read as a success. They
  now fail like `catia_hole`: a structured `FEATURE_NO_EFFECT` envelope with
  `isError=true` and `effects.modified` unknown. This covers a pocket that
  removes nothing in an explicit `direction` or after the automatic flip, a
  slot that removes nothing, and a rib that adds nothing. The feature stays
  in the tree, and the message keeps its name, the measured volumes and the
  guidance (now also pointing to `catia_delete_feature`). Clients that
  matched the text prefix must read the envelope's `code` instead. Success
  results, the pocket auto-flip and the V5 call sequence are unchanged.
  `scripts/live_smoke_test.py` now reads the code from the envelope.
- Part Design, field evidence on V5-6R2020 (B30), signatures checked against
  the B30 type libraries:
  - Shaft/Groove set `RevoluteAxis` from the sketch's `AbsoluteAxis.VDirection`
    (a drawn-line axis raises E_FAIL; wrapping the sketch raises
    DISP_E_BADTYPE) and assign `FirstAngle` through the parameter object,
    because direct property PUTs fail on factory-returned objects under
    dynamic dispatch.
  - Hole threading is applied AFTER the hole materializes, with
    `ThreadingMode = 0` (B30 type libraries: 0 = threaded, 1 = smooth;
    threading before the first update breaks the rebuild).
  - Pad/Pocket/Hole/Shaft/Groove force the sketch's owning body in-work when
    the in-work object is a Geometrical Set (fresh documents fail with
    E_FAIL otherwise).
  - Pocket gains a `symmetric` option (`IsSymmetric`, mirrored extent).
  - SPA `Measurable` scalars are re-dispatched through
    `win32com.client.Dispatch`: on B30, late-bound dynamic dispatch reads
    `Volume`/`Area` as 0 (verified against exact primitive volumes, e.g. a
    sphere at 4/3*pi*R^3); the re-wrap is a no-op where the dispatch already
    carries type info.
- Sketcher: dimensional constraints set driving mode (`Mode = 0`) before
  `Dimension.Value`; `fix` sets `ReferenceType = 1` (fix in space);
  `OpenEdition()` returning `None` is retried once.

### Changed
- pywin32 is required only on Windows (dependency marker), so the offline
  test suite installs on any OS.
- CATIA calls and connection cleanup run serially on one STA worker. Ordinary
  errors and client cancellations do not lock the server; queued calls run after
  the current operation completes. Cancellation does not cancel a COM call.
- Server-boundary errors for all 98 existing tools now return a structured envelope
  and MCP `isError=true`; successful text outputs and tool schemas are unchanged.
  `UNSUPPORTED_CAPABILITY` retains cache, release and workbench guidance.
- Require `mcp>=1.27.0,<2` for structured handler results and transport-close
  cancellation support; declare the directly imported `jsonschema>=4.20,<5`.
- Windows CI installs development dependencies and runs pytest regression tests.

### Runtime limits
- A CATIA modal dialog can block the worker and shutdown. Client cancellation
  does not prove model rollback or stop an in-flight COM call. Close the blocking
  dialog; if CATIA cannot recover, terminate CNEXT and restart the MCP process.

### Added
- **Remote access over Streamable HTTP**: `catia-mcp --http` serves the tools
  at `/mcp` so the agent can run on a Mac or another machine while CATIA runs
  on a Windows PC or a cloud workstation. Loopback-only by default; binding
  any other address requires a bearer token (`--token` or `CATIA_MCP_TOKEN`,
  `--new-token` generates one), compared in constant time, with DNS-rebinding
  protection on loopback. stdio stays the default and is unchanged. Setup for
  Claude Code, Cursor, VS Code and Claude Desktop in docs/remote-access.md.
- **Knowledgeware module (98 tools total)**: `catia_create_parameter`
  (lengths and angles valuated with explicit units), `catia_set_formula`
  (create or modify in place), `catia_list_relations`,
  `catia_delete_relation` and `catia_create_design_table` with column
  associations, through the documented Parameters/Relations interfaces.
  Derived from the knowledge module proposed in PR #3.
- **Drafting views and annotations (93 tools total)**:
  `catia_drawing_projection_view` (right/left/top/bottom/rear via
  DefineProjectionView with the documented CatProjViewType values),
  `catia_drawing_section_view` (section view or cut along a polyline
  profile via DefineSectionView), `catia_drawing_detail_view`
  (DefineCircularDetailView), `catia_drawing_add_text` (DrawingTexts.Add)
  and `catia_drawing_add_table` (DrawingTables.Add with cell filling and
  column widths, the building block for title blocks and BOMs). Signatures
  taken from the V5 automation reference; derived from the drafting work
  proposed in PR #3, rewritten to the project's conventions. Awaiting live
  validation.
- `catia_delete_feature`: delete a feature by name through the selection
  (from PR #2's proposal).
- **Dimensioning generative views the way CATIA actually allows it** (87
  tools total). A V5R20 live lab established that generated projection
  curves are never exposed to Automation (GeometricElements shows only
  the axis and manual 2D items), so `catia_drawing_generate_dimensions`
  implements the proven route: one associative dimension per supported 3D
  sketch constraint via DrawingSheet.GenerateDimensions, with the drawing
  activated first (otherwise CATIA silently does nothing) and a dimension
  count postcondition. `catia_drawing_list_dimensions` reports values and
  status (basic_2d vs 3d_driven). The manual tools are rescoped to
  Factory2D geometry and CatDimType codes corrected to the 0-based enum
  (radius = 5 verified live).
- `catia_drawing_add_view` gains face-driven projection (`face`: the view
  is projected on a planar face's own plane via Measurable.GetPlane and
  SetProjectionPlane with the two in-plane vectors, orientation-independent)
  and `angle` for in-plane rotation. Field-proven on a real industrial part.
- Shared `read_measurable_array` helper: array-filling Measurable methods
  (GetCOG, GetPoint, GetPlane) run inside CATIA via SystemService.Evaluate
  and return the array directly; coordinates come back in the document's
  length unit (mm), so center of gravity and bounding-box vertices are no
  longer scaled.
- **`catia_user_pattern`** (85 tools total): copies of a feature placed on
  the points of a sketch, via AddNewUserPattern + AddFeatureToLocatePositions.
  Field-validated on V5R20 (4 copies measured on their sketch points plus the seed).
- `catia_circ_pattern` takes `axis` (x/y/z) and `center`; the rotation axis
  Reference is minted from a GSD line in a throwaway donor document, the
  only route accepted on V5R20 (an in-document GSD line makes the call
  fail with 0x80020009). Validated: 4 bosses at radius 40 mm, 0/90/180/270.
- `catia_rect_pattern` defaults its directions to the origin planes
  (PlaneYZ -> X, PlaneZX -> Y), validated on a measured 2x2 grid; explicit
  edges remain available.
- `catia_drawing_add_view` takes `body_name` to draw a single body
  (validated with a control view on V5R20).
- `catia_close_sketch` reports the closed sketch's name so later tools can
  address it reliably.
- `catia_rect_pattern` accepts optional `dir1_edge`/`dir2_edge` ('Edge.N')
  to pin the pattern directions on real topology edges. Field-proven on
  V5R20: edge references from the selection are accepted as directions,
  and CATIA rejects two parallel directions, so two adjacent edges
  sharing a corner are required.
- **Drafting module (experimental, 84 tools total)**: `catia_new_drawing`
  creates a CATDrawing and `catia_drawing_add_view` projects an open Part
  as a generative front view (xy/yz/zx) on the active sheet, built from
  automation probes field-validated on CATIA V5R20 by contributor
  ESE3X. `catia_drawing_list_view_geometry` lists a view's manually drawn
  2D geometry and `catia_drawing_add_dimension` places dimensions between
  such elements via DrawingDimensions.Add (generated curves are not
  addressable, see the generate_dimensions entry above). Section views,
  text and tables followed (see the entry above).
- README repositioned as agent-agnostic: per-client MCP setup for Claude
  Desktop/Code, Cursor, Windsurf, Cline, VS Code and generic stdio hosts,
  plus release/CI/license badges.

### Fixed
- **Center of gravity and bounding-box coordinates were scaled by 1000**:
  GetCOG/GetPoint/GetPlane return coordinates in the document's length
  unit (mm, field-observed on V5R20 via GetPlane on a real part), unlike
  Area/Volume which are MKS. The 0.2.2 conversion multiplied them by
  1000; removed.

## [0.2.2] — 2026-10-04

### Added
- **`catia_diagnose` tool** (79 tools total): reports the exact CATIA
  version/release/service pack, the Python/pywin32 environment, and probes
  which automation APIs the installation resolves (ShapeFactory and
  HybridShapeFactory methods matching exactly what the real tools call,
  SPAWorkbench availability), with guidance notes. Motivated by a V5R20
  field report where Part Design feature creation was intermittently
  unavailable (root cause later identified: stale pywin32 cache).
- Compatibility notes section in the README (V5R20 and V5-6 2020 field
  reports).

- **`catia_list_faces` tool** (80 tools total) and canonical indexed names
  (`Edge.N` / `Face.N`) from `catia_list_edges`, feeding the new topology
  path of `catia_measure_distance`.

### Fixed
- **Part Design overhaul after an adversarial API audit (30 confirmed
  findings)**: fillet, chamfer, draft and thickness now target real
  Face.N/Edge.N references and honor their schema arguments (previously
  silently ignored); shell anchors on the face to remove per the
  documented 3-parameter signature; rectangular and circular patterns use
  the full 12-parameter signatures (they failed with
  DISP_E_BADPARAMCOUNT on every call, and circular counts now go in the
  angular slot); holes use AddNewHoleFromSketch, set Diameter.Value
  correctly and honor the type argument; mirror drops its dead
  feature_name argument. Center of gravity and the inertia matrix are
  now computed through SystemService.Evaluate because in/out safearrays
  do not marshal through late-bound COM (previous COG output was the
  caller's unmodified zeros), with inertia data from the SPAWorkbench
  Inertia object (Measurable.GetInertia does not exist); mass from the
  CATIA material is reported. The bounding box is computed from a vertex
  sweep (Measurable.GetBoundingBox does not exist in any V5 release) and
  states its exactness. Pocket honors an explicitly requested direction
  instead of silently flipping it. Arc sweeps crossing 0 degrees are
  normalized. HSO selection and sketch state are cleaned up on all error
  paths.
- **`catia_measure_distance` can now target faces and edges**: topology
  resolves via the final shape's HSO enumeration and the selection's
  Reference property (`CreateReferenceFromObject` rejects HSO topology
  cells, field-verified E_INVALIDARG). Awaiting live field confirmation.
- **`catia_sketch_constraint` never worked**: it passed raw geometry elements
  where the API requires Reference objects (DISP_E_TYPEMISMATCH on every
  call), and most CatConstraintType enum codes were wrong (only tangent was
  correct). Both fixed; constraint names are now returned for verification.
  Root-caused and validated on live CATIA by a V5R20 field test campaign.
- **`catia_sketch_arc` called a method that does not exist**: Factory2D has
  no CreateArc in any V5 release. Arcs are now created as open circles via
  CreateCircle with start/end parameters (field-validated fix).
- **`catia_pocket` could report success while removing no material**: the cut
  side was never established. Orientation is now set explicitly, the body
  volume is measured before/after, the direction is flipped automatically
  when nothing was removed, and the result message states the measured
  effect (or FEATURE_NO_EFFECT honestly). Field-validated: 10x10x5 pocket
  removes exactly 500 mm3.
- **`catia_close_sketch` lost track of open sketches across server
  restarts**: it now re-adopts the document's in-work sketch instead of
  failing while CATIA visibly holds a sketch open.
- Missing COM APIs now return a clear `UNSUPPORTED_CAPABILITY` message
  naming the likely causes instead of a raw AttributeError. Field testing
  on V5R20 identified a stale pywin32 `gen_py` cache as the most common
  cause (methods that exist stop resolving); the error message, the
  diagnostics notes and a new Troubleshooting entry now point to clearing
  it first. V5R20 is confirmed running the full core workflow (part,
  sketch, pad) once the cache is cleared.
- Measurement tools obtain SPAWorkbench from the active document first:
  `GetWorkbench` is a Document method in the V5 automation model, not an
  Application method.

## [0.2.1] — 2026-10-02

### Fixed
- **All measurement tools returned MKS values mislabeled as mm**: CATIA V5's
  SPAWorkbench Measurable API returns meters/m2/m3 regardless of display
  units, so `catia_get_inertia`, `catia_get_bounding_box` and
  `catia_measure_distance` were off by factors of 1 000 to 1 000 000 000
  (volume), and the derived mass was wrong by 1e9. All measurement results
  are now converted to mm-based units at the server boundary; the inertia
  matrix is explicitly labeled `inertia_matrix_kg_m2`. Feature creation
  (pads, sketches, holes) was always genuinely in mm and is unchanged.
  Reported by a user via LinkedIn after real-model testing.

## [0.2.0] — 2026-08-20

### Added
- **Generative Shape Design (GSD) module** — 24 new wireframe/surface tools
  (geometrical sets, 3D points/lines/planes/splines/circles, multi-sections
  surface, sweep, extrude, revolve, fill, blend, offset, join, split, trim,
  symmetry, ThickSurface/CloseSurface), bringing the server to **78 tools**.
  Contributed by @gaoflow in #4, runtime-tested against a live CATIA V5
  instance (30/30 smoke tests).
- GSD smoke test script (`scripts/gsd_smoke_test.py`).
- CI workflow running the offline test suite on Windows (Python 3.10/3.12).

### Fixed
- **All 14 Part Design tools raised `AttributeError`**: `Body` has no
  `ShapeFactory` in the CATIA V5 automation model — now uses
  `part.ShapeFactory`. Reported in #1 by @wuqing8577-netizen, fixed via #4
  (also proposed in #2 by @amirhossein199741).
- `Application.ActiveEditor` does not exist in CATIA V5 — view refresh,
  screenshot, set-view and fit-all now go through `ActiveWindow.ActiveViewer`
  (#4).
- Screenshots: CATIA V5 cannot capture PNG; the format is now chosen from the
  file extension (JPEG/BMP/TIFF) with a JPEG fallback for `.png` paths (#4).
- `pip install -e .` failed: invalid `build-backend` replaced with
  `setuptools.build_meta` (#4, also proposed in #2 and #5).
- Log file is written next to the package instead of the process working
  directory (which is `System32` when launched by Claude Desktop) (#4).
- `catia_new_part` / `catia_new_product` no longer crash when CATIA rejects
  the requested name (read-only `Part.Name` on some versions); the actual
  outcome is reported honestly. Contributed by @ewhenbula-svg in #5.
- **mcp SDK pinned to `<2`**: mcp 2.0.0 removed the low-level
  `Server.list_tools`/`call_tool` decorator API, breaking the server at
  startup on fresh installs.

## [0.1.0] — 2026-02-25

Initial release: 54 tools covering documents, 2D sketching, Part Design,
assembly, measurement, export and view control over CATIA V5 COM automation.
