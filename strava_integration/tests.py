from datetime import date, datetime, timedelta, timezone as dt_timezone
from io import StringIO
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from blog.models import Post
from collectors.models import CollectorState
from core.models import SiteConfiguration
from files.gpx import anonymize_gpx, GpxAnonymizeOptions
from strava_integration import stats
from strava_integration.client import StravaAPIError
from strava_integration.gpx import streams_to_gpx
from strava_integration.importer import (
    _activity_summary,
    _build_mf2,
    delete_activity,
    import_activity,
    update_activity,
)
from strava_integration.models import StravaAccount, StravaActivity
from strava_integration.tasks import handle_strava_webhook_event, reconcile_strava_activities


def _make_account(**overrides):
    defaults = {
        "athlete_id": "42",
        "access_token": "access-token",
        "refresh_token": "refresh-token",
        "expires_at": timezone.now() + timedelta(hours=6),
        "username": "alice",
        "firstname": "Alice",
        "lastname": "Athlete",
    }
    defaults.update(overrides)
    return StravaAccount.objects.create(**defaults)


def _activity_payload(**overrides):
    payload = {
        "id": 1001,
        "name": "Morning Run",
        "description": "Felt good.",
        "type": "Run",
        "sport_type": "Run",
        "start_date": "2026-01-15T08:00:00Z",
        "private": False,
    }
    payload.update(overrides)
    return payload


class StreamsToGpxTests(TestCase):
    def test_produces_parseable_gpx_accepted_by_anonymize_gpx(self):
        latlng = [[45.0, -122.0], [45.001, -122.001], [45.002, -122.002]]
        altitude = [10.0, 12.0, 15.0]
        time_stream = [0, 5, 10]
        start_date = timezone.now()

        gpx_bytes = streams_to_gpx(latlng, altitude, time_stream, start_date, name="Test Track")

        # Should round-trip through the existing anonymizer without error.
        result = anonymize_gpx(gpx_bytes, GpxAnonymizeOptions(trim_enabled=False))
        self.assertIn(b"trkpt", result)

    def test_raises_without_latlng(self):
        with self.assertRaises(ValueError):
            streams_to_gpx([], None, None, timezone.now())


class ActivitySummaryTests(TestCase):
    def test_imperial_summary_formats_distance_duration_pace_elevation(self):
        activity = _activity_payload(
            sport_type="Run",
            distance=8368.6,  # ~5.2 mi
            moving_time=2531,  # 42:11
            total_elevation_gain=95.1,  # ~312 ft
        )
        summary = _activity_summary(activity, units=SiteConfiguration.ACTIVITY_UNITS_IMPERIAL)
        self.assertEqual(summary, "Ran 5.2 mi in 42:11 (8:07/mi pace), 312 ft elevation gain.")

    def test_metric_summary_formats_distance_duration_pace_elevation(self):
        activity = _activity_payload(
            sport_type="Ride",
            distance=20000,  # 20 km
            moving_time=3600,  # 1:00:00
            total_elevation_gain=150,
        )
        summary = _activity_summary(activity, units=SiteConfiguration.ACTIVITY_UNITS_METRIC)
        self.assertEqual(summary, "Rode 20.0 km in 1:00:00 (3:00/km pace), 150 m elevation gain.")

    def test_no_distance_or_elevation_falls_back_to_verb_only(self):
        activity = _activity_payload(sport_type="Workout", distance=0, moving_time=0, total_elevation_gain=0)
        summary = _activity_summary(activity, units=SiteConfiguration.ACTIVITY_UNITS_IMPERIAL)
        self.assertEqual(summary, "Did a Workout.")

    def test_unknown_sport_type_still_produces_a_sentence(self):
        activity = _activity_payload(sport_type="Velomobile", distance=0, moving_time=0, total_elevation_gain=0)
        summary = _activity_summary(activity, units=SiteConfiguration.ACTIVITY_UNITS_IMPERIAL)
        self.assertEqual(summary, "Did a Velomobile.")


class BuildMf2Tests(TestCase):
    def test_includes_extended_properties(self):
        activity = _activity_payload(
            distance=8368.6,
            moving_time=2531,
            elapsed_time=2600,
            total_elevation_gain=95.1,
            average_speed=3.3,
            max_speed=4.1,
            has_heartrate=True,
            average_heartrate=152.3,
            max_heartrate=178,
            start_latlng=[45.0, -122.0],
            end_latlng=[45.01, -122.01],
            kudos_count=7,
        )
        mf2 = _build_mf2(activity, track_url="")
        properties = mf2["activity"][0]["properties"]

        self.assertEqual(properties["x-distance"], ["8368.6"])
        self.assertEqual(properties["x-moving-time"], ["2531"])
        self.assertEqual(properties["x-elapsed-time"], ["2600"])
        self.assertEqual(properties["x-total-elevation-gain"], ["95.1"])
        self.assertEqual(properties["x-average-speed"], ["3.3"])
        self.assertEqual(properties["x-max-speed"], ["4.1"])
        self.assertEqual(properties["x-average-heartrate"], ["152.3"])
        self.assertEqual(properties["x-max-heartrate"], ["178"])
        self.assertEqual(properties["x-start-latlng"], ["45.0,-122.0"])
        self.assertEqual(properties["x-end-latlng"], ["45.01,-122.01"])
        self.assertEqual(properties["x-kudos-count"], ["7"])

    def test_omits_heartrate_when_has_heartrate_false(self):
        activity = _activity_payload(
            distance=1000,
            has_heartrate=False,
            average_heartrate=150,
            max_heartrate=170,
        )
        mf2 = _build_mf2(activity, track_url="")
        properties = mf2["activity"][0]["properties"]

        self.assertNotIn("x-average-heartrate", properties)
        self.assertNotIn("x-max-heartrate", properties)

    def test_omits_fields_absent_from_activity(self):
        activity = _activity_payload()  # no distance/elevation/etc.
        mf2 = _build_mf2(activity, track_url="")
        properties = mf2["activity"][0]["properties"]

        for key in (
            "x-distance", "x-moving-time", "x-elapsed-time", "x-total-elevation-gain",
            "x-average-speed", "x-max-speed", "x-average-heartrate", "x-max-heartrate",
            "x-start-latlng", "x-end-latlng", "x-kudos-count",
        ):
            self.assertNotIn(key, properties)


class ImportActivityTests(TestCase):
    def setUp(self):
        self.account = _make_account()

    @patch("strava_integration.importer.client.list_activity_photos")
    @patch("strava_integration.importer.client.get_activity_streams")
    @patch("strava_integration.importer.client.get_activity")
    def test_creates_activity_post(self, mock_get_activity, mock_streams, mock_photos):
        mock_get_activity.return_value = _activity_payload()
        mock_streams.return_value = {}
        mock_photos.return_value = []

        post = import_activity(self.account, 1001)

        self.assertIsNotNone(post)
        self.assertEqual(post.kind, Post.ACTIVITY)
        self.assertEqual(post.title, "Morning Run")
        self.assertEqual(post.content, "Felt good.")
        self.assertTrue(StravaActivity.objects.filter(strava_activity_id="1001").exists())

    @patch("strava_integration.importer.client.list_activity_photos")
    @patch("strava_integration.importer.client.get_activity_streams")
    @patch("strava_integration.importer.client.get_activity")
    def test_generates_content_summary_when_description_missing(self, mock_get_activity, mock_streams, mock_photos):
        mock_get_activity.return_value = _activity_payload(
            description="",
            sport_type="Run",
            distance=8368.6,
            moving_time=2531,
            total_elevation_gain=95.1,
        )
        mock_streams.return_value = {}
        mock_photos.return_value = []

        post = import_activity(self.account, 1001)

        self.assertEqual(post.content, "Ran 5.2 mi in 42:11 (8:07/mi pace), 312 ft elevation gain.")

    @patch("strava_integration.importer.client.list_activity_photos")
    @patch("strava_integration.importer.client.get_activity_streams")
    @patch("strava_integration.importer.client.get_activity")
    def test_content_summary_respects_metric_site_setting(self, mock_get_activity, mock_streams, mock_photos):
        config = SiteConfiguration.get_solo()
        config.activity_units = SiteConfiguration.ACTIVITY_UNITS_METRIC
        config.save(update_fields=["activity_units"])

        mock_get_activity.return_value = _activity_payload(
            description="",
            sport_type="Ride",
            distance=20000,
            moving_time=3600,
            total_elevation_gain=150,
        )
        mock_streams.return_value = {}
        mock_photos.return_value = []

        post = import_activity(self.account, 1001)

        self.assertEqual(post.content, "Rode 20.0 km in 1:00:00 (3:00/km pace), 150 m elevation gain.")

    @patch("strava_integration.importer.client.list_activity_photos")
    @patch("strava_integration.importer.client.get_activity_streams")
    @patch("strava_integration.importer.client.get_activity")
    def test_idempotent_second_import_is_a_noop(self, mock_get_activity, mock_streams, mock_photos):
        mock_get_activity.return_value = _activity_payload()
        mock_streams.return_value = {}
        mock_photos.return_value = []

        first = import_activity(self.account, 1001)
        second = import_activity(self.account, 1001)

        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertEqual(StravaActivity.objects.filter(strava_activity_id="1001").count(), 1)
        self.assertEqual(Post.objects.filter(kind=Post.ACTIVITY).count(), 1)

    @patch("strava_integration.importer.client.get_activity")
    def test_private_activity_skipped_when_flagged(self, mock_get_activity):
        mock_get_activity.return_value = _activity_payload(private=True)

        post = import_activity(self.account, 1001, skip_if_private=True)

        self.assertIsNone(post)
        self.assertFalse(StravaActivity.objects.exists())

    @patch("strava_integration.importer.client.list_activity_photos")
    @patch("strava_integration.importer.client.get_activity_streams")
    @patch("strava_integration.importer.client.get_activity")
    def test_private_activity_imported_when_not_skipped(self, mock_get_activity, mock_streams, mock_photos):
        mock_get_activity.return_value = _activity_payload(private=True)
        mock_streams.return_value = {}
        mock_photos.return_value = []

        post = import_activity(self.account, 1001, skip_if_private=False)

        self.assertIsNotNone(post)

    @patch("strava_integration.importer.client.list_activity_photos")
    @patch("strava_integration.importer.client.get_activity_streams")
    @patch("strava_integration.importer.client.get_activity")
    def test_gpx_attached_when_latlng_stream_present(self, mock_get_activity, mock_streams, mock_photos):
        mock_get_activity.return_value = _activity_payload()
        mock_streams.return_value = {
            "latlng": {"data": [[45.0, -122.0], [45.001, -122.001]]},
            "altitude": {"data": [10.0, 11.0]},
            "time": {"data": [0, 5]},
        }
        mock_photos.return_value = []

        post = import_activity(self.account, 1001)

        self.assertIsNotNone(post.gpx_attachment)
        self.assertIn("activity", post.mf2)
        track_values = post.mf2["activity"][0]["properties"]["track"]
        self.assertTrue(track_values[0])


def _photo(unique_id, url="https://example.com/photo-2000.jpg"):
    return {"unique_id": unique_id, "urls": {"2000": url}}


class UpdateActivityTests(TestCase):
    def setUp(self):
        self.account = _make_account()
        with patch("strava_integration.importer.client.list_activity_photos", return_value=[]), \
             patch("strava_integration.importer.client.get_activity_streams", return_value={}), \
             patch("strava_integration.importer.client.get_activity", return_value=_activity_payload()):
            self.post = import_activity(self.account, 1001)
        self.link = StravaActivity.objects.get(strava_activity_id="1001")

    @patch("strava_integration.importer.client.list_activity_photos")
    @patch("strava_integration.importer.client.get_activity")
    def test_refreshes_title_and_content(self, mock_get_activity, mock_photos):
        mock_get_activity.return_value = _activity_payload(
            name="Evening Run (renamed)", description="Actually felt rough."
        )
        mock_photos.return_value = []

        updated = update_activity(self.account, 1001)

        self.post.refresh_from_db()
        self.assertEqual(updated.id, self.post.id)
        self.assertEqual(self.post.title, "Evening Run (renamed)")
        self.assertEqual(self.post.content, "Actually felt rough.")
        self.assertFalse(self.post.deleted)

    @patch("strava_integration.importer.client.list_activity_photos")
    @patch("strava_integration.importer.client.get_activity")
    def test_syncs_only_new_photos(self, mock_get_activity, mock_photos):
        mock_get_activity.return_value = _activity_payload()
        mock_photos.return_value = [_photo("photo-a"), _photo("photo-b")]

        with patch("strava_integration.tasks.download_strava_photo.delay") as mock_download, \
             self.captureOnCommitCallbacks(execute=True) as callbacks:
            update_activity(self.account, 1001)

        self.assertEqual(len(callbacks), 2)
        self.assertEqual(mock_download.call_count, 2)
        self.link.refresh_from_db()
        self.assertCountEqual(self.link.synced_photo_ids, ["photo-a", "photo-b"])

        # A second update with one already-known photo and one new one only
        # downloads the new one.
        mock_photos.return_value = [_photo("photo-a"), _photo("photo-c")]
        with patch("strava_integration.tasks.download_strava_photo.delay") as mock_download, \
             self.captureOnCommitCallbacks(execute=True) as callbacks:
            update_activity(self.account, 1001)

        self.assertEqual(len(callbacks), 1)
        self.assertEqual(mock_download.call_count, 1)
        self.link.refresh_from_db()
        self.assertCountEqual(self.link.synced_photo_ids, ["photo-a", "photo-b", "photo-c"])

    @patch("strava_integration.importer.client.list_activity_photos")
    @patch("strava_integration.importer.client.get_activity")
    def test_soft_deletes_post_when_activity_made_private(self, mock_get_activity, mock_photos):
        mock_get_activity.return_value = _activity_payload(private=True)
        mock_photos.return_value = []

        update_activity(self.account, 1001)

        self.post.refresh_from_db()
        self.assertTrue(self.post.deleted)

    def test_noop_for_activity_never_imported(self):
        result = update_activity(self.account, "does-not-exist")

        self.assertIsNone(result)


class DeleteActivityTests(TestCase):
    def setUp(self):
        self.account = _make_account()
        with patch("strava_integration.importer.client.list_activity_photos", return_value=[]), \
             patch("strava_integration.importer.client.get_activity_streams", return_value={}), \
             patch("strava_integration.importer.client.get_activity", return_value=_activity_payload()):
            self.post = import_activity(self.account, 1001)

    def test_soft_deletes_linked_post(self):
        result = delete_activity(1001)

        self.post.refresh_from_db()
        self.assertEqual(result.id, self.post.id)
        self.assertTrue(self.post.deleted)

    def test_noop_for_activity_never_imported(self):
        result = delete_activity("does-not-exist")

        self.assertIsNone(result)


class WebhookEventHandlingTests(TestCase):
    def setUp(self):
        self.account = _make_account(auto_post_enabled=True)

    @patch("strava_integration.tasks.import_activity_task.delay")
    def test_activity_create_event_triggers_import(self, mock_delay):
        handle_strava_webhook_event({
            "object_type": "activity",
            "aspect_type": "create",
            "object_id": 555,
            "owner_id": 42,
        })

        mock_delay.assert_called_once_with("555", skip_if_private=True)

    @patch("strava_integration.tasks.update_activity_task.delay")
    def test_update_event_triggers_update_task(self, mock_delay):
        handle_strava_webhook_event({
            "object_type": "activity",
            "aspect_type": "update",
            "object_id": 555,
        })

        mock_delay.assert_called_once_with("555")

    @patch("strava_integration.tasks.delete_activity_task.delay")
    def test_delete_event_triggers_delete_task(self, mock_delay):
        handle_strava_webhook_event({
            "object_type": "activity",
            "aspect_type": "delete",
            "object_id": 555,
        })

        mock_delay.assert_called_once_with("555")

    @patch("strava_integration.tasks.import_activity_task.delay")
    def test_ignored_when_auto_post_disabled(self, mock_delay):
        self.account.auto_post_enabled = False
        self.account.save(update_fields=["auto_post_enabled"])

        handle_strava_webhook_event({
            "object_type": "activity",
            "aspect_type": "create",
            "object_id": 555,
        })

        mock_delay.assert_not_called()


class TokenRefreshTests(TestCase):
    @patch("strava_integration.client._refresh_token")
    def test_refresh_persists_rotated_refresh_token(self, mock_refresh):
        from strava_integration.client import get_valid_access_token

        account = _make_account(expires_at=timezone.now() - timedelta(minutes=1))
        mock_refresh.return_value = {
            "access_token": "new-access-token",
            "refresh_token": "new-refresh-token",
            "expires_at": int((timezone.now() + timedelta(hours=6)).timestamp()),
        }

        token = get_valid_access_token(account)

        self.assertEqual(token, "new-access-token")
        account.refresh_from_db()
        self.assertEqual(account.access_token, "new-access-token")
        self.assertEqual(account.refresh_token, "new-refresh-token")


class WebhookHandshakeTests(TestCase):
    def test_validate_echoes_challenge_when_token_matches(self):
        from django.test import Client as TestClient

        _make_account(webhook_verify_token="secret-token")
        response = TestClient().get(
            "/strava/webhook/",
            {"hub.mode": "subscribe", "hub.challenge": "abc123", "hub.verify_token": "secret-token"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"hub.challenge": "abc123"})

    def test_validate_rejects_mismatched_token(self):
        from django.test import Client as TestClient

        _make_account(webhook_verify_token="secret-token")
        response = TestClient().get(
            "/strava/webhook/",
            {"hub.mode": "subscribe", "hub.challenge": "abc123", "hub.verify_token": "wrong"},
        )
        self.assertEqual(response.status_code, 403)


class AdminPageRenderTests(TestCase):
    """Smoke tests that the admin templates render without error, disconnected and connected."""

    def setUp(self):
        self.staff = get_user_model().objects.create_user(
            username="editor",
            email="editor@example.com",
            password="password",
            is_staff=True,
        )
        self.client.force_login(self.staff)

    def test_settings_page_renders_when_disconnected(self):
        response = self.client.get(reverse("site_admin:strava_settings"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Connect Strava")

    def test_settings_page_renders_when_connected(self):
        _make_account(auto_post_enabled=True)
        response = self.client.get(reverse("site_admin:strava_settings"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Disconnect")
        self.assertContains(response, "Post new activities by themselves")

    def test_import_page_redirects_when_disconnected(self):
        response = self.client.get(reverse("site_admin:strava_import"))
        self.assertRedirects(response, reverse("site_admin:strava_settings"))

    @patch("strava_integration.client.list_activities")
    def test_import_page_renders_activity_list(self, mock_list_activities):
        _make_account()
        mock_list_activities.return_value = [
            {
                "id": 1001,
                "name": "Morning Run",
                "sport_type": "Run",
                "start_date_local": "2026-01-15T08:00:00Z",
                "distance": 5000,
            }
        ]

        response = self.client.get(reverse("site_admin:strava_import"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Morning Run")
        self.assertContains(response, "Select Morning Run")

    @patch("strava_integration.tasks.import_activity_task.delay")
    def test_import_page_queues_selected_activities(self, mock_delay):
        _make_account()

        response = self.client.post(
            reverse("site_admin:strava_import"), {"activity_id": ["1001", "1002"]}
        )

        # fetch_redirect_response=False: the redirect target's GET branch calls
        # the live Strava API, which is out of scope for this test.
        self.assertRedirects(
            response, reverse("site_admin:strava_import"), fetch_redirect_response=False
        )
        self.assertEqual(mock_delay.call_count, 2)
        mock_delay.assert_any_call("1001", skip_if_private=False)


@patch("strava_integration.importer.client.list_activity_photos", return_value=[])
@patch("strava_integration.importer.client.get_activity_streams", return_value={})
@patch("strava_integration.importer.client.get_activity", return_value=_activity_payload())
class PostSourceTests(TestCase):
    def setUp(self):
        self.account = _make_account()

    def test_the_post_and_the_link_carry_the_same_id(self, *mocks):
        post = import_activity(self.account, 1001)
        self.assertEqual((post.source, post.source_id), (Post.STRAVA, post.strava_activity.strava_activity_id))
        self.assertEqual(post.source_url, "https://www.strava.com/activities/1001")

    def test_losing_a_race_on_the_post_imports_nothing(self, get_activity, *mocks):
        def other_import_wins(*args):
            Post.objects.create(title="Other", content="", source=Post.STRAVA, source_id="1001")
            return _activity_payload()

        get_activity.side_effect = other_import_wins
        self.assertIsNone(import_activity(self.account, 1001))
        self.assertEqual(Post.objects.count(), 1)

    def test_deleting_the_post_for_good_frees_the_activity(self, *mocks):
        import_activity(self.account, 1001).delete()
        self.assertFalse(StravaActivity.objects.exists())
        self.assertIsNotNone(import_activity(self.account, 1001))


def _activity(strava_id, started_at, *, post=None, **metrics):
    post = post or Post.objects.create(
        title=f"Activity {strava_id}", content="Went out.", kind=Post.ACTIVITY, published_on=started_at
    )
    return StravaActivity.objects.create(
        post=post, strava_activity_id=str(strava_id), started_at=started_at, **metrics
    )


def _utc(*args):
    return datetime(*args, tzinfo=dt_timezone.utc)


class MetricsImportTests(TestCase):
    def setUp(self):
        self.account = _make_account()

    def _run(self, function, **payload):
        with patch("strava_integration.importer.client.list_activity_photos", return_value=[]), \
             patch("strava_integration.importer.client.get_activity_streams", return_value={}), \
             patch("strava_integration.importer.client.get_activity", return_value=_activity_payload(**payload)):
            function(self.account, 1001)
        return StravaActivity.objects.get(strava_activity_id="1001")

    def test_import_and_update_set_metrics(self):
        link = self._run(
            import_activity, sport_type="TrailRun", distance=8368.6, moving_time=2531, total_elevation_gain=95.1
        )
        self.assertEqual(
            (link.distance_m, link.moving_time_s, link.elevation_m, link.activity_type, link.started_at),
            (8368.6, 2531, 95.1, "TrailRun", _utc(2026, 1, 15, 8)),
        )
        self.assertIsNotNone(link.metrics_synced_at)

        link = self._run(update_activity, sport_type="Run", distance=9000.0, moving_time=2600, total_elevation_gain=0)
        self.assertEqual(
            (link.distance_m, link.moving_time_s, link.elevation_m, link.activity_type),
            (9000.0, 2600, 0, "Run"),
        )

    def test_missing_values_stay_null(self):
        link = self._run(import_activity, start_date=None, start_date_local="2026-01-15T01:00:00Z")

        self.assertIsNone(link.distance_m)
        self.assertIsNone(link.moving_time_s)
        self.assertIsNone(link.elevation_m)
        # Local time labelled as UTC is not a usable start.
        self.assertIsNone(link.started_at)


class MetricsBackfillTests(TransactionTestCase):
    before = [("strava_integration", "0002_stravaactivity_synced_photo_ids")]

    def _migrate_to_latest(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

    def test_parses_what_the_importer_wrote_and_nothing_else(self):
        full = _build_mf2(
            _activity_payload(sport_type="TrailRun", distance=8368.6, moving_time=2531, total_elevation_gain=95.1)
        )

        def mf2(**properties):
            return {"activity": [{"type": ["h-activity"], "properties": properties}]}

        empty = (None, None, None, "")
        cases = [
            (full, (8368.6, 2531, 95.1, "TrailRun")),
            # Integers, as Strava sends for round values.
            (mf2(**{"activity-type": ["Yoga"], "x-distance": ["0"], "x-moving-time": ["1800"]}), (0.0, 1800, None, "Yoga")),
            # The first importer version.
            (mf2(**{"activity-type": ["Run"], "name": ["Morning Run"], "track": ["/x.gpx"]}), (None, None, None, "Run")),
            # After a save in the admin editor.
            (mf2(**{"activity-type": ["evening jog"], "name": ["evening jog"]}), empty),
            # Shapes nothing here writes.
            (mf2(**{"x-distance": ["5.2 mi"], "x-moving-time": ["42:11"], "x-total-elevation-gain": ["312 ft"]}), empty),
            (mf2(**{"x-distance": ["-5"], "x-moving-time": ["2531.5"], "x-total-elevation-gain": ["1e3"]}), empty),
            (mf2(**{"x-distance": ["nan"], "x-moving-time": ["２５"], "x-total-elevation-gain": [""]}), empty),
            (mf2(**{"x-distance": "8368.6", "x-moving-time": [2531], "x-total-elevation-gain": ["1", "2"]}), empty),
            (mf2(**{"x-distance": ["8368.6\n"]}), empty),
            ({"activity": {"type": ["h-activity"], "properties": {"x-distance": ["1"]}}}, empty),
            ({"activity": [{"properties": {"x-distance": ["1"]}}]}, empty),
            ({}, empty),
            ([], empty),
        ]
        posts = []
        for index, (value, _expected) in enumerate(cases):
            posts.append(
                Post.objects.create(
                    title=f"Post {index}", content="x", kind=Post.ACTIVITY, mf2=value,
                    published_on=_utc(2026, 1, 1 + index, 8),
                )
            )
        draft = Post.objects.create(title="Draft", content="x", kind=Post.ACTIVITY, mf2=full)
        self.addCleanup(self._migrate_to_latest)
        executor = MigrationExecutor(connection)
        executor.migrate(self.before)
        OldActivity = executor.loader.project_state(self.before).apps.get_model("strava_integration", "StravaActivity")
        for post in [*posts, draft]:
            OldActivity.objects.create(post_id=post.pk, strava_activity_id=f"s{post.pk}")

        self._migrate_to_latest()

        for post, (value, expected) in zip(posts, cases):
            with self.subTest(mf2=value):
                row = StravaActivity.objects.get(post=post)
                self.assertEqual((row.distance_m, row.moving_time_s, row.elevation_m, row.activity_type), expected)
                self.assertEqual(row.started_at, post.published_on)
                self.assertIsNone(row.metrics_synced_at)
        self.assertIsNone(StravaActivity.objects.get(post=draft).started_at)


@patch("strava_integration.client.list_activities")
class RefillCommandTests(TestCase):
    def _call(self, *args):
        out = StringIO()
        call_command("refill_strava_metrics", *args, stdout=out)
        return out.getvalue()

    def _summary(self, strava_id, **overrides):
        return _activity_payload(id=strava_id, distance=5000.0, moving_time=1500, total_elevation_gain=10.0, **overrides)

    def test_resumes_after_a_rate_limit(self, mock_list):
        _make_account()
        for strava_id in (1, 2):
            _activity(strava_id, _utc(2026, 1, 1))
        limited = StravaAPIError("slow down", status_code=429, retriable=True)
        mock_list.side_effect = [[self._summary(2), self._summary(99)], limited]

        with self.assertRaisesMessage(CommandError, "1 of 2 filled"):
            self._call()

        mock_list.side_effect = [[self._summary(2)], [self._summary(1)]]
        self.assertIn("Filled 1 of 1", self._call())
        self.assertEqual(StravaActivity.objects.filter(distance_m=5000.0, moving_time_s=1500).count(), 2)

        mock_list.reset_mock()
        self.assertIn("Filled 0 of 0", self._call())
        mock_list.assert_not_called()

    def test_all_refreshes_filled_rows_and_reports_missing_ones(self, mock_list):
        _make_account()
        filled = _activity(1, _utc(2026, 1, 1), distance_m=1.0, metrics_synced_at=timezone.now())
        gone = _activity(2, _utc(2026, 1, 2), distance_m=7.0)
        mock_list.side_effect = [[self._summary(1)], []]

        output = self._call("--all")

        self.assertIn("Filled 1 of 2", output)
        self.assertIn("connection): 2", output)
        filled.refresh_from_db()
        gone.refresh_from_db()
        self.assertEqual((filled.distance_m, gone.distance_m), (5000.0, 7.0))

    def test_needs_a_connected_account(self, mock_list):
        with self.assertRaisesMessage(CommandError, "No Strava account"):
            self._call()


class StatsTests(TestCase):
    def test_month_totals(self):
        _activity(1, _utc(2026, 12, 1, 12), distance_m=5000.0, moving_time_s=1500, elevation_m=10.0, activity_type="Run")
        longest = _activity(2, _utc(2026, 12, 16, 12), distance_m=17000.0, moving_time_s=6000, activity_type="Run")
        _activity(3, _utc(2026, 12, 31, 23, 59), distance_m=3000.0, activity_type="Walk")
        _activity(4, _utc(2026, 12, 20, 12), activity_type="Yoga")
        # Outside the month, not live, or without a Strava row.
        _activity(5, _utc(2026, 11, 30, 23, 59), distance_m=99000.0, activity_type="Run")
        _activity(6, _utc(2027, 1, 1), distance_m=99000.0, activity_type="Run")
        deleted = _activity(7, _utc(2026, 12, 5), distance_m=99000.0, activity_type="Run")
        Post.objects.filter(pk=deleted.post_id).update(deleted=True)
        draft = _activity(8, _utc(2026, 12, 6), distance_m=99000.0, activity_type="Run")
        Post.objects.filter(pk=draft.post_id).update(published_on=None)
        Post.objects.create(title="By hand", content="x", kind=Post.ACTIVITY, published_on=_utc(2026, 12, 7))

        with patch("django.utils.timezone.now", return_value=_utc(2027, 1, 2)), self.assertNumQueries(1):
            month = stats.month_totals(2026, 12)
            self.assertEqual(month.longest, longest)
            self.assertEqual(month.longest.post.get_absolute_url(), longest.post.get_absolute_url())

        self.assertEqual((month.start, month.end), (date(2026, 12, 1), date(2026, 12, 31)))
        self.assertEqual((month.count, month.distance_m, month.moving_time_s, month.elevation_m), (4, 25000.0, 7500, 10.0))
        self.assertEqual(month.missing_distance, 1)
        self.assertEqual(
            [(t.activity_type, t.count, t.distance_m) for t in month.types],
            [("Run", 2, 22000.0), ("Walk", 1, 3000.0), ("Yoga", 1, 0.0)],
        )
        # December 2026 starts on a Tuesday and ends on a Thursday.
        self.assertEqual(
            [(w.start.day, w.end.day, w.distance_m) for w in month.weeks],
            [(1, 6, 5000.0), (7, 13, 0.0), (14, 20, 17000.0), (21, 27, 0.0), (28, 31, 3000.0)],
        )

    def test_week_totals_run_monday_to_sunday(self):
        _activity(1, _utc(2026, 12, 13, 23, 59), distance_m=1000.0)
        _activity(2, _utc(2026, 12, 14), distance_m=2000.0)
        _activity(3, _utc(2026, 12, 20, 23, 59), distance_m=4000.0)
        _activity(4, _utc(2026, 12, 21), distance_m=8000.0)

        with patch("django.utils.timezone.now", return_value=_utc(2026, 12, 25)), self.assertNumQueries(1):
            weeks = stats.week_totals(2, until=date(2026, 12, 15))

        self.assertEqual(
            [(w.start, w.end, w.distance_m) for w in weeks],
            [(date(2026, 12, 7), date(2026, 12, 13), 1000.0), (date(2026, 12, 14), date(2026, 12, 20), 6000.0)],
        )

    @override_settings(TIME_ZONE="America/Denver")
    def test_days_are_in_the_sites_time_zone(self):
        # 8pm on Sunday December 20 in Denver.
        _activity(1, _utc(2026, 12, 21, 3), distance_m=1000.0)

        with patch("django.utils.timezone.now", return_value=_utc(2026, 12, 25)):
            [week] = stats.week_totals(until=date(2026, 12, 20))
            [following] = stats.week_totals(until=date(2026, 12, 21))

        self.assertEqual((week.count, following.count), (1, 0))

    def test_display(self):
        self.assertEqual(stats.distance_display(17059.0, "imperial"), "10.6 mi")
        self.assertEqual(stats.distance_display(17059.0, "metric"), "17.1 km")
        self.assertEqual(stats.elevation_display(95.1, "imperial"), "312 ft")
        self.assertEqual(stats.elevation_display(95.1, "metric"), "95 m")


class ReconcileStateTests(TestCase):
    def setUp(self):
        StravaAccount.objects.create(
            athlete_id="1", access_token="a", refresh_token="r", expires_at=timezone.now(), auto_post_enabled=True
        )

    @patch("strava_integration.client.list_activities")
    def test_records_how_each_run_went(self, list_activities):
        list_activities.side_effect = StravaAPIError("Strava API error 500", status_code=500)
        with self.assertLogs("strava_integration.tasks", "ERROR"):
            reconcile_strava_activities()
        self.assertIn("500", CollectorState.objects.get(name="strava").last_error)

        list_activities.side_effect = None
        list_activities.return_value = []
        reconcile_strava_activities()
        self.assertEqual(CollectorState.objects.get(name="strava").last_error, "")

    def test_records_nothing_when_off(self):
        StravaAccount.objects.update(auto_post_enabled=False)
        reconcile_strava_activities()
        self.assertFalse(CollectorState.objects.exists())
