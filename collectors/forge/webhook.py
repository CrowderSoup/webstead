"""Checking webhook deliveries and reducing them to what the collector needs.

GitHub and Forgejo sign the raw body with HMAC-SHA256. Forgejo also sends
Gitea's and GitHub's headers, so its own are looked at first.
"""
import hashlib
import hmac
import re

from django.conf import settings

from projects.models import Project

from ..text import clean_text
from .api import SHA, commit_data, release_data, repo_data
from .releases import GONE_ACTIONS


def forge_of(headers) -> str:
    if "X-Forgejo-Event" in headers or "X-Gitea-Event" in headers:
        return Project.Forge.FORGEJO
    return Project.Forge.GITHUB


def event_name(forge, headers) -> str:
    if forge == Project.Forge.FORGEJO:
        return headers.get("X-Forgejo-Event") or headers.get("X-Gitea-Event", "")
    return headers.get("X-GitHub-Event", "")


def is_authentic(forge, headers, body: bytes) -> bool:
    if forge == Project.Forge.FORGEJO:
        secret = settings.FORGEJO_WEBHOOK_SECRET
        signature = headers.get("X-Forgejo-Signature") or headers.get("X-Gitea-Signature", "")
    else:
        secret = settings.GITHUB_WEBHOOK_SECRET
        signature = headers.get("X-Hub-Signature-256", "").removeprefix("sha256=")
    if not secret:
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), signature.encode("utf-8", "replace"))


def reduce_event(forge, name, payload: dict) -> dict | None:
    """The event as a small JSON-safe dict for the task queue, or None if it
    says nothing about a repo."""
    repo = payload.get("repository")
    if not isinstance(repo, dict):
        return None
    event = {"forge": str(forge), "repo": repo_data(repo)}
    if name == "push":
        event["push"] = _push(payload)
    elif name == "release" and isinstance(payload.get("release"), dict):
        event["release"] = release_data(payload["release"])
        event["gone"] = payload.get("action") in GONE_ACTIONS
    return event


def _push(payload) -> dict:
    commits = [commit for commit in payload.get("commits") or [] if isinstance(commit, dict)]
    total = payload.get("total_commits")
    return {
        "ref": clean_text(payload.get("ref"), 300),
        "before": _sha(payload.get("before")),
        "after": _sha(payload.get("after")),
        "forced": payload.get("forced"),  # Forgejo leaves this out
        "total": total if isinstance(total, int) else None,
        "commits": list(filter(None, map(_commit, commits))),
        # The commit a pushed tag points to.
        "head": _commit(payload["head_commit"]) if isinstance(payload.get("head_commit"), dict) else None,
    }


def _commit(commit) -> dict | None:
    author = commit.get("author")
    date = author.get("date") if isinstance(author, dict) else None
    return commit_data(commit.get("id"), commit.get("message"), date or commit.get("timestamp"), commit.get("url"))


def _sha(value) -> str:
    """A commit id, or "" for the all-zero id that stands for "nothing"."""
    return value if isinstance(value, str) and SHA.fullmatch(value) and re.search("[^0]", value) else ""
