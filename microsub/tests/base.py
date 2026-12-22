from django.test import TestCase
from django.test.utils import override_settings


@override_settings(ROOT_URLCONF="microsub.tests.urls")
class MicrosubViewTestCase(TestCase):
    """The site answers 410 on the Microsub routes, so view tests mount the real ones."""
