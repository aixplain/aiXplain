"""Serializing an agent must never mutate it (BUG-2553).

``is_modified`` (read by every ``run()``) and ``build_save_payload()`` used to
swap ``agent.tools`` / ``agent.files`` for serializable stand-ins and restore
them afterwards. Two threads sharing one agent could interleave the swap and
the restore and leave ``agent.tools`` holding ``{"id", "type"}`` dicts for good,
and a ``to_dict()`` that raised inside ``build_save_payload()`` left the agent
with ``tools == []``. These tests run offline.
"""

import sys
import threading
from unittest.mock import Mock, patch

import pytest

from aixplain import Agent, Model, Parameter, Tool


def _bound_agent_cls() -> type:
    ctx = Mock(client=Mock(), backend_url="https://platform-api.aixplain.com", api_key="k")
    ctx.Model = Model
    ctx.Tool = Tool

    class BoundAgent(Agent):
        context = ctx

    return BoundAgent


def _agent_with_tools(count: int = 10):
    tools = []
    for index in range(count):
        model = Model(id=f"m{index}", name=f"model-{index}", params=[Parameter(name="temperature", data_type="number")])
        model.inputs.temperature = 0.1 * index
        tools.append(model)
    agent = _bound_agent_cls()(name="n", description="d", tools=list(tools), files=["file-1"])
    agent._update_saved_state()
    return agent, tools


@pytest.fixture
def fast_thread_switching():
    previous = sys.getswitchinterval()
    sys.setswitchinterval(1e-4)
    try:
        yield
    finally:
        sys.setswitchinterval(previous)


def _assert_tools_intact(agent, tools) -> None:
    assert len(agent.tools) == len(tools)
    assert all(current is original for current, original in zip(agent.tools, tools))


class TestSerializationDoesNotMutateAgent:
    def test_is_modified_never_swaps_fields_on_the_agent(self):
        agent, tools = _agent_with_tools(3)
        original_files = agent.files
        seen = []

        real_to_dict = Agent.to_dict

        def spying_to_dict(instance):
            # Whatever is being serialized, the live agent must stay untouched.
            seen.append((list(agent.tools), agent.files))
            return real_to_dict(instance)

        with patch.object(Agent, "to_dict", spying_to_dict):
            assert agent.is_modified is False
            agent.build_save_payload()

        assert seen
        for tools_during, files_during in seen:
            assert all(current is original for current, original in zip(tools_during, tools))
            assert len(tools_during) == len(tools)
            assert files_during is original_files

    def test_concurrent_is_modified_reads_keep_the_tool_objects(self, fast_thread_switching):
        agent, tools = _agent_with_tools(10)
        expected_payload_tools = agent.build_save_payload()["tools"]

        for _trial in range(3):
            barrier = threading.Barrier(8)
            errors = []

            def reader():
                try:
                    barrier.wait()
                    for _ in range(15):
                        agent.is_modified
                except Exception as exc:  # pragma: no cover - surfaced below
                    errors.append(exc)

            threads = [threading.Thread(target=reader) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            assert not errors
            _assert_tools_intact(agent, tools)

        assert agent.is_modified is False
        assert agent.build_save_payload()["tools"] == expected_payload_tools

    def test_failing_to_dict_in_build_save_payload_leaves_agent_intact(self):
        agent, tools = _agent_with_tools(3)
        original_files = agent.files
        original_inspectors = agent.inspectors
        expected_payload_tools = agent.build_save_payload()["tools"]

        with patch.object(Agent, "to_dict", side_effect=RuntimeError("boom")):
            with pytest.raises(RuntimeError, match="boom"):
                agent.build_save_payload()

        _assert_tools_intact(agent, tools)
        assert agent.files is original_files
        assert agent.inspectors is original_inspectors
        assert agent.is_modified is False
        assert agent.build_save_payload()["tools"] == expected_payload_tools

    def test_failing_to_dict_in_is_modified_leaves_agent_intact(self):
        agent, tools = _agent_with_tools(3)
        original_files = agent.files

        with patch.object(Agent, "to_dict", side_effect=RuntimeError("boom")):
            with pytest.raises(RuntimeError, match="boom"):
                agent.is_modified

        _assert_tools_intact(agent, tools)
        assert agent.files is original_files
        assert agent.is_modified is False

    def test_serialized_state_and_payload_unchanged_by_the_copy(self):
        agent, _tools = _agent_with_tools(2)

        state = agent._get_serializable_state()
        assert state["tools"] == [
            {"id": "m0", "type": agent.tools[0].type, "timeout": None},
            {"id": "m1", "type": agent.tools[1].type, "timeout": None},
        ]
        assert state["files"] == [{"id": "file-1"}]

        payload = agent.build_save_payload()
        temperatures = [
            next(p["value"] for p in entry["parameters"] if p["name"] == "temperature") for entry in payload["tools"]
        ]
        assert temperatures == [0.0, 0.1]
