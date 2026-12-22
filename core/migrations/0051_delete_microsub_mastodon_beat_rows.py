from django.db import migrations
from django.utils import timezone

REMOVED_TASKS = [
    "microsub.tasks.poll_microsub_feeds",
    "mastodon_integration.tasks.poll_mastodon_timeline",
    "mastodon_integration.tasks.poll_mastodon_notifications",
]


def delete_beat_rows(apps, schema_editor):
    """Unschedule the removed polling tasks: beat keeps running rows that settings no longer list."""
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")
    PeriodicTasks = apps.get_model("django_celery_beat", "PeriodicTasks")

    deleted, _ = PeriodicTask.objects.filter(task__in=REMOVED_TASKS).delete()
    if deleted:
        # Beat reloads when this timestamp moves. The signal that moves it isn't
        # connected to historical models.
        PeriodicTasks.objects.update_or_create(ident=1, defaults={"last_update": timezone.now()})


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0050_remove_siteconfiguration_microsub_unfollow_removes_entries"),
        ("django_celery_beat", "0019_alter_periodictasks_options"),
    ]

    operations = [
        migrations.RunPython(delete_beat_rows, migrations.RunPython.noop),
    ]
