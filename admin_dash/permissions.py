"""Canonical staff permission catalogue for the staff portal.

A "role" in the staff portal is an ``MBTTeam`` row; the permissions a role
has are the ``MBTAdminPermission`` rows linked to it. This module is the
single source of truth for which permission names exist, what they mean,
and how they are grouped in the roles UI.

Granular moderation model (what the portal enforces):

* ``user_ban``   - place bans: account bans, warnings, device bans,
  feature bans, deactivating accounts.
* ``user_unban`` - lift bans: unban accounts, clear warnings, unban
  devices, reactivate accounts.
* ``ip_view``    - see IP addresses anywhere in the staff portal.
  Without it IPs are hidden (not even masked values are shown).
* ``ip_ban``     - place IP bans (works without ``ip_view`` - the IP
  itself stays hidden, the button still works server-side).
* ``ip_unban``   - lift IP bans.
* ``appeal_review`` - view/decide ban appeals (reserved for leadership).
* ``role_manage``   - create/edit roles, assign permissions and members.

Backwards compatibility: older installs only have ``user_ban``. A data
migration backfills the new permissions onto teams that already had
``user_ban`` so nothing breaks; admins then trim the mod role down
(remove ``user_unban`` / ``ip_*`` / ``appeal_review``) via the roles UI.
"""

STAFF_PERMISSIONS = [
    # Access
    {"name": "admin_dash", "label": "Access staff dashboard",
     "description": "Enter the staff portal at all.", "group": "Access"},
    # Users & moderation
    {"name": "user_view", "label": "View users",
     "description": "Search users, open user pages, view timelines and logs.", "group": "Users & moderation"},
    {"name": "user_ban", "label": "Ban / warn users",
     "description": "Ban accounts, issue warnings, ban devices, apply feature bans, deactivate accounts.",
     "group": "Users & moderation"},
    {"name": "user_unban", "label": "Unban / clear warnings",
     "description": "Lift account/device bans, clear warnings, reactivate accounts. Give only to mod managers and above.",
     "group": "Users & moderation"},
    {"name": "ip_view", "label": "See IP addresses",
     "description": "Show last IPs, device IPs, banned IPs and appeal IPs. Without this, IPs are hidden entirely.",
     "group": "Users & moderation"},
    {"name": "ip_ban", "label": "Ban IPs",
     "description": "Place IP bans from a user page (works even without ip_view - the address stays hidden).",
     "group": "Users & moderation"},
    {"name": "ip_unban", "label": "Unban IPs",
     "description": "Lift single or all IP bans for a user.", "group": "Users & moderation"},
    {"name": "appeal_review", "label": "Review ban appeals",
     "description": "View the appeal queue and approve/deny appeals. Reserved for leadership.",
     "group": "Users & moderation"},
    {"name": "user_edit", "label": "Edit users",
     "description": "Edit profiles, badges and admin notes.", "group": "Users & moderation"},
    {"name": "user_data_export", "label": "Download user data (GDPR)",
     "description": "Download a user's GDPR data export. Highly sensitive - leadership only.",
     "group": "Users & moderation"},
    {"name": "user_data_email", "label": "Email user data (GDPR)",
     "description": "Email a GDPR data export to the user. Highly sensitive - leadership only.",
     "group": "Users & moderation"},
    {"name": "user_delete", "label": "Delete users",
     "description": "Permanently delete accounts. Leadership only.", "group": "Users & moderation"},
    # Roles
    {"name": "role_manage", "label": "Manage roles",
     "description": "Create/edit roles, choose which permissions each role has, add/remove members. Leadership only.",
     "group": "Roles"},
    # Content
    {"name": "applications_view", "label": "View applications",
     "description": "View and decide staff applications.", "group": "Content"},
    {"name": "vehicle_view", "label": "View vehicles",
     "description": "Browse the vehicle queue.", "group": "Content"},
    {"name": "vehicle_publish", "label": "Approve vehicles",
     "description": "Publish pending vehicles.", "group": "Content"},
    {"name": "vehicle_edit", "label": "Edit vehicles", "description": "", "group": "Content"},
    {"name": "vehicle_delete", "label": "Delete vehicles", "description": "", "group": "Content"},
    {"name": "vehicle_replace", "label": "Replace vehicles", "description": "", "group": "Content"},
    {"name": "livery_view", "label": "View liveries",
     "description": "Browse the livery queue.", "group": "Content"},
    {"name": "livery_publish", "label": "Approve liveries",
     "description": "Publish pending liveries.", "group": "Content"},
    {"name": "livery_edit", "label": "Edit liveries", "description": "", "group": "Content"},
    {"name": "livery_delete", "label": "Delete liveries", "description": "", "group": "Content"},
    {"name": "livery_replace", "label": "Replace liveries", "description": "", "group": "Content"},
    {"name": "forum_manage", "label": "Manage forum",
     "description": "Moderate threads/posts, resync Discord.", "group": "Content"},
    # Ads
    {"name": "ad_view", "label": "View ads", "description": "", "group": "Ads"},
    {"name": "ad_add", "label": "Add ads", "description": "", "group": "Ads"},
    {"name": "ad_edit", "label": "Edit ads", "description": "", "group": "Ads"},
    {"name": "ad_delete", "label": "Delete ads", "description": "", "group": "Ads"},
    # System
    {"name": "feature_toggle_view", "label": "View feature toggles", "description": "", "group": "System"},
    {"name": "feature_toggle_enable", "label": "Enable features", "description": "", "group": "System"},
    {"name": "feature_toggle_disable", "label": "Disable features", "description": "", "group": "System"},
    {"name": "feature_toggle_maintenance", "label": "Maintenance mode", "description": "", "group": "System"},
    {"name": "restart_web", "label": "Restart web service", "description": "", "group": "System"},
]

PERMISSION_GROUPS = ["Access", "Users & moderation", "Roles", "Content", "Ads", "System"]

#: Teams holding ``user_ban`` get these on migration so behaviour is
#: preserved until an admin trims the role down in the UI.
LEGACY_BAN_BACKFILL = ["user_unban", "ip_view", "ip_ban", "ip_unban", "appeal_review"]


def catalogue_names():
    return [p["name"] for p in STAFF_PERMISSIONS]


def grouped_permissions():
    groups = []
    for group in PERMISSION_GROUPS:
        items = [p for p in STAFF_PERMISSIONS if p["group"] == group]
        if items:
            groups.append({"group": group, "perms": items})
    return groups


def ensure_staff_permissions():
    """Create any missing MBTAdminPermission rows. Safe to call repeatedly."""
    from main.models import MBTAdminPermission

    for entry in STAFF_PERMISSIONS:
        MBTAdminPermission.objects.get_or_create(
            name=entry["name"],
            defaults={"description": entry.get("description", "")},
        )


def get_user_perm_names(user):
    """Return the set of staff permission names for a user."""
    if not user or not getattr(user, "is_authenticated", False):
        return set()
    if getattr(user, "is_superuser", False):
        return set(catalogue_names())
    team = getattr(user, "mbt_team", None)
    # mbt_team may be an id if select_related wasn't used; fetch perms safely.
    if team is None:
        return set()
    try:
        return set(team.permissions.values_list("name", flat=True))
    except Exception:
        return set()


def has_perm(user, perm_name):
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "is_superuser", False):
        return True
    return perm_name in get_user_perm_names(user)
