from django.db import migrations
from django.utils import timezone


def delete_rows(apps, schema_editor):
    """Unschedule the removed sync: beat keeps running rows that settings no longer list."""
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")
    PeriodicTasks = apps.get_model("django_celery_beat", "PeriodicTasks")

    deleted, _ = PeriodicTask.objects.filter(task="collectors.tasks.sync_vtodo_bench").delete()
    if deleted:
        # Beat reloads when this timestamp moves. The signal that moves it isn't
        # connected to historical models.
        PeriodicTasks.objects.update_or_create(ident=1, defaults={"last_update": timezone.now()})
    apps.get_model("collectors", "CollectorState").objects.filter(name="vtodo-bench").delete()


class Migration(migrations.Migration):

    dependencies = [
        ("collectors", "0005_social"),
        ("django_celery_beat", "0019_alter_periodictasks_options"),
    ]

    operations = [
        migrations.RunPython(delete_rows, migrations.RunPython.noop),
        migrations.DeleteModel(name="BenchSnapshot"),
    ]
