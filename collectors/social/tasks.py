from celery import shared_task
from django.db import close_old_connections


@shared_task(ignore_result=True)
def collect_social() -> None:
    """Collect the owner's posts from connected networks. Scheduled by Celery
    Beat; does nothing on a site with none connected."""
    from collectors.locks import only_one

    from .collect import LOCK, collect, connected

    close_old_connections()
    try:
        if not connected():
            return
        with only_one(**LOCK) as keep_alive:
            if keep_alive:
                collect(keep_alive)
    finally:
        close_old_connections()
