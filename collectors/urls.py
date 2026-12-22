from django.urls import path

from . import views

urlpatterns = [
    path("collect/forge", views.forge_webhook, name="forge_webhook"),
]
