"""File upload utilities for v2 Resource system.

This module provides comprehensive file upload functionality that ports the exact
logic from the legacy FileFactory while maintaining a clean, modular architecture.
"""

import os
import re
import threading
from pathlib import Path
from typing import BinaryIO, Dict, List, Optional, Union, Any
from urllib.parse import urljoin
import requests

from aixplain.utils.url_safety import validate_config_url, validate_upload_url

from .exceptions import FileUploadError

# Retryable methods for the upload session. A presigned S3 ``PUT`` is idempotent
# (same key, same bytes), so a transport-level retry on 429/5xx or a read error is
# safe -- and it is the largest, slowest request the SDK makes, so it is the one
# most worth retrying (BUG-949). ``POST`` stays excluded for the same reason as
# ``client.RETRY_ALLOWED_METHODS`` (BUG-1090): the presigned-URL request on this
# session must never be silently re-sent.
UPLOAD_RETRY_ALLOWED_METHODS = frozenset({"GET", "PUT"})


class FileValidator:
    """Handles file validation logic."""

    # File size limits (in bytes) - ported from legacy
    SIZE_LIMITS = {
        "audio": 52428800,  # 50MB
        "application": 26214400,  # 25MB
        "video": 314572800,  # 300MB
        "image": 26214400,  # 25MB
        "other": 52428800,  # 50MB
        "database": 314572800,  # 300MB
    }

    @classmethod
    def validate_file_exists(cls, file_path: str) -> None:
        """Validate that the file exists."""
        if not os.path.exists(file_path):
            raise FileUploadError(f'File Upload Error: local file "{file_path}" not found.')

    @classmethod
    def validate_file_size(cls, file_path: str, file_type: str) -> None:
        """Validate file size against type-specific limits."""
        file_size = os.path.getsize(file_path)
        max_size = cls.SIZE_LIMITS.get(file_type, cls.SIZE_LIMITS["other"])

        if file_size > max_size:
            raise FileUploadError(
                f'File Upload Error: local file "{file_path}" of type "{file_type}" exceeds {max_size / 1048576} MB.'
            )

    @classmethod
    def get_file_size_mb(cls, file_path: str) -> float:
        """Get file size in MB."""
        return os.path.getsize(file_path) / 1048576


class MimeTypeDetector:
    """Handles MIME type detection with fallback support."""

    # Extension to MIME type mapping for fallback
    EXTENSION_MAPPING = {
        ".csv": "text/csv",
        ".json": "application/json",
        ".txt": "text/plain",
        ".pdf": "application/pdf",
        ".wav": "audio/wav",
        ".mp3": "audio/mpeg",
        ".flac": "audio/flac",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".gif": "image/gif",
        ".db": "application/x-sqlite3",
        ".sqlite": "application/x-sqlite3",
        ".sqlite3": "application/x-sqlite3",
    }

    @classmethod
    def detect_mime_type(cls, file_path: str) -> str:
        """Detect MIME type with fallback support."""
        # Try filetype library first
        try:
            import filetype

            mime_type = filetype.guess_mime(file_path)
            if mime_type:
                return mime_type
        except ImportError:
            pass

        # Fallback to extension-based detection
        ext = Path(file_path).suffix.lower()
        return cls.EXTENSION_MAPPING.get(ext, "text/csv")

    @classmethod
    def classify_file_type(cls, file_path: str, mime_type: str) -> str:
        """Classify file type for size limit enforcement."""
        # Special case for database files
        if file_path.endswith((".db", ".sqlite", ".sqlite3")):
            return "database"

        # Extract main type from MIME type
        if mime_type and "/" in mime_type:
            main_type = mime_type.split("/")[0]
            if main_type in FileValidator.SIZE_LIMITS:
                return main_type

        # Default to "other"
        return "other"


class RequestManager:
    """Handles HTTP requests with retry logic."""

    # One shared session for the process instead of one per request. A
    # per-request session pays a fresh TLS handshake every time and pools
    # nothing, which is the cost BUG-942 item 3 is about. Safe to share: the
    # session carries no credentials (auth headers are passed per request), so
    # nothing leaks across ``Aixplain()`` instances.
    _session: Optional[requests.Session] = None
    _session_lock = threading.Lock()

    @classmethod
    def create_session(cls) -> requests.Session:
        """Return the shared retry session, creating it on first use."""
        if cls._session is None:
            with cls._session_lock:
                if cls._session is None:
                    from .client import create_retry_session

                    cls._session = create_retry_session(allowed_methods=UPLOAD_RETRY_ALLOWED_METHODS)
        return cls._session

    @classmethod
    def request_with_retry(cls, method: str, url: str, **kwargs) -> requests.Response:
        """Make HTTP request with retry logic.

        A default ``(connect, read)`` timeout is applied when the caller doesn't
        pass one: without it ``requests`` waits forever, so a peer that accepts
        the connection and then goes silent pins the calling thread with no upper
        bound. The read timeout only starts once the request body has been sent;
        while it is being sent the socket is held to the *connect* timeout, so
        an upload passes its own ``timeout=upload_timeout()`` (see
        :func:`aixplain.v2.client.upload_timeout`). Override per call with
        ``timeout=`` or globally via ``AIXPLAIN_HTTP_CONNECT_TIMEOUT`` /
        ``AIXPLAIN_HTTP_READ_TIMEOUT`` / ``AIXPLAIN_HTTP_UPLOAD_TIMEOUT``.
        """
        from .client import default_timeout

        session = cls.create_session()
        kwargs.setdefault("timeout", default_timeout())
        return session.request(method=method.upper(), url=url, **kwargs)


class PresignedUrlManager:
    """Handles pre-signed URL requests to aiXplain backend."""

    @classmethod
    def get_temp_upload_url(cls, backend_url: str) -> str:
        """Get temporary upload URL endpoint."""
        return urljoin(backend_url, "sdk/file/upload/temp-url")

    @classmethod
    def get_perm_upload_url(cls, backend_url: str) -> str:
        """Get permanent upload URL endpoint."""
        return urljoin(backend_url, "sdk/file/upload-url")

    @classmethod
    def build_temp_payload(cls, content_type: str, file_name: str) -> Dict[str, str]:
        """Build payload for temporary upload request."""
        return {
            "contentType": content_type,
            "originalName": file_name,
        }

    @classmethod
    def build_perm_payload(cls, content_type: str, file_path: str, tags: List[str], license: str) -> Dict[str, str]:
        """Build payload for permanent upload request."""
        return {
            "contentType": content_type,
            "originalName": file_path,
            "tags": ",".join(tags),
            "license": license,
        }

    @classmethod
    def request_presigned_url(cls, url: str, payload: Dict[str, str], api_key: str) -> Dict[str, Any]:
        """Request pre-signed URL from backend."""
        headers = {"Authorization": f"token {api_key}"}

        try:
            response = RequestManager.request_with_retry("post", url, headers=headers, data=payload)
            response.raise_for_status()
            return response.json()
        except Exception as e:
            raise FileUploadError(f"File Upload Error: Failed to get pre-signed URL: {e}")


# Cap on each S3 error field quoted in an upload failure message.
_S3_ERROR_FIELD_MAX = 200


def _s3_failure_detail(response: requests.Response) -> str:
    """Return ``HTTP <status>`` plus S3's ``<Code>`` and ``<Message>``, when the body has them.

    The body is searched, not parsed: an HTML error page, an empty body or
    undecodable bytes must still yield the status rather than a second error.
    """
    detail = f"HTTP {response.status_code}"
    try:
        content = response.content
    except Exception:
        return detail
    if not isinstance(content, (bytes, bytearray)):
        return detail
    text = bytes(content).decode("utf-8", errors="replace")
    fields = []
    for tag in ("Code", "Message"):
        match = re.search(rf"<{tag}>([^<]*)</{tag}>", text)
        value = match.group(1).strip() if match else ""
        if value:
            if len(value) > _S3_ERROR_FIELD_MAX:
                value = value[:_S3_ERROR_FIELD_MAX] + "..."
            fields.append(value)
    return f"{detail}, {': '.join(fields)}" if fields else detail


def upload_body(handle: BinaryIO) -> Union[BinaryIO, bytes]:
    """Return what to send as the body of a presigned upload PUT for *handle*.

    The open handle itself, so the file is streamed, except for an empty file:
    ``requests`` cannot take a length from an empty handle and falls back to
    ``Transfer-Encoding: chunked``, which a presigned S3 PUT rejects. An empty
    ``bytes`` body is sent with ``Content-Length: 0`` instead.

    Args:
        handle: The file, opened in binary mode and positioned at its start.

    Returns:
        *handle*, or ``b""`` when the file is empty.
    """
    return handle if os.fstat(handle.fileno()).st_size else b""


class S3Uploader:
    """Handles S3 file uploads using pre-signed URLs."""

    @classmethod
    def upload_file(cls, file_path: str, presigned_url: str, content_type: str) -> None:
        """Upload file to S3 using pre-signed URL.

        Raises:
            UnsafeURLError: If ``presigned_url`` does not point at an allowed
                upload host. The check sits *outside* the ``try`` below so the
                generic ``FileUploadError`` wrapper cannot mask why the upload
                was refused (BUG-939).
        """
        # The URL comes straight from a backend response; a compromised or
        # redirected backend would otherwise receive the file while the SDK
        # reported success.
        validate_upload_url(presigned_url)

        from .client import upload_timeout

        headers = {"Content-Type": content_type}

        try:
            # Stream the open handle rather than one ``bytes`` body, and send it
            # with the upload timeout: a single ``bytes`` body went out in one
            # ``sendall`` bounded by the 10-second connect timeout, so any file
            # that took longer than that to transfer failed. Streaming also keeps
            # memory flat regardless of file size, and urllib3 rewinds the file
            # before each retry of the PUT (BUG-949). ``requests`` still sets
            # ``Content-Length`` from the file size, which S3 requires; an empty
            # file is sent as ``b""`` for the same reason (``upload_body``).
            with open(file_path, "rb") as f:
                # A presigned S3 PUT never legitimately redirects; following a
                # 307 would re-send the bytes to a host ``validate_upload_url``
                # never saw (BUG-939).
                response = RequestManager.request_with_retry(
                    "put",
                    presigned_url,
                    headers=headers,
                    data=upload_body(f),
                    allow_redirects=False,
                    timeout=upload_timeout(),
                )
        except Exception as e:
            raise FileUploadError(f"File Uploading Error: {e}") from e

        # Outside the ``try``: wrapping this one again would double the prefix
        # and drop the status and S3 error code (BUG-2556).
        if response.status_code != 200:
            raise FileUploadError(f"File Uploading Error: Failure on Uploading to S3 ({_s3_failure_detail(response)}).")

    @classmethod
    def construct_s3_url(cls, presigned_url: str, path: str) -> str:
        """Construct an ``s3://`` URL from a pre-signed upload URL and object key.

        Handles both S3 addressing styles (and regional hosts):

        * virtual-hosted-style: ``https://<bucket>.s3[.<region>].amazonaws.com/<key>``
        * path-style:           ``https://s3[.<region>].amazonaws.com/<bucket>/<key>``

        The previous implementation only recognised virtual-hosted-style URLs and
        silently fell back to a hardcoded ``aixplain-uploads`` bucket for anything
        else (e.g. the path-style URLs returned by some backends), producing links
        that point at the wrong bucket.
        """
        base = presigned_url.split("?", 1)[0]

        # virtual-hosted-style: bucket is everything before the last ".s3" (bucket names may contain dots)
        vh = re.match(r"https?://([^/]+)\.s3[^/]*\.amazonaws\.com", base)
        if vh:
            return f"s3://{vh.group(1)}/{path}"

        # path-style: bucket is the first path segment after the host
        ps = re.match(r"https?://s3[^/]*\.amazonaws\.com/([^/?]+)", base)
        if ps:
            return f"s3://{ps.group(1)}/{path}"

        # Fallback: use the path directly
        return f"s3://aixplain-uploads/{path}"


class ConfigManager:
    """Handles configuration and environment variables."""

    DEFAULT_BACKEND_URL = "https://platform-api.aixplain.com"

    @classmethod
    def get_backend_url(cls, custom_url: Optional[str] = None) -> str:
        """Resolve the backend URL and apply the config-URL policy.

        The upload helpers send ``Authorization: token <key>`` to this URL, so
        it gets the same check ``Aixplain()`` applies to ``BACKEND_URL``
        (BUG-1451): https only unless ``AIXPLAIN_ALLOW_INSECURE_URLS=1``, no
        userinfo, and a one-time WARNING for a non-aiXplain host.

        Args:
            custom_url: Explicit backend URL; falls back to ``BACKEND_URL`` and
                then to the public aiXplain platform.

        Returns:
            str: The validated backend URL.

        Raises:
            UnsafeURLError: If the resolved URL fails the policy.
        """
        url = custom_url or os.getenv("BACKEND_URL") or cls.DEFAULT_BACKEND_URL
        return validate_config_url(url, "BACKEND_URL")

    @classmethod
    def get_api_key(cls, custom_key: Optional[str] = None, required: bool = True) -> str:
        """Get API key from custom value or environment.

        Resolution order matches ``Aixplain()``: explicit key, then
        ``TEAM_API_KEY``, then ``AIXPLAIN_API_KEY``. ``Aixplain(api_key=...)``
        does not export its key to the environment, so callers holding a client
        should pass ``api_key=aix.api_key`` explicitly.
        """
        api_key = custom_key or os.getenv("TEAM_API_KEY") or os.getenv("AIXPLAIN_API_KEY") or ""
        if not api_key and required:
            raise FileUploadError(
                "File Upload Error: API key is required for file uploads. "
                "Pass api_key=... (e.g. aix.api_key) or set TEAM_API_KEY."
            )
        return api_key


class FileUploader:
    """Main file upload orchestrator."""

    def __init__(
        self,
        backend_url: Optional[str] = None,
        api_key: Optional[str] = None,
        require_api_key: bool = True,
    ):
        """Initialize file uploader with configuration.

        Raises:
            UnsafeURLError: If the resolved backend URL fails the config-URL
                policy (for example plain ``http://`` without
                ``AIXPLAIN_ALLOW_INSECURE_URLS=1``). Raised here, before any
                request carries the API key.
        """
        self.backend_url = ConfigManager.get_backend_url(backend_url)
        self.api_key = ConfigManager.get_api_key(api_key, required=require_api_key)

    def upload(
        self,
        file_path: str,
        tags: Optional[List[str]] = None,
        license: str = "MIT",
        is_temp: bool = True,
        return_download_link: bool = False,
    ) -> str:
        """Upload a file to S3 using the same logic as legacy FileFactory.

        Args:
            file_path: Path to the file to upload
            tags: Tags to associate with the file
            license: License type for the file
            is_temp: Whether this is a temporary upload
            return_download_link: Whether to return download link instead of S3 path

        Returns:
            S3 path (s3://bucket/key) or download URL

        Raises:
            FileUploadError: If upload fails
        """
        # Step 1: Validate file
        FileValidator.validate_file_exists(file_path)

        # Step 2: Detect MIME type and classify file
        mime_type = MimeTypeDetector.detect_mime_type(file_path)
        file_type = MimeTypeDetector.classify_file_type(file_path, mime_type)
        content_type = mime_type or "text/csv"

        # Step 3: Validate file size
        FileValidator.validate_file_size(file_path, file_type)

        # Step 4: Get pre-signed URL
        if is_temp:
            url = PresignedUrlManager.get_temp_upload_url(self.backend_url)
            payload = PresignedUrlManager.build_temp_payload(content_type, os.path.basename(file_path))
        else:
            url = PresignedUrlManager.get_perm_upload_url(self.backend_url)
            if tags is None:
                tags = []
            payload = PresignedUrlManager.build_perm_payload(content_type, os.path.basename(file_path), tags, license)

        response_data = PresignedUrlManager.request_presigned_url(url, payload, self.api_key)

        # Step 5: Upload file to S3
        path = response_data["key"]
        presigned_url = response_data["uploadUrl"]
        download_link = response_data.get("downloadUrl", "")

        S3Uploader.upload_file(file_path, presigned_url, content_type)

        # Step 6: Return appropriate URL
        if return_download_link:
            return download_link
        else:
            return S3Uploader.construct_s3_url(presigned_url, path)


# Convenience functions for easy usage
def upload_file(
    file_path: str,
    tags: Optional[List[str]] = None,
    license: str = "MIT",
    is_temp: bool = True,
    return_download_link: bool = False,
    backend_url: Optional[str] = None,
    api_key: Optional[str] = None,
) -> str:
    """Convenience function to upload a file.

    Args:
        file_path: Path to the file to upload
        tags: Tags to associate with the file
        license: License type for the file
        is_temp: Whether this is a temporary upload
        return_download_link: Whether to return download link instead of S3 path
        backend_url: Custom backend URL (optional)
        api_key: Custom API key (optional)

    Returns:
        S3 path (s3://bucket/key) or download URL

    Raises:
        UnsafeURLError: If the backend URL (``backend_url`` or ``BACKEND_URL``)
            fails the config-URL policy; raised before any request is sent.
    """
    uploader = FileUploader(backend_url=backend_url, api_key=api_key)
    return uploader.upload(
        file_path=file_path,
        tags=tags,
        license=license,
        is_temp=is_temp,
        return_download_link=return_download_link,
    )


def validate_file_for_upload(file_path: str) -> Dict[str, Any]:
    """Validate a file for upload without actually uploading.

    Args:
        file_path: Path to the file to validate

    Returns:
        Dictionary with validation results

    Raises:
        FileUploadError: If validation fails
    """
    # Validate file exists
    FileValidator.validate_file_exists(file_path)

    # Detect MIME type and classify
    mime_type = MimeTypeDetector.detect_mime_type(file_path)
    file_type = MimeTypeDetector.classify_file_type(file_path, mime_type)

    # Validate file size
    FileValidator.validate_file_size(file_path, file_type)

    # Get file info
    file_size_mb = FileValidator.get_file_size_mb(file_path)
    max_size_mb = FileValidator.SIZE_LIMITS[file_type] / 1048576

    return {
        "file_path": file_path,
        "mime_type": mime_type,
        "file_type": file_type,
        "file_size_mb": round(file_size_mb, 3),
        "max_size_mb": max_size_mb,
        "valid": True,
    }
