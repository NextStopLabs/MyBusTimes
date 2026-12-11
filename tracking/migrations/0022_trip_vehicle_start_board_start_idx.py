from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models
from django.db.migrations.operations.models import AddIndex


class PostgresOnlyRunSQL(migrations.RunSQL):
    """Run SQL only on PostgreSQL, so local SQLite databases can migrate."""

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor == "postgresql":
            super().database_forwards(app_label, schema_editor, from_state, to_state)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor == "postgresql":
            super().database_backwards(app_label, schema_editor, from_state, to_state)


class AddIndexConcurrentlyOrAddIndex(AddIndexConcurrently):
    """Create the index concurrently on PostgreSQL and normally elsewhere.

    ``AddIndexConcurrently`` only works on PostgreSQL (and is used here to keep
    the production table writable during the build), so fall back to a regular
    index build on SQLite and other backends.
    """

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor == "postgresql":
            super().database_forwards(app_label, schema_editor, from_state, to_state)
        else:
            AddIndex.database_forwards(self, app_label, schema_editor, from_state, to_state)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor == "postgresql":
            super().database_backwards(app_label, schema_editor, from_state, to_state)
        else:
            AddIndex.database_backwards(self, app_label, schema_editor, from_state, to_state)


class Migration(migrations.Migration):

    atomic = False

    dependencies = [
        ('tracking', '0021_triparchive_vehicle_end_idx'),
    ]

    operations = [
        PostgresOnlyRunSQL("SET statement_timeout = 0;"),
        AddIndexConcurrentlyOrAddIndex(
            model_name='trip',
            index=models.Index(fields=['trip_vehicle', 'trip_start_at'], name='trip_vehicle_start_idx'),
        ),
        AddIndexConcurrentlyOrAddIndex(
            model_name='trip',
            index=models.Index(fields=['trip_board', 'trip_start_at'], name='trip_board_start_idx'),
        ),
        PostgresOnlyRunSQL("RESET statement_timeout;"),
    ]
