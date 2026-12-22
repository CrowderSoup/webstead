from unittest import mock

from django.db.backends.base.base import BaseDatabaseWrapper
from django.test.runner import DiscoverRunner

_close_if_unusable_or_obsolete = BaseDatabaseWrapper.close_if_unusable_or_obsolete


def _close_unless_in_transaction(connection):
    if not connection.in_atomic_block:
        _close_if_unusable_or_obsolete(connection)


class WebsteadTestRunner(DiscoverRunner):
    """
    Keep eagerly run Celery tasks from closing the test's own connection.

    Tasks call close_old_connections() because workers are long-lived. Under
    CELERY_TASK_ALWAYS_EAGER they run inside TestCase's transaction, where that
    call drops the connection because autocommit is off. In-memory SQLite
    ignores close(), so only other databases fail. Django's test Client
    disconnects close_old_connections for the same reason.

    This patches the connection method, not close_old_connections, so it works
    however a task module imports that function.
    """

    def setup_test_environment(self, **kwargs):
        super().setup_test_environment(**kwargs)
        self._close_patch = mock.patch.object(
            BaseDatabaseWrapper, "close_if_unusable_or_obsolete", _close_unless_in_transaction
        )
        self._close_patch.start()

    def teardown_test_environment(self, **kwargs):
        self._close_patch.stop()
        super().teardown_test_environment(**kwargs)
