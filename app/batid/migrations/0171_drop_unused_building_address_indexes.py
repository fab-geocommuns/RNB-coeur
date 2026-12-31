import django.contrib.gis.db.models.fields
from django.db import migrations, models

# Drops 12 indexes of batid_building, batid_building_history and batid_address
# (27 GB in prod) that every write kept updating. batid_building_active_status
# takes over for is_active, unique_rnb_id_event_id for the history rnb_id. No
# query of the code needs the others, except the Django Admin sort of the
# addresses by creation date, which becomes a full scan (accepted, #1172).
#
# batid_building_last_updated_by_idx, batid_building_history_id_idx and
# batid_address_created_at were created by hand, with no migration: they do not
# exist on a fresh DB, hence IF EXISTS.
#
# If lock_timeout fires, the deploy stops before the rollout and the migration is
# replayed later: the replay also drops the index left INVALID.
#
# Reverse is a noop: recreating 27 GB takes hours and must stay a deliberate
# by-hand operation, at a quiet time:
#   CREATE INDEX CONCURRENTLY IF NOT EXISTS batid_building_last_updated_by_idx ON batid_building (event_origin);
#   CREATE INDEX CONCURRENTLY IF NOT EXISTS batid_building_is_active_05db0819 ON batid_building (is_active);
#   CREATE INDEX CONCURRENTLY IF NOT EXISTS bdg_event_type_idx ON batid_building (event_type);
#   CREATE INDEX CONCURRENTLY IF NOT EXISTS batid_building_history_shape_fce459e9_id ON batid_building_history USING GIST (shape);
#   CREATE INDEX CONCURRENTLY IF NOT EXISTS batid_building_history_rnb_id_1cf6da24_like ON batid_building_history (rnb_id varchar_pattern_ops);
#   CREATE INDEX CONCURRENTLY IF NOT EXISTS batid_building_history_rnb_id_1cf6da24 ON batid_building_history (rnb_id);
#   CREATE INDEX CONCURRENTLY IF NOT EXISTS batid_building_history_id_idx ON batid_building_history (id);
#   CREATE INDEX CONCURRENTLY IF NOT EXISTS bdg_history_event_type_idx ON batid_building_history (event_type);
#   CREATE INDEX CONCURRENTLY IF NOT EXISTS bdg_history_status_idx ON batid_building_history (status);
#   CREATE INDEX CONCURRENTLY IF NOT EXISTS batid_building_history_is_active_f0c5f4e7 ON batid_building_history (is_active);
#   CREATE INDEX CONCURRENTLY IF NOT EXISTS batid_address_created_at ON batid_address (created_at);
#   CREATE INDEX CONCURRENTLY IF NOT EXISTS batid_address_ban_update_flag_7cbeefd2_like ON batid_address (ban_update_flag varchar_pattern_ops);
# then check pg_index.indisvalid for each. IF NOT EXISTS skips an INVALID index
# (left by an interrupted DROP or CREATE): drop it with DROP INDEX CONCURRENTLY,
# then run its CREATE again.

DROPPED_INDEXES = [
    "batid_building_last_updated_by_idx",
    "batid_building_is_active_05db0819",
    "bdg_event_type_idx",
    "batid_building_history_shape_fce459e9_id",
    "batid_building_history_rnb_id_1cf6da24_like",
    "batid_building_history_rnb_id_1cf6da24",
    "batid_building_history_id_idx",
    "bdg_history_event_type_idx",
    "bdg_history_status_idx",
    "batid_building_history_is_active_f0c5f4e7",
    "batid_address_created_at",
    "batid_address_ban_update_flag_7cbeefd2_like",
]


class Migration(migrations.Migration):

    atomic = False

    dependencies = [
        ("batid", "0170_drop_legacy_tokens"),
    ]

    operations = [
        migrations.RunSQL(
            "SET statement_timeout = '0';",
            reverse_sql=migrations.RunSQL.noop,
        ),
        migrations.RunSQL(
            "SET lock_timeout = '5s';",
            reverse_sql=migrations.RunSQL.noop,
        ),
        *[
            migrations.RunSQL(
                f"DROP INDEX CONCURRENTLY IF EXISTS {name};",
                reverse_sql=migrations.RunSQL.noop,
            )
            for name in DROPPED_INDEXES
        ],
        # State only: the indexes declared by the models are dropped above.
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveIndex(
                    model_name="building", name="bdg_event_type_idx"
                ),
                migrations.RemoveIndex(
                    model_name="buildinghistoryonly", name="bdg_history_status_idx"
                ),
                migrations.RemoveIndex(
                    model_name="buildinghistoryonly",
                    name="bdg_history_event_type_idx",
                ),
                migrations.AlterField(
                    model_name="building",
                    name="is_active",
                    field=models.BooleanField(default=True),
                ),
                migrations.AlterField(
                    model_name="buildinghistoryonly",
                    name="is_active",
                    field=models.BooleanField(default=True),
                ),
                migrations.AlterField(
                    model_name="buildinghistoryonly",
                    name="rnb_id",
                    field=models.CharField(max_length=12),
                ),
                migrations.AlterField(
                    model_name="buildinghistoryonly",
                    name="shape",
                    field=django.contrib.gis.db.models.fields.GeometryField(
                        null=True, spatial_index=False, srid=4326
                    ),
                ),
            ],
        ),
        migrations.RunSQL(
            f"""
            DO $$
            DECLARE
                remaining text;
            BEGIN
                SELECT string_agg(indexname, ', ' ORDER BY indexname) INTO remaining
                FROM pg_indexes
                WHERE schemaname = 'public'
                AND indexname IN ('{"', '".join(DROPPED_INDEXES)}');
                IF remaining IS NOT NULL THEN
                    RAISE EXCEPTION 'Index encore présents : %. Relancer la migration', remaining;
                END IF;
            END $$;
            """,  # nosec B608: DROPPED_INDEXES holds hardcoded literals, not user input
            reverse_sql=migrations.RunSQL.noop,
        ),
        # The SETs above last for the whole connection: the migrations applied
        # after this one in the same migrate must get the app timeouts back.
        migrations.RunSQL(
            "RESET statement_timeout; RESET lock_timeout;",
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]
