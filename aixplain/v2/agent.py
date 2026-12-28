"""Agent module for aiXplain v2 SDK."""

import json
import logging
import re
import time
import warnings
from collections.abc import Iterable, Mapping
from copy import copy, deepcopy
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, ClassVar, List, Optional, Any, Dict, Set, Tuple, Union, Text
from typing_extensions import Unpack, NotRequired, TypedDict, Literal
from dataclasses_json import dataclass_json, config

from pydantic import BaseModel

from ._expected_output import expected_output_to_wire
from .enums import AssetStatus, AssetStatusValue, BuiltinToolkit, ResponseStatus
from .model import Model, _model_sort_field, _validate_tool_timeout
from .file import File
from .skill import Skill
from .graph import Graph, GraphDict, InspectorNode, StaticGraphStrategy, StaticGraphStrategyDict
from .exceptions import (
    AgentRunFailedError,
    ResourceError,
    TimeoutError,
    ValidationError,
    _structured_error,
    _structured_message,
)
from .exceptions import create_operation_failed_error
from .mixins import ToolableMixin
from .plain_data import WireDict, WireValue, coerce_enum, coerce_struct, coerce_struct_list, struct_fields, wire_value
from .speed_settings import (
    RUN_WIRE_KEYS as _RUN_SPEED_KEYS,
    WIRE_KEYS as _SPEED_KEYS,
    EffortPolicy,
    EffortPolicyDict,
    SkillJudge,
    SkillJudgeDict,
    ToolOverride,
    ToolOverrideDict,
    ToolResultTrim,
    ToolResultTrimDict,
    coerce_setting,
    run_params_to_wire,
    setting_from_wire,
    setting_to_wire,
)
from ..utils.user_info_utils import build_run_metadata

from .resource import (
    _caller_stacklevel,
    _caller_timeout_seconds,
    _deprecates_per_call_api_key,
    BaseResource,
    SearchResourceMixin,
    GetResourceMixin,
    DeleteResourceMixin,
    BaseSearchParams,
    BaseGetParams,
    BaseDeleteParams,
    BaseRunParams,
    Result,
    RunnableResourceMixin,
    Page,
    with_hooks,
    _filter_value,
    _filter_values,
    _sort_direction,
)

if TYPE_CHECKING:
    from .core import Aixplain
    from .session import ExecutionConfig, Session, SessionMessage


logger = logging.getLogger(__name__)


#: The string form of :class:`OutputFormat`, accepted anywhere the enum is.
OutputFormatValue = Literal["markdown", "text", "json"]

#: The string form of :class:`ContextOverflowStrategy`, accepted anywhere the
#: enum is -- ``agent.context_overflow_strategy = "summarize"``.
ContextOverflowStrategyValue = Literal["truncate", "summarize", "none"]

#: The string form of :class:`~aixplain.v2.agent_progress.ProgressFormat`. Defined
#: here rather than imported: ``agent_progress`` imports from this module, so the
#: annotation below could not resolve the other way round.
ProgressFormatValue = Literal["status", "logs", "none"]


# Type definitions for conversation history
class ConversationMessage(TypedDict):
    """Type definition for a conversation message in agent history.

    Attributes:
        role: The role of the message sender, either 'user' or 'assistant'
        content: The text content of the message
        attachments: Optional attachments — hosted-URL strings, ``pathlib.Path``
            local files, or dicts with ``url`` or ``path`` (plus optional
            type/name/mimeType). Plain-string local paths are deprecated.
        files: Deprecated. Local file paths to upload — pass through ``attachments``.
    """

    role: Literal["user", "assistant"]
    content: str
    attachments: NotRequired[Optional[List[Union[str, Dict[str, Any]]]]]
    files: NotRequired[Optional[List[Any]]]


def validate_history(history: List[Dict[str, Any]]) -> bool:
    """Validates conversation history for agent sessions.

    This function ensures that the history is properly formatted for agent conversations,
    with each message containing the required 'role' and 'content' fields and proper types.

    Args:
        history: List of message dictionaries to validate

    Returns:
        bool: True if validation passes

    Raises:
        ValueError: If validation fails with detailed error messages

    Example:
        >>> history = [
        ...     {"role": "user", "content": "Hello"},
        ...     {"role": "assistant", "content": "Hi there!"}
        ... ]
        >>> validate_history(history)  # Returns True
    """
    if not isinstance(history, list):
        raise ValueError(
            "History must be a list of message dictionaries. "
            "Example: [{'role': 'user', 'content': 'Hello'}, {'role': 'assistant', 'content': 'Hi there!'}]"
        )

    allowed_roles = {"user", "assistant"}

    for i, item in enumerate(history):
        if not isinstance(item, dict):
            raise ValueError(
                f"History item at index {i} is not a dict: {item}. "
                "Each item must be a dictionary like: {'role': 'user', 'content': 'Hello'}"
            )

        if "role" not in item or "content" not in item:
            raise ValueError(
                f"History item at index {i} is missing 'role' or 'content': {item}. "
                "Example of a valid message: {'role': 'assistant', 'content': 'Hi there!'}"
            )

        if item["role"] not in allowed_roles:
            raise ValueError(
                f"Invalid role '{item['role']}' at index {i}. Allowed roles: {allowed_roles}. "
                "Example: {'role': 'user', 'content': 'Tell me a joke'}"
            )

        if not isinstance(item["content"], str):
            raise ValueError(
                f"'content' at index {i} must be a string. Got: {type(item['content'])}. "
                "Example: {'role': 'assistant', 'content': 'Sure! Here's one...'}"
            )

    return True


class OutputFormat(str, Enum):
    """Output format options for agent responses."""

    MARKDOWN = "markdown"
    TEXT = "text"
    JSON = "json"


class ContextOverflowStrategy(str, Enum):
    """Strategy for condensing the working context when a run exceeds the model's context window.

    Context condensation shapes only the working context sent to the model on a
    given run. It does not modify Shared Memory or the stored session history —
    the complete session history is always retained.

    Attributes:
        TRUNCATE: Default. Remove the oldest unprotected turns until the context fits.
        SUMMARIZE: Summarize older context into a shorter form the model can still
            use. Retains more of the conversation's meaning than truncation, but
            adds latency and model cost.
        NONE: Opt out of context condensation.

    Notes:
        Available in SDK 0.2.46+ (use the current 0.2.47). Set it as the agent's
        saved default (``agent.context_overflow_strategy``) or override it per run
        via ``execution_params={"context_overflow_strategy": ...}``. Precedence,
        highest first: per-run override -> saved agent setting -> Agent Engine
        default (``truncate``).
    """

    TRUNCATE = "truncate"
    SUMMARIZE = "summarize"
    NONE = "none"


class BudgetDict(TypedDict, total=False):
    """The dict form of :class:`Budget`, on the user-facing field names.

    Every key is optional; an omitted cap is not sent, leaving that dimension
    uncapped. Declared as a ``TypedDict`` so a plain dict still gets
    autocomplete and a type error on a misspelled key, with nothing to import.
    """

    max_cost: float
    max_duration_seconds: float
    max_iterations: int


class TaskDict(TypedDict):
    """The dict form of :class:`Task`, on the user-facing field names.

    ``total=True`` because :class:`Task` genuinely requires ``name``,
    ``instructions`` and ``expected_output`` -- none has a default. The other
    config dicts in the SDK are ``total=False``, which is right for them because
    every field of the struct they describe defaults. Marking these optional
    would let a dict type-check clean and then fail at runtime, which is the
    disagreement these TypedDicts exist to prevent.
    """

    name: str
    instructions: str
    expected_output: str
    dependencies: NotRequired[List[Union[str, "Task"]]]


#: Accepted alongside the field names when decoding a ``Task`` from the wire.
_TASK_WIRE_ALIASES = {"description": "instructions", "expectedOutput": "expected_output"}


RoleModelRef = Union[str, Dict[str, Any], Model]


def _decode_role_ref(value: Any) -> Any:
    """Decode a backend role-ref response (``{id, name?, parameters?}``) for the SDK.

    Used as the ``decoder`` for ``llm`` / ``supervisor`` / ``planner`` /
    ``response_generator`` so ``from_dict`` (called by ``_create`` after a
    save POST and any subsequent fetch) can re-hydrate these fields from the
    V2 DTO response — which carries ``model`` / ``supervisor`` / ``planner``
    / ``responder`` as nested objects with ``parameters: [{name, value}]``.

    Returns:
        ``None`` if the response is null or has no ``id``.
        The original string if the response is a bare id.
        Otherwise ``{id, name?, parameters?: {name: value}}`` — parameters
        are flattened from the wire ``NameValue[]`` list into a dict for
        ergonomic in-Python access. The SDK's ``_extract_role_parameters``
        round-trips this back to ``[{name, value}]`` on the next run.
    """
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if not isinstance(value, dict):
        return value
    if value.get("id") is None:
        return None
    result: Dict[str, Any] = {"id": value["id"]}
    name = value.get("name")
    if name:
        result["name"] = name
    params = value.get("parameters")
    if params:
        if isinstance(params, list):
            flattened: Dict[str, Any] = {}
            for item in params:
                if isinstance(item, dict) and "name" in item:
                    flattened[item["name"]] = item.get("value")
            if flattened:
                result["parameters"] = flattened
        elif isinstance(params, dict):
            result["parameters"] = params
    return result


def _role_field(*, save_key: str, default: Any = None) -> Any:
    """Declare a role-ref field on :class:`Agent`.

    Pairs ``exclude=lambda x: True`` (manual serialization via
    ``_apply_llm_fields_to_save_payload`` / ``_apply_llm_fields_to_run_payload``)
    with ``decoder=_decode_role_ref`` (auto-deserialize from the V2 DTO save /
    fetch response). The ``field_name`` controls the response key the decoder
    reads from — emission paths look up their own keys via the ``_ROLES``
    config below, so changing one wire name only touches one place.
    """
    return field(
        default=default,
        metadata=config(
            field_name=save_key,
            exclude=lambda x: True,
            decoder=_decode_role_ref,
        ),
    )


def _speed_field(name: str) -> Any:
    """Dataclass field for one speed setting; ``to_dict`` / ``from_dict`` handle it by hand."""
    return field(default=None, metadata=config(field_name=_SPEED_KEYS[name], exclude=lambda v: True))


@dataclass(frozen=True)
class _RoleSpec:
    """One row of role configuration shared by save / run / fetch.

    ``attr`` is the Python attribute on :class:`Agent`. ``save_key`` is the
    nested key emitted in :meth:`Agent.build_save_payload` and read by
    ``_decode_role_ref`` on a save / fetch response. ``run_key`` is the key
    under top-level ``modelParameters`` emitted in
    :meth:`Agent.build_run_payload`.
    """

    attr: str
    save_key: str
    run_key: str


_ROLES: List[_RoleSpec] = [
    _RoleSpec("llm", "model", "llm"),
    _RoleSpec("supervisor", "supervisor", "supervisor"),
    _RoleSpec("planner", "planner", "planner"),
    _RoleSpec("response_generator", "responder", "responder"),
]

# Attributes that hold a role ref, for the explicit-assignment tracking in
# ``Agent.__setattr__``.
_ROLE_ATTRS = frozenset(spec.attr for spec in _ROLES)

# Enum fields a caller sets on an agent, and the ``executionParams`` key each overrides per run.
_ENUM_FIELDS: Dict[str, type] = {"output_format": OutputFormat, "context_overflow_strategy": ContextOverflowStrategy}
_ENUM_EXEC_PARAMS: Dict[str, str] = {
    "outputFormat": "output_format",
    "contextOverflowStrategy": "context_overflow_strategy",
}


class AgentRunParams(BaseRunParams):
    """Parameters for running an agent.

    Attributes:
        session: Conversation thread to run within. A
            :class:`~aixplain.v2.session.Session` instance or a session id
            string. Omit for a one-shot, stateless run. Replaces the removed
            ``via_session`` flag and id-only ``session_id``.
        query: The query to run
        variables: Variables to replace {{variable}} placeholders in instructions and description.
            The backend performs the actual substitution.
        tasks: List of tasks for the agent
        prompt: Custom prompt override
        history: Conversation history
        execution_params: Execution parameters (maxTokens, etc.), including the
            agent's speed settings for this run (``effort_policy``,
            ``tool_result_trim``, ...; see :class:`Agent`). A ``budget`` here (a
            ``Budget`` or a dict) caps this run: each field it sets wins over the
            same field of ``agent.budget``, and the other fields come from
            ``agent.budget``. On a run with a ``session``, it is saved to the
            session, as every run override is, and applies to later messages too.
            An unknown budget field is not sent, with a warning. Passing
            ``max_iterations`` here is deprecated; set
            ``agent.budget.max_iterations`` instead. A deprecated value is folded
            into ``budget.max_iterations`` (the budget wins on conflict) and the
            standalone key is not emitted.
        criteria: Criteria for evaluation
        evolve: Evolution parameters
        identifier: End-user identity for this run. The agents runtime treats
            it as the trusted caller: it scopes per-user memory, is stamped as
            ``x-user-id`` on outbound tool and LLM calls (the SDK also sends it
            as the ``x-user-id`` header), is passed to tools that accept it,
            and is inherited by nested runs. It is not echoed on the run/poll
            response or on session messages (only the async webhook delivery
            carries it back, as ``userIdentifier``). Do not use it as a run
            tag; correlate runs with the returned ``requestId``
            (``AgentRunResult.request_id``). A client-supplied ``request_id``
            is ignored.
        inspectors: Inspector configurations
        run_response_generation: Whether to run response generation. Defaults to False.
        attachments: Multimodal attachments for the turn.
            Each entry is a hosted-URL string, a ``pathlib.Path``, a dict with
            ``url`` or ``path`` (plus optional ``type``/``name``/``mimeType``), or
            a saved :class:`~aixplain.v2.file.File`. Local files are uploaded to
            aiXplain storage automatically; a saved ``File`` is attached via a
            signed url. A plain-string local path is deprecated (it warns, and
            dotfiles / system paths are refused) — use ``Path(...)`` instead.
        files: Deprecated. Local file paths to upload — pass through ``attachments`` instead.
        progress_format: Display format - "status" (single line) or "logs" (timeline).
                        If None (default), progress tracking is disabled.
        progress_verbosity: Detail level - 1 (minimal), 2 (thoughts), 3 (full I/O)
        progress_truncate: Whether to truncate long text in progress display
        _progress_tracker: Internal. The tracker owned by the ``run()`` /
            ``sync_poll()`` call in progress, handed down to ``on_poll``.
            Never sent to the backend.
    """

    session: NotRequired[Optional[Union["Session", Text]]]
    query: NotRequired[Optional[Union[Dict, Text]]]
    variables: NotRequired[Optional[Dict[str, Any]]]
    tasks: NotRequired[Optional[List[Any]]]
    prompt: NotRequired[Optional[Text]]
    history: NotRequired[Optional[List[ConversationMessage]]]
    execution_params: NotRequired[Optional[Dict[str, Any]]]
    criteria: NotRequired[Optional[Text]]
    evolve: NotRequired[Optional[Text]]
    identifier: NotRequired[Optional[Text]]
    inspectors: NotRequired[Optional[List[Dict]]]
    run_response_generation: NotRequired[Optional[bool]]
    attachments: NotRequired[Optional[List[Union[str, Path, Dict[str, Any], File]]]]
    files: NotRequired[Optional[List[Any]]]
    progress_format: NotRequired[Optional[Union[ProgressFormatValue, "ProgressFormat"]]]
    progress_verbosity: NotRequired[Optional[int]]
    progress_truncate: NotRequired[Optional[bool]]
    _progress_tracker: NotRequired[Optional[Any]]


@dataclass_json
@dataclass
class Budget:
    """Budget caps governing an agent run (cost / duration / iterations).

    Every :class:`Agent` owns a ``budget`` (defaulting to an empty ``Budget()``),
    mutated in place via attribute access — mirroring ``model.inputs``::

        agent.budget.max_cost = 0.5
        agent.budget.max_iterations = 10

    The same object serves two roles: ``agent.save()`` persists it as the agent's
    default budget, and ``agent.run(...)`` sends its current state as the run-time
    budget (the backend merges the run-time budget field-by-field over the
    persisted default). A cap in ``execution_params={"budget": {...}}`` wins
    over the same field of ``agent.budget`` for that run (with a ``session``, it is
    saved to the session and applies to later messages too); the other fields still
    come from ``agent.budget``. The Python API is snake_case; serialization produces
    the agreed camelCase wire keys (``maxCost`` / ``maxDurationSeconds`` /
    ``maxIterations``). All fields are optional and ``None`` fields are dropped
    from ``to_dict()``.
    """

    max_cost: Optional[float] = field(
        default=None,
        metadata=config(field_name="maxCost", exclude=lambda v: v is None),
    )
    max_duration_seconds: Optional[float] = field(
        default=None,
        metadata=config(field_name="maxDurationSeconds", exclude=lambda v: v is None),
    )
    max_iterations: Optional[int] = field(
        default=None,
        metadata=config(field_name="maxIterations", exclude=lambda v: v is None),
    )


#: Named in the error raised for an unknown key in a ``budget`` dict. Read off
#: the dataclass so a field added to Budget needs no second edit here.
_BUDGET_FIELDS = struct_fields(Budget)


def _presigned_expiry(url: str) -> Optional[str]:
    """Expiry of a SigV4 (``X-Amz-Date`` + ``X-Amz-Expires``) or legacy ``Expires`` presigned URL."""
    try:
        params = parse_qs(urlparse(url).query)
        if "X-Amz-Date" in params and "X-Amz-Expires" in params:
            start = datetime.strptime(params["X-Amz-Date"][0], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            expires = start + timedelta(seconds=int(params["X-Amz-Expires"][0]))
        elif "Expires" in params:
            expires = datetime.fromtimestamp(int(params["Expires"][0]), tz=timezone.utc)
        else:
            return None
    except (ValueError, OverflowError, OSError):
        return None
    return expires.strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass_json
@dataclass
class Artifact:
    """A user-facing deliverable produced during an agent run.

    Artifacts are captured by the agent engine and come from two sources:

    - ``source="tool_output"`` — media a tool generated (image/audio/video/page).
      Carries a ``url``, usually a **presigned** URL.
    - ``source="workspace"`` — a file the agent wrote into its workspace.
      Carries inline UTF-8 text in ``content`` (binary workspace files are
      skipped by the engine; there is no uploader yet).

    Exactly one of ``url`` / ``content`` is populated.

    When the engine re-hosts a deliverable on aiXplain storage, ``url`` is an
    aiXplain signed URL, ``file_id`` is the stored file's id and ``source_url``
    is the link the tool originally returned. Call :meth:`refresh_url` to get a
    fresh signed URL once ``url_expires_at`` has passed. ``step_id`` is the
    ``step_id`` of the step (tool call) in ``result.data.steps`` that produced it.

    .. warning::
       ``url_expires_at`` is when the **presigned URL** dies, not the artifact.
       Observed in the wild: a 24h window on a generated image URL. If you
       persist artifact URLs (database, cache, sent email), re-host the bytes
       before ``url_expires_at`` or the links will rot.

    ``category`` and ``source`` are plain strings, not enums: the engine may add
    new media categories before this SDK knows about them, and an unknown value
    must pass through rather than raise.

    Both wire casings deserialize: the poll/``checkRequest`` path emits
    snake_case (``mime_type``) while the webhook body is camelCased
    (``mimeType``). If a payload somehow carries both spellings of a field, the
    one appearing last in the payload wins.
    """

    id: str = ""
    name: str = ""
    title: Optional[str] = None
    mime_type: Optional[str] = field(default=None, metadata=config(field_name="mimeType"))
    category: str = "other"
    source: str = ""
    tool_name: Optional[str] = field(default=None, metadata=config(field_name="toolName"))
    step_id: Optional[str] = field(default=None, metadata=config(field_name="stepId"))
    url: Optional[str] = None
    url_expires_at: Optional[str] = field(default=None, metadata=config(field_name="urlExpiresAt"))
    file_id: Optional[str] = field(default=None, metadata=config(field_name="fileId"))
    source_url: Optional[str] = field(default=None, metadata=config(field_name="sourceUrl"))
    content: Optional[str] = None
    sha256: Optional[str] = None
    byte_size: Optional[int] = field(default=None, metadata=config(field_name="byteSize"))
    mentioned_in_answer: bool = field(default=False, metadata=config(field_name="mentionedInAnswer"))
    created_at: str = field(default="", metadata=config(field_name="createdAt"))

    def __getstate__(self) -> Dict[str, Any]:
        """Keep the live client out of serialized artifact state."""
        state = self.__dict__.copy()
        state.pop("_context", None)
        return state

    def refresh_url(self, expires_in: Optional[int] = None, client: Optional["Aixplain"] = None) -> str:
        """Request a new signed URL for a re-hosted artifact.

        Args:
            expires_in: URL lifetime in seconds (backend default 1 hour, max 7 days).
            client: Aixplain client to use instead of the one bound by the run.

        Returns:
            The refreshed signed URL, also stored on this artifact.

        Raises:
            ValidationError: If the artifact has no file id or no client is available.
            ResourceError: If the backend returns no signed URL.
        """
        if not self.file_id:
            raise ValidationError(f"Artifact '{self.name}' has no file_id: it was not re-hosted on aiXplain")
        context = client if client is not None else getattr(self, "_context", None)
        if context is None:
            raise ValidationError("No client to refresh with: pass refresh_url(client=aix)")
        # The backend accepts a file's own id in both URL positions, including
        # nested re-hosted files; file_id need not equal the root asset id.
        # Refresh still requires file access for the requesting client's team.
        response = File._request_signed_url(context, self.file_id, self.file_id, expires_in)
        url = response.get("url") if isinstance(response, dict) else None
        if not url:
            raise ResourceError(f"Backend returned no signed url for file {self.file_id}: {response!r}")
        self.url = url
        self.url_expires_at = _presigned_expiry(url) or (
            datetime.now(timezone.utc)
            + timedelta(seconds=min(expires_in, 7 * 24 * 3600) if expires_in is not None and expires_in > 0 else 3600)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        return url

    @classmethod
    def _coerce_list(cls, value: Any) -> List["Artifact"]:
        """Decode an ``artifacts`` payload without ever raising.

        Used as the ``decoder=`` for :attr:`AgentResponseData.artifacts`.
        Non-list values yield ``[]``; individual entries that fail to decode are
        dropped rather than failing the whole response.
        """
        if not isinstance(value, list):
            return []
        artifacts: List["Artifact"] = []
        for item in value:
            if isinstance(item, cls):
                artifacts.append(item)
            elif isinstance(item, dict):
                try:
                    artifacts.append(cls.from_dict(item))
                except Exception:  # pragma: no cover - defensive; engine shape drift
                    logger.debug("Skipping undecodable artifact entry: %r", item)
        return artifacts


_FLAT_STEP_NAME_KEYS = ("tool", "toolName", "name", "action")


def _step_unit_names(steps: Any) -> Set[str]:
    """Collect the name of the unit each run step executed (``step["unit"]["name"]``)."""
    names: Set[str] = set()
    for step in steps if isinstance(steps, list) else []:
        if not isinstance(step, dict):
            continue
        unit = step.get("unit")
        if isinstance(unit, dict) and isinstance(unit.get("name"), str):
            names.add(unit["name"])
            continue
        names.update(step[key] for key in _FLAT_STEP_NAME_KEYS if isinstance(step.get(key), str))
    return names


@dataclass_json
@dataclass
class AgentError:
    """Structured error of an agent run or step, sent on the wire as ``errorDetails`` ``{code, message}``."""

    code: Optional[str] = None
    message: Optional[str] = None

    @classmethod
    def _coerce(cls, value: Any) -> Optional["AgentError"]:
        """Decode an ``errorDetails`` dict, or a legacy error string, without raising."""
        if value is None or isinstance(value, cls):
            return value
        if isinstance(value, dict):
            code, message = value.get("code"), value.get("message")
            if code is None and message is None:
                return None
            return cls(code=code, message=message)
        if isinstance(value, str) and value.strip():
            return cls(message=value.strip())
        return None


@dataclass_json
@dataclass
class AgentWarning:
    """Non-fatal issue recorded on an agent run, sent on the wire as a ``warnings`` entry ``{code, message}``."""

    code: Optional[str] = None
    message: Optional[str] = None

    @classmethod
    def _coerce_list(cls, value: Any) -> List["AgentWarning"]:
        """Decode a ``warnings`` list, skipping entries that carry neither a code nor a message."""
        if not isinstance(value, list):
            return []
        decoded: List["AgentWarning"] = []
        for item in value:
            if isinstance(item, cls):
                decoded.append(item)
            elif isinstance(item, dict) and (item.get("code") or item.get("message")):
                decoded.append(cls(code=item.get("code"), message=item.get("message")))
        return decoded


def _with_legacy_step_outputs(steps: Any) -> Any:
    """Give a failed step the ``ERROR: <message>`` output it carried before steps had an ``error`` field.

    Returns copies of the changed step dicts and leaves the raw response alone:
    callers that forward the raw steps (the engine's remote subagent traces)
    must keep the error in ``error`` only.
    """
    if not isinstance(steps, list):
        return steps
    restored = []
    for step in steps:
        if not isinstance(step, dict):
            restored.append(step)
            continue
        new_step = dict(step)
        error = step.get("error")
        if isinstance(error, dict) and step.get("output") in (None, ""):
            text = error.get("message") or error.get("code")
            if text:
                new_step["output"] = f"ERROR: {text}"
        if isinstance(step.get("steps"), list):
            new_step["steps"] = _with_legacy_step_outputs(step["steps"])
        restored.append(new_step)
    return restored


@dataclass_json
@dataclass
class AgentResponseData:
    """Data structure for agent response."""

    input: Optional[Any] = None
    output: Optional[Any] = None
    steps: Optional[List[Dict[str, Any]]] = field(default_factory=list)
    session_id: Optional[str] = None
    execution_stats: Optional[Dict[str, Any]] = field(default=None, metadata=config(field_name="executionStats"))
    # Deprecated: mixes fatal and non-fatal codes. Use ``error.code`` and ``warnings[].code`` instead.
    diagnostic_error_codes: List[str] = field(default_factory=list, metadata=config(field_name="diagnosticErrorCodes"))
    error: Optional[AgentError] = field(
        default=None, metadata=config(field_name="errorDetails", decoder=AgentError._coerce)
    )
    # Optional for the same null-decoding reason as ``artifacts``; ``__post_init__`` normalizes.
    warnings: Optional[List[AgentWarning]] = field(
        default_factory=list, metadata=config(decoder=AgentWarning._coerce_list)
    )
    critiques: Optional[str] = ""
    # Declared Optional only to keep dataclasses_json quiet: an explicit
    # ``"artifacts": null`` on a non-Optional field makes it emit a
    # "non-optional type ... detected when decoding" RuntimeWarning on every
    # decode. The attribute itself is never None — ``__post_init__`` normalizes.
    artifacts: Optional[List[Artifact]] = field(
        default_factory=list,
        metadata=config(decoder=Artifact._coerce_list),
    )
    governance: Optional[Dict[str, Any]] = None
    _governance_status: Optional[str] = field(
        default=None, repr=False, metadata=config(field_name="governanceStatus", exclude=lambda x: True)
    )
    _governance_source: Optional[str] = field(
        default=None, repr=False, metadata=config(field_name="governanceSource", exclude=lambda x: True)
    )
    _governance_reason: Optional[str] = field(
        default=None, repr=False, metadata=config(field_name="governanceReason", exclude=lambda x: True)
    )

    def __post_init__(self) -> None:
        """Normalize ``artifacts`` / ``warnings`` and assemble ``governance`` from flat wire fields."""
        # Also runs for direct construction, which never touches the field
        # decoder: ``AgentResponseData(artifacts=[{...}])`` must type its raw
        # dicts the way v1 does, and an explicit ``artifacts=None`` must land on
        # ``[]`` rather than ``None``. Re-coercing an already-decoded list is a
        # cheap no-op, since ``Artifact`` instances pass straight through.
        self.artifacts = Artifact._coerce_list(self.artifacts)
        self.error = AgentError._coerce(self.error)
        self.warnings = AgentWarning._coerce_list(self.warnings)
        self.steps = _with_legacy_step_outputs(self.steps)
        if self.governance is None:
            self.governance = {
                "status": self._governance_status,
                "source": self._governance_source,
                "reason": self._governance_reason,
            }


@dataclass_json
@dataclass
class AgentRunResult(Result):
    """Result from running an agent.

    Use ``result.data.steps`` to read steps while the run is in progress and after
    it completes. If those steps are empty or unavailable, the progress tracker
    falls back to ``result.progress["steps"]`` when supplied by the platform.
    ``result.progress`` can be ``None`` after completion.

    Steps may include nested subagent steps. Each step's ``unit``
    dictionary can carry optional, nullable ``function`` and ``function_type`` strings.
    """

    data: Optional[Union[AgentResponseData, Text]] = None  # Override type from base class
    session_id: Optional[Text] = field(default=None, metadata=config(field_name="sessionId"))
    request_id: Optional[Text] = field(default=None, metadata=config(field_name="requestId"))
    used_credits: float = field(default=0.0, metadata=config(field_name="usedCredits"))
    run_time: float = field(default=0.0, metadata=config(field_name="runTime"))
    # Deprecated: mixes fatal and non-fatal codes. Use ``error.code`` and ``warnings[].code`` instead.
    diagnostic_error_codes: List[str] = field(default_factory=list, metadata=config(field_name="diagnosticErrorCodes"))
    error: Optional[AgentError] = field(
        default=None, metadata=config(field_name="errorDetails", decoder=AgentError._coerce)
    )
    # Optional for the same null-decoding reason as ``artifacts``; ``__post_init__`` normalizes.
    warnings: Optional[List[AgentWarning]] = field(
        default_factory=list, metadata=config(decoder=AgentWarning._coerce_list)
    )
    progress: Optional[Dict[str, Any]] = field(default=None, metadata=config(exclude=lambda value: value is None))

    def __post_init__(self) -> None:
        """Promote diagnostic codes, the structured error and warnings the backend nests under ``data``.

        The poll body carries the codes at ``data.diagnosticErrorCodes`` (or only
        inside ``executionStats`` on older builds), never top-level.
        """
        if not self.diagnostic_error_codes:
            self.diagnostic_error_codes = self._codes_from_data()
        data = self.data
        if isinstance(data, AgentResponseData):
            data_error = data.error
            data_warnings = data.warnings
        elif isinstance(data, dict):
            # ``data`` is a bare dict when the result was built by hand rather than decoded.
            data_error = AgentError._coerce(data.get("errorDetails") or data.get("error_details"))
            data_warnings = AgentWarning._coerce_list(data.get("warnings"))
        else:
            data_error = None
            data_warnings = []
        self.error = AgentError._coerce(self.error) or data_error
        self.warnings = AgentWarning._coerce_list(self.warnings) or list(data_warnings or [])

    def _codes_from_data(self) -> List[str]:
        """Extract diagnostic codes from ``data`` or its execution stats."""
        data = self.data
        if isinstance(data, AgentResponseData):
            if data.diagnostic_error_codes:
                return list(data.diagnostic_error_codes)
            stats = data.execution_stats
        elif isinstance(data, dict):
            codes = data.get("diagnosticErrorCodes") or data.get("diagnostic_error_codes")
            if codes:
                return list(codes)
            stats = data.get("executionStats") or data.get("execution_stats")
        else:
            return []
        if isinstance(stats, dict):
            codes = stats.get("diagnostic_error_codes") or stats.get("diagnosticErrorCodes")
            if codes:
                return list(codes)
        return []

    # Internal reference to client context for debug() method
    _context: Optional[Any] = field(
        default=None,
        repr=False,
        compare=False,
        metadata=config(exclude=lambda x: True),
        init=False,
    )

    @property
    def artifacts(self) -> List[Artifact]:
        """Deliverables produced during the run (see :class:`Artifact`).

        Always a list — empty when the run produced nothing, when artifact
        capture is disabled, or when the backend predates artifact support.
        """
        data = self.data
        if isinstance(data, AgentResponseData):
            artifacts = data.artifacts or []
        elif isinstance(data, dict):
            # ``data`` is a bare dict when the result was built by hand rather
            # than decoded through ``from_dict``.
            artifacts = Artifact._coerce_list(data.get("artifacts"))
        else:
            return []
        # Bound here so ``artifact.refresh_url()`` reaches the client that ran the agent.
        for artifact in artifacts:
            if getattr(artifact, "_context", None) is None:
                artifact._context = self._context
        return artifacts

    @property
    def execution_id(self) -> Optional[str]:
        """Extract the execution ID from the poll URL or request_id.

        The execution ID can be used with ``Agent.poll()`` and
        ``Agent.sync_poll()`` to resume polling a previously started run
        without persisting the full URL.

        Returns:
            The execution ID if available, None otherwise.
        """
        if self.request_id:
            return self.request_id

        if self.url:
            match = re.search(r"/sdk/agents/([^/]+)/", self.url)
            if match:
                return match.group(1)

        return None

    def debug(
        self,
        prompt: Optional[str] = None,
        execution_id: Optional[str] = None,
        **kwargs: Any,
    ) -> "DebugResult":
        """Debug this agent response using the Debugger meta-agent.

        This is a convenience method for quickly analyzing agent responses
        to identify issues, errors, or areas for improvement.

        Note: This method requires the AgentRunResult to have been created
        through an Aixplain client context. If you have a standalone result,
        use the Debugger directly: aix.Debugger().debug_response(result)

        Args:
            prompt: Optional custom prompt to guide the debugging analysis.
                   Examples: "Why did it take so long?", "Focus on error handling"
            execution_id: Optional execution ID (poll ID) for the run. If not provided,
                         it will be extracted from the response's request_id or poll URL.
                         This allows the debugger to fetch additional logs and information.
            **kwargs: Additional parameters to pass to the debugger.

        Returns:
            DebugResult: The debugging analysis result.

        Raises:
            ValueError: If no client context is available for debugging.

        Example:
            agent = aix.Agent.get("my_agent_id")
            response = agent.run("Hello!")
            debug_result = response.debug()  # Uses default prompt
            debug_result = response.debug("Why did it take so long?")  # Custom prompt
            debug_result = response.debug(execution_id="abc-123")  # With explicit ID
            print(debug_result.analysis)
        """
        from .meta_agents import Debugger, DebugResult

        if self._context is None:
            raise ValueError(
                "Cannot debug this response: no client context available. "
                "Use the Debugger directly: aix.Debugger().debug_response(result)"
            )

        # Create a bound Debugger class with the context
        BoundDebugger = type("Debugger", (Debugger,), {"context": self._context})
        debugger = BoundDebugger()
        return debugger.debug_response(self, prompt=prompt, execution_id=execution_id, **kwargs)


@dataclass_json
@dataclass
class Task:
    """A task definition for agent workflows."""

    name: str
    instructions: Optional[str] = field(metadata=config(field_name="description"))
    expected_output: Optional[str] = field(metadata=config(field_name="expectedOutput"))
    dependencies: List[Union[str, "Task"]] = field(default_factory=list)

    def __post_init__(self) -> None:
        """Initialize task dependencies after dataclass creation."""
        if self.dependencies:
            self.dependencies = [
                dependency if isinstance(dependency, str) else dependency.name for dependency in self.dependencies
            ]


#: The unit of each option a ``bash`` entry in ``builtin_tools`` may set, for the error messages.
#: The agent engine reads exactly these two (``_BASH_ENTRY_OPTIONS`` in its payload adapter).
_BASH_OPTION_UNITS = {"timeout": "seconds", "max_output_bytes": "bytes"}
#: Wire spellings accepted in a bash dict besides the field names.
_BASH_WIRE_ALIASES = {"maxOutputBytes": "max_output_bytes"}


@dataclass_json
@dataclass(kw_only=True)
class BashToolkit:
    """The ``bash`` built-in toolkit with its shell options, for ``Agent.builtin_tools``.

    Use it in place of the plain ``"bash"`` name when the agent's shell commands need
    a longer time limit or more output than the worker's defaults::

        agent = aix.Agent(
            name="Build agent",
            instructions="Build the project and run its tests.",
            builtin_tools=["file", BashToolkit(timeout=900, max_output_bytes=200_000)],
        )

    Args:
        timeout: How long one shell command may run, in seconds. ``None`` keeps the
            worker default (60 seconds).
        max_output_bytes: How much output one command may return, in bytes. ``None``
            keeps the worker default.

    The SDK checks only that each value is a whole number greater than 0. The worker
    applies its own upper limits (operator settings that can change). A value above
    a limit is lowered to it, and the run result says so in ``result.warnings``.

    The wire form is ``{"toolkit": "bash", "timeout": 900, "maxOutputBytes": 200000}``.
    With no option set, the entry is sent as the plain name ``"bash"``.

    Bash needs a grant for the agent's team. aiXplain support enables it. Without the
    grant, ``save()`` refuses to add bash to an agent (``ResourceError``, status 403,
    ``err.agent_bash_team_not_granted``). An agent that already has bash still saves,
    but its runs skip bash and say so in ``result.warnings``.
    """

    # ``toolkit`` comes first so the wire object reads ``{"toolkit": "bash", ...}``.
    toolkit: Literal["bash"] = field(default="bash", repr=False)
    timeout: Optional[int] = field(default=None, metadata=config(exclude=lambda v: v is None))
    max_output_bytes: Optional[int] = field(
        default=None,
        metadata=config(field_name="maxOutputBytes", exclude=lambda v: v is None),
    )

    def __setattr__(self, name: str, value: Any) -> None:
        """Validate on construction and on every later assignment."""
        if name == "toolkit" and value != "bash":
            raise ValidationError(
                f"BashToolkit.toolkit is always 'bash', got {value!r}. "
                "Use the plain toolkit name for any other toolkit."
            )
        if name in _BASH_OPTION_UNITS and value is not None:
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValidationError(
                    f"BashToolkit {name} must be a whole number of {_BASH_OPTION_UNITS[name]} greater than 0, "
                    f"got {value!r}."
                )
        super().__setattr__(name, value)

    def to_wire(self) -> Union[str, Dict[str, Any]]:
        """Return the ``builtinTools`` entry: the plain name ``"bash"``, or an object with the options set."""
        wire = self.to_dict()
        return wire if len(wire) > 1 else "bash"

    @classmethod
    def _coerce(cls, value: Any) -> "BashToolkit":
        """Build a ``BashToolkit`` from a ``BashToolkitDict``; ``maxOutputBytes`` is accepted too.

        Not ``from_dict``: ``@dataclass_json`` owns that name, as the decoder of the wire form.

        Raises:
            ValidationError: If the dict does not name ``bash``, sets an unknown option,
                sets an option twice, or sets an invalid value.
        """
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping) or _builtin_entry_name(value) != "bash":
            raise ValidationError(f"BashToolkit needs a dict with 'toolkit': 'bash', got {value!r}.")
        # The name was matched as the engine reads it (``" Bash "`` is bash), so it is not passed on.
        options = {key: item for key, item in value.items() if key != "toolkit"}
        for alias, name in _BASH_WIRE_ALIASES.items():
            if alias in options and name in options:
                raise ValidationError(f"The bash entry sets {name!r} twice. Keep one of {name!r} and {alias!r}.")
        # Checked here rather than left to ``coerce_struct``, whose message would also list ``toolkit``.
        accepted = [name for name in struct_fields(cls) if name != "toolkit"]
        unknown = sorted(str(key) for key in options if key not in accepted and key not in _BASH_WIRE_ALIASES)
        if unknown:
            raise ValidationError(
                f"Unknown bash toolkit option(s): {', '.join(unknown)}. Accepted options: {', '.join(accepted)}."
            )
        return coerce_struct(options, cls, label="bash toolkit", aliases=_BASH_WIRE_ALIASES)


class _BashToolkitDictRequired(TypedDict):
    toolkit: Literal["bash"]


class BashToolkitDict(_BashToolkitDictRequired, total=False):
    """The dict form of :class:`BashToolkit`, for example ``{"toolkit": "bash", "timeout": 900}``.

    ``toolkit`` is required here, though :class:`BashToolkit` defaults it: in a
    ``builtin_tools`` list the dict has to say which toolkit it configures. The wire
    spelling ``maxOutputBytes`` is accepted at runtime too.
    """

    timeout: int
    max_output_bytes: int


#: One ``Agent.builtin_tools`` entry: a toolkit name, or the bash toolkit with its options.
BuiltinToolEntry = Union[str, BuiltinToolkit, BashToolkit, BashToolkitDict]


def _builtin_entry_name(entry: Any) -> Optional[str]:
    """The toolkit an entry names, stripped and lower-cased as the engine reads it; ``None`` if it names none."""
    if isinstance(entry, BashToolkit):
        return "bash"
    raw = entry.get("toolkit") if isinstance(entry, Mapping) else entry
    if isinstance(raw, Enum):
        raw = raw.value
    return raw.strip().lower() if isinstance(raw, str) else None


def _coerce_builtin_entry(entry: Any) -> Any:
    """Coerce one caller-written ``builtin_tools`` entry. Names pass unchecked; only dicts are validated.

    A dict for ``bash`` becomes a :class:`BashToolkit`. A dict for any other toolkit
    becomes its plain name, and raises if it sets options: the engine takes options for
    ``bash`` only and would ignore them with a warning.
    """
    if isinstance(entry, Enum):
        return entry.value
    if not isinstance(entry, Mapping) or isinstance(entry, WireDict):
        return entry
    name = _builtin_entry_name(entry)
    if name is None:
        raise ValidationError(
            "A dict in builtin_tools needs a 'toolkit' key whose value is the toolkit name, "
            f"for example {{'toolkit': 'bash', 'timeout': 900}}. Got {dict(entry)!r}."
        )
    if name == "bash":
        return BashToolkit._coerce(entry)
    toolkit = entry["toolkit"].value if isinstance(entry["toolkit"], Enum) else entry["toolkit"]
    options = sorted(str(key) for key in entry if key != "toolkit")
    if options:
        raise ValidationError(
            f"Built-in toolkit {toolkit!r} takes no options, but the entry sets {', '.join(options)}. "
            f"Only 'bash' takes options ({', '.join(_BASH_OPTION_UNITS)}). "
            f"Use the plain name {toolkit!r} instead."
        )
    return toolkit


def _sets_options(entry: Any) -> bool:
    """Whether an entry carries toolkit options (a ``BashToolkit`` with a value set, or a dict with more than ``toolkit``)."""
    if isinstance(entry, BashToolkit):
        return entry.to_wire() != "bash"
    return isinstance(entry, Mapping) and any(key != "toolkit" for key in entry)


def _check_bash_options_apply(entries: List[Any]) -> None:
    """Raise when a caller-made ``bash`` entry with options follows another ``bash`` entry.

    The engine applies only the first ``bash`` entry's options. So
    ``["bash", BashToolkit(timeout=900)]``, the result of appending to a fetched
    list, would run with the 60 second default and only a warning on the run.
    A fetched entry (:class:`WireDict`) is exempt: a read must not fail.
    """
    bash = [entry for entry in entries if _builtin_entry_name(entry) == "bash"]
    for entry in bash[1:]:
        if _sets_options(entry) and not isinstance(entry, WireDict):
            raise ValidationError(
                f"builtin_tools lists 'bash' {len(bash)} times, and the worker applies only the first "
                f"bash entry's options. The options of {entry!r} would be ignored. "
                f"Keep one bash entry: replace {bash[0]!r} with {entry!r}."
            )


def _normalize_builtin_tools(value: Any) -> Optional[List[Any]]:
    """Coerce caller input for ``builtin_tools`` into a list. Toolkit names are never checked.

    Strings pass through unchanged, enum members become their value, and dicts become
    :class:`BashToolkit` or a plain name (:func:`_coerce_builtin_entry`).

    Deliberately not a dataclasses-json ``decoder``: paired with this field's ``exclude``
    that marks it auto-deserialize-only (``resource.py``, ``_is_auto_deserialize_only``),
    and ``_create``'s merge loop would then overwrite the local list with the response —
    which omits ``builtinTools`` entirely today, nulling it on every save.
    """
    if value is None:
        return None
    # A bare ``"file"`` would otherwise iterate into one toolkit per letter, and a bare
    # dict into its keys.
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Iterable):
        value = [value]
    entries = [_coerce_builtin_entry(entry) for entry in value]
    _check_bash_options_apply(entries)
    return entries


def _encode_builtin_tools(value: Optional[List[Any]]) -> Optional[List[Any]]:
    """Serialize ``builtin_tools`` to the wire list, coercing entries added in place (``append``) too."""
    if value is None:
        return None
    entries = [_coerce_builtin_entry(entry) for entry in value]
    _check_bash_options_apply(entries)
    wire: List[Any] = []
    for entry in entries:
        if isinstance(entry, BashToolkit):
            wire.append(entry.to_wire())
        elif isinstance(entry, WireDict):
            wire.append(deepcopy(dict(entry)))
        else:
            wire.append(entry)
    return wire


#: The backend refuses a save that adds ``bash`` to an agent whose team has no bash
#: grant (the team feature ``agent_bash``) with HTTP 403 and this code.
_BASH_NOT_GRANTED_CODE = "err.agent_bash_team_not_granted"
#: Shown when the 403 body carries only the code and no readable text.
_BASH_NOT_GRANTED_TEXT = "Your team cannot create agents with bash. Ask aiXplain support to enable bash for your team."


def _bash_not_granted_error(error: BaseException, action: str, hint: str = "") -> Optional[ResourceError]:
    """Return a clear ``ResourceError`` for the backend's bash team-grant refusal, or ``None``.

    The code can come in ``message``, ``code`` or ``error``. The readable text comes from
    ``detail``, or from ``message`` when that is not the code. ``status_code`` and
    ``response_data`` are kept, so code that reads them sees the same values as before.
    """
    data = getattr(error, "response_data", None)
    if getattr(error, "status_code", None) != 403 or not isinstance(data, dict):
        return None
    if _BASH_NOT_GRANTED_CODE not in [data.get(key) for key in ("message", "code", "error")]:
        return None
    text = next(
        (
            value.strip()
            for value in (data.get("detail"), data.get("message"))
            if isinstance(value, str) and value.strip() and not value.startswith("err.")
        ),
        _BASH_NOT_GRANTED_TEXT,
    )
    refusal = ResourceError(f"Failed to {action}: {text}{hint} ({_BASH_NOT_GRANTED_CODE})")
    refusal.status_code = 403
    refusal.response_data = data
    return refusal


def _hydrate_builtin_entry(entry: Any, *, after_bash: bool) -> Any:
    """Decode one fetched ``builtinTools`` entry without raising.

    An object becomes a :class:`BashToolkit` only when that encodes back to exactly the
    same object, and only for the first ``bash`` entry: the engine ignores the options
    of later ones. Anything else is kept verbatim (:class:`WireDict`), so a
    fetched agent saved without edits sends its list back unchanged.
    """
    if not isinstance(entry, Mapping):
        return entry
    toolkit = None
    if not after_bash:
        try:
            toolkit = BashToolkit._coerce(entry)
        except ValidationError:
            pass
    if toolkit is not None and toolkit.to_wire() == dict(entry):
        return toolkit
    return WireDict(deepcopy(dict(entry)))


class AgentSearchParams(BaseSearchParams):
    """Search parameters for agents.

    Attributes:
        status: Agent status to filter by: ``"draft"`` or ``"onboarded"``.
            A one-element list is accepted; other values warn and are not sent.
    """

    status: NotRequired[Union[AssetStatus, AssetStatusValue, List[Union[AssetStatus, AssetStatusValue]]]]


@dataclass_json
@dataclass(repr=False)
class Agent(
    BaseResource,
    SearchResourceMixin[BaseSearchParams, "Agent"],
    GetResourceMixin[BaseGetParams, "Agent"],
    DeleteResourceMixin[BaseDeleteParams, "Agent"],
    RunnableResourceMixin[AgentRunParams, AgentRunResult],
):
    """Agent resource class.

    An agent can be tuned for speed. These settings are saved with it, so every later
    ``agent.run(...)`` uses them; ``None`` (the default) means not set::

        agent = aix.Agent(
            name="Research assistant",
            description="Answers questions with a search tool.",
            instructions="Search before you answer a factual question.",
            tools=[search],
            llm={"id": "<llm id>", "parameters": {"temperature": 0.3, "repetition_penalty": 1.15}},
            max_tokens=4096,
            effort_policy=EffortPolicy(
                router=EffortRouter(backend="judge", threshold=0.15),
                direct_effort="none",
                tool_select_effort="medium",
                after_tool_effort="low",
                max_tool_calls_per_turn=2,
                tool_select_note="Write one specific query.",
            ),
            thinking_deadline_seconds=8,
        )
        agent.save()
        agent.run("Who won the last final?")

        # One run only, in snake_case or camelCase:
        agent.run("Hi", execution_params={"effort_policy": {"after_tool_effort": "none"}})

    Attributes:
        effort_policy: How much the model reasons at each step, and how many tools a turn
            may call (:class:`~aixplain.v2.speed_settings.EffortPolicy` or a dict).
        thinking_deadline_seconds: How long one model call may think before its first
            word; past it the call is made again without thinking. The provider still
            bills the dropped call, which is not in the run's usage.
        after_tool_thinking_deadline_seconds: The same for a call that reads a tool's
            result at a ``minimal`` or ``low`` effort. Once set, a call that was cut makes
            the rest of the turn run without thinking.
        tool_result_max_chars: Most characters of a tool result that the model reads.
            0 means no limit; otherwise at least 64.
        tool_result_max_chars_by_tool: The same for named tools: ``{tool: characters}``.
        tool_overrides: The name, description and inputs the model sees of a tool:
            ``{tool: {"name": ..., "description": ..., "parameters": [...]}}``.
        tool_result_trim: What the model reads of a tool's JSON result:
            ``{tool: {"keep_fields": [...], "max_items": ..., "max_words": ...}}``.
        skill_judge: Tuning of the judge that loads the agent's ``activation: auto``
            skills (:class:`~aixplain.v2.speed_settings.SkillJudge` or a dict). It cannot
            be set for one run.

    A run's value wins over the saved one. ``effort_policy`` is merged field by field
    and the settings keyed by tool are merged by tool. For one run,
    ``effort_policy=False``, ``tool_result_trim=False`` or a deadline of ``0`` turns the
    saved setting off. Tool names used as keys are sent as written. A run, with or
    without ``session=``, uses the settings saved on the platform and sends only the ones
    passed in ``execution_params``: save after you change a field, or set one back to
    ``None``, before you run the agent.
    """

    RESOURCE_PATH = "v2/agents"
    POLL_URL_TEMPLATE = "sdk/agents/{execution_id}/result"

    DEFAULT_LLM = "69b7e5f1b2fe44704ab0e7d0"
    SUPPLIER = "aiXplain"

    RESPONSE_CLASS = AgentRunResult
    Task = Task
    OutputFormat = OutputFormat
    ContextOverflowStrategy = ContextOverflowStrategy

    # Core fields from Swagger
    instructions: Optional[str] = None
    status: Union[AssetStatus, AssetStatusValue] = AssetStatus.DRAFT
    team_id: Optional[int] = field(default=None, metadata=config(field_name="teamId"))
    # ``llm`` / ``supervisor`` / ``planner`` / ``response_generator`` are
    # serialized manually (see ``_apply_llm_fields_to_save_payload`` and
    # ``_apply_llm_fields_to_run_payload``) and auto-deserialized via the
    # ``_role_field`` factory. The wire-name mapping is centralized in the
    # module-level ``_ROLES`` table.
    llm: Union[str, Dict[str, Any], "Model"] = _role_field(save_key="model", default=DEFAULT_LLM)

    # Asset and tool fields
    tools: Optional[List[Dict[str, Any]]] = field(default_factory=list, metadata=config(field_name="tools"))

    # Built-in worker toolkits enabled for this agent (``file`` / ``python`` /
    # ``bash``). Names are forwarded unchecked: the worker validates and gates, not
    # the SDK. ``BashToolkit`` (or its dict form) sets bash's shell options. Bash also
    # needs the team grant: the backend refuses a save that adds it without one.
    # ``None`` is omitted from the payload, so ``[]`` is how a caller clears them.
    builtin_tools: Optional[List[BuiltinToolEntry]] = field(
        default=None,
        metadata=config(field_name="builtinTools", encoder=_encode_builtin_tools, exclude=lambda v: v is None),
    )

    # Inspector and team mentalist/planner/supervisor/response-generator.
    inspector_id: Optional[str] = field(default=None, metadata=config(field_name="inspectorId"))
    planner: Optional[RoleModelRef] = _role_field(save_key="planner")
    supervisor: Optional[RoleModelRef] = _role_field(save_key="supervisor")
    response_generator: Optional[RoleModelRef] = _role_field(save_key="responder")

    # Task fields. A dict on the ``TaskDict`` field names works as well as a
    # ``Task``; ``__post_init__`` coerces either.
    tasks: Optional[List[Union[Task, "TaskDict"]]] = field(default_factory=list)
    agents: Optional[List[Union[str, "Agent"]]] = field(default_factory=list, metadata=config(field_name="agents"))

    # Static graph fields. A dict works as well as the object; the decoders read a
    # backend response leniently so an agent with a graph the SDK cannot model stays fetchable.
    graph: Optional[Union[Graph, GraphDict]] = field(
        default=None,
        metadata=config(exclude=lambda value: True, decoder=lambda value: _decode_graph(value)),
    )
    graph_version: Optional[str] = field(
        default=None,
        metadata=config(field_name="graphVersion", exclude=lambda value: True),
    )
    strategy: Optional[Union[StaticGraphStrategy, StaticGraphStrategyDict]] = field(
        default=None,
        metadata=config(exclude=lambda value: True, decoder=lambda value: _decode_strategy(value)),
    )

    # Deprecated alias for `agents` — will be removed in a future release
    subagents: Optional[List[Union[str, "Agent"]]] = field(
        default=None,
        repr=False,
        compare=False,
        metadata=config(exclude=lambda x: True),
    )

    # Skills (knowledge bundles) attached to the agent — Skill objects or ids,
    # the same way `tools` and `agents` are passed.
    skills: Optional[List[Union[str, "Skill"]]] = field(default_factory=list, metadata=config(field_name="skills"))

    # Persistent File assets available to every run. These are definition-level
    # references and are intentionally separate from per-run ``attachments``.
    # ``decoder`` keeps a ``from_dict()`` load (e.g. ``Agent.get()``) as plain
    # dicts/strings: without it, dataclasses_json's own Union-aware decoding
    # eagerly calls ``File.from_dict()`` on any dict entry, which passes every
    # declared field (``is_temp`` included) as a constructor kwarg and bypasses
    # ``File._from_data`` entirely. Real hydration into ``File`` objects still
    # happens, just via ``_hydrate_files()`` in ``__post_init__`` below.
    files: Optional[List[Union[str, Dict[str, Any], "File"]]] = field(
        default_factory=list,
        metadata=config(field_name="files", decoder=lambda v: list(v) if v else []),
    )

    # Output and execution fields
    output_format: Optional[Union[OutputFormatValue, OutputFormat]] = field(
        default=OutputFormat.TEXT.value, metadata=config(field_name="outputFormat", decoder=wire_value)
    )
    expected_output: Optional[Union[str, dict, BaseModel]] = field(
        default=None, metadata=config(field_name="expectedOutput")
    )

    # Metadata fields
    created_at: Optional[str] = field(default=None, metadata=config(field_name="createdAt"))
    updated_at: Optional[str] = field(default=None, metadata=config(field_name="updatedAt"))
    inspector_targets: Optional[List[Any]] = field(default_factory=list, metadata=config(field_name="inspectorTargets"))
    max_inspectors: Optional[int] = field(default=None, metadata=config(field_name="maxInspectors"))
    inspectors: Optional[List[Any]] = field(default_factory=list)
    resource_info: Optional[Dict[str, Any]] = field(default_factory=dict, metadata=config(field_name="resourceInfo"))
    # Deprecated: persisted iteration cap. Use ``budget=Budget(max_iterations=...)``
    # instead. Defaults to ``None`` (was previously ``5``) so a plain ``Agent(...)``
    # does not warn; any non-None value (explicit or via ``from_dict``) is folded
    # into ``budget`` and is never serialized as a standalone ``maxIterations``
    # (see ``build_save_payload``).
    max_iterations: Optional[int] = field(default=None, metadata=config(field_name="maxIterations"))
    # Budget (cost / duration / iterations) for this agent. Always a ``Budget``
    # instance — defaults to an empty ``Budget()``, never ``None`` — so callers
    # can mutate ``agent.budget.max_cost`` etc. without a None check (mirrors
    # ``model.inputs``). Assigning a dict/Budget/None is coerced back to a
    # ``Budget`` by ``__setattr__``. Excluded from ``to_dict()`` (so it never
    # counts toward ``is_modified``); serialized manually in ``build_save_payload``
    # (persisted default) and ``build_run_payload`` (run-time budget) via
    # ``_normalize_budget``.
    budget: "Budget" = field(
        default_factory=lambda: Budget(),
        metadata=config(field_name="budget", exclude=lambda v: True),
    )
    max_tokens: Optional[int] = field(default=2048, metadata=config(field_name="maxTokens"))
    context_overflow_strategy: Optional[Union[ContextOverflowStrategyValue, ContextOverflowStrategy]] = field(
        default=None,
        metadata=config(field_name="contextOverflowStrategy", decoder=wire_value),
    )
    # Speed settings (see speed_settings.py and the class docstring). ``None`` means
    # not set. Dumped and decoded by hand in ``_agent_to_dict`` / ``_agent_from_dict``:
    # tool names used as keys must not be converted, and keys a newer backend stored
    # must survive a save.
    effort_policy: Optional[Union[EffortPolicy, EffortPolicyDict]] = _speed_field("effort_policy")
    thinking_deadline_seconds: Optional[float] = _speed_field("thinking_deadline_seconds")
    after_tool_thinking_deadline_seconds: Optional[float] = _speed_field("after_tool_thinking_deadline_seconds")
    tool_result_max_chars: Optional[int] = _speed_field("tool_result_max_chars")
    tool_result_max_chars_by_tool: Optional[Dict[str, int]] = _speed_field("tool_result_max_chars_by_tool")
    tool_overrides: Optional[Dict[str, Union[ToolOverride, ToolOverrideDict]]] = _speed_field("tool_overrides")
    tool_result_trim: Optional[Dict[str, Union[ToolResultTrim, ToolResultTrimDict]]] = _speed_field("tool_result_trim")
    skill_judge: Optional[Union[SkillJudge, SkillJudgeDict]] = _speed_field("skill_judge")

    def __post_init__(self) -> None:
        """Initialize agent after dataclass creation."""
        # ``__setattr__`` has already coerced ``tasks`` -- dicts and ``Task``
        # objects both, on the user-facing field names. The previous
        # ``Task.from_dict(task)`` here assumed a dict and raised
        # ``AttributeError`` on a ``Task`` the caller had constructed.

        # ``__setattr__`` has coerced ``graph`` and ``strategy``; the graph is validated on save.
        if self.graph is not None:
            self.graph_version = self.graph_version or "1"
            self.strategy = self.strategy or StaticGraphStrategy()
        elif self.strategy is not None or self.graph_version is not None:
            raise ValidationError("Agent strategy and graph_version cannot be set without a graph.")

        # Deserialize inspectors to Inspector objects so mutate-and-save round-trips.
        # Prebuilt guards and custom inspectors are the same Inspector type, so a
        # single deserialization path covers both.
        if self.inspectors:
            from .inspector import Inspector

            self.inspectors = [
                Inspector.from_dict(inspector) if isinstance(inspector, dict) else inspector
                for inspector in self.inspectors
            ]

        if self.subagents is not None:
            warnings.warn(
                "The 'subagents' parameter is deprecated. Use 'agents' instead.",
                DeprecationWarning,
                stacklevel=2,
            )
            if self.agents:
                raise ValueError("Cannot specify both 'agents' and 'subagents'.")
            self.agents = self.subagents
            self.subagents = None

        # ``self.budget`` is already a ``Budget`` instance here: the generated
        # ``__init__`` assignment routed through ``__setattr__``, which coerces
        # any dict/Budget/None into a (never-None) ``Budget``.

        # Deprecated persisted ``max_iterations``: fold into ``budget.max_iterations``.
        # ``None`` (the default) means "not provided" so a plain ``Agent(...)`` never
        # warns; any non-None value (explicit or via ``from_dict``) is folded.
        if self.max_iterations is not None:
            warnings.warn(
                "Agent 'max_iterations' is deprecated; set agent.budget.max_iterations instead. "
                "It will be removed in a future release.",
                DeprecationWarning,
                stacklevel=2,
            )
            if self.budget.max_iterations is None:
                self.budget.max_iterations = self.max_iterations
            else:
                warnings.warn(self._BUDGET_ITER_CONFLICT_MSG, UserWarning, stacklevel=2)

        # Store original agent objects to resolve IDs at save time
        self._original_agents = list(self.agents)
        # Convert to IDs for serialization (to_dict), using None as placeholder for unsaved agents
        self.agents = [a if isinstance(a, str) else a.get("id") if isinstance(a, dict) else a.id for a in self.agents]

        # Keep originals to resolve ids at save time. Unsaved skills remain as
        # objects in the public list so later list edits cannot lose them.
        self._skills_ever_configured = bool(self.skills)
        self._original_skills = list(self.skills or [])
        self.skills = [
            skill if isinstance(skill, str) else (self._skill_reference_id(skill) or skill)
            for skill in (self.skills or [])
        ]

        # ``self.files`` is the single source of truth (real File objects, dicts
        # pending hydration below, or bare id strings) — mirrors ``self.tools``.
        # ``_original_files`` is kept as its mirror; the various save/validate
        # helpers below still read from it.
        self._files_ever_configured = bool(self.files)
        self._original_files = list(self.files or [])
        # A budget that was ever set must be sent (cleared) on save once removed.
        self._budget_ever_configured = getattr(self, "_budget_ever_configured", False) or bool(
            self._normalize_budget(self.budget)
        )
        # Hydrate raw backend File dicts (e.g. from a get() response) into real
        # File objects, so a fetched agent's files are directly usable
        # (``.name``, ``.download()``, ``.delete()``, ...) — mirrors ``_hydrate_tools``.
        self._hydrate_files()

        if isinstance(self.output_format, OutputFormat):
            self.output_format = self.output_format.value

        if isinstance(self.context_overflow_strategy, ContextOverflowStrategy):
            self.context_overflow_strategy = self.context_overflow_strategy.value

        # Inspector targets are plain strings (e.g. "input" | "steps" | "output"
        # or a sub-agent name); normalize the known stage values to lowercase.
        if self.inspector_targets:
            self.inspector_targets = [
                target.lower() if isinstance(target, str) and target.lower() in {"input", "steps", "output"} else target
                for target in self.inspector_targets
            ]

        # Hydrate plain tool dicts (e.g. from a get()/create response) into
        # mutable Tool/Model objects so callers can override per-tool parameters
        # via ``agent.tools[i].actions[...].inputs[...] = value``. Best-effort and
        # offline — see :meth:`_hydrate_tools`.
        self._hydrate_tools()
        # Snapshot the (post-hydration) tool objects so save can restore them
        # after the create response would otherwise overwrite them with dicts.
        self._original_tools = list(self.tools) if self.tools else []

    @staticmethod
    def _file_reference_id(file: Optional[Union[str, Dict[str, Any], "File"]]) -> Optional[str]:
        """Return the backend ID represented by one persistent File reference."""
        if file is None:
            return None
        if isinstance(file, str):
            return file
        if isinstance(file, dict):
            return file.get("id") or file.get("fileId")
        return file.id

    def _sync_file_references(self) -> None:
        """Reconcile in-place mutations to ``agent.files`` into ``_original_files``.

        ``agent.files`` is the source of truth (real ``File`` objects, dicts, or
        bare ids — mirrors ``agent.tools``); ``_original_files`` is kept as its
        mirror for the save/validate helpers that read it.
        """
        current = list(self.files or [])
        original = list(getattr(self, "_original_files", []) or [])
        # A None slot is a still-unsaved placeholder; only safe to refresh by position if lengths match.
        same_length = len(current) == len(original)
        effective_current = [
            original[index] if file is None and same_length else file for index, file in enumerate(current)
        ]
        current_ids = [self._file_reference_id(file) for file in effective_current]
        original_ids = [self._file_reference_id(file) for file in original]
        if current_ids != original_ids or any(isinstance(file, (File, dict)) for file in effective_current):
            if current_ids != original_ids:
                self._files_ever_configured = True
            # Re-attach by id, not position, so edits can't pair a string with the wrong original object.
            original_by_id = {
                self._file_reference_id(file): file for file in original if self._file_reference_id(file) is not None
            }
            effective_current = [
                original_by_id.get(file, file) if isinstance(file, str) else file for file in effective_current
            ]
            self._original_files = effective_current
            self.files = list(effective_current)

    @staticmethod
    def _skill_reference_id(skill: Optional[Union[str, Dict[str, Any], "Skill"]]) -> Optional[str]:
        """Return the backend ID represented by one Skill reference."""
        if skill is None:
            return None
        if isinstance(skill, str):
            return skill
        if isinstance(skill, dict):
            return skill.get("id") or skill.get("asset_id") or skill.get("assetId")
        return skill.id

    def _sync_skill_references(self) -> None:
        """Capture direct mutations to ``agent.skills`` before validation or save."""
        current = list(self.skills or [])
        original = list(getattr(self, "_original_skills", []) or [])
        # A None slot is a still-unsaved placeholder; only safe to refresh by position if lengths match.
        same_length = len(current) == len(original)
        effective_current = [
            original[index] if skill is None and same_length else skill for index, skill in enumerate(current)
        ]
        current_ids = [self._skill_reference_id(skill) for skill in effective_current]
        original_ids = [self._skill_reference_id(skill) for skill in original]
        if current_ids != original_ids or any(isinstance(skill, (Skill, dict)) for skill in effective_current):
            if current_ids != original_ids:
                self._skills_ever_configured = True
            original_by_id = {
                self._skill_reference_id(skill): skill
                for skill in original
                if self._skill_reference_id(skill) is not None
            }
            self._original_skills = [
                original_by_id.get(skill, skill) if isinstance(skill, str) else skill for skill in effective_current
            ]
            self.skills = [self._skill_reference_id(skill) or skill for skill in self._original_skills]

    @staticmethod
    def _agent_reference_id(agent: Optional[Union[str, Dict[str, Any], "Agent"]]) -> Optional[str]:
        """Return the backend ID represented by one sub-agent reference."""
        if agent is None:
            return None
        if isinstance(agent, str):
            return agent
        if isinstance(agent, dict):
            return agent.get("id")
        return getattr(agent, "id", None)

    def _sync_agent_references(self) -> None:
        """Capture direct mutations to ``agent.agents`` before validation or save.

        The public ``agent.agents`` list (ids, dicts or Agent objects; ``None``
        marks an unsaved Agent) is the source of truth. ``_original_agents``
        mirrors it and keeps the original Agent objects for retained members, so
        unsaved-member checks and ``save_subcomponents`` recursion keep working.
        """
        current = list(self.agents or [])
        original = list(getattr(self, "_original_agents", []) or [])
        # A None slot is a still-unsaved placeholder; only safe to refresh by position if lengths match.
        same_length = len(current) == len(original)
        effective_current = [
            original[index] if agent is None and same_length else agent for index, agent in enumerate(current)
        ]
        current_ids = [self._agent_reference_id(agent) for agent in effective_current]
        original_ids = [self._agent_reference_id(agent) for agent in original]
        if current_ids != original_ids or any(not isinstance(agent, str) and agent is not None for agent in current):
            original_by_id = {
                self._agent_reference_id(agent): agent
                for agent in original
                if self._agent_reference_id(agent) is not None
            }
            self._original_agents = [
                original_by_id.get(agent, agent) if isinstance(agent, str) else agent for agent in effective_current
            ]
            # Keep the public list in its post-init shape: ids, None for unsaved Agents.
            self.agents = [self._agent_reference_id(agent) for agent in self._original_agents]

    def __setattr__(self, name: str, value: Any) -> None:
        """Keep ``self.budget`` a (never-None) ``Budget`` instance, normalize ``builtin_tools``, and note role assignments.

        Assigning ``agent.budget`` a dict / ``Budget`` / ``None`` is coerced into
        a ``Budget`` so attribute access (``agent.budget.max_cost = ...``) always
        works and the invariant "budget is never None" holds (mirrors how
        ``Model.__setattr__`` coerces bulk ``inputs`` assignment). This runs for
        the generated ``__init__`` assignment too, so the field is a ``Budget``
        by the time ``__post_init__`` executes.

        A role ref assigned *after* hydration is the caller's intent and must
        always be sent on save, even when it happens to equal the class default
        (BUG-1093). Assignments made by the generated ``__init__`` are not
        recorded — ``_explicit_roles`` does not exist yet at that point — but
        such an object also has no recorded server fields, so suppression is off
        for it anyway. Hydration resets the set (see ``_record_server_fields``).

        ``builtin_tools`` is normalized here rather than in ``__post_init__`` so
        that ``agent.builtin_tools = "file"`` and ``agent.save(builtin_tools="file")``
        get the same list coercion the constructor gives — otherwise a bare string
        reaches the wire as ``"builtinTools": "file"`` instead of ``["file"]``, and a
        bash options dict is not checked until save.
        """
        if name == "budget":
            coerced = self._coerce_budget(value, strict=True)
            value = coerced if coerced is not None else Budget()
            if self._normalize_budget(value):
                # Plain attribute (not a field); also set during __init__.
                object.__setattr__(self, "_budget_ever_configured", True)
        elif name == "builtin_tools":
            value = _normalize_builtin_tools(value)
        elif name == "tasks":
            # Assignment has to coerce too. Left to ``__post_init__``, a dict
            # assigned afterwards stayed a dict -- and ``dataclass_json`` passes
            # an unrecognised dict through untouched, so the user-facing names
            # reached the backend instead of ``description`` / ``expectedOutput``
            # and ``dependencies`` was dropped, with no error anywhere.
            value = coerce_struct_list(value, Task, label="tasks", aliases=_TASK_WIRE_ALIASES)
        elif name == "graph":
            value = Graph.from_dict(value) if value is not None else None
            if value is None and "strategy" in self.__dict__:
                # Without a graph the static-graph settings mean nothing; keep the invariant.
                super().__setattr__("strategy", None)
                super().__setattr__("graph_version", None)
        elif name == "strategy":
            value = StaticGraphStrategy.from_dict(value) if value is not None else None
        elif name in _SPEED_KEYS:
            value = coerce_setting(name, value)
            if value is not None:
                # Once set, clearing it has to be sent as null (see build_save_payload).
                self.__dict__.setdefault("_speed_ever_configured", set()).add(name)
        elif name in _ENUM_FIELDS and value is not None and not isinstance(value, WireValue):
            # A backend-decoded string passes through, so a value this SDK predates cannot break reads.
            value = coerce_enum(value, _ENUM_FIELDS[name], label=name).value
        if name in _ROLE_ATTRS:
            explicit = getattr(self, "_explicit_roles", None)
            if explicit is not None:
                explicit.add(name)
        super().__setattr__(name, value)

    def _record_server_fields(self, data: Any) -> None:
        """Reset explicit-role tracking: post-hydration role values came from the server."""
        super()._record_server_fields(data)
        self._explicit_roles = set()

    @classmethod
    def _fold_legacy_max_iterations(cls, kvs: Any) -> Any:
        """Fold a legacy top-level ``maxIterations`` into the ``budget`` slot.

        Backend agents may still carry a top-level legacy ``maxIterations``. The
        public constructor (``Agent(max_iterations=...)``) emits a
        ``DeprecationWarning`` in ``__post_init__``, but deserialization must NOT
        warn — loading an agent the caller never configured should be silent.
        So we fold the legacy ``maxIterations`` straight into the ``budget`` slot
        (Budget wins silently if it already carries one) and drop the standalone
        key, so ``__post_init__`` sees ``max_iterations=None`` and the deprecation
        path never fires on load. Returns a copy; the caller's dict is untouched.
        """
        if isinstance(kvs, dict) and kvs.get("maxIterations") is not None:
            kvs = dict(kvs)  # shallow copy; never mutate the caller's dict
            legacy_iterations = kvs.pop("maxIterations")
            budget = kvs.get("budget")
            # Normalize to the camelCase wire shape so the nested fold is uniform
            # regardless of whether ``budget`` arrived snake_case, camelCase, or absent.
            normalized = cls._normalize_budget(budget) if budget is not None else {}
            # Budget wins silently on conflict; otherwise fill the empty slot.
            if normalized.get("maxIterations") is None:
                normalized["maxIterations"] = legacy_iterations
            kvs["budget"] = normalized
        return kvs

    def mark_as_deleted(self) -> None:
        """Mark the agent as deleted by setting status to DELETED and calling parent method."""
        from .enums import AssetStatus

        self.status = AssetStatus.DELETED
        super().mark_as_deleted()

    def _get_serializable_state(self) -> dict:
        """Serializable state used for change detection (``is_modified``).

        Tools are reduced to identity-only signatures (id + type, excluding
        per-input values) so that (a) ``to_dict()`` does not recurse into
        ``Tool`` / ``Model`` objects and crash, and (b) mutating a tool's action
        inputs does not mark the agent as modified — run-time tool-parameter
        overrides are ephemeral and must not trigger an auto-save or block an
        onboarded agent's run. Adding or removing a whole tool is still
        detected; ``save()`` persists changed values unconditionally.
        """
        # Serialize a shallow copy instead of swapping fields on ``self``: a swap
        # and restore races with other threads reading ``is_modified`` on the
        # same agent and could leave ``self.tools`` as identity dicts (BUG-2553).
        # Files can now hold live File objects (mirrors tools) — reduce them
        # the same way, or to_dict() would recurse into File's ``context``.
        state = self._serialization_view(
            tools=[self._tool_identity(tool) for tool in self.tools or []],
            files=[self._file_identity(file) for file in self.files or []],
        ).to_dict()
        # The public to_dict() carries the budget for dump/reload, but the budget
        # has never counted toward ``is_modified``; keep it that way.
        state.pop("budget", None)
        # ``graph`` and ``strategy`` are excluded from ``to_dict()``, so edits to them are tracked here.
        if self.graph is not None:
            state["graph"] = deepcopy(self.graph.to_dict(validate=False))
            state["strategy"] = (self.strategy or StaticGraphStrategy()).to_dict(validate=False)
            state["graphVersion"] = self.graph_version
        return state

    def _serialization_view(self, **fields: Any) -> "Agent":
        """Return a shallow copy of this agent with *fields* replaced, for ``to_dict()``.

        Neither ``__init__`` nor ``__setattr__`` runs on the copy, and ``self`` is
        never mutated, so serializing is safe when several threads share the agent
        and leaves the agent intact if ``to_dict()`` raises (BUG-2553).
        """
        view = copy(self)
        view.__dict__.update(fields)
        return view

    @staticmethod
    def _tool_identity(tool: Any) -> dict:
        """Return a stable id/type/timeout signature for a tool entry (no param values).

        ``timeout`` is included because, unlike input values, it has no run-time
        override: a change only takes effect once saved, so it must count as one.
        """
        if isinstance(tool, str):
            return {"id": tool}
        if isinstance(tool, dict):
            return {"id": tool.get("id"), "type": tool.get("type"), "timeout": tool.get("timeout")}
        return {
            "id": getattr(tool, "id", None),
            "type": getattr(tool, "type", None),
            "timeout": getattr(tool, "timeout", None),
        }

    @staticmethod
    def _file_identity(file: Any) -> dict:
        """Return a stable id/name/description signature for a files entry."""
        if isinstance(file, str):
            return {"id": file}
        if isinstance(file, dict):
            return {
                "id": file.get("id") or file.get("fileId"),
                "name": file.get("name"),
                "description": file.get("description"),
            }
        return {
            "id": getattr(file, "id", None),
            "name": getattr(file, "name", None),
            "description": getattr(file, "description", None),
        }

    # Run kwarg that carries the run's progress tracker from ``run()`` /
    # ``sync_poll()`` down to ``on_poll``. Listed in ``_RUN_CONTROL_KEYS`` so
    # it is stripped before the payload is built and never reaches the wire.
    _PROGRESS_TRACKER_KWARG: ClassVar[str] = "_progress_tracker"

    # Every run kwarg that a backend body field or an SDK control consumes.
    # ``budget`` is not a run kwarg, but ``build_run_payload`` already drops a
    # stray one quietly.
    _KNOWN_RUN_KWARGS: ClassVar[frozenset] = (
        AgentRunParams.__required_keys__
        | AgentRunParams.__optional_keys__
        | RunnableResourceMixin._RUN_CONTROL_KEYS
        | {"budget"}
    )

    def _warn_unrecognised_run_kwargs(self, kwargs: Dict[str, Any]) -> None:
        """Warn about run kwargs that no backend field or SDK control consumes.

        They are still forwarded unchanged, so nothing that runs today breaks.
        """
        unknown = sorted(k for k in kwargs if k not in self._KNOWN_RUN_KWARGS)
        if unknown:
            warnings.warn(
                f"Unrecognised agent run parameter(s): {', '.join(unknown)}. No backend run field or SDK option "
                "uses them, so they have no effect. To correlate a run, use the returned request_id; 'identifier' "
                "is the end-user identity, not a run tag.",
                UserWarning,
                stacklevel=_caller_stacklevel(),
            )

    def _start_progress_tracker(self, kwargs: Dict[str, Any]) -> Optional[Any]:
        """Build and start a tracker from the progress kwargs; ``None`` if not requested."""
        progress_format = kwargs.get("progress_format")
        if progress_format is None:
            return None

        from .agent_progress import AgentProgressTracker, ProgressFormat

        fmt = ProgressFormat(progress_format)
        progress_verbosity = kwargs.get("progress_verbosity", 1)
        progress_truncate = kwargs.get("progress_truncate", True)

        # ``poll_interval`` is deliberately not set: this tracker is driven by the
        # start/update/finish hooks off ``sync_poll``, which owns the interval.
        # It would only be slept on by ``stream_progress``, which is not used here.
        tracker = AgentProgressTracker(
            poll_func=lambda url: self.poll(url),
            max_polls=None,
        )
        tracker.start(
            format=fmt,
            verbosity=progress_verbosity,
            truncate=progress_truncate,
        )
        return tracker

    @staticmethod
    def _finish_progress_tracker(tracker: Optional[Any], result: AgentRunResult) -> None:
        """Render the completion summary; a render failure never discards *result*.

        The run is complete and billed by now, so a ``UnicodeEncodeError`` on an
        ascii console or a ``BrokenPipeError`` from the summary line is logged,
        not raised. ``finish()`` stops the thread before printing and ``stop()``
        is idempotent, so the ``finally`` only matters when the render raises.
        """
        if tracker is None:
            return
        try:
            tracker.finish(result)
        except Exception:
            logger.warning("Progress display failed to render the completion summary", exc_info=True)
        finally:
            tracker.stop()

    def before_run(self, *args: Any, **kwargs: Unpack[AgentRunParams]) -> Optional[AgentRunResult]:
        """Hook called before running the agent to validate and prepare state."""
        # First, validate that all dependencies are saved before allowing run
        # This prevents auto-saving from masking the validation issue
        self._validate_run_dependencies()

        # If the agent is draft or not set, and it is modified,
        # implicitly save it as draft
        if self.status in [AssetStatus.DRAFT, None]:
            if self.is_modified:
                self.save(as_draft=True)
        elif self.status == AssetStatus.ONBOARDED:
            if self.is_modified:
                raise ValueError("Agent is onboarded and cannot be modified unless you explicitly save it.")

        return None

    def on_poll(self, response: AgentRunResult, **kwargs: Unpack[AgentRunParams]) -> None:
        """Hook called after each poll to update progress display.

        Args:
            response: The poll response containing progress information
            **kwargs: Run parameters
        """
        # Always update progress tracker, including on final completed response
        # This ensures the last step's completion state is displayed before finish() is called
        tracker = kwargs.get(self._PROGRESS_TRACKER_KWARG)
        if tracker is not None:
            tracker.update(response)

    def after_run(
        self,
        result: Union[AgentRunResult, BaseException],
        *args: Any,
        **kwargs: Unpack[AgentRunParams],
    ) -> Optional[AgentRunResult]:
        """Hook called after running the agent for result transformation.

        Also reached on the failure path, where ``result`` is the raised
        exception (any ``BaseException``, ``KeyboardInterrupt`` included). The
        progress display is not torn down here: ``run()`` owns it, so an
        override that skips ``super()`` cannot leak the display thread.
        """
        # Set the context on the result for debug() method support
        if not isinstance(result, BaseException):
            result._context = self.context

        return None  # Return original result

    _SNAKE_TO_CAMEL: ClassVar[Dict[str, str]] = {
        "execution_params": "executionParams",
        "run_response_generation": "runResponseGeneration",
    }

    # ``max_iterations`` is intentionally absent: it is deprecated and folded into
    # ``budget.maxIterations`` (see ``_fold_iter_into_budget`` and the run path),
    # never emitted as a standalone ``executionParams.maxIterations``. The session
    # path (``ExecutionConfig`` in session.py) keeps the same invariant.
    _EXEC_PARAMS_MAP: ClassVar[Dict[str, str]] = {
        "output_format": "outputFormat",
        "max_tokens": "maxTokens",
        "max_time": "maxTime",
        "expected_output": "expectedOutput",
        "context_overflow_strategy": "contextOverflowStrategy",
        **_RUN_SPEED_KEYS,
    }

    # snake_case → camelCase wire keys for the nested executionParams.budget object.
    _BUDGET_PARAMS_MAP: ClassVar[Dict[str, str]] = {
        "max_cost": "maxCost",
        "max_duration_seconds": "maxDurationSeconds",
        "max_iterations": "maxIterations",
    }

    # Emitted (as a UserWarning) when a deprecated ``max_iterations`` and an
    # explicit ``budget.max_iterations`` are both set; Budget wins. Shared by the
    # constructor, the run path, and the session path so the text never drifts.
    _BUDGET_ITER_CONFLICT_MSG: ClassVar[str] = (
        "Both 'max_iterations' and budget.max_iterations are set; budget.max_iterations takes precedence."
    )

    # Run duration the backend applies when nothing sets one (platform-backend
    # ``DEFAULT_MAX_DURATION_SECONDS``).
    _SERVER_DEFAULT_MAX_DURATION_SECONDS: ClassVar[float] = 600
    # Waited on top of the run's duration: queueing, setup and result delivery.
    _POLL_TIMEOUT_ALLOWANCE_SECONDS: ClassVar[float] = 120
    # ``run(timeout=None)`` means "derive the poll budget from the run's
    # duration" here (see _default_poll_timeout), so it passes validation.
    _POLL_TIMEOUT_NONE_IS_DEFAULT: ClassVar[bool] = True
    # Consumed by before_save, not an attribute (see BaseResource.save).
    _SAVE_OPTION_KWARGS: ClassVar[frozenset] = frozenset({"as_draft"})

    def _run_duration_seconds(
        self,
        execution_params: Optional[Dict[str, Any]] = None,
        session_config: Optional[Any] = None,
    ) -> float:
        """The run duration the backend will resolve, in the same precedence order.

        A direct run sends the agent's ``budget`` as the run budget, so it ranks
        it above the run's ``max_time``. A session run is driven by the session's
        config (run overrides are already applied to it), which ranks above the
        agent's stored budget. Either way the backend's default comes last.
        """
        agent_duration = self._normalize_budget(getattr(self, "budget", None) or Budget()).get("maxDurationSeconds")
        if session_config is None:
            params = {self._EXEC_PARAMS_MAP.get(k, k): v for k, v in (execution_params or {}).items()}
            run_budget = params.get("budget")
            run_duration = (
                self._normalize_budget(run_budget).get("maxDurationSeconds")
                if isinstance(run_budget, (dict, Budget))
                else None
            )
            # The caller's run budget wins over the agent's (see ``_merge_run_budget``).
            candidates: List[Any] = [run_duration, agent_duration, params.get("maxTime")]
        else:
            if isinstance(session_config, dict):
                session_budget = session_config.get("budget")
                session_params = session_config.get("execution_params") or session_config.get("executionParams")
            else:
                session_budget = getattr(session_config, "budget", None)
                session_params = getattr(session_config, "execution_params", None)
            session_params = {self._EXEC_PARAMS_MAP.get(k, k): v for k, v in (session_params or {}).items()}
            candidates = [
                # A budget the caller put in the run's execution_params wins (see ``_merge_run_budget``).
                self._normalize_budget(session_params.get("budget") or {}).get("maxDurationSeconds"),
                self._normalize_budget(session_budget or {}).get("maxDurationSeconds"),
                session_params.get("maxTime"),
                agent_duration,
            ]
        for value in candidates:
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                return float(value)
        return float(self._SERVER_DEFAULT_MAX_DURATION_SECONDS)

    def _default_poll_timeout(self, kwargs: Dict[str, Any], session_config: Optional[Any] = None) -> float:
        """The caller's ``timeout``, else the run's duration plus the poll allowance."""
        timeout = kwargs.get("timeout")
        if timeout is not None:
            return timeout
        duration = self._run_duration_seconds(kwargs.get("execution_params"), session_config)
        return duration + self._POLL_TIMEOUT_ALLOWANCE_SECONDS

    @classmethod
    def _normalize_budget(cls, budget: Union[Dict, "Budget"]) -> dict:
        """Normalize a Budget instance or dict to the camelCase wire shape.

        Accepts a ``Budget`` instance, a snake_case dict, or a camelCase dict and
        returns a camelCase dict with ``None`` fields dropped. Unknown keys are
        passed through unchanged (forward compatibility).
        """
        if isinstance(budget, Budget):
            raw = budget.to_dict()  # already camelCase, None dropped
        else:
            raw = dict(budget)
        # Map snake_case keys to camelCase; pass camelCase (and unknown) keys through.
        normalized = {cls._BUDGET_PARAMS_MAP.get(k, k): v for k, v in raw.items()}
        # Never emit null fields.
        return {k: v for k, v in normalized.items() if v is not None}

    @classmethod
    def _merge_run_budget(cls, base: dict, run_budget: Any, *, stacklevel: int) -> dict:
        """Merge the caller's run budget over ``base`` (a camelCase wire dict), field by field.

        A field the caller sets for the run wins. The other fields keep their value
        in ``base`` (the agent's or the session's budget). A ``None`` field counts as
        not set. A key that is not a budget field is not sent, with a warning: the
        caller asked for a cap that the run would otherwise not have.

        Args:
            base: The budget the run gets without the caller's run budget.
            run_budget: ``execution_params["budget"]``: a ``Budget``, a dict with
                snake_case or camelCase keys, or ``None``.
            stacklevel: The ``warnings.warn`` stacklevel as counted from the function
                that calls this helper. It points the warning at the caller's ``run``.

        Returns:
            dict: The merged camelCase wire dict. ``base`` is not changed.

        Raises:
            TypeError: If *run_budget* is neither ``None``, a dict, nor a ``Budget``.
        """
        if run_budget is None:
            return dict(base)
        if not isinstance(run_budget, (dict, Budget)):
            raise TypeError(f"execution_params['budget'] must be a Budget or a dict, got {type(run_budget).__name__}")
        run = cls._normalize_budget(run_budget)
        unknown = sorted(key for key in run if key not in cls._BUDGET_PARAMS_MAP.values())
        if unknown:
            warnings.warn(
                f"execution_params['budget'] has unknown field(s) {', '.join(unknown)}. They are not sent. "
                f"Accepted fields: {', '.join(_BUDGET_FIELDS)}.",
                UserWarning,
                stacklevel=stacklevel + 1,
            )
        return {**base, **{key: value for key, value in run.items() if key not in unknown}}

    @classmethod
    def _coerce_budget(cls, budget: Optional[Union[Dict, "Budget"]], strict: bool = False) -> Optional["Budget"]:
        """Coerce ``None`` / dict / ``Budget`` into a ``Budget`` instance.

        A dict may use snake_case or camelCase keys; it is normalized to the
        camelCase wire shape first so a single decoder handles both styles.
        ``None`` passes through as ``None`` (session's ExecutionConfig relies on
        this); ``Agent.__setattr__`` is what upgrades a ``None`` agent budget to
        an empty ``Budget()`` to keep ``agent.budget`` never-None.

        Args:
            budget: The value to coerce.
            strict: Reject a key that is neither a field nor a wire spelling.
                Off by default, and deliberately: this method sits on the
                *deserialization* path as well as the input one, and a backend
                that adds a field to its budget object must not break every
                ``Session.get()`` on data the SDK only reads. The entry points
                that know they hold caller input pass ``True``.

        Returns:
            Optional[Budget]: The coerced budget, or ``None`` for ``None``.

        Raises:
            ValidationError: Under ``strict``, if a key is unrecognised.
            TypeError: If *budget* is neither ``None``, a dict, nor a ``Budget``.
        """
        if budget is None or isinstance(budget, Budget):
            return budget
        if isinstance(budget, dict):
            if strict:
                # A misspelled ``max_iteration`` used to pass through
                # ``_normalize_budget`` untouched and then be dropped by the
                # constructor below, i.e. silently mean "no cap".
                unknown = sorted(
                    key for key in budget if key not in _BUDGET_FIELDS and key not in cls._BUDGET_PARAMS_MAP.values()
                )
                if unknown:
                    raise ValidationError(
                        f"Unknown budget field(s): {', '.join(unknown)}. Accepted fields: {', '.join(_BUDGET_FIELDS)}."
                    )
            normalized = cls._normalize_budget(budget)
            return Budget(
                max_cost=normalized.get("maxCost"),
                max_duration_seconds=normalized.get("maxDurationSeconds"),
                max_iterations=normalized.get("maxIterations"),
            )
        raise TypeError(f"budget must be a Budget, dict, or None, got {type(budget)}")

    @classmethod
    def _fold_iter_into_budget(
        cls, budget: Optional[Union[Dict, "Budget"]], max_iterations: int
    ) -> "tuple[dict, bool]":
        """Fold a deprecated ``max_iterations`` into a budget (Budget wins on conflict).

        Pure: emits no warnings. Returns ``(normalized, conflicted)`` where
        ``normalized`` is the camelCase wire dict and ``conflicted`` is ``True``
        when the budget already carried ``maxIterations`` (so the deprecated value
        was dropped). The caller owns the conflict warning — it knows the right
        ``stacklevel`` for its own call depth (see the run and session paths).
        """
        normalized = cls._normalize_budget(budget) if budget is not None else {}
        if normalized.get("maxIterations") is not None:
            return normalized, True
        normalized["maxIterations"] = max_iterations
        return normalized, False

    # Decorated here as well as on the base ``run``: the ``session=`` path
    # returns before reaching ``super().run`` (BUG-1452).
    @_deprecates_per_call_api_key
    def run(self, *args: Any, **kwargs: Unpack[AgentRunParams]) -> AgentRunResult:
        """Run the agent with optional progress display.

        Args:
            *args: Positional arguments (first arg is treated as query)
            query: The query to run
            session: Run within a conversation thread. Accepts a
                :class:`~aixplain.v2.session.Session` instance or a session id
                string. When supplied, the run routes through the session path:
                the user message is posted to
                ``POST /v1/sessions/{id}/messages`` (carrying the session's
                ``executionConfig`` plus any per-run execution overrides) and the
                triggered agent run is awaited. Omit ``session`` for a one-shot,
                stateless run over ``POST /v2/agents/{id}/run``. There is no
                ``via_session`` flag and no id-only ``session_id`` — manage
                threads through ``aix.Session`` and pass them here.
            progress_format: Display format - "status" or "logs". If None (default),
                           progress tracking is disabled.
            progress_verbosity: Detail level 1-3 (default: 1)
            progress_truncate: Truncate long text (default: True)
            **kwargs: Additional run parameters declared on
                :class:`AgentRunParams` (for example ``identifier``, the
                end-user identity). Unrecognised keys emit a ``UserWarning``:
                they are still forwarded, but the backend ignores them.

        Returns:
            AgentRunResult: The result of the agent execution
        """
        if len(args) > 0:
            kwargs["query"] = args[0]
            args = args[1:]

        self._warn_unrecognised_run_kwargs(kwargs)

        # Before either path posts (and bills) the run (BUG-1095).
        self._validate_poll_kwargs(kwargs)

        session = kwargs.pop("session", None)
        if session is not None:
            return self._run_with_session(session, **kwargs)

        # This frame owns the progress display for the whole run: the tracker
        # rides down to ``on_poll`` as a run kwarg, is stopped on every exit
        # path and rendered only on success. Splitting that across the
        # ``before_run`` / ``after_run`` hooks leaked the display thread
        # whenever a hook was skipped or overridden (BUG-943). ``BaseException``
        # so a Ctrl-C in a notebook cannot leak it either.
        tracker = self._start_progress_tracker(kwargs)
        try:
            result = super().run(*args, **kwargs, _progress_tracker=tracker)
        except BaseException:
            if tracker is not None:
                tracker.stop()
            raise
        self._finish_progress_tracker(tracker, result)
        return result

    def run_async(self, *args: Any, **kwargs: Unpack[AgentRunParams]) -> AgentRunResult:
        """Run the agent asynchronously.

        Args:
            *args: Positional arguments (first arg is treated as query)
            query: The query to run
            session: Run within a conversation thread, as in :meth:`run`: a
                :class:`~aixplain.v2.session.Session` or a session id. The user
                message is posted and the run it starts is not awaited.
            **kwargs: Additional run parameters declared on
                :class:`AgentRunParams` (for example ``identifier``, the
                end-user identity). Unrecognised keys emit a ``UserWarning``:
                they are still forwarded, but the backend ignores them.

        Returns:
            AgentRunResult: The result of the agent execution. Use ``result.url``
                to poll for completion via ``sync_poll(result.url)`` or
                ``client.get(result.url)``. Do not construct
                ``/sdk/runs/{execution_id}`` — that endpoint is not supported
                for agent runs.

        Note:
            ``progress_format`` is ignored here and logged as a warning: this
            call returns as soon as the run is submitted, so there is nothing
            to display. To watch a run started this way, pass the progress
            kwargs to the poll instead::

                r = agent.run_async("hi")
                agent.sync_poll(r.url, progress_format="status")

            The poll does not know the budget of a ``session``. If the session
            allows long runs, pass ``timeout=`` to ``sync_poll``.
        """
        if len(args) > 0:
            kwargs["query"] = args[0]
            args = args[1:]

        self._warn_unrecognised_run_kwargs(kwargs)

        session = kwargs.pop("session", None)

        if kwargs.get("progress_format") is not None:
            logger.warning(
                "run_async() ignores progress_format: it returns once the run is submitted, so there is "
                "nothing to display. Pass it to the poll instead: sync_poll(result.url, progress_format=...)."
            )

        if session is not None:
            early_result, session, user_msg = self._submit_session_message(session, kwargs)
            if early_result is not None:
                return early_result
            result = AgentRunResult(
                status=ResponseStatus.IN_PROGRESS.value,
                completed=False,
                url=self._resolve_poll_url(user_msg.request_id),
                session_id=session.id,
                request_id=user_msg.request_id,
            )
            result._context = self.context
            return result

        return super().run_async(**kwargs)

    def _resolve_poll_url(self, poll_url: str) -> str:
        """Resolve a poll URL or bare execution ID to a full poll URL.

        If *poll_url* is already a full URL (starts with ``http``), it is
        returned unchanged.  Otherwise it is treated as an execution ID and
        the correct agent-specific poll URL is constructed from
        ``POLL_URL_TEMPLATE``.

        This removes the need for callers to know the backend URL pattern,
        which is *not* the generic ``/sdk/runs/{id}`` path but rather
        ``/sdk/agents/{id}/result``.
        """
        if not poll_url:
            raise ValueError("poll_url must be a full URL or non-empty execution ID")
        if poll_url.startswith(("http://", "https://")):
            return poll_url
        backend_url = self.context.backend_url.rstrip("/")
        path = self.POLL_URL_TEMPLATE.format(execution_id=poll_url)
        return f"{backend_url}/{path}"

    def poll(self, poll_url: str, timeout: Optional[float] = None) -> AgentRunResult:
        """Poll for the result of an asynchronous agent execution.

        Unlike the base implementation, *poll_url* may be either a full URL
        (as returned in ``AgentRunResult.url``) **or** a bare execution ID.
        When an execution ID is provided the correct
        ``/sdk/agents/{id}/result`` endpoint is used automatically, avoiding
        the common mistake of calling the unsupported
        ``/sdk/runs/{id}`` endpoint.

        Args:
            poll_url: Full poll URL or execution ID.
            timeout: Optional upper bound, in seconds, on this single request's
                read phase. See :meth:`RunnableResourceMixin.poll`.

        Returns:
            AgentRunResult with current execution status.
        """
        result = super().poll(self._resolve_poll_url(poll_url), timeout=timeout)
        result._context = self.context
        return result

    def _operation_failed_error(self, response: Dict[str, Any]) -> AgentRunFailedError:
        """Build the error for a ``FAILED`` agent run, keeping its structured error and warnings."""
        base = create_operation_failed_error(response)
        data = response.get("data") if isinstance(response.get("data"), dict) else {}
        structured = _structured_error(response) or _structured_error(data)
        error_details = None
        if structured:
            error_details = AgentError(code=structured.get("code"), message=_structured_message(structured) or None)
        return AgentRunFailedError(
            base.message,
            status_code=base.status_code,
            response_data=base.response_data,
            error=base.error,
            retryable=base.retryable,
            error_details=error_details,
            warnings=AgentWarning._coerce_list(response.get("warnings"))
            or AgentWarning._coerce_list(data.get("warnings")),
        )

    def sync_poll(self, poll_url: str, **kwargs: Unpack[AgentRunParams]) -> AgentRunResult:
        """Poll until an asynchronous agent execution completes.

        Accepts either a full URL or a bare execution ID (see
        :meth:`poll` for details).

        Args:
            poll_url: Full poll URL or execution ID.
            **kwargs: Run parameters including ``timeout`` and ``wait_time``.
                ``progress_format`` / ``progress_verbosity`` /
                ``progress_truncate`` render a live progress display for the
                duration of the poll, exactly as on :meth:`run`; this is how a
                run started with :meth:`run_async` is watched.

        Returns:
            AgentRunResult with final execution status.
        """
        poll_url = self._resolve_poll_url(poll_url)
        kwargs["timeout"] = self._default_poll_timeout(kwargs)
        if self._PROGRESS_TRACKER_KWARG in kwargs:
            # An enclosing run() owns the display (or chose not to have one);
            # it feeds, finishes and stops the tracker.
            return super().sync_poll(poll_url, **kwargs)

        # Standalone poll: own a display of our own, same shape as run().
        tracker = self._start_progress_tracker(kwargs)
        try:
            result = super().sync_poll(poll_url, **kwargs, _progress_tracker=tracker)
        except BaseException:
            if tracker is not None:
                tracker.stop()
            raise
        self._finish_progress_tracker(tracker, result)
        return result

    def _validate_expected_output(self) -> None:
        if self.output_format == OutputFormat.JSON.value:
            # JSON output requires an explicit schema; the empty default is not enough.
            if self.expected_output is None or self.expected_output == "":
                raise ValueError(
                    "output_format='json' requires expected_output (a JSON string, dict, or Pydantic BaseModel)."
                )

            # Check if expected_output is a valid JSON type
            is_valid = isinstance(self.expected_output, (str, dict, BaseModel)) or (
                isinstance(self.expected_output, type) and issubclass(self.expected_output, BaseModel)
            )
            if not is_valid:
                raise ValueError(
                    "expected_output must be a valid JSON object, dict, string, or Pydantic BaseModel class/instance."
                )

            if isinstance(self.expected_output, str):
                try:
                    json.loads(self.expected_output)
                except json.JSONDecodeError:
                    raise ValueError("expected_output must be a valid JSON string, dict, or Pydantic BaseModel.")
        elif self.output_format in [
            OutputFormat.MARKDOWN.value,
            OutputFormat.TEXT.value,
        ]:
            # expected_output is optional for TEXT/MARKDOWN.
            if self.expected_output is None:
                return
            if not isinstance(self.expected_output, str):
                raise ValueError("expected_output must be a string for TEXT/MARKDOWN formats.")

    def save(self, *args: Any, **kwargs: Any) -> "Agent":
        """Save the agent with dependency management.

        This method extends the base save functionality to handle saving of dependent
        child components before the agent itself is saved.

        Args:
            *args: Positional arguments passed to parent save method.
            save_subcomponents: bool - If True, recursively save all unsaved child components (default: False)
            as_draft: bool - If True, save agent as draft status (default: False)
            **kwargs: Other attributes to set before saving

        Returns:
            Agent: The saved agent instance

        Raises:
            ResourceError: If the agent has been deleted, or the platform refuses the save.
                A save that adds ``bash`` to ``builtin_tools`` needs the bash grant on the
                agent's team. Without it the error has ``status_code`` 403 and names
                ``err.agent_bash_team_not_granted``.
            ValidationError: If an enum attribute shortcut has an unknown value, or a
                ``builtin_tools`` entry or a tool's ``timeout`` is invalid.
            ValueError: If child components are not saved and save_subcomponents is False
        """
        # Guard before any child component is saved and before before_save()
        # flips status DELETED -> ONBOARDED: a deleted agent must not touch the
        # backend at all (BUG-1093).
        if self.id or self.is_deleted:
            self._ensure_saveable()

        for attr, enum_cls in _ENUM_FIELDS.items():
            if kwargs.get(attr) is not None and not isinstance(kwargs[attr], WireValue):
                coerce_enum(kwargs[attr], enum_cls, label=attr)

        # Here rather than in build_save_payload(): super().save() runs inside
        # with_hooks, which turns any other exception into a ResourceError.
        # Before _save_subcomponents(), so an invalid timeout saves nothing.
        self._validate_tool_timeouts()

        # Check builtin_tools here, so a bad entry raises ValidationError itself rather than
        # the generic save error, and before any child component is saved. Entries added in
        # place (``agent.builtin_tools.append(...)``) never passed through ``__setattr__``.
        _encode_builtin_tools(_normalize_builtin_tools(kwargs.get("builtin_tools", self.builtin_tools)))

        # The speed settings too, for the same reasons.
        for name in _SPEED_KEYS:
            setting_to_wire(name, kwargs.get(name, getattr(self, name)))

        save_subcomponents = kwargs.pop("save_subcomponents", False)

        # Save all child components recursively if requested
        if save_subcomponents:
            self._save_subcomponents()

        # Validate that all dependencies are saved before proceeding
        self._validate_dependencies()

        self._update_response_tools: Optional[List[Any]] = None

        # Capture names before save because the backend response can rebuild self.tools without Integration objects.
        unconnected_integration_names = self._get_unconnected_integration_names()

        # Preserve the in-memory tool objects (carrying any per-tool parameter
        # overrides the caller set): a create response would otherwise replace
        # ``self.tools`` with backend dicts and drop those mutations.
        pre_save_tools = list(self.tools) if self.tools else []
        pre_save_tools_ref = self.tools
        pre_save_graph = (self.graph, self.strategy, self.graph_version)
        # The roster was synced from the public list by _validate_dependencies().
        pre_save_agents = list(getattr(self, "_original_agents", None) or [])

        # before_save() flips the local status to DRAFT/ONBOARDED before the
        # request is sent (the payload carries it). If the server never accepts
        # the save, the local copy must not claim it did, or the next run()
        # blames an "onboarded" agent that is still a draft on the server.
        previous_status = self.status
        try:
            saved_agent = super().save(*args, **kwargs)
        except BaseException as error:
            self.status = previous_status
            refusal = _bash_not_granted_error(
                error,
                f"save agent {self.name!r}",
                hint=" To save the agent without bash, remove 'bash' from builtin_tools.",
            )
            if refusal is not None:
                raise refusal from error
            raise

        # The platform's copy of the tools: a create parses the response into
        # ``self.tools``; an update keeps the response's tools aside (_update).
        if self.tools is not pre_save_tools_ref:
            stored_tools: Optional[List[Any]] = list(self.tools or [])
        else:
            stored_tools = self._update_response_tools

        # A create response that does not echo the graph would otherwise leave it None,
        # and the next save() would send no graph.
        if pre_save_graph[0] is not None and self._server_omitted("graph"):
            self.graph, self.strategy, self.graph_version = pre_save_graph
        elif self.graph is not None:
            if self._server_omitted("strategy"):
                self.strategy = pre_save_graph[1] or StaticGraphStrategy()
            if self._server_omitted("graphVersion"):
                self.graph_version = pre_save_graph[2] or "1"

        # A create response that does not echo ``agents`` would hydrate an empty
        # public roster, which the next sync would read as "cleared" and the
        # next save() would send as ``agents: []`` (BUG-1457).
        if pre_save_agents and self._server_omitted("agents"):
            self._original_agents = pre_save_agents
            self.agents = [self._agent_reference_id(agent) for agent in pre_save_agents]

        # Restore the caller's tool objects, then re-hydrate any dict entries so
        # ``agent.tools[i]`` stays a mutable Tool/Model object after save.
        self.tools = pre_save_tools
        self._hydrate_tools()
        self._original_tools = list(self.tools) if self.tools else []
        self._reconcile_tool_timeouts(pre_save_tools, stored_tools)

        # Re-baseline the saved state against the restored tool objects. The
        # parent save() captured it mid-flow from the response dicts; without
        # this, the restored objects would read as "modified" and a subsequent
        # run() on an onboarded agent would wrongly raise.
        self._update_saved_state()

        self._warn_for_unconnected_integrations(unconnected_integration_names)
        return saved_agent

    def _update(self, resource_path: str, payload: dict) -> None:
        """Update the agent, keeping the response's tools for ``_reconcile_tool_timeouts``."""
        response = self.context.client.request("put", f"{resource_path}/{self.encoded_id}", json=payload)
        tools = response.get("tools") if isinstance(response, dict) else None
        self._update_response_tools = tools if isinstance(tools, list) else None

    def _validate_tool_timeouts(self) -> None:
        """Raise ``ValidationError`` for any tool whose ``timeout`` is not a positive number of seconds."""
        for tool in self.tools or []:
            timeout = tool.get("timeout") if isinstance(tool, dict) else getattr(tool, "timeout", None)
            if timeout is not None:
                _validate_tool_timeout(timeout, warn=False)

    @staticmethod
    def _reconcile_tool_timeouts(sent_tools: List[Any], stored_tools: Optional[List[Any]]) -> None:
        """Check each tool's ``timeout`` against the platform's copy of the agent's tools.

        Warns when a timeout the caller set was not stored: the local tool
        keeps its value, so without this the agent would look saved with a
        timeout the platform will not apply. Then records the stored value on
        each tool object, so that unsetting it later sends the explicit
        ``None`` that clears it (see ``Model.as_tool``) rather than an omitted
        key the platform keeps the old value for.

        ``stored_tools`` is ``None`` when the response carried no tools. The
        sent value is then recorded as stored: the worst case is a later
        ``None`` sent for a value that was never stored, which changes nothing.
        """

        def id_and_timeout(tool: Any) -> tuple:
            # The response may still be dicts or already hydrated into Tool/Model objects.
            if isinstance(tool, dict):
                return tool.get("id") or tool.get("assetId"), tool.get("timeout")
            return getattr(tool, "id", None), getattr(tool, "timeout", None)

        if stored_tools is None:
            for tool in sent_tools:
                if hasattr(tool, "_platform_timeout"):
                    tool._platform_timeout = tool.timeout
            return

        stored = dict(
            id_and_timeout(Agent._tool_entry_from_backend(entry))
            for entry in stored_tools
            if not isinstance(entry, str)
        )
        for tool in sent_tools:
            if isinstance(tool, str):
                continue
            tool_id, timeout = id_and_timeout(tool)
            if tool_id not in stored:
                continue
            if timeout is not None and stored[tool_id] is None:
                warnings.warn(
                    f"Warning: the platform did not store the timeout set on tool '{tool_id}', so agent "
                    "runs will use the platform default for it.",
                    UserWarning,
                    stacklevel=3,
                )
            if hasattr(tool, "_platform_timeout"):
                tool._platform_timeout = stored[tool_id]
                tool._clear_timeout = False

    def _warn_for_unconnected_integrations(self, integration_names: Optional[List[str]] = None) -> None:
        """Warn when an agent is saved with integration definitions that need connection."""
        if integration_names is None:
            integration_names = self._get_unconnected_integration_names()
        if not integration_names or not self.id:
            return

        schema_url = f"https://studio.aixplain.com/build/{self.id}/schema"
        for integration_name in integration_names:
            warnings.warn(
                f"Warning: Integration '{integration_name}' is not connected. "
                f"Connect your unconnected integrations here: {schema_url}",
                UserWarning,
                stacklevel=2,
            )

    def _get_unconnected_integration_names(self) -> List[str]:
        """Return unique names for Integration objects used directly as tools."""
        from .integration import Integration

        if not self.tools:
            return []

        names = []
        seen = set()
        for tool in self.tools:
            if isinstance(tool, Integration):
                integration_name = tool.name or tool.id
                if integration_name and integration_name not in seen:
                    names.append(integration_name)
                    seen.add(integration_name)
        return names

    def _save_subcomponents(self) -> None:
        """Recursively save all unsaved child components."""
        self._sync_file_references()
        self._sync_skill_references()
        self._sync_agent_references()
        failed_components = []

        # Save tools
        if self.tools:
            for i, tool in enumerate(self.tools):
                if hasattr(tool, "save") and hasattr(tool, "id") and not tool.id:
                    try:
                        tool.save()
                    except Exception as e:
                        tool_name = getattr(tool, "name", f"tool_{i}")
                        failed_components.append(("tool", tool_name, str(e)))

        # Save agents (recursively)
        if hasattr(self, "_original_agents") and self._original_agents:
            for i, agent in enumerate(self._original_agents):
                if isinstance(agent, (str, dict)):  # Already an ID
                    continue
                if hasattr(agent, "save") and hasattr(agent, "id") and not agent.id:
                    try:
                        agent.save(save_subcomponents=True)
                    except Exception as e:
                        agent_name = getattr(agent, "name", f"agent_{i}")
                        failed_components.append(("agent", agent_name, str(e)))

        # Save skills
        if getattr(self, "_original_skills", None):
            for i, skill in enumerate(self._original_skills):
                if isinstance(skill, (str, dict)):  # Already an ID
                    continue
                if hasattr(skill, "save") and hasattr(skill, "id") and not skill.id:
                    try:
                        skill.save()
                    except Exception as e:
                        skill_name = getattr(skill, "name", f"skill_{i}")
                        failed_components.append(("skill", skill_name, str(e)))

        # Save persistent File assets only when recursive dependency saving was
        # explicitly requested. A normal Agent save never re-uploads a File.
        if getattr(self, "_original_files", None):
            for i, file in enumerate(self._original_files):
                if isinstance(file, (str, dict)):
                    continue
                if isinstance(file, File) and not file.id:
                    try:
                        file.save()
                    except Exception as e:
                        file_name = getattr(file, "name", f"file_{i}")
                        failed_components.append(("file", file_name, str(e)))

        if failed_components:
            error_details = "; ".join(
                [f"{comp_type} '{name}': {error}" for comp_type, name, error in failed_components]
            )
            raise ValueError(f"Failed to save {len(failed_components)} component(s): {error_details}")

    def _validate_run_dependencies(self) -> None:
        """Validate that all child components are saved before running."""
        self._sync_file_references()
        self._sync_skill_references()
        self._sync_agent_references()
        unsaved_components = []

        # Check tools
        if self.tools:
            for tool in self.tools:
                if hasattr(tool, "id") and not tool.id:
                    unsaved_components.append(f"tool '{tool.name}'")

        # Check agents
        if hasattr(self, "_original_agents") and self._original_agents:
            for agent in self._original_agents:
                if isinstance(agent, (str, dict)):  # Already an ID
                    continue
                if hasattr(agent, "id") and not agent.id:
                    agent_name = getattr(agent, "name", "unnamed")
                    unsaved_components.append(f"agent '{agent_name}'")

        # Check skills
        if getattr(self, "_original_skills", None):
            for skill in self._original_skills:
                if isinstance(skill, (str, dict)):  # Already an ID
                    continue
                if hasattr(skill, "id") and not skill.id:
                    skill_name = getattr(skill, "name", "unnamed")
                    unsaved_components.append(f"skill '{skill_name}'")

        # Check persistent files
        if getattr(self, "_original_files", None):
            for file in self._original_files:
                if isinstance(file, (str, dict)):
                    continue
                if isinstance(file, File) and not file.id:
                    unsaved_components.append(f"file '{file.name or 'unnamed'}'")

        if unsaved_components:
            components_list = ", ".join(unsaved_components)
            raise ValueError(
                f"Component(s) {components_list} must be saved before running the agent. "
                "Use agent.save(save_subcomponents=True) to automatically save all child components, "
                "or save each component individually before running."
            )

    def _validate_dependencies(self) -> None:
        """Validate that all child components are saved."""
        self._sync_file_references()
        self._sync_skill_references()
        self._sync_agent_references()
        unsaved_components = []

        # Check tools
        if self.tools:
            for tool in self.tools:
                if hasattr(tool, "id") and not tool.id:
                    tool_name = getattr(tool, "name", "unnamed")
                    unsaved_components.append(f"tool '{tool_name}'")

        # Check agents
        if hasattr(self, "_original_agents") and self._original_agents:
            for agent in self._original_agents:
                if isinstance(agent, (str, dict)):  # Already an ID
                    continue
                if hasattr(agent, "id") and not agent.id:
                    agent_name = getattr(agent, "name", "unnamed")
                    unsaved_components.append(f"agent '{agent_name}'")

        # Check skills
        if getattr(self, "_original_skills", None):
            for skill in self._original_skills:
                if isinstance(skill, (str, dict)):  # Already an ID
                    continue
                if hasattr(skill, "id") and not skill.id:
                    skill_name = getattr(skill, "name", "unnamed")
                    unsaved_components.append(f"skill '{skill_name}'")

        # Check persistent files
        if getattr(self, "_original_files", None):
            for file in self._original_files:
                if isinstance(file, (str, dict)):
                    continue
                if isinstance(file, File) and not file.id:
                    unsaved_components.append(f"file '{file.name or 'unnamed'}'")

        if unsaved_components:
            components_list = ", ".join(unsaved_components)
            raise ValueError(
                f"Component(s) {components_list} must be saved before saving the agent. "
                "Use agent.save(save_subcomponents=True) to automatically save all child components."
            )

    def before_save(self, *args: Any, **kwargs: Any) -> Optional[dict]:
        """Callback to be called before the resource is saved.

        Handles status transitions based on save type.
        """
        as_draft = kwargs.pop("as_draft", False)
        if as_draft:
            self.status = AssetStatus.DRAFT
        else:
            self.status = AssetStatus.ONBOARDED

        self._validate_expected_output()

        return None

    def after_duplicate(self, result: Union["Agent", Exception], **kwargs: Any) -> Optional["Agent"]:
        """Callback called after the agent is duplicated.

        Sets the duplicated agent's status to DRAFT.
        """
        if isinstance(result, Agent):
            result.status = AssetStatus.DRAFT
        return None

    @with_hooks
    def duplicate(self, duplicate_subagents: bool = False, name: Optional[str] = None) -> "Agent":
        """Duplicate this agent on the aiXplain platform (server-side).

        Creates a server-side copy of this agent with a clean usage baseline.
        The duplicate inherits the original's ownership, team, and permissions
        but resets all usage and cost metrics.

        Args:
            duplicate_subagents: If True, recursively duplicates referenced subagents
                so the duplicate has independent copies. If False, the duplicate
                keeps references to the original subagents. Defaults to False.
            name: Custom name for the duplicate. If None, a unique name is
                auto-generated by the platform. Defaults to None.

        Returns:
            Agent: The newly created duplicate agent.

        Raises:
            ResourceError: If the duplication request fails. A duplicate of an agent with
                ``bash`` needs the bash grant on the team. Without it the error has
                ``status_code`` 403 and names ``err.agent_bash_team_not_granted``.
        """
        from .resource import _flatten_asset_info

        payload = {
            "cloneSubagents": duplicate_subagents,
        }
        if name is not None:
            payload["name"] = name

        try:
            response_data = self._action(method="post", action_paths=["duplicate"], json=payload)
        except Exception as error:
            refusal = _bash_not_granted_error(error, f"duplicate agent {self.name!r}")
            if refusal is not None:
                raise refusal from error
            raise

        response_data = _flatten_asset_info(dict(response_data)) if isinstance(response_data, dict) else response_data

        duplicated = type(self).from_dict(response_data)
        duplicated.context = self.context
        # An unbound class has no class-level context, so __post_init__ skipped
        # tool/file hydration; redo it now that the context is bound, so the
        # duplicate's tools are Tool/Model objects exactly like get() returns.
        duplicated._hydrate_tools()
        duplicated._hydrate_files()
        duplicated._original_tools = list(duplicated.tools) if duplicated.tools else []
        # Record which keys the duplicate response carried, like get()/search()
        # do: without this the duplicate has no provenance and a later save()
        # would PUT the SDK default model over whatever the platform gave the
        # copy (BUG-1093).
        duplicated._record_server_fields(response_data)
        duplicated._update_saved_state()

        return duplicated

    @classmethod
    def search(
        cls: type["Agent"],
        query: Optional[str] = None,
        **kwargs: Unpack[AgentSearchParams],
    ) -> "Page[Agent]":
        """Search agents with optional query and filtering.

        Args:
            query: Optional search query string
            **kwargs: Additional search parameters: ``status`` (a single
                ``"draft"`` or ``AssetStatus.ONBOARDED``), ``sort_by``,
                ``sort_order``, ``page_number``, ``page_size``.

        Returns:
            Page of agents matching the search criteria

        Raises:
            ValidationError: If an unsupported filter is passed.

        Warns:
            FutureWarning: For ``ownership``, which ``v2/agents/paginate`` does
                not read, and for a ``status`` other than one ``draft`` or
                ``onboarded`` value, which it rejects; neither is sent.
        """
        # If query is provided, add it to kwargs
        if query is not None:
            kwargs["query"] = query

        return super().search(**kwargs)

    #: Keys ``Agent.search`` accepts; anything else raises ``ValidationError``
    #: instead of being dropped silently (BUG-1459).
    _SEARCH_KNOWN_KEYS: ClassVar[frozenset] = frozenset(
        {
            "query",
            "ownership",
            "sort_by",
            "sort_order",
            "status",
            "page_number",
            "page_size",
            "resource_path",
            "paginate_items_key",
            "strict",
            "api_key",
        }
    )

    #: Statuses ``v2/agents/paginate`` accepts: a single scalar, one of these
    #: (``AgentPaginateInput.status``). Lists and other values are rejected by
    #: the backend, so they warn and are not sent.
    _SEARCH_STATUS_VALUES: ClassVar[frozenset] = frozenset({AssetStatus.DRAFT.value, AssetStatus.ONBOARDED.value})

    @classmethod
    def _populate_filters(cls, params: dict) -> dict:
        """Build the ``v2/agents/paginate`` request body.

        The endpoint (``AgentPaginateInput``) sorts through
        ``sort: [{field, dir}]`` and filters by a single ``status``
        (``draft`` or ``onboarded``); it reads neither ``sortBy``/``sortOrder``
        nor ``ownership`` (BUG-1459).

        Raises:
            ValidationError: If ``params`` carries an unsupported filter.

        Warns:
            FutureWarning: When ``ownership`` is passed, or ``status`` is not a
                single ``draft``/``onboarded`` value; it is dropped.
        """
        unknown = set(params) - cls._SEARCH_KNOWN_KEYS
        if unknown:
            raise ValidationError(f"{cls.__name__}.search() received unsupported filter(s): {sorted(unknown)}")

        filters = super()._populate_filters(params)
        filters.pop("sortBy", None)
        filters.pop("sortOrder", None)
        if filters.pop("ownership", None) is not None:
            warnings.warn(
                f"{cls.__name__}.search(): filter(s) ['ownership'] are not supported by the backend and were "
                "ignored; they will raise in a future release.",
                FutureWarning,
                stacklevel=4,
            )

        sort_by = params.get("sort_by")
        sort_order = params.get("sort_order")
        if sort_by is not None or sort_order is not None:
            filters["sort"] = [
                {
                    "field": _model_sort_field("name" if sort_by is None else sort_by),
                    "dir": _sort_direction("ASC" if sort_order is None else sort_order),
                }
            ]

        status = params.get("status")
        if status is not None:
            values = _filter_values(status) if isinstance(status, (list, tuple, set)) else [_filter_value(status)]
            values = list(dict.fromkeys(values))
            if len(values) == 1 and values[0] in cls._SEARCH_STATUS_VALUES:
                filters["status"] = values[0]
            else:
                warnings.warn(
                    f"{cls.__name__}.search(): status={status!r} is not supported by the backend and was ignored; "
                    f"pass a single status, one of {sorted(cls._SEARCH_STATUS_VALUES)}. This will raise in a "
                    "future release.",
                    FutureWarning,
                    stacklevel=4,
                )
        return filters

    @classmethod
    def _normalize_tool_for_api(cls, tool: Any) -> dict:
        """Normalize one ``tools`` entry into the API dict shape.

        Per-tool parameter overrides are expressed by mutating the tool object's
        typed action inputs (``tool.actions[...].inputs[...] = value``); the
        current values are read back through the object's ``as_tool()`` snapshot
        (see :meth:`Tool.get_parameters` / :meth:`Model.get_parameters`).

        Accepts:

        - a :class:`ToolableMixin` (``Tool`` / ``Model`` / ``Integration``)
          whose ``as_tool()`` snapshot carries the correct ``type`` and current
          parameter values;
        - a plain string id — resolved to its ``as_tool()`` snapshot so the
          create payload gets the required ``type``;
        - an ``as_tool()`` snapshot dict (already carries ``type``) — passed
          through; a bare ``{"id": ...}`` attach dict is resolved for its type.
        """
        if isinstance(tool, ToolableMixin):
            return cls._normalize_tool_dict_for_api(cls._apply_stored_tool_fields(tool, dict(tool.as_tool())))
        if isinstance(tool, str):
            return cls._normalize_tool_dict_for_api(cls._resolve_tool_entry(tool))
        if isinstance(tool, dict):
            if tool.get("type") or not tool.get("id"):
                return cls._normalize_tool_dict_for_api(tool)
            return cls._normalize_tool_dict_for_api(cls._resolve_tool_entry(tool["id"], tool))
        raise ValueError(
            f"A tool must be a Tool, Model, ToolableMixin instance, a string id, or a dictionary, got {type(tool)}."
        )

    @staticmethod
    def _apply_stored_tool_fields(tool: Any, snapshot: dict) -> dict:
        """Back-fill a hydrated model tool's stored supplier/function/version.

        Only values ``as_tool()`` filled from a default (no vendor set, or a
        ``None``/empty function or version) are replaced; anything the caller set
        on the object wins.
        """
        stored = getattr(tool, "_agent_tool_stored_fields", None) or {}
        for key, value in stored.items():
            if key == "supplier":
                vendor = getattr(tool, "vendor", None)
                if not getattr(vendor, "code", None):
                    snapshot[key] = value
            elif snapshot.get(key) in (None, ""):
                snapshot[key] = value
        return snapshot

    @classmethod
    def _resolve_tool_entry(cls, tool_id: str, attach: Optional[dict] = None) -> dict:
        """Build a typed tool dict for ``tool_id`` from its ``as_tool()`` snapshot.

        Resolves the asset by id (Tool, then Model) so the entry carries the
        backend-required ``type`` and other snapshot fields, then overlays any
        extra keys from the caller-provided attach dict. Falls back to a bare
        ``{"id": tool_id}`` when the id can't be resolved — preserving the prior
        behavior offline.
        """
        snapshot = cls._resolve_tool_snapshot(tool_id)
        entry: dict = dict(snapshot) if snapshot else {}
        entry["id"] = tool_id
        if isinstance(attach, dict):
            for key, value in attach.items():
                if key != "id":
                    entry[key] = value
        return entry

    @classmethod
    def _resolve_tool_snapshot(cls, tool_id: str) -> Optional[dict]:
        """Return the ``as_tool()`` snapshot for ``tool_id``, or ``None``.

        Tries the ``Tool`` resource first, then ``Model`` (mirroring how the
        platform resolves an asset id). Any failure (no client context,
        unknown id, network error) yields ``None`` so normalization degrades
        gracefully instead of raising.
        """
        context = getattr(cls, "context", None)
        if context is None:
            return None
        for resource_name in ("Tool", "Model"):
            resource = getattr(context, resource_name, None)
            if resource is None:
                continue
            try:
                return dict(resource.get(tool_id).as_tool())
            except Exception:
                continue
        return None

    def _hydrate_files(self) -> None:
        """Rebind backend File records in ``self.files`` to a real, usable ``File``.

        ``self.files`` (the public field) holds real ``File`` objects after
        :meth:`__post_init__`, the same way ``self.tools`` holds ``Tool`` /
        ``Model`` objects — so a fetched agent's ``agent.files[0].name`` works
        without a re-fetch. ``_original_files`` mirrors it and is what
        :meth:`build_save_payload` and the dependency-validation helpers read.

        A dict entry (e.g. straight from a ``get()`` response — the ``files``
        field has a plain identity ``decoder``, so dataclasses_json never
        auto-decodes it into a ``File`` on its own) is hydrated through
        :meth:`File._from_data`. A caller-supplied ``File`` built off the
        unbound module class (``context is None``) is re-hydrated the same
        way *only if it already carries a resolvable id* — see
        :meth:`_hydrate_file_entry`. Best-effort and offline: a record that
        fails to hydrate is left as-is rather than breaking construction. A
        bare id string is left as-is too — there is no data to build a
        ``File`` from without a fetch.
        """
        context = getattr(self, "context", None)
        original_files = getattr(self, "_original_files", None)
        if context is None or not original_files:
            return
        self._original_files = [
            self._hydrate_file_entry(entry, context) if isinstance(entry, (dict, File)) else entry
            for entry in original_files
        ]
        self.files = list(self._original_files)

    @staticmethod
    def _hydrate_file_entry(entry: Union[dict, "File"], context: Any) -> Any:
        """Hydrate one backend File record into a bound ``File`` object (best-effort).

        Only entries that already carry a resolvable backend id are hydrated.
        An id-less dict/File — e.g. a still-unsaved ``File(source=...)`` the
        caller passed directly, or a dict missing both ``id`` and ``fileId`` —
        is left exactly as given. Hydrating it anyway would rebuild it through
        ``File._from_data``, which knows nothing about fields excluded from
        the wire shape (like ``source``), and silently produce a File that
        looks fetched-but-broken (``id=None``, ``is_temp=False``) instead of
        the valid unsaved reference it actually was (BUG).
        """
        if isinstance(entry, File) and entry.context is not None:
            return entry  # already bound to a context, e.g. a caller-supplied File
        if Agent._file_reference_id(entry) is None:
            return entry
        data = entry.to_dict() if isinstance(entry, File) else dict(entry)
        if not data.get("id"):
            data["id"] = data.get("fileId") or data.get("assetId")
        try:
            return context.File._from_data(data)
        except Exception:
            return entry

    def _hydrate_tools(self) -> None:
        """Convert plain tool dicts in ``self.tools`` into mutable objects.

        Runs from :meth:`__post_init__` (so it fires on ``get()``/``create``
        responses). Entries that are already ``Tool`` / ``Model`` /
        ``Integration`` objects, plain string ids, or unresolvable dicts are
        left untouched. Hydration is **offline**: the object's action inputs are
        reconstructed from the ``parameters`` snapshot embedded in the dict so
        reads and ``inputs[...] = value`` mutations do not require a network
        call. When the snapshot carries no parameters, the object is left to
        load its input specs lazily on first ``.actions`` access (matching a
        normal ``Tool.get``). Requires a client context; without one (e.g. an
        unbound ``Agent`` in unit tests) the raw entries are kept as-is.
        """
        context = getattr(self, "context", None)
        if context is None or not self.tools:
            return
        self.tools = [self._hydrate_tool_entry(entry, context) for entry in self.tools]

    def _hydrate_tool_entry(self, entry: Any, context: Any) -> Any:
        """Hydrate one ``tools`` entry into a Tool/Model object (best-effort)."""
        if not isinstance(entry, dict):
            return entry  # already a Tool/Model/Integration object or a string id
        tool_id = entry.get("id")
        if not tool_id:
            return entry

        parameters = entry.get("parameters")
        is_model = entry.get("type") == "model"
        try:
            if is_model:
                return self._build_model_tool(entry, context, parameters)
            return self._build_tool_tool(entry, context, parameters)
        except Exception:
            # Never let hydration break construction — fall back to the raw dict.
            return entry

    @staticmethod
    def _tool_entry_from_backend(entry: Any) -> Any:
        """Clean the ``timeout`` of a tool entry in an agent record from the backend.

        A stored value is not the caller's input, so one ``as_tool()`` would
        reject is logged and dropped instead of failing the agent's next save,
        and a numeric string is coerced, as the agent runtime accepts it.
        Caller-supplied tool dicts never pass through here; they are validated
        strictly when the agent is saved. A stored ``null`` means "unset" and
        is dropped, so it is not taken for a caller's ``"timeout": None``,
        which asks for the stored value to be cleared.
        """
        if not isinstance(entry, dict) or "timeout" not in entry:
            return entry
        raw = entry["timeout"]
        cleaned = dict(entry)
        if raw is None:
            del cleaned["timeout"]
            return cleaned
        try:
            cleaned["timeout"] = _validate_tool_timeout(float(raw) if isinstance(raw, str) else raw, warn=False)
        except (ValidationError, ValueError):
            logger.warning("Ignoring invalid stored timeout %r on tool %r.", raw, entry.get("id"))
            del cleaned["timeout"]
        return cleaned

    @staticmethod
    def _build_model_tool(entry: dict, context: Any, parameters: Any) -> Any:
        """Build a bound ``Model`` from a tool dict, seeding inputs from ``parameters``.

        ``parameters`` is the flat ``[{name, value, datatype, required, ...}]``
        list produced by ``Model.as_tool()``. It is turned into ``params`` so the
        rebuilt ``Model`` exposes working ``inputs`` (and ``as_tool()`` round-trips
        the current values offline).
        """
        from .model import Parameter

        params = []
        for param in parameters or []:
            if not isinstance(param, dict) or not param.get("name"):
                continue
            value = param.get("value")
            params.append(
                Parameter(
                    name=param["name"],
                    required=bool(param.get("required", False)),
                    data_type=param.get("datatype") or param.get("dataType"),
                    default_values=[value] if value is not None else [],
                )
            )
        model = context.Model(
            id=entry.get("id"),
            name=entry.get("name"),
            description=entry.get("description"),
            params=params or None,
        )
        model.timeout = model._platform_timeout = entry.get("timeout")
        model._clear_timeout = "timeout" in entry and entry["timeout"] is None
        model.context = context
        # The rebuilt Model has no vendor/function/version, so as_tool() would
        # re-save it with defaults. Remember what the backend stored (a plain
        # attribute, not a dataclass field) for _normalize_tool_for_api.
        model._agent_tool_stored_fields = {
            key: entry[key] for key in _MODEL_TOOL_STORED_FIELDS if entry.get(key) not in (None, "")
        }
        return model

    @staticmethod
    def _build_tool_tool(entry: dict, context: Any, parameters: Any) -> Any:
        """Build a bound ``Tool`` from a tool dict, seeding action inputs offline.

        ``parameters`` is the nested ``[{code, name, inputs: {code: {value, ...}}}]``
        list produced by ``Tool.as_tool()`` / ``Tool.get_parameters()``. When
        present, the tool's ``actions`` cache is pre-populated so mutations are
        offline; otherwise the tool loads its input specs lazily on first access.
        """
        from .actions import Action, Actions, Input, Inputs

        tool = context.Tool(
            id=entry.get("id"),
            name=entry.get("name"),
            description=entry.get("description"),
        )
        tool.timeout = tool._platform_timeout = entry.get("timeout")
        tool._clear_timeout = "timeout" in entry and entry["timeout"] is None
        tool.context = context

        actions_map: Dict[str, Action] = {}
        for action_def in parameters or []:
            if not isinstance(action_def, dict):
                continue
            action_name = action_def.get("name") or action_def.get("code")
            if not action_name:
                continue
            input_objs: Dict[str, Input] = {}
            for code, spec in (action_def.get("inputs") or {}).items():
                if not isinstance(spec, dict):
                    continue
                input_objs[code] = Input(
                    name=code,
                    required=bool(spec.get("required", False)),
                    type=spec.get("datatype") or spec.get("dataType"),
                    value=spec.get("value"),
                    description=spec.get("description", "") or "",
                )
            actions_map[action_name] = Action(
                name=action_name, description=action_def.get("description"), inputs=Inputs(input_objs)
            )

        if actions_map:
            # Pre-populate the ``actions`` cached_property so reads/mutations are
            # offline. Also scope allowed_actions so as_tool() serializes them.
            tool.__dict__["actions"] = Actions(actions_map)
            tool.allowed_actions = list(actions_map.keys())
        # The stored scope, not the snapshot's keys, is what the agent enables (ENG-4055).
        stored_actions = entry.get("actions")
        if isinstance(stored_actions, list) and stored_actions:
            tool.allowed_actions = list(stored_actions)
        return tool

    @staticmethod
    def _normalize_tool_dict_for_api(tool_dict: dict) -> dict:
        """Convert snake_case keys in a tool dict to the camelCase the API expects."""
        _KEY_MAP = {
            "asset_id": "assetId",
            "allow_multi": "allowMulti",
            "supports_variables": "supportsVariables",
        }
        result = {}
        for k, v in tool_dict.items():
            api_key = _KEY_MAP.get(k, k)
            if api_key == "parameters" and isinstance(v, list):
                # Snapshot from ``as_tool()`` -> list of full parameter
                # definitions (current input values included); normalize each
                # definition's keys to camelCase.
                result[api_key] = [Agent._normalize_parameter_for_api(p) for p in v]
            elif api_key == "timeout" and v is not None:
                # A plain dict entry skips ``as_tool()``, so validate it here too.
                result[api_key] = _validate_tool_timeout(v)
            else:
                result[api_key] = v
        return result

    @staticmethod
    def _normalize_parameter_for_api(param: dict) -> dict:
        """Convert snake_case keys in a parameter definition to camelCase for the API.

        Handles both flat Model parameters (top-level keys) and nested Tool
        parameters (keys inside the 'inputs' dict).
        """
        _KEY_MAP = {
            "allow_multi": "allowMulti",
            "supports_variables": "supportsVariables",
        }
        result = {}
        for k, v in param.items():
            api_key = _KEY_MAP.get(k, k)
            if k == "inputs" and isinstance(v, dict):
                result[api_key] = {
                    input_name: {_KEY_MAP.get(ik, ik): iv for ik, iv in input_val.items()}
                    for input_name, input_val in v.items()
                }
            else:
                result[api_key] = v
        return result

    @staticmethod
    def _input_values_for_api(inputs: Any) -> Dict[str, Any]:
        """Extract non-null model input values into a plain dict.

        A value equal to the model's catalog default keeps the camelCase name, which the
        agent engine ignores for ``topP``, ``topK`` and ``maxTokens``: only a value that
        differs from the default may alter how the agent runs. That includes a value set
        explicitly to the default and one restored by ``inputs.reset()``: both are still
        sent under the ignored name, so they have no effect.
        """
        if inputs is None:
            return {}

        if hasattr(inputs, "items"):
            raw = dict(inputs.items())
        else:
            raw = {key: value for key, value in vars(inputs).items() if not key.startswith("_")}

        names = {
            key: Agent._snake_to_camel(key)
            if Agent._is_catalog_default(inputs, key, value)
            else Agent._model_input_wire_name(key)
            for key, value in raw.items()
        }
        return {names[key]: value for key, value in raw.items() if value is not None}

    @staticmethod
    def _is_catalog_default(inputs: Any, key: str, value: Any) -> bool:
        """Whether *value* is the default the model's catalog entry gave this input."""
        from .actions import Inputs

        spec = inputs.get(key) if isinstance(inputs, Inputs) else None
        default = getattr(spec, "_default_value", None)
        return default is not None and value == default

    # The agent engine reads these three in snake_case only; a camelCase name is dropped there.
    _SNAKE_CASE_MODEL_INPUTS: ClassVar[Dict[str, str]] = {
        "topP": "top_p",
        "topK": "top_k",
        "maxTokens": "max_tokens",
    }

    @staticmethod
    def _model_input_wire_name(name: str) -> str:
        """The name an agent's model input is sent under: camelCase but for the ones the engine reads in snake_case."""
        camel = Agent._snake_to_camel(name)
        return Agent._SNAKE_CASE_MODEL_INPUTS.get(camel, camel)

    @staticmethod
    def _snake_to_camel(name: str) -> str:
        """Convert reasoning_effort -> reasoningEffort."""
        if "_" not in name:
            return name

        parts = name.split("_")
        return parts[0] + "".join(part[:1].upper() + part[1:] for part in parts[1:])

    @staticmethod
    def _params_dict_to_namevalue_list(params: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Convert ``{key: value}`` to the platform's ``[{name, value}]`` list shape.

        The backend uses ``NameValue[]`` rather than a free-form dict so model
        parameters fit cleanly into the GraphQL schema without hard-coding
        per-parameter field names.
        """
        return [{"name": k, "value": v} for k, v in params.items()]

    @classmethod
    def _extract_role_parameters(cls, ref: Union[str, Dict[str, Any], "Model", None]) -> Optional[List[Dict[str, Any]]]:
        """Pull a role ref's parameters out as a ``[{name, value}]`` list.

        Accepts the user-facing shapes ``str`` / ``dict({id, parameters})`` /
        ``Model``. Returns ``None`` when no parameters are set.
        """
        if ref is None or isinstance(ref, str):
            return None
        if isinstance(ref, dict):
            params = ref.get("parameters")
            if not params:
                return None
            if isinstance(params, list):
                return params  # already in NameValue shape
            if isinstance(params, dict):
                return cls._params_dict_to_namevalue_list(params)
            return None
        if isinstance(ref, Model):
            params = cls._input_values_for_api(getattr(ref, "inputs", None))
            if not params:
                return None
            return cls._params_dict_to_namevalue_list(params)
        return None

    @classmethod
    def _role_ref_to_save_manifest(cls, ref: Union[str, Dict[str, Any], "Model"]) -> Dict[str, Any]:
        """Build the V2 ``AgentModelInput`` shape: ``{id, parameters?: [{name, value}]}``."""
        if isinstance(ref, str):
            return {"id": ref}
        if isinstance(ref, dict):
            manifest: Dict[str, Any] = {"id": ref.get("id")}
            params = cls._extract_role_parameters(ref)
            if params:
                manifest["parameters"] = params
            return manifest
        if isinstance(ref, Model):
            manifest = {"id": ref.id}
            params = cls._extract_role_parameters(ref)
            if params:
                manifest["parameters"] = params
            return manifest
        raise TypeError(f"LLM ref must be a string id, dict, or Model, got {type(ref)}")

    @classmethod
    def _llm_ref_to_manifest(cls, ref: Union[str, Dict[str, Any], "Model"]) -> Dict[str, Any]:
        """Back-compat alias for :meth:`_role_ref_to_save_manifest`."""
        return cls._role_ref_to_save_manifest(ref)

    @classmethod
    def _role_model_ref_to_manifest(cls, ref: RoleModelRef) -> Dict[str, Any]:
        """Back-compat alias for :meth:`_role_ref_to_save_manifest`."""
        return cls._role_ref_to_save_manifest(ref)

    # Legacy top-level role keys to strip from any payload we emit. Lived on
    # earlier SDK versions; kept here so a stale serializer can't leak them
    # into either build_save_payload or build_run_payload output.
    _LEGACY_ROLE_KEYS: ClassVar[Tuple[str, ...]] = (
        "llmId",
        "supervisorId",
        "plannerId",
        "responseGeneratorId",
    )

    def _apply_llm_fields_to_save_payload(self, payload: Dict[str, Any]) -> None:
        """Populate the V2 save shape: nested ``model``/``supervisor``/``planner``/``responder``.

        Each entry is ``{id, parameters?: [{name, value}]}`` (matches backend
        ``AgentModelInput``). Driven by the module-level ``_ROLES`` table.

        A role whose value is still the SDK class default is omitted when the
        response that hydrated this agent did not carry that key and the caller
        never assigned it: sending it would write an SDK default (e.g.
        ``DEFAULT_LLM``) over whatever the platform actually has (BUG-1093).
        Creates are unaffected — a locally built Agent has no recorded server
        fields, so nothing is suppressed.
        """
        explicit = getattr(self, "_explicit_roles", None) or frozenset()
        for spec in _ROLES:
            ref = getattr(self, spec.attr, None)
            if ref is None:
                payload.pop(spec.save_key, None)
                continue
            if (
                spec.attr not in explicit
                and self._is_at_field_default(spec.attr)
                and self._server_omitted(spec.save_key)
            ):
                payload.pop(spec.save_key, None)
                continue
            payload[spec.save_key] = self._role_ref_to_save_manifest(ref)
        for k in self._LEGACY_ROLE_KEYS:
            payload.pop(k, None)

    def _apply_llm_fields_to_run_payload(self, payload: Dict[str, Any]) -> None:
        """Populate the V2 run shape: top-level ``modelParameters: {llm, supervisor, planner, responder}``.

        Each role's parameters are emitted only when set. The backend uses
        these as run-time overrides on top of persisted ``modelParameters``;
        IDs are not overridable at run time (they come from the saved agent).
        Driven by the module-level ``_ROLES`` table.
        """
        model_parameters: Dict[str, Any] = {}
        for spec in _ROLES:
            params = self._extract_role_parameters(getattr(self, spec.attr, None))
            if params:
                model_parameters[spec.run_key] = params
        if model_parameters:
            payload["modelParameters"] = model_parameters
        else:
            payload.pop("modelParameters", None)
        for k in self._LEGACY_ROLE_KEYS:
            payload.pop(k, None)

    def _validate_graph_inspectors(self) -> None:
        """Reject an ``InspectorNode`` whose ``inspector_type`` names no inspector declared on this Agent.

        The engine resolves the node by that name among ``agent.inspectors`` at run time, so an undeclared name
        would otherwise fail every run that reaches the node.
        """
        declared = set()
        for inspector in self.inspectors or []:
            if isinstance(inspector, str):
                declared.add(inspector)
            elif isinstance(inspector, dict):
                declared.add(inspector.get("name") or inspector.get("presetId") or inspector.get("preset_id"))
            else:
                declared.add(getattr(inspector, "name", None))
        declared.discard(None)
        for node in self.graph.nodes:
            if isinstance(node, InspectorNode) and node.inspector_type not in declared:
                listed = ", ".join(sorted(declared)) if declared else "none"
                raise ValidationError(
                    f"InspectorNode '{node.id}' names inspector '{node.inspector_type}', which is not declared on "
                    f"this Agent (declared: {listed}). Add an Inspector named '{node.inspector_type}' to "
                    "agent.inspectors; give it targets=[] to run it only at this node."
                )

    def _apply_llm_fields_to_payload(self, payload: Dict[str, Any]) -> None:
        """Back-compat shim — preserves the old ``build_save_payload`` call site."""
        self._apply_llm_fields_to_save_payload(payload)

    @property
    def llm_id(self) -> str:
        """Return main LLM id whether llm is a string or Model."""
        if isinstance(self.llm, str):
            return self.llm
        if isinstance(self.llm, Model):
            return self.llm.id
        raise TypeError(f"LLM must be a string id or Model, got {type(self.llm)}")

    def build_save_payload(self, **kwargs: Any) -> dict:
        """Build the payload for the save action."""
        self._sync_file_references()
        self._sync_skill_references()
        self._sync_agent_references()
        # Import Inspector from v2 module
        from .inspector import Inspector

        # Pre-serialize inspectors before to_dict() to avoid dataclass_json issues
        serialized_inspectors = self.inspectors
        if self.inspectors:
            serialized_inspectors = []
            for inspector in self.inspectors:
                if isinstance(inspector, Inspector):
                    serialized_inspectors.append(inspector.to_dict())
                elif isinstance(inspector, dict):
                    serialized_inspectors.append(inspector)
                else:
                    raise ValueError(f"Inspector must be Inspector or dict, got {type(inspector)}")

        # Pre-serialize inspector_targets to strings
        serialized_targets = self.inspector_targets
        if self.inspector_targets:
            serialized_targets = [
                target if isinstance(target, str) else str(target) for target in self.inspector_targets
            ]

        # Null out tools and files before to_dict(): dataclass_json would otherwise
        # recurse into Tool/Model/File objects (which raise on their ``context``
        # descriptor). The real payloads are rebuilt from ``self.tools`` /
        # ``self._original_files`` below. The overrides go on a shallow copy, never
        # on ``self``, so a concurrent reader or a failing to_dict() cannot leave
        # the agent with emptied fields (BUG-2553).
        payload = self._serialization_view(
            inspectors=serialized_inspectors,
            inspector_targets=serialized_targets,
            tools=[],
            files=[],
        ).to_dict()

        # Budget is the single source of truth for the persisted iteration cap.
        # Drop the deprecated standalone ``maxIterations`` and emit the persisted
        # ``budget`` (camelCase) only when it carries at least one cap. (The
        # ``budget`` field is ``exclude=lambda v: True`` so ``to_dict()`` never
        # emits it — we build the wire shape explicitly below.)
        payload.pop("maxIterations", None)
        # The public to_dict() now carries the budget too; rebuild it here.
        payload.pop("budget", None)
        budget = getattr(self, "budget", None)
        normalized_budget = self._normalize_budget(budget) if budget is not None else {}
        if normalized_budget:
            payload["budget"] = normalized_budget
            # Covers in-place edits (``agent.budget.max_cost = 5``) too.
            self._budget_ever_configured = True
        elif getattr(self, "_budget_ever_configured", False):
            # A budget that was set (or fetched) and is now cleared must still be
            # sent, as an explicit empty budget, or a merging backend keeps the
            # old cap. Mirrors ``_files_ever_configured`` below.
            payload["budget"] = {}

        # ``to_dict()`` carries the speed settings that are set. One that was set (or
        # fetched) and is now None is sent as null: left out, the backend keeps it.
        for name in getattr(self, "_speed_ever_configured", ()):
            payload.setdefault(_SPEED_KEYS[name], None)

        # Convert {{var}} to {var} in instructions and description for backend compatibility (v1 format)
        # User writes: {{language}} → Backend receives: {language}
        if payload.get("instructions"):
            payload["instructions"] = re.sub(r"\{\{(\w+)\}\}", r"{\1}", payload["instructions"])
        if payload.get("description"):
            payload["description"] = re.sub(r"\{\{(\w+)\}\}", r"{\1}", payload["description"])

        # Convert tools intelligently based on their type
        converted_assets = []
        if self.tools:
            for tool in self.tools:
                converted_assets.append(self._normalize_tool_for_api(tool))

        # Update the payload with converted assets
        payload["tools"] = converted_assets

        self._apply_llm_fields_to_payload(payload)

        if self.graph is not None:
            strategy = self.strategy or StaticGraphStrategy()
            payload["graphVersion"] = self.graph_version or "1"
            payload["graph"] = self.graph.to_dict()
            self._validate_graph_inspectors()
            payload["strategy"] = strategy.to_dict()
            if strategy.budget and payload.get("budget"):
                warnings.warn(
                    "Both agent.budget and agent.strategy.budget are set; they are sent as separate caps. "
                    "Set only one so it is clear which limit applies to the graph run.",
                    UserWarning,
                    stacklevel=2,
                )
        else:
            payload.pop("graphVersion", None)
            payload.pop("graph", None)
            payload.pop("strategy", None)

        # Convert agents to API format, resolving IDs from original objects.
        # Always set the key from the synced roster so an emptied team sends
        # ``agents: []`` (a plain agent already serializes ``agents: []``).
        converted_agents = []
        for agent in getattr(self, "_original_agents", None) or []:
            agent_id = self._agent_reference_id(agent)
            if not agent_id:
                raise ValueError("All agents must be saved before saving the team agent.")
            # A fetched member keeps the inspectors the backend stored for it.
            member_inspectors = list(agent.get("inspectors") or []) if isinstance(agent, dict) else []
            converted_agents.append({"id": agent_id, "inspectors": member_inspectors})
        payload["agents"] = converted_agents

        # Convert skills to API format. Skills follow the same wire design as
        # tools: each is sent as an object (via as_tool()), never a bare id.
        if getattr(self, "_skills_ever_configured", False):
            converted_skills = []
            for skill in getattr(self, "_original_skills", []) or []:
                if isinstance(skill, ToolableMixin):
                    skill_dict = skill.as_tool()
                elif isinstance(skill, dict):
                    skill_dict = skill
                elif isinstance(skill, str):
                    skill_dict = {"id": skill, "type": "skill", "asset_id": skill}
                else:
                    raise ValueError("A skill must be a Skill instance, a dict, or a skill id string.")
                if not skill_dict.get("id"):
                    raise ValueError("All skills must be saved before saving the agent.")
                converted_skills.append(self._normalize_tool_dict_for_api(skill_dict))
            payload["skills"] = converted_skills
        else:
            payload.pop("skills", None)

        # Persistent Agent files are references to already-saved File assets.
        # Never upload them here and never reinterpret them as run attachments.
        # Use _files_ever_configured, not _original_files truthiness, so a fully-cleared list still sends [].
        if getattr(self, "_files_ever_configured", False):
            converted_files = []
            for file in self._original_files:
                if isinstance(file, File):
                    file_id = file.id
                    name = file.name
                    description = file.description
                elif isinstance(file, dict):
                    file_id = file.get("id") or file.get("fileId")
                    name = file.get("name")
                    description = file.get("description")
                elif isinstance(file, str):
                    file_id = file
                    name = None
                    description = None
                else:
                    raise ValueError("An agent file must be a File instance, a dict, or a File id string.")
                if not file_id:
                    raise ValueError("All files must be saved before saving the agent.")
                item = {"id": file_id}
                if name:
                    item["name"] = name
                if description:
                    item["description"] = description
                converted_files.append(item)
            payload["files"] = converted_files
        else:
            payload.pop("files", None)

        # Persist expected_output server-side so fetched agents and runs that
        # don't pass executionParams.expectedOutput (the backend falls back to
        # the stored value) keep the JSON contract. Encoded exactly as the run
        # paths encode it: a Pydantic instance or a dict stored as an object came
        # back to the engine as a Python repr rather than JSON.
        if "expectedOutput" in payload:
            payload["expectedOutput"] = expected_output_to_wire(payload["expectedOutput"])

        return payload

    def build_run_payload(self, **kwargs: Unpack[AgentRunParams]) -> dict:
        """Build the payload for the run action.

        SDK-control kwargs (``_RUN_CONTROL_KEYS``: retries/timeouts, the
        ``progress_*`` display trio, ``api_key`` / ``resource_path``, and the
        header-only run metadata) are dropped up front. The run path already
        filters them via ``_payload_kwargs_for_run``; repeating it here means the
        catch-all snake_case→camelCase forwarder below cannot put them on the
        wire even when this builder is called directly (BUG-1091).
        """
        kwargs = {k: v for k, v in kwargs.items() if k not in self._RUN_CONTROL_KEYS}

        # Extract execution_params if provided, otherwise use defaults
        # ``or {}``: the parameter is typed Optional, so an explicit None means "none".
        execution_params = kwargs.pop("execution_params", None) or {}

        # Normalize snake_case keys to camelCase for the API
        execution_params = {self._EXEC_PARAMS_MAP.get(k, k): v for k, v in execution_params.items()}
        for key, attr in _ENUM_EXEC_PARAMS.items():
            if execution_params.get(key) is not None and not isinstance(execution_params[key], WireValue):
                execution_params[key] = coerce_enum(execution_params[key], _ENUM_FIELDS[attr], label=attr).value
        # Only the speed settings the caller passed for this run. The saved ones reach
        # the engine with the agent; a run value wins over them, so copying this
        # object's values here would undo a change saved elsewhere.
        execution_params = run_params_to_wire(execution_params)

        # Set default values for execution_params if not provided.
        # No ``maxIterations`` default: the iteration cap now travels inside
        # ``executionParams.budget`` and the backend supplies its own default.
        # No ``maxTime`` default either: the backend ranks ``maxTime`` above
        # ``budget.maxDurationSeconds``, so a default here silently replaced the
        # agent's, the session's and the run's duration cap. Left out, the
        # backend resolves it from those and falls back to its own default.
        defaults = {
            "outputFormat": self.output_format,
            "maxTokens": getattr(self, "max_tokens", 2048),
            "contextOverflowStrategy": getattr(self, "context_overflow_strategy", None),
        }

        for k, v in defaults.items():
            execution_params.setdefault(k, v)

        # Use agent's expected_output if none provided in execution_params
        if "expectedOutput" not in execution_params:
            execution_params["expectedOutput"] = self.expected_output

        expected_output = execution_params["expectedOutput"]

        # The backend rejects any non-string executionParams.expectedOutput with a 400
        # ("executionParams.expectedOutput must be a string"), so everything but a
        # string or None is JSON-encoded -- by the same helper ``build_save_payload``
        # and session runs use, so the three paths cannot drift apart again.
        if execution_params.get("outputFormat") in ["text", "markdown"] and expected_output == "":
            # For non-JSON formats, don't send empty string expected_output
            execution_params["expectedOutput"] = None
        else:
            execution_params["expectedOutput"] = expected_output_to_wire(expected_output)

        # Run-time budget: the agent's current ``budget`` state travels inside
        # ``executionParams.budget`` (the backend merges it field-by-field over the
        # persisted default). Set the key only when the budget carries at least one
        # cap; an empty budget must leave the payload unchanged. ``budget`` is no
        # longer a run kwarg — drop any stray one so it can't leak to the payload.
        kwargs.pop("budget", None)
        # ``getattr`` (not ``self.budget``) mirrors the defensive reads above so a
        # test-constructed agent (``Agent.__new__`` bypassing ``__init__``) still
        # works; a missing/None budget is treated as an empty one.
        # The caller's own ``execution_params["budget"]`` is merged over it field by
        # field: a cap the caller sets for this run wins, the others come from the agent.
        run_budget = execution_params.pop("budget", None)
        budget = self._merge_run_budget(
            self._normalize_budget(getattr(self, "budget", None) or Budget()),
            run_budget,
            stacklevel=_caller_stacklevel() if run_budget is not None else 1,
        )

        # Deprecated run-time ``max_iterations`` exec param: fold into the run-time
        # budget (the budget wins on conflict) and stop emitting a standalone
        # ``executionParams.maxIterations``. ``max_iterations`` is not in
        # ``_EXEC_PARAMS_MAP``, so a snake_case key passes through unmapped — accept
        # both spellings here (mirrors ExecutionConfig.to_api_dict in session.py).
        deprecated_iterations = execution_params.pop("maxIterations", None)
        if deprecated_iterations is None:
            deprecated_iterations = execution_params.pop("max_iterations", None)
        if deprecated_iterations is not None:
            # Point past the SDK run plumbing (build_run_payload ->
            # _post_and_handle_run -> _submit_with_retries ->
            # RunnableResourceMixin.run -> Agent.run, plus any decorator
            # wrappers) to the user's agent.run(...) call site. Computed rather
            # than hard-coded, so a frame added to that chain cannot silently
            # re-attribute the warning to SDK code. The conflict warning (below)
            # is emitted from this same frame, so it shares the stacklevel.
            stacklevel = _caller_stacklevel()
            warnings.warn(
                "Execution param 'max_iterations' is deprecated; set agent.budget.max_iterations instead. "
                "It will be removed in a future release.",
                DeprecationWarning,
                stacklevel=stacklevel,
            )
            normalized_budget, conflicted = self._fold_iter_into_budget(budget, deprecated_iterations)
            if conflicted:
                warnings.warn(self._BUDGET_ITER_CONFLICT_MSG, UserWarning, stacklevel=stacklevel)
        else:
            normalized_budget = self._normalize_budget(budget)

        if normalized_budget:
            execution_params["budget"] = normalized_budget

        # Handle run_response_generation with default value of False
        run_response_generation = kwargs.pop("run_response_generation", False)

        # Process variables for instruction/description placeholders (sent to backend for substitution)
        variables = kwargs.pop("variables", None) or {}
        query = kwargs.pop("query", None)

        # Multimodal attachments on the non-session run path: resolve them to
        # ``{url, name, type, mimeType}`` descriptors (uploading any local paths)
        # and send them as a structured ``attachments`` field — the same shape
        # the agent worker consumes. Popped here so they aren't forwarded raw by
        # the generic kwargs loop below.
        attachments = kwargs.pop("attachments", None)
        files = kwargs.pop("files", None)

        # Build input_data dict with query and variables
        if query is not None:
            if isinstance(query, dict):
                input_data = query.copy()
            else:
                input_data = {"input": query}

            # Add all provided variables to input_data for backend processing (same as v1)
            # User provides: {"persona": "good"} → Backend receives: {"persona": "good"}
            # Backend will substitute {{persona}} placeholders in instructions/description
            input_data.update(variables)

            # Use the processed input_data as query
            query = input_data

        # Build the payload according to Swagger specification
        payload = {
            "id": self.id,
            "executionParams": execution_params,
            "runResponseGeneration": run_response_generation,
            # Client run metadata: userAgent plus locale/IP/coordinate fields from a
            # once-per-process ipinfo.io lookup. Disclosed in docs/run-metadata.md.
            "metaData": build_run_metadata(),
        }

        # Add query back if present
        if query is not None:
            payload["query"] = query
        if attachments or files:
            from .session import resolve_attachments

            payload["attachments"] = resolve_attachments(
                self.context, attachments, files, error_label=f"agent '{self.id}'"
            )
        # Translate remaining snake_case kwargs to camelCase for the API
        for key, value in kwargs.items():
            if value is not None:
                api_key = self._SNAKE_TO_CAMEL.get(key, key)
                payload[api_key] = value

        # Send the agent's current per-tool parameter state as an ephemeral
        # run-time override. Mutating ``agent.tools[i].actions[...].inputs[...]``
        # and calling ``run()`` forwards those values without persisting them
        # (the backend merges by tool id). Only tools that carry parameter
        # values are included, so the common no-override case stays lightweight.
        tool_overrides = self._build_tool_overrides()
        if tool_overrides:
            payload["tools"] = tool_overrides

        self._apply_llm_fields_to_run_payload(payload)
        return payload

    def _build_tool_overrides(self) -> List[dict]:
        """Serialize ``self.tools`` into run-time per-tool parameter overrides.

        Reads each tool object's *current* action-input values **offline** and
        emits the ``[{id, parameters: [{name, value}]}]`` shape the backend
        merges by tool id. Only tools that carry at least one set value are
        emitted, so runs without overrides stay lightweight; bare string ids and
        attach-only dicts are skipped.
        """
        overrides: List[dict] = []
        for tool in getattr(self, "tools", None) or []:
            if not isinstance(tool, ToolableMixin):
                continue
            tool_id = getattr(tool, "id", None)
            if not tool_id:
                continue
            values = self._current_tool_parameters(tool)
            if values:
                overrides.append(
                    {
                        "id": tool_id,
                        "parameters": self._params_dict_to_namevalue_list(values),
                    }
                )
        return overrides

    @staticmethod
    def _current_tool_parameters(tool: Any) -> Dict[str, Any]:
        """Read a tool object's current, non-null input values as ``{name: value}``.

        Fully offline — only inspects input collections that are already
        materialized (a Model's single ``inputs``, or the actions a caller has
        touched on a Tool), so it never triggers a lazy spec fetch.
        """
        values: Dict[str, Any] = {}

        # Model-style: a single ``inputs`` collection (Tools raise on ``.inputs``).
        try:
            inputs = tool.inputs
        except Exception:
            inputs = None
        if inputs is not None and hasattr(inputs, "items"):
            for name, value in inputs.items():
                if value is not None:
                    values[name] = value
            return values

        # Tool-style: gather values from already-materialized actions.
        actions = getattr(tool, "actions", None)
        materialized = getattr(actions, "_actions", None)
        if isinstance(materialized, dict):
            for action in materialized.values():
                action_inputs = getattr(action, "_inputs", None)
                if action_inputs is None or not hasattr(action_inputs, "items"):
                    continue
                for name, value in action_inputs.items():
                    if value is not None:
                        values[name] = value
        return values

    # Per-run kwargs that map onto ``ExecutionConfig`` fields. ``budget`` is
    # intentionally absent: it is not a run kwarg (``build_run_payload`` pops any
    # stray one) and reaches the session via the agent's own budget instead.
    _SESSION_EXECUTION_OVERRIDES: ClassVar[tuple] = (
        "execution_params",
        "criteria",
        "evolve",
        "identifier",
        "run_response_generation",
    )

    def _budget_for_session(self, session_budget: Optional["Budget"]) -> Optional["Budget"]:
        """Fill unset session budget caps from ``self.budget``; session values win.

        A session's stored cap is an explicit, persisted ceiling: the agent's own
        budget may only fill slots the session leaves unset, never widen or
        replace one.

        Returns *session_budget* itself (identity, so the caller can tell nothing
        changed) when the agent has no budget or contributes no new cap.
        """
        agent_budget = getattr(self, "budget", None)
        if agent_budget is None:
            return session_budget
        fields = ("max_cost", "max_duration_seconds", "max_iterations")
        if session_budget is None:
            has_cap = any(getattr(agent_budget, name, None) is not None for name in fields)
            # Copy, never alias: ``agent.budget`` is documented as mutated in
            # place (``agent.budget.max_cost = ...``), so handing the same object
            # to the session would let a later agent-side edit silently rewrite
            # the session's persisted cap.
            return replace(agent_budget) if has_cap else None
        filled = {
            name: getattr(agent_budget, name, None)
            for name in fields
            if getattr(session_budget, name, None) is None and getattr(agent_budget, name, None) is not None
        }
        return replace(session_budget, **filled) if filled else session_budget

    def _apply_run_overrides_to_session(self, session: "Session", kwargs: Dict[str, Any]) -> None:
        """Apply per-run execution overrides onto a session.

        When a caller runs within a ``session`` but also passes
        per-run execution kwargs (``execution_params`` / ``criteria`` /
        ``evolve`` / ``identifier`` / ``run_response_generation``), those
        overrides would otherwise be silently dropped — the run would
        execute with whatever ``executionConfig`` the session was created
        with. Here we merge the supplied overrides onto the session's
        stored config (fields not overridden are preserved) and, when the
        result differs from what's stored, persist it so the overrides
        take effect.

        The agent's own ``budget`` applies on this path too (it already does on
        the direct run path), but only fills caps the session leaves unset.

        We warn because this mutates the session's ``executionConfig`` for
        every subsequent message in the session, not just this run.
        """
        from .session import EXECUTION_PARAMS_MAP, ExecutionConfig

        provided = {key: kwargs[key] for key in self._SESSION_EXECUTION_OVERRIDES if kwargs.get(key) is not None}

        current = ExecutionConfig.coerce(session.execution_config)

        # ``execution_params`` is one field, so ``replace`` below would swap the
        # stored dict for the run's wholesale and drop every key the run did not
        # repeat (e.g. outputFormat / expectedOutput). Merge it key by key, the
        # run winning, with both spellings of a key collapsed to the wire one.
        # The deprecated ``max_iterations`` is not in the map but is accepted in
        # both spellings (``to_api_dict`` folds it into the budget), so add it.
        key_map = {**EXECUTION_PARAMS_MAP, "max_iterations": "maxIterations"}
        stored_params = current.execution_params if current is not None else None
        if isinstance(stored_params, dict) and isinstance(provided.get("execution_params"), dict):
            provided["execution_params"] = {
                key_map.get(k, k): v
                for params in (stored_params, provided["execution_params"])
                for k, v in params.items()
            }

        # A run budget goes into the session's one ``budget``, field by field. Left
        # inside ``execution_params`` it would be a second copy: a later override
        # that sets another cap would drop it and bring the older value back.
        params = provided.get("execution_params")
        if isinstance(params, dict) and params.get("budget") is not None:
            caps = self._normalize_budget(current.budget) if current is not None and current.budget is not None else {}
            if isinstance(stored_params, dict):
                caps = self._merge_run_budget(caps, stored_params.get("budget"), stacklevel=1)
            caps = self._merge_run_budget(caps, params["budget"], stacklevel=_caller_stacklevel())
            provided["execution_params"] = {k: v for k, v in params.items() if k != "budget"}
            provided["budget"] = self._coerce_budget(caps)

        # Rebuild *from the stored config*, never from an enumerated field list:
        # a hardcoded ``base`` dict omitted ``budget``, so every session run with
        # any override silently deleted the session's persisted spend cap — and
        # the same trap would reopen for any field added to ExecutionConfig
        # (BUG-1091).
        merged = replace(current, **provided) if current is not None else ExecutionConfig(**provided)

        seeded = self._budget_for_session(merged.budget)
        budget_seeded = seeded is not merged.budget
        if budget_seeded:
            merged = replace(merged, budget=seeded)

        # Nothing to apply: keep today's semantics that a plain session run (no
        # overrides, no cap the agent can contribute) performs no write.
        if not provided and not budget_seeded:
            return
        if current is not None and merged.to_api_dict() == current.to_api_dict():
            return

        changed = sorted(provided) + (["budget (from agent.budget)"] if budget_seeded else [])
        warnings.warn(
            f"Per-run execution overrides ({', '.join(changed)}) were "
            f"passed alongside session '{session.id}'. Updating the session's "
            f"stored executionConfig so the overrides take effect; this also "
            f"applies to every subsequent message in this session.",
            UserWarning,
            stacklevel=3,
        )
        session.execution_config = merged
        session.save()

    _LEGACY_ONLY_RUN_KWARGS: ClassVar[tuple] = (
        "tasks",
        "prompt",
        "inspectors",
        "history",
        "variables",
    )

    def _resolve_session(self, session: Any) -> "Session":
        """Resolve the ``session=`` run argument to a bound :class:`Session`.

        Accepts a :class:`~aixplain.v2.session.Session` instance (bound to this
        agent's context if it isn't already) or a session id string (fetched via
        ``Session.get``). Any other type is a ``TypeError``.
        """
        from .session import Session

        if isinstance(session, Session):
            if getattr(session, "context", None) is None:
                session.context = self.context
            return session
        if isinstance(session, str):
            return self.context.Session.get(session)
        raise TypeError(f"session must be a Session instance or a session id string, got {type(session).__name__}")

    def _submit_session_message(
        self, session: Any, kwargs: Dict[str, Any]
    ) -> Tuple[Optional[AgentRunResult], Optional["Session"], Optional["SessionMessage"]]:
        """Post the user message that starts a session run, without awaiting the run.

        The same ``before_run`` guard as the direct path runs first (after cheap
        argument validation): it validates dependencies, auto-saves a modified
        draft, and refuses an onboarded agent with unsaved edits, so no session
        message is posted for a stale configuration.

        Args:
            session: The ``Session`` or session id given by the caller.
            kwargs: The run kwargs, without ``session``.

        Returns:
            ``(early_result, None, None)`` when ``before_run`` returned a result,
            else ``(None, session, user_message)``. The message always has a
            ``request_id``.
        """
        offending = [k for k in self._LEGACY_ONLY_RUN_KWARGS if kwargs.get(k) is not None]
        if offending:
            raise ValueError(
                f"session=… runs do not support legacy run kwargs: {offending}. Drop them or run without a session."
            )

        query = kwargs.get("query")
        attachments = kwargs.get("attachments")
        files = kwargs.get("files")
        # The query is optional when attachments carry the turn's input (e.g. an
        # audio clip that is itself the prompt); otherwise a text query is required.
        if query is None and not (attachments or files):
            raise ValueError("A session run requires a query or attachments.")
        if query is not None and not isinstance(query, str):
            raise ValueError("session=… only supports string queries.")
        query = query or ""

        # Same guard as the direct (non-session) path. ``before_run`` does not
        # read or mutate kwargs, so query/attachments/overrides stay available.
        early_result = self.before_run(**kwargs)
        if early_result is not None:
            return early_result, None, None

        session = self._resolve_session(session)
        self._apply_run_overrides_to_session(session, kwargs)

        # The agent's current per-tool parameter state (set by mutating
        # ``agent.tools[i].actions[...].inputs[...]``) becomes the per-message
        # override for this run, matching the single-shot run path.
        message_tools = self._build_tool_overrides() or None

        # The message POST is this path's submission, so ``run_retries`` re-sends
        # it on the same 429/5xx responses ``run()`` re-submits; a transport
        # error is never re-sent, since the message may have reached the backend.
        timeout = _caller_timeout_seconds(kwargs)
        start = time.time()

        def post_message() -> Any:
            # Like ``_submit_with_retries``: no attempt starts once the caller's
            # ``timeout`` is spent, so ``run_retries`` cannot multiply it (BUG-1462).
            if timeout is not None and time.time() - start >= timeout:
                raise TimeoutError(f"Operation timed out after {timeout} seconds")
            return session.add_message(
                role="user",
                content=query,
                attachments=attachments,
                files=files,
                tools=message_tools,
            )

        user_msg = self._retry_submission(post_message, kwargs)
        if not user_msg.request_id:
            raise ValueError(
                f"Backend did not return a requestId on the user message for "
                f"session '{session.id}'; cannot poll the agent run result."
            )
        return None, session, user_msg

    def _run_with_session(self, session: Any, **kwargs: Any) -> AgentRunResult:
        """Run the agent within a session, awaiting the triggered run.

        Flow:
        1. Resolve ``session`` (a Session object or id) to a bound Session and
           merge any per-run execution overrides onto its ``executionConfig``.
        2. POST a ``role="user"`` message via ``session.add_message`` — this
           triggers the agent run on the backend with the session's
           ``executionConfig``. Any ``attachments`` / ``files`` passed to
           ``run`` are forwarded onto the user message so the agent receives
           them (uploaded and attached by ``add_message``).
        3. Pull the agent run's ``requestId`` off the user message and hand it to
           ``self.sync_poll`` (the ``/sdk/agents/{request_id}/result`` endpoint),
           which returns a fully populated ``AgentRunResult`` including
           ``data.steps``, ``execution_stats``, ``used_credits``, and ``run_time``.

        We don't poll session messages for the assistant reply — the run result
        endpoint is fully populated for the run the user message triggered.

        Steps 1 and 2 are in :meth:`_submit_session_message`, which ``run_async``
        shares.
        """
        early_result, session, user_msg = self._submit_session_message(session, kwargs)
        if early_result is not None:
            return early_result

        # Same progress-display ownership as the direct path: sync_poll calls
        # self.on_poll(...) on every iteration, which forwards to the tracker.
        tracker = self._start_progress_tracker(kwargs)
        try:
            result = self.sync_poll(
                user_msg.request_id,
                timeout=self._default_poll_timeout(kwargs, getattr(session, "execution_config", None)),
                wait_time=kwargs["wait_time"] if kwargs.get("wait_time") is not None else 0.5,
                _progress_tracker=tracker,
            )
        except TimeoutError as timeout_exc:
            # The run keeps going server-side; hand back its id.
            if tracker is not None:
                tracker.stop()
            if timeout_exc.request_id is None:
                timeout_exc.request_id = user_msg.request_id
            raise
        except BaseException:
            if tracker is not None:
                tracker.stop()
            raise
        self._finish_progress_tracker(tracker, result)

        # The /sdk/agents/{id}/result response doesn't always echo back
        # identifiers at the top level — back-fill from what we know locally so
        # result.session_id / result.request_id are not None for session callers.
        if not result.session_id:
            result.session_id = session.id
        if result.data is not None and getattr(result.data, "session_id", None) in (None, ""):
            result.data.session_id = session.id
        if not result.request_id:
            result.request_id = user_msg.request_id
        result._context = self.context
        return result


# ``@dataclass_json`` injects its own ``from_dict`` onto the class, which would
# clobber any ``from_dict`` defined in the class body. So we wrap the injected
# decoder here (after decoration) to silently fold a legacy top-level
# ``maxIterations`` into ``budget`` before decoding — keeping deserialization
# warning-free while the explicit ``Agent(max_iterations=...)`` constructor path
# still warns via ``__post_init__``.
_dataclass_json_agent_from_dict = Agent.from_dict.__func__


def _hydrate_builtin_tools(kvs: Any) -> Any:
    """Prepare a fetched ``builtinTools`` before dataclasses-json decodes it.

    A scalar is wrapped in a list: the ``List`` decoder runs ahead of ``__init__``,
    so it would turn a ``"file"`` into ``["f", "i", "l", "e"]`` and ``__setattr__``'s
    coercion would never see the string. Object entries are decoded leniently
    (:func:`_hydrate_builtin_entry`): what the backend stored must not fail a read.
    Returns a copy; the caller's dict is untouched.
    """
    if not isinstance(kvs, dict) or kvs.get("builtinTools") is None:
        return kvs
    value = kvs["builtinTools"]
    if isinstance(value, (str, bytes, Mapping)):
        value = [value]
    if not isinstance(value, list):
        return kvs
    entries: List[Any] = []
    seen_bash = False
    for entry in value:
        entries.append(_hydrate_builtin_entry(entry, after_bash=seen_bash))
        seen_bash = seen_bash or _builtin_entry_name(entry) == "bash"
    kvs = dict(kvs)
    kvs["builtinTools"] = entries
    return kvs


def _decode_graph(value: Any) -> Optional[Graph]:
    """Decode a backend graph leniently: the backend is authoritative for what it stored."""
    return Graph.from_dict(value, strict=False) if value else None


def _decode_strategy(value: Any) -> Optional[StaticGraphStrategy]:
    """Decode a backend strategy, ignoring any strategy that is not a static graph."""
    if not isinstance(value, dict) or value.get("type") != "static_graph":
        return None
    return StaticGraphStrategy.from_dict(value, strict=False)


def _agent_from_dict(cls, kvs: Any, *, infer_missing: bool = False) -> "Agent":
    if isinstance(kvs, dict):
        kvs = dict(kvs)
        for attr, enum_cls in _ENUM_FIELDS.items():
            if kvs.get(attr) is not None and not isinstance(kvs[attr], WireValue):
                kvs[attr] = coerce_enum(kvs[attr], enum_cls, label=attr).value
    kvs = cls._fold_legacy_max_iterations(kvs)
    if isinstance(kvs, dict) and isinstance(kvs.get("tools"), list):
        kvs["tools"] = [Agent._tool_entry_from_backend(tool) for tool in kvs["tools"]]
    if isinstance(kvs, dict) and not kvs.get("graph") and ("strategy" in kvs or "graphVersion" in kvs):
        # A non-graph agent may still report a strategy or graphVersion; neither applies without a graph.
        kvs = {key: value for key, value in kvs.items() if key not in ("strategy", "graphVersion")}
    kvs = _hydrate_builtin_tools(kvs)
    speed: Dict[str, Any] = {}
    if isinstance(kvs, dict):
        for name, key in _SPEED_KEYS.items():
            stored = kvs.get(key) if kvs.get(key) is not None else kvs.get(name)
            if stored is not None:
                speed[name] = setting_from_wire(name, stored)
        kvs = {key: value for key, value in kvs.items() if key not in _SPEED_KEYS and key not in _SPEED_KEYS.values()}
    agent = _dataclass_json_agent_from_dict(cls, kvs, infer_missing=infer_missing)
    for name, value in speed.items():
        setattr(agent, name, value)
    return agent


Agent.from_dict = classmethod(_agent_from_dict)


# Same story for ``to_dict``: ``@dataclass_json`` injects its own, so the role
# refs are re-attached here rather than in the class body.
#
# ``llm`` / ``supervisor`` / ``planner`` / ``response_generator`` carry
# ``exclude=lambda x: True`` because ``build_save_payload`` emits the nested
# ``AgentModelInput`` wire shape by hand. But ``exclude`` applies to *every*
# ``to_dict()``, including the public dump, so the roles vanished from it
# entirely — and since ``llm`` declares ``DEFAULT_LLM`` as its dataclass
# default, ``Agent.from_dict(agent.to_dict())`` silently rebuilt the agent
# pointing at the SDK default model instead of the chosen one (the other three
# roles came back as ``None``). Re-attaching them under the same wire keys the
# ``_decode_role_ref`` decoder reads makes the dump round-trip.
#
# ``build_save_payload`` is unaffected: it calls ``_apply_llm_fields_to_payload``
# after ``to_dict()``, which overwrites every role key with the save manifest or
# pops it (unset roles, and the BUG-1093 default-suppression case).
_dataclass_json_agent_to_dict = Agent.to_dict

#: Model-tool keys the backend stores on an agent's tool entry that a rebuilt
#: ``Model`` cannot carry; kept so get-then-save does not reset them (BUG-1461).
_MODEL_TOOL_STORED_FIELDS = ("supplier", "function", "version")


def _role_ref_to_public_dict(ref: RoleModelRef) -> Union[str, Dict[str, Any]]:
    """Return a JSON-safe dump of *ref* that preserves the caller's shape.

    A ``Model`` becomes its ``{id, parameters?}`` manifest — dumping it as-is
    would make ``dataclasses_json`` recurse into the object and raise on its
    ``context`` descriptor. A string id or an already-decoded dict is returned
    untouched, so ``llm="some-id"`` survives a dump/load as the same string
    rather than turning into a dict.
    """
    if isinstance(ref, Model):
        return Agent._role_ref_to_save_manifest(ref)
    return ref


def _agent_to_dict(self: Agent, encode_json: bool = False) -> Dict[str, Any]:
    result = _dataclass_json_agent_to_dict(self, encode_json=encode_json)
    for spec in _ROLES:
        ref = getattr(self, spec.attr, None)
        if ref is not None:
            result[spec.save_key] = _role_ref_to_public_dict(ref)
    # ``budget``, ``graph``, ``graphVersion`` and ``strategy`` are excluded from
    # the dataclass dump (they are serialized by hand on save), so the same
    # round-trip trap applies: re-attach them under the keys ``from_dict`` reads.
    # ``build_save_payload`` rebuilds or pops all four, and
    # ``_get_serializable_state`` drops the budget, so neither changes.
    budget = getattr(self, "budget", None)
    normalized_budget = Agent._normalize_budget(budget) if budget is not None else {}
    if normalized_budget:
        result["budget"] = normalized_budget
    graph = getattr(self, "graph", None)
    if graph is not None:
        result["graph"] = deepcopy(graph.to_dict(validate=False))
        if self.graph_version is not None:
            result["graphVersion"] = self.graph_version
        if self.strategy is not None:
            result["strategy"] = self.strategy.to_dict(validate=False)
    for name, key in _SPEED_KEYS.items():
        value = setting_to_wire(name, getattr(self, name, None))
        if value is not None:
            result[key] = value
    return result


Agent.to_dict = _agent_to_dict
