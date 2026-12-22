from django.apps import AppConfig
from django.db.models.signals import post_save


def _project_saved(instance, raw=False, **_kwargs):
    if not raw and not instance.is_public:
        from .forge.digests import forget_private_project

        forget_private_project(instance)


class CollectorsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "collectors"

    def ready(self):
        post_save.connect(_project_saved, sender="projects.Project", dispatch_uid="collectors.project_saved")
