# CATIA 3DEXPERIENCE (experimental)

CATIA 3DEXPERIENCE (often called V6) registers the same COM ProgID as CATIA
V5, `CATIA.Application`, so the server attaches to it the same way. The
object model behind it is different: content lives in the 3DSpace database
and is shown in editors instead of documents. This page describes what the
server supports there today. Support arrives in small steps, each validated
on a live installation; see issue #22, section 5.

## Platform detection

The platform is detected once per connection:

- **3DEXPERIENCE** when the Application exposes both `GetSessionService`
  and `ActiveEditor`, members that only exist in the 3DEXPERIENCE object
  model. The names are resolved with `IDispatch::GetIDsOfNames`; nothing is
  read or called.
- **CATIA V5** in every other case.

The window caption and document names are never used: a V5 document may be
called anything, including `3DEXPERIENCE_migration_test.CATPart`.

To force the platform, start the server with `--platform v5` or
`--platform 3dx`, or set `CATIA_MCP_PLATFORM` (`auto`, `v5`, `3dx`). Run
`catia_diagnose` to see what was detected and why: its `platform` section
lists the detected platform and both member signals.

## What works on 3DEXPERIENCE in this release

The connection layer routes the active Part, its in-work body and the
selection through the active editor:

- A **3D Shape** editor: its ActiveObject is the Part.
- A **3D Part / Physical Product** editor: the Part of the reference's
  3D Shape representation (`RepInstances` → `ReferenceInstanceOf` →
  `GetItem("Part")`).
- The selection is the editor's `Selection`.

Open the 3D Part or 3D Shape in CATIA yourself, then use the Sketcher,
Part Design, Generative Shape Design and Knowledgeware tools on it. They
reach CATIA through this routing, but have not all been validated on a live
3DEXPERIENCE installation yet; the live tables in issue #22 list what has.

If CATIA is busy or still starting when the server attaches, detection is
retried on the next call instead of guessing V5.

### Creating a part

`catia_new_part` creates a **3D Shape** in the session through
`PLMNewService.PLMCreate("3DShape")` and makes its editor active. It is the
one type this server creates: on the R428 SP6 installation it was developed
on, a 3D Part was refused for lack of a licence, with a modal dialog that
blocks CATIA until someone dismisses it. Expect the call to take tens of
seconds (38 s was observed). `name` becomes the 3D Shape's title
(`V_Name`), but only on the editor that PLMCreate returns: if CATIA does
not return it, the shape is still created and the title is left alone, so
a shape that was already open is never renamed. Setting the title has not
been run live yet.

If PLMCreate fails, the result says whether nothing was created
(`modified: false`, only for CATIA's own refusal with an unchanged editor
count) or whether that is unknown (`modified: null`): check the open
editors before retrying.

The 3D Shape is **not saved to the database**: save it from the CATIA UI.
A standalone 3D Shape cannot be inserted into a Physical Product or put on
a drawing.

### Measuring

`catia_get_inertia` and `catia_measure_distance` go through the editor's
`MeasurableService`:

| Value | 3DEXPERIENCE member | Unit returned | Observed on R428 SP6 |
|---|---|---|---|
| Volume | `GetVolume` (volume measurable) | m3, converted to mm3 | 240000 mm3 for a 100 x 60 x 40 mm block |
| Area | `GetArea` (volume measurable) | m2, converted to mm2 | a face's area was checked; the body's total was not |
| Centre of gravity | `GetCOfG` (out-parameters) | mm | yes |
| Minimum distance | `DistanceMinTo` (between measurable) | mm, with both closest points | 50 mm and 10 mm between known points and planes |

- `catia_get_inertia` reports volume, area, centre of gravity and, with a
  `density`, the mass. The inertia matrix is reported as unavailable.
- `catia_measure_distance` takes named elements: features, sketches,
  geometrical-set elements and the origin planes (`xy`, `yz`, `zx`).
  `Face.N`, `Edge.N` and `Vertex.N` are refused: on R428 a topology search
  from the last feature only sees that feature's cells, so the index would
  not name a face of the final solid.

These measurable types are numbered as in the R428 SP6 type library; on a
release that numbers them differently, the tool refuses rather than
measuring the wrong thing.

## Not yet supported

On 3DEXPERIENCE these tools are refused with `UNSUPPORTED_CAPABILITY`
(`modified: false`) before anything is sent to CATIA. They come in later
pull requests, each with its own live validation:

- Document tools other than `catia_new_part` (`catia_new_product`,
  `catia_open_document`, `catia_save_document`, `catia_close_document`,
  `catia_list_documents`, ...): 3DEXPERIENCE opens and saves through PLM
  session services, not `Application.Documents`.
- `catia_get_bounding_box`.
- Assembly and kinematics tools.
- Drafting and export tools.
- `catia_circ_pattern`, which builds its axis in a temporary V5 document.

The 3DEXPERIENCE-specific fixes for holes, patterns and topology names from
#11 are not part of this release either.
