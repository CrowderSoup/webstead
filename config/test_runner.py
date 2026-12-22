from unittest import mock

from django.db import connections
from django.test.runner import DiscoverRunner


def _close_old_connections():
    """django.db.close_old_connections, minus connections inside a transaction."""
    for conn in connections.all(initialized_only=True):
        if not conn.in_atomic_block:
            conn.close_if_unusable_or_obsolete()


class WebsteadTestRunner(DiscoverRunner):
    """
    Keep eagerly run Celery tasks from closing the test's own connection.

    Tasks call close_old_connections() because workers are long-lived. Under
    CELERY_TASK_ALWAYS_EAGER they run inside TestCase's transaction, where that
    call drops the connection because autocommit is off. In-memory SQLite
    ignores close(), so only other databases fail. Django's test Client
    disconnects close_old_connections for the same reason.

    Tasks import the function when they run, so patching django.db reaches them.
    """

    def setup_test_environment(self, **kwargs):
        super().setup_test_environment(**kwargs)
        self._close_patch = mock.patch("django.db.close_old_connections", _close_old_connections)
        self._close_patch.start()

    def teardown_test_environment(self, **kwargs):
        self._close_patch.stop()
        super().teardown_test_environment(**kwargs)
