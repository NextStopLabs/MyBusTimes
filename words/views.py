from django.shortcuts import render
from words.models import bannedWord, whitelistedWord
from main.models import BannedIps
from django.utils import timezone
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.core.cache import cache
import re
import requests
from django.conf import settings
from datetime import datetime
from main.cloudflare_ips import get_cloudflare_networks, is_cloudflare_ip
import logging

logger = logging.getLogger(__name__)

discord_id = 1432696791735734333
DEFAULT_BANNED_WORD_SCOPE = bannedWord.SEARCH_SCOPE

def send_to_discord_embed(discord_id, title, message, colour=0xED4245):
    embed = {
        "title": title,
        "description": message,
        "color": colour,
        "fields": [
            {
                "name": "Time",
                "value": datetime.now().strftime('%Y-%m-%d %H:%M'),
                "inline": True
            }
        ],
        "footer": {
            "text": "MBT Logging System"
        },
        "timestamp": datetime.now().isoformat()
    }

    data = {
        'channel_id': discord_id,
        'embed': embed
    }

    if not settings.DISABLE_JESS:
        try:
            requests.post(
                f"{settings.DISCORD_BOT_API_URL}/send-embed",
                json=data,
                timeout=8,
            )
        except Exception:
            logger.exception("Failed to send embed to Discord")

def get_real_ip(request):
    ip = request.META.get('HTTP_CF_CONNECTING_IP')
    if ip:
        return ip.strip()

    x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
    if x_forwarded_for:
        return x_forwarded_for.split(',')[0].strip()

    return request.META.get('REMOTE_ADDR', '').strip()

def get_whitelisted_set():
    """Cached lowercase whitelist - avoids a DB hit on every text scan."""
    try:
        cached = cache.get('mod:whitelist:v1')
    except Exception:
        cached = None
    if isinstance(cached, set):
        return cached
    values = set(
        w.lower() for w in whitelistedWord.objects.values_list('word', flat=True)
    )
    try:
        cache.set('mod:whitelist:v1', values, 300)
    except Exception:
        pass
    return values

def ban_ip(request, banned_word):
    ip = get_real_ip(request)

    # Make sure we actually *have* an IP
    if not ip:
        return

    # Never ban Cloudflare IPs (this would ban everyone)
    if is_cloudflare_ip(ip):
        send_to_discord_embed(
            discord_id,
            "Ban Prevented",
            f"Attempted ban on Cloudflare IP `{ip}` was blocked for safety."
        )
        return

    # Route through the unified moderation system (dual-writes legacy row).
    try:
        from moderation import services as mod
        ban = mod.ban_ip_address(
            ip,
            reason=f'Used banned word "{banned_word}" in text scan',
            related_user=request.user if request.user.is_authenticated else None,
            source='word',
        )
    except Exception:
        logger.exception("Unified IP ban failed, falling back to legacy write")
        ban = None
        try:
            ban, _created = BannedIps.objects.get_or_create(
                ip_address=ip,
                defaults={
                    "banned_at": timezone.now(),
                    "related_user": request.user if request.user.is_authenticated else None,
                    "reason": f'Used banned word "{banned_word}" in text scan'
                }
            )
        except Exception:
            pass

    # Log to Discord
    send_to_discord_embed(
        discord_id,
        "IP Banned",
        f"The IP `{ip}` has been banned for saying banned word `{banned_word}`."
    )

    return ban  # Optional: can return the model instance

@csrf_exempt
def check_string_view(request):
    if request.method != 'POST':
        return JsonResponse({'error': 'POST request required'}, status=400)

    query = request.POST.get('query', '').strip()
    if not query:
        return JsonResponse({'error': 'No query provided'}, status=400)

    scope = request.POST.get('scope', DEFAULT_BANNED_WORD_SCOPE).strip() or DEFAULT_BANNED_WORD_SCOPE
    if scope != 'all' and not bannedWord.valid_scope(scope):
        return JsonResponse({
            'error': 'Invalid scope provided',
            'valid_scopes': ['all', *bannedWord.SCOPE_FIELD_MAP.keys()],
        }, status=400)

    # Live typing checks (word.html) send dry_run=1: detect + strip only,
    # no warnings. Submit handlers call record_word_hit server-side instead,
    # so bypassing JS can't dodge the warning - and typing can't stack
    # multiple warnings before submitting.
    dry_run = (request.POST.get('dry_run') or '').strip().lower() in ('1', 'true', 'yes', 'on')

    words = [w for w in re.split(r'\s+', query) if w]

    # Load word rules once (single cached lookup) + cached whitelist.
    from moderation import services as mod
    rules = mod.get_word_rules()
    whitelisted_set = get_whitelisted_set()

    results = []
    banned_hits = []  # (word, points, ban_days)
    threshold = mod.warning_threshold()

    for w in words:
        lw = w.lower()

        if lw in whitelisted_set:
            status = 'ok'
        else:
            rule = rules.get(lw)
            in_scope = bool(rule) and (scope == 'all' or scope in rule['scopes'])
            if in_scope:
                status = 'banned'
                banned_hits.append((w, rule['points'], rule['ban_days']))
            else:
                status = 'ok'

        results.append({'word': w, 'status': status})

    # Warning system: each hit adds the word's points to the user.
    # Reaching the threshold auto-bans (e.g. a word worth `threshold`
    # points bans on the first hit - the old "insta-ban" behaviour).
    warnings_added = 0
    would_add = 0
    total_points = None
    auto_banned = False
    insta_banned = False

    request_user = getattr(request, 'user', None)
    authenticated = bool(
        request_user is not None
        and getattr(request_user, 'is_authenticated', False)
    )

    if banned_hits and authenticated:
        if dry_run:
            # Detect-only: report what *would* be added without creating
            # warnings. 0-point (block-only) words contribute 0.
            total_points = mod.active_warning_points(request.user)
            warnings_added = 0
            would_add = sum(p for _, p, _ in banned_hits)
        else:
            total_points = mod.active_warning_points(request.user)
            for word_text, points, ban_days in banned_hits:
                _warning, triggered = mod.record_word_hit(
                    request.user, word_text, scope=scope, request=request,
                    matched_text=query[:255],
                )
                # record_word_hit returns (None, None) for 0-point block-only
                # words - only count points when a warning was actually made.
                if _warning is not None:
                    warnings_added += points
                if triggered is not None:
                    auto_banned = True
            total_points = mod.active_warning_points(request.user)
            insta_banned = auto_banned
        if auto_banned:
            send_to_discord_embed(
                discord_id,
                "User Auto-Banned",
                f"User `{request.user.username}` was auto-banned after "
                f"reaching {total_points} warning points (threshold {threshold}). "
                f"Trigger: `{query[:200]}`."
            )
    elif banned_hits:
        # Anonymous: no account to warn. Severe words (worth >= threshold
        # points on a single hit) still IP-ban, as before.
        for word_text, points, ban_days in banned_hits:
            if points >= threshold:
                insta_banned = True
                ban_ip(request, query)
                break

    return JsonResponse({
        'query': query,
        'scope': scope,
        'results': results,
        'insta_banned': insta_banned,
        'warnings_added': warnings_added,
        'would_add_points': (would_add if dry_run else warnings_added) if banned_hits and authenticated else 0,
        'dry_run': dry_run,
        'total_warning_points': total_points,
        'warning_threshold': threshold,
        'auto_banned': auto_banned,
    })
