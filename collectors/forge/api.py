"""Read-only clients for the GitHub and Forgejo APIs.

Both work without a token for public repos. Error messages end up in the admin,
so they never include headers, response bodies or query strings.
"""
import base64
import json
import re
from datetime import datetime, timezone as dt_timezone
from urllib.error import URLError
from urllib.parse import quote

import requests
from django.conf import settings
from django.utils import timezone

from core.outbound import safe_get
from projects.models import ForgeCommit, Project

from ..text import clean_text, http_url, parse_date

TIMEOUT = 15
MAX_RESPONSE_BYTES = 20 * 1024 * 1024
MAX_PAGES = 1000
MAX_LOGO_BYTES = 1024 * 1024  # a page shows many at once
LOGO_NAMES = ["logo", "icon", "favicon"]
LOGO_TYPES = ["svg", "png", "webp"]
LOGO = re.compile(rf"(?:^|/)(?P<name>{'|'.join(LOGO_NAMES)})\.(?P<type>{'|'.join(LOGO_TYPES)})$", re.IGNORECASE)
SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


class ForgeAPIError(Exception):
    """The forge couldn't answer. ``retriable`` when trying again may help."""

    def __init__(self, message, *, retriable=False):
        super().__init__(message)
        self.retriable = retriable


class RateLimited(ForgeAPIError):
    pass


class NotFound(ForgeAPIError):
    pass


def commit_data(sha, message, authored_at, url) -> dict | None:
    """One commit in the shape the collector stores, or None if it is unusable.

    JSON-safe, because webhook events pass through the task queue.
    """
    date = parse_date(authored_at)
    if not isinstance(sha, str) or not SHA.fullmatch(sha) or date is None:
        return None
    return {
        "sha": sha,
        "subject": ForgeCommit.subject_line(clean_text(message, 2000)),
        "authored_at": date.isoformat(),
        "url": http_url(url),
    }


def release_data(release: dict) -> dict | None:
    """One release in the shape the collector stores, or None if it is unusable."""
    tag = clean_text(release.get("tag_name"), 255).strip()
    release_id = release.get("id")
    if not tag or "\n" in tag or not isinstance(release_id, int):
        return None
    published = parse_date(release.get("published_at")) or parse_date(release.get("created_at"))
    return {
        "id": str(release_id),
        "tag": tag,
        "name": clean_text(release.get("name"), 255).strip(),
        "body": clean_text(release.get("body"), 100_000),
        "url": http_url(release.get("html_url")),
        "draft": bool(release.get("draft")),
        "prerelease": bool(release.get("prerelease")),
        "published_at": published.isoformat() if published else None,
    }


def repo_data(repo: dict) -> dict:
    """The parts of a repository both the API and webhooks describe the same way."""
    return {
        "id": str(repo.get("id") or ""),
        "name": clean_text(repo.get("full_name"), 255),
        "url": http_url(repo.get("html_url")),
        "default_branch": clean_text(repo.get("default_branch"), 255),
        # Only a clear "public" counts as public.
        "private": repo.get("private") is not False
        or bool(repo.get("internal"))
        or repo.get("visibility", "public") != "public",
    }


class Client:
    label = ""
    page_size = 0
    page_param = ""

    def __init__(self, base_url, headers):
        self.base_url = base_url
        self.headers = {"Accept": "application/json", "User-Agent": "webstead", **headers}

    def repo(self, name) -> dict:
        return repo_data(self._get(f"/repos/{name}"))

    def about(self, name) -> dict:
        """``repo`` plus what its page says about it, to fill in a new project."""
        repo = self._get(f"/repos/{name}")
        return {
            **repo_data(repo),
            "title": clean_text(repo.get("name"), 255),
            "description": clean_text(repo.get("description"), 1000).strip(),
            "homepage": http_url(repo.get("homepage") or repo.get("website")),
            "language": clean_text(repo.get("language"), 40).strip(),
            "created_at": parse_date(repo.get("created_at")),
        }

    def logo(self, name, ref) -> tuple[str, bytes] | None:
        """The repo's logo as (file name, contents), or None if no file looks like one."""
        tree = self._get(f"/repos/{name}/git/trees/{quote(ref, safe='')}", {"recursive": "1"}).get("tree") or []
        found = [
            (LOGO_NAMES.index(match["name"].lower()), LOGO_TYPES.index(match["type"].lower()), item["path"].count("/"), item)
            for item in tree
            if item.get("type") == "blob"
            and (match := LOGO.search(str(item.get("path"))))
            and 0 < (item.get("size") or 1) <= MAX_LOGO_BYTES
        ]
        if not found:
            return None
        item = min(found, key=lambda entry: entry[:3])[3]
        blob = self._get(f"/repos/{name}/git/blobs/{quote(str(item['sha']), safe='')}")
        try:
            contents = base64.b64decode(blob["content"])
        except (KeyError, TypeError, ValueError):
            raise ForgeAPIError(f"{self.label} sent an unexpected answer.") from None
        return (item["path"].rsplit("/", 1)[-1], contents) if len(contents) <= MAX_LOGO_BYTES else None

    def commit_pages(self, name, ref, *, since=None, page=1):
        """Pages of the commits reachable from ``ref``, newest first, as (page number, commits)."""
        raise NotImplementedError

    def compare(self, name, base, head) -> list[dict]:
        """Commits reachable from ``head`` but not from ``base``."""
        raise NotImplementedError

    def release(self, name, release_id) -> dict | None:
        return release_data(self._get(f"/repos/{name}/releases/{quote(str(release_id), safe='')}"))

    def releases(self, name):
        for _page, items in self._pages(f"/repos/{name}/releases"):
            yield from filter(None, map(release_data, items))

    def tags(self, name):
        """Tags as {"tag", "sha", "date"}; ``date`` is None if the forge leaves it out."""
        for _page, items in self._pages(f"/repos/{name}/tags"):
            for item in items:
                commit = item.get("commit") or {}
                tag = clean_text(item.get("name"), 255)
                if tag and SHA.fullmatch(str(commit.get("sha"))):
                    yield {"tag": tag, "sha": commit["sha"], "date": parse_date(commit.get("created"))}

    def commit(self, name, sha) -> dict | None:
        raise NotImplementedError

    @staticmethod
    def _commit(item) -> dict | None:
        commit = item.get("commit") or {}
        author = commit.get("author") or {}
        return commit_data(item.get("sha"), commit.get("message"), author.get("date"), item.get("html_url"))

    def _pages(self, path, params=None, page=1):
        for number in range(page, page + MAX_PAGES):
            items = self._get(path, {**(params or {}), self.page_param: self.page_size, "page": number})
            if not isinstance(items, list):
                raise ForgeAPIError(f"{self.label} sent an unexpected answer.")
            if items:
                yield number, items
            if self._is_last(items):
                return
        raise ForgeAPIError(f"{self.label} listed more than {MAX_PAGES} pages.")

    def _is_last(self, items):
        return len(items) < self.page_size

    def _get(self, path, params=None):
        try:
            with safe_get(
                f"{self.base_url}{path}", headers=self.headers, params=params, timeout=TIMEOUT, stream=True
            ) as response:
                self._check(response)
                body = b""
                for chunk in response.iter_content(64 * 1024):
                    body += chunk
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise ForgeAPIError(f"{self.label} sent an answer that is too large.")
        except (requests.RequestException, URLError, OSError) as exc:
            raise ForgeAPIError(f"Couldn't reach {self.label} ({type(exc).__name__}).", retriable=True) from None
        try:
            return json.loads(body)
        except ValueError:
            raise ForgeAPIError(f"{self.label} sent something that isn't JSON.") from None

    def _check(self, response):
        status = response.status_code
        if status == 200:
            return
        if status == 429 or (status == 403 and response.headers.get("X-RateLimit-Remaining") == "0"):
            raise RateLimited(f"{self.label}'s rate limit is used up{self._reset(response)}.", retriable=True)
        if status == 404:
            raise NotFound(f"{self.label} has no such repository, commit or release, or it is private.")
        raise ForgeAPIError(f"{self.label} answered with status {status}.", retriable=status >= 500)

    @staticmethod
    def _reset(response):
        try:
            reset = datetime.fromtimestamp(int(response.headers["X-RateLimit-Reset"]), tz=dt_timezone.utc)
        except (KeyError, ValueError, OverflowError, OSError):
            return ""
        return f" until {timezone.localtime(reset):%H:%M %Z}"


class GitHubClient(Client):
    label = "GitHub"
    page_size = 100
    page_param = "per_page"

    def commit_pages(self, name, ref, *, since=None, page=1):
        params = {"sha": ref, **({"since": since.isoformat()} if since else {})}
        for number, items in self._pages(f"/repos/{name}/commits", params, page):
            yield number, list(filter(None, map(self._commit, items)))

    def compare(self, name, base, head):
        commits = []
        for page in range(1, MAX_PAGES + 1):
            items = self._get(
                f"/repos/{name}/compare/{quote(base)}...{quote(head)}", {"per_page": self.page_size, "page": page}
            ).get("commits") or []
            commits += filter(None, map(self._commit, items))
            if self._is_last(items):
                break
        return commits

    def commit(self, name, sha):
        return self._commit(self._get(f"/repos/{name}/commits/{sha}"))


class ForgejoClient(Client):
    label = "Forgejo"
    page_size = 50
    page_param = "limit"

    def commit_pages(self, name, ref, *, since=None, page=1):
        params = {"sha": ref, "stat": "false", "verification": "false", "files": "false"}
        for number, items in self._pages(f"/repos/{name}/commits", params, page):
            # There is no "since" to ask for. Commit dates (unlike author
            # dates) go back in time as the list goes on, so stop at the first
            # page that is all older.
            dates = [parse_date(item.get("created")) for item in items]
            recent = [item for item, date in zip(items, dates) if since is None or date is None or date >= since]
            yield number, list(filter(None, map(self._commit, recent)))
            if not recent:
                return

    def compare(self, name, base, head):
        items = self._get(
            f"/repos/{name}/compare/{quote(base)}...{quote(head)}", {"verification": "false", "files": "false"}
        ).get("commits") or []
        return list(filter(None, map(self._commit, items)))

    def commit(self, name, sha):
        params = {"stat": "false", "verification": "false", "files": "false"}
        return self._commit(self._get(f"/repos/{name}/git/commits/{sha}", params))

    def _is_last(self, items):
        # The server may allow fewer per page than we ask for.
        return not items


def client_for(forge) -> Client:
    if forge == Project.Forge.GITHUB:
        token = settings.GITHUB_TOKEN
        return GitHubClient("https://api.github.com", {"Authorization": f"Bearer {token}"} if token else {})
    if forge == Project.Forge.FORGEJO and settings.FORGEJO_URL:
        token = settings.FORGEJO_TOKEN
        return ForgejoClient(
            f"{settings.FORGEJO_URL}/api/v1", {"Authorization": f"token {token}"} if token else {}
        )
    raise ForgeAPIError("FORGEJO_URL isn't set, so the Forgejo API can't be used.")
