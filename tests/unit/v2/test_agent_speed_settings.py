"""The engine's speed settings on the v2 Agent: saved once, loaded back, overridden per run.

The setting keys are camelCase on the wire; tool names, used as keys inside a
setting, are the caller's own text and are never converted.
"""

from copy import deepcopy
from unittest.mock import MagicMock

import pytest

from aixplain.v2.agent import Agent
from aixplain.v2.exceptions import ValidationError
from aixplain.v2.model import Model
from aixplain.v2.session import ExecutionConfig
from aixplain.v2.speed_settings import EffortPolicy, EffortRouter, SkillJudge, ToolOverride, ToolResultTrim

ASSET_ID = "6644a0e1b9e2c3d4e5f6a7b8"

#: Every setting, as a caller writes it.
SNAKE = {
    "effort_policy": {
        "enabled": True,
        "direct_effort": "none",
        "tool_select_effort": "medium",
        "after_tool_effort": "low",
        "after_tool_effort_by_tool": {"docs_search": "none"},
        "max_tool_calls_per_turn": 2,
        "budget_spent_effort": "none",
        "budget_refusal_text": "No more lookups.",
        "budget_spent_note": "Answer now.",
        "budget_remaining_note": "{remaining} left.",
        "tool_select_note": "Write one specific query.",
        "router": {
            "backend": "judge_classify",
            "tool_id": ASSET_ID,
            "model": ASSET_ID,
            "question": "Is a tool needed?",
            "threshold": 0.15,
            "timeout_s": 1.5,
            "max_tokens": 16,
            "context": "Tools: search.",
            "context_chars": 500,
            "bias_tool": False,
            "true_criteria": "needs data",
            "false_criteria": "small talk",
            "options": {"quick_answer": "none", "full": "high"},
        },
    },
    "thinking_deadline_seconds": 8,
    "after_tool_thinking_deadline_seconds": 2.5,
    "tool_result_max_chars": 20000,
    "tool_result_max_chars_by_tool": {"docs_search": 0},
    "tool_overrides": {"docs_search": {"name": "web_search", "description": "Search.", "parameters": ["search_query"]}},
    "tool_result_trim": {"docs_search": {"keep_fields": ["page_title", "data.url"], "max_items": 5, "max_words": 120}},
}
SKILL_JUDGE = {
    "tool_id": ASSET_ID,
    "load_threshold": 0.8,
    "unload_threshold": 0.2,
    "history_turns": 3,
    "max_message_chars": 2000,
    "max_history_chars": 8000,
    "max_instruction_chars": 4000,
    "timeout_seconds": 1.5,
    "extractor_model": ASSET_ID,
    "extractor_timeout_seconds": 5,
    "digest_wait_seconds": 0,
}
#: The same on the wire.
WIRE = {
    "effortPolicy": {
        "enabled": True,
        "directEffort": "none",
        "toolSelectEffort": "medium",
        "afterToolEffort": "low",
        "afterToolEffortByTool": {"docs_search": "none"},
        "maxToolCallsPerTurn": 2,
        "budgetSpentEffort": "none",
        "budgetRefusalText": "No more lookups.",
        "budgetSpentNote": "Answer now.",
        "budgetRemainingNote": "{remaining} left.",
        "toolSelectNote": "Write one specific query.",
        "router": {
            "backend": "judge_classify",
            "toolId": ASSET_ID,
            "model": ASSET_ID,
            "question": "Is a tool needed?",
            "threshold": 0.15,
            "timeoutS": 1.5,
            "maxTokens": 16,
            "context": "Tools: search.",
            "contextChars": 500,
            "biasTool": False,
            "trueCriteria": "needs data",
            "falseCriteria": "small talk",
            "options": {"quick_answer": "none", "full": "high"},
        },
    },
    "thinkingDeadlineSeconds": 8,
    "afterToolThinkingDeadlineSeconds": 2.5,
    "toolResultMaxChars": 20000,
    "toolResultMaxCharsByTool": {"docs_search": 0},
    "toolOverrides": {"docs_search": {"name": "web_search", "description": "Search.", "parameters": ["search_query"]}},
    "toolResultTrim": {"docs_search": {"keepFields": ["page_title", "data.url"], "maxItems": 5, "maxWords": 120}},
}
SKILL_JUDGE_WIRE = {
    "toolId": ASSET_ID,
    "loadThreshold": 0.8,
    "unloadThreshold": 0.2,
    "historyTurns": 3,
    "maxMessageChars": 2000,
    "maxHistoryChars": 8000,
    "maxInstructionChars": 4000,
    "timeoutSeconds": 1.5,
    "extractorModel": ASSET_ID,
    "extractorTimeoutSeconds": 5,
    "digestWaitSeconds": 0,
}
SAVED = {**WIRE, "skillJudge": SKILL_JUDGE_WIRE}


def _bound(agent):
    agent.context = MagicMock()
    return agent


def _fetched(**fields):
    return _bound(Agent.from_dict({"id": "agent-123", "name": "fast agent", **deepcopy(fields)}))


def _picked(payload, keys=SAVED):
    return {key: payload[key] for key in keys if key in payload}


class TestSave:
    def test_snake_case_dicts_are_sent_in_camel_case_with_tool_names_untouched(self):
        agent = _bound(Agent(name="a", **deepcopy(SNAKE), skill_judge=deepcopy(SKILL_JUDGE)))
        assert _picked(agent.build_save_payload()) == SAVED

    def test_camel_case_dicts_are_accepted_too(self):
        values = {snake: WIRE[wire] for snake, wire in zip(SNAKE, WIRE)}
        agent = _bound(Agent(name="a", **deepcopy(values), skill_judge=SKILL_JUDGE_WIRE))
        assert _picked(agent.build_save_payload()) == SAVED

    def test_dataclasses(self):
        agent = _bound(Agent(name="a"))
        agent.effort_policy = EffortPolicy(direct_effort="none", router=EffortRouter(backend="judge"))
        agent.tool_overrides = {"docs_search": ToolOverride(name="web_search")}
        agent.tool_result_trim = {"docs_search": ToolResultTrim(max_items=3)}
        agent.skill_judge = SkillJudge(load_threshold=0.8)
        assert _picked(agent.build_save_payload()) == {
            "effortPolicy": {"directEffort": "none", "router": {"backend": "judge"}},
            "toolOverrides": {"docs_search": {"name": "web_search"}},
            "toolResultTrim": {"docs_search": {"maxItems": 3}},
            "skillJudge": {"loadThreshold": 0.8},
        }

    def test_the_default_router(self):
        agent = _bound(Agent(name="a", effort_policy={"router": True}))
        assert agent.build_save_payload()["effortPolicy"] == {"router": True}

    def test_an_agent_without_them_sends_no_key(self):
        assert _picked(_bound(Agent(name="a")).build_save_payload()) == {}
        assert _picked(_fetched().build_save_payload()) == {}

    def test_a_cleared_setting_is_sent_as_null(self):
        agent = _fetched(**SAVED)
        for name in [*SNAKE, "skill_judge"]:
            setattr(agent, name, None)
        assert _picked(agent.build_save_payload()) == dict.fromkeys(SAVED)

    def test_edits_in_place_are_sent_and_count_as_changes(self):
        agent = _fetched(**SAVED)
        agent._update_saved_state()
        assert not agent.is_modified
        agent.effort_policy.direct_effort = "low"
        agent.effort_policy.router.threshold = 0.5
        agent.tool_result_trim["other_tool"] = {"max_words": 10}
        assert agent.is_modified
        payload = agent.build_save_payload()
        assert payload["effortPolicy"]["directEffort"] == "low"
        assert payload["effortPolicy"]["router"]["threshold"] == 0.5
        assert payload["toolResultTrim"]["other_tool"] == {"maxWords": 10}


class TestLoad:
    def test_round_trip(self):
        agent = _fetched(**SAVED)
        assert isinstance(agent.effort_policy, EffortPolicy)
        assert agent.effort_policy.router.timeout_s == 1.5
        assert agent.tool_result_trim["docs_search"].keep_fields == ["page_title", "data.url"]
        assert agent.skill_judge.history_turns == 3
        assert _picked(agent.build_save_payload()) == SAVED
        again = Agent.from_dict(agent.to_dict())
        assert again.effort_policy == agent.effort_policy
        assert _picked(_bound(again).build_save_payload()) == SAVED

    def test_snake_case_field_names_inside_a_setting_are_read(self):
        """``from_dict`` takes caller dicts too; their snake_case keys must not become unknown keys."""
        agent = _fetched(**deepcopy(SNAKE), skill_judge=deepcopy(SKILL_JUDGE))
        assert agent.effort_policy.direct_effort == "none"
        assert agent.effort_policy.router.timeout_s == 1.5
        assert agent.tool_result_trim["docs_search"].max_items == 5
        assert agent.skill_judge.history_turns == 3
        for setting in (
            agent.effort_policy,
            agent.effort_policy.router,
            agent.tool_overrides["docs_search"],
            agent.tool_result_trim["docs_search"],
            agent.skill_judge,
        ):
            assert setting._unknown == {}
        assert _picked(agent.build_save_payload()) == SAVED

    def test_an_older_backend_returns_none_of_them(self):
        agent = _fetched()
        for name in [*SNAKE, "skill_judge"]:
            assert getattr(agent, name) is None

    def test_null_loads_as_unset(self):
        agent = _fetched(**dict.fromkeys(SAVED))
        assert agent.effort_policy is None
        assert _picked(agent.build_save_payload()) == {}

    def test_a_field_this_sdk_does_not_know_survives_a_save(self):
        stored = {
            "effortPolicy": {"directEffort": "none", "newKnob": 1, "router": {"backend": "new", "newKey": [1]}},
            "toolResultTrim": {"search": {"maxItems": 2, "newKey": True}},
        }
        agent = _fetched(**stored)
        agent.effort_policy.direct_effort = "low"
        expected = deepcopy(stored)
        expected["effortPolicy"]["directEffort"] = "low"
        assert _picked(agent.build_save_payload()) == expected

    def test_create_keeps_the_local_values_when_the_response_has_none(self):
        agent = _bound(Agent(name="a", **deepcopy(SNAKE)))
        agent.context.client.request.return_value = {"id": "new-id"}
        agent._create("v2/agents", agent.build_save_payload())
        assert agent.id == "new-id"
        assert _picked(agent.build_save_payload()) == WIRE

    def test_duplicate_carries_them(self):
        agent = _fetched(**SAVED)
        agent._action = MagicMock(return_value={"id": "copy", "name": "copy", **deepcopy(SAVED)})
        assert _picked(agent.duplicate().build_save_payload()) == SAVED


class TestRun:
    def test_an_agent_without_them_sends_no_key(self):
        params = _fetched().build_run_payload(query="hi")["executionParams"]
        assert _picked(params) == {}

    def test_the_saved_values_are_not_sent_again(self):
        """The backend hands the engine the saved settings; a run sends only its own overrides.

        Echoing the local object's values would put them over the saved ones, so an old
        object would undo a change saved elsewhere and bring back a cleared setting.
        """
        params = _fetched(**SAVED).build_run_payload(query="hi")["executionParams"]
        assert _picked(params) == {}
        assert not set(SNAKE) & set(params)

    @pytest.mark.parametrize("style", ["snake", "camel"])
    def test_one_run_can_override_each(self, style):
        overrides = deepcopy(SNAKE if style == "snake" else WIRE)
        params = _fetched().build_run_payload(query="hi", execution_params=overrides)["executionParams"]
        assert _picked(params) == WIRE
        assert not set(SNAKE) & set(params)

    def test_the_run_value_wins(self):
        params = _fetched(**SAVED).build_run_payload(
            query="hi",
            execution_params={
                "effort_policy": EffortPolicy(after_tool_effort="none"),
                "thinking_deadline_seconds": 0,
                "tool_result_trim": {"docs_search": False},
            },
        )["executionParams"]
        assert params["effortPolicy"] == {"afterToolEffort": "none"}
        assert params["thinkingDeadlineSeconds"] == 0
        assert params["toolResultTrim"] == {"docs_search": False}
        # Not overridden, so not sent: the saved value applies.
        assert "toolResultMaxChars" not in params

    def test_a_run_can_turn_a_setting_off(self):
        params = _fetched(**SAVED).build_run_payload(
            query="hi", execution_params={"effort_policy": False, "toolResultTrim": False}
        )["executionParams"]
        assert params["effortPolicy"] is False
        assert params["toolResultTrim"] is False

    def test_session_execution_params(self):
        for overrides in (SNAKE, WIRE):
            config = ExecutionConfig.coerce({"execution_params": deepcopy(overrides)})
            assert config.to_api_dict()["executionParams"] == WIRE
        with pytest.raises(ValueError, match="direct_efort"):
            ExecutionConfig.coerce({"execution_params": {"effortPolicy": {"direct_efort": "low"}}}).to_api_dict()

    def test_a_fetched_session_is_sent_back_unchanged(self):
        stored = {**deepcopy(WIRE), "toolOverrides": {"search": {"newKey": 1}}}
        config = ExecutionConfig.from_dict({"executionParams": deepcopy(stored)})
        assert config.to_api_dict()["executionParams"] == stored


class TestErrors:
    @pytest.mark.parametrize(
        ("field", "value", "named"),
        [
            ("effort_policy", {"direct_efort": "none"}, "direct_efort"),
            ("effort_policy", {"router": {"treshold": 1}}, "treshold"),
            ("effort_policy", {"direct_effort": "none", "directEffort": "low"}, "direct_effort"),
            ("effort_policy", "low", "effort_policy"),
            ("effort_policy", False, "effort_policy"),
            ("tool_overrides", {"search": {"title": "x"}}, "title"),
            ("tool_overrides", ["search"], "tool_overrides"),
            ("tool_result_trim", {"search": {"keep": ["a"]}}, "keep"),
            ("tool_result_trim", {"search": False}, "search"),
            ("tool_result_max_chars_by_tool", 5, "tool_result_max_chars_by_tool"),
            ("skill_judge", {"load_treshold": 1}, "load_treshold"),
        ],
    )
    def test_a_bad_shape_is_refused_where_it_is_written(self, field, value, named):
        with pytest.raises(ValueError, match=named):
            Agent(name="a", **{field: value})
        agent = Agent(name="a")
        with pytest.raises(ValidationError, match=named):
            setattr(agent, field, value)

    def test_on_a_run(self):
        with pytest.raises(ValueError, match="direct_efort"):
            _fetched().build_run_payload(query="hi", execution_params={"effort_policy": {"direct_efort": "none"}})
        with pytest.raises(ValueError, match="skill_judge"):
            _fetched().build_run_payload(query="hi", execution_params={"skill_judge": {}})

    def test_an_entry_added_in_place_is_checked_by_save(self):
        agent = _fetched(toolOverrides={"search": {"name": "x"}})
        agent.tool_overrides["other"] = {"title": "x"}
        with pytest.raises(ValidationError, match="title"):
            agent.save()


class TestModelParameters:
    PARAMETERS = {
        "temperature": 0.3,
        "top_p": 0.9,
        "top_k": 40,
        "max_tokens": 4096,
        "repetition_penalty": 1.15,
        "reasoning_effort": "low",
    }

    def test_a_dict_llm_sends_the_names_as_written(self):
        agent = _bound(Agent(name="a", llm={"id": ASSET_ID, "parameters": self.PARAMETERS}, max_tokens=4096))
        expected = [{"name": name, "value": value} for name, value in self.PARAMETERS.items()]
        saved = agent.build_save_payload()
        assert saved["model"] == {"id": ASSET_ID, "parameters": expected}
        assert saved["maxTokens"] == 4096
        agent.id = "agent-123"
        run = agent.build_run_payload(query="hi")
        assert run["modelParameters"]["llm"] == expected
        assert run["executionParams"]["maxTokens"] == 4096

    def test_model_inputs_are_sent_under_names_the_engine_reads(self):
        """The engine reads ``top_p``, ``top_k`` and ``max_tokens`` in snake_case only."""
        llm = Model.from_dict(
            {
                "id": ASSET_ID,
                "name": "llm",
                "params": [
                    {"name": name, "required": False, "dataType": "text" if isinstance(value, str) else "number"}
                    for name, value in self.PARAMETERS.items()
                ],
            }
        )
        for name, value in self.PARAMETERS.items():
            llm.inputs[name] = value
        agent = _bound(Agent(name="a", llm=llm))
        sent = {item["name"]: item["value"] for item in agent.build_save_payload()["model"]["parameters"]}
        assert sent == {
            "temperature": 0.3,
            "top_p": 0.9,
            "top_k": 40,
            "max_tokens": 4096,
            "repetitionPenalty": 1.15,
            "reasoningEffort": "low",
        }

    def test_untouched_catalog_defaults_do_not_start_to_act(self):
        """A model's own defaults keep the names the engine ignores; only a changed value takes effect."""
        llm = Model.from_dict(
            {
                "id": ASSET_ID,
                "name": "llm",
                "params": [
                    {"name": name, "required": False, "dataType": "number", "defaultValues": [{"value": value}]}
                    for name, value in {"topP": 0.8, "topK": 40, "maxTokens": 200}.items()
                ],
            }
        )

        def sent() -> dict:
            agent = _bound(Agent(name="a", llm=llm))
            return {item["name"]: item["value"] for item in agent.build_save_payload()["model"]["parameters"]}

        assert sent() == {"topP": 0.8, "topK": 40, "maxTokens": 200}
        llm.inputs["topP"] = 0.5
        assert sent() == {"top_p": 0.5, "topK": 40, "maxTokens": 200}

    def test_a_value_equal_to_the_catalog_default_still_has_no_effect(self):
        """Set explicitly or restored by ``reset()``, the catalog default keeps the ignored name."""
        llm = Model.from_dict(
            {
                "id": ASSET_ID,
                "name": "llm",
                "params": [{"name": "top_p", "required": False, "dataType": "number", "defaultValues": [{"value": 1}]}],
            }
        )

        def sent() -> dict:
            agent = _bound(Agent(name="a", llm=llm))
            return {item["name"]: item["value"] for item in agent.build_save_payload()["model"]["parameters"]}

        llm.inputs["top_p"] = 1.0
        assert sent() == {"topP": 1.0}
        llm.inputs["top_p"] = 0.5
        assert sent() == {"top_p": 0.5}
        llm.inputs.reset("top_p")
        assert sent() == {"topP": 1}
        llm.inputs["top_p"] = 0.5
        llm.inputs.reset()
        assert sent() == {"topP": 1}
