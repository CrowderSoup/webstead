import logging
from datetime import datetime

from celery import shared_task
from django.db import close_old_connections

from .forge.api import ForgeAPIError
from .forge.commits import collect_push
from .forge.releases import collect_release_event, record_tag, remove_tag
from .forge.repos import collectable_project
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
        # The admin's Collectors page shows it; a backfill fills the gap.
        logger.warning("collect_forge_event: %s", exc)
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
