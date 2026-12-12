from django.apps import AppConfig


class ModerationConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'moderation'
    verbose_name = 'Moderation'

    def ready(self):
        # Import signals (signup alt-check) if present. Keep import
        # failure non-fatal so `manage.py check` never breaks.
        try:
            from . import signals  # noqa: F401
        except Exception:
            pass
