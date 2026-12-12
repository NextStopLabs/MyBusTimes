from .permissions import get_user_perm_names


def staff_perms(request):
    path = getattr(request, "path", "") or ""
    if not (path.startswith("/admin/") or path.startswith("/api-admin/")):
        return {}
    perms = get_user_perm_names(getattr(request, "user", None))
    return {
        "staff_perms": perms,
        "can_staff_admin_dash": "admin_dash" in perms or getattr(request.user, "is_superuser", False),
        "can_staff_user_view": "user_view" in perms,
        "can_staff_appeal_review": "appeal_review" in perms,
        "can_staff_role_manage": "role_manage" in perms,
        "can_staff_applications_view": "applications_view" in perms,
        "can_staff_vehicle_view": "vehicle_view" in perms,
        "can_staff_livery_view": "livery_view" in perms,
        "can_staff_forum_manage": "forum_manage" in perms,
        "can_staff_ad_view": "ad_view" in perms,
        "can_staff_feature_view": "feature_toggle_view" in perms,
    }
