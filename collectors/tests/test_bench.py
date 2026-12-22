import io
import json
from datetime import timedelta
from unittest import mock

import requests
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from collectors.bench import current_bench
from collectors.models import BenchSnapshot, CollectorState
from collectors.tasks import sync_vtodo_bench
from projects.models import Project

SECRET = "vtodo-token"


def task(title, status="todo", *, days_ago=1, tags=("x", "bench"), **extra):
    completed = (timezone.now() - timedelta(days=days_ago)).isoformat() if status == "done" else None
    return {
        "title": title, "status": status, "notes": "private note", "assignee_name": "Someone",
        "project_name": "Secret project", "tags": list(tags), "is_archived": False, "completed_at": completed,
        "order": 0, **extra,
    }


@override_settings(VTODO_API_URL="https://vtodo.example.org", VTODO_API_TOKEN=SECRET)
class BenchTests(TestCase):
    def setUp(self):
        cache.clear()
        self.workspaces = {1: [task("Plan it", "done")], 5: [task("Write it", "in_progress")]}
        self.requests = []
        self.failures = {}
        for target, options in (
            ("core.outbound.is_public_host", {"return_value": True}),
            ("core.outbound.requests.get", {"side_effect": self.answer}),
        ):
            patcher = mock.patch(target, **options)
            patcher.start()
            self.addCleanup(patcher.stop)

    def answer(self, url, *, headers, allow_redirects, **_options):
        """A small vTodo that ignores the tag filter."""
        self.assertFalse(allow_redirects)
        self.assertEqual(headers["Authorization"], f"Token {SECRET}")
        path = url.removeprefix("https://vtodo.example.org/api/v1")
        workspace = int(headers.get("X-Workspace-Id", 0))
        self.requests.append((path, workspace))
        failure = self.failures.get(workspace)
        if isinstance(failure, Exception):
            raise failure
        data = [{"id": pk} for pk in self.workspaces] if path == "/workspaces/" else self.workspaces[workspace]
        response = requests.Response()
        response.status_code = failure or 200
        response.headers["Location"] = "https://elsewhere.example.org/"
        response.raw = io.BytesIO(json.dumps(data).encode())
        return response

    def test_reads_every_workspace_and_stores_titles_and_state_only(self):
        sync_vtodo_bench()

        self.assertEqual(self.requests, [("/workspaces/", 0), ("/tasks/?tags=bench", 1), ("/tasks/?tags=bench", 5)])
        project, snapshot = current_bench()
        self.assertIsNone(project)
        self.assertEqual((snapshot.done, snapshot.total, snapshot.percent, snapshot.is_stale), (1, 2, 50, False))
        self.assertEqual(
            snapshot.tasks, [{"title": "Write it", "state": "doing"}, {"title": "Plan it", "state": "done"}]
        )

    def test_untagged_tasks_never_show_even_if_vtodo_sends_them(self):
        self.workspaces = {1: [task("Private", tags=["benchmark", "home"]), task("None", tags=[])]}
        sync_vtodo_bench()
        self.assertEqual(BenchSnapshot.objects.get().tasks, [])
        self.assertIsNone(current_bench())

    def test_taking_the_tag_off_removes_a_task(self):
        sync_vtodo_bench()
        self.workspaces[5][0]["tags"] = ["x"]
        sync_vtodo_bench()
        self.assertEqual([item["title"] for item in current_bench().snapshot.tasks], ["Plan it"])
        self.assertEqual(BenchSnapshot.objects.count(), 1)

    def test_counts_and_order(self):
        self.workspaces[5] = [
            task("Later", "backlog"),
            *(task(f"Next {n}", order=n) for n in range(9, -1, -1)),
            task("Now", "in_progress"),
            task("Tidied away", "done", is_archived=True),
            task("Long ago", "done", days_ago=15),
            task("Dropped", is_archived=True),
            *(task(f"Done {n}", "done", days_ago=n) for n in range(2, 7)),
        ]
        sync_vtodo_bench()
        snapshot = current_bench().snapshot
        self.assertEqual((snapshot.done, snapshot.total), (7, 19))
        titles = [item["title"] for item in snapshot.tasks]
        self.assertEqual(titles, ["Now", *(f"Next {n}" for n in range(7)), "Plan it", "Done 2", "Done 3", "Done 4"])

    def test_failures_keep_the_last_snapshot_and_say_so_without_the_token(self):
        sync_vtodo_bench()
        for workspace in (0, 5):  # also when only one workspace fails
            for failure in (500, 401, 302, requests.ConnectionError(SECRET)):
                self.failures = {workspace: failure}
                sync_vtodo_bench()
                state = CollectorState.objects.get()
                self.assertTrue(state.last_error)
                self.assertNotIn(SECRET, state.last_error)
                self.assertEqual(current_bench().snapshot.total, 2)
        self.assertTrue(all("elsewhere" not in path for path, _workspace in self.requests))

    def test_old_tasks_are_marked_and_then_hidden(self):
        sync_vtodo_bench()
        BenchSnapshot.objects.update(synced_at=timezone.now() - timedelta(hours=2))
        self.assertTrue(current_bench().snapshot.is_stale)
        BenchSnapshot.objects.update(synced_at=timezone.now() - timedelta(hours=25))
        self.assertIsNone(current_bench())

    def test_the_project_and_the_tasks_are_independent(self):
        project = Project.objects.create(name="App", is_public=True, is_on_bench=True)
        self.assertEqual(current_bench(), (project, None))
        sync_vtodo_bench()
        self.assertEqual(current_bench().project, project)
        self.assertEqual(current_bench().snapshot.total, 2)
        Project.objects.update(is_public=False)
        self.assertIsNone(current_bench().project)

    def test_silent_when_not_set_up(self):
        for changes in ({"VTODO_API_URL": ""}, {"VTODO_API_TOKEN": ""}):
            with override_settings(**changes):
                sync_vtodo_bench()
        self.assertEqual(self.requests, [])
        self.assertFalse(CollectorState.objects.exists())

    @override_settings(VTODO_API_URL="http://vtodo.example.org")
    def test_the_token_is_only_sent_over_https(self):
        sync_vtodo_bench()
        self.assertEqual(self.requests, [])
        self.assertIn("https://", CollectorState.objects.get().last_error)
