from django.db import migrations

# The post kinds, and what a blank default_feed_kinds listed, when this was written.
KINDS = ["article", "note", "photo", "activity", "like", "repost", "reply", "event", "rsvp", "checkin", "bookmark"]
BLANK_KINDS = ["article", "note", "photo", "activity", "event", "checkin"]


def copy_default_feed_kinds(apps, schema_editor):
    """Give each kind the placement that keeps the site's default listing as it is.

    Kinds that weren't listed by default could still be filtered for, which is
    stream_only. release and digest are new, so they keep the code defaults.
    """
    SiteConfiguration = apps.get_model("core", "SiteConfiguration")
    for config in SiteConfiguration.objects.all():
        raw = config.default_feed_kinds
        listed = [kind.strip() for kind in raw.split(",") if kind.strip() in KINDS] if raw else BLANK_KINDS
        # A value with no valid kind in it filtered nothing, so everything was listed.
        listed = listed or KINDS
        config.feed_placement = {kind: "main_feed" if kind in listed else "stream_only" for kind in KINDS}
        config.save(update_fields=["feed_placement"])


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0060_siteconfiguration_feed_placement"),
    ]

    operations = [
        migrations.RunPython(copy_default_feed_kinds, migrations.RunPython.noop),
    ]
