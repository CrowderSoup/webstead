"""Helpers for the forge tests: signed deliveries and a stand-in API client."""
import hashlib
import hmac
import json
from unittest import mock

from django.core.cache import cache
from django.test import TestCase, override_settings

from collectors.forge.api import NotFound, commit_data
from projects.models import Project

ZERO = "0" * 40


def sha(n):
    return f"{n:040x}"


def api_commit(n, message="Work", date="2026-12-15T10:00:00Z"):
    return commit_data(sha(n), message, date, f"https://github.com/me/app/commit/{sha(n)}")


class FakeClient:
    """Answers from attributes instead of the network."""

    def __init__(self, **answers):
        self.answers = answers
        self.calls = []

    def _answer(self, method, *args):
        self.calls.append((method, *args))
        answer = self.answers.get(method, NotFound("No such thing."))
        if callable(answer):
            answer = answer(*args)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def repo(self, name):
        return self._answer("repo", name)

    def compare(self, name, base, head):
        return self._answer("compare", base, head)

    def commit(self, name, sha):
        return self._answer("commit", sha)

    def release(self, name, release_id):
        return self._answer("release", release_id)

    def releases(self, name):
        return iter(self._answer("releases"))

    def tags(self, name):
        return iter(self._answer("tags"))

    def commit_pages(self, name, ref, *, since=None, page=1):
        for number, commits in enumerate(self._answer("commit_pages", ref, since), 1):
            if isinstance(commits, Exception):
                raise commits
            if number >= page:
                yield number, commits


@override_settings(
    GITHUB_WEBHOOK_SECRET="gh-secret",
    FORGEJO_WEBHOOK_SECRET="fj-secret",
    FORGEJO_URL="https://git.example.org",
)
class ForgeTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.project = Project.objects.create(name="App", forge="github", repo_name="me/app", is_public=True)

    def setUp(self):
        cache.clear()
        self.api = self.use_api()

    def use_api(self, **answers):
        """Answer API calls from ``answers``; anything else is a 404."""
        client = FakeClient(**answers)
        for module in ("commits", "releases", "backfill"):
            patcher = mock.patch(f"collectors.forge.{module}.client_for", return_value=client)
            patcher.start()
            self.addCleanup(patcher.stop)
        return client

    def repo(self, **changes):
        return {
            "id": 7,
            "full_name": "me/app",
            "html_url": "https://github.com/me/app",
            "private": False,
            "default_branch": "main",
            **changes,
        }

    def push(self, *commits, **changes):
        return {
            "ref": "refs/heads/main",
            "before": sha(1),
            "after": commits[-1]["id"] if commits else sha(2),
            "forced": False,
            "repository": self.repo(),
            "commits": list(commits),
            **changes,
        }

    @staticmethod
    def commit(n, message="Work", date="2026-12-15T10:00:00-07:00"):
        return {
            "id": sha(n),
            "message": message,
            "timestamp": date,
            "url": f"https://github.com/me/app/commit/{sha(n)}",
            "author": {"name": "Me", "email": "me@example.org"},
        }

    def deliver(self, payload, event="push", *, forge="github", secret=None, **extra):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        secret = secret or {"github": "gh-secret", "forgejo": "fj-secret"}[forge]
        digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        headers = {"X-GitHub-Event": event, "X-Hub-Signature-256": f"sha256={digest}"}
        if forge == "forgejo":
            headers |= {"X-Forgejo-Event": event, "X-Forgejo-Signature": digest}
        options = {"content_type": "application/json", "headers": headers, **extra}
        return self.client.post("/collect/forge", body, **options)
