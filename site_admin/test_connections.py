from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from blog import services
from collectors.models import CollectorState, HiddenRepo
from core.models import RequestErrorLog
from indieauth.models import IndieAuthAccessToken, IndieAuthClient, IndieAuthConsent, IndieAuthRefreshToken
from mcp_server.models import McpRequestLog
from micropub.models import Webmention
from projects.models import Project

APP = "https://app.example/"


class ConnectionTestCase(TestCase):
    def setUp(self):
        self.staff = get_user_model().objects.create_user("editor", password="x", is_staff=True)
        self.client.force_login(self.staff)

    def get(self, name, *args, **params):
        return self.client.get(reverse(f"site_admin:{name}", args=args), params)

    def act(self, name, *args, **data):
        return self.client.post(
            reverse(f"site_admin:{name}", args=args), data, headers={"Accept": "application/json"}
        )


class OverviewTests(ConnectionTestCase):
    def test_needs_staff(self):
        self.client.logout()
        for name in ("connections", "webmention_list", "app_list", "agent_log", "request_log", "strava_settings"):
            self.assertEqual(self.get(name).status_code, 302, name)

    def test_a_new_site_offers_what_it_could_connect(self):
        response = self.get("connections")
        self.assertEqual([source["name"] for source in response.context["sources"]], ["Webmentions"])
        self.assertContains(response, "GITHUB_WEBHOOK_SECRET")
        self.assertContains(response, "Nothing is broken.")

    @override_settings(GITHUB_WEBHOOK_SECRET="hush-hush")
    def test_shows_problems_but_no_secrets(self):
        CollectorState.objects.create(name="github-webhook", last_error="<b>Down</b>", last_error_at=timezone.now())
        HiddenRepo.objects.create(project=Project.objects.create(name="App", is_public=True))
        HiddenRepo.objects.create(project=Project.objects.create(name="Settled"))
        response = self.get("connections")
        for text in ("GitHub isn't working", "&lt;b&gt;Down&lt;/b&gt;", "App</a>'s repo went private"):
            self.assertContains(response, text)
        self.assertNotContains(response, "hush-hush")
        self.assertNotContains(response, "Settled")
        self.assertNotContains(response, "Nothing is broken.")

    def test_what_agents_changed(self):
        actor = services.Actor(source="mcp")
        post = services.create_post(actor, kind="note", name="Soup", content="old", slug="soup", status="draft")
        services.update_post(actor, post, replace={"content": ["new"]})
        for message in ("Updated Soup. It is public.", "Nothing changed yet. This would publish."):
            McpRequestLog.objects.create(tool="upsert_project", status="ok", http_status=200, message=message)
        McpRequestLog.objects.create(tool="get_site", status="ok", http_status=200, message="Read")
        changes = self.get("connections").context["changes"]
        self.assertEqual({(row["text"], bool(row.get("undo"))) for row in changes}, {
            ("Updated Soup", False), ("Edited", True), ("Wrote", False),
        })
        undo = next(row for row in changes if row.get("undo"))
        self.act("post_go_back", "soup", undo["revision"].pk)
        post.refresh_from_db()
        self.assertEqual(post.content, "old")

    @mock.patch("site_admin.connection_views.reconcile_strava_activities.delay")
    @mock.patch("site_admin.connection_views.collect_social.delay")
    def test_check_now(self, social, strava):
        self.assertEqual(self.act("check_now").status_code, 200)
        social.assert_called_once()
        strava.assert_called_once()


class WebmentionTests(ConnectionTestCase):
    def mention(self, n, **fields):
        return Webmention.objects.create(source=f"https://a.test/{n}", target=f"https://b.test/{n}", **fields)

    def test_lists_both_ways(self):
        incoming = self.mention(1)
        late = self.mention(2, is_incoming=False, status="timed_out")
        self.mention(3, is_incoming=False, status="pending")
        self.assertEqual(list(self.get("webmention_list").context["page"]), [incoming])
        self.assertEqual(list(self.get("webmention_list", show="timed_out").context["page"]), [late])
        response = self.get("webmention_list", show="outgoing")
        self.assertEqual(len(response.context["page"]), 2)
        self.assertContains(response, "delivered")

    @mock.patch("micropub.webmention._send_webmention_request", return_value=("accepted", ""))
    @mock.patch("site_admin.connection_views.resend_webmention_task.apply_async")
    def test_retry_only_what_timed_out(self, queue, _send):
        late = self.mention(1, is_incoming=False, status="timed_out")
        done = self.mention(2, is_incoming=False, status="rejected")
        self.act("webmention_retry")
        self.assertEqual([call.args[0] for call in queue.call_args_list], [[late.pk]])

        from micropub.tasks import resend_webmention_task

        for mention in (late, done):
            resend_webmention_task(mention.pk)
            mention.refresh_from_db()
        self.assertEqual((late.status, done.status), ("accepted", "rejected"))

    def test_delete_only_what_is_not_shown(self):
        shown, kept_off = self.mention(1, status="accepted"), self.mention(2, status="rejected")
        self.assertEqual(self.act("webmention_delete", shown.pk).status_code, 400)
        self.assertEqual(self.act("webmention_delete", kept_off.pk).status_code, 200)
        self.assertEqual(list(Webmention.objects.all()), [shown])

    @mock.patch("micropub.webmention._send_webmention_request", return_value=("accepted", ""))
    def test_sending_the_same_one_twice_does_not_fail(self, _send):
        data = {"source": "https://a.test/", "target": "https://b.test/", "mention_type": "mention"}
        for _ in range(2):
            self.assertEqual(self.act("webmention_list", **data).json()["text"], "They got it.")
        self.assertEqual(Webmention.objects.count(), 1)


class AppTests(ConnectionTestCase):
    def token(self, client_id=APP, *, days=7, used=0, **fields):
        now = timezone.now()
        return IndieAuthAccessToken.objects.create(
            token_hash=f"{IndieAuthAccessToken.objects.count():064d}", client_id=client_id, me="https://me.test/",
            user=self.staff, expires_at=now + timedelta(days=days), last_used_at=now - timedelta(days=used),
            **{"scope": "read create", **fields},
        )

    def test_only_apps_that_can_get_in_are_shown(self):
        client = IndieAuthClient.objects.create(client_id=APP, name="Example App")
        self.token()
        self.token("https://gone.test/", days=-1)
        refreshing = self.token("https://refreshing.test/", days=-1)
        IndieAuthRefreshToken.objects.create(
            token_hash="r", access_token=refreshing, expires_at=timezone.now() + timedelta(days=1)
        )
        response = self.get("connections")
        self.assertEqual({app["name"] for app in response.context["apps"]}, {"Example App", "refreshing.test"})
        self.assertContains(response, "Can read and publish")
        self.assertContains(self.get("app_edit", client.pk), "Can read and publish")

    def test_removing_unused_apps(self):
        kept, old = self.token(), self.token("https://old.test/", used=100)
        script = self.token(IndieAuthAccessToken.PERSONAL_CLIENT_ID, used=100, name="Script")
        recent_script = self.token(IndieAuthAccessToken.PERSONAL_CLIENT_ID, name="Bridge")
        IndieAuthConsent.objects.create(user=self.staff, client_id="https://remembered.test/", scope="read")
        IndieAuthConsent.objects.update(created_at=timezone.now() - timedelta(days=200))
        self.assertEqual(len(self.get("connections").context["unused_apps"]), 3)
        self.act("apps_remove_unused")
        for token, revoked in ((kept, False), (old, True), (script, True), (recent_script, False)):
            token.refresh_from_db()
            self.assertEqual(token.is_revoked, revoked)
        self.assertFalse(IndieAuthConsent.objects.exists())

    def test_removing_one_ends_every_way_in(self):
        client = IndieAuthClient.objects.create(client_id=APP)
        token = self.token()
        IndieAuthConsent.objects.create(user=self.staff, client_id=APP, scope="read")
        self.act("app_remove", client.pk)
        token.refresh_from_db()
        self.assertTrue(token.is_revoked)
        self.assertFalse(IndieAuthConsent.objects.exists() or IndieAuthClient.objects.exists())


class LogTests(ConnectionTestCase):
    def test_agent_log(self):
        McpRequestLog.objects.create(tool="get_site", status="ok", http_status=200, message="Read it")
        failed = McpRequestLog.objects.create(
            tool="create_post", status="tool_error", http_status=200, message="Needs a kind", arguments={"title": "Soup"}
        )
        response = self.get("agent_log", status="tool_error", tool="create_post")
        self.assertEqual([row["log"] for row in response.context["rows"]], [failed])
        self.assertContains(response, "&quot;title&quot;: &quot;Soup&quot;")

    def test_request_log(self):
        def log(source, **fields):
            return RequestErrorLog.objects.create(source=source, method="POST", path="/x", status_code=400, **fields)

        posting, _signing_in = log("micropub", request_body="soup"), log("indieauth", error="invalid_token")
        self.assertEqual([r["log"] for r in self.get("request_log", source="micropub").context["rows"]], [posting])
        self.assertEqual([r["log"] for r in self.get("request_log", q="soup").context["rows"]], [posting])
        self.assertContains(self.get("request_log"), "invalid_token")
