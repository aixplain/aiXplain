"""Unified File asset resource for files and directories.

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

from __future__ import annotations

import logging
import mimetypes
import os
import tempfile
import warnings
import zipfile
from contextlib import contextmanager
from dataclasses import MISSING, dataclass, field, fields
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple, Union
from typing_extensions import NotRequired
from urllib.parse import ParseResult, quote, unquote, urlparse

import requests
from dataclasses_json import config, dataclass_json

from aixplain.utils.folder_walk import walk_upload_tree
from aixplain.utils.url_safety import safe_get, validate_upload_url

from .enums import FileType, FileTypeValue, Privacy, PrivacyValue, SortBy
from .exceptions import APIError, FileUploadError, ResourceError, ValidationError
from .plain_data import coerce_enum
from .resource import (
    BaseDeleteParams,
    BaseResource,
    BaseSearchParams,
    DeleteResourceMixin,
    DeleteResult,
    Page,
    SearchResourceMixin,
    _filter_value,
    _filter_values,
    _is_excluded_from_serialization,
    _sort_direction,
)

logger = logging.getLogger(__name__)

#: Fields ``File(**metadata)`` never sets from keyword metadata: ``source`` is
#: its own parameter, and the rest steer where and how requests go.
_UNSETTABLE_FIELDS = frozenset({"source", "context", "RESOURCE_PATH"})


class FileSearchParams(BaseSearchParams):
    """Search parameters for File assets.

    Attributes:
        file_type: Filter by structural type (``file`` or ``folder``).
        parent_type: Filter by the parent asset's type.
        parent_id: Filter by parent folder id.
        ownership, sort_by, sort_order: Inherited from :class:`BaseSearchParams`
            like every other resource. ``sort_by`` accepts ``SortBy.NAME`` /
            ``SortBy.CREATED_AT`` / ``SortBy.UPDATED_AT`` or a raw backend field
            name; defaults to newest-created first.
    """

    file_type: NotRequired[Union[FileType, str]]
    parent_type: NotRequired[str]
    parent_id: NotRequired[str]


@dataclass_json
@dataclass(repr=False, init=False)
class File(
    BaseResource,
    SearchResourceMixin[FileSearchParams, "File"],
    DeleteResourceMixin[BaseDeleteParams, "File"],
):
    """A persisted aiXplain file or folder.

    Args:
        source: A local file, local directory, or HTTP(S) URL.
        name: Optional name overriding the name inferred from ``source``.
        kwargs: Backend metadata used when hydrating an existing File.
    """

    RESOURCE_PATH = "sdk/file-asset"

    #: Largest body :meth:`save` will download from an http(s) ``source``, in
    #: bytes. Enforced while streaming, so no more than this reaches disk
    #: (BUG-1452). Override on the class (or an instance) to raise it.
    MAX_URL_SOURCE_BYTES = 1024**3
    #: Largest folder archive :meth:`download` will accept: both the compressed
    #: download and the total uncompressed size of its entries (BUG-1452).
    MAX_ARCHIVE_BYTES = 10 * 1024**3
    #: Most entries a downloaded folder archive may contain (BUG-1452).
    MAX_ARCHIVE_ENTRIES = 100_000

    source: Optional[str] = field(default=None, metadata=config(exclude=lambda _: True))
    file_type: Union[FileType, FileTypeValue] = field(default=FileType.FILE, metadata=config(field_name="fileType"))
    # Internal only, not a constructor parameter: whether this File has been
    # saved yet. The upload flow (``sdk/file/upload/temp-url`` claimed by
    # ``POST sdk/file-asset``) has no permanent-vs-temporary switch to honor a
    # caller's request either way, so there is nothing for a public ``is_temp``
    # parameter to actually control; ``save()`` is what flips this to ``False``.
    is_temp: bool = field(default=True, metadata=config(field_name="isTemp"))
    children: List["File"] = field(default_factory=list)
    extension: Optional[str] = field(default=None, metadata=config(field_name="ext"))
    size: Optional[int] = None
    parent_id: Optional[str] = field(default=None, metadata=config(field_name="parentId"))
    tags: List[str] = field(default_factory=list)
    privacy: Union[Privacy, PrivacyValue] = Privacy.PRIVATE
    whitelist: List[Any] = field(default_factory=list)
    status: Optional[str] = None
    created_at: Optional[str] = field(default=None, metadata=config(field_name="createdAt"))
    updated_at: Optional[str] = field(default=None, metadata=config(field_name="updatedAt"))
    # SDK-internal: the top-level asset id this node lives under (``get()``'s
    # ``/children/recursive`` and a saved directory's tree set this on every
    # child). ``None`` for a standalone root file/folder, where the node's own
    # id already is the root. Never sent to or read from the wire.
    _root_id: Optional[str] = field(default=None, repr=False, metadata=config(exclude=lambda _: True))

    _saved_source: Optional[str] = field(default=None, repr=False, metadata=config(exclude=lambda _: True))

    def __init__(
        self,
        source: Optional[Union[str, os.PathLike[str]]] = None,
        name: Optional[str] = None,
        **kwargs: Any,
    ) -> None:
        """Initialize a File without performing network writes."""
        if "is_temp" in kwargs:
            raise TypeError(
                "File() no longer accepts 'is_temp': the upload flow has no way to honor a "
                "caller's temp-vs-permanent choice either way, so it was never a real switch. "
                "A new File starts as unsaved and save() is what persists it."
            )
        if name is not None and not name.strip():
            raise ValidationError("File name cannot be empty")
        BaseResource.__init__(
            self,
            id=kwargs.pop("id", None),
            name=name,
            description=kwargs.pop("description", None),
            path=kwargs.pop("path", None),
        )
        ignored = {"context", "RESOURCE_PATH", "_saved_state", "id", "name", "description", "path"}
        for item in fields(type(self)):
            if item.name in ignored:
                continue
            if item.default_factory is not MISSING:
                setattr(self, item.name, item.default_factory())
            elif item.default is not MISSING:
                setattr(self, item.name, item.default)

        self.source = os.fspath(source) if source is not None else None
        aliases = {
            "fileType": "file_type",
            "ext": "extension",
            "parentId": "parent_id",
            "createdAt": "created_at",
            "updatedAt": "updated_at",
        }
        public_fields = {item.name for item in fields(type(self))} - _UNSETTABLE_FIELDS
        for key, value in kwargs.items():
            attr = aliases.get(key, key)
            # Backend metadata may add informational keys, but never the upload
            # source, the endpoint, the client context, private state, or
            # anything else the class defines (constants, methods, properties).
            if attr.startswith("_") or (attr not in public_fields and hasattr(type(self), attr)):
                continue
            setattr(self, attr, value)
        self.file_type = self._coerce_file_type(getattr(self, "file_type", FileType.FILE))
        self.privacy = self._coerce_privacy(getattr(self, "privacy", Privacy.PRIVATE))
        self.children = [
            self._from_data(child) if isinstance(child, dict) else child for child in (self.children or [])
        ]
        if self.source is not None:
            self._validate_and_infer_source(name)
        elif not self.name and not self.id:
            hint = (
                " ('path' identifies an already-saved asset; pass the local path or URL as 'source' instead)"
                if self.path
                else ""
            )
            raise ValidationError(f"File requires a source, name, or backend ID{hint}")

    @staticmethod
    def _coerce_file_type(value: Any) -> FileType:
        """Normalize a backend structural file type."""
        if isinstance(value, FileType):
            return value
        return coerce_enum(str(value or "file").lower(), FileType, label="file_type")

    @staticmethod
    def _coerce_privacy(value: Any) -> Privacy:
        """Normalize a backend privacy value."""
        return coerce_enum(value or Privacy.PRIVATE.value, Privacy, label="privacy")

    def _validate_and_infer_source(self, explicit_name: Optional[str]) -> None:
        parsed = _parse_url_source(self.source or "")
        if parsed is not None:
            inferred = unquote(Path(parsed.path.rstrip("/")).name)
            if not explicit_name and not inferred:
                raise ValidationError("Could not infer a File name from the URL")
            self.name = explicit_name or inferred
            self.file_type = FileType.FILE
            return
        local_path = Path(self.source or "").expanduser()
        if not local_path.exists():
            raise ValidationError(f"File source does not exist: {self.source}")
        self.source = str(local_path)
        self.name = explicit_name or local_path.name
        if not self.name:
            raise ValidationError("File name cannot be empty")
        self.file_type = FileType.FOLDER if local_path.is_dir() else FileType.FILE
        if local_path.is_file():
            self.extension = local_path.suffix or None
            self.size = local_path.stat().st_size

    @property
    def is_dir(self) -> bool:
        """Whether this File represents a directory."""
        return self.file_type == FileType.FOLDER

    @classmethod
    def _from_data(cls, data: Dict[str, Any]) -> "File":
        """Hydrate a File from a backend response."""
        data = dict(data)
        asset_info = data.pop("assetInfo", None) or {}
        if not data.get("path"):
            data["path"] = asset_info.get("instanceId") or asset_info.get("assetPath")
        data.setdefault("fileType", "file")
        # ``source`` is a local path or URL the caller chose; a backend record never sets it.
        data.pop("source", None)
        obj = cls(**data)
        obj.context = cls.context
        obj.is_temp = False
        for child in obj.children:
            child._root_id = obj.id
            child.parent_id = obj.id
            child._update_saved_state()
        obj._update_saved_state()
        return obj

    def _apply_data(self, data: Dict[str, Any]) -> None:
        fresh = type(self)._from_data(data)
        for item in fields(type(self)):
            if not _is_excluded_from_serialization(item):
                setattr(self, item.name, getattr(fresh, item.name))
        self.context = type(self).context

    def _check_upload_allowance(self, local_path: str) -> None:
        """Ask the backend whether this upload fits the team's quota before sending its bytes."""
        self._check_upload_allowance_size(os.path.getsize(local_path), Path(local_path).name)

    def _check_upload_allowance_size(self, size: int, name: str) -> None:
        """Ask the backend whether *size* bytes fit the team's quota."""
        allowance = self.context.client.get(f"{self.RESOURCE_PATH}/upload-allowance", params={"size": size})
        if not allowance.get("allowed", True):
            raise FileUploadError(
                f"Upload of {name} ({size} bytes) is not allowed: "
                f"{allowance.get('reason', 'quota exceeded')}. "
                f"Remaining size: {allowance.get('remainingSize')}, remaining files: {allowance.get('remainingFiles')}."
            )

    def _upload_local_file(self, local_path: str, *, replacing: bool = False) -> str:
        # The allowance endpoint assumes the upload adds a file. Replacement
        # keeps the existing entry and is subject to the backend's per-file cap.
        if not replacing:
            self._check_upload_allowance(local_path)
        content_type = mimetypes.guess_type(local_path)[0] or "application/octet-stream"
        # File asset writes use the temporary object to create a file or
        # replace its contents. The legacy upload-url endpoint instead creates
        # a separate file record and does not return a download URL.
        response = self.context.client.post(
            "sdk/file/upload/temp-url",
            json={"contentType": content_type, "originalName": Path(local_path).name},
        )
        upload_url = response.get("uploadUrl")
        reference = response.get("downloadUrl") or response.get("url") or response.get("key")
        if not upload_url or not reference:
            raise FileUploadError("Temporary upload response did not include uploadUrl and a file reference")
        # ``uploadUrl`` is chosen by the response, so the host is checked before
        # the file bytes leave the machine (BUG-939).
        validate_upload_url(upload_url)
        from .client import upload_timeout
        from .upload_utils import upload_body

        with open(local_path, "rb") as handle:
            # A presigned S3 PUT never legitimately redirects, and following one
            # would re-send the file bytes to a host that never passed
            # ``validate_upload_url`` (BUG-939).
            upload_response = requests.put(
                upload_url,
                # An empty file goes as ``b""`` so it is sent with
                # ``Content-Length: 0`` rather than chunked (see ``upload_body``).
                data=upload_body(handle),
                headers={"Content-Type": content_type},
                # The client's 10-second connect timeout also bounds each block
                # of the body while it is sent; ``upload_timeout`` raises it so a
                # slow link does not fail a large file (see DEFAULT_UPLOAD_TIMEOUT).
                timeout=upload_timeout(self.context.client.timeout),
                allow_redirects=False,
            )
        if not upload_response.ok:
            raise FileUploadError(f"Upload failed with HTTP {upload_response.status_code}")
        return reference

    def _save_file(self, local_path: str) -> None:
        reference = self._upload_local_file(local_path)
        data = self.context.client.post(
            self.RESOURCE_PATH,
            json={
                "name": self.name,
                "fileType": "file",
                "url": reference,
                "description": self.description or "",
                "tags": self.tags,
                "privacy": self.privacy.value,
                "whitelist": self.whitelist,
            },
        )
        self._apply_data(data)

    def _create_child_folder(self, root_id: str, folder: Union[str, Path], parent_id: Optional[str]) -> Dict[str, Any]:
        name = folder.name if isinstance(folder, Path) else folder
        body: Dict[str, Any] = {"name": name, "description": ""}
        if parent_id:
            body["parentId"] = parent_id
        data = self.context.client.post(f"{self.RESOURCE_PATH}/{quote(root_id, safe='')}/folder", json=body)
        if not data.get("id"):
            raise ResourceError(f"Backend did not return an ID for folder {name}")
        return data

    def _rollback_directory_upload(self, root: Path, root_id: str) -> str:
        """Best-effort delete of a partially-uploaded folder, for the failure message.

        Uses ``request_raw``, not ``request``: the delete endpoint returns an
        empty body, and ``request`` always calls ``.json()`` on the response —
        which would make a *successful* rollback land in the ``except`` below
        and misreport itself as failed.
        """
        try:
            self.context.client.request_raw("delete", f"{self.RESOURCE_PATH}/{quote(root_id, safe='')}")
        except Exception:
            logger.warning("Failed to roll back partially uploaded folder %s (id=%s)", root, root_id, exc_info=True)
            return "The partially uploaded folder could not be automatically removed; delete it manually."
        return "The partially uploaded folder was removed."

    def _save_directory(self, root: Path, include: Optional[List[str]] = None) -> None:
        root_data = self.context.client.post(
            self.RESOURCE_PATH,
            json={
                "name": self.name,
                "fileType": "folder",
                "description": self.description or "",
                "tags": self.tags,
                "privacy": self.privacy.value,
                "whitelist": self.whitelist,
            },
        )
        root_id = root_data.get("id")
        if not root_id:
            raise ResourceError("Backend did not return an ID for the root folder")
        # Track each directory's local Path -> its own backend id (still being
        # built), so newly created children attach to the right parent without
        # depending on the backend echoing ``parentId`` back on create. Raw
        # records are kept (not hydrated into File objects) until every upload
        # in the walk has actually succeeded — see the comment on
        # ``raw_records`` below for why.
        parents: Dict[Path, Optional[str]] = {root: None}
        raw_records: Dict[Path, Dict[str, Any]] = {}
        # Path -> child Paths, keyed the same way ``parents`` is (``None`` slot
        # unused; top-level children live under ``root`` itself).
        raw_children: Dict[Path, List[Path]] = {root: []}
        try:
            # Hidden files/folders, cache folders and symlinks leaving ``root``
            # are never published unless re-admitted via ``include`` (BUG-1452).
            for current, directory_names, file_names in walk_upload_tree(str(root), include=include):
                current_path = Path(current)
                parent_id = parents[current_path]
                for directory_name in directory_names:
                    directory = current_path / directory_name
                    folder_data = self._create_child_folder(root_id, directory, parent_id)
                    parents[directory] = folder_data["id"]
                    raw_records[directory] = folder_data
                    raw_children[current_path].append(directory)
                    raw_children[directory] = []
                for file_name in file_names:
                    local_file = current_path / file_name
                    file_data = self._create_child_file(root_id, str(local_file), file_name, parent_id)
                    raw_records[local_file] = file_data
                    raw_children[current_path].append(local_file)
        except Exception as exc:
            rollback_note = self._rollback_directory_upload(root, root_id)
            raise ResourceError(
                f"Directory upload for {root} stopped after a partial upload: {exc}. {rollback_note}"
            ) from exc

        # Hydrate the tree only now that every upload has succeeded. Doing this
        # inside the ``try`` above would make a purely local parsing error (an
        # ``fileType``/``privacy`` value the SDK doesn't recognize yet) look
        # exactly like an upload failure and roll back an otherwise fully
        # uploaded folder.
        def _hydrate(path: Path) -> "File":
            node = self._from_data(raw_records[path])
            node._root_id = root_id
            node.parent_id = parents[path.parent] or root_id
            node.children = [_hydrate(child) for child in raw_children.get(path, [])]
            node._update_saved_state()
            return node

        self._apply_data(root_data)
        self.children = [_hydrate(path) for path in raw_children[root]]

    def _create_child_file(self, root_id: str, local_path: str, name: str, parent_id: Optional[str]) -> Dict[str, Any]:
        body = {"name": name, "url": self._upload_local_file(local_path), "description": "", "tags": []}
        if parent_id:
            body["parentId"] = parent_id
        return self.context.client.post(f"{self.RESOURCE_PATH}/{quote(root_id, safe='')}/file", json=body)

    def _child_parent(self) -> Tuple[str, Optional[str]]:
        self._ensure_valid_state()
        if not self.is_dir:
            raise ValidationError("Only folders can contain files or subfolders")
        return (self._root_id, self.id) if self._root_id else (self.id, None)

    def _attach_child(self, data: Dict[str, Any], root_id: str) -> "File":
        if not data.get("id"):
            raise ResourceError("Backend did not return an ID for the new child")
        child = self._from_data(data)
        child._root_id = root_id
        child.parent_id = self.id
        child._update_saved_state()
        self.children.append(child)
        return child

    def add_file(self, source: Union[str, os.PathLike[str]]) -> "File":
        """Upload a file into this saved folder, which can be nested at any depth.

        Args:
            source: A local file path or an HTTP(S) URL.

        Returns:
            The saved child File, also appended to this folder's children.
        """
        root_id, parent_id = self._child_parent()
        child = type(self)(source=source)
        if child.is_dir:
            raise ValidationError("add_file() requires a file source")
        with self._local_source(child.source) as local_path:
            data = self._create_child_file(root_id, local_path, child.name, parent_id)
        return self._attach_child(data, root_id)

    def add_folder(self, name: str) -> "File":
        """Create an empty subfolder directly inside this saved folder.

        Args:
            name: The new subfolder's name.

        Returns:
            The saved subfolder, also appended to this folder's children.
        """
        root_id, parent_id = self._child_parent()
        if not name.strip():
            raise ValidationError("Folder name cannot be empty")
        return self._attach_child(self._create_child_folder(root_id, name, parent_id), root_id)

    @contextmanager
    def _local_source(self, source: str, *, replacing: bool = False) -> Iterator[str]:
        parsed = _parse_url_source(source)
        temporary_path: Optional[str] = None
        try:
            if parsed is not None:
                suffix = Path(parsed.path).suffix
                # ``source`` is caller-supplied and its body is uploaded to the
                # platform, so it is the same SSRF sink as the remote-code fetch
                # in ``code_utils`` and is gated the same way (BUG-939).
                # ``safe_get`` re-validates every redirect target: a public host
                # that 302s to ``http://169.254.169.254/`` would otherwise defeat
                # a one-shot check on ``source``.
                # The default fetch timeout (not the API client's 300s) bounds an
                # untrusted peer, and the body is capped while streaming so a
                # huge URL cannot fill the disk before the quota check (BUG-1452).
                cap = self.MAX_URL_SOURCE_BYTES
                with safe_get(source, stream=True) as response:
                    response.raise_for_status()
                    declared = _declared_length(response)
                    if declared is not None:
                        if declared > cap:
                            raise FileUploadError(
                                f"Refusing to download {source!r}: it declares {declared} bytes, "
                                f"more than the {cap}-byte limit (File.MAX_URL_SOURCE_BYTES)."
                            )
                        # Fail before downloading anything when the quota cannot
                        # fit it; re-checked after the download, since the
                        # header can lie.
                        if not replacing:
                            self._check_upload_allowance_size(declared, Path(parsed.path).name or source)
                    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as handle:
                        temporary_path = handle.name
                        written = 0
                        for chunk in response.iter_content(chunk_size=1024 * 1024):
                            if not chunk:
                                continue
                            if written + len(chunk) > cap:
                                raise FileUploadError(
                                    f"Refusing to download {source!r}: the body exceeds the {cap}-byte "
                                    f"limit (File.MAX_URL_SOURCE_BYTES)."
                                )
                            handle.write(chunk)
                            written += len(chunk)
                yield temporary_path
            else:
                local_path = Path(source).expanduser()
                if not local_path.exists():
                    raise ValidationError(f"File source does not exist: {source}")
                yield str(local_path)
        finally:
            if temporary_path:
                Path(temporary_path).unlink(missing_ok=True)

    def _update_metadata(self) -> None:
        state = self._get_serializable_state()
        # An ID-only handle has no server snapshot. Avoid sending SDK defaults
        # for asset settings that the caller has never loaded.
        saved = self._saved_state or {"tags": [], "privacy": Privacy.PRIVATE, "whitelist": []}
        metadata = {
            key: state[key]
            for key in ("name", "description", "tags", "privacy", "whitelist")
            if state[key] != saved.get(key)
        }
        if metadata:
            if "name" in metadata and not (self.name or "").strip():
                raise ValidationError("File name cannot be empty")
            if "description" in metadata and self.description is None:
                metadata["description"] = ""
            data = self.context.client.request("PUT", f"{self.RESOURCE_PATH}/{self.encoded_id}", json=metadata)
            children, parent_id = self.children, self.parent_id
            self._apply_data(data)
            self.children, self.parent_id = children, parent_id
            self._update_saved_state()

    def _replace_content(self, source: str) -> None:
        if self.is_dir:
            raise ValidationError("Content replacement requires a saved file")
        with self._local_source(source, replacing=True) as local_path:
            if not Path(local_path).is_file():
                raise ValidationError("Content replacement requires a file source")
            reference = self._upload_local_file(local_path, replacing=True)
            root_id = quote(self._root_id, safe="") if self._root_id else self.encoded_id
            data = self.context.client.request(
                "PUT", f"{self.RESOURCE_PATH}/{root_id}/file/{self.encoded_id}", json={"url": reference}
            )
        # Unlike asset details, the child DTO omits the path and asset metadata.
        self.size = data.get("size", self.size)
        self.status = data.get("status", self.status)
        self.updated_at = data.get("updatedAt", self.updated_at)

    def _is_state_changed(self) -> bool:
        return (self.source is not None and os.fspath(self.source) != self._saved_source) or super()._is_state_changed()

    def save(self, *, include: Optional[List[str]] = None, **_: Any) -> "File":
        """Create a File asset or persist changes to an existing one.

        Edit a saved asset's metadata and call save() to update it in place.
        Assign a different local path or HTTP(S) URL to source to replace a
        saved file's content while keeping its ID and name. Use add_file() and
        add_folder() to add contents to a saved folder.

        Args:
            include: Paths or glob patterns of hidden entries to include when
                creating a folder from a local directory. By default, the
                upload skips hidden files and folders, cache folders, and
                symlinks that leave the directory.

        Returns:
            The saved File.

        Raises:
            ResourceError: If the File has been deleted.
            ValidationError: If the source is missing or unsuitable.
            FileUploadError: If an upload exceeds its size or quota limits.
        """
        if self.id or self.is_deleted:
            self._ensure_saveable()
        if self.context is None:
            self.context = type(self).context

        source = os.fspath(self.source) if self.source is not None else None
        if self.id:
            self._update_metadata()
            if source and source != self._saved_source:
                self._replace_content(source)
        else:
            if not source:
                raise ValidationError("A local path or URL source is required to save a new File")
            with self._local_source(source) as local_path:
                if Path(local_path).is_dir():
                    self._save_directory(Path(local_path), include=include)
                else:
                    self._save_file(local_path)
        self._saved_source = source
        self.is_temp = False
        self._update_saved_state()
        return self

    def get_signed_url(self, expires_in: Optional[int] = None) -> str:
        """Return a short-lived signed URL for this file's bytes.

        The backend's file-asset responses (create/get/paginate) never carry a
        stable ``url`` — it must be requested on demand through the same
        signed-URL endpoint the platform UI uses to render media inline. The
        endpoint is ``{assetId}/file/{fileId}/url``. This SDK uses the containing
        root asset id tracked in ``_root_id`` when available. The backend also
        accepts the file's own id in both positions, including for nested files,
        subject to the requesting team's file access.

        Args:
            expires_in: Signed URL lifetime in seconds (backend default: 1
                hour; capped at 7 days).

        Raises:
            ValidationError: If the File is unsaved or is a folder (a folder
                has no single downloadable object — use :meth:`download`).
        """
        if not self.id:
            raise ValidationError("File must be saved before a signed url can be requested")
        if self.is_dir:
            raise ValidationError("Folders have no single signed url; use .download() instead")
        response = self._request_signed_url(self.context, self._root_id or self.id, self.id, expires_in)
        return response["url"]

    @staticmethod
    def _request_signed_url(context: Any, root_id: str, file_id: str, expires_in: Optional[int]) -> Any:
        """Request a signed URL using a containing asset id or the file's own id."""
        kwargs: Dict[str, Any] = {"params": {"expiresIn": expires_in}} if expires_in is not None else {}
        encoded_root = quote(root_id, safe="")
        encoded_id = quote(file_id, safe="")
        return context.client.get(f"{File.RESOURCE_PATH}/{encoded_root}/file/{encoded_id}/url", **kwargs)

    def build_delete_url(self, **kwargs: Any) -> str:
        """Address a child within its containing asset, or delete the root asset itself."""
        if self._root_id and self._root_id != self.id:
            resource_path = kwargs.get("resource_path") or self.RESOURCE_PATH
            return f"{resource_path}/{quote(self._root_id, safe='')}/node/{self.encoded_id}"
        return super().build_delete_url(**kwargs)

    @classmethod
    def get(cls, identifier: str, recursive: bool = True) -> "File":
        """Retrieve a File by ID, encoded asset path, or instance ID."""
        if not identifier:
            raise ValidationError("File identifier cannot be empty")
        data = cls.context.client.get(f"{cls.RESOURCE_PATH}/{quote(str(identifier), safe='')}")
        obj = cls._from_data(data)
        if recursive and obj.is_dir and obj.id:
            try:
                nodes = cls.context.client.get(f"{cls.RESOURCE_PATH}/{quote(obj.id, safe='')}/children/recursive")
            except APIError as exc:
                if exc.status_code not in {403, 404, 405}:
                    raise
                logger.warning(
                    "Recursive children are unavailable for File %s (HTTP %s); using immediate children",
                    obj.id,
                    exc.status_code,
                )
            else:
                node_list = nodes.get("results", nodes) if isinstance(nodes, dict) else nodes
                obj.children = cls._build_tree(obj.id, node_list or [])
                obj._update_saved_state()
        return obj

    @classmethod
    def _build_tree(cls, root_id: str, nodes: List[Dict[str, Any]]) -> List["File"]:
        built = {}
        for node in nodes:
            item = cls._from_data(node)
            # Retain the containing asset id for tree operations and signed-URL
            # requests. The signed-URL endpoint also accepts a nested file's own
            # id in both positions; retaining root_id does not imply it is required.
            item._root_id = root_id
            built[str(node.get("id"))] = item
        roots: List[File] = []
        for node in nodes:
            item = built[str(node.get("id"))]
            parent_id = str(node.get("parentId") or "")
            if parent_id in built:
                built[parent_id].children.append(item)
            elif parent_id == root_id or not parent_id:
                roots.append(item)
        return roots

    # Wire keys File.search() understands, beyond the base pagination/query/
    # ownership/sort ones. Anything else is rejected rather than silently
    # dropped, so a typo'd filter fails loudly instead of matching everything.
    _SEARCH_FILTER_KEYS = {"file_type": "fileType", "parent_type": "parentType", "parent_id": "parentId"}
    _SEARCH_KNOWN_KEYS = frozenset(
        {
            "query",
            "page_number",
            "page_size",
            "sort_by",
            "sort_order",
            "ownership",
            "resource_path",
            "api_key",
            "paginate_items_key",
            "strict",
        }
        | set(_SEARCH_FILTER_KEYS)
    )

    # SortBy's UPPER_SNAKE values -> the backend's camelCase field names for
    # the file-asset paginate endpoint's ``sort: [{field, dir}]`` shape.
    _SORT_FIELD_BY_KEY = {
        SortBy.NAME: "name",
        SortBy.CREATED_AT: "createdAt",
        SortBy.UPDATED_AT: "updatedAt",
    }

    @classmethod
    def _populate_filters(cls, params: dict) -> dict:
        """Build the ``paginate`` request body for File assets.

        Like every other resource, ``sort_by``/``sort_order``/``ownership``
        (inherited from :class:`~aixplain.v2.resource.BaseSearchParams`) are
        accepted here — mapped onto this endpoint's own
        ``sort: [{field, dir}]`` wire shape rather than the raw shape being
        exposed directly. Defaults to newest-created-first.

        Raises:
            ValidationError: If ``params`` carries a filter this resource does
                not recognize (a typo'd kwarg would otherwise be dropped and
                silently match everything).
        """
        unknown = set(params) - cls._SEARCH_KNOWN_KEYS
        if unknown:
            raise ValidationError(f"File.search() received unsupported filter(s): {sorted(unknown)}")
        sort_by = params.get("sort_by")
        sort_field = cls._SORT_FIELD_BY_KEY.get(sort_by, _filter_value(sort_by)) if sort_by is not None else "createdAt"
        sort_order = params.get("sort_order")
        sort_dir = _sort_direction(sort_order) if sort_order is not None else -1
        body: Dict[str, Any] = {
            "q": params.get("query"),
            "pageNumber": params.get("page_number", cls.PAGINATE_DEFAULT_PAGE_NUMBER),
            "pageSize": params.get("page_size", cls.PAGINATE_DEFAULT_PAGE_SIZE),
            "sort": [{"field": sort_field, "dir": sort_dir}],
        }
        ownership = params.get("ownership")
        if ownership is not None:
            body["ownership"] = (
                _filter_values(ownership) if isinstance(ownership, (list, tuple, set)) else _filter_value(ownership)
            )
        for key, wire_key in cls._SEARCH_FILTER_KEYS.items():
            if params.get(key) is not None:
                value = params[key]
                body[wire_key] = value.value if hasattr(value, "value") else value
        return {key: value for key, value in body.items() if value is not None}

    @classmethod
    def _deserialize_items(cls, items: List[dict], context: Any) -> Tuple[List["File"], List[str]]:
        """Hydrate paginated records through :meth:`_from_data`, reporting failures."""
        resources: List["File"] = []
        errors: List[str] = []
        for index, item in enumerate(items):
            try:
                obj = cls._from_data(item)
            except Exception as e:
                logger.warning("Skipping item during %s deserialization: %s", cls.__name__, e)
                errors.append(f"item[{index}]: {e}")
                continue
            obj.context = context
            resources.append(obj)
        return resources, errors

    def download(self, destination: Optional[Union[str, os.PathLike[str]]] = None) -> str:
        """Stream this File to disk, safely extracting folders from one ZIP request.

        Args:
            destination: Where to write the file (or extract the folder). Defaults
                to ``self.name`` in the current directory.
        """
        if not self.id:
            raise ValidationError("File must be saved before it can be downloaded")
        # Sanitize before ever using the backend name as a bare filename: a
        # name containing separators or ".." must not let a caller-omitted
        # destination write outside the intended directory.
        safe_name = Path(self.name).name if self.name else "download"
        target = Path(destination if destination is not None else safe_name).expanduser()
        response = self.context.client.request_stream("GET", f"{self.RESOURCE_PATH}/{quote(self.id, safe='')}/download")
        if self.is_dir:
            target.mkdir(parents=True, exist_ok=True)
            archive_cap = self.MAX_ARCHIVE_BYTES
            with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as archive:
                archive_path = Path(archive.name)
                try:
                    written = 0
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        if not chunk:
                            continue
                        written += len(chunk)
                        if written > archive_cap:
                            raise ResourceError(f"Folder archive exceeds the {archive_cap}-byte limit")
                        archive.write(chunk)
                except BaseException:
                    archive.close()
                    archive_path.unlink(missing_ok=True)
                    raise
            try:
                with zipfile.ZipFile(archive_path) as bundle:
                    target_root = target.resolve()
                    members = bundle.infolist()
                    # Header pre-checks first, so an oversized archive extracts
                    # nothing (BUG-1452); the copy below enforces the byte cap
                    # again on what is actually decompressed, because the
                    # sizes in the central directory can lie.
                    if len(members) > self.MAX_ARCHIVE_ENTRIES:
                        raise ResourceError(
                            f"Folder archive has {len(members)} entries, more than the "
                            f"{self.MAX_ARCHIVE_ENTRIES}-entry limit"
                        )
                    declared_total = sum(member.file_size for member in members)
                    if declared_total > archive_cap:
                        raise ResourceError(
                            f"Folder archive would extract to {declared_total} bytes, more than the "
                            f"{archive_cap}-byte limit"
                        )
                    destinations = []
                    for member in members:
                        # Check the raw name first: on Windows the sanitised
                        # name drops ``..`` and leading separators, which would
                        # turn a traversal entry into an in-folder one instead
                        # of refusing it.
                        raw_path = (target / member.filename).resolve()
                        member_path = (target / _archive_member_name(member.filename)).resolve()
                        for candidate in (raw_path, member_path):
                            if os.path.commonpath([target_root, candidate]) != str(target_root):
                                raise ResourceError(f"Unsafe ZIP entry: {member.filename}")
                        destinations.append((member, member_path))
                    _extract_bounded(bundle, destinations, archive_cap)
            except zipfile.BadZipFile as exc:
                raise ResourceError("Downloaded folder archive is not a valid ZIP file") from exc
            finally:
                archive_path.unlink(missing_ok=True)
            return str(target)
        if target.exists() and target.is_dir():
            target = target / safe_name
        elif str(destination).endswith(os.sep):
            target = target / safe_name
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f".{target.name}.part")
        try:
            with open(temporary, "wb") as handle:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        handle.write(chunk)
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
        return str(target)


def _parse_url_source(source: str) -> Optional[ParseResult]:
    """Return the parsed URL for an HTTP(S) source, or None for a local path.

    A single-letter scheme is a Windows drive letter (``C:/data/a.txt`` parses
    with scheme ``c``), so it is a local path, not a URL.

    Raises:
        ValidationError: If the source has any other non-HTTP(S) scheme.
    """
    parsed = urlparse(source)
    if not parsed.scheme or len(parsed.scheme) == 1:
        return None
    if parsed.scheme not in {"http", "https"}:
        raise ValidationError(f"Unsupported File URL scheme: {parsed.scheme}")
    return parsed


def _declared_length(response: Any) -> Optional[int]:
    """Return the response's ``Content-Length`` as an int, or ``None`` if absent/invalid."""
    raw = (getattr(response, "headers", None) or {}).get("Content-Length")
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return None


def _archive_member_name(filename: str) -> str:
    """Return *filename* as ``ZipFile.extractall`` would write it on this OS.

    On Windows ``extractall`` replaces characters that are illegal in file
    names (``what?.txt`` becomes ``what_.txt``); the bounded copy below must do
    the same so such archives keep extracting.
    """
    if os.path.sep != "\\":
        return filename
    sanitize = getattr(zipfile.ZipFile, "_sanitize_windows_name", None)
    if sanitize is None:
        return filename
    return sanitize(filename.replace("/", os.path.sep), os.path.sep)


def _extract_bounded(bundle: zipfile.ZipFile, destinations: List[Tuple[zipfile.ZipInfo, Path]], cap: int) -> None:
    """Extract *destinations* from *bundle*, refusing to write more than *cap* bytes in total.

    If the copy fails part-way (the cap is hit because the central directory
    understated the sizes, or the OS refuses a name), the files this call
    created are removed and the failure is raised as a :class:`ResourceError`.
    Files that already existed in the destination are never removed.
    """
    total = 0
    written: List[Path] = []
    try:
        for member, member_path in destinations:
            if member.is_dir():
                member_path.mkdir(parents=True, exist_ok=True)
                continue
            member_path.parent.mkdir(parents=True, exist_ok=True)
            existed = os.path.lexists(member_path)
            with bundle.open(member) as source, open(member_path, "wb") as sink:
                if not existed:
                    written.append(member_path)
                while True:
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > cap:
                        raise ResourceError(f"Folder archive extracts to more than the {cap}-byte limit")
                    sink.write(chunk)
    except BaseException as exc:
        for path in written:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        if isinstance(exc, OSError):
            raise ResourceError(f"Could not extract folder archive: {exc}") from exc
        raise


__all__ = ["File", "Resource"]


def __getattr__(name: str) -> Any:
    """PEP 562: warn on the deprecated ``Resource`` alias, matching ``Aixplain().Resource``.

    ``Resource`` is deliberately not a plain module attribute: importing this
    module — including transitively, through ``aixplain.v2`` — must never warn
    by itself. Only an actual access to the deprecated name does.
    """
    if name == "Resource":
        warnings.warn(
            "`aixplain.v2.file.Resource` is deprecated; use `File` instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        return File
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
