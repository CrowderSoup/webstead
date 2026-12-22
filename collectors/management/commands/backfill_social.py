from datetime import datetime, time

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.utils.dateparse import parse_date

from collectors.locks import only_one
from collectors.social.backfill import backfill_posts, backfill_reactions, unread
from collectors.social.collect import LOCK, connected
from collectors.social.models import SocialPost
from collectors.social.posts import Importer
from collectors.social.remote import SocialError
from collectors.social.responses import tidy_authors


class Command(BaseCommand):
    help = (
        "Import past posts from Mastodon and Bluesky, and the reactions to them. Look at --dry-run first. "
        "Safe to run again. If it stops early, the same command continues where it stopped."
    )

    def add_arguments(self, parser):
        parser.add_argument("--network", choices=dict(SocialPost.NETWORK_CHOICES), help="Only this network.")
        parser.add_argument("--since", metavar="DATE", help="Nothing from before this date (YYYY-MM-DD).")
        parser.add_argument("--dry-run", action="store_true", help="Count what would happen without saving anything.")
        parser.add_argument(
            "--limit", type=int, metavar="N", help="Add at most N posts per network, oldest first, and read N reactions."
        )

    def handle(self, *args, **options):
        since, limit, dry_run = self._since(options["since"]), options["limit"], options["dry_run"]
        if limit is not None and limit < 1:
            raise CommandError("--limit must be at least 1.")
        clients = [client for client in connected(wait=True) if options["network"] in (None, client.network)]
        if not clients:
            raise CommandError("Not connected. Connect Mastodon in the admin, or set BLUESKY_HANDLE.")
        if dry_run:
            self._run(clients, since, limit, dry_run, lambda: None)
            return
        with only_one(**LOCK) as keep_alive:
            if not keep_alive:
                raise CommandError("The scheduled collector is running. Try again in a few minutes.")
            self._run(clients, since, limit, dry_run, keep_alive)

    def _run(self, clients, since, limit, dry_run, keep_alive):
        problems = []
        # Shared, so that a dry run recognizes cross-posts between the networks.
        importer = Importer(dry_run=dry_run)
        for client in clients:
            importer.counts.clear()
            try:
                seen = backfill_posts(client, importer, since=since, limit=limit, keep_alive=keep_alive)
                self.stdout.write(f"{client.label}: looked at {seen} posts")
                for outcome, count in importer.counts.most_common():
                    self.stdout.write(f"  {count:5} {outcome}")
                if dry_run:
                    planned = [link for link in importer.planned.values() if link.network == client.network]
                    count = unread(client).count() + len(planned)
                    self.stdout.write(f"  Reactions would be read for {min(count, limit or count)} posts.")
                else:
                    count = backfill_reactions(client, limit=limit, keep_alive=keep_alive)
                    self.stdout.write(f"  Read the reactions to {count} posts.")
            except SocialError as exc:
                problems.append(f"{client.label}: {exc}")
        if dry_run:
            self.stdout.write("Nothing was saved.")
        else:
            tidy_authors(keep_alive)
        if problems:
            raise CommandError(" ".join(problems))

    @staticmethod
    def _since(value):
        if not value:
            return None
        try:
            day = parse_date(value)
        except ValueError:
            day = None
        if day is None:
            raise CommandError("--since must be a date like 2026-01-31.")
        return datetime.combine(day, time(), tzinfo=timezone.get_default_timezone())
