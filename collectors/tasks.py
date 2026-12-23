import logging
from datetime import datetime

from celery import shared_task
from django.db import close_old_connections

from projects.models import ForgeCommit, Project

from .forge.api import ForgeAPIError
from .forge.backfill import backfill_project
from .forge.commits import collect_push
from .forge.digests import last_finished_week, write_digests
from .forge.releases import collect_release_event, record_tag, remove_tag
from .forge.repos import collectable_project
from .locks import only_one
from .models import CollectorState

logger = logging.getLogger(__name__)


@shared_task(bind=True, max_retries=5)
def collect_forge_event(self, event: dict) -> None:
    """Handle one webhook event (see ``forge.webhook.reduce_event``).

    Safe to run twice for the same event, and in any order.
    """
    close_old_connections()
    try:
        with CollectorState.run(f"{event['forge']}-webhook"):
            project = collectable_project(event["forge"], event["repo"])
            if project is None:
                return
            if event.get("push"):
                _handle_push(project, event)
            elif event.get("release"):
                collect_release_event(project, event)
    except ForgeAPIError as exc:
        if exc.retriable and self.request.retries < self.max_retries:
            raise self.retry(exc=exc, countdown=60 * 4**self.request.retries)
        # The admin's Connections page shows it; a backfill fills the gap.
        logger.warning("collect_forge_event: %s", exc)
    finally:
        close_old_connections()


@shared_task
def write_weekly_digests() -> None:
    """Write last week's digests, or add late commits to them. Runs every morning."""
    close_old_connections()
    try:
        if not ForgeCommit.objects.exists():
            return
        with only_one("forge-digests", seconds=600) as free:
            if free:
                with CollectorState.run("forge-digests"):
                    write_digests(last_finished_week())
    finally:
        close_old_connections()


@shared_task(bind=True, max_retries=5)
def collect_history(self, project_id: int) -> None:
    """Collect everything a public project's repo has so far. Safe to run again."""
    close_old_connections()
    try:
        project = Project.objects.public().exclude(repo_name="").filter(pk=project_id).first()
        if project is None:
            return
        with only_one(f"forge-history-{project_id}", seconds=1800) as free:
            if free:
                with CollectorState.run("forge-history"):
                    backfill_project(project)
    except ForgeAPIError as exc:
        if exc.retriable and self.request.retries < self.max_retries:
            raise self.retry(exc=exc, countdown=10 * 60 * 2**self.request.retries)
        logger.warning("collect_history: %s", exc)
    finally:
        close_old_connections()


def _handle_push(project, event):
    push = event["push"]
    if push["ref"].startswith("refs/tags/"):
        tag = push["ref"].removeprefix("refs/tags/")
        if not push["after"]:
            remove_tag(project, tag)
        elif push["head"]:
            date = datetime.fromisoformat(push["head"]["authored_at"])
            record_tag(project, tag, push["head"]["sha"], date, event["repo"]["url"])
    elif push["after"] and push["ref"] == f"refs/heads/{project.default_branch}":
        collect_push(project, push)
