"""Which project a repo belongs to, and whether it may be collected."""
from urllib.parse import urlsplit

from django.conf import settings

from projects.models import Project

from ..models import HiddenRepo


def collectable_project(forge, repo: dict) -> Project | None:
    """The public project of a public repo (see ``api.repo_data``), or None.

    Learns the repo's id, name and default branch, and keeps track of public
    projects whose repo has turned private.
    """
    project = Project.objects.match_repo(forge, repo["name"], repo["id"])
    if project is None or not project.is_public:
        return None
    if repo["private"]:
        HiddenRepo.objects.get_or_create(project=project)
        return None
    HiddenRepo.objects.filter(project=project).delete()
    if repo["default_branch"] and project.default_branch != repo["default_branch"]:
        project.default_branch = repo["default_branch"]
        project.save(update_fields=["default_branch", "updated_at"])
    return project


def parse_repo(text) -> tuple[str, str, str]:
    """What someone typed for a repo as (forge, owner/name, address).

    Takes an address, an SSH address or owner/name (which means GitHub). The forge
    and name are "" for an address on a server this site doesn't collect from.
    Raises ValueError for anything else.
    """
    text = text.strip().removesuffix("/")
    if text.startswith("git@") and ":" in text:
        text = "https://" + text.removeprefix("git@").replace(":", "/", 1)
    if text.count("/") == 1 and "." not in text.split("/")[0]:
        text = f"https://github.com/{text}"
    if "://" not in text:
        text = f"https://{text}"
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.hostname or "." not in parts.hostname or "@" in parts.netloc:
        raise ValueError("Not a repo address")
    names = parts.path.strip("/").removesuffix(".git").split("/")
    hosts = {"github.com": Project.Forge.GITHUB, "www.github.com": Project.Forge.GITHUB}
    if settings.FORGEJO_URL:
        hosts[urlsplit(settings.FORGEJO_URL).hostname] = Project.Forge.FORGEJO
    forge = hosts.get(parts.hostname)
    if not forge:
        return "", "", f"{parts.scheme}://{parts.netloc}{parts.path}"
    if len(names) < 2 or not all(names[:2]):
        raise ValueError("Not a repo address")
    name = "/".join(names[:2]).removesuffix(".git")
    return forge, name, f"https://{parts.netloc}/{name}"
