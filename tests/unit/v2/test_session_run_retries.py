"""``run_retries`` applies to the message POST of ``agent.run(session=...)`` (BUG-2556).

A session run submits through ``POST /sessions/{id}/messages``. It used to make
exactly one attempt whatever ``run_retries`` said, while ``run()`` without a
session re-submitted 429/5xx responses. The tests drive a real
``AixplainClient`` and mock only ``requests.Session.request``, so every
``APIError`` (and its status code) is built by the SDK itself.
"""

import json
from unittest.mock import Mock, patch

import pytest
import requests

from aixplain import Agent, AgentRunResult, Session
from aixplain.v2.client import AixplainClient
from aixplain.v2.exceptions import APIError

BASE_URL = "https://platform-api.aixplain.com"

USER_MESSAGE = {
    "id": "msg_user",
    "sessionId": "sess_r",
    "userId": "u1",
    "agentId": "agent_99",
    "role": "user",
    "content": "hi",
    "sequence": 1,
    "requestId": "req_ok",
    "createdAt": "2025-06-01T10:01:00Z",
}


def _response(status, body):
    resp = requests.Response()
    resp.status_code = status
    resp._content = json.dumps(body).encode() if not isinstance(body, bytes) else body
    resp.headers["Content-Type"] = "application/json"
    resp.url = f"{BASE_URL}/sessions/sess_r/messages"
    return resp


def _ok():
    return _response(201, USER_MESSAGE)


def _err(status):
    return _response(status, {"message": f"upstream said {status}"})


@pytest.fixture
def setup():
    client = AixplainClient(base_url=BASE_URL, team_api_key="test_key")
    ctx = Mock(client=client, backend_url=BASE_URL, api_key="test_key")

    class BoundAgent(Agent):
        context = ctx

    class BoundSession(Session):
        context = ctx

    ctx.Session = BoundSession
    agent = BoundAgent(id="agent_99", name="A")
    agent._update_saved_state()
    session = BoundSession(agent=agent, name="thread")
    session.id = "sess_r"

    poll_result = AgentRunResult.from_dict(
        {"status": "SUCCESS", "completed": True, "data": {"output": "ok"}, "requestId": "req_ok"}
    )
    with (
        patch.object(client.session, "request") as request,
        patch.object(BoundAgent, "sync_poll", return_value=poll_result) as sync_poll,
        patch("aixplain.v2.resource.sleep_with_jitter") as sleep,
    ):
        yield agent, session, request, sync_poll, sleep


def _message_posts(request):
    return [c for c in request.call_args_list if c.kwargs["url"].endswith("/sessions/sess_r/messages")]


def test_503_is_retried_then_succeeds(setup):
    agent, session, request, sync_poll, sleep = setup
    request.side_effect = [_err(503), _err(503), _ok()]

    result = agent.run("hi", session=session, run_retries=3, run_retry_wait=0)

    assert len(_message_posts(request)) == 3
    assert sleep.call_count == 2
    sync_poll.assert_called_once()
    assert sync_poll.call_args.args[0] == "req_ok"
    assert result.status == "SUCCESS"


def test_429_is_retried(setup):
    agent, session, request, sync_poll, _ = setup
    request.side_effect = [_err(429), _ok()]

    agent.run("hi", session=session, run_retries=1, run_retry_wait=0)

    assert len(_message_posts(request)) == 2
    sync_poll.assert_called_once()


def test_503_exhaustion_raises_after_one_plus_run_retries_posts(setup):
    agent, session, request, sync_poll, _ = setup
    request.side_effect = [_err(503)] * 10

    with pytest.raises(APIError) as exc_info:
        agent.run("hi", session=session, run_retries=3, run_retry_wait=0)

    assert exc_info.value.status_code == 503
    assert len(_message_posts(request)) == 4
    sync_poll.assert_not_called()


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_4xx_is_not_retried(setup, status):
    agent, session, request, sync_poll, sleep = setup
    request.side_effect = [_err(status), _ok()]

    with pytest.raises(APIError) as exc_info:
        agent.run("hi", session=session, run_retries=3, run_retry_wait=0)

    assert exc_info.value.status_code == status
    assert len(_message_posts(request)) == 1
    sleep.assert_not_called()
    sync_poll.assert_not_called()


@pytest.mark.parametrize("kwargs", [{}, {"run_retries": 0}])
def test_no_run_retries_makes_a_single_attempt(setup, kwargs):
    agent, session, request, sync_poll, _ = setup
    request.side_effect = [_err(503), _ok()]

    with pytest.raises(APIError):
        agent.run("hi", session=session, **kwargs)

    assert len(_message_posts(request)) == 1
    sync_poll.assert_not_called()


@pytest.mark.parametrize(
    "transport_error",
    [requests.ConnectionError("connection reset"), requests.ReadTimeout("read timed out")],
)
def test_transport_error_is_never_resent(setup, transport_error):
    """The message may already have reached the backend: never re-send it."""
    agent, session, request, sync_poll, sleep = setup
    request.side_effect = [transport_error, _ok()]

    with pytest.raises(Exception) as exc_info:
        agent.run("hi", session=session, run_retries=3, run_retry_wait=0)

    assert not (isinstance(exc_info.value, APIError) and exc_info.value.status_code == 0)
    assert len(_message_posts(request)) == 1
    sleep.assert_not_called()
    sync_poll.assert_not_called()


def _fake_clock(sleep, step):
    """Each retry wait advances a fake clock by ``step`` seconds."""
    now = [1000.0]
    sleep.side_effect = lambda *_: now.__setitem__(0, now[0] + step)
    return patch("aixplain.v2.agent.time", Mock(time=lambda: now[0]), create=True)


def test_retries_stop_once_the_caller_timeout_is_spent(setup):
    """``run_retries`` cannot multiply ``timeout`` (same rule as ``run()``)."""
    agent, session, request, sync_poll, sleep = setup
    request.side_effect = [_err(503)] * 10

    with _fake_clock(sleep, step=6.0):
        with pytest.raises(TimeoutError):
            agent.run("hi", session=session, timeout=10, run_retries=3, run_retry_wait=0)

    # t=0 POST (503), wait -> t=6, POST (503), wait -> t=12: budget spent, no third POST.
    assert len(_message_posts(request)) == 2
    sync_poll.assert_not_called()


def test_retries_within_the_caller_timeout_still_succeed(setup):
    agent, session, request, sync_poll, sleep = setup
    request.side_effect = [_err(503), _ok()]

    with _fake_clock(sleep, step=1.0):
        agent.run("hi", session=session, timeout=10, run_retries=3, run_retry_wait=0)

    assert len(_message_posts(request)) == 2
    sync_poll.assert_called_once()
