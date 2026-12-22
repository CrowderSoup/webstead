"""The bench project's tasks, copied from vTodo every ten minutes.

Only the public project on the bench is read or shown. From vTodo we keep task
titles and whether each is to do, being done, or done. Its notes, comments,
files, tags, custom fields, dates, assignees and who holds a task can be
private, so they are never stored.

The API token can do anything its account can, so it is only ever sent with GET
requests to VTODO_API_URL itself, never along a redirect.
"""
import json
from datetime import timedelta
from typing import NamedTuple
from urllib.error import URLError

import requests
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from core.outbound import safe_get
from projects.models import Project

from .models import BenchSnapshot
from .text import clean_text

TIMEOUT = 15
MAX_RESPONSE_BYTES = 10 * 1024 * 1024
MAX_OPEN_TASKS = 8
MAX_DONE_TASKS = 4
MAX_TITLE_LENGTH = 200

_STATUS_ORDER = {"in_progress": 0, "todo": 1, "backlog": 2}


class VTodoError(Exception):
    """vTodo couldn't answer. The message is shown in the admin."""


class Bench(NamedTuple):
    project: Project
    snapshot: BenchSnapshot | None  # None until the first sync


def current_bench() -> Bench | None:
    """The public project on the bench and its tasks, without calling vTodo.

    None if the bench is empty or its project is private. The snapshot is only
    given if it is of the vTodo project that is set now.
    """
    project = Project.objects.public().filter(is_on_bench=True).select_related("bench_snapshot").first()
    if project is None:
        return None
    snapshot = getattr(project, "bench_snapshot", None)
    if snapshot and snapshot.vtodo_project_id != project.vtodo_project_id:
        snapshot = None
    return Bench(project, snapshot)


def project_to_sync() -> Project | None:
    if not (settings.VTODO_API_URL and settings.VTODO_API_TOKEN):
        return None
    return Project.objects.public().exclude(vtodo_project_id="").on_bench()


def sync_bench(project, cursor: dict):
    """Refresh the snapshot. On any failure the last one stays as it is.

    ``cursor`` remembers which vTodo workspace the project is in.
    """
    vtodo_id = project.vtodo_project_id
    if not (vtodo_id.isascii() and vtodo_id.isdigit()):
        raise VTodoError("The vTodo project id must be a number.")

    workspace = _find_workspace(vtodo_id, cursor)
    tasks = _get(f"/tasks/?project={vtodo_id}", workspace)
    if not isinstance(tasks, list):
        raise VTodoError("vTodo sent an unexpected answer.")
    values = _summarize([task for task in tasks if isinstance(task, dict)])

    with transaction.atomic():
        # The bench may have changed while vTodo answered.
        current = Project.objects.public().select_for_update().filter(pk=project.pk, is_on_bench=True).first()
        if current and current.vtodo_project_id == vtodo_id:
            BenchSnapshot.objects.update_or_create(
                project=project, defaults={"vtodo_project_id": vtodo_id, "synced_at": timezone.now(), **values}
            )
        BenchSnapshot.objects.exclude(project__is_on_bench=True, project__is_public=True).delete()


def _find_workspace(vtodo_id, cursor) -> int:
    """The workspace the project is in. vTodo only finds a project when the
    request names its workspace, so look through them once and remember it."""
    remembered = cursor.get("workspace") if cursor.get("project") == vtodo_id else None
    if remembered and _get(f"/projects/{vtodo_id}/", remembered, missing_ok=True):
        return remembered
    workspaces = _get("/workspaces/")
    if not isinstance(workspaces, list):
        raise VTodoError("vTodo sent an unexpected answer.")
    for workspace in workspaces:
        workspace_id = workspace.get("id") if isinstance(workspace, dict) else None
        if not isinstance(workspace_id, int) or workspace_id == remembered:
            continue
        if _get(f"/projects/{vtodo_id}/", workspace_id, missing_ok=True):
            cursor.update(project=vtodo_id, workspace=workspace_id)
            return workspace_id
    raise VTodoError("None of the token's vTodo workspaces has that project.")


def _summarize(tasks) -> dict:
    def is_done(task):
        return bool(task.get("completed_at")) or task.get("status") == "done"

    # Archiving a finished task is tidying up, so it still counts; archiving an
    # unfinished one means it isn't part of the work anymore.
    counted = [task for task in tasks if is_done(task) or not task.get("is_archived")]
    listed = [task for task in counted if not task.get("is_archived")]
    todo = sorted(
        (task for task in listed if not is_done(task)),
        key=lambda task: (_STATUS_ORDER.get(task.get("status"), 1), task.get("order") or 0),
    )
    done = sorted((task for task in listed if is_done(task)), key=lambda t: t.get("completed_at") or "", reverse=True)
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


def _get(path, workspace=None, *, missing_ok=False):
    if not settings.VTODO_API_URL.startswith("https://"):
        raise VTodoError("VTODO_API_URL must start with https://.")
    headers = {"Authorization": f"Token {settings.VTODO_API_TOKEN}", "Accept": "application/json", "User-Agent": "webstead"}
    if workspace:
        headers["X-Workspace-Id"] = str(workspace)
    try:
        with safe_get(
            f"{settings.VTODO_API_URL}/api/v1{path}", max_redirects=0, headers=headers, timeout=TIMEOUT, stream=True
        ) as response:
            if response.status_code == 404 and missing_ok:
                return None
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
