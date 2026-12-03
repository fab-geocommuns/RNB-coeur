import csv
import datetime
import io
import json
import threading
import time
import uuid
from unittest.mock import patch

from batid.models import Address, Building, City, Organization, UserProfile
from batid.tests.helpers import internal_ids
from django.contrib.auth.models import User
from django.contrib.gis.geos import GEOSGeometry
from django.db import connection, transaction
from django.test import TransactionTestCase, override_settings
from django.utils.http import urlencode


def get_content_from_streaming_response(response):
    # streaming response content is a generator stored in streaming_content
    content = list(response.streaming_content)
    # each element of the list is a byte string, that we need to decode
    return "".join([b.decode("utf-8") for b in content])


def export_threads():
    # The diff export thread is named when it is started, in get_diff.py
    return [t for t in threading.enumerate() if t.name == "diff-export"]


def wait_for_no_export_thread(timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not export_threads():
            return True
        time.sleep(0.05)
    return False


def wait_until(*, condition, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


def count_other_connections():
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE datname = current_database() AND pid <> pg_backend_pid()"
        )
        return cursor.fetchone()[0]


def active_copies():
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pid FROM pg_stat_activity "
            "WHERE datname = current_database() AND pid <> pg_backend_pid() "
            "AND state = 'active' AND ltrim(query, chr(10) || chr(32)) ILIKE 'COPY (%'"
        )
        return cursor.fetchall()


class DiffTest(TransactionTestCase):
    def setUp(self):
        # We need a user for all building operations
        # We also need an organization for transparency
        user = User.objects.create_user(
            first_name="Marcella", last_name="Paviollon", username="marcella"
        )
        profile = UserProfile.objects.create(user=user)
        org = Organization.objects.create(name="Mairie Marseille")
        profile.organization = org
        profile.save(update_fields=["organization"])

        # We need some addresses
        Address.objects.create(cle_interop="ADDRESS_ID_1")
        Address.objects.create(cle_interop="ADDRESS_ID_2")
        Address.objects.create(cle_interop="ADDRESS_ID_3")

    def test_diff_create_update_deactivate(self):
        """
        Input: three buildings, some created/deactivated by 'marcella' (who belongs to
        the 'Mairie Marseille' organization), some created without any author.
        Expected: the diff CSV exposes the full column list; rows authored by marcella
        carry her organization name and id, rows without an author (username='RNB')
        leave both organization columns empty.
        """

        # Get the user
        user = User.objects.get(username="marcella")

        coords = {
            "coordinates": [
                [
                    [
                        [1.0654705955877262, 46.63423852982024],
                        [1.065454930919401, 46.634105152847496],
                        [1.0656648374661017, 46.63409009413692],
                        [1.0656773692001593, 46.63422131990677],
                        [1.0654705955877262, 46.63423852982024],
                    ]
                ]
            ],
            "type": "MultiPolygon",
        }
        geom = GEOSGeometry(json.dumps(coords), srid=4326)

        # #############
        # First building
        b1 = Building.objects.create(
            rnb_id="1",
            ext_ids=[
                {
                    "source": "test",
                    "source_version": "11_2024",
                    "id": "1",
                    "created_at": "2024-08-05T00:00:00Z",
                }
            ],
            addresses_internal_id=internal_ids(["ADDRESS_ID_1"]),
            event_type="creation",
        )
        # reload the buildings to get the sys_period
        treshold = Building.objects.get(rnb_id="1").sys_period.lower

        # We update its status
        b1.update(
            status="demolished",
            user=user,
            event_origin={"source": "test"},
            addresses_cle_interop=["ADDRESS_ID_2", "ADDRESS_ID_3"],
        )

        # #############
        # Second building
        b2 = Building.objects.create(
            rnb_id="2",
            shape=geom,
            point=geom.point_on_surface,
            status="constructed",
            event_type="creation",
        )
        # We do nothing else on the second building

        # #############
        # Third building
        b3 = Building.objects.create(
            rnb_id="3",
            shape=geom,
            point=geom.point_on_surface,
            status="constructed",
            event_type="creation",
        )
        b3.deactivate(user=user, event_origin={"source": "test"})

        # we want all the diff since the creation of b1 (excluded)
        params = urlencode({"since": treshold.isoformat()})
        url = f"/api/alpha/buildings/diff/?{params}"

        r = self.client.get(url)

        self.assertEqual(r.status_code, 200)
        # parse the CSV response
        diff_text = get_content_from_streaming_response(r)
        reader = csv.DictReader(io.StringIO(diff_text))

        # check the CSV header
        self.assertListEqual(
            list(reader.fieldnames),
            [
                "action",
                "rnb_id",
                "status",
                "is_active",
                "sys_period",
                "point",
                "shape",
                "addresses_id",
                "ext_ids",
                "parent_buildings",
                "event_id",
                "event_type",
                "username",
                "user_organization_name",
                "user_organization_id",
                "validated_by",
                "addresses_cle_interop",
                "addresses_ban_id",
            ],
        )

        # check the CSV content
        rows = list(reader)

        self.assertEqual(len(rows), 4)

        self.assertEqual(rows[0]["action"], "update")
        self.assertEqual(rows[0]["rnb_id"], b1.rnb_id)
        self.assertEqual(rows[0]["status"], "demolished")
        self.assertEqual(rows[0]["is_active"], "1")
        self.assertListEqual(
            json.loads(rows[0]["ext_ids"]),
            [
                {
                    "source": "test",
                    "source_version": "11_2024",
                    "id": "1",
                    "created_at": "2024-08-05T00:00:00Z",
                }
            ],
        )
        self.assertListEqual(
            json.loads(rows[0]["addresses_id"]), ["ADDRESS_ID_2", "ADDRESS_ID_3"]
        )
        self.assertEqual(rows[0]["username"], "marcella")
        org = Organization.objects.get(name="Mairie Marseille")
        self.assertEqual(rows[0]["user_organization_name"], "Mairie Marseille")
        self.assertEqual(rows[0]["user_organization_id"], str(org.id))

        self.assertEqual(rows[1]["action"], "create")
        self.assertEqual(rows[1]["rnb_id"], b2.rnb_id)
        self.assertEqual(rows[1]["status"], "constructed")
        self.assertRegex(rows[1]["point"], r"SRID=4326;POINT\(\d+\.\d+ \d+\.\d+\)")
        self.assertRegex(rows[1]["shape"], r"SRID=4326;MULTIPOLYGON\(.+\)")
        self.assertEqual(rows[1]["username"], "RNB")
        # automatic modification: no author, hence no organization
        self.assertEqual(rows[1]["user_organization_name"], "")
        self.assertEqual(rows[1]["user_organization_id"], "")
        self.assertEqual(json.loads(rows[1]["validated_by"]), [])

        self.assertEqual(rows[2]["action"], "create")
        self.assertEqual(rows[2]["rnb_id"], b3.rnb_id)
        self.assertEqual(rows[2]["status"], "constructed")
        self.assertEqual(rows[2]["username"], "RNB")

        self.assertEqual(rows[3]["action"], "deactivate")
        self.assertEqual(rows[3]["rnb_id"], b3.rnb_id)
        self.assertEqual(rows[3]["status"], "constructed")
        self.assertEqual(rows[3]["username"], "marcella")
        self.assertEqual(rows[3]["user_organization_name"], "Mairie Marseille")
        self.assertEqual(rows[3]["user_organization_id"], str(org.id))

        # check the CSV file name
        b3 = Building.objects.get(rnb_id="3")
        most_recent_modification = b3.sys_period.lower
        expected_name = (
            f"diff_{treshold.isoformat()}_{most_recent_modification.isoformat()}.csv"
        )
        self.assertEqual(
            r["Content-Disposition"], f'attachment; filename="{expected_name}"'
        )

    def test_diff_user_without_organization(self):
        """
        Input: two buildings created by users with no organization — one whose
        UserProfile has a null organization, one with no UserProfile at all.
        Expected: both rows report the username but leave the two organization
        columns empty.
        """
        no_profile_user = User.objects.create_user(
            username="jeanne", email="jeanne@example.com"
        )
        no_org_user = User.objects.create_user(
            username="ahmed", email="ahmed@example.com"
        )
        UserProfile.objects.create(user=no_org_user)

        Building.objects.create(rnb_id="t", event_type="creation")
        threshold = Building.objects.get(rnb_id="t").sys_period.lower

        Building.objects.create(
            rnb_id="1",
            status="constructed",
            event_type="creation",
            event_user=no_profile_user,
        )
        Building.objects.create(
            rnb_id="2",
            status="constructed",
            event_type="creation",
            event_user=no_org_user,
        )

        params = urlencode({"since": threshold.isoformat()})
        r = self.client.get(f"/api/alpha/buildings/diff/?{params}")

        self.assertEqual(r.status_code, 200)

        diff_text = get_content_from_streaming_response(r)
        rows = list(csv.DictReader(io.StringIO(diff_text)))

        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["username"], "jeanne")
        self.assertEqual(rows[1]["username"], "ahmed")
        for row in rows:
            self.assertEqual(row["user_organization_name"], "")
            self.assertEqual(row["user_organization_id"], "")

    def test_diff_merge(self):

        # Get the user
        user = User.objects.get(username="marcella")
        # Shape for buildings
        coords = {
            "coordinates": [
                [
                    [
                        [1.0654705955877262, 46.63423852982024],
                        [1.065454930919401, 46.634105152847496],
                        [1.0656648374661017, 46.63409009413692],
                        [1.0656773692001593, 46.63422131990677],
                        [1.0654705955877262, 46.63423852982024],
                    ]
                ]
            ],
            "type": "MultiPolygon",
        }
        geom = GEOSGeometry(json.dumps(coords), srid=4326)

        # create buildings
        b1 = Building.objects.create(
            rnb_id="1",
            status="constructed",
            event_type="creation",
            addresses_internal_id=[
                Address.objects.get(cle_interop="ADDRESS_ID_1").internal_id
            ],
            shape=geom,
            point=geom.point_on_surface,
        )
        b2 = Building.objects.create(
            rnb_id="2",
            status="constructed",
            event_type="creation",
            addresses_internal_id=[
                Address.objects.get(cle_interop="ADDRESS_ID_2").internal_id
            ],
            shape=geom,
            point=geom.point_on_surface,
        )
        Building.objects.create(rnb_id="t", event_type="creation")
        # reload the buildings to get the sys_period
        treshold = Building.objects.get(rnb_id="t").sys_period.lower

        b3 = Building.merge(
            [b1, b2],
            user=user,
            event_origin={"source": "dummy"},
            addresses_cle_interop=["ADDRESS_ID_1", "ADDRESS_ID_2"],
            status="constructed",
        )

        # we want all the diff since the creation of b1 (excluded)
        params = urlencode({"since": treshold.isoformat()})
        url = f"/api/alpha/buildings/diff/?{params}"

        r = self.client.get(url)

        self.assertEqual(r.status_code, 200)
        # parse the CSV response
        diff_text = get_content_from_streaming_response(r)

        reader = csv.DictReader(io.StringIO(diff_text))
        rows = list(reader)

        self.assertEqual(len(rows), 3)

        # #####
        # first parent
        self.assertEqual(rows[0]["action"], "deactivate")
        self.assertEqual(rows[0]["rnb_id"], b1.rnb_id)
        self.assertEqual(rows[0]["status"], "constructed")
        self.assertEqual(rows[0]["is_active"], "0")
        self.assertListEqual(json.loads(rows[0]["addresses_id"]), ["ADDRESS_ID_1"])
        self.assertListEqual(json.loads(rows[0]["ext_ids"]), [])
        self.assertEqual(rows[0]["parent_buildings"], "")
        self.assertEqual(rows[0]["event_type"], "merge")
        self.assertEqual(rows[0]["username"], "marcella")

        # #####
        # second parent
        self.assertEqual(rows[1]["action"], "deactivate")
        self.assertEqual(rows[1]["rnb_id"], b2.rnb_id)
        self.assertEqual(rows[1]["status"], "constructed")
        self.assertEqual(rows[1]["is_active"], "0")
        self.assertListEqual(json.loads(rows[1]["addresses_id"]), ["ADDRESS_ID_2"])
        self.assertListEqual(json.loads(rows[1]["ext_ids"]), [])
        self.assertEqual(rows[1]["parent_buildings"], "")
        self.assertEqual(rows[1]["event_type"], "merge")
        self.assertEqual(rows[1]["username"], "marcella")
        # event_id: we check the three rows share the same event_id
        self.assertEqual(rows[1]["event_id"], rows[0]["event_id"])

        # #####
        # This row is the result of the merge
        self.assertEqual(rows[2]["action"], "create")
        self.assertEqual(rows[2]["rnb_id"], b3.rnb_id)
        self.assertEqual(rows[2]["status"], "constructed")
        self.assertEqual(rows[2]["is_active"], "1")
        self.assertListEqual(
            json.loads(rows[2]["addresses_id"]), ["ADDRESS_ID_1", "ADDRESS_ID_2"]
        )
        self.assertListEqual(json.loads(rows[2]["ext_ids"]), [])
        self.assertListEqual(
            json.loads(rows[2]["parent_buildings"]), [b1.rnb_id, b2.rnb_id]
        )
        self.assertEqual(rows[2]["event_type"], "merge")
        self.assertEqual(rows[2]["username"], "marcella")
        # event_id: we check the three rows share the same event_id
        self.assertEqual(rows[2]["event_id"], rows[0]["event_id"])

    @override_settings(MAX_BUILDING_AREA=float("inf"), BUILDING_OVERLAP_THRESHOLD=1.1)
    def test_diff_split(self):
        user = User(email="test@exemple.fr")
        user.save()
        UserProfile.objects.create(user=user)
        b1 = Building.objects.create(
            rnb_id="1",
            status="constructed",
            event_type="creation",
            shape=GEOSGeometry("POLYGON((0 0, 0 0.5, 0.5 0.5, 0.5 0, 0 0))"),
        )
        Building.objects.create(rnb_id="t", event_type="creation")
        # reload the buildings to get the sys_period
        treshold = Building.objects.get(rnb_id="t").sys_period.lower

        created_buildings = b1.split(
            [
                {
                    "status": "constructed",
                    "addresses_cle_interop": [],
                    "shape": "POLYGON((0 0, 0 0.5, 0.5 0.5, 0.5 0, 0 0))",
                },
                {
                    "status": "constructed",
                    "addresses_cle_interop": [],
                    "shape": "POLYGON((0 0, 0 0.5, 0.5 0.5, 0.5 0, 0 0))",
                },
            ],
            user,
            {"source": "contribution"},
        )

        b2 = created_buildings[0]
        b3 = created_buildings[1]

        # we want all the diff since the creation of b1 (excluded)
        params = urlencode({"since": treshold.isoformat()})
        url = f"/api/alpha/buildings/diff/?{params}"

        r = self.client.get(url)

        diff_text = get_content_from_streaming_response(r)
        self.assertEqual(r.status_code, 200)

        reader = csv.reader(io.StringIO(diff_text))

        _headers = next(reader)

        # check the CSV content
        rows = list(reader)
        self.assertEqual(len(rows), 3)

        self.assertEqual(rows[0][0], "deactivate")
        self.assertEqual(rows[0][1], b1.rnb_id)
        self.assertEqual(rows[0][2], "constructed")

        offset = 0
        for rnb_id in sorted([b2.rnb_id, b3.rnb_id]):
            self.assertEqual(rows[1 + offset][0], "create")
            self.assertEqual(rows[1 + offset][1], rnb_id)
            self.assertEqual(rows[1 + offset][2], "constructed")
            offset = offset + 1

        # additional check: set a since date in the past to make sure the loop on the datetimes is working correctly
        # because rows of diff are fetched one day at a time
        treshold = treshold - datetime.timedelta(days=10)
        params = urlencode({"since": treshold.isoformat()})
        url = f"/api/alpha/buildings/diff/?{params}"
        r = self.client.get(url)
        diff_text = get_content_from_streaming_response(r)
        reader = csv.reader(io.StringIO(diff_text), strict=True, delimiter=",")
        _headers = next(reader)
        rows = list(reader)
        self.assertEqual(len(rows), 5)

    def test_diff_no_since(self):
        # we want all the diff since the the creation of b1 (excluded)
        url = f"/api/alpha/buildings/diff/"

        r = self.client.get(url)

        self.assertEqual(r.status_code, 400)

    def test_since_is_too_old(self):
        since = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
            days=210  # 7 months
        )
        params = urlencode({"since": since.isoformat()})
        url = f"/api/alpha/buildings/diff/?{params}"

        r = self.client.get(url)

        self.assertEqual(r.status_code, 400)

    def test_since_without_timezone(self):
        b = Building.objects.create(rnb_id="t", event_type="creation")
        threshold = Building.objects.get(rnb_id="t").sys_period.lower

        user = User.objects.get(username="marcella")
        b.update(
            status="constructed",
            user=user,
            event_origin={"source": "test"},
            addresses_cle_interop=[],
        )

        params = urlencode({"since": threshold.strftime("%Y-%m-%dT%H:%M:%S")})
        url = f"/api/alpha/buildings/diff/?{params}"
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200)
        # Consume the streaming response to ensure the export thread
        # finishes and closes its DB connection before teardown runs flush.
        get_content_from_streaming_response(r)

    def test_since_only_date(self):
        b = Building.objects.create(rnb_id="t", event_type="creation")
        threshold = Building.objects.get(rnb_id="t").sys_period.lower

        user = User.objects.get(username="marcella")
        b.update(
            status="constructed",
            user=user,
            event_origin={"source": "test"},
            addresses_cle_interop=[],
        )

        params = urlencode({"since": threshold.strftime("%Y-%m-%d")})
        url = f"/api/alpha/buildings/diff/?{params}"
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200)
        # Consume the streaming response to ensure the export thread
        # finishes and closes its DB connection before teardown runs flush.
        get_content_from_streaming_response(r)

    def test_since_is_invalid(self):
        url = f"/api/alpha/buildings/diff/?since=invalid"

        r = self.client.get(url)

        self.assertEqual(r.status_code, 400)

    def test_since_is_a_nonexistent_date(self):
        """
        Input: a well formatted `since` that is not a real date (February 30th).
        Expected: a 400, not a 500.
        """
        r = self.client.get("/api/alpha/buildings/diff/?since=2026-02-30T00:00:00Z")

        self.assertEqual(r.status_code, 400)

    def test_since_in_the_future(self):
        """
        Input: a `since` later than the last modification of the RNB.
        Expected: a 200 with an empty file, without the CSV header.
        """
        Building.objects.create(rnb_id="t", event_type="creation")

        r = self.client.get("/api/alpha/buildings/diff/?since=2099-01-01T00:00:00Z")

        self.assertEqual(r.status_code, 200)
        self.assertEqual(get_content_from_streaming_response(r), "")

    def test_diff_revert_creation(self):
        """
        Input: a building is created, then its creation is reverted.
        Expected: the diff CSV shows one row with action='deactivate' and event_type='revert_creation'.
        """
        user = User.objects.get(username="marcella")
        creation_event_id = uuid.uuid4()

        b1 = Building.objects.create(
            rnb_id="1",
            status="constructed",
            event_type="creation",
            event_id=creation_event_id,
            event_user=user,
        )
        threshold = Building.objects.get(rnb_id="1").sys_period.lower

        Building.revert_creation(
            user=user,
            event_origin={"source": "test"},
            event_id_to_revert=creation_event_id,
        )

        params = urlencode({"since": threshold.isoformat()})
        url = f"/api/alpha/buildings/diff/?{params}"
        r = self.client.get(url)

        self.assertEqual(r.status_code, 200)

        diff_text = get_content_from_streaming_response(r)
        reader = csv.DictReader(io.StringIO(diff_text))
        rows = list(reader)

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["action"], "deactivate")
        self.assertEqual(rows[0]["rnb_id"], b1.rnb_id)
        self.assertEqual(rows[0]["is_active"], "0")
        self.assertEqual(rows[0]["event_type"], "revert_creation")
        self.assertEqual(rows[0]["username"], "marcella")

    def test_diff_revert_update(self):
        """
        Input: a building is created, updated, then its update is reverted.
        Expected: one row with action='update' and event_type='revert_update'.
        """
        user = User.objects.get(username="marcella")

        b1 = Building.objects.create(
            rnb_id="1",
            status="constructed",
            event_type="creation",
            event_id=uuid.uuid4(),
            event_user=user,
        )
        b1.update(
            user=user,
            event_origin={"source": "test"},
            status="demolished",
            addresses_cle_interop=[],
        )
        b1.refresh_from_db()
        update_event_id = b1.event_id
        threshold = b1.sys_period.lower

        Building.revert_update(
            user=user,
            event_origin={"source": "test"},
            event_id_to_revert=update_event_id,
        )

        params = urlencode({"since": threshold.isoformat()})
        url = f"/api/alpha/buildings/diff/?{params}"
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200)

        diff_text = get_content_from_streaming_response(r)
        reader = csv.DictReader(io.StringIO(diff_text))
        rows = list(reader)

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["action"], "update")
        self.assertEqual(rows[0]["rnb_id"], b1.rnb_id)
        self.assertEqual(rows[0]["is_active"], "1")
        self.assertEqual(rows[0]["event_type"], "revert_update")
        self.assertEqual(rows[0]["username"], "marcella")

    def test_diff_revert_merge(self):
        """
        Input: two buildings are created, merged, then the merge is reverted.
        Expected: three rows with event_type='revert_merge' — parents reactivated
        (action='reactivate', is_active=1) and merged child deactivated (action='deactivate', is_active=0).
        """
        user = User.objects.get(username="marcella")
        coords = {
            "coordinates": [
                [
                    [
                        [1.0654705955877262, 46.63423852982024],
                        [1.065454930919401, 46.634105152847496],
                        [1.0656648374661017, 46.63409009413692],
                        [1.0656773692001593, 46.63422131990677],
                        [1.0654705955877262, 46.63423852982024],
                    ]
                ]
            ],
            "type": "MultiPolygon",
        }
        geom = GEOSGeometry(json.dumps(coords), srid=4326)

        b1 = Building.objects.create(
            rnb_id="1",
            status="constructed",
            event_type="creation",
            event_id=uuid.uuid4(),
            event_user=user,
            shape=geom,
            point=geom.point_on_surface,
        )
        b2 = Building.objects.create(
            rnb_id="2",
            status="constructed",
            event_type="creation",
            event_id=uuid.uuid4(),
            event_user=user,
            shape=geom,
            point=geom.point_on_surface,
        )

        b3 = Building.merge(
            [b1, b2],
            user=user,
            event_origin={"source": "test"},
            status="constructed",
            addresses_cle_interop=[],
        )
        b3.refresh_from_db()
        merge_event_id = b3.event_id
        threshold = b3.sys_period.lower

        Building.revert_merge(
            user=user,
            event_origin={"source": "test"},
            event_id_to_revert=merge_event_id,
        )

        params = urlencode({"since": threshold.isoformat()})
        url = f"/api/alpha/buildings/diff/?{params}"
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200)

        diff_text = get_content_from_streaming_response(r)
        reader = csv.DictReader(io.StringIO(diff_text))
        rows = list(reader)

        self.assertEqual(len(rows), 3)
        for row in rows:
            self.assertEqual(row["event_type"], "revert_merge")
        self.assertEqual(len({row["event_id"] for row in rows}), 1)

        deactivated = [r for r in rows if r["is_active"] == "0"]
        reactivated = [r for r in rows if r["is_active"] == "1"]

        self.assertEqual(len(deactivated), 1)
        self.assertEqual(deactivated[0]["action"], "deactivate")
        self.assertEqual(deactivated[0]["rnb_id"], b3.rnb_id)

        self.assertEqual(len(reactivated), 2)
        for row in reactivated:
            self.assertEqual(row["action"], "reactivate")
        self.assertCountEqual(
            [r["rnb_id"] for r in reactivated], [b1.rnb_id, b2.rnb_id]
        )

    @override_settings(MAX_BUILDING_AREA=float("inf"), BUILDING_OVERLAP_THRESHOLD=1.1)
    def test_diff_revert_split(self):
        """
        Input: a building is created, split into two children, then the split is reverted.
        Expected: three rows with event_type='revert_split' — parent reactivated
        (action='reactivate', is_active=1) and split children deactivated (action='deactivate', is_active=0).
        """
        user = User.objects.get(username="marcella")

        b1 = Building.objects.create(
            rnb_id="1",
            status="constructed",
            event_type="creation",
            event_id=uuid.uuid4(),
            event_user=user,
            shape=GEOSGeometry("POLYGON((0 0, 0 1, 1 1, 1 0, 0 0))"),
        )

        children = b1.split(
            [
                {
                    "status": "constructed",
                    "addresses_cle_interop": [],
                    "shape": "POLYGON((0 0, 0 1, 1 1, 1 0, 0 0))",
                },
                {
                    "status": "constructed",
                    "addresses_cle_interop": [],
                    "shape": "POLYGON((0 0, 0 1, 1 1, 1 0, 0 0))",
                },
            ],
            user,
            {"source": "test"},
        )

        b1.refresh_from_db()
        split_event_id = b1.event_id
        threshold = b1.sys_period.lower

        Building.revert_split(
            user=user,
            event_origin={"source": "test"},
            event_id_to_revert=split_event_id,
        )

        params = urlencode({"since": threshold.isoformat()})
        url = f"/api/alpha/buildings/diff/?{params}"
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200)

        diff_text = get_content_from_streaming_response(r)
        reader = csv.DictReader(io.StringIO(diff_text))
        rows = list(reader)

        self.assertEqual(len(rows), 3)
        for row in rows:
            self.assertEqual(row["event_type"], "revert_split")
        self.assertEqual(len({row["event_id"] for row in rows}), 1)

        deactivated = [r for r in rows if r["is_active"] == "0"]
        reactivated = [r for r in rows if r["is_active"] == "1"]

        self.assertEqual(len(deactivated), 2)
        for row in deactivated:
            self.assertEqual(row["action"], "deactivate")
        self.assertCountEqual(
            [r["rnb_id"] for r in deactivated], [c.rnb_id for c in children]
        )

        self.assertEqual(len(reactivated), 1)
        self.assertEqual(reactivated[0]["action"], "reactivate")
        self.assertEqual(reactivated[0]["rnb_id"], b1.rnb_id)

    def test_diff_reactivation(self):
        user = User.objects.get(username="marcella")

        b1 = Building.objects.create(
            rnb_id="1",
            ext_ids=[
                {
                    "source": "test",
                    "source_version": "11_2024",
                    "id": "1",
                    "created_at": "2024-08-05T00:00:00Z",
                }
            ],
            addresses_internal_id=[
                Address.objects.get(cle_interop="ADDRESS_ID_1").internal_id
            ],
            status="constructed",
            event_type="creation",
        )

        threshold = Building.objects.get(rnb_id="1").sys_period.lower

        b1.deactivate(user=user, event_origin={"source": "contribution"})
        b1.reactivate(user=user, event_origin={"source": "contribution"})

        params = urlencode({"since": threshold.isoformat()})
        url = f"/api/alpha/buildings/diff/?{params}"

        r = self.client.get(url)

        self.assertEqual(r.status_code, 200)

        diff_text = get_content_from_streaming_response(r)
        reader = csv.DictReader(io.StringIO(diff_text))
        rows = list(reader)

        self.assertEqual(len(rows), 2)

        self.assertEqual(rows[0]["action"], "deactivate")
        self.assertEqual(rows[0]["rnb_id"], b1.rnb_id)
        self.assertEqual(rows[0]["status"], "constructed")
        self.assertEqual(rows[0]["is_active"], "0")
        self.assertEqual(rows[0]["event_type"], "deactivation")
        self.assertListEqual(json.loads(rows[0]["addresses_id"]), ["ADDRESS_ID_1"])
        self.assertEqual(rows[0]["username"], "marcella")

        self.assertEqual(rows[1]["action"], "reactivate")
        self.assertEqual(rows[1]["rnb_id"], b1.rnb_id)
        self.assertEqual(rows[1]["status"], "constructed")
        self.assertEqual(rows[1]["is_active"], "1")
        self.assertEqual(rows[1]["event_type"], "reactivation")
        self.assertListEqual(json.loads(rows[1]["addresses_id"]), ["ADDRESS_ID_1"])
        self.assertEqual(rows[1]["username"], "marcella")

    def test_diff_addresses_read_from_internal_id(self):
        """
        Input: buildings whose addresses_internal_id is non-alphabetical, an empty
        array, NULL.
        Expected: the addresses_id CSV column is built from addresses_internal_id,
        translated back to "clés d'interopérabilité" in the array order, with the
        exact former to_json() formatting: no space after commas, [] for an empty
        array and an empty field for NULL.
        """
        internal_id_by_cle = dict(
            Address.objects.values_list("cle_interop", "internal_id")
        )

        Building.objects.create(rnb_id="t", event_type="creation")
        threshold = Building.objects.get(rnb_id="t").sys_period.lower

        Building.objects.create(
            rnb_id="1",
            event_type="creation",
            addresses_internal_id=[
                internal_id_by_cle["ADDRESS_ID_3"],
                internal_id_by_cle["ADDRESS_ID_1"],
            ],
        )
        Building.objects.create(
            rnb_id="2",
            event_type="creation",
            addresses_internal_id=[],
        )
        Building.objects.create(
            rnb_id="3",
            event_type="creation",
            addresses_internal_id=None,
        )

        params = urlencode({"since": threshold.isoformat()})
        r = self.client.get(f"/api/alpha/buildings/diff/?{params}")
        self.assertEqual(r.status_code, 200)

        diff_text = get_content_from_streaming_response(r)
        rows = {row["rnb_id"]: row for row in csv.DictReader(io.StringIO(diff_text))}

        self.assertEqual(rows["1"]["addresses_id"], '["ADDRESS_ID_3","ADDRESS_ID_1"]')
        self.assertEqual(rows["2"]["addresses_id"], "[]")
        self.assertEqual(rows["3"]["addresses_id"], "")

    def test_diff_addresses_cle_interop_and_ban_id(self):
        """
        Input: a building linked, in non-alphabetical order, to three addresses:
        one with a ban_id, one without (in the middle), one with a ban_id; a
        building with an empty addresses_internal_id; a building with a NULL one.
        Expected: addresses_cle_interop equals addresses_id, and addresses_ban_id
        holds three elements, the ban_id of each address at the same position and
        null for the address without one; [] for the empty array and an empty
        field for NULL, as for addresses_id.
        """
        ban_id_2 = "fd9736e8-9970-4127-84eb-f2886043c122"
        ban_id_3 = "0b1c5e2a-3f7d-4a8e-9c21-6d4e8f0a1b23"
        Address.objects.filter(cle_interop="ADDRESS_ID_2").update(ban_id=ban_id_2)
        Address.objects.filter(cle_interop="ADDRESS_ID_3").update(ban_id=ban_id_3)
        internal_id_by_cle = dict(
            Address.objects.values_list("cle_interop", "internal_id")
        )

        Building.objects.create(rnb_id="t", event_type="creation")
        threshold = Building.objects.get(rnb_id="t").sys_period.lower

        Building.objects.create(
            rnb_id="1",
            event_type="creation",
            addresses_internal_id=[
                internal_id_by_cle["ADDRESS_ID_3"],
                internal_id_by_cle["ADDRESS_ID_1"],
                internal_id_by_cle["ADDRESS_ID_2"],
            ],
        )
        Building.objects.create(
            rnb_id="2", event_type="creation", addresses_internal_id=[]
        )
        Building.objects.create(
            rnb_id="3", event_type="creation", addresses_internal_id=None
        )

        params = urlencode({"since": threshold.isoformat()})
        r = self.client.get(f"/api/alpha/buildings/diff/?{params}")
        self.assertEqual(r.status_code, 200)

        diff_text = get_content_from_streaming_response(r)
        rows = {row["rnb_id"]: row for row in csv.DictReader(io.StringIO(diff_text))}

        self.assertEqual(
            rows["1"]["addresses_cle_interop"],
            '["ADDRESS_ID_3","ADDRESS_ID_1","ADDRESS_ID_2"]',
        )
        self.assertEqual(
            rows["1"]["addresses_ban_id"], f'["{ban_id_3}",null,"{ban_id_2}"]'
        )
        self.assertEqual(rows["2"]["addresses_cle_interop"], "[]")
        self.assertEqual(rows["2"]["addresses_ban_id"], "[]")
        self.assertEqual(rows["3"]["addresses_cle_interop"], "")
        self.assertEqual(rows["3"]["addresses_ban_id"], "")

        for row in rows.values():
            self.assertEqual(row["addresses_cle_interop"], row["addresses_id"])

    def test_diff_address_ban_id_set_after_building_version(self):
        """
        Input: a building linked to an address without ban_id, then a ban_id given
        to that address after the building version was created.
        Expected: a diff starting after the building version is empty (an address
        change does not bring the building into the diff), while a diff starting
        before it shows the building with the address current ban_id.
        """
        address = Address.objects.get(cle_interop="ADDRESS_ID_1")

        Building.objects.create(rnb_id="t", event_type="creation")
        before_building = Building.objects.get(rnb_id="t").sys_period.lower

        Building.objects.create(
            rnb_id="1",
            event_type="creation",
            addresses_internal_id=[address.internal_id],
        )
        after_building = Building.objects.get(rnb_id="1").sys_period.lower

        ban_id = "fd9736e8-9970-4127-84eb-f2886043c122"
        address.ban_id = ban_id
        address.save(update_fields=["ban_id"])

        params = urlencode({"since": after_building.isoformat()})
        r = self.client.get(f"/api/alpha/buildings/diff/?{params}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(get_content_from_streaming_response(r), "")

        params = urlencode({"since": before_building.isoformat()})
        r = self.client.get(f"/api/alpha/buildings/diff/?{params}")
        self.assertEqual(r.status_code, 200)
        diff_text = get_content_from_streaming_response(r)
        rows = {row["rnb_id"]: row for row in csv.DictReader(io.StringIO(diff_text))}
        self.assertEqual(rows["1"]["addresses_ban_id"], f'["{ban_id}"]')

    def test_diff_download_leaves_no_export_thread(self):
        """
        Input: a building created after the 'since' threshold, and a diff request
        whose streaming response is read until the end.
        Expected: the CSV contains the building, and no export thread survives the
        download. A leftover thread would hold a database connection open for the
        whole life of the worker, since close_old_connections only ever runs on the
        request thread.
        """
        Building.objects.create(rnb_id="B1", event_type="creation")
        threshold = Building.objects.get(rnb_id="B1").sys_period.lower
        Building.objects.create(rnb_id="B2", event_type="creation")

        params = urlencode({"since": threshold.isoformat()})
        r = self.client.get(f"/api/alpha/buildings/diff/?{params}")

        self.assertEqual(r.status_code, 200)
        self.assertIn("B2", get_content_from_streaming_response(r))

        self.assertTrue(
            wait_for_no_export_thread(),
            f"export threads still running: {export_threads()}",
        )

    @patch("api_alpha.endpoints.buildings.get_diff.QUEUE_MAX_CHUNKS", 1)
    @patch("api_alpha.endpoints.buildings.get_diff.CHUNK_SIZE", 1)
    def test_diff_cancelled_download_stops_export_thread(self):
        """
        Input: four buildings and a diff request whose streaming response is
        abandoned after a single chunk. The chunk size and the queue are shrunk to
        one, so the export is left blocked on a full queue at that point.
        Expected: closing the response ends the export thread, instead of leaving it
        blocked there forever while holding a database connection.
        """
        Building.objects.create(rnb_id="B1", event_type="creation")
        threshold = Building.objects.get(rnb_id="B1").sys_period.lower
        for rnb_id in ("B2", "B3", "B4"):
            Building.objects.create(rnb_id=rnb_id, event_type="creation")

        params = urlencode({"since": threshold.isoformat()})
        r = self.client.get(f"/api/alpha/buildings/diff/?{params}")

        self.assertEqual(r.status_code, 200)
        # Read a single chunk, then walk away: the export has filled the one slot
        # of the queue and is waiting for somebody to read the rest.
        next(iter(r.streaming_content))
        self.assertTrue(export_threads(), "the export should still be running")

        r.close()

        self.assertTrue(
            wait_for_no_export_thread(),
            f"export threads still running: {export_threads()}",
        )

    @patch("api_alpha.endpoints.buildings.get_diff.QUEUE_MAX_CHUNKS", 1)
    @patch("api_alpha.endpoints.buildings.get_diff.CHUNK_SIZE", 1)
    def test_diff_cancelled_download_leaves_no_copy_nor_connection(self):
        """
        Input: 50k buildings (enough for the COPY to usually still be running server
        side when the client leaves) and a diff request abandoned after a single
        chunk.
        Expected: afterwards the export thread ends, no COPY remains active and the
        number of other connections on the database is no higher than before the
        request. If the server had already sent everything before the client left,
        there is nothing to cancel and the test is skipped.
        """
        with transaction.atomic(), connection.cursor() as cursor:
            # The seeding insert can exceed the connection's statement timeout
            cursor.execute("SET LOCAL statement_timeout = 0")
            cursor.execute(
                "INSERT INTO batid_building "
                "(rnb_id, created_at, updated_at, sys_period, status, is_active, event_type) "
                "SELECT 'S' || lpad(g::text, 11, '0'), now(), now(), "
                "tstzrange(now(), NULL), 'constructed', true, 'creation' "
                "FROM generate_series(1, 50000) g"
            )
        # Connections of previous tests' export threads may still be shutting down
        wait_for_no_export_thread()
        connections_before = count_other_connections()

        since = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
            hours=1
        )
        r = self.client.get(
            "/api/alpha/buildings/diff/?" + urlencode({"since": since.isoformat()})
        )
        self.assertEqual(r.status_code, 200)
        self.addCleanup(r.close)
        next(iter(r.streaming_content))
        if not wait_until(condition=lambda: active_copies() != [], timeout=10):
            self.skipTest("the COPY finished server side before the client left")

        r.close()

        self.assertTrue(
            wait_for_no_export_thread(timeout=15),
            f"export threads still running: {export_threads()}",
        )
        self.assertTrue(
            wait_until(condition=lambda: active_copies() == [], timeout=10),
            "a COPY is still active after the download was cancelled",
        )
        self.assertTrue(
            wait_until(
                condition=lambda: count_other_connections() <= connections_before,
                timeout=10,
            ),
            "the export connection was not closed",
        )

    @patch("api_alpha.endpoints.buildings.get_diff.SLICE_MAX_ROWS", 2)
    def test_diff_spanning_several_slices(self):
        """
        Input: five buildings created one after the other after the 'since'
        threshold, with slices shrunk to two rows, so the export takes three slices.
        Expected: the CSV has a single header line, then each building exactly once,
        in creation order.
        """
        Building.objects.create(rnb_id="B0", event_type="creation")
        threshold = Building.objects.get(rnb_id="B0").sys_period.lower
        created = [f"B{i}" for i in range(1, 6)]
        for rnb_id in created:
            Building.objects.create(rnb_id=rnb_id, event_type="creation")

        params = urlencode({"since": threshold.isoformat()})
        r = self.client.get(f"/api/alpha/buildings/diff/?{params}")

        self.assertEqual(r.status_code, 200)
        lines = get_content_from_streaming_response(r).splitlines()
        self.assertTrue(lines[0].startswith("action,rnb_id,"))
        rows = list(csv.DictReader(lines))
        self.assertEqual([row["rnb_id"] for row in rows], created)

    @patch("api_alpha.endpoints.buildings.get_diff.SLICE_MAX_ROWS", 2)
    def test_diff_timestamp_shared_by_more_rows_than_a_slice(self):
        """
        Input: five buildings inserted in a single transaction, hence sharing the
        same modification timestamp, then one more building, with slices shrunk to
        two rows.
        Expected: the rows sharing a timestamp are not split across slices: each of
        the six buildings appears exactly once, after a single header line.
        """
        Building.objects.create(rnb_id="B0", event_type="creation")
        threshold = Building.objects.get(rnb_id="B0").sys_period.lower
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO batid_building "
                "(rnb_id, created_at, updated_at, sys_period, status, is_active, event_type) "
                "SELECT 'T' || g, now(), now(), tstzrange(now(), NULL), "
                "'constructed', true, 'creation' FROM generate_series(1, 5) g"
            )
        Building.objects.create(rnb_id="B6", event_type="creation")
        tied = ["T1", "T2", "T3", "T4", "T5"]
        self.assertEqual(
            Building.objects.filter(rnb_id__in=tied)
            .values("sys_period")
            .distinct()
            .count(),
            1,
        )

        params = urlencode({"since": threshold.isoformat()})
        r = self.client.get(f"/api/alpha/buildings/diff/?{params}")

        self.assertEqual(r.status_code, 200)
        lines = get_content_from_streaming_response(r).splitlines()
        self.assertEqual(sum(line.startswith("action,") for line in lines), 1)
        rows = list(csv.DictReader(lines))
        self.assertEqual([row["rnb_id"] for row in rows], tied + ["B6"])


class DiffInseeCodeTest(TransactionTestCase):
    def setUp(self):
        # User and organization
        user = User.objects.create_user(
            first_name="Test", last_name="User", username="testuser"
        )
        profile = UserProfile.objects.create(user=user)
        org = Organization.objects.create(name="Test Org")
        profile.organization = org
        profile.save(update_fields=["organization"])

        # City with geometry (Paris area for testing)
        self.city_shape = GEOSGeometry(
            "MULTIPOLYGON(((2.3 48.8, 2.4 48.8, 2.4 48.9, 2.3 48.9, 2.3 48.8)))",
            srid=4326,
        )
        City.objects.create(code_insee="75056", name="Paris", shape=self.city_shape)

        # City without geometry (for error test)
        City.objects.create(code_insee="99998", name="Ville sans geom", shape=None)

    def test_diff_with_valid_insee_code(self):
        # Building inside Paris
        geom_inside = GEOSGeometry(
            "MULTIPOLYGON(((2.35 48.85, 2.36 48.85, 2.36 48.86, 2.35 48.86, 2.35 48.85)))",
            srid=4326,
        )
        b1 = Building.objects.create(
            rnb_id="INSIDE1",
            shape=geom_inside,
            point=geom_inside.point_on_surface,
            status="constructed",
            event_type="creation",
        )
        threshold = Building.objects.get(rnb_id="INSIDE1").sys_period.lower

        params = urlencode({"since": threshold.isoformat(), "insee_code": "75056"})
        url = f"/api/alpha/buildings/diff/?{params}"
        r = self.client.get(url)

        self.assertEqual(r.status_code, 200)
        # Consume the streaming response to ensure the export thread
        # finishes and closes its DB connection before teardown runs flush.
        get_content_from_streaming_response(r)

        # Check filename contains insee_code
        self.assertIn("diff_75056_", r["Content-Disposition"])

    def test_diff_with_unknown_insee_code(self):
        now = datetime.datetime.now()
        params = urlencode(
            {"since": datetime.datetime.isoformat(now), "insee_code": "99999"}
        )
        url = f"/api/alpha/buildings/diff/?{params}"
        r = self.client.get(url)

        self.assertEqual(r.status_code, 404)
        self.assertIn("99999", r.content.decode())

    def test_diff_building_outside_city_excluded(self):
        # Building inside Paris
        geom_inside = GEOSGeometry(
            "MULTIPOLYGON(((2.35 48.85, 2.36 48.85, 2.36 48.86, 2.35 48.86, 2.35 48.85)))",
            srid=4326,
        )
        Building.objects.create(
            rnb_id="INSIDE",
            shape=geom_inside,
            point=geom_inside.point_on_surface,
            status="constructed",
            event_type="creation",
        )

        # Building outside Paris (far away)
        geom_outside = GEOSGeometry(
            "MULTIPOLYGON(((0.1 45.1, 0.2 45.1, 0.2 45.2, 0.1 45.2, 0.1 45.1)))",
            srid=4326,
        )
        Building.objects.create(
            rnb_id="OUTSIDE",
            shape=geom_outside,
            point=geom_outside.point_on_surface,
            status="constructed",
            event_type="creation",
        )

        threshold = Building.objects.get(rnb_id="INSIDE").sys_period.lower

        user = User.objects.get(username="testuser")
        for rnb_id in ["INSIDE", "OUTSIDE"]:
            b = Building.objects.get(rnb_id=rnb_id)
            b.update(
                status="demolished",
                user=user,
                event_origin={"source": "test"},
                addresses_cle_interop=[],
            )

        params = urlencode({"since": threshold.isoformat(), "insee_code": "75056"})
        url = f"/api/alpha/buildings/diff/?{params}"
        r = self.client.get(url)

        self.assertEqual(r.status_code, 200)
        diff_text = get_content_from_streaming_response(r)
        reader = csv.DictReader(io.StringIO(diff_text))
        rows = list(reader)

        rnb_ids = [row["rnb_id"] for row in rows]
        self.assertIn("INSIDE", rnb_ids)
        self.assertNotIn("OUTSIDE", rnb_ids)

    def test_diff_building_shape_overlapping_but_point_outside_excluded(self):
        """
        Input: a building whose shape straddles the city boundary (lon 2.39-2.42,
        city limit is 2.4) but whose point-on-surface (centroid, lon 2.405) falls
        outside the city.
        Expected: excluded from the diff, since only the point decides commune
        membership.
        """
        geom_overlap = GEOSGeometry(
            "MULTIPOLYGON(((2.39 48.85, 2.42 48.85, 2.42 48.86, 2.39 48.86, 2.39 48.85)))",
            srid=4326,
        )
        Building.objects.create(
            rnb_id="OVERLAP",
            shape=geom_overlap,
            point=geom_overlap.point_on_surface,
            status="constructed",
            event_type="creation",
        )
        threshold = Building.objects.get(rnb_id="OVERLAP").sys_period.lower

        user = User.objects.get(username="testuser")
        b = Building.objects.get(rnb_id="OVERLAP")
        b.update(
            status="demolished",
            user=user,
            event_origin={"source": "test"},
            addresses_cle_interop=[],
        )

        params = urlencode({"since": threshold.isoformat(), "insee_code": "75056"})
        url = f"/api/alpha/buildings/diff/?{params}"
        r = self.client.get(url)

        self.assertEqual(r.status_code, 200)
        diff_text = get_content_from_streaming_response(r)
        reader = csv.DictReader(io.StringIO(diff_text))
        rows = list(reader)

        rnb_ids = [row["rnb_id"] for row in rows]
        self.assertNotIn("OVERLAP", rnb_ids)

    def test_diff_building_shape_overlapping_but_point_inside_included(self):
        """
        Input: a building whose shape straddles the city boundary (lon 2.38-2.41,
        city limit is 2.4) but whose point-on-surface (centroid, lon 2.395) falls
        inside the city.
        Expected: included in the diff, since only the point decides commune
        membership.
        """
        geom_overlap = GEOSGeometry(
            "MULTIPOLYGON(((2.38 48.85, 2.41 48.85, 2.41 48.86, 2.38 48.86, 2.38 48.85)))",
            srid=4326,
        )
        Building.objects.create(
            rnb_id="OVERLAP_IN",
            shape=geom_overlap,
            point=geom_overlap.point_on_surface,
            status="constructed",
            event_type="creation",
        )
        threshold = Building.objects.get(rnb_id="OVERLAP_IN").sys_period.lower

        user = User.objects.get(username="testuser")
        b = Building.objects.get(rnb_id="OVERLAP_IN")
        b.update(
            status="demolished",
            user=user,
            event_origin={"source": "test"},
            addresses_cle_interop=[],
        )

        params = urlencode({"since": threshold.isoformat(), "insee_code": "75056"})
        url = f"/api/alpha/buildings/diff/?{params}"
        r = self.client.get(url)

        self.assertEqual(r.status_code, 200)
        diff_text = get_content_from_streaming_response(r)
        reader = csv.DictReader(io.StringIO(diff_text))
        rows = list(reader)

        rnb_ids = [row["rnb_id"] for row in rows]
        self.assertIn("OVERLAP_IN", rnb_ids)

    def test_diff_city_with_null_shape(self):
        Building.objects.create(rnb_id="B1", event_type="creation")
        threshold = Building.objects.get(rnb_id="B1").sys_period.lower

        params = urlencode({"since": threshold.isoformat(), "insee_code": "99998"})
        url = f"/api/alpha/buildings/diff/?{params}"
        r = self.client.get(url)

        self.assertEqual(r.status_code, 500)
        self.assertIn("99998", r.content.decode())

    def test_diff_with_missing_plus(self):
        Building.objects.create(rnb_id="B1", event_type="creation")
        threshold = Building.objects.get(rnb_id="B1").sys_period.lower

        # mimic the brower behavior that replaces "+" by a space
        params = urlencode({"since": threshold.isoformat().replace("+", " ")})
        url = f"/api/alpha/buildings/diff/?{params}"
        r = self.client.get(url)

        self.assertEqual(r.status_code, 200)
