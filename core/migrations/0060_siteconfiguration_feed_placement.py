from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0051_delete_microsub_mastodon_beat_rows"),
    ]

    operations = [
        migrations.AddField(
            model_name="siteconfiguration",
            name="feed_placement",
            field=models.JSONField(blank=True, default=dict, help_text="Main feed kinds make up the default listing and RSS feed. Stream only kinds show when someone filters for them. Hidden kinds never show in a listing or feed, but each post's own URL still works.", verbose_name='Feed placement'),
        ),
    ]
