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


def task(title, status="todo", **extra):
    return {
        "title": title, "status": status, "notes": "private note", "assignee_name": "Someone", "tags": ["x"],
        "is_archived": False, "completed_at": "2026-12-01T00:00:00Z" if status == "done" else None, "order": 0, **extra,
    }


@override_settings(VTODO_API_URL="https://vtodo.example.org", VTODO_API_TOKEN=SECRET)
class BenchTests(TestCase):
    def setUp(self):
        cache.clear()
        self.project = Project.objects.create(name="App", is_public=True, vtodo_project_id="12", is_on_bench=True)
        self.workspaces = {1: {}, 5: {"12": [task("Write it", "in_progress"), task("Plan it", "done")]}}
        self.requests = []
        self.failure = None
        for target, options in (
            ("core.outbound.is_public_host", {"return_value": True}),
            ("core.outbound.requests.get", {"side_effect": self.answer}),
        ):
            patcher = mock.patch(target, **options)
            patcher.start()
            self.addCleanup(patcher.stop)

    def answer(self, url, *, headers, allow_redirects, **_options):
        """A small vTodo: projects are only found in the workspace the request names."""
        self.assertFalse(allow_redirects)
        self.assertEqual(headers["Authorization"], f"Token {SECRET}")
        path = url.removeprefix("https://vtodo.example.org/api/v1")
        workspace = int(headers.get("X-Workspace-Id", 1))
        self.requests.append((path, workspace))
        if isinstance(self.failure, Exception):
            raise self.failure
        projects = self.workspaces[workspace]
        status, data = 200, None
        if self.failure:
            status, data = self.failure, {}
        elif path == "/workspaces/":
            data = [{"id": pk} for pk in self.workspaces]
        elif path.startswith("/projects/"):
            pk = path.split("/")[2]
            status, data = (200, {"id": int(pk)}) if pk in projects else (404, {})
        elif path.startswith("/tasks/?project="):
            data = projects.get(path.partition("=")[2], [])
        response = requests.Response()
        response.status_code = status
        response.headers["Location"] = "https://elsewhere.example.org/"
        response.raw = io.BytesIO(json.dumps(data).encode())
        return response

    def test_finds_the_workspace_once_and_stores_titles_and_state_only(self):
        sync_vtodo_bench()
        snapshot = current_bench().snapshot
        self.assertEqual((snapshot.done, snapshot.total, snapshot.percent, snapshot.is_stale), (1, 2, 50, False))
        self.assertEqual(
            snapshot.tasks, [{"title": "Write it", "state": "doing"}, {"title": "Plan it", "state": "done"}]
        )
        self.assertEqual(CollectorState.objects.get().cursor, {"project": "12", "workspace": 5})

        self.requests.clear()
        sync_vtodo_bench()
        self.assertEqual(self.requests, [("/projects/12/", 5), ("/tasks/?project=12", 5)])

    def test_looks_again_when_the_project_moved(self):
        sync_vtodo_bench()
        self.workspaces = {1: self.workspaces[5], 5: {}}
        sync_vtodo_bench()
        self.assertEqual(CollectorState.objects.get().cursor["workspace"], 1)

    def test_counts_and_order(self):
        self.workspaces[5]["12"] = [
            task("Later", "backlog"),
            *(task(f"Next {n}", order=n) for n in range(9, -1, -1)),
            task("Now", "in_progress"),
            task("Old", "done", is_archived=True),
            task("Dropped", is_archived=True),
            *(task(f"Done {n}", "done", completed_at=f"2026-12-0{n}T00:00:00Z") for n in range(1, 7)),
        ]
        sync_vtodo_bench()
        snapshot = current_bench().snapshot
        self.assertEqual((snapshot.done, snapshot.total), (7, 19))
        titles = [item["title"] for item in snapshot.tasks]
        self.assertEqual(titles, ["Now", *(f"Next {n}" for n in range(7)), "Done 6", "Done 5", "Done 4", "Done 3"])

    def test_failures_keep_the_last_snapshot_and_say_so_without_the_token(self):
        sync_vtodo_bench()
        for failure in (500, 401, 302, requests.ConnectionError(SECRET)):
            self.failure = failure
            sync_vtodo_bench()
            state = CollectorState.objects.get()
            self.assertTrue(state.last_error)
            self.assertNotIn(SECRET, state.last_error)
            self.assertEqual(current_bench().snapshot.total, 2)
        self.assertTrue(all("elsewhere" not in path for path, _workspace in self.requests))

        BenchSnapshot.objects.update(synced_at=timezone.now() - timedelta(hours=2))
        self.assertTrue(current_bench().snapshot.is_stale)

    def test_a_project_that_is_gone_is_an_error_not_an_empty_list(self):
        sync_vtodo_bench()
        self.workspaces[5] = {}
        sync_vtodo_bench()
        self.assertIn("None of the token's", CollectorState.objects.get().last_error)
        self.assertEqual(current_bench().snapshot.total, 2)

    def test_swapping_the_bench_never_shows_the_old_tasks(self):
        sync_vtodo_bench()
        other = Project.objects.create(name="Other", is_public=True, vtodo_project_id="13")
        other.put_on_bench()
        self.assertEqual(current_bench(), (other, None))
        self.workspaces[1]["13"] = [task("New")]
        sync_vtodo_bench()
        self.assertEqual(current_bench().snapshot.tasks, [{"title": "New", "state": "todo"}])
        self.assertEqual(BenchSnapshot.objects.count(), 1)

        Project.objects.filter(pk=other.pk).update(vtodo_project_id="14")
        self.assertIsNone(current_bench().snapshot)

    def test_a_swap_during_the_sync_saves_nothing(self):
        real = self.answer

        def swap(url, **options):
            if "/tasks/" in url:
                self.project.take_off_bench()
            return real(url, **options)

        with mock.patch("core.outbound.requests.get", side_effect=swap):
            sync_vtodo_bench()
        self.assertFalse(BenchSnapshot.objects.exists())

    def test_private_projects_are_neither_synced_nor_shown(self):
        sync_vtodo_bench()
        self.requests.clear()
        Project.objects.update(is_public=False)
        sync_vtodo_bench()
        self.assertEqual(self.requests, [])
        self.assertIsNone(current_bench())

    def test_silent_when_not_set_up(self):
        for changes in ({"VTODO_API_URL": ""}, {"VTODO_API_TOKEN": ""}):
            with override_settings(**changes):
                sync_vtodo_bench()
        self.project.take_off_bench()
        sync_vtodo_bench()
        self.assertEqual(self.requests, [])
        self.assertFalse(CollectorState.objects.exists())

    @override_settings(VTODO_API_URL="http://vtodo.example.org")
    def test_the_token_is_only_sent_over_https(self):
        sync_vtodo_bench()
        self.assertEqual(self.requests, [])
        self.assertIn("https://", CollectorState.objects.get().last_error)
