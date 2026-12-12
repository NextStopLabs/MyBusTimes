import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('moderation', '0003_alter_modevent_action_banappeal'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='SharedIP',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('ip_address', models.GenericIPAddressField(db_index=True, unique=True)),
                ('kind', models.CharField(choices=[('mobile', 'Mobile carrier (CGNAT)'), ('cgnat', 'CGNAT / ISP NAT'), ('cloudflare', 'Cloudflare / proxy edge'), ('corporate', 'Corporate / school NAT'), ('public_wifi', 'Public wifi / hotspot'), ('other', 'Other shared IP')], db_index=True, default='mobile', max_length=12)),
                ('note', models.TextField(blank=True, null=True)),
                ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
                ('created_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='shared_ips_flagged', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'ordering': ['-created_at'],
            },
        ),
        migrations.AlterField(
            model_name='modevent',
            name='action',
            field=models.CharField(choices=[('site_ban', 'Site ban'), ('site_unban', 'Site unban'), ('ip_ban', 'IP ban'), ('ip_unban', 'IP unban'), ('device_ban', 'Device ban'), ('device_unban', 'Device unban'), ('feature_ban', 'Feature ban'), ('feature_unban', 'Feature unban'), ('warning', 'Warning'), ('warnings_cleared', 'Warnings cleared'), ('word_hit', 'Banned-word hit'), ('alt_flagged', 'Alt account flagged'), ('alt_dismissed', 'Alt link dismissed'), ('shared_ip_flag', 'Shared IP flagged'), ('shared_ip_unflag', 'Shared IP unflagged'), ('note', 'Moderator note'), ('appeal_submitted', 'Ban appeal submitted'), ('appeal_approved', 'Ban appeal approved'), ('appeal_denied', 'Ban appeal denied')], db_index=True, max_length=20),
        ),
    ]
