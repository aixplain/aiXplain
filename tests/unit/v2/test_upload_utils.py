"""Unit tests for v2 upload_utils.S3Uploader.construct_s3_url (ENG-3148).

Regression coverage for the bucket-extraction bug: path-style presigned URLs
(returned by some backends, e.g. dev) were not recognised and silently fell
back to a hardcoded ``aixplain-uploads`` bucket, producing wrong-bucket links
that broke downstream file fetches (e.g. Docling parsing during index upsert).
"""

import os
from unittest.mock import Mock, patch

import pytest

from aixplain.v2.upload_utils import S3Uploader, upload_file

KEY = "1/sdk/1700000000-doc.pdf"


def test_path_style_url_extracts_real_bucket():
    """Path-style URL (the dev shape) must yield the real bucket, not the fallback."""
    url = (
        "https://s3.amazonaws.com/aixplain-platform-backend-temp-dev/"
        "1/sdk/1700000000-doc.pdf?AWSAccessKeyId=ABC&Expires=1&Signature=z"
    )
    assert S3Uploader.construct_s3_url(url, KEY) == f"s3://aixplain-platform-backend-temp-dev/{KEY}"


def test_path_style_regional_url():
    url = "https://s3.us-east-1.amazonaws.com/my-bucket/key?X=y"
    assert S3Uploader.construct_s3_url(url, KEY) == f"s3://my-bucket/{KEY}"


def test_virtual_hosted_url_preserved():
    url = "https://aixplain-uploads.s3.amazonaws.com/1/sdk/doc.pdf?sig=1"
    assert S3Uploader.construct_s3_url(url, KEY) == f"s3://aixplain-uploads/{KEY}"


def test_virtual_hosted_regional_url():
    """Regional virtual-hosted URLs were also unhandled by the old regex."""
    url = "https://my-bucket.s3.eu-west-1.amazonaws.com/key?sig=1"
    assert S3Uploader.construct_s3_url(url, KEY) == f"s3://my-bucket/{KEY}"


def test_virtual_hosted_dotted_bucket_name():
    """Bucket names may contain dots; the bucket is everything before ``.s3``."""
    url = "https://my.dotted.bucket.s3.amazonaws.com/key?sig=1"
    assert S3Uploader.construct_s3_url(url, KEY) == f"s3://my.dotted.bucket/{KEY}"


def test_unrecognized_url_falls_back():
    url = "https://example.com/whatever"
    assert S3Uploader.construct_s3_url(url, KEY) == f"s3://aixplain-uploads/{KEY}"


def test_bucket_label_starting_with_s3_is_kept():
    """A bucket label such as ``s3data`` must not end the bucket name early."""
    url = "https://logs.s3data.s3.amazonaws.com/k?X-Amz-Signature=abc"
    assert S3Uploader.construct_s3_url(url, KEY) == f"s3://logs.s3data/{KEY}"


# --- BUG-2555: the upload request names the file, never the local path -------


def _sent_original_name(file_path, is_temp):
    presigned = Mock(
        status_code=200,
        **{
            "json.return_value": {
                "key": "data/sample.csv",
                "uploadUrl": "https://test-bucket.s3.amazonaws.com/upload?signature=xyz",
                "downloadUrl": "https://d/x",
            },
            "raise_for_status.return_value": None,
        },
    )
    with patch(
        "aixplain.v2.upload_utils.RequestManager.request_with_retry",
        side_effect=[presigned, Mock(status_code=200)],
    ) as wire:
        upload_file(file_path, is_temp=is_temp, api_key="test-key", backend_url="https://platform-api.aixplain.com")
    method, url = wire.call_args_list[0][0][:2]
    assert method == "post"
    return url, wire.call_args_list[0][1]["data"]["originalName"]


@pytest.mark.parametrize("is_temp", [False, True])
def test_upload_sends_only_the_base_name_for_an_absolute_path(tmp_path, is_temp):
    path = tmp_path / "private-dir" / "sample.csv"
    path.parent.mkdir()
    path.write_text("a,b\n1,2\n")
    url, original_name = _sent_original_name(str(path), is_temp)
    assert url.endswith("sdk/file/upload/temp-url" if is_temp else "sdk/file/upload-url")
    assert original_name == "sample.csv"
    assert "private-dir" not in original_name


@pytest.mark.parametrize("is_temp", [False, True])
def test_upload_sends_only_the_base_name_for_a_relative_path(tmp_path, monkeypatch, is_temp):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / "sample.csv").write_text("a,b\n1,2\n")
    _, original_name = _sent_original_name(os.path.join("nested", "sample.csv"), is_temp)
    assert original_name == "sample.csv"
