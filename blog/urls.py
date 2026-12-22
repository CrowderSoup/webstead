from django.urls import path
from .feeds import posts_feed
from . import views

urlpatterns = [
    path("post/<slug:slug>/delete/", views.delete_post, name="delete_post"),
    path("post/<slug:slug>/delete", views.delete_post),
    path("", views.posts_index, name="posts"),
    path("post/<slug:slug>/", views.post, name="post"),
    path("post/<slug:slug>", views.post),
    path("post/<slug:slug>/comment/", views.comment_create, name="comment_create"),
    path("post/<slug:slug>/comment", views.comment_create),
    path("tag/<slug:tag>", views.posts_by_tag, name="posts_by_tag"),
    path("tags/suggest/", views.tag_suggestions, name="tag_suggestions"),
    path("tags/suggest", views.tag_suggestions),
    path("tags/suggest-for-content/", views.suggest_tags_for_content, name="suggest_tags_for_content"),
    path("feed/", posts_feed, name="posts_feed"),
    path("feed", posts_feed),
]
