"""Answers to the small actions on a page: approve, skip, hide, undo.

``admin.js`` sends forms marked ``data-quick`` in the background and asks for
JSON. Without it the same form is an ordinary post, answered with a redirect.
"""

from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme


def wants_json(request):
    return "application/json" in request.headers.get("Accept", "")


def done(request, text, *, level="success", undo=None, to="site_admin:dashboard", **extra):
    """Say what happened. ``undo`` is (url, fields) that puts it back."""
    if wants_json(request):
        payload = {"text": text, "level": level, **extra}
        if undo:
            payload["undo"] = {"url": undo[0], "fields": undo[1]}
        return JsonResponse(payload)
    getattr(messages, level)(request, text)
    next_url = request.POST.get("next", "")
    if not url_has_allowed_host_and_scheme(next_url, {request.get_host()}, request.is_secure()):
        next_url = reverse(to)
    return redirect(next_url)


def failed(request, text, *, to="site_admin:dashboard"):
    if wants_json(request):
        return JsonResponse({"text": text, "level": "error"}, status=400)
    return done(request, text, level="error", to=to)
