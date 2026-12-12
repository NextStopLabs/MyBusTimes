def ticket_notifications(request):
    """Unread ticket-notification count for the site nav (one cheap query)."""
    user = getattr(request, "user", None)
    if not getattr(user, "is_authenticated", False):
        return {}
    try:
        from .models import Notification
        return {
            "ticket_unread_notifications": Notification.objects.filter(
                user=user, is_read=False
            ).count(),
        }
    except Exception:
        return {}
