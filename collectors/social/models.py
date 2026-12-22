from django.db import models

from blog.models import Comment, Post


class SocialPost(models.Model):
    """One of the owner's posts on another network and the post it is here.

    Rows are never deleted. ``post`` becomes null when the post here is deleted
    for good, which is how the collectors know not to import it again.
    """

    MASTODON = Post.MASTODON
    BLUESKY = Post.BLUESKY
    NETWORK_CHOICES = [(MASTODON, "Mastodon"), (BLUESKY, "Bluesky")]

    ORIGIN = "origin"; THREAD = "thread"; CROSSPOST = "crosspost"; SYNDICATED = "syndicated"
    ROLE_CHOICES = [
        (ORIGIN, "Imported as a post"),
        (THREAD, "Continues an imported post"),
        (CROSSPOST, "Same as a post imported from another network"),
        (SYNDICATED, "Copy of a post written here"),
    ]
    PARTS = (ORIGIN, THREAD)  # roles whose content makes up the post here

    network = models.CharField(max_length=16, choices=NETWORK_CHOICES)
    remote_id = models.CharField(max_length=255, help_text="instance/status id on Mastodon, at:// URI on Bluesky.")
    url = models.URLField(max_length=2000, blank=True, default="")
    role = models.CharField(max_length=16, choices=ROLE_CHOICES)
    post = models.ForeignKey(Post, null=True, blank=True, on_delete=models.SET_NULL, related_name="social_posts")
    copy_of = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="copies", help_text="For a cross-post."
    )
    published_on = models.DateTimeField()

    # What was imported
    title = models.CharField(max_length=255, blank=True, default="")
    content = models.TextField(blank=True, default="", help_text="Markdown.")
    text = models.TextField(blank=True, default="", help_text="Plain text, to recognize cross-posts.")
    tags = models.JSONField(default=list, blank=True)
    images = models.JSONField(default=list, blank=True, help_text="key, url, alt, file and tries for each image.")
    images_pending = models.BooleanField(default=False)
    fingerprint = models.CharField(
        max_length=64, blank=True, default="", help_text="The post as last written here, to notice local edits."
    )
    gone_at = models.DateTimeField(null=True, blank=True, help_text="When it was found deleted on the network.")

    # Re-reading its reactions
    counts = models.CharField(max_length=64, blank=True, default="", help_text="Likes/reposts/replies at the last read.")
    synced_at = models.DateTimeField(null=True, blank=True)
    next_sync_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["published_on", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["network", "remote_id"], name="collectors_social_post_unique"),
        ]
        indexes = [
            models.Index(fields=["network", "published_on"]),
            models.Index(fields=["network", "next_sync_at"]),
        ]

    def __str__(self):
        return f"{self.network} {self.remote_id}"


class SocialAuthor(models.Model):
    """Someone who reacted to a post. Deleted along with their last reaction."""

    network = models.CharField(max_length=16, choices=SocialPost.NETWORK_CHOICES)
    remote_id = models.CharField(max_length=512, help_text="Actor URI on Mastodon, DID on Bluesky.")
    name = models.CharField(max_length=255)
    handle = models.CharField(max_length=255)
    url = models.URLField(max_length=2000, blank=True, default="")
    avatar_url = models.URLField(max_length=2000, blank=True, default="")
    # A copy, because showing the original would tell that server about every visitor here.
    avatar = models.FileField(upload_to="uploads/avatars/", blank=True)
    avatar_source = models.URLField(max_length=2000, blank=True, default="", help_text="Where the copy came from.")
    avatar_tried_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["network", "remote_id"], name="collectors_social_author_unique"),
        ]

    def __str__(self):
        return self.handle


class SocialResponseQuerySet(models.QuerySet):
    def visible(self):
        """The only responses the public may see."""
        return self.filter(status=Comment.APPROVED)

    def replies(self):
        return self.filter(kind=SocialResponse.REPLY)

    def awaiting_moderation(self):
        return self.filter(status=Comment.PENDING)


class SocialResponse(models.Model):
    """A like, repost or reply to one of the owner's posts on another network.

    Statuses are a comment's. One that a moderator removed keeps its row, so
    that reading the post again doesn't bring it back.
    """

    LIKE = "like"; REPOST = "repost"; REPLY = "reply"
    KIND_CHOICES = [(LIKE, "Like"), (REPOST, "Repost"), (REPLY, "Reply")]

    STATUS_CHOICES = Comment.STATUS_CHOICES
    TRANSITIONS = Comment.TRANSITIONS
    AKISMET_CLASSIFICATIONS = Comment.AKISMET_CLASSIFICATIONS
    can_transition_to = Comment.can_transition_to
    transition_to = Comment.transition_to

    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name="social_responses")
    social_post = models.ForeignKey(SocialPost, on_delete=models.CASCADE, related_name="responses")
    network = models.CharField(max_length=16, choices=SocialPost.NETWORK_CHOICES)
    remote_id = models.CharField(max_length=512)
    kind = models.CharField(max_length=16, choices=KIND_CHOICES)
    author = models.ForeignKey(SocialAuthor, null=True, on_delete=models.SET_NULL, related_name="responses")
    is_owner = models.BooleanField(default=False, help_text="Written by this site's owner.")
    content = models.TextField(blank=True, default="", help_text="Plain text.")
    url = models.URLField(max_length=2000, blank=True, default="")
    published_on = models.DateTimeField(null=True, blank=True, help_text="Not every network says when a like was made.")
    parent = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL, related_name="children")
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=Comment.PENDING)
    akismet_classification = models.CharField(max_length=32, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    objects = SocialResponseQuerySet.as_manager()

    class Meta:
        ordering = ["created_at", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["network", "remote_id"], name="collectors_social_response_unique"),
        ]
        indexes = [
            models.Index(fields=["post", "status"]),
            models.Index(fields=["status", "kind"]),
        ]

    def __str__(self):
        return f"{self.kind} on {self.post}"

    @property
    def when(self):
        return self.published_on or self.created_at
