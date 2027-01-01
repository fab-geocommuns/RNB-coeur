from collections.abc import Collection
from typing import TextIO

from batid.models import Candidate
from batid.utils.db import copy_from_file
from django.db import connection
from psycopg import sql

INCOMING_TABLE = "incoming_candidate"


def merge_bdtopo_candidates(*, file: TextIO, columns: Collection[str]) -> None:
    """
    An object already refused, or already pending with the same shape, keeps its row
    and its first created_at, and goes back to inspection. Any other gets a new row.

    Must be called inside a transaction: the lock and the temporary tables need it.
    """
    names = {
        "candidate": sql.Identifier(Candidate._meta.db_table),
        "incoming": sql.Identifier(INCOMING_TABLE),
        "columns": sql.SQL(", ").join(sql.Identifier(column) for column in columns),
    }

    with connection.cursor() as cursor:
        cursor.execute(
            sql.SQL(
                "CREATE TEMP TABLE {incoming} ON COMMIT DROP AS "
                "SELECT {columns} FROM {candidate} WITH NO DATA"
            ).format(**names)
        )
        copy_from_file(
            cursor=cursor, file=file, table=INCOMING_TABLE, columns=columns, sep=";"
        )
        cursor.execute(sql.SQL("ANALYZE {incoming}").format(**names))

        # Departments share objects: files load in parallel but merge one at a time
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtext('bdtopo_candidate_merge'))"
        )

        # Reusing a pending row of another shape would drop that shape uninspected
        cursor.execute(sql.SQL("""
                CREATE TEMP TABLE reused_candidate ON COMMIT DROP AS
                SELECT DISTINCT ON (c.source_id)
                    c.id,
                    i.ctid AS incoming_ctid,
                    c.inspected_at IS NULL AS was_pending
                FROM {candidate} c
                JOIN {incoming} i USING (source_id)
                WHERE c.source = 'bdtopo'
                    AND (
                        (c.inspected_at IS NULL AND c.shape = i.shape)
                        OR c.inspection_details->>'decision' = 'refusal'
                    )
                ORDER BY c.source_id, (c.inspected_at IS NULL) DESC, c.id DESC
                """).format(**names))

        # The decision is checked again: an inspection may have accepted the row since
        cursor.execute(sql.SQL("""
                UPDATE {candidate} c SET
                    shape = i.shape,
                    source_version = i.source_version,
                    address_keys = i.address_keys,
                    is_light = i.is_light,
                    random = i.random,
                    updated_at = i.updated_at,
                    created_by = CASE
                        WHEN r.was_pending THEN c.created_by ELSE i.created_by
                    END,
                    inspected_at = NULL,
                    inspection_details = NULL
                FROM reused_candidate r
                JOIN {incoming} i ON i.ctid = r.incoming_ctid
                WHERE c.id = r.id
                    AND (
                        c.inspected_at IS NULL
                        OR c.inspection_details->>'decision' = 'refusal'
                    )
                """).format(**names))

        cursor.execute(sql.SQL("""
                INSERT INTO {candidate} ({columns})
                SELECT {columns} FROM {incoming} i
                WHERE NOT EXISTS (
                    SELECT 1 FROM reused_candidate r WHERE r.incoming_ctid = i.ctid
                )
                """).format(**names))
