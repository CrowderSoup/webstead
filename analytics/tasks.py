from datetime import timedelta
from typing import Optional

from celery import shared_task
from django.db import close_old_connections
from django.utils import timezone

from core.models import SiteConfiguration

from .bot_detection import should_flag_user_agent
from .models import UserAgentIgnore, Visit
from .user_agents import fetch_user_agent_details
from .utils import geolocate_ip


@shared_task
def lookup_user_agent(visit_id: int, user_agent: str) -> None:
    close_old_connections()
    try:
        details = fetch_user_agent_details(user_agent)
        if details:
            Visit.objects.filter(id=visit_id).update(user_agent_details=details)
    finally:
        close_old_connections()


@shared_task
def purge_old_visits() -> int:
    """Delete visits older than SiteConfiguration.analytics_retention_days.

    A retention of 0 keeps visits forever. Returns the number of rows deleted.
    """
    days = SiteConfiguration.get_solo().analytics_retention_days
    if days == 0:
        return 0

    cutoff = timezone.now() - timedelta(days=days)
    deleted, _ = Visit.objects.filter(started_at__lt=cutoff).delete()
    return deleted


@shared_task
def record_visit(
    session_key: Optional[str],
    user_id: Optional[int],
    ip: Optional[str],
    user_agent: str,
    path: str,
    referrer: str,
    duration: int,
    response_status_code: int,
) -> None:
    """The slow part of AnalyticsMiddleware: geolocation HTTP call and DB writes."""
    close_old_connections()
    try:
        if UserAgentIgnore.objects.filter(user_agent=user_agent).exists():
            return

        is_suspected_bot, pattern_version = should_flag_user_agent(user_agent)
        geo = geolocate_ip(ip) if ip else {}

        visit = Visit.objects.create(
            session_key=session_key,
            user_id=user_id,
            ip_address=ip,
            user_agent=user_agent,
            path=path,
            referrer=referrer,
            duration_seconds=duration,
            country=geo.get("country", ""),
            region=geo.get("region", ""),
            city=geo.get("city", ""),
            response_status_code=response_status_code,
            is_suspected_bot=is_suspected_bot,
            suspected_bot_pattern_version=pattern_version,
        )

        if user_agent:
            lookup_user_agent.delay(visit.id, user_agent)
    finally:
        close_old_connections()
