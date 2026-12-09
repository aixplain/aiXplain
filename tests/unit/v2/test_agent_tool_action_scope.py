"""A tool's stored action scope survives ``Agent.get()`` + save (ENG-4055).

Each tool attached to an agent carries an optional ``actions`` list: the subset
of the tool's actions that are enabled (missing or empty means all of them).
Hydration used to ignore that list and rebuild the scope from the keys of the
nested ``parameters`` snapshot, so a fetched-and-saved agent either lost the
scope (all actions enabled) or widened it to every action in the snapshot.
"""

from typing import List
from unittest.mock import MagicMock, patch

import pytest

from aixplain import Agent, Model, Tool
from aixplain.v2.integration import ActionInputSpec, ActionSpec

ALL_ACTIONS = [
    "search",
    "count",
    "get",
    "metadata",
    "create",
    "update",
    "delete",
    "list",
    "upsert",
    "export",
    "import",
]
SCOPE = ["search", "count", "get", "metadata"]


def _spec(name: str) -> ActionSpec:
    return ActionSpec(
        name=name,
        slug=name.upper(),
        description=f"{name} action",
        inputs=[ActionInputSpec(name="query", code="query", datatype="text")],
    )


def _list_actions(self) -> List[ActionSpec]:
    return [_spec(name) for name in ALL_ACTIONS]


def _list_inputs(self, *actions: str) -> List[ActionSpec]:
    return [_spec(name) for name in actions]


@pytest.fixture
def context():
    """Bind a mock context to Agent and stub the tool's action discovery calls."""
    original = Agent.context
    mock = MagicMock()
    mock.Tool = Tool
    mock.Model = Model
    Agent.context = mock
    try:
        with (
            patch.object(Tool, "list_actions", _list_actions),
            patch.object(Tool, "_list_inputs", _list_inputs),
        ):
            yield mock
    finally:
        Agent.context = original


def _snapshot(names: List[str]) -> List[dict]:
    return [
        {
            "code": name.upper(),
            "name": name,
            "description": "",
            "inputs": {"query": {"name": "query", "value": None, "datatype": "text"}},
        }
        for name in names
    ]


def _tool_entry(**extra) -> dict:
    return {"id": "t-db", "type": "tool", "name": "database", "description": "d", **extra}


def _fetch(context: MagicMock, tool_entry: dict) -> Agent:
    context.client.get.return_value = {"id": "A1", "name": "agent", "tools": [tool_entry]}
    return Agent.get("A1")


def _saved_tool(agent: Agent) -> dict:
    return next(t for t in agent.build_save_payload()["tools"] if t["id"] == "t-db")


def test_stored_scope_without_parameters_is_sent_back(context):
    agent = _fetch(context, _tool_entry(actions=list(SCOPE)))

    assert _saved_tool(agent)["actions"] == SCOPE


def test_stored_scope_wins_over_wider_parameters_snapshot(context):
    agent = _fetch(context, _tool_entry(actions=list(SCOPE), parameters=_snapshot(ALL_ACTIONS)))

    assert _saved_tool(agent)["actions"] == SCOPE


def test_stored_scope_is_sent_by_save(context):
    agent = _fetch(context, _tool_entry(actions=list(SCOPE), parameters=_snapshot(ALL_ACTIONS)))
    context.client.request.return_value = {"id": "A1", "name": "agent"}

    agent.save()

    payload = context.client.request.call_args.kwargs["json"]
    tool = next(t for t in payload["tools"] if t["id"] == "t-db")
    assert tool["actions"] == SCOPE


def test_tool_without_stored_scope_still_sends_none(context):
    agent = _fetch(context, _tool_entry())

    assert "actions" not in _saved_tool(agent)


def test_user_change_to_scope_after_get_is_sent(context):
    agent = _fetch(context, _tool_entry(actions=list(SCOPE), parameters=_snapshot(ALL_ACTIONS)))
    agent.tools[0].allowed_actions = ["search", "create"]

    assert _saved_tool(agent)["actions"] == ["search", "create"]
