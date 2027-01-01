import os
import uuid
from datetime import date
from unittest import mock

from batid.models import Building, BuildingImport
from batid.services.imports.import_bdtopo import (
    _known_bdtopo_id,
    bdtopo_recente_release_date,
)
from batid.services.tchap import Code, TchapLevel
from batid.tasks import queue_full_bdtopo_import, report_bdtopo_import
from batid.tests.helpers import TCHAP_ENV, create_default_bdg
from django.test import (
    SimpleTestCase,
    TestCase,
    TransactionTestCase,
    override_settings,
)


class ReleaseDate(TransactionTestCase):
    def test(self):

        # Test normal case
        release = bdtopo_recente_release_date(date(2024, 5, 24))
        self.assertEqual(release, "2024-03-15")

        # Test on the day of a new release
        release = bdtopo_recente_release_date(date(2025, 3, 15))
        self.assertEqual(release, "2024-12-15")


class QueueFullImportMessage(SimpleTestCase):
    @mock.patch("batid.tasks.settle_previous_imports")
    @mock.patch("batid.tasks.create_bdtopo_full_import_tasks")
    @mock.patch("batid.tasks.notify_tech")
    def test_bdtopo_message_shows_picked_release(
        self, notify_mock, create_mock, _settle_mock
    ):
        """
        Input: queue_full_bdtopo_import for departement "01" with
        released_before="2026-10-01".
        Expected: one launch message with the departements and the release actually
        picked (2026-09-15) shown as "15/09/2026", not the released_before bound;
        the import chord is queued once.
        """
        queue_full_bdtopo_import.run(
            dpt_start="01", dpt_end="01", released_before="2026-10-01"
        )

        notify_mock.assert_called_once_with(
            level=TchapLevel.LAUNCH,
            title="Import BD Topo lancé",
            details=[("Départements", "01 à 01"), ("Millésime", "15/09/2026")],
        )
        create_mock.return_value.apply_async.assert_called_once_with()


class ReportBDTopoImport(TestCase):
    @mock.patch("batid.tasks.notify_tech_or_log")
    def test_summary(self, notify_mock):
        """
        Input: a launch of 3 departments that skipped 3, 0 and 2 features, with two
        import rows of 10 and 5 candidates, and one row of another launch.
        Expected: one success message "Import BD Topo terminé" with the release,
        3 departments, 15 candidates, 5 skipped buildings and the inspection
        command as Code, no line about departments without candidate.
        """
        launch_uuid = "5f0c2d1e-8a3b-4c6d-9e7f-102938475600"
        BuildingImport.objects.create(
            import_source="bdtopo",
            bulk_launch_uuid=launch_uuid,
            candidate_created_count=10,
        )
        BuildingImport.objects.create(
            import_source="bdtopo",
            bulk_launch_uuid=launch_uuid,
            candidate_created_count=5,
        )
        BuildingImport.objects.create(
            import_source="bdtopo",
            bulk_launch_uuid="7a1b2c3d-4e5f-4061-8293-a4b5c6d7e8f9",
            candidate_created_count=100,
        )

        report_bdtopo_import.run(
            [3, 0, 2], bulk_launch_uuid=launch_uuid, release_date="2026-09-15"
        )

        notify_mock.assert_called_once_with(
            level=TchapLevel.SUCCESS,
            title="Import BD Topo terminé",
            details=[
                ("Millésime", "15/09/2026"),
                ("Départements traités", "3"),
                ("Candidats proposés", "15"),
                ("Bâtiments sautés", "5"),
                ("À faire", "python manage.py inspect_candidates"),
            ],
        )
        self.assertIsInstance(notify_mock.call_args.kwargs["details"][4][1], Code)

    @mock.patch("batid.tasks.notify_tech_or_log")
    def test_departments_without_candidate_are_named(self, notify_mock):
        """
        Input: a launch whose departments 048, 059 and 002 have 10, 0 and 0
        candidates, and another launch whose department 075 has 0.
        Expected: the message names 002 and 059 only.
        """
        launch_uuid = "5f0c2d1e-8a3b-4c6d-9e7f-102938475600"
        other_launch_uuid = "7a1b2c3d-4e5f-4061-8293-a4b5c6d7e8f9"
        for bulk_launch_uuid, dpt, count in [
            (launch_uuid, "048", 10),
            (launch_uuid, "059", 0),
            (launch_uuid, "002", 0),
            (other_launch_uuid, "075", 0),
        ]:
            BuildingImport.objects.create(
                import_source="bdtopo",
                bulk_launch_uuid=bulk_launch_uuid,
                departement=dpt,
                candidate_created_count=count,
            )

        report_bdtopo_import.run(
            [0, 0, 0], bulk_launch_uuid=launch_uuid, release_date="2026-09-15"
        )

        self.assertIn(
            ("Départements à 0 candidat", "002, 059"),
            notify_mock.call_args.kwargs["details"],
        )

    @override_settings(TCHAP_NOTIFICATIONS=True)
    @mock.patch.dict(os.environ, TCHAP_ENV)
    @mock.patch("batid.services.tchap.requests.put")
    def test_tchap_error_does_not_fail_the_task(self, put_mock):
        """
        Input: report_bdtopo_import of one department while Tchap answers HTTP 500.
        Expected: the task does not raise and one ERROR record is logged.
        """
        put_mock.return_value.status_code = 500

        with self.assertLogs("batid.services.tchap", level="ERROR") as logs:
            report_bdtopo_import.run(
                [0], bulk_launch_uuid=str(uuid.uuid4()), release_date="2026-09-15"
            )

        self.assertEqual(len(logs.records), 1)


class KnownId(TransactionTestCase):
    def setUp(self):

        bdg = create_default_bdg("RNB_ID")
        bdg.ext_ids = Building.add_ext_id(
            [], "bdtopo", "2024-03-15", "ID", "2024-05-24"
        )
        bdg.save()

        bdg = create_default_bdg("RNB_ID2")
        bdg.ext_ids = Building.add_ext_id(
            [], "other_source", "2024-03-15", "ID3", "2024-05-24"
        )
        bdg.save()

        bdg = create_default_bdg("RNB_ID3")
        bdg.ext_ids = Building.add_ext_id(
            [], "bdtopo", "2024-03-15", "ID5", "2024-05-24"
        )
        bdg.save()

    def test(self):

        # Simple exist case
        self.assertTrue(_known_bdtopo_id("ID"))

        # Simple not exist case
        self.assertFalse(_known_bdtopo_id("ID2"))

        # There is a bdg with the same ID but it is not a bdtopo ID
        self.assertFalse(_known_bdtopo_id("ID3"))

        # There is a bdg with a bdtopo ID but it is not the same ID
        self.assertFalse(_known_bdtopo_id("ID4"))
