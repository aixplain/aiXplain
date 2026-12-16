"""Functional tests for File assets and the upload utilities.

Covers the two halves of the File surface that had no functional twin: the
``upload_file`` helper, and the ``aix.File`` resource's own save/get/delete
round-trip. ``File`` is also what the deprecated ``aix.Resource`` alias points
at. The offline checks (``validate_file_for_upload`` and constructor
validation) are unit-tested in ``tests/unit/v2/``.

Copyright 2022 The aiXplain SDK authors

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

     http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
"""

from uuid import uuid4

import pytest
import requests

from aixplain.v2.exceptions import APIError
from aixplain.v2.client import upload_timeout
from aixplain.v2.upload_utils import upload_file

MB = 1024 * 1024


def _write(path, size_bytes):
    with open(path, "wb") as handle:
        handle.write(b"a" * size_bytes)
    return str(path)


class TestUploadFileHelper:
    def test_upload_small_file_returns_s3_reference(self, client, tmp_path):
        path = _write(tmp_path / "small.txt", 1024)

        reference = upload_file(path, api_key=client.api_key, backend_url=client.backend_url)

        assert reference.startswith("s3://"), reference

    def test_upload_multi_megabyte_file_returns_s3_reference(self, client, tmp_path):
        path = _write(tmp_path / "large.txt", 6 * MB)

        reference = upload_file(path, api_key=client.api_key, backend_url=client.backend_url)

        assert reference.startswith("s3://"), reference


class TestFileResource:
    def test_save_get_download_delete_round_trip(self, client, tmp_path, resource_tracker):
        source = _write(tmp_path / "asset.txt", 4096)
        file = client.File(source=source)
        file.save()
        resource_tracker.append(file)
        assert file.id

        fetched = client.File.get(file.id)
        assert fetched.id == file.id
        assert fetched.name == file.name

        destination = tmp_path / "downloaded.txt"
        fetched.download(str(destination))
        assert destination.read_bytes() == b"a" * 4096

        deleted_id = file.id
        file.delete()
        resource_tracker.mark_cleaned(file)
        with pytest.raises(APIError):
            client.File.get(deleted_id)

    def test_save_updates_metadata_and_replaces_content_under_the_same_id(self, client, tmp_path, resource_tracker):
        source = tmp_path / f"file-update-{uuid4().hex}.txt"
        source.write_text("original content", encoding="utf-8")
        replacement = tmp_path / "replacement.txt"
        replacement.write_text("replacement content", encoding="utf-8")
        file = client.File(source).save()
        resource_tracker.append(file)
        original_id, original_name, original_path = file.id, file.name, file.path
        initial_download = tmp_path / "original-download.txt"
        file.download(initial_download)
        assert initial_download.read_bytes() == source.read_bytes()

        file.description = "Updated description"
        file.tags = ["eval"]
        file.save()
        assert file.id == original_id

        file.source = replacement
        file.save()
        assert (file.id, file.name, file.path) == (original_id, original_name, original_path)

        fetched = client.File.get(original_id)
        assert fetched.description == "Updated description"
        assert fetched.tags == ["eval"]
        assert fetched.name == original_name
        assert fetched.path == original_path
        destination = tmp_path / "downloaded.txt"
        fetched.download(destination)
        assert destination.read_text(encoding="utf-8") == "replacement content"

    def test_add_and_delete_children_in_a_nested_folder(self, client, tmp_path, resource_tracker):
        directory = tmp_path / f"file-tree-{uuid4().hex}"
        directory.mkdir()
        root = client.File(directory).save()
        resource_tracker.append(root)
        source = tmp_path / "chart.txt"
        source.write_text("chart data", encoding="utf-8")

        plots = root.add_folder("plots")
        plots.add_folder("archive")
        chart = plots.add_file(source)

        (fetched_plots,) = client.File.get(root.id).children
        assert fetched_plots.id == plots.id
        assert {child.name for child in fetched_plots.children} == {"archive", "chart.txt"}
        next(child for child in fetched_plots.children if child.id == chart.id).delete()

        (fetched_plots,) = client.File.get(root.id).children
        assert [child.name for child in fetched_plots.children] == ["archive"]

    def test_upload_put_uses_the_client_timeout(self, client, tmp_path, resource_tracker, monkeypatch):
        """The presigned PUT is sent with the client's read timeout and the upload connect/send slot.

        The first slot also bounds each block of the body while it is sent, so the
        upload raises it to at least ``AIXPLAIN_HTTP_UPLOAD_TIMEOUT`` (default 120s)
        instead of the client's 10s connect timeout (ENG-3907).
        """
        source = _write(tmp_path / "timeout.txt", 1024)
        real_put = requests.put
        put_timeouts = []

        def spy_put(*args, **kwargs):
            put_timeouts.append(kwargs.get("timeout"))
            return real_put(*args, **kwargs)

        monkeypatch.setattr("aixplain.v2.file.requests.put", spy_put)
        original = client.client.timeout
        client.client.timeout = (10, 60)
        try:
            file = client.File(source=source)
            file.save()
            resource_tracker.append(file)
        finally:
            client.client.timeout = original

        assert file.id
        assert put_timeouts == [upload_timeout((10, 60))]
        assert put_timeouts[0][1] == 60  # the read timeout is still the client's
