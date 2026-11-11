# Server runtime

How a tool call travels through the server, what it guarantees and how to
tune it. Everything here is covered by offline tests with COM doubles
(`tests/test_runtime_overhaul.py`, `tests/test_server_runtime.py`,
`tests/test_runtime_service.py`, `tests/test_write_guard.py`). None of it
proves live CATIA behaviour; the live checks still to do are listed at the end.

## Request path

```
MCP request
  -> validation            precompiled JSON Schema, unknown arguments rejected, no COM
  -> non-COM module?       yes: 'catia-http' thread pool (4 workers)
                           no:  session-health gate -> busy check -> CATIA work queue
                                (queued | executing) -> the single 'catia-sta' worker
                                -> auto-connect, write guard, tool
  -> result envelope       operation_id minted at call start, timing stamped
```

## The CATIA work queue

All COM work runs on one persistent STA thread (`catia-sta_0`), initialised
once with `CoInitializeEx` and an OLE message filter (`com_thread.init_worker`).
`connect()` no longer initialises COM a second time.

The server owns the queue (`com_thread.ComWorker`). Every call is either
**queued** or **executing**, and the two are treated differently:

| Situation | Result | Did it run? |
|---|---|---|
| Still queued after `CATIA_MCP_QUEUE_TIMEOUT` (default 60 s) | `CALL_CANCELLED_NOT_STARTED`, `effects.modified=false`, `data.call_state="queued"` | No, and it never will |
| Client cancels a queued call | cancelled | No, and it never will |
| Worker inside one call longer than `CATIA_MCP_BUSY_GRACE` (default 30 s) | new calls get `CATIA_BUSY`, `modified=false`, `data.call_state="not_queued"` | No |
| CATIA refuses a read, or a call before the tool ran | `CATIA_BUSY`, `modified=false`, `data.call_state="rejected"` | No effect |
| CATIA refuses a COM call partway through a write | `CATIA_BUSY`, `modified=null`, `data.call_state="interrupted"`; the session is latched `unknown` / `blocked` | Partly, maybe |
| Executing longer than `CATIA_MCP_CALL_TIMEOUT` (default 600 s) | `CATIA_TIMEOUT`, `data.call_state="executing"` | Yes, it is still running |
| Client cancels an executing call | the worker finishes it before the next call | Yes |

The timeout clock of an executing call starts when it starts executing; time
spent waiting in the queue does not count against it. COM has no call
cancellation, so an executing call can only be observed, never stopped.
Shutdown cancels queued calls and does not wait for a worker stuck in CATIA.

`CATIA_TIMEOUT` and `CATIA_BUSY` list the titles of open CATIA dialogs when
the server finds them (window enumeration, no COM call).

## Session health

`catia_mcp/health.py` keeps one state for the session:

- `healthy`: CATIA state is known; writes are allowed.
- `blocked`: a call timed out while CATIA showed a dialog.
- `unknown`: a write timed out while executing, so nobody observed its effect.
- `disconnected`: no CATIA attached (calls attach by themselves; writes are
  not refused in this state).

Transitions:

- An executing **write** that times out sets `unknown`, or `blocked` when a
  dialog is open. A timed-out read sets `blocked` only when a dialog is open.
- While `unknown` or `blocked`, every modifying tool is refused before it is
  queued, and again when a queued call reaches the worker, with
  `SESSION_STATE_UNKNOWN` or `MODAL_DIALOG_BLOCKED`, `effects.modified=false`
  and `recovery.next_actions` (look at the UI state, close the dialog, call
  `catia_status`). Read-only tools and the view/dialog tools still run.
- When the stuck call finally returns, `blocked` becomes `unknown` if it was a
  write (its result was never delivered) and `healthy` if it was a read. Its
  outcome is kept in `health.last_outcome`.
- A write that CATIA interrupts partway (`CATIA_BUSY` with
  `call_state="interrupted"`) latches the session the same way as a timed-out
  write.
- A read-only tool that succeeds on the worker restores `healthy` (the single
  worker guarantees it ran after the stuck call returned), unless a dialog is
  still open. Health-exempt tools (screenshot, set view, export, connect) prove
  nothing and do not restore it. Neither does `catia_run_python` (its
  read-only verdict is a static guess), nor a read step of the very batch
  that timed out; the remaining steps of that batch are reported
  `CALL_CANCELLED_NOT_STARTED`.
- Losing CATIA (`CATIA_NOT_RUNNING`) sets `disconnected`, which also ends an
  `unknown` session: the process in doubt is gone. A voluntary
  `catia_disconnect` does NOT end a `blocked` / `unknown` session: the same
  CATIA is still there, so the latch survives the next attach.
- `SystemExit` / `KeyboardInterrupt` raised by a tool or a script never reach
  the event loop: a script gets `SCRIPT_ERROR`, any other tool
  `INTERNAL_ERROR` (`modified=null` for a tool that may write).

`/health` and `catia-mcp status` report this state in `status` (it used to be
the constant `"ok"`), with details under `health`, the busy call under `busy`
and the queue depth under `queued`. `/health` never touches COM.

Which tools count as writes: everything not annotated `readOnlyHint`, except
the health-exempt names, a `catia_save_document` preview, a `catia_run_python`
script the static check finds read-only, and `catia_drawing_list_dimensions`
with `refresh=false`.

## Non-COM modules

A module with `uses_com = False` (platform REST client, guides, discovery)
runs on a second pool (`catia-http`, 4 workers). Its tools skip auto-connect,
the busy check, the busy slot, the health gate and the COM write guard, and
never run on the CATIA thread. They answer while CATIA is busy, blocked or
closed. Such a module must do its own write protection.

## Results

Every result carries the envelope as `structuredContent`:

```
ok, code, operation_id, tool, message, data, effects.modified,
diagnostics, warnings, recovery{rollback_supported, automatic_retry_allowed,
next_actions[, operation_group_id]}
```

- `operation_id` is minted when the call arrives, written to the log line
  `Tool call <id>: name(args)`, and stamped on the envelope whatever the tool
  put there.
- `diagnostics` always ends with `{"kind": "timing", "queued_ms", "elapsed_ms"}`.
- Tools that return an envelope get single-line JSON text equal to
  `structuredContent`.
- Tools that still return a string keep that string as the text content,
  verbatim, and get an envelope around it (`ok=true`, `code="OK"`,
  `message=text`; a JSON object goes to `data`, a JSON array to `data.items`).
  `effects.modified` is `true` for a write tool and `false` for a read.
- Content blocks (a screenshot) are passed on unchanged with an envelope
  naming the block types. A tool that returns nothing yields `ok=true` with a
  warning instead of a crash.
- `isError` is `true` exactly when `ok` is not `true`.

Failure classification for untyped exceptions:

| Exception | Code |
|---|---|
| HRESULT says CATIA is gone (also re-probed after any untyped failure) | `CATIA_NOT_RUNNING` |
| HRESULT says the call was rejected | `CATIA_BUSY` |
| `AttributeError` from a COM wrapper (`<unknown>.Member`, `CDispatch`) | `UNSUPPORTED_CAPABILITY` |
| `AttributeError` on a plain Python object, any `TypeError` | `INTERNAL_ERROR` |
| `ValueError` | `INVALID_ARGUMENT` |
| anything else | `COM_ERROR` (`TOOL_ERROR` in a non-COM module) |

For these, `effects.modified` is `false` when the tool cannot write or failed
before it ran, and `null` (unknown) when a write tool failed part-way. Typed
errors (`catia_mcp/errors.py`) carry their own code and `modified`.

## Schemas

Validators are compiled once at start-up. Every schema is treated as
`additionalProperties: false` unless a module sets that key itself, so a
misspelled argument is refused with `INVALID_ARGUMENT` naming the valid
arguments. `target_id` and `allow_protected_write` are accepted only by
write-guarded tools. Validation failures and unknown tools never touch COM or
a worker thread.

## Per-call overhead

- Liveness is probed over COM once per call (`CATIAConnection.call_scope`);
  later `ensure_connected()` calls inside the same call are free. After an
  untyped failure the server probes once more to tell a dead CATIA apart.
- The write target (owner, maturity, id) is cached per connection generation
  and active-editor identity (window caption plus in-work object name) for
  `CATIA_MCP_GUARD_TTL` seconds (default 2; 0 disables). Another window in
  front is a different identity and is read at once. Document switches,
  scripts, saves and attribute writes invalidate it. V5 is not cached.
- The learned 3DEXPERIENCE login is cached in memory.
- `refresh_display()` redraws the viewer (`ActiveViewer.Update`) and no longer
  reframes the user's camera. `reframe()` is the explicit zoom-to-fit.
- The tool list is built once per toolset.

## Write guard

Unchanged rules (see `catia_mcp/guard.py`), with one tightening: on
3DEXPERIENCE, when the object a write would modify cannot be read, the call is
refused with `WRITE_PROTECTED` unless `allow_protected_write=true`. "Nothing
open" is not such a failure: there is nothing to protect and the tool reports
its own error. On V5 an unreadable target still lets the write through.

## Tool surface

`CATIA_MCP_TOOLSET` selects what `tools/list` returns:

| Value | Listed |
|---|---|
| `core` (default) | 39 tools: the small Fusion-style surface (`CORE_TOOLS` in `server.py` plus each module's `CORE`) |
| `standard` | 129: core plus part modelling, assembly, knowledge, export, PLM and the platform read tools |
| `full` (or `all`) | all 198 |

The core is: status, model state, selection, undo / redo, API search / doc /
inspect, `catia_run_python`, UI state and dismiss dialog, screenshot, set
view, guide, script list / save, find tools, batch, `catia_sketch_draw`, the
document lifecycle (list, info, new part / product, open, activate, save,
close), database search / open, measure between / element / bounding box,
drawing read / edit text / format text, and platform status / search / item /
BOM. `tests/test_integration_040.py` pins that list.

Whatever is listed, every tool stays callable. Two tools make the rest
reachable from clients that only call listed tools:

- `catia_find_tools` searches all tools by keyword or regular expression and
  returns names, descriptions and full input schemas grouped by module. It is
  a non-COM tool.
- `catia_batch` runs `steps=[{tool, arguments}, ...]` in order in one MCP
  call. Each step goes through validation, the health gate and the write
  guard like a direct call. The batch is one queue item: other clients cannot
  interleave. CATIA is probed once and the write target is read once per
  editor identity: when another window comes to the front between two steps,
  the next write is checked against what is really in front
  (`TARGET_MISMATCH` / `WRITE_PROTECTED`). It stops at the first failing step unless
  `stop_on_error=false`; later steps are reported `SKIPPED`. It is not atomic.
  `steps_target_id` applies a `target_id` to every guarded step;
  `final_screenshot=true` appends a screenshot. A batch whose steps are all
  non-COM runs off the CATIA thread. Codes: `OK`, `BATCH_STEP_FAILED`,
  `BATCH_PARTIAL`.

## Cross-module rules the server enforces

- **Typed error data.** A `CATIAToolError` may carry `data` (a dict). The
  server copies it into the failure envelope's `data`, and a `next_actions`
  entry into `recovery.next_actions` (the unsaved list of `UNSAVED_CHANGES`,
  the effects of `FEATURE_NO_EFFECT`, the current generation of
  `STALE_TOPOLOGY_TOKEN`). All error classes live in `catia_mcp/errors.py`.
- **Topology tokens.** Part Design invalidates a part's tokens itself. For
  the tools outside it that can reshape a solid (`_RESHAPES_SOLID`: parameter
  and relation edits, `catia_update_part`, GSD thick / close surface,
  `catia_open_sketch`, undo / redo, and script tools that are not provably
  read-only) the server bumps the generation after the call, whether it
  succeeded or not. Tokens then fail with `STALE_TOPOLOGY_TOKEN` until the
  cells are listed again.
- **Scripts.** Whether a `catia_run_python` call is guarded and counted as a
  mutation is decided from `script_reads_only(arguments)`: a saved script
  (`script_name`) is resolved first, and `update=true` is never read-only.
- **Document switch.** Tools in `DOCUMENT_SWITCH` close and drop the open
  sketch and clear `connection.last_closed_sketch`, so a sketch of the
  document being left never becomes the default profile in the next one.
- **Mock mode.** With `CATIA_MCP_MOCK=1`, `connect()` attaches to the mock
  session; every result gets `_meta["catia-mcp/mock"]` and a `MOCK_SESSION`
  diagnostic, `/health` reports `mock: true`, the Win32 dialog probe is
  skipped and the two UI tools are refused.

## Adding a module

Append one entry to `TOOL_MODULES` in `catia_mcp/server.py`:

```python
("my_tools", MyTools)                       # MyTools(connection)
("my_tools", MyTools, lambda server: ...)   # custom construction
```

A class may define `from_server(server)` instead. Optional class attributes,
unioned with the server's own sets:

| Attribute | Meaning |
|---|---|
| `uses_com = False` | runs on the `catia-http` pool (see above) |
| `USES_COM = (...)` | tools of a non-COM module that do need the CATIA worker |
| `CORE = (...)` | listed in the `core` toolset |
| `STANDARD = (...)` | additionally listed in `standard` |
| `NO_AUTO_CONNECT = (...)` | the server does not attach to CATIA first |
| `DOCUMENT_SWITCH = (...)` | changes what is in front (resets the open sketch and the target cache) |
| `GUARD_EXEMPT = (...)` | writes, but never into existing content |
| `HEALTH_EXEMPT = (...)` | allowed while the session is blocked or unknown |

Optional instance hooks: `reset_session_state()` (after a reattach) and
`write_target(name, arguments)` (the PLM entity a call really writes).

## Environment

| Variable | Default | Meaning |
|---|---|---|
| `CATIA_MCP_TOOLSET` | `core` | `core`, `standard` or `full` |
| `CATIA_MCP_CALL_TIMEOUT` | 600 | seconds an executing call may take before `CATIA_TIMEOUT` |
| `CATIA_MCP_QUEUE_TIMEOUT` | 60 | seconds a call may wait in the queue before it is cancelled |
| `CATIA_MCP_BUSY_GRACE` | 30 | seconds after which new calls get `CATIA_BUSY` instead of queuing |
| `CATIA_MCP_GUARD_TTL` | 2 | seconds the write target is cached (0 disables) |
| `CATIA_MCP_MOCK` | off | `1`: every connect attaches to the offline mock session (`catia_mcp/mock`) |

The other variables (scripts, dialogs, undo command names, platform) are in
[background-service.md](background-service.md#environment-variables).

## Tests

```sh
python -m pip install -e ".[dev]"
python -m pytest tests test_server.py -q
```

The always-on service, its proxy and its configuration are described in
[background-service.md](background-service.md).

## Not validated against live CATIA

- The OLE message filter and the 30 s retry of rejected calls.
- `ActiveViewer.Update()` as the redraw after a change on R428 and V5: whether
  the view actually repaints without `Reframe()`.
- The target-cache identity reads (`ActiveWindow.Caption`,
  `ActiveEditor.ActiveObject.Name`) and whether they change when the user
  switches windows or UI-activates another object.
- The fail-closed guard: which real conditions make the target unreadable,
  and that unsaved new content still reads as writable.
- Dialog detection feeding `blocked`, and the recovery sequence after a real
  modal dialog (timeout, close the dialog, `catia_status`).
- The re-probe after an untyped failure when CATIA is busy (it can wait for
  the message filter's retry window).
- `catia_batch` timing against real CATIA, and long batches against
  `CATIA_MCP_CALL_TIMEOUT`.
- The generation bump after `_RESHAPES_SOLID` tools reads the active part
  once more per call; its cost and its behaviour when no part is active.
- Everything else in 0.4.0: see the "Not validated live" list of the 0.4.0
  entry in the [changelog](../CHANGELOG.md).
