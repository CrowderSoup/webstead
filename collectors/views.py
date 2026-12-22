import json
import time

from django.core.cache import cache
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from kombu.exceptions import OperationalError

from core.request_logs import client_ip

from .forge import webhook
from .tasks import collect_forge_event

# GitHub allows 25 MB, but real events are far smaller. For a bigger push, run
# manage.py backfill_forge.
MAX_BODY_BYTES = 5 * 1024 * 1024
MAX_FAILURES_PER_MINUTE = 20


@csrf_exempt
@require_POST
def forge_webhook(request):
    """``POST /collect/forge``: webhooks from GitHub and Forgejo.

    Every authentic event gets the same answer, whether or not a project uses
    it, and the work happens in Celery. Requests that fail the signature check
    get the same answer whether or not that forge is set up.
    """
    request._skip_analytics = True
    failures_key = f"forge-webhook-failures:{client_ip(request)}:{int(time.time() // 60)}"
    if cache.get(failures_key, 0) >= MAX_FAILURES_PER_MINUTE:
        return HttpResponse("Too many requests.", status=429, content_type="text/plain")

    try:
        length = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        length = 0
    body = request.read(MAX_BODY_BYTES + 1) if length <= MAX_BODY_BYTES else b""
    if length > MAX_BODY_BYTES or len(body) > MAX_BODY_BYTES:
        return HttpResponse("The payload is too large.", status=413, content_type="text/plain")

    forge = webhook.forge_of(request.headers)
    if not webhook.is_authentic(forge, request.headers, body):
        cache.add(failures_key, 0, timeout=120)
        try:
            cache.incr(failures_key)
        except ValueError:
            pass  # expired in between
        return HttpResponse("The signature doesn't match.", status=403, content_type="text/plain")

    if request.content_type != "application/json":
        # GitHub's default is a form; its delivery log shows this answer.
        return HttpResponse(
            "Set the webhook's content type to application/json.", status=415, content_type="text/plain"
        )
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        payload = None
    if not isinstance(payload, dict):
        return HttpResponse("The payload isn't a JSON object.", status=400, content_type="text/plain")

    event = webhook.reduce_event(forge, webhook.event_name(forge, request.headers), payload)
    if event:
        try:
            collect_forge_event.delay(event)
        except OperationalError:
            # A failed delivery can be sent again from the forge's settings.
            return HttpResponse("Try again later.", status=503, content_type="text/plain")
    return JsonResponse({"ok": True}, status=202)
