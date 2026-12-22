"""What the owner is working on: vTodo tasks tagged ``bench``, copied every ten
minutes from every workspace the token can see.

The tag is what makes a task public, so nothing shows up by accident. Of a
tagged task we keep its title and whether it is to do, being done, or done. Its
notes, comments, files, other tags, project, workspace, dates and assignee can
be private, so they are never stored.

The API token can do anything its account can, so it is only ever sent with GET
requests to VTODO_API_URL itself, never along a redirect.
"""
import json
from datetime import timedelta
from typing import NamedTuple
from urllib.error import URLError

import requests
from django.conf import settings
from django.utils import timezone

from core.outbound import safe_get
from projects.models import Project

from .models import BenchSnapshot
from .text import clean_text, parse_date

TAG = "bench"
DONE_FOR = timedelta(days=14)  # how long a finished task counts
HIDE_AFTER = timedelta(days=1)
TIMEOUT = 15
MAX_RESPONSE_BYTES = 10 * 1024 * 1024
MAX_OPEN_TASKS = 8
MAX_DONE_TASKS = 4
MAX_TITLE_LENGTH = 200

_STATUS_ORDER = {"in_progress": 0, "todo": 1, "backlog": 2}


class VTodoError(Exception):
    """vTodo couldn't answer. The message is shown in the admin."""


class Bench(NamedTuple):
    project: Project | None  # the public project on the bench, if any
    snapshot: BenchSnapshot | None  # None if there are no tasks to show


def current_bench() -> Bench | None:
    """The public project on the bench and the tagged tasks, without calling
    vTodo. Either can be there without the other; None if neither is.

    Tasks are hidden once vTodo hasn't answered for a day, because by then the
    owner may have taken the tag off something.
    """
    project = Project.objects.public().on_bench()
    snapshot = BenchSnapshot.objects.filter(total__gt=0, synced_at__gt=timezone.now() - HIDE_AFTER).first()
    return Bench(project, snapshot) if project or snapshot else None


def is_configured() -> bool:
    return bool(settings.VTODO_API_URL and settings.VTODO_API_TOKEN)


def sync_bench():
    """Refresh the snapshot. On any failure the last one stays as it is."""
    tasks = []
    for workspace in _list("/workspaces/"):
        if isinstance(workspace.get("id"), int):
            tasks += _list(f"/tasks/?tags={TAG}", workspace["id"])
    # Checked here too: if vTodo ever ignored the filter, everything would show.
    tagged = [task for task in tasks if TAG in (task.get("tags") or [])]
    BenchSnapshot.objects.update_or_create(pk=1, defaults={"synced_at": timezone.now(), **_summarize(tagged)})


def _list(path, workspace=None) -> list[dict]:
    items = _get(path, workspace)
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise VTodoError("vTodo sent an unexpected answer.")
    return items


def _summarize(tasks) -> dict:
    def is_done(task):
        return bool(task.get("completed_at")) or task.get("status") == "done"

    def is_recent(task):
        completed = parse_date(task.get("completed_at"))
        return completed is not None and timezone.now() - completed <= DONE_FOR

    # Archiving a finished task is tidying up, so it still counts; archiving an
    # unfinished one means it isn't part of the work anymore.
    counted = [task for task in tasks if (is_recent(task) if is_done(task) else not task.get("is_archived"))]
    listed = [task for task in counted if not task.get("is_archived")]
    todo = sorted(
        (task for task in listed if not is_done(task)),
        key=lambda task: (_STATUS_ORDER.get(task.get("status"), 1), task.get("order") or 0),
    )
    done = sorted((task for task in listed if is_done(task)), key=lambda t: t["completed_at"], reverse=True)
    return {
        "done": sum(map(is_done, counted)),
        "total": len(counted),
        "tasks": [
            {
                "title": " ".join(clean_text(task.get("title"), MAX_TITLE_LENGTH).split()),
                "state": "done" if is_done(task) else "doing" if task.get("status") == "in_progress" else "todo",
            }
            for task in todo[:MAX_OPEN_TASKS] + done[:MAX_DONE_TASKS]
        ],
    }


def _get(path, workspace=None):
    if not settings.VTODO_API_URL.startswith("https://"):
        raise VTodoError("VTODO_API_URL must start with https://.")
    headers = {"Authorization": f"Token {settings.VTODO_API_TOKEN}", "Accept": "application/json", "User-Agent": "webstead"}
    if workspace:
        headers["X-Workspace-Id"] = str(workspace)
    try:
        with safe_get(
            f"{settings.VTODO_API_URL}/api/v1{path}", max_redirects=0, headers=headers, timeout=TIMEOUT, stream=True
        ) as response:
            if response.status_code != 200:
                raise VTodoError(f"vTodo answered with status {response.status_code}.")
            body = b""
            for chunk in response.iter_content(64 * 1024):
                body += chunk
                if len(body) > MAX_RESPONSE_BYTES:
                    raise VTodoError("vTodo sent an answer that is too large.")
    except (requests.RequestException, URLError, OSError) as exc:
        raise VTodoError(f"Couldn't reach vTodo ({type(exc).__name__}).") from None
    try:
        return json.loads(body)
    except ValueError:
        raise VTodoError("vTodo sent something that isn't JSON.") from None
