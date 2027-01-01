from django.db import connection, transaction


def settle_previous_imports() -> None:
    """
    Fill the counters of the inspected imports, then delete their accepted candidates:
    the building and its history hold the result. The next import reuses the refused
    ones.
    """
    with transaction.atomic():
        fill_import_counters()
        delete_accepted_candidates()


def fill_import_counters() -> None:
    """An import with a pending candidate waits. An import already filled is left alone:
    its accepted candidates may be deleted since."""
    with connection.cursor() as cursor:
        cursor.execute("""
            UPDATE batid_buildingimport i SET
                building_created_count = d.created,
                building_updated_count = d.updated,
                building_refused_count = d.refused
            FROM (
                SELECT
                    (created_by->>'id')::int AS import_id,
                    count(*) FILTER (
                        WHERE inspection_details->>'decision' = 'creation'
                    ) AS created,
                    count(*) FILTER (
                        WHERE inspection_details->>'decision' = 'update'
                    ) AS updated,
                    count(*) FILTER (
                        WHERE inspection_details->>'decision' = 'refusal'
                    ) AS refused
                FROM batid_candidate
                GROUP BY 1
                HAVING count(*) FILTER (WHERE inspected_at IS NULL) = 0
            ) d
            WHERE i.id = d.import_id
                AND coalesce(i.building_created_count, 0)
                    + coalesce(i.building_updated_count, 0)
                    + coalesce(i.building_refused_count, 0) = 0
            """)


def delete_accepted_candidates() -> None:
    """Those of an import without counters are kept: they are the only trace of its
    decisions."""
    with connection.cursor() as cursor:
        cursor.execute("""
            DELETE FROM batid_candidate c
            USING batid_buildingimport i
            WHERE i.id = (c.created_by->>'id')::int
                AND c.inspection_details->>'decision' IN ('creation', 'update')
                AND coalesce(i.building_created_count, 0)
                    + coalesce(i.building_updated_count, 0)
                    + coalesce(i.building_refused_count, 0) > 0
            """)
