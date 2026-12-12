from django.db import models
from simple_history.models import HistoricalRecords

class bannedWord(models.Model):
    SEARCH_SCOPE = 'search'
    OPERATOR_NAME_SCOPE = 'operator_name'
    GROUP_NAME_SCOPE = 'group_name'
    USERNAME_SCOPE = 'username'

    SCOPE_FIELD_MAP = {
        SEARCH_SCOPE: 'ban_search',
        OPERATOR_NAME_SCOPE: 'ban_operator_name',
        GROUP_NAME_SCOPE: 'ban_group_name',
        USERNAME_SCOPE: 'ban_username',
    }

    SCOPE_CHOICES = (
        (SEARCH_SCOPE, 'Search ban'),
        (OPERATOR_NAME_SCOPE, 'Operator name ban'),
        (GROUP_NAME_SCOPE, 'Group name ban'),
        (USERNAME_SCOPE, 'Username ban'),
    )

    word = models.CharField(max_length=100, unique=True)
    insta_ban = models.BooleanField(default=False)
    # Warning system: how many warning points a hit of this word adds.
    # When a user's active points reach MODERATION_WARNING_THRESHOLD they
    # are automatically banned. E.g. set the N-word to the threshold value
    # for a one-strike ban.
    warning_points = models.PositiveIntegerField(
        default=1,
        blank=True,
        help_text='Warning points added per hit. Reaching the site threshold auto-bans. Set to 0 to block/remove the word with no warning and no points.',
    )
    # How long the auto-ban lasts when this word triggers it.
    # Blank/None = permanent (uses MODERATION_AUTO_BAN_DAYS if set).
    ban_duration_days = models.PositiveIntegerField(
        null=True, blank=True,
        help_text='Auto-ban length in days when this word triggers a ban. Empty = permanent.',
    )
    ban_search = models.BooleanField(default=True, verbose_name='Search ban')
    ban_operator_name = models.BooleanField(default=True, verbose_name='Operator name ban')
    ban_group_name = models.BooleanField(default=True, verbose_name='Group name ban')
    ban_username = models.BooleanField(default=True, verbose_name='Username ban')

    def __str__(self):
        return self.word

    @classmethod
    def valid_scope(cls, scope):
        return scope in cls.SCOPE_FIELD_MAP

class whitelistedWord(models.Model):
    word = models.CharField(max_length=100, unique=True)


    def __str__(self):
        return self.word
