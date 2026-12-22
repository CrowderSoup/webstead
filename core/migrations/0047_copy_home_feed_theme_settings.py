from django.db import migrations

# core.themes.DEFAULT_THEME_SLUG when this was written: a blank active_theme means this theme.
DEFAULT_THEME_SLUG = "webstead-default-2026"


def copy_home_feed_settings(apps, schema_editor):
    """Copy the active theme's stored home feed values onto the new site fields.

    Anything missing or malformed keeps the field default.
    """
    SiteConfiguration = apps.get_model("core", "SiteConfiguration")
    for config in SiteConfiguration.objects.all():
        if not isinstance(config.theme_settings, dict):
            continue
        stored = config.theme_settings.get(config.active_theme or DEFAULT_THEME_SLUG)
        if not isinstance(stored, dict):
            continue
        if stored.get("home_feed_mode") == "home":
            config.home_feed_mode = "home"
        if stored.get("home_feed_redirect") is True:
            config.home_feed_redirect = True
        config.save(update_fields=["home_feed_mode", "home_feed_redirect"])


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0046_siteconfiguration_home_feed"),
    ]

    operations = [
        migrations.RunPython(copy_home_feed_settings, migrations.RunPython.noop),
    ]
