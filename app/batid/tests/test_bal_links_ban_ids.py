from unittest.mock import patch
from uuid import UUID

import batid.tests.helpers as helpers
from batid.exceptions import BalAddressConflict
from batid.models import Address, Building, BuildingImport
from batid.services.imports.import_bal import (
    BalAddress,
    create_dpt_bal_rnb_links,
    find_address_to_link,
    find_and_update_bdg,
    row_ban_id,
)
from batid.tests.factories.users import UserFactory
from batid.tests.helpers import addresses_cle_interop
from django.contrib.gis.geos import Point, Polygon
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
        held by a local address with another BAN ID (the key was reassigned).
        Expected: BalAddressConflict.
        """
        Address.objects.create(cle_interop=KEY, ban_id=OTHER_BAN_ID)

        with self.assertRaises(BalAddressConflict):
            find_address_to_link(bal_address())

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

    @patch("batid.models.Address.add_new_address_from_ban_api")
    @patch("batid.services.imports.import_bal.Source.find")
    def test_import(self, source_mock, new_address_mock):
        """
        Input: a BAL file of 3 rows with a BAN ID, each on its own building:
        - row 1: its BAN ID is held by address A under an old key, its key by
          address B without BAN ID;
        - row 2: its BAN ID is held by no address, its key by address C with
          another BAN ID;
        - row 3: its BAN ID is held by address D under an old key, D is already
          linked to the building.
        Expected: building ONE linked to A (B untouched), TWO and THREE
        unchanged; 1 link and 1 refusal; the BAN API never called.
        """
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

        new_address_mock.assert_not_called()

    @patch("batid.models.Address.add_new_address_from_ban_api")
    def test_missing_address_created_with_its_ban_id(self, new_address_mock):
        """
        Input: a BAL row with a BAN ID on a building; no local address holds its
        BAN ID nor its key.
        Expected: the address is created from the BAN API with the row key and
        BAN ID, and linked to the building.
        """
        created = Address(cle_interop=KEY, ban_id=BAN_ID)
        new_address_mock.side_effect = lambda *args: created.save() or created
        Building.objects.create(
            rnb_id="ONE", status="constructed", shape=square(1.0, 45.0)
        )

        bdg = find_and_update_bdg(bal_address(), 0)

        new_address_mock.assert_called_once_with(KEY, BAN_ID)
        self.assertEqual(bdg.rnb_id, "ONE")
        self.assertEqual(
            Building.objects.get(rnb_id="ONE").addresses_internal_id,
            [created.internal_id],
        )
