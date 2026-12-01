"""Private object storage for Gemzy Business (org-prefixed keys).

Layout: orgs/{org_id}/{uploads|sources|generated|exports|references}/...
Every key is built server-side from an org id the caller was authorized for;
client-supplied paths are never used to read or write objects.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from fastapi import HTTPException, status


class BlobStore(Protocol):
    def put(self, key: str, data: bytes, content_type: str) -> None: ...
    def get(self, key: str) -> bytes: ...
    def exists(self, key: str) -> bool: ...
    def size(self, key: str) -> int | None: ...
    def delete(self, key: str) -> None: ...
    def signed_upload_url(self, key: str, content_type: str, seconds: int) -> str: ...
    def signed_read_url(self, key: str, seconds: int, filename: str | None = None) -> str: ...


class GcsBlobStore:
    def __init__(self) -> None:
        from ..storage import get_bucket

        name = os.getenv("GCS_BUSINESS_BUCKET") or os.getenv("GCS_COLLECTIONS_APP_BUCKET")
        self._bucket = get_bucket(
            name,
            os.getenv("GCS_PROJECT"),
            missing_message="Business storage is not configured",
        )

    def put(self, key: str, data: bytes, content_type: str) -> None:
        self._bucket.blob(key).upload_from_string(data, content_type=content_type)

    def get(self, key: str) -> bytes:
        return self._bucket.blob(key).download_as_bytes()

    def exists(self, key: str) -> bool:
        return self._bucket.blob(key).exists()

    def size(self, key: str) -> int | None:
        blob = self._bucket.get_blob(key)
        return int(blob.size) if blob is not None and blob.size is not None else None

    def delete(self, key: str) -> None:
        self._bucket.blob(key).delete()

    def signed_upload_url(self, key: str, content_type: str, seconds: int) -> str:
        from ..storage import generate_signed_upload_url_v4

        return generate_signed_upload_url_v4(self._bucket.blob(key), content_type=content_type, seconds=seconds)

    def signed_read_url(self, key: str, seconds: int, filename: str | None = None) -> str:
        from ..storage import generate_signed_read_url_v4

        blob = self._bucket.blob(key)
        if filename:
            # Downloads (exports) get a friendly file name.
            from ..storage import _get_credentials  # type: ignore[attr-defined]

            creds = _get_credentials()
            sa_email = os.getenv("GCS_SIGNING_SERVICE_ACCOUNT") or getattr(creds, "service_account_email", None)
            return blob.generate_signed_url(
                version="v4",
                method="GET",
                expiration=timedelta(seconds=max(60, seconds)),
                service_account_email=sa_email,
                access_token=creds.token,
                response_disposition=f'attachment; filename="{filename}"',
            )
        return generate_signed_read_url_v4(blob, seconds=seconds)


_STORE_OVERRIDE: Any = None
_STORE_CACHE: GcsBlobStore | None = None


def store() -> BlobStore:
    """Single seam: tests set ``_STORE_OVERRIDE`` to an in-memory store."""

    global _STORE_CACHE
    if _STORE_OVERRIDE is not None:
        return _STORE_OVERRIDE
    if _STORE_CACHE is None:
        try:
            _STORE_CACHE = GcsBlobStore()
        except HTTPException:
            raise
        except Exception as exc:  # pragma: no cover - storage outage
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Business storage is unavailable",
            ) from exc
    return _STORE_CACHE


def org_key(org_id: str, area: str, *parts: str) -> str:
    safe = [str(p).replace("/", "_").replace("..", "_") for p in parts]
    return "/".join(["orgs", str(org_id), area, *safe])


def key_belongs_to_org(key: str, org_id: str) -> bool:
    return key.startswith(f"orgs/{org_id}/") and ".." not in key


_URL_CACHE: dict[tuple[str, str | None], tuple[str, float]] = {}
_URL_CACHE_MAX = 5000
_URL_REUSE_MARGIN = 300  # never hand out a URL with less than 5 minutes left


def read_url(key: str, seconds: int = 900, filename: str | None = None) -> str | None:
    """Short-lived signed read URL (None when signing is unavailable).

    Signing is a network call (IAM signBlob), and run pages poll, so a URL is
    reused while it still has a comfortable amount of its lifetime left."""

    import time

    now = time.monotonic()
    cached = _URL_CACHE.get((key, filename))
    if cached and cached[1] - now > _URL_REUSE_MARGIN:
        return cached[0]
    try:
        url = store().signed_read_url(key, seconds, filename)
    except Exception:
        return None
    if len(_URL_CACHE) >= _URL_CACHE_MAX:
        for stale in [k for k, (_, exp) in _URL_CACHE.items() if exp - now <= _URL_REUSE_MARGIN] or list(_URL_CACHE)[: _URL_CACHE_MAX // 2]:
            _URL_CACHE.pop(stale, None)
    _URL_CACHE[(key, filename)] = (url, now + seconds)
    return url


def expires_at(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


class MemoryBlobStore:
    """In-memory BlobStore for tests and local experiments."""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, str]] = {}

    def put(self, key: str, data: bytes, content_type: str) -> None:
        self.objects[key] = (bytes(data), content_type)

    def get(self, key: str) -> bytes:
        return self.objects[key][0]

    def exists(self, key: str) -> bool:
        return key in self.objects

    def size(self, key: str) -> int | None:
        return len(self.objects[key][0]) if key in self.objects else None

    def delete(self, key: str) -> None:
        self.objects.pop(key, None)

    def signed_upload_url(self, key: str, content_type: str, seconds: int) -> str:
        return f"https://upload.test/{key}?ct={content_type}"

    def signed_read_url(self, key: str, seconds: int, filename: str | None = None) -> str:
        return f"https://read.test/{key}" + (f"?dl={filename}" if filename else "")
