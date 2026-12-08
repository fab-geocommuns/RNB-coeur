from unittest import mock
from uuid import UUID

import requests
from batid.exceptions import (
    BANAPIDown,
    BANBadRequest,
    BANCleInteropConflict,
    BANUnknownBanId,
    BANUnknownCleInterop,
    InvalidWGS84Geometry,
    OperationOnInactiveBuilding,
)
from batid.models import Address, Building, City
from batid.models.others import BAN_API_TIMEOUT
from batid.tests.factories.users import ContributorUserFactory
from django.contrib.gis.geos import GEOSGeometry, Point
from django.core.cache import cache
from django.test import TestCase

LOOKUP_URL = "https://plateforme.adresse.data.gouv.fr/lookup/"
ADDRESS_URL = "https://plateforme.adresse.data.gouv.fr/api/address/"

BAN_ID = "ca1fbdc3-cdf6-4365-b25e-b257c8e5b7e6"
OTHER_BAN_ID = "8deabf5c-804a-4041-a5b0-650edc29e5dc"
INSEE_CODE = "75107"


def lookup_data(cle_interop, ban_id=None, insee_code=INSEE_CODE):
    """A /lookup/<cle_interop> answer of the BAN API, in its real format."""
    return {
        "type": "numero",
        "cleInterop": cle_interop,
        "banId": ban_id,
        "numero": 2,
        "suffixe": "B",
        "lon": 2.3106,
        "lat": 48.8526,
        "codePostal": "75007",
        "voie": {"nomVoie": "Avenue de Ségur"},
        "commune": {"nom": "Paris 7e Arrondissement", "code": insee_code},
    }


def address_data(ban_id, cle_interop, is_active=True):
    """An /api/address/<ban_id> answer of the BAN API, in its real format."""
    return {
        "status": "success",
        "response": {
            "id": ban_id,
            "isActive": is_active,
            "meta": {"bal": {"cleInterop": cle_interop}},
        },
    }


def fake_ban(responses: dict):
    """A requests.get side effect answering the URLs of `responses`
    ({url: (status_code, json)}) and 404 for the others."""

    def get(url, *args, **kwargs):
        status_code, data = responses.get(url, (404, {"code": 404}))
        response = mock.Mock()
        response.status_code = status_code
        response.json.return_value = data
        return response

    return get


def create_address(cle_interop, ban_id=None, point=None):
    return Address.objects.create(
        cle_interop=cle_interop,
        source="ban",
        point=point or Point(2.31, 48.85, srid=4326),
        city_insee_code=INSEE_CODE,
        ban_id=ban_id,
    )


@mock.patch("batid.models.others.requests.get")
class FetchOrCreateAddressLocalTest(TestCase):
    """The local addresses matching the key or the BAN ID are returned without
    querying the BAN API."""

    def test_cle_interop_exact_key(self, get_mock):
        """
        Input: key "75107_8909_00002_b", held by a local address.
        Expected: this address is returned, the BAN API is not queried.
        """
        address = create_address("75107_8909_00002_b")

        result = Address.fetch_or_create_from_cle_interop("75107_8909_00002_b")

        self.assertEqual(result, address)
        get_mock.assert_not_called()

    def test_cle_interop_other_case(self, get_mock):
        """
        Input: key "75107_8909_00002_B", a local address holds "75107_8909_00002_b".
        Expected: this address is returned, nothing is created, no BAN query.
        """
        address = create_address("75107_8909_00002_b")

        result = Address.fetch_or_create_from_cle_interop("75107_8909_00002_B")

        self.assertEqual(result, address)
        self.assertEqual(Address.objects.count(), 1)
        get_mock.assert_not_called()

    def test_cle_interop_exact_key_among_case_variants(self, get_mock):
        """
        Input: two local addresses hold "75107_8909_00002_B" (the oldest) and
        "75107_8909_00002_b"; called with each key.
        Expected: the address holding the exact key is returned each time, no
        BAN query.
        """
        upper = create_address("75107_8909_00002_B")
        lower = create_address("75107_8909_00002_b")

        self.assertEqual(
            Address.fetch_or_create_from_cle_interop("75107_8909_00002_b"), lower
        )
        self.assertEqual(
            Address.fetch_or_create_from_cle_interop("75107_8909_00002_B"), upper
        )
        get_mock.assert_not_called()

    def test_cle_interop_held_with_ban_id(self, get_mock):
        """
        Input: key "75107_8909_00002_b", held by a local address with a BAN ID.
        Expected: this address is returned, no BAN query.
        """
        address = create_address("75107_8909_00002_b", ban_id=BAN_ID)

        result = Address.fetch_or_create_from_cle_interop("75107_8909_00002_b")

        self.assertEqual(result, address)
        get_mock.assert_not_called()

    def test_ban_id_held_locally(self, get_mock):
        """
        Input: BAN_ID (as a UUID), held by a local address.
        Expected: this address is returned, no BAN query.
        """
        address = create_address("75107_8909_00002_b", ban_id=BAN_ID)

        result = Address.fetch_or_create_from_ban_id(UUID(BAN_ID))

        self.assertEqual(result, address)
        get_mock.assert_not_called()

    def test_invalid_ban_id(self, get_mock):
        """
        Input: a BAN ID which is not a UUID.
        Expected: BANBadRequest, no BAN query.
        """
        with self.assertRaises(BANBadRequest):
            Address.fetch_or_create_from_ban_id("nope")
        get_mock.assert_not_called()

    def test_add_addresses_dedupes(self, get_mock):
        """
        Input: add_addresses_to_db_if_needed with "75107_8909_00002_b" and
        "75107_8909_00002_B", a local address holds the first one.
        Expected: a single address is returned, no BAN query.
        """
        address = create_address("75107_8909_00002_b")

        result = Address.add_addresses_to_db_if_needed(
            ["75107_8909_00002_b", "75107_8909_00002_B"]
        )

        self.assertEqual(result, [address])
        get_mock.assert_not_called()


@mock.patch("batid.models.others.requests.get")
class FetchOrCreateAddressFromBanTest(TestCase):
    """The missing addresses are fetched from the BAN API and created."""

    def setUp(self):
        cache.clear()
        self.city = City.objects.create(
            code_insee="75056", name="Paris", has_reliable_ban_ids=True
        )

    def test_cle_interop_reliable_city(self, get_mock):
        """
        Input: unknown key, the BAN gives it BAN_ID, the city (Paris district
        75107) has reliable BAN IDs.
        Expected: a single lookup by key; the address is created with BAN_ID and
        returned.
        """
        key = "75107_8909_00002_b"
        get_mock.side_effect = fake_ban(
            {f"{LOOKUP_URL}{key}": (200, lookup_data(key, BAN_ID))}
        )

        result = Address.fetch_or_create_from_cle_interop(key)

        get_mock.assert_called_once_with(f"{LOOKUP_URL}{key}", timeout=BAN_API_TIMEOUT)
        self.assertEqual(result.cle_interop, key)
        self.assertEqual(result.ban_id, UUID(BAN_ID))
        self.assertEqual(result.street, "Avenue de Ségur")
        self.assertEqual(result.city_insee_code, INSEE_CODE)
        self.assertEqual(Address.objects.get(cle_interop=key), result)

    def test_cle_interop_unreliable_city(self, get_mock):
        """
        Input: unknown key, the BAN gives it BAN_ID, the city has unreliable
        BAN IDs.
        Expected: the address is created without BAN ID.
        """
        self.city.has_reliable_ban_ids = False
        self.city.save()
        key = "75107_8909_00002_b"
        get_mock.side_effect = fake_ban(
            {f"{LOOKUP_URL}{key}": (200, lookup_data(key, BAN_ID))}
        )

        result = Address.fetch_or_create_from_cle_interop(key)

        self.assertEqual(result.cle_interop, key)
        self.assertIsNone(result.ban_id)

    def test_cle_interop_unknown_city(self, get_mock):
        """
        Input: unknown key, the BAN gives it BAN_ID, its city is not in the
        City table.
        Expected: the address is created without BAN ID.
        """
        key = "01001_0001_00001"
        get_mock.side_effect = fake_ban(
            {f"{LOOKUP_URL}{key}": (200, lookup_data(key, BAN_ID, "01001"))}
        )

        result = Address.fetch_or_create_from_cle_interop(key)

        self.assertIsNone(result.ban_id)

    def test_cle_interop_ban_id_held_by_another_address(self, get_mock):
        """
        Input: unknown key "75107_8909_00099", the BAN gives it BAN_ID (reliable
        city), BAN_ID held by a local address with key "75107_8909_00002_b".
        Expected: the address holding BAN_ID is returned, nothing is created.
        """
        address = create_address("75107_8909_00002_b", ban_id=BAN_ID)
        key = "75107_8909_00099"
        get_mock.side_effect = fake_ban(
            {f"{LOOKUP_URL}{key}": (200, lookup_data(key, BAN_ID))}
        )

        result = Address.fetch_or_create_from_cle_interop(key)

        self.assertEqual(result, address)
        self.assertEqual(Address.objects.count(), 1)

    def test_cle_interop_unknown_to_ban(self, get_mock):
        """
        Input: unknown key, the BAN lookup answers 404.
        Expected: BANUnknownCleInterop, nothing is created.
        """
        get_mock.side_effect = fake_ban({})

        with self.assertRaises(BANUnknownCleInterop):
            Address.fetch_or_create_from_cle_interop("75107_8909_00002_b")
        self.assertEqual(Address.objects.count(), 0)

    def test_cle_interop_bad_request(self, get_mock):
        """
        Input: unknown key, the BAN lookup answers 400.
        Expected: BANBadRequest, nothing is created.
        """
        key = "75107_8909_00002_b"
        get_mock.side_effect = fake_ban({f"{LOOKUP_URL}{key}": (400, {"code": 400})})

        with self.assertRaises(BANBadRequest):
            Address.fetch_or_create_from_cle_interop(key)
        self.assertEqual(Address.objects.count(), 0)

    def test_ban_id_unknown_locally(self, get_mock):
        """
        Input: BAN_ID unknown locally; the BAN gives it the key
        "75107_8909_00002_b" (reliable city).
        Expected: the BAN ID is resolved by /api/address/, then its key looked
        up; the address is created with the BAN key and BAN_ID, and returned.
        """
        ban_key = "75107_8909_00002_b"
        get_mock.side_effect = fake_ban(
            {
                f"{ADDRESS_URL}{BAN_ID}": (200, address_data(BAN_ID, ban_key)),
                f"{LOOKUP_URL}{ban_key}": (200, lookup_data(ban_key, BAN_ID)),
            }
        )

        result = Address.fetch_or_create_from_ban_id(BAN_ID)

        self.assertEqual(
            [c.args[0] for c in get_mock.call_args_list],
            [f"{ADDRESS_URL}{BAN_ID}", f"{LOOKUP_URL}{ban_key}"],
        )
        self.assertEqual(result.cle_interop, ban_key)
        self.assertEqual(result.ban_id, UUID(BAN_ID))

    def test_ban_id_unknown_to_ban(self, get_mock):
        """
        Input: BAN_ID unknown locally; the BAN does not know it (404).
        Expected: BANUnknownBanId after a single /api/address/ query, nothing
        is created.
        """
        get_mock.side_effect = fake_ban({})

        with self.assertRaises(BANUnknownBanId):
            Address.fetch_or_create_from_ban_id(BAN_ID)

        self.assertEqual(
            [c.args[0] for c in get_mock.call_args_list],
            [f"{ADDRESS_URL}{BAN_ID}"],
        )
        self.assertEqual(Address.objects.count(), 0)

    def test_inactive_ban_id(self, get_mock):
        """
        Input: BAN_ID unknown locally; the BAN gives it as inactive.
        Expected: BANUnknownBanId, the key of the inactive BAN ID is not looked
        up, nothing is created.
        """
        get_mock.side_effect = fake_ban(
            {
                f"{ADDRESS_URL}{BAN_ID}": (
                    200,
                    address_data(BAN_ID, "75107_8909_00001", is_active=False),
                ),
            }
        )

        with self.assertRaises(BANUnknownBanId):
            Address.fetch_or_create_from_ban_id(BAN_ID)

        self.assertNotIn(
            f"{LOOKUP_URL}75107_8909_00001",
            [c.args[0] for c in get_mock.call_args_list],
        )
        self.assertEqual(Address.objects.count(), 0)

    def test_ban_id_without_cle_interop(self, get_mock):
        """
        Input: BAN_ID unknown locally; the BAN knows it, active, but gives it no
        interop key.
        Expected: BANUnknownBanId after a single /api/address/ query, nothing
        is created.
        """
        get_mock.side_effect = fake_ban(
            {f"{ADDRESS_URL}{BAN_ID}": (200, address_data(BAN_ID, None))}
        )

        with self.assertRaises(BANUnknownBanId):
            Address.fetch_or_create_from_ban_id(BAN_ID)

        self.assertEqual(
            [c.args[0] for c in get_mock.call_args_list],
            [f"{ADDRESS_URL}{BAN_ID}"],
        )
        self.assertEqual(Address.objects.count(), 0)

    def test_ban_id_key_lookup_gives_another_ban_id(self, get_mock):
        """
        Input: BAN_ID unknown locally; the BAN gives BAN_ID the key
        "75107_8909_00002_b", but the lookup of this key gives OTHER_BAN_ID (the
        key has been reassigned between both queries).
        Expected: BANUnknownBanId, nothing is created.
        """
        key = "75107_8909_00002_b"
        get_mock.side_effect = fake_ban(
            {
                f"{ADDRESS_URL}{BAN_ID}": (200, address_data(BAN_ID, key)),
                f"{LOOKUP_URL}{key}": (200, lookup_data(key, OTHER_BAN_ID)),
            }
        )

        with self.assertRaises(BANUnknownBanId):
            Address.fetch_or_create_from_ban_id(BAN_ID)
        self.assertEqual(Address.objects.count(), 0)

    def test_ban_id_unreliable_city(self, get_mock):
        """
        Input: BAN_ID unknown locally; the BAN gives it the key
        "75107_8909_00002_b", the city has unreliable BAN IDs. Called twice.
        Expected: the address is created without BAN ID; the second call
        queries the BAN again (the BAN ID is not stored) and returns the same
        address, nothing more is created.
        """
        self.city.has_reliable_ban_ids = False
        self.city.save()
        key = "75107_8909_00002_b"
        get_mock.side_effect = fake_ban(
            {
                f"{ADDRESS_URL}{BAN_ID}": (200, address_data(BAN_ID, key)),
                f"{LOOKUP_URL}{key}": (200, lookup_data(key, BAN_ID)),
            }
        )

        first = Address.fetch_or_create_from_ban_id(BAN_ID)
        second = Address.fetch_or_create_from_ban_id(BAN_ID)

        self.assertEqual(first.cle_interop, key)
        self.assertIsNone(first.ban_id)
        self.assertEqual(second, first)
        self.assertEqual(Address.objects.count(), 1)
        self.assertEqual(get_mock.call_count, 4)

    def test_ban_id_attached_to_address_holding_its_key(self, get_mock):
        """
        Input: BAN_ID unknown locally; a local address holds the key
        "75107_8909_00002_B" without BAN ID, at the point of the BAN address;
        the BAN gives BAN_ID the key "75107_8909_00002_b" (reliable city).
        Called twice.
        Expected: the local address is returned with BAN_ID now stored, nothing
        is created; the second call finds it locally, without BAN query.
        """
        key = "75107_8909_00002_b"
        address = create_address(key.upper(), point=Point(2.3106, 48.8526, srid=4326))
        get_mock.side_effect = fake_ban(
            {
                f"{ADDRESS_URL}{BAN_ID}": (200, address_data(BAN_ID, key)),
                f"{LOOKUP_URL}{key}": (200, lookup_data(key, BAN_ID)),
            }
        )

        result = Address.fetch_or_create_from_ban_id(BAN_ID)

        self.assertEqual(result, address)
        address.refresh_from_db()
        self.assertEqual(address.ban_id, UUID(BAN_ID))
        self.assertEqual(Address.objects.count(), 1)

        get_mock.reset_mock()
        self.assertEqual(Address.fetch_or_create_from_ban_id(BAN_ID), address)
        get_mock.assert_not_called()

    def test_ban_id_not_attached_to_far_address_holding_its_key(self, get_mock):
        """
        Input: BAN_ID unknown locally; a local address holds the key
        "75107_8909_00002_b" without BAN ID, about 1 km away from the BAN
        address and without its fields; the BAN gives BAN_ID this key (reliable
        city).
        Expected: the local address is returned without BAN ID, as the BAN
        import leaves it; nothing is created.
        """
        key = "75107_8909_00002_b"
        address = create_address(key, point=Point(2.3106, 48.8616, srid=4326))
        get_mock.side_effect = fake_ban(
            {
                f"{ADDRESS_URL}{BAN_ID}": (200, address_data(BAN_ID, key)),
                f"{LOOKUP_URL}{key}": (200, lookup_data(key, BAN_ID)),
            }
        )

        result = Address.fetch_or_create_from_ban_id(BAN_ID)

        self.assertEqual(result, address)
        address.refresh_from_db()
        self.assertIsNone(address.ban_id)
        self.assertEqual(Address.objects.count(), 1)

    def test_ban_id_key_held_in_several_cases(self, get_mock):
        """
        Input: BAN_ID unknown locally; two local addresses hold
        "75107_8909_00002_B" (the oldest) and "75107_8909_00002_b", without BAN
        ID, at the point of the BAN address; the BAN gives BAN_ID the key
        "75107_8909_00002_b" (reliable city).
        Expected: the address holding the exact key is returned; neither gets
        BAN_ID (the BAN import leaves such a collision too); nothing is created.
        """
        key = "75107_8909_00002_b"
        ban_point = Point(2.3106, 48.8526, srid=4326)
        upper = create_address(key.upper(), point=ban_point)
        lower = create_address(key, point=ban_point)
        get_mock.side_effect = fake_ban(
            {
                f"{ADDRESS_URL}{BAN_ID}": (200, address_data(BAN_ID, key)),
                f"{LOOKUP_URL}{key}": (200, lookup_data(key, BAN_ID)),
            }
        )

        result = Address.fetch_or_create_from_ban_id(BAN_ID)

        self.assertEqual(result, lower)
        upper.refresh_from_db()
        lower.refresh_from_db()
        self.assertIsNone(upper.ban_id)
        self.assertIsNone(lower.ban_id)
        self.assertEqual(Address.objects.count(), 2)

    def test_key_held_with_vanished_ban_id(self, get_mock):
        """
        Input: BAN_ID unknown locally; a local address holds the key
        "75107_8909_00002_b" (same case, then upper case) with OTHER_BAN_ID, at
        the point of the BAN address; the BAN gives BAN_ID the key
        "75107_8909_00002_b" (reliable city) and does not know OTHER_BAN_ID
        (404, then inactive): the BAN has renewed the BAN ID of the address.
        Expected: in each case the local address is returned with BAN_ID
        replacing OTHER_BAN_ID, its key unchanged, nothing is created; a second
        call finds it locally, without BAN query.
        """
        key = "75107_8909_00002_b"
        ban_point = Point(2.3106, 48.8526, srid=4326)
        old_ban_id_answers = {
            "unknown": (404, {"code": 404}),
            "inactive": (200, address_data(OTHER_BAN_ID, key, is_active=False)),
        }

        for local_key in [key, key.upper()]:
            for old_ban_id_state, old_ban_id_answer in old_ban_id_answers.items():
                with self.subTest(local_key=local_key, old_ban_id=old_ban_id_state):
                    Address.objects.all().delete()
                    address = create_address(
                        local_key, ban_id=OTHER_BAN_ID, point=ban_point
                    )
                    get_mock.reset_mock()
                    get_mock.side_effect = fake_ban(
                        {
                            f"{ADDRESS_URL}{BAN_ID}": (200, address_data(BAN_ID, key)),
                            f"{LOOKUP_URL}{key}": (200, lookup_data(key, BAN_ID)),
                            f"{ADDRESS_URL}{OTHER_BAN_ID}": old_ban_id_answer,
                        }
                    )

                    result = Address.fetch_or_create_from_ban_id(BAN_ID)

                    self.assertEqual(result, address)
                    address.refresh_from_db()
                    self.assertEqual(address.ban_id, UUID(BAN_ID))
                    self.assertEqual(address.cle_interop, local_key)
                    self.assertEqual(Address.objects.count(), 1)

                    get_mock.reset_mock()
                    self.assertEqual(
                        Address.fetch_or_create_from_ban_id(BAN_ID), address
                    )
                    get_mock.assert_not_called()

    def test_key_held_with_ban_id_still_at_ban(self, get_mock):
        """
        Input: BAN_ID unknown locally; a local address holds the key
        "75107_8909_00002_b" with OTHER_BAN_ID, at the point of the BAN address;
        the BAN gives BAN_ID the key "75107_8909_00002_b" (reliable city) and
        still gives OTHER_BAN_ID, active, the key "75107_8909_00003": the local
        address is another BAN address.
        Expected: BANCleInteropConflict, the local address keeps OTHER_BAN_ID,
        nothing is created.
        """
        key = "75107_8909_00002_b"
        address = create_address(
            key, ban_id=OTHER_BAN_ID, point=Point(2.3106, 48.8526, srid=4326)
        )
        get_mock.side_effect = fake_ban(
            {
                f"{ADDRESS_URL}{BAN_ID}": (200, address_data(BAN_ID, key)),
                f"{LOOKUP_URL}{key}": (200, lookup_data(key, BAN_ID)),
                f"{ADDRESS_URL}{OTHER_BAN_ID}": (
                    200,
                    address_data(OTHER_BAN_ID, "75107_8909_00003"),
                ),
            }
        )

        with self.assertRaises(BANCleInteropConflict):
            Address.fetch_or_create_from_ban_id(BAN_ID)

        address.refresh_from_db()
        self.assertEqual(address.ban_id, UUID(OTHER_BAN_ID))
        self.assertEqual(Address.objects.count(), 1)

    def test_key_held_with_another_ban_id_far_away(self, get_mock):
        """
        Input: BAN_ID unknown locally; a local address holds the key
        "75107_8909_00002_b" with OTHER_BAN_ID, about 1 km away from the BAN
        address and without its fields; the BAN gives BAN_ID the key
        "75107_8909_00002_b" (reliable city) and does not know OTHER_BAN_ID.
        Expected: BANCleInteropConflict, the local address keeps OTHER_BAN_ID,
        nothing is created, OTHER_BAN_ID is not queried at the BAN.
        """
        key = "75107_8909_00002_b"
        address = create_address(
            key, ban_id=OTHER_BAN_ID, point=Point(2.3106, 48.8616, srid=4326)
        )
        get_mock.side_effect = fake_ban(
            {
                f"{ADDRESS_URL}{BAN_ID}": (200, address_data(BAN_ID, key)),
                f"{LOOKUP_URL}{key}": (200, lookup_data(key, BAN_ID)),
            }
        )

        with self.assertRaises(BANCleInteropConflict):
            Address.fetch_or_create_from_ban_id(BAN_ID)

        address.refresh_from_db()
        self.assertEqual(address.ban_id, UUID(OTHER_BAN_ID))
        self.assertEqual(Address.objects.count(), 1)
        requested_urls = [call.args[0] for call in get_mock.call_args_list]
        self.assertNotIn(f"{ADDRESS_URL}{OTHER_BAN_ID}", requested_urls)

    def test_ban_api_timeout(self, get_mock):
        """
        Input: unknown key, the BAN lookup times out.
        Expected: BANAPIDown, the request was made with BAN_API_TIMEOUT.
        """
        get_mock.side_effect = requests.Timeout

        with self.assertRaises(BANAPIDown):
            Address.fetch_or_create_from_cle_interop("75107_8909_00002_b")
        get_mock.assert_called_once_with(
            f"{LOOKUP_URL}75107_8909_00002_b", timeout=BAN_API_TIMEOUT
        )

    def test_ban_api_down(self, get_mock):
        """
        Input: unknown BAN_ID, /api/address/ answers 500.
        Expected: BANAPIDown.
        """
        get_mock.side_effect = fake_ban(
            {f"{ADDRESS_URL}{BAN_ID}": (500, {"status": "error"})}
        )

        with self.assertRaises(BANAPIDown):
            Address.fetch_or_create_from_ban_id(BAN_ID)


@mock.patch("batid.models.others.requests.get")
class BuildingAddressesInAnotherCaseTest(TestCase):
    SHAPE = GEOSGeometry(
        "POLYGON((2.3100 48.8500, 2.3102 48.8500, 2.3102 48.8502, "
        "2.3100 48.8502, 2.3100 48.8500))",
        srid=4326,
    )

    def test_update_with_key_in_another_case_is_a_no_op(self, get_mock):
        """
        Input: a validated building linked to "75107_8909_00002_b", updated with
        addresses_cle_interop=["75107_8909_00002_B"] and no other change.
        Expected: nothing happens: same event_id, validated_by kept, no BAN
        query.
        """
        address = create_address("75107_8909_00002_b")
        user = ContributorUserFactory()
        building = Building.create_new(
            user=user,
            event_origin={"source": "test"},
            status="constructed",
            addresses_cle_interop=["75107_8909_00002_b"],
            shape=self.SHAPE,
            ext_ids=[],
            is_valid=True,
        )
        building.refresh_from_db()
        event_id = building.event_id

        building.update(
            user=user,
            event_origin={"source": "test"},
            status=None,
            addresses_cle_interop=["75107_8909_00002_B"],
        )

        building.refresh_from_db()
        self.assertEqual(building.event_id, event_id)
        self.assertEqual(building.validated_by, [user.id])
        self.assertEqual(building.addresses_internal_id, [address.internal_id])
        get_mock.assert_not_called()

    def test_create_new_with_key_in_another_case(self, get_mock):
        """
        Input: Building.create_new with key "75107_8909_00002_B", a local
        address holds "75107_8909_00002_b".
        Expected: the building is linked to this address, nothing is created,
        no BAN query.
        """
        address = create_address("75107_8909_00002_b")
        user = ContributorUserFactory()

        building = Building.create_new(
            user=user,
            event_origin={"source": "test"},
            status="constructed",
            addresses_cle_interop=["75107_8909_00002_B"],
            shape=self.SHAPE,
            ext_ids=[],
        )

        self.assertEqual(building.addresses_internal_id, [address.internal_id])
        self.assertEqual(Address.objects.count(), 1)
        get_mock.assert_not_called()


@mock.patch("batid.models.others.requests.get")
class BuildingUpdateChecksBeforeBanTest(TestCase):
    """Building.update refuses a forbidden update before querying the BAN for
    the addresses unknown locally."""

    SHAPE = GEOSGeometry(
        "POLYGON((2.3100 48.8500, 2.3102 48.8500, 2.3102 48.8502, "
        "2.3100 48.8502, 2.3100 48.8500))",
        srid=4326,
    )

    def _building(self, user):
        create_address("75107_8909_00002_b")
        building = Building.create_new(
            user=user,
            event_origin={"source": "test"},
            status="constructed",
            addresses_cle_interop=["75107_8909_00002_b"],
            shape=self.SHAPE,
            ext_ids=[],
        )
        building.refresh_from_db()
        return building

    def test_inactive_building_with_unknown_key(self, get_mock):
        """
        Input: an inactive building, updated with addresses_cle_interop holding
        "75107_8909_00003", unknown locally.
        Expected: OperationOnInactiveBuilding, no BAN query, no address
        created.
        """
        user = ContributorUserFactory()
        building = self._building(user)
        building.deactivate(user=user, event_origin={"source": "test"})

        with self.assertRaises(OperationOnInactiveBuilding):
            building.update(
                user=user,
                event_origin={"source": "test"},
                status=None,
                addresses_cle_interop=["75107_8909_00002_b", "75107_8909_00003"],
            )

        get_mock.assert_not_called()
        self.assertEqual(Address.objects.count(), 1)

    def test_invalid_shape_with_unknown_key(self, get_mock):
        """
        Input: an active building, updated with an invalid (self-intersecting)
        shape and addresses_cle_interop holding "75107_8909_00003", unknown
        locally.
        Expected: InvalidWGS84Geometry, no BAN query, no address created.
        """
        user = ContributorUserFactory()
        building = self._building(user)
        bowtie = GEOSGeometry(
            "POLYGON((2.3100 48.8500, 2.3102 48.8502, 2.3102 48.8500, "
            "2.3100 48.8502, 2.3100 48.8500))",
            srid=4326,
        )

        with self.assertRaises(InvalidWGS84Geometry):
            building.update(
                user=user,
                event_origin={"source": "test"},
                status=None,
                addresses_cle_interop=["75107_8909_00003"],
                shape=bowtie,
            )

        get_mock.assert_not_called()
        self.assertEqual(Address.objects.count(), 1)

    def test_unknown_key_resolving_to_linked_address_is_a_no_op(self, get_mock):
        """
        Input: a validated building linked to the address "75107_8909_00002_b"
        holding BAN_ID; updated with addresses_cle_interop=["75107_8909_00009"],
        unknown locally, which the BAN gives BAN_ID (reliable city).
        Expected: nothing happens: same event_id, validated_by kept, no address
        created.
        """
        cache.clear()
        City.objects.create(code_insee="75056", name="Paris", has_reliable_ban_ids=True)
        user = ContributorUserFactory()
        address = create_address("75107_8909_00002_b", ban_id=BAN_ID)
        building = Building.create_new(
            user=user,
            event_origin={"source": "test"},
            status="constructed",
            addresses_cle_interop=["75107_8909_00002_b"],
            shape=self.SHAPE,
            ext_ids=[],
            is_valid=True,
        )
        building.refresh_from_db()
        event_id = building.event_id
        get_mock.side_effect = fake_ban(
            {
                f"{LOOKUP_URL}75107_8909_00009": (
                    200,
                    lookup_data("75107_8909_00009", BAN_ID),
                ),
            }
        )

        building.update(
            user=user,
            event_origin={"source": "test"},
            status=None,
            addresses_cle_interop=["75107_8909_00009"],
        )

        building.refresh_from_db()
        self.assertEqual(building.event_id, event_id)
        self.assertEqual(building.validated_by, [user.id])
        self.assertEqual(building.addresses_internal_id, [address.internal_id])
        self.assertEqual(Address.objects.count(), 1)
