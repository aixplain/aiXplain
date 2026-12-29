"""The backend's bash team-grant refusal reaches the caller as a clear error.

The platform allows bash per team (the team feature ``agent_bash``). A save that adds
``bash`` to an agent of a team without the grant gets HTTP 403 with the code
``err.agent_bash_team_not_granted``. These tests send that response through the real
client, so the error is built exactly as on a live call.
"""

import json
from unittest.mock import patch

import pytest
import requests

from aixplain import Aixplain
from aixplain.v2 import BashToolkit, ResourceError

CODE = "err.agent_bash_team_not_granted"
BACKEND_TEXT = "Your team cannot create agents with bash. Ask aiXplain support to enable bash for your team."
SAVE_HINT = "To save the agent without bash, remove 'bash' from builtin_tools."


@pytest.fixture
def aix() -> Aixplain:
    """Return an isolated client."""
    return Aixplain(api_key="test-key", backend_url="https://example.test")


def _response(status: int, body: dict) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body).encode()
    response.headers["Content-Type"] = "application/json"
    response.url = "https://example.test/v2/agents"
    return response


def _reply(aix: Aixplain, status: int, body: dict):
    return patch.object(aix.client.session, "request", return_value=_response(status, body))


# The 403 body shapes the backend can send: the code alone (NestJS default), the code
# with a ``detail`` text (the voucher error pattern), or the text with a ``code`` field.
CODE_ONLY = {"statusCode": 403, "message": CODE, "error": "Forbidden"}
CODE_AND_DETAIL = {"statusCode": 403, "message": CODE, "detail": BACKEND_TEXT}
TEXT_AND_CODE = {"statusCode": 403, "message": BACKEND_TEXT, "code": CODE}


@pytest.mark.parametrize("body", [CODE_ONLY, CODE_AND_DETAIL, TEXT_AND_CODE], ids=["code", "detail", "text"])
def test_a_create_with_bash_raises_a_clear_error(aix, body):
    """The message names the agent, says how to get the grant, and keeps the code."""
    agent = aix.Agent(name="Build agent", instructions="Run the tests.", builtin_tools=["file", "bash"])

    with _reply(aix, 403, body), pytest.raises(ResourceError) as raised:
        agent.save()

    assert str(raised.value) == f"Failed to save agent 'Build agent': {BACKEND_TEXT} {SAVE_HINT} ({CODE})"
    assert raised.value.status_code == 403
    assert raised.value.response_data == body
    assert agent.id is None


def test_an_update_that_adds_bash_raises_the_same_error(aix):
    """The PUT path is refused in the same way, and the agent keeps its local status."""
    agent = aix.Agent(id="agent-1", name="Build agent", instructions="Run the tests.", builtin_tools=["file"])
    agent._update_saved_state()
    status_before = agent.status
    agent.builtin_tools.append(BashToolkit(timeout=900))

    with _reply(aix, 403, CODE_ONLY) as request, pytest.raises(ResourceError) as raised:
        agent.save()

    assert request.call_args.kwargs["method"].lower() == "put"
    assert str(raised.value).startswith(f"Failed to save agent 'Build agent': {BACKEND_TEXT}")
    assert agent.status == status_before


def test_the_original_error_stays_the_cause(aix):
    """Code that walks ``__cause__`` still finds the HTTP error."""
    agent = aix.Agent(name="Build agent", builtin_tools=["bash"])

    with _reply(aix, 403, CODE_ONLY), pytest.raises(ResourceError) as raised:
        agent.save()

    assert raised.value.__cause__ is not None
    assert CODE in str(raised.value.__cause__)


def test_a_duplicate_of_an_agent_with_bash_raises_a_clear_error(aix):
    """``duplicate()`` creates an agent on the server, so the same rule applies."""
    agent = aix.Agent(id="agent-1", name="Build agent", builtin_tools=["bash"])

    with _reply(aix, 403, CODE_ONLY), pytest.raises(ResourceError) as raised:
        agent.duplicate()

    assert str(raised.value) == f"Failed to duplicate agent 'Build agent': {BACKEND_TEXT} ({CODE})"
    assert raised.value.status_code == 403


@pytest.mark.parametrize(
    "status, body",
    [
        (403, {"statusCode": 403, "message": "err.user_is_not_owner", "error": "Forbidden"}),
        (400, {"statusCode": 400, "message": CODE}),
    ],
    ids=["other-403", "code-on-a-400"],
)
def test_other_errors_keep_the_generic_message(aix, status, body):
    """Only the 403 with the bash code changes. Every other error reads as before."""
    agent = aix.Agent(name="Build agent", builtin_tools=["bash"])

    with _reply(aix, status, body), pytest.raises(ResourceError) as raised:
        agent.save()

    assert str(raised.value) == f"Failed to save resource: {body['message']}"
    assert raised.value.status_code == status
