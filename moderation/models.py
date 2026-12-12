"""Unified moderation data model.

One table for every ban (user / IP / device, site-wide or per-feature),
one table for warnings (points-based), one append-only log (shown on the
user's moderation timeline), and one table for linked (alt) accounts.

Speed design: page loads never query these tables directly. The middleware
does a single cache GET; only on a cache miss does it run ONE indexed query
against ``Ban``. Everything else (warnings timeline, alt links, history) is
only loaded inside the admin dashboard for a single user.
"""

from django.conf import settings
from django.db import models
from django.utils import timezone

User = settings.AUTH_USER_MODEL


class Ban(models.Model):
    KIND_USER = 'user'
    KIND_IP = 'ip'
    KIND_DEVICE = 'device'
    KIND_CHOICES = (
        (KIND_USER, 'User'),
        (KIND_IP, 'IP address'),
        (KIND_DEVICE, 'Device'),
    )

    SCOPE_SITE = 'site'
    SCOPE_FEATURE = 'feature'
    SCOPE_CHOICES = (
        (SCOPE_SITE, 'Full site ban'),
        (SCOPE_FEATURE, 'Feature ban'),
    )

    kind = models.CharField(max_length=10, choices=KIND_CHOICES, db_index=True)
    scope = models.CharField(max_length=10, choices=SCOPE_CHOICES, default=SCOPE_SITE, db_index=True)
    # Only used when scope == 'feature', e.g. 'forums', 'tickets', ...
    feature = models.CharField(max_length=50, blank=True, null=True, db_index=True)

    # Target. Exactly one of these identifies the ban, plus `user` as the
    # related account for IP/device bans (who it was placed for).
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, null=True, blank=True,
        related_name='moderation_bans',
    )
    ip_address = models.GenericIPAddressField(null=True, blank=True, db_index=True)
    fingerprint = models.CharField(max_length=128, null=True, blank=True, db_index=True)

    reason = models.TextField(blank=True, null=True)
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='moderation_bans_created',
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    # Null == permanent.
    expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
    active = models.BooleanField(default=True, db_index=True)

    lifted_at = models.DateTimeField(null=True, blank=True)
    lifted_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='moderation_bans_lifted',
    )
    lift_reason = models.TextField(blank=True, null=True)

    # Source of the ban: manual admin action, warning threshold, word hit, ...
    source = models.CharField(max_length=20, default='manual', db_index=True)
    migrated = models.BooleanField(default=False)

    class Meta:
        indexes = [
            models.Index(fields=['kind', 'active', 'expires_at']),
            models.Index(fields=['user', 'active']),
            models.Index(fields=['scope', 'feature', 'active']),
            models.Index(fields=['ip_address', 'active']),
            models.Index(fields=['fingerprint', 'active']),
        ]
        ordering = ['-created_at']

    def __str__(self):
        target = self.user or self.ip_address or (self.fingerprint or '')[:12] or '?'
        if self.scope == self.SCOPE_FEATURE:
            return f'{self.kind}:{target} feature={self.feature}'
        return f'{self.kind}:{target} site'

    @property
    def is_expired(self):
        return bool(self.expires_at and self.expires_at <= timezone.now())

    @property
    def is_permanent(self):
        return self.expires_at is None

    @property
    def is_effective(self):
        return bool(self.active and not self.is_expired)


class Warning(models.Model):
    """A warning (strike) issued to a user.

    Words carry ``warning_points``; a user's active (non-cleared,
    non-expired) points total is compared against the
    ``MODERATION_WARNING_THRESHOLD`` setting. Reaching it auto-bans.
    """

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='moderation_warnings')
    points = models.PositiveIntegerField(default=1)
    reason = models.TextField(blank=True, null=True)
    # Which banned word triggered this (if any).
    # db_constraint=False: prod words_bannedword tables predate Django
    # constraints (no unique/PK matching), so a DB-level FK fails with
    # "there is no unique constraint matching given keys". ORM joins
    # still work; integrity is enforced in code (SET_NULL on delete).
    word = models.ForeignKey(
        'words.bannedWord', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='moderation_warnings', db_constraint=False,
    )
    matched_text = models.CharField(max_length=255, blank=True, null=True)
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='moderation_warnings_created',
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    cleared = models.BooleanField(default=False, db_index=True)
    cleared_at = models.DateTimeField(null=True, blank=True)
    cleared_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='moderation_warnings_cleared',
    )
    # Ban (if any) that this warning triggered.
    triggered_ban = models.ForeignKey(
        Ban, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='triggering_warnings',
    )

    class Meta:
        indexes = [
            models.Index(fields=['user', 'cleared', 'created_at']),
        ]
        ordering = ['-created_at']

    def __str__(self):
        return f'Warning {self.pk} for {self.user} (+{self.points})'

    @property
    def is_active(self):
        if self.cleared:
            return False
        if self.expires_at and self.expires_at <= timezone.now():
            return False
        return True


class ModEvent(models.Model):
    """Append-only moderation timeline for a user.

    Never updated or deleted through the app (history of bans, unbans,
    warnings, word hits, alt links, notes). This is what powers the
    "when have they been banned before, why, for how long" view.
    """

    ACTION_CHOICES = (
        ('site_ban', 'Site ban'),
        ('site_unban', 'Site unban'),
        ('ip_ban', 'IP ban'),
        ('ip_unban', 'IP unban'),
        ('device_ban', 'Device ban'),
        ('device_unban', 'Device unban'),
        ('feature_ban', 'Feature ban'),
        ('feature_unban', 'Feature unban'),
        ('warning', 'Warning'),
        ('warnings_cleared', 'Warnings cleared'),
        ('word_hit', 'Banned-word hit'),
        ('alt_flagged', 'Alt account flagged'),
        ('alt_dismissed', 'Alt link dismissed'),
        ('shared_ip_flag', 'Shared IP flagged'),
        ('shared_ip_unflag', 'Shared IP unflagged'),
        ('note', 'Moderator note'),
        ('appeal_submitted', 'Ban appeal submitted'),
        ('appeal_approved', 'Ban appeal approved'),
        ('appeal_denied', 'Ban appeal denied'),
    )

    subject = models.ForeignKey(
        User, on_delete=models.CASCADE, null=True, blank=True,
        related_name='moderation_events',
    )
    actor = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='moderation_actions',
    )
    action = models.CharField(max_length=20, choices=ACTION_CHOICES, db_index=True)
    details = models.TextField(blank=True, null=True)
    ban = models.ForeignKey(Ban, on_delete=models.SET_NULL, null=True, blank=True)
    warning = models.ForeignKey(Warning, on_delete=models.SET_NULL, null=True, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    meta = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        indexes = [
            models.Index(fields=['subject', 'created_at']),
            models.Index(fields=['action', 'created_at']),
        ]
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.action} on {self.subject} at {self.created_at}'


class BanAppeal(models.Model):
    """An in-site ban appeal submitted by a banned (read-only) user.

    Banned users are blocked from almost every POST site-wide by
    ``ModerationMiddleware`` - the ``/appeal/`` prefix is explicitly
    allow-listed so this is the one write action they can still perform.
    Appeal text is deliberately NOT run through the banned-word warning
    system: staff review it instead of auto-punishing an already-banned
    user for what they write here.
    """

    STATUS_PENDING = 'pending'
    STATUS_APPROVED = 'approved'
    STATUS_DENIED = 'denied'
    STATUS_CHOICES = (
        (STATUS_PENDING, 'Pending review'),
        (STATUS_APPROVED, 'Approved - ban lifted'),
        (STATUS_DENIED, 'Denied - ban stands'),
    )

    user = models.ForeignKey(
        User, on_delete=models.CASCADE, null=True, blank=True,
        related_name='ban_appeals',
    )
    # Snapshot of the ban being appealed (may be null for IP/device bans
    # or if the ban row was lifted before review).
    ban = models.ForeignKey(
        Ban, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='appeals',
    )
    # Snapshot of the ban reason at submit time, so the appeal still makes
    # sense even after the ban is lifted/expired.
    ban_reason_snapshot = models.TextField(blank=True, null=True)
    message = models.TextField(help_text='Why should the ban be lifted?')
    # Anonymous (IP/device-banned, logged-out) appellants leave an email so
    # staff can reply. Logged-in users fall back to their account email.
    contact_email = models.EmailField(blank=True, null=True)

    status = models.CharField(
        max_length=10, choices=STATUS_CHOICES,
        default=STATUS_PENDING, db_index=True,
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='decided_appeals',
    )
    decision_note = models.TextField(blank=True, null=True)

    ip_address = models.GenericIPAddressField(null=True, blank=True)
    fingerprint = models.CharField(max_length=128, null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=['user', 'status', 'created_at']),
            models.Index(fields=['status', 'created_at']),
        ]
        ordering = ['-created_at']

    def __str__(self):
        who = self.user or self.contact_email or self.ip_address or '?'
        return f'Appeal {self.pk} by {who} ({self.status})'

    @property
    def is_pending(self):
        return self.status == self.STATUS_PENDING


class AltLink(models.Model):
    """A link between two accounts that look like the same person."""

    LINK_EMAIL = 'email'
    LINK_IP = 'ip'
    LINK_DEVICE = 'device'
    LINK_USERNAME = 'username'
    LINK_MANUAL = 'manual'
    LINK_CHOICES = (
        (LINK_EMAIL, 'Same email'),
        (LINK_IP, 'Shared IP'),
        (LINK_DEVICE, 'Shared device'),
        (LINK_USERNAME, 'Similar username'),
        (LINK_MANUAL, 'Manual link'),
    )

    # Invariant: user_id < linked_user_id (enforced in save) so each pair
    # appears once per link type.
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='alt_links')
    linked_user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='alt_linked_by')
    link_type = models.CharField(max_length=10, choices=LINK_CHOICES, db_index=True)
    detail = models.TextField(blank=True, null=True)
    evidence = models.JSONField(default=dict, blank=True)
    auto_created = models.BooleanField(default=True)
    dismissed = models.BooleanField(default=False, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('user', 'linked_user', 'link_type')
        indexes = [
            models.Index(fields=['user', 'dismissed']),
            models.Index(fields=['linked_user', 'dismissed']),
        ]

    def __str__(self):
        return f'{self.user} <-> {self.linked_user} ({self.link_type})'

    def save(self, *args, **kwargs):
        if self.user_id and self.linked_user_id and self.user_id > self.linked_user_id:
            self.user_id, self.linked_user_id = self.linked_user_id, self.user_id
        return super().save(*args, **kwargs)


class SharedIP(models.Model):
    """An IP known to be shared by many unrelated users.

    Mobile carrier CGNAT, Cloudflare edge IPs (e.g. 162.158.x.x when
    ``CF-Connecting-IP`` is missing), corporate/school NAT, public wifi...
    Flagging an IP here excludes it from alt-account / shared-IP detection
    (``find_alts`` and the signup flagger) so staff don't get flooded with
    false "Shared IP" links. It does NOT affect IP bans.
    """

    KIND_MOBILE = 'mobile'
    KIND_CGNAT = 'cgnat'
    KIND_CLOUDFLARE = 'cloudflare'
    KIND_CORPORATE = 'corporate'
    KIND_PUBLIC_WIFI = 'public_wifi'
    KIND_OTHER = 'other'
    KIND_CHOICES = (
        (KIND_MOBILE, 'Mobile carrier (CGNAT)'),
        (KIND_CGNAT, 'CGNAT / ISP NAT'),
        (KIND_CLOUDFLARE, 'Cloudflare / proxy edge'),
        (KIND_CORPORATE, 'Corporate / school NAT'),
        (KIND_PUBLIC_WIFI, 'Public wifi / hotspot'),
        (KIND_OTHER, 'Other shared IP'),
    )

    ip_address = models.GenericIPAddressField(unique=True, db_index=True)
    kind = models.CharField(max_length=12, choices=KIND_CHOICES, default=KIND_MOBILE, db_index=True)
    note = models.TextField(blank=True, null=True)
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='shared_ips_flagged',
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.ip_address} ({self.get_kind_display()})'
