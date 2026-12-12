from django.apps import AppConfig
from django.db.models.signals import post_migrate


def _seed_staff_perms(sender, **kwargs):
    # Auto-create every permission in the catalogue so nobody ever has to
    # add them by hand (Django admin or shell). Runs after migrations.
    try:
        from .permissions import ensure_staff_permissions

        ensure_staff_permissions()
    except Exception:
        pass


class AdminDashConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'admin_dash'

    def ready(self):
        # Seed after migrations run. (We deliberately do NOT query the DB
        # directly here: Django discourages DB access in ready(), and the
        # roles views also call ensure_staff_permissions() on every load,
        # so visiting /admin/roles/ self-heals anything missing.)
        post_migrate.connect(_seed_staff_perms, sender=self)