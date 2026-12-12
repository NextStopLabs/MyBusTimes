"""Seed granular staff permissions and backfill legacy teams.

New permissions: user_unban, ip_view, ip_ban, ip_unban, appeal_review,
role_manage. Teams that already had user_ban keep their old behaviour
until an admin trims them in the Roles UI, so nothing locks out on
deploy. Teams with user_delete also get role_manage (leadership
bootstrap); superusers implicitly have everything.
"""

from django.db import migrations


NEW_PERMS = {
    "user_unban": "Lift bans, clear warnings, unban devices.",
    "ip_view": "See IP addresses in the staff portal.",
    "ip_ban": "Place IP bans.",
    "ip_unban": "Lift IP bans.",
    "appeal_review": "View and decide ban appeals (leadership).",
    "role_manage": "Manage roles, permissions and members (leadership).",
}

LEGACY_BAN_BACKFILL = ["user_unban", "ip_view", "ip_ban", "ip_unban", "appeal_review"]


def seed_and_backfill(apps, schema_editor):
    MBTAdminPermission = apps.get_model("main", "MBTAdminPermission")
    MBTTeam = apps.get_model("main", "MBTTeam")

    for name, desc in NEW_PERMS.items():
        MBTAdminPermission.objects.get_or_create(name=name, defaults={"description": desc})

    try:
        ban_perm = MBTAdminPermission.objects.filter(name="user_ban").first()
        delete_perm = MBTAdminPermission.objects.filter(name="user_delete").first()
    except Exception:
        return
    if not ban_perm:
        return

    backfill_perms = list(
        MBTAdminPermission.objects.filter(name__in=LEGACY_BAN_BACKFILL)
    )
    role_perm = MBTAdminPermission.objects.filter(name="role_manage").first()

    for team in MBTTeam.objects.all().prefetch_related("permissions"):
        try:
            names = set(team.permissions.values_list("name", flat=True))
        except Exception:
            continue
        if "user_ban" in names and backfill_perms:
            team.permissions.add(*backfill_perms)
        if delete_perm and "user_delete" in names and role_perm:
            team.permissions.add(role_perm)


def noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):
    dependencies = [
        ("main", "0062_alter_device_fingerprint_alter_device_first_seen_and_more"),
    ]

    operations = [
        migrations.RunPython(seed_and_backfill, noop),
    ]
