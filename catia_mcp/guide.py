"""catia_guide: curated best practices for driving CATIA through this server.

The topics collect what this project learned the hard way, mostly on
3DEXPERIENCE R428: which automation calls silently do nothing, which need a
detour, and how to verify a step. Each entry says how far it is proven:
"live" facts were observed on a real session (release noted), the rest is
documented API behaviour or this server's own contract.

The module is pure data plus lookup: it never touches CATIA (uses_com is
False), so it answers while CATIA is closed, busy or blocked by a dialog.
"""

from __future__ import annotations

import re
from typing import Any

from catia_mcp.errors import ObjectNotFound
from catia_mcp.results import operation_result

GUIDE = "catia_guide"

# Each topic: title, summary (one line, shown in the topic list), body
# (markdown). Tool names in backticks are checked against the registry by
# tests/test_perception.py, so a renamed tool cannot leave a stale recipe.
TOPICS: dict[str, dict[str, str]] = {
    "workflow": {
        "title": "The working loop: act, look, verify, undo",
        "summary": "Small verified steps; which tool to reach for at each point of the loop.",
        "body": """\
Work in small steps and check each one before the next.

1. Orient: `catia_status` (platform, active object, write target, open
   dialogs, session health). Nothing else is needed to attach.
2. Read before writing: `catia_get_model_state` returns the feature tree,
   bodies with volume, sketches, geometrical sets, parameters and update
   status in one call, plus a `fingerprint`.
3. Act with a dedicated tool when one fits. Otherwise script it with
   `catia_run_python` (one script can do a whole step; it reports what
   changed).
4. Verify: compare `catia_get_model_state` (fingerprint, volume_mm3,
   feature list) with what you expected, and look with `catia_screenshot`.
   A tool returning ok=true means the call went through, not that the
   geometry is what you wanted.
5. Wrong result: `catia_undo`, then retry differently. Do not stack fixes
   on a broken step. Undo is verified by a structural fingerprint
   (confirmed live on R428 SP6 (2026-11-10): undo and redo of a point came
   back verified, naming it in features_removed / features_added):
   `changed: true` proves the step; `changed: null` (code NO_EFFECT) means
   no change was SEEN, not that nothing was undone (text formatting,
   feature activation, colour are outside the fingerprint, see
   `fingerprint_blind_to`). Look with `catia_drawing_read` /
   `catia_get_model_state` / `catia_screenshot` before a second undo, or
   it steps past an edit you wanted to keep.
6. A call fails with CATIA_BUSY, CATIA_TIMEOUT, MODAL_DIALOG_BLOCKED or
   SESSION_STATE_UNKNOWN: call `catia_get_ui_state`. A dialog is usually
   open (see topic `dialogs`). After a timeout, or a CATIA_BUSY whose
   `modified` is null (call_state "interrupted"), re-read the model before
   repeating a write: the first attempt may have been applied. Writes are
   re-enabled by a successful read such as `catia_status`, never by a
   script or by `catia_disconnect`.

Failures carry a stable `code` and `effects.modified` (true / false / null
= unknown). Never retry a write whose `modified` is null without reading
the model first.""",
    },
    "out_parameters": {
        "title": "ByRef / out-parameters read back empty under pywin32",
        "summary": "GetCoordinates, GetDirection, GetLink, PLMCreate...: use fill_array / out_values / out_object.",
        "body": """\
Late-bound COM (pywin32 IDispatch) passes Python values by value. A method
that returns its result through a ByRef or array parameter therefore
"succeeds" and leaves your variable untouched: zeros, None, or the list you
passed in. Live on R428: `GetLink`, `GetCoordinates`, `GetDirection`; the
same applies to `PLMNewService.PLMCreate` and `PLMOpenService.PLMOpen`.

Inside `catia_run_python` call such methods through CATIA's own script
engine with the predefined helpers:

- `fill_array(obj, 'GetCoordinates', 3)` -> `[x, y, z]` (CATIA fills an
  array; extra inputs go after the count).
- `out_values(obj, 'GetDirection', 3)` -> three scalar out-parameters.
- `out_object(obj, 'GetLink', *inputs)` -> an object out-parameter.
- `vbscript(code, 'FunctionName', *args)` for anything else.

They run a small VBScript through `SystemService.Evaluate`; the object and
inputs are passed as parameters, never spliced into script text.

Related live finding (R428 SP6): some Reference-typed properties refuse
plain assignment ("can not be set"); `Affinity.AxisOrigin` only accepted a
raw DISPATCH_PROPERTYPUT. In a script:
`from catia_mcp.automation import put_property_raw` and
`put_property_raw(obj, 'AxisOrigin', value)`.

Always read a value back after setting it. Live on R428,
`DrawingRoot.Standard = "ASME"` is silently ignored (stays "ISO").""",
    },
    "plm_save": {
        "title": "3DEXPERIENCE: content lives in the database, saving publishes",
        "summary": "No files, no Save As; nothing saves implicitly; save only when the user asks.",
        "body": """\
On 3DEXPERIENCE there are editors, not documents. Content is created with
`PLMNewService.PLMCreate`, opened with a database search plus
`PLMOpenService.PLMOpen`, and saved with `PLMPropagateService.PLMPropagate`.

- New parts, edits and attribute changes stay in the session until
  `catia_save_document`. No tool saves implicitly.
- Saving writes to the shared 3DSpace database, where colleagues see it.
  Save only when the user asked. `catia_save_document` with preview=true
  describes what would be saved and writes nothing.
- There is no Save As. `catia_close_document` discards unsaved changes
  unless told to save.
- `catia_new_part` tries a 3D Part and falls back to a 3D Shape when the
  session lacks the licence/role ("Operation not authorized"); a Physical
  Product needs that role too. 3D Shapes and Drawings can always be created.
- File export (STEP etc.) is not available through automation for database
  content on R428: `catia_export` answers UNSUPPORTED_CAPABILITY and the
  route is CATIA's own Export command.
- PLM attributes are read and written with GetAttributeValue /
  SetAttributeValue on the VPMReference (3D Part, product) or the
  VPMRepReference (3D Shape, drawing: the Part's `Parent`).
- A dirty (unsaved) flag is not exposed by the automation API: status
  reports `dirty: null` on 3DEXPERIENCE. Do not infer "saved" from it.""",
    },
    "write_guard": {
        "title": "Write guard: owner, maturity and target_id",
        "summary": "WRITE_PROTECTED and TARGET_MISMATCH, and how to pin a write to one object.",
        "body": """\
Every modifying tool is checked before it runs:

- WRITE_PROTECTED: the object in front belongs to another user, or is
  Frozen / Released / Obsolete. Nothing was changed. Make a copy or a new
  revision, or ask the owner. Pass allow_protected_write=true only when the
  user explicitly asked to change that object.
- TARGET_MISMATCH: you passed target_id and another window is in front.
  Activate the right one with `catia_activate_document`, then retry.

Read `catia_status` -> `write_target` before a series of writes and pass
its `id` as target_id on each: the PLM id is stable, window titles keep the
old name after a rename.

If the 3DEXPERIENCE login differs from the Windows user name, the server
learns it from content it creates; set CATIA_MCP_USER to state it.

`catia_run_python` goes through the same guard unless the script passes a
static read-only allowlist: it only reads attributes, calls automation
getters (Item, GetItem, Get*, Is*, Has*, Find*, ValueAsString), pure
builtins and string/dict read methods, and stores only into plain names,
`session[...]` or lists/dicts it built itself. Anything outside that list
is treated as a write (guard on, model fingerprinted): any attribute
assignment (`x.Name = ...`, whatever x is called), any other method call,
getattr, imports, def. Reading a Released drawing with such a script is
therefore allowed; changing it is not. The check is static, not a
sandbox. Scripts that call Delete / Save / Paste / Close are logged and
flagged in the result's warnings.""",
    },
    "topology": {
        "title": "Topology references: Face.N / Edge.N are positions, not identities",
        "summary": "Re-list faces and edges after every shape change; search from the body on 3DEXPERIENCE.",
        "body": """\
`Face.N`, `Edge.N` and `Vertex.N` index the result of a topology search on
the current solid. They are positions in that list, so:

- Any feature that changes the shape renumbers them. List again
  (`catia_list_faces`, `catia_list_edges`) after every such step and never
  reuse an index taken before it.
- The listings return tokens (face:..., edge:...) bound to the topology
  generation they were listed at. A token or a Face.N / Edge.N name from
  before the last shape change is refused with STALE_TOPOLOGY_TOKEN and
  nothing is changed (confirmed live on R428 SP6 (2026-11-10): an edge
  listed before a pocket and a pattern was refused by `catia_fillet`). List
  again, or pass rebind="by_descriptor" to re-find the cell by its
  recorded geometry (not yet exercised live).
- The first listing after the solid changed is the slow one (8 s for the
  six faces of a block on R428 SP6 with 0.4.0; later listings 1 to 2 s).
  The default `detail="basic"` returns token, type, area or length,
  centroid, normal / axis and radius; pass `detail="full"` only when you
  need `feature`, `related_features` or `bbox_mm`. `diagnostics` holds a
  `topology_timing` entry saying where the time went.
- On R428 an edge has no `start_mm`, `end_mm` or `centroid_mm`: choose
  edges by `type`, `direction` and `length_mm`. Lengths and radii are mm
  (0.4.0 listed them 1000 times too large on 3DEXPERIENCE); they are
  cross-checked against the body's vertices and a listing that could not
  be checked says so in `warnings`.
- A STALE_TOPOLOGY_TOKEN error carries `generations_behind` and
  `lister_filters`. FEATURE_NO_EFFECT and WRONG_GEOMETRY_EFFECT leave the
  feature in the tree: `effects.modified` is true, `data.feature` names it,
  remove it with `catia_delete_feature`.
- On 3DEXPERIENCE R428 (live) the search must start from the BODY. From
  the last feature it returns only the cells that feature created (2 faces
  for a Hole) or nothing (a boolean). The server's tools already do this;
  in a script use `Selection.Search("Topology.Face,sel")` with the body
  selected.
- Resolving topology uses the selection, so it replaces what the user had
  selected.
- Generated (projected) edges of drawing views are not exposed to
  automation at all (live R428): a search returns the view itself without
  a reference. Associative drawing dimensions come only from
  `catia_drawing_generate_dimensions`.

Prefer references that survive edits: a sketch, a plane, a named feature,
a parameter.""",
    },
    "drawing": {
        "title": "Drawing rules",
        "summary": "Read first, sheet millimetres, what automation cannot dimension, behaviours seen on R428.",
        "body": """\
- Read the whole drawing first with `catia_drawing_read`: views with axis
  origins, notes, tables, title block, dimensions with frames.
- Positions passed to the drawing tools are SHEET millimetres; the tools
  convert to each view's own axis-origin coordinates. In a script you must
  convert yourself (view x/y, scale, angle).
- Basic dimensions: `catia_drawing_set_dimension_frame` with frame="basic".
- Generated view edges cannot be dimensioned by automation. Ask the user to
  place those dimensions in the UI, then format them with the tools.
- `GetValue().Value` of an ANGLE dimension answers in radians (live R428:
  a 120 degree drill point read 2.0944).
- `DrawingDimension.DimType` is read-only and there is no diameter
  constraint type: a generated hole dimension shows as R, not as a diameter.
- Section view labels compose as prefix + ident + "-" + ident + suffix:
  `SetViewName("SECTION ", "A", "")` gives "SECTION A-A".
- `DrawingGDT` reference cells written through `GetTextRange(1, i).Text`
  commit only when the range is read back afterwards; read each back.
- A front view needs a product instance: a standalone 3D Shape silently
  produces no view on R428, so the tool refuses it.
- Text content and formatting: see topic `drawing_text` before assigning
  `DrawingText.Text` anywhere.""",
    },
    "drawing_text": {
        "title": "DrawingText: assigning Text wipes formatting; substring positions are 1-based",
        "summary": (
            "Rules for texts and table cells confirmed live on R428 SP6: 1-based positions, "
            "Text wipes substring formatting, enum values, catParagraph, text names."
        ),
        "body": """\
Everything here was confirmed live on R428 SP6 (2026-11-10) with
scripts/probe_drawing_text.py (set, read back, and an operator looking at
the drawing), unless a line says otherwise.

1. Assigning `DrawingText.Text` wipes every substring property of that
   text: bold, italic, frames on a run (catBorder), size, character ratio,
   spacing, kerning. It happens even when the SAME content is assigned.
   The whole-text properties survive: `FrameType`, anchor, angle, position,
   font name and the whole-text font size. Before changing the content,
   snapshot the substring parameters (`GetParameterOnSubString` for each
   property over each run), assign the text, then replay them with
   `SetParameterOnSubString`. Or use the server's text tools
   (`catia_drawing_edit_text`, `catia_drawing_format_text`, the flag /
   datum / FCF tools), which snapshot and replay for you.

2. `SetParameterOnSubString` / `GetParameterOnSubString` positions are
   1-based: the first character is 1, not 0. Setting (start=3, length=2) on
   "ABCDEFGHIJ" framed "CD". A 0-based start puts a frame one character
   early.
   - start=0 addresses the whole text whatever the length: (0, 1) changed
     every character, exactly like (0, 0). Never use 0 for "the first
     character".
   - A set that starts past the end is ignored without an error.
   - A read one position past the end mirrors the last character, and a
     read at 0 answers for the whole text (0 or -1 when the characters
     differ).
     Do not find the text length by reading until a value changes.

3. `catParagraph` is not a harmless flag: setting it on a range inserts a
   line break after that range ("ABCDEFGHIJ" became "ABCD" / "EFGHIJ").
   `catAlignment` then read back on the whole first line, not on the range
   it was set on. `catPlain` does not hold a value (set 1, reads 0). Leave
   these three alone unless a line break is what you want.

4. A new text is named 'Text 1', 'Text 2' on R428 (a space; V5 names them
   'Text.1'). Never assume the name: `catia_drawing_add_text` returns it in
   data.name, `catia_drawing_read` lists them.

Values (public automation constants, read from the R428 type library):

- CatTextProperty: catBold 0, catItalic 1, catUnderline 2, catOverline 3,
  catStrikethrough 4, catSubscript 5, catSuperscript 6, catFontSize 7,
  catParagraph 8, catPlain 9, catColor 10, catFontName 11, catBorder 12,
  catAlignment 13, catCharRatio 14, catCharSpacing 15, catKerning 16.
- CatTextFrameType: catNone 0, catRectangle 1, catSquare 2, catCircle 3,
  catScoredCircle 4, catDiamond 5, catTriangle 6, catRightFlag 7,
  catLeftFlag 8, catBothFlag 9, catOblong 10, catEllipse 11, catCustom 12.
- A frame on a run is catBorder (12) with a CatTextFrameType value; a
  frame around the whole text is the `FrameType` property.
- catFontSize on a substring is in thousandths of a millimetre: a 3.5 mm
  text reads 3500, a 7 mm text 7000. `GetFontSize` / `SetFontSize` use mm.
- catCharRatio reads 100 by default (presumably percent).
- catColor reads 255 by default; which packing of red, green and blue the
  integer uses is not yet known (setting 1 was ignored). The probe now
  tests the candidates; until then set colours in the UI.
- Setting superscript cleared a subscript set just before; underline did
  not hold once overline and strikethrough were set after it (which of the
  two cleared it was not isolated). Each of them round-trips alone.

Consequences for scripts:

- Never "fix a typo" with `text.Text = text.Text.replace(...)` on a
  formatted note: the frame around a flag number or a bold word is gone
  afterwards, with no error.
- To frame characters 5 to 7 of a text: start=5, length=3.
- Table cells are DrawingText objects too (`table.GetCellObject(row,
  column)`): the same rules are expected to apply (not probed in a table).
- After writing, read the parameters back; do not trust the absence of an
  exception.""",
    },
    "dialogs": {
        "title": "Dialogs block the automation API",
        "summary": "See them with catia_get_ui_state, dismiss only safe buttons, otherwise ask the user.",
        "body": """\
While CATIA shows a modal dialog (licence request, update error, save
prompt, a command panel) every COM call is refused or hangs. The symptoms
are CATIA_BUSY, CATIA_TIMEOUT or MODAL_DIALOG_BLOCKED. After the dialog is
gone, a plain read (`catia_status`) re-enables writes; `catia_run_python`
and `catia_disconnect` do not.

- `catia_get_ui_state` lists CATIA's windows and dialogs through Win32
  only (no COM), so it answers while CATIA is blocked: title, class,
  modal, static text, button labels. With screenshot=true it also returns
  a picture of the whole CATIA window, dialogs included.
  `catia_screenshot` with mode="window" gives the same picture when CATIA
  is not blocked.
- `catia_dismiss_dialog` presses a named button on a named dialog, but only
  a non-destructive one: OK on a message that offers nothing else, Close,
  Cancel, plus (title pattern, button) pairs the user added in
  CATIA_MCP_DIALOG_ALLOW. It never presses Save, Yes, No, Delete or
  Overwrite: those decide about the user's data, so describe the dialog and
  ask the user to answer it in CATIA. OK is refused (PERMISSION_DENIED)
  whenever "nothing else" cannot be shown: the controls were not all read,
  a button has no readable label, the dialog has other controls or is not
  a standard dialog.
- Only the topmost enabled dialog can be answered. A dialog listed with
  enabled=false is waiting on the one above it (an update error over a
  feature panel): answer that one first (INVALID_STATE otherwise).
- CATIA draws some panels with its own toolkit; their buttons are not
  Win32 controls. Such a dialog is listed with controls_readable=false and
  cannot be dismissed from here.
- A script that opens a dialog (MsgBox, a command started with
  StartCommand) blocks itself. Do not open UI from `catia_run_python`.
- After dismissing a dialog that interrupted a write, read the model
  (`catia_get_model_state`) before repeating the write.""",
    },
    "scripting": {
        "title": "catia_run_python: the escape hatch",
        "summary": "Predefined names, what comes back, the time budget, saved scripts, discovering members.",
        "body": """\
`catia_run_python` runs Python in the server against the live COM objects.

- Predefined: catia / app (Application), conn, platform ('v5' / '3dx'),
  part(), body(), document(), editor(), product(), selection() (resolved
  when called), math, json, session (a dict kept between calls), args (the
  `args` object you passed), and the out-parameter helpers of topic
  `out_parameters`.
- Output: print() text, plus `result` (or a trailing expression). COM
  objects come back as their type name, not as data: extract the values you
  need.
- The result includes a model summary when the script may have written:
  whether the fingerprint changed, features added / removed, volume before
  and after. Pass update=true to rebuild the part afterwards and get the
  update error text if the rebuild fails; screenshot_after=true to get the
  picture in the same call.
- Time budget (time_budget_s): checked between Python lines of your
  script. It stops a runaway Python loop; it cannot interrupt a single COM
  call that CATIA is still executing, and a script that swallows every
  exception inside its loop can outlive it. Keep loops bounded.
- `session` keeps plain values across calls. COM objects stored in it are
  dropped when CATIA is re-attached (they belong to the old process).
- Reusable snippets: `catia_script_save`, `catia_script_list`,
  `catia_script_load`, `catia_script_delete`; run one with script_name.
- Finding members: `catia_inspect_api` reads the live type library
  (members, parameter names and directions, enum values);
  `catia_api_search` / `catia_api_doc` read the automation reference
  installed with this CATIA. The first search builds an index in the
  background and may answer INDEX_BUILDING: call again.
- Units: see topic `units` before trusting a raw measurement.""",
    },
    "units": {
        "title": "Units",
        "summary": "Tools answer in mm / mm2 / mm3 / kg; raw automation mixes MKS and mm.",
        "body": """\
The server's tools return mm-based values and put the unit in the key
(volume_mm3, area_mm2, ..._mm).

Raw automation does not: V5 Measurable returns volume in m3 and area in m2
but point coordinates in mm. The 3DEXPERIENCE MeasurableService follows the
same convention (live R428 SP6: a 100 x 60 x 40 mm block measured
240000 mm3 after conversion). `DistanceMinTo` answers in mm. In a script,
convert explicitly (m3 * 1e9 = mm3) and sanity-check against a known
dimension: a factor of 1e9 or 1e-9 means the convention differs on that
release.

Angles: a drawing angle dimension's value is in radians (topic `drawing`).
Check any other angle against a known one before relying on its unit.""",
    },
    "recipe_part": {
        "title": "Recipe: new part -> sketch -> pad -> verify",
        "summary": "The shortest verified path to a first solid.",
        "body": """\
1. `catia_new_part` (name="Bracket"). On 3DEXPERIENCE this may create a 3D
   Shape instead of a 3D Part when the role is missing; the result says
   which. It is in session only: nothing is saved.
2. `catia_status` -> note `write_target.id` and pass it as target_id on the
   writes below.
3. `catia_create_sketch` (plane="xy").
4. `catia_sketch_centered_rectangle` (width=100, height=60). Lengths are mm.
5. `catia_close_sketch`.
6. `catia_pad` (height=40). It measures the volume before and after and
   fails with FEATURE_NO_EFFECT when nothing was added.
7. Verify: `catia_get_model_state` -> one body, features Sketch.1 / Pad.1,
   volume_mm3 = 240000, update.up_to_date true. Then `catia_screenshot`
   (view="isometric") to look at it.
8. Wrong? `catia_undo`, check `changed` is true (null = not verified:
   re-read the model before another undo), redo the step.

For many entities at once use `catia_sketch_draw` (one call for a whole
profile) or `catia_batch`. Measured on R428 SP6 for a 20-line sketch: 20
single calls 1216 ms, one `catia_sketch_draw` 286 ms (4.3x faster), one
`catia_batch` 716 ms (1.7x). `catia_new_part` itself took 38 s there (the
3D Shape is created in the database session): say so before calling it.""",
    },
    "recipe_drawing_annotate": {
        "title": "Recipe: annotate an existing drawing",
        "summary": "Read, locate in sheet mm, write with the text-safe tools, re-read.",
        "body": """\
1. Activate the drawing window (`catia_activate_document`), then
   `catia_status`: check `write_target` is the drawing, that you own it and
   that it is not Released.
2. `catia_drawing_read`: views with origins and scales, existing notes,
   tables, title block, dimensions. Decide positions in SHEET millimetres.
3. Notes: `catia_drawing_add_text` for a new one. To change an existing
   one use `catia_drawing_edit_text`, never a script that assigns
   `DrawingText.Text` (topic `drawing_text`).
4. Flags and frames: `catia_drawing_add_flag`,
   `catia_drawing_set_dimension_frame` (frame="basic" for basic dimensions).
5. Re-read with `catia_drawing_read` and compare; `catia_screenshot` with
   origin / zoom to look at the area you touched.
6. Do not save unless the user asked.""",
    },
    "recipe_platform_open": {
        "title": "Recipe: find something on the platform and open it in CATIA",
        "summary": "Search, disambiguate by revision, open, confirm what is in front.",
        "body": """\
1. `catia_search_database` (query="BRACKET*"): title search with `*`
   wildcards; `attribute` searches another attribute, `type` narrows the
   kind. Results list the matching objects with their ids.
2. Pick exactly one result. Several revisions or same-titled objects are
   normal: do not guess, show the candidates to the user if unsure.
3. `catia_open_from_database` with the id of that result (physical_id or
   plm_external_id), or title plus revision. It refuses to choose between
   several matches.
4. Opening can take a while and may raise a dialog (licence, missing
   links). On a timeout call `catia_get_ui_state` before anything else.
5. `catia_status`: confirm the active object and read `write_target`
   (owner and maturity decide whether you may modify it).
6. `catia_get_model_state` to see what you opened.""",
    },
}

_TOOL_NAME = re.compile(r"`(catia_[a-z0-9_]+)`")


def referenced_tools() -> set[str]:
    """Every tool name the guide mentions (for the registry test)."""
    names: set[str] = set()
    for topic in TOPICS.values():
        names.update(_TOOL_NAME.findall(topic["body"]))
    return names


def list_topics() -> list[dict[str, str]]:
    return [
        {"topic": key, "title": entry["title"], "summary": entry["summary"]}
        for key, entry in TOPICS.items()
    ]


def search(query: str) -> list[dict[str, Any]]:
    """Topics whose title, summary or body contain every word of `query`
    (case-insensitive), with the matching lines."""
    words = [w for w in query.lower().split() if w]
    hits: list[dict[str, Any]] = []
    for key, entry in TOPICS.items():
        haystack = f"{key} {entry['title']} {entry['summary']} {entry['body']}".lower()
        if not words or not all(word in haystack for word in words):
            continue
        lines = [
            " ".join(line.split())
            for line in entry["body"].splitlines()
            if any(word in line.lower() for word in words)
        ]
        hits.append({
            "topic": key, "title": entry["title"], "summary": entry["summary"],
            "matching_lines": lines[:5],
        })
    return hits


def get_topic(topic: str) -> dict[str, str]:
    key = topic.strip().lower().replace("-", "_").replace(" ", "_")
    entry = TOPICS.get(key)
    if entry is None:
        raise ObjectNotFound(
            f"No guide topic '{topic}'. Topics: {', '.join(TOPICS)}."
        )
    return {"topic": key, **entry}


class GuideTools:
    """catia_guide. Pure data: never touches CATIA."""

    uses_com = False
    CORE = (GUIDE,)
    NO_AUTO_CONNECT = (GUIDE,)
    GUARD_EXEMPT = (GUIDE,)

    def __init__(self, connection: Any = None) -> None:
        self.conn = connection

    def get_tool_definitions(self) -> list[dict[str, Any]]:
        return [
            {
                "name": GUIDE,
                "description": (
                    "Curated best practices for driving CATIA through this server, "
                    "mostly 3DEXPERIENCE gotchas learned on live sessions. Call with no "
                    "arguments to list the topics, with 'topic' to read one, or with "
                    "'search' to find topics by words. Read 'workflow' once per session, "
                    "'out_parameters' before scripting anything that returns values "
                    "through ByRef parameters, and 'drawing_text' before touching drawing "
                    "text (assigning DrawingText.Text wipes its formatting; substring "
                    "positions are 1-based). Topics: " + ", ".join(TOPICS) + ". "
                    "Read-only and needs no CATIA."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "topic": {
                            "type": "string",
                            "enum": list(TOPICS),
                            "description": "Topic to read. Omit to list the topics.",
                        },
                        "search": {
                            "type": "string",
                            "minLength": 1,
                            "description": (
                                "Words to look for (all must occur, case-insensitive). "
                                "Ignored when 'topic' is given."
                            ),
                        },
                    },
                    "additionalProperties": False,
                },
                "annotations": {
                    "title": "CATIA best-practices guide",
                    "readOnlyHint": True,
                    "destructiveHint": False,
                    "idempotentHint": True,
                    "openWorldHint": False,
                },
            }
        ]

    def execute(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if tool_name != GUIDE:
            raise ValueError(f"Unknown guide tool: {tool_name}")
        topic = arguments.get("topic")
        query = arguments.get("search")
        if topic:
            entry = get_topic(str(topic))
            return operation_result(
                tool=GUIDE, ok=True, code="OK", message=entry["title"],
                data={**entry, "topics": list(TOPICS)}, modified=False,
            )
        if query:
            hits = search(str(query))
            return operation_result(
                tool=GUIDE, ok=True, code="OK",
                message=f"{len(hits)} topic(s) mention '{query}'.",
                data={"query": query, "matches": hits, "topics": list(TOPICS)},
                modified=False,
            )
        return operation_result(
            tool=GUIDE, ok=True, code="OK",
            message=f"{len(TOPICS)} guide topics. Read one with topic=<name>.",
            data={"topics": list_topics()}, modified=False,
        )
