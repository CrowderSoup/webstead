from django.db import migrations


class Migration(migrations.Migration):
    """Drop the model from Django's state only. Its table and data stay."""

    dependencies = [("widgets", "0001_initial")]

    operations = [
        migrations.SeparateDatabaseAndState(state_operations=[migrations.DeleteModel("WidgetInstance")]),
    ]
