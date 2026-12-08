from unittest.mock import patch
from uuid import UUID

import batid.tests.helpers as helpers
from batid.exceptions import BalAddressConflict, BANUnknownBanId
from batid.models import Address, Building, BuildingImport, City
from batid.services.imports.import_bal import (
    BalAddress,
    create_dpt_bal_rnb_links,
    fetch_or_create_address,
    find_address_to_link,
    find_and_update_bdg,
    row_ban_id,
)
from batid.tests.factories.users import UserFactory
from batid.tests.helpers import addresses_cle_interop
from batid.tests.test_address_from_ban import (
    ADDRESS_URL,
    LOOKUP_URL,
    address_data,
    fake_ban,
    lookup_data,
)
from django.contrib.gis.geos import Point, Polygon
from django.core.cache import cache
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
        another address is settled by fetch_or_create_address.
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
        address, BANCleInteropConflict); the BAN API queried for row 2 only.
        """
        cache.clear()
        City.objects.create(code_insee="01001", name="Ville", has_reliable_ban_ids=True)
        row_2_ban_id = "22222222-2222-4222-8222-222222222222"
        get_mock.side_effect = fake_ban(
            {
                f"{ADDRESS_URL}{row_2_ban_id}": (
                    200,
                    address_data(row_2_ban_id, "01001_0001_00002"),
                ),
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
            {
                f"{ADDRESS_URL}{row_2_ban_id}",
                f"{LOOKUP_URL}01001_0001_00002",
            },
        )

    @patch("batid.models.Address.fetch_or_create_from_ban_id")
    def test_missing_address_created_with_its_ban_id(self, new_address_mock):
        """
        Input: a BAL row with a BAN ID on a building; no local address holds its
        BAN ID nor its key.
        Expected: the address is fetched or created from the BAN API by the row
        BAN ID, and linked to the building.
        """
        created = Address(cle_interop=KEY, ban_id=BAN_ID)
        new_address_mock.side_effect = lambda *args: created.save() or created
        Building.objects.create(
            rnb_id="ONE", status="constructed", shape=square(1.0, 45.0)
        )

        bdg = find_and_update_bdg(bal_address(), 0)

        new_address_mock.assert_called_once_with(BAN_ID)
        self.assertEqual(bdg.rnb_id, "ONE")
        self.assertEqual(
            Building.objects.get(rnb_id="ONE").addresses_internal_id,
            [created.internal_id],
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
                f"{ADDRESS_URL}{BAN_ID}": (200, address_data(str(BAN_ID), key)),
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


class FetchOrCreateAddressTestCase(TestCase):
    @patch("batid.models.Address.fetch_or_create_from_cle_interop")
    @patch("batid.models.Address.fetch_or_create_from_ban_id")
    def test_ban_id_first(self, by_ban_id_mock, by_key_mock):
        """
        Input: a BAL row with a BAN ID known to the BAN.
        Expected: the address fetched or created by this BAN ID; the key is not
        used.
        """
        address = Address(cle_interop=KEY)
        by_ban_id_mock.return_value = address

        self.assertIs(fetch_or_create_address(bal_address()), address)
        by_ban_id_mock.assert_called_once_with(BAN_ID)
        by_key_mock.assert_not_called()

    @patch("batid.models.Address.fetch_or_create_from_cle_interop")
    @patch("batid.models.Address.fetch_or_create_from_ban_id")
    def test_ban_id_unknown_to_ban_falls_back_on_key(self, by_ban_id_mock, by_key_mock):
        """
        Input: a BAL row with a BAN ID the BAN does not know (BANUnknownBanId).
        Expected: the address fetched or created by the row key.
        """
        address = Address(cle_interop=KEY)
        by_ban_id_mock.side_effect = BANUnknownBanId
        by_key_mock.return_value = address

        self.assertIs(fetch_or_create_address(bal_address()), address)
        by_key_mock.assert_called_once_with(KEY)

    @patch("batid.models.Address.fetch_or_create_from_cle_interop")
    @patch("batid.models.Address.fetch_or_create_from_ban_id")
    def test_no_ban_id(self, by_ban_id_mock, by_key_mock):
        """
        Input: a BAL row without BAN ID.
        Expected: the address fetched or created by the row key, the BAN ID
        lookup is not used.
        """
        address = Address(cle_interop=KEY)
        by_key_mock.return_value = address

        self.assertIs(fetch_or_create_address(bal_address(ban_id=None)), address)
        by_ban_id_mock.assert_not_called()
        by_key_mock.assert_called_once_with(KEY)
