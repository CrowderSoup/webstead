from blog import services
from blog.models import Post
from collectors.forge.api import ForgeAPIError, release_data
from collectors.forge.releases import VERSION_TAG, latest_versions
from collectors.models import ForgeRelease
from projects.models import ForgeCommit, Project

from .forge import ZERO, ForgeTestCase, sha


class ReleaseTests(ForgeTestCase):
    def setUp(self):
        super().setUp()
        self.use_api(release=ForgeAPIError("Down"))

    def raw(self, tag="v1.0.0", **changes):
        return {
            "id": 50,
            "tag_name": tag,
            "name": tag,
            "body": "## Notes\n<script>x</script>",
            "html_url": f"https://github.com/me/app/releases/tag/{tag}",
            "draft": False,
            "prerelease": False,
            "created_at": "2026-11-01T00:00:00Z",
            "published_at": "2026-11-02T00:00:00Z",
            **changes,
        }

    def send(self, action="published", tag="v1.0.0", **changes):
        payload = {"action": action, "release": self.raw(tag, **changes), "repository": self.repo()}
        self.assertEqual(self.deliver(payload, "release").status_code, 202)

    def push_tag(self, tag, n=2, date="2026-10-31T00:00:00Z", **changes):
        head = self.commit(n, date=date)
        self.deliver(self.push(ref=f"refs/tags/{tag}", before=ZERO, after=sha(n), head_commit=head, **changes))

    def test_a_release_becomes_a_post(self):
        self.send(prerelease=True)
        post = Post.objects.get()
        self.assertEqual((post.kind, post.title, post.slug), ("release", "App v1.0.0", "app-v1-0-0"))
        self.assertEqual((post.source, post.source_id, post.project), ("github", "7:v1.0.0", self.project))
        self.assertEqual(post.source_url, "https://github.com/me/app/releases/tag/v1.0.0")
        self.assertEqual(post.published_on.isoformat(), "2026-11-02T00:00:00+00:00")
        self.assertNotIn("<script", post.html())
        self.assertTrue(post.is_live())
        self.assertEqual((post.forge_release.version, post.forge_release.prerelease), ("1.0.0", True))

    def test_repeats_and_edits_keep_one_post(self):
        for action in ("created", "published", "released", "published"):
            self.send(action)
        self.send("edited", body="Better")
        self.assertEqual(Post.objects.get().content, "Better")

    def test_drafts_are_ignored(self):
        self.send("created", draft=True, published_at=None)
        self.assertFalse(Post.objects.exists() or ForgeRelease.objects.exists())

    def test_a_name_that_says_more_than_the_tag_is_kept(self):
        self.send(name="App v1.0.0", body="")
        self.assertEqual(Post.objects.get().content, "Released v1.0.0.")
        self.send("edited", name="The *big* one", body="")
        self.assertEqual(Post.objects.get().content, "**The \\*big\\* one**")

    def test_the_forge_is_asked_so_late_events_cannot_undo_newer_ones(self):
        self.use_api(release=release_data(self.raw(body="Newest")))
        self.send(body="Old")
        self.send("deleted")  # from before it was published again
        post = Post.objects.get()
        self.assertEqual((post.content, post.deleted), ("Newest", False))

    def test_deleting_a_release_deletes_its_post_but_keeps_the_version(self):
        self.send()
        self.use_api()
        self.send("deleted")
        self.assertTrue(Post.objects.get().deleted)
        self.send("published")  # delivered again
        self.assertTrue(Post.objects.get().deleted)
        self.assertEqual(ForgeRelease.objects.get().release_id, "")

        self.use_api(release=release_data(self.raw(id=51)))
        self.send(id=51)  # made again for the same tag
        self.assertFalse(Post.objects.get().deleted)

    def test_a_release_turned_back_into_a_draft_is_withdrawn(self):
        self.send()
        self.send("unpublished", draft=True)
        self.assertTrue(Post.objects.get().deleted)

    def test_a_post_deleted_here_stays_away_even_for_a_new_project(self):
        self.send()
        Post.objects.get().delete()
        self.send("edited", body="x")
        self.project.delete()
        Project.objects.create(name="App", forge="github", repo_name="me/app", is_public=True)
        self.send()
        self.assertFalse(Post.objects.exists())

    def test_local_edits_win(self):
        self.send()
        services.update_post(services.Actor(), Post.objects.get(), replace={"content": ["Mine"]})
        self.send("edited", body="Theirs")
        self.send("deleted")
        post = Post.objects.get()
        self.assertEqual((post.content, post.deleted), ("Mine", False))

    def test_a_version_has_one_post_whether_the_tag_comes_first_or_last(self):
        self.push_tag("v1.0.0")
        self.assertFalse(Post.objects.exists())
        self.send()
        self.push_tag("v1.0.0")
        release = ForgeRelease.objects.get()
        self.assertEqual((release.sha, release.release_id, release.post), (sha(2), "50", Post.objects.get()))
        self.assertEqual(release.released_at.isoformat(), "2026-11-02T00:00:00+00:00")

    def test_a_release_moved_to_another_tag_keeps_its_post(self):
        self.send(tag="v1.0.0")
        self.push_tag("v1.0.1")
        self.send("edited", tag="v1.0.1")
        self.assertEqual(Post.objects.get().title, "App v1.0.1")
        self.assertEqual(ForgeRelease.objects.get().sha, sha(2))
        self.send(tag="v1.0.0", id=51)
        self.assertEqual(set(Post.objects.values_list("title", flat=True)), {"App v1.0.1", "App v1.0.0"})

    def test_only_version_tags_are_kept(self):
        for tag in ("v1.2", "1.2.3", "v2.0.0-rc.1", "2026.12.1", "v1.0b2"):
            self.assertTrue(VERSION_TAG.fullmatch(tag), tag)
        for tag in ("latest", "v1", "deploy-2026-12-01", "20261201"):
            self.assertFalse(VERSION_TAG.fullmatch(tag), tag)
        self.push_tag("latest")
        self.push_tag("v2.0.0-rc.1")
        release = ForgeRelease.objects.get()
        self.assertTrue(release.prerelease)
        self.assertEqual(release.url, "https://github.com/me/app/releases/tag/v2.0.0-rc.1")

    def test_a_deleted_tag_is_forgotten(self):
        self.push_tag("v1.0.0")
        self.deliver(self.push(ref="refs/tags/v1.0.0", before=sha(2), after=ZERO, deleted=True, head_commit=None))
        self.assertFalse(ForgeRelease.objects.exists())

    def test_private_projects_get_nothing(self):
        Project.objects.update(is_public=False)
        self.send()
        self.push_tag("v1.0.0")
        self.assertFalse(Post.objects.exists() or ForgeRelease.objects.exists())

    def test_latest_versions(self):
        self.push_tag("v0.9.0", date="2026-10-01T00:00:00Z")
        self.push_tag("v1.0.0", n=3)
        self.send(prerelease=True)
        for n, date in ((3, "2026-10-31T00:00:00Z"), (4, "2026-11-01T00:00:00Z"), (5, "2026-12-01T00:00:00Z")):
            ForgeCommit.objects.create(project=self.project, sha=sha(n), authored_at=date)
        Project.objects.create(name="No versions", is_public=True)

        with self.assertNumQueries(2):
            version = latest_versions([self.project])[self.project.pk]
        self.assertEqual((version.release.tag, version.commits_since), ("v1.0.0", 2))
        self.assertEqual(latest_versions(prereleases=False)[self.project.pk].release.tag, "v0.9.0")

        Project.objects.update(is_public=False)
        self.assertEqual(latest_versions(), {})
        self.assertEqual(list(latest_versions(include_private=True)), [self.project.pk])
