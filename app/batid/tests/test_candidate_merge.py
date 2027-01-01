import json
import threading
import time
from datetime import datetime, timezone
from io import StringIO

from batid.models import Building, BuildingImport, Candidate
from batid.services.candidate import Inspector
from batid.services.imports.candidate_merge import merge_bdtopo_candidates
from batid.tests.factories.users import UserFactory
from batid.utils.db import building_versioning_dangerously_disabled
from django.contrib.gis.geos import GEOSGeometry
from django.db import connection, connections, transaction
from django.test import TransactionTestCase, override_settings

FIRST_SEEN = datetime(2023, 12, 1, tzinfo=timezone.utc)
INSPECTED = datetime(2026, 10, 28, tzinfo=timezone.utc)
MERGED_AT = "2027-01-18 01:00:00+00"
OLD_VERSION = "2026-09-15"
NEW_VERSION = "2026-12-15"
OLD_IMPORT = {"source": "import", "id": 1}
NEW_IMPORT = {"source": "import", "id": 2}
COLUMNS = (
    "shape",
    "is_light",
    "source",
    "source_id",
    "address_keys",
    "created_at",
    "updated_at",
    "random",
    "created_by",
    "source_version",
)
AMBIGUOUS = {
    "decision": "refusal",
    "reason": "ambiguous_overlap",
    "conflict_with_bdg": 1,
}


def _square(*, west: float = 2.35, side_m: float = 10) -> str:
    """A square whose south-west corner is in Paris, as WKT."""
    south = 48.85
    east, north = west + side_m / 73_200, south + side_m / 111_200
    return (
        f"MULTIPOLYGON((({west} {south},{east} {south},{east} {north},"
        f"{west} {north},{west} {south})))"
    )


SHAPE = _square()
# Covers half of SHAPE: neither a match nor a separate building
HALF_SHIFTED_SHAPE = _square(west=2.35 + 5 / 73_200)
FAR_SHAPE = _square(west=2.36)


def _merge(*objects: tuple[str, str]) -> None:
    """Merge (source_id, shape) pairs, read from a file of the new release."""
    lines = [
        ";".join(
            [
                shape,
                "f",
                "bdtopo",
                source_id,
                "{}",
                MERGED_AT,
                MERGED_AT,
                "42",
                json.dumps(NEW_IMPORT),
                NEW_VERSION,
            ]
        )
        for source_id, shape in objects
    ]
    with transaction.atomic():
        merge_bdtopo_candidates(file=StringIO("\n".join(lines) + "\n"), columns=COLUMNS)


def _candidate(
    *,
    source_id: str = "BAT1",
    shape: str = SHAPE,
    details: dict | None = None,
    source: str = "bdtopo",
) -> Candidate:
    """A candidate of the previous release: pending when it has no details."""
    candidate = Candidate.objects.create(
        shape=GEOSGeometry(shape, srid=4326),
        source=source,
        source_version=OLD_VERSION,
        source_id=source_id,
        address_keys=[],
        is_light=False,
        created_by=OLD_IMPORT,
        inspected_at=INSPECTED if details else None,
        inspection_details=details,
        random=7,
    )
    Candidate.objects.filter(id=candidate.id).update(created_at=FIRST_SEEN)
    candidate.refresh_from_db()
    return candidate


def _all_columns() -> list[dict]:
    return list(Candidate.objects.order_by("id").values())


class TestMergeBdtopoCandidates(TransactionTestCase):
    def test_every_refusal_goes_back_to_inspection(self):
        """
        Input: one refused object per refusal reason, first seen in 2023, all present
        in the new release with the same shape.
        Expected: same row ids, no new row, every row pending with the version and
        the import of the new release, created_at still in 2023.
        """
        reasons = [
            "is_light",
            "area_too_small",
            "area_too_large",
            "invalid_geometry",
            "ambiguous_overlap",
            "too_many_geomatches",
            "topology_exception",
            "nothing_to_update",
        ]
        ids = [
            _candidate(
                source_id=reason, details={"decision": "refusal", "reason": reason}
            ).id
            for reason in reasons
        ]

        _merge(*[(reason, SHAPE) for reason in reasons])

        candidates = list(Candidate.objects.order_by("id"))
        self.assertEqual([c.id for c in candidates], ids)
        for candidate in candidates:
            with self.subTest(candidate.source_id):
                self.assertIsNone(candidate.inspected_at)
                self.assertIsNone(candidate.inspection_details)
                self.assertEqual(candidate.source_version, NEW_VERSION)
                self.assertEqual(candidate.created_by, NEW_IMPORT)
                self.assertEqual(candidate.random, 42)
                self.assertEqual(candidate.created_at, FIRST_SEEN)

    def test_pending_row_with_the_same_shape_is_reused(self):
        """
        Input: a pending object, present in the new release with the same shape.
        Expected: a single row, with the new version, still attached to the import
        that created it.
        """
        pending = _candidate()

        _merge(("BAT1", SHAPE))

        candidate = Candidate.objects.get()
        self.assertEqual(candidate.id, pending.id)
        self.assertEqual(candidate.source_version, NEW_VERSION)
        self.assertEqual(candidate.created_by, OLD_IMPORT)
        self.assertEqual(candidate.created_at, FIRST_SEEN)

    def test_pending_row_with_another_shape_is_untouched(self):
        """
        Input: a pending object, present in the new release with another shape.
        Expected: the pending row is unchanged, the new shape is a second pending row.
        """
        _candidate()
        before = _all_columns()

        _merge(("BAT1", FAR_SHAPE))

        after = _all_columns()
        self.assertEqual(after[:1], before)
        self.assertEqual(len(after), 2)
        self.assertTrue(
            after[1]["shape"].equals_exact(GEOSGeometry(FAR_SHAPE, srid=4326))
        )
        self.assertIsNone(after[1]["inspected_at"])
        self.assertEqual(after[1]["created_by"], NEW_IMPORT)

    def test_two_shapes_of_a_refused_object_are_both_inspected(self):
        """
        Input: a refused object present in two department files with two shapes: the
        first one free, the second one blocked by an RNB building.
        Expected: two pending rows; the inspection creates the first shape and
        refuses the second one.
        """
        UserFactory(username="RNB")
        Building.objects.create(
            rnb_id="BLOCKER",
            shape=GEOSGeometry(HALF_SHIFTED_SHAPE, srid=4326),
            status="constructed",
        )
        _candidate(details=AMBIGUOUS)

        _merge(("BAT1", FAR_SHAPE))
        _merge(("BAT1", SHAPE))
        self.assertEqual(Candidate.objects.filter(inspected_at=None).count(), 2)
        Inspector().inspect()

        decisions = Candidate.objects.order_by("id").values_list(
            "inspection_details__decision", flat=True
        )
        self.assertEqual(list(decisions), ["creation", "refusal"])

    def test_object_twice_in_one_file(self):
        """
        Input: a refused object present twice, with two shapes, in the same file.
        Expected: two pending rows, one per shape.
        """
        _candidate(details=AMBIGUOUS)

        _merge(("BAT1", SHAPE), ("BAT1", FAR_SHAPE))

        candidates = Candidate.objects.order_by("id")
        self.assertEqual([c.inspected_at for c in candidates], [None, None])
        self.assertCountEqual(
            [c.shape.wkt for c in candidates],
            [GEOSGeometry(shape).wkt for shape in (SHAPE, FAR_SHAPE)],
        )

    def test_accepted_and_bdnb_rows_are_untouched(self):
        """
        Input: an accepted BD Topo row and a BDNB refusal with the same source_id,
        present in the new release.
        Expected: both rows unchanged, a third one pending.
        """
        _candidate(details={"decision": "creation", "rnb_id": "RNB_ID"})
        _candidate(source="bdnb", details=AMBIGUOUS)
        before = _all_columns()

        _merge(("BAT1", SHAPE))

        after = _all_columns()
        self.assertEqual(after[:2], before)
        self.assertEqual(len(after), 3)
        self.assertIsNone(after[2]["inspected_at"])


class TestInspectionAfterMerge(TransactionTestCase):
    def setUp(self):
        UserFactory(username="RNB")

    def test_blocker_deactivated_without_history(self):
        """
        Input: an object refused because of an RNB building, deactivated since with
        the versioning disabled (sys_period does not move), then a new release.
        Expected: the inspection creates the building.
        """
        blocker = Building.objects.create(
            rnb_id="BLOCKER",
            shape=GEOSGeometry(HALF_SHIFTED_SHAPE, srid=4326),
            status="constructed",
        )
        _merge(("BAT1", SHAPE))
        Inspector().inspect()
        self.assertEqual(
            Candidate.objects.get().inspection_details["reason"], "ambiguous_overlap"
        )

        with transaction.atomic(), building_versioning_dangerously_disabled():
            Building.objects.filter(id=blocker.id).update(is_active=False)
        _merge(("BAT1", SHAPE))
        Inspector().inspect()

        details = Candidate.objects.get().inspection_details
        self.assertEqual(details["decision"], "creation")
        self.assertTrue(Building.objects.filter(rnb_id=details["rnb_id"]).exists())

    def test_minimum_area_lowered(self):
        """
        Input: a building of 4 m² refused with a minimum area of 5 m², then a new
        release once the minimum is 3 m².
        Expected: the inspection creates the building.
        """
        small = _square(side_m=2)
        _merge(("BAT1", small))
        with override_settings(MIN_BUILDING_AREA=5):
            Inspector().inspect()
        self.assertEqual(
            Candidate.objects.get().inspection_details["reason"], "area_too_small"
        )

        _merge(("BAT1", small))
        with override_settings(MIN_BUILDING_AREA=3):
            Inspector().inspect()

        self.assertEqual(
            Candidate.objects.get().inspection_details["decision"], "creation"
        )
        self.assertEqual(Building.objects.count(), 1)

    def test_ext_id_is_dated_from_the_inspection(self):
        """
        Input: two candidates first seen in 2023 and inspected today, one creating a
        building, the other one updating an RNB building.
        Expected: the created_at of both ext_ids is the inspection date.
        """
        # The history of a created building is attached to its import
        BuildingImport.objects.create(id=OLD_IMPORT["id"], import_source="bdtopo")
        updated = Building.objects.create(
            rnb_id="UPDATED",
            shape=GEOSGeometry(FAR_SHAPE, srid=4326),
            status="constructed",
        )
        creation = _candidate(source_id="CREATION")
        update = _candidate(source_id="UPDATE", shape=FAR_SHAPE)

        Inspector().inspect()

        creation.refresh_from_db()
        update.refresh_from_db()
        updated.refresh_from_db()
        created = Building.objects.get(rnb_id=creation.inspection_details["rnb_id"])
        self.assertEqual(update.inspection_details["decision"], "update")
        for building, candidate in ((created, creation), (updated, update)):
            self.assertEqual(
                [ext_id["created_at"] for ext_id in building.ext_ids],
                [candidate.inspected_at.isoformat()],
            )


class TestConcurrentMerges(TransactionTestCase):
    def _run_during(self, *, transaction_body, blocked_body) -> None:
        """Run blocked_body in a second connection while the transaction of
        transaction_body is open, and commit it once the second one waits for a lock."""
        errors = []

        def run_blocked():
            try:
                blocked_body()
            except Exception as e:
                errors.append(e)
            finally:
                connections.close_all()

        thread = threading.Thread(target=run_blocked)
        with transaction.atomic():
            transaction_body()
            thread.start()
            self._wait_for_a_blocked_query()
        thread.join(timeout=30)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])

    def _wait_for_a_blocked_query(self) -> None:
        deadline = time.monotonic() + 20
        with connection.cursor() as cursor:
            while time.monotonic() < deadline:
                cursor.execute("SELECT count(*) FROM pg_locks WHERE NOT granted")
                if cursor.fetchone()[0] > 0:
                    return
                time.sleep(0.05)
        self.fail("no query waited for a lock")

    def test_two_departments_with_the_same_new_object(self):
        """
        Input: two files merged at once, both holding the same new object.
        Expected: the second merge waits for the first one, a single row.
        """
        self._run_during(
            transaction_body=lambda: _merge(("BAT1", SHAPE)),
            blocked_body=lambda: _merge(("BAT1", SHAPE)),
        )

        self.assertEqual(Candidate.objects.count(), 1)

    def test_row_accepted_during_the_merge(self):
        """
        Input: a pending object accepted by an inspection that commits while the
        merge waits for the row.
        Expected: the accepted row is left alone, no other row.
        """
        candidate = _candidate()
        details = {"decision": "creation", "rnb_id": "RNB_ID"}

        self._run_during(
            transaction_body=lambda: Candidate.objects.filter(id=candidate.id).update(
                inspected_at=INSPECTED, inspection_details=details
            ),
            blocked_body=lambda: _merge(("BAT1", SHAPE)),
        )

        candidate = Candidate.objects.get()
        self.assertEqual(candidate.inspection_details, details)
        self.assertEqual(candidate.source_version, OLD_VERSION)

    def test_row_refused_during_the_merge(self):
        """
        Input: a pending object refused by an inspection that commits while the merge
        waits for the row.
        Expected: a single row, pending again, with the new version.
        """
        candidate = _candidate()

        self._run_during(
            transaction_body=lambda: Candidate.objects.filter(id=candidate.id).update(
                inspected_at=INSPECTED, inspection_details=AMBIGUOUS
            ),
            blocked_body=lambda: _merge(("BAT1", SHAPE)),
        )

        candidate = Candidate.objects.get()
        self.assertIsNone(candidate.inspected_at)
        self.assertIsNone(candidate.inspection_details)
        self.assertEqual(candidate.source_version, NEW_VERSION)
