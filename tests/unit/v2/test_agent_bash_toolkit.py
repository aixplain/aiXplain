"""Tests for the bash toolkit options in ``Agent.builtin_tools`` (ENG-4001).

A ``builtin_tools`` entry is a toolkit name, or the bash toolkit with its shell
options. The wire form of the second is ``{"toolkit": "bash", "timeout": <s>,
"maxOutputBytes": <n>}``, which the agent engine reads (``_BASH_ENTRY_OPTIONS``
in its payload adapter). The SDK validates only what is certain on the client.
The worker clamps a value above its operator cap and says so on the run result.
"""

from unittest.mock import Mock

import pytest

from aixplain import Aixplain, BashToolkit, BashToolkitDict, BuiltinToolkit, ValidationError
from aixplain.v2.agent import Agent


@pytest.fixture
def aix() -> Aixplain:
    """Return an isolated client."""
    return Aixplain(api_key="test-key", backend_url="https://example.test")


BASH_900 = {"toolkit": "bash", "timeout": 900, "maxOutputBytes": 1_000_000}


def _fetched(aix, builtin_tools):
    """Return an agent read through ``get()`` from a mocked backend."""
    aix.client.get = Mock(return_value={"id": "agent-id", "name": "workspace-agent", "builtinTools": builtin_tools})
    return aix.Agent.get("agent-id")


# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------


def test_plain_names_serialize_exactly_as_before(aix):
    agent = aix.Agent(name="workspace-agent", builtin_tools=["file", "python", "bash"])

    assert agent.build_save_payload()["builtinTools"] == ["file", "python", "bash"]


def test_the_object_form_serializes_with_camel_case_wire_keys(aix):
    agent = aix.Agent(name="workspace-agent", builtin_tools=[BashToolkit(timeout=900, max_output_bytes=1_000_000)])

    assert agent.build_save_payload()["builtinTools"] == [BASH_900]


def test_an_unset_option_is_not_sent(aix):
    agent = aix.Agent(name="workspace-agent", builtin_tools=[BashToolkit(timeout=900)])

    assert agent.to_dict()["builtinTools"] == [{"toolkit": "bash", "timeout": 900}]


def test_only_the_output_limit_can_be_set(aix):
    agent = aix.Agent(name="workspace-agent", builtin_tools=[BashToolkit(max_output_bytes=4096)])

    assert agent.to_dict()["builtinTools"] == [{"toolkit": "bash", "maxOutputBytes": 4096}]


def test_a_bash_toolkit_without_options_is_sent_as_the_plain_name(aix):
    """Same meaning as ``"bash"``, and a backend without the object form accepts it."""
    agent = aix.Agent(name="workspace-agent", builtin_tools=[BashToolkit()])

    assert agent.to_dict()["builtinTools"] == ["bash"]


def test_a_mixed_list_keeps_its_order(aix):
    agent = aix.Agent(
        name="workspace-agent",
        builtin_tools=[BuiltinToolkit.FILE, BashToolkit(timeout=900), "python"],
    )

    assert agent.to_dict()["builtinTools"] == ["file", {"toolkit": "bash", "timeout": 900}, "python"]


def test_the_field_is_absent_from_a_run_payload(aix):
    agent = aix.Agent(id="agent-id", name="workspace-agent", builtin_tools=[BashToolkit(timeout=900)])

    assert "builtinTools" not in agent.build_run_payload(query="hello")


def test_an_agent_that_never_sets_the_field_sends_no_builtin_tools(aix):
    aix.client.request = Mock(return_value={"id": "agent-id", "name": "plain-agent"})
    agent = aix.Agent(name="plain-agent", instructions="hi")

    agent.save()

    assert "builtinTools" not in aix.client.request.call_args.kwargs["json"]


# ---------------------------------------------------------------------------
# The dict form
# ---------------------------------------------------------------------------


def test_a_dict_becomes_a_bash_toolkit(aix):
    entry: BashToolkitDict = {"toolkit": "bash", "timeout": 900, "max_output_bytes": 1_000_000}

    agent = aix.Agent(name="workspace-agent", builtin_tools=["file", entry])

    assert agent.builtin_tools == ["file", BashToolkit(timeout=900, max_output_bytes=1_000_000)]
    assert agent.to_dict()["builtinTools"] == ["file", BASH_900]


def test_a_dict_on_the_wire_spelling_is_accepted(aix):
    """A builder who copies the engine's payload must not have to rename keys."""
    agent = aix.Agent(name="workspace-agent", builtin_tools=[dict(BASH_900)])

    assert agent.builtin_tools == [BashToolkit(timeout=900, max_output_bytes=1_000_000)]


@pytest.mark.parametrize("name", ["BASH", " bash ", BuiltinToolkit.BASH])
def test_the_toolkit_name_in_a_dict_is_read_as_the_engine_reads_it(aix, name):
    agent = aix.Agent(name="workspace-agent", builtin_tools=[{"toolkit": name, "timeout": 900}])

    assert agent.builtin_tools == [BashToolkit(timeout=900)]


def test_a_dict_for_another_toolkit_without_options_becomes_its_name(aix):
    agent = aix.Agent(name="workspace-agent", builtin_tools=[{"toolkit": "python"}])

    assert agent.to_dict()["builtinTools"] == ["python"]


def test_a_lone_dict_is_wrapped_rather_than_iterated_into_its_keys(aix):
    agent = aix.Agent(name="workspace-agent", builtin_tools={"toolkit": "bash", "timeout": 900})

    assert agent.to_dict()["builtinTools"] == [{"toolkit": "bash", "timeout": 900}]


def test_a_lone_bash_toolkit_is_wrapped(aix):
    agent = aix.Agent(name="workspace-agent", builtin_tools=BashToolkit(timeout=900))

    assert agent.to_dict()["builtinTools"] == [{"toolkit": "bash", "timeout": 900}]


def test_the_callers_dict_is_not_changed(aix):
    entry = {"toolkit": "bash", "maxOutputBytes": 10}

    aix.Agent(name="workspace-agent", builtin_tools=[entry])

    assert entry == {"toolkit": "bash", "maxOutputBytes": 10}


# ---------------------------------------------------------------------------
# Validation: only what is certain on the client
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("option", ["timeout", "max_output_bytes"])
@pytest.mark.parametrize("value", [0, -1, 1.5, 900.0, "900", True], ids=repr)
def test_an_option_must_be_a_positive_whole_number(option, value):
    with pytest.raises(ValidationError, match=rf"BashToolkit {option} must be a whole number of \w+ greater than 0"):
        BashToolkit(**{option: value})


def test_the_message_names_the_unit_and_the_bad_value():
    with pytest.raises(ValidationError) as error:
        BashToolkit(timeout=-5)

    assert str(error.value) == "BashToolkit timeout must be a whole number of seconds greater than 0, got -5."


def test_large_values_are_not_capped_by_the_sdk():
    """The cap is an operator setting on the worker. The SDK must not copy it."""
    toolkit = BashToolkit(timeout=14_400, max_output_bytes=10**9)

    assert toolkit.to_wire() == {"toolkit": "bash", "timeout": 14_400, "maxOutputBytes": 10**9}


def test_an_assignment_after_construction_is_validated():
    toolkit = BashToolkit(timeout=900)

    with pytest.raises(ValidationError, match="timeout"):
        toolkit.timeout = 0

    assert toolkit.timeout == 900


def test_an_option_can_be_cleared_with_none():
    toolkit = BashToolkit(timeout=900)

    toolkit.timeout = None

    assert toolkit.to_wire() == "bash"


def test_options_are_keyword_only():
    """``BashToolkit(900, 4096)`` would hide which number is which."""
    with pytest.raises(TypeError):
        BashToolkit(900)  # type: ignore[misc]


def test_the_toolkit_of_a_bash_toolkit_cannot_change():
    with pytest.raises(ValidationError, match="always 'bash'"):
        BashToolkit(toolkit="python")  # type: ignore[arg-type]


def test_a_dict_value_is_validated_like_the_object(aix):
    with pytest.raises(ValidationError, match="timeout must be a whole number of seconds"):
        aix.Agent(name="workspace-agent", builtin_tools=[{"toolkit": "bash", "timeout": "15m"}])


def test_an_unknown_bash_option_raises_naming_the_accepted_ones(aix):
    with pytest.raises(ValidationError) as error:
        aix.Agent(name="workspace-agent", builtin_tools=[{"toolkit": "bash", "timout": 900}])

    assert str(error.value) == "Unknown bash toolkit option(s): timout. Accepted options: timeout, max_output_bytes."


def test_an_option_set_under_both_spellings_raises(aix):
    with pytest.raises(ValidationError, match="sets 'max_output_bytes' twice"):
        aix.Agent(
            name="workspace-agent",
            builtin_tools=[{"toolkit": "bash", "max_output_bytes": 1, "maxOutputBytes": 2}],
        )


def test_the_twice_message_names_both_spellings_in_either_order(aix):
    with pytest.raises(ValidationError) as error:
        aix.Agent(
            name="workspace-agent",
            builtin_tools=[{"toolkit": "bash", "maxOutputBytes": 2, "max_output_bytes": 1}],
        )

    assert str(error.value) == (
        "The bash entry sets 'max_output_bytes' twice. Keep one of 'max_output_bytes' and 'maxOutputBytes'."
    )


def test_the_dataclasses_json_methods_use_the_wire_form():
    """``BashToolkit`` is a ``@dataclass_json`` struct, like ``Budget``."""
    toolkit = BashToolkit(timeout=900, max_output_bytes=10)

    assert toolkit.to_dict() == {"toolkit": "bash", "timeout": 900, "maxOutputBytes": 10}
    assert BashToolkit.from_dict(toolkit.to_dict()) == toolkit
    assert BashToolkit().to_dict() == {"toolkit": "bash"}


def test_a_dict_without_a_toolkit_raises_with_an_example(aix):
    with pytest.raises(ValidationError, match=r"needs a 'toolkit' key .* for example \{'toolkit': 'bash'"):
        aix.Agent(name="workspace-agent", builtin_tools=[{"timeout": 900}])


def test_options_on_another_toolkit_raise_before_the_engine_would_ignore_them(aix):
    with pytest.raises(ValidationError) as error:
        aix.Agent(name="workspace-agent", builtin_tools=[{"toolkit": "python", "timeout": 900}])

    assert str(error.value) == (
        "Built-in toolkit 'python' takes no options, but the entry sets timeout. "
        "Only 'bash' takes options (timeout, max_output_bytes). Use the plain name 'python' instead."
    )


def test_the_options_error_shows_an_enum_toolkit_as_its_name(aix):
    with pytest.raises(ValidationError, match=r"^Built-in toolkit 'python' takes no options"):
        aix.Agent(name="workspace-agent", builtin_tools=[{"toolkit": BuiltinToolkit.PYTHON, "timeout": 900}])


def test_an_unknown_toolkit_name_in_a_dict_still_passes_unchecked(aix):
    """Names are the worker's to validate, in the dict form as in the string form."""
    agent = aix.Agent(name="workspace-agent", builtin_tools=[{"toolkit": "ruby"}])

    assert agent.to_dict()["builtinTools"] == ["ruby"]


def test_an_assignment_after_construction_coerces_and_validates(aix):
    agent = aix.Agent(name="workspace-agent")

    agent.builtin_tools = [{"toolkit": "bash", "timeout": 300}]
    assert agent.builtin_tools == [BashToolkit(timeout=300)]

    with pytest.raises(ValidationError):
        agent.builtin_tools = [{"toolkit": "bash", "timeout": 0}]


def test_save_kwargs_get_the_same_coercion(aix):
    aix.client.request = Mock(return_value={"id": "agent-id", "name": "workspace-agent"})
    agent = aix.Agent(name="workspace-agent")

    agent.save(builtin_tools=["file", {"toolkit": "bash", "timeout": 900}])

    assert aix.client.request.call_args.kwargs["json"]["builtinTools"] == ["file", {"toolkit": "bash", "timeout": 900}]


def test_an_invalid_save_kwarg_raises_the_validation_error_itself(aix):
    """Not the generic "Failed to save resource", and before any request."""
    aix.client.request = Mock()
    agent = aix.Agent(name="workspace-agent")

    with pytest.raises(ValidationError, match="timeout must be a whole number of seconds"):
        agent.save(builtin_tools=[{"toolkit": "bash", "timeout": 0}])
    aix.client.request.assert_not_called()


# ---------------------------------------------------------------------------
# A second bash entry whose options the engine would ignore
# ---------------------------------------------------------------------------


def test_options_after_a_plain_bash_entry_raise(aix):
    with pytest.raises(ValidationError) as error:
        aix.Agent(name="workspace-agent", builtin_tools=["bash", BashToolkit(timeout=900)])

    message = str(error.value)
    assert "lists 'bash' 2 times" in message
    assert "replace 'bash' with BashToolkit(timeout=900, max_output_bytes=None)" in message


def test_appending_options_to_a_fetched_bash_list_raises_before_anything_is_sent(aix):
    """The likely mistake: fetch an agent that has ``"bash"``, then append the object form."""
    agent = _fetched(aix, ["file", "bash"])
    aix.client.request = Mock()

    agent.builtin_tools.append(BashToolkit(timeout=900))

    with pytest.raises(ValidationError, match="worker applies only the first bash entry's options"):
        agent.save()
    aix.client.request.assert_not_called()


def test_the_first_bash_entry_may_carry_the_options(aix):
    """The engine applies these, so a later plain ``"bash"`` is only redundant."""
    agent = aix.Agent(name="workspace-agent", builtin_tools=[BashToolkit(timeout=900), "bash"])

    assert agent.to_dict()["builtinTools"] == [{"toolkit": "bash", "timeout": 900}, "bash"]


def test_repeated_plain_names_still_pass_through(aix):
    agent = aix.Agent(name="workspace-agent", builtin_tools=["bash", "BASH", BashToolkit()])

    assert agent.to_dict()["builtinTools"] == ["bash", "BASH", "bash"]


# ---------------------------------------------------------------------------
# Entries added in place
# ---------------------------------------------------------------------------


def test_a_dict_appended_in_place_is_serialized_on_the_wire_spelling(aix):
    agent = aix.Agent(name="workspace-agent", builtin_tools=["file"])

    agent.builtin_tools.append({"toolkit": "bash", "max_output_bytes": 4096})

    assert agent.to_dict()["builtinTools"] == ["file", {"toolkit": "bash", "maxOutputBytes": 4096}]


def test_an_invalid_dict_appended_in_place_raises_on_save(aix):
    aix.client.request = Mock()
    agent = aix.Agent(name="workspace-agent", builtin_tools=["file"])

    agent.builtin_tools.append({"toolkit": "bash", "timeout": -1})

    with pytest.raises(ValidationError, match="timeout"):
        agent.save()
    aix.client.request.assert_not_called()


def test_changing_an_option_in_place_marks_a_saved_agent_modified(aix):
    agent = _fetched(aix, [dict(BASH_900)])
    assert not agent.is_modified

    agent.builtin_tools[0].timeout = 300

    assert agent.is_modified
    assert agent.to_dict()["builtinTools"] == [{"toolkit": "bash", "timeout": 300, "maxOutputBytes": 1_000_000}]


# ---------------------------------------------------------------------------
# Hydration from the backend: never raises, never loses data
# ---------------------------------------------------------------------------


def test_get_hydrates_both_forms():
    agent = Agent.from_dict({"id": "agent-id", "name": "workspace-agent", "builtinTools": ["file", dict(BASH_900)]})

    assert agent.builtin_tools == ["file", BashToolkit(timeout=900, max_output_bytes=1_000_000)]


def test_a_lone_object_from_the_backend_is_wrapped():
    agent = Agent.from_dict({"id": "agent-id", "name": "workspace-agent", "builtinTools": dict(BASH_900)})

    assert agent.builtin_tools == [BashToolkit(timeout=900, max_output_bytes=1_000_000)]


@pytest.mark.parametrize(
    "entry",
    [
        {"toolkit": "bash", "timeout": 900, "network": True},
        {"toolkit": "bash", "timeout": 1.5},
        {"toolkit": "bash", "timeout": "900"},
        {"toolkit": "bash"},
        {"toolkit": "file", "readOnly": True},
        {"name": "bash"},
    ],
    ids=["unknown-option", "float", "string", "no-options", "other-toolkit", "no-toolkit"],
)
def test_an_entry_the_sdk_does_not_model_is_read_and_sent_back_verbatim(aix, entry):
    """A read must not fail on what the backend stored, and a re-save must not change it."""
    agent = _fetched(aix, ["file", dict(entry)])
    aix.client.request = Mock(return_value={"id": "agent-id", "name": "workspace-agent"})

    assert agent.builtin_tools[1] == entry
    assert not agent.is_modified
    agent.save()

    assert aix.client.request.call_args.kwargs["json"]["builtinTools"] == ["file", entry]


def test_a_fetched_list_with_options_on_a_second_bash_entry_still_reads_and_saves(aix):
    """The engine ignores the second entry's options. The SDK keeps them as stored."""
    stored = ["bash", {"toolkit": "bash", "timeout": 900}]
    agent = _fetched(aix, [*stored])
    aix.client.request = Mock(return_value={"id": "agent-id", "name": "workspace-agent"})

    agent.save()

    assert aix.client.request.call_args.kwargs["json"]["builtinTools"] == stored


# ---------------------------------------------------------------------------
# Round trip through save() and get()
# ---------------------------------------------------------------------------


def test_save_then_get_keeps_the_options(aix):
    aix.client.request = Mock(return_value={"id": "agent-id", "name": "workspace-agent"})
    created = aix.Agent(name="workspace-agent", builtin_tools=["file", BashToolkit(timeout=900, max_output_bytes=10)])
    created.save()
    sent = aix.client.request.call_args.kwargs["json"]["builtinTools"]

    fetched = _fetched(aix, sent)

    assert sent == ["file", {"toolkit": "bash", "timeout": 900, "maxOutputBytes": 10}]
    assert fetched.builtin_tools == created.builtin_tools


def test_a_fetched_agent_saved_without_edits_sends_the_same_list(aix):
    stored = ["file", "python", dict(BASH_900)]
    agent = _fetched(aix, [dict(e) if isinstance(e, dict) else e for e in stored])
    aix.client.request = Mock(return_value={"id": "agent-id", "name": "workspace-agent"})

    agent.save()

    assert aix.client.request.call_args.kwargs["json"]["builtinTools"] == stored


def test_a_create_response_without_the_key_keeps_the_local_options(aix):
    """Same rule as #1091: the create response does not echo ``builtinTools`` today."""
    aix.client.request = Mock(return_value={"id": "agent-id", "name": "workspace-agent"})
    agent = aix.Agent(name="workspace-agent", builtin_tools=[BashToolkit(timeout=900)])

    agent.save()

    assert agent.builtin_tools == [BashToolkit(timeout=900)]
    assert not agent.is_modified


def test_get_then_change_the_timeout_then_save_sends_the_new_value(aix):
    agent = _fetched(aix, ["file", {"toolkit": "bash", "timeout": 900}])
    aix.client.request = Mock(return_value={"id": "agent-id", "name": "workspace-agent"})

    agent.builtin_tools[1] = BashToolkit(timeout=300)
    agent.save()

    assert aix.client.request.call_args.kwargs["json"]["builtinTools"] == ["file", {"toolkit": "bash", "timeout": 300}]
