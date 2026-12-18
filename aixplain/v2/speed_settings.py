"""Settings that make an agent faster: how much it reasons, thinks and reads at each step.

Set them once on :class:`~aixplain.v2.agent.Agent` and save: every later run uses
them. One run can override them through ``execution_params``.

Each setting is a dataclass here, and a plain dict works in its place, with
snake_case or camelCase keys. Tool names used as keys are never converted.
The backend checks the values; the SDK checks only that every key is known.
"""

from copy import deepcopy
from dataclasses import dataclass
from typing import Any, ClassVar, Dict, List, Literal, Mapping, Optional, Tuple, Type, TypeVar, Union

from typing_extensions import TypedDict

from .exceptions import ValidationError
from .plain_data import WireDict, coerce_struct, struct_fields

S = TypeVar("S", bound="_Setting")

#: How much the model reasons before it answers.
ReasoningEffortValue = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]


def _camel(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(part.capitalize() for part in rest)


class _Setting:
    """A setting object: unset (``None``) fields are not sent."""

    # Keys a newer backend stored that this SDK does not know; sent back on save.
    # Set on the instance by ``_from_wire``; not a field.
    _unknown: ClassVar[Mapping[str, Any]] = {}

    @classmethod
    def _aliases(cls) -> Dict[str, str]:
        return {_camel(name): name for name in struct_fields(cls)}

    @classmethod
    def _coerce(cls: Type[S], value: Any, label: str) -> S:
        """Build the setting from caller input. An unknown key, or one given twice, raises."""
        aliases = cls._aliases()
        if isinstance(value, Mapping):
            for alias, name in aliases.items():
                if alias != name and alias in value and name in value:
                    raise ValidationError(f"{label} sets {name!r} twice. Keep one of {name!r} and {alias!r}.")
        result = coerce_struct(value, cls, label=label, aliases=aliases)
        if result is None:
            raise ValidationError(f"{label} must be a {cls.__name__} or a dict, got None.")
        return result

    @classmethod
    def _from_wire(cls: Type[S], value: Mapping) -> S:
        """Decode a backend object without raising; unknown keys are kept for the next save.

        The snake_case field names are read too: ``Agent.from_dict`` also takes caller
        dicts. When both spellings are present, the camelCase one wins.
        """
        names = {name: name for name in struct_fields(cls)}
        names.update(cls._aliases())
        fields: Dict[str, Any] = {}
        for key, item in value.items():
            if key in names and (key != names[key] or names[key] not in fields):
                fields[names[key]] = deepcopy(item)
        result = cls(**fields)
        unknown = {key: deepcopy(item) for key, item in value.items() if key not in names}
        object.__setattr__(result, "_unknown", unknown)
        return result

    def _to_wire(self) -> Dict[str, Any]:
        wire = {
            _camel(name): deepcopy(value)
            for name in struct_fields(type(self))
            if (value := getattr(self, name)) is not None
        }
        return {**wire, **deepcopy(dict(self._unknown))}


@dataclass(kw_only=True)
class EffortRouter(_Setting):
    """A small model or judge that decides, at the start of a turn, whether a tool is needed.

    Every field is optional; the engine's default applies to one left out.

    Args:
        backend: ``"llm"`` (a small model answers), ``"judge"`` (a judge tool scores the
            question) or ``"judge_classify"`` (a judge tool picks one of ``options``).
        tool_id: Id of the judge tool.
        model: Id of the small model, for the ``"llm"`` backend.
        question: The question asked about each user message.
        threshold: For ``"judge"``: the score, 0 to 1, from which a tool is needed.
        timeout_s: Seconds to wait for the decision, at most 30.
        max_tokens: Output limit of the small model, at most 1024.
        context: Text the router reads about the agent, such as what its tools do.
        context_chars: How many characters of the conversation the router reads.
        bias_tool: Whether an unclear decision counts as "a tool is needed".
        true_criteria: When the answer is yes.
        false_criteria: When the answer is no.
        options: For ``"judge_classify"``: the effort levels to pick from, as a list or as
            ``{option: level}``.
    """

    backend: Optional[str] = None
    tool_id: Optional[str] = None
    model: Optional[str] = None
    question: Optional[str] = None
    threshold: Optional[float] = None
    timeout_s: Optional[float] = None
    max_tokens: Optional[int] = None
    context: Optional[str] = None
    context_chars: Optional[int] = None
    bias_tool: Optional[bool] = None
    true_criteria: Optional[str] = None
    false_criteria: Optional[str] = None
    options: Optional[Union[List[str], Dict[str, str]]] = None


class EffortRouterDict(TypedDict, total=False):
    """The dict form of :class:`EffortRouter`. The camelCase spellings are accepted too."""

    backend: str
    tool_id: str
    model: str
    question: str
    threshold: float
    timeout_s: float
    max_tokens: int
    context: str
    context_chars: int
    bias_tool: bool
    true_criteria: str
    false_criteria: str
    options: Union[List[str], Dict[str, str]]


@dataclass(kw_only=True)
class EffortPolicy(_Setting):
    """How much the model reasons at each step of a turn, and how many tools it may call.

    Applies to agents without a graph, a planner or tasks. An effort is one of
    ``"none"``, ``"minimal"``, ``"low"``, ``"medium"``, ``"high"``, ``"xhigh"`` and ``"max"``.

    Args:
        enabled: ``False`` keeps the policy saved but off.
        direct_effort: Effort when the router says no tool is needed.
        tool_select_effort: Effort of the step that picks a tool.
        after_tool_effort: Effort of the step that reads a tool's result.
        after_tool_effort_by_tool: The same for named tools: ``{tool: effort}``.
        max_tool_calls_per_turn: Tool calls allowed in one turn.
        budget_spent_effort: Effort once those calls are spent.
        budget_refusal_text: What the model reads when it calls a tool after that.
        budget_spent_note: Note the model reads once the calls are spent.
        budget_remaining_note: Note while calls are left; ``{remaining}`` is the number.
        tool_select_note: Note the model reads only on the step that picks a tool, for
            example how to write a search query. It is never shown to the user.
        router: The :class:`EffortRouter`, or ``True`` for one with the engine's defaults.

    A note is at most 2000 characters.
    """

    enabled: Optional[bool] = None
    direct_effort: Optional[Union[ReasoningEffortValue, str]] = None
    tool_select_effort: Optional[Union[ReasoningEffortValue, str]] = None
    after_tool_effort: Optional[Union[ReasoningEffortValue, str]] = None
    after_tool_effort_by_tool: Optional[Dict[str, Union[ReasoningEffortValue, str]]] = None
    max_tool_calls_per_turn: Optional[int] = None
    budget_spent_effort: Optional[Union[ReasoningEffortValue, str]] = None
    budget_refusal_text: Optional[str] = None
    budget_spent_note: Optional[str] = None
    budget_remaining_note: Optional[str] = None
    tool_select_note: Optional[str] = None
    router: Optional[Union[EffortRouter, EffortRouterDict, bool]] = None

    def __setattr__(self, name: str, value: Any) -> None:
        """Turn a ``router`` dict into an :class:`EffortRouter`, also when it is assigned later."""
        if name == "router" and value is not None and not isinstance(value, bool):
            value = EffortRouter._coerce(value, "effort_policy.router")
        super().__setattr__(name, value)

    @classmethod
    def _from_wire(cls, value: Mapping) -> "EffortPolicy":
        value = dict(value)
        router = value.get("router")
        if isinstance(router, Mapping):
            value["router"] = EffortRouter._from_wire(router)
        elif router is not None and not isinstance(router, bool):
            # Not a router this SDK can read; leave it out rather than fail the read.
            del value["router"]
        return super()._from_wire(value)

    def _to_wire(self) -> Dict[str, Any]:
        wire = super()._to_wire()
        if isinstance(self.router, EffortRouter):
            wire["router"] = self.router._to_wire()
        return wire


class EffortPolicyDict(TypedDict, total=False):
    """The dict form of :class:`EffortPolicy`. The camelCase spellings are accepted too."""

    enabled: bool
    direct_effort: Union[ReasoningEffortValue, str]
    tool_select_effort: Union[ReasoningEffortValue, str]
    after_tool_effort: Union[ReasoningEffortValue, str]
    after_tool_effort_by_tool: Dict[str, Union[ReasoningEffortValue, str]]
    max_tool_calls_per_turn: int
    budget_spent_effort: Union[ReasoningEffortValue, str]
    budget_refusal_text: str
    budget_spent_note: str
    budget_remaining_note: str
    tool_select_note: str
    router: Union[EffortRouter, EffortRouterDict, bool]


@dataclass(kw_only=True)
class ToolOverride(_Setting):
    """What the model sees of one tool. The tool itself does not change.

    Args:
        name: The name shown, 1 to 64 letters, digits, ``_`` or ``-``.
        description: The description shown.
        parameters: The only inputs shown.
    """

    name: Optional[str] = None
    description: Optional[str] = None
    parameters: Optional[List[str]] = None


class ToolOverrideDict(TypedDict, total=False):
    """The dict form of :class:`ToolOverride`."""

    name: str
    description: str
    parameters: List[str]


@dataclass(kw_only=True)
class ToolResultTrim(_Setting):
    """What the model reads of one tool's JSON result. The run's steps keep the full result.

    A result that is not JSON, or in which no field is found, is left whole.

    Args:
        keep_fields: Fields kept of each object, as dotted paths (``"data.url"``).
        max_items: Items kept of each list.
        max_words: Words kept of each text.
    """

    keep_fields: Optional[List[str]] = None
    max_items: Optional[int] = None
    max_words: Optional[int] = None


class ToolResultTrimDict(TypedDict, total=False):
    """The dict form of :class:`ToolResultTrim`. The camelCase spellings are accepted too."""

    keep_fields: List[str]
    max_items: int
    max_words: int


@dataclass(kw_only=True)
class SkillJudge(_Setting):
    """Tuning of the judge that loads and unloads the agent's skills marked ``activation: auto``.

    Every field is optional; the engine's default applies to one left out.

    Args:
        tool_id: Id of the judge tool.
        load_threshold: Score, 0 to 1, from which a skill is loaded (0.7).
        unload_threshold: Score below which it is unloaded (0.3). Must be below
            ``load_threshold``.
        history_turns: Earlier turns the judge reads.
        max_message_chars: Characters read of one message.
        max_history_chars: Characters read of all earlier turns.
        max_instruction_chars: Characters read of the agent's instructions.
        timeout_seconds: Seconds to wait for the judge, at most 30.
        extractor_model: Id of the model that sums up the instructions; the agent's own
            model when not set.
        extractor_timeout_seconds: Seconds that may take, at most 60.
        digest_wait_seconds: Seconds a turn waits for it.
    """

    tool_id: Optional[str] = None
    load_threshold: Optional[float] = None
    unload_threshold: Optional[float] = None
    history_turns: Optional[int] = None
    max_message_chars: Optional[int] = None
    max_history_chars: Optional[int] = None
    max_instruction_chars: Optional[int] = None
    timeout_seconds: Optional[float] = None
    extractor_model: Optional[str] = None
    extractor_timeout_seconds: Optional[float] = None
    digest_wait_seconds: Optional[float] = None


class SkillJudgeDict(TypedDict, total=False):
    """The dict form of :class:`SkillJudge`. The camelCase spellings are accepted too."""

    tool_id: str
    load_threshold: float
    unload_threshold: float
    history_turns: int
    max_message_chars: int
    max_history_chars: int
    max_instruction_chars: int
    timeout_seconds: float
    extractor_model: str
    extractor_timeout_seconds: float
    digest_wait_seconds: float


_OBJECTS: Dict[str, Type[_Setting]] = {"effort_policy": EffortPolicy, "skill_judge": SkillJudge}
#: Settings keyed by tool name, with the type of an entry (``None``: a plain value).
_BY_TOOL: Dict[str, Optional[Type[_Setting]]] = {
    "tool_result_max_chars_by_tool": None,
    "tool_overrides": ToolOverride,
    "tool_result_trim": ToolResultTrim,
}
#: The settings a run may override. The engine reads ``skill_judge`` from the saved agent only.
RUN_FIELDS: Tuple[str, ...] = (
    "effort_policy",
    "thinking_deadline_seconds",
    "after_tool_thinking_deadline_seconds",
    "tool_result_max_chars",
    "tool_result_max_chars_by_tool",
    "tool_overrides",
    "tool_result_trim",
)
#: Every setting an agent may save, with its wire key.
WIRE_KEYS: Dict[str, str] = {name: _camel(name) for name in (*RUN_FIELDS, "skill_judge")}
#: The same for the settings a run may override.
RUN_WIRE_KEYS: Dict[str, str] = {name: WIRE_KEYS[name] for name in RUN_FIELDS}
#: The settings a run may turn off with ``False``.
_OFF_ON_A_RUN = ("effort_policy", "tool_result_trim")


def coerce_setting(name: str, value: Any, *, run: bool = False) -> Any:
    """Coerce caller input for one setting, raising ``ValidationError`` on an unknown key.

    ``run`` also allows the ``False`` values that turn a saved setting off for one run.
    """
    if value is None or isinstance(value, WireDict) or (run and value is False and name in _OFF_ON_A_RUN):
        return value
    if name in _OBJECTS:
        return _OBJECTS[name]._coerce(value, name)
    if name not in _BY_TOOL:
        return value
    if not isinstance(value, Mapping):
        raise ValidationError(f"{name} must be a dict of tool name to value, got {type(value).__name__}.")
    entry_type = _BY_TOOL[name]
    if entry_type is None:
        return dict(value)
    off = run and name == "tool_result_trim"
    return {
        tool: entry
        if entry is None or isinstance(entry, WireDict) or (off and entry is False)
        else entry_type._coerce(entry, f"{name}[{tool!r}]")
        for tool, entry in value.items()
    }


def setting_to_wire(name: str, value: Any, *, run: bool = False) -> Any:
    """The wire form of one setting. Checked again, for what was added in place."""
    value = coerce_setting(name, value, run=run)
    if isinstance(value, _Setting):
        return value._to_wire()
    if isinstance(value, Mapping):
        return {
            key: entry._to_wire() if isinstance(entry, _Setting) else deepcopy(entry)
            for key, entry in value.items()
            if entry is not None
        }
    return value


def setting_from_wire(name: str, value: Any) -> Any:
    """Decode one setting of a backend response. A read never fails on what was stored."""
    if not isinstance(value, Mapping):
        return value if name not in _OBJECTS and name not in _BY_TOOL else None
    if name in _OBJECTS:
        return _OBJECTS[name]._from_wire(value)
    entry_type = _BY_TOOL.get(name)
    return {
        key: entry_type._from_wire(entry) if entry_type and isinstance(entry, Mapping) else deepcopy(entry)
        for key, entry in value.items()
    }


def run_params_to_wire(params: Dict[str, Any]) -> Dict[str, Any]:
    """Convert the settings in a run's camelCase ``executionParams``; the other keys pass through.

    Raises:
        ValidationError: On an unknown key inside a setting, and on ``skill_judge``.
    """
    if "skill_judge" in params or "skillJudge" in params:
        raise ValidationError("skill_judge cannot be set for one run. Set it on the agent and save the agent.")
    result = dict(params)
    for name, key in RUN_WIRE_KEYS.items():
        if key in result:
            result[key] = setting_to_wire(name, result[key], run=True)
    return result
