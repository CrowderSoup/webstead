import re
import markdown
from datetime import datetime
from html import unescape

from markdown.extensions.toc import TocExtension

from django.conf import settings
from django.db import models
from django.utils.text import slugify, Truncator
from django.utils.safestring import mark_safe
from django.utils.html import strip_tags
from django.utils import timezone
from django.urls import reverse
from django.contrib.contenttypes.fields import GenericRelation

from files.models import Attachment


def without_release_boilerplate(content):
    """Release notes without what GitHub generates around the changes: its
    headings, new contributors, the changelog link, and each line's author and URL."""
    content = re.sub(r"(?m)^\*\*Full Changelog\*\*:.*$", "", content)
    content = re.sub(r"(?m)^\* @\S+ made their first contribution in .*$", "", content)
    content = re.sub(r"(?mi)^#+ *(What['’]s Changed|New Contributors)\s*$", "", content)
    return re.sub(r"(?m)([.!?]?) by @\S+ in <?https?://\S+$", lambda match: match[1] or ".", content)


class InvalidTransition(ValueError):
    """A state change the model's state machine doesn't allow."""

    def __init__(self, current, target):
        self.current = current
        self.target = target
        super().__init__(f"can't go from {current} to {target}")


class Tag(models.Model):
    tag = models.SlugField(max_length=64, unique=True)
    
    def __str__(self):
        return self.tag

    class Meta:
        ordering = ['tag']

class PostQuerySet(models.QuerySet):
    def live(self):
        """Posts the public can see: not deleted, with a publish time that has passed.

        A release or digest is about its project and names it, so it is only
        public while the project is.
        """
        return self.filter(
            ~models.Q(kind__in=Post.PROJECT_KINDS) | models.Q(project=None) | models.Q(project__is_public=True),
            deleted=False,
            published_on__lte=timezone.now(),
        )


class Post(models.Model):
    ARTICLE = "article"; NOTE = "note"; PHOTO = "photo"; ACTIVITY = "activity"; LIKE = "like"; REPOST = "repost"; REPLY = "reply"; EVENT = "event"; RSVP = "rsvp"; CHECKIN = "checkin"; BOOKMARK = "bookmark"; RELEASE = "release"; DIGEST = "digest"
    KIND_CHOICES = [
        (ARTICLE, "Article"),
        (NOTE, "Note"),
        (PHOTO, "Photo"),
        (ACTIVITY, "Activity"),
        (LIKE, "Like"),
        (REPOST, "Repost"),
        (REPLY, "Reply"),
        (EVENT, "Event"),
        (RSVP, "RSVP"),
        (CHECKIN, "Check-in"),
        (BOOKMARK, "Bookmark"),
        (RELEASE, "Release"),
        (DIGEST, "Digest"),
    ]

    PROJECT_KINDS = (RELEASE, DIGEST)

    MANUAL = "manual"; STRAVA = "strava"; FORGEJO = "forgejo"; GITHUB = "github"; MASTODON = "mastodon"; BLUESKY = "bluesky"
    SOURCE_CHOICES = [
        (MANUAL, "Manual"),
        (STRAVA, "Strava"),
        (FORGEJO, "Forgejo"),
        (GITHUB, "GitHub"),
        (MASTODON, "Mastodon"),
        (BLUESKY, "Bluesky"),
        (DIGEST, "Weekly digest"),  # written here, from collected commits
    ]

    title = models.CharField(max_length=512)
    slug = models.SlugField(max_length=255, unique=True)
    kind = models.CharField(max_length=16, choices=KIND_CHOICES, default=ARTICLE)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    content = models.TextField()
    mf2 = models.JSONField(default=dict, blank=True)
    deleted = models.BooleanField(default=False)
    published_on = models.DateTimeField("date published", null=True, blank=True)
    tags = models.ManyToManyField(Tag)
    attachments = GenericRelation(Attachment, related_query_name="posts")
    like_of = models.URLField(blank=True)
    repost_of = models.URLField(blank=True)
    in_reply_to = models.URLField(blank=True)
    bookmark_of = models.URLField(blank=True)
    # May be private: public templates must use public_project instead.
    project = models.ForeignKey(
        "projects.Project", null=True, blank=True, on_delete=models.SET_NULL, related_name="posts"
    )
    # Where a collected post came from. Set by collectors, never by people.
    # db_default lets code from before these columns keep inserting mid-deploy.
    source = models.CharField(max_length=16, choices=SOURCE_CHOICES, default=MANUAL, db_default=MANUAL, editable=False)
    source_id = models.CharField(max_length=255, blank=True, default="", db_default="", editable=False)
    source_url = models.URLField(max_length=2000, blank=True, default="", db_default="", editable=False)
    went_live_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When go-live side effects (webmentions) were queued. "
            "Null on drafts and scheduled posts that haven't reached their time."
        ),
    )

    objects = PostQuerySet.as_manager()

    def __str__(self):
        return self.title

    def save(self, *args, **kwargs):
        timestamp = int(timezone.now().timestamp())

        if not self.slug:
            # Leave room for the timestamp and a de-dupe suffix under max_length.
            base = slugify(self.title)[:200].strip("-") or self.kind
            self.slug = self._unique_slug(f"{base}-{timestamp}")

        if not self.title:
            label = dict(self.KIND_CHOICES).get(self.kind, "Article")
            self.title = f"{label}: {timestamp}"

        super().save(*args, **kwargs)

    def _unique_slug(self, base):
        """``base``, or ``base-2``, ``base-3``… if another post already has it.

        Untitled posts saved in the same second (a fast Micropub client or an
        agent) would otherwise share a slug and fail the unique constraint.
        """
        slug = base
        suffix = 2
        while Post.objects.exclude(pk=self.pk).filter(slug=slug).exists():
            slug = f"{base}-{suffix}"
            suffix += 1
        return slug

    def get_absolute_url(self):
        return reverse("post", kwargs={"slug": self.slug})

    def _render(self):
        """The content as (html, toc), rendered once per instance and content."""
        source = (self.pk, self.content)
        cached = getattr(self, "_rendered", None)
        if cached and cached[0] == source:
            return cached[1:]

        toc = TocExtension(
            marker="",  # [TOC] in a post stays plain text
            # The post's id keeps heading ids unique on pages that show several
            # posts, and apart from the ids templates use.
            slugify=lambda text, separator: f"p{self.pk or ''}-{slugify(text, allow_unicode=True) or 'section'}",
        )
        md = markdown.Markdown(extensions=["fenced_code", "tables", toc])
        html = mark_safe(md.convert(self.content))
        entries = []
        pending = md.toc_tokens[::-1]
        while pending:
            token = pending.pop()
            entries.append({"level": token["level"], "id": token["id"], "title": unescape(token["name"])})
            pending.extend(token["children"][::-1])
        self._rendered = (source, html, entries)
        return html, entries

    def html(self):
        return self._render()[0]

    @property
    def toc(self):
        """Markdown headings in order, as {"level", "id", "title"} dicts. The
        ids match those in ``html()``; titles are plain text."""
        return self._render()[1]

    @property
    def reading_minutes(self):
        """At 230 words a minute, and at least 1."""
        return max(1, round(len(self.content.split()) / 230))

    def summary(self):
        """The start of the post as plain text, which a template has to escape."""
        html = self.html()
        if self.kind == self.RELEASE:
            html = markdown.markdown(without_release_boilerplate(self.content), extensions=["fenced_code", "tables"])
        return Truncator(unescape(strip_tags(html)).strip()).chars(500, truncate="...")
    
    def is_published(self):
        return self.published_on is not None

    def is_live(self):
        """Visible to the public. The same rule as ``PostQuerySet.live``."""
        return (
            not self.deleted
            and self.published_on is not None
            and self.published_on <= timezone.now()
            and not self.is_about_private_project
        )

    @property
    def is_about_private_project(self):
        """A release or digest that went out of sight with its project."""
        return self.kind in self.PROJECT_KINDS and self.project is not None and not self.project.is_public

    @property
    def public_project(self):
        """The post's project if the public may see it, else None."""
        return self.project if self.project and self.project.is_public else None

    @property
    def via(self):
        """Where a collected post came from, as {"source", "label", "url"}, else None.
        ``url`` is the original there, or empty."""
        if self.source in (self.MANUAL, self.DIGEST):
            return None
        # A release's address would name the repo.
        url = "" if self.project and not self.project.is_public else self.source_url
        return {"source": self.source, "label": self.get_source_display(), "url": url}

    @property
    def photo_attachments(self):
        return self.attachments.select_related("asset").filter(role="photo")

    @property
    def photos(self):
        """The same as a list. Runs no query if attachments__asset is prefetched."""
        return [attachment for attachment in self.attachments.all() if attachment.role == "photo"]

    @property
    def gpx_attachment(self):
        return self.attachments.select_related("asset").filter(role="gpx").first()
    
    class Meta:
        ordering = ['-published_on']
        constraints = [
            models.UniqueConstraint(
                fields=["source", "source_id"],
                condition=~models.Q(source_id=""),
                name="blog_post_unique_source",
            ),
        ]


class PostRevision(models.Model):
    """A post as it was just before one change, and who made that change.

    Written by ``blog.services`` for every mutation. The newest revision plus
    the live row give the latest diff; ``services.revert_to`` restores a
    revision's snapshot. A ``create`` revision has no snapshot (there was no
    post before it) and only records who created the post.
    """

    CREATE = "create"; UPDATE = "update"; STATUS = "status"; DELETE = "delete"; UNDELETE = "undelete"; REVERT = "revert"
    ACTION_CHOICES = [
        (CREATE, "Create"),
        (UPDATE, "Update"),
        (STATUS, "Status change"),
        (DELETE, "Delete"),
        (UNDELETE, "Undelete"),
        (REVERT, "Revert"),
    ]

    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name="revisions")
    created_at = models.DateTimeField(auto_now_add=True)
    action = models.CharField(max_length=16, choices=ACTION_CHOICES)
    change_summary = models.CharField(max_length=255, blank=True)
    snapshot = models.JSONField(null=True, blank=True)
    actor_source = models.CharField(max_length=16)
    actor_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    token = models.ForeignKey(
        "indieauth.IndieAuthAccessToken",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    client_id = models.CharField(max_length=2000, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.post_id} {self.action} @ {self.created_at:%Y-%m-%d %H:%M}"


class Comment(models.Model):
    PENDING = "pending"
    APPROVED = "approved"
    SPAM = "spam"
    REJECTED = "rejected"
    DELETED = "deleted"
    STATUS_CHOICES = [
        (PENDING, "Pending"),
        (APPROVED, "Approved"),
        (SPAM, "Spam"),
        (REJECTED, "Rejected"),
        (DELETED, "Deleted"),
    ]

    # Moderation state machine. A new comment starts PENDING, or SPAM when
    # Akismet flags it. Moderators move it freely between the review states;
    # DELETED is a soft delete and terminal.
    TRANSITIONS = {
        PENDING: {APPROVED, REJECTED, SPAM, DELETED},
        APPROVED: {REJECTED, SPAM, DELETED},
        REJECTED: {APPROVED, SPAM, DELETED},
        SPAM: {APPROVED, REJECTED, DELETED},
        DELETED: set(),
    }
    # What each move tells Akismet's training record; REJECTED leaves it alone.
    AKISMET_CLASSIFICATIONS = {APPROVED: "ham", SPAM: "spam", DELETED: "deleted"}

    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name="comments")
    author_name = models.CharField(max_length=255)
    author_email = models.EmailField(blank=True, null=True)
    author_url = models.URLField(max_length=2000, blank=True)
    content = models.TextField()
    excerpt = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.TextField(blank=True, default="")
    referrer = models.URLField(max_length=2000, blank=True)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=PENDING)
    akismet_score = models.FloatField(null=True, blank=True)
    akismet_classification = models.CharField(max_length=32, blank=True, default="")
    akismet_submit_hash = models.CharField(max_length=255, blank=True, default="")

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status"]),
            models.Index(fields=["created_at"]),
            models.Index(fields=["post"]),
        ]

    def __str__(self):
        return f"Comment by {self.author_name} on {self.post}"

    def can_transition_to(self, status):
        return status in self.TRANSITIONS[self.status]

    def transition_to(self, status):
        """Move to ``status`` and save. Returns False if already there.

        Raises InvalidTransition for a move the state machine doesn't allow
        (anything out of DELETED).
        """
        if status == self.status:
            return False
        if not self.can_transition_to(status):
            raise InvalidTransition(self.status, status)
        self.status = status
        fields = ["status"]
        if status in self.AKISMET_CLASSIFICATIONS:
            self.akismet_classification = self.AKISMET_CLASSIFICATIONS[status]
            fields.append("akismet_classification")
        self.save(update_fields=fields)
        return True
