"""COM setup for the single CATIA worker thread.

The worker is initialised as a single-threaded apartment once, when the
executor starts it, rather than lazily inside connect(): anything that
touches COM before the first connect (diagnostics, a dialog probe) then
runs on an initialised thread, and disconnect never has to uninitialise
an apartment whose proxies tool modules may still hold.

An OLE message filter is registered on that thread. Without one, a call
made while CATIA is inside a command, loading a document or running its
own modal loop fails at once with RPC_E_CALL_REJECTED /
RPC_E_SERVERCALL_RETRYLATER. The filter makes COM retry such calls for up
to REJECTED_RETRY_MS before giving up. Standard OLE practice for
automation clients; not yet field-validated against CATIA.

ComWorker owns the work queue of that thread. Every submitted call is
either QUEUED or EXECUTING: a queued call can be cancelled and then never
runs; an executing call cannot be stopped (COM has no cancellation), only
observed.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from typing import Any, ClassVar

logger = logging.getLogger("catia_mcp")

REJECTED_RETRY_MS = 30_000
_RETRY_DELAY_MS = 250

# HRESULTs of a call CATIA refused because it is busy.
RPC_E_CALL_REJECTED = -2147418111  # 0x80010001
RPC_E_SERVERCALL_RETRYLATER = -2147417846  # 0x8001010A
BUSY_HRESULTS = {RPC_E_CALL_REJECTED, RPC_E_SERVERCALL_RETRYLATER}

_SERVERCALL_ISHANDLED = 0
_SERVERCALL_REJECTED = 1
_SERVERCALL_RETRYLATER = 2
_PENDINGMSG_WAITDEFPROCESS = 2


class MessageFilter:
    """IMessageFilter: retry calls CATIA rejects while it is busy."""

    _public_methods_: ClassVar[list[str]] = [
        "HandleInComingCall",
        "RetryRejectedCall",
        "MessagePending",
    ]

    def HandleInComingCall(self, call_type, task_caller, tick_count, interface_info):
        return _SERVERCALL_ISHANDLED

    def RetryRejectedCall(self, task_callee, tick_count, reject_type):
        if reject_type in (_SERVERCALL_REJECTED, _SERVERCALL_RETRYLATER) and (
            tick_count < REJECTED_RETRY_MS
        ):
            return _RETRY_DELAY_MS
        return -1  # give up: the call fails with the rejection HRESULT

    def MessagePending(self, task_callee, tick_count, pending_type):
        return _PENDINGMSG_WAITDEFPROCESS


def init_worker() -> None:
    """ThreadPoolExecutor initializer for the CATIA worker."""
    try:
        import pythoncom
    except ImportError:
        return  # not Windows: the offline tests use fakes
    pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
    try:
        from win32com.server.util import wrap

        filter_ = MessageFilter()
        filter_._com_interfaces_ = [pythoncom.IID_IMessageFilter]
        pythoncom.CoRegisterMessageFilter(wrap(filter_, pythoncom.IID_IMessageFilter))
    except Exception:
        logger.warning("Could not register the COM message filter", exc_info=True)


def hresult(error: BaseException) -> int | None:
    value = getattr(error, "hresult", None)
    if value is None and getattr(error, "args", None):
        first = error.args[0]
        value = first if isinstance(first, int) else None
    return value


QUEUED = "queued"
EXECUTING = "executing"
DONE = "done"
CANCELLED = "cancelled"


class QueuedCall:
    """One unit of work for the CATIA worker.

    `started` resolves True when the worker picks the call up and False when
    it was cancelled first. `done` then carries the function's result (or
    exception). The state changes under a lock, so cancel() and the worker
    can never both win: a call cancel() returned True for is never run.
    """

    __slots__ = (
        "_lock", "done", "enqueued_at", "finished_at", "fn", "label", "started",
        "started_at", "state",
    )

    def __init__(self, fn: Callable[[], Any], label: str = "") -> None:
        self.fn = fn
        self.label = label
        self.state = QUEUED
        self.enqueued_at = time.monotonic()
        self.started_at: float | None = None
        self.finished_at: float | None = None
        self.started: Future = Future()
        self.done: Future = Future()
        self._lock = threading.Lock()

    def cancel(self) -> bool:
        """Cancel a call that has not started. True: it will never run.
        False: it is executing or finished already."""
        with self._lock:
            if self.state != QUEUED:
                return False
            self.state = CANCELLED
            self.finished_at = time.monotonic()
        self.started.set_result(False)
        self.done.cancel()
        return True

    def _begin(self) -> bool:
        with self._lock:
            if self.state != QUEUED:
                return False
            self.state = EXECUTING
            self.started_at = time.monotonic()
        self.started.set_result(True)
        return True

    @property
    def queued_seconds(self) -> float:
        end = self.started_at if self.started_at is not None else (
            self.finished_at if self.finished_at is not None else time.monotonic()
        )
        return max(0.0, end - self.enqueued_at)


class CallAborted(RuntimeError):
    """A call raised SystemExit, KeyboardInterrupt or another non-Exception
    BaseException on the worker. The original is `__cause__`."""


def _for_waiter(error: BaseException) -> Exception:
    """The exception a waiter may see. asyncio re-raises SystemExit and
    KeyboardInterrupt out of the event loop, which would end the whole
    server because one call (a script calling sys.exit()) raised it: those
    never cross to the waiter as they are."""
    if isinstance(error, Exception):
        return error
    wrapped = CallAborted(f"{type(error).__name__} raised inside a CATIA call: {error}")
    wrapped.__cause__ = error
    return wrapped


class ComWorker:
    """A single daemon thread (the CATIA STA) fed by an explicit FIFO queue.

    The thread starts on the first submit and runs `initializer` once
    (init_worker: CoInitializeEx + message filter). It is a daemon so a
    worker blocked inside CATIA never keeps the interpreter alive.
    """

    def __init__(
        self,
        initializer: Callable[[], None] | None = None,
        name: str = "catia-sta",
    ) -> None:
        self._initializer = initializer
        self._name = name
        self._queue: queue.SimpleQueue[QueuedCall | None] = queue.SimpleQueue()
        self._pending: list[QueuedCall] = []
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._closed = False
        self.current: QueuedCall | None = None

    @property
    def started(self) -> bool:
        return self._thread is not None

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def depth(self) -> int:
        """Calls waiting behind the executing one."""
        with self._lock:
            return sum(1 for call in self._pending if call.state == QUEUED)

    def submit(self, fn: Callable[[], Any], label: str = "") -> QueuedCall:
        call = QueuedCall(fn, label)
        with self._lock:
            if self._closed:
                raise RuntimeError("The CATIA worker is shut down")
            self._pending.append(call)
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name=f"{self._name}_0", daemon=True
                )
                self._thread.start()
        self._queue.put(call)
        return call

    def cancel_pending(self) -> int:
        """Cancel every call that has not started; returns how many."""
        with self._lock:
            waiting = list(self._pending)
        return sum(1 for call in waiting if call.cancel())

    def shutdown(
        self, wait: bool = True, timeout: float | None = 5.0, cancel_futures: bool = True
    ) -> None:
        """Stop the worker. Queued calls are always cancelled (they never
        run); `cancel_futures` exists for ThreadPoolExecutor compatibility."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            thread = self._thread
        self.cancel_pending()
        self._queue.put(None)
        if wait and thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def _run(self) -> None:
        if self._initializer is not None:
            try:
                self._initializer()
            except Exception:
                logger.warning("CATIA worker initializer failed", exc_info=True)
        while True:
            call = self._queue.get()
            if call is None:
                return
            if not call._begin():
                self._forget(call)
                continue  # cancelled while queued: never runs
            self.current = call
            try:
                result = call.fn()
            except BaseException as error:  # noqa: BLE001 -- handed to the waiter
                call.state = DONE
                call.finished_at = time.monotonic()
                self.current = None
                self._forget(call)
                call.done.set_exception(_for_waiter(error))
                continue
            call.state = DONE
            call.finished_at = time.monotonic()
            self.current = None
            self._forget(call)
            call.done.set_result(result)

    def _forget(self, call: QueuedCall) -> None:
        with self._lock:
            try:
                self._pending.remove(call)
            except ValueError:
                pass
