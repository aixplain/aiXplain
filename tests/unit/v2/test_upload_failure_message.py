"""A failed presigned S3 PUT must report the HTTP status and the S3 error (BUG-2556).

The upload used to raise inside its own ``try`` and be wrapped a second time,
so the caller saw ``File Uploading Error: File Uploading Error: Failure on
Uploading to S3.`` with neither the status nor S3's ``<Code>``. The mocks stop
at the HTTP boundary (the session's ``request``), so every message below is
built by the code under test.
"""

from unittest.mock import Mock, patch

import pytest
import requests

from aixplain.v2.exceptions import FileUploadError
from aixplain.v2.upload_utils import RequestManager, S3Uploader

PRESIGNED_URL = "https://bucket.s3.amazonaws.com/temp/data.csv?X-Amz-Signature=x"
PREFIX = "File Uploading Error"


def _response(status, body=b""):
    resp = requests.Response()
    resp.status_code = status
    resp._content = body
    resp.url = PRESIGNED_URL
    return resp


def _s3_error(code, message):
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f"<Error><Code>{code}</Code><Message>{message}</Message>"
        "<RequestId>ABC123</RequestId></Error>"
    ).encode()


def _upload(tmp_path, response=None, side_effect=None):
    path = tmp_path / "data.csv"
    path.write_text("a,b\n1,2\n")
    session = Mock()
    session.request = Mock(return_value=response, side_effect=side_effect)
    with patch.object(RequestManager, "create_session", return_value=session):
        with pytest.raises(FileUploadError) as exc_info:
            S3Uploader.upload_file(str(path), PRESIGNED_URL, "text/csv")
    assert session.request.call_count == 1
    return exc_info.value


def test_503_slowdown_reports_status_and_s3_code(tmp_path):
    err = _upload(tmp_path, _response(503, _s3_error("SlowDown", "Please reduce your request rate.")))
    text = str(err)
    assert "503" in text
    assert "SlowDown" in text
    assert "Please reduce your request rate." in text
    assert text.count(PREFIX) == 1


def test_403_access_denied_reports_status_and_s3_code(tmp_path):
    err = _upload(tmp_path, _response(403, _s3_error("AccessDenied", "Request has expired")))
    text = str(err)
    assert "403" in text
    assert "AccessDenied" in text
    assert "Request has expired" in text
    assert text.count(PREFIX) == 1


@pytest.mark.parametrize("body", [b"", b"<html>Service Unavailable</html>", b"\xff\xfe not text", b"<Code>"])
def test_non_xml_or_empty_body_still_reports_status(tmp_path, body):
    err = _upload(tmp_path, _response(502, body))
    text = str(err)
    assert "502" in text
    assert text.count(PREFIX) == 1


def test_long_s3_message_is_truncated(tmp_path):
    long_message = "x" * 5000
    err = _upload(tmp_path, _response(500, _s3_error("InternalError", long_message)))
    text = str(err)
    assert "500" in text
    assert "InternalError" in text
    assert long_message not in text
    assert len(text) < 600


def test_non_200_error_is_not_rewrapped(tmp_path):
    err = _upload(tmp_path, _response(503, _s3_error("SlowDown", "Slow down")))
    # Raised directly, not a FileUploadError wrapping another FileUploadError.
    assert not isinstance(err.__cause__, FileUploadError)
    assert not isinstance(err.__context__, FileUploadError)


def test_transport_error_is_wrapped_once_and_chained(tmp_path):
    boom = requests.ConnectionError("connection reset by peer")
    err = _upload(tmp_path, side_effect=boom)
    text = str(err)
    assert text.count(PREFIX) == 1
    assert "connection reset by peer" in text
    assert err.__cause__ is boom


def test_200_does_not_raise(tmp_path):
    path = tmp_path / "data.csv"
    path.write_text("a\n")
    session = Mock()
    session.request = Mock(return_value=_response(200))
    with patch.object(RequestManager, "create_session", return_value=session):
        S3Uploader.upload_file(str(path), PRESIGNED_URL, "text/csv")
    assert session.request.call_count == 1
