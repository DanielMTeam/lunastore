from django.apps import AppConfig


class APIConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.api'
    verbose_name = 'API'

    def ready(self):
        from django.conf import settings

        if "drf_spectacular" in settings.INSTALLED_APPS:
            from . import schema  # noqa: F401
