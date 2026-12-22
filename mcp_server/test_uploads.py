"""PUT /mcp/uploads/<signed id>, and what the theme tools do with the files."""
import asyncio
import hashlib
from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from indieauth.tokens import mint_personal_token

from . import uploads
from .models import McpRequestLog, ThemeUpload
from .tasks import delete_expired_theme_uploads
from .tests import mcp_request
from .tools import ToolError


@override_settings(MCP_ENABLED=True, MCP_RATE_LIMIT=60)
class ThemeUploadTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user(username="owner", password="pw")
        self.token = self.mint(self.user)

    def mint(self, user, scopes=("themes",)):
        return mint_personal_token(user, name="test", scopes=scopes, me="http://testserver/")[0]

    def put(self, path, content=b"body{}", method="PUT", **headers):
        return mcp_request(method, body=content, headers=headers, path=path)

    def claim(self, *ids, token=None):
        with uploads.claim(token or self.token, [str(key) for key in ids]) as contents:
            return list(contents.values())

    def test_a_file_arrives_and_is_used_once(self):
        content = bytes(range(256)) * 10
        upload, path = uploads.create(self.token)

        response = self.put(path, content)

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["upload_id"], str(upload.pk))
        self.assertEqual(response.json()["bytes"], len(content))
        self.assertEqual(response.json()["sha256"], hashlib.sha256(content).hexdigest())
        self.assertEqual(response["cache-control"], "no-store")
        self.assertNotIn("set-cookie", response)
        self.assertEqual(self.claim(upload.pk), [content])
        self.assertFalse(ThemeUpload.objects.exists())
        with self.assertRaisesMessage(ToolError, "already used"):
            self.claim(upload.pk)
        self.assertEqual(self.put(path).status_code, 403)
        log = McpRequestLog.objects.get()
        self.assertEqual((log.method, log.status, log.token), ("uploads/put", "ok", self.token))
        self.assertNotIn(path, str(log.arguments) + log.message)

    def test_a_file_can_be_sent_again_until_it_is_used(self):
        upload, path = uploads.create(self.token)
        self.put(path, b"one")
        self.put(path, b"two")

        self.assertEqual(self.claim(upload.pk), [b"two"])

    def test_a_failed_save_keeps_the_files(self):
        upload, path = uploads.create(self.token)
        self.put(path)

        with self.assertRaises(RuntimeError), uploads.claim(self.token, [str(upload.pk)]):
            with self.assertRaisesMessage(ToolError, "already used"):  # not twice at once either
                self.claim(upload.pk)
            self.assertEqual(self.put(path).status_code, 403)
            raise RuntimeError

        self.assertEqual(self.claim(upload.pk), [b"body{}"])

    def test_bad_urls_are_refused_without_reading_the_file(self):
        upload, path = uploads.create(self.token)
        read_only = uploads.create(self.mint(self.user, ("read",)))[1]
        for bad in (uploads.PATH, uploads.PATH + "x", uploads.PATH + upload.pk.hex, path + "x", read_only):
            with self.subTest(path=bad):
                self.assertEqual(self.put(bad).status_code, 403)
        with mock.patch("django.core.signing.time.time", return_value=timezone.now().timestamp() + 601):
            self.assertEqual(self.put(path).status_code, 403)
        for method in ("GET", "POST", "DELETE"):
            response = self.put(path, method=method)
            self.assertEqual((response.status_code, response["allow"]), (405, "PUT"))

        async def receive():
            raise AssertionError("read the body")

        self.assertEqual(self.run_app(uploads.PATH + "x", receive), 403)
        upload.refresh_from_db()
        self.assertIsNone(upload.content)

    def test_revoking_the_token_ends_its_uploads(self):
        waiting, path = uploads.create(self.token)
        self.put(path)
        _, unused = uploads.create(self.token)

        self.token.revoke()

        self.assertEqual(self.put(unused).status_code, 403)
        other = self.mint(self.user)
        with self.assertRaisesMessage(ToolError, "expired"):
            self.claim(waiting.pk, token=other)

    def test_a_token_revoked_while_the_file_arrives(self):
        upload, path = uploads.create(self.token)
        messages = iter([(b"a", True), (b"b", False)])

        async def receive():
            body, more = next(messages)
            if not more:
                await asyncio.to_thread(self.token.revoke)
            return {"type": "http.request", "body": body, "more_body": more}

        self.assertEqual(self.run_app(path, receive), 403)
        upload.refresh_from_db()
        self.assertIsNone(upload.content)

    def test_only_the_same_user_and_client_can_use_a_file(self):
        upload, path = uploads.create(self.token)
        self.put(path)
        stranger = self.mint(get_user_model().objects.create_user(username="other", password="pw"))
        other_client = self.mint(self.user)
        type(other_client).objects.filter(pk=other_client.pk).update(client_id="https://client.example/")
        other_client.refresh_from_db()

        for token in (stranger, other_client):
            with self.assertRaisesMessage(ToolError, "unknown"):
                self.claim(upload.pk, token=token)
        self.assertEqual(self.claim(upload.pk, token=self.mint(self.user)), [b"body{}"])

    def run_app(self, path, receive):
        sent = []

        async def send(message):
            sent.append(message)

        asyncio.run(uploads.app({"type": "http", "method": "PUT", "path": path}, receive, send))
        return sent[0]["status"] if sent else None

    def test_the_limit_stops_a_stream_that_never_says_how_long_it_is(self):
        upload, path = uploads.create(self.token)
        chunks = 0

        async def receive():
            nonlocal chunks
            chunks += 1
            return {"type": "http.request", "body": b"x" * 10, "more_body": True}

        with mock.patch.object(uploads, "MAX_FILE_BYTES", 95):
            self.assertEqual(self.run_app(path, receive), 413)
        self.assertEqual(chunks, 10)
        with mock.patch.object(uploads, "MAX_FILE_BYTES", 5):
            self.assertEqual(self.put(path, b"12345").status_code, 200)
            self.assertEqual(self.put(path, b"123456").status_code, 413)
        self.assertEqual(self.claim(upload.pk), [b"12345"])

    def test_a_dropped_connection_and_a_stalled_one_store_nothing(self):
        upload, path = uploads.create(self.token)
        messages = iter([{"type": "http.request", "body": b"half", "more_body": True}, {"type": "http.disconnect"}])

        async def dropped():
            return next(messages)

        async def stalled():
            await asyncio.sleep(10)

        self.assertIsNone(self.run_app(path, dropped))
        with mock.patch.object(uploads, "RECEIVE_SECONDS", 0.05):
            self.assertEqual(self.run_app(path, stalled), 408)
        with self.assertRaisesMessage(ToolError, "Nothing has been sent"):
            self.claim(upload.pk)

    def test_what_may_wait_is_limited(self):
        _, first = uploads.create(self.token)
        _, second = uploads.create(self.token)
        with mock.patch.object(uploads, "MAX_TOTAL_BYTES", 10):
            self.assertEqual(self.put(first, b"x" * 6).status_code, 200)
            self.assertEqual(self.put(second, b"x" * 6).status_code, 413)
        with mock.patch.object(uploads, "MAX_FILES", 2), self.assertRaisesMessage(ToolError, "already waiting"):
            uploads.create(self.token)

    def test_the_rate_limit_is_separate_from_tool_calls(self):
        _, path = uploads.create(self.token)
        with override_settings(MCP_RATE_LIMIT=1):
            self.assertEqual(self.put(path).status_code, 200)
            response = self.put(path)

        self.assertEqual(response.status_code, 429)
        self.assertGreater(int(response["retry-after"]), 0)

    def test_expired_files_are_unusable_and_then_deleted(self):
        upload, path = uploads.create(self.token)
        self.put(path)
        ThemeUpload.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        with self.assertRaisesMessage(ToolError, "expired"):
            self.claim(upload.pk)

        self.assertEqual(delete_expired_theme_uploads(), 1)

        self.assertFalse(ThemeUpload.objects.exists())
        entry = settings.CELERY_BEAT_SCHEDULE["delete-expired-theme-uploads"]
        self.assertEqual(entry["task"], delete_expired_theme_uploads.name)

    def test_nothing_is_served_with_mcp_off(self):
        _, path = uploads.create(self.token)
        with override_settings(MCP_ENABLED=False):
            self.assertEqual(self.put(path).status_code, 404)
