"""Object bus abstraction with atomic FileBus and stdlib GCS JSON API GcsBus."""

from __future__ import annotations

import errno
import http.client
import json
import os
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from helpers.common import proc
from helpers.common.errors import BusError, BusTimeout, SubprocessError
from helpers.common.jsonio import atomic_write_bytes, dumps_json

__all__ = [
    "Bus",
    "BusError",
    "BusTimeout",
    "FileBus",
    "GcsBus",
    "gcloud_token_provider",
    "metadata_token_provider",
    "open_bus",
]

_DEFAULT_METADATA_TOKEN_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
)
_DEFAULT_GCS_BASE_URL = "https://storage.googleapis.com"
_TMP_PREFIX = "._perfbench_tmp_"
_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})


class Bus(Protocol):
    """Key-value object store interface shared by runner and agents."""

    def put_bytes(self, key: str, data: bytes, *, if_absent: bool = False) -> bool: ...
    def put_json(self, key: str, obj: object) -> None: ...
    def put_file(self, key: str, path: Path) -> None: ...
    def get_bytes(self, key: str) -> bytes | None: ...
    def get_json(self, key: str) -> object | None: ...
    def get_file(self, key: str, path: Path) -> bool: ...
    def exists(self, key: str) -> bool: ...
    def list(self, prefix: str = "") -> list[str]: ...
    def delete(self, key: str) -> None: ...
    def wait_json(self, key: str, *, timeout_s: float, poll_s: float = 2.0) -> object: ...


def _normalize_key(key: str) -> str:
    if not isinstance(key, str) or not key:
        raise BusError("Bus key must be a non-empty string")
    if "\\" in key or key.startswith("/") or key.endswith("/"):
        raise BusError(f"Invalid bus key {key!r}")
    parts = key.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise BusError(f"Invalid bus key {key!r}: traversal or empty segments are forbidden")
    return key


def _normalize_prefix(prefix: str) -> str:
    if not isinstance(prefix, str):
        raise BusError("Bus prefix must be a string")
    if not prefix:
        return ""
    if "\\" in prefix or prefix.startswith("/"):
        raise BusError(f"Invalid bus prefix {prefix!r}")
    trimmed = prefix.rstrip("/")
    if trimmed and any(part in ("", ".", "..") for part in trimmed.split("/")):
        raise BusError(f"Invalid bus prefix {prefix!r}")
    return prefix


def _decode_json_bytes(key: str, raw: bytes) -> object:
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BusError(f"Corrupt JSON at bus key {key!r}: {exc}") from exc


class _BaseBus:
    """Shared JSON and polling logic built on top of put_bytes/get_bytes."""

    def put_bytes(self, key: str, data: bytes, *, if_absent: bool = False) -> bool:
        raise NotImplementedError

    def get_bytes(self, key: str) -> bytes | None:
        raise NotImplementedError

    def put_json(self, key: str, obj: object) -> None:
        payload = (dumps_json(obj, indent=2, sort_keys=True) + "\n").encode("utf-8")
        self.put_bytes(key, payload)

    def get_json(self, key: str) -> object | None:
        raw = self.get_bytes(key)
        if raw is None:
            return None
        return _decode_json_bytes(key, raw)

    def wait_json(self, key: str, *, timeout_s: float, poll_s: float = 2.0) -> object:
        if timeout_s < 0:
            raise ValueError("timeout_s must be >= 0")
        if poll_s <= 0:
            raise ValueError("poll_s must be > 0")
        deadline = time.monotonic() + timeout_s
        while True:
            raw = self.get_bytes(key)
            if raw is not None:
                return _decode_json_bytes(key, raw)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BusTimeout(
                    f"Timed out after {timeout_s:g}s waiting for bus key {key!r}",
                    hint=f"Check agent logs or bus contents for {key!r}.",
                )
            time.sleep(min(poll_s, remaining))


class FileBus(_BaseBus):
    """Local filesystem bus backed by atomic writes inside a root directory."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _resolve(self, key: str) -> Path:
        norm = _normalize_key(key)
        target = (self.root / norm).resolve()
        if not target.is_relative_to(self.root):
            raise BusError(f"Bus key escapes root directory: {key!r}")
        return target

    def put_bytes(self, key: str, data: bytes, *, if_absent: bool = False) -> bool:
        dest = self._resolve(key)
        if not if_absent:
            atomic_write_bytes(dest, data)
            return True

        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=_TMP_PREFIX, dir=str(dest.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(tmp_path, dest)
                return True
            except FileExistsError:
                return False
            except OSError as exc:
                if exc.errno not in (errno.EXDEV, errno.EPERM, errno.EOPNOTSUPP):
                    raise
                try:
                    excl_fd = os.open(
                        dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644
                    )
                except FileExistsError:
                    return False
                with os.fdopen(excl_fd, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                return True
        finally:
            tmp_path.unlink(missing_ok=True)

    def put_file(self, key: str, path: Path) -> None:
        src = Path(path)
        if not src.is_file():
            raise BusError(f"Source file does not exist: {src}")
        dest = self._resolve(key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=_TMP_PREFIX, dir=str(dest.parent))
        tmp_path = Path(tmp_name)
        try:
            with src.open("rb") as src_fh, os.fdopen(fd, "wb") as dst_fh:
                shutil.copyfileobj(src_fh, dst_fh)
                dst_fh.flush()
                os.fsync(dst_fh.fileno())
            os.replace(tmp_path, dest)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    def get_bytes(self, key: str) -> bytes | None:
        target = self._resolve(key)
        if not target.is_file():
            return None
        try:
            return target.read_bytes()
        except OSError as exc:
            raise BusError(f"Failed to read bus key {key!r}: {exc}") from exc

    def get_file(self, key: str, path: Path) -> bool:
        src = self._resolve(key)
        if not src.is_file():
            return False
        dest = Path(path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=_TMP_PREFIX, dir=str(dest.parent))
        tmp_path = Path(tmp_name)
        try:
            with src.open("rb") as src_fh, os.fdopen(fd, "wb") as dst_fh:
                shutil.copyfileobj(src_fh, dst_fh)
                dst_fh.flush()
                os.fsync(dst_fh.fileno())
            os.replace(tmp_path, dest)
            return True
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    def exists(self, key: str) -> bool:
        return self._resolve(key).is_file()

    def list(self, prefix: str = "") -> list[str]:
        norm_prefix = _normalize_prefix(prefix)
        keys: list[str] = []
        for dirpath, _dirnames, filenames in os.walk(self.root):
            base = Path(dirpath)
            for fname in filenames:
                if fname.startswith(_TMP_PREFIX):
                    continue
                rel = (base / fname).relative_to(self.root).as_posix()
                if rel.startswith(norm_prefix):
                    keys.append(rel)
        keys.sort()
        return keys

    def delete(self, key: str) -> None:
        self._resolve(key).unlink(missing_ok=True)


class _CachingTokenProvider:
    """Thread-safe caching wrapper for access token fetchers."""

    def __init__(self, fetcher: Callable[[], tuple[str, float]]) -> None:
        self._fetcher = fetcher
        self._lock = threading.Lock()
        self._token: str | None = None
        self._expires_at: float = 0.0

    def __call__(self) -> str:
        with self._lock:
            now = time.monotonic()
            if self._token is not None and now < self._expires_at:
                return self._token
            token, ttl_s = self._fetcher()
            self._token = token
            self._expires_at = now + max(0.0, ttl_s)
            return token

    def invalidate(self) -> None:
        with self._lock:
            self._token = None
            self._expires_at = 0.0


def metadata_token_provider(
    *,
    url: str = _DEFAULT_METADATA_TOKEN_URL,
    timeout_s: float = 5.0,
) -> Callable[[], str]:
    """Return a token provider querying the GCE instance metadata server."""

    def _fetch() -> tuple[str, float]:
        req = urllib.request.Request(url, headers={"Metadata-Flavor": "Google"})
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, http.client.HTTPException, OSError, json.JSONDecodeError) as exc:
            raise BusError(
                f"Failed to fetch access token from GCE metadata server: {exc}",
                hint="Verify the VM has a service account attached and metadata server access.",
            ) from exc
        token = str(payload.get("access_token") or "").strip()
        if not token:
            raise BusError("Metadata server returned an empty access_token")
        expires_in = float(payload.get("expires_in", 300))
        return token, max(0.0, expires_in - 60.0)

    return _CachingTokenProvider(_fetch)


def gcloud_token_provider(
    *,
    gcloud_bin: str = "gcloud",
    timeout_s: float = 15.0,
    cache_ttl_s: float = 300.0,
) -> Callable[[], str]:
    """Return a token provider invoking `gcloud auth application-default print-access-token`."""

    def _fetch() -> tuple[str, float]:
        try:
            res = proc.run(
                [gcloud_bin, "auth", "application-default", "print-access-token"],
                timeout_s=timeout_s,
                check=False,
            )
        except SubprocessError as exc:
            raise BusError(
                f"Failed to obtain GCP ADC access token via gcloud: {exc.message}",
                hint=exc.hint
                or "Run 'gcloud auth application-default login' (gcloud auth login alone is not enough) and verify gcloud is installed.",
            ) from exc
        if res.returncode != 0:
            detail = (res.stderr.strip() or res.stdout.strip()).splitlines()
            tail = detail[-1] if detail else f"exit code {res.returncode}"
            raise BusError(
                f"Failed to obtain GCP ADC access token via gcloud: {tail}",
                hint="Run 'gcloud auth application-default login' (gcloud auth login alone is not enough) and verify your active credentials.",
            )
        token = res.stdout.strip()
        if not token:
            raise BusError(
                "gcloud auth application-default print-access-token returned empty output",
                hint="Run 'gcloud auth application-default login' to refresh credentials.",
            )
        return token, cache_ttl_s

    return _CachingTokenProvider(_fetch)


class GcsBus(_BaseBus):
    """GCS JSON API v1 bus implemented with the Python standard library."""

    def __init__(
        self,
        bucket: str,
        prefix: str = "",
        *,
        token_provider: Callable[[], str],
        base_url: str = _DEFAULT_GCS_BASE_URL,
        timeout_s: float = 30.0,
        max_attempts: int = 4,
        retry_backoff_s: float = 0.5,
    ) -> None:
        if not bucket or "/" in bucket:
            raise BusError(f"Invalid GCS bucket name {bucket!r}")
        self.bucket = bucket
        self.prefix = prefix.strip("/")
        self._token_provider = token_provider
        self._base_url = base_url.rstrip("/")
        self._timeout_s = timeout_s
        self._max_attempts = max(1, max_attempts)
        self._retry_backoff_s = retry_backoff_s

    def _object_name(self, key: str) -> str:
        norm = _normalize_key(key)
        return f"{self.prefix}/{norm}" if self.prefix else norm

    def _request(
        self,
        method: str,
        url: str,
        *,
        data: bytes | None = None,
        content_type: str | None = None,
    ) -> tuple[int, bytes]:
        refreshed_auth = False
        for attempt in range(self._max_attempts):
            token = self._token_provider()
            headers: dict[str, str] = {"Authorization": f"Bearer {token}"}
            if content_type:
                headers["Content-Type"] = content_type
            if data is not None:
                headers["Content-Length"] = str(len(data))
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=self._timeout_s) as resp:
                    return resp.status, resp.read()
            except urllib.error.HTTPError as exc:
                status = exc.code
                body = exc.read()
                if status == 401 and not refreshed_auth:
                    refreshed_auth = True
                    invalidate = getattr(self._token_provider, "invalidate", None)
                    if callable(invalidate):
                        invalidate()
                    continue
                if status in _RETRYABLE_STATUS and attempt + 1 < self._max_attempts:
                    time.sleep(self._retry_backoff_s * (2**attempt))
                    continue
                return status, body
            except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
                if attempt + 1 < self._max_attempts:
                    time.sleep(self._retry_backoff_s * (2**attempt))
                    continue
                raise BusError(
                    f"GCS {method} {url} failed: {exc}",
                    hint="Check network connectivity and GCS endpoint reachability.",
                ) from exc
        raise BusError(f"GCS {method} {url} exhausted retries")

    def _raise_http_error(self, action: str, status: int, body: bytes) -> None:
        detail = body.decode("utf-8", errors="replace").strip()
        if len(detail) > 300:
            detail = detail[:300] + "..."
        raise BusError(f"GCS {action} failed with HTTP {status}: {detail}")

    def put_bytes(self, key: str, data: bytes, *, if_absent: bool = False) -> bool:
        obj_name = self._object_name(key)
        params: dict[str, str] = {"uploadType": "media", "name": obj_name}
        if if_absent:
            params["ifGenerationMatch"] = "0"
        bucket_q = urllib.parse.quote(self.bucket, safe="")
        url = f"{self._base_url}/upload/storage/v1/b/{bucket_q}/o?{urllib.parse.urlencode(params)}"
        status, body = self._request(
            "POST", url, data=data, content_type="application/octet-stream"
        )
        if status in (200, 201):
            return True
        if status == 412 and if_absent:
            return False
        self._raise_http_error(f"upload {key!r}", status, body)
        return False

    def put_file(self, key: str, path: Path) -> None:
        src = Path(path)
        if not src.is_file():
            raise BusError(f"Source file does not exist: {src}")
        self.put_bytes(key, src.read_bytes())

    def get_bytes(self, key: str) -> bytes | None:
        obj_q = urllib.parse.quote(self._object_name(key), safe="")
        bucket_q = urllib.parse.quote(self.bucket, safe="")
        url = f"{self._base_url}/storage/v1/b/{bucket_q}/o/{obj_q}?alt=media"
        status, body = self._request("GET", url)
        if status == 200:
            return body
        if status == 404:
            return None
        self._raise_http_error(f"download {key!r}", status, body)
        return None

    def get_file(self, key: str, path: Path) -> bool:
        data = self.get_bytes(key)
        if data is None:
            return False
        atomic_write_bytes(Path(path), data)
        return True

    def exists(self, key: str) -> bool:
        obj_q = urllib.parse.quote(self._object_name(key), safe="")
        bucket_q = urllib.parse.quote(self.bucket, safe="")
        url = f"{self._base_url}/storage/v1/b/{bucket_q}/o/{obj_q}"
        status, body = self._request("GET", url)
        if status == 200:
            return True
        if status == 404:
            return False
        self._raise_http_error(f"stat {key!r}", status, body)
        return False

    def list(self, prefix: str = "") -> list[str]:
        norm_prefix = _normalize_prefix(prefix)
        full_prefix = f"{self.prefix}/{norm_prefix}" if self.prefix else norm_prefix
        bucket_q = urllib.parse.quote(self.bucket, safe="")
        keys: list[str] = []
        page_token: str | None = None
        strip_head = f"{self.prefix}/" if self.prefix else ""

        while True:
            params: dict[str, str] = {"prefix": full_prefix}
            if page_token:
                params["pageToken"] = page_token
            url = f"{self._base_url}/storage/v1/b/{bucket_q}/o?{urllib.parse.urlencode(params)}"
            status, body = self._request("GET", url)
            if status != 200:
                self._raise_http_error(f"list prefix={prefix!r}", status, body)
            payload: dict[str, Any] = json.loads(body.decode("utf-8"))
            for item in payload.get("items", []):
                name = str(item.get("name", ""))
                if strip_head and name.startswith(strip_head):
                    rel = name[len(strip_head) :]
                else:
                    rel = name
                if rel and rel.startswith(norm_prefix):
                    keys.append(rel)
            page_token = payload.get("nextPageToken")
            if not page_token:
                break

        keys.sort()
        return keys

    def delete(self, key: str) -> None:
        obj_q = urllib.parse.quote(self._object_name(key), safe="")
        bucket_q = urllib.parse.quote(self.bucket, safe="")
        url = f"{self._base_url}/storage/v1/b/{bucket_q}/o/{obj_q}"
        status, body = self._request("DELETE", url)
        if status in (200, 204, 404):
            return
        self._raise_http_error(f"delete {key!r}", status, body)


def _is_gce_vm() -> bool:
    source = os.environ.get("PERFBENCH_TOKEN_SOURCE", "").strip().lower()
    if source == "metadata":
        return True
    if source == "gcloud":
        return False
    dmi = Path("/sys/class/dmi/id/product_name")
    try:
        return "Google" in dmi.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False


def open_bus(url: str, *, token_provider: Callable[[], str] | None = None) -> Bus:
    """Open a FileBus (`file:///abs/dir`) or GcsBus (`gs://bucket/prefix`)."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "file":
        if parsed.netloc not in ("", "localhost"):
            raise BusError(f"Unsupported file:// host in bus URL {url!r}")
        raw_path = urllib.request.url2pathname(parsed.path)
        if not raw_path or not os.path.isabs(raw_path):
            raise BusError(f"file:// bus URL requires an absolute directory path: {url!r}")
        return FileBus(Path(raw_path))

    if parsed.scheme == "gs":
        bucket = parsed.netloc
        if not bucket:
            raise BusError(f"gs:// bus URL requires a bucket name: {url!r}")
        prefix = parsed.path.strip("/")
        provider = token_provider
        if provider is None:
            provider = metadata_token_provider() if _is_gce_vm() else gcloud_token_provider()
        base_url = os.environ.get("PERFBENCH_GCS_API_URL", _DEFAULT_GCS_BASE_URL)
        return GcsBus(bucket, prefix, token_provider=provider, base_url=base_url)

    raise BusError(
        f"Unsupported bus URL scheme in {url!r}",
        hint="Use file:///abs/dir or gs://bucket/prefix.",
    )
