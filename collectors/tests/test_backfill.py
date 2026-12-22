from datetime import datetime, timezone as dt_timezone
from io import StringIO

from django.core.management import CommandError, call_command

from blog.models import Post
from collectors.forge.api import RateLimited, release_data, repo_data
from collectors.models import CollectorState, ForgeRelease, HiddenRepo
from projects.models import ForgeCommit, Project

from .forge import ForgeTestCase, api_commit, sha


class BackfillTests(ForgeTestCase):
    def answers(self, **changes):
        release = {
            "id": 50, "tag_name": "v1.0.0", "name": "v1.0.0", "body": "First", "draft": False,
            "html_url": "https://github.com/me/app/releases/tag/v1.0.0", "published_at": "2020-05-01T00:00:00Z",
        }
        return {
            "repo": repo_data(self.repo()),
            "commit_pages": [[api_commit(3), api_commit(2)], [api_commit(1, date="2020-01-01T00:00:00Z")]],
            "releases": [release_data(release), release_data({**release, "id": 51, "tag_name": "v2", "draft": True})],
            "tags": [
                {"tag": "v1.0.0", "sha": sha(1), "date": None},
                {"tag": "v0.1.0", "sha": sha(9), "date": None},
                {"tag": "nightly", "sha": sha(3), "date": None},
            ],
            "commit": api_commit(9, date="2019-12-01T00:00:00Z"),
            **changes,
        }

    def run_command(self, *args):
        out = StringIO()
        call_command("backfill_forge", *args, stdout=out)
        return out.getvalue()

    def test_collects_history_with_its_own_dates(self):
        self.use_api(**self.answers())
        self.assertIn("App: 3 new commits, 1 releases created, 1 new version tags", self.run_command())
        self.assertEqual(ForgeCommit.objects.count(), 3)
        post = Post.objects.get()
        self.assertEqual((post.title, post.published_on.year), ("App v1.0.0", 2020))
        releases = {release.tag: release for release in ForgeRelease.objects.all()}
        self.assertEqual(releases["v1.0.0"].tagged_at, datetime(2020, 1, 1, tzinfo=dt_timezone.utc))
        self.assertEqual(releases["v0.1.0"].released_at.year, 2019)
        self.assertEqual(set(releases), {"v1.0.0", "v0.1.0"})

        self.assertIn("1 releases unchanged", self.run_command())
        self.assertEqual((ForgeCommit.objects.count(), Post.objects.count()), (3, 1))

    def test_a_deleted_post_does_not_come_back(self):
        self.use_api(**self.answers())
        self.run_command()
        Post.objects.all().delete()
        self.run_command()
        self.assertFalse(Post.objects.exists())

    def test_dry_run_saves_nothing(self):
        self.use_api(**self.answers())
        self.assertIn("3 new commits, 1 new releases, 2 new version tags", self.run_command("--dry-run"))
        for model in (ForgeCommit, Post, ForgeRelease, CollectorState):
            self.assertFalse(model.objects.exists())
        self.project.refresh_from_db()
        self.assertEqual(self.project.repo_id, "")

    def test_corrects_dates_and_drops_commits_that_left_the_branch(self):
        for n in (1, 8):
            ForgeCommit.objects.create(project=self.project, sha=sha(n), authored_at="2026-01-01T00:00:00Z")
        self.use_api(**self.answers())
        self.run_command()
        self.assertFalse(ForgeCommit.objects.filter(sha=sha(8)).exists())
        self.assertEqual(ForgeCommit.objects.get(sha=sha(1)).authored_at.year, 2020)

    def test_since_leaves_older_things_alone(self):
        ForgeCommit.objects.create(project=self.project, sha=sha(8), authored_at="2019-01-01T00:00:00Z")
        api = self.use_api(**self.answers(commit_pages=[[api_commit(3)]]))
        self.run_command("--since", "2026-01-01")
        self.assertIn(("commit_pages", "main", datetime(2026, 1, 1, tzinfo=dt_timezone.utc)), api.calls)
        self.assertEqual(ForgeCommit.objects.count(), 2)
        self.assertFalse(Post.objects.exists() or ForgeRelease.objects.exists())
        with self.assertRaises(CommandError):
            self.run_command("--since", "last week")

    def test_continues_after_a_rate_limit(self):
        second = Project.objects.create(name="B", forge="github", repo_name="me/b", is_public=True, repo_id="8")

        def repo(name):
            return repo_data(self.repo(full_name=name, id=7 if name == "me/app" else 8))

        limited = [[api_commit(3)], RateLimited("GitHub's rate limit is used up.", retriable=True)]
        branches = iter([[[api_commit(1)]], limited])
        self.use_api(**self.answers(repo=repo, releases=[], tags=[], commit_pages=lambda *_: next(branches)))
        with self.assertRaisesMessage(CommandError, "rate limit"):
            self.run_command()
        state = CollectorState.objects.get()
        self.assertIn("rate limit", state.last_error)
        self.assertEqual(state.cursor["done"], [self.project.pk])
        self.assertEqual(state.cursor["started"][str(second.pk)], {"page": 1})

        api = self.use_api(**self.answers(repo=repo, releases=[], tags=[], commit_pages=[[api_commit(3)], [api_commit(2)]]))
        self.assertIn("Continuing", self.run_command())
        self.assertEqual([call for call in api.calls if call[0] == "repo"], [("repo", "me/b")])
        self.assertEqual(second.commits.count(), 2)
        self.assertEqual(CollectorState.objects.get().cursor, {})

    def test_private_projects_and_repos_are_not_collected(self):
        Project.objects.create(name="Secret", slug="secret", forge="github", repo_name="me/secret")
        with self.assertRaisesMessage(CommandError, "no public project"):
            self.run_command("--project", "secret")
        api = self.use_api(repo=repo_data(self.repo(private=True)))
        with self.assertRaisesMessage(CommandError, "private"):
            self.run_command()
        self.assertEqual([call[0] for call in api.calls], ["repo"])
        self.assertTrue(HiddenRepo.objects.filter(project=self.project).exists())

    def test_a_reused_repo_name_is_refused(self):
        Project.objects.update(repo_id="5")
        self.use_api(**self.answers())
        with self.assertRaisesMessage(CommandError, "different repo"):
            self.run_command()
        self.assertFalse(ForgeCommit.objects.exists())

    def test_digests_only_on_request(self):
        self.use_api(**self.answers(commit_pages=[[api_commit(1, date="2020-01-01T00:00:00Z")]], releases=[], tags=[]))
        self.run_command()
        self.assertFalse(Post.objects.exists())
        self.assertIn("Digests: 1 created", self.run_command("--digests"))
        self.assertEqual(Post.objects.get().published_on, datetime(2020, 1, 6, 7, tzinfo=dt_timezone.utc))
