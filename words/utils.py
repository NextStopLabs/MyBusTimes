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
