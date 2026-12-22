from unittest import mock

from django.test import override_settings
from kombu.exceptions import OperationalError

from collectors.forge.api import ForgeAPIError
from collectors.models import CollectorState, HiddenRepo
from projects.models import ForgeCommit, Project

from .forge import ZERO, ForgeTestCase, api_commit, sha


class ReceiverTests(ForgeTestCase):
    def test_stores_a_signed_push(self):
        response = self.deliver(self.push(self.commit(2, "Add a thing\n\nDetails")))

        self.assertEqual((response.status_code, response.json()), (202, {"ok": True}))
        commit = ForgeCommit.objects.get()
        self.assertEqual((commit.project, commit.sha, commit.subject), (self.project, sha(2), "Add a thing"))
        self.assertEqual(commit.authored_at.isoformat(), "2026-12-15T17:00:00+00:00")
        self.assertIsNotNone(CollectorState.objects.get(name="github-webhook").last_success_at)

    def test_rejects_a_bad_signature_before_looking_at_the_body(self):
        for body in (self.push(self.commit(2)), b"not json"):
            self.assertEqual(self.deliver(body, secret="wrong").status_code, 403)
        self.assertEqual(self.client.post("/collect/forge", b"{}", content_type="application/json").status_code, 403)
        self.assertFalse(ForgeCommit.objects.exists())
        self.assertFalse(CollectorState.objects.exists())

    def test_a_forge_without_a_secret_is_rejected_like_a_bad_signature(self):
        wrong = self.deliver(self.push(), secret="wrong")
        with override_settings(GITHUB_WEBHOOK_SECRET=""):
            for secret in ("gh-secret", " "):
                response = self.deliver(self.push(self.commit(2)), secret=secret)
                self.assertEqual((response.status_code, response.content), (403, wrong.content))

    def test_each_forge_has_its_own_secret(self):
        self.assertEqual(self.deliver(self.push(), forge="forgejo", secret="gh-secret").status_code, 403)
        self.assertEqual(self.deliver(self.push(), forge="github", secret="fj-secret").status_code, 403)

    def test_forgejo_is_told_apart_from_github(self):
        Project.objects.create(name="Other", forge="forgejo", repo_name="me/app", is_public=True)
        payload = self.push(self.commit(2), total_commits=1)
        del payload["forced"]
        self.use_api(compare=[])
        self.assertEqual(self.deliver(payload, forge="forgejo").status_code, 202)
        self.assertEqual(ForgeCommit.objects.get().project.name, "Other")

    def test_answers_the_same_for_unknown_and_private_repos(self):
        Project.objects.create(name="Secret", forge="github", repo_name="me/secret")
        known = self.deliver(self.push())
        for name in ("me/secret", "me/unheard-of"):
            payload = self.push(self.commit(2), repository=self.repo(full_name=name, id=99))
            response = self.deliver(payload)
            self.assertEqual((response.status_code, response.content), (known.status_code, known.content))
        self.assertFalse(ForgeCommit.objects.exists())
        self.assertEqual(Project.objects.count(), 2)

    def test_ping_records_that_the_webhook_works(self):
        self.assertEqual(self.deliver({"zen": "Hi", "repository": self.repo()}, "ping").status_code, 202)
        self.assertIsNotNone(CollectorState.objects.get(name="github-webhook").last_success_at)

    def test_form_encoding_is_explained(self):
        response = self.deliver(b"payload=%7B%7D", content_type="application/x-www-form-urlencoded")
        self.assertEqual(response.status_code, 415)
        self.assertContains(response, "application/json", status_code=415)

    def test_rejects_bodies_that_are_not_objects_or_too_large(self):
        for body in (b"[]", b"{", b"\xff", b"[" * 200_000):
            self.assertEqual(self.deliver(body).status_code, 400)
        with mock.patch("collectors.views.MAX_BODY_BYTES", 10):
            self.assertEqual(self.deliver(self.push()).status_code, 413)

    def test_odd_payloads_are_harmless(self):
        for changes in (
            {"commits": None},
            {"commits": ["x", {"id": 5}, {"id": sha(2), "timestamp": "yesterday"}]},
            {"commits": [self.commit(3, date="0001-01-01T00:00:00+05:00")]},
            {"ref": 5, "before": {}, "after": []},
            {"repository": []},
            {"repository": {}},
        ):
            self.assertEqual(self.deliver(self.push(**changes)).status_code, 202)
        self.assertFalse(ForgeCommit.objects.exists())

    def test_repeated_failures_are_limited(self):
        for _ in range(20):
            self.assertEqual(self.deliver(b"{}", secret="wrong").status_code, 403)
        self.assertEqual(self.deliver(b"{}").status_code, 429)

    def test_a_broken_queue_fails_the_delivery(self):
        with mock.patch("collectors.views.collect_forge_event.delay", side_effect=OperationalError):
            self.assertEqual(self.deliver(self.push()).status_code, 503)

    def test_only_post(self):
        self.assertEqual(self.client.get("/collect/forge").status_code, 405)


class VisibilityTests(ForgeTestCase):
    def test_a_repo_turned_private_stops_collecting_and_flags_the_project(self):
        self.deliver(self.push(self.commit(2)))
        for hidden in ({"private": True}, {"visibility": "internal"}, {"internal": True}):
            self.deliver(self.push(self.commit(3), repository=self.repo(**hidden)))
            self.assertEqual(HiddenRepo.objects.get().project, self.project)
        self.assertEqual([c.sha for c in ForgeCommit.objects.all()], [sha(2)])
        self.project.refresh_from_db()
        self.assertTrue(self.project.is_public)

        self.deliver(self.push(self.commit(4)))
        self.assertFalse(HiddenRepo.objects.exists())
        self.assertEqual(ForgeCommit.objects.count(), 2)

    def test_a_visibility_event_is_enough(self):
        self.deliver({"action": "privatized", "repository": self.repo(private=True)}, "repository")
        self.assertTrue(HiddenRepo.objects.exists())

    def test_a_payload_that_does_not_say_counts_as_private(self):
        repo = self.repo()
        del repo["private"]
        self.deliver(self.push(self.commit(2), repository=repo))
        self.assertFalse(ForgeCommit.objects.exists())


class PushTests(ForgeTestCase):
    def shas(self):
        return set(ForgeCommit.objects.values_list("sha", flat=True))

    def test_the_same_push_twice_adds_nothing(self):
        for _ in range(2):
            self.deliver(self.push(self.commit(2), self.commit(3), self.commit(3)))
        self.assertEqual(self.shas(), {sha(2), sha(3)})
        self.assertEqual(self.api.calls, [])

    def test_only_the_default_branch_counts_and_it_is_learned(self):
        self.deliver(self.push(self.commit(2), ref="refs/heads/feature"))
        self.deliver(self.push(self.commit(3), ref="refs/heads/dev", repository=self.repo(default_branch="dev")))
        self.assertEqual(self.shas(), {sha(3)})
        self.project.refresh_from_db()
        self.assertEqual(self.project.default_branch, "dev")

    def test_deleting_the_branch_is_ignored(self):
        self.deliver(self.push(after=ZERO, deleted=True))
        self.assertEqual(self.api.calls, [])

    def forgejo_push(self, *commits, **changes):
        self.project.forge = "forgejo"
        self.project.save()
        payload = self.push(*commits, **changes)
        del payload["forced"]
        return self.deliver(payload, forge="forgejo")

    def test_fills_in_commits_the_event_left_out(self):
        def compare(base, head):
            return [api_commit(n) for n in (2, 3, 4)] if head == sha(4) else []

        api = self.use_api(compare=compare)
        self.forgejo_push(self.commit(4), total_commits=3)
        self.assertEqual(self.shas(), {sha(2), sha(3), sha(4)})
        self.assertIn(("compare", sha(1), sha(4)), api.calls)

    def test_fills_in_a_first_push_by_listing_the_branch(self):
        self.use_api(commit_pages=[[api_commit(3), api_commit(2)], [api_commit(1)]])
        self.forgejo_push(self.commit(3), total_commits=3, before=ZERO)
        self.assertEqual(self.shas(), {sha(1), sha(2), sha(3)})

    def test_a_github_push_at_the_limit_is_filled_in(self):
        self.use_api(compare=[api_commit(2), api_commit(3)])
        with mock.patch("collectors.forge.commits.GITHUB_MAX_COMMITS", 1):
            self.deliver(self.push(self.commit(3)))
        self.assertEqual(self.shas(), {sha(2), sha(3)})

    def test_an_unreachable_api_keeps_what_the_event_had_and_is_recorded(self):
        self.use_api(compare=ForgeAPIError("Forgejo answered with status 401."))
        self.forgejo_push(self.commit(4), total_commits=3)
        self.assertEqual(self.shas(), {sha(4)})
        self.assertIn("status 401", CollectorState.objects.get(name="forgejo-webhook").last_error)

    @override_settings(FORGEJO_URL="")
    def test_a_complete_forgejo_push_needs_no_api(self):
        self.forgejo_push(self.commit(4), total_commits=1)
        self.assertEqual(CollectorState.objects.get(name="forgejo-webhook").last_error, "")

    def test_a_force_push_removes_the_commits_it_dropped(self):
        self.deliver(self.push(self.commit(2), self.commit(3)))
        api = self.use_api(compare=[api_commit(3)])
        self.deliver(self.push(self.commit(4), before=sha(3), forced=True))
        self.assertEqual(self.shas(), {sha(2), sha(4)})
        self.assertEqual(api.calls, [("compare", "main", sha(3))])
