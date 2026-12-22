"""Where theme revisions live in object storage, and how they are read and written.

Every revision owns the prefix ``theme-revisions/<theme id>/<revision id>/`` and
its objects never change once written. ``static/`` files are public and cached
for a year. Everything else (templates, theme.json) is private.
"""
from __future__ import annotations

import mimetypes
import posixpath
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from functools import cached_property

from botocore.config import Config
from django.core.files.base import ContentFile
from django.core.files.storage import storages
from storages.backends.s3 import S3Storage

ROOT = "theme-revisions"
STATIC_CACHE_CONTROL = "public, max-age=31536000, immutable"
WORKERS = 8
# mimetypes depends on files the production image doesn't have, so spell these out.
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".xml": "application/xml",
    ".md": "text/markdown; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".gif": "image/gif",
    ".woff2": "font/woff2",
    ".ico": "image/x-icon",
}


def content_type(path: str) -> str:
    suffix = posixpath.splitext(path)[1].lower()
    return CONTENT_TYPES.get(suffix) or mimetypes.guess_type(path)[0] or "application/octet-stream"


def revision_prefix(theme_id: int, revision_id: int) -> str:
    return f"{ROOT}/{theme_id}/{revision_id}/"


def is_public(key: str) -> bool:
    """True for a static file. ``key`` is theme-revisions/<theme>/<revision>/<path>."""
    parts = key.split("/")
    return len(parts) > 4 and parts[0] == ROOT and parts[3] == "static"


class ThemeS3Storage(S3Storage):
    """S3 storage that sets the ACL and headers per object.

    The bucket default is public-read, so private files must say so. Timeouts
    are short because a cold template read happens inside a page request.
    """

    def __init__(self, **settings):
        super().__init__(**settings)
        self.client_config = self.client_config.merge(
            Config(
                connect_timeout=3,
                read_timeout=10,
                retries={"total_max_attempts": 2, "mode": "standard"},
                max_pool_connections=WORKERS,
            )
        )

    def get_object_parameters(self, name):
        public = is_public(name)
        return {
            "ACL": "public-read" if public else "private",
            "CacheControl": STATIC_CACHE_CONTROL if public else "private, no-store",
            "ContentType": content_type(name),
        }

    @cached_property
    def client(self):
        # Clients are safe to share between threads. `connection` isn't, and
        # would build a new session in every worker thread.
        return self.connection.meta.client

    def _target(self, key: str) -> dict:
        return {"Bucket": self.bucket_name, "Key": self._normalize_name(key)}

    def read_bytes(self, key: str) -> bytes:
        return self.client.get_object(**self._target(key))["Body"].read()

    def write_bytes(self, key: str, content: bytes) -> None:
        self.client.put_object(**self._target(key), Body=content, **self.get_object_parameters(key))

    def copy_object(self, source: str, target: str) -> None:
        # A copy doesn't keep the source's ACL, so set everything again.
        self.client.copy_object(
            **self._target(target),
            CopySource=self._target(source),
            MetadataDirective="REPLACE",
            **self.get_object_parameters(target),
        )

    def delete_key(self, key: str) -> None:
        self.client.delete_object(**self._target(key))


class _GenericStorage:
    """The same operations on any other Django storage, such as FileSystemStorage."""

    def __init__(self, storage):
        self.storage = storage

    def read_bytes(self, key: str) -> bytes:
        with self.storage.open(key, "rb") as handle:
            return handle.read()

    def write_bytes(self, key: str, content: bytes) -> None:
        # save() picks another name when the file exists, for example after a
        # local database reset.
        if self.storage.exists(key):
            self.storage.delete(key)
        saved = self.storage.save(key, ContentFile(content))
        if saved != key:
            self.storage.delete(saved)
            raise OSError(f"Storage saved {key} as {saved}.")

    def copy_object(self, source: str, target: str) -> None:
        self.write_bytes(target, self.read_bytes(source))

    def delete_key(self, key: str) -> None:
        self.storage.delete(key)


def _storage():
    storage = storages["themes"]
    return storage if isinstance(storage, ThemeS3Storage) else _GenericStorage(storage)


def _run(function: Callable, calls: Iterable[tuple]) -> list:
    """Run calls in parallel, in order. The first failure cancels what hasn't started."""
    pool = ThreadPoolExecutor(max_workers=WORKERS)
    try:
        futures = [pool.submit(function, *call) for call in calls]
        return [future.result() for future in futures]
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


def read_files(prefix: str, paths: Iterable[str]) -> dict[str, bytes]:
    paths = list(paths)
    return dict(zip(paths, _run(_storage().read_bytes, [(prefix + path,) for path in paths])))


def write_files(prefix: str, files: dict[str, bytes]) -> None:
    _run(_storage().write_bytes, [(prefix + path, content) for path, content in files.items()])


def copy_files(source: str, target: str, paths: Iterable[str]) -> None:
    _run(_storage().copy_object, [(source + path, target + path) for path in paths])


def delete_files(prefix: str, paths: Iterable[str]) -> None:
    _run(_storage().delete_key, [(prefix + path,) for path in paths])


def url(key: str) -> str:
    return storages["themes"].url(key)
