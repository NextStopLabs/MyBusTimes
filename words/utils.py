import re

from words.models import bannedWord


def _cached_rules():
    try:
        from moderation import services as mod
        return mod.get_word_rules()
    except Exception:
        return {}


def _cached_whitelist():
    try:
        from words.views import get_whitelisted_set
        return get_whitelisted_set()
    except Exception:
        from words.models import whitelistedWord
        return set(
            word.lower() for word in whitelistedWord.objects.values_list('word', flat=True)
        )


def banned_words_in_text(text, scope=bannedWord.SEARCH_SCOPE):
    if scope != 'all' and not bannedWord.valid_scope(scope):
        raise ValueError(f'Invalid banned word scope: {scope}')

    words = [word.lower() for word in re.split(r'\s+', text or '') if word]
    if not words:
        return []

    whitelisted_set = _cached_whitelist()
    rules = _cached_rules()

    if rules:
        # Fast path: single cached lookup, no DB.
        return [
            word
            for word in words
            if word not in whitelisted_set
            and word in rules
            and (scope == 'all' or scope in rules[word]['scopes'])
        ]

    # Fallback (moderation app unavailable): original DB queries.
    from words.models import whitelistedWord
    whitelisted_set = set(word.lower() for word in whitelistedWord.objects.values_list('word', flat=True))

    banned_words = bannedWord.objects.all()
    if scope != 'all':
        banned_words = banned_words.filter(**{bannedWord.SCOPE_FIELD_MAP[scope]: True})

    banned_set = set(word.lower() for word in banned_words.values_list('word', flat=True))

    return [
        word
        for word in words
        if word in banned_set and word not in whitelisted_set
    ]


def contains_banned_word(text, scope=bannedWord.SEARCH_SCOPE):
    return bool(banned_words_in_text(text, scope))


def enforce_banned_words(user, text, scope, request=None, matched_text=''):
    """Server-side submit check: block + warn (unless 0-point block-only).

    Finds banned words in ``text`` for ``scope``. For each hit, calls
    ``record_word_hit`` so authenticated users get warnings (0-point words
    are logged with no warning) and anonymous severe hits can still IP-ban
    via the check-string path. Returns ``(blocked, warnings_added,
    auto_banned)`` where ``blocked`` is the sorted distinct list of matched
    words (lowercase, as typed split).
    """
    blocked = banned_words_in_text(text, scope)
    if not blocked:
        return [], 0, False
    # De-dupe preserving order for warning calls (one warning per distinct
    # word per submit - avoids stacking when the same word repeats).
    seen = []
    for w in blocked:
        lw = (w or '').lower()
        if lw not in seen:
            seen.append(lw)
    warnings_added = 0
    auto_banned = False
    if user is not None and getattr(user, 'is_authenticated', False):
        try:
            from moderation import services as mod
        except Exception:
            return sorted(set(blocked)), 0, False
        for word_text in seen:
            try:
                warning, triggered = mod.record_word_hit(
                    user, word_text, scope=scope, request=request,
                    matched_text=(matched_text or text or '')[:255],
                )
            except Exception:
                continue
            if warning is not None:
                try:
                    warnings_added += int(warning.points or 0)
                except Exception:
                    warnings_added += 1
            if triggered is not None:
                auto_banned = True
    return sorted(set(blocked)), warnings_added, auto_banned
