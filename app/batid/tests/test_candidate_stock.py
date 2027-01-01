from datetime import datetime, timezone
from unittest import mock

from batid.models import BuildingImport, Candidate
from batid.services.candidate_stock import settle_previous_imports
from batid.tasks import queue_full_bdtopo_import
from django.test import TestCase

INSPECTED = datetime(2026, 10, 28, tzinfo=timezone.utc)
CREATION = {"decision": "creation", "rnb_id": "RNB_ID"}
UPDATE = {"decision": "update", "rnb_id": "RNB_ID"}
REFUSAL = {"decision": "refusal", "reason": "area_too_small"}


def _import(*, source: str = "bdtopo", **counters) -> BuildingImport:
    return BuildingImport.objects.create(
        import_source=source,
        **{
            "candidate_created_count": 10,
            "building_created_count": 0,
            "building_updated_count": 0,
            "building_refused_count": 0,
            **counters,
        },
    )


def _candidates(*, building_import: BuildingImport, details: list[dict | None]) -> None:
    """One candidate per item, pending when the item is None."""
    for i, candidate_details in enumerate(details):
        Candidate.objects.create(
            source="bdtopo",
            source_id=f"BAT{i}",
            created_by={"source": "import", "id": building_import.id},
            inspected_at=INSPECTED if candidate_details else None,
            inspection_details=candidate_details,
        )


def _counters(building_import: BuildingImport) -> tuple:
    building_import.refresh_from_db()
    return (
        building_import.building_created_count,
        building_import.building_updated_count,
        building_import.building_refused_count,
    )


def _state() -> tuple:
    return (
        list(BuildingImport.objects.order_by("id").values()),
        list(Candidate.objects.order_by("id").values()),
    )


class TestSettlePreviousImports(TestCase):
    def test_inspected_imports_are_settled(self):
        """
        Input: two inspected imports, one with counters at 0 (2 creations, 1 update, 2
        refusals), one with NULL counters (1 update).
        Expected: exact counters, accepted candidates deleted, the 2 refusals kept,
        candidate_created_count unchanged.
        """
        first = _import()
        second = _import(
            building_created_count=None,
            building_updated_count=None,
            building_refused_count=None,
        )
        _candidates(
            building_import=first,
            details=[CREATION, CREATION, UPDATE, REFUSAL, REFUSAL],
        )
        _candidates(building_import=second, details=[UPDATE])

        settle_previous_imports()

        self.assertEqual(_counters(first), (2, 1, 2))
        self.assertEqual(_counters(second), (0, 1, 0))
        self.assertEqual(first.candidate_created_count, 10)
        self.assertEqual(
            [c.inspection_details for c in Candidate.objects.all()], [REFUSAL, REFUSAL]
        )

    def test_import_with_a_pending_candidate_waits(self):
        """
        Input: an import with a creation and a pending candidate, settled once, then
        again after the pending candidate is refused.
        Expected: nothing changes the first time; the second time the counters are
        filled and the creation is deleted.
        """
        building_import = _import()
        _candidates(building_import=building_import, details=[CREATION, None])
        before = _state()

        settle_previous_imports()
        self.assertEqual(_state(), before)

        Candidate.objects.filter(inspected_at=None).update(
            inspected_at=INSPECTED, inspection_details=REFUSAL
        )
        settle_previous_imports()

        self.assertEqual(_counters(building_import), (1, 0, 1))
        self.assertEqual(Candidate.objects.get().inspection_details, REFUSAL)

    def test_second_call_changes_nothing(self):
        """
        Input: an import with a creation and a refusal, settled twice.
        Expected: same counters and same rows after the second call.
        """
        _candidates(building_import=_import(), details=[CREATION, REFUSAL])
        settle_previous_imports()
        before = _state()

        settle_previous_imports()

        self.assertEqual(_state(), before)

    def test_import_without_candidates_is_untouched(self):
        """
        Input: a BAL import with its own counters and no candidate.
        Expected: unchanged.
        """
        _import(
            source="bal",
            candidate_created_count=0,
            building_updated_count=12,
            building_refused_count=3,
        )
        before = _state()

        settle_previous_imports()

        self.assertEqual(_state(), before)

    @mock.patch("batid.tasks.create_bdtopo_full_import_tasks")
    @mock.patch("batid.tasks.notify_tech")
    def test_bdtopo_launch_settles_the_previous_import(self, _notify_mock, create_mock):
        """
        Input: a BD Topo launch after an inspected import (2 creations, 1 refusal).
        Expected: when the new import is queued, the counters are filled and only the
        refusal is left.
        """
        building_import = _import()
        _candidates(
            building_import=building_import, details=[CREATION, CREATION, REFUSAL]
        )
        state_when_queued = []

        def record_state(*_):
            left = [c.inspection_details for c in Candidate.objects.all()]
            state_when_queued.extend([_counters(building_import), left])
            return mock.DEFAULT

        create_mock.side_effect = record_state

        queue_full_bdtopo_import.run(dpt_start="01", dpt_end="01")

        self.assertEqual(state_when_queued, [(2, 0, 1), [REFUSAL]])
