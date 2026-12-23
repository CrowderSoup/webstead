import io
import json
from unittest import mock

import requests
from django.test import SimpleTestCase, override_settings

from collectors.forge import api
from collectors.forge.repos import parse_repo
from core.outbound import safe_get


def answer(data, status=200, headers=None):
    response = requests.Response()
    response.status_code = status
    response.headers.update(headers or {})
    response.raw = io.BytesIO(data if isinstance(data, bytes) else json.dumps(data).encode())
    return response


def raw_commit(n, date="2026-12-01T10:00:00+01:00", **extra):
    return {
        "sha": f"{n:040x}",
        "html_url": f"https://github.com/me/app/commit/{n:040x}",
        "commit": {"message": f"Commit {n}\n\nBody", "author": {"date": date}},
        **extra,
    }


@mock.patch("core.outbound.is_public_host", return_value=True)
@mock.patch("core.outbound.requests.get")
@override_settings(GITHUB_TOKEN="gh-token", FORGEJO_URL="https://git.example.org", FORGEJO_TOKEN="fj-token")
class ClientTests(SimpleTestCase):
    def test_github_pages_until_a_short_one(self, get, _host):
        full = [raw_commit(n) for n in range(100)]
        get.side_effect = [answer(full), answer([raw_commit(100)])]
        pages = list(api.client_for("github").commit_pages("me/app", "main"))
        self.assertEqual([(number, len(commits)) for number, commits in pages], [(1, 100), (2, 1)])
        self.assertEqual(pages[1][1][0]["authored_at"], "2026-12-01T09:00:00+00:00")
        self.assertEqual(pages[1][1][0]["subject"], "Commit 100")
        self.assertEqual(get.call_args.kwargs["headers"]["Authorization"], "Bearer gh-token")

    def test_forgejo_pages_until_an_empty_one_or_since(self, get, _host):
        client = api.client_for("forgejo")
        get.side_effect = [answer([raw_commit(1)]), answer([raw_commit(2)]), answer([])]
        self.assertEqual(len(list(client.commit_pages("me/app", "main"))), 2)

        old = raw_commit(2, created="2025-01-01T00:00:00Z")
        get.side_effect = [answer([raw_commit(1, created="2026-12-01T00:00:00Z"), old]), answer([old])]
        since = api.parse_date("2026-01-01T00:00:00Z")
        pages = list(client.commit_pages("me/app", "main", since=since))
        self.assertEqual([len(commits) for _number, commits in pages], [1, 0])

    def test_logo_prefers_the_real_one(self, get, _host):
        paths = ["docs/favicon.png", "assets/logo.png", "a/b/logo.svg", "static/logo.svg", "logo.svg.txt"]
        tree = {"tree": [{"type": "blob", "path": path, "sha": path, "size": 5} for path in paths]}
        get.side_effect = [answer(tree), answer({"content": "PHN2Zy8+"}), answer({"tree": []})]
        client = api.client_for("github")
        self.assertEqual(client.logo("me/app", "main"), ("logo.svg", b"<svg/>"))
        self.assertIn("/git/blobs/static%2Flogo.svg", get.call_args.args[0])
        self.assertIsNone(client.logo("me/app", "main"))

    def test_repo_addresses(self, _get, _host):
        for text, expected in {
            "me/app": ("github", "me/app", "https://github.com/me/app"),
            "https://github.com/me/app/tree/dev": ("github", "me/app", "https://github.com/me/app"),
            "git@git.example.org:me/app.git": ("forgejo", "me/app", "https://git.example.org/me/app"),
            "https://gitlab.com/me/app": ("", "", "https://gitlab.com/me/app"),
        }.items():
            with self.subTest(text=text):
                self.assertEqual(parse_repo(text), expected)
        for text in ("app", "javascript:alert(1)", "github.com/me", "ftp://github.com/me/app"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_repo(text)

    def test_errors_say_what_happened_without_secrets(self, get, _host):
        limited = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1798000000"}
        for response, kind, retriable in (
            (answer({}, 403, limited), api.RateLimited, True),
            (answer({}, 404), api.NotFound, False),
            (answer({"message": "gh-token"}, 401), api.ForgeAPIError, False),
            (answer({}, 502), api.ForgeAPIError, True),
            (answer(b"<html>"), api.ForgeAPIError, False),
            (requests.ConnectionError("gh-token"), api.ForgeAPIError, True),
        ):
            get.side_effect = [response]
            with self.assertRaises(kind) as caught:
                api.client_for("github").repo("me/app")
            self.assertEqual(caught.exception.retriable, retriable)
            self.assertNotIn("gh-token", str(caught.exception))

    def test_large_answers_are_refused(self, get, _host):
        get.side_effect = [answer([1] * 100)]
        with mock.patch.object(api, "MAX_RESPONSE_BYTES", 50), self.assertRaisesMessage(api.ForgeAPIError, "too large"):
            api.client_for("github").repo("me/app")

    def test_a_redirect_elsewhere_does_not_get_the_token(self, get, _host):
        get.side_effect = [
            answer(b"", 301, {"Location": "https://api.github.com/repositories/7"}),
            answer(b"", 302, {"Location": "https://elsewhere.example.org/"}),
            answer({}),
        ]
        safe_get("https://api.github.com/repos/me/app", headers={"Authorization": "Bearer x"}, params={"page": 2})
        sent = [(call.kwargs["headers"], call.kwargs.get("params")) for call in get.call_args_list]
        self.assertEqual(sent, [({"Authorization": "Bearer x"}, {"page": 2}), ({"Authorization": "Bearer x"}, None), ({}, None)])

    @override_settings(FORGEJO_URL="")
    def test_forgejo_needs_a_url(self, get, _host):
        with self.assertRaisesMessage(api.ForgeAPIError, "FORGEJO_URL"):
            api.client_for("forgejo")
