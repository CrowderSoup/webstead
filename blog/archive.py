"""/writing/: every article, by year."""
from django.shortcuts import render

from core.theme_pages import TEMPLATES, theme_page


@theme_page("writing")
def archive(request):
    return render(request, TEMPLATES["writing"], {})
