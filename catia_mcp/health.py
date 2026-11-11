"""Session-health state machine.

The server cannot cancel a COM call. When a call that may modify the model
is still executing after its timeout, nobody knows whether CATIA applied
it, so the session is latched:

- healthy: CATIA state is known; mutations are allowed.
- blocked: a CATIA dialog is (or was last seen) in the way of a call.
- unknown: a mutation's completion or effect could not be observed.
- disconnected: no CATIA attached (calls attach by themselves).

While blocked or unknown, mutating tools are rejected before anything is
queued (MODAL_DIALOG_BLOCKED / SESSION_STATE_UNKNOWN, modified=false).
Read-only tools still run. A successful read that executes after the stuck
call has really finished (the single worker guarantees the ordering)
re-establishes healthy. A read that is a step of the very catia_batch that
caused the latch does not count: the client saw nothing of that batch. A
voluntary catia_disconnect does not end the latch either (the same CATIA
process, with the same unobserved change, is still there); only a CATIA
that really went away does. Nothing here touches COM.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

from catia_mcp.errors import CATIAToolError, ModalDialogBlocked, SessionStateUnknown

HEALTHY = "healthy"
BLOCKED = "blocked"
UNKNOWN = "unknown"
DISCONNECTED = "disconnected"
STATES = (HEALTHY, BLOCKED, UNKNOWN, DISCONNECTED)

RECOVERY_ACTIONS = [
    "Call catia_get_ui_state (or look at the CATIA window) to see open dialogs",
    "Close any CATIA dialog (catia_dismiss_dialog or by hand)",
    "Call catia_status, then inspect the model (catia_get_model_state) before repeating a write",
]


class SessionHealth:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self.state = DISCONNECTED
        self.reason = "CATIA not attached yet"
        self.since = clock()
        self.tool: str | None = None
        self.operation_id: str | None = None
        self.dialogs: list[str] = []
        # True while the latch is caused by a mutation of unknown outcome.
        self.indeterminate = False
        # True while the call that caused the latch is still executing.
        self.call_running = False
        self.last_outcome: dict[str, Any] | None = None
        self.transitions = 0

    # ── transitions ──

    def _set(self, state: str, reason: str) -> None:
        if state != self.state:
            self.transitions += 1
            self.since = self._clock()
        self.state = state
        self.reason = reason

    def call_timed_out(
        self, tool: str, operation_id: str, mutating: bool, dialogs: list[str] | None = None
    ) -> str:
        """An EXECUTING call outlived its timeout. Returns the new state."""
        dialogs = list(dialogs or [])
        with self._lock:
            if not mutating and not dialogs:
                return self.state  # a slow read: the busy guard covers it
            self.tool = tool
            self.operation_id = operation_id
            self.dialogs = dialogs
            self.indeterminate = self.indeterminate or mutating
            self.call_running = True
            self.last_outcome = None
            if dialogs:
                self._set(BLOCKED, f"{tool} timed out while CATIA showed a dialog")
            else:
                self._set(UNKNOWN, f"{tool} timed out; its effect on the model was not observed")
            return self.state

    def call_finished(self, operation_id: str, ok: bool | None, code: str | None) -> None:
        """The call that caused the latch has finally returned on the worker."""
        with self._lock:
            if self.operation_id != operation_id or self.state not in (BLOCKED, UNKNOWN):
                return
            self.call_running = False
            self.last_outcome = {
                "tool": self.tool,
                "operation_id": operation_id,
                "ok": ok,
                "code": code,
                "finished_after_s": round(self._clock() - self.since, 1),
            }
            self.dialogs = []
            if self.indeterminate:
                self._set(
                    UNKNOWN,
                    f"{self.tool} finished after its timeout ({code}); the client did not "
                    "see the result",
                )
            else:
                self._clear("the blocked call finished")

    def call_interrupted(
        self, tool: str, operation_id: str, dialogs: list[str] | None = None
    ) -> str:
        """A call that may modify the model STOPPED partway (CATIA refused
        one of its COM calls as busy): what it applied before that was not
        observed. Latches like a timed-out mutation, except that the call
        is no longer running. Returns the new state."""
        dialogs = list(dialogs or [])
        with self._lock:
            self.tool = tool
            self.operation_id = operation_id
            self.dialogs = dialogs
            self.indeterminate = True
            self.call_running = False
            self.last_outcome = None
            if dialogs:
                self._set(BLOCKED, f"{tool} was interrupted while CATIA showed a dialog")
            else:
                self._set(
                    UNKNOWN,
                    f"{tool} was interrupted partway (CATIA was busy); what it applied "
                    "was not observed",
                )
            return self.state

    def blocked_by(self, dialogs: list[str], reason: str | None = None) -> None:
        with self._lock:
            self.dialogs = list(dialogs)
            self._set(BLOCKED, reason or "CATIA is showing a dialog")

    def read_succeeded(
        self,
        tool: str,
        connected: bool,
        dialogs: list[str] | None = None,
        group_id: str | None = None,
    ) -> bool:
        """A read-only call ran to success on the worker. True when this
        restored a latched session to healthy. `group_id` is the operation
        id of the catia_batch the read is a step of (None for a direct
        call): a step of the batch that caused the latch restores nothing,
        because the client has not seen any result of that batch."""
        with self._lock:
            if self.state not in (BLOCKED, UNKNOWN):
                return False
            if group_id is not None and self.operation_id is not None and (
                self.operation_id == group_id or self.operation_id.startswith(group_id + ".")
            ):
                return False
            if not connected:
                self._clear("CATIA is not attached", state=DISCONNECTED)
                return False
            if dialogs:
                self.dialogs = list(dialogs)
                self._set(BLOCKED, "CATIA is showing a dialog")
                return False
            self._clear(f"re-established by {tool}")
            return True

    def connection_changed(self, connected: bool, lost: bool = False) -> None:
        """Follow attach/detach. `lost` says CATIA itself went away (it
        exited or stopped answering): that ends a blocked or unknown
        session, because the process whose state was in doubt is gone. A
        voluntary detach (catia_disconnect) keeps the latch: the next call
        reattaches to the same CATIA, whose state is still unobserved."""
        with self._lock:
            if not connected:
                if self.state in (BLOCKED, UNKNOWN) and not lost:
                    return
                if self.state != DISCONNECTED:
                    self._clear("CATIA is not attached", state=DISCONNECTED)
            elif self.state == DISCONNECTED:
                self._clear("attached to CATIA")

    def _clear(self, reason: str, state: str = HEALTHY) -> None:
        self.indeterminate = False
        self.call_running = False
        self.dialogs = []
        self.tool = None
        self.operation_id = None
        self._set(state, reason)

    def reset(self, reason: str = "reset") -> None:
        with self._lock:
            self._clear(reason)

    # ── queries ──

    @property
    def allows_mutation(self) -> bool:
        return self.state not in (BLOCKED, UNKNOWN)

    def rejection(self, tool: str) -> CATIAToolError | None:
        """The typed error for a mutation attempted now, or None."""
        with self._lock:
            state, reason, dialogs = self.state, self.reason, list(self.dialogs)
            running, stuck = self.call_running, self.tool
        if state == BLOCKED:
            shown = "; ".join(repr(title) for title in dialogs) or "unknown"
            return ModalDialogBlocked(
                f"{tool} was not started: the CATIA session is blocked ({reason}; "
                f"dialog(s): {shown}). Close the dialog, then call catia_status; "
                "mutations are refused until a read succeeds.",
                modified=False,
            )
        if state == UNKNOWN:
            still = f" {stuck} is still running inside CATIA." if running else ""
            return SessionStateUnknown(
                f"{tool} was not started: the CATIA session state is unknown ({reason}).{still} "
                "Call catia_status (and inspect the model) to re-establish it; mutations "
                "are refused until a read succeeds.",
                modified=False,
            )
        return None

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            data: dict[str, Any] = {
                "state": self.state,
                "reason": self.reason,
                "for_s": round(self._clock() - self.since, 1),
                "mutations_allowed": self.state not in (BLOCKED, UNKNOWN),
            }
            if self.state in (BLOCKED, UNKNOWN):
                data["tool"] = self.tool
                data["operation_id"] = self.operation_id
                data["call_running"] = self.call_running
                data["dialogs"] = list(self.dialogs)
            if self.last_outcome is not None:
                data["last_outcome"] = dict(self.last_outcome)
            return data
