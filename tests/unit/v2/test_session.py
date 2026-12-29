"""Unit tests for the v2 Session module.

This module tests Session, SessionMessage, and SessionMessageAttachment
dataclasses, serialization, CRUD operations, and the MIME-to-AttachmentType
mapping — all with mocked HTTP calls.
"""

import warnings
from unittest.mock import Mock, patch, call

import pytest

from aixplain import ExecutionConfig, Session, SessionMessage, SessionMessageAttachment
from aixplain.v2.session import EXECUTION_PARAMS_MAP, _mime_to_attachment_type, _normalize_execution_params
from aixplain import SessionStatus, RunStatus, MessageRole, Reaction, AttachmentType
from aixplain import Agent, Budget
from aixplain import File
from aixplain import ValidationError, APIError, ResourceError


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_mock_context(**overrides):
    """Create a mock Aixplain context with a mock client."""
    client = Mock()
    ctx = Mock(
        client=client,
        backend_url="https://platform-api.aixplain.com",
        api_key="test_key",
    )
    for k, v in overrides.items():
        setattr(ctx, k, v)
    return ctx


def _bound_session_class(ctx=None):
    """Return a Session subclass bound to a mock context."""
    ctx = ctx or _make_mock_context()

    class BoundSession(Session):
        context = ctx

    return BoundSession


def _bound_agent_class(ctx=None):
    """Return an Agent subclass bound to a mock context."""
    ctx = ctx or _make_mock_context()

    class BoundAgent(Agent):
        context = ctx

    return BoundAgent


# Sample API payloads ---------------------------------------------------

SAMPLE_SESSION_DICT = {
    "id": "sess_001",
    "userId": "user_42",
    "agentId": "agent_99",
    "name": "My Session",
    "status": "active",
    "runStatus": "idle",
    "messageCount": 3,
    "lastMessagePreview": "Hello there",
    "lastMessageAt": "2025-06-01T12:00:00Z",
    "createdAt": "2025-06-01T10:00:00Z",
    "updatedAt": "2025-06-01T12:00:00Z",
}

SAMPLE_MESSAGE_DICT = {
    "id": "msg_001",
    "sessionId": "sess_001",
    "userId": "user_42",
    "agentId": "agent_99",
    "role": "user",
    "content": "Hello!",
    "sequence": 1,
    "requestId": "req_001",
    "reaction": None,
    "attachments": None,
    "createdAt": "2025-06-01T10:01:00Z",
}


def _background_event_lines(*events):
    """Encode SSE event blocks as byte lines for the stream parser."""
    return [line.encode("utf-8") for event in events for line in event]


def _background_response(lines):
    response = Mock()
    response.iter_lines.return_value = iter(lines)
    return response


def test_background_events_parses_multiline_and_trailing_event_and_request():
    ctx = _make_mock_context()
    response = _background_response(
        _background_event_lines(
            [
                ": keep-alive",
                "",
                "event: message",
                'data: {"id":"msg_1",',
                'data: "sequence":1,"role":"assistant",',
                'data: "content":"hello"}',
                "",
            ],
            ['data: {"id":"msg_2","sequence":2,"role":"assistant","content":"last"}'],
        )
    )
    ctx.client.request_stream.return_value = response
    session = _bound_session_class(ctx)(id="sess_001", agent_id="agent_99")

    stream = session.background_events(after_sequence=4)
    ctx.client.request_stream.assert_not_called()
    messages = list(stream)

    ctx.client.request_stream.assert_called_once_with(
        "GET", "v1/sessions/sess_001/messages/background-events", params={"afterSequence": 4}
    )
    assert [(message.id, message.sequence, message.content) for message in messages] == [
        ("msg_1", 1, "hello"),
        ("msg_2", 2, "last"),
    ]
    response.close.assert_called_once()


@pytest.mark.parametrize("value", [-1, None, "5", True])
def test_background_events_rejects_invalid_after_sequence(value):
    session = _bound_session_class()(id="sess_001", agent_id="agent_99")

    with pytest.raises(ValueError, match="after_sequence"):
        session.background_events(after_sequence=value)


@pytest.mark.parametrize(
    "lines",
    [
        [b"data: {bad json", b""],
        [b"data: \xff", b""],
    ],
)
def test_background_events_wraps_invalid_payloads(lines):
    ctx = _make_mock_context()
    response = _background_response(lines)
    ctx.client.request_stream.return_value = response
    session = _bound_session_class(ctx)(id="sess_001", agent_id="agent_99")

    with pytest.raises(ResourceError, match="Invalid background event"):
        list(session.background_events())
    response.close.assert_called_once()


def test_background_events_skips_non_message_frames_and_raises_error_event():
    ctx = _make_mock_context()
    response = _background_response(
        _background_event_lines(
            ['data: {"heartbeat":true}', ""],
            ["event: error", 'data: {"error":"worker failed"}', ""],
        )
    )
    ctx.client.request_stream.return_value = response
    session = _bound_session_class(ctx)(id="sess_001", agent_id="agent_99")

    with pytest.raises(ResourceError, match="worker failed"):
        list(session.background_events())
    response.close.assert_called_once()


# =========================================================================
# Enum tests
# =========================================================================


class TestSessionEnums:
    """Verify new enums have expected members and values."""

    def test_session_status_values(self):
        assert SessionStatus.ACTIVE == "active"
        assert SessionStatus.COMPLETED == "completed"
        assert SessionStatus.FAILED == "failed"
        assert SessionStatus.ARCHIVED == "archived"

    def test_run_status_values(self):
        assert RunStatus.IDLE == "idle"
        assert RunStatus.RUNNING == "running"
        assert RunStatus.COMPLETED == "completed"

    def test_message_role_values(self):
        assert MessageRole.USER == "user"
        assert MessageRole.ASSISTANT == "assistant"

    def test_reaction_values(self):
        assert Reaction.LIKE == "LIKE"
        assert Reaction.DISLIKE == "DISLIKE"

    def test_attachment_type_values(self):
        assert AttachmentType.TEXT == "text"
        assert AttachmentType.IMAGE == "image"
        assert AttachmentType.VIDEO == "video"
        assert AttachmentType.AUDIO == "audio"
        assert AttachmentType.DOCUMENT == "document"
        assert AttachmentType.CODE == "code"
        assert AttachmentType.UNKNOWN == "unknown"


# =========================================================================
# MIME type mapping
# =========================================================================


class TestMimeToAttachmentType:
    """Tests for the _mime_to_attachment_type helper."""

    @pytest.mark.parametrize(
        "mime, expected",
        [
            ("image/png", "image"),
            ("image/jpeg", "image"),
            ("video/mp4", "video"),
            ("audio/mpeg", "audio"),
            ("audio/wav", "audio"),
            ("text/plain", "text"),
            ("text/csv", "text"),
        ],
    )
    def test_main_type_mapping(self, mime, expected):
        assert _mime_to_attachment_type(mime) == expected

    @pytest.mark.parametrize(
        "mime",
        [
            "text/x-python",
            "application/javascript",
            "application/x-javascript",
            "application/typescript",
        ],
    )
    def test_code_types(self, mime):
        assert _mime_to_attachment_type(mime) == "code"

    @pytest.mark.parametrize(
        "mime",
        [
            "application/pdf",
            "application/msword",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "application/vnd.ms-excel",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ],
    )
    def test_document_types(self, mime):
        assert _mime_to_attachment_type(mime) == "document"

    def test_unknown_fallback(self):
        assert _mime_to_attachment_type("application/octet-stream") == "unknown"

    def test_empty_string(self):
        assert _mime_to_attachment_type("") == "unknown"

    def test_none_like_empty(self):
        # None is not str, but the function guards against falsy values
        assert _mime_to_attachment_type("") == "unknown"


# =========================================================================
# SessionMessageAttachment
# =========================================================================


class TestSessionMessageAttachment:
    """Tests for the SessionMessageAttachment dataclass."""

    def test_create_minimal(self):
        att = SessionMessageAttachment(url="https://example.com/f.png")
        assert att.url == "https://example.com/f.png"
        assert att.name is None
        assert att.type is None

    def test_create_full(self):
        att = SessionMessageAttachment(url="https://example.com/f.png", name="f.png", type="image")
        assert att.name == "f.png"
        assert att.type == "image"

    def test_serialization_roundtrip(self):
        att = SessionMessageAttachment(url="https://example.com/f.png", name="f.png", type="image")
        d = att.to_dict()
        assert d["url"] == "https://example.com/f.png"
        restored = SessionMessageAttachment.from_dict(d)
        assert restored.url == att.url
        assert restored.name == att.name
        assert restored.type == att.type


# =========================================================================
# SessionMessage
# =========================================================================


class TestSessionMessage:
    """Tests for the SessionMessage dataclass."""

    def test_from_dict_maps_camel_case(self):
        msg = SessionMessage.from_dict(SAMPLE_MESSAGE_DICT)
        assert msg.id == "msg_001"
        assert msg.session_id == "sess_001"
        assert msg.user_id == "user_42"
        assert msg.agent_id == "agent_99"
        assert msg.role == "user"
        assert msg.content == "Hello!"
        assert msg.sequence == 1
        assert msg.request_id == "req_001"
        assert msg.reaction is None
        assert msg.attachments is None
        assert msg.created_at == "2025-06-01T10:01:00Z"

    def test_to_dict_uses_camel_case(self):
        msg = SessionMessage(
            id="m1",
            session_id="s1",
            user_id="u1",
            agent_id="a1",
            role="assistant",
            content="Hi",
            sequence=2,
            created_at="2025-01-01",
        )
        d = msg.to_dict()
        assert d["sessionId"] == "s1"
        assert d["userId"] == "u1"
        assert d["agentId"] == "a1"
        assert d["requestId"] is None
        assert d["createdAt"] == "2025-01-01"

    def test_with_attachments(self):
        data = {
            **SAMPLE_MESSAGE_DICT,
            "attachments": [{"url": "https://example.com/img.png", "name": "img.png", "type": "image"}],
        }
        msg = SessionMessage.from_dict(data)
        assert len(msg.attachments) == 1
        assert isinstance(msg.attachments[0], SessionMessageAttachment)
        assert msg.attachments[0].url == "https://example.com/img.png"


# =========================================================================
# Session — dataclass / serialization
# =========================================================================


class TestSessionSerialization:
    """Tests for Session dataclass creation and serialization."""

    def test_from_dict_maps_camel_case(self):
        session = Session.from_dict(SAMPLE_SESSION_DICT)
        assert session.id == "sess_001"
        assert session.user_id == "user_42"
        assert session.agent_id == "agent_99"
        assert session.name == "My Session"
        assert session.status == "active"
        assert session.run_status == "idle"
        assert session.message_count == 3
        assert session.last_message_preview == "Hello there"
        assert session.last_message_at == "2025-06-01T12:00:00Z"
        assert session.created_at == "2025-06-01T10:00:00Z"
        assert session.updated_at == "2025-06-01T12:00:00Z"

    def test_build_save_payload_create(self):
        session = Session(agent_id="agent_99", name="New")
        payload = session.build_save_payload()
        assert payload == {"agentId": "agent_99", "name": "New", "status": "active"}

    def test_build_save_payload_excludes_readonly(self):
        session = Session.from_dict(SAMPLE_SESSION_DICT)
        payload = session.build_save_payload()
        # Should NOT include read-only fields
        assert "userId" not in payload
        assert "runStatus" not in payload
        assert "messageCount" not in payload
        assert "createdAt" not in payload
        assert "updatedAt" not in payload
        assert "lastMessagePreview" not in payload
        assert "lastMessageAt" not in payload

    def test_build_save_payload_update(self):
        session = Session.from_dict(SAMPLE_SESSION_DICT)
        session.name = "Renamed"
        session.status = "archived"
        payload = session.build_save_payload()
        assert payload["name"] == "Renamed"
        assert payload["status"] == "archived"
        assert payload["agentId"] == "agent_99"

    def test_default_status_is_active(self):
        session = Session(agent_id="a1")
        assert session.status == "active"

    def test_repr(self):
        session = Session(id="sess_001", name="My Session", agent_id="a1")
        r = repr(session)
        assert "Session" in r
        assert "sess_001" in r


# =========================================================================
# Session — CRUD operations (mocked)
# =========================================================================


class TestSessionCreate:
    """Tests for Session.save() (create path)."""

    def test_save_creates_new_session(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = {
            **SAMPLE_SESSION_DICT,
            "id": "new_sess",
        }
        BoundSession = _bound_session_class(ctx)
        session = BoundSession(agent_id="agent_99", name="Test")

        session.save()

        ctx.client.request.assert_called_once()
        args, kwargs = ctx.client.request.call_args
        assert args[0] == "post"
        assert "v1/sessions" in args[1]
        assert kwargs["json"]["agentId"] == "agent_99"
        assert session.id == "new_sess"

    def test_save_updates_existing_session(self):
        ctx = _make_mock_context()
        ctx.client.request.side_effect = [
            # First call: create
            {**SAMPLE_SESSION_DICT, "id": "sess_001"},
            # Second call: update
            None,
        ]
        BoundSession = _bound_session_class(ctx)
        session = BoundSession(agent_id="agent_99", name="Test")
        session.save()
        assert session.id == "sess_001"

        # Now update
        session.name = "Renamed"
        session.save()

        second_call = ctx.client.request.call_args_list[1]
        assert second_call[0][0] == "put"
        assert "sess_001" in second_call[0][1]


class TestSessionGet:
    """Tests for Session.get()."""

    def test_get_by_id(self):
        ctx = _make_mock_context()
        ctx.client.get.return_value = SAMPLE_SESSION_DICT
        BoundSession = _bound_session_class(ctx)

        session = BoundSession.get("sess_001")

        ctx.client.get.assert_called_once()
        call_path = ctx.client.get.call_args[0][0]
        assert "v1/sessions/sess_001" in call_path
        assert session.id == "sess_001"
        assert session.agent_id == "agent_99"


class TestSessionDelete:
    """Tests for Session.delete()."""

    def test_delete_session(self):
        ctx = _make_mock_context()
        ctx.client.request_raw.return_value = Mock(status_code=200, ok=True)
        BoundSession = _bound_session_class(ctx)
        session = BoundSession.from_dict(SAMPLE_SESSION_DICT)
        session.context = ctx
        session._update_saved_state()

        result = session.delete()

        ctx.client.request_raw.assert_called_once()
        args = ctx.client.request_raw.call_args[0]
        assert args[0] == "delete"
        assert "sess_001" in args[1]
        assert result.completed is True


class TestSessionSearch:
    """Tests for Session.search() classmethod (returns a Page)."""

    def test_search_returns_page_of_sessions(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = [
            SAMPLE_SESSION_DICT,
            {**SAMPLE_SESSION_DICT, "id": "sess_002", "name": "Second"},
        ]
        BoundSession = _bound_session_class(ctx)

        page = BoundSession.search()

        ctx.client.request.assert_called_once()
        args, kwargs = ctx.client.request.call_args
        assert args[0] == "get"
        assert "v1/sessions" in args[1]
        assert page.total == 2
        assert page.page_total == 1
        assert page.page_number == 0
        assert len(page.results) == 2
        assert page.results[0].id == "sess_001"
        assert page.results[1].id == "sess_002"
        # Page is iterable over its results.
        assert [s.id for s in page] == ["sess_001", "sess_002"]

    def test_search_with_agent_object_filter(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = [SAMPLE_SESSION_DICT]
        BoundSession = _bound_session_class(ctx)

        class _Agent:
            id = "agent_99"

        BoundSession.search(agent=_Agent())

        _, kwargs = ctx.client.request.call_args
        assert kwargs["params"]["agentId"] == "agent_99"

    def test_search_with_agent_id_string_filter(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = [SAMPLE_SESSION_DICT]
        BoundSession = _bound_session_class(ctx)

        BoundSession.search(agent="agent_99")

        _, kwargs = ctx.client.request.call_args
        assert kwargs["params"]["agentId"] == "agent_99"

    def test_search_with_status_filter(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = []
        BoundSession = _bound_session_class(ctx)

        BoundSession.search(status="completed")

        _, kwargs = ctx.client.request.call_args
        assert kwargs["params"]["status"] == "completed"

    def test_search_with_user_id_filter(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = []
        BoundSession = _bound_session_class(ctx)

        BoundSession.search(user_id="user_42")

        _, kwargs = ctx.client.request.call_args
        assert kwargs["params"]["userId"] == "user_42"

    def test_search_with_date_and_memory_filters(self):
        from datetime import datetime

        ctx = _make_mock_context()
        ctx.client.request.return_value = []
        BoundSession = _bound_session_class(ctx)

        BoundSession.search(
            created_after=datetime(2026, 1, 1),
            created_before="2026-06-01T00:00:00",
            memory_enabled=True,
        )

        _, kwargs = ctx.client.request.call_args
        params = kwargs["params"]
        assert params["createdAfter"] == "2026-01-01T00:00:00"
        assert params["createdBefore"] == "2026-06-01T00:00:00"
        assert params["memoryEnabled"] is True

    def test_search_forwards_pagination(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = []
        BoundSession = _bound_session_class(ctx)

        BoundSession.search(page_number=2, page_size=5)

        _, kwargs = ctx.client.request.call_args
        assert kwargs["params"]["pageNumber"] == 2
        assert kwargs["params"]["pageSize"] == 5

    def test_search_empty_result(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = []
        BoundSession = _bound_session_class(ctx)

        page = BoundSession.search()
        assert page.results == []
        assert page.total == 0

    def test_search_paginated_dict_envelope(self):
        """Tolerate a future paginated dict envelope; page_total reads pagesCount (BUG-1459)."""
        ctx = _make_mock_context()
        ctx.client.request.return_value = {
            "results": [SAMPLE_SESSION_DICT],
            "total": 17,
            "pageTotal": 1,
            "pagesCount": 4,
        }
        BoundSession = _bound_session_class(ctx)

        page = BoundSession.search(page_number=1, page_size=5)
        assert page.total == 17
        assert page.page_total == 4
        assert len(page.results) == 1

    def test_search_dict_envelope_page_total_is_not_the_item_count(self):
        """Without pagesCount, page_total is ceil(total / page_size), never pageTotal (BUG-1459)."""
        ctx = _make_mock_context()
        ctx.client.request.return_value = {
            "results": [SAMPLE_SESSION_DICT],
            "total": 17,
            "pageTotal": 1,
        }
        BoundSession = _bound_session_class(ctx)

        page = BoundSession.search(page_size=5)
        assert page.page_total == 4


# =========================================================================
# Session — message operations
# =========================================================================


class TestSessionMessages:
    """Tests for Session message methods."""

    def _make_session(self, ctx=None):
        ctx = ctx or _make_mock_context()
        BoundSession = _bound_session_class(ctx)
        session = BoundSession.from_dict(SAMPLE_SESSION_DICT)
        session.context = ctx
        session._update_saved_state()
        return session

    def test_messages_returns_list(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = [SAMPLE_MESSAGE_DICT]
        session = self._make_session(ctx)

        messages = session.messages()

        ctx.client.request.assert_called_once()
        args = ctx.client.request.call_args[0]
        assert args[0] == "get"
        assert "sess_001/messages" in args[1]
        assert len(messages) == 1
        assert isinstance(messages[0], SessionMessage)
        assert messages[0].id == "msg_001"

    def test_messages_empty(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = []
        session = self._make_session(ctx)

        messages = session.messages()
        assert messages == []

    # --- messages() pagination (BUG-949) ---

    def test_messages_without_args_sends_no_params(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = [SAMPLE_MESSAGE_DICT]
        session = self._make_session(ctx)

        session.messages()

        assert "params" not in ctx.client.request.call_args.kwargs

    def test_messages_forwards_pagination_params(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = [SAMPLE_MESSAGE_DICT]
        session = self._make_session(ctx)

        messages = session.messages(page_number=2, page_size=50)

        assert ctx.client.request.call_args.kwargs["params"] == {"pageNumber": 2, "pageSize": 50}
        assert len(messages) == 1

    def test_messages_forwards_only_given_param(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = []
        session = self._make_session(ctx)

        session.messages(page_size=10)

        assert ctx.client.request.call_args.kwargs["params"] == {"pageSize": 10}

    @pytest.mark.parametrize("key", ["results", "items"])
    def test_messages_parses_paginated_envelope(self, key):
        ctx = _make_mock_context()
        ctx.client.request.return_value = {key: [SAMPLE_MESSAGE_DICT], "total": 1}
        session = self._make_session(ctx)

        messages = session.messages(page_number=0, page_size=1)

        assert [m.id for m in messages] == ["msg_001"]

    @pytest.mark.parametrize("kwargs", [{"page_number": -1}, {"page_size": 0}])
    def test_messages_rejects_invalid_pagination(self, kwargs):
        ctx = _make_mock_context()
        session = self._make_session(ctx)

        with pytest.raises(ValueError):
            session.messages(**kwargs)
        ctx.client.request.assert_not_called()

    def test_add_message_basic(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = SAMPLE_MESSAGE_DICT
        session = self._make_session(ctx)

        msg = session.add_message(role="user", content="Hello!")

        ctx.client.request.assert_called_once()
        args, kwargs = ctx.client.request.call_args
        assert args[0] == "post"
        assert "sess_001/messages" in args[1]
        assert kwargs["json"]["role"] == "user"
        assert kwargs["json"]["content"] == "Hello!"
        assert "requestId" not in kwargs["json"]
        assert "attachments" not in kwargs["json"]
        assert isinstance(msg, SessionMessage)

    def test_add_message_with_request_id(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = SAMPLE_MESSAGE_DICT
        session = self._make_session(ctx)

        session.add_message(role="user", content="Hi", request_id="req_xyz")

        payload = ctx.client.request.call_args[1]["json"]
        assert payload["requestId"] == "req_xyz"

    def test_add_message_with_attachments(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = SAMPLE_MESSAGE_DICT
        session = self._make_session(ctx)

        attachments = [{"url": "https://example.com/f.png", "name": "f.png", "type": "image"}]
        session.add_message(role="user", content="See image", attachments=attachments)

        payload = ctx.client.request.call_args[1]["json"]
        assert len(payload["attachments"]) == 1
        assert payload["attachments"][0]["url"] == "https://example.com/f.png"

    def test_add_message_rejects_unsaved_file_object(self):
        """An unsaved File (no id yet) must not be silently re-uploaded or dropped."""
        ctx = _make_mock_context()
        session = self._make_session(ctx)
        document = File(name="notes.txt")

        with pytest.raises(ResourceError, match="must be saved"):
            session.add_message(role="user", content="q", attachments=[document])

    def test_add_message_with_saved_file_object_fetches_a_signed_url(self):
        """A saved File is attached via a signed url fetched on demand."""
        ctx = _make_mock_context()
        ctx.client.request.return_value = SAMPLE_MESSAGE_DICT
        ctx.client.get.return_value = {"url": "https://signed.example.com/handbook.pdf?sig=abc"}
        session = self._make_session(ctx)
        document = File(id="file-1", name="handbook.pdf", fileType="file")

        session.add_message(role="user", content="See the handbook", attachments=[document])

        ctx.client.get.assert_called_once_with("sdk/file-asset/file-1/file/file-1/url")
        att = ctx.client.request.call_args[1]["json"]["attachments"][0]
        assert att["url"] == "https://signed.example.com/handbook.pdf?sig=abc"
        assert att["name"] == "handbook.pdf"

    def test_add_message_rejects_saved_file_when_signed_url_fetch_fails(self):
        """A backend error fetching the signed url surfaces clearly, not as a raw exception."""
        ctx = _make_mock_context()
        ctx.client.get.side_effect = RuntimeError("boom")
        session = self._make_session(ctx)
        document = File(id="file-1", name="handbook.pdf", fileType="file")

        with pytest.raises(ResourceError, match="Could not get a signed url"):
            session.add_message(role="user", content="q", attachments=[document])

    def test_add_message_rejects_folder_attachment(self):
        """A folder has no single signed url; attach its files individually instead."""
        ctx = _make_mock_context()
        session = self._make_session(ctx)
        folder = File(id="folder-1", name="reference", fileType="folder")

        with pytest.raises(ResourceError, match="cannot be attached directly"):
            session.add_message(role="user", content="q", attachments=[folder])

    def test_add_message_with_files(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = SAMPLE_MESSAGE_DICT
        session = self._make_session(ctx)

        with (
            patch("aixplain.v2.upload_utils.FileUploader") as MockUploader,
            patch("aixplain.v2.upload_utils.MimeTypeDetector") as MockDetector,
        ):
            instance = MockUploader.return_value
            instance.upload.return_value = "https://cdn.example.com/uploaded.png"
            MockDetector.detect_mime_type.return_value = "image/png"

            session.add_message(role="user", content="File", files=["/tmp/photo.png"])

            instance.upload.assert_called_once_with(
                "/tmp/photo.png",
                is_temp=True,
                return_download_link=True,
            )
            payload = ctx.client.request.call_args[1]["json"]
            assert len(payload["attachments"]) == 1
            assert payload["attachments"][0]["url"] == "https://cdn.example.com/uploaded.png"
            assert payload["attachments"][0]["name"] == "photo.png"
            assert payload["attachments"][0]["type"] == "image"

    def test_add_message_files_rejects_a_file_object_with_a_clear_error(self):
        """A File passed through the deprecated, local-path-only `files` must fail clearly."""
        ctx = _make_mock_context()
        session = self._make_session(ctx)
        document = File(id="file-1", name="handbook.pdf", fileType="file")

        with pytest.raises(ResourceError, match="only accepts local paths"):
            session.add_message(role="user", content="q", files=[document])

    def test_add_message_merges_attachments_and_files(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = SAMPLE_MESSAGE_DICT
        session = self._make_session(ctx)

        with (
            patch("aixplain.v2.upload_utils.FileUploader") as MockUploader,
            patch("aixplain.v2.upload_utils.MimeTypeDetector") as MockDetector,
        ):
            instance = MockUploader.return_value
            instance.upload.return_value = "https://cdn.example.com/doc.pdf"
            MockDetector.detect_mime_type.return_value = "application/pdf"

            existing = [{"url": "https://example.com/a.txt", "name": "a.txt", "type": "text"}]
            session.add_message(
                role="user",
                content="Both",
                attachments=existing,
                files=["/tmp/doc.pdf"],
            )

            payload = ctx.client.request.call_args[1]["json"]
            assert len(payload["attachments"]) == 2
            assert payload["attachments"][0]["url"] == "https://example.com/a.txt"
            assert payload["attachments"][1]["url"] == "https://cdn.example.com/doc.pdf"
            assert payload["attachments"][1]["type"] == "document"

    def test_add_message_url_string_type_auto_detected(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = SAMPLE_MESSAGE_DICT
        session = self._make_session(ctx)

        with patch("aixplain.v2.upload_utils.FileUploader") as MockUploader:
            session.add_message(role="user", content="q", attachments=["https://cdn.example.com/a.wav"])
            MockUploader.assert_not_called()  # URLs are not uploaded

        payload = ctx.client.request.call_args[1]["json"]
        # type/mimeType/name auto-detected from the extension so the worker
        # treats it as audio, not a generic file.
        assert payload["attachments"] == [
            {"url": "https://cdn.example.com/a.wav", "name": "a.wav", "type": "audio", "mimeType": "audio/wav"}
        ]

    def test_add_message_url_dict_without_type_auto_detected(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = SAMPLE_MESSAGE_DICT
        session = self._make_session(ctx)

        session.add_message(role="user", content="q", attachments=[{"url": "https://cdn.example.com/pic.png"}])

        att = ctx.client.request.call_args[1]["json"]["attachments"][0]
        assert att["type"] == "image"
        assert att["mimeType"] == "image/png"

    def test_add_message_explicit_type_preserved(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = SAMPLE_MESSAGE_DICT
        session = self._make_session(ctx)

        # Caller-supplied type must win over inference (e.g. extensionless URL).
        session.add_message(
            role="user", content="q", attachments=[{"url": "https://cdn.example.com/clip", "type": "audio"}]
        )
        att = ctx.client.request.call_args[1]["json"]["attachments"][0]
        assert att["type"] == "audio"

    def test_add_message_path_string_uploads_with_mimetype(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = SAMPLE_MESSAGE_DICT
        session = self._make_session(ctx)

        with (
            patch("aixplain.v2.upload_utils.FileUploader") as MockUploader,
            patch("aixplain.v2.upload_utils.MimeTypeDetector") as MockDetector,
        ):
            MockUploader.return_value.upload.return_value = "https://cdn.example.com/clip.wav"
            MockDetector.detect_mime_type.return_value = "audio/wav"

            # A plain-string local path still uploads but is deprecated (BUG-948).
            with pytest.warns(FutureWarning, match="plain string"):
                session.add_message(role="user", content="transcribe", attachments=["/tmp/clip.wav"])

        att = ctx.client.request.call_args[1]["json"]["attachments"][0]
        assert att == {
            "url": "https://cdn.example.com/clip.wav",
            "name": "clip.wav",
            "type": "audio",
            "mimeType": "audio/wav",
        }

    def test_add_message_path_dict_uploads_with_type_override(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = SAMPLE_MESSAGE_DICT
        session = self._make_session(ctx)

        with (
            patch("aixplain.v2.upload_utils.FileUploader") as MockUploader,
            patch("aixplain.v2.upload_utils.MimeTypeDetector") as MockDetector,
        ):
            MockUploader.return_value.upload.return_value = "https://cdn.example.com/clip.bin"
            MockDetector.detect_mime_type.return_value = "application/octet-stream"

            session.add_message(
                role="user",
                content="q",
                attachments=[{"path": "/tmp/clip.wav", "type": "audio", "name": "voice.wav"}],
            )

        att = ctx.client.request.call_args[1]["json"]["attachments"][0]
        assert att["url"] == "https://cdn.example.com/clip.bin"
        assert att["type"] == "audio"  # caller override wins over detection
        assert att["name"] == "voice.wav"

    def test_add_message_audio_as_prompt_empty_content(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = SAMPLE_MESSAGE_DICT
        session = self._make_session(ctx)

        session.add_message(
            role="user",
            content="",
            attachments=[{"url": "https://cdn.example.com/a.wav", "type": "audio"}],
        )

        payload = ctx.client.request.call_args[1]["json"]
        assert payload["content"] == ""
        assert payload["attachments"][0]["url"] == "https://cdn.example.com/a.wav"

    def test_get_message(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = SAMPLE_MESSAGE_DICT
        session = self._make_session(ctx)

        msg = session.get_message("msg_001")

        args = ctx.client.request.call_args[0]
        assert args[0] == "get"
        assert "sess_001/messages/msg_001" in args[1]
        assert isinstance(msg, SessionMessage)
        assert msg.id == "msg_001"

    def test_delete_message(self):
        ctx = _make_mock_context()
        ctx.client.request_raw.return_value = Mock(status_code=200, ok=True)
        session = self._make_session(ctx)

        session.delete_message("msg_001")

        args = ctx.client.request_raw.call_args[0]
        assert args[0] == "delete"
        assert "sess_001/messages/msg_001" in args[1]

    def test_react_like(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = {**SAMPLE_MESSAGE_DICT, "reaction": "LIKE"}
        session = self._make_session(ctx)

        msg = session.react("msg_001", "LIKE")

        args, kwargs = ctx.client.request.call_args
        assert args[0] == "post"
        assert "sess_001/messages/msg_001/reaction" in args[1]
        assert kwargs["json"]["reaction"] == "LIKE"
        assert msg.reaction == "LIKE"

    def test_react_clear(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = {**SAMPLE_MESSAGE_DICT, "reaction": None}
        session = self._make_session(ctx)

        msg = session.react("msg_001", None)

        payload = ctx.client.request.call_args[1]["json"]
        assert payload["reaction"] is None
        assert msg.reaction is None


class TestSessionValidation:
    """Tests that session methods enforce valid state."""

    def _make_unsaved_session(self):
        ctx = _make_mock_context()
        BoundSession = _bound_session_class(ctx)
        return BoundSession(agent_id="a1")

    def test_messages_requires_saved_session(self):
        session = self._make_unsaved_session()
        with pytest.raises(ValidationError):
            session.messages()

    def test_add_message_requires_saved_session(self):
        session = self._make_unsaved_session()
        with pytest.raises(ValidationError):
            session.add_message(role="user", content="hi")

    def test_get_message_requires_saved_session(self):
        session = self._make_unsaved_session()
        with pytest.raises(ValidationError):
            session.get_message("msg_001")

    def test_delete_message_requires_saved_session(self):
        session = self._make_unsaved_session()
        with pytest.raises(ValidationError):
            session.delete_message("msg_001")

    def test_react_requires_saved_session(self):
        session = self._make_unsaved_session()
        with pytest.raises(ValidationError):
            session.react("msg_001", "LIKE")


# =========================================================================
# Error handling
# =========================================================================


class TestSessionErrorHandling:
    """Tests that backend errors are handled gracefully."""

    def _make_session(self, ctx=None):
        ctx = ctx or _make_mock_context()
        BoundSession = _bound_session_class(ctx)
        session = BoundSession.from_dict(SAMPLE_SESSION_DICT)
        session.context = ctx
        session._update_saved_state()
        return session

    # --- search() errors ---

    def test_search_api_error_propagates(self):
        ctx = _make_mock_context()
        ctx.client.request.side_effect = APIError("Unauthorized", status_code=401)
        BoundSession = _bound_session_class(ctx)

        with pytest.raises(APIError, match="Unauthorized"):
            BoundSession.search()

    def test_search_dict_without_results_yields_empty_page(self):
        # A dict response is treated as a (future) paginated envelope; one that
        # carries no results/items key yields an empty page rather than raising.
        ctx = _make_mock_context()
        ctx.client.request.return_value = {"error": "something went wrong"}
        BoundSession = _bound_session_class(ctx)

        page = BoundSession.search()
        assert page.results == []

    def test_search_malformed_item_raises_resource_error(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = ["not_a_dict"]
        BoundSession = _bound_session_class(ctx)

        with pytest.raises(ResourceError, match="Failed to parse session"):
            BoundSession.search()

    # --- messages() errors ---

    def test_messages_api_error_propagates(self):
        ctx = _make_mock_context()
        ctx.client.request.side_effect = APIError("Not Found", status_code=404)
        session = self._make_session(ctx)

        with pytest.raises(APIError, match="Not Found"):
            session.messages()

    def test_messages_non_list_response_raises_resource_error(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = {"error": "bad"}
        session = self._make_session(ctx)

        with pytest.raises(ResourceError, match="Expected a list of messages"):
            session.messages()

    # --- add_message() errors ---

    def test_add_message_api_error_propagates(self):
        ctx = _make_mock_context()
        ctx.client.request.side_effect = APIError("Bad Request", status_code=400)
        session = self._make_session(ctx)

        with pytest.raises(APIError, match="Bad Request"):
            session.add_message(role="user", content="hello")

    def test_add_message_malformed_response_raises_resource_error(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = "not_a_dict"
        session = self._make_session(ctx)

        with pytest.raises(ResourceError, match="Failed to parse session message"):
            session.add_message(role="user", content="hello")

    def test_add_message_file_upload_error_wraps_with_context(self):
        ctx = _make_mock_context()
        session = self._make_session(ctx)

        with patch("aixplain.v2.upload_utils.FileUploader") as MockUploader:
            instance = MockUploader.return_value
            instance.upload.side_effect = Exception("S3 timeout")

            with pytest.raises(ResourceError, match="Failed to upload file.*photo.png.*session.*sess_001"):
                session.add_message(role="user", content="file", files=["/tmp/photo.png"])

    # --- get_message() errors ---

    def test_get_message_not_found(self):
        ctx = _make_mock_context()
        ctx.client.request.side_effect = APIError("Message not found", status_code=404)
        session = self._make_session(ctx)

        with pytest.raises(APIError, match="Message not found"):
            session.get_message("nonexistent")

    # --- delete_message() errors ---

    def test_delete_message_not_found(self):
        ctx = _make_mock_context()
        ctx.client.request_raw.side_effect = APIError("Message not found", status_code=404)
        session = self._make_session(ctx)

        with pytest.raises(APIError, match="Message not found"):
            session.delete_message("nonexistent")

    # --- react() errors ---

    def test_react_to_user_message_error(self):
        ctx = _make_mock_context()
        ctx.client.request.side_effect = APIError("Only assistant messages can be liked/disliked", status_code=400)
        session = self._make_session(ctx)

        with pytest.raises(APIError, match="Only assistant messages"):
            session.react("msg_001", "LIKE")

    def test_react_malformed_response_raises_resource_error(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = "bad_response"
        session = self._make_session(ctx)

        with pytest.raises(ResourceError, match="Failed to parse session message"):
            session.react("msg_001", "LIKE")


# =========================================================================
# Agent — session convenience: create/list live on aix.Session now
# =========================================================================


class TestAgentSessionMethodsRemoved:
    """The three collapsed create/list/id paths are gone from Agent.

    Sessions are managed through ``aix.Session`` alone: create with
    ``aix.Session(agent=…)``, find with ``aix.Session.search(agent=…)``.
    """

    @pytest.mark.parametrize("method_name", ["create_session", "list_sessions", "generate_session_id"])
    def test_removed_agent_methods(self, method_name):
        ctx = _make_mock_context()
        BoundAgent = _bound_agent_class(ctx)
        agent = BoundAgent(id="agent_99", name="Test Agent")
        assert not hasattr(agent, method_name)

    def test_session_constructor_accepts_agent(self):
        ctx = _make_mock_context()
        BoundSession = _bound_session_class(ctx)
        BoundAgent = _bound_agent_class(ctx)
        agent = BoundAgent(id="agent_99", name="Test Agent")

        session = BoundSession(agent=agent, name="Chat 1")
        assert session.agent_id == "agent_99"
        assert session.name == "Chat 1"


# =========================================================================
# Core registration
# =========================================================================


class TestCoreSessionRegistration:
    """Tests that Session is properly registered in Aixplain."""

    def test_session_registered_on_init(self):
        from aixplain import Aixplain

        ax = Aixplain(api_key="test_key")
        assert ax.Session is not None
        assert issubclass(ax.Session, Session)
        assert ax.Session.context is ax

    def test_session_unique_per_instance(self):
        from aixplain import Aixplain

        ax1 = Aixplain(api_key="key1")
        ax2 = Aixplain(api_key="key2")
        assert ax1.Session is not ax2.Session
        assert ax1.Session.context is ax1
        assert ax2.Session.context is ax2

    def test_session_enums_on_aixplain_class(self):
        from aixplain import Aixplain

        assert Aixplain.SessionStatus is SessionStatus
        assert Aixplain.RunStatus is RunStatus
        assert Aixplain.MessageRole is MessageRole
        assert Aixplain.Reaction is Reaction
        assert Aixplain.AttachmentType is AttachmentType


# =========================================================================
# ExecutionConfig
# =========================================================================


class TestExecutionConfig:
    """Tests for the ExecutionConfig dataclass."""

    def test_defaults_are_none(self):
        cfg = ExecutionConfig()
        assert cfg.execution_params is None
        assert cfg.criteria is None
        assert cfg.evolve is None
        assert cfg.identifier is None
        assert cfg.run_response_generation is None

    def test_to_api_dict_empty(self):
        # An empty ExecutionConfig produces {} so callers can omit it.
        assert ExecutionConfig().to_api_dict() == {}

    def test_to_api_dict_full(self):
        # ``max_iterations`` is deprecated and folded into budget — see the
        # dedicated TestExecutionConfigBudget tests; kept out of this mapping test.
        cfg = ExecutionConfig(
            execution_params={"max_tokens": 1024, "max_time": 300},
            criteria="Be concise",
            evolve='{"toEvolve": true, "type": "adaptive"}',
            identifier="user-abc",
            run_response_generation=True,
        )
        assert cfg.to_api_dict() == {
            "executionParams": {
                "maxTokens": 1024,
                "maxTime": 300,
            },
            "criteria": "Be concise",
            "evolve": '{"toEvolve": true, "type": "adaptive"}',
            "identifier": "user-abc",
            "runResponseGeneration": True,
        }

    def test_to_api_dict_passes_camel_case_through(self):
        # If callers already pass camelCase, they're left alone.
        cfg = ExecutionConfig(execution_params={"outputFormat": "text", "maxTokens": 256})
        assert cfg.to_api_dict() == {"executionParams": {"outputFormat": "text", "maxTokens": 256}}

    def test_to_api_dict_omits_unset_fields(self):
        cfg = ExecutionConfig(criteria="x")
        out = cfg.to_api_dict()
        assert out == {"criteria": "x"}
        assert "executionParams" not in out
        assert "runResponseGeneration" not in out

    def test_run_response_generation_false_is_kept(self):
        # Explicit False must be sent (it's meaningfully different from unset).
        cfg = ExecutionConfig(run_response_generation=False)
        assert cfg.to_api_dict() == {"runResponseGeneration": False}

    def test_coerce_from_dict(self):
        cfg = ExecutionConfig.coerce(
            {
                "execution_params": {"max_tokens": 100},
                "criteria": "x",
            }
        )
        assert isinstance(cfg, ExecutionConfig)
        assert cfg.execution_params == {"max_tokens": 100}
        assert cfg.criteria == "x"

    def test_coerce_passthrough(self):
        original = ExecutionConfig(criteria="x")
        assert ExecutionConfig.coerce(original) is original

    def test_coerce_none(self):
        assert ExecutionConfig.coerce(None) is None

    def test_coerce_rejects_other_types(self):
        with pytest.raises(TypeError, match="execution_config must be"):
            ExecutionConfig.coerce("invalid")

    def test_normalize_execution_params_helper(self):
        assert _normalize_execution_params(None) is None
        assert _normalize_execution_params({}) == {}
        # All known snake_case keys in the map should normalize
        snake = {k: i for i, k in enumerate(EXECUTION_PARAMS_MAP)}
        snake.update(output_format="text", context_overflow_strategy="none", effort_policy={})
        snake.update(tool_result_max_chars_by_tool={}, tool_overrides={}, tool_result_trim={})
        normalized = _normalize_execution_params(snake)
        assert set(normalized) == set(EXECUTION_PARAMS_MAP.values())

    def test_max_iterations_not_in_execution_params_map(self):
        # max_iterations is deprecated and must never normalize to a standalone
        # executionParams.maxIterations — it folds into budget instead.
        assert "max_iterations" not in EXECUTION_PARAMS_MAP


class TestExecutionConfigBudget:
    """Budget on ExecutionConfig + deprecation of the max_iterations exec param.

    Mirrors the agent run path (see test_agent_budget.py) so sessions and direct
    runs behave identically: Budget is the single source of truth, the legacy
    ``execution_params['max_iterations']`` is deprecated and folded into
    ``executionParams.budget.maxIterations``, and loading a backend session never
    emits a spurious warning.
    """

    def test_budget_instance_serializes_into_execution_params(self):
        cfg = ExecutionConfig(budget=Budget(max_cost=0.5, max_iterations=10))
        assert cfg.to_api_dict() == {"executionParams": {"budget": {"maxCost": 0.5, "maxIterations": 10}}}

    def test_budget_accepts_dict(self):
        cfg = ExecutionConfig(budget={"max_duration_seconds": 120})
        assert isinstance(cfg.budget, Budget)
        assert cfg.to_api_dict() == {"executionParams": {"budget": {"maxDurationSeconds": 120}}}

    def test_deprecated_max_iterations_warns_and_folds_into_budget(self):
        cfg = ExecutionConfig(execution_params={"max_iterations": 7})
        with pytest.warns(DeprecationWarning, match="max_iterations"):
            out = cfg.to_api_dict()
        # Folded into budget; no standalone maxIterations is ever emitted.
        assert out == {"executionParams": {"budget": {"maxIterations": 7}}}
        assert "maxIterations" not in out["executionParams"]

    def test_deprecated_camelcase_max_iterations_also_folds(self):
        # A caller passing camelCase maxIterations directly is handled too.
        cfg = ExecutionConfig(execution_params={"maxIterations": 7})
        with pytest.warns(DeprecationWarning, match="max_iterations"):
            out = cfg.to_api_dict()
        assert out == {"executionParams": {"budget": {"maxIterations": 7}}}

    def test_budget_wins_over_deprecated_max_iterations(self):
        cfg = ExecutionConfig(
            execution_params={"max_iterations": 99},
            budget=Budget(max_iterations=5),
        )
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            out = cfg.to_api_dict()
        categories = {w.category for w in caught}
        assert DeprecationWarning in categories  # deprecated exec param
        assert UserWarning in categories  # budget-wins conflict
        assert out["executionParams"]["budget"]["maxIterations"] == 5

    def test_conflict_warning_points_at_call_site(self):
        # The budget-wins UserWarning must resolve to the caller's to_api_dict()
        # line, not into SDK internals (regression: the shared fold helper once
        # hardcoded the run-path stacklevel, mislocating the session warning).
        cfg = ExecutionConfig(
            execution_params={"max_iterations": 99},
            budget=Budget(max_iterations=5),
        )
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            cfg.to_api_dict()
        conflict = [w for w in caught if w.category is UserWarning and "precedence" in str(w.message)]
        assert conflict, "expected a budget-wins UserWarning"
        assert conflict[0].filename == __file__, f"conflict warning resolved to {conflict[0].filename}, not the caller"

    def test_budget_merges_with_other_execution_params(self):
        cfg = ExecutionConfig(
            execution_params={"max_tokens": 256},
            budget=Budget(max_cost=1.0),
        )
        assert cfg.to_api_dict() == {"executionParams": {"maxTokens": 256, "budget": {"maxCost": 1.0}}}

    def test_from_dict_legacy_max_iterations_folds_silently(self):
        # Backend payload with a legacy standalone maxIterations must NOT warn
        # on load, and must fold into budget.
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            cfg = ExecutionConfig.from_dict({"executionParams": {"maxIterations": 4}})
        # Round-trips to the budget shape with no standalone maxIterations.
        out = cfg.to_api_dict()
        assert out == {"executionParams": {"budget": {"maxIterations": 4}}}

    def test_from_dict_legacy_max_iterations_defers_to_existing_budget(self):
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            cfg = ExecutionConfig.from_dict({"executionParams": {"maxIterations": 4}, "budget": {"maxIterations": 9}})
        assert cfg.to_api_dict()["executionParams"]["budget"]["maxIterations"] == 9

    def test_from_dict_lifts_nested_budget_out_of_execution_params(self):
        """Decoding must mirror encoding: ``executionParams.budget`` -> ``budget``.

        ``to_api_dict`` nests the cap inside ``executionParams``, but nothing
        decoded it back out, so a backend-loaded session had ``budget=None`` with
        the real cap buried in ``execution_params``. Anything that then set
        ``budget`` (the run path seeds it from ``agent.budget``) silently
        overwrote the persisted cap on the next send (BUG-1091).
        """
        sent = ExecutionConfig(execution_params={"maxTokens": 64}, budget=Budget(max_cost=5.0)).to_api_dict()

        cfg = ExecutionConfig.from_dict(sent)

        assert cfg.budget == Budget(max_cost=5.0)
        assert cfg.execution_params == {"maxTokens": 64}
        assert cfg.to_api_dict() == sent  # round-trip is stable

    def test_from_dict_nested_budget_defers_to_an_explicit_top_level_one(self):
        cfg = ExecutionConfig.from_dict({"executionParams": {"budget": {"maxCost": 5.0}}, "budget": {"maxCost": 1.0}})

        assert cfg.budget == Budget(max_cost=1.0)
        assert cfg.to_api_dict() == {"executionParams": {"budget": {"maxCost": 1.0}}}

    def test_session_from_dict_lifts_nested_budget(self):
        session = Session.from_dict(
            {
                "id": "s1",
                "agentId": "a1",
                "executionConfig": {"executionParams": {"maxTokens": 64, "budget": {"maxCost": 5.0}}},
            }
        )

        assert session.execution_config.budget == Budget(max_cost=5.0)
        assert session.execution_config.execution_params == {"maxTokens": 64}

    def test_session_from_dict_legacy_execution_config_no_warning(self):
        # Loading a Session whose nested executionConfig carries a legacy
        # maxIterations must not warn and must fold into budget.
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            session = Session.from_dict(
                {
                    "id": "s1",
                    "agentId": "a1",
                    "executionConfig": {"executionParams": {"maxIterations": 3}},
                }
            )
        out = session.execution_config.to_api_dict()
        assert out == {"executionParams": {"budget": {"maxIterations": 3}}}


class TestSessionExecutionConfigPayload:
    """Tests that Session save payload carries executionConfig."""

    def test_payload_omits_execution_config_when_unset(self):
        session = Session(agent_id="a1", name="N")
        payload = session.build_save_payload()
        assert "executionConfig" not in payload

    def test_payload_includes_execution_config(self):
        cfg = ExecutionConfig(
            execution_params={"output_format": "text", "max_tokens": 512},
            criteria="be helpful",
            evolve='{"toEvolve": true}',
            identifier="abc",
            run_response_generation=True,
        )
        session = Session(agent_id="a1", name="N", execution_config=cfg)
        payload = session.build_save_payload()
        assert payload["executionConfig"] == {
            "executionParams": {"outputFormat": "text", "maxTokens": 512},
            "criteria": "be helpful",
            "evolve": '{"toEvolve": true}',
            "identifier": "abc",
            "runResponseGeneration": True,
        }

    def test_session_accepts_dict_execution_config(self):
        # Session(execution_config={...}) should coerce to ExecutionConfig
        # so callers don't need to import the dataclass.
        session = Session(
            agent_id="a1",
            execution_config={"criteria": "x", "execution_params": {"max_tokens": 8}},
        )
        assert isinstance(session.execution_config, ExecutionConfig)
        payload = session.build_save_payload()
        assert payload["executionConfig"] == {
            "executionParams": {"maxTokens": 8},
            "criteria": "x",
        }

    def test_save_sends_execution_config_to_api(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = {**SAMPLE_SESSION_DICT, "id": "new_sess"}
        BoundSession = _bound_session_class(ctx)
        # Legacy max_iterations exec param folds into budget on send (deprecated).
        cfg = ExecutionConfig(
            execution_params={"max_iterations": 10},
            run_response_generation=True,
        )
        session = BoundSession(agent_id="a1", name="N", execution_config=cfg)

        with pytest.warns(DeprecationWarning, match="max_iterations"):
            session.save()

        _, kwargs = ctx.client.request.call_args
        assert kwargs["json"]["executionConfig"] == {
            "executionParams": {"budget": {"maxIterations": 10}},
            "runResponseGeneration": True,
        }


class TestSessionExecutionConfigConstruction:
    """ExecutionConfig is attached to a Session at construction time.

    (The old ``agent.create_session(execution_params=…, criteria=…)`` shortcut
    plumbing was removed; callers build an ``ExecutionConfig`` and pass it to
    ``Session(execution_config=…)``, or pass per-run overrides to
    ``agent.run(query, session=…)``.)
    """

    def test_shortcut_style_execution_config(self):
        ctx = _make_mock_context()
        BoundSession = _bound_session_class(ctx)

        cfg = ExecutionConfig(
            execution_params={"output_format": "text", "max_tokens": 1024},
            criteria="Be helpful",
            evolve='{"toEvolve": true}',
            identifier="user-abc",
            run_response_generation=True,
        )
        session = BoundSession(agent_id="agent_99", name="With Config", execution_config=cfg)

        assert session.execution_config is cfg
        assert cfg.execution_params == {"output_format": "text", "max_tokens": 1024}
        assert cfg.criteria == "Be helpful"
        assert cfg.evolve == '{"toEvolve": true}'
        assert cfg.identifier == "user-abc"
        assert cfg.run_response_generation is True

    def test_dict_execution_config_is_coerced(self):
        ctx = _make_mock_context()
        BoundSession = _bound_session_class(ctx)

        session = BoundSession(agent_id="agent_99", execution_config={"criteria": "x"})
        assert isinstance(session.execution_config, ExecutionConfig)
        assert session.execution_config.criteria == "x"

    def test_no_execution_config_by_default(self):
        ctx = _make_mock_context()
        BoundSession = _bound_session_class(ctx)

        session = BoundSession(agent_id="agent_99", name="plain")
        assert session.execution_config is None

    def test_run_response_generation_false_is_kept(self):
        cfg = ExecutionConfig(run_response_generation=False)
        assert cfg.run_response_generation is False


# =========================================================================
# BUG-1461 — honest paging, ordered messages, context_overflow_strategy
# =========================================================================


class TestBug1461SessionCorrectness:
    """Regression tests for BUG-1461 items 1 and 2."""

    def test_execution_config_sends_context_overflow_strategy_camel_case(self):
        cfg = ExecutionConfig(execution_params={"context_overflow_strategy": "summarize"})
        exec_params = cfg.to_api_dict()["executionParams"]
        assert exec_params["contextOverflowStrategy"] == "summarize"
        assert "context_overflow_strategy" not in exec_params

    def test_full_bare_array_page_reports_unknown_counts(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = [{**SAMPLE_SESSION_DICT, "id": f"sess_{i}"} for i in range(5)]
        BoundSession = _bound_session_class(ctx)

        page = BoundSession.search(page_size=5)

        assert len(page.results) == 5
        assert page.page_total is None
        assert page.total is None

    def test_short_bare_array_page_is_the_last_page(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = [SAMPLE_SESSION_DICT, {**SAMPLE_SESSION_DICT, "id": "sess_002"}]
        BoundSession = _bound_session_class(ctx)

        page = BoundSession.search(page_number=2, page_size=5)

        assert page.page_total == 3
        assert page.total == 12

    def test_empty_page_past_the_first_reports_unknown_counts(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = []
        BoundSession = _bound_session_class(ctx)

        page = BoundSession.search(page_number=3, page_size=5)

        assert page.page_total is None
        assert page.total is None

    def test_dict_envelope_without_counts_does_not_invent_them(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = {"results": [{**SAMPLE_SESSION_DICT, "id": f"s{i}"} for i in range(5)]}
        BoundSession = _bound_session_class(ctx)

        page = BoundSession.search(page_size=5)

        assert page.page_total is None
        assert page.total is None

    def test_messages_are_sorted_by_sequence(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = [
            {**SAMPLE_MESSAGE_DICT, "id": "m3", "sequence": 3},
            {**SAMPLE_MESSAGE_DICT, "id": "m1", "sequence": 1},
            {**SAMPLE_MESSAGE_DICT, "id": "m2", "sequence": 2},
        ]
        BoundSession = _bound_session_class(ctx)
        session = BoundSession.from_dict(SAMPLE_SESSION_DICT)
        session.context = ctx
        session._update_saved_state()

        assert [m.id for m in session.messages()] == ["m1", "m2", "m3"]

    def test_messages_with_null_sequence_sort_last(self):
        ctx = _make_mock_context()
        ctx.client.request.return_value = [
            {**SAMPLE_MESSAGE_DICT, "id": "mx", "sequence": None},
            {**SAMPLE_MESSAGE_DICT, "id": "m2", "sequence": 2},
            {**SAMPLE_MESSAGE_DICT, "id": "m1", "sequence": 1},
        ]
        BoundSession = _bound_session_class(ctx)
        session = BoundSession.from_dict(SAMPLE_SESSION_DICT)
        session.context = ctx
        session._update_saved_state()

        assert [m.id for m in session.messages()] == ["m1", "m2", "mx"]

    def test_invalid_page_size_reports_unknown_counts(self):
        from aixplain.v2.session import _infer_page_counts

        assert _infer_page_counts(0, 0, 3) == (None, None)
        assert _infer_page_counts(0, None, 3) == (None, None)
