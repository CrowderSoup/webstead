from django.apps import AppConfig


class WidgetsConfig(AppConfig):
    """What is left of the configurable widgets: their migrations.

    The code is gone, but the table and its rows stay in the database.
    """

    default_auto_field = "django.db.models.BigAutoField"
    name = "widgets"
