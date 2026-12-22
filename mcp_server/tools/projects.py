"""Project tools: list, read, and create or update.

Results include private projects, always marked ``"visibility": "private"``.
Making a project public is dry-run then confirm; other changes apply on the
first call.
"""
from __future__ import annotations

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count

from projects.models import Project

from . import DESTRUCTIVE, READ_ONLY, ToolError, check_confirm_token, make_confirm_token, tool

_PRIVATE_NOTE = "Private projects must not be named or linked in anything public."
_TEXT_FIELDS = (
    "name",
    "description",
    "color",
    "runs_on",
    "live_url",
    "repo_url",
    "default_branch",
    "repo_name",
    "bench_blurb",
    "bench_target",
    "vtodo_project_id",
)
_FIELDS = (*_TEXT_FIELDS, "family", "status", "is_public", "featured", "sort_order", "started_on", "stack", "forge")


def project_ref(project) -> dict | None:
    """How other tools' results name a project."""
    if project is None:
        return None
    return {"slug": project.slug, "name": project.name, "visibility": _visibility(project)}


def find_project(slug: str) -> Project:
    project = Project.objects.filter(slug=slug).first()
    if project is None:
        raise ToolError(f"No project with slug {slug!r}. Use list_projects to find it.")
    return project


def _visibility(project) -> str:
    return "public" if project.is_public else "private"


def _details(project) -> dict:
    data = {"id": project.pk, **project_ref(project)}
    data.update({field: getattr(project, field) for field in _FIELDS if field != "is_public"})
    data["is_on_bench"] = project.is_on_bench
    data["related"] = [project_ref(related) for related in project.related_projects.all()]
    return data


@tool(
    name="list_projects",
    title="List projects",
    description=(
        "Every project: slug, name, visibility, status, family, repository, and number of posts. "
        f"Includes private ones. {_PRIVATE_NOTE}"
    ),
    input_schema={
        "type": "object",
        "properties": {
            "visibility": {"type": "string", "enum": ["public", "private"]},
            "status": {"type": "string", "enum": Project.Status.values},
        },
        "additionalProperties": False,
    },
    scopes=["read", "site"],
    annotations=READ_ONLY,
)
def list_projects(ctx, arguments):
    projects = Project.objects.annotate(post_count=Count("posts"))
    if arguments.get("visibility"):
        projects = projects.filter(is_public=arguments["visibility"] == "public")
    if arguments.get("status"):
        projects = projects.filter(status=arguments["status"])
    rows = [
        {
            "id": project.pk,
            **project_ref(project),
            "status": project.status,
            "family": project.family,
            "forge": project.forge,
            "repo_name": project.repo_name,
            "is_on_bench": project.is_on_bench,
            "posts": project.post_count,
        }
        for project in projects
    ]
    return {"message": f"{len(rows)} project(s). {_PRIVATE_NOTE}", "projects": rows}


@tool(
    name="get_project",
    title="Get a project",
    description=f"Everything stored about one project, by slug. May be private. {_PRIVATE_NOTE}",
    input_schema={
        "type": "object",
        "properties": {"slug": {"type": "string", "minLength": 1}},
        "required": ["slug"],
        "additionalProperties": False,
    },
    scopes=["read", "site"],
    annotations=READ_ONLY,
)
def get_project(ctx, arguments):
    project = find_project(arguments["slug"])
    return {"message": f"{project.name} is {_visibility(project)}.", "project": _details(project)}


@tool(
    name="upsert_project",
    title="Create or update a project",
    description=(
        "Create or update a project by slug. New projects are private. Fields you leave out stay "
        "as they are; name is required when creating. The slug identifies the project and does "
        "not change. Making a project public takes two calls: the first returns a plan and a "
        "confirm_token and saves nothing; show the user, then call again with the same arguments "
        "plus confirm_token. Anything else applies on the first call. Only one project is on the "
        "bench, so is_on_bench=true takes the current one off."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "slug": {"type": "string", "minLength": 1},
            **{field: {"type": "string"} for field in _TEXT_FIELDS},
            "description": {"type": "string", "description": "Markdown."},
            "color": {"type": "string", "description": "Hex, like #d56b30, or empty."},
            "family": {"type": "string", "enum": ["", *Project.Family.values]},
            "status": {"type": "string", "enum": Project.Status.values},
            "is_public": {"type": "boolean"},
            "featured": {"type": "boolean"},
            "sort_order": {"type": "integer", "minimum": 0},
            "started_on": {"type": ["string", "null"], "description": "YYYY-MM-DD."},
            "stack": {"type": "array", "items": {"type": "string"}},
            "forge": {"type": "string", "enum": ["", *Project.Forge.values]},
            "repo_name": {"type": "string", "description": "owner/name on the forge. Set together with forge."},
            "related": {"type": "array", "items": {"type": "string"}, "description": "Slugs. Replaces the list."},
            "is_on_bench": {"type": "boolean"},
            "confirm_token": {"type": "string"},
        },
        "required": ["slug"],
        "additionalProperties": False,
    },
    scopes=["site"],
    annotations=DESTRUCTIVE,
)
def upsert_project(ctx, arguments):
    slug = arguments["slug"]
    project = Project.objects.filter(slug=slug).first()
    is_new = project is None
    if is_new:
        if not arguments.get("name"):
            raise ToolError("name is required when creating a project.")
        project = Project(slug=slug)
    was_public = project.is_public
    related = [find_project(item) for item in arguments["related"]] if "related" in arguments else None

    before = {field: getattr(project, field) for field in _FIELDS}
    for field in _FIELDS:
        if field in arguments:
            setattr(project, field, arguments[field])
    try:
        project.full_clean()
    except ValidationError as exc:
        problems = [
            message if field == "__all__" else f"{field}: {message}"
            for field, errors in exc.message_dict.items()
            for message in errors
        ]
        raise ToolError(" ".join(problems)) from None

    if project.is_public and not was_public and not check_confirm_token(ctx, "upsert_project", arguments):
        changes = {
            field: {"from": None if is_new else before[field], "to": getattr(project, field)}
            for field in _FIELDS
            if field in arguments and (is_new or before[field] != getattr(project, field))
        }
        return {
            "message": (
                f"Nothing changed yet. This would make {project.name} PUBLIC: anyone could see its name, "
                "description, links, bench notes, and commit messages, and that its posts belong to it. "
                "To go ahead, call upsert_project again with confirm_token."
            ),
            "plan": {"action": "create" if is_new else "update", "slug": slug, "changes": changes},
            "confirm_token": make_confirm_token(ctx, "upsert_project", arguments),
        }

    message = f"{'Created' if is_new else 'Updated'} {project.name}. It is {_visibility(project)}."
    with transaction.atomic():
        project.save()
        if related is not None:
            project.related_projects.set(related)
        if arguments.get("is_on_bench") and not project.is_on_bench:
            previous = project.put_on_bench()
            message += " It is on the bench." + (f" It replaced {previous.name}." if previous else "")
        elif arguments.get("is_on_bench") is False and project.is_on_bench:
            project.take_off_bench()
            message += " It is off the bench."
    return {"message": message, "project": _details(project)}
