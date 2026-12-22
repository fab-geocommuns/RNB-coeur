import csv
import os
import tempfile
from unittest.mock import patch

import batid.tests.helpers as helpers
from batid.exceptions import BanFileDuplicateBanIdError, BanFileTruncatedError
from batid.models import Address, Building, City
from batid.services.imports.import_ban import BAN_ROW_FIELDS, import_ban_addresses
from batid.services.imports.update_addresses_ban import (
    COMPARISON_FAILURE,
    COMPARISON_SUCCESS,
    GEOCODING_SUCCESS,
    update_addresses_from_ban_comparison,
)
from batid.services.tchap import TchapLevel
from batid.tasks import import_ban
from django.contrib.gis.geos import Point
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

BAN_FILE_HEADER = [
    "id",
    "id_fantoir",
    "numero",
    "rep",
    "nom_voie",
    "code_postal",
    "code_insee",
    "nom_commune",
    "code_insee_ancienne_commune",
    "nom_ancienne_commune",
    "x",
    "y",
    "lon",
    "lat",
    "type_position",
    "alias",
    "nom_ld",
    "libelle_acheminement",
    "nom_afnor",
    "source_position",
    "source_nom_voie",
    "certification_commune",
    "cad_parcelles",
    "id_ban_adresse",
    "id_ban_toponyme",
    "id_ban_commune",
]

# A reliable city and a not reliable one, in department 04
RELIABLE_INSEE = "04001"
UNRELIABLE_INSEE = "04002"
# A city whose reliability has never been checked, and a city absent from City
UNCHECKED_INSEE = "04003"
UNKNOWN_INSEE = "04004"

BAN_ID_1 = "a1b2c3d4-e5f6-7890-abcd-ef1234567890"
BAN_ID_2 = "b2c3d4e5-f6a7-8901-bcde-f12345678901"
BAN_ID_3 = "c3d4e5f6-a7b8-9012-cdef-123456789012"

LON = 6.135212
LAT = 44.070028
# About 30 m north of (LON, LAT)
LAT_30M = 44.070298
# About 1 km north of (LON, LAT)
LAT_1KM = 44.079028


def ban_row(
    key: str,
    ban_id: str = "",
    numero: str = "1",
    rep: str = "",
    street: str = "Impasse de la Treille",
    insee: str = RELIABLE_INSEE,
    city_name: str = "Aiglun",
    zipcode: str = "04510",
    lon: float = LON,
    lat: float = LAT,
) -> dict:
    """A BAN file row, with only the columns the import reads."""
    return {
        "id": key,
        "numero": numero,
        "rep": rep,
        "nom_voie": street,
        "code_postal": zipcode,
        "code_insee": insee,
        "nom_commune": city_name,
        "lon": str(lon),
        "lat": str(lat),
        "id_ban_adresse": ban_id,
    }


class ImportBanIdsTestCase(TestCase):
    def setUp(self):
        cache.clear()
        City.objects.create(
            code_insee=RELIABLE_INSEE, name="Aiglun", has_reliable_ban_ids=True
        )
        City.objects.create(
            code_insee=UNRELIABLE_INSEE, name="Allemagne", has_reliable_ban_ids=False
        )
        City.objects.create(
            code_insee=UNCHECKED_INSEE, name="Allons", has_reliable_ban_ids=None
        )
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)

    def _write_ban_file(self, path: str, rows: list) -> None:
        with open(path, "w", newline="") as f:
            writer = csv.DictWriter(
                f, fieldnames=BAN_FILE_HEADER, delimiter=";", restval=""
            )
            writer.writeheader()
            writer.writerows(rows)

    def _import(self, rows: list, dpt: str = "04", batch_size: int = 100) -> dict:
        """Write the rows as a BAN file and import it."""
        path = os.path.join(self.tmp_dir.name, "ban.csv")
        self._write_ban_file(path, rows)

        with patch("batid.services.imports.import_ban.Source.find", return_value=path):
            return import_ban_addresses({"dpt": dpt}, batch_size=batch_size)

    def _address(self, key: str, ban_id=None, lon=LON, lat=LAT, **fields) -> Address:
        """An existing address, matching ban_row() fields by default."""
        values = {
            "street_number": "1",
            "street_rep": None,
            "street": "Impasse de la Treille",
            "city_name": "Aiglun",
            "city_zipcode": "04510",
            "city_insee_code": RELIABLE_INSEE,
            "source": "BAN",
        }
        values.update(fields)
        return Address.objects.create(
            cle_interop=key,
            ban_id=ban_id,
            point=Point(lon, lat, srid=4326),
            **values,
        )

    def assertCounters(self, result: dict, **expected):
        """Every counter not given is expected to be 0."""
        counters = {
            "created_with_ban_id": 0,
            "created_without_ban_id": 0,
            "ban_id_set": 0,
            "ban_id_replaced": 0,
            "ban_id_removed": 0,
            "key_renamed": 0,
            "key_lowercased": 0,
            "key_lowercase_collision": 0,
            "fields_updated": 0,
            "comparison_failed": 0,
            "ambiguous": 0,
            "keys_with_several_ban_ids": 0,
            "keys_missing_from_file": 0,
            "unchanged": 0,
        }
        counters.update(expected)
        self.assertEqual({k: result[k] for k in counters}, counters)


class CreationTest(ImportBanIdsTestCase):
    def test_creation_with_ban_id(self):
        """
        Case 2a. Input: a row of a reliable city, with a BAN ID and a key both
        unknown in db.
        Expected: an address created with the key, the fields, the BAN ID and
        the source "Import BAN"; created_with_ban_id is 1.
        """
        result = self._import([ban_row("04001_pk624e_00001", BAN_ID_1, rep="bis")])

        self.assertCounters(result, created_with_ban_id=1)
        self.assertEqual(result["dpt"], "04")
        address = Address.objects.get()
        self.assertEqual(address.cle_interop, "04001_pk624e_00001")
        self.assertEqual(str(address.ban_id), BAN_ID_1)
        self.assertEqual(address.source, "Import BAN")
        self.assertEqual(address.point, Point(LON, LAT, srid=4326))
        self.assertEqual(address.street_number, "1")
        self.assertEqual(address.street_rep, "bis")
        self.assertEqual(address.street, "Impasse de la Treille")
        self.assertEqual(address.city_name, "Aiglun")
        self.assertEqual(address.city_zipcode, "04510")
        self.assertEqual(address.city_insee_code, RELIABLE_INSEE)

    def test_creation_without_ban_id(self):
        """
        Case 5. Input: a row without BAN ID whose key is unknown in db.
        Expected: an address created without BAN ID; created_without_ban_id is 1.
        """
        result = self._import([ban_row("04001_pk624e_00001")])

        self.assertCounters(result, created_without_ban_id=1)
        address = Address.objects.get()
        self.assertEqual(address.cle_interop, "04001_pk624e_00001")
        self.assertIsNone(address.ban_id)
        self.assertEqual(address.source, "Import BAN")

    def test_no_duplicate_when_key_exists_in_another_case(self):
        """
        Case 5. Input: a row without BAN ID, its key held in uppercase in db.
        Expected: no address created, the key is lowercased.
        """
        address = self._address("04001_PK624E_00001")

        result = self._import([ban_row("04001_pk624e_00001")])

        self.assertCounters(result, key_lowercased=1)
        self.assertEqual(Address.objects.count(), 1)
        address.refresh_from_db()
        self.assertEqual(address.cle_interop, "04001_pk624e_00001")

    def test_ban_id_of_unreliable_cities_ignored_at_creation(self):
        """
        Case 1. Input: rows with a BAN ID in a not reliable city (False), a city
        never checked (None) and a city absent from City.
        Expected: the 3 addresses are created without BAN ID.
        """
        result = self._import(
            [
                ban_row("04002_a_00001", BAN_ID_1, insee=UNRELIABLE_INSEE),
                ban_row("04003_a_00001", BAN_ID_2, insee=UNCHECKED_INSEE),
                ban_row("04004_a_00001", BAN_ID_3, insee=UNKNOWN_INSEE),
            ]
        )

        self.assertCounters(result, created_without_ban_id=3)
        self.assertEqual(
            list(Address.objects.values_list("ban_id", flat=True)), [None] * 3
        )

    def test_ban_id_of_unreliable_city_ignored_on_existing_address(self):
        """
        Case 1. Input: an existing address without BAN ID, its row in a not
        reliable city holds a BAN ID.
        Expected: the address is unchanged, still without BAN ID.
        """
        address = self._address("04002_a_00001", city_insee_code=UNRELIABLE_INSEE)

        result = self._import(
            [ban_row("04002_a_00001", BAN_ID_1, insee=UNRELIABLE_INSEE)]
        )

        self.assertCounters(result, unchanged=1)
        address.refresh_from_db()
        self.assertIsNone(address.ban_id)

    def test_invalid_ban_id_ignored(self):
        """
        Input: a row of a reliable city whose id_ban_adresse is not a UUID.
        Expected: the address is created without BAN ID.
        """
        result = self._import([ban_row("04001_a_00001", "not-a-uuid")])

        self.assertCounters(result, created_without_ban_id=1)
        self.assertIsNone(Address.objects.get().ban_id)

    def test_import_twice_changes_nothing(self):
        """
        Input: a file creating addresses with and without BAN ID and setting a
        BAN ID on an existing address, imported twice.
        Expected: the second import only counts unchanged rows.
        """
        self._address("04001_a_00003")
        rows = [
            ban_row("04001_a_00001", BAN_ID_1),
            ban_row("04001_a_00002"),
            ban_row("04001_a_00003", BAN_ID_3),
        ]

        first = self._import(rows)
        second = self._import(rows)

        self.assertCounters(
            first, created_with_ban_id=1, created_without_ban_id=1, ban_id_set=1
        )
        self.assertCounters(second, unchanged=3)


class FoundByBanIdTest(ImportBanIdsTestCase):
    """Rule A"""

    def test_nothing_changes_when_all_matches(self):
        """
        Case 3a. Input: an address holding the BAN ID and the key of its row,
        with the same fields.
        Expected: unchanged, updated_at untouched.
        """
        address = self._address("04001_a_00001", BAN_ID_1)

        result = self._import([ban_row("04001_a_00001", BAN_ID_1)])

        self.assertCounters(result, unchanged=1)
        updated_at = address.updated_at
        address.refresh_from_db()
        self.assertEqual(address.updated_at, updated_at)

    def test_key_renamed_without_position_check(self):
        """
        Case 3b. Input: an address linked to a building holds the BAN ID of a
        row under an old key; the row key is free and its position is 1 km
        away.
        Expected: the key is renamed and the point aligned, the internal_id
        and the building link are unchanged.
        """
        address = self._address("04001_old_00001", BAN_ID_1)
        bdg = helpers.create_default_bdg("BDG")
        bdg.addresses_internal_id = [address.internal_id]
        bdg.save()

        result = self._import([ban_row("04001_new_00001", BAN_ID_1, lat=LAT_1KM)])

        self.assertCounters(
            result, key_renamed=1, fields_updated=1, keys_missing_from_file=0
        )
        renamed = Address.objects.get()
        self.assertEqual(renamed.internal_id, address.internal_id)
        self.assertEqual(renamed.cle_interop, "04001_new_00001")
        self.assertEqual(renamed.point, Point(LON, LAT_1KM, srid=4326))
        bdg = Building.objects.get(rnb_id="BDG")
        self.assertEqual(bdg.addresses_internal_id, [address.internal_id])

    def test_fields_updated(self):
        """
        Case 13. Input: an address found by the BAN ID of its row, whose fields
        all differ from the row.
        Expected: all its fields are aligned on the row, the key is kept.
        """
        address = self._address(
            "04001_a_00001",
            BAN_ID_1,
            lat=LAT_30M,
            street_number="9",
            street_rep="ter",
            street="Ancienne rue",
            city_name="Ancienne commune",
            city_zipcode="04000",
            city_insee_code="04999",
        )

        result = self._import([ban_row("04001_a_00001", BAN_ID_1, rep="bis")])

        self.assertCounters(result, fields_updated=1)
        address.refresh_from_db()
        self.assertEqual(address.cle_interop, "04001_a_00001")
        self.assertEqual(address.point, Point(LON, LAT, srid=4326))
        self.assertEqual(address.street_number, "1")
        self.assertEqual(address.street_rep, "bis")
        self.assertEqual(address.street, "Impasse de la Treille")
        self.assertEqual(address.city_name, "Aiglun")
        self.assertEqual(address.city_zipcode, "04510")
        self.assertEqual(address.city_insee_code, RELIABLE_INSEE)

    def test_key_lowercased(self):
        """
        Case 8. Input: an address holding the BAN ID of its row and its key in
        uppercase.
        Expected: the key is lowercased.
        """
        address = self._address("04001_PK624E_00001", BAN_ID_1)

        result = self._import([ban_row("04001_pk624e_00001", BAN_ID_1)])

        self.assertCounters(result, key_lowercased=1)
        address.refresh_from_db()
        self.assertEqual(address.cle_interop, "04001_pk624e_00001")

    def test_key_lowercase_collision(self):
        """
        Case 8. Input: an address holding the BAN ID of its row and its key in
        uppercase, another address holding the key in lowercase.
        The file holds another row, creating an address, to stay above the
        truncation threshold.
        Expected: key_lowercase_collision, both addresses unchanged.
        """
        upper = self._address("04001_PK624E_00001", BAN_ID_1, street="Ancienne rue")
        lower = self._address("04001_pk624e_00001")

        result = self._import(
            [ban_row("04001_pk624e_00001", BAN_ID_1), ban_row("04001_z_00001")]
        )

        self.assertCounters(result, key_lowercase_collision=1, created_without_ban_id=1)
        upper.refresh_from_db()
        lower.refresh_from_db()
        self.assertEqual(upper.cle_interop, "04001_PK624E_00001")
        self.assertEqual(upper.street, "Ancienne rue")
        self.assertIsNone(lower.ban_id)

    def test_ban_ids_swapped_between_two_keys(self):
        """
        Case 6. Input: X holds key 1 and BAN ID 1, Y key 2 and BAN ID 2; the
        file gives BAN ID 2 to key 1 and BAN ID 1 to key 2.
        Expected: both rows are ambiguous, nothing changes.
        """
        x = self._address("04001_a_00001", BAN_ID_1)
        y = self._address("04001_a_00002", BAN_ID_2)

        result = self._import(
            [
                ban_row("04001_a_00001", BAN_ID_2),
                ban_row("04001_a_00002", BAN_ID_1),
            ]
        )

        self.assertCounters(result, ambiguous=2)
        x.refresh_from_db()
        y.refresh_from_db()
        self.assertEqual((x.cle_interop, str(x.ban_id)), ("04001_a_00001", BAN_ID_1))
        self.assertEqual((y.cle_interop, str(y.ban_id)), ("04001_a_00002", BAN_ID_2))

    def test_row_key_held_by_another_address(self):
        """
        Case 6. Input: X holds the BAN ID of the row, Y holds its key.
        The file holds another row, creating an address, to stay above the
        truncation threshold.
        Expected: ambiguous, nothing changes; the key of X, absent from the
        file, is counted missing.
        """
        x = self._address("04001_a_00001", BAN_ID_1, street="Ancienne rue")
        y = self._address("04001_a_00002")

        result = self._import(
            [ban_row("04001_a_00002", BAN_ID_1), ban_row("04001_z_00001")]
        )

        self.assertCounters(
            result, ambiguous=1, created_without_ban_id=1, keys_missing_from_file=1
        )
        x.refresh_from_db()
        y.refresh_from_db()
        self.assertEqual(x.cle_interop, "04001_a_00001")
        self.assertEqual(x.street, "Ancienne rue")
        self.assertIsNone(y.ban_id)

    def test_key_freed_by_a_previous_row_of_the_batch(self):
        """
        Input: X holds key 1 and BAN ID 1, Y key 2 and BAN ID 2; the first row
        moves Y to key 3, the second moves X to key 2, in the same batch.
        Expected: both keys renamed, no IntegrityError.
        """
        x = self._address("04001_a_00001", BAN_ID_1)
        y = self._address("04001_a_00002", BAN_ID_2)

        result = self._import(
            [
                ban_row("04001_a_00003", BAN_ID_2),
                ban_row("04001_a_00002", BAN_ID_1),
            ]
        )

        self.assertCounters(result, key_renamed=2)
        x.refresh_from_db()
        y.refresh_from_db()
        self.assertEqual(x.cle_interop, "04001_a_00002")
        self.assertEqual(y.cle_interop, "04001_a_00003")

    def test_keys_rotation_settled_by_replay(self):
        """
        Order effect. Input: X holds key 1 and BAN ID 1, Y key 2 and BAN ID 2;
        the first row gives key 2 to X, the second gives key 3 to Y.
        Expected: X is first ambiguous (key 2 still held by Y), Y is renamed,
        then the replay renames X: both keys renamed by a single import, no row
        left ambiguous; a second import changes nothing.
        """
        x = self._address("04001_a_00001", BAN_ID_1)
        y = self._address("04001_a_00002", BAN_ID_2)
        rows = [
            ban_row("04001_a_00002", BAN_ID_1),
            ban_row("04001_a_00003", BAN_ID_2),
        ]

        first = self._import(rows)
        second = self._import(rows)

        self.assertCounters(first, key_renamed=2)
        self.assertCounters(second, unchanged=2)
        x.refresh_from_db()
        y.refresh_from_db()
        self.assertEqual(x.cle_interop, "04001_a_00002")
        self.assertEqual(y.cle_interop, "04001_a_00003")

    def test_house_numbers_shift_settled_by_successive_replays(self):
        """
        Order effect. Input: the house numbers 1, 3 and 5 of a street become 3,
        5 and 7, the rows in the worst order (1 to 3, 3 to 5, 5 to 7), one row
        per batch.
        Expected: the pass over the file renames 5 only, a first replay round
        renames 3, a second one renames 1: the three keys are renamed by a
        single import, no row left ambiguous.
        """
        old_keys = ["04001_a_00001", "04001_a_00003", "04001_a_00005"]
        new_keys = ["04001_a_00003", "04001_a_00005", "04001_a_00007"]
        ban_ids = [BAN_ID_1, BAN_ID_2, BAN_ID_3]
        addresses = [self._address(k, i) for k, i in zip(old_keys, ban_ids)]

        result = self._import(
            [ban_row(k, i) for k, i in zip(new_keys, ban_ids)], batch_size=1
        )

        self.assertCounters(result, key_renamed=3)
        for address, new_key in zip(addresses, new_keys):
            address.refresh_from_db()
            self.assertEqual(address.cle_interop, new_key)

    def test_key_freed_by_a_previous_batch(self):
        """
        Input: X holds key 1 and BAN ID 1, Y key 2 and BAN ID 2; the first row
        moves Y to key 3, the second moves X to key 2, one row per batch.
        Expected: both keys renamed.
        """
        x = self._address("04001_a_00001", BAN_ID_1)
        y = self._address("04001_a_00002", BAN_ID_2)

        result = self._import(
            [
                ban_row("04001_a_00003", BAN_ID_2),
                ban_row("04001_a_00002", BAN_ID_1),
            ],
            batch_size=1,
        )

        self.assertCounters(result, key_renamed=2)
        x.refresh_from_db()
        y.refresh_from_db()
        self.assertEqual(x.cle_interop, "04001_a_00002")
        self.assertEqual(y.cle_interop, "04001_a_00003")


class FoundByKeyTest(ImportBanIdsTestCase):
    """Rule B"""

    def test_ban_id_set_when_position_matches(self):
        """
        Case 2b. Input: an address without BAN ID, 30 m away from its row,
        which holds an unknown reliable BAN ID.
        Expected: the BAN ID is set, the fields are not updated.
        """
        address = self._address("04001_a_00001", lat=LAT_30M)

        result = self._import([ban_row("04001_a_00001", BAN_ID_1)])

        self.assertCounters(result, ban_id_set=1)
        address.refresh_from_db()
        self.assertEqual(str(address.ban_id), BAN_ID_1)
        self.assertEqual(address.point, Point(LON, LAT_30M, srid=4326))

    def test_ban_id_not_set_when_position_differs(self):
        """
        Case 2b. Input: an address without BAN ID, 1 km away from its row,
        which holds an unknown reliable BAN ID.
        Expected: comparison_failed, the address is unchanged.
        """
        address = self._address("04001_a_00001", lat=LAT_1KM)

        result = self._import([ban_row("04001_a_00001", BAN_ID_1)])

        self.assertCounters(result, comparison_failed=1)
        address.refresh_from_db()
        self.assertIsNone(address.ban_id)

    def test_ban_id_replaced_when_old_one_absent_from_file(self):
        """
        Case 2c. Input: an address holding BAN ID 2, absent from the file; its
        row holds the unknown reliable BAN ID 1, at the same position.
        Expected: BAN ID 2 replaced by BAN ID 1.
        """
        address = self._address("04001_a_00001", BAN_ID_2)

        result = self._import([ban_row("04001_a_00001", BAN_ID_1)])

        self.assertCounters(result, ban_id_replaced=1)
        address.refresh_from_db()
        self.assertEqual(str(address.ban_id), BAN_ID_1)

    def test_ban_id_not_replaced_when_old_one_elsewhere_in_file(self):
        """
        Case 2c. Input: an address holding BAN ID 2; its row holds the unknown
        reliable BAN ID 1, and BAN ID 2 is on another row (of a not reliable
        city).
        Expected: ambiguous, the address keeps BAN ID 2.
        """
        address = self._address("04001_a_00001", BAN_ID_2)

        result = self._import(
            [
                ban_row("04001_a_00001", BAN_ID_1),
                ban_row("04002_a_00001", BAN_ID_2, insee=UNRELIABLE_INSEE),
            ]
        )

        self.assertCounters(result, ambiguous=1, created_without_ban_id=1)
        address.refresh_from_db()
        self.assertEqual(str(address.ban_id), BAN_ID_2)

    def test_ban_id_not_replaced_when_position_differs(self):
        """
        Case 2c. Input: an address holding BAN ID 2, absent from the file, 1 km
        away from its row, which holds the unknown reliable BAN ID 1.
        Expected: comparison_failed, the address keeps BAN ID 2.
        """
        address = self._address("04001_a_00001", BAN_ID_2, lat=LAT_1KM)

        result = self._import([ban_row("04001_a_00001", BAN_ID_1)])

        self.assertCounters(result, comparison_failed=1)
        address.refresh_from_db()
        self.assertEqual(str(address.ban_id), BAN_ID_2)

    def test_ban_id_kept_when_row_has_none(self):
        """
        Case 4. Input: an address holding a BAN ID, its row has no BAN ID.
        Expected: unchanged, the BAN ID is kept.
        """
        address = self._address("04001_a_00001", BAN_ID_1)

        result = self._import([ban_row("04001_a_00001")])

        self.assertCounters(result, unchanged=1)
        address.refresh_from_db()
        self.assertEqual(str(address.ban_id), BAN_ID_1)

    def test_fields_not_updated(self):
        """
        Case 13. Input: an address found by its key only, whose street differs
        from its row.
        Expected: unchanged, the street is kept.
        """
        address = self._address("04001_a_00001", street="Ancienne rue")

        result = self._import([ban_row("04001_a_00001")])

        self.assertCounters(result, unchanged=1)
        address.refresh_from_db()
        self.assertEqual(address.street, "Ancienne rue")

    def test_ban_id_set_once_city_becomes_reliable(self):
        """
        Case 12. Input: a row with a BAN ID in a not reliable city, imported
        once, then again after the city became reliable.
        Expected: the address is created without BAN ID, then the BAN ID is set.
        """
        rows = [ban_row("04002_a_00001", BAN_ID_1, insee=UNRELIABLE_INSEE)]

        first = self._import(rows)
        City.objects.filter(code_insee=UNRELIABLE_INSEE).update(
            has_reliable_ban_ids=True
        )
        cache.clear()
        second = self._import(rows)

        self.assertCounters(first, created_without_ban_id=1)
        self.assertCounters(second, ban_id_set=1)
        self.assertEqual(str(Address.objects.get().ban_id), BAN_ID_1)


class KeyWithSeveralBanIdsTest(ImportBanIdsTestCase):
    """The BAN file gives several BAN IDs to an interop key: they are ignored, as
    the ones of a not reliable city."""

    def test_created_once_without_ban_id(self):
        """
        Input: an unknown key on two rows of a reliable city, with BAN IDs 1 and
        2; another key on a single row, with BAN ID 3.
        Expected: one address by key, the first without BAN ID, the second with
        BAN ID 3; keys_with_several_ban_ids is 1.
        """
        result = self._import(
            [
                ban_row("04001_a_00001", BAN_ID_1),
                ban_row("04001_a_00001", BAN_ID_2, lat=LAT_30M),
                ban_row("04001_a_00002", BAN_ID_3, numero="2"),
            ]
        )

        self.assertCounters(
            result,
            created_without_ban_id=1,
            created_with_ban_id=1,
            unchanged=1,
            keys_with_several_ban_ids=1,
        )
        self.assertEqual(Address.objects.count(), 2)
        self.assertIsNone(Address.objects.get(cle_interop="04001_a_00001").ban_id)
        self.assertEqual(
            str(Address.objects.get(cle_interop="04001_a_00002").ban_id), BAN_ID_3
        )

    def test_rows_in_two_batches_and_two_cases(self):
        """
        Input: an address without BAN ID; its key on two rows, in lowercase with
        BAN ID 1 and in uppercase with BAN ID 2, each row in its own batch.
        Expected: no BAN ID set, by any of the rows.
        """
        address = self._address("04001_a_00001")

        result = self._import(
            [
                ban_row("04001_a_00001", BAN_ID_1),
                ban_row("04001_A_00001", BAN_ID_2),
            ],
            batch_size=1,
        )

        self.assertEqual(result["keys_with_several_ban_ids"], 1)
        self.assertEqual(result["ban_id_set"], 0)
        address.refresh_from_db()
        self.assertIsNone(address.ban_id)

    def test_ban_id_already_set_removed(self):
        """
        Input: an address holding BAN ID 1 (one of the file, then one absent
        from it), its key on two rows with BAN IDs 1 and 2 (then 2 and 3).
        Expected: the BAN ID is removed. A second import changes nothing.
        """
        for file_ban_ids in [(BAN_ID_1, BAN_ID_2), (BAN_ID_2, BAN_ID_3)]:
            with self.subTest(file_ban_ids=file_ban_ids):
                Address.objects.all().delete()
                address = self._address("04001_a_00001", BAN_ID_1)
                rows = [ban_row("04001_a_00001", ban_id) for ban_id in file_ban_ids]

                first = self._import(rows)
                second = self._import(rows)

                self.assertCounters(
                    first, ban_id_removed=1, unchanged=1, keys_with_several_ban_ids=1
                )
                self.assertCounters(second, unchanged=2, keys_with_several_ban_ids=1)
                address.refresh_from_db()
                self.assertIsNone(address.ban_id)

    def test_ban_id_removed_from_an_address_with_another_key(self):
        """
        Input: address 2 holds BAN ID 1, while the file gives BAN IDs 1 and 2 to
        key 1 and BAN ID 3 to key 2. The row of key 2 is first or last.
        Expected: address 2 keeps its key and gets BAN ID 3, address 1 has no BAN
        ID.
        """
        shared = [
            ban_row("04001_a_00001", BAN_ID_1),
            ban_row("04001_a_00001", BAN_ID_2),
        ]
        single = [ban_row("04001_a_00002", BAN_ID_3, numero="2")]

        for rows in [shared + single, single + shared]:
            with self.subTest(first_key=rows[0]["id"]):
                Address.objects.all().delete()
                address_1 = self._address("04001_a_00001")
                address_2 = self._address("04001_a_00002", BAN_ID_1, street_number="2")

                result = self._import(rows)

                self.assertEqual(result["ban_id_removed"], 1)
                self.assertEqual(result["ambiguous"], 0)
                address_1.refresh_from_db()
                address_2.refresh_from_db()
                self.assertIsNone(address_1.ban_id)
                self.assertEqual(address_2.cle_interop, "04001_a_00002")
                self.assertEqual(str(address_2.ban_id), BAN_ID_3)

    def test_address_to_rename_keeps_its_ban_id(self):
        """
        Input: an address holding key 1 and BAN ID 3. The file gives BAN IDs 1
        and 2 to key 1, and BAN ID 3 to key 2.
        Expected: the address keeps BAN ID 3 and takes key 2 (rule A); an address
        is created for key 1, without BAN ID.
        """
        address = self._address("04001_a_00001", BAN_ID_3)

        result = self._import(
            [
                ban_row("04001_a_00001", BAN_ID_1),
                ban_row("04001_a_00001", BAN_ID_2),
                ban_row("04001_a_00002", BAN_ID_3),
            ]
        )

        self.assertCounters(
            result,
            key_renamed=1,
            created_without_ban_id=1,
            unchanged=1,
            keys_with_several_ban_ids=1,
        )
        address.refresh_from_db()
        self.assertEqual(address.cle_interop, "04001_a_00002")
        self.assertEqual(str(address.ban_id), BAN_ID_3)
        self.assertIsNone(Address.objects.get(cle_interop="04001_a_00001").ban_id)

    def test_not_reliable_city(self):
        """
        Input: an address of a not reliable city holding BAN ID 1, its key on
        two rows with BAN IDs 1 and 2.
        Expected: the BAN IDs of the file are ignored, the address is unchanged
        and the key is not counted.
        """
        address = self._address(
            "04002_a_00001", BAN_ID_1, city_insee_code=UNRELIABLE_INSEE
        )

        result = self._import(
            [
                ban_row("04002_a_00001", BAN_ID_1, insee=UNRELIABLE_INSEE),
                ban_row("04002_a_00001", BAN_ID_2, insee=UNRELIABLE_INSEE),
            ]
        )

        self.assertCounters(result, unchanged=2)
        address.refresh_from_db()
        self.assertEqual(str(address.ban_id), BAN_ID_1)


class FileChecksTest(ImportBanIdsTestCase):
    def test_duplicate_reliable_ban_id(self):
        """
        Case 7. Input: two rows of a reliable city share a BAN ID.
        Expected: BanFileDuplicateBanIdError naming the BAN ID and both keys,
        no address created.
        """
        with self.assertRaises(BanFileDuplicateBanIdError) as cm:
            self._import(
                [
                    ban_row("04001_a_00001", BAN_ID_1),
                    ban_row("04001_a_00002", BAN_ID_1),
                ]
            )

        self.assertIn(BAN_ID_1, str(cm.exception))
        self.assertIn("04001_a_00001", str(cm.exception))
        self.assertIn("04001_a_00002", str(cm.exception))
        self.assertEqual(Address.objects.count(), 0)

    def test_duplicate_reliable_ban_id_in_two_spellings(self):
        """
        Input: two rows of a reliable city share a BAN ID, written with hyphens
        on one row and without hyphens, in uppercase, on the other.
        Expected: BanFileDuplicateBanIdError naming the hyphenated lowercase
        BAN ID, no address created.
        """
        with self.assertRaises(BanFileDuplicateBanIdError) as cm:
            self._import(
                [
                    ban_row("04001_a_00001", BAN_ID_1),
                    ban_row("04001_a_00002", BAN_ID_1.replace("-", "").upper()),
                ]
            )

        self.assertIn(BAN_ID_1, str(cm.exception))
        self.assertEqual(Address.objects.count(), 0)

    def test_ban_id_without_hyphens_finds_the_address(self):
        """
        Input: an address holding BAN ID 1 under key old; its row writes BAN ID
        1 without hyphens, in uppercase, under key new.
        Expected: rule A finds the address and renames it, no address created.
        """
        address = self._address("04001_old_00001", BAN_ID_1)

        result = self._import(
            [ban_row("04001_new_00001", BAN_ID_1.replace("-", "").upper())]
        )

        self.assertCounters(result, key_renamed=1)
        address.refresh_from_db()
        self.assertEqual(address.cle_interop, "04001_new_00001")
        self.assertEqual(Address.objects.count(), 1)

    def test_duplicate_ban_id_of_unreliable_city(self):
        """
        Case 7. Input: two rows of a not reliable city share a BAN ID.
        Expected: no exception, both addresses created without BAN ID.
        """
        result = self._import(
            [
                ban_row("04002_a_00001", BAN_ID_1, insee=UNRELIABLE_INSEE),
                ban_row("04002_a_00002", BAN_ID_1, insee=UNRELIABLE_INSEE),
            ]
        )

        self.assertCounters(result, created_without_ban_id=2)

    def test_truncated_file(self):
        """
        Input: 5 addresses of the department in db, a file of 2 rows (below
        60 %), one row would set a BAN ID and the other create an address.
        Expected: BanFileTruncatedError, no address created nor modified.
        """
        for i in range(1, 6):
            self._address(f"04001_a_0000{i}")

        with self.assertRaises(BanFileTruncatedError):
            self._import(
                [
                    ban_row("04001_a_00001", BAN_ID_1),
                    ban_row("04001_a_00009"),
                ]
            )

        self.assertEqual(Address.objects.count(), 5)
        self.assertFalse(Address.objects.filter(ban_id__isnull=False).exists())

    def test_truncation_ignores_obsolete_addresses(self):
        """
        Input: 5 addresses of the department in db, 3 of them with
        still_exists=False, and a file of 2 rows.
        Expected: no exception, the 2 rows are imported.
        """
        for i in range(1, 6):
            self._address(f"04001_a_0000{i}", still_exists=False if i <= 3 else None)

        result = self._import([ban_row("04001_a_00004"), ban_row("04001_a_00005")])

        self.assertEqual(result["unchanged"], 2)

    def test_keys_missing_from_file(self):
        """
        Case 10. Input: two addresses of the department (still_exists True and
        False) and an address of another department, all absent from the file.
        Expected: the 2 addresses of the department are counted missing, their
        still_exists unchanged.
        """
        missing = self._address("04001_a_00001", still_exists=True)
        obsolete = self._address("04001_a_00003", still_exists=False)
        self._address("05001_a_00001")

        result = self._import([ban_row("04001_a_00002")])

        self.assertCounters(result, created_without_ban_id=1, keys_missing_from_file=2)
        missing.refresh_from_db()
        obsolete.refresh_from_db()
        self.assertIs(missing.still_exists, True)
        self.assertIs(obsolete.still_exists, False)

    def test_department_wide_queries_run_under_the_long_timeout(self):
        """
        Input: a session timeout of 12345 ms, an address of the department
        absent from the file and a file of one row.
        Expected: the two queries reading all the addresses of the department
        (truncation check, then missing keys) run under the 1h timeout of
        long_query_timeout, and the session timeout is back after the import.
        """
        self._address("04001_a_00001")
        timeouts = []

        def session_timeout() -> str:
            with connection.cursor() as cursor:
                cursor.execute("SHOW statement_timeout")
                return cursor.fetchone()[0]

        def record_timeout(execute, sql, params, many, context):
            if '"batid_address"' in sql and "LIKE UPPER(" in sql:
                timeouts.append(("COUNT(" in sql, session_timeout()))
            return execute(sql, params, many, context)

        with connection.cursor() as cursor:
            cursor.execute("SET statement_timeout = 12345")

        with connection.execute_wrapper(record_timeout):
            result = self._import([ban_row("04001_a_00002")])

        self.assertCounters(result, created_without_ban_id=1, keys_missing_from_file=1)
        self.assertEqual(timeouts, [(True, "1h"), (False, "1h")])
        self.assertEqual(session_timeout(), "12345ms")

    def test_file_replaced_after_the_checks_is_not_read(self):
        """
        Input: a file of one row (key a, BAN ID 1), replaced on disk by a file of
        another row (key b, BAN ID 2) between the checks and the import, as a
        download of the same department running meanwhile would do.
        Expected: the import reads the checked version: only the address a is
        created, with BAN ID 1.
        """
        path = os.path.join(self.tmp_dir.name, "ban.csv")
        replacement = os.path.join(self.tmp_dir.name, "replacement.csv")
        self._write_ban_file(replacement, [ban_row("04001_b_00001", BAN_ID_2)])

        def replace_file(dpt, rows_count):
            os.replace(replacement, path)

        with patch(
            "batid.services.imports.import_ban._check_file_not_truncated",
            side_effect=replace_file,
        ):
            result = self._import([ban_row("04001_a_00001", BAN_ID_1)])

        self.assertCounters(result, created_with_ban_id=1)
        address = Address.objects.get()
        self.assertEqual(address.cle_interop, "04001_a_00001")
        self.assertEqual(str(address.ban_id), BAN_ID_1)


class PendingComparisonTest(ImportBanIdsTestCase):
    """A successful comparison of #1099 not applied yet by
    update_addresses_from_ban_comparison, or a geocoding not applied yet by
    replace_obsolete_addresses_from_geocoding."""

    def _address_with_comparison(
        self, key: str, ban_id=None, flag=COMPARISON_SUCCESS, details_ban_id=None
    ):
        """An address with pending details: its key, and details_ban_id or else
        its own BAN ID."""
        address = self._address(key, ban_id)
        address.ban_update_flag = flag
        address.ban_update_details = {
            "cle_interop": key,
            "ban_id": details_ban_id or ban_id,
            "street_number": "1",
            "street_rep": None,
            "street": "Impasse de la Treille",
            "city_zipcode": "04510",
            "city_name": "Aiglun",
            "city_insee_code": RELIABLE_INSEE,
            "lon": LON,
            "lat": LAT,
        }
        address.save()
        return address

    def test_superseded_when_key_renamed(self):
        """
        Input: an address (key old, BAN ID 1) with a pending successful
        comparison holding key old; a file (new, BAN ID 1), (old, no BAN ID).
        Expected: the address is renamed new and marked ban_update_done, its
        comparison flag and details are kept; an address is created with key
        old; update_addresses_from_ban_comparison then updates nothing and the
        renamed address keeps key new.
        """
        address = self._address_with_comparison("04001_old_00001", BAN_ID_1)

        result = self._import(
            [ban_row("04001_new_00001", BAN_ID_1), ban_row("04001_old_00001")]
        )

        self.assertCounters(result, key_renamed=1, created_without_ban_id=1)
        address.refresh_from_db()
        self.assertEqual(address.cle_interop, "04001_new_00001")
        self.assertIs(address.ban_update_done, True)
        self.assertEqual(address.ban_update_flag, COMPARISON_SUCCESS)
        self.assertEqual(address.ban_update_details["cle_interop"], "04001_old_00001")
        self.assertTrue(Address.objects.filter(cle_interop="04001_old_00001").exists())

        self.assertEqual(update_addresses_from_ban_comparison(), {"updated": 0})
        address.refresh_from_db()
        self.assertEqual(address.cle_interop, "04001_new_00001")

    def test_superseded_when_found_by_ban_id_and_unchanged(self):
        """
        Input: an address found by its BAN ID, already aligned on the row, with a
        pending successful comparison.
        Expected: unchanged is 1 and the address is marked ban_update_done.
        """
        address = self._address_with_comparison("04001_a_00001", BAN_ID_1)

        result = self._import([ban_row("04001_a_00001", BAN_ID_1)])

        self.assertCounters(result, unchanged=1)
        address.refresh_from_db()
        self.assertIs(address.ban_update_done, True)

    def test_kept_when_not_aligned_by_rule_a(self):
        """
        Input: three addresses with a pending comparison: one found by its BAN ID
        with a failed comparison, one found by its key (rule B, BAN ID set, no
        BAN ID in the comparison), one whose BAN ID row is ambiguous (row key
        held by another address).
        Expected: none is marked ban_update_done.
        """
        failed = self._address_with_comparison(
            "04001_a_00001", BAN_ID_1, flag=COMPARISON_FAILURE
        )
        by_key = self._address_with_comparison("04001_b_00001")
        ambiguous = self._address_with_comparison("04001_c_00001", BAN_ID_3)
        self._address("04001_d_00001")

        result = self._import(
            [
                ban_row("04001_a_00001", BAN_ID_1),
                ban_row("04001_b_00001", BAN_ID_2),
                ban_row("04001_d_00001", BAN_ID_3),
            ]
        )

        self.assertCounters(
            result,
            unchanged=1,
            ban_id_set=1,
            ambiguous=1,
            keys_missing_from_file=1,
        )
        for address in [failed, by_key, ambiguous]:
            address.refresh_from_db()
            self.assertIsNone(address.ban_update_done)

    def test_superseded_when_rule_b_sets_another_ban_id(self):
        """
        Input: an address A (key a, no BAN ID) with a pending comparison holding
        BAN ID 1; a file giving BAN ID 2 to key a and BAN ID 1 to a new key b.
        Expected: A gets BAN ID 2 and is marked ban_update_done; an address b is
        created with BAN ID 1; update_addresses_from_ban_comparison then updates
        nothing, without IntegrityError, and A keeps BAN ID 2.
        """
        address = self._address_with_comparison(
            "04001_a_00001", details_ban_id=BAN_ID_1
        )

        result = self._import(
            [ban_row("04001_a_00001", BAN_ID_2), ban_row("04001_b_00001", BAN_ID_1)]
        )

        self.assertCounters(result, ban_id_set=1, created_with_ban_id=1)
        address.refresh_from_db()
        self.assertEqual(str(address.ban_id), BAN_ID_2)
        self.assertIs(address.ban_update_done, True)
        created = Address.objects.get(cle_interop="04001_b_00001")
        self.assertEqual(str(created.ban_id), BAN_ID_1)

        self.assertEqual(update_addresses_from_ban_comparison(), {"updated": 0})
        address.refresh_from_db()
        self.assertEqual(str(address.ban_id), BAN_ID_2)

    def test_kept_when_rule_b_sets_the_same_ban_id(self):
        """
        Input: an address (no BAN ID, street "Rue Ancienne") with a pending
        comparison holding BAN ID 1 in another spelling (no hyphens, uppercase)
        and the street of the file; a file giving BAN ID 1 to its key.
        Expected: the BAN ID is set and the comparison stays pending;
        update_addresses_from_ban_comparison then updates the address, which
        gets the street and keeps BAN ID 1.
        """
        address = self._address_with_comparison(
            "04001_a_00001", details_ban_id=BAN_ID_1.replace("-", "").upper()
        )
        Address.objects.filter(pk=address.pk).update(street="Rue Ancienne")

        result = self._import([ban_row("04001_a_00001", BAN_ID_1)])

        self.assertCounters(result, ban_id_set=1)
        address.refresh_from_db()
        self.assertIsNone(address.ban_update_done)

        self.assertEqual(update_addresses_from_ban_comparison(), {"updated": 1})
        address.refresh_from_db()
        self.assertEqual(address.street, "Impasse de la Treille")
        self.assertEqual(str(address.ban_id), BAN_ID_1)

    def test_geocoding_superseded_by_rule_a(self):
        """
        Input: an address found by its BAN ID, with a pending successful
        geocoding.
        Expected: the address is marked ban_update_done, so that
        replace_obsolete_addresses_from_geocoding does not handle it.
        """
        address = self._address_with_comparison(
            "04001_a_00001", BAN_ID_1, flag=GEOCODING_SUCCESS
        )

        result = self._import([ban_row("04001_a_00001", BAN_ID_1)])

        self.assertCounters(result, unchanged=1)
        address.refresh_from_db()
        self.assertIs(address.ban_update_done, True)


class WriteTest(ImportBanIdsTestCase):
    def _import_and_get_updates(self, rows: list) -> tuple[dict, list[str]]:
        """Import the rows. Returns the counters and the SET clause of each
        UPDATE query on the addresses."""
        with CaptureQueriesContext(connection) as ctx:
            result = self._import(rows)
        prefix = 'UPDATE "batid_address" SET '
        updates = [
            q["sql"][len(prefix) :].rsplit(" WHERE ", 1)[0]
            for q in ctx.captured_queries
            if q["sql"].startswith(prefix)
        ]
        return result, updates

    def test_only_ban_id_written_when_found_by_key(self):
        """
        Input: an address without BAN ID, found by its key, whose street number
        differs from the row.
        Expected: one UPDATE, writing ban_id and updated_at but no other field;
        the BAN ID is set and updated_at is refreshed.
        """
        address = self._address("04001_a_00001", street_number="2")
        updated_at = address.updated_at

        result, updates = self._import_and_get_updates(
            [ban_row("04001_a_00001", BAN_ID_1)]
        )

        self.assertCounters(result, ban_id_set=1)
        self.assertEqual(len(updates), 1)
        self.assertIn('"ban_id" = ', updates[0])
        self.assertIn('"updated_at" = ', updates[0])
        for field in BAN_ROW_FIELDS:
            self.assertNotIn(f'"{field}" = ', updates[0])
        address.refresh_from_db()
        self.assertEqual(str(address.ban_id), BAN_ID_1)
        self.assertEqual(address.street_number, "2")
        self.assertGreater(address.updated_at, updated_at)

    def test_ban_id_not_written_when_fields_are_updated(self):
        """
        Input: an address found by its BAN ID, whose street differs from the row.
        Expected: one UPDATE, writing the fields of the row and updated_at but
        not ban_id; the street is updated, the BAN ID is kept and updated_at is
        refreshed.
        """
        address = self._address("04001_a_00001", BAN_ID_1, street="Rue Ancienne")
        updated_at = address.updated_at

        result, updates = self._import_and_get_updates(
            [ban_row("04001_a_00001", BAN_ID_1)]
        )

        self.assertCounters(result, fields_updated=1)
        self.assertEqual(len(updates), 1)
        self.assertNotIn('"ban_id" = ', updates[0])
        for field in [*BAN_ROW_FIELDS, "updated_at"]:
            self.assertIn(f'"{field}" = ', updates[0])
        address.refresh_from_db()
        self.assertEqual(address.street, "Impasse de la Treille")
        self.assertEqual(str(address.ban_id), BAN_ID_1)
        self.assertGreater(address.updated_at, updated_at)

    @patch("batid.services.imports.import_ban.BULK_UPDATE_BATCH_SIZE", 2)
    def test_updates_are_split(self):
        """
        Input: 3 addresses whose BAN ID is set by the same batch of rows, with at
        most 2 addresses per UPDATE.
        Expected: 2 UPDATE queries, the 3 BAN IDs are set.
        """
        ban_ids = {
            "04001_a_00001": BAN_ID_1,
            "04001_a_00002": BAN_ID_2,
            "04001_a_00003": BAN_ID_3,
        }
        for key in ban_ids:
            self._address(key)

        result, updates = self._import_and_get_updates(
            [ban_row(key, ban_id) for key, ban_id in ban_ids.items()]
        )

        self.assertCounters(result, ban_id_set=3)
        self.assertEqual(len(updates), 2)
        self.assertEqual(
            {a.cle_interop: str(a.ban_id) for a in Address.objects.all()}, ban_ids
        )


class ImportBanTaskTest(TestCase):
    def test_rejected_department_does_not_raise(self):
        """
        Input: the import_ban task on a department whose BAN file is rejected
        (BanFileTruncatedError, then BanFileDuplicateBanIdError).
        Expected: no exception, so that the next departments of the chain are
        imported; the task returns the department and the rejection reason, and
        sends them in one Tchap alert.
        """
        for error in [
            BanFileTruncatedError("file truncated"),
            BanFileDuplicateBanIdError("duplicate BAN ID"),
        ]:
            with (
                self.subTest(error=type(error).__name__),
                patch("batid.tasks.import_ban_addresses", side_effect=error),
                patch("batid.tasks.notify_tech_or_log") as notify_mock,
            ):
                result = import_ban({"dpt": "04"})

                self.assertEqual(result, {"dpt": "04", "rejected": str(error)})
                notify_mock.assert_called_once_with(
                    level=TchapLevel.ALERT,
                    title="Import des adresses BAN : département rejeté",
                    details=[("Département", "04")],
                    error=str(error),
                )

    @patch("batid.services.tchap.notify_tech", side_effect=Exception("tchap down"))
    @patch(
        "batid.tasks.import_ban_addresses",
        side_effect=BanFileTruncatedError("file truncated"),
    )
    def test_rejected_department_does_not_raise_when_tchap_is_down(
        self, import_mock, notify_mock
    ):
        """
        Input: the import_ban task on a department whose BAN file is rejected,
        while Tchap is down.
        Expected: the alert is attempted once and its failure is logged; the
        import is not retried and the task returns the rejection, so that the
        next departments of the chain are imported.
        """
        with self.assertLogs("batid.services.tchap", level="ERROR"):
            result = import_ban({"dpt": "04"})

        self.assertEqual(result, {"dpt": "04", "rejected": "file truncated"})
        notify_mock.assert_called_once()
        import_mock.assert_called_once()

    @patch("batid.tasks.notify_tech_or_log")
    @patch("batid.tasks.import_ban_addresses", return_value={"dpt": "04"})
    def test_no_alert_when_department_is_imported(self, import_mock, notify_mock):
        """
        Input: the import_ban task on a department whose BAN file is accepted.
        Expected: the counters are returned and no Tchap alert is sent.
        """
        self.assertEqual(import_ban({"dpt": "04"}), {"dpt": "04"})
        notify_mock.assert_not_called()
