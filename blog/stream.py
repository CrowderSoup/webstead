"""/stream/: every kind of post in one chronological list."""
from django.shortcuts import render

from core.theme_pages import TEMPLATES, get_posts_index_url, redirect_keeping, theme_page


def _to_posts_index(request):
    return redirect_keeping(request, get_posts_index_url(), "kind", "tag")


@theme_page("stream", otherwise=_to_posts_index)
def stream(request):
    return render(request, TEMPLATES["stream"], {})
