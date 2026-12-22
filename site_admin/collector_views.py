from django.conf import settings
from django.shortcuts import render
from django.views.decorators.http import require_GET

from collectors.bench import current_bench
from collectors.models import CollectorState, HiddenRepo

from .views import _staff_guard


@require_GET
def collector_list(request):
    """What is set up, how each collector's last run went, and what needs a decision."""
    guard = _staff_guard(request)
    if guard:
        return guard

    setup = [
        ("GitHub webhooks", bool(settings.GITHUB_WEBHOOK_SECRET), "GITHUB_WEBHOOK_SECRET"),
        ("Forgejo webhooks", bool(settings.FORGEJO_WEBHOOK_SECRET), "FORGEJO_WEBHOOK_SECRET"),
        ("Forgejo API", bool(settings.FORGEJO_URL), "FORGEJO_URL"),
        ("vTodo bench", bool(settings.VTODO_API_URL and settings.VTODO_API_TOKEN), "VTODO_API_URL and VTODO_API_TOKEN"),
    ]
    return render(
        request,
        "site_admin/collectors/index.html",
        {
            "states": CollectorState.objects.all(),
            "setup": setup,
            "hidden_repos": HiddenRepo.objects.filter(project__is_public=True).select_related("project"),
            "bench": current_bench(),
        },
    )
