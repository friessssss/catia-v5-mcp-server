"""Typed tool failures that keep a stable machine-readable code.

Tools raise these when they can classify a failure better than the generic
COM_ERROR the server assigns to arbitrary exceptions. `modified` states
whether the model may have changed before the failure: False when the
failure was detected before any CATIA mutation, None when unknown.
"""

from __future__ import annotations

from contextlib import contextmanager


class CATIAToolError(Exception):
    code = "COM_ERROR"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        modified: bool | None = False,
        data: dict | None = None,
    ):
        super().__init__(message)
        if code:
            self.code = code
        self.modified = modified
        if data is not None:
            # Copied into the failure result's `data` by the server.
            self.data = dict(data)


class InvalidArgument(CATIAToolError):
    code = "INVALID_ARGUMENT"


class UnsupportedCapability(CATIAToolError):
    code = "UNSUPPORTED_CAPABILITY"


class WrongDocumentType(CATIAToolError):
    code = "WRONG_DOCUMENT_TYPE"


class NoActiveDocument(CATIAToolError):
    code = "NO_ACTIVE_DOCUMENT"


class ObjectNotFound(CATIAToolError):
    code = "OBJECT_NOT_FOUND"


class AmbiguousTarget(CATIAToolError):
    code = "AMBIGUOUS_TARGET"


class PermissionDenied(CATIAToolError):
    code = "PERMISSION_DENIED"


class CATIANotRunning(CATIAToolError):
    code = "CATIA_NOT_RUNNING"


class CallCancelled(CATIAToolError):
    """The call was cancelled or timed out while still queued: it never ran."""

    code = "CALL_CANCELLED_NOT_STARTED"


class StaleHandle(CATIAToolError):
    code = "STALE_HANDLE"


class StaleTopologyToken(CATIAToolError):
    code = "STALE_TOPOLOGY_TOKEN"


class UpdateFailed(CATIAToolError):
    """The edit was applied but the model did not update cleanly."""

    code = "UPDATE_FAILED"

    def __init__(self, message: str, *, code: str | None = None, modified: bool | None = None):
        super().__init__(message, code=code, modified=modified)


class WrongGeometryEffect(CATIAToolError):
    """The operation ran but did not change the geometry the way it claimed."""

    code = "WRONG_GEOMETRY_EFFECT"

    def __init__(self, message: str, *, code: str | None = None, modified: bool | None = None):
        super().__init__(message, code=code, modified=modified)


class SessionStateUnknown(CATIAToolError):
    code = "SESSION_STATE_UNKNOWN"


class ModalDialogBlocked(CATIAToolError):
    code = "MODAL_DIALOG_BLOCKED"


class PlatformNotConfigured(CATIAToolError):
    code = "PLATFORM_NOT_CONFIGURED"


class PlatformAuthRequired(CATIAToolError):
    code = "PLATFORM_AUTH_REQUIRED"


class PlatformForbidden(CATIAToolError):
    code = "PLATFORM_FORBIDDEN"


class PlatformHTTPError(CATIAToolError):
    code = "PLATFORM_HTTP_ERROR"


class PlatformTimeout(CATIAToolError):
    code = "PLATFORM_TIMEOUT"

    def __init__(self, message: str, *, code: str | None = None, modified: bool | None = None):
        super().__init__(message, code=code, modified=modified)


@contextmanager
def after_mutation():
    """Wrap code that runs after CATIA was already changed: a typed failure
    raised there must not claim the model is untouched."""
    try:
        yield
    except CATIAToolError as error:
        error.modified = None
        raise


class FeatureNoEffect(CATIAToolError):
    """The feature exists in the tree but did not change the solid."""

    code = "FEATURE_NO_EFFECT"

    def __init__(self, message: str, *, code: str | None = None, modified: bool | None = None):
        super().__init__(message, code=code, modified=modified)


class ActiveDocumentChanged(CATIAToolError):
    """Server-side state (an open sketch) belongs to a part that is no
    longer the active one."""

    code = "ACTIVE_DOCUMENT_CHANGED"


class UnsavedChanges(CATIAToolError):
    """A close was refused because changes would be lost (or may be: the
    state could not be read). `data` lists what is known to be unsaved."""

    code = "UNSAVED_CHANGES"

    def __init__(self, message: str, *, data: dict | None = None):
        super().__init__(message, modified=False)
        self.data = data or {}


class WriteProtected(CATIAToolError):
    """The write guard refused the call (owner, maturity, unknown target)."""

    code = "WRITE_PROTECTED"


class TargetMismatch(CATIAToolError):
    """The object in front is not the one the caller named as target_id."""

    code = "TARGET_MISMATCH"


class PlatformReadOnly(CATIAToolError):
    """A platform write was asked for while CATIA_MCP_3DX_READONLY is on."""

    code = "PLATFORM_READONLY"


class PlatformTruncated(CATIAToolError):
    """The platform answered HTTP 200 with less data than was asked for and
    the caller required a complete answer."""

    code = "PLATFORM_TRUNCATED"
