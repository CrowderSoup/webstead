import logging

from celery import shared_task
from django.db import close_old_connections

from .forge.api import ForgeAPIError
from .forge.commits import collect_push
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
            push = event.get("push")
            if push and push["after"] and push["ref"] == f"refs/heads/{project.default_branch}":
                collect_push(project, push)
    except ForgeAPIError as exc:
        if exc.retriable and self.request.retries < self.max_retries:
            raise self.retry(exc=exc, countdown=60 * 4**self.request.retries)
        # The admin's Collectors page shows it; a backfill fills the gap.
        logger.warning("collect_forge_event: %s", exc)
    finally:
        close_old_connections()
