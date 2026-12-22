"""Fill StravaActivity metrics with exact values from the Strava API."""

from django.core.management.base import BaseCommand, CommandError

from strava_integration import client
from strava_integration.importer import activity_metrics
from strava_integration.models import StravaAccount, StravaActivity

PER_PAGE = 200  # Strava's maximum


class Command(BaseCommand):
    help = (
        "Set distance, moving time, elevation, type and start time on imported Strava "
        "activities from the Strava API. Reads the activity list, 200 per request, so it "
        "uses a handful of requests rather than one per activity. Rows already filled from "
        "the API are skipped, so after a rate limit or an error just run it again. Posts are "
        "not changed."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--all", action="store_true", help="Also refresh rows that were already filled from the API."
        )

    def handle(self, *args, **options):
        account = StravaAccount.get_active()
        if account is None:
            raise CommandError("No Strava account is connected.")

        rows = StravaActivity.objects.all()
        if not options["all"]:
            rows = rows.filter(metrics_synced_at__isnull=True)
        remaining = {row.strava_activity_id: row for row in rows}
        total = len(remaining)

        page = 1
        while remaining:
            try:
                activities = client.list_activities(account, page=page, per_page=PER_PAGE)
            except client.StravaAPIError as exc:
                done = f"{total - len(remaining)} of {total} filled so far."
                if exc.status_code == 429:
                    raise CommandError(
                        f"Strava's rate limit is reached. {done} "
                        "Limits reset every 15 minutes (and daily at midnight UTC); run this again then."
                    ) from None
                raise CommandError(f"{exc}. {done} Run this again to continue.") from None
            if not activities:
                break
            for activity in activities:
                row = remaining.pop(str(activity.get("id")), None)
                if row is None:
                    continue
                metrics = activity_metrics(activity)
                for field, value in metrics.items():
                    setattr(row, field, value)
                row.save(update_fields=list(metrics))
            page += 1

        self.stdout.write(f"Filled {total - len(remaining)} of {total} activities.")
        if remaining:
            self.stdout.write(
                "Not in the account's activity list (deleted on Strava, or not visible to this "
                f"connection): {', '.join(sorted(remaining))}"
            )
