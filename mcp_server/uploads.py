"""PUT /mcp/uploads/<signed id>: theme files sent straight to the site.

create_theme_upload hands out a URL for one file, so that its bytes never pass
through the model's context. The signature in the URL is the only credential:
no cookies, session or CSRF token are read. It names a ThemeUpload, which
belongs to the access token that asked for it, so revoking that token makes
the URL and anything already sent to it useless.

This is an ASGI app next to /mcp (config/asgi.py) and not a Django view,
because Django stores a request's whole body before a view can refuse it.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from collections.abc import Iterable
from contextlib import contextmanager
from datetime import timedelta
from functools import wraps

from django.core import signing
from django.db import close_old_connections, transaction
from django.db.models import Sum
from django.utils import timezone

from core.theme_bundle import MAX_FILE_BYTES, MAX_FILES, MAX_TOTAL_BYTES

from .models import McpRequestLog, ThemeUpload
from .ratelimit import seconds_to_wait
from .threads import to_async
from .tools import ToolError

logger = logging.getLogger(__name__)

PATH = "/mcp/uploads/"
SCOPE = "themes"
URL_LIFETIME = timedelta(minutes=10)
# Once a file has arrived, how long it waits to be saved into a draft.
KEEP_FOR = timedelta(hours=1)
RECEIVE_SECONDS = 120
_SALT = "mcp_server.theme-upload"


class Refused(Exception):
    def __init__(self, status: int, message: str, headers=()):
        self.status, self.message, self.headers = status, message, headers
        super().__init__(message)


# --- For the theme tools ----------------------------------------------------


def create(token) -> tuple[ThemeUpload, str]:
    """A new upload for this access token, and the path to PUT its file to."""
    delete_expired()
    if ThemeUpload.objects.filter(token__user=token.user).count() >= MAX_FILES:
        raise ToolError(f"{MAX_FILES} uploads are already waiting. Save them into a draft, or let them expire.")
    upload = ThemeUpload.objects.create(token=token, expires_at=timezone.now() + URL_LIFETIME)
    return upload, PATH + signing.TimestampSigner(salt=_SALT).sign(upload.pk.hex)


@contextmanager
def claim(token, upload_ids: Iterable[str]):
    """The contents of uploads by id, each for one use.

    They are deleted when the block succeeds. When it raises they can be used
    again, so a mistake in one file doesn't mean sending the others again.
    """
    upload_ids = list(upload_ids)
    if len(set(upload_ids)) != len(upload_ids):
        raise ToolError("Each upload_id can be used for one file only.")
    with transaction.atomic():
        contents = {upload_id: _claim_one(token, upload_id) for upload_id in sorted(upload_ids)}
    claimed = ThemeUpload.objects.filter(pk__in=contents)
    try:
        yield contents
    except BaseException:
        claimed.update(claimed=False)
        raise
    claimed.delete()


def _claim_one(token, upload_id: str) -> bytes:
    try:
        key = uuid.UUID(upload_id)
    except ValueError:
        key = None
    # Another person's upload, or another client's, is reported as unknown.
    upload = (
        ThemeUpload.objects.select_for_update(of=("self",))
        .select_related("token")
        .filter(pk=key, token__user=token.user, token__client_id=token.client_id)
        .first()
    )
    if upload is None or upload.claimed or not _is_live(upload):
        raise ToolError(f"upload_id {upload_id} is unknown, expired or already used. Upload the file again.")
    if upload.content is None:
        raise ToolError(f"Nothing has been sent to upload_id {upload_id} yet. PUT the file to its url first.")
    upload.claimed = True
    upload.save(update_fields=["claimed"])
    return bytes(upload.content)


def delete_expired() -> int:
    return ThemeUpload.objects.filter(expires_at__lte=timezone.now()).delete()[0]


def _is_live(upload: ThemeUpload) -> bool:
    token = upload.token
    return upload.expires_at > timezone.now() and token.is_usable and SCOPE in token.scopes


# --- The endpoint -----------------------------------------------------------


async def app(scope, receive, send):
    started = time.monotonic()
    token_id = None
    try:
        if scope["method"] != "PUT":
            raise Refused(405, "Use PUT.", [(b"allow", b"PUT")])
        upload_id, token_id = await to_async(_admit)(scope["path"].removeprefix(PATH))
        try:
            async with asyncio.timeout(RECEIVE_SECONDS):
                content = await _receive(receive)
        except TimeoutError:
            raise Refused(408, f"The file took longer than {RECEIVE_SECONDS} seconds to arrive.") from None
        if content is None:
            return  # the client went away partway, so there is no one to answer
        await to_async(_store)(upload_id, content)
        status, headers = 200, ()
        payload = {
            "message": "Received. Pass upload_id to save_theme_draft or create_theme.",
            "upload_id": str(upload_id),
            "bytes": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
        }
    except Refused as exc:
        status, headers, payload = exc.status, exc.headers, {"error": exc.message}
    if token_id is not None:
        await to_async(_log)(token_id, status, payload, int((time.monotonic() - started) * 1000))
    body = json.dumps(payload).encode() + b"\n"
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"cache-control", b"no-store"),
                *headers,
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


async def _receive(receive) -> bytes | None:
    """The body, refused as soon as it is too large whatever Content-Length says.

    None when the client disconnects first: part of a file must not be kept.
    """
    body = bytearray()
    while True:
        message = await receive()
        if message["type"] != "http.request":
            return None
        body += message.get("body", b"")
        if len(body) > MAX_FILE_BYTES:
            raise Refused(413, f"The file is too large. The limit is {MAX_FILE_BYTES} bytes.")
        if not message.get("more_body"):
            return bytes(body)


def _own_connection(function):
    """These run on an MCP thread, outside Django's request cycle."""

    @wraps(function)
    def wrapped(*args):
        close_old_connections()
        try:
            return function(*args)
        finally:
            close_old_connections()

    return wrapped


@_own_connection
def _admit(signed: str) -> tuple[uuid.UUID, int]:
    """Check the URL before reading any of the body."""
    try:
        value = signing.TimestampSigner(salt=_SALT).unsign(signed, max_age=URL_LIFETIME)
    except signing.BadSignature:
        raise _bad_url() from None
    upload = _writable(ThemeUpload.objects.filter(pk=uuid.UUID(hex=value)))
    wait = seconds_to_wait(upload.token_id, "upload-rate")
    if wait:
        raise Refused(
            429, f"Too many uploads. Try again in {wait} seconds.", [(b"retry-after", str(wait).encode())]
        )
    return upload.pk, upload.token_id


@_own_connection
def _store(upload_id: uuid.UUID, content: bytes) -> None:
    with transaction.atomic():
        # Checked again: the token may have been revoked while the file arrived.
        upload = _writable(ThemeUpload.objects.select_for_update(of=("self",)).filter(pk=upload_id))
        others = ThemeUpload.objects.filter(token__user=upload.token.user_id).exclude(pk=upload.pk)
        waiting = others.aggregate(total=Sum("size"))["total"] or 0
        if waiting + len(content) > MAX_TOTAL_BYTES:
            raise Refused(413, "Too much is waiting to be saved. Save the uploads you have into a draft first.")
        upload.content = content
        upload.size = len(content)
        upload.expires_at = timezone.now() + KEEP_FOR
        upload.save(update_fields=["content", "size", "expires_at"])


def _writable(uploads) -> ThemeUpload:
    upload = uploads.select_related("token").defer("content").first()
    if upload is None or upload.claimed or not _is_live(upload):
        raise _bad_url()
    return upload


def _bad_url() -> Refused:
    return Refused(403, "This upload URL is invalid, expired or already used. Ask create_theme_upload for another.")


@_own_connection
def _log(token_id: int, status: int, payload: dict, duration_ms: int) -> None:
    ok = status == 200
    try:
        token = ThemeUpload._meta.get_field("token").related_model.objects.filter(pk=token_id).first()
        McpRequestLog.objects.create(
            method="uploads/put",
            arguments={key: payload[key] for key in ("upload_id", "bytes", "sha256")} if ok else {},
            status=McpRequestLog.OK if ok else McpRequestLog.ERROR,
            http_status=status,
            message=payload["message" if ok else "error"],
            duration_ms=duration_ms,
            token=token,
            client_id=token.client_id if token else "",
        )
    except Exception:  # logging must never break the response
        logger.exception("Failed to log an upload")
