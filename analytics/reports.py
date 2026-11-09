from dataclasses import dataclass, field
from datetime import date, timedelta

from django.db.models import Count
from django.db.models.functions import TruncDate
from django.utils import timezone

DEFAULT_WINDOW_DAYS = 30


class InvalidDateRange(ValueError):
    pass


@dataclass
class DateRange:
    since: date
    until: date
    notes: list[str] = field(default_factory=list)

    @property
    def days(self) -> int:
        return (self.until - self.since).days + 1


def date_range(since=None, until=None, *, max_days=None, clamp_future=False) -> DateRange:
    """Resolve an inclusive day range.

    ``until`` defaults to today and ``since`` to DEFAULT_WINDOW_DAYS before
    ``until``. ``clamp_future`` moves future days to today; ``max_days`` keeps
    the latest ``max_days`` of a longer range. Each adjustment adds a note.
    """
    today = timezone.localdate()
    notes = []
    until = until or today
    if clamp_future and (until > today or (since is not None and since > today)):
        until = min(until, today)
        since = min(since, today) if since is not None else None
        notes.append("Future dates were moved to today.")
    if since is None:
        since = until - timedelta(days=DEFAULT_WINDOW_DAYS - 1)
    if since > until:
        raise InvalidDateRange("since is after until.")
    if max_days and (until - since).days + 1 > max_days:
        since = until - timedelta(days=max_days - 1)
        notes.append(f"The range was clamped to {max_days} days.")
    return DateRange(since, until, notes)


def daily_counts(visits, since: date, until: date, *, distinct=None) -> list[tuple[date, int]]:
    """(day, count) for every day from since to until, zero-filled.

    Counts visits, or distinct values of ``distinct`` (e.g. "session_key").
    """
    aggregate = Count(distinct, distinct=True) if distinct else Count("id")
    rows = visits.annotate(day=TruncDate("started_at")).values("day").annotate(count=aggregate)
    by_day = {row["day"]: row["count"] for row in rows}
    days = []
    current = since
    while current <= until:
        days.append((current, by_day.get(current, 0)))
        current += timedelta(days=1)
    return days
