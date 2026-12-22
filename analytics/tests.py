import json
from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.db import IntegrityError, OperationalError
from django.test import TestCase
from django.utils import timezone

from blog.models import Post, Tag
from analytics.models import UserAgentBotRule, UserAgentFalsePositive, UserAgentIgnore, Visit
from analytics.tasks import purge_old_visits, record_visit
from core.models import Redirect, SiteConfiguration


MICROPUB_URL = "/micropub"


def _record_visit(**overrides):
    kwargs = {
        "session_key": "session",
        "user_id": None,
        "ip": "203.0.113.5",
        "user_agent": "",
        "path": "/",
        "referrer": "",
        "duration": 0,
        "response_status_code": 200,
    }
    record_visit(**{**kwargs, **overrides})


class RecordVisitTests(TestCase):
    @patch("analytics.tasks.lookup_user_agent.delay")
    def test_invalid_stored_pattern_still_records_the_visit(self, _lookup):
        UserAgentBotRule.objects.create(enabled=True, pattern="(")
        _record_visit(ip=None, user_agent="AnyAgent/1.0")
        self.assertFalse(Visit.objects.get().is_suspected_bot)

    @patch("analytics.utils.requests.get")
    def test_unexpected_geolocation_body_still_records_the_visit(self, get):
        get.return_value.json.return_value = []
        _record_visit()
        self.assertEqual(Visit.objects.get().country, "")

    @patch("analytics.utils.requests.get")
    def test_rate_limited_geolocation_still_records_the_visit(self, get):
        get.return_value.json.return_value = {"error": True, "reason": "RateLimited"}
        _record_visit()
        visit = Visit.objects.get()
        self.assertEqual((visit.country, visit.region, visit.city), ("", "", ""))


class AnalyticsMiddlewareTests(TestCase):
    @patch(
        "django.contrib.sessions.backends.db.SessionStore.save",
        side_effect=OperationalError("database unavailable"),
    )
    def test_session_save_failure_does_not_break_the_page(self, _save):
        with self.assertLogs("analytics.middleware", level="ERROR"):
            response = self.client.get("/robots.txt")
        self.assertEqual(response.status_code, 200)

    @patch("analytics.tasks.record_visit.delay")
    def test_redirects_are_not_visits(self, record):
        Redirect.objects.create(from_path="/old/", to_path="/robots.txt")
        with self.assertNoLogs("analytics.middleware"):
            # One made before there is a user, and one from a view.
            self.assertEqual(self.client.get("/old/").status_code, 307)
            self.assertEqual(self.client.get("/blog/tag/").status_code, 404)
            Tag.objects.create(tag="news")
            self.assertEqual(self.client.get("/blog/tag/news").status_code, 301)
        self.assertEqual([call.kwargs["path"] for call in record.call_args_list], ["/blog/tag/"])

    @patch("analytics.tasks.record_visit.delay")
    def test_a_refusal_before_there_is_a_user_is_recorded(self, record):
        with self.assertNoLogs("analytics.middleware"):
            self.assertEqual(self.client.get("/", headers={"host": "evil.example"}).status_code, 400)
        self.assertIsNone(record.call_args.kwargs["user_id"])

    @patch("analytics.models.Visit.objects.create", side_effect=IntegrityError)
    @patch("micropub.views._authorized", return_value=(True, ["update"]))
    def test_db_error_does_not_break_request_transaction(self, _authorized, _visit_create):
        post = Post.objects.create(title="Tags", slug="page-5", content="hi")
        post.tags.add(Tag.objects.create(tag="existing"))

        payload = {
            "action": "update",
            "url": "https://example.com/blog/post/page-5/",
            "add": {"category": ["added"]},
            "delete": {"category": ["existing"]},
        }

        response = self.client.post(
            MICROPUB_URL,
            data=json.dumps(payload),
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer token",
        )

        self.assertEqual(response.status_code, 204)
        self.assertSetEqual(set(post.tags.values_list("tag", flat=True)), {"added"})

    @patch("analytics.models.Visit.objects.create")
    @patch("analytics.tasks.lookup_user_agent.delay")
    def test_user_agent_lookup_is_enqueued_off_thread(self, enqueue_lookup, create_visit):
        user_agent = "Test User Agent"
        create_visit.return_value.id = 123
        create_visit.return_value.user_agent = user_agent

        response = self.client.get("/missing-path/", HTTP_USER_AGENT=user_agent)

        self.assertEqual(response.status_code, 404)
        enqueue_lookup.assert_called_once()
        self.assertEqual(enqueue_lookup.call_args[0], (123, user_agent))
        create_visit.assert_called_once()

    @patch("analytics.models.Visit.objects.create")
    @patch("analytics.tasks.lookup_user_agent.delay")
    def test_matching_user_agent_is_flagged_when_rule_enabled(self, enqueue_lookup, create_visit):
        UserAgentBotRule.objects.create(enabled=True, pattern=r"(?i)bot")
        create_visit.return_value.id = 123
        create_visit.return_value.user_agent = "AuditBot/1.0"

        response = self.client.get("/missing-path/", HTTP_USER_AGENT="AuditBot/1.0")

        self.assertEqual(response.status_code, 404)
        create_visit.assert_called_once()
        self.assertTrue(create_visit.call_args.kwargs["is_suspected_bot"])
        self.assertIsNotNone(
            create_visit.call_args.kwargs["suspected_bot_pattern_version"]
        )
        enqueue_lookup.assert_called_once()

    @patch("analytics.models.Visit.objects.create")
    @patch("analytics.tasks.lookup_user_agent.delay")
    def test_matching_user_agent_is_not_flagged_if_false_positive(
        self, enqueue_lookup, create_visit
    ):
        UserAgentBotRule.objects.create(enabled=True, pattern=r"(?i)bot")
        UserAgentFalsePositive.objects.create(user_agent="AuditBot/1.0")
        create_visit.return_value.id = 123
        create_visit.return_value.user_agent = "AuditBot/1.0"

        response = self.client.get("/missing-path/", HTTP_USER_AGENT="AuditBot/1.0")

        self.assertEqual(response.status_code, 404)
        create_visit.assert_called_once()
        self.assertFalse(create_visit.call_args.kwargs["is_suspected_bot"])
        self.assertIsNone(create_visit.call_args.kwargs["suspected_bot_pattern_version"])
        enqueue_lookup.assert_called_once()

    def test_ignored_user_agent_still_skips_visit(self):
        UserAgentBotRule.objects.create(enabled=True, pattern=r"(?i)bot")
        UserAgentIgnore.objects.create(user_agent="AuditBot/1.0")

        response = self.client.get("/missing-path/", HTTP_USER_AGENT="AuditBot/1.0")

        self.assertEqual(response.status_code, 404)
        self.assertFalse(Visit.objects.filter(user_agent="AuditBot/1.0").exists())


class PurgeOldVisitsTests(TestCase):
    def _visit(self, path, age):
        visit = Visit.objects.create(path=path)
        Visit.objects.filter(pk=visit.pk).update(started_at=timezone.now() - age)
        return visit

    def _set_retention(self, days):
        config = SiteConfiguration.get_solo()
        config.analytics_retention_days = days
        config.save()

    def test_default_retention_is_90_days(self):
        self.assertEqual(SiteConfiguration.get_solo().analytics_retention_days, 90)

    def test_old_visits_deleted_and_recent_kept(self):
        self._set_retention(30)
        self._visit("/old/", timedelta(days=31))
        recent = self._visit("/recent/", timedelta(days=29))

        deleted = purge_old_visits()

        self.assertEqual(deleted, 1)
        self.assertEqual(list(Visit.objects.values_list("pk", flat=True)), [recent.pk])

    def test_zero_retention_keeps_everything(self):
        self._set_retention(0)
        self._visit("/ancient/", timedelta(days=3650))
        self._visit("/recent/", timedelta(days=1))

        deleted = purge_old_visits()

        self.assertEqual(deleted, 0)
        self.assertEqual(Visit.objects.count(), 2)

    def test_boundary_visit_just_inside_window_is_kept(self):
        self._set_retention(30)
        self._visit("/inside/", timedelta(days=30) - timedelta(minutes=1))
        self._visit("/outside/", timedelta(days=30) + timedelta(minutes=1))

        purge_old_visits()

        self.assertEqual(list(Visit.objects.values_list("path", flat=True)), ["/inside/"])

    def test_task_is_scheduled_daily(self):
        scheduled = settings.CELERY_BEAT_SCHEDULE["purge-old-visits"]
        self.assertEqual(scheduled["task"], "analytics.tasks.purge_old_visits")
        self.assertEqual(scheduled["schedule"], 86400)
