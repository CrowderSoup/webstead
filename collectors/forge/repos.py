"""Which project a repo belongs to, and whether it may be collected."""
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
