import time

from celery import shared_task
from django.contrib.sessions.models import Session
from django.utils import timezone

# Each batch is one DELETE in its own short transaction.
SESSION_PURGE_BATCH_SIZE = 5000
# Caps how long a run holds a worker slot; the next run picks up what is left.
SESSION_PURGE_MAX_SECONDS = 60


@shared_task
def reconcile_themes() -> None:
    from core.apps import _run_startup_reconcile

    _run_startup_reconcile()


@shared_task
def sync_themes() -> None:
    from core.apps import _run_startup_sync

    _run_startup_sync()


@shared_task
def purge_expired_sessions() -> int:
    """Delete expired sessions, oldest first, in batches. Returns the number deleted."""
    now = timezone.now()
    deadline = time.monotonic() + SESSION_PURGE_MAX_SECONDS
    expired = Session.objects.filter(expire_date__lt=now).order_by("expire_date")
    total = 0
    while time.monotonic() < deadline:
        batch = expired.values("pk")[:SESSION_PURGE_BATCH_SIZE]
        deleted, _ = Session.objects.filter(pk__in=batch).delete()
        total += deleted
        if deleted < SESSION_PURGE_BATCH_SIZE:
            break
    return total
