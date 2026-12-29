"""Session module for aiXplain v2 SDK."""

import json
import os
import sys
import logging
import mimetypes
from contextlib import contextmanager
from contextvars import ContextVar
import warnings
from dataclasses import dataclass, field, InitVar
from datetime import datetime
from typing import Any, Dict, Iterator, List, Optional, Tuple, Union, TYPE_CHECKING
from typing_extensions import TypedDict
from pathlib import Path

from dataclasses_json import dataclass_json, config

from ._expected_output import expected_output_to_wire
from .enums import AttachmentType
from .exceptions import APIError, ResourceError, ValidationError
from .file import File
from ..utils.url_safety import _env_flag
from .plain_data import WireDict, WireValue, coerce_enum, struct_fields, wire_value
from .speed_settings import RUN_WIRE_KEYS, run_params_to_wire

if TYPE_CHECKING:
    from .agent import Budget, BudgetDict
from .resource import (
    _deprecates_per_call_api_key,
    BaseResource,
    GetResourceMixin,
    DeleteResourceMixin,
    SearchResourceMixin,
    BaseGetParams,
    BaseDeleteParams,
    BaseSearchParams,
    Page,
)

logger = logging.getLogger(__name__)


# Maps snake_case execution param keys to the camelCase the backend accepts.
# Kept in this module (not on Agent) so Session create/update — which carries
# the same params as legacy agent.run — uses the same normalization.
# NOTE: ``max_iterations`` is intentionally absent — it is deprecated and folded
# into ``executionParams.budget.maxIterations`` (see ``ExecutionConfig``), never
# emitted as a standalone ``executionParams.maxIterations``.
EXECUTION_PARAMS_MAP: Dict[str, str] = {
    "output_format": "outputFormat",
    "context_overflow_strategy": "contextOverflowStrategy",
    "max_tokens": "maxTokens",
    "max_time": "maxTime",
    "expected_output": "expectedOutput",
    **RUN_WIRE_KEYS,
}


def _infer_page_counts(page_number: int, page_size: int, count: int) -> Tuple[Optional[int], Optional[int]]:
    """Infer ``(page_total, total)`` for a page whose envelope reports neither.

    Only a short page (fewer items than ``page_size``) proves it is the last
    one, so only then are the counts known. A full page, an oversized page or an
    empty page past the first one says nothing about the rest: ``(None, None)``.
    """
    if not isinstance(page_size, int) or page_size <= 0:
        return None, None
    if count < page_size and (count > 0 or page_number == 0):
        return page_number + 1, page_number * page_size + count
    return None, None


def _normalize_execution_params(params: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Translate snake_case execution param keys to camelCase for the API."""
    if not params:
        return params
    from .agent import _ENUM_FIELDS

    normalized = {EXECUTION_PARAMS_MAP.get(k, k): v for k, v in params.items()}
    for attr, enum_cls in _ENUM_FIELDS.items():
        key = EXECUTION_PARAMS_MAP[attr]
        if normalized.get(key) is not None and not isinstance(normalized[key], WireValue):
            normalized[key] = coerce_enum(normalized[key], enum_cls, label=attr).value
    return run_params_to_wire(normalized)


_HOSTED_SCHEMES = ("http://", "https://", "s3://")

#: Set to a truthy value (``1``, ``true``, ``yes``, ``on``) to reject bare-string
#: local paths in ``attachments`` now, ahead of the planned removal (BUG-948).
STRICT_ATTACHMENTS_ENV_VAR = "AIXPLAIN_STRICT_ATTACHMENTS"

#: System trees a bare-string attachment may never point into. ``/private/etc``
#: is where ``/etc`` resolves on macOS; ``/run/secrets`` and ``/var/run/secrets``
#: are the Docker and Kubernetes secret mounts.
_SENSITIVE_ROOTS = (
    "/etc",
    "/proc",
    "/sys",
    "/dev",
    "/private/etc",
    "/run/secrets",
    "/var/run/secrets",
    "/private/var/run/secrets",
)


def _is_hosted_url(value: str) -> bool:
    """True if ``value`` is an already-hosted location (not a local path).

    Used by the unified ``attachments`` parameter to decide whether a string
    entry is a URL to attach as-is or a local file path to upload. The scheme
    match is case-insensitive, so ``HTTPS://...`` is a URL too.
    """
    return value.strip().lower().startswith(_HOSTED_SCHEMES)


def _has_dot_component(parts) -> bool:
    """True if any path component is a dotfile or dot-directory name."""
    return any(part.startswith(".") and part not in (".", "..") for part in parts)


def _dot_component_below_home(path: str) -> bool:
    """True if ``path`` lies under the home directory inside a dotfile or dot-directory."""
    for home in {os.path.expanduser("~"), os.path.realpath(os.path.expanduser("~"))}:
        if path.startswith(home.rstrip(os.sep) + os.sep):
            return _has_dot_component(Path(os.path.relpath(path, home)).parts)
    return False


def _caller_stacklevel() -> int:
    """``stacklevel`` that points a warning at the first frame outside the ``aixplain`` package."""
    package_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__))) + os.sep
    frame = sys._getframe(1)
    level = 1
    while frame is not None and os.path.abspath(frame.f_code.co_filename).startswith(package_dir):
        frame = frame.f_back
        level += 1
    return level


def _is_sensitive_local_path(value: str) -> bool:
    """True if a bare-string path names a dotfile/dot-directory or a system tree.

    Dot components are checked on the path as written (after ``~`` expansion and
    normalisation), so ``~/.aws/credentials`` and ``./.env`` match while a project
    that merely lives under a dot-directory does not; a symlink whose target adds a
    dot component below the home directory is refused too, so a dot-free link
    cannot hide ``~/.aws``. System roots are checked on both the written and the
    resolved path, so a symlink cannot hide ``/etc``. The system-root denylist is
    POSIX-only; on Windows only the dotfile rule applies.
    """
    try:
        written = os.path.normpath(os.path.expanduser(value))
        if _has_dot_component(Path(written).parts):
            return True
        absolute = os.path.abspath(written)
        resolved = os.path.realpath(written)
        # A dot-free symlink can still point into a dot-directory under the
        # home directory (e.g. ``notes.txt -> ~/.aws/credentials``). Refuse when
        # resolving adds a dot component below home that the unresolved path
        # lacks, so a project that merely lives under ``~/.something`` still works.
        if _dot_component_below_home(resolved) and not _dot_component_below_home(absolute):
            return True
        candidates = {absolute, resolved}
    except (ValueError, OSError):
        # e.g. an embedded NUL byte: not a usable path, so refuse it as a
        # ResourceError rather than leak a bare ValueError to the caller.
        return True
    for candidate in candidates:
        if any(candidate == root or candidate.startswith(root + os.sep) for root in _SENSITIVE_ROOTS):
            return True
    return False


def _refuse_sensitive_path(value: str, where: str) -> None:
    """Raise if an untrusted bare-string path points at a dotfile or system path (BUG-948)."""
    if _is_sensitive_local_path(value):
        raise ResourceError(
            f"Refusing to upload '{value}'{where}: a plain-string attachment may not point at a "
            "dotfile or a system path. Pass pathlib.Path(...) or {'path': ...} if this upload "
            "is intentional."
        )


def _mime_to_attachment_type(mime_type: str) -> str:
    """Map a MIME type string to an AttachmentType value."""
    if not mime_type:
        return AttachmentType.UNKNOWN.value

    main_type = mime_type.split("/")[0] if "/" in mime_type else ""
    sub_type = mime_type.split("/")[1] if "/" in mime_type else ""

    # Code types
    code_subtypes = {
        "x-python",
        "javascript",
        "x-javascript",
        "typescript",
        "x-java-source",
        "x-c",
        "x-c++",
        "x-ruby",
        "x-go",
        "x-rust",
        "x-shellscript",
    }
    if sub_type in code_subtypes:
        return AttachmentType.CODE.value

    # Document types
    document_subtypes = {
        "pdf",
        "msword",
        "vnd.openxmlformats-officedocument.wordprocessingml.document",
        "vnd.ms-excel",
        "vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "vnd.ms-powerpoint",
        "vnd.openxmlformats-officedocument.presentationml.presentation",
    }
    if sub_type in document_subtypes:
        return AttachmentType.DOCUMENT.value

    # Main type mapping
    type_map = {
        "image": AttachmentType.IMAGE.value,
        "video": AttachmentType.VIDEO.value,
        "audio": AttachmentType.AUDIO.value,
        "text": AttachmentType.TEXT.value,
    }
    if main_type in type_map:
        return type_map[main_type]

    return AttachmentType.UNKNOWN.value


def _infer_type_and_mime(ref: str) -> tuple[Optional[str], Optional[str]]:
    """Infer ``(attachment_type, mimeType)`` from a filename or URL by extension.

    Used to auto-detect the ``type`` of a hosted URL (or a path) when the caller
    doesn't supply one — the agent worker keys off ``type`` (``image`` / ``audio``
    / ``file``), so a URL with no type would otherwise be treated as a generic
    file. Query/fragment are stripped so ``clip.wav?sig=…`` still resolves.
    Returns ``(None, None)`` when nothing can be inferred (caller leaves the
    fields unset → worker defaults to ``file``).
    """
    from .upload_utils import MimeTypeDetector

    path = ref.split("?", 1)[0].split("#", 1)[0]
    ext = Path(path).suffix.lower()
    mime = MimeTypeDetector.EXTENSION_MAPPING.get(ext) or mimetypes.guess_type(path)[0]
    if not mime:
        return None, None
    return _mime_to_attachment_type(mime), mime


def _augment_hosted_attachment(att: Dict[str, Any]) -> Dict[str, Any]:
    """Fill a hosted-URL attachment's missing ``type``/``mimeType`` by inference.

    Explicit caller-supplied values are preserved; only absent fields are filled,
    inferred from the attachment's ``name`` (preferred) or ``url`` extension.
    """
    if att.get("type") and att.get("mimeType"):
        return att
    att_type, mime = _infer_type_and_mime(att.get("name") or att.get("url") or "")
    if att_type and not att.get("type"):
        att["type"] = att_type
    if mime and not att.get("mimeType"):
        att["mimeType"] = mime
    return att


def resolve_attachments(
    context: Any,
    attachments: Optional[List[Union[str, Path, Dict[str, Any], File]]],
    files: Optional[List[Union[str, Path]]],
    *,
    error_label: str = "",
) -> List[Dict[str, Any]]:
    """Normalize the unified ``attachments`` (plus deprecated ``files``) for the API.

    Each entry becomes a ``{url, name, type, mimeType}`` dict. URL entries (``http(s)://``
    / ``s3://`` strings, matched case-insensitively, or dicts carrying a ``url``) pass
    through unchanged; local paths (``pathlib.Path`` or dicts carrying a ``path``) are
    uploaded to aiXplain storage and the resulting download link is attached. A plain
    non-URL string is still uploaded as a local path but is deprecated (it emits a
    ``FutureWarning``; ``AIXPLAIN_STRICT_ATTACHMENTS=1`` rejects it), and one naming
    a dotfile or a system path (``/etc``, ``/proc``, ``/sys``, ``/dev``, container
    secret mounts) is refused. A saved ``File`` is attached by a short-lived
    signed url fetched on demand (:meth:`File.get_signed_url`) — file-asset responses
    never carry a stable url; an unsaved ``File`` or a folder raises, rather than
    silently re-uploading or guessing. The ``FileUploader`` is created lazily, only when
    an upload is actually needed. Shared by ``Session.add_message`` and ``Agent`` runs.

    Args:
        context: An object exposing ``backend_url`` and ``api_key`` (the SDK context).
        attachments: The unified attachments list.
        files: Deprecated local-path list (merged in, with a warning).
        error_label: Optional context for upload-error messages (e.g. ``"session 's1'"``).
    """
    resolved: List[Dict[str, Any]] = []
    uploader = None  # lazily created on first upload

    def _upload(path_str: str) -> Dict[str, Any]:
        nonlocal uploader
        from .upload_utils import FileUploader, MimeTypeDetector

        if uploader is None:
            uploader = FileUploader(backend_url=context.backend_url, api_key=context.api_key)
        try:
            download_url = uploader.upload(path_str, is_temp=True, return_download_link=True)
        except Exception as e:
            where = f" for {error_label}" if error_label else ""
            raise ResourceError(f"Failed to upload file '{path_str}'{where}: {e}")
        mime_type = MimeTypeDetector.detect_mime_type(path_str)
        return {
            "url": download_url,
            "name": os.path.basename(path_str),
            "type": _mime_to_attachment_type(mime_type),
            "mimeType": mime_type or None,
        }

    for entry in attachments or []:
        if isinstance(entry, dict):
            if entry.get("url"):
                # Auto-detect a missing type/mimeType from the url/name extension
                # so a bare ``{"url": "...wav"}`` is recognized as audio (not a file).
                resolved.append(_augment_hosted_attachment(dict(entry)))
            elif entry.get("path"):
                att = _upload(str(entry["path"]))
                # Let caller-supplied keys (type/name/mimeType) override detection.
                att.update({k: v for k, v in entry.items() if k != "path" and v is not None})
                resolved.append(att)
            else:
                raise ResourceError("attachment dict must have a 'url' or a 'path' key")
        elif isinstance(entry, Path):
            # An explicit pathlib.Path is a deliberate local-file upload.
            resolved.append(_upload(str(entry)))
        elif isinstance(entry, str):
            value = entry
            if _is_hosted_url(value):
                value = value.strip()
                # A bare URL string: attach as-is, auto-detecting type/mimeType
                # (and name) from the extension.
                att: Dict[str, Any] = {"url": value, "name": os.path.basename(value.split("?", 1)[0])}
                resolved.append(_augment_hosted_attachment(att))
            else:
                # BUG-948: a bare string is often model- or user-authored text, so
                # it must not silently become an arbitrary local-file read. Refuse
                # sensitive paths outright; otherwise warn that the implicit form
                # is deprecated (or reject it under the strict opt-in).
                where = f" for {error_label}" if error_label else ""
                _refuse_sensitive_path(value, where)
                if _env_flag(STRICT_ATTACHMENTS_ENV_VAR):
                    raise ResourceError(
                        f"Plain-string attachment '{value}'{where} is not a URL. Pass local files as "
                        f"pathlib.Path(...) or {{'path': ...}} ({STRICT_ATTACHMENTS_ENV_VAR} is set)."
                    )
                warnings.warn(
                    "Passing a local file path as a plain string in `attachments` is deprecated and "
                    "will be rejected in a future release; pass pathlib.Path(...) or {'path': ...} "
                    "instead. Plain strings will be treated as URLs only.",
                    # FutureWarning, not DeprecationWarning: the warning is raised
                    # inside aixplain, where Python's default filters would hide a
                    # DeprecationWarning from the end user it is meant for.
                    FutureWarning,
                    # Point at the user's call (Agent.run / Session.add_message),
                    # whatever the SDK-internal call depth is.
                    stacklevel=_caller_stacklevel(),
                )
                resolved.append(_upload(value))
        elif isinstance(entry, File):
            where = f" for {error_label}" if error_label else ""
            if not entry.id:
                raise ResourceError(
                    f"File '{entry.name}'{where} must be saved (call .save()) before it can be attached"
                )
            if entry.is_dir:
                raise ResourceError(
                    f"Folder '{entry.name}'{where} cannot be attached directly; attach its files instead"
                )
            # File-asset responses never carry a stable url; request a
            # short-lived signed one on demand (same endpoint the platform UI
            # uses to render media inline). Bind the entry to this call's
            # context first, in case it was constructed ad hoc (e.g.
            # ``File(id=..., name=...)``) rather than via ``aix.File(...)``.
            if entry.context is None:
                entry.context = context
            try:
                url = entry.get_signed_url()
            except Exception as e:
                raise ResourceError(f"Could not get a signed url for File '{entry.name}' (id={entry.id}){where}: {e}")
            resolved.append(_augment_hosted_attachment({"url": url, "name": entry.name}))
        else:
            raise ResourceError(f"unsupported attachment entry type: {type(entry).__name__}")

    if files:
        warnings.warn(
            "`files` is deprecated; pass local paths (or URLs) through `attachments` instead.",
            DeprecationWarning,
            stacklevel=3,
        )
        for file_path in files:
            # ``files`` has only ever accepted local paths — a File (or a dict,
            # or anything else) here used to be silently stringified into a
            # bogus "path" and fail with a confusing "local file ... not
            # found". Name the actual mistake instead: point at `attachments`.
            if not isinstance(file_path, (str, Path)):
                where = f" for {error_label}" if error_label else ""
                raise ResourceError(
                    f"`files` only accepts local paths{where}; pass {type(file_path).__name__} "
                    "entries through `attachments` instead."
                )
            if isinstance(file_path, str):
                # ``files`` always meant local paths, but a str entry can still be
                # untrusted text: keep the sensitive-path refusal (BUG-948).
                _refuse_sensitive_path(file_path, f" for {error_label}" if error_label else "")
            resolved.append(_upload(str(file_path)))

    return resolved


def _parse_list_response(response: Any, item_type: str) -> list:
    """Parse a response that should be a bare JSON array.

    Args:
        response: The API response (should be a list).
        item_type: Description of items for error messages.

    Returns:
        The response as a list.

    Raises:
        ResourceError: If response is not a list.
    """
    if isinstance(response, list):
        return response
    raise ResourceError(
        f"Expected a list of {item_type} from the API, got {type(response).__name__}: {str(response)[:200]}"
    )


def _deserialize(cls, data: dict, description: str):
    """Safely deserialize a dict into a dataclass.

    Args:
        cls: The dataclass type with from_dict.
        data: The dict to deserialize.
        description: Description for error messages.

    Returns:
        The deserialized instance.

    Raises:
        ResourceError: If deserialization fails.
    """
    try:
        return cls.from_dict(data)
    except Exception as e:
        raise ResourceError(f"Failed to parse {description}: {e}. Response data: {str(data)[:200]}")


def _resolve_agent_id(agent: Any) -> Optional[str]:
    """Resolve an ``agent`` argument (Agent instance or id string) to its id.

    Accepts ``None`` (returns ``None``), a plain id string, or any object
    exposing an ``id`` attribute (an :class:`~aixplain.v2.agent.Agent`). Used by
    both ``Session(agent=…)`` and ``Session.search(agent=…)`` so callers can pass
    an agent object interchangeably with its id.
    """
    if agent is None:
        return None
    if isinstance(agent, str):
        return agent
    agent_id = getattr(agent, "id", None)
    if not agent_id:
        raise ResourceError("agent must be a saved Agent (with an id) or an agent id string")
    return agent_id


def _to_iso(value: Any) -> str:
    """Serialize a date filter value (``datetime`` or string) to an ISO string."""
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


@dataclass_json
@dataclass
class SessionMessageAttachment:
    """Attachment on a session message."""

    url: str
    name: Optional[str] = None
    type: Optional[str] = None
    # Precise MIME type (e.g. ``audio/wav``). Carried so the worker can derive
    # an audio codec instead of guessing from the filename extension. ``type``
    # stays the coarse class (image/audio/...) for backward compatibility.
    mimeType: Optional[str] = field(default=None, metadata=config(field_name="mimeType"))


@dataclass_json
@dataclass
class SessionMessage:
    """A message within a session (not a resource — all ops go through Session)."""

    id: str = ""
    session_id: str = field(default="", metadata=config(field_name="sessionId"))
    user_id: str = field(default="", metadata=config(field_name="userId"))
    agent_id: str = field(default="", metadata=config(field_name="agentId"))
    role: str = ""
    content: str = ""
    sequence: int = 0
    request_id: Optional[str] = field(default=None, metadata=config(field_name="requestId"))
    origin: Optional[str] = None
    reaction: Optional[str] = None
    attachments: Optional[List[SessionMessageAttachment]] = None
    created_at: str = field(default="", metadata=config(field_name="createdAt"))


#: True while a backend payload is being decoded. ``ExecutionConfig.budget`` is
#: typed ``Any``, so ``dataclasses_json`` hands it over as a raw wire dict rather
#: than decoding it -- the one input struct that does not get a decoded value for
#: free. Without this, the strict check in ``__setattr__`` would fire on backend
#: data and a budget field added by the backend would break every
#: ``Session.get()``. Caller input never sets it, so it stays strict.
_DECODING_WIRE_PAYLOAD: ContextVar[bool] = ContextVar("_DECODING_WIRE_PAYLOAD", default=False)


@contextmanager
def _decoding_wire_payload():
    """Mark the enclosing block as decoding a backend payload, not caller input.

    Wraps both ``from_dict`` entry points that can produce an ``ExecutionConfig``:
    its own, and ``Session``'s -- ``dataclasses_json`` decodes a nested dataclass
    inline and never calls the nested type's ``from_dict``.
    """
    token = _DECODING_WIRE_PAYLOAD.set(True)
    try:
        yield
    finally:
        _DECODING_WIRE_PAYLOAD.reset(token)


class ExecutionConfigDict(TypedDict, total=False):
    """The dict form of :class:`ExecutionConfig`, on the same field names.

    Every key is optional, so a partial update leaves the rest of the session's
    configuration alone. Declared as a ``TypedDict`` so a plain dict still gets
    autocomplete and a type error on a misspelled key, with nothing to import.
    """

    execution_params: Dict[str, Any]
    criteria: str
    evolve: str
    identifier: str
    run_response_generation: bool
    budget: Union["BudgetDict", "Budget"]


@dataclass_json
@dataclass
class ExecutionConfig:
    """Per-session execution configuration.

    Mirrors the run-time agent parameters historically passed to
    ``agent.run`` so that messages posted to a session execute the agent
    with the same configuration. The backend reads ``executionConfig``
    on session create/update and applies it when subsequent user
    messages trigger agent runs.

    Attributes:
        execution_params: Backend execution params (output format, max
            tokens, etc.). Both snake_case and camelCase keys are
            accepted; snake_case is normalized to camelCase on send.
        criteria: Free-form evaluation criteria sent to the agent.
        evolve: Evolution config as a JSON string (kept as a string to
            match the backend contract).
        identifier: End-user identity the session's runs act for. The agents
            runtime treats it as the trusted caller: it scopes per-user memory,
            is stamped as ``x-user-id`` on outbound tool and LLM calls, is
            passed to tools that accept it, and is inherited by nested runs.
            It is not echoed on the run/poll response or on session messages
            (only the async webhook delivery carries it back, as
            ``userIdentifier``). Do not use it as a run tag; correlate runs
            with the returned ``requestId`` (``AgentRunResult.request_id``).
        run_response_generation: Whether the agent should run its final
            response-generation step.
        budget: Per-session run budget (cost / duration / iterations). Accepts a
            ``Budget`` instance or a snake_case/camelCase dict. Serialized into
            ``executionParams.budget`` so messages posted to the session run the
            agent with this budget — the session-scoped equivalent of the agent's
            own ``agent.budget``.
    """

    execution_params: Optional[Dict[str, Any]] = field(default=None, metadata=config(field_name="executionParams"))
    criteria: Optional[str] = None
    evolve: Optional[str] = None
    identifier: Optional[str] = None
    run_response_generation: Optional[bool] = field(default=None, metadata=config(field_name="runResponseGeneration"))
    # Per-session run budget. Serialized manually into ``executionParams.budget``
    # by ``to_api_dict`` (never as a top-level field), so it is excluded from the
    # auto-generated dataclass_json serialization.
    budget: Optional[Any] = field(default=None, metadata=config(field_name="budget", exclude=lambda v: True))

    def __setattr__(self, name: str, value: Any) -> None:
        """Coerce a dict ``budget`` into a ``Budget``, rejecting unknown keys.

        Here rather than in ``__post_init__`` so that ``config.budget = {...}``
        behaves the same as passing it to the constructor: reading it back gives
        an object with attributes, and a misspelled key raises instead of
        silently meaning "no cap". The generated ``__init__`` assigns through
        this too, so ``ExecutionConfig(budget={...})`` is covered by the same
        check. Mirrors how ``Agent.__setattr__`` coerces ``budget``.

        Strict everywhere except inside :func:`_decoding_wire_payload`, which the
        two ``from_dict`` entry points set. ``budget`` is typed ``Any``, so
        ``dataclasses_json`` hands over the raw wire dict instead of decoding it
        the way it does for every other input struct -- and a field the backend
        adds to the budget object is not a caller's typo, so it must not break
        every ``Session.get()``.
        """
        if name == "execution_params" and isinstance(value, dict) and _DECODING_WIRE_PAYLOAD.get():
            value = dict(value)
            for key in ("outputFormat", "contextOverflowStrategy"):
                if key in value:
                    value[key] = wire_value(value[key])
            for key in RUN_WIRE_KEYS.values():
                if isinstance(value.get(key), dict):
                    value[key] = WireDict(value[key])
        if name == "budget":
            from .agent import Agent

            value = Agent._coerce_budget(value, strict=not _DECODING_WIRE_PAYLOAD.get())
        super().__setattr__(name, value)

    def to_api_dict(self) -> Dict[str, Any]:
        """Build the camelCase API payload, normalizing nested params.

        Only fields the caller set are included so the backend keeps
        existing values on partial updates. The deprecated
        ``execution_params['max_iterations']`` is folded into
        ``executionParams.budget.maxIterations`` (Budget wins on conflict) and a
        standalone ``executionParams.maxIterations`` is never emitted — mirroring
        the agent run path so sessions and direct runs behave identically.
        """
        from .agent import Agent

        out: Dict[str, Any] = {}

        normalized = _normalize_execution_params(self.execution_params) or {}
        if "expectedOutput" in normalized:
            normalized["expectedOutput"] = expected_output_to_wire(normalized["expectedOutput"])
        # Resolve the run-time budget first so the deprecated fold can defer to it.
        # A budget the caller put in ``execution_params`` is merged over the session's
        # budget field by field, the same rule as a direct run (``Agent._merge_run_budget``).
        budget: Any = self.budget
        run_budget = normalized.pop("budget", None)
        if run_budget is not None:
            base = Agent._normalize_budget(budget) if budget is not None else {}
            budget = Agent._merge_run_budget(base, run_budget, stacklevel=2)

        # Deprecated run-time ``max_iterations`` exec param: fold into the budget
        # (Budget wins on conflict) and stop emitting a standalone maxIterations.
        # ``max_iterations`` is not in EXECUTION_PARAMS_MAP, so a snake_case key
        # passes through unmapped — accept both spellings here (mirrors the run
        # path in Agent.build_run_payload). ``_fold_iter_into_budget`` is pure; we
        # own the conflict warning so it resolves to this to_api_dict() call site.
        deprecated_iterations = normalized.pop("maxIterations", None)
        if deprecated_iterations is None:
            deprecated_iterations = normalized.pop("max_iterations", None)
        if deprecated_iterations is not None:
            warnings.warn(
                "Execution param 'max_iterations' is deprecated; use budget=Budget(max_iterations=...). "
                "It will be removed in a future release.",
                DeprecationWarning,
                stacklevel=2,
            )
            budget, conflicted = Agent._fold_iter_into_budget(budget, deprecated_iterations)
            if conflicted:
                warnings.warn(Agent._BUDGET_ITER_CONFLICT_MSG, UserWarning, stacklevel=2)

        # Serialize the budget into executionParams.budget (drops None fields).
        if budget is not None:
            normalized_budget = Agent._normalize_budget(budget)
            if normalized_budget:
                normalized["budget"] = normalized_budget

        if normalized:
            out["executionParams"] = normalized
        if self.criteria is not None:
            out["criteria"] = self.criteria
        if self.evolve is not None:
            out["evolve"] = self.evolve
        if self.identifier is not None:
            out["identifier"] = self.identifier
        if self.run_response_generation is not None:
            out["runResponseGeneration"] = self.run_response_generation
        return out

    @classmethod
    def _lift_wire_budget(cls, kvs: Any) -> Any:
        """Lift a wire ``executionParams.budget`` back into the ``budget`` slot.

        ``to_api_dict`` serializes ``budget`` *into* ``executionParams.budget``,
        but nothing decoded it back out — so a session loaded from the backend
        came back with ``budget=None`` and the real cap buried inside
        ``execution_params``. Anything that then set ``budget`` (e.g. the run
        path seeding it from ``agent.budget``) would silently overwrite that
        persisted cap on the next ``to_api_dict``. Decoding is now symmetric with
        encoding, so there is exactly one representation of the cap in memory.

        An explicit top-level ``budget`` wins; the standalone nested key is
        always dropped so it cannot be emitted twice. Returns a copy; the
        caller's dict is untouched.
        """
        if not isinstance(kvs, dict):
            return kvs
        key = "executionParams" if "executionParams" in kvs else "execution_params"
        ep = kvs.get(key)
        if not isinstance(ep, dict) or ep.get("budget") is None:
            return kvs
        kvs = dict(kvs)  # shallow copy; never mutate the caller's dict
        ep = dict(ep)
        nested = ep.pop("budget")
        if kvs.get("budget") is None:
            # Left as the raw wire dict on purpose. ``budget`` is typed ``Any``,
            # so dataclasses_json walks it as a generic and chokes on a dataclass
            # instance here; ``__post_init__`` coerces it permissively instead.
            kvs["budget"] = nested
        kvs[key] = ep
        return kvs

    @classmethod
    def _fold_legacy_max_iterations(cls, kvs: Any) -> Any:
        """Fold a legacy ``executionParams.maxIterations`` into ``budget`` silently.

        Backend session payloads may still carry a legacy
        ``executionParams.maxIterations``. Deserialization must NOT warn — only
        the explicit ``ExecutionConfig(execution_params={'max_iterations': ...})``
        send path (via ``to_api_dict``) does. So we fold any legacy
        ``maxIterations`` straight into the ``budget`` slot here (Budget wins
        silently if already set) and drop the standalone key. Returns a copy;
        the caller's dict is untouched.
        """
        if isinstance(kvs, dict):
            ep = kvs.get("executionParams") or kvs.get("execution_params")
            if isinstance(ep, dict) and ep.get("maxIterations") is not None:
                from .agent import Agent

                kvs = dict(kvs)  # shallow copy; never mutate the caller's dict
                ep = dict(ep)
                legacy_iterations = ep.pop("maxIterations")
                budget = kvs.get("budget")
                normalized = Agent._normalize_budget(budget) if budget is not None else {}
                if normalized.get("maxIterations") is None:
                    normalized["maxIterations"] = legacy_iterations
                kvs["budget"] = normalized
                # Write the cleaned exec params back under whichever key was present.
                if "executionParams" in kvs:
                    kvs["executionParams"] = ep
                else:
                    kvs["execution_params"] = ep
        return kvs

    @classmethod
    def coerce(cls, value: Any) -> Optional["ExecutionConfig"]:
        """Accept an ExecutionConfig, dict, or None and return a config or None.

        An unknown key raises rather than being dropped: ``from_dict`` ignores
        what it does not recognise, so a misspelled ``critera`` used to produce a
        session configured with no criteria at all and no indication why.

        Raises:
            ValidationError: If *value* is a dict carrying an unrecognised key.
            TypeError: If *value* is neither ``None``, a config, nor a dict.
        """
        if value is None:
            return None
        if isinstance(value, cls):
            return value
        if isinstance(value, dict):
            # The strict check lives here, on the input entry point, and not in
            # ``ExecutionConfig.__post_init__`` -- which ``from_dict`` also runs,
            # where an unrecognised key is the backend adding a field rather than
            # the caller mistyping one.
            unknown = sorted(key for key in value if key not in _EXECUTION_CONFIG_KEYS)
            if unknown:
                raise ValidationError(
                    f"Unknown execution_config field(s): {', '.join(unknown)}. "
                    f"Accepted fields: {', '.join(_EXECUTION_CONFIG_FIELDS)}."
                )
            config = cls.from_dict(value)
            # ``from_dict`` took the speed settings for backend data, which is not
            # checked or converted. This is caller input: put it back as written.
            params = value.get("execution_params") or value.get("executionParams")
            if isinstance(params, dict) and config.execution_params:
                speed = {key: params[key] for key in RUN_WIRE_KEYS.values() if key in params}
                if speed:
                    config.execution_params = {**config.execution_params, **speed}
            # ``from_dict`` -> ``__post_init__`` coerces the budget permissively,
            # because it also serves deserialization. This is caller input, so
            # re-run the check strictly.
            from .agent import Agent

            if "budget" in value:
                config.budget = Agent._coerce_budget(value["budget"], strict=True)
            return config
        raise TypeError(f"execution_config must be ExecutionConfig, dict, or None; got {type(value).__name__}")


# ``@dataclass_json`` injects its own ``from_dict`` onto ExecutionConfig, which
# would clobber any ``from_dict`` defined in the class body. So we wrap the
# injected decoder here (after decoration) to silently fold a legacy
# ``executionParams.maxIterations`` into ``budget`` before decoding — keeping
# deserialization warning-free while the explicit ``to_api_dict`` send path
# still warns. Mirrors the same pattern in ``aixplain/v2/agent.py``.
_dataclass_json_execution_config_from_dict = ExecutionConfig.from_dict.__func__


def _execution_config_from_dict(cls, kvs: Any, *, infer_missing: bool = False) -> "ExecutionConfig":
    kvs = cls._fold_legacy_max_iterations(cls._lift_wire_budget(kvs))
    with _decoding_wire_payload():
        return _dataclass_json_execution_config_from_dict(cls, kvs, infer_missing=infer_missing)


ExecutionConfig.from_dict = classmethod(_execution_config_from_dict)

#: The user-facing field names, named in the error for an unknown key.
_EXECUTION_CONFIG_FIELDS = struct_fields(ExecutionConfig)

#: What ``coerce`` accepts: the field names plus the camelCase wire spellings, so
#: the same entry point takes a caller's dict and a backend payload.
_EXECUTION_CONFIG_KEYS = frozenset(_EXECUTION_CONFIG_FIELDS) | {"executionParams", "runResponseGeneration"}


@dataclass_json
@dataclass(repr=False)
class Session(
    BaseResource,
    GetResourceMixin[BaseGetParams, "Session"],
    DeleteResourceMixin[BaseDeleteParams, "Session"],
    SearchResourceMixin[BaseSearchParams, "Session"],
):
    """Session resource for managing agent conversation sessions.

    Sessions are the single entry point for conversation threads: create with
    ``aix.Session(agent=…)`` + ``save()``, find with ``aix.Session.search(agent=…)``,
    and drive with ``agent.run(query, session=…)``. Each session is bound to one
    agent (``agent_id``).
    """

    RESOURCE_PATH = "v1/sessions"

    # The session list endpoint is a plain ``GET /v1/sessions`` with query-param
    # filters — not the standard ``POST {path}/paginate``. ``search`` is fully
    # overridden below to honor that shape while still returning a ``Page``.
    PAGINATE_PATH = ""
    PAGINATE_METHOD = "get"

    # ``agent`` is an init-only convenience: ``Session(agent=agent_or_id)`` sets
    # ``agent_id``. Not a serialized field (InitVar), so it never appears on the
    # wire and deserialization (which never passes it) keeps the stored id.
    agent: InitVar[Optional[Any]] = None

    user_id: str = field(default="", metadata=config(field_name="userId"))
    agent_id: str = field(default="", metadata=config(field_name="agentId"))
    name: Optional[str] = None
    status: str = "active"
    run_status: str = field(default="", metadata=config(field_name="runStatus"))
    message_count: int = field(default=0, metadata=config(field_name="messageCount"))
    last_message_preview: Optional[str] = field(default=None, metadata=config(field_name="lastMessagePreview"))
    last_message_at: Optional[str] = field(default=None, metadata=config(field_name="lastMessageAt"))
    created_at: str = field(default="", metadata=config(field_name="createdAt"))
    updated_at: str = field(default="", metadata=config(field_name="updatedAt"))
    # A dict on the ``ExecutionConfigDict`` field names works as well as an
    # ``ExecutionConfig``; ``__setattr__`` coerces either.
    execution_config: Optional[Union[ExecutionConfig, ExecutionConfigDict]] = field(
        default=None, metadata=config(field_name="executionConfig")
    )

    def __setattr__(self, name: str, value: Any) -> None:
        """Coerce a dict ``execution_config`` into an :class:`ExecutionConfig`.

        On every assignment rather than in ``__post_init__`` alone: a dict
        assigned afterwards stayed a dict, so ``build_save_payload`` died with
        ``AttributeError: 'dict' object has no attribute 'to_api_dict'`` and an
        unknown key went unvalidated. Mirrors how :class:`Trigger` coerces
        ``configuration``.
        """
        if name == "execution_config" and value is not None and not isinstance(value, ExecutionConfig):
            value = ExecutionConfig.coerce(value)
        super().__setattr__(name, value)

    def __post_init__(self, agent: Optional[Any] = None) -> None:
        """Resolve the ``agent`` convenience arg.

        ``execution_config`` is coerced by ``__setattr__``, which the generated
        ``__init__`` routes through, so there is nothing left to do here.
        """
        if agent is not None:
            resolved = _resolve_agent_id(agent)
            if resolved:
                self.agent_id = resolved

    @classmethod
    def _fold_legacy_execution_config(cls, kvs: Any) -> Any:
        """Pre-fold a legacy ``executionConfig`` payload before decoding.

        dataclass_json decodes the nested ``executionConfig`` field with its own
        decoder, bypassing the overridden ``ExecutionConfig.from_dict``. So a
        backend session carrying a legacy ``executionConfig.executionParams
        .maxIterations`` would otherwise survive unflattened and trigger a
        spurious ``DeprecationWarning`` later on serialization. Folding it here
        (silently, via ``ExecutionConfig._fold_legacy_max_iterations``) keeps the
        load path warning-free. Returns a copy; the caller's dict is untouched.
        """
        if isinstance(kvs, dict):
            ec = kvs.get("executionConfig") or kvs.get("execution_config")
            if isinstance(ec, dict):
                folded = ExecutionConfig._fold_legacy_max_iterations(ExecutionConfig._lift_wire_budget(ec))
                if folded is not ec:  # only copy when a fold actually happened
                    kvs = dict(kvs)
                    if "executionConfig" in kvs:
                        kvs["executionConfig"] = folded
                    else:
                        kvs["execution_config"] = folded
        return kvs

    def build_save_payload(self, **kwargs: Any) -> dict:
        """Build payload with only mutable fields."""
        payload: Dict[str, Any] = {}
        if self.agent_id:
            payload["agentId"] = self.agent_id
        if self.name is not None:
            payload["name"] = self.name
        if self.status:
            payload["status"] = self.status
        if self.execution_config is not None:
            payload["executionConfig"] = self.execution_config.to_api_dict()
        return payload

    @classmethod
    @_deprecates_per_call_api_key
    def search(
        cls,
        agent: Optional[Any] = None,
        status: Optional[str] = None,
        user_id: Optional[str] = None,
        created_after: Optional[Union[str, datetime]] = None,
        created_before: Optional[Union[str, datetime]] = None,
        memory_enabled: Optional[bool] = None,
        page_number: int = 0,
        page_size: int = 20,
        **kwargs: Any,
    ) -> Page["Session"]:
        """Search sessions with optional filters, returning a paginated ``Page``.

        The single, standard way to list sessions (there is no ``agent.list_sessions()``
        and no bespoke ``Session.list()``). Mirrors the ``search`` on every other
        asset, but hits the session list endpoint (a plain ``GET /v1/sessions``
        with query-param filters) and wraps the result in a ``Page``.

        Args:
            agent: Filter by agent — an :class:`~aixplain.v2.agent.Agent` instance
                or an agent id string.
            status: Filter by session status (e.g. ``"active"``).
            user_id: Filter by owning user id.
            created_after: Lower bound on the session's creation time
                (``datetime`` or ISO string).
            created_before: Upper bound on the session's creation time.
            memory_enabled: When ``True`` return memory-on threads (sessions with
                persisted traces); when ``False`` return memory-off runs. ``None``
                (default) applies no memory filter. *(Backend filter delivery is a
                follow-up; the SDK forwards the parameter today.)*
            page_number: Zero-indexed page number (default 0).
            page_size: Page size (default 20).
            **kwargs: Accepted for forward compatibility with the standard
                search signature; ignored by the session list endpoint.

        Returns:
            Page[Session]: A page of Session instances.

        Raises:
            ResourceError: If the API response cannot be parsed or
                deserialization fails.
            APIError: If the API request fails.
        """
        context = getattr(cls, "context", None)
        if context is None:
            raise ResourceError("Context is required for resource operations")

        params: Dict[str, Any] = {}
        agent_id = _resolve_agent_id(agent)
        if agent_id is not None:
            params["agentId"] = agent_id
        if status is not None:
            params["status"] = status
        if user_id is not None:
            params["userId"] = user_id
        if created_after is not None:
            params["createdAfter"] = _to_iso(created_after)
        if created_before is not None:
            params["createdBefore"] = _to_iso(created_before)
        if memory_enabled is not None:
            params["memoryEnabled"] = memory_enabled
        params["pageNumber"] = page_number
        params["pageSize"] = page_size

        try:
            response = context.client.request("get", cls.RESOURCE_PATH, params=params)
        except APIError:
            raise
        except Exception as e:
            raise ResourceError(f"Failed to search sessions: {e}")

        # The backend returns a bare JSON array today; tolerate a paginated dict
        # too so a future backend change (envelope with total/pageTotal) still works.
        # Whatever the backend does not report is inferred only when it is
        # actually known (a short page is the last one); otherwise it is ``None``
        # rather than a made-up ``page_total=1`` that would stop a paging loop.
        if isinstance(response, dict):
            items = response.get(cls.PAGINATE_ITEMS_KEY) or response.get("items") or []
            inferred_page_total, inferred_total = _infer_page_counts(page_number, page_size, len(items))
            total = response.get(cls.PAGINATE_TOTAL_KEY, inferred_total)
            # ``pageTotal`` is the item count of this page; use ``pagesCount``
            # or ``ceil(total / page_size)`` for the page count (BUG-1459).
            # With neither a page count nor a total, fall back to what the page
            # itself proves rather than a made-up count (BUG-1461).
            pages_key = getattr(cls, "PAGINATE_PAGES_COUNT_KEY", "pagesCount")
            if isinstance(total, int) or isinstance(response.get(pages_key), int):
                page_total = cls._page_count(
                    response, total if isinstance(total, int) else len(items), items, page_size
                )
            else:
                page_total = inferred_page_total
        else:
            items = _parse_list_response(response, "sessions")
            page_total, total = _infer_page_counts(page_number, page_size, len(items))

        results: List["Session"] = []
        for item in items:
            session = _deserialize(cls, item, "session")
            session.context = context
            session._update_saved_state()
            results.append(session)

        return Page(results=results, page_number=page_number, page_total=page_total, total=total)

    def messages(
        self,
        page_number: Optional[int] = None,
        page_size: Optional[int] = None,
    ) -> List[SessionMessage]:
        """Get the messages in this session.

        With no arguments every message is fetched, exactly as before. Long-lived
        sessions can pass ``page_number``/``page_size`` to fetch one page at a
        time instead of the whole history in a single response.

        Args:
            page_number: Zero-indexed page to fetch. ``None`` (default) leaves
                paging to the server, which returns all messages.
            page_size: Messages per page. ``None`` (default) uses the server
                default.

        Returns:
            List of SessionMessage instances, ordered by ``sequence``.

        Raises:
            ValueError: If ``page_number`` is negative or ``page_size`` is
                smaller than 1.
            ResourceError: If the API response is not a list or
                deserialization fails.
            APIError: If the API request fails.
        """
        if page_number is not None and page_number < 0:
            raise ValueError(f"page_number must be >= 0, got {page_number}")
        if page_size is not None and page_size < 1:
            raise ValueError(f"page_size must be >= 1, got {page_size}")

        self._ensure_valid_state()
        path = f"{self.RESOURCE_PATH}/{self.encoded_id}/messages"

        params: Dict[str, Any] = {}
        if page_number is not None:
            params["pageNumber"] = page_number
        if page_size is not None:
            params["pageSize"] = page_size

        try:
            # No ``params`` kwarg at all when unpaginated, so the default call is
            # byte-identical to what it was before pagination existed.
            if params:
                response = self.context.client.request("get", path, params=params)
            else:
                response = self.context.client.request("get", path)
        except APIError:
            raise
        except Exception as e:
            raise ResourceError(f"Failed to list messages for session '{self.id}': {e}")

        # The backend returns a bare JSON array today; tolerate a paginated
        # envelope too, as ``search()`` does.
        envelope_items = None
        if isinstance(response, dict):
            for key in (self.PAGINATE_ITEMS_KEY, "items"):
                if isinstance(response.get(key), list):
                    envelope_items = response[key]
                    break
        items = envelope_items if envelope_items is not None else _parse_list_response(response, "messages")
        messages = [_deserialize(SessionMessage, item, "session message") for item in items]
        # The sort is stable, so messages sharing a sequence keep the backend order;
        # a message without a sequence (``null`` from the backend) sorts last.
        return sorted(
            messages,
            key=lambda message: (message.sequence is None, message.sequence if message.sequence is not None else 0),
        )

    def background_events(self, after_sequence: int = 0) -> Iterator[SessionMessage]:
        """Stream assistant messages delivered after background work completes.

        The stream replays committed background replies newer than
        ``after_sequence`` and then stays open for new replies. Save the
        ``sequence`` of each yielded message to resume without duplicates. If
        the transport fails, reconnect with the last handled sequence.

        Args:
            after_sequence: Resume after this message sequence. Use ``0`` to
                receive all retained background replies.

        Yields:
            SessionMessage: A committed assistant message with
                ``origin == "background_wake"``.

        Raises:
            ValueError: If ``after_sequence`` is negative.
            APIError: If the stream request fails.
            ResourceError: If an event cannot be decoded as a session message.
        """
        if not isinstance(after_sequence, int) or isinstance(after_sequence, bool) or after_sequence < 0:
            raise ValueError(f"after_sequence must be >= 0, got {after_sequence}")
        self._ensure_valid_state()
        path = f"{self.RESOURCE_PATH}/{self.encoded_id}/messages/background-events"

        def events() -> Iterator[SessionMessage]:
            response = self.context.client.request_stream("GET", path, params={"afterSequence": after_sequence})
            data_lines: List[str] = []
            event_type = "message"

            def decode_event() -> Optional[SessionMessage]:
                nonlocal event_type
                try:
                    payload = json.loads("\n".join(data_lines))
                    if event_type == "error":
                        raise ResourceError(f"Background event error for session '{self.id}': {payload}")
                    if not isinstance(payload, dict) or not {"id", "sequence"}.issubset(payload):
                        return None
                    return _deserialize(SessionMessage, payload, "background session message")
                except ResourceError:
                    raise
                except (TypeError, ValueError) as exc:
                    raise ResourceError(f"Invalid background event for session '{self.id}': {exc}") from exc
                finally:
                    event_type = "message"

            try:
                for raw_line in response.iter_lines(decode_unicode=False):
                    line = (
                        raw_line.decode("utf-8", errors="replace")
                        if isinstance(raw_line, bytes)
                        else str(raw_line or "")
                    )
                    if not line:
                        if data_lines:
                            message = decode_event()
                            if message is not None:
                                yield message
                            data_lines.clear()
                        event_type = "message"
                        continue
                    if line.startswith("event:"):
                        event_type = line[6:].strip()
                        continue
                    if line.startswith("data:"):
                        data_lines.append(line[5:].lstrip())
                if data_lines:
                    message = decode_event()
                    if message is not None:
                        yield message
            finally:
                response.close()

        return events()

    def add_message(
        self,
        role: str,
        content: str,
        request_id: Optional[str] = None,
        attachments: Optional[List[Union[str, Path, Dict[str, Any], File]]] = None,
        files: Optional[List[Union[str, Path]]] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> SessionMessage:
        """Add a message to this session.

        Args:
            role: Message role ("user" or "assistant").
            content: Message content. May be empty when ``attachments`` carry the
                turn's input (e.g. an audio clip that is itself the prompt).
            request_id: Optional request ID to associate with the message.
            attachments: The message's attachments. Each entry may be:

                * a hosted-URL dict ``{"url", "type"?, "name"?, "mimeType"?}`` — used as-is;
                * a local-path dict ``{"path": "/...", "type"?, ...}`` — uploaded;
                * a string URL (``http(s)://`` / ``s3://``, any case) — attached as-is;
                * a ``pathlib.Path`` — uploaded to aiXplain storage;
                * a plain-string local path — deprecated: still uploaded with a
                  ``FutureWarning``, but refused for dotfiles and system
                  paths, and rejected outright under ``AIXPLAIN_STRICT_ATTACHMENTS=1``.

            files: Deprecated. Local file paths to upload and attach — pass these
                through ``attachments`` instead.
            tools: Per-message per-tool parameter overrides in the platform
                ``[{id, parameters: [{name, value}]}]`` shape, applied to the
                run this message triggers. Normally populated automatically from
                the agent's tool objects by ``agent.run(query, session=…)``.

        Returns:
            The created SessionMessage.

        Raises:
            ResourceError: If the operation fails.
            APIError: If the API request fails.
            FileUploadError: If a file upload fails.
        """
        self._ensure_valid_state()

        all_attachments = self._resolve_attachments(attachments, files)

        payload: Dict[str, Any] = {"role": role, "content": content}
        if request_id is not None:
            payload["requestId"] = request_id
        if all_attachments:
            payload["attachments"] = all_attachments
        if tools:
            payload["tools"] = tools

        path = f"{self.RESOURCE_PATH}/{self.encoded_id}/messages"
        try:
            response = self.context.client.request("post", path, json=payload)
        except APIError:
            raise
        except Exception as e:
            raise ResourceError(f"Failed to add message to session '{self.id}': {e}")

        return _deserialize(SessionMessage, response, "session message")

    def _resolve_attachments(
        self,
        attachments: Optional[List[Union[str, Path, Dict[str, Any], File]]],
        files: Optional[List[Union[str, Path]]],
    ) -> List[Dict[str, Any]]:
        """Resolve the unified ``attachments`` (+ deprecated ``files``) for this session.

        Thin wrapper over :func:`resolve_attachments` that supplies this session's
        context and an error label.
        """
        return resolve_attachments(self.context, attachments, files, error_label=f"session '{self.id}'")

    def get_message(self, message_id: str) -> SessionMessage:
        """Get a specific message by ID.

        Args:
            message_id: The message ID.

        Returns:
            The SessionMessage.

        Raises:
            ResourceError: If deserialization fails.
            APIError: If the API request fails (e.g., message not found).
        """
        self._ensure_valid_state()
        path = f"{self.RESOURCE_PATH}/{self.encoded_id}/messages/{message_id}"
        try:
            response = self.context.client.request("get", path)
        except APIError:
            raise
        except Exception as e:
            raise ResourceError(f"Failed to get message '{message_id}' from session '{self.id}': {e}")
        return _deserialize(SessionMessage, response, "session message")

    def delete_message(self, message_id: str) -> None:
        """Delete a message from this session.

        Args:
            message_id: The message ID to delete.

        Raises:
            APIError: If the API request fails (e.g., message not found).
            ResourceError: If the session is in an invalid state.
        """
        self._ensure_valid_state()
        path = f"{self.RESOURCE_PATH}/{self.encoded_id}/messages/{message_id}"
        try:
            self.context.client.request_raw("delete", path)
        except APIError:
            raise
        except Exception as e:
            raise ResourceError(f"Failed to delete message '{message_id}' from session '{self.id}': {e}")

    def react(self, message_id: str, reaction: Optional[str]) -> SessionMessage:
        """React to a message or clear a reaction.

        Only assistant messages can be reacted to.

        Args:
            message_id: The message ID to react to.
            reaction: "LIKE", "DISLIKE", or None to clear.

        Returns:
            The updated SessionMessage.

        Raises:
            APIError: If the API request fails (e.g., reacting to a
                non-assistant message).
            ResourceError: If deserialization fails.
        """
        self._ensure_valid_state()
        path = f"{self.RESOURCE_PATH}/{self.encoded_id}/messages/{message_id}/reaction"
        payload: Dict[str, Any] = {"reaction": reaction}
        try:
            response = self.context.client.request("post", path, json=payload)
        except APIError:
            raise
        except Exception as e:
            raise ResourceError(f"Failed to react to message '{message_id}' in session '{self.id}': {e}")
        return _deserialize(SessionMessage, response, "session message")


# ``@dataclass_json`` injects its own ``from_dict`` onto Session, which would
# clobber any ``from_dict`` defined in the class body. We wrap the injected
# decoder here to silently pre-fold a legacy nested ``executionConfig`` before
# decoding — so loading a backend session never emits a spurious deprecation
# warning. Mirrors the pattern used for ``ExecutionConfig`` and ``Agent``.
_dataclass_json_session_from_dict = Session.from_dict.__func__


def _session_from_dict(cls, kvs: Any, *, infer_missing: bool = False) -> "Session":
    kvs = cls._fold_legacy_execution_config(kvs)
    with _decoding_wire_payload():
        return _dataclass_json_session_from_dict(cls, kvs, infer_missing=infer_missing)


Session.from_dict = classmethod(_session_from_dict)
