# CATIA 3DEXPERIENCE (V6) support

The server drives CATIA V5 and CATIA on the 3DEXPERIENCE platform with the
same tools. This page describes what changes on 3DEXPERIENCE, what does not
port and why, and how to validate it on your installation.

## Status

The 3DEXPERIENCE code paths were written against the published
3DEXPERIENCE automation object model and field-reported macros (sources
below), and are covered by offline contract tests with COM doubles
(`tests/test_3dexperience.py`).

**Live validation: one release so far.** `scripts/live_smoke_test.py
--drawing --plm-type 3DShape` passes on 3DEXPERIENCE R428 SP6 (B428_Cloud):
51 passed, 2 expected skips (STEP export, front view of a standalone 3D
Shape), 0 failed. A front view of a Physical Product and a right projection
view of it were also created through the tools on that release. Section,
detail and isometric views are bound from the documented signatures but not
yet run live. Treat other releases as unvalidated until the smoke test
passes there, and report what fails.

CATIA V5 behavior is unchanged, with one fix: component positions are now
read correctly (see the changelog).

**0.4.0 had its first live run on R428 SP6 on 2026-11-10.** The paragraph
above describes 0.3.0. `scripts/live_smoke_test.py --drawing --plm-type
3DShape` through the HTTP service: 59 PASS, 5 FAIL, 3 needing eyes, 2
expected skips, plus `scripts/probe_drawing_text.py` and
`scripts/bench_latency.py`. The platform web services
([platform.md](platform.md)) were not set up and are still untested live.

Confirmed live on R428 SP6 (2026-11-10):

- Attach, `catia_status`, `catia_diagnose`, `catia_get_model_state`
  (240000 mm3 for the block, fingerprint present), `catia_batch`,
  `catia_sketch_draw`, `catia_find_tools`, `catia_guide`,
  `catia_get_ui_state`, `catia_dismiss_dialog` refusing an unknown title,
  screenshots returned as image content, GSD, parameters, API inspection
  and search, `catia_run_python`.
- Topology tokens: a reference listed before the solid changed is refused
  with `STALE_TOPOLOGY_TOKEN` and nothing is created (the smoke script
  passed a pre-pocket `Edge.1` to `catia_fillet`; the refusal named the
  listing generation 2 against the current 4).
- `catia_boolean` reports `FEATURE_NO_EFFECT` when the added body lies
  inside the main body (volume unchanged), instead of claiming success.
- `catia_undo` / `catia_redo` verified by the model fingerprint: the undone
  point is named in `features_removed`, the redone one in `features_added`.
- The drawing text rules below, and a 3D Shape still gets no generative
  view (`UNSUPPORTED_CAPABILITY`, expected).

What that run got wrong, fixed in 0.4.1:

- `length_mm` of edges and `radius_mm` of cylinders were 1000 times too
  large (a 60 mm edge read 60000, a radius of 4 read 4000). Areas, volumes,
  centroids and distances were right.
- The first `catia_list_faces` on a new solid took 8 s for six faces. NOT
  proven fixed: the listing does less per face now and reports where its
  time goes (`topology_timing` in `diagnostics`), but the cause of the 8 s
  could not be found without CATIA.
- `catia_drawing_format_text` / `catia_drawing_edit_text` did not find a
  text by the name the smoke script assumed (`Text.1`): R428 names a new
  text `Text 1`, with a space.

Three of the five FAILs were mistakes of the smoke script itself (a stale
edge name, a boss that lay inside the block, the hard-coded text name); the
script now derives its expectations from the geometry. See
[TESTING-3DX.md](TESTING-3DX.md) for the re-test.

Still not run live: the 0.4.1 fixes themselves, the fillet / boolean / final
face listing of the corrected smoke flow, `rebind="by_descriptor"`, the
EYES rows (view orientation, the frame on one word and whether an edit
keeps it), table cells, the assembly rework, the dialog tools against a
real blocking dialog, every V5 path of 0.4.0, and the platform web services.

### Measured on R428 SP6

Through the HTTP service, `scripts/bench_latency.py`, 2026-11-10, server
0.4.0. Timings only; they depend on the machine and the session.

| Call | Time |
|------|------|
| `catia_status` | 67 ms mean (p95 87 ms, 10 runs) |
| `catia_get_model_state` | 142 ms mean (p95 159 ms, 10 runs) |
| `catia_list_features` | 52 ms mean (p95 63 ms, 10 runs) |
| `catia_screenshot` (image returned) | 261 ms mean (3 runs) |
| 20-line sketch, 20 `catia_sketch_line` calls + create + close | 1216 ms (61 ms per line) |
| the same sketch, one `catia_sketch_draw` | 286 ms (4.3x faster) |
| the same sketch, one `catia_batch` of 22 steps | 716 ms (1.7x faster) |
| `catia_new_part` (3D Shape created in the database session) | 38 s (one smoke run) |
| `catia_list_faces`, first call on a new solid | 8.0 s (one smoke run, 0.4.0) |
| `catia_list_faces`, later call (14 faces) | 1.7 s (one smoke run) |
| `catia_list_edges` (12 edges) | 0.95 s (one smoke run) |

The bench now times `catia_new_part` and the first / repeated face and edge
listings itself, so a regression (or the 0.4.1 improvement) shows.

## Setup

1. Start the native CATIA app from the 3DEXPERIENCE launcher, log in, and
   pick the collaborative space you want new content to go to.
2. Start the MCP server as usual (`python -m catia_mcp` or `catia-mcp`).
3. Call `catia_status`. The server attaches by itself to
   `CATIA.Application`, which 3DEXPERIENCE registers like V5, and reports the
   detected platform, the active editor, the write target and the session
   health.

The platform is detected from the object model (session services and
editors exist only on 3DEXPERIENCE). Force it with `--platform 3dx` or the
`CATIA_MCP_PLATFORM=3dx` environment variable if detection is wrong. With
both V5 and 3DEXPERIENCE installed, `CATIA.Application` points to whichever
registered last; run only the one you want.

## How the server finds things

| Need | 3DEXPERIENCE route |
|------|--------------------|
| Active Part | `ActiveEditor.ActiveObject` when it is the Part (3D Shape level); otherwise the root occurrence → `ReferenceRootOccurrenceOf` → `RepInstances` → `ReferenceInstanceOf` → `GetItem("Part")` (3D Part level) |
| Selection | `ActiveEditor.Selection` (searches only work in the active editor) |
| Topology (`Face.N`, `Edge.N`, `Vertex.N`) | `Topology.<Kind>` search from the **body**, never from its last shape: on R428 a last-shape search returns only the cells that feature created (2 faces when the last feature is a Hole) or none (a boolean, `Add.1`), while the body search returns the final solid (14 faces for a block with 4 holes). V5 keeps its field-validated search from the last shape, falling back to the body when that finds nothing. |
| Product structure | `Editor.GetService("PLMProductService").RootOccurrence` (or `PLMProductContext`), then `Occurrences` / `InstanceOccurrenceOf` / `ReferenceInstanceOf` |
| PLM attributes | `GetAttributeValue` / `SetAttributeValue` on the VPMReference (3D Part, product) or VPMRepReference (3D Shape, drawing; the Part's `Parent`) |
| Create | `GetSessionService("PLMNewService").PLMCreate` |
| Open | `GetSessionService("Search").DatabaseSearch` + `GetSessionService("PLMOpenService").PLMOpen` |
| Save | `GetSessionService("PLMPropagateService").PLMPropagate` |
| Measure | `Editor.GetService("MeasurableService")`, `Editor.GetService("InertiaService")` |

`PLMCreate`, `PLMOpen` and every out-parameter (points, arrays) go through
`SystemService.Evaluate` running a small VBScript, the same detour the V5
code uses for arrays, because out-parameters do not marshal through
late-bound COM.

## Tool behavior on 3DEXPERIENCE

| Area | Behavior |
|------|----------|
| Sketcher, Part Design, GSD, Knowledgeware | Same factory APIs as V5 once the Part is resolved. |
| `catia_new_part` | Tries a 3D Part, falls back to a 3D Shape when refused (`plm_type` forces one). Title goes to `V_Name`. In session only until saved. |
| `catia_new_product` | Physical Product (`VPMReference`); refused without the matching licence/role. |
| `catia_save_document` | Saves the **active editor's** content to the database. No Save As. |
| `catia_close_document` | No documented member says whether an editor is modified, so "clean" is never assumed: the call fails with `UNSAVED_CHANGES` unless `save=true` or `discard_changes=true` is passed. |
| `catia_open_document` | V5 only. On 3DEXPERIENCE it fails with `UNSUPPORTED_CAPABILITY` without calling CATIA; use `catia_open_from_database`. |
| `catia_search_database`, `catia_open_from_database` | Search by title (`V_Name`) or another attribute, `*` wildcards, paged with `offset`. Open by exactly one of `title`, `plm_external_id` (exact) or `physical_id` (32 hex). Opening refuses to guess between several matches: pass `revision` or `index`. A physical id is used only when it reads back as a match, or when a control search with a different id shows that the criterion filters. `data.revision_verified` says whether the opened revision was confirmed; a revision other than the one asked for is never opened (`OBJECT_NOT_FOUND`). |
| `catia_list_documents`, `catia_save_document` | Each editor reports `is_modified` as true or null, never false. The save preview and result name the child references loaded in the editor (never-saved and protected ones flagged); which saved children are modified cannot be read. |
| Faces and edges | `catia_list_faces` / `catia_list_edges` / `catia_list_vertices` return tokens with geometry. On a multi-feature body the edge search is rooted at the body (`CGMEdge`), so earlier features' edges are reachable. A token is refused with `STALE_TOPOLOGY_TOKEN` once the solid changed. |
| `catia_get_plm_attributes`, `catia_set_plm_attributes` | Attributes of the object in the active editor. Writes stay in session until saved; your role and data model decide what is writable. |
| `catia_hole` | `AddNewHoleFromSketch` ignores its depth argument on R428 (the bottom limit stays 10 mm), so the server sets `BottomLimit.Dimension.Value` and reads it back (on V5 too; a depth that does not take fails with `WRONG_GEOMETRY_EFFECT`). The body volume is measured before and after. A hole that removes nothing (live: sketched on the XY plane at the pad's bottom face, it drilled into air) is reversed once with `Hole.Reverse()` and measured again; if it still removes nothing the call fails with `FEATURE_NO_EFFECT`, leaving the hole in the tree. The result reports the removed volume. |
| `catia_user_pattern` | A Hole seed is refused with `UNSUPPORTED_CAPABILITY` before anything is created. On R428 CATIA rejects a user pattern of a sketch-positioned Hole on update. The missing input is probably the anchor point, but `DSYAutomation.chm` R428 types `UserPattern.AnchorPoint` only as `CATIABase`, with no `SetAnchorPoint` and no example, so no deterministic anchor is established. Cut circles with `catia_pocket` instead, or create one hole per position. Other seeds use the V5 recipe. |
| `catia_circ_pattern` | The V5 donor-document recipe needs files; on 3DEXPERIENCE the rotation axis is a GSD line kept in a `MCP_Construction` geometrical set of the part. |
| Measurement | Through `MeasurableService` / `InertiaService`. The `CATMeasurableType` codes are read from the installation's type library and picked by name (`GetMeasurable` returns whatever type is asked for). Minimum distance is `MeasurableBetween.DistanceMinTo`, which also returns the closest points. See units below. |
| `catia_list_components`, `catia_get_product_tree` | Flat, paged pre-order rows with path, depth, reference info and relative position; the absolute position is computed by composing positions from the root, not read from CATIA. |
| `catia_move_component`, `catia_remove_component` | Relative move or absolute placement (`position_matrix`, 12 values), read back; removal through the editor selection, verified by the parent's child count. An instance inside a sub-assembly needs `allow_nested=true`: the edit changes that sub-assembly for every assembly using it, so the write guard checks the sub-assembly's owner and maturity (`target_id` may name it or the active root). |
| `catia_check_interference` | Always a bounding-box pre-check on 3DEXPERIENCE (`PRECHECK_ONLY`, `is_clash_result=false`): it can rule pairs out, it cannot prove a clash. |
| `catia_insert_existing_component`, `catia_add_new_part` | The automation API lost its add/remove structure methods after 2013x, so the server opens (or creates) the component in its own editor, copies its root, pastes it under the active product's root, and checks that exactly one child was added. Nothing is rolled back if the check fails. `catia_insert_existing_component` reports `data.revision_verified` (pass `allow_unverified=true` to insert when the revision cannot be confirmed) and `data.source_was_already_open`; it never closes a window it did not open and refuses to insert the active product into itself. |
| Putting an existing 3D Shape into a 3D Part / product | No tool. Live on R428 SP6: pasting the shape under the product root is refused, and `VPMRepInstances.Add` exists in the type library but is undocumented and refused. The shape's **geometry** can be copied into the 3D Part's own shape: copy its body, then `Selection.PasteSpecial "CATPrtResultWithOutLink"` on the target Part. `"CATPrtResult"` (as result with link) does not create a link between two shapes from a script; `DSYAutomation.chm` says such links "must be done interactively", and a live propagation test confirmed the pasted solid did not follow its source. |
| Assembly constraints, `catia_add_component` | Not available: 3DEXPERIENCE uses engineering connections, which the documented automation API does not create. The four constraint tools and `catia_add_component` fail with `UNSUPPORTED_CAPABILITY` before any COM call. `catia_list_constraints` lists the root's engineering connections. |
| `catia_export` | `UNSUPPORTED_CAPABILITY`: `DSYAutomation.chm` documents no file export for database content, and on R428 the compatibility document refuses `ExportData`. Use CATIA's Export command (STEP needs the ST1 licence). Screenshots work. On both platforms an export only succeeds once the file is verified on disk. |
| Drawings | `catia_new_drawing` creates a Drawing; texts, tables and dimensions keep the V5 API. Generative views use the `DrawingDefineGenView` factory, whose `Define*` functions take the anchor (`iXPos`, `iYpos`) first and `iViewStyle`, `iComputeUpdate`, `iViewProp` (from `GetSessionService("CATDrawingGenService").DrawingGenViewProp`) last. The server reads the signature from the type library and binds arguments **by parameter name**, refusing with the discovered signature before calling when a name is unknown. Front views project product instances: the server passes the product's root occurrence (also for a 3D Shape edited inside a product, which `part_name` can name by the product's title). A standalone 3D Shape is refused with `UNSUPPORTED_CAPABILITY`, because CATIA silently creates no view for it. Face-driven and single-body views are V5-only. Generated (projected) edges are not exposed to automation (live R428: a selection search returns them as the view itself, without a reference), so associative dimensions come only from `catia_drawing_generate_dimensions`. On R428 that generated sketch constraints **and** Pad/Pocket lengths (live: hole depth 20 and block height 40 in a section view, the hole's radius constraint as R4 in the front view). The API has no diameter constraint type, and `DrawingDimension.DimType` is read-only, so a hole shows as R, not Ø. A pasted solid without history generates nothing. |

### Drawing text (confirmed live on R428 SP6, 2026-11-10)

Measured with `scripts/probe_drawing_text.py` on a scratch drawing: every
set was read back, and the operator said which letters carried the frame.

- Character positions in `SetParameterOnSubString` /
  `GetParameterOnSubString` are **1-based**: (start 3, count 2) on
  `ABCDEFGHIJ` framed `CD`, (2, 2) framed `BC`, (10, 1) framed `J`. A
  0-based start frames the character before the one meant.
- **Start 0 is the whole text for any count**: (0, 1) changed every
  character, exactly like (0, 0).
- A set that starts past the end is ignored without an error. **A read one
  position past the end mirrors the last character**, and a read at 0
  answers for the whole text. (This is what made the first version of the
  probe print "inconclusive".)
- Assigning `DrawingText.Text` **wipes the substring properties**, also when
  the same content is assigned: bold, italic, overline, strikethrough,
  superscript, font size, border, character ratio, spacing and kerning were
  all reset. **Whole-text properties survive**: `FrameType`, anchor, angle,
  position, font name, whole-text font size.
- **`catParagraph` inserts a line break** after the range it is set on
  (`ABCDEFGHIJ` became `ABCD` / `EFGHIJ`); `catAlignment` then read back on
  the whole first line; `catPlain` does not hold a value.
- `catFontSize` on a substring is in thousandths of a millimetre (3500 for
  3.5 mm). `catColor` reads 255 by default and ignored a set of 1: its
  packing is not known yet, the probe now tests candidates.
- A new text is named `Text 1` (with a space), not `Text.1`.

The enum values, read from the R428 type library (public automation
constants):

| `CatTextProperty` | | `CatTextFrameType` | |
|---|---|---|---|
| catBold | 0 | catNone | 0 |
| catItalic | 1 | catRectangle | 1 |
| catUnderline | 2 | catSquare | 2 |
| catOverline | 3 | catCircle | 3 |
| catStrikethrough | 4 | catScoredCircle | 4 |
| catSubscript | 5 | catDiamond | 5 |
| catSuperscript | 6 | catTriangle | 6 |
| catFontSize | 7 | catRightFlag | 7 |
| catParagraph | 8 | catLeftFlag | 8 |
| catPlain | 9 | catBothFlag | 9 |
| catColor | 10 | catOblong | 10 |
| catFontName | 11 | catEllipse | 11 |
| catBorder | 12 | catCustom | 12 |
| catAlignment | 13 | | |
| catCharRatio | 14 | | |
| catCharSpacing | 15 | | |
| catKerning | 16 | | |

`catia_drawing_edit_text`, `catia_drawing_set_table_cell` and
`catia_drawing_link_attribute` therefore snapshot the formatting, write the
content and replay the formatting, and report lost formatting as a failure.
`catia_drawing_format_text` addresses a substring or a 1-based range. The
server still reads the enum values from the installation's type library
rather than trusting this table. Not yet confirmed live: that the replay
after an edit puts a frame back on the same word (an EYES row of the smoke
test), the colour packing, and the same rules inside table cells.

### Drafting behaviors observed on R428

Live on R428 SP6. No tool depends on them today; code that adds such
features must account for them.

- `DrawingRoot.Standard = "ASME"` is silently ignored: the standard stays
  `"ISO"` and no error is raised. Read the property back after setting it.
- `DrawingGDT` reference cells written with `GetTextRange(1, i).Text = ref`
  commit only when a range is read back afterwards; otherwise the last
  written cell is lost. Read each range back after writing it.
- Section view labels are composed as prefix + ident + `"-"` + ident +
  suffix, so `SetViewName("SECTION ", "A", "")` gives `SECTION A-A`.
  `catia_drawing_section_view` does not call `SetViewName`; its `name`
  sets `view.Name`, which `DSYAutomation.chm` describes as the label
  prefix.

## Saving and safety

Saving writes to the shared 3DSpace database, visible to colleagues
according to your collaborative space. No tool saves implicitly: new parts,
attribute changes and edits stay in the session until `catia_save_document`
(or `catia_close_document` with `save=true`). `catia_save_document` with
`preview=true` shows what a save would write.

Writes into existing content go through the write guard: a target that
belongs to another user, is Frozen / Released / Obsolete, or cannot be
identified is refused with `WRITE_PROTECTED` unless the call passes
`allow_protected_write=true`. Passing the `target_id` from
`catia_status.write_target` makes a write fail with `TARGET_MISMATCH` when
another window is in front. `scripts/live_smoke_test.py`
saves nothing unless run with `--save`.

`catia_run_python` and `catia_run_script` run arbitrary code with your
rights. They are on for stdio and a loopback service, and off when the
server listens on the network unless it starts with `--allow-scripts`.

## Licences and roles

Field reports agree that scripted creation of a 3D Part (`"3DPart"`) or a
Physical Product (`"VPMReference"`) requires an extra licence (reported as
E70 or VMX) and otherwise fails with "Operation not authorized"; 3D Shapes
and Drawings can always be created. STEP export requires the ST1 exchange
licence. `catia_diagnose` reports which services your session exposes.

## Measurement units

V5 automation returns volume and area in MKS (m³, m²) and point coordinates
in mm; the server converts everything to mm-based units. On 3DEXPERIENCE
R428 SP6 the smoke test confirmed the same convention for volume, area and
coordinates (a 100 × 60 × 40 mm block measures 240000 mm³, its 100 × 60
face 6000 mm², its bounding box 100/60/40), and `DistanceMinTo` returns mm
(50 mm and 10 mm on known construction geometry). Results carry a
`units_note`. The 0.4.0 run of 2026-11-10 found one exception in the
server, not in CATIA: edge lengths and cylinder radii in the topology
listings came back 1000 times too large (fixed in 0.4.1; the smoke test
now checks the block's edges are 40 / 60 / 100 mm and the hole radius 4). On another release, the smoke test settles it: a ratio of 1e9
or 1e-9 in the report means the convention differs.

## Discovering the API on your release

The full reference ships with the installation as `DSYAutomation.chm` in
`win_b64\code\bin`. The server reads the same API live:

```text
catia_inspect_api  path="part.ShapeFactory"  filter="AddNew"
catia_inspect_api  path="editor.GetService(\"MeasurableService\")"  enum="CATMeasurableType"
catia_inspect_api  path="app"  filter="Export"
```

Paths start at `app`, `editor`, `document`, `part`, `product`, `selection`
or `window`, and only read properties or call the getters `Item`,
`GetItem`, `GetService`, `GetSessionService`, `GetWorkbench`,
`GetTechnologicalObject` and the occurrence/instance navigation methods.

## Validating and reporting

On the Windows machine running CATIA:

```bat
python scripts\live_smoke_test.py --drawing --report smoke_report.json
```

Without the licence for scripted 3D Part creation, add `--plm-type 3DShape`:
the default first tries a 3D Part, and CATIA shows its refusal as a modal
"Operation not authorized" dialog that blocks the run until you close it.

It connects, runs `catia_diagnose`, builds and measures a throw-away part,
exercises sketches, pads, pockets, patterns, fillets, bodies, booleans,
topology after a boolean, GSD, distances on known geometry, parameters,
views, screenshots and API inspection, and writes a JSON report with every
tool's output. Expected values are computed from the geometry (volumes,
face counts, radii) and a failed check says "expected ..., actual ...". At
the end it asks about the few steps only eyes can confirm and stores the
answers; the report header names the server version and commit. Send that report and the `catia_diagnose` output with your
3DEXPERIENCE release when something fails.

## Sources

- Rand 3D, "Transitioning Macros from CATIA V5 to 3DEXPERIENCE" series:
  creating/opening/saving, services, product modeler, part modeling and
  drafting.
- Eng-Tips threads on 3DEXPERIENCE `MeasurableService` and `InertiaService`
  macros.
- Scripting4V5 on V6 `PLMNewService` creation and naming.
- CATIA Widgets on navigating the V6 product structure.
