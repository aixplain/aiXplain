"""The caller's run budget reaches the backend (ENG-4006).

``agent.run(..., execution_params={"budget": {...}})`` used to lose the caller's
budget: ``build_run_payload`` replaced ``executionParams.budget`` with the
agent's own ``budget``. A run that asked for ``maxDurationSeconds: 7200`` got
the backend default of 600 s and stopped with ``RUN_TIMEOUT``.

The rule now, on the direct run path and the session path: each field the
caller sets for the run wins, and every other field comes from the agent's
budget (or the session's). A key that is not a budget field is not sent, and
the SDK warns.
"""

import warnings
from unittest.mock import MagicMock

import pytest

from aixplain import Agent, Budget, ExecutionConfig

ALLOWANCE = Agent._POLL_TIMEOUT_ALLOWANCE_SECONDS


def _agent(budget=None):
    agent = Agent.from_dict({"id": "agent-123", "name": "test-agent"})
    agent.context = MagicMock()
    agent.context.backend_url = "https://platform-api.aixplain.com"
    if budget is not None:
        agent.budget = budget
    return agent


def _sent_budget(agent, run_budget):
    return agent.build_run_payload(query="q", execution_params={"budget": run_budget})["executionParams"].get("budget")


class TestRunBudgetOnTheDirectRunPath:
    def test_the_run_budget_reaches_the_payload_when_the_agent_has_none(self):
        sent = _sent_budget(_agent(), {"maxDurationSeconds": 7200, "maxCost": 5})
        assert sent == {"maxDurationSeconds": 7200, "maxCost": 5}

    def test_a_field_the_caller_sets_wins_and_the_others_come_from_the_agent(self):
        """The item 9 case: the agent caps iterations, the run sets the time and the cost."""
        agent = _agent(Budget(max_iterations=150, max_duration_seconds=600, max_cost=1))
        sent = _sent_budget(agent, {"maxDurationSeconds": 7200, "maxCost": 5})
        assert sent == {"maxIterations": 150, "maxDurationSeconds": 7200, "maxCost": 5}

    def test_snake_case_keys_and_a_budget_instance_are_accepted(self):
        agent = _agent(Budget(max_iterations=10))
        assert _sent_budget(agent, {"max_duration_seconds": 900}) == {"maxIterations": 10, "maxDurationSeconds": 900}
        assert _sent_budget(agent, Budget(max_cost=2.5)) == {"maxIterations": 10, "maxCost": 2.5}

    def test_a_none_field_counts_as_not_set(self):
        agent = _agent(Budget(max_cost=1))
        assert _sent_budget(agent, {"maxCost": None, "maxDurationSeconds": 60}) == {
            "maxCost": 1,
            "maxDurationSeconds": 60,
        }

    def test_zero_is_a_value_the_caller_sets(self):
        assert _sent_budget(_agent(Budget(max_cost=1)), {"max_cost": 0}) == {"maxCost": 0}

    def test_an_empty_run_budget_keeps_the_agent_budget(self):
        assert _sent_budget(_agent(Budget(max_cost=1)), {}) == {"maxCost": 1}

    def test_an_empty_run_budget_and_no_agent_budget_send_no_budget(self):
        assert _sent_budget(_agent(), {}) is None

    def test_the_agent_budget_is_not_changed(self):
        agent = _agent(Budget(max_cost=1))
        _sent_budget(agent, {"maxCost": 5})
        assert agent.budget == Budget(max_cost=1)
        assert agent.build_run_payload(query="q")["executionParams"]["budget"] == {"maxCost": 1}

    def test_the_callers_dict_is_not_changed(self):
        params = {"budget": {"max_cost": 5}}
        _agent().build_run_payload(query="q", execution_params=params)
        assert params == {"budget": {"max_cost": 5}}

    def test_an_unknown_field_is_not_sent_and_warns(self):
        with pytest.warns(UserWarning, match=r"unknown field\(s\) max_duration\. They are not sent"):
            sent = _sent_budget(_agent(Budget(max_cost=1)), {"max_duration": 7200, "maxCost": 5})
        assert sent == {"maxCost": 5}

    def test_the_unknown_field_warning_points_at_the_callers_run(self):
        agent = _agent()
        agent.status = None
        result = MagicMock(url=None, completed=True)
        agent.handle_run_response = lambda response, **kw: result
        agent.before_run = lambda *a, **k: None
        agent.after_run = lambda result, *a, **k: None
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            agent.run_async(query="hi", execution_params={"budget": {"max_duration": 1}})
        hits = [w for w in caught if "unknown field" in str(w.message)]
        assert hits and hits[0].filename == __file__, [w.filename for w in hits]

    def test_a_budget_of_another_type_is_refused(self):
        with pytest.raises(TypeError, match=r"execution_params\['budget'\] must be a Budget or a dict, got int"):
            _sent_budget(_agent(), 7200)

    def test_the_deprecated_max_iterations_still_yields_to_a_run_budget_cap(self):
        agent = _agent()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            payload = agent.build_run_payload(
                query="q", execution_params={"budget": {"maxIterations": 20}, "max_iterations": 7}
            )
        assert payload["executionParams"]["budget"] == {"maxIterations": 20}
        assert any(Agent._BUDGET_ITER_CONFLICT_MSG == str(w.message) for w in caught)

    def test_the_deprecated_max_iterations_fills_an_unset_cap(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            payload = _agent().build_run_payload(
                query="q", execution_params={"budget": {"maxCost": 5}, "max_iterations": 7}
            )
        assert payload["executionParams"]["budget"] == {"maxCost": 5, "maxIterations": 7}


class TestThePollWaitsForTheRunBudget:
    """Part J: nothing between the client and the engine gives up before the run's own limit."""

    def test_the_run_budget_duration_sets_the_poll_timeout(self):
        timeout = _agent()._default_poll_timeout({"execution_params": {"budget": {"maxDurationSeconds": 7200}}})
        assert timeout == 7200 + ALLOWANCE

    def test_it_wins_over_the_agent_duration(self):
        agent = _agent(Budget(max_duration_seconds=600))
        assert agent._default_poll_timeout({"execution_params": {"budget": Budget(max_duration_seconds=7200)}}) == (
            7200 + ALLOWANCE
        )

    def test_without_a_run_duration_the_agent_duration_stays(self):
        agent = _agent(Budget(max_duration_seconds=900))
        assert agent._default_poll_timeout({"execution_params": {"budget": {"maxCost": 5}}}) == 900 + ALLOWANCE


class TestRunBudgetOnTheSessionPath:
    def test_a_budget_in_execution_params_is_merged_over_the_session_budget(self):
        config = ExecutionConfig(
            budget=Budget(max_iterations=150, max_cost=1),
            execution_params={"budget": {"maxDurationSeconds": 7200, "maxCost": 5}},
        )
        assert config.to_api_dict()["executionParams"]["budget"] == {
            "maxIterations": 150,
            "maxDurationSeconds": 7200,
            "maxCost": 5,
        }

    def test_without_a_session_budget_the_run_budget_is_sent(self):
        config = ExecutionConfig(execution_params={"budget": {"max_duration_seconds": 7200}})
        assert config.to_api_dict()["executionParams"]["budget"] == {"maxDurationSeconds": 7200}

    def test_the_session_budget_alone_is_unchanged(self):
        assert ExecutionConfig(budget=Budget(max_cost=1)).to_api_dict() == {
            "executionParams": {"budget": {"maxCost": 1}}
        }

    def test_the_session_poll_timeout_follows_the_run_budget(self):
        config = ExecutionConfig(
            budget=Budget(max_duration_seconds=600), execution_params={"budget": {"maxDurationSeconds": 7200}}
        )
        assert _agent()._default_poll_timeout({}, session_config=config) == 7200 + ALLOWANCE


class TestRunBudgetsAcrossTheMessagesOfASession:
    """A run cap is saved to the session, so later runs must keep it."""

    @staticmethod
    def _run(agent, session, params):
        agent._apply_run_overrides_to_session(session, {"execution_params": params})
        return session.execution_config.to_api_dict()["executionParams"]

    @pytest.mark.filterwarnings("ignore::UserWarning")
    @pytest.mark.parametrize("reloaded", [False, True])
    def test_a_later_override_keeps_the_caps_of_earlier_runs(self, reloaded):
        agent, session = _agent(), MagicMock()
        session.execution_config = ExecutionConfig(budget=Budget(max_duration_seconds=600))

        self._run(agent, session, {"budget": {"maxDurationSeconds": 7200}})
        if reloaded:
            session.execution_config = ExecutionConfig.from_dict(session.execution_config.to_api_dict())
        sent = self._run(agent, session, {"budget": {"max_cost": 5}})
        assert sent["budget"] == {"maxDurationSeconds": 7200, "maxCost": 5}

        sent = self._run(agent, session, {"max_tokens": 9})
        assert sent == {"maxTokens": 9, "budget": {"maxDurationSeconds": 7200, "maxCost": 5}}

    @pytest.mark.filterwarnings("ignore::UserWarning")
    def test_the_agent_budget_only_fills_caps_the_run_leaves_unset(self):
        agent, session = _agent(Budget(max_duration_seconds=600, max_iterations=10)), MagicMock()
        session.execution_config = None
        sent = self._run(agent, session, {"budget": {"maxDurationSeconds": 7200}})
        assert sent["budget"] == {"maxDurationSeconds": 7200, "maxIterations": 10}

    def test_an_unknown_field_warns_once_at_the_caller_and_is_not_stored(self):
        agent, session = _agent(), MagicMock()
        session.execution_config = None
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            sent = self._run(agent, session, {"budget": {"maxCost": 5, "max_duration": 60}})
            self._run(agent, session, {"max_tokens": 9})
        unknown = [w for w in caught if "unknown field" in str(w.message)]
        assert [w.filename for w in unknown] == [__file__]
        assert sent["budget"] == {"maxCost": 5}
