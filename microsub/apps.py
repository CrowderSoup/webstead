from django.apps import AppConfig


class MicrosubConfig(AppConfig):
    """What is left of the Microsub server: its migrations.

    The code is gone, but the tables and their data stay in the database. The
    app stays installed because mastodon_integration.0001 depends on it.
    """

    default_auto_field = "django.db.models.BigAutoField"
    name = "microsub"
