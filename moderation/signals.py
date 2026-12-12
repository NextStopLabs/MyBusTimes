from django.contrib.auth import get_user_model
from django.db.models.signals import post_save, post_delete
from django.dispatch import receiver

User = get_user_model()


@receiver(post_save, sender=User)
def queue_moderation_alt_check(sender, instance, created, **kwargs):
    if not created:
        return
    try:
        from .services import queue_alt_check
        queue_alt_check(instance.pk)
    except Exception:
        pass


def _invalidate_word_rules(*args, **kwargs):
    try:
        from .services import invalidate_word_rules
        invalidate_word_rules()
    except Exception:
        pass

    try:
        from django.core.cache import cache
        cache.delete('mod:whitelist:v1')
    except Exception:
        pass


try:
    from words.models import bannedWord, whitelistedWord
    post_save.connect(_invalidate_word_rules, sender=bannedWord, weak=False)
    post_delete.connect(_invalidate_word_rules, sender=bannedWord, weak=False)
    post_save.connect(_invalidate_word_rules, sender=whitelistedWord, weak=False)
    post_delete.connect(_invalidate_word_rules, sender=whitelistedWord, weak=False)
except Exception:
    pass
