from django.db import models

from blog.models import Post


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
