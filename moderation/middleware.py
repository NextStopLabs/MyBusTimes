"""Single-lookup moderation middleware.

Replaces the work previously spread across:
* ``UpdateLastActiveMiddleware.process_view`` (device-ban DB check),
* ``FeatureBanMiddleware`` (per-path M2M EXISTS query),
* ``context_processors.theme_settings`` (3 ban checks per page render).

This middleware does exactly ONE cache GET per page load (zero DB on a
hit, one indexed query on a miss), stores the result on
``request.moderation``, and short-circuits banned identities with a 403
before any view/database work happens.
"""

import re

from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import render
from django.utils.deprecation import MiddlewareMixin

from . import services

# Never pay even a cache lookup for these.
SKIP_PREFIXES = ('/static/', '/media/', '/favicon.ico', '/robots.txt', '/ads.txt', '/healthz', '/healthz/')
# Banned users can still reach these (otherwise they can never log out or
# read how to appeal). All HTTP methods are allowed here.
ALLOW_WHEN_BANNED_PREFIXES = ('/help/', '/appeal/', '/account/logout/', '/account/login/', '/rules/')
API_PREFIXES = ('/api/', '/api-admin/')
# Safe (read-only) methods banned users may still use site-wide.
SAFE_METHODS = ('GET', 'HEAD', 'OPTIONS')

_feature_rules = None


def _feature_for_path(path):
    global _feature_rules
    if _feature_rules is None:
        try:
            from main.feature_bans import FEATURE_BAN_PATH_RULES, FEATURE_BAN_REGEX_RULES
        except Exception:
            FEATURE_BAN_PATH_RULES, FEATURE_BAN_REGEX_RULES = {}, {}
        compiled = []
        for name, patterns in FEATURE_BAN_REGEX_RULES.items():
            for pattern in patterns:
                try:
                    compiled.append((name, re.compile(pattern)))
                except re.error:
                    pass
        _feature_rules = (FEATURE_BAN_PATH_RULES, compiled)
    path_rules, regex_rules = _feature_rules
    for name, prefixes in path_rules.items():
        if any(path.startswith(p) for p in prefixes):
            return name
    for name, rx in regex_rules:
        if rx.match(path):
            return name
    return None


class ModerationMiddleware(MiddlewareMixin):
    def process_request(self, request):
        path = request.path or '/'
        if path.startswith(SKIP_PREFIXES):
            request.moderation = dict(services.EMPTY_STATUS)
            return None

        user = getattr(request, 'user', None)
        user_id = getattr(user, 'pk', None) if user and getattr(user, 'is_authenticated', False) else None
        is_superuser = bool(user and getattr(user, 'is_superuser', False))

        try:
            ip = services.get_storage_ip(request)
            fps = services.get_device_fps(request)
            status = services.get_status(user_id=user_id, ip=ip, fps=fps)
        except Exception:
            # Fail open: moderation must never 500 the site (notably
            # /healthz during deploys where the moderation tables may not
            # exist yet because migrations haven't run). Treat as clean.
            status = dict(services.EMPTY_STATUS)
            ip = None
            fps = []
        request.moderation = status
        request.moderation_ip = ip
        # Exposed for templates/JS so every page can render the top banner
        # and disable write UI. Defaults to False, set True below.
        request.banned_readonly = False

        if is_superuser:
            # Staff/superusers still see the "you are banned" banner (status
            # above is exposed to templates) but are never blocked, so an
            # admin can always reach /admin/ to lift a mistaken ban.
            # They keep full write access.
            return None

        if status.get('banned'):
            for prefix in ALLOW_WHEN_BANNED_PREFIXES:
                if path.startswith(prefix):
                    return None
            # Read-only mode: safe methods may browse the site (with a
            # banner), unsafe methods (POST/PUT/PATCH/DELETE) are blocked.
            if request.method in SAFE_METHODS:
                request.banned_readonly = True
                return None
            request.banned_readonly = True
            if path.startswith(API_PREFIXES):
                return JsonResponse(
                    {'error': 'banned',
                     'read_only': True,
                     'reasons': status.get('reasons') or []},
                    status=403,
                )
            return render(request, 'moderation/banned.html', {'moderation': status}, status=403)

        # Feature bans only matter on the handful of paths that map to a
        # feature; the set itself came from the same cached status (no query).
        feature = _feature_for_path(path)
        if feature and user_id and feature in (status.get('features') or []):
            if path.startswith(API_PREFIXES):
                return HttpResponseForbidden('Feature banned')
            return render(request, 'error/403.html', status=403)
        return None

    def process_response(self, request, response):
        # Set the device cookie if we generated a fingerprint.
        try:
            gen = getattr(request, '_generated_device_fp', None)
            if gen and DEVICE_COOKIE_OK(request.path):
                from django.conf import settings as _settings
                response.set_cookie(
                    services.DEVICE_COOKIE_NAME, gen,
                    max_age=10 * 365 * 24 * 60 * 60,
                    secure=bool(getattr(_settings, 'SESSION_COOKIE_SECURE', False)),
                    httponly=True, samesite='Lax',
                )
        except Exception:
            pass
        # Post-response, throttled activity recording (never blocks render).
        try:
            services.record_activity(request)
        except Exception:
            pass
        return response


def DEVICE_COOKIE_OK(path):
    return not (path or '/').startswith(SKIP_PREFIXES)
