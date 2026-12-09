import logging
import os
import re
import threading
import time
from pathlib import PurePosixPath
from typing import Callable, NoReturn, TypeVar
from urllib.parse import urlparse

import httpx
from storage3.exceptions import StorageApiError
from storage3.utils import StorageException
from supabase import ClientOptions, create_client

logger = logging.getLogger(__name__)
T = TypeVar("T")
_RETRY_BACKOFF_SECONDS = (0.25, 0.75)


class ObjectStorageError(Exception):
    pass


class ObjectNotFoundError(ObjectStorageError):
    pass


class SupabaseObjectStorage:
    def __init__(
        self,
        *,
        url: str,
        service_role_key: str,
        bucket: str,
        client=None,
        timeout_seconds: int = 30,
        download_url_ttl_seconds: int = 300,
    ):
        parsed_url = urlparse(url)
        if (
            parsed_url.scheme != "https"
            or not parsed_url.netloc
            or parsed_url.username
            or parsed_url.password
            or parsed_url.query
            or parsed_url.fragment
        ):
            raise RuntimeError("SUPABASE_URL must be an HTTPS URL.")
        if not service_role_key:
            raise RuntimeError("SUPABASE_SERVICE_ROLE_KEY must be configured.")
        if not bucket or not re.fullmatch(r"[A-Za-z0-9._-]+", bucket):
            raise RuntimeError("SUPABASE_BUCKET must be a valid bucket name.")
        if not 1 <= timeout_seconds <= 300:
            raise RuntimeError("SMARTPRINT_STORAGE_TIMEOUT_SECONDS must be between 1 and 300.")
        if not 60 <= download_url_ttl_seconds <= 3600:
            raise RuntimeError(
                "SMARTPRINT_STORAGE_DOWNLOAD_URL_TTL_SECONDS must be between 60 and 3600."
            )

        self._url = url
        self._service_role_key = service_role_key
        self._owns_client = client is None
        self._client_lock = threading.Lock()
        self.bucket_name = bucket
        self.timeout_seconds = timeout_seconds
        self.download_url_ttl_seconds = download_url_ttl_seconds
        self.client = client or self._create_supabase_client()
        self.bucket = self.client.storage.from_(bucket)

    def _create_supabase_client(self):
        return create_client(
            self._url,
            self._service_role_key,
            options=ClientOptions(storage_client_timeout=self.timeout_seconds),
        )

    def _reset_client(self) -> None:
        if not self._owns_client:
            return
        with self._client_lock:
            old_client = self.client
            try:
                storage_client = getattr(old_client, "storage", None)
                http_client = getattr(storage_client, "_client", None)
                if http_client is not None and hasattr(http_client, "close"):
                    http_client.close()
            except Exception:
                pass
            self.client = self._create_supabase_client()
            self.bucket = self.client.storage.from_(self.bucket_name)

    @classmethod
    def from_environment(cls):
        timeout = _positive_int_setting("SMARTPRINT_STORAGE_TIMEOUT_SECONDS", 30)
        download_url_ttl = _positive_int_setting(
            "SMARTPRINT_STORAGE_DOWNLOAD_URL_TTL_SECONDS", 300
        )
        return cls(
            url=os.getenv("SUPABASE_URL", "").strip(),
            service_role_key=os.getenv("SUPABASE_SERVICE_ROLE_KEY", ""),
            bucket=os.getenv("SUPABASE_BUCKET", "smartprint-backend").strip(),
            timeout_seconds=timeout,
            download_url_ttl_seconds=download_url_ttl,
        )

    @staticmethod
    def validate_key(key: str) -> str:
        path = PurePosixPath(key)
        if (
            not key
            or key.startswith("/")
            or "\\" in key
            or any(part in {"", ".", ".."} for part in key.split("/"))
            or path.is_absolute()
        ):
            raise ValueError("Invalid object key.")
        return key

    @staticmethod
    def _raise_storage_error(error: Exception) -> NoReturn:
        if isinstance(error, StorageApiError) and (
            error.status == 404 or error.code in {"NotFound", "NoSuchKey"}
        ):
            raise ObjectNotFoundError("The storage object was not found.") from None
        if isinstance(error, httpx.HTTPStatusError) and error.response.status_code == 404:
            raise ObjectNotFoundError("The storage object was not found.") from None
        if isinstance(error, (StorageApiError, StorageException, httpx.HTTPError, OSError)):
            status = (
                error.status
                if isinstance(error, StorageApiError)
                else error.response.status_code
                if isinstance(error, httpx.HTTPStatusError)
                else None
            )
            logger.error(
                "Supabase Storage request failed; error_type=%s status=%s",
                type(error).__name__,
                status,
            )
            raise ObjectStorageError("Supabase Storage request failed.") from None
        raise error

    @staticmethod
    def _error_status(error: Exception) -> int | None:
        if isinstance(error, StorageApiError):
            return error.status
        if isinstance(error, httpx.HTTPStatusError):
            return error.response.status_code
        return None

    @staticmethod
    def _is_transient_error(error: Exception) -> bool:
        if isinstance(error, StorageApiError):
            return error.status == 429 or (
                isinstance(error.status, int) and 500 <= error.status < 600
            )
        if isinstance(error, httpx.HTTPStatusError):
            status = error.response.status_code
            return status == 429 or 500 <= status < 600
        return isinstance(error, (httpx.TransportError, TimeoutError, ConnectionError))

    def _call_with_retry(
        self,
        operation: str,
        action: Callable[[], T],
        *,
        catch_os_error: bool = False,
    ) -> T:
        caught_types: tuple[type[Exception], ...] = (
            (StorageApiError, StorageException, httpx.HTTPError, OSError)
            if catch_os_error
            else (StorageApiError, StorageException, httpx.HTTPError)
        )
        max_attempts = len(_RETRY_BACKOFF_SECONDS) + 1
        for attempt in range(max_attempts):
            try:
                return action()
            except caught_types as error:
                if attempt < max_attempts - 1 and self._is_transient_error(error):
                    logger.warning(
                        "Retrying transient Supabase Storage %s failure; "
                        "attempt=%s error_type=%s status=%s",
                        operation,
                        attempt + 1,
                        type(error).__name__,
                        self._error_status(error),
                    )
                    if isinstance(error, (httpx.TransportError, TimeoutError, ConnectionError)):
                        self._reset_client()
                    time.sleep(_RETRY_BACKOFF_SECONDS[attempt])
                    continue
                self._raise_storage_error(error)
        raise ObjectStorageError("Supabase Storage request failed.")

    def presign_upload(self, key: str, content_type: str, content_length: int) -> str:
        self.validate_key(key)
        if content_type != "application/pdf":
            raise ValueError("Only PDF uploads are supported.")
        if content_length < 1:
            raise ValueError("Upload size must be positive.")
        result = self._call_with_retry(
            "signing",
            lambda: self.bucket.create_signed_upload_url(key),
        )
        signed_url = result.get("signed_url") or result.get("signedUrl")
        if not isinstance(signed_url, str) or not signed_url.startswith("https://"):
            raise ObjectStorageError("Supabase did not return a valid signed upload URL.")
        return signed_url

    def head(self, key: str) -> dict:
        validated_key = self.validate_key(key)
        result = self._call_with_retry(
            "metadata",
            lambda: self.bucket.info(validated_key),
        )
        metadata = result.get("metadata") if isinstance(result, dict) else None
        size = None
        if isinstance(metadata, dict):
            size = metadata.get("size", metadata.get("contentLength"))
        if size is None and isinstance(result, dict):
            size = result.get("size", result.get("contentLength"))
        try:
            content_length = int(size)
        except (TypeError, ValueError):
            raise ObjectStorageError("Supabase returned invalid object metadata.") from None
        if content_length < 0:
            raise ObjectStorageError("Supabase returned invalid object metadata.")
        return {"ContentLength": content_length}

    def exists(self, key: str) -> bool:
        validated_key = self.validate_key(key)
        try:
            return self._call_with_retry(
                "exists",
                lambda: self.bucket.exists(validated_key),
            )
        except ObjectNotFoundError:
            return False

    def download_file(self, key: str, destination: str) -> None:
        validated_key = self.validate_key(key)

        def _download() -> None:
            result = self.bucket.create_signed_url(
                validated_key, self.download_url_ttl_seconds
            )
            signed_url = result.get("signedURL") or result.get("signedUrl")
            if not isinstance(signed_url, str) or not signed_url.startswith("https://"):
                raise ObjectStorageError("Supabase did not return a valid signed download URL.")
            timeout = httpx.Timeout(self.timeout_seconds, connect=min(10, self.timeout_seconds))
            with httpx.Client(timeout=timeout, follow_redirects=False) as client:
                with client.stream("GET", signed_url) as response:
                    response.raise_for_status()
                    with open(destination, "wb") as target:
                        for chunk in response.iter_bytes(chunk_size=1024 * 1024):
                            target.write(chunk)

        self._call_with_retry("download", _download, catch_os_error=True)

    def upload_file(self, source: str, key: str, content_type: str) -> None:
        validated_key = self.validate_key(key)
        self._call_with_retry(
            "upload",
            lambda: self.bucket.upload(
                validated_key,
                source,
                file_options={"content-type": content_type, "upsert": "false"},
            ),
            catch_os_error=True,
        )

    def put_bytes(self, data: bytes, key: str, content_type: str) -> None:
        validated_key = self.validate_key(key)
        self._call_with_retry(
            "upload",
            lambda: self.bucket.upload(
                validated_key,
                data,
                file_options={"content-type": content_type, "upsert": "false"},
            ),
        )

    def copy(self, source_key: str, destination_key: str) -> None:
        validated_source = self.validate_key(source_key)
        validated_destination = self.validate_key(destination_key)
        self._call_with_retry(
            "copy",
            lambda: self.bucket.copy(validated_source, validated_destination),
        )

    def delete(self, key: str) -> None:
        validated_key = self.validate_key(key)
        self._call_with_retry(
            "delete",
            lambda: self.bucket.remove([validated_key]),
        )

    def presign_download(self, key: str, filename: str, content_type: str) -> str:
        safe_filename = (
            PurePosixPath(filename.replace("\\", "/"))
            .name.replace('"', "")
            .replace("\r", "")
            .replace("\n", "")
        )
        validated_key = self.validate_key(key)
        result = self._call_with_retry(
            "download_signing",
            lambda: self.bucket.create_signed_url(
                validated_key,
                self.download_url_ttl_seconds,
                options={"download": safe_filename},
            ),
        )
        signed_url = result.get("signedURL") or result.get("signedUrl")
        if not isinstance(signed_url, str) or not signed_url.startswith("https://"):
            raise ObjectStorageError("Supabase did not return a valid signed download URL.")
        return signed_url


def _positive_int_setting(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError as error:
        raise RuntimeError(f"{name} must be a positive integer.") from error
    if value < 1:
        raise RuntimeError(f"{name} must be a positive integer.")
    return value
