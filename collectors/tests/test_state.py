from django.test import TestCase

from collectors.models import CollectorState


class CollectorStateTests(TestCase):
    def test_success_saves_the_cursor_and_clears_the_error(self):
        CollectorState.objects.create(name="demo", last_error="Old")
        with CollectorState.run("demo") as state:
            state.cursor["since"] = "5"

        state = CollectorState.objects.get()
        self.assertEqual((state.cursor, state.last_error), ({"since": "5"}, ""))
        self.assertIsNotNone(state.last_success_at)

    def test_failure_keeps_the_cursor_and_records_the_error(self):
        CollectorState.objects.create(name="demo", cursor={"since": "5"})
        with self.assertRaises(ValueError), CollectorState.run("demo") as state:
            state.cursor["since"] = "9"
            raise ValueError("boom")

        state = CollectorState.objects.get()
        self.assertEqual((state.cursor, state.last_error), ({"since": "5"}, "ValueError: boom"))
        self.assertIsNone(state.last_success_at)
