from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from django.contrib.auth import get_user_model
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from blog.models import Post
from mastodon_integration.models import MastodonAccount, MastodonApp, MastodonPost

INSTANCE = "https://social.example"
SCOPES = ["read:accounts", "read:statuses"]


def _make_app(**kwargs):
    return MastodonApp.objects.create(
        instance_url=INSTANCE, client_id="old-id", client_secret="old-secret", **kwargs
    )


def _make_account(app, **kwargs):
    defaults = {"access_token": "old-token", "account_id": "10", "username": "alice@social.example"}
    return MastodonAccount.objects.create(app=app, **{**defaults, **kwargs})


class MastodonConnectTests(TestCase):
    def setUp(self):
        self.client.force_login(
            get_user_model().objects.create_user(username="staff", password="pw", is_staff=True)
        )
        patcher = patch("mastodon_integration.views.Mastodon", autospec=True)
        self.mastodon = patcher.start()
        self.addCleanup(patcher.stop)
        self.mastodon.create_app.return_value = ("new-id", "new-secret")
        api = self.mastodon.return_value
        api.auth_request_url.return_value = f"{INSTANCE}/oauth/authorize?client_id=new-id"
        api.log_in.return_value = "new-token"
        api.me.return_value = {
            "id": 10,
            "username": "alice",
            "display_name": "Alice",
            "avatar": f"{INSTANCE}/alice.jpg",
        }

    def _start(self):
        return self.client.post(reverse("mastodon_oauth_start"), {"instance_url": INSTANCE})

    def test_connects_with_read_only_scopes(self):
        response = self._start()

        self.assertEqual(self.mastodon.create_app.call_args.kwargs["scopes"], SCOPES)
        self.assertEqual(self.mastodon.return_value.auth_request_url.call_args.kwargs["scopes"], SCOPES)
        self.assertTrue(response["Location"].startswith(f"{INSTANCE}/oauth/authorize"))
        state = parse_qs(urlparse(response["Location"]).query)["state"][0]

        response = self.client.get(reverse("mastodon_oauth_callback"), {"code": "abc", "state": state})

        self.assertRedirects(response, reverse("site_admin:mastodon_settings"))
        self.assertEqual(self.mastodon.return_value.log_in.call_args.kwargs["scopes"], SCOPES)
        account = MastodonAccount.get_active()
        self.assertEqual(account.access_token, "new-token")
        self.assertEqual(account.account_id, "10")
        self.assertEqual(account.username, "alice@social.example")
        self.assertEqual(account.display_name, "Alice")
        self.assertEqual(account.avatar_url, f"{INSTANCE}/alice.jpg")
        self.assertEqual(account.app.scopes, "read:accounts read:statuses")

    def test_app_registered_with_other_scopes_is_registered_again(self):
        app = _make_app(scopes="read write")

        self._start()

        self.mastodon.create_app.assert_called_once()
        app.refresh_from_db()
        self.assertEqual((app.client_id, app.client_secret), ("new-id", "new-secret"))
        self.assertEqual(app.scopes, "read:accounts read:statuses")

    def test_app_with_current_scopes_is_reused(self):
        app = _make_app(scopes="read:accounts read:statuses")

        self._start()

        self.mastodon.create_app.assert_not_called()
        app.refresh_from_db()
        self.assertEqual(app.client_id, "old-id")


class MastodonSettingsViewTests(TestCase):
    def setUp(self):
        self.client.force_login(
            get_user_model().objects.create_user(username="staff", password="pw", is_staff=True)
        )

    def test_page_shows_the_account_and_no_polling_controls(self):
        _make_account(_make_app())

        response = self.client.get(reverse("site_admin:mastodon_settings"))

        self.assertContains(response, "alice@social.example")
        self.assertContains(response, reverse("site_admin:mastodon_disconnect"))
        self.assertNotContains(response, "Sync now")
        self.assertNotContains(response, "timeline_channel")

    @patch("mastodon_integration.client.get_client")
    def test_disconnect_revokes_and_keeps_app_and_posts(self, get_client):
        _make_account(_make_app())
        post = Post.objects.create(title="Hello", slug="hello", content="Hi")
        MastodonPost.objects.create(post=post, mastodon_id="1", mastodon_url=f"{INSTANCE}/@alice/1")

        self.client.post(reverse("site_admin:mastodon_disconnect"))

        get_client.return_value.revoke_access_token.assert_called_once_with()
        self.assertFalse(MastodonAccount.objects.exists())
        self.assertTrue(MastodonApp.objects.exists())
        self.assertTrue(MastodonPost.objects.exists())


class DropPollingFieldsMigrationTests(TransactionTestCase):
    before = [("mastodon_integration", "0005_delete_mastodonsyndicationdefault")]
    after = [("mastodon_integration", "0006_drop_polling_fields")]

    def _migrate_to_latest(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

    def test_keeps_rows_and_marks_old_apps_read_write(self):
        self.addCleanup(self._migrate_to_latest)
        executor = MigrationExecutor(connection)
        executor.migrate(self.before)
        old_apps = executor.loader.project_state(self.before).apps
        old_app = old_apps.get_model("mastodon_integration", "MastodonApp").objects.create(
            instance_url=INSTANCE, client_id="id", client_secret="secret"
        )
        channel = old_apps.get_model("microsub", "Channel").objects.create(uid="toots", name="Toots")
        old_apps.get_model("mastodon_integration", "MastodonAccount").objects.create(
            app=old_app,
            access_token="token",
            account_id="10",
            username="alice@social.example",
            timeline_channel=channel,
            last_timeline_id="99",
        )
        old_post = old_apps.get_model("blog", "Post").objects.create(slug="hello", content="Hi")
        old_apps.get_model("mastodon_integration", "MastodonPost").objects.create(
            post=old_post, mastodon_id="1", mastodon_url=f"{INSTANCE}/@alice/1"
        )

        MigrationExecutor(connection).migrate(self.after)

        account = MastodonAccount.get_active()
        self.assertEqual((account.access_token, account.account_id), ("token", "10"))
        self.assertEqual(account.username, "alice@social.example")
        self.assertEqual(account.app.client_secret, "secret")
        self.assertEqual(account.app.scopes, "read write")
        self.assertEqual(MastodonPost.objects.get().mastodon_id, "1")
