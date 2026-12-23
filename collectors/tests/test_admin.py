from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from collectors.models import CollectorState, HiddenRepo
from projects.models import Project


class CollectorPageTests(TestCase):
    url = "/admin/collectors/"

    def setUp(self):
        self.client.force_login(get_user_model().objects.create_user("owner", password="x", is_staff=True))

    def test_needs_staff(self):
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 302)

    def test_says_what_is_off_on_a_site_with_nothing_connected(self):
        response = self.client.get(self.url)
        self.assertContains(response, "Nothing has run yet.")
        self.assertContains(response, "Off: set", count=3)
        self.assertNotContains(response, "private repo")

    @override_settings(GITHUB_WEBHOOK_SECRET="hush-hush")
    def test_shows_runs_and_flags_but_no_secrets(self):
        CollectorState.objects.create(name="mastodon", last_success_at=timezone.now())
        CollectorState.objects.create(name="github-webhook", last_error="<b>Down</b>", last_error_at=timezone.now())
        project = Project.objects.create(name="App", is_public=True)
        HiddenRepo.objects.create(project=project)
        HiddenRepo.objects.create(project=Project.objects.create(name="Settled"))

        response = self.client.get(self.url)
        for text in ("mastodon", "Working", "Failing", "&lt;b&gt;Down&lt;/b&gt;"):
            self.assertContains(response, text)
        self.assertContains(response, reverse("site_admin:project_edit", args=[project.slug]))
        self.assertContains(response, "/collect/forge")
        self.assertContains(response, "Off: set", count=2)
        self.assertNotContains(response, "hush-hush")
        self.assertNotContains(response, "Settled")
