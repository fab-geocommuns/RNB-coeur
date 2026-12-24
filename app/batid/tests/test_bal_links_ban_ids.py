import csv
import os
import tempfile
from unittest.mock import patch
from uuid import UUID

import batid.tests.helpers as helpers
from batid.exceptions import BalAddressConflict, BANBanIdMismatch
from batid.models import Address, Building, BuildingImport, City
from batid.services.imports.import_bal import (
    BalAddress,
    create_dpt_bal_rnb_links,
    find_address_to_link,
    find_and_update_bdg,
    keys_with_several_ban_ids,
    process_batch,
    row_ban_id,
)
from batid.tests.factories.users import UserFactory
from batid.tests.helpers import addresses_cle_interop
from batid.tests.test_address_from_ban import LOOKUP_URL, fake_ban, lookup_data
from django.contrib.gis.geos import Point, Polygon
from django.core.cache import cache
from django.db import transaction
from django.test import SimpleTestCase, TestCase

BAN_ID = UUID("11111111-1111-4111-8111-111111111111")
OTHER_BAN_ID = UUID("99999999-9999-4999-8999-999999999999")
KEY = "01001_0001_00001"
POINT = Point(1.0005, 45.0005, srid=4326)


def bal_address(cle_interop: str = KEY, ban_id: UUID | None = BAN_ID) -> BalAddress:
    return BalAddress(point=POINT, cle_interop=cle_interop, ban_id=ban_id)


class RowBanIdTestCase(SimpleTestCase):
    def test_address_ban_id(self):
        """
        Input: uid_adresse holding the address, street and city BAN IDs.
        Expected: the address BAN ID (@a).
        """
        row = {
            "cle_interop": KEY,
            "uid_adresse": f" @a:{BAN_ID} @v:{OTHER_BAN_ID} @c:{OTHER_BAN_ID}",
        }
        self.assertEqual(row_ban_id(row), BAN_ID)

    def test_no_address_ban_id(self):
        """
        Input: uid_adresse holding only the street and city BAN IDs, or empty.
        Expected: None.
        """
        for uid_adresse in [f" @v:{OTHER_BAN_ID} @c:{OTHER_BAN_ID}", ""]:
            with self.subTest(uid_adresse=uid_adresse):
                row = {"cle_interop": KEY, "uid_adresse": uid_adresse}
                self.assertIsNone(row_ban_id(row))

    def test_invalid_address_ban_id(self):
        """
        Input: uid_adresse holding an address BAN ID which is not a UUID.
        Expected: None (ignored).
        """
        row = {"cle_interop": KEY, "uid_adresse": " @a:not-a-uuid"}
        self.assertIsNone(row_ban_id(row))


class KeysWithSeveralBanIdsTestCase(SimpleTestCase):
    def test_keys(self):
        """
        Input: key A on two rows with different BAN IDs; key B on two rows with
        the same BAN ID; key C on a row with a BAN ID and one without.
        Expected: key A only.
        """
        rows = [
            {"cle_interop": key, "uid_adresse": f"@a:{ban_id}" if ban_id else ""}
            for key, ban_id in [
                ("A", BAN_ID),
                ("A", OTHER_BAN_ID),
                ("B", BAN_ID),
                ("B", BAN_ID),
                ("C", BAN_ID),
                ("C", None),
            ]
        ]
        self.assertEqual(keys_with_several_ban_ids(rows), {"A"})


class FindAddressToLinkTestCase(TestCase):
    def test_ban_id_held_locally(self):
        """
        Input: a BAL row with a BAN ID held by a local address under another key;
        another local address has the row key and no BAN ID.
        Expected: the address holding the BAN ID.
        """
        holder = Address.objects.create(cle_interop="01001_0000_00009", ban_id=BAN_ID)
        Address.objects.create(cle_interop=KEY)

        self.assertEqual(find_address_to_link(bal_address()), holder)

    def test_ban_id_unknown_falls_back_on_key(self):
        """
        Input: a BAL row with a BAN ID held by no local address; a local address
        has the row key in another case and no BAN ID.
        Expected: this address.
        """
        address = Address.objects.create(cle_interop="01001_ABC")
        row = bal_address(cle_interop="01001_abc")

        self.assertEqual(find_address_to_link(row), address)

    def test_ban_id_unknown_key_held_with_another_ban_id(self):
        """
        Input: a BAL row with a BAN ID held by no local address; the row key is
        held by a local address with another BAN ID.
        Expected: None: whether the BAN renewed its BAN ID or gave the key to
        another address is settled by Address.create_address_from_api.
        """
        Address.objects.create(cle_interop=KEY, ban_id=OTHER_BAN_ID)

        self.assertIsNone(find_address_to_link(bal_address()))

    def test_no_ban_id_matches_key_whatever_its_ban_id(self):
        """
        Input: a BAL row without BAN ID; a local address has the row key and a
        BAN ID.
        Expected: this address.
        """
        address = Address.objects.create(cle_interop=KEY, ban_id=OTHER_BAN_ID)

        self.assertEqual(find_address_to_link(bal_address(ban_id=None)), address)

    def test_key_in_several_cases(self):
        """
        Input: local addresses "01001_abc" and "01001_ABC", without BAN ID.
        Expected: a BAL row "01001_abc" (with or without an unknown BAN ID) gets
        the exact one; a BAL row "01001_Abc" raises BalAddressConflict.
        """
        lower = Address.objects.create(cle_interop="01001_abc")
        Address.objects.create(cle_interop="01001_ABC")

        for ban_id in [None, BAN_ID]:
            with self.subTest(ban_id=ban_id):
                row = bal_address(cle_interop="01001_abc", ban_id=ban_id)
                self.assertEqual(find_address_to_link(row), lower)

        with self.assertRaises(BalAddressConflict):
            find_address_to_link(bal_address(cle_interop="01001_Abc"))

    def test_unknown_address(self):
        """
        Input: a BAL row whose BAN ID and key are held by no local address.
        Expected: None (the address is to be created).
        """
        self.assertIsNone(find_address_to_link(bal_address()))


def square(lon: float, lat: float) -> Polygon:
    return Polygon(
        (
            (lon, lat),
            (lon + 0.001, lat),
            (lon + 0.001, lat + 0.001),
            (lon, lat + 0.001),
            (lon, lat),
        ),
        srid=4326,
    )


class BalImportWithBanIdsTestCase(TestCase):
    def setUp(self):
        UserFactory(username="RNB")

    @patch("batid.models.others.requests.get")
    @patch("batid.services.imports.import_bal.Source.find")
    def test_import(self, source_mock, get_mock):
        """
        Input: a BAL file of 3 rows with a BAN ID, each on its own building:
        - row 1: its BAN ID is held by address A under an old key, its key by
          address B without BAN ID;
        - row 2: its BAN ID is held by no address, its key by address C with
          another BAN ID and without point; the BAN gives this BAN ID the row
          key (reliable city);
        - row 3: its BAN ID is held by address D under an old key, D is already
          linked to the building.
        Expected: building ONE linked to A (B untouched), TWO and THREE
        unchanged; 1 link and 1 refusal (row 2: C can not be told to be the BAN
        address, BANCleInteropConflict); the BAN API queried for row 2 only, by
        its key.
        """
        cache.clear()
        City.objects.create(code_insee="01001", name="Ville", has_reliable_ban_ids=True)
        row_2_ban_id = "22222222-2222-4222-8222-222222222222"
        get_mock.side_effect = fake_ban(
            {
                f"{LOOKUP_URL}01001_0001_00002": (
                    200,
                    lookup_data("01001_0001_00002", row_2_ban_id, insee_code="01001"),
                ),
            }
        )
        source_mock.return_value = helpers.copy_fixture(
            "bal_import_ban_ids_test_data.csv", "bal_import_ban_ids_test_data_COPY.csv"
        )

        address_a = Address.objects.create(
            cle_interop="01001_0000_00001",
            ban_id=UUID("11111111-1111-4111-8111-111111111111"),
        )
        Address.objects.create(cle_interop="01001_0001_00001")
        Address.objects.create(
            cle_interop="01001_0001_00002",
            ban_id=UUID("88888888-8888-4888-8888-888888888888"),
        )
        address_d = Address.objects.create(
            cle_interop="01001_0000_00003",
            ban_id=UUID("33333333-3333-4333-8333-333333333333"),
        )

        Building.objects.create(
            rnb_id="ONE", status="constructed", shape=square(1.0, 45.0)
        )
        Building.objects.create(
            rnb_id="TWO", status="constructed", shape=square(1.01, 45.0)
        )
        Building.objects.create(
            rnb_id="THREE",
            status="constructed",
            shape=square(1.02, 45.0),
            addresses_internal_id=[address_d.internal_id],
        )

        bulk_launch_uuid = "4a9b7a3e-5f0e-4c1e-9a55-0f6a1d2b3c4d"
        create_dpt_bal_rnb_links({"dpt": "01"}, bulk_launch_uuid)

        self.assertEqual(
            Building.objects.get(rnb_id="ONE").addresses_internal_id,
            [address_a.internal_id],
        )
        self.assertFalse(addresses_cle_interop(Building.objects.get(rnb_id="TWO")))
        self.assertEqual(
            Building.objects.get(rnb_id="THREE").addresses_internal_id,
            [address_d.internal_id],
        )

        report = BuildingImport.objects.get(bulk_launch_uuid=bulk_launch_uuid)
        self.assertEqual(report.building_updated_count, 1)
        self.assertEqual(report.building_refused_count, 1)

        requested_urls = {call.args[0] for call in get_mock.call_args_list}
        self.assertEqual(
            requested_urls,
            {f"{LOOKUP_URL}01001_0001_00002"},
        )

    def _import_rows(self, rows: list) -> dict:
        """Import a BAL file made of these (BAN ID, longitude, certified) rows,
        all with the same key."""
        path = os.path.join(self.enterContext(tempfile.TemporaryDirectory()), "bal.csv")
        with open(path, "w", newline="") as f:
            writer = csv.writer(f, delimiter=";")
            writer.writerow(
                [
                    "uid_adresse",
                    "cle_interop",
                    "position",
                    "long",
                    "lat",
                    "certification_commune",
                ]
            )
            for ban_id, lon, certified in rows:
                writer.writerow(
                    [f"@a:{ban_id}", KEY, "entrée", lon, 45.0005, int(certified)]
                )

        with patch(
            "batid.services.imports.import_bal.Source.find", return_value=path
        ), patch("batid.services.imports.import_bal.remove_after_task_success"):
            return create_dpt_bal_rnb_links({"dpt": "01"})

    def _two_buildings(self) -> None:
        for rnb_id, lon in [("ONE", 1.0), ("TWO", 1.01)]:
            Building.objects.create(
                rnb_id=rnb_id, status="constructed", shape=square(lon, 45.0)
            )

    @patch("batid.models.others.requests.get")
    def test_key_with_several_ban_ids_held_locally(self, get_mock):
        """
        Input: a key on two rows with different BAN IDs, each on its building; a
        local address holds the key with no BAN ID, the BAN ID of the first row,
        or a third one. Then the same with a not certified second row.
        Expected: each building of a certified row is linked to this address, no
        refusal, the BAN API is not queried and the address keeps its BAN ID.
        """
        third_ban_id = UUID("77777777-7777-4777-8777-777777777777")

        self._two_buildings()

        for held_ban_id in [None, BAN_ID, OTHER_BAN_ID, third_ban_id]:
            for second_certified in [True, False]:
                # Each case is rolled back, to start from buildings without address
                with self.subTest(
                    held=held_ban_id, second_certified=second_certified
                ), transaction.atomic():
                    address = Address.objects.create(
                        cle_interop=KEY, ban_id=held_ban_id
                    )

                    result = self._import_rows(
                        [
                            (BAN_ID, 1.0005, True),
                            (OTHER_BAN_ID, 1.0105, second_certified),
                        ]
                    )

                    linked = 2 if second_certified else 1
                    self.assertEqual(result["total_updated"], linked)
                    self.assertEqual(result["total_refused"], 0)
                    self.assertEqual(
                        Building.objects.filter(
                            addresses_internal_id=[address.internal_id]
                        ).count(),
                        linked,
                    )
                    address.refresh_from_db()
                    self.assertEqual(address.ban_id, held_ban_id)
                    transaction.set_rollback(True)
        get_mock.assert_not_called()

    @patch("batid.models.others.requests.get")
    def test_key_with_several_ban_ids_created_once(self, get_mock):
        """
        Input: a key on two rows with different BAN IDs, each on its building; no
        local address holds the key. The BAN gives the key the BAN ID of the
        second row (reliable city).
        Expected: a single address is created, with this BAN ID, by a single
        request to the BAN; it is linked to both buildings, no refusal.
        """
        cache.clear()
        City.objects.create(code_insee="01001", name="Ville", has_reliable_ban_ids=True)
        self._two_buildings()
        get_mock.side_effect = fake_ban(
            {
                f"{LOOKUP_URL}{KEY}": (
                    200,
                    lookup_data(KEY, str(OTHER_BAN_ID), insee_code="01001"),
                ),
            }
        )

        result = self._import_rows(
            [(BAN_ID, 1.0005, True), (OTHER_BAN_ID, 1.0105, True)]
        )

        self.assertEqual((result["total_updated"], result["total_refused"]), (2, 0))
        address = Address.objects.get()
        self.assertEqual((address.cle_interop, address.ban_id), (KEY, OTHER_BAN_ID))
        self.assertEqual(
            Building.objects.filter(
                addresses_internal_id=[address.internal_id]
            ).count(),
            2,
        )
        get_mock.assert_called_once()

    @patch("batid.models.Address.create_address_from_api")
    def test_missing_address_created_from_api(self, new_address_mock):
        """
        Input: a BAL row with a BAN ID on a building; no local address holds its
        BAN ID nor its key.
        Expected: the address is created from the BAN API with the row BAN ID
        and key, and linked to the building.
        """
        created = Address(cle_interop=KEY, ban_id=BAN_ID)
        new_address_mock.side_effect = lambda *args: created.save() or created
        Building.objects.create(
            rnb_id="ONE", status="constructed", shape=square(1.0, 45.0)
        )

        bdg = find_and_update_bdg(bal_address(), 0)

        new_address_mock.assert_called_once_with(BAN_ID, KEY)
        self.assertEqual(bdg.rnb_id, "ONE")
        self.assertEqual(
            Building.objects.get(rnb_id="ONE").addresses_internal_id,
            [created.internal_id],
        )

    @patch("batid.models.others.requests.get")
    def test_missing_address_ban_id_other_than_ban(self, get_mock):
        """
        Input: a BAL row (BAN_ID, KEY) on a building, with no local address; the
        BAN lookup of KEY gives OTHER_BAN_ID (reliable city). Then process_batch
        gets this row and a second one, without BAN ID, whose key the BAN knows
        (on another building).
        Expected: find_and_update_bdg raises BANBanIdMismatch, nothing is
        created; process_batch refuses this row (1 refusal) and links the other.
        """
        cache.clear()
        City.objects.create(code_insee="01001", name="Ville", has_reliable_ban_ids=True)
        other_key = "01001_0001_00002"
        get_mock.side_effect = fake_ban(
            {
                f"{LOOKUP_URL}{KEY}": (
                    200,
                    lookup_data(KEY, str(OTHER_BAN_ID), insee_code="01001"),
                ),
                f"{LOOKUP_URL}{other_key}": (
                    200,
                    lookup_data(other_key, None, insee_code="01001"),
                ),
            }
        )
        Building.objects.create(
            rnb_id="ONE", status="constructed", shape=square(1.0, 45.0)
        )
        Building.objects.create(
            rnb_id="TWO", status="constructed", shape=square(1.01, 45.0)
        )

        with self.assertRaises(BANBanIdMismatch):
            find_and_update_bdg(bal_address(), 0)
        self.assertEqual(Address.objects.count(), 0)

        bdg_import = BuildingImport.objects.create(
            import_source="bal", building_updated_count=0, building_refused_count=0
        )
        other_row = BalAddress(
            point=Point(1.0105, 45.0005, srid=4326), cle_interop=other_key, ban_id=None
        )
        updated, refused = process_batch([bal_address(), other_row], bdg_import)

        self.assertEqual((updated, refused), (1, 1))
        self.assertFalse(addresses_cle_interop(Building.objects.get(rnb_id="ONE")))
        self.assertEqual(
            addresses_cle_interop(Building.objects.get(rnb_id="TWO")), [other_key]
        )

    @patch("batid.models.others.requests.get")
    def test_key_held_with_vanished_ban_id(self, get_mock):
        """
        Input: a BAL row (key "75107_8909_00002_b", BAN_ID) on a building; a
        local address holds the key with OTHER_BAN_ID, at the point of the BAN
        address; the BAN gives BAN_ID this key (reliable city) and does not know
        OTHER_BAN_ID: the BAN has renewed the BAN ID of the address (case 7a).
        Expected: the local address gets BAN_ID and is linked to the building,
        nothing is created.
        """
        cache.clear()
        City.objects.create(code_insee="75056", name="Paris", has_reliable_ban_ids=True)
        key = "75107_8909_00002_b"
        point = Point(2.3106, 48.8526, srid=4326)
        address = Address.objects.create(
            cle_interop=key, ban_id=OTHER_BAN_ID, point=point, city_insee_code="75107"
        )
        Building.objects.create(
            rnb_id="ONE", status="constructed", shape=square(2.3101, 48.8521)
        )
        get_mock.side_effect = fake_ban(
            {
                f"{LOOKUP_URL}{key}": (200, lookup_data(key, str(BAN_ID))),
            }
        )

        row = BalAddress(point=point, cle_interop=key, ban_id=BAN_ID)
        bdg = find_and_update_bdg(row, 0)

        self.assertEqual(bdg.rnb_id, "ONE")
        self.assertEqual(
            Building.objects.get(rnb_id="ONE").addresses_internal_id,
            [address.internal_id],
        )
        address.refresh_from_db()
        self.assertEqual(address.ban_id, BAN_ID)
        self.assertEqual(Address.objects.count(), 1)
