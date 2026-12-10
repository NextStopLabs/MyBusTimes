from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tracking', '0020_remove_tracking_tracking_tr_trip_en_1a75f4_idx_and_more'),
    ]

    operations = [
        migrations.AddIndex(
            model_name='triparchive',
            index=models.Index(
                fields=['trip_vehicle', 'trip_end_at'],
                name='triparchive_vehicle_end_idx',
            ),
        ),
    ]
