"""Resource management module for v2 API."""

import requests
import contextvars
import inspect
import math
import logging
import os
import re
import sys
import time
import reprlib
import warnings
from datetime import datetime
from dataclasses import MISSING, dataclass, field
from dataclasses_json import dataclass_json, config
from urllib.parse import quote
from typing import (
    List,
    Tuple,
    Dict,
    TypedDict,
    TypeVar,
    Generic,
    Any,
    Optional,
    TYPE_CHECKING,
    Protocol,
    runtime_checkable,
    Union,
    Callable,
    ClassVar,
    Iterable,
    Iterator,
)
from typing_extensions import Unpack, NotRequired
from functools import wraps
from copy import deepcopy


from ._backoff import next_wait, sleep_with_jitter
from .client import DEFAULT_RETRY_TOTAL, default_timeout
from .enums import OwnershipType, OwnershipTypeValue, SortBy, SortByValue, SortOrder, SortOrderValue
from .exceptions import (
    ResourceError,
    ValidationError,
    APIError,
    TimeoutError,
    UntrustedURLError,
    create_operation_failed_error,
)


if TYPE_CHECKING:
    from .core import Aixplain


logger = logging.getLogger(__name__)

# Whether a given ``poll`` callable accepts the per-request ``timeout`` bound.
# Keyed by the underlying function so every instance of a class shares one answer.
_POLL_TIMEOUT_SUPPORT: dict = {}


def _client_timeout_bounds(client: Any) -> Tuple[float, float]:
    """The ``(connect, read)`` timeout the *client* is actually configured with.

    ``AixplainClient.timeout`` is either a single float or a ``(connect, read)``
    pair, and a deployment may have narrowed it below the module defaults --
    reading the module default instead would silently widen the bound a caller
    asked for. Anything unrecognisable (a mock, ``None``) falls back to the
    defaults so a poll is still bounded.
    """
    configured = getattr(client, "timeout", None)
    if isinstance(configured, (tuple, list)) and len(configured) == 2:
        connect, read = configured
    elif isinstance(configured, (int, float)) and not isinstance(configured, bool):
        connect = read = configured
    else:
        return default_timeout()
    try:
        return float(connect), float(read)
    except (TypeError, ValueError):
        return default_timeout()


def _client_retry_attempts(client: Any) -> int:
    """How many times the transport may send one poll before giving up.

    ``GET`` is in ``RETRY_ALLOWED_METHODS``, so urllib3 re-sends a poll that
    raises ``ReadTimeoutError`` up to ``retry_total`` further times *underneath*
    ``requests``. Bounding one request's read phase by the remaining budget is
    therefore not enough on its own: ``sync_poll(timeout=300)`` against a hung
    endpoint would still block ``300 * (retry_total + 1)`` seconds before the
    deadline is re-checked (BUG-1097). Dividing by the value returned here is
    what makes the wall-clock budget hold.

    Anything unrecognisable (a mock, an old client) falls back to the module
    default, which is the conservative direction: a shorter per-request bound.
    """
    total = getattr(client, "retry_total", None)
    if isinstance(total, bool) or not isinstance(total, int) or total < 0:
        return DEFAULT_RETRY_TOTAL + 1
    return total + 1


def _caller_timeout_seconds(kwargs: Any) -> Optional[float]:
    """The caller's explicit ``timeout`` run kwarg in seconds, or ``None``.

    Anything that is not a positive number (absent, ``None``, ``bool``, junk)
    means "no explicit bound", so request kwargs stay exactly as they were.
    """
    if not isinstance(kwargs, dict):
        return None
    value = kwargs.get("timeout")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return float(value)


def _request_timeout_for_budget(client: Any, budget: float) -> Tuple[float, float]:
    """``(connect, read)`` timeout for one request bounded by ``budget`` seconds.

    The read timeout is narrowed to the budget but never widened past what the
    client is configured with, and floored at 1s so a nearly spent budget still
    sends a request that can succeed (BUG-1462).
    """
    connect, read = _client_timeout_bounds(client)
    return (connect, max(1.0, min(float(budget), read)))


_DESCENDING = "DESC"


def _filter_value(value: Any) -> str:
    """Return the wire value for a search filter argument.

    Accepts a plain string, a string-valued enum member (v2) or a dict-valued
    enum member exposing a ``code``/``id`` key (the legacy v1 ``Supplier``
    shape). ``str(member)`` is deliberately avoided: for a
    ``class X(str, Enum)`` it returns the member repr
    (``"OwnershipType.PRIVATE"``) rather than the value (``"PRIVATE"``), which
    the backend silently fails to match.

    Args:
        value: The filter argument as supplied by the caller.

    Returns:
        str: The value to place in the request body.
    """
    raw = getattr(value, "value", value)
    if isinstance(raw, dict):
        raw = raw.get("code") or raw.get("id") or ""
    return str(raw)


def _filter_values(value: Any) -> List[str]:
    """Return the wire values for a filter that the backend expects as an array.

    A scalar argument is wrapped in a single-element list, so callers may pass
    either ``Supplier.OPENAI`` or ``[Supplier.OPENAI, "cohere"]``.

    Args:
        value: A single filter argument or a sequence of them.

    Returns:
        List[str]: The values to place in the request body.
    """
    if isinstance(value, (list, tuple, set)):
        return [_filter_value(item) for item in value]
    return [_filter_value(value)]


def _sort_direction(sort_order: Any) -> int:
    """Return the backend's sort direction for a sort order argument.

    Handles v2's string-valued ``SortOrder`` (``"ASC"``/``"DESC"``), the
    longer ``"ASCENDING"``/``"DESCENDING"`` spellings, and already-numeric
    inputs (v1's ``SortOrder`` is valued ``1``/``-1``), which are mapped by
    sign so that a caller migrating from v1 keeps the direction they asked for.

    Args:
        sort_order: ``SortOrder`` member, equivalent string, or +/-1.

    Returns:
        int: ``-1`` for descending, ``1`` for ascending (the default).
    """
    raw = getattr(sort_order, "value", sort_order)
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return -1 if raw < 0 else 1
    return -1 if _filter_value(raw).upper().startswith(_DESCENDING) else 1


# Hook decorator system
def with_hooks(func: Callable) -> Callable:
    """Generic decorator to add before/after hooks to resource operations.

    This decorator automatically infers the operation name from the function name
    and provides a consistent pattern for all operations:
    - Before hooks can return early to bypass the operation
    - After hooks can transform the result
    - Error handling is consistent across all operations
    - Supports both positional and keyword arguments

    Usage:
        @with_hooks
        def save(self, **kwargs):
            # operation implementation

        @with_hooks
        def run(self, *args, **kwargs):
            # operation implementation with positional args
    """
    operation_name = func.__name__

    @wraps(func)
    def wrapper(self, *args, **kwargs):
        # Call before hook with all arguments
        before_method = getattr(self, f"before_{operation_name}", None)
        if before_method:
            early_result = before_method(*args, **kwargs)
            if early_result is not None:
                return early_result

        # Execute the operation
        try:
            result = func(self, *args, **kwargs)

            # Call after hook (success case)
            after_method = getattr(self, f"after_{operation_name}", None)
            if after_method:
                custom_result = after_method(result, *args, **kwargs)
                if custom_result is not None:
                    return custom_result

            return result

        except Exception as e:
            # Transform low-level exceptions to domain-specific errors
            if not isinstance(e, ResourceError):
                # Keep the rewrap (callers catch ResourceError) but preserve the
                # HTTP details and the cause, so e.g. a 402 and a 404 stay
                # distinguishable.
                wrapped = ResourceError(f"Failed to {operation_name} resource: {e}")
                wrapped.status_code = getattr(e, "status_code", None)
                wrapped.response_data = getattr(e, "response_data", None)
                raise wrapped from e

            # Call after hook (error case)
            after_method = getattr(self, f"after_{operation_name}", None)
            if after_method:
                after_method(e, *args, **kwargs)
            raise e

    return wrapper


def encode_resource_id(resource_id: str) -> str:
    """URL encode a resource ID for use in API paths.

    Args:
        resource_id: The resource ID to encode

    Returns:
        The URL-encoded resource ID
    """
    return quote(str(resource_id), safe="")


def _is_excluded_from_serialization(field_def: Any) -> bool:
    """Return True if a dataclass field is excluded from JSON serialization.

    Detects the ``dataclasses_json`` ``exclude`` marker added via
    ``metadata=config(exclude=...)`` on the field definition. Fields that
    are never serialized to the backend cannot be reliably reconstructed
    from a backend response either, so callers (e.g. :meth:`_create`) use
    this to avoid clobbering locally-held values with stale defaults.
    """
    metadata = getattr(field_def, "metadata", {}) or {}
    dj_meta = metadata.get("dataclasses_json", {})
    return "exclude" in dj_meta


def _is_auto_deserialize_only(field_def: Any) -> bool:
    """Return True for fields configured as "manually serialized, auto-deserialized".

    A field whose ``dataclasses_json`` metadata has both ``exclude=...`` AND
    ``decoder=...`` opts into this pattern: ``to_dict`` skips it (the owning
    class emits it some other way) but ``from_dict`` populates it via the
    decoder. :meth:`_create` uses this to decide whether to re-hydrate the
    field from a backend response.

    See ``aixplain.v2.agent._role_field`` for the canonical use case.
    """
    metadata = getattr(field_def, "metadata", {}) or {}
    dj_meta = metadata.get("dataclasses_json", {})
    return "exclude" in dj_meta and "decoder" in dj_meta


# Protocol classes for better type safety
@runtime_checkable
class HasContext(Protocol):
    """Protocol for classes that have a context attribute."""

    context: Any


@runtime_checkable
class HasResourcePath(Protocol):
    """Protocol for classes that have a RESOURCE_PATH attribute."""

    RESOURCE_PATH: str


@runtime_checkable
class HasFromDict(Protocol):
    """Protocol for classes that have a from_dict method."""

    @classmethod
    def from_dict(cls: type, data: dict) -> Any:
        """Create an instance from a dictionary."""
        ...


@runtime_checkable
class HasToDict(Protocol):
    """Protocol for classes that have a to_dict method."""

    def to_dict(self) -> dict:
        """Convert instance to dictionary."""
        ...


def _flatten_asset_info(data: dict) -> dict:
    """Flatten assetInfo structure to top level for standard field mapping.

    Args:
        data: Dictionary that may contain nested assetInfo structure.

    Returns:
        Dictionary with path extracted from instanceId (or assetPath as fallback).
    """
    if isinstance(data, dict) and "assetInfo" in data:
        asset_info = data.get("assetInfo", {})
        if isinstance(asset_info, dict):
            # Priority: instanceId > assetPath for the path field
            if "instanceId" in asset_info:
                data["path"] = asset_info.get("instanceId")
            elif "assetPath" in asset_info:
                data["path"] = asset_info.get("assetPath")
    return data


_OBJECT_ID = re.compile(r"[0-9a-fA-F]{24}")


def _dedupe_ids(ids: Iterable[str]) -> List[str]:
    """Drop repeated ids, keeping first-seen order."""
    return list(dict.fromkeys(ids))


def _split_blank_ids(ids: Union[str, Iterable[str]]) -> Tuple[List[str], List[Any]]:
    """Dedupe ``ids`` and split off blank entries; a bare string counts as one id."""
    keys = _dedupe_ids([ids] if isinstance(ids, str) else ids)
    blank = [k for k in keys if not isinstance(k, str) or not k.strip()]
    return [k for k in keys if k not in blank], blank


def _chunked(items: List[str], size: int) -> Iterator[List[str]]:
    """Yield consecutive slices of ``items`` of at most ``size`` elements."""
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _key_batch_results(requested: List[str], failed: Iterable[str], results: List[Any]) -> List[Tuple[str, dict]]:
    """Pair each batch result row with the key it was requested under.

    The backend returns results in request order with unserved keys removed, so
    the served keys zip with ``results``. ObjectId keys are checked against the
    row's ``id``; on any mismatch every row is keyed by its own ``id`` instead.
    """
    failed = set(failed)
    served = [k for k in requested if k not in failed]
    if len(served) == len(results) and all(
        isinstance(r, dict) and (not _OBJECT_ID.fullmatch(k) or r.get("id") == k) for k, r in zip(served, results)
    ):
        return list(zip(served, results))
    logger.warning(
        "Batch results do not line up with the requested ids (%d served, %d returned); keying by row id",
        len(served),
        len(results),
    )
    return [(r["id"], r) for r in results if isinstance(r, dict) and r.get("id")]


class BaseMixin:
    """Base mixin with meta capabilities for resource operations."""

    def __init_subclass__(cls: type, **kwargs: Any) -> None:
        """Initialize subclass with validation."""
        super().__init_subclass__(**kwargs)
        if cls.__name__.endswith("Mixin"):
            return
        if BaseMixin in cls.__mro__ and not issubclass(cls, BaseResource):
            raise TypeError(f"{cls.__name__} must inherit from BaseResource to use resource mixins")


@dataclass_json
@dataclass
class BaseResource:
    """Base class for all resources.

    Attributes:
        context: The Aixplain client instance (hidden from serialization).
        RESOURCE_PATH: The API resource path.
        id: The resource ID.
        name: The resource name.
        description: The resource description.
        path: Full path identifier (e.g., "openai/whisper-large/groq").
    """

    # default=None so the attribute always exists: instances created without a
    # bound context (e.g. Inspector.from_dict nested inside an Agent) must still
    # be serializable — dataclasses_json's _asdict calls getattr(obj, "context")
    # before applying `exclude`, so a missing attribute raises AttributeError.
    context: Any = field(default=None, repr=False, compare=False, metadata=config(exclude=lambda x: True), init=False)
    RESOURCE_PATH: str = field(
        default="",
        repr=False,
        compare=False,
        metadata=config(exclude=lambda x: True),
        init=False,
    )
    _saved_state: Optional[dict] = field(
        default=None,
        repr=False,
        compare=False,
        metadata=config(exclude=lambda x: True),
        init=False,
    )

    id: Optional[str] = None
    name: Optional[str] = None
    description: Optional[str] = None
    path: Optional[str] = None  # Full path e.g. "openai/whisper-large/groq"

    def _ensure_valid_state(self) -> None:
        """Ensure the resource is in a valid state for operations.

        Raises:
            ValidationError: If the resource is not in a valid state
        """
        # Check if resource has been deleted
        resource_name = self.__class__.__name__

        if self.is_deleted:
            raise ValidationError(f"{resource_name} has been deleted and cannot be used for operations.")

        if not self.id:
            if hasattr(self, "_saved_state") and self._saved_state is None:
                raise ValidationError(
                    f"{resource_name} has not been saved yet. Call .save() first to create the resource."
                )
            else:
                raise ValidationError(f"{resource_name} has been deleted or is invalid. {resource_name} ID is missing.")

    def _ensure_saveable(self) -> None:
        """Guard ``save()`` on a resource that is deleted or otherwise unusable.

        ``BaseResource.save`` runs inside :func:`with_hooks`, which re-raises
        anything that is not a ``ResourceError`` as one, while the sibling
        guards in ``Agent.save`` and ``File.save`` run outside it. Raising
        ``ValidationError`` from the guard therefore split one rule across two
        exception types, and ``except ResourceError`` around ``agent.save()``
        caught only some of the paths. Every deleted-save guard raises
        ``ResourceError`` through this helper (BUG-1093).

        Raises:
            ResourceError: If the resource is deleted or has no usable id.
        """
        try:
            self._ensure_valid_state()
        except ValidationError as exc:
            raise ResourceError(str(exc)) from exc

    def _get_serializable_state(self) -> dict:
        """Get the current state of the resource as a serializable dictionary.

        Returns:
            dict: The serializable state of the resource
        """
        # All BaseResource subclasses inherit to_dict() from @dataclass_json
        # Internal fields are already excluded via metadata=config(
        #     exclude=lambda x: True
        # )
        return self.to_dict()

    def _is_state_changed(self) -> bool:
        """Check if the current state differs from the saved state.

        Returns:
            bool: True if the state has changed, False otherwise
        """
        if self._saved_state is None:
            # No saved state means this is a new resource or hasn't been saved
            return True

        current_state = self._get_serializable_state()
        return current_state != self._saved_state

    @property
    def is_modified(self) -> bool:
        """Check if the resource has been modified since last save.

        Returns:
            bool: True if the resource has been modified, False otherwise
        """
        return self._is_state_changed()

    @property
    def is_deleted(self) -> bool:
        """Check if the resource has been deleted.

        Returns:
            bool: True if the resource has been deleted, False otherwise
        """
        return getattr(self, "_deleted", False)

    # -- hydration provenance -------------------------------------------------
    #
    # Stored as plain instance attributes (like ``_deleted``), never dataclass
    # fields, so they stay invisible to ``to_dict``/``from_dict``, the
    # ``__dataclass_fields__`` copy loop in ``_create`` and
    # ``_get_serializable_state``.

    @property
    def _server_fields(self) -> Optional[frozenset]:
        """Wire keys present in the response that last hydrated this instance.

        ``None`` means "never hydrated from a server response" (a locally
        constructed object): nothing is known to be absent, so no save-payload
        key may be suppressed. A ``frozenset`` means the instance mirrors a
        server record, and any key *not* in it was genuinely not reported by
        the backend.
        """
        return getattr(self, "_server_field_names", None)

    @_server_fields.setter
    def _server_fields(self, value: Optional[frozenset]) -> None:
        self._server_field_names = value

    def _record_server_fields(self, data: Any) -> None:
        """Remember which top-level wire keys the hydrating response carried."""
        self._server_fields = frozenset(data.keys()) if isinstance(data, dict) else None

    def _server_omitted(self, wire_key: str) -> bool:
        """Return True when this instance came from the server and *wire_key* was absent."""
        server_fields = self._server_fields
        return server_fields is not None and wire_key not in server_fields

    def _is_at_field_default(self, attr: str) -> bool:
        """Return True when *attr* still holds its declared dataclass default."""
        field_def = self.__dataclass_fields__.get(attr)
        if field_def is None or field_def.default is MISSING:
            return False
        return getattr(self, attr, None) == field_def.default

    def _update_saved_state(self) -> None:
        """Update the saved state to match the current state.

        Called after successful save operations.
        """
        self._saved_state = self._get_serializable_state()

    # Optional hook methods - only implement what you need
    def before_save(self, *args: Any, **kwargs: Any) -> Optional[dict]:
        """Optional callback called before the resource is saved.

        Override this method to add custom logic before saving.

        Args:
            *args: Positional arguments passed to the save operation
            **kwargs: Keyword arguments passed to the save operation

        Returns:
            Optional[dict]: If not None, this result will be returned early,
                          bypassing the actual save operation. If None, the
                          save operation will proceed normally.
        """
        return None

    def after_save(self, result: Union[dict, Exception], *args: Any, **kwargs: Any) -> Optional[dict]:
        """Optional callback called after the resource is saved.

        Override this method to add custom logic after saving.

        Args:
            result: The result from the save operation (dict on success,
                   Exception on failure)
            *args: Positional arguments that were passed to the save operation
            **kwargs: Keyword arguments that were passed to the save operation

        Returns:
            Optional[dict]: If not None, this result will be returned instead
                          of the original result. If None, the original result
                          will be returned.
        """
        return None

    def build_save_payload(self, **kwargs: Any) -> dict:
        """Build the payload for the save action."""
        if isinstance(self, HasToDict):
            return self.to_dict()
        return {}

    def _create(self, resource_path: str, payload: dict, headers: Optional[dict] = None) -> None:
        """Create the resource.

        Args:
            resource_path: Collection path to POST to.
            payload: The create body.
            headers: Extra request headers for this create, if any.
        """
        request_kwargs: dict = {"json": payload}
        if headers:
            request_kwargs["headers"] = headers
        result = self.context.client.request("post", f"{resource_path}", **request_kwargs)
        # Flatten assetInfo structure before deserialization
        result = _flatten_asset_info(dict(result)) if isinstance(result, dict) else result

        # Record the server id BEFORE hydrating. The POST already succeeded, so
        # the resource exists remotely; if from_dict() below fails (an
        # unmodelled enum value, a new nested shape) the caller must still be
        # able to reach it. Without this the object is left with id=None and
        # the obvious reaction — retrying save() — creates a second resource
        # and orphans the first (BUG-1093).
        created_id = result.get("id") if isinstance(result, dict) else None
        if created_id is not None:
            self.id = created_id

        # Update the object from the full response
        if isinstance(self, HasFromDict):
            try:
                updated = self.from_dict(result)
            except Exception as e:
                name = type(self).__name__
                if created_id is not None:
                    hint = (
                        f"The resource exists on the platform — do NOT retry save(), which would create a "
                        f"duplicate. Re-fetch it with {name}.get({created_id!r}), or delete it."
                    )
                else:
                    hint = (
                        "The resource may exist on the platform even though the response carried no id — "
                        "check before retrying save(), which would create a duplicate."
                    )
                raise ResourceError(
                    f"{name} was created (id={created_id!r}) but its response could not be deserialized: {e}. {hint}"
                ) from e
            # Copy each field from the freshly-parsed ``updated`` onto self.
            # A field that is excluded from serialization is normally
            # authoritative locally (we never sent it, the response can't
            # reconstruct it) — UNLESS it also has a ``decoder`` defined,
            # which signals "manually serialized but auto-deserialized".
            for field_name, field_def in self.__dataclass_fields__.items():
                if _is_excluded_from_serialization(field_def) and not _is_auto_deserialize_only(field_def):
                    continue
                if not hasattr(updated, field_name):
                    continue
                value = getattr(updated, field_name)
                # Never let a response the parser could not map back to "id"
                # un-record the id we just captured.
                if field_name == "id" and value is None and created_id is not None:
                    continue
                setattr(self, field_name, value)
            self._record_server_fields(result)
        else:
            # Fallback: just set the ID
            self.id = result["id"]

    def _update(self, resource_path: str, payload: dict) -> None:
        """Update the resource."""
        self.context.client.request("put", f"{resource_path}/{self.encoded_id}", json=payload)

    # save() kwargs that are options consumed by a hook (e.g. Agent's
    # ``as_draft``), not attributes; exempt from the unknown-attribute warning.
    _SAVE_OPTION_KWARGS: ClassVar[frozenset] = frozenset()

    @with_hooks
    def save(self, *args: Any, **kwargs: Any) -> "BaseResource":
        """Save the resource with attribute shortcuts.

        This generic implementation provides consistent save behavior across all resources:
        - Supports attribute shortcuts: resource.save(name="new_name", description="...")
        - Lets the backend handle validation (name uniqueness, ID existence, etc.)
        - If the resource has an ID, it will be updated, otherwise it will be created.

        Args:
            *args: Positional arguments (not used, but kept for compatibility)
            id: Optional[str] - Set resource ID before saving
            name: Optional[str] - Set resource name before saving
            description: Optional[str] - Set resource description before saving
            **kwargs: Other attributes to set before saving

        Returns:
            BaseResource: The saved resource instance

        Raises:
            ResourceError: If the resource has been deleted — the same type
                every other deleted-save guard raises, so one ``except`` clause
                covers ``BaseResource.save``, ``Agent.save`` and ``File.save``.
            Backend validation errors as appropriate
        """
        # save() is the only mutating path that may legitimately run without an
        # id (the create branch below), so the state check is conditional. A
        # deleted resource has id=None *and* _deleted=True, and must never fall
        # through to _create(): that POSTs a duplicate and rebinds self.id to
        # the new server id (BUG-1093).
        if self.id or self.is_deleted:
            self._ensure_saveable()

        resource_path = kwargs.pop("resource_path", self.RESOURCE_PATH)

        # Set attributes from kwargs before saving
        for key, value in kwargs.items():
            if hasattr(self, key):
                setattr(self, key, value)
            elif key not in self._SAVE_OPTION_KWARGS:
                # Warn rather than raise so existing callers keep working, but
                # make ``save(descripton=...)`` stop being a silent no-op.
                warnings.warn(
                    f"{type(self).__name__}.save() ignored unknown attribute {key!r}",
                    UserWarning,
                    stacklevel=3,
                )

        payload = self.build_save_payload(**kwargs)

        # Execute the save operation
        if self.id:
            self._update(resource_path, payload)
        else:
            self._create(resource_path, payload)

        self._update_saved_state()

        return self

    @with_hooks
    def clone(self, **kwargs: Any) -> "BaseResource":
        """Clone the resource and return a copy with id=None.

        This generic implementation provides consistent clone behavior across all resources:
        - Creates deep copy of the resource
        - Resets id=None and _saved_state=None
        - Supports attribute shortcuts: resource.clone(name="new_name", version="2.0")
        - Uses hook system for subclass-specific logic (status handling, etc.)

        Args:
            name: Optional[str] - Set name on cloned resource
            description: Optional[str] - Set description on cloned resource
            **kwargs: Other attributes to set on cloned resource

        Returns:
            BaseResource: New resource instance with id=None
        """
        # Deep-copy the resource state, but share the Aixplain context: it is a
        # live client (requests.Session, config), not resource state. Copying it
        # minted a never-closed Session per clone and froze the clone against a
        # config snapshot. The memo also covers nested resources (an agent's
        # tools, say) that reference the same context.
        memo: Dict[int, Any] = {}
        for shared in (getattr(self, "context", None), getattr(self, "_context", None)):
            if shared is not None:
                memo[id(shared)] = shared
        cloned = deepcopy(self, memo)

        # Reset ID and saved state for new asset
        cloned.id = None
        cloned._saved_state = None
        # A clone is a brand-new resource: it is not the deleted original (so
        # save() must not refuse it), and none of its field values came from a
        # server response for *it*, so save() must send them all (BUG-1093).
        cloned._deleted = False
        cloned._server_fields = None

        # Set attributes from kwargs
        for key, value in kwargs.items():
            if hasattr(cloned, key):
                setattr(cloned, key, value)

        return cloned

    def _action(
        self,
        method: Optional[str] = None,
        action_paths: Optional[List[str]] = None,
        **kwargs: Any,
    ) -> requests.Response:
        """Internal method to perform actions on the resource.

        Args:
            method: str, optional: HTTP method to use (default is 'GET').
            action_paths: List[str], optional: Optional list of action paths to
                         append to the URL.
            kwargs: dict: Additional keyword arguments to pass to the request.

        Returns:
            requests.Response: Response from the client's request as
                              requests.Response

        Raises:
            ValueError: If 'RESOURCE_PATH' is not defined by the subclass or
                            'id' attribute is missing.
        """
        assert getattr(self, "RESOURCE_PATH"), "Subclasses of 'BaseResource' must specify 'RESOURCE_PATH'"

        self._ensure_valid_state()

        method = method or "GET"
        path = f"{self.RESOURCE_PATH}/{self.encoded_id}"
        if action_paths:
            path += "/".join(["", *action_paths])

        return self.context.client.request(method, path, **kwargs)

    def __repr__(self) -> str:
        """Return a string representation using path > id priority."""
        if self.path:
            return f"{self.__class__.__name__}(path={self.path})"
        else:
            return f"{self.__class__.__name__}(id={self.id}, name={self.name})"

    def __str__(self) -> str:
        """Return string representation of the resource."""
        return self.__repr__()

    @property
    def encoded_id(self) -> str:
        """Get the URL-encoded version of the resource ID.

        Returns:
            The URL-encoded resource ID, or empty string if no ID exists
        """
        self._ensure_valid_state()

        return encode_resource_id(self.id)


# Keys the SDK consumes itself when *dispatching* a request (choosing the path,
# authenticating). They are declared on ``BaseParams`` for every operation, so
# they can arrive on any call — and must never be forwarded to a backend body or
# to ``requests.Session.request``, which would raise ``TypeError``.
#
# ``api_key`` authenticates nothing: ``Client.request_raw`` always overlays
# ``_auth_headers()`` from the Aixplain context, so a per-call ``api_key``'s only
# observable effect was riding into the model input body (BUG-1091).
_SDK_REQUEST_KEYS: frozenset[str] = frozenset({"api_key", "resource_path"})

_PER_CALL_API_KEY_MESSAGE = (
    "Passing api_key= to an individual call is ignored: requests always authenticate with the "
    "Aixplain context's key. Use Aixplain(api_key=...) (one context per tenant) instead. "
    "The per-call parameter will be removed in the next major version."
)

# Set while a decorated entry point is running, so an override that delegates to
# ``super()`` (``Agent.run`` -> ``RunnableResourceMixin.run``) warns once per call.
_PER_CALL_API_KEY_WARNED: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "aixplain_per_call_api_key_warned", default=False
)
_PACKAGE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__))) + os.sep


def _caller_stacklevel() -> int:
    """Return the ``warnings.warn`` stacklevel of the first frame outside ``aixplain``.

    Computed relative to the function that calls ``warnings.warn`` (the caller
    of this helper), so the warning is attributed to user code however deeply
    the SDK's own overrides are nested.
    """
    frame = sys._getframe(1)
    level = 1
    while frame is not None and os.path.abspath(frame.f_code.co_filename).startswith(_PACKAGE_DIR):
        frame = frame.f_back
        level += 1
    return level


def _deprecates_per_call_api_key(func: Callable) -> Callable:
    """Emit one ``DeprecationWarning`` when *func* is called with ``api_key=``.

    The per-call key is accepted for backward compatibility and then ignored
    (BUG-1091 strips it from every request); without a warning a multi-tenant
    caller passing another tenant's key silently runs and bills against the
    context's key (BUG-1452). Behaviour is otherwise unchanged.
    """

    @wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        if "api_key" not in kwargs or _PER_CALL_API_KEY_WARNED.get():
            return func(*args, **kwargs)
        warnings.warn(_PER_CALL_API_KEY_MESSAGE, DeprecationWarning, stacklevel=_caller_stacklevel())
        token = _PER_CALL_API_KEY_WARNED.set(True)
        try:
            return func(*args, **kwargs)
        finally:
            _PER_CALL_API_KEY_WARNED.reset(token)

    return wrapper


class BaseParams(TypedDict):
    """Base class for parameters that include API key and resource path.

    Attributes:
        api_key: Deprecated: accepted for backward compatibility, **ignored**,
            and emits a ``DeprecationWarning`` when passed. Authentication always comes from the ``Aixplain`` context
            (``Client._auth_headers``), which overrides any per-call value. It is
            stripped from every request so it can never reach a model input body
            or a supplier's prompt logs. Configure credentials via
            ``Aixplain(api_key=...)`` or ``TEAM_API_KEY`` / ``AIXPLAIN_API_KEY``
            instead.
        resource_path: Custom resource path for actions (optional). Consumed by
            the URL builders; never forwarded to the backend body or to
            ``requests``.
    """

    api_key: NotRequired[str]
    resource_path: NotRequired[str]


class BaseSearchParams(BaseParams):
    """Base class for all search parameters.

    Attributes:
        query: str: The query string.
        ownership: Tuple[OwnershipType, List[OwnershipType]]: The ownership
                  type.
        sort_by: SortBy: The attribute to sort by.
        sort_order: SortOrder: The order to sort by.
        page_number: int: The page number.
        page_size: int: The page size.
        resource_path: str: Optional custom resource path to override
                          RESOURCE_PATH.
        paginate_items_key: str: Optional key name for items in paginated
                                response (overrides PAGINATE_ITEMS_KEY).
        strict: bool: Whether a record that cannot be deserialized raises
                     instead of being skipped (default: skip, correcting
                     ``Page.total``). Overrides PAGINATE_STRICT.
    """

    query: NotRequired[str]
    ownership: NotRequired[
        Tuple[Union[OwnershipType, OwnershipTypeValue], List[Union[OwnershipType, OwnershipTypeValue]]]
    ]
    sort_by: NotRequired[Union[SortBy, SortByValue]]
    sort_order: NotRequired[Union[SortOrder, SortOrderValue]]
    page_number: NotRequired[int]
    page_size: NotRequired[int]
    resource_path: NotRequired[str]
    paginate_items_key: NotRequired[str]
    strict: NotRequired[bool]


class BaseGetParams(BaseParams):
    """Base class for all get parameters.

    Attributes:
        host: The host URL for the request (optional).
    """

    host: NotRequired[str]


class BaseDeleteParams(BaseParams):
    """Base class for all delete parameters."""

    pass


class BaseRunParams(BaseParams):
    """Base class for all run parameters.

    Attributes:
        timeout: Maximum time in seconds to wait for completion.
        wait_time: Initial interval in seconds between poll attempts.
        run_retries: Extra *submission* attempts after the first failure (total
            attempts = 1 + run_retries). Covers only the POST that starts the
            run: a failure while polling an already-running job is not retried,
            because re-submitting would start and bill a second execution.
        run_retry_wait: Seconds to wait between retry attempts (default 1.0).

    Note:
        ``session_id`` and ``agent_name`` are header-only run keys handled by every
        runnable (``_headers_for_run`` → ``x-session-id`` / ``x-agent``, stripped
        from the body by ``_RUN_CONTROL_KEYS``). They are declared on
        :class:`ModelRunParams` rather than here:
        :class:`~aixplain.v2.agent.AgentRunParams` deliberately has no
        ``session_id`` — agent runs join a conversation via ``session=``, and a
        look-alike key that only set a header would be a footgun.
    """

    timeout: NotRequired[int]
    wait_time: NotRequired[int]
    run_retries: NotRequired[int]
    run_retry_wait: NotRequired[float]


@dataclass_json
@dataclass
class BaseResult:
    """Abstract base class for running results.

    This class provides a minimal interface that concrete result classes
    should implement. Subclasses are responsible for defining their own
    fields and handling their specific data structures.
    """

    # Abstract interface - subclasses must implement these
    status: str
    completed: bool


@dataclass_json
@dataclass(repr=False)
class Result(BaseResult):
    """Default implementation of running results with common fields."""

    status: str
    completed: bool
    error_message: Optional[str] = field(default=None, metadata=config(field_name="errorMessage"))
    url: Optional[str] = None
    result: Optional[Any] = None
    supplier_error: Optional[str] = field(default=None, metadata=config(field_name="supplierError"))
    data: Optional[Any] = None
    _raw_data: Optional[dict] = field(default=None, repr=False)

    def __getattr__(self, name: str) -> Any:
        """Allow access to any field from the raw response data."""
        if hasattr(self, "_raw_data") and self._raw_data and name in self._raw_data:
            return self._raw_data[name]
        raise AttributeError(f"'{self.__class__.__name__}' object has no attribute '{name}'")

    def __repr__(self) -> str:
        """Return a formatted string representation with truncated data."""
        # Configure reprlib to truncate long strings
        repr_obj = reprlib.Repr()
        repr_obj.maxstring = 200  # Truncate strings longer than 200 chars
        repr_obj.maxother = 200  # Truncate other objects longer than 200 chars

        def truncate_repr(value: Any) -> str:
            """Truncate representation of a value."""
            if value is None:
                return "None"
            repr_str = repr_obj.repr(value)
            # If it's still too long, truncate further
            if len(repr_str) > 200:
                return repr_str[:197] + "..."
            return repr_str

        # Build the representation
        field_parts = []

        # Always show status and completed
        field_parts.append(f"status={repr(self.status)}")
        field_parts.append(f"completed={repr(self.completed)}")

        # Show error_message if present
        if self.error_message is not None:
            field_parts.append(f"error_message={repr(self.error_message)}")

        # Show supplier_error if present
        if self.supplier_error is not None:
            field_parts.append(f"supplier_error={repr(self.supplier_error)}")

        # Show url if present
        if self.url is not None:
            field_parts.append(f"url={repr(self.url)}")

        # Show result only if it's informative (not None and not empty)
        if self.result is not None:
            # Check if result is "informative" - not empty string, empty dict, empty list, etc.
            is_informative = True
            if isinstance(self.result, str) and not self.result.strip():
                is_informative = False
            elif isinstance(self.result, (dict, list)) and len(self.result) == 0:
                is_informative = False

            if is_informative:
                field_parts.append(f"result={truncate_repr(self.result)}")

        # Always show data, but truncated
        if self.data is not None:
            data_repr = truncate_repr(self.data)
            field_parts.append(f"data={data_repr}")
        else:
            field_parts.append("data=None")

        # Format as multi-line with indentation
        fields_str = ",\n  ".join(field_parts)
        return f"{self.__class__.__name__}(\n  {fields_str}\n)"


@dataclass_json
@dataclass
class DeleteResult(Result):
    """Result for delete operations."""

    deleted_id: Optional[str] = field(default=None, metadata=config(field_name="deletedId"))


# Standardized type variables with proper bounds
ResourceT = TypeVar("ResourceT", bound=BaseResource)
SearchParamsT = TypeVar("SearchParamsT", bound=BaseSearchParams)
GetParamsT = TypeVar("GetParamsT", bound=BaseGetParams)
DeleteParamsT = TypeVar("DeleteParamsT", bound=BaseDeleteParams)
RunParamsT = TypeVar("RunParamsT", bound=BaseRunParams)
ResultT = TypeVar("ResultT", bound=BaseResult)
DeleteResultT = TypeVar("DeleteResultT", bound=DeleteResult)


class Page(Generic[ResourceT]):
    """A paginated page of resources.

    Attributes:
        results: The list of resources in this page.
        page_number: Current page number (0-indexed).
        page_total: Total number of pages (backend ``pagesCount``, or
            ``ceil(total / page_size)`` when absent), or ``None`` when the
            backend does not report it and it cannot be inferred.
            Use ``len(results)`` for the number of items on this page.
        total: Total number of resources across all pages, or ``None`` when
            unknown. Never counts a record that was returned by the API but
            skipped by this page.
        skipped: Number of records the API returned for this page that could
            not be deserialized and were skipped. Always ``0`` under
            ``strict=True``, where such records raise instead.
    """

    results: List[ResourceT]
    page_number: int
    page_total: Optional[int]
    total: Optional[int]
    skipped: int

    def __init__(
        self,
        results: List[ResourceT],
        page_number: int,
        page_total: Optional[int],
        total: Optional[int],
        skipped: int = 0,
    ):
        """Initialize a Page instance.

        Args:
            results: List of resource instances in this page
            page_number: Current page number (0-indexed)
            page_total: Total number of pages
            total: Total number of resources across all pages
            skipped: Number of returned records that could not be deserialized
        """
        self.results = results
        self.page_number = page_number
        self.page_total = page_total
        self.total = total
        self.skipped = skipped

    def __repr__(self) -> str:
        """Return JSON representation of the page."""
        import json

        return json.dumps(self.__dict__, indent=2, default=str)

    def __iter__(self):
        """Iterate over the results in this page."""
        return iter(self.results)

    def __getitem__(self, key: Union[str, int, slice]):
        """Index the results (``page[0]``, ``page[1:]``) or read an attribute (``page["total"]``)."""
        if isinstance(key, slice) or (isinstance(key, int) and not isinstance(key, bool)):
            return self.results[key]
        return getattr(self, key)

    def __len__(self) -> int:
        """Return the number of results in this page."""
        return len(self.results)

    def __bool__(self) -> bool:
        """Keep a page truthy even when empty.

        Defining ``__len__`` would otherwise make an empty page falsy and
        silently change the meaning of existing ``if page:`` checks.
        """
        return True


class SearchResourceMixin(BaseMixin, Generic[SearchParamsT, ResourceT]):
    """Mixin for listing resources with pagination and search functionality.

    Attributes:
        PAGINATE_PATH: str: The path for pagination.
        PAGINATE_METHOD: str: The method for pagination.
        PAGINATE_ITEMS_KEY: str: The key for the response.
        PAGINATE_TOTAL_KEY: str: The key for the total number of resources.
        PAGINATE_PAGES_COUNT_KEY: str: The key for the total number of pages
            (``pagesCount``); ``Page.page_total`` falls back to
            ``ceil(total / page_size)`` when it is absent.
        PAGINATE_PAGE_TOTAL_KEY: str: The backend's per-page item count
            (``pageTotal``). No longer used for ``Page.page_total``; kept for
            subclasses that reference it.
        PAGINATE_DEFAULT_PAGE_NUMBER: int: The default page number.
        PAGINATE_DEFAULT_PAGE_SIZE: int: The default page size.
        PAGINATE_STRICT: bool: Whether a record that cannot be deserialized
            raises instead of being skipped and subtracted from ``Page.total``.
            Defaults to False: discovery listings must survive a record the
            client cannot model yet (a new backend enum value, say). A per-call
            ``strict=`` keyword takes precedence over this class-level default.
    """

    PAGINATE_PATH: str = "paginate"
    PAGINATE_METHOD: str = "post"
    PAGINATE_ITEMS_KEY: str = "results"  # Default to match backend
    PAGINATE_TOTAL_KEY: str = "total"
    PAGINATE_PAGE_TOTAL_KEY: str = "pageTotal"
    PAGINATE_PAGES_COUNT_KEY: str = "pagesCount"
    PAGINATE_PAGE_NUMBER_KEY: str = "pageNumber"
    PAGINATE_DEFAULT_PAGE_NUMBER: int = 0
    PAGINATE_DEFAULT_PAGE_SIZE: int = 20
    PAGINATE_STRICT: bool = False

    @classmethod
    def _get_context_and_path(cls: type, **kwargs: Any) -> Tuple["Aixplain", str, Optional[str]]:
        """Get context and resource path for listing operations."""
        # Use dict constructor instead of TypedDict unpacking for better mypy
        # support
        params_dict = dict(kwargs)
        custom_path = params_dict.get("resource_path")
        resource_path = getattr(cls, "RESOURCE_PATH", "")
        context = getattr(cls, "context", None)

        if context is None:
            raise ResourceError("Context is required for resource listing")

        return context, resource_path, custom_path

    @classmethod
    def _deserialize_items(cls: type, items: List[dict], context: "Aixplain") -> Tuple[List[ResourceT], List[str]]:
        """Build resource instances from response items, reporting failures.

        Errors are returned alongside the successfully built resources instead of
        being swallowed, so that :meth:`_build_page` can decide whether to raise
        (under ``strict``) or to correct ``Page.total`` so it never counts a
        record the page does not contain (the default).

        Args:
            items: The raw records from the paginated response.
            context: The Aixplain context to attach to each resource.

        Returns:
            Tuple[List[ResourceT], List[str]]: The resources that were built and
            a message per record that could not be deserialized.
        """
        resources: List[ResourceT] = []
        errors: List[str] = []
        for index, item in enumerate(items):
            # Flatten assetInfo structure before deserialization
            item = _flatten_asset_info(dict(item)) if isinstance(item, dict) else item
            # Use dataclasses_json's from_dict to handle field aliasing
            # This will automatically map API field names to dataclass field
            # names
            if isinstance(cls, HasFromDict):
                try:
                    obj = cls.from_dict(item)
                except Exception as e:
                    logger.warning("Skipping item during %s deserialization: %s", cls.__name__, e)
                    errors.append(f"item[{index}]: {e}")
                    continue
            else:
                # Fallback for classes without from_dict. It fails the same way
                # from_dict does (a non-mapping record, an unexpected field), so
                # report it rather than letting a raw TypeError escape a call the
                # caller asked to be lenient.
                try:
                    obj = cls(**item)  # type: ignore[call-arg]
                except Exception as e:
                    logger.warning("Skipping item during %s deserialization: %s", cls.__name__, e)
                    errors.append(f"item[{index}]: {e}")
                    continue
            setattr(obj, "context", context)
            # Remember which keys the backend actually reported, so save() can
            # tell "server said null" from "server never mentioned it". The
            # fallback branch above accepts any resource-shaped class, so this
            # stays optional.
            record_server_fields = getattr(obj, "_record_server_fields", None)
            if callable(record_server_fields):
                record_server_fields(item)
            # Set the saved state to match the loaded state
            obj._update_saved_state()
            resources.append(obj)
        return resources, errors

    @classmethod
    def _build_resources(cls: type, items: List[dict], context: "Aixplain") -> List[ResourceT]:
        """Build resource instances from response items.

        .. deprecated::
            :meth:`_build_page` no longer calls this method, so overriding it
            no longer customises listings. It is kept only for callers that
            build resources directly. Override :meth:`_deserialize_items`
            instead — that is the hook listings use, and it reports the
            deserialization errors this wrapper discards.
        """
        resources, _ = cls._deserialize_items(items, context)
        return resources

    @classmethod
    def _populate_base_filters(cls: type, params: BaseSearchParams) -> dict:
        """Populate common filters for listing operations."""
        filters = {}

        if params.get("query") is not None:
            filters["q"] = params["query"]

        if params.get("ownership") is not None:
            ownership = params["ownership"]
            if isinstance(ownership, (list, tuple, set)):
                filters["ownership"] = _filter_values(ownership)
            else:
                filters["ownership"] = _filter_value(ownership)

        if params.get("sort_by") is not None:
            filters["sortBy"] = _filter_value(params["sort_by"])

        if params.get("sort_order") is not None:
            filters["sortOrder"] = _filter_value(params["sort_order"])

        return filters

    @classmethod
    @_deprecates_per_call_api_key
    def search(cls: type, **kwargs: Unpack[SearchParamsT]) -> Page[ResourceT]:
        """Search resources across the first n pages with optional filtering.

        A record the API returns but this client cannot deserialize is logged
        and skipped rather than failing the whole listing; ``Page.total`` is
        reduced by the number skipped and ``Page.skipped`` reports the count,
        so ``page.total`` never counts a record the page does not contain.
        Pass ``strict=True`` (or set ``PAGINATE_STRICT``) to raise
        :class:`ResourceError` on such a record instead.

        A response that carries no readable item list at all always raises:
        there is nothing to count, and an empty page would be
        indistinguishable from a search that genuinely matched nothing.

        Args:
            kwargs: The keyword arguments.

        Returns:
            Page[ResourceT]: Page of BaseResource instances

        Raises:
            ResourceError: If the response envelope carries no item list, or if
                a returned record cannot be deserialized and ``strict`` is on.
        """
        # Set default pagination values
        default_page_number = getattr(cls, "PAGINATE_DEFAULT_PAGE_NUMBER", 0)
        default_page_size = getattr(cls, "PAGINATE_DEFAULT_PAGE_SIZE", 20)

        kwargs.setdefault("page_number", default_page_number)
        kwargs.setdefault("page_size", default_page_size)

        # Get context and path
        context, resource_path, custom_path = cls._get_context_and_path(**kwargs)

        # Build path and filters
        paginate_path = cls._populate_path(resource_path, custom_path)
        params_dict = dict(kwargs)
        filters = cls._populate_filters(params_dict)

        # Make request
        paginate_method = getattr(cls, "PAGINATE_METHOD", "post")
        response = context.client.request(paginate_method, paginate_path, json=filters)

        return cls._build_page(response, context, **kwargs)

    @classmethod
    def _extract_page_items(cls: type, json_data: Any, paginate_items_key: Optional[str]) -> List[Any]:
        """Return the record list carried by a paginated response envelope.

        An envelope the client cannot read is a failure, not an empty page: a
        renamed items key, or a 200 body that is actually an error report,
        would otherwise be indistinguishable from "this search matched
        nothing". A present item list — including an empty one, or an explicit
        ``null`` — is passed through as the empty page it genuinely is.

        Args:
            json_data: The decoded response body.
            paginate_items_key: The envelope key holding the records, or None
                for endpoints that answer with a bare array.

        Returns:
            List[Any]: The raw records to deserialize.

        Raises:
            ResourceError: If the response carries no usable item list.
        """
        # A bare array is usable whatever the configured key: some list
        # endpoints (API keys) answer that way while inheriting the default.
        if isinstance(json_data, list):
            return json_data

        if not isinstance(json_data, dict):
            raise ResourceError(
                f"{cls.__name__}: paginated response is a {type(json_data).__name__}, "
                "not a list of records or an envelope containing one."
            )

        if not paginate_items_key:
            raise ResourceError(
                f"{cls.__name__}: paginated response is an object, but this resource expects a bare array. "
                f"Keys returned: {sorted(json_data)}."
            )

        if paginate_items_key not in json_data:
            raise ResourceError(
                f"{cls.__name__}: paginated response is missing the {paginate_items_key!r} key, "
                f"so it carries no results to read. Keys returned: {sorted(json_data)}."
            )

        items = json_data[paginate_items_key]
        # An explicit null is how some endpoints spell "no results".
        if items is None:
            return []
        if not isinstance(items, list):
            raise ResourceError(
                f"{cls.__name__}: paginated response {paginate_items_key!r} is a "
                f"{type(items).__name__}, not a list of records."
            )
        return items

    @classmethod
    def _page_count(cls: type, json_data: Any, total: int, items: List[Any], page_size: Any) -> int:
        """Return the number of pages a paginated search spans.

        Reads the backend's ``pagesCount`` (``PAGINATE_PAGES_COUNT_KEY``) and
        falls back to ``ceil(total / page_size)``. The backend's ``pageTotal``
        is deliberately not used: it is the number of items on *this* page, so
        a loop bounded by it skips or over-fetches pages (BUG-1459).

        Args:
            json_data: The decoded response body.
            total: The backend's total record count (before any skip correction).
            items: The raw records on this page.
            page_size: The requested page size, if known.

        Returns:
            int: The number of pages.
        """

        def _count(value: Any) -> bool:
            return isinstance(value, int) and not isinstance(value, bool) and value >= 0

        pages_key = getattr(cls, "PAGINATE_PAGES_COUNT_KEY", "pagesCount")
        if pages_key and isinstance(json_data, dict) and _count(json_data.get(pages_key)):
            return json_data[pages_key]
        if _count(page_size) and page_size > 0:
            return math.ceil(total / page_size)
        return 1 if items else 0

    @classmethod
    def _build_page(cls: type, response: "Any", context: "Aixplain", **kwargs: Any) -> Page[ResourceT]:
        """Build a page of resources from the response.

        Accepts either a requests.Response or already-decoded dict/list. A
        missing ``total`` / ``pagesCount`` falls back to the computed default,
        but an envelope that carries no usable item list at all is reported:
        a renamed envelope, or a 200 error body, must not be indistinguishable
        from "no results". A present-but-empty (or explicitly ``null``) item
        list is a genuinely empty page and stays one.

        Records inside a usable envelope are treated leniently by default: each
        one that cannot be deserialized is logged and skipped, and ``total`` is
        corrected so it never counts a record the page does not contain.

        Raises:
            ResourceError: If the response carries no usable item list, or if a
                returned record cannot be deserialized and ``strict`` is on.
        """
        if hasattr(response, "json"):
            json_data = response.json()
        else:
            json_data = response

        # Check for override in kwargs first, then fall back to class attribute
        paginate_items_key = kwargs.get("paginate_items_key") or getattr(cls, "PAGINATE_ITEMS_KEY", "items")
        items = cls._extract_page_items(json_data, paginate_items_key)

        total = len(items)
        paginate_total_key = getattr(cls, "PAGINATE_TOTAL_KEY", "total")
        if paginate_total_key and isinstance(json_data, dict):
            total = json_data.get(paginate_total_key, total)
        if not isinstance(total, int) or isinstance(total, bool):
            total = len(items)

        page_total = cls._page_count(json_data, total, items, kwargs.get("page_size"))

        # Build resources using shared method
        results, errors = cls._deserialize_items(items, context)

        skipped = len(errors)
        if skipped:
            strict = kwargs.get("strict")
            if strict is None:
                strict = getattr(cls, "PAGINATE_STRICT", False)
            if strict:
                raise ResourceError(
                    f"Failed to deserialize {skipped} of {len(items)} {cls.__name__} record(s) "
                    f"returned by the API; pass strict=False to skip them. "
                    f"Details: {'; '.join(errors[:3])}"
                )
            # Lenient default: one record the client cannot model — a new enum
            # value, say — must not cost the caller the whole listing. The
            # drops are logged per record by _deserialize_items and summarised
            # here, and ``total`` never counts a record we did not return:
            # ``total`` spans every page, so subtract this page's drops rather
            # than collapsing it to ``len(results)``.
            logger.warning(
                "%s: skipped %d of %d record(s) returned by the API; pass strict=True to raise instead. Details: %s",
                cls.__name__,
                skipped,
                len(items),
                "; ".join(errors[:3]),
            )
            total = max(total - skipped, len(results))

        return Page(
            results=results,
            total=total,
            page_number=kwargs["page_number"],
            page_total=page_total,
            skipped=skipped,
        )

    @classmethod
    def _populate_path(cls, path: str, custom_path: Optional[str] = None) -> str:
        """Populate the path for pagination.

        Args:
            path: str: The path to populate.
            custom_path: str, optional: Custom resource path to use instead.

        Returns:
            str: The populated path.
        """
        base_path = custom_path if custom_path is not None else path
        paginate_path = getattr(cls, "PAGINATE_PATH", "paginate")
        if paginate_path:
            return f"{base_path}/{paginate_path}"
        return base_path

    @classmethod
    def _populate_filters(cls, params: dict) -> dict:
        """Populate the filters for pagination.

        Args:
            params: dict: The parameters to populate.

        Returns:
            dict: The populated filters.
        """
        # Convert to BaseSearchParams for type safety
        list_params = BaseSearchParams(**params)
        filters = cls._populate_base_filters(list_params)

        # Add pagination-specific filters
        if params.get("page_number") is not None:
            filters["pageNumber"] = params["page_number"]

        if params.get("page_size") is not None:
            filters["pageSize"] = params["page_size"]

        return filters


class GetResourceMixin(BaseMixin, Generic[GetParamsT, ResourceT]):
    """Mixin for getting a resource."""

    @classmethod
    @_deprecates_per_call_api_key
    def get(cls: type, id: Any, host: Optional[str] = None, **kwargs: Unpack[GetParamsT]) -> ResourceT:
        """Retrieve a single resource by its ID (or other get parameters).

        Args:
            id: Any: The ID of the resource to get.
            host: str, optional: The host parameter to pass to the backend (default: None).
            kwargs: Get parameters to pass to the request.

        Returns:
            BaseResource: Instance of the BaseResource class.

        Raises:
            ValueError: If 'RESOURCE_PATH' is not defined by the subclass.
        """
        resource_path = kwargs.pop("resource_path", None) or getattr(cls, "RESOURCE_PATH", "")
        context = getattr(cls, "context", None)
        if context is None:
            raise ResourceError("Context is required for resource operations")

        encoded_id = encode_resource_id(id)
        path = f"{resource_path}/{encoded_id}"

        # Add host parameter as query parameter if provided
        if host is not None:
            kwargs["params"] = {"host": host}

        # ``api_key`` is inert (the client supplies auth) and is not a ``requests``
        # kwarg; ``resource_path`` was already popped above. Same root cause as
        # ``delete`` (BUG-1091).
        kwargs = {k: v for k, v in kwargs.items() if k not in _SDK_REQUEST_KEYS}

        return cls._from_row(context.client.get(path, **kwargs), context, id=id)

    @classmethod
    def from_row(cls: type, row: dict) -> ResourceT:
        """Build an instance from a raw backend row, without fetching it.

        Does exactly what ``get`` does with the response (for most resources:
        lifts ``assetInfo`` into ``path``, deserializes, binds the client and
        marks the instance as saved). Use it for rows you already hold, such as
        a batch or cached search response. The row is deep-copied first, so
        neither this call nor later edits to the instance change it.

        Example::

            model = aix.Model.from_row(row)

        Args:
            row: The resource as the backend returns it (camelCase keys).

        Returns:
            The resource instance, bound to the client the class came from.

        Raises:
            ResourceError: If the class is not bound to a client (use
                ``aix.Model.from_row``, not ``Model.from_row``), or the row
                cannot be deserialized.
        """
        context = getattr(cls, "context", None)
        if context is None:
            raise ResourceError(
                f"{cls.__name__}.from_row needs a client; call it on the client's class, e.g. aix.{cls.__name__}"
            )
        if not isinstance(row, dict):
            raise ResourceError(f"{cls.__name__}.from_row expects a dict row, got {type(row).__name__}")
        return cls._from_row(deepcopy(row), context, id=row.get("id"))

    @classmethod
    def _from_row(cls: type, row: Any, context: Any, id: Any = None) -> ResourceT:
        """Build an instance from a backend row, exactly as ``get`` returns it."""
        # Flatten assetInfo structure before deserialization; the shallow copy
        # leaves the caller's raw row untouched.
        obj = _flatten_asset_info(dict(row)) if isinstance(row, dict) else row

        if isinstance(cls, HasFromDict):
            try:
                instance = cls.from_dict(obj)
            except Exception as e:
                raise ResourceError(f"Failed to deserialize {cls.__name__} (id={id}): {e}") from e
        else:
            instance = cls(**obj)  # type: ignore[call-arg]
        setattr(instance, "context", context)
        # Remember which keys the backend actually reported, so save() can tell
        # "server said null" from "server never mentioned it". The ``cls(**obj)``
        # fallback above accepts any resource-shaped class, so this stays optional.
        record_server_fields = getattr(instance, "_record_server_fields", None)
        if callable(record_server_fields):
            record_server_fields(obj)
        # Set the saved state to match the loaded state
        instance._update_saved_state()
        return instance


class DeleteResourceMixin(BaseMixin, Generic[DeleteParamsT, DeleteResultT]):
    """Mixin for deleting a resource."""

    DELETE_RESPONSE_CLASS: type = DeleteResult  # Default response class

    def build_delete_payload(self, **kwargs: Unpack[DeleteParamsT]) -> dict:
        """Build the payload for the delete action.

        This method can be overridden by subclasses to provide custom payload
        construction for delete operations.
        """
        # Default behavior - no payload for simple delete operations
        return kwargs

    def build_delete_url(self, **kwargs: Unpack[DeleteParamsT]) -> str:
        """Build the URL for the delete action.

        This method can be overridden by subclasses to provide custom URL
        construction. The default implementation uses the resource path with
        the resource ID.

        Returns:
            str: The URL to use for the delete action
        """
        assert getattr(self, "RESOURCE_PATH"), "Subclasses of 'BaseResource' must specify 'RESOURCE_PATH'"

        self._ensure_valid_state()

        resource_path = kwargs.pop("resource_path", None) or getattr(self, "RESOURCE_PATH", "")
        return f"{resource_path}/{self.encoded_id}"

    def handle_delete_response(self, response: Any, **kwargs: Unpack[DeleteParamsT]) -> DeleteResultT:
        """Handle the response from a delete request.

        This method can be overridden by subclasses to handle different
        response patterns. The default implementation creates a simple
        success response.

        Args:
            response: The raw response from the API (may be Response object or dict)
            **kwargs: Delete parameters

        Returns:
            DeleteResult instance from the configured response class
        """
        # Create a success response with basic information
        response_class = getattr(self, "DELETE_RESPONSE_CLASS", DeleteResult)

        # Store the resource info before marking as deleted
        deleted_id = self.id

        # Mark the resource as deleted
        self.mark_as_deleted()

        # Build response data manually since delete endpoints don't return JSON
        response_data = {
            "status": "SUCCESS",
            "completed": True,
            "deleted_id": deleted_id,
        }

        # Create the result object directly instead of using from_dict
        result = response_class(**response_data)
        result._raw_data = response  # Store raw response separately

        return result

    # Optional hook methods - only implement what you need
    def before_delete(self, *args: Any, **kwargs: Unpack[DeleteParamsT]) -> Optional[DeleteResultT]:
        """Optional callback called before the resource is deleted.

        Override this method to add custom logic before deleting.

        Args:
            *args: Positional arguments passed to the delete operation
            **kwargs: Keyword arguments passed to the delete operation

        Returns:
            Optional[DeleteResultT]: If not None, this result will be returned early,
                                   bypassing the actual delete operation. If None, the
                                   delete operation will proceed normally.
        """
        return None

    def after_delete(
        self,
        result: Union[DeleteResultT, Exception],
        *args: Any,
        **kwargs: Unpack[DeleteParamsT],
    ) -> Optional[DeleteResultT]:
        """Optional callback called after the resource is deleted.

        Override this method to add custom logic after deleting.

        Args:
            result: The result from the delete operation (DeleteResultT on success,
                   Exception on failure)
            *args: Positional arguments that were passed to the delete operation
            **kwargs: Keyword arguments that were passed to the delete operation

        Returns:
            Optional[DeleteResultT]: If not None, this result will be returned instead
                                   of the original result. If None, the original result
                                   will be returned.
        """
        return None

    @_deprecates_per_call_api_key
    @with_hooks
    def delete(self, *args: Any, **kwargs: Unpack[DeleteParamsT]) -> DeleteResultT:
        """Delete a resource.

        Returns:
            DeleteResultT: The result of the delete operation
        """
        self._ensure_valid_state()

        # Build the delete URL
        delete_url = self.build_delete_url(**kwargs)

        # ``resource_path`` was consumed by build_delete_url and ``api_key`` is
        # inert (the client supplies auth); neither is a ``requests`` kwarg.
        # Forwarding them made ``delete(resource_path=…)`` raise TypeError deep
        # inside requests (BUG-1091).
        request_kwargs = {k: v for k, v in kwargs.items() if k not in _SDK_REQUEST_KEYS}

        # Execute the delete operation (delete endpoints don't return JSON)
        response = self.context.client.request_raw("delete", delete_url, **request_kwargs)

        # Handle the response using the extensible response handler
        return self.handle_delete_response(response, **kwargs)

    def mark_as_deleted(self) -> None:
        """Mark the resource as deleted by clearing its ID and setting deletion flag."""
        self.id = None
        self._deleted = True


def _float_from_mapping(mapping: dict, *keys: str) -> Optional[float]:
    """Return the first *keys* entry in *mapping* that coerces to float, else None."""
    for key in keys:
        if key not in mapping:
            continue
        value = mapping[key]
        if value is None:
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return None


def _sum_step_credits(steps: List[Any]) -> Optional[float]:
    """Sum per-step credit fields when present on agent step dicts."""
    total = 0.0
    found = False
    for step in steps:
        if not isinstance(step, dict):
            continue
        part = _float_from_mapping(step, "usedCredits", "used_credits", "credits")
        if part is not None:
            found = True
            total += part
    return total if found else None


def _runtime_from_step_timestamps(steps: List[Any]) -> Optional[float]:
    """Approximate wall time from first step ``start_time`` to last ``end_time``."""
    first_start = None
    last_end = None
    for step in steps:
        if not isinstance(step, dict):
            continue
        start_val = step.get("start_time") or step.get("startTime")
        end_val = step.get("end_time") or step.get("endTime")
        if start_val is not None and first_start is None:
            try:
                first_start = datetime.fromisoformat(str(start_val).replace("Z", "+00:00"))
            except ValueError:
                pass
        if end_val is not None:
            try:
                last_end = datetime.fromisoformat(str(end_val).replace("Z", "+00:00"))
            except ValueError:
                pass
    if first_start is not None and last_end is not None:
        delta = (last_end - first_start).total_seconds()
        return float(delta) if delta >= 0 else None
    return None


def _extract_run_time_and_used_credits(raw: dict) -> Tuple[float, float]:
    """Resolve ``run_time`` and ``used_credits`` from heterogeneous run/poll JSON.

    Some backends omit top-level ``runTime`` / ``usedCredits`` or use snake_case.
    Metrics may appear under ``data.executionStats`` (``runtime`` / ``credits``) or
    on individual steps (``usedCredits`` / ``used_credits``).
    """
    run_time = _float_from_mapping(raw, "runTime", "run_time")
    used_credits = _float_from_mapping(raw, "usedCredits", "used_credits")

    data = raw.get("data")
    if isinstance(data, dict):
        stats = data.get("executionStats") or data.get("execution_stats")
        if isinstance(stats, dict):
            es_rt = _float_from_mapping(stats, "runtime", "runTime", "run_time", "duration")
            es_uc = _float_from_mapping(
                stats,
                "credits",
                "usedCredits",
                "used_credits",
                "totalCredits",
                "total_credits",
            )
            if es_rt is not None:
                if run_time is None or (run_time == 0.0 and es_rt != 0.0):
                    run_time = es_rt
            if es_uc is not None:
                if used_credits is None or (used_credits == 0.0 and es_uc != 0.0):
                    used_credits = es_uc

        steps = data.get("steps")
        if isinstance(steps, list) and steps:
            step_uc = _sum_step_credits(steps)
            if step_uc is not None and (used_credits is None or (used_credits == 0.0 and step_uc != 0.0)):
                used_credits = step_uc
            step_rt = _runtime_from_step_timestamps(steps)
            if step_rt is not None and (run_time is None or (run_time == 0.0 and step_rt != 0.0)):
                run_time = step_rt

    if run_time is None:
        run_time = 0.0
    if used_credits is None:
        used_credits = 0.0
    return float(run_time), float(used_credits)


class RunnableResourceMixin(BaseMixin, Generic[RunParamsT, ResultT]):
    """Mixin for runnable resources."""

    RUN_ACTION_PATH: str = "run"
    RESPONSE_CLASS: type = Result  # Default response class

    # Run kwargs emitted as per-run request headers, in wire order. Single source
    # of truth: ``_headers_for_run`` builds from it, and Model derives its
    # ``_SDK_ONLY_PARAMS`` from it, so adding a header here cannot be forgotten in
    # one of the payload filters (a merge once dropped such a duplicated entry).
    _RUN_HEADER_KEYS: tuple[tuple[str, str], ...] = (
        ("identifier", "x-user-id"),
        ("session_id", "x-session-id"),
        ("agent_name", "x-agent"),
    )

    # SDK-only keys: never forwarded to build_run_payload / build_run_url.
    # NOTE: ``identifier`` is intentionally NOT excluded here — for Agent runs it
    # is a legitimate execution-config body field (see Agent). Model/Tool, where
    # it is header-only, add it to their own override so it never leaks into the
    # model/action input payload.
    #
    # ``session_id`` and ``agent_name`` ARE excluded here (unlike ``identifier``):
    # both are header-only for every runnable, since no run params type declares
    # either as a body field. The Agent session path takes ``session=`` (a Session
    # or id) and routes through ``POST /v1/sessions/{id}/messages``, so a
    # top-level ``session_id`` kwarg is purely the per-run correlation channel
    # emitted as ``x-session-id``; ``agent_name`` is likewise only the calling
    # agent's name, emitted as ``x-agent``.
    #
    # ``api_key`` / ``resource_path`` (``_SDK_REQUEST_KEYS``) are excluded for a
    # different reason: they are declared on ``BaseParams`` for *every* operation,
    # so they can arrive on a run call, and neither is a backend body field.
    # ``api_key`` in particular authenticated nothing — its only observable effect
    # was riding into the model input body and the supplier's prompt logs
    # (BUG-1091).
    #
    # The ``progress_*`` trio configures the client-side progress display (the
    # ``show_progress`` toggle already lived here) and ``_progress_tracker`` is
    # the live display object an owning ``run()`` hands down to ``on_poll``.
    # ``before_run`` / ``after_run`` / ``on_poll`` still receive the
    # *unfiltered* kwargs, so the tracker keeps seeing them — only the
    # payload/URL builders are filtered.
    _RUN_CONTROL_KEYS: frozenset[str] = (
        frozenset(
            {
                "run_retries",
                "run_retry_wait",
                "timeout",
                "wait_time",
                "show_progress",
                "progress_format",
                "progress_verbosity",
                "progress_truncate",
                "_progress_tracker",
                "session_id",
                "agent_name",
            }
        )
        | _SDK_REQUEST_KEYS
    )

    @staticmethod
    def _is_retryable_run_error(exc: BaseException) -> bool:
        """Return True if a failed *submission* may succeed on retry.

        An explicit ``retryable`` on the error wins; only errors with no opinion
        fall through to the status-code heuristic, where ``0`` means "no HTTP
        response at all" (a transport failure). Business ``FAILED`` responses
        carry ``retryable=False`` precisely so they stop sharing that sentinel.
        """
        if not isinstance(exc, APIError):
            return False
        explicit = getattr(exc, "retryable", None)
        if explicit is not None:
            return bool(explicit)
        code = exc.status_code
        return code == 0 or code == 429 or code >= 500

    @staticmethod
    def _run_retry_settings(kwargs: dict) -> tuple[int, float]:
        """Parse run_retries and run_retry_wait from run kwargs."""
        run_retries = max(0, int(kwargs.get("run_retries", 0) or 0))
        run_retry_wait = float(kwargs.get("run_retry_wait", 1.0) or 0.0)
        return run_retries, max(run_retry_wait, 0.0)

    def _submit_with_retries(self, **kwargs: Unpack[RunParamsT]) -> ResultT:
        """POST the run, retrying only retryable *submission* failures.

        The retry boundary deliberately covers the POST alone: a submission is
        billable and not idempotent, so polling must never re-enter this loop —
        a poll-time network blip used to re-submit an already-running job
        (BUG-1090).

        Args:
            **kwargs: Run parameters, including ``run_retries`` / ``run_retry_wait``.

        Returns:
            Response instance from the configured response class.

        Raises:
            APIError: If the submission fails and is not retryable, or if every
                attempt has been used.
        """
        run_retries, run_retry_wait = self._run_retry_settings(kwargs)
        timeout = _caller_timeout_seconds(kwargs)
        start = time.time()
        # The loop calls ``_post_and_handle_run`` directly (no helper frame) so
        # warnings raised in ``build_run_payload`` keep a fixed stacklevel.
        for attempt in range(run_retries + 1):
            try:
                if timeout is None:
                    return self._post_and_handle_run(**kwargs)
                # The caller's ``timeout`` also bounds the submission itself: for
                # a sync-only model the POST *is* the whole execution, so without
                # this ``run(timeout=5)`` could block for the client's 300s read
                # timeout (BUG-1462).
                remaining = timeout - (time.time() - start)
                if remaining <= 0:
                    raise TimeoutError(f"Operation timed out after {timeout} seconds")
                return self._post_and_handle_run(_request_timeout=remaining, **kwargs)
            except APIError as e:
                if not self._is_retryable_run_error(e) or attempt >= run_retries:
                    raise
                # Jittered: a platform blip otherwise makes every client
                # re-submit in the same instant (BUG-942).
                sleep_with_jitter(run_retry_wait)

        raise RuntimeError("run submission retry loop exhausted without return")

    def _retry_submission(self, submit: Callable[[], ResultT], kwargs: dict) -> ResultT:
        """Call ``submit`` honouring ``run_retries`` / ``run_retry_wait``.

        Only retryable ``APIError`` failures are retried (see
        :meth:`_is_retryable_run_error`); anything else propagates at once.
        """
        run_retries, run_retry_wait = self._run_retry_settings(kwargs)
        for attempt in range(run_retries + 1):
            try:
                return submit()
            except APIError as e:
                if not self._is_retryable_run_error(e) or attempt >= run_retries:
                    raise
                # Jittered: a platform blip otherwise makes every client
                # re-submit in the same instant (BUG-942).
                sleep_with_jitter(run_retry_wait)

        raise RuntimeError("run submission retry loop exhausted without return")

    # Whether ``timeout=None`` is a meaningful value for ``run()``. Agent sets
    # this: there ``None`` means "derive the budget from the run's duration".
    _POLL_TIMEOUT_NONE_IS_DEFAULT = False

    def _validate_poll_kwargs(self, kwargs: Dict[str, Any]) -> None:
        """Reject poll budgets that would otherwise fail only after the run is billed.

        ``sync_poll`` reads ``timeout``/``wait_time`` after the POST, so
        ``timeout=None`` used to raise ``TypeError`` and ``timeout=0`` a
        ``TimeoutError`` -- each with a billed job left running (BUG-1095).

        Raises:
            ValueError: ``timeout`` is not a positive number, or ``wait_time``
                is not a non-negative number.
        """

        def _is_number(value: Any) -> bool:
            return isinstance(value, (int, float)) and not isinstance(value, bool)

        if "timeout" in kwargs:
            timeout = kwargs["timeout"]
            if not (timeout is None and self._POLL_TIMEOUT_NONE_IS_DEFAULT):
                # ``not timeout > 0`` (not ``timeout <= 0``) also rejects NaN,
                # which would otherwise never expire the poll loop.
                if not _is_number(timeout) or not timeout > 0:
                    raise ValueError(f"timeout must be a positive number of seconds, got {timeout!r}")
        if "wait_time" in kwargs:
            wait_time = kwargs["wait_time"]
            if not _is_number(wait_time) or not wait_time >= 0:
                raise ValueError(f"wait_time must be a non-negative number of seconds, got {wait_time!r}")

    def _begin_run(self, **kwargs: Unpack[RunParamsT]) -> Optional[ResultT]:
        """Invoke before_run; return early result or None to continue."""
        before_method = getattr(self, "before_run", None)
        if before_method:
            early_result = before_method(**kwargs)
            if early_result is not None:
                return early_result
        return None

    def _payload_kwargs_for_run(self, kwargs: dict) -> dict:
        """Kwargs for payload/URL builders excluding SDK orchestration keys."""
        return {k: v for k, v in kwargs.items() if k not in self._RUN_CONTROL_KEYS}

    def _headers_for_run(self, kwargs: dict) -> Optional[dict]:
        """Build per-run headers from optional runtime metadata.

        Emits the ``_RUN_HEADER_KEYS`` mapping: ``identifier`` → ``x-user-id``
        (caller identity), ``session_id`` → ``x-session-id`` (conversation the run
        belongs to), and ``agent_name`` → ``x-agent`` (the agent making the call).
        All are optional and independent: a key that is absent or ``None`` simply
        omits its header, and with none present this returns ``None`` so no headers
        are attached.

        Raises:
            ValueError: If a value is not ASCII. HTTP header values cannot carry
                non-ASCII text, and the underlying stack would otherwise fail
                deep inside ``send()`` with a bare ``UnicodeEncodeError`` that
                names neither the run kwarg nor the header.
        """
        headers = {}
        for key, header in self._RUN_HEADER_KEYS:
            value = kwargs.get(key)
            if value is not None:
                headers[header] = self._validate_header_value(key, header, str(value))
        return headers or None

    @staticmethod
    def _validate_header_value(key: str, header: str, value: str) -> str:
        """Return *value* unchanged, or raise if it cannot be sent as a header.

        Never sanitizes: a caller who named an agent ``"Ürün Asistanı"`` gets told
        the name cannot ride in ``x-agent``, rather than silently having it
        transliterated or dropped and then wondering why downstream attribution
        shows something else.
        """
        if not value.isascii():
            raise ValueError(f"{key} {value!r} cannot be sent as the {header} header: header values must be ASCII")
        return value

    def _post_and_handle_run(
        self, *, _request_timeout: Optional[float] = None, **kwargs: Unpack[RunParamsT]
    ) -> ResultT:
        """Single POST + handle_run_response (no retries, no before_run).

        Args:
            _request_timeout: Remaining caller budget in seconds. When given it
                becomes the POST's read timeout and a read timeout is raised as
                :class:`~aixplain.v2.exceptions.TimeoutError` (never retried, as
                the submission may already have landed). ``None`` keeps the
                client default.
            **kwargs: Run parameters.
        """
        self._ensure_valid_state()
        payload_input = self._payload_kwargs_for_run(kwargs)
        payload = self.build_run_payload(**payload_input)
        run_url = self.build_run_url(**payload_input)
        request_kwargs = {"json": payload}
        headers = self._headers_for_run(kwargs)
        if headers:
            request_kwargs["headers"] = headers
        if _request_timeout is not None:
            request_kwargs["timeout"] = _request_timeout_for_budget(self.context.client, _request_timeout)
        try:
            response = self.context.client.request("post", run_url, **request_kwargs)
        except requests.exceptions.ReadTimeout as e:
            if _request_timeout is None:
                raise
            raise TimeoutError(f"Run submission did not complete within {_request_timeout:.1f}s") from e
        return self.handle_run_response(response, **kwargs)

    def _apply_after_run(self, result: ResultT, **kwargs: Unpack[RunParamsT]) -> ResultT:
        """Invoke after_run hook when present."""
        after_method = getattr(self, "after_run", None)
        if after_method:
            custom_result = after_method(result, **kwargs)
            if custom_result is not None:
                return custom_result
        return result

    def _apply_after_run_failure(self, error: BaseException, **kwargs: Unpack[RunParamsT]) -> None:
        """Invoke ``after_run`` with a failure, discarding its return value.

        ``run()`` had no exception handling at all, so ``sync_poll``'s
        ``TimeoutError`` and terminal ``APIError``s bypassed ``after_run`` and
        any teardown it owns -- notably the agent progress display thread, which
        then printed to stdout 20 times a second for the life of the process
        (BUG-943).

        The hook's return value is deliberately ignored: a hook may not turn a
        raised run into a returned result. A hook that itself raises is logged
        and swallowed so it can never mask the caller's original exception.
        """
        after_method = getattr(self, "after_run", None)
        if after_method is None:
            return
        try:
            after_method(error, **kwargs)
        except Exception:
            logger.warning("after_run hook raised while handling %r", error, exc_info=True)

    def build_run_payload(self, **kwargs: Unpack[RunParamsT]) -> dict:
        """Build the payload for the run action.

        This method automatically handles dataclass serialization if the run
        parameters are dataclasses with @dataclass_json decorator.
        """
        # Default behavior for TypedDict or other parameter types
        return kwargs

    def build_run_url(self, **kwargs: Unpack[RunParamsT]) -> str:
        """Build the URL for the run action.

        This method can be overridden by subclasses to provide custom URL
        construction. The default implementation uses the resource path with
        the run action.

        Returns:
            str: The URL to use for the run action
        """
        assert getattr(self, "RESOURCE_PATH"), "Subclasses of 'BaseResource' must specify 'RESOURCE_PATH'"

        self._ensure_valid_state()

        run_action_path = getattr(self, "RUN_ACTION_PATH", None)
        path = f"{self.RESOURCE_PATH}/{self.encoded_id}"
        if run_action_path:
            path += f"/{run_action_path}"

        return path

    def handle_run_response(self, response: dict, **kwargs: Unpack[RunParamsT]) -> ResultT:
        """Handle the response from a run request.

        This method can be overridden by subclasses to handle different
        response patterns. The default implementation assumes a polling URL
        in the 'data' field.

        Args:
            response: The raw response from the API
            **kwargs: Run parameters

        Returns:
            Response instance from the configured response class
        """
        status = response.get("status", "IN_PROGRESS")
        data = response.get("data")

        # Check for polling URL in data field (legacy format). A successful
        # response may also contain a URL as final data, such as generated media.
        if status == "IN_PROGRESS" and data and isinstance(data, str) and data.startswith("http"):
            # This is a polling URL case
            response_class = getattr(self, "RESPONSE_CLASS", Result)
            return response_class.from_dict(
                {
                    "status": status,
                    "url": data,
                    "completed": False,
                    "requestId": response.get("requestId"),
                }
            )
        elif status == "IN_PROGRESS" and data:
            # This is a polling URL case
            response_class = getattr(self, "RESPONSE_CLASS", Result)
            return response_class.from_dict(
                {
                    "status": status,
                    "url": data,
                    "completed": False,
                    "requestId": response.get("requestId"),
                }
            )
        else:
            # Direct response case - pass the entire response to let dataclass_json handle field mapping
            # Check for failed status and raise appropriate error
            if status == "FAILED":
                raise self._operation_failed_error(response)

            response_class = getattr(self, "RESPONSE_CLASS", Result)
            resp_for_parse = dict(response)
            rt, uc = _extract_run_time_and_used_credits(resp_for_parse)
            top_usage_keys = ("runTime", "run_time", "usedCredits", "used_credits")
            if any(k in response for k in top_usage_keys) or rt != 0.0 or uc != 0.0:
                resp_for_parse["runTime"] = rt
                resp_for_parse["usedCredits"] = uc
            result = response_class.from_dict(resp_for_parse)
            result._raw_data = response
            return result

    def _operation_failed_error(self, response: dict) -> APIError:
        """Build the error raised for a ``FAILED`` run response."""
        return create_operation_failed_error(response)

    # Optional hook methods - only implement what you need
    def before_run(self, *args: Any, **kwargs: Unpack[RunParamsT]) -> Optional[ResultT]:
        """Optional callback called before the resource is run.

        Override this method to add custom logic before running.

        Args:
            *args: Positional arguments passed to the run operation
            **kwargs: Keyword arguments passed to the run operation

        Returns:
            Optional[ResultT]: If not None, this result will be returned early,
                             bypassing the actual run operation. If None, the
                             run operation will proceed normally.
        """
        return None

    def after_run(
        self,
        result: Union[ResultT, BaseException],
        *args: Any,
        **kwargs: Unpack[RunParamsT],
    ) -> Optional[ResultT]:
        """Optional callback called after the resource is run.

        Override this method to add custom logic after running.

        Args:
            result: The result from the run operation: ``ResultT`` on success,
                   or the raised ``BaseException`` on failure. This includes
                   ``KeyboardInterrupt`` and ``SystemExit``, so a hook must test
                   ``isinstance(result, BaseException)`` rather than
                   ``Exception`` before treating *result* as a result.
            *args: Positional arguments that were passed to the run operation
            **kwargs: Keyword arguments that were passed to the run operation

        Returns:
            Optional[ResultT]: If not None, this result will be returned instead
                             of the original result. If None, the original result
                             will be returned. On the failure path the return
                             value is ignored and the exception propagates.
        """
        return None

    @_deprecates_per_call_api_key
    def run(self, *args: Any, **kwargs: Unpack[RunParamsT]) -> ResultT:
        """Run the resource synchronously with automatic polling.

        Args:
            *args: Positional arguments (converted to kwargs by subclasses)
            **kwargs: Run parameters including timeout, wait_time, run_retries, run_retry_wait

        Returns:
            Response instance from the configured response class

        Note:
            ``before_run`` runs once per ``run()`` call. Retries (if configured)
            re-submit the POST only, without invoking ``before_run`` again;
            polling happens outside the retry boundary, so a failure while
            watching an already-running job raises instead of starting — and
            billing — a second execution.

            ``after_run`` runs exactly once per ``run()`` call on every exit
            path from the run itself -- success, submission failure, polling
            failure -- so whatever ``before_run`` started is always torn down.
            On the failure path its return value is ignored and the original
            exception propagates. The one path it does not cover is
            ``before_run`` raising: nothing has been set up yet, so a hook must
            not leave a resource live behind a raise of its own.
        """
        # Before _begin_run and the POST: a bad budget must not bill a run
        # that is then abandoned (BUG-1095).
        self._validate_poll_kwargs(kwargs)
        early = self._begin_run(**kwargs)
        if early is not None:
            return self._apply_after_run(early, **kwargs)

        try:
            result = self._submit_with_retries(**kwargs)
            if result.url and not result.completed:
                request_id = getattr(result, "request_id", None)
                try:
                    result = self.sync_poll(result.url, **kwargs)
                except TimeoutError as timeout_exc:
                    # The job keeps running server-side; hand back its id.
                    if timeout_exc.request_id is None:
                        timeout_exc.request_id = request_id
                    raise
                if request_id is not None and hasattr(result, "request_id") and not result.request_id:
                    result.request_id = request_id
        except BaseException as exc:
            # BaseException, not Exception: a Ctrl-C in a notebook leaves the
            # kernel alive, and with it anything before_run started (BUG-943).
            self._apply_after_run_failure(exc, **kwargs)
            raise
        return self._apply_after_run(result, **kwargs)

    @_deprecates_per_call_api_key
    def run_async(self, **kwargs: Unpack[RunParamsT]) -> ResultT:
        """Run the resource asynchronously.

        Args:
            **kwargs: Run parameters specific to the resource type, including
                optional ``run_retries`` and ``run_retry_wait`` for failed POST
                submissions. An immediate ``FAILED`` response is a business
                outcome and is never retried.

        Returns:
            Response instance from the configured RESPONSE_CLASS
        """
        early = self._begin_run(**kwargs)
        if early is not None:
            return early

        try:
            return self._submit_with_retries(**kwargs)
        except BaseException as exc:
            self._apply_after_run_failure(exc, **kwargs)
            raise

    def poll(self, poll_url: str, timeout: Optional[float] = None) -> ResultT:
        """Poll for the result of an asynchronous operation.

        Args:
            poll_url: URL to poll for results
            timeout: Optional upper bound, in seconds, on the *wall clock* this
                single poll may consume -- normally the budget ``sync_poll`` has
                left. It is divided by the number of transport-level attempts
                before being applied as a read timeout, because urllib3 retries a
                timed-out GET underneath ``requests``. When omitted the client's
                own default read timeout applies, which is long enough for one
                hung poll to consume an entire poll budget (BUG-1097).

        Returns:
            Response instance from the configured RESPONSE_CLASS

        Raises:
            UntrustedURLError: If poll_url resolves to a host outside the trusted set
            APIError: If the polling request fails
            OperationFailedError: If the operation has failed
        """
        # A poll URL comes from a response body, so validate the host before the
        # credential is attached. ``client.get`` re-checks; doing it here keeps the
        # error precise instead of being rewrapped as "Polling failed: ..." below.
        self.context.client.ensure_trusted_url(poll_url)
        request_kwargs: dict = {}
        if timeout is not None:
            connect_timeout, read_timeout = _client_timeout_bounds(self.context.client)
            # Divided by the number of transport attempts, because urllib3 may
            # re-send a timed-out GET underneath ``requests``: without this the
            # caller's budget is silently multiplied by ``retry_total + 1``
            # (BUG-1097). Floor at 1s so a nearly-exhausted budget still sends a
            # real request instead of one guaranteed to time out, and never
            # exceed the read timeout the deployment configured.
            attempts = _client_retry_attempts(self.context.client)
            request_kwargs["timeout"] = (connect_timeout, max(1.0, min(timeout / attempts, read_timeout)))
        try:
            # Use context.client for all polling operations
            # If poll_url is a full URL, urljoin will use it directly
            # If it's a relative path, it will be joined with base_url
            response = self.context.client.get(poll_url, **request_kwargs)
        except (APIError, UntrustedURLError):
            # An HTTP error already carries the real status code, the supplier
            # message and the response body. Rewrapping it as status 0 -- the
            # SDK's "no HTTP response at all" sentinel -- lost all three
            # (BUG-1462).
            raise
        except Exception as e:
            # Transport failure: no HTTP response, so status 0 is accurate.
            raise APIError(f"Polling failed: {str(e)}", 0, {"poll_url": poll_url}) from e

        # Handle polling response - use camelCase keys (what backend sends)
        # dataclass_json with config(field_name=...) handles mapping to snake_case
        run_time, used_credits = _extract_run_time_and_used_credits(response)
        data = response.get("data")
        if data is None:
            # Absent data keeps the historical {} shape, but a falsy-but-present
            # value ("", 0, False, []) is passed through unchanged so that a poll
            # returns the same value and type as the synchronous path in
            # handle_run_response.
            data = {}
        data_error = None
        if isinstance(data, dict):
            data_error_details = data.get("errorDetails")
            data_error = data.get("error") or (
                data_error_details.get("message") if isinstance(data_error_details, dict) else None
            )
        error_message = response.get("errorMessage") or data_error
        filtered_response = {
            "status": response.get("status", "IN_PROGRESS"),
            "completed": response.get("completed", False),
            "errorMessage": error_message,
            "url": response.get("url"),
            "result": response.get("result"),
            "supplierError": response.get("supplierError"),
            "data": data,
            "sessionId": response.get("sessionId"),
            "usedCredits": used_credits,
            "runTime": run_time,
            "requestId": response.get("requestId"),
            "usage": response.get("usage"),
            "asset": response.get("asset"),
            "progress": response.get("progress"),
        }
        # An agent run's structured error; only forwarded when sent so the default stays None.
        if response.get("errorDetails") is not None:
            filtered_response["errorDetails"] = response["errorDetails"]
        if response.get("warnings") is not None:
            filtered_response["warnings"] = response["warnings"]
        # A model run's reasoning / tool calls / finish reason, kept so a polled
        # result matches the synchronous path (BUG-1459).
        if response.get("details") is not None:
            filtered_response["details"] = response["details"]
        status = response.get("status", "IN_PROGRESS")

        # Failure handling
        if status == "FAILED":
            raise self._operation_failed_error(response)

        response_class = getattr(self, "RESPONSE_CLASS", Result)

        try:
            result = response_class.from_dict(filtered_response)
        except Exception:
            if filtered_response.get("completed"):
                logger.warning(
                    "Poll response deserialization failed for a completed response. "
                    "Building fallback result from raw data."
                )
                # ``data`` was already defaulted to {} above when the response
                # omitted it, so it is never None here.
                result = response_class.from_dict(
                    {
                        "status": filtered_response["status"],
                        "completed": True,
                        "data": filtered_response["data"],
                    }
                )
            else:
                raise

        # Attach raw response
        result._raw_data = response
        return result

    def _poll_accepts_timeout(self) -> bool:
        """Whether ``self.poll`` accepts the per-request ``timeout`` bound.

        ``poll`` gained ``timeout`` additively, so a third-party subclass may
        still override it with the old ``poll(self, poll_url)`` signature.
        Passing the budget to such an override would raise ``TypeError``; it
        should simply lose the bound instead. Resolved per callable and cached,
        so ``sync_poll`` pays the introspection cost once, not once per poll.
        """
        func = getattr(type(self).poll, "__func__", type(self).poll)
        cached = _POLL_TIMEOUT_SUPPORT.get(func)
        if cached is None:
            try:
                params = inspect.signature(func).parameters
            except (TypeError, ValueError):  # C-implemented or unintrospectable
                cached = True
            else:
                cached = "timeout" in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
            _POLL_TIMEOUT_SUPPORT[func] = cached
        return cached

    def on_poll(self, response: ResultT, **kwargs: Unpack[RunParamsT]) -> None:
        """Hook called after each successful poll with the poll response.

        Override this method in subclasses to handle poll responses,
        such as displaying progress updates or logging status changes.

        Args:
            response: The response from the poll operation
            **kwargs: Run parameters including show_progress, timeout, wait_time, etc.
        """
        pass  # Default implementation does nothing

    def sync_poll(self, poll_url: str, **kwargs: Unpack[RunParamsT]) -> ResultT:
        """Keep polling until an asynchronous operation is complete.

        Args:
            poll_url: URL to poll for results. Must be the exact URL returned
                by run_async (e.g. result.url). Do not use a constructed
                /sdk/runs/{id} URL — that endpoint is not supported for
                agent runs.
            **kwargs: Run parameters including timeout and wait_time

        Returns:
            Response instance from the configured RESPONSE_CLASS

        Raises:
            TimeoutError: If the operation exceeds the timeout duration. When the
                budget expired on a poll that also failed (a 401 on the last
                attempt, say), that failure is chained as ``__cause__`` rather
                than being flattened into "Operation timed out".
        """
        timeout = kwargs.get("timeout", 300)
        wait_time = kwargs.get("wait_time", 0.5)
        show_progress = kwargs.get("show_progress", False)

        start_time = time.time()
        wait_time = max(wait_time, 0.2)  # Minimum wait time
        poll_accepts_timeout = self._poll_accepts_timeout()
        last_error: Optional[Exception] = None

        while True:
            remaining = timeout - (time.time() - start_time)
            if remaining <= 0:
                break
            try:
                # Bound the request by what is left of the caller's budget.
                # Without this the client's own read timeout applies, so a single
                # hung poll eats the whole ``timeout`` -- and, because GET is
                # still retryable at the transport layer, up to
                # ``retry_total + 1`` times that. ``poll`` divides by that factor
                # so the wall-clock budget actually holds (BUG-1097).
                if poll_accepts_timeout:
                    result = self.poll(poll_url, timeout=remaining)
                else:
                    result = self.poll(poll_url)

                # Call the hook with the poll response
                self.on_poll(result, **kwargs)

                if result.completed:
                    if show_progress:
                        elapsed_time = time.time() - start_time
                        logger.info(f"Operation completed successfully ({elapsed_time:.1f}s total)")
                    return result

            except UntrustedURLError:
                # Never softened: without this the broad ``except`` below would
                # turn a refused credential leak into a silent poll-until-timeout.
                raise
            except (APIError, ResourceError) as e:
                # Re-raise API and resource errors immediately -- unless the
                # budget is already gone. Each poll is now bounded by the
                # remaining budget (BUG-1097), so the *last* poll before the
                # deadline can fail precisely because the deadline arrived;
                # reporting that as an APIError rather than the documented
                # TimeoutError would be an artefact of the bound. Logged so the
                # underlying failure is still visible.
                if timeout - (time.time() - start_time) > 0:
                    raise
                logger.warning(f"Final poll failed as the {timeout}s budget expired: {e}")
                # Kept so the TimeoutError raised below chains it: a real 401 or
                # 403 on the last poll must stay visible, not be flattened into
                # "Operation timed out".
                last_error = e
                break
            except Exception as e:
                # Log other errors but continue polling
                logger.warning(f"Polling error: {e}, continuing...")

            remaining = timeout - (time.time() - start_time)
            if remaining <= 0:
                break
            # Jittered so a batch of clients started together doesn't stay
            # phase-locked for the whole run (BUG-942); clamped to the remaining
            # budget so jitter can shorten a sleep but never overrun ``timeout``.
            sleep_with_jitter(wait_time, max_sleep=remaining)
            wait_time = next_wait(wait_time)

        if show_progress:
            logger.error(f"Operation timeout - No response after {timeout}s")
        raise TimeoutError(f"Operation timed out after {timeout} seconds", poll_url=poll_url) from last_error
