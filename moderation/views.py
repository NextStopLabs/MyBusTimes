"""In-site ban appeal page.

Banned users are site-wide read-only (all POSTs blocked) except for a
small allow-list in ``ModerationMiddleware`` - ``/appeal/`` is on that
list, so this is the one form a banned user can still submit without
emailing support or using Discord.
"""

import logging

from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods
from django_ratelimit.decorators import ratelimit

from . import services
from .models import BanAppeal

logger = logging.getLogger(__name__)

APPEAL_MIN_LENGTH = 20
APPEAL_MAX_LENGTH = 4000


def _appeal_context(request):
    """Ban info for the appeal page (works for user, IP and device bans)."""
    user = request.user if getattr(request, 'user', None) and request.user.is_authenticated else None
    user_id = getattr(user, 'pk', None)
    ip = services.get_storage_ip(request)
    try:
        fps = services.get_device_fps(request)
    except Exception:
        fps = []
    status = services.get_status(user_id=user_id, ip=ip, fps=fps)

    active_bans = []
    warning_points = 0
    warning_threshold = services.warning_threshold()
    warnings = []
    if user is not None:
        try:
            active_bans = services.user_active_bans(user)
        except Exception:
            active_bans = []
        try:
            warning_points = services.active_warning_points(user)
        except Exception:
            warning_points = 0
        try:
            warnings = services.user_warnings(user, limit=10)
        except Exception:
            warnings = []

    if user is not None:
        appeals = list(BanAppeal.objects.filter(user=user).order_by('-created_at')[:10])
        pending = next((a for a in appeals if a.is_pending), None)
    else:
        appeals = []
        if ip:
            appeals = list(
                BanAppeal.objects.filter(user__isnull=True, ip_address=ip).order_by('-created_at')[:10]
            )
        pending = next((a for a in appeals if a.is_pending), None)

    # Expiry for display: prefer the user site-ban, else the cached status.
    # Keep a real datetime for the template date filter (never a raw
    # ISO string with microseconds) plus the string fallback.
    expires_at = status.get('expires_at')
    permanent = bool(status.get('permanent'))
    primary_ban = active_bans[0] if active_bans else None
    expires_dt = None
    if primary_ban is not None:
        expires_dt = primary_ban.expires_at
        expires_at = primary_ban.expires_at.isoformat() if primary_ban.expires_at else None
        permanent = primary_ban.expires_at is None
    if expires_dt is None and expires_at:
        try:
            from django.utils.dateparse import parse_datetime
            expires_dt = parse_datetime(expires_at)
        except Exception:
            expires_dt = None

    return {
        'moderation_status': status,
        'is_banned': bool(status.get('banned')),
        'ban_reasons': status.get('reasons') or [],
        'ban_expires_at': expires_at,
        'ban_expires_dt': expires_dt,
        'ban_permanent': permanent,
        'active_bans': active_bans,
        'primary_ban': primary_ban,
        'warning_points': warning_points,
        'warning_threshold': warning_threshold,
        'warnings': warnings,
        'appeals': appeals,
        'pending_appeal': pending,
        'appeal_min_length': APPEAL_MIN_LENGTH,
        'appeal_max_length': APPEAL_MAX_LENGTH,
        # The appeal page renders its own tailored status card, so the
        # site-wide banner in mbtbase is hidden here to avoid showing the
        # same ban message twice.
        'hide_banned_banner': True,
    }


@require_http_methods(['GET', 'POST'])
@ratelimit(key='ip', method='POST', rate='3/h', block=True)
def appeal_page(request):
    ctx = _appeal_context(request)
    user = request.user if getattr(request, 'user', None) and request.user.is_authenticated else None

    if request.method == 'POST':
        message = (request.POST.get('message') or '').strip()
        contact_email = (request.POST.get('contact_email') or '').strip()
        if user is not None and not contact_email:
            contact_email = (getattr(user, 'email', '') or '').strip()

        # One pending appeal at a time - no appeal spam while staff review.
        if ctx['pending_appeal'] is not None:
            messages.error(request, 'You already have an appeal awaiting review. Please wait for staff to respond.')
            return redirect('ban-appeal')

        if len(message) < APPEAL_MIN_LENGTH:
            messages.error(request, f'Please explain in at least {APPEAL_MIN_LENGTH} characters so staff can review your case.')
            return render(request, 'moderation/appeal.html', {**ctx, 'draft_message': message, 'draft_email': contact_email})

        if len(message) > APPEAL_MAX_LENGTH:
            messages.error(request, f'Please keep your appeal under {APPEAL_MAX_LENGTH} characters.')
            return render(request, 'moderation/appeal.html', {**ctx, 'draft_message': message, 'draft_email': contact_email})

        if user is None and not contact_email:
            messages.error(request, 'Please leave an email address so staff can reply to your appeal.')
            return render(request, 'moderation/appeal.html', {**ctx, 'draft_message': message, 'draft_email': contact_email})

        if not ctx['is_banned'] and ctx['pending_appeal'] is None and not ctx['appeals']:
            messages.info(request, 'Your account is not currently banned - no appeal is needed.')
            return redirect('ban-appeal')

        ip = services.get_storage_ip(request)
        fp = None
        try:
            fps = services.get_device_fps(request) or []
            fp = fps[0] if fps else None
        except Exception:
            pass

        primary_ban = ctx.get('primary_ban')
        reasons = ctx.get('ban_reasons') or []
        with transaction.atomic():
            appeal = BanAppeal.objects.create(
                user=user,
                ban=primary_ban,
                ban_reason_snapshot='; '.join(r for r in reasons if r)[:2000],
                message=message[:APPEAL_MAX_LENGTH],
                contact_email=(contact_email or None),
                ip_address=ip,
                fingerprint=(fp or '')[:128] or None,
            )
        try:
            services.log_event(
                subject=user, action='appeal_submitted',
                details=f'Appeal #{appeal.pk} submitted ({len(message)} chars).',
                ban=primary_ban, ip=ip,
                meta={'appeal_id': appeal.pk},
            )
        except Exception:
            logger.exception('Failed to log appeal submission')
        # Confirmation email ("we have your appeal") - never blocks the submit.
        try:
            services.notify_appeal_received(appeal)
        except Exception:
            logger.exception('Failed to send appeal receipt')
        if contact_email:
            messages.success(request, 'Appeal submitted - we have emailed you a confirmation. Staff will review it, please check back here for the decision.')
        else:
            messages.success(request, 'Appeal submitted. Staff will review it - please check back here for the decision.')
        return redirect('ban-appeal')

    return render(request, 'moderation/appeal.html', ctx)


@staff_member_required
def appeal_queue(request):
    """Staff inbox: pending appeals first, then recently decided."""
    pending = list(
        BanAppeal.objects.filter(status=BanAppeal.STATUS_PENDING)
        .select_related('user', 'ban', 'decided_by')
        .order_by('created_at')[:100]
    )
    decided = list(
        BanAppeal.objects.exclude(status=BanAppeal.STATUS_PENDING)
        .select_related('user', 'ban', 'decided_by')
        .order_by('-decided_at', '-created_at')[:50]
    )
    return render(request, 'moderation/appeal_queue.html', {
        'pending': pending,
        'decided': decided,
    })


@staff_member_required
@require_http_methods(['POST'])
def appeal_decide(request, pk):
    appeal = get_object_or_404(BanAppeal, pk=pk)
    decision = (request.POST.get('decision') or '').strip().lower()
    note = (request.POST.get('decision_note') or '').strip()
    try:
        ok, message = services.decide_appeal(appeal, decision, actor=request.user, note=note)
    except Exception:
        logger.exception('Failed to decide appeal %s', pk)
        messages.error(request, 'Something went wrong deciding the appeal.')
        return redirect('ban-appeal-queue')
    if ok:
        messages.success(request, message)
    else:
        messages.error(request, message)
    return redirect('ban-appeal-queue')
