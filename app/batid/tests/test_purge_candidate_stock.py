import csv
import gzip
import io
import json
import math
import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import boto3
import psycopg
from batid.management.commands import purge_candidate_stock
from batid.management.commands.purge_candidate_stock import (
    CHECK_TABLE,
    S3_PREFIX,
    CandidateArchiveError,
    ChunkReader,
    LocalStore,
    archive_candidates,
    copy_archive,
    first_s3_store,
    reduce_candidates,
    restore_candidates,
    second_s3_store,
    verify_archive,
)
from batid.models import Building, BuildingImport, Candidate
from django.contrib.gis.geos import GEOSGeometry
from django.core.management import CommandError, call_command
from django.db import DatabaseError, connection, transaction
from django.test import SimpleTestCase, TransactionTestCase
from moto import mock_aws

CREATION = {"decision": "creation", "rnb_id": "RNB_ID"}
AMBIGUOUS = {
    "decision": "refusal",
    "reason": "ambiguous_overlap",
    "conflict_with_bdg": 1,
}
TOO_SMALL = {"decision": "refusal", "reason": "area_too_small"}
NOTHING_TO_UPDATE = {"decision": "refusal", "reason": "nothing_to_update"}
SQUARE = "MULTIPOLYGON(((2.35 48.85,2.36 48.85,2.36 48.86,2.35 48.86,2.35 48.85)))"

S3_ENV = {
    "S3_BACKUP_ACCESS_KEY_ID": "test",
    "S3_BACKUP_SECRET_ACCESS_KEY": "test",
    "S3_BACKUP_ENDPOINT_URL": "https://s3.us-east-1.amazonaws.com",
    "S3_BACKUP_REGION_NAME": "us-east-1",
    "S3_BACKUP_BUCKET_NAME": "first-bucket",
    "S3_SCALEWAY_ACCESS_KEY_ID": "test",
    "S3_SCALEWAY_SECRET_ACCESS_KEY": "test",
    "S3_SCALEWAY_ENDPOINT_URL": "https://s3.us-east-1.amazonaws.com",
    "S3_SCALEWAY_REGION_NAME": "us-east-1",
}


def _day(year: int, month: int = 1) -> datetime:
    return datetime(year, month, 15, tzinfo=timezone.utc)


def _candidate(
    *,
    source_id: str,
    created: datetime = _day(2026, 9),
    inspected: datetime | None = _day(2026, 10),
    details: dict | None = None,
    building_import: BuildingImport | None = None,
    **fields,
) -> Candidate:
    """An inspected candidate, or a pending one when it has no details."""
    candidate = Candidate.objects.create(
        **{
            "source": "bdtopo",
            "source_version": "2026-09-15",
            "source_id": source_id,
            "shape": GEOSGeometry(SQUARE, srid=4326),
            "address_keys": [],
            "is_light": False,
            "random": 7,
            "created_by": (
                {"source": "import", "id": building_import.id}
                if building_import
                else None
            ),
            "inspected_at": inspected if details else None,
            "inspection_details": details,
            **fields,
        }
    )
    Candidate.objects.filter(id=candidate.id).update(created_at=created)
    candidate.refresh_from_db()
    return candidate


def _import() -> BuildingImport:
    return BuildingImport.objects.create(
        import_source="bdtopo",
        candidate_created_count=5,
        building_created_count=0,
        building_updated_count=0,
        building_refused_count=0,
    )


def _state() -> tuple:
    return (
        list(BuildingImport.objects.order_by("id").values()),
        list(Candidate.objects.order_by("id").values()),
    )


class CandidateArchiveTestCase(TransactionTestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)
        self.addCleanup(self._drop_check_table)
        self.first = LocalStore(str(self.directory / "first"))
        self.second = LocalStore(str(self.directory / "second"))

    def _drop_check_table(self):
        with connection.cursor() as cursor:
            cursor.execute(f"DROP TABLE IF EXISTS {CHECK_TABLE}")

    def _archive_and_verify(self) -> str:
        name = archive_candidates(self.first)
        verify_archive(name=name, store=self.first)
        return name

    def _archive_verify_and_copy(self) -> str:
        name = self._archive_and_verify()
        copy_archive(name=name, first=self.first, second=self.second)
        return name

    def _reduce(self, name: str) -> None:
        reduce_candidates(name=name, first=self.first, second=self.second)

    def _assert_reduce_stops(self, *, name: str, message: str) -> None:
        before = _state()
        with self.assertRaisesRegex(CandidateArchiveError, message):
            self._reduce(name)
        self.assertEqual(_state(), before)


class TestReduceCandidates(CandidateArchiveTestCase):
    def test_full_run_through_the_command(self):
        """
        Input: one object per case, then the four actions of the command with local
        folders: refused in three releases, refused then absent from the last release,
        refused BDNB, pending in an old release, accepted, "nothing_to_update",
        refused then accepted.
        Expected: the first four are kept, one row each, all columns identical except
        the created_at of the object refused three times, which takes its first date.
        The three others are gone. The counters of the import are filled.
        """
        building_import = _import()
        first_refusal = _candidate(
            source_id="THREE_TIMES",
            source_version="2023-12-15",
            created=_day(2023, 12),
            inspected=_day(2024, 1),
            details=TOO_SMALL,
        )
        _candidate(
            source_id="THREE_TIMES",
            source_version="2026-06-15",
            created=_day(2026, 6),
            inspected=_day(2026, 7),
            details=AMBIGUOUS,
        )
        last_refusal = _candidate(
            source_id="THREE_TIMES", details=AMBIGUOUS, building_import=building_import
        )
        withdrawn = _candidate(
            source_id="WITHDRAWN",
            source_version="2024-03-15",
            created=_day(2024, 3),
            inspected=_day(2024, 4),
            details=AMBIGUOUS,
        )
        bdnb = _candidate(
            source_id="BDNB",
            source="bdnb",
            source_version="2023_01",
            created=_day(2023, 9),
            inspected=_day(2023, 10),
            details=AMBIGUOUS,
        )
        pending = _candidate(
            source_id="PENDING", source_version="2025-12-15", created=_day(2025, 12)
        )
        _candidate(
            source_id="ACCEPTED", details=CREATION, building_import=building_import
        )
        _candidate(
            source_id="NOTHING",
            details=NOTHING_TO_UPDATE,
            building_import=building_import,
        )
        _candidate(
            source_id="REFUSED_THEN_ACCEPTED",
            created=_day(2025, 9),
            inspected=_day(2025, 10),
            details=AMBIGUOUS,
        )
        _candidate(
            source_id="REFUSED_THEN_ACCEPTED",
            details=CREATION,
            building_import=building_import,
        )
        kept_ids = [last_refusal.id, withdrawn.id, bdnb.id, pending.id]
        expected = list(
            Candidate.objects.filter(id__in=kept_ids).order_by("id").values()
        )
        expected[0]["created_at"] = first_refusal.created_at

        local_dir = f"--local-dir={self.directory}"
        call_command("purge_candidate_stock", "archive", local_dir)
        (archive,) = (self.directory / "first").glob("*_missing_rnb_ids.csv.gz")
        name = f"--name={archive.name.removesuffix('_missing_rnb_ids.csv.gz')}"
        for action in ("verify", "copy", "reduce"):
            call_command("purge_candidate_stock", action, name, local_dir)

        self.assertEqual(list(Candidate.objects.order_by("id").values()), expected)
        building_import.refresh_from_db()
        self.assertEqual(
            (
                building_import.building_created_count,
                building_import.building_updated_count,
                building_import.building_refused_count,
                building_import.candidate_created_count,
            ),
            (2, 0, 2, 5),
        )

    def test_the_last_inspection_decides(self):
        """
        Input: four objects with two rows each. Refused, then accepted, the accepted
        row having the lower id. Refused, then "nothing_to_update". Accepted, then
        refused. Refused twice, the last refusal having the lower id.
        Expected: only the last refusal of the last two objects is kept.
        """
        before, after = _day(2025, 10), _day(2026, 10)
        _candidate(source_id="NOW_ACCEPTED", inspected=after, details=CREATION)
        _candidate(source_id="NOW_ACCEPTED", inspected=before, details=AMBIGUOUS)
        _candidate(source_id="NOW_KNOWN", inspected=before, details=AMBIGUOUS)
        _candidate(source_id="NOW_KNOWN", inspected=after, details=NOTHING_TO_UPDATE)
        _candidate(source_id="NOW_REFUSED", inspected=before, details=CREATION)
        kept = _candidate(source_id="NOW_REFUSED", inspected=after, details=AMBIGUOUS)
        last = _candidate(source_id="STILL_REFUSED", inspected=after, details=AMBIGUOUS)
        _candidate(source_id="STILL_REFUSED", inspected=before, details=TOO_SMALL)

        self._reduce(self._archive_verify_and_copy())

        self.assertEqual(
            [c.id for c in Candidate.objects.order_by("id")], [kept.id, last.id]
        )

    def test_table_changed_since_the_archive(self):
        """
        Input: a verified and copied archive, then one change of the table: a decision
        rewritten, a shape emptied, two ids replaced by two others of the same sum, a
        candidate inspected, a candidate added.
        Expected: each change stops the reduction, table and counters untouched.
        """
        first = _candidate(source_id="FIRST", details=AMBIGUOUS)
        second = _candidate(source_id="SECOND", details=AMBIGUOUS)
        pending = _candidate(source_id="PENDING")
        name = self._archive_verify_and_copy()

        def replace_ids():
            Candidate.objects.filter(id=first.id).update(id=first.id - 1000)
            Candidate.objects.filter(id=second.id).update(id=second.id + 1000)

        changes = {
            "decision": lambda: Candidate.objects.filter(id=first.id).update(
                inspection_details=TOO_SMALL
            ),
            "shape": lambda: Candidate.objects.filter(id=first.id).update(shape=None),
            "ids": replace_ids,
            "inspection": lambda: Candidate.objects.filter(id=pending.id).update(
                inspected_at=_day(2026, 12), inspection_details=AMBIGUOUS
            ),
            "addition": lambda: _candidate(source_id="ADDED"),
        }
        for label, change in changes.items():
            with self.subTest(label):
                with transaction.atomic():
                    change()
                    self._assert_reduce_stops(name=name, message="the table changed")
                    transaction.set_rollback(True)

    def test_other_session_time_zone(self):
        """
        Input: an archive verified in UTC, reduced by a session in another time zone.
        Expected: the reduction accepts it.
        """
        _candidate(source_id="REFUSED", details=AMBIGUOUS)
        _candidate(source_id="ACCEPTED", details=CREATION)
        name = self._archive_verify_and_copy()

        with connection.cursor() as cursor:
            cursor.execute("SHOW TIME ZONE")
            self.addCleanup(self._set_time_zone, cursor.fetchone()[0])
        self._set_time_zone("Asia/Tokyo")
        self._reduce(name)

        self.assertEqual(Candidate.objects.get().source_id, "REFUSED")

    @staticmethod
    def _set_time_zone(time_zone: str) -> None:
        with connection.cursor() as cursor:
            cursor.execute("SELECT set_config('TimeZone', %s, false)", [time_zone])

    def test_archive_replaced_or_missing(self):
        """
        Input: a verified and copied archive, then the stock of the first or the second
        store emptied or removed, or one of the two records removed.
        Expected: the reduction stops each time, table untouched.
        """
        _candidate(source_id="REFUSED", details=AMBIGUOUS)
        name = self._archive_verify_and_copy()

        for path, message in {
            f"first/{name}.csv.gz": "changed since",
            f"second/{name}.csv.gz": "changed since",
            f"second/{name}_missing_rnb_ids.csv.gz": "changed since",
            f"first/{name}.json": "run 'verify' first",
            f"first/{name}.second_copy.json": "run 'copy' first",
        }.items():
            target = self.directory / path
            saved = self.directory / "saved"
            with self.subTest(f"{path} removed"):
                target.rename(saved)
                self._assert_reduce_stops(name=name, message=message)
            if path.endswith(".gz"):
                with self.subTest(f"{path} emptied"):
                    target.touch()
                    self._assert_reduce_stops(name=name, message=message)
            saved.replace(target)

        self._reduce(name)

    def test_error_after_the_truncate(self):
        """
        Input: a reduction whose INSERT, just after the TRUNCATE, fails (trigger).
        Expected: table and counters untouched.
        """
        building_import = _import()
        _candidate(
            source_id="REFUSED", details=AMBIGUOUS, building_import=building_import
        )
        _candidate(
            source_id="ACCEPTED", details=CREATION, building_import=building_import
        )
        name = self._archive_verify_and_copy()
        before = _state()

        with connection.cursor() as cursor:
            cursor.execute("""
                CREATE FUNCTION refuse_candidate() RETURNS trigger LANGUAGE plpgsql AS
                $$ BEGIN RAISE EXCEPTION 'disk full'; END $$;
                CREATE TRIGGER refuse_candidate BEFORE INSERT ON batid_candidate
                FOR EACH ROW EXECUTE FUNCTION refuse_candidate();
                """)
        try:
            with self.assertRaisesRegex(DatabaseError, "disk full"):
                self._reduce(name)
        finally:
            with connection.cursor() as cursor:
                cursor.execute("DROP FUNCTION refuse_candidate CASCADE")

        self.assertEqual(_state(), before)

    def test_partly_inspected_import(self):
        """
        Input: an import with a refused and a pending candidate.
        Expected: the reduction stops and names the import, counters untouched.
        """
        building_import = _import()
        _candidate(
            source_id="REFUSED", details=AMBIGUOUS, building_import=building_import
        )
        _candidate(source_id="PENDING", building_import=building_import)
        name = self._archive_verify_and_copy()

        self._assert_reduce_stops(name=name, message=rf"\[{building_import.id}\]")

    def test_out_of_date_statistics(self):
        """
        Input: statistics computed on the empty table, then two candidates.
        Expected: the statistics count both when the rows to keep are prepared.
        """
        with connection.cursor() as cursor:
            cursor.execute("ANALYZE batid_candidate")
        _candidate(source_id="REFUSED", details=AMBIGUOUS)
        _candidate(source_id="ACCEPTED", details=CREATION)
        name = self._archive_verify_and_copy()
        estimates = []
        prepare = purge_candidate_stock._prepare_kept_candidates

        def prepare_and_record(cursor):
            cursor.execute(
                "SELECT reltuples FROM pg_class WHERE oid = 'batid_candidate'::regclass"
            )
            estimates.append(cursor.fetchone()[0])
            return prepare(cursor)

        with mock.patch.object(
            purge_candidate_stock, "_prepare_kept_candidates", prepare_and_record
        ):
            self._reduce(name)

        self.assertEqual(estimates, [2])

    def test_next_id_after_the_reduction(self):
        """
        Input: a reduction that removes the candidate with the highest id, then a new
        candidate.
        Expected: its id is above the previous maximum.
        """
        _candidate(source_id="REFUSED", details=AMBIGUOUS)
        highest = _candidate(source_id="ACCEPTED", details=CREATION).id

        self._reduce(self._archive_verify_and_copy())

        self.assertGreater(_candidate(source_id="NEW").id, highest)


class TestArchiveAndVerify(CandidateArchiveTestCase):
    def test_missing_rnb_ids(self):
        """
        Input: three accepted candidates whose RNB ID is in the building table, only in
        its history, and nowhere, and a refused candidate.
        Expected: only the third one is in the file of missing RNB IDs.
        """
        for rnb_id in ("CURRENT", "HISTORY"):
            Building.objects.create(
                rnb_id=rnb_id,
                shape=GEOSGeometry(SQUARE, srid=4326),
                status="constructed",
            )
        # The versioning trigger writes the previous row, and its RNB ID, in the history
        Building.objects.filter(rnb_id="HISTORY").update(rnb_id="RENAMED")
        for rnb_id in ("CURRENT", "HISTORY", "NOWHERE"):
            _candidate(
                source_id=f"BAT_{rnb_id}",
                details={"decision": "creation", "rnb_id": rnb_id},
            )
        _candidate(source_id="REFUSED", details=AMBIGUOUS)

        name = archive_candidates(self.first)

        path = self.directory / "first" / f"{name}_missing_rnb_ids.csv.gz"
        with gzip.open(path, "rt") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(
            [(row["rnb_id"], row["source_id"]) for row in rows],
            [("NOWHERE", "BAT_NOWHERE")],
        )
        self.assertEqual(
            list(rows[0]),
            ["rnb_id", "source", "source_id", "source_version", "inspected_at"],
        )

    def test_empty_table(self):
        """
        Input: no candidate.
        Expected: the archive stops, nothing is sent.
        """
        with self.assertRaisesRegex(CandidateArchiveError, "nothing sent"):
            archive_candidates(self.first)

        self.assertEqual(os.listdir(self.directory / "first"), [])

    def test_verify_again(self):
        """
        Input: a verified archive, verified again as it is, then after its content is
        replaced by the archive of another table.
        Expected: accepted the first time, refused the second time; the record is never
        rewritten and the check table keeps the content of the good archive.
        """
        _candidate(source_id="REFUSED", details=AMBIGUOUS)
        name = self._archive_and_verify()
        record = self.directory / "first" / f"{name}.json"
        before = record.read_bytes(), record.stat().st_mtime_ns

        verify_archive(name=name, store=self.first)
        self.assertEqual((record.read_bytes(), record.stat().st_mtime_ns), before)

        archive = self.directory / "first" / f"{name}.csv.gz"
        altered = gzip.decompress(archive.read_bytes()).replace(b"REFUSED", b"ALTERED")
        archive.write_bytes(gzip.compress(altered))
        with self.assertRaisesRegex(CandidateArchiveError, "differs from"):
            verify_archive(name=name, store=self.first)

        self.assertEqual((record.read_bytes(), record.stat().st_mtime_ns), before)
        with connection.cursor() as cursor:
            cursor.execute(f"SELECT source_id FROM {CHECK_TABLE}")
            self.assertEqual(cursor.fetchall(), [("REFUSED",)])

    def test_columns_in_another_order(self):
        """
        Input: an archive whose source and source_id columns are swapped, header
        included.
        Expected: the reload is refused, no record is written.
        """
        _candidate(source_id="REFUSED", details=AMBIGUOUS)
        name = archive_candidates(self.first)
        archive = self.directory / "first" / f"{name}.csv.gz"
        with gzip.open(archive, "rt", newline="") as f:
            rows = list(csv.reader(f))
        i, j = rows[0].index("source"), rows[0].index("source_id")
        for row in rows:
            row[i], row[j] = row[j], row[i]
        with gzip.open(archive, "wt", newline="") as f:
            csv.writer(f).writerows(rows)

        with self.assertRaises(psycopg.DataError):
            verify_archive(name=name, store=self.first)

        self.assertFalse((self.directory / "first" / f"{name}.json").exists())

    def test_way_back(self):
        """
        Input: candidates with a shape over 128 KB, NULL and empty strings, quotes, line
        breaks and backslashes, archived then reduced; the table is then filled again
        from the check table.
        Expected: same rows as before the reduction, and the checksum of the record.
        """
        ring = [
            (2.35 + 0.01 * math.cos(a), 48.85 + 0.01 * math.sin(a))
            for a in (2 * math.pi * i / 9000 for i in range(9000))
        ]
        points = ",".join(f"{x!r} {y!r}" for x, y in [*ring, ring[0]])
        large = GEOSGeometry(f"POLYGON(({points}))", srid=4326)
        self.assertGreater(len(large.wkb), 128 * 1024)
        _candidate(source_id="LARGE", shape=large, details=CREATION)
        _candidate(
            source_id="NULLS",
            shape=None,
            source_version=None,
            address_keys=None,
            is_light=None,
            details=CREATION,
        )
        _candidate(
            source_id="",
            source_version="",
            address_keys=["", 'a"b', "c\nd", "e\\f", "g,h", "NULL"],
            details={"decision": "creation", "rnb_id": 'quote " line\nbreak \\.'},
        )
        _candidate(source_id="REFUSED", details=AMBIGUOUS)
        before = _state()

        name = self._archive_verify_and_copy()
        self._reduce(name)
        self.assertEqual(Candidate.objects.count(), 1)

        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL TIME ZONE 'UTC'")
            cursor.execute("LOCK TABLE batid_candidate IN ACCESS EXCLUSIVE MODE")
            cursor.execute("TRUNCATE batid_candidate")
            cursor.execute(f"INSERT INTO batid_candidate SELECT * FROM {CHECK_TABLE}")
            cursor.execute(
                "SELECT count(*), sum(hashtextextended(c::text, 0)::numeric) "
                "FROM batid_candidate c"
            )
            rows, checksum = cursor.fetchone()

        record = json.loads((self.directory / "first" / f"{name}.json").read_text())
        self.assertEqual((rows, str(checksum)), (record["rows"], record["checksum"]))
        self.assertEqual(_state(), before)


class TestCommandArguments(SimpleTestCase):
    def test_command_without_name(self):
        """
        Input: verify without name.
        Expected: an error naming the missing argument.
        """
        with self.assertRaisesRegex(CommandError, "--name is required"):
            call_command("purge_candidate_stock", "verify")


class TestChunkReader(SimpleTestCase):
    def test_exact_reads(self):
        """
        Input: 25 bytes in chunks of 1, 0, 14 and 10 bytes, read 10 by 10.
        Expected: 10, 10, then the 5 last bytes, then nothing.
        """
        content = bytes(range(25))
        reader = ChunkReader([content[:1], b"", content[1:15], content[15:]])

        reads = [reader.read(10) for _ in range(4)]

        self.assertEqual(reads, [content[:10], content[10:20], content[20:], b""])


def _indexes() -> list[tuple]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT indexname, indexdef FROM pg_indexes "
            "WHERE tablename = 'batid_candidate' ORDER BY 1"
        )
        return cursor.fetchall()


class TestRestoreCandidates(CandidateArchiveTestCase):
    def setUp(self):
        super().setUp()
        _candidate(source_id="ACCEPTED", details=CREATION)
        _candidate(
            source_id="REFUSED_TWICE",
            created=_day(2025, 9),
            inspected=_day(2025, 10),
            details=AMBIGUOUS,
        )
        _candidate(source_id="REFUSED_TWICE", details=TOO_SMALL)
        _candidate(source_id="PENDING")
        self.archived = list(Candidate.objects.order_by("id").values())
        self.indexes = _indexes()
        self.name = self._archive_verify_and_copy()
        self._reduce(self.name)
        self.assertEqual(Candidate.objects.count(), 2)

    def _assert_restore_stops(self, message: str) -> None:
        before = _state()
        with self.assertRaisesRegex(CandidateArchiveError, message):
            restore_candidates(name=self.name, store=self.first)
        self.assertEqual(_state(), before)
        self.assertEqual(_indexes(), self.indexes)

    def test_the_archived_table_is_back(self):
        """
        Input: 4 candidates reduced to 2, then the action 'restore' of the command.
        Expected: the 4 candidates with all their columns, the same indexes, and a new
        candidate gets an id never used.
        """
        call_command(
            "purge_candidate_stock",
            "restore",
            f"--name={self.name}",
            f"--local-dir={self.directory}",
        )

        self.assertEqual(list(Candidate.objects.order_by("id").values()), self.archived)
        self.assertEqual(_indexes(), self.indexes)
        self.assertGreater(_candidate(source_id="NEW").id, self.archived[-1]["id"])

    def test_a_restored_table_can_be_reduced_again(self):
        """
        Input: a table reduced, restored, then reduced again with the same archive.
        Expected: the same rows as after the first reduction.
        """
        reduced = list(Candidate.objects.order_by("id").values())

        restore_candidates(name=self.name, store=self.first)
        self._reduce(self.name)

        self.assertEqual(list(Candidate.objects.order_by("id").values()), reduced)

    def test_a_candidate_added_since_stops_the_restore(self):
        """
        Input: a candidate proposed by an import after the reduction.
        Expected: an error, the table and its indexes unchanged.
        """
        _candidate(source_id="NEW")
        self._assert_restore_stops("^1 candidates are newer than the archive")

    def test_a_candidate_inspected_since_stops_the_restore(self):
        """
        Input: the pending candidate is refused after the reduction.
        Expected: an error, the table and its indexes unchanged.
        """
        Candidate.objects.filter(source_id="PENDING").update(
            inspected_at=_day(2027), inspection_details=TOO_SMALL
        )
        self._assert_restore_stops("^1 candidates are newer than the archive")

    def test_missing_or_empty_check_table_stops_the_restore(self):
        """
        Input: the check table emptied, as after a crash of the database, then dropped,
        then filled again by 'verify'.
        Expected: an error asking for 'verify' twice, then the 4 candidates are back.
        """
        with connection.cursor() as cursor:
            cursor.execute(f"TRUNCATE {CHECK_TABLE}")
        self._assert_restore_stops("holds 0 candidates, archived 4: run 'verify' first")
        self._drop_check_table()
        self._assert_restore_stops("holds None candidates, archived 4: run 'verify'")

        verify_archive(name=self.name, store=self.first)
        restore_candidates(name=self.name, store=self.first)
        self.assertEqual(list(Candidate.objects.order_by("id").values()), self.archived)

    def test_altered_check_table_is_rolled_back(self):
        """
        Input: the RNB ID of one creation altered in the check table, same number of rows.
        Expected: an error after the reload, the reduced table and its indexes back.
        """
        with connection.cursor() as cursor:
            cursor.execute(
                f"UPDATE {CHECK_TABLE} SET inspection_details = %s "
                "WHERE source_id = 'ACCEPTED'",
                [json.dumps({**CREATION, "rnb_id": "OTHER"})],
            )
        self._assert_restore_stops("^the restored table differs from the archive")


@mock_aws
class TestS3Stores(CandidateArchiveTestCase):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, S3_ENV)
        env.start()
        self.addCleanup(env.stop)
        self.s3 = boto3.client("s3", region_name="us-east-1")
        for bucket in ("first-bucket", "second-bucket"):
            self.s3.create_bucket(Bucket=bucket)
        self.first = first_s3_store()
        self.second = second_s3_store("second-bucket")

    def _keys(self, bucket: str) -> list[str]:
        return [
            o["Key"] for o in self.s3.list_objects_v2(Bucket=bucket).get("Contents", [])
        ]

    def _body(self, *, bucket: str, key: str) -> bytes:
        return self.s3.get_object(Bucket=bucket, Key=key)["Body"].read()

    @mock.patch.object(purge_candidate_stock, "S3_PART_SIZE", 5 * 1024 * 1024)
    def test_object_over_one_part(self):
        """
        Input: 12 MB sent in chunks of 1 MB, with parts of 5 MB.
        Expected: a multipart object, same bytes read back.
        """
        content = os.urandom(12 * 1024 * 1024)
        chunks = [content[i : i + 1024**2] for i in range(0, len(content), 1024**2)]

        self.first.write(name="big", stream=ChunkReader(chunks))

        # The ETag of a multipart object ends with its number of parts
        self.assertTrue(self.first.fingerprint("big")["etag"].endswith('-3"'))
        with self.first.open("big") as stream:
            self.assertEqual(stream.read(), content)

    @mock.patch.object(purge_candidate_stock, "S3_PART_SIZE", 5 * 1024 * 1024)
    def test_interrupted_write(self):
        """
        Input: a stream that fails after 11 MB, sent to S3 with parts of 5 MB, and to a
        local folder.
        Expected: no object and no unfinished upload.
        """

        def failing_chunks():
            yield bytes(11 * 1024 * 1024)
            raise ConnectionError("cut")

        local = LocalStore(str(self.directory / "first"))
        for store in (self.first, local):
            with self.subTest(type(store).__name__):
                with self.assertRaisesRegex(ConnectionError, "cut"):
                    store.write(name="cut", stream=ChunkReader(failing_chunks()))

        self.assertEqual(self._keys("first-bucket"), [])
        uploads = self.s3.list_multipart_uploads(Bucket="first-bucket")
        self.assertNotIn("Uploads", uploads)
        self.assertEqual(os.listdir(self.directory / "first"), [])

    def test_name_already_taken(self):
        """
        Input: an object written twice under the same name, on S3 and in a folder.
        Expected: the second write is refused, the first content is kept.
        """
        local = LocalStore(str(self.directory / "first"))
        for store in (self.first, local):
            with self.subTest(type(store).__name__):
                store.write(name="taken", stream=io.BytesIO(b"first"))
                with self.assertRaisesRegex(CandidateArchiveError, "already exists"):
                    store.write(name="taken", stream=io.BytesIO(b"second"))
                with store.open("taken") as stream:
                    self.assertEqual(stream.read(), b"first")

    def test_second_copy(self):
        """
        Input: archive, verify, copy launched twice, then reduce, on two S3 buckets.
        Expected: same bytes for both objects in the two buckets, the reduction is done.
        """
        _candidate(source_id="REFUSED", details=AMBIGUOUS)
        _candidate(source_id="ACCEPTED", details=CREATION)

        name = self._archive_verify_and_copy()
        copy_archive(name=name, first=self.first, second=self.second)

        keys = [f"{S3_PREFIX}{name}{s}" for s in (".csv.gz", "_missing_rnb_ids.csv.gz")]
        self.assertCountEqual(self._keys("second-bucket"), keys)
        for key in keys:
            self.assertEqual(
                self._body(bucket="second-bucket", key=key),
                self._body(bucket="first-bucket", key=key),
            )
        self._reduce(name)
        self.assertEqual(Candidate.objects.get().source_id, "REFUSED")

    def test_altered_second_copy(self):
        """
        Input: a verified archive whose object in the second bucket holds other bytes.
        Expected: the copy stops without a record, so the reduction stops too.
        """
        _candidate(source_id="REFUSED", details=AMBIGUOUS)
        name = self._archive_and_verify()
        self.s3.put_object(
            Bucket="second-bucket", Key=f"{S3_PREFIX}{name}.csv.gz", Body=b"altered"
        )

        with self.assertRaisesRegex(CandidateArchiveError, "differs from the verified"):
            copy_archive(name=name, first=self.first, second=self.second)

        self.assertNotIn(
            f"{S3_PREFIX}{name}.second_copy.json", self._keys("first-bucket")
        )
        self._assert_reduce_stops(name=name, message="run 'copy' first")

    def test_command_without_second_bucket(self):
        """
        Input: copy with a name, neither second bucket nor local folder.
        Expected: an error naming the missing argument.
        """
        with self.assertRaisesRegex(CommandError, "--second-bucket is required"):
            call_command("purge_candidate_stock", "copy", "--name=stock_x")
