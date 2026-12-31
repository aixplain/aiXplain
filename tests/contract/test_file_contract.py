"""File asset writes through the SDK's HTTP client.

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

from unittest.mock import Mock

from aixplain import Privacy


def test_saved_file_updates_only_changed_metadata(aix, platform):
    platform.serve("backend/file-asset-detail").serve("backend/file-asset-update")
    file = aix.File.get("file-contract-1")
    original_id = file.id

    file.name = "results.pdf"
    file.description = "Results"
    file.tags.append("eval")
    file.privacy = Privacy.PUBLIC
    file.whitelist.append("42")
    assert file.save() is file
    file.save()

    (update,) = platform.sent("PUT")
    assert update.path == f"/sdk/file-asset/{original_id}"
    assert update.json() == {
        "name": "results.pdf",
        "description": "Results",
        "tags": ["eval"],
        "privacy": "Public",
        "whitelist": ["42"],
    }
    assert file.id == original_id
    assert file.tags == ["eval"]
    assert not platform.sent("POST")


def test_saved_file_replaces_content_without_recreating_asset(aix, platform, tmp_path, monkeypatch):
    platform.serve("backend/file-asset-detail").serve("backend/file-temp-upload").serve("backend/file-asset-replace")
    source = tmp_path / "updated.txt"
    source.write_bytes(b"new bytes")
    upload = Mock(return_value=Mock(ok=True))
    monkeypatch.setattr("aixplain.v2.file.requests.put", upload)
    file = aix.File.get("file-contract-1")
    original_identity = (file.id, file.name, file.path)

    file.source = source
    assert file.is_modified
    file.save()
    file.save()

    (temp,) = platform.sent("POST")
    assert temp.path == "/sdk/file/upload/temp-url"
    assert temp.json()["originalName"] == "updated.txt"
    (replace,) = platform.sent("PUT")
    assert replace.path == f"/sdk/file-asset/{file.id}/file/{file.id}"
    assert replace.json() == {"url": "s3://file-contract/temp/report"}
    upload.assert_called_once()
    assert (file.id, file.name, file.path) == original_identity
    assert file.size == 9
    assert file.description == "Style guide"
    assert not file.is_modified


def test_folder_additions_use_the_receiving_folder_as_parent(aix, platform, tmp_path, monkeypatch):
    platform.serve("backend/file-asset-add-folder").serve("backend/file-asset-upload-allowance")
    platform.serve("backend/file-temp-upload").serve("backend/file-asset-add-file")
    platform.serve("backend/file-asset-delete-node")
    monkeypatch.setattr("aixplain.v2.file.requests.put", Mock(return_value=Mock(ok=True)))
    source = tmp_path / "chart.txt"
    source.write_bytes(b"new bytes")
    folder = aix.File(id="root", name="results", file_type="folder")

    plots = folder.add_folder("plots")
    chart = plots.add_file(source)
    assert folder.children == [plots]
    assert plots.children == [chart]
    assert plots.parent_id == "root"
    assert chart.parent_id == "plots"
    assert plots.children[0].delete().deleted_id == "chart"

    (add_folder,) = platform.sent("POST", "/folder")
    assert add_folder.path == "/sdk/file-asset/root/folder"
    assert add_folder.json() == {"name": "plots", "description": ""}
    (add_file,) = platform.sent("POST", "/root/file")
    assert add_file.path == "/sdk/file-asset/root/file"
    assert add_file.json() == {
        "name": "chart.txt",
        "url": "s3://file-contract/temp/report",
        "description": "",
        "tags": [],
        "parentId": "plots",
    }
    (delete,) = platform.sent("DELETE")
    assert delete.path == "/sdk/file-asset/root/node/chart"


def test_nested_add_folder_and_delete_use_the_root_asset(aix, platform):
    platform.serve("backend/file-asset-add-folder").serve("backend/file-asset-delete-node")
    (reports,) = aix.File._build_tree("root", [{"id": "reports", "name": "reports", "fileType": "folder"}])

    plots = reports.add_folder("plots")
    assert plots.parent_id == "reports"
    assert plots.delete().deleted_id == "plots"

    (add_folder,) = platform.sent("POST")
    assert add_folder.path == "/sdk/file-asset/root/folder"
    assert add_folder.json() == {"name": "plots", "description": "", "parentId": "reports"}
    (delete,) = platform.sent("DELETE")
    assert delete.path == "/sdk/file-asset/root/node/plots"
