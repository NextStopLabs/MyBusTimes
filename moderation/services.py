"""Fast, single-lookup moderation checks plus ban/warn/alt services.

Page-load contract (the whole point of the rebuild):

* ``get_status()`` performs exactly ONE cache GET per page load.
* On a cache hit: ZERO database queries.
* On a cache miss: exactly ONE indexed query against :class:`Ban`
  (plus a cheap legacy fallback only while old rows still exist).
* Any ban/unban/warning change bumps a global version key, which
  implicitly invalidates every cached status (bans are rare; this keeps
  invalidation O(1) instead of tracking per-user/per-IP keys).

All heavier work (warning timelines, alt-link graphs, history) happens
only inside the admin dashboard for one user at a time, never on page
loads, and signup-alt detection runs off-request via ``on_commit``.
"""

import hashlib
import logging
import re
import uuid
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

logger = logging.getLogger(__name__)

STATUS_CACHE_TIMEOUT = int(getattr(settings, 'MODERATION_STATUS_CACHE_TIMEOUT', 90))
VERSION_KEY = 'mod:version:v1'
DEVICE_COOKIE_NAME = 'mbt_device_fp'


# ---------------------------------------------------------------------------
# Settings helpers
# ---------------------------------------------------------------------------

def warning_threshold():
    try:
        return max(1, int(getattr(settings, 'MODERATION_WARNING_THRESHOLD', 3)))
    except (TypeError, ValueError):
        return 3


def default_word_points():
    try:
        return max(1, int(getattr(settings, 'MODERATION_DEFAULT_WORD_POINTS', 1)))
    except (TypeError, ValueError):
        return 1


def auto_ban_days_default():
    """Default length (days) for warning-triggered bans. None = permanent."""
    value = getattr(settings, 'MODERATION_AUTO_BAN_DAYS', None)
    if value is None:
        return None
    try:
        value = int(value)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


# ---------------------------------------------------------------------------
# Request identity helpers (no DB here)
# ---------------------------------------------------------------------------

def _is_cloudflare_ip(ip):
    try:
        from main.cloudflare_ips import is_cloudflare_ip as _check
        return bool(_check(ip))
    except Exception:
        return False


def get_client_ip(request):
    ip = request.META.get('HTTP_CF_CONNECTING_IP')
    if ip:
        return ip.strip()
    xff = request.META.get('HTTP_X_FORWARDED_FOR')
    if xff:
        return xff.split(',')[0].strip()
    return (request.META.get('REMOTE_ADDR') or '').strip()


def get_storage_ip(request):
    ip = get_client_ip(request)
    if not ip or ip in ('127.0.0.1', '::1') or _is_cloudflare_ip(ip):
        return None
    return ip


def get_device_fps(request):
    """Return [primary_fp, derived_fp] without touching the database."""
    fps = []
    fp = request.META.get('HTTP_X_DEVICE_FINGERPRINT')
    if fp:
        fp = fp.strip()[:64]
    if not fp:
        cookie_fp = request.COOKIES.get(DEVICE_COOKIE_NAME)
        if cookie_fp:
            fp = cookie_fp.strip()[:64]
    generated = False
    if not fp:
        fp = getattr(request, '_generated_device_fp', None)
        if not fp:
            fp = uuid.uuid4().hex
            request._generated_device_fp = fp
        generated = True
    request._device_fp_generated = generated
    if fp:
        fps.append(fp)
        request.device_fingerprint = fp
    derived = getattr(request, 'derived_device_fp', None)
    if not derived:
        parts = []
        for header in (
            'HTTP_USER_AGENT', 'HTTP_ACCEPT_LANGUAGE', 'HTTP_ACCEPT',
            'HTTP_SEC_CH_UA', 'HTTP_SEC_CH_UA_MOBILE',
        ):
            value = request.META.get(header, '')
            if value:
                parts.append(value)
        if parts:
            derived = 'derived-' + hashlib.sha256('|'.join(parts).encode()).hexdigest()
            request.derived_device_fp = derived
    if derived and derived not in fps:
        fps.append(derived)
    return fps


# ---------------------------------------------------------------------------
# Cache versioning (O(1) invalidation)
# ---------------------------------------------------------------------------

def _version():
    try:
        version = cache.get(VERSION_KEY)
    except Exception:
        return 1
    if version is None:
        return 1
    return version


def bump_version():
    """Call after ANY ban/unban/warning-threshold change."""
    try:
        try:
            cache.incr(VERSION_KEY)
        except ValueError:
            cache.set(VERSION_KEY, 2, None)
    except Exception:
        pass


def _status_key(user_id, ip, fps):
    fp_hash = ''
    if fps:
        fp_hash = hashlib.sha1('|'.join(sorted(set(fps))).encode()).hexdigest()[:12]
    return f'mod:status:v{_version()}:u{user_id or 0}:i{ip or "-"}:d{fp_hash or "-"}'


# ---------------------------------------------------------------------------
# The single page-load check
# ---------------------------------------------------------------------------

EMPTY_STATUS = {
    'banned': False,
    'reasons': [],
    'user_ban_id': None,
    'ip_ban_id': None,
    'device_ban_id': None,
    'expires_at': None,
    'permanent': False,
    'features': [],
}


def get_status(user_id=None, ip=None, fps=None):
    """Return the cached moderation status for this request identity.

    Exactly one cache GET. On miss, exactly one indexed ``Ban`` query
    (+ legacy fallback queries only while legacy rows exist).

    Fail-open: if the moderation tables don't exist yet (migrations not
    applied) or the DB is unreachable, return EMPTY_STATUS instead of
    raising - moderation must never 500 the site or healthchecks.
    """
    fps = [f for f in (fps or []) if f]
    key = _status_key(user_id, ip, fps)
    try:
        cached = cache.get(key)
    except Exception:
        cached = None
    if isinstance(cached, dict):
        return cached
    try:
        status = _compute_status(user_id, ip, fps)
    except Exception:
        return dict(EMPTY_STATUS, features=[])
    try:
        cache.set(key, status, STATUS_CACHE_TIMEOUT)
    except Exception:
        pass
    return status


def _active_filter():
    now = timezone.now()
    return Q(active=True) & (Q(expires_at__isnull=True) | Q(expires_at__gt=now))


def _compute_status(user_id, ip, fps):
    from .models import Ban

    now = timezone.now()
    site_ban = None
    feature_set = set()

    conditions = Q()
    if user_id:
        conditions |= Q(kind=Ban.KIND_USER, user_id=user_id)
    if ip:
        conditions |= Q(kind=Ban.KIND_IP, ip_address=ip)
    if fps:
        conditions |= Q(kind=Ban.KIND_DEVICE, fingerprint__in=fps)
    if user_id:
        # Feature bans only ever target users.
        conditions |= Q(kind=Ban.KIND_USER, scope=Ban.SCOPE_FEATURE, user_id=user_id)

    if conditions:
        rows = list(
            Ban.objects.filter(_active_filter() & conditions).values(
                'id', 'kind', 'scope', 'feature', 'reason', 'expires_at',
            )[:50]
        )
    else:
        rows = []

    # Self-healing: timed bans that just expired are deactivated so the
    # admin timeline stays truthful and denormalised flags can resync.
    # Only runs when the user actually has ban rows (no extra queries
    # for clean users).
    if user_id and rows:
        _reap_expired_user_bans(user_id)

    # Legacy fallback: while old tables still hold rows that have not been
    # migrated (or dual-write missed something), honour them. Each branch
    # runs at most one EXISTS query and only on a cache miss, so page-load
    # cost stays at zero on cache hits.
    legacy_reasons = []
    if user_id and not any(r['kind'] == Ban.KIND_USER and r['scope'] == Ban.SCOPE_SITE for r in rows):
        if _legacy_user_banned(user_id):
            legacy_reasons.append('Account ban (legacy)')
    if ip and not any(r['kind'] == Ban.KIND_IP for r in rows):
        if _legacy_ip_banned(ip):
            legacy_reasons.append('IP ban (legacy)')
    if fps and not any(r['kind'] == Ban.KIND_DEVICE for r in rows):
        _fp, _reason = _legacy_device_ban(fps)
        if _fp:
            legacy_reasons.append('Device ban (legacy)')
    if user_id:
        for feat in _legacy_feature_bans(user_id):
            feature_set.add(feat)

    for row in rows:
        if row['scope'] == Ban.SCOPE_FEATURE and row['feature']:
            feature_set.add(row['feature'])
        elif row['scope'] == Ban.SCOPE_SITE and site_ban is None:
            site_ban = row

    if site_ban is None and not legacy_reasons:
        if not feature_set:
            return dict(EMPTY_STATUS, features=[])
        return dict(EMPTY_STATUS, features=sorted(feature_set))

    reasons = []
    if site_ban and site_ban.get('reason'):
        reasons.append(site_ban['reason'])
    reasons.extend(legacy_reasons)

    expires_at = site_ban['expires_at'] if site_ban else None
    return {
        'banned': True,
        'reasons': reasons,
        'user_ban_id': site_ban['id'] if site_ban and site_ban['kind'] == Ban.KIND_USER else None,
        'ip_ban_id': site_ban['id'] if site_ban and site_ban['kind'] == Ban.KIND_IP else None,
        'device_ban_id': site_ban['id'] if site_ban and site_ban['kind'] == Ban.KIND_DEVICE else None,
        'expires_at': expires_at.isoformat() if expires_at else None,
        'permanent': expires_at is None,
        'features': sorted(feature_set),
    }


def _reap_expired_user_bans(user_id):
    """Deactivate expired active bans for a user; resync the denormalised flag."""
    from .models import Ban
    try:
        expired_ids = list(
            Ban.objects.filter(
                active=True, user_id=user_id,
                expires_at__isnull=False, expires_at__lte=timezone.now(),
            ).values_list('pk', flat=True)[:100]
        )
    except Exception:
        return
    if not expired_ids:
        return
    now = timezone.now()
    try:
        Ban.objects.filter(pk__in=expired_ids).update(
            active=False, lifted_at=now, lift_reason='Expired',
        )
    except Exception:
        return
    try:
        from django.contrib.auth import get_user_model
        user = get_user_model().objects.filter(pk=user_id).first()
        if user is not None:
            _sync_user_flag(user)
    except Exception:
        pass
    bump_version()


def _legacy_user_banned(user_id):
    try:
        from django.contrib.auth import get_user_model
        user = get_user_model().objects.filter(pk=user_id).values('banned', 'banned_date').first()
    except Exception:
        return False
    if not user or not user.get('banned'):
        return False
    # Fail closed: the denormalised ``banned`` flag means banned. The date
    # field has historically held both "banned on" and "banned until"
    # values, so a past date must NOT silently un-ban the user here -
    # expiry is authoritative via the Ban table (which resyncs/clears this
    # flag). Treating a stale flag as "not banned" is what let banned
    # accounts keep using the site.
    return True


def _legacy_ip_banned(ip):
    try:
        from main.models import BannedIps
        return BannedIps.objects.filter(ip_address=ip).exists()
    except Exception:
        return False


def _legacy_device_ban(fps):
    try:
        from main.models import DeviceBan
        row = DeviceBan.objects.filter(fingerprint__in=fps, active=True).values('fingerprint', 'reason').first()
    except Exception:
        return None, None
    if not row:
        return None, None
    return row['fingerprint'], row.get('reason')


def _legacy_feature_bans(user_id):
    try:
        from django.contrib.auth import get_user_model
        user = get_user_model().objects.filter(pk=user_id).first()
        if not user:
            return []
        return list(user.banned_from.values_list('name', flat=True))
    except Exception:
        return []


def is_feature_banned(status_or_user, feature=None, user_id=None):
    """Check a feature ban against a cached status dict (zero queries)."""
    if isinstance(status_or_user, dict):
        features = status_or_user.get('features') or []
        return feature in features
    status = get_status(user_id=user_id)
    return feature in (status.get('features') or [])


# ---------------------------------------------------------------------------
# Ban / unban operations (admin + auto-moderation). All bump the version.
# ---------------------------------------------------------------------------

def _sync_user_flag(user):
    """Keep ``CustomUser.banned*`` denormalised for old templates/admin."""
    try:
        from .models import Ban
        row = (
            Ban.objects.filter(
                _active_filter(), kind=Ban.KIND_USER,
                scope=Ban.SCOPE_SITE, user_id=user.pk,
            ).order_by('-created_at').values('reason', 'expires_at').first()
        )
    except Exception:
        return
    try:
        if row:
            user.banned = True
            user.banned_reason = row.get('reason') or ''
            user.banned_date = row.get('expires_at')
        else:
            # Ban table is the source of truth (legacy rows were migrated).
            # Clear the denormalised flag whenever no active Ban remains.
            user.banned = False
            user.banned_reason = ''
            user.banned_date = None
        user.save(update_fields=['banned', 'banned_reason', 'banned_date'])
    except Exception:
        pass
    try:
        from django.core.cache import cache as _cache
        _cache.delete(f'u_sub:{user.pk}')
    except Exception:
        pass


def log_event(subject=None, actor=None, action='note', details='', ban=None,
               warning=None, ip=None, meta=None):
    from .models import ModEvent
    try:
        return ModEvent.objects.create(
            subject=subject, actor=actor, action=action,
            details=details or '', ban=ban, warning=warning,
            ip_address=ip, meta=meta or {},
        )
    except Exception:
        logger.exception('Failed to write moderation event')
        return None


def _send_user_email(user, subject, message):
    """Send an email to a user, never raising (moderation must not break)."""
    try:
        email = (getattr(user, "email", "") or "").strip()
        if not email or "@" not in email:
            return
        from django.core.mail import send_mail
        send_mail(
            subject=subject,
            message=message,
            from_email=getattr(settings, "DEFAULT_FROM_EMAIL", "MyBusTimes <no-reply@mybustimes.cc>"),
            recipient_list=[email],
            fail_silently=True,
        )
    except Exception:
        logger.exception("Failed to send moderation email to user %s", getattr(user, "pk", "?"))


class _SimpleUser:
    """Minimal stand-in carrying pk/username/email for the email helper."""

    def __init__(self, pk, username, email):
        self.pk = pk
        self.username = username
        self.email = email


def _schedule_user_email(user_id, subject, message):
    """Send after the current transaction commits (or immediately)."""
    try:
        from django.contrib.auth import get_user_model

        def _send():
            try:
                row = get_user_model().objects.filter(pk=user_id).values("email", "username").first()
                if not row or not (row.get("email") or "").strip():
                    return
                _send_user_email(
                    _SimpleUser(user_id, row.get("username") or "there", row.get("email")),
                    subject,
                    message,
                )
            except Exception:
                logger.exception("Failed to send scheduled moderation email to user %s", user_id)

        try:
            transaction.on_commit(_send)
        except Exception:
            _send()
    except Exception:
        pass


def _ban_expiry_line(expires_at):
    if expires_at is None:
        return "Duration: Permanent"
    try:
        local = timezone.localtime(expires_at)
        return f'Expires: {local.strftime("%d %b %Y, %H:%M %Z")}'
    except Exception:
        return f"Expires: {expires_at}"


def _notify_site_ban(user, reason, expires_at, source="manual"):
    try:
        user_id = getattr(user, "pk", None)
        username = getattr(user, "username", None) or "there"
        if not user_id:
            return
        base_url = getattr(settings, "BASE_URL", "https://www.mybustimes.cc").rstrip("/")
        if source == "warning":
            intro = "Your MyBusTimes account has been automatically banned after reaching the warning-points threshold."
        else:
            intro = "Your MyBusTimes account has been banned."
        message = (
            f"Hi {username},\n\n"
            f"{intro}\n\n"
            f'Reason: {reason or "No reason given"}\n'
            f"{_ban_expiry_line(expires_at)}\n\n"
            "While banned you can still read most of the site, but you cannot post, vote, "
            "or use interactive features.\n\n"
            "If you believe this was a mistake you can appeal here:\n"
            f"{base_url}/appeal/\n\n"
            "Or contact support@mybustimes.cc.\n\n"
            "- The MyBusTimes Team\n"
        )
        _schedule_user_email(user_id, "Your MyBusTimes account has been banned", message)
    except Exception:
        logger.exception("Failed to schedule ban email for user %s", getattr(user, "pk", "?"))


def _notify_warning(user, points, reason, total, threshold, triggered_ban):
    try:
        user_id = getattr(user, "pk", None)
        username = getattr(user, "username", None) or "there"
        if not user_id:
            return
        if triggered_ban is not None:
            extra = (
                f"\nThis warning took you to {total} points (threshold is {threshold}), "
                "so your account has also been banned. You will receive a separate email "
                "about the ban.\n"
            )
        elif total >= threshold - 1:
            extra = (
                f"\nYou now have {total} of {threshold} warning points. One more warning "
                "may result in an automatic ban.\n"
            )
        else:
            extra = f"\nYou now have {total} of {threshold} warning points.\n"
        message = (
            f"Hi {username},\n\n"
            "You have received a warning on MyBusTimes.\n\n"
            f'Reason: {reason or "No reason given"}\n'
            f"Points for this warning: {points}\n"
            f"{extra}\n"
            "Please review the site rules to avoid further action. "
            "If you believe this was a mistake, contact support@mybustimes.cc.\n\n"
            "- The MyBusTimes Team\n"
        )
        _schedule_user_email(user_id, "You have received a warning on MyBusTimes", message)
    except Exception:
        logger.exception("Failed to schedule warning email for user %s", getattr(user, "pk", "?"))


def notify_appeal_received(appeal):
    """Email the appellant confirming we have their appeal. Never raises."""
    try:
        appeal_id = getattr(appeal, 'pk', None)
        if not appeal_id:
            return
        user = getattr(appeal, 'user', None)
        user_id = getattr(user, 'pk', None)
        if user_id:
            username = getattr(user, 'username', None) or 'there'
        else:
            username = 'there'
        email = (getattr(appeal, 'contact_email', '') or '').strip()
        base_url = getattr(settings, 'BASE_URL', 'https://www.mybustimes.cc').rstrip('/')
        try:
            submitted = timezone.localtime(appeal.created_at).strftime('%d %b %Y, %H:%M %Z')
        except Exception:
            submitted = str(getattr(appeal, 'created_at', ''))
        message = (
            f'Hi {username},\n\n'
            'We have received your MyBusTimes ban appeal '
            f'(appeal #{appeal_id}, submitted {submitted}).\n\n'
            'Our staff team will review it. You can check the status any time here:\n'
            f'{base_url}/appeal/\n\n'
            'Please do not submit another appeal while you wait - '
            'it slows the review down.\n\n'
            'You can also contact support@mybustimes.cc.\n\n'
            '- The MyBusTimes Team\n'
        )
        subject = f'We have received your ban appeal (#{appeal_id})'
        if user_id:
            _schedule_user_email(user_id, subject, message)
        elif email and '@' in email:
            def _send():
                try:
                    _send_user_email(_SimpleUser(None, username, email), subject, message)
                except Exception:
                    logger.exception('Failed to send appeal receipt to %s', email)
            try:
                transaction.on_commit(_send)
            except Exception:
                _send()
    except Exception:
        logger.exception('Failed to schedule appeal receipt for appeal %s',
                         getattr(appeal, 'pk', '?'))


def notify_appeal_decision(appeal):
    """Email the appellant with the approve/deny outcome. Never raises."""
    try:
        from .models import BanAppeal
        appeal_id = getattr(appeal, 'pk', None)
        if not appeal_id:
            return
        status = getattr(appeal, 'status', None)
        if status not in (BanAppeal.STATUS_APPROVED, BanAppeal.STATUS_DENIED):
            return
        user = getattr(appeal, 'user', None)
        user_id = getattr(user, 'pk', None)
        username = (getattr(user, 'username', None) or 'there') if user_id else 'there'
        note = (getattr(appeal, 'decision_note', '') or '').strip()
        base_url = getattr(settings, 'BASE_URL', 'https://www.mybustimes.cc').rstrip('/')
        if status == BanAppeal.STATUS_APPROVED:
            subject = f'Your ban appeal was approved (#{appeal_id})'
            message = (
                f'Hi {username},\n\n'
                'Good news - your MyBusTimes ban appeal '
                f'(appeal #{appeal_id}) has been approved and your ban has been lifted.\n\n'
                'You now have full access to the site again. '
                'Please review the site rules to avoid further action.\n\n'
                'If you have any questions, contact support@mybustimes.cc.\n\n'
                '- The MyBusTimes Team\n'
            )
        else:
            try:
                submitted = timezone.localtime(appeal.created_at).strftime('%d %b %Y, %H:%M %Z')
            except Exception:
                submitted = str(getattr(appeal, 'created_at', ''))
            ban = getattr(appeal, 'ban', None)
            if ban is not None and getattr(ban, 'active', False):
                ban_line = f'\n{_ban_expiry_line(getattr(ban, "expires_at", None))}\n'
            else:
                ban_line = ''
            staff_note = f'\nStaff response: {note}\n' if note else ''
            subject = f'Decision on your ban appeal (#{appeal_id})'
            message = (
                f'Hi {username},\n\n'
                'Your MyBusTimes ban appeal '
                f'(appeal #{appeal_id}, submitted {submitted}) has been reviewed '
                'and we are keeping the ban in place.'
                f'{ban_line}{staff_note}\n'
                'If there are further circumstances you think staff should consider, '
                'you may submit a new appeal here:\n'
                f'{base_url}/appeal/\n\n'
                'You can also contact support@mybustimes.cc.\n\n'
                '- The MyBusTimes Team\n'
            )
        if user_id:
            _schedule_user_email(user_id, subject, message)
        else:
            email = (getattr(appeal, 'contact_email', '') or '').strip()
            if not email or '@' not in email:
                return
            def _send():
                try:
                    _send_user_email(_SimpleUser(None, username, email), subject, message)
                except Exception:
                    logger.exception('Failed to send appeal decision to %s', email)
            try:
                transaction.on_commit(_send)
            except Exception:
                _send()
    except Exception:
        logger.exception('Failed to schedule appeal decision for appeal %s',
                         getattr(appeal, 'pk', '?'))


def _expiry_from_days(days):
    if days is None:
        return None
    try:
        days = int(days)
    except (TypeError, ValueError):
        return None
    if days <= 0:
        return None
    return timezone.now() + timedelta(days=days)


def ban_user(user, reason='', expires_at=None, actor=None, source='manual',
             ban_ip=False, ban_devices=False, ip=None, duration_days=None):
    """Create (or refresh) a site ban for a user. Returns the Ban."""
    from .models import Ban
    from main.models import BannedIps

    if duration_days is not None and expires_at is None:
        expires_at = _expiry_from_days(duration_days)
    with transaction.atomic():
        ban, _ = Ban.objects.update_or_create(
            kind=Ban.KIND_USER, scope=Ban.SCOPE_SITE, user=user, active=True,
            defaults={
                'reason': reason or '', 'expires_at': expires_at,
                'created_by': actor, 'source': source,
                'lifted_at': None, 'lifted_by': None, 'lift_reason': None,
            },
        )
        log_event(subject=user, actor=actor, action='site_ban',
                  details=reason or '', ban=ban,
                  meta={'expires_at': expires_at.isoformat() if expires_at else None,
                        'source': source})
        if ban_ip and ip:
            ban_ip_address(ip, reason=reason, related_user=user, actor=actor, source=source)
        if ban_devices:
            ban_user_devices(user, reason=reason, actor=actor, source=source)
    _sync_user_flag(user)
    # Dual-write legacy flag rows so old code paths keep working.
    try:
        user.banned = True
        user.banned_reason = reason or ''
        user.banned_date = expires_at
        user.save(update_fields=['banned', 'banned_reason', 'banned_date'])
    except Exception:
        pass
    bump_version()
    try:
        _notify_site_ban(user, reason, expires_at, source)
    except Exception:
        pass
    return ban


def unban_user(user, actor=None, reason=''):
    from .models import Ban
    now = timezone.now()
    bans = list(Ban.objects.filter(
        kind=Ban.KIND_USER, scope=Ban.SCOPE_SITE, user=user, active=True,
    ))
    for ban in bans:
        ban.active = False
        ban.lifted_at = now
        ban.lifted_by = actor
        ban.lift_reason = reason or ''
        try:
            ban.save(update_fields=['active', 'lifted_at', 'lifted_by', 'lift_reason'])
        except Exception:
            pass
    log_event(subject=user, actor=actor, action='site_unban', details=reason or '')
    try:
        user.banned = False
        user.banned_reason = ''
        user.banned_date = None
        user.save(update_fields=['banned', 'banned_reason', 'banned_date'])
    except Exception:
        pass
    bump_version()
    return len(bans)


def ban_ip_address(ip, reason='', related_user=None, actor=None, source='manual',
                   duration_days=None, expires_at=None):
    from .models import Ban
    if not ip:
        return None
    try:
        import ipaddress as _ipmod
        parsed = _ipmod.ip_address(ip)
        # Never ban loopback/private/reserved ranges (dev/docker IPs and
        # Cloudflare edge IPs would nuke everyone behind them).
        if parsed.is_loopback or parsed.is_private or parsed.is_reserved or parsed.is_multicast:
            return None
    except ValueError:
        return None
    except Exception:
        pass
    try:
        from main.cloudflare_ips import is_cloudflare_ip
        if is_cloudflare_ip(ip):
            return None
    except Exception:
        pass
    if duration_days is not None and expires_at is None:
        expires_at = _expiry_from_days(duration_days)
    with transaction.atomic():
        ban, _ = Ban.objects.update_or_create(
            kind=Ban.KIND_IP, scope=Ban.SCOPE_SITE, ip_address=ip, active=True,
            defaults={
                'reason': reason or '', 'user': related_user,
                'expires_at': expires_at, 'created_by': actor, 'source': source,
                'lifted_at': None, 'lifted_by': None, 'lift_reason': None,
            },
        )
        log_event(subject=related_user, actor=actor, action='ip_ban',
                  details=f'{ip}: {reason or ""}'.strip(), ban=ban, ip=ip,
                  meta={'source': source})
        # Dual-write legacy table (unique ip) so old lookups keep working.
        try:
            from main.models import BannedIps
            legacy, created = BannedIps.objects.get_or_create(
                ip_address=ip,
                defaults={'reason': reason or '', 'related_user': related_user},
            )
            if not created and reason and not legacy.reason:
                legacy.reason = reason
                legacy.save(update_fields=['reason'])
        except Exception:
            pass
    bump_version()
    return ban


def unban_ip(ip_or_ban_id, actor=None, reason=''):
    from .models import Ban
    now = timezone.now()
    if isinstance(ip_or_ban_id, int) or (isinstance(ip_or_ban_id, str) and ip_or_ban_id.isdigit()):
        qs = Ban.objects.filter(pk=int(ip_or_ban_id), kind=Ban.KIND_IP, active=True)
    else:
        qs = Ban.objects.filter(kind=Ban.KIND_IP, ip_address=ip_or_ban_id, active=True)
    count = 0
    for ban in list(qs):
        ban.active = False
        ban.lifted_at = now
        ban.lifted_by = actor
        ban.lift_reason = reason or ''
        try:
            ban.save(update_fields=['active', 'lifted_at', 'lifted_by', 'lift_reason'])
            count += 1
        except Exception:
            pass
    try:
        from main.models import BannedIps
        if isinstance(ip_or_ban_id, int) or (isinstance(ip_or_ban_id, str) and str(ip_or_ban_id).isdigit()):
            BannedIps.objects.filter(pk=int(ip_or_ban_id)).delete()
        else:
            BannedIps.objects.filter(ip_address=ip_or_ban_id).delete()
    except Exception:
        pass
    log_event(subject=None, actor=actor, action='ip_unban',
              details=f'{ip_or_ban_id}: {reason or ""}'.strip())
    bump_version()
    return count


def ban_device(fingerprint, reason='', related_user=None, actor=None, source='manual',
               duration_days=None, expires_at=None):
    from .models import Ban
    if not fingerprint:
        return None
    if duration_days is not None and expires_at is None:
        expires_at = _expiry_from_days(duration_days)
    with transaction.atomic():
        ban, _ = Ban.objects.update_or_create(
            kind=Ban.KIND_DEVICE, scope=Ban.SCOPE_SITE, fingerprint=fingerprint, active=True,
            defaults={
                'reason': reason or '', 'user': related_user,
                'expires_at': expires_at, 'created_by': actor, 'source': source,
                'lifted_at': None, 'lifted_by': None, 'lift_reason': None,
            },
        )
        log_event(subject=related_user, actor=actor, action='device_ban',
                  details=f'{fingerprint[:12]}: {reason or ""}'.strip(), ban=ban,
                  meta={'source': source})
        try:
            from main.models import DeviceBan
            DeviceBan.objects.update_or_create(
                fingerprint=fingerprint,
                defaults={'reason': reason or '', 'related_user': related_user, 'active': True},
            )
        except Exception:
            pass
    bump_version()
    return ban


def unban_device(fingerprint, actor=None, reason=''):
    from .models import Ban
    now = timezone.now()
    count = 0
    for ban in list(Ban.objects.filter(
            kind=Ban.KIND_DEVICE, fingerprint=fingerprint, active=True)):
        ban.active = False
        ban.lifted_at = now
        ban.lifted_by = actor
        ban.lift_reason = reason or ''
        try:
            ban.save(update_fields=['active', 'lifted_at', 'lifted_by', 'lift_reason'])
            count += 1
        except Exception:
            pass
    try:
        from main.models import DeviceBan
        DeviceBan.objects.filter(fingerprint=fingerprint, active=True).update(active=False)
    except Exception:
        pass
    log_event(subject=None, actor=actor, action='device_unban',
              details=f'{fingerprint[:12]}: {reason or ""}'.strip())
    bump_version()
    return count


def ban_user_devices(user, reason='', actor=None, source='manual'):
    """Ban every known device fingerprint linked to a user. Returns count."""
    from django.db.models import Q
    try:
        from main.models import Device
    except Exception:
        return 0
    try:
        fingerprints = set(
            Device.objects.filter(
                Q(last_user=user) | Q(usages__user=user)
            ).values_list('fingerprint', flat=True).distinct()
        )
    except Exception:
        return 0
    count = 0
    for fp in fingerprints:
        if ban_device(fp, reason=reason, related_user=user, actor=actor, source=source):
            count += 1
    return count


def set_feature_bans(user, features, actor=None, reason=''):
    """Replace a user's feature-ban set. ``features`` is an iterable of names."""
    from .models import Ban
    wanted = {f for f in (features or []) if f}
    now = timezone.now()
    existing = list(Ban.objects.filter(
        _active_filter(), kind=Ban.KIND_USER, scope=Ban.SCOPE_FEATURE, user=user,
    ))
    existing_names = {b.feature for b in existing if b.feature}
    for ban in existing:
        if ban.feature not in wanted:
            ban.active = False
            ban.lifted_at = now
            ban.lifted_by = actor
            ban.lift_reason = reason or ''
            try:
                ban.save(update_fields=['active', 'lifted_at', 'lifted_by', 'lift_reason'])
            except Exception:
                pass
            log_event(subject=user, actor=actor, action='feature_unban',
                      details=f'{ban.feature}: {reason or ""}'.strip(), ban=ban)
    for name in wanted - existing_names:
        ban = Ban.objects.create(
            kind=Ban.KIND_USER, scope=Ban.SCOPE_FEATURE, feature=name,
            user=user, reason=reason or '', created_by=actor, source='manual',
        )
        log_event(subject=user, actor=actor, action='feature_ban',
                  details=f'{name}: {reason or ""}'.strip(), ban=ban)
    # Dual-write legacy M2M so old checks keep working.
    try:
        from main.models import BanType
        types = list(BanType.objects.filter(name__in=wanted))
        user.banned_from.set(types)
    except Exception:
        pass
    bump_version()


def active_feature_bans(user_id):
    from .models import Ban
    now = timezone.now()
    return sorted(
        Ban.objects.filter(
            active=True, kind=Ban.KIND_USER, scope=Ban.SCOPE_FEATURE,
            user_id=user_id,
        ).filter(
            Q(expires_at__isnull=True) | Q(expires_at__gt=now)
        ).values_list('feature', flat=True)
    )


# ---------------------------------------------------------------------------
# Warnings (points-based)
# ---------------------------------------------------------------------------

def active_warning_points(user):
    from .models import Warning
    now = timezone.now()
    total = Warning.objects.filter(
        user=user, cleared=False,
    ).filter(
        Q(expires_at__isnull=True) | Q(expires_at__gt=now)
    ).aggregate(total=Sum('points'))['total']
    return int(total or 0)


def add_warning(user, points=1, reason='', word=None, matched_text='',
                actor=None, ip=None, duration_days=None, expires_at=None):
    """Add warning points; auto-ban when the threshold is reached.

    Returns ``(warning, triggered_ban_or_None)``.
    """
    from .models import Warning
    points = max(1, int(points or 1))
    warning = Warning.objects.create(
        user=user, points=points, reason=reason or '',
        word=word, matched_text=(matched_text or '')[:255],
        created_by=actor, expires_at=expires_at,
    )
    log_event(subject=user, actor=actor, action='warning',
              details=f'+{points}: {reason or ""}'.strip(),
              warning=warning, ip=ip,
              meta={'matched_text': (matched_text or '')[:255],
                    'word_id': getattr(word, 'pk', None)})
    total = active_warning_points(user)
    triggered = None
    if total >= warning_threshold():
        days = duration_days if duration_days is not None else auto_ban_days_default()
        ban_expires = _expiry_from_days(days) if days else None
        ban_reason = (
            f'Automatic ban: {total} warning points reached threshold '
            f'({warning_threshold()}). Latest: {reason or matched_text or "banned word"}'
        )
        triggered = ban_user(
            user, reason=ban_reason, expires_at=ban_expires,
            actor=actor, source='warning',
        )
        warning.triggered_ban = triggered
        try:
            warning.save(update_fields=['triggered_ban'])
        except Exception:
            pass
    else:
        bump_version()
    try:
        _notify_warning(user, points, reason or matched_text or '', total, warning_threshold(), triggered)
    except Exception:
        pass
    return warning, triggered


def clear_warnings(user, actor=None, reason=''):
    """Mark all uncleared warnings as cleared (kept for history, never deleted).

    Returns the number of warnings cleared. Also lifts any active
    warning-triggered (source='warning') site bans for the user, since those
    bans were derived from the warning points total - manual bans are left
    untouched and must be unbanned explicitly.
    """
    from .models import Warning, Ban
    now = timezone.now()
    # Clear every uncleared warning (active or expired) so the "on record"
    # count and the active-points total stay in sync. Records are marked
    # cleared=True - never deleted - so the timeline keeps its history.
    updated = Warning.objects.filter(user=user, cleared=False).update(
        cleared=True, cleared_at=now, cleared_by=actor,
    )
    count = int(updated or 0)
    lifted = 0
    try:
        auto_bans = list(Ban.objects.filter(
            _active_filter(), kind=Ban.KIND_USER,
            scope=Ban.SCOPE_SITE, user=user, source='warning',
        ))
        for ban in auto_bans:
            ban.active = False
            ban.lifted_at = now
            ban.lifted_by = actor
            ban.lift_reason = reason or 'Warnings cleared'
            try:
                ban.save(update_fields=['active', 'lifted_at', 'lifted_by', 'lift_reason'])
                lifted += 1
            except Exception:
                pass
        if lifted:
            try:
                _sync_user_flag(user)
            except Exception:
                pass
    except Exception:
        pass
    # Always resync the denormalised banned flag so a stale
    # CustomUser.banned=True does not linger after its Ban rows are gone.
    # _sync keeps manual bans intact (row still exists) and clears the flag
    # only when no active site Ban remains.
    if not lifted and count:
        try:
            _sync_user_flag(user)
        except Exception:
            pass
    detail = reason or f'{count} warning(s) cleared'
    if lifted:
        detail = f'{detail} ({lifted} auto-ban(s) lifted)'
    log_event(subject=user, actor=actor, action='warnings_cleared', details=detail)
    bump_version()
    return count


_WORD_RULES_CACHE_KEY = 'mod:word-rules:v1'
_WORD_RULES_TIMEOUT = 300


def get_word_rules():
    """Cached {lower word: {scopes, points, ban_days}} - one cache GET."""
    try:
        cached = cache.get(_WORD_RULES_CACHE_KEY)
    except Exception:
        cached = None
    if isinstance(cached, dict):
        return cached
    rules = {}
    try:
        from words.models import bannedWord
        qs = bannedWord.objects.all().values('word', 'warning_points', 'ban_duration_days',
                                             'ban_search', 'ban_operator_name',
                                             'ban_group_name', 'ban_username')
        for row in qs:
            scopes = set()
            if row.get('ban_search'):
                scopes.add('search')
            if row.get('ban_operator_name'):
                scopes.add('operator_name')
            if row.get('ban_group_name'):
                scopes.add('group_name')
            if row.get('ban_username'):
                scopes.add('username')
            # NB: warning_points=0 means block-only (no warning, no points).
            # It must survive the cache - explicit None check, not `or`.
            _pts = row.get('warning_points')
            if _pts is None:
                _pts = default_word_points()
            rules[(row['word'] or '').lower()] = {
                'scopes': scopes,
                'points': int(_pts),
                'ban_days': row.get('ban_duration_days'),
            }
    except Exception:
        rules = {}
    try:
        cache.set(_WORD_RULES_CACHE_KEY, rules, _WORD_RULES_TIMEOUT)
    except Exception:
        pass
    return rules


def invalidate_word_rules():
    try:
        cache.delete(_WORD_RULES_CACHE_KEY)
    except Exception:
        pass


def record_word_hit(user, word_text, scope='search', request=None, matched_text=''):
    """Handle a banned-word hit for an authenticated user.

    Creates a Warning worth the word's points and auto-bans on threshold.
    Returns ``(warning, triggered_ban)``; ``(None, None)`` if the word
    carries no points (block only - 0 points means remove with no warning).
    """
    rules = get_word_rules()
    rule = rules.get((word_text or '').lower())
    if rule is not None and 'points' in rule:
        points = rule['points']
    else:
        points = default_word_points()
    ban_days = (rule or {}).get('ban_days')
    word_obj = None
    try:
        from words.models import bannedWord
        word_obj = bannedWord.objects.filter(word__iexact=word_text).first()
        if word_obj is not None:
            _wp = getattr(word_obj, 'warning_points', None)
            # Explicit None check: 0 is valid (block-only), None falls back.
            points = int(_wp) if _wp is not None else points
            ban_days = getattr(word_obj, 'ban_duration_days', ban_days)
    except Exception:
        pass
    try:
        points = int(points)
    except (TypeError, ValueError):
        points = default_word_points()
    ip = get_storage_ip(request) if request is not None else None
    if points <= 0:
        # Block-only word: strip/remove client-side, audit-log the hit,
        # but create no Warning and never auto-ban.
        log_event(subject=user, actor=None, action='word_hit',
                  details=f'{scope}: {word_text} (blocked, 0 points)',
                  warning=None, ip=ip,
                  meta={'scope': scope, 'points': 0})
        return None, None
    reason = f'Used banned word "{word_text}"'
    warning, triggered = add_warning(
        user, points=points, reason=reason, word=word_obj,
        matched_text=matched_text or word_text, actor=None, ip=ip,
        duration_days=ban_days,
    )
    log_event(subject=user, actor=None, action='word_hit',
              details=f'{scope}: {word_text}', warning=warning, ip=ip,
              meta={'scope': scope, 'points': int(points)})
    return warning, triggered


# ---------------------------------------------------------------------------
# Ban appeals (in-site appeals submitted from /appeal/ while banned)
# ---------------------------------------------------------------------------

def decide_appeal(appeal, decision, actor=None, note=''):
    """Approve or deny a ``BanAppeal``. Returns ``(ok, message)``.

    Approving lifts the appellant's active site bans (and clears
    warning-triggered warnings, like the warnings-cleared flow); denying
    leaves the ban standing. Both outcomes are logged as moderation
    events so they show up in Staff Logs and the user's timeline.
    """
    from .models import BanAppeal
    if appeal is None or not appeal.is_pending:
        return False, 'Appeal was already decided.'
    decision = (decision or '').strip().lower()
    if decision not in ('approved', 'denied'):
        return False, 'Choose approve or deny.'
    now = timezone.now()
    note = (note or '').strip()[:2000]
    appeal.decision_note = note
    appeal.decided_by = actor
    appeal.decided_at = now
    if decision == 'approved':
        appeal.status = BanAppeal.STATUS_APPROVED
        lifted = 0
        with transaction.atomic():
            appeal.save(update_fields=['status', 'decision_note', 'decided_by', 'decided_at'])
            if appeal.user is not None:
                lifted = unban_user(appeal.user, actor=actor, reason=f'Appeal #{appeal.pk} approved')
                try:
                    clear_warnings(appeal.user, actor=actor, reason=f'Appeal #{appeal.pk} approved')
                except Exception:
                    pass
            elif appeal.ban is not None:
                ban = appeal.ban
                if ban.active:
                    ban.active = False
                    ban.lifted_at = now
                    ban.lifted_by = actor
                    ban.lift_reason = f'Appeal #{appeal.pk} approved'
                    ban.save(update_fields=['active', 'lifted_at', 'lifted_by', 'lift_reason'])
                    lifted = 1
                bump_version()
        log_event(subject=appeal.user, actor=actor, action='appeal_approved',
                  details=f'Appeal #{appeal.pk} approved. {note or ""}'.strip(),
                  ban=appeal.ban, ip=appeal.ip_address,
                  meta={'appeal_id': appeal.pk, 'bans_lifted': lifted})
        try:
            notify_appeal_decision(appeal)
        except Exception:
            pass
        return True, f'Appeal #{appeal.pk} approved - ban lifted.'
    appeal.status = BanAppeal.STATUS_DENIED
    with transaction.atomic():
        appeal.save(update_fields=['status', 'decision_note', 'decided_by', 'decided_at'])
    log_event(subject=appeal.user, actor=actor, action='appeal_denied',
              details=f'Appeal #{appeal.pk} denied. {note or ""}'.strip(),
              ban=appeal.ban, ip=appeal.ip_address,
              meta={'appeal_id': appeal.pk})
    try:
        notify_appeal_decision(appeal)
    except Exception:
        pass
    return True, f'Appeal #{appeal.pk} denied - ban stands.'


# ---------------------------------------------------------------------------
# Alt-account linking (admin-time only - never on page loads)
# ---------------------------------------------------------------------------

def link_alt_pair(user_a, user_b, link_type, detail='', evidence=None, auto=True):
    from .models import AltLink
    if not user_a or not user_b or user_a.pk == user_b.pk:
        return None
    try:
        link, created = AltLink.objects.get_or_create(
            user=min(user_a, user_b, key=lambda u: u.pk),
            linked_user=max(user_a, user_b, key=lambda u: u.pk),
            link_type=link_type,
            defaults={'detail': detail or '', 'evidence': evidence or {},
                      'auto_created': auto},
        )
        if not created and detail and link.detail != detail:
            link.detail = detail
            if evidence:
                link.evidence = evidence
            try:
                link.save(update_fields=['detail', 'evidence', 'updated_at'])
            except Exception:
                pass
        return link
    except Exception:
        return None


_TRAILING_NOISE_RE = re.compile(r'[._\-0-9]+$')


def _handle_base(value):
    """Lowercased handle with trailing digits/separators stripped.

    ``'Kai1'`` -> ``'kai'``, ``'kai_02'`` -> ``'kai'``. Ban-evasion alts
    are usually the same name plus a number.
    """
    return _TRAILING_NOISE_RE.sub('', (value or '').strip().lower())


def _single_swap(a, b):
    """True if b is a with one pair of adjacent characters transposed."""
    if len(a) != len(b):
        return False
    diffs = [i for i, (x, y) in enumerate(zip(a, b)) if x != y]
    return (
        len(diffs) == 2
        and diffs[1] == diffs[0] + 1
        and a[diffs[0]] == b[diffs[1]]
        and a[diffs[1]] == b[diffs[0]]
    )


def _levenshtein_within(a, b, max_dist):
    """True if edit distance(a, b) <= max_dist (early exit, short strings).

    A single adjacent transposition (kai/kia) counts as one edit.
    """
    if a == b:
        return True
    if max_dist >= 1 and _single_swap(a, b):
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > max_dist:
        return False
    if la == 0 or lb == 0:
        return max(la, lb) <= max_dist
    if la < lb:
        a, b = b, a
        la, lb = lb, la
    prev = list(range(lb + 1))
    for i in range(1, la + 1):
        cur = [i] + [0] * lb
        ai = a[i - 1]
        row_min = cur[0]
        for j in range(1, lb + 1):
            cost = 0 if ai == b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if cur[j] < row_min:
                row_min = cur[j]
        if row_min > max_dist:
            return False
        prev = cur
    return prev[lb] <= max_dist


def _similar_handles(a, b):
    """Same stripped base (kai vs kai1), a tiny typo, or an extension.

    Ban-evasion alts are usually the same name plus something:
    ``ohtlover`` vs ``ohtlovertiktok`` / ``ohtlovertiktoker``. A pure
    1-2 char edit-distance check misses those, so one handle being a
    prefix/substring of the other also counts (with a minimum length
    to avoid ``bob`` vs ``bobby`` style false positives).
    """
    base_a, base_b = _handle_base(a), _handle_base(b)
    if not base_a or not base_b:
        return False
    if base_a == base_b:
        return True
    # Short handles collide too easily (ab vs ac) - bases must match.
    shortest = min(len(base_a), len(base_b))
    if shortest < 3:
        return False
    # One handle extends the other: ohtlover vs ohtlovertiktok.
    # Prefix match is the classic ban-evasion shape.
    if base_a.startswith(base_b) or base_b.startswith(base_a):
        if shortest >= 4:
            return True
    # Containment elsewhere (xxohtloverxx) - slightly stricter.
    if shortest >= 5 and (base_a in base_b or base_b in base_a):
        return True
    max_dist = 1 if shortest < 5 else 2
    return _levenshtein_within(base_a, base_b, max_dist)


# ---------------------------------------------------------------------------
# Shared / mobile IPs (known CGNAT, Cloudflare edge, corporate NAT...)
# ---------------------------------------------------------------------------

_SHARED_IPS_CACHE_KEY = 'mod:shared-ips:v1'
_SHARED_IPS_CACHE_TIMEOUT = 300


def get_shared_ip_map():
    """Return {ip_string: {'kind': ..., 'note': ...}} for flagged shared IPs.

    Cached for 5 minutes; fail-open to {} so alt detection never breaks.
    """
    try:
        cached = cache.get(_SHARED_IPS_CACHE_KEY)
    except Exception:
        cached = None
    if isinstance(cached, dict):
        return cached
    data = {}
    try:
        from .models import SharedIP
        for row in SharedIP.objects.all().values('ip_address', 'kind', 'note'):
            ip = str(row.get('ip_address') or '').strip()
            if ip:
                data[ip] = {'kind': row.get('kind') or 'mobile',
                            'note': row.get('note') or ''}
    except Exception:
        return {}
    try:
        cache.set(_SHARED_IPS_CACHE_KEY, data, _SHARED_IPS_CACHE_TIMEOUT)
    except Exception:
        pass
    return data


def _invalidate_shared_ip_cache():
    try:
        cache.delete(_SHARED_IPS_CACHE_KEY)
    except Exception:
        pass


def is_shared_ip(ip):
    """True if this IP has been flagged as shared/mobile (exempt from alts)."""
    if not ip:
        return False
    try:
        return str(ip).strip() in get_shared_ip_map()
    except Exception:
        return False


def filter_shared_ips(ips):
    """Split an IP list into (usable, shared) preserving order as strings."""
    try:
        shared = get_shared_ip_map()
    except Exception:
        shared = {}
    usable, flagged = [], []
    for ip in (ips or []):
        if ip is None:
            continue
        text = str(ip).strip()
        if not text:
            continue
        if text in shared:
            if text not in flagged:
                flagged.append(text)
        elif text not in usable:
            usable.append(text)
    return usable, flagged


def mark_shared_ip(ip, kind='mobile', note='', actor=None, dismiss_existing=True):
    """Flag an IP as shared/mobile so alt detection ignores it.

    Returns ``(shared_ip, created)``. ``dismiss_existing`` auto-dismisses
    open ``AltLink`` rows whose detail mentions the IP, so old false
    positives (like 162.158.33.192) disappear from the Alts tab.
    """
    from .models import SharedIP
    import ipaddress as _ipmod
    text = (str(ip or '').strip())
    if not text:
        return None, False
    try:
        text = str(_ipmod.ip_address(text))
    except ValueError:
        return None, False
    valid_kinds = {c for c, _ in SharedIP.KIND_CHOICES}
    if kind not in valid_kinds:
        kind = SharedIP.KIND_MOBILE
    obj, created = SharedIP.objects.get_or_create(
        ip_address=text,
        defaults={'kind': kind, 'note': note or '', 'created_by': actor},
    )
    if not created:
        changed = []
        if obj.kind != kind:
            obj.kind = kind
            changed.append('kind')
        if (note or '') and obj.note != note:
            obj.note = note
            changed.append('note')
        if changed:
            try:
                obj.save(update_fields=changed)
            except Exception:
                pass
    _invalidate_shared_ip_cache()
    try:
        log_event(subject=None, actor=actor, action='shared_ip_flag',
                  details=f'{text} flagged as shared ({obj.kind}). {note or ""}'.strip(),
                  ip=text, meta={'kind': obj.kind})
    except Exception:
        pass
    if dismiss_existing:
        try:
            dismiss_shared_ip_links(text, actor=actor)
        except Exception:
            pass
    return obj, created


def unmark_shared_ip(ip, actor=None):
    """Remove a shared-IP flag. Returns True if a row was deleted."""
    from .models import SharedIP
    text = str(ip or '').strip()
    if not text:
        return False
    try:
        deleted, _ = SharedIP.objects.filter(ip_address=text).delete()
    except Exception:
        return False
    _invalidate_shared_ip_cache()
    if deleted:
        try:
            log_event(subject=None, actor=actor, action='shared_ip_unflag',
                      details=f'{text} unflagged as shared IP.', ip=text)
        except Exception:
            pass
    return bool(deleted)


def dismiss_shared_ip_links(ip, actor=None):
    """Dismiss open shared-IP AltLinks mentioning this IP. Returns count."""
    from .models import AltLink
    from django.db.models import Q
    text = str(ip or '').strip()
    if not text:
        return 0
    try:
        # Normalize (IPv6 forms etc.) so "::ffff:1.2.3.4" still matches.
        try:
            import ipaddress as _ipmod
            text = str(_ipmod.ip_address(text))
        except Exception:
            pass
        # Fast path: detail contains the IP (covers the vast majority).
        qs = AltLink.objects.filter(link_type='ip', dismissed=False).filter(
            Q(detail__icontains=text) | Q(evidence__icontains=text)
        )
        try:
            count = qs.update(dismissed=True)
        except Exception:
            # evidence__icontains isn't supported on every DB backend
            # (JSONField) - fall back to detail-only matching, then sweep
            # evidence in Python below.
            count = AltLink.objects.filter(
                link_type='ip', dismissed=False,
                detail__icontains=text).update(dismissed=True)
        # Slow path: some rows only carry the IP in evidence['ips'].
        # Sweep remaining open ip links in Python (bounded) so already-
        # flagged Cloudflare/CGNAT IPs (e.g. 172.71.178.58) can't linger
        # just because detail formatting differed.
        try:
            extra = 0
            remaining = AltLink.objects.filter(
                link_type='ip', dismissed=False)[:1000]
            to_dismiss = []
            for link in remaining:
                try:
                    ips = alt_link_ips(link)
                except Exception:
                    continue
                if text in ips:
                    to_dismiss.append(link.pk)
                elif ips:
                    continue
                elif (getattr(link, 'detail', None) or '') and text in str(link.detail):
                    to_dismiss.append(link.pk)
            if to_dismiss:
                extra = AltLink.objects.filter(
                    pk__in=to_dismiss, dismissed=False).update(dismissed=True)
            count = int(count or 0) + int(extra or 0)
        except Exception:
            pass
        if count and actor is not None:
            try:
                log_event(subject=None, actor=actor, action='alt_dismissed',
                          details=f'Dismissed {count} alt link(s) for shared IP {text}.',
                          ip=text, meta={'ip': text, 'count': count})
            except Exception:
                pass
        return int(count or 0)
    except Exception:
        return 0


def find_alts(user, limit=20):
    """Find likely alt accounts. Called from admin views / signup checks only."""
    from django.contrib.auth import get_user_model
    from django.db.models import Q
    User = get_user_model()
    found = []  # (other_user, link_type, detail, evidence)

    # 1. Same email (case-insensitive exact match).
    if getattr(user, 'email', None):
        for other in User.objects.filter(
                email__iexact=user.email).exclude(pk=user.pk)[:limit]:
            found.append((other, 'email', f'Same email address ({user.email})',
                          {'email': user.email}))
            link_alt_pair(user, other, 'email', f'Same email: {user.email}',
                          {'email': user.email})

    # 1b. Similar email: same domain + same/similar local part
    #     (kai@kaicoding.cc vs kai1@kaicoding.cc, ohtlover variants).
    #     Short-prefix query keeps the candidate set small and bounded and
    #     works in both directions (short -> long and long -> short);
    #     the fuzzy work happens in Python on <=100 rows.
    if getattr(user, 'email', None) and '@' in (user.email or ''):
        try:
            _local, _domain = user.email.strip().rsplit('@', 1)
            _domain = _domain.lower()
            _core = _local.split('+')[0]
            _base = _handle_base(_core)
            if _domain and _base:
                _eprefix = _base[:4] if len(_base) >= 4 else _base
                _seen_email_ids = {u.pk for u, t, _, _ in found if t == 'email'}
                for other in User.objects.filter(
                        email__istartswith=_eprefix,
                        email__iendswith=f'@{_domain}').exclude(pk=user.pk)[:100]:
                    if len(found) >= limit:
                        break
                    if other.pk in _seen_email_ids:
                        continue
                    _oemail = getattr(other, 'email', None) or ''
                    if '@' not in _oemail:
                        continue
                    try:
                        _olocal, _odomain = _oemail.strip().rsplit('@', 1)
                    except ValueError:
                        continue
                    if _odomain.lower() != _domain:
                        continue
                    if not _similar_handles(_core, _olocal.split('+')[0]):
                        continue
                    detail = f'Similar email address ({_oemail})'
                    found.append((other, 'email', detail, {'email': _oemail}))
                    _seen_email_ids.add(other.pk)
                    link_alt_pair(user, other, 'email',
                                  f'Similar email: {_oemail}', {'email': _oemail})
        except Exception:
            pass

    # 1c. Similar username (Kai vs kai1 - same base plus trailing digits,
    #     a 1-2 char typo, or an extension like ohtlover vs ohtlovertiktok).
    #     Short-prefix query (first 4 chars) works in both directions so
    #     scanning the long variant still finds the short original.
    _uname = getattr(user, 'username', None)
    _ubase = _handle_base(_uname)
    if _ubase and len(_ubase) >= 2:
        try:
            _uprefix = _ubase[:4] if len(_ubase) >= 4 else _ubase
            for other in User.objects.filter(
                    username__istartswith=_uprefix).exclude(pk=user.pk)[:100]:
                if len(found) >= limit:
                    break
                _ouname = getattr(other, 'username', None)
                if not _similar_handles(_uname, _ouname):
                    continue
                detail = f'Similar username ({_ouname})'
                found.append((other, 'username', detail, {'username': _ouname}))
                link_alt_pair(user, other, 'username',
                              f'Similar username: {_ouname}',
                              {'username': _ouname})
        except Exception:
            pass

    # 2. Shared IPs (current fields only - history table is huge, skip it).
    # Flagged shared/mobile IPs (CGNAT, Cloudflare edge like 162.158.x.x,
    # corporate NAT...) are excluded so they don't flood the Alts tab.
    ips = [v for v in (getattr(user, 'last_ip', None),
                       getattr(user, 'last_login_ip', None)) if v]
    _skipped_shared: list = []
    if ips:
        ips, _skipped_shared = filter_shared_ips([str(v) for v in ips])
    if _skipped_shared:
        # Self-heal: if this rescan runs after an IP was flagged as
        # shared (e.g. Cloudflare edge 172.71.178.58), old open links
        # for that IP should disappear even if the original
        # dismiss-on-flag missed them.
        try:
            from .models import AltLink as _AltLink
            from django.db.models import Q as _Q
            _q = _Q()
            for _sip in _skipped_shared:
                _q |= _Q(detail__icontains=_sip) | _Q(evidence__icontains=_sip)
            if _q:
                _AltLink.objects.filter(
                    _Q(user=user) | _Q(linked_user=user),
                    link_type='ip', dismissed=False).filter(_q).update(
                        dismissed=True)
        except Exception:
            try:
                for _sip in _skipped_shared:
                    dismiss_shared_ip_links(_sip)
            except Exception:
                pass
    if ips:
        others = User.objects.filter(
            Q(last_ip__in=ips) | Q(last_login_ip__in=ips)
        ).exclude(pk=user.pk)[:limit]
        for other in others:
            shared = sorted({str(getattr(other, 'last_ip', '') or ''),
                             str(getattr(other, 'last_login_ip', '') or '')} & set(map(str, ips)) - {''})
            detail = f"Shared IP(s): {', '.join(shared) or ', '.join(map(str, ips))}"
            found.append((other, 'ip', detail, {'ips': shared or list(map(str, ips))}))
            link_alt_pair(user, other, 'ip', detail, {'ips': shared or list(map(str, ips))})

    # 3. Shared devices.
    try:
        from main.models import Device
        fps = list(Device.objects.filter(
            Q(last_user=user) | Q(usages__user=user)
        ).values_list('fingerprint', flat=True).distinct()[:25])
        if fps:
            other_ids = set(
                Device.objects.filter(fingerprint__in=fps).exclude(
                    last_user__isnull=True).exclude(last_user=user
                        ).values_list('last_user_id', flat=True)
            )
            try:
                from main.models import DeviceUsage
                other_ids.update(
                    DeviceUsage.objects.filter(device__fingerprint__in=fps).exclude(
                        user=user).values_list('user_id', flat=True)
                )
            except Exception:
                pass
            for other in User.objects.filter(pk__in=list(other_ids)[:limit]):
                found.append((other, 'device', 'Shared device fingerprint',
                              {'fingerprints': [f[:12] for f in fps[:5]]}))
                link_alt_pair(user, other, 'device', 'Shared device fingerprint',
                              {'fingerprints': [f[:12] for f in fps[:5]]})
    except Exception:
        pass

    # 4. Banned user signing up again from a banned IP/device is the classic
    #    ban-evasion shape - surface it explicitly.
    try:
        from .models import Ban
        if ips and Ban.objects.filter(
                _active_filter(), kind=Ban.KIND_IP, ip_address__in=ips
                ).exclude(user=user).exists():
            log_event(subject=user, actor=None, action='alt_flagged',
                      details=f'Signup/login from banned IP(s): {", ".join(map(str, ips))}',
                      meta={'ips': list(map(str, ips))})
    except Exception:
        pass

    return found[:limit]


def queue_alt_check(user_id):
    """Off-request alt check after signup (no per-request cost)."""
    try:
        from django.db import transaction as _tx
        _tx.on_commit(lambda: _run_alt_check(user_id))
    except Exception:
        _run_alt_check(user_id)


def _run_alt_check(user_id):
    try:
        from django.contrib.auth import get_user_model
        user = get_user_model().objects.filter(pk=user_id).first()
        if not user or user.is_staff or user.is_superuser:
            return
        makers = find_alts(user)
        if makers:
            log_event(subject=user, actor=None, action='alt_flagged',
                      details=f'{len(makers)} possible alt(s): ' + ', '.join(
                          u.username for u, _, _, _ in makers[:5]),
                      meta={'alts': [u.username for u, _, _, _ in makers[:5]]})
        # Keep the legacy alert table populated for old admin screens.
        try:
            from main.flagging import process_signup_flag
            process_signup_flag(user_id)
        except Exception:
            pass
    except Exception:
        logger.exception('Alt check failed for user %s', user_id)


# ---------------------------------------------------------------------------
# Throttled activity recording (post-response only - never blocks rendering)
# ---------------------------------------------------------------------------

def record_activity(request):
    """Update last_ip/last_active + device rows, heavily throttled.

    Called once per response, after the response is built. Every branch is
    cache-guarded so a normal page view performs ZERO writes.
    """
    try:
        user = getattr(request, 'user', None)
        if not user or not getattr(user, 'is_authenticated', False):
            return
        now = timezone.now()
        # Throttle user row updates to once per 5 minutes.
        last_active = getattr(user, 'last_active', None)
        try:
            stale = last_active is None or (now - last_active).total_seconds() > 300
        except Exception:
            stale = True
        ip = get_storage_ip(request)
        ip_changed = bool(ip and getattr(user, 'last_ip', None) != ip)
        if stale or ip_changed:
            throttle_key = f'mod:activity:{user.pk}'
            try:
                if cache.get(throttle_key):
                    pass
                else:
                    cache.set(throttle_key, True, 300)
                    fields = []
                    if stale:
                        user.last_active = now
                        fields.append('last_active')
                    if ip_changed:
                        user.last_ip = ip
                        fields.append('last_ip')
                    if fields:
                        user.save(update_fields=fields)
            except Exception:
                pass
        # Throttle device rows to once per 10 minutes per (device, user, ip).
        try:
            fp = getattr(request, 'device_fingerprint', None) or getattr(request, '_device_fp', None)
            if fp:
                dkey = f'mod:dev-act:{fp}:{user.pk}:{ip}'
                try:
                    hit = cache.get(dkey)
                except Exception:
                    hit = True
                if not hit:
                    try:
                        cache.set(dkey, True, 600)
                    except Exception:
                        pass
                    _write_device_rows(request, fp, ip)
        except Exception:
            pass
    except Exception:
        pass


def _write_device_rows(request, fingerprint, ip):
    try:
        from main.models import Device, DeviceUsage
    except Exception:
        return
    try:
        user = request.user
        ua = (request.META.get('HTTP_USER_AGENT', '') or '')[:1000]
        dev, created = Device.objects.get_or_create(
            fingerprint=fingerprint,
            defaults={'last_ip': ip, 'user_agent': ua, 'last_user': user, 'seen_count': 1},
        )
        if not created:
            dev.last_seen = timezone.now()
            dev.seen_count = (dev.seen_count or 0) + 1
            fields = ['last_seen', 'seen_count']
            if ip and dev.last_ip != ip:
                dev.last_ip = ip
                fields.append('last_ip')
            if ua and dev.user_agent != ua:
                dev.user_agent = ua
                fields.append('user_agent')
            if getattr(dev, 'last_user_id', None) != user.pk:
                dev.last_user = user
                fields.append('last_user')
            dev.save(update_fields=fields)
        usage, created = DeviceUsage.objects.get_or_create(
            device=dev, user=user, defaults={'usage_count': 1},
        )
        if not created:
            usage.last_seen = timezone.now()
            usage.usage_count = (usage.usage_count or 0) + 1
            usage.save(update_fields=['last_seen', 'usage_count'])
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Timelines for the admin user page (single-user queries only)
# ---------------------------------------------------------------------------

def user_timeline(user, limit=50):
    from .models import ModEvent
    return list(
        ModEvent.objects.filter(subject=user).select_related(
            'actor', 'ban', 'warning',
            'ban__lifted_by', 'warning__cleared_by',
        )[:limit]
    )


def user_warnings(user, limit=50, include_cleared=True):
    from .models import Warning
    qs = Warning.objects.filter(user=user).select_related(
        'word', 'created_by', 'cleared_by', 'triggered_ban',
    )
    if not include_cleared:
        qs = qs.filter(cleared=False)
    return list(qs[:limit])


def user_active_bans(user):
    from .models import Ban
    return list(
        Ban.objects.filter(_active_filter(), user=user).order_by('-created_at')[:50]
    )


def alt_link_ips(link):
    """Return the shared IP(s) that caused an ``ip`` AltLink.

    Prefers ``evidence['ips']`` (written by :func:`find_alts`), falling
    back to IP-looking tokens in ``detail`` (e.g.
    ``"Shared IP(s): 162.158.33.192"``). Always returns a deduped list
    of stripped strings, possibly empty.
    """
    ips = []
    try:
        ev = getattr(link, 'evidence', None) or {}
        if isinstance(ev, dict):
            for v in (ev.get('ips') or []):
                text = str(v or '').strip()
                if text and text not in ips:
                    ips.append(text)
    except Exception:
        pass
    if not ips:
        try:
            detail = getattr(link, 'detail', None) or ''
            # IPv4 + IPv6 tokens; validated loosely here, strictly on flag.
            for tok in re.findall(r'[0-9a-fA-F:.]{3,45}', detail):
                tok = tok.strip('.,;:()[]\'"')
                if not tok or tok in ips:
                    continue
                try:
                    import ipaddress as _ipmod
                    _ipmod.ip_address(tok)
                except Exception:
                    continue
                ips.append(tok)
        except Exception:
            pass
    return ips


def user_alt_links(user, limit=20):
    from .models import AltLink
    from django.db.models import Q
    links = list(
        AltLink.objects.filter(Q(user=user) | Q(linked_user=user)).select_related(
            'user', 'linked_user')[:limit]
    )
    out = []
    try:
        shared_map = get_shared_ip_map()
    except Exception:
        shared_map = {}
    # Normalized set for robust matching (IPv6 forms, whitespace...).
    try:
        import ipaddress as _ipmod

        def _norm(v):
            try:
                return str(_ipmod.ip_address(str(v).strip()))
            except Exception:
                return str(v).strip()
        shared_norm = {_norm(k) for k in (shared_map or {})}
    except Exception:
        shared_norm = set((shared_map or {}).keys())
    for link in links:
        other = link.linked_user if link.user_id == user.pk else link.user
        try:
            shared_ips = alt_link_ips(link) if link.link_type == 'ip' else []
        except Exception:
            shared_ips = []
        # Once an IP is flagged as shared, its (dismissed) links are false
        # positives - hide them so rescans don't keep showing e.g.
        # 162.158.33.192 rows. Open links for flagged IPs shouldn't exist
        # (find_alts filters them, mark_shared_ip dismisses them), but
        # skip those too if they slip through.
        all_flagged = False
        if link.link_type == 'ip' and shared_norm:
            try:
                import ipaddress as _ipmod2

                def _n2(v):
                    try:
                        return str(_ipmod2.ip_address(str(v).strip()))
                    except Exception:
                        return str(v).strip()
                if shared_ips:
                    all_flagged = all(_n2(ip) in shared_norm for ip in shared_ips)
                if not all_flagged:
                    # Fallback: detail text directly mentions a flagged IP
                    # (covers rows whose evidence failed to parse).
                    _detail = str(getattr(link, 'detail', None) or '')
                    if _detail:
                        for _f in shared_norm:
                            if _f and _f in _detail:
                                # If every parseable IP is flagged (or none
                                # parseable), treat as flagged noise.
                                if not shared_ips or all(
                                        _n2(ip) in shared_norm for ip in shared_ips):
                                    all_flagged = True
                                    break
                if all_flagged:
                    continue
            except Exception:
                pass
        out.append({'link': link, 'other': other, 'shared_ips': shared_ips,
                    'all_flagged': all_flagged})
    return out
