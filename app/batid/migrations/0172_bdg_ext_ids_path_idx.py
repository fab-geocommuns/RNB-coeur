import django.contrib.postgres.indexes
from django.db import migrations

# jsonb_path_ops halves the 15 GB index and serves @>, but not ?, ?| nor ?& (#1205).
# Build it by hand first in production and sandbox: lock_timeout fails it on any query over 5 s.

OLD_INDEX = "bdg_ext_ids_idx"
NEW_INDEX = "bdg_ext_ids_path_idx"


# IF NOT EXISTS silently accepts the INVALID index a failed CREATE CONCURRENTLY leaves.
def refuse_invalid_index(name: str) -> str:
    return f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM pg_index i
                JOIN pg_class c ON c.oid = i.indexrelid
                WHERE c.relname = '{name}'
                AND NOT i.indisvalid
            ) THEN
                RAISE EXCEPTION 'Index {name} INVALID : le supprimer (DROP INDEX CONCURRENTLY) puis relancer la migration';
            END IF;
        END $$;
        """  # nosec B608: called with hardcoded index names only


class Migration(migrations.Migration):

    atomic = False

    dependencies = [
        ("batid", "0171_drop_unused_building_address_indexes"),
    ]

    operations = [
        migrations.RunSQL(
            "SET statement_timeout = '0';",
            reverse_sql="RESET statement_timeout;",
        ),
        migrations.RunSQL(
            "SET lock_timeout = '5s';",
            reverse_sql="RESET lock_timeout;",
        ),
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {NEW_INDEX} "
                    "ON batid_building USING gin (ext_ids jsonb_path_ops) "
                    "WITH (fastupdate = off);",
                    reverse_sql=f"DROP INDEX CONCURRENTLY IF EXISTS {NEW_INDEX};",
                ),
            ],
            state_operations=[
                migrations.AddIndex(
                    model_name="building",
                    index=django.contrib.postgres.indexes.GinIndex(
                        fields=["ext_ids"],
                        name=NEW_INDEX,
                        opclasses=["jsonb_path_ops"],
                        fastupdate=False,
                    ),
                ),
            ],
        ),
        migrations.RunSQL(
            refuse_invalid_index(NEW_INDEX),
            reverse_sql=refuse_invalid_index(OLD_INDEX),
        ),
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    f"DROP INDEX CONCURRENTLY IF EXISTS {OLD_INDEX};",
                    reverse_sql=f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {OLD_INDEX} "
                    "ON batid_building USING gin (ext_ids) "
                    "WITH (fastupdate = off);",
                ),
            ],
            state_operations=[
                migrations.RemoveIndex(model_name="building", name=OLD_INDEX),
            ],
        ),
        # SET outlives this migration: the next ones run on the same connection.
        migrations.RunSQL(
            "RESET statement_timeout; RESET lock_timeout;",
            reverse_sql="SET statement_timeout = '0'; SET lock_timeout = '5s';",
        ),
    ]
