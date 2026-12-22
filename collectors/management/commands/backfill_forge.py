from datetime import datetime, time

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.utils.dateparse import parse_date

from collectors.forge.api import ForgeAPIError, RateLimited
from collectors.forge.backfill import backfill_digests, backfill_project
from collectors.models import CollectorState
from projects.models import Project


class Command(BaseCommand):
    help = (
        "Collect past commits, releases and version tags of public projects from GitHub and Forgejo. "
        "Safe to run again. If it stops early (a rate limit, say), the same command continues where it stopped."
    )

    def add_arguments(self, parser):
        parser.add_argument("--project", metavar="SLUG", help="Only this project.")
        parser.add_argument("--since", metavar="DATE", help="Nothing from before this date (YYYY-MM-DD).")
        parser.add_argument("--dry-run", action="store_true", help="Count what is new without saving anything.")
        parser.add_argument("--digests", action="store_true", help="Also write the weekly digests of past weeks.")
        parser.add_argument("--restart", action="store_true", help="Start over instead of continuing.")

    def handle(self, *args, **options):
        projects = Project.objects.public().exclude(repo_name="")
        if options["project"]:
            projects = projects.filter(slug=options["project"])
            if not projects:
                raise CommandError("There is no public project with that slug and a repository.")
        since = self._since(options["since"])

        if options["dry_run"]:
            problems = self._run(projects, since, {}, lambda: None, dry_run=True)
            if options["digests"]:
                self.stdout.write("A dry run doesn't cover digests.")
            if problems:
                raise CommandError(" ".join(problems))
            return

        with CollectorState.run("forge-backfill") as state:
            run = {"project": options["project"] or "", "since": options["since"] or ""}
            if options["restart"] or state.cursor.get("run") != run:
                state.cursor = {"run": run}
            else:
                self.stdout.write("Continuing the last run. Use --restart to start over.")
            problems = self._run(projects, since, state.cursor, lambda: state.save(update_fields=["cursor"]))
            if problems:
                raise CommandError(" ".join(problems))
            state.cursor = {}
            if options["digests"]:
                self._report("Digests", backfill_digests(since))

    def _run(self, projects, since, cursor, save, *, dry_run=False):
        """Backfill each project. Returns what went wrong, as sentences."""
        problems = []
        done = cursor.setdefault("done", [])
        started = cursor.setdefault("started", {})
        exhausted = set()
        for project in projects:
            if project.pk in done or project.forge in exhausted:
                continue
            try:
                counts = backfill_project(
                    project,
                    since=since,
                    dry_run=dry_run,
                    progress=started.setdefault(str(project.pk), {}),
                    save=save,
                )
            except ForgeAPIError as exc:
                problems.append(f"{project.name}: {exc}")
                if isinstance(exc, RateLimited):
                    exhausted.add(project.forge)
                continue
            self._report(project.name, counts)
            started.pop(str(project.pk))
            done.append(project.pk)
            save()
        return problems

    def _report(self, name, counts):
        summary = ", ".join(f"{count} {what}" for what, count in counts.items() if count)
        self.stdout.write(f"{name}: {summary or 'nothing new'}")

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
