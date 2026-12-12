"""Migrate every legacy ban row into the unified moderation.Ban table.

Covers:
* CustomUser.banned=True                      -> Ban(kind=user, scope=site)
* BannedIps rows                               -> Ban(kind=ip, scope=site)
* DeviceBan(active=True)                       -> Ban(kind=device, scope=site)
* CustomUser.banned_from M2M (feature bans)   -> Ban(kind=user, scope=feature)
* bannedWord.insta_ban=True                    -> warning_points = threshold

Idempotent: re-running skips rows already migrated (matched on the
``migrated`` flag / unique target constraints). Legacy rows are left in
place so old code paths keep working until they are removed.
"""

from django.db import migrations, transaction
from django.utils import timezone


def migrate_forward(apps, schema_editor):
    Ban = apps.get_model('moderation', 'Ban')
    ModEvent = apps.get_model('moderation', 'ModEvent')
    CustomUser = apps.get_model('main', 'CustomUser')
    BannedIps = apps.get_model('main', 'BannedIps')
    DeviceBan = apps.get_model('main', 'DeviceBan')
    BannedWord = apps.get_model('words', 'bannedWord')

    try:
        from django.conf import settings as _settings
        threshold = max(1, int(getattr(_settings, 'MODERATION_WARNING_THRESHOLD', 3)))
    except Exception:
        threshold = 3

    now = timezone.now()
    created = {'user': 0, 'ip': 0, 'device': 0, 'feature': 0}

    # -- 1. Full account bans -------------------------------------------------
    for user in CustomUser.objects.filter(banned=True).only(
            'id', 'banned_reason', 'banned_date').iterator(chunk_size=500):
        expires = user.banned_date
        if expires is not None:
            try:
                if expires <= now:
                    continue  # already expired; skip
            except Exception:
                pass
        if Ban.objects.filter(kind='user', scope='site', user_id=user.id,
                              active=True).exists():
            continue
        ban = Ban.objects.create(
            kind='user', scope='site', user_id=user.id,
            reason=user.banned_reason or '', expires_at=expires,
            active=True, source='manual', migrated=True,
        )
        created['user'] += 1
        try:
            ModEvent.objects.create(
                subject_id=user.id, action='site_ban', ban_id=ban.id,
                details=f'Migrated legacy account ban: {user.banned_reason or ""}'.strip(),
                meta={'migrated': True,
                      'expires_at': expires.isoformat() if expires else None},
            )
        except Exception:
            pass

    # -- 2. IP bans ------------------------------------------------------------
    for row in BannedIps.objects.all().only(
            'id', 'ip_address', 'reason', 'related_user_id').iterator(chunk_size=500):
        if not row.ip_address:
            continue
        if Ban.objects.filter(kind='ip', scope='site', ip_address=row.ip_address,
                              active=True).exists():
            continue
        try:
            ban = Ban.objects.create(
                kind='ip', scope='site', ip_address=row.ip_address,
                reason=row.reason or '', user_id=row.related_user_id,
                active=True, source='manual', migrated=True,
            )
        except Exception:
            continue
        created['ip'] += 1
        try:
            ModEvent.objects.create(
                subject_id=row.related_user_id, action='ip_ban', ban_id=ban.id,
                details=f'Migrated legacy IP ban {row.ip_address}: {row.reason or ""}'.strip(),
                ip_address=row.ip_address, meta={'migrated': True},
            )
        except Exception:
            pass

    # -- 3. Device bans ---------------------------------------------------------
    try:
        device_qs = DeviceBan.objects.filter(active=True).only(
            'id', 'fingerprint', 'reason', 'related_user_id')
    except Exception:
        device_qs = []
    for row in device_qs.iterator(chunk_size=500) if hasattr(device_qs, 'iterator') else device_qs:
        if not row.fingerprint:
            continue
        if Ban.objects.filter(kind='device', scope='site',
                              fingerprint=row.fingerprint, active=True).exists():
            continue
        try:
            ban = Ban.objects.create(
                kind='device', scope='site', fingerprint=row.fingerprint,
                reason=row.reason or '', user_id=row.related_user_id,
                active=True, source='manual', migrated=True,
            )
        except Exception:
            continue
        created['device'] += 1
        try:
            ModEvent.objects.create(
                subject_id=row.related_user_id, action='device_ban', ban_id=ban.id,
                details=f'Migrated legacy device ban: {row.reason or ""}'.strip(),
                meta={'migrated': True},
            )
        except Exception:
            pass

    # -- 4. Feature bans (banned_from M2M) --------------------------------------
    try:
        through = CustomUser.banned_from.through
        for link in through.objects.all().select_related(
                'customuser', 'bantype').iterator(chunk_size=500):
            user_id = getattr(link, 'customuser_id', None)
            ban_type = getattr(link, 'bantype', None)
            feature = getattr(ban_type, 'name', None)
            if not user_id or not feature:
                continue
            if Ban.objects.filter(kind='user', scope='feature', user_id=user_id,
                                  feature=feature, active=True).exists():
                continue
            try:
                ban = Ban.objects.create(
                    kind='user', scope='feature', feature=feature,
                    user_id=user_id, active=True, source='manual', migrated=True,
                    reason='Migrated legacy feature ban',
                )
            except Exception:
                continue
            created['feature'] += 1
            try:
                ModEvent.objects.create(
                    subject_id=user_id, action='feature_ban', ban_id=ban.id,
                    details=f'Migrated legacy feature ban: {feature}',
                    meta={'migrated': True, 'feature': feature},
                )
            except Exception:
                pass
    except Exception:
        pass

    # -- 5. insta_ban words -> warning points ------------------------------------
    try:
        BannedWord.objects.filter(insta_ban=True).update(warning_points=threshold)
        BannedWord.objects.filter(insta_ban=False, warning_points__isnull=True).update(warning_points=1)
    except Exception:
        pass

    print(f'Moderation migration: created bans user={created["user"]} '
          f'ip={created["ip"]} device={created["device"]} feature={created["feature"]}')


def migrate_backward(apps, schema_editor):
    # Leave migrated rows in place on rollback (they are harmless); just
    # drop the flag so a re-migration re-processes them.
    Ban = apps.get_model('moderation', 'Ban')
    Ban.objects.filter(migrated=True).update(migrated=False)


class Migration(migrations.Migration):

    dependencies = [
        ('moderation', '0001_initial'),
        ('main', '0062_alter_device_fingerprint_alter_device_first_seen_and_more'),
        ('words', '0005_bannedword_ban_duration_days_and_more'),
    ]

    operations = [
        migrations.RunPython(migrate_forward, migrate_backward),
    ]
