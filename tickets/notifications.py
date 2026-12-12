"""Helpers for notifying ticket owners when staff reply."""
from __future__ import annotations

import logging

from django.conf import settings
from django.db import transaction
from django.urls import reverse

logger = logging.getLogger(__name__)

_REPLY_PREVIEW_LENGTH = 200


def _ticket_url(ticket_id: int) -> str:
    """Absolute URL for a ticket (fits Notification.url which is a URLField)."""
    base_url = getattr(settings, "BASE_URL", "https://www.mybustimes.cc").rstrip("/")
    try:
        path = reverse("ticket_detail", args=[ticket_id])
    except Exception:
        path = f"/tickets/{ticket_id}/"
    if path.startswith("http"):
        return path
    return f"{base_url}{path}"


def is_staff_reply(ticket, sender, sender_username: str | None = None) -> bool:
    """Return True if this message was written by staff (not the ticket owner).

    Anyone other than the ticket owner who can post in a ticket is staff by
    definition (owner + assigned team members / superusers are the only people
    with access). The owner replying to their own ticket never counts, even if
    the owner happens to be on a team.
    """
    owner_id = getattr(getattr(ticket, "user", None), "pk", None) or getattr(ticket, "user_id", None)
    owner_username = getattr(getattr(ticket, "user", None), "username", None)
    owner_email = (getattr(getattr(ticket, "user", None), "email", None) or "").strip().lower()
    ticket_sender_email = (getattr(ticket, "sender_email", None) or "").strip().lower()

    # Authenticated-user path (website).
    sender_id = getattr(sender, "pk", None)
    if sender_id and owner_id:
        if sender_id == owner_id:
            return False
        # Non-owner with access to someone else's ticket => staff reply.
        return True

    # API/Discord path: identity is a display name string.
    if sender_username:
        candidate = sender_username.strip()
        candidate_lower = candidate.lower()
        if owner_username and candidate_lower == owner_username.lower():
            return False
        if owner_email and candidate_lower == owner_email:
            return False
        if ticket_sender_email and candidate_lower == ticket_sender_email:
            return False
        # Any other named Discord reply is treated as a staff reply.
        return True

    # Fallback: authenticated sender with no owner on the ticket (email ticket).
    if sender_id and not owner_id:
        return True

    return False


def _recipient_emails(ticket) -> list[str]:
    """Collect email addresses that should be notified about a staff reply."""
    emails: list[str] = []
    user = getattr(ticket, "user", None)
    user_email = (getattr(user, "email", None) or "").strip() if user else ""
    if user_email and "@" in user_email:
        emails.append(user_email)
    sender_email = (getattr(ticket, "sender_email", None) or "").strip()
    if sender_email and "@" in sender_email and sender_email.lower() not in {e.lower() for e in emails}:
        emails.append(sender_email)
    return emails


def notify_staff_reply(ticket, sender_display_name: str, content: str | None) -> None:
    """Create an in-site Notification and send an email for a staff reply.

    Never raises: notifications must not break posting a ticket message.
    """
    try:
        from .models import Notification

        ticket_id = getattr(ticket, "pk", None)
        if not ticket_id:
            return

        preview = (content or "").strip().replace("\n", " ")
        if len(preview) > _REPLY_PREVIEW_LENGTH:
            preview = preview[:_REPLY_PREVIEW_LENGTH].rstrip() + "…"

        ticket_url = _ticket_url(ticket_id)
        staff_name = sender_display_name or "Staff"
        message = f"{staff_name} replied to your ticket #{ticket_id}"
        if preview:
            message += f": {preview}"

        # --- In-site notification (only for registered owners) ---
        owner = getattr(ticket, "user", None)
        owner_id = getattr(ticket, "user_id", None)
        if owner_id and owner is not None:
            try:
                Notification.objects.create(
                    user_id=owner_id,
                    message=message[:1000],
                    url=ticket_url,
                )
            except Exception:
                logger.exception("Failed to create ticket reply notification for ticket %s", ticket_id)

        # --- Email notification (registered owner and/or email-ticket address) ---
        recipients = _recipient_emails(ticket)
        if not recipients:
            return

        subject = f"New reply to your ticket #{ticket_id}"
        body_lines = [
            f"Hi,",
            "",
            f"{staff_name} has replied to your ticket #{ticket_id}.",
            "",
        ]
        if preview:
            body_lines += [f'"{preview}"', ""]
        body_lines += [
            f"View and reply here: {ticket_url}",
            "",
            "If you did not expect this message you can ignore this email.",
            "",
            "- The MyBusTimes Team",
        ]

        def _send():
            try:
                from django.core.mail import send_mail

                send_mail(
                    subject=subject,
                    message="\n".join(body_lines),
                    from_email=getattr(settings, "DEFAULT_FROM_EMAIL", "MyBusTimes <no-reply@mybustimes.cc>"),
                    recipient_list=recipients,
                    fail_silently=True,
                )
            except Exception:
                logger.exception("Failed to send ticket reply email for ticket %s", ticket_id)

        try:
            transaction.on_commit(_send)
        except Exception:
            _send()
    except Exception:
        logger.exception("Failed to notify ticket owner of staff reply")
