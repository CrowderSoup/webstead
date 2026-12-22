from django.db import migrations


class Migration(migrations.Migration):
    """Drop the models from Django's state only. Their tables and data stay."""

    dependencies = [
        ("microsub", "0006_subscription_managed_fields"),
        # Drops the last foreign keys to microsub.Channel.
        ("mastodon_integration", "0006_drop_polling_fields"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.DeleteModel(name)
                for name in (
                    "EntrySearchToken",
                    "EntryCategory",
                    "MutedUser",
                    "BlockedUser",
                    "Entry",
                    "Subscription",
                    "Channel",
                )
            ]
        ),
    ]
