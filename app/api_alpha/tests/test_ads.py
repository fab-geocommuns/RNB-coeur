import json
import threading
import time
from typing import Any
from unittest import mock

from api_alpha.endpoints.ads import create_token
from batid.models import (
    ADS,
    ApiKey,
    Building,
    BuildingADS,
    Organization,
    ProConnectIdentity,
    UserProfile,
)
from batid.services.api_keys import hash_key
from batid.services.organization import link_user_to_organization
from batid.tests.factories.users import create_api_key_for
from batid.tests.helpers import (
    create_cenac,
    create_from_geojson_feature,
    create_grenoble,
    create_paris,
    login_with_otp,
)
from batid.utils.auth import make_random_password
from batid.utils.constants import ADS_GROUP_NAME
from django.conf import settings
from django.contrib.auth.models import Group, Permission, User
from django.contrib.contenttypes.models import ContentType
from django.contrib.gis.geos import GEOSGeometry
from django.db import connection
from django.test import TransactionTestCase
from django.urls import reverse
from rest_framework.test import APITestCase


class ADSEnpointsWithBadAuthTest(APITestCase):
    def setUp(self):
        create_paris()
        create_grenoble()

        # Marcel has rights on Grenoble but not on Paris
        user = User.objects.create_user(
            first_name="Marcel", last_name="Grenoble", username="grenoble_master"
        )
        self.client.credentials(HTTP_AUTHORIZATION="Token " + create_api_key_for(user))

        # Add permission
        group, _ = Group.objects.get_or_create(name=ADS_GROUP_NAME)
        user.groups.add(group)
        content_type = ContentType.objects.get_for_model(ADS)
        permissions = Permission.objects.filter(content_type=content_type)
        for permission in permissions:
            group.permissions.add(permission)

        org = Organization.objects.create(name="Test Org", managed_cities=["38185"])
        profile, _ = UserProfile.objects.get_or_create(user=user)
        profile.organization = org
        profile.save(update_fields=["organization"])

        # Create an ADS set in Grenoble (managed)
        create_from_geojson_feature(
            {
                "type": "Feature",
                "properties": {"rnb_id": "GRENOBLEGOGO"},
                "geometry": {
                    "coordinates": [
                        [
                            [5.72657595080662, 45.18656079765091],
                            [5.72657595080662, 45.18627000138551],
                            [5.727143678224422, 45.18627000138551],
                            [5.727143678224422, 45.18656079765091],
                            [5.72657595080662, 45.18656079765091],
                        ]
                    ],
                    "type": "Polygon",
                },
                "id": 0,
            }
        )

        # ADS in Grenoble
        grenoble_ads = ADS.objects.create(
            file_number="ADS-GRENOBLE",
            decided_at="2019-01-01",
        )
        BuildingADS.objects.create(ads=grenoble_ads, rnb_id="GRENOBLEGOGO")

        # Create a building in Paris
        create_from_geojson_feature(
            {
                "type": "Feature",
                "properties": {"rnb_id": "GOPARISPARIS"},
                "geometry": {
                    "coordinates": [
                        [
                            [2.337174593125127, 48.855123481710905],
                            [2.337174593125127, 48.85417864062413],
                            [2.338546762256243, 48.85417864062413],
                            [2.338546762256243, 48.855123481710905],
                            [2.337174593125127, 48.855123481710905],
                        ]
                    ],
                    "type": "Polygon",
                },
            }
        )

        # Create an ADS set in Parisn (unmanaged)
        paris_ads = ADS.objects.create(
            file_number="ADS-TEST-PARIS",
            decided_at="2020-01-01",
        )
        BuildingADS.objects.create(ads=paris_ads, rnb_id="GOPARISPARIS")

    def test_create_ads_point_in_forbidden_city(self):
        # Building is in Paris
        data = {
            "file_number": "ADS-TEST-NEW-BDG",
            "decided_at": "2020-01-01",
            "buildings_operations": [
                {
                    "operation": "build",
                    "shape": {
                        "type": "Point",
                        "coordinates": [2.3552747458487002, 48.86958288638419],
                    },
                }
            ],
        }

        r = self.client.post(
            "/api/alpha/ads/", data=json.dumps(data), content_type="application/json"
        )

        self.assertEqual(r.status_code, 400)

    def test_create_ads_in_no_city(self):
        data = {
            "file_number": "ADS-TEST-NEW-BDG-LONDON",
            "decided_at": "2020-01-01",
            "buildings_operations": [
                {
                    "operation": "build",
                    "shape": {
                        "type": "Point",
                        "coordinates": [
                            -0.1141407918343872,
                            51.51309174920018,
                        ],  # Londres
                    },
                }
            ],
        }

        r = self.client.post(
            "/api/alpha/ads/", data=json.dumps(data), content_type="application/json"
        )

        self.assertEqual(r.status_code, 400)

    def test_create_ads_rnbid_in_forbidden_city(self):

        data = {
            "file_number": "NEW-ADS-TEST",
            "decided_at": "2020-01-01",
            "buildings_operations": [
                {
                    "operation": "build",
                    "rnb_id": "GOPARISPARIS",
                }
            ],
        }

        r = self.client.post(
            "/api/alpha/ads/", data=json.dumps(data), content_type="application/json"
        )

        self.assertEqual(r.status_code, 400)

    def test_update_date_on_ads_forbidden_city(self):

        data = {
            "file_number": "ADS-TEST-PARIS",
            "decided_at": "2022-02-02",
            "buildings_operations": [
                {
                    "operation": "build",
                    "rnb_id": "GOPARISPARIS",
                }
            ],
        }

        r = self.client.put(
            "/api/alpha/ads/ADS-TEST-PARIS/",
            data=json.dumps(data),
            content_type="application/json",
        )

        self.assertEqual(r.status_code, 403)

    def test_update_managed_ads_with_forbidden_city_in_request(self):

        data = {
            "file_number": "ADS-GRENOBLE",
            "decided_at": "2019-01-01",
            "buildings_operations": [
                {
                    "operation": "build",
                    "rnb_id": "GRENOBLEGOGO",
                },
                {
                    "operation": "build",
                    "rnb_id": "GOPARISPARIS",
                },
            ],
        }

        r = self.client.put(
            "/api/alpha/ads/ADS-GRENOBLE/",
            data=json.dumps(data),
            content_type="application/json",
        )

        self.assertEqual(r.status_code, 400)

    def test_view_ads_without_permission(self):
        # The current user's group has all permissions on ADS
        r = self.client.get(
            "/api/alpha/ads/ADS-GRENOBLE/", content_type="application/json"
        )
        self.assertEqual(r.status_code, 200)

        # Remove permission
        permission = Permission.objects.get(codename="view_ads")
        group = Group.objects.get(name=ADS_GROUP_NAME)
        group.permissions.remove(permission)

        r = self.client.get(
            "/api/alpha/ads/ADS-GRENOBLE/", content_type="application/json"
        )
        self.assertEqual(r.status_code, 200)


class ADSEndpointsWithAuthTest(APITestCase):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = None
        self.token = None
        self.superuser = None
        self.token_superuser = None

    def setUp(self):
        self.__insert_data()

    def test_ads_root(self):
        r = self.client.get("/api/alpha/ads/")
        self.assertEqual(r.status_code, 200)

    def test_ads_search_since(self):
        r = self.client.get("/api/alpha/ads/?since=2034-12-01")
        self.assertEqual(r.status_code, 200)

        r_data = r.json()

        expected = {
            "count": 1,
            "next": None,
            "previous": None,
            "results": [
                {
                    "file_number": "ADS-TEST-FUTURE",
                    "decided_at": "2035-01-02",
                    "buildings_operations": [],
                }
            ],
        }
        self.assertDictEqual(r_data, expected)

    def test_ads_search_q(self):
        r = self.client.get("/api/alpha/ads/?q=future")
        self.assertEqual(r.status_code, 200)

        r_data = r.json()
        expected = {
            "count": 1,
            "next": None,
            "previous": None,
            "results": [
                {
                    "file_number": "ADS-TEST-FUTURE",
                    "decided_at": "2035-01-02",
                    "buildings_operations": [],
                }
            ],
        }
        self.assertDictEqual(r_data, expected)

    def test_read_one_ads(self):
        r = self.client.get("/api/alpha/ads/ADS-TEST/")
        self.assertEqual(r.status_code, 200)

        r_data = r.json()

        expected = {
            "file_number": "ADS-TEST",
            "decided_at": "2019-01-01",
            "buildings_operations": [
                {
                    "operation": "build",
                    "rnb_id": "BDGSRNBBIDID",
                    "shape": None,
                }
            ],
        }

        self.assertDictEqual(r_data, expected)

    def test_create_simple_ads(self):
        # This endpoint should not link the building to the ADS

        data = {
            "file_number": "ADS-TEST-2",
            "decided_at": "2019-01-01",
            "buildings_operations": [
                {
                    "operation": "build",
                    "rnb_id": "BDGSRNBBIDID",
                }
            ],
        }

        r = self.client.post(
            "/api/alpha/ads/", data=json.dumps(data), content_type="application/json"
        )

        r_data = r.json()

        self.assertEqual(r.status_code, 201)

        expected = {
            "file_number": "ADS-TEST-2",
            "decided_at": "2019-01-01",
            "buildings_operations": [
                {"operation": "build", "rnb_id": "BDGSRNBBIDID", "shape": None}
            ],
        }
        self.assertDictEqual(r_data, expected)

        # Verify the creator
        ads = ADS.objects.get(file_number="ADS-TEST-2")
        self.assertEqual(ads.creator, self.user)

    def test_create_simple_ads_w_two_null_rnb_id(self):
        # This endpoint should not link the building to the ADS

        data = {
            "file_number": "ADS-TEST-3",
            "decided_at": "2019-01-01",
            "buildings_operations": [
                {
                    "operation": "build",
                    "shape": {
                        "type": "Point",
                        "coordinates": [5.724331358994107, 45.18157371019683],
                    },
                },
                {
                    "operation": "build",
                    "shape": {
                        "type": "Point",
                        "coordinates": [5.824331358994107, 45.28157371019683],
                    },
                },
            ],
        }

        r = self.client.post(
            "/api/alpha/ads/", data=json.dumps(data), content_type="application/json"
        )

        r_data = r.json()

        self.assertEqual(r.status_code, 201)

        expected = {
            "file_number": "ADS-TEST-3",
            "decided_at": "2019-01-01",
            "buildings_operations": [
                {
                    "operation": "build",
                    "rnb_id": None,
                    "shape": {
                        "type": "Point",
                        "coordinates": [5.724331358994107, 45.18157371019683],
                    },
                },
                {
                    "operation": "build",
                    "rnb_id": None,
                    "shape": {
                        "type": "Point",
                        "coordinates": [5.824331358994107, 45.28157371019683],
                    },
                },
            ],
        }
        self.assertDictEqual(r_data, expected)

        # Verify the creator
        ads = ADS.objects.get(file_number="ADS-TEST-3")
        self.assertEqual(ads.creator, self.user)

    def test_new_point_in_grenoble(self):
        data = {
            "file_number": "zef",
            "decided_at": "2023-05-12",
            "buildings_operations": [
                {
                    "shape": {
                        "type": "Point",
                        "coordinates": [5.724331358994107, 45.18157371019683],
                    },
                    "operation": "build",
                }
            ],
        }

        r = self.client.post(
            "/api/alpha/ads/", data=json.dumps(data), content_type="application/json"
        )
        self.assertEqual(r.status_code, 201)

    def test_read_unknown_ads(self):
        r = self.client.get("/api/alpha/ads/ABSENT-ADS/")
        self.assertEqual(r.status_code, 404)

    def test_create_ads_with_dash(self):
        data = {
            "file_number": "ADS-TEST-DASH",
            "decided_at": "2019-01-02",
            "buildings_operations": [
                {"operation": "build", "rnb_id": "BDGS-RNBB-IDID"}
            ],
        }
        r = self.client.post(
            "/api/alpha/ads/", data=json.dumps(data), content_type="application/json"
        )

        r_data = r.json()

        expected = {
            "file_number": "ADS-TEST-DASH",
            "decided_at": "2019-01-02",
            "buildings_operations": [
                {
                    "operation": "build",
                    "rnb_id": "BDGSRNBBIDID",
                    "shape": None,
                }
            ],
        }

        # Assert that the response is correct
        self.assertDictEqual(r_data, expected)
        self.assertEqual(r.status_code, 201)

        # Assert that the data is correctly saved
        r = self.client.get("/api/alpha/ads/ADS-TEST-DASH/")
        r_data = r.json()
        self.assertDictEqual(r_data, expected)

    def test_create_ads(self):
        data = {
            "file_number": "ADS-TEST-2",
            "decided_at": "2019-01-02",
            "buildings_operations": [
                {
                    "operation": "build",
                    "rnb_id": "BDGSRNBBIDID",
                }
            ],
        }
        r = self.client.post(
            "/api/alpha/ads/", data=json.dumps(data), content_type="application/json"
        )

        r_data = r.json()

        expected = {
            "file_number": "ADS-TEST-2",
            "decided_at": "2019-01-02",
            "buildings_operations": [
                {
                    "operation": "build",
                    "rnb_id": "BDGSRNBBIDID",
                    "shape": None,
                }
            ],
        }
        # Assert that the response is correct
        self.assertDictEqual(r_data, expected)
        self.assertEqual(r.status_code, 201)

        # Assert that the data is correctly saved
        r = self.client.get("/api/alpha/ads/ADS-TEST-2/")
        r_data = r.json()
        self.assertDictEqual(r_data, expected)

    def test_create_ads_without_shape_and_rnd_id(self):
        data = {
            "file_number": "ADS-TEST-3",
            "decided_at": "2019-01-02",
            "buildings_operations": [
                {
                    "operation": "build",
                }
            ],
        }
        r = self.client.post(
            "/api/alpha/ads/", data=json.dumps(data), content_type="application/json"
        )

        self.assertEqual(r.status_code, 400)

        r_data = r.json()
        for op in r_data["buildings_operations"]:
            if "non_field_errors" in op:
                self.assertIn(
                    "Soit 'rnb_id' soit 'shape' est requis.", op["non_field_errors"]
                )

    def test_create_ads_with_shape_and_rnd_id(self):
        data = {
            "file_number": "ADS-TEST-3",
            "decided_at": "2019-01-02",
            "buildings_operations": [
                {
                    "operation": "build",
                    "rnb_id": "BDGSRNBBIDID",
                    "shape": {
                        "type": "Point",
                        "coordinates": [5.724331358994107, 45.18157371019683],
                    },
                }
            ],
        }
        r = self.client.post(
            "/api/alpha/ads/", data=json.dumps(data), content_type="application/json"
        )

        self.assertEqual(r.status_code, 400)

        r_data = r.json()
        for op in r_data["buildings_operations"]:
            if "non_field_errors" in op:
                self.assertIn(
                    "Vous ne pouvez pas fournir à la fois un 'rnb_id' et une forme, vous devez supprimer la forme.",
                    op["non_field_errors"],
                )

    def test_ads_create_with_multipolygon(self):
        data = {
            "file_number": "ADS-TEST-NEW-BDG-MP",
            "decided_at": "2019-03-18",
            "buildings_operations": [
                {
                    "operation": "build",
                    "shape": {
                        "coordinates": [
                            [
                                [
                                    [5.736498177543439, 45.18740370893255],
                                    [5.736455101954846, 45.18732521910442],
                                    [5.736581176848205, 45.187335585691784],
                                    [5.736620049940626, 45.187404449402266],
                                    [5.736498177543439, 45.18740370893255],
                                ]
                            ]
                        ],
                        "type": "MultiPolygon",
                    },
                }
            ],
        }
        r = self.client.post(
            "/api/alpha/ads/", data=json.dumps(data), content_type="application/json"
        )

        self.assertEqual(r.status_code, 201)

        r = self.client.get("/api/alpha/ads/ADS-TEST-NEW-BDG-MP/")
        r_data = r.json()

        expected = {
            "file_number": "ADS-TEST-NEW-BDG-MP",
            "decided_at": "2019-03-18",
            "buildings_operations": [
                {
                    "operation": "build",
                    "rnb_id": None,
                    "shape": {
                        "coordinates": [
                            [
                                [
                                    [5.736498177543439, 45.18740370893255],
                                    [5.736455101954846, 45.18732521910442],
                                    [5.736581176848205, 45.187335585691784],
                                    [5.736620049940626, 45.187404449402266],
                                    [5.736498177543439, 45.18740370893255],
                                ]
                            ]
                        ],
                        "type": "MultiPolygon",
                    },
                }
            ],
        }

        self.assertDictEqual(r_data, expected)

    def test_ads_create_with_point(self):
        data = {
            "file_number": "ADS-TEST-NEW-BDG",
            "decided_at": "2019-03-18",
            "buildings_operations": [
                {
                    "operation": "build",
                    "shape": {
                        "type": "Point",
                        "coordinates": [5.717771597834023, 45.17739684209898],
                    },
                }
            ],
        }
        r = self.client.post(
            "/api/alpha/ads/", data=json.dumps(data), content_type="application/json"
        )

        r_data = r.json()

        expected = {
            "file_number": "ADS-TEST-NEW-BDG",
            "decided_at": "2019-03-18",
            "buildings_operations": [
                {
                    "operation": "build",
                    "rnb_id": None,
                    "shape": {
                        "type": "Point",
                        "coordinates": [5.717771597834023, 45.17739684209898],
                    },
                }
            ],
        }

        # Assert that the response is correct
        self.assertDictEqual(r_data, expected)
        self.assertEqual(r.status_code, 201)

        # Assert that the data is correctly saved
        r = self.client.get("/api/alpha/ads/ADS-TEST-NEW-BDG/")
        r_data = r.json()
        self.assertDictEqual(r_data, expected)

    def test_ads_update_with_new_bdg(self):
        data = {
            "file_number": "ADS-TEST-UPDATE",
            "decided_at": "2025-01-02",
            "buildings_operations": [
                {
                    "operation": "build",
                    "rnb_id": "BDGSADSSTWO2",
                }
            ],
        }

        r = self.client.put(
            "/api/alpha/ads/ADS-TEST-UPDATE/",
            data=json.dumps(data),
            content_type="application/json",
        )
        self.assertEqual(r.status_code, 200)

        # Now, verify that the data has been updated
        expected = {
            "file_number": "ADS-TEST-UPDATE",
            "decided_at": "2025-01-02",
            "buildings_operations": [
                {
                    "operation": "build",
                    "rnb_id": "BDGSADSSTWO2",
                    "shape": None,
                }
            ],
        }
        r = self.client.get("/api/alpha/ads/ADS-TEST-UPDATE/")
        r_data = r.json()

        self.assertDictEqual(r_data, expected)

    def test_ads_update_many_buildings(self):
        data = {
            "file_number": "ADS-TEST-UPDATE-MANY-BDG",
            "decided_at": "2025-01-01",
            "buildings_operations": [
                {"operation": "modify", "rnb_id": "BDGSADSSONE1"},
                {
                    "operation": "build",
                    "rnb_id": "BDGSADSSTWO2",
                },
            ],
        }
        r = self.client.put(
            "/api/alpha/ads/ADS-TEST-UPDATE-MANY-BDG/",
            data=json.dumps(data),
            content_type="application/json",
        )
        self.assertEqual(r.status_code, 200)

        r = self.client.get("/api/alpha/ads/ADS-TEST-UPDATE-MANY-BDG/")
        r_data = r.json()

        expected = {
            "file_number": "ADS-TEST-UPDATE-MANY-BDG",
            "decided_at": "2025-01-01",
            "buildings_operations": [
                {"operation": "modify", "rnb_id": "BDGSADSSONE1", "shape": None},
                {"operation": "build", "rnb_id": "BDGSADSSTWO2", "shape": None},
            ],
        }

        self.assertDictEqual(r_data, expected)

    def test_ads_same_bdg_twice(self):
        data = {
            "file_number": "ADS-TEST-BDG-TWICE",
            "decided_at": "2019-01-02",
            "insee_code": "4242",
            "buildings_operations": [
                {
                    "operation": "build",
                    "rnb_id": "BDGSRNBBIDID",
                },
                {
                    "operation": "build",
                    "rnb_id": "BDGSRNBBIDID",
                },
            ],
        }
        r = self.client.post(
            "/api/alpha/ads/", data=json.dumps(data), content_type="application/json"
        )
        self.assertEqual(r.status_code, 400)

        r_data = r.json()

        self.assertIn(
            "Un identifiant RNB ne peut être présent qu'une seule fois dans un ADS.",
            r_data["buildings_operations"],
        )

    def test_ads_wrong_file_number(self):
        data = {
            "file_number": "ADS-TEST",
            "decided_at": "2019-01-02",
            "buildings_operations": [
                {
                    "operation": "build",
                    "rnb_id": "BDGSRNBBIDID",
                },
            ],
        }
        r = self.client.post(
            "/api/alpha/ads/", data=json.dumps(data), content_type="application/json"
        )
        self.assertEqual(r.status_code, 400)

        r_data = r.json()

        self.assertIn("Ce numéro de dossier existe déjà", r_data["file_number"])

    def test_ads_wrong_decided_at(self):
        data = {
            "file_number": "ADS-TEST-DATE",
            "decided_at": "2019-13-01",
            "buildings_operations": [
                {
                    "operation": "build",
                    "rnb_id": "BDGSRNBBIDID",
                },
            ],
        }
        r = self.client.post(
            "/api/alpha/ads/", data=json.dumps(data), content_type="application/json"
        )
        self.assertEqual(r.status_code, 400)

        r_data = r.json()

        self.assertIn(
            "La date n'a pas le bon format. Utilisez un des formats suivants\xa0: YYYY-MM-DD.",
            r_data["decided_at"],
        )

    def test_ads_absent_decided_at(self):
        data = {
            "file_number": "ADS-TEST-DATE",
            "buildings_operations": [
                {
                    "operation": "build",
                    "rnb_id": "BDGSRNBBIDID",
                },
            ],
        }
        r = self.client.post(
            "/api/alpha/ads/", data=json.dumps(data), content_type="application/json"
        )

        self.assertEqual(r.status_code, 400)

        r_data = r.json()

        self.assertIn("Ce champ est obligatoire.", r_data["decided_at"])

    def test_ads_wrong_bdg_rnbid(self):
        data = {
            "file_number": "ADS-TEST-2",
            "decided_at": "2019-01-02",
            "buildings_operations": [
                {
                    "operation": "build",
                    "rnb_id": "BDG-DOES-NOT-EXIST",
                }
            ],
        }
        r = self.client.post(
            "/api/alpha/ads/", data=json.dumps(data), content_type="application/json"
        )
        self.assertEqual(r.status_code, 400)

        r_data = r.json()

        msg_to_check = "L'ID-RNB \"BDGDOESNOTEXIST\" n'existe pas."

        for op in r_data["buildings_operations"]:
            if "rnb_id" in op:
                self.assertIn(msg_to_check, op["rnb_id"])

    def test_ads_wrong_operation(self):
        data = {
            "file_number": "ADS-TEST-2",
            "decided_at": "2019-01-02",
            "buildings_operations": [
                {
                    "operation": "destroy",
                    "rnb_id": "BDGSRNBBIDID",
                },
            ],
        }
        r = self.client.post(
            "/api/alpha/ads/", data=json.dumps(data), content_type="application/json"
        )
        self.assertEqual(r.status_code, 400)

        r_data = r.json()

        msg_to_check = "'destroy' n'est pas une opération valide. Les opérations valides sont : ['build', 'modify', 'demolish']."

        for op in r_data["buildings_operations"]:
            if "operation" in op:
                self.assertIn(msg_to_check, op["operation"])

    def test_ads_wrong_shape(self):
        data = {
            "file_number": "ADS-TEST-2",
            "decided_at": "2019-01-02",
            "buildings_operations": [
                {
                    "operation": "build",
                    "shape": "wrong",
                }
            ],
        }
        r = self.client.post(
            "/api/alpha/ads/", data=json.dumps(data), content_type="application/json"
        )
        self.assertEqual(r.status_code, 400)

        r_data = r.json()

        msg_to_check = "Unable to convert to python object: String input unrecognized as WKT EWKT, and HEXEWKB."

        self.assertIn(msg_to_check, r_data["buildings_operations"][0]["shape"])

    def test_ads_absent_shape_and_rnb_id(self):
        data = {
            "file_number": "ADS-TEST-2",
            "decided_at": "2019-01-02",
            "buildings_operations": [{"operation": "build"}],
        }
        r = self.client.post(
            "/api/alpha/ads/", data=json.dumps(data), content_type="application/json"
        )
        self.assertEqual(r.status_code, 400)

        r_data = r.json()

        msg_to_check = "You must set a RNB ID or a shape for each building operation."

        for op in r_data["buildings_operations"]:
            if "building" in op:
                if "geometry" in op["building"]:
                    self.assertIn(msg_to_check, op["building"]["geometry"])

    def test_ads_invalid_geometry(self):
        data = {
            "file_number": "ADS-TEST-2",
            "decided_at": "2019-01-02",
            "insee_code": "4242",
            "buildings_operations": [
                {
                    "operation": "build",
                    "rnb_id": "new",
                    "shape": {
                        "type": "MultiPolygon",
                        "coordinates": [
                            [
                                [
                                    [5.736498177543439, 45.18740370893255],
                                    [5.736455101954846, 45.18732521910442],
                                    [5.736581176848205, 45.187335585691784],
                                    [5.736620049940626, 45.187404449402266],
                                ]
                            ]
                        ],
                    },
                }
            ],
        }

        r = self.client.post(
            "/api/alpha/ads/", data=json.dumps(data), content_type="application/json"
        )
        r_data = r.json()

        self.assertEqual(r.status_code, 400)
        self.assertIn(
            "Invalid format: string or unicode input unrecognized as GeoJSON, WKT EWKT or HEXEWKB.",
            r_data["buildings_operations"][0]["shape"],
        )

        # ###############
        # Data setup

    def test_ads_delete_yes(self):
        r = self.client.get("/api/alpha/ads/ADS-TEST-DELETE-YES/")
        self.assertEqual(r.status_code, 200)

        r = self.client.delete("/api/alpha/ads/ADS-TEST-DELETE-YES/")
        self.assertEqual(r.status_code, 204)

        r = self.client.get("/api/alpha/ads/ADS-TEST-DELETE-YES/")
        self.assertEqual(r.status_code, 404)

    def test_ads_delete_no(self):
        r = self.client.get("/api/alpha/ads/ADS-TEST-DELETE-NO/")
        self.assertEqual(r.status_code, 200)

        r = self.client.delete("/api/alpha/ads/ADS-TEST-DELETE-NO/")
        self.assertEqual(r.status_code, 403)

        r = self.client.get("/api/alpha/ads/ADS-TEST-DELETE-NO/")
        self.assertEqual(r.status_code, 200)

    def test_ads_create_user_wrong_auth(self):
        data = json.dumps(
            [
                {
                    "username": "johndoe",
                    "email": "test@exemple.fr",
                    "organization_name": "TempOrg",
                    "organization_managed_cities": ["38185"],
                }
            ]
        )

        self.client.credentials()
        r = self.client.post(
            "/api/alpha/ads/token/", data=data, content_type="application/json"
        )
        self.assertEqual(r.status_code, 401)

        self.client.credentials(HTTP_AUTHORIZATION="Token " + self.token)
        r = self.client.post(
            "/api/alpha/ads/token/", data=data, content_type="application/json"
        )
        self.assertEqual(r.status_code, 403)

    def test_create_password(self):
        password = make_random_password(length=15)
        self.assertEqual(len(password), 15)

    def test_ads_create_user_ok(self):
        """
        Input: superuser posts two new users (john_doe, jane_doe) for new org TempOrg on 38185.
        Expected: 200, both users returned with their own email and a token, both in DB with
        the ADS group and an unusable password, TempOrg manages ["38185"], john_doe's token
        can create an ADS.
        """
        username = "john_doe"
        email = "test@exemple.fr"
        organization_name = "TempOrg"
        organization_managed_cities = ["38185"]
        self.client.credentials(HTTP_AUTHORIZATION="Token " + self.token_superuser)
        r = self.client.post(
            "/api/alpha/ads/token/",
            data=json.dumps(
                [
                    {
                        "username": username,
                        "email": email,
                        "organization_name": organization_name,
                        "organization_managed_cities": organization_managed_cities,
                    },
                    {
                        "username": "jane_doe",
                        "email": "jane@exemple.fr",
                        "organization_name": organization_name,
                        "organization_managed_cities": organization_managed_cities,
                    },
                ]
            ),
            content_type="application/json",
        )

        self.assertEqual(r.status_code, 200)
        r_data = r.json()["created_users"]

        def clean_users_in_response(d):
            return {k: v for k, v in d.items() if k not in ["password", "token"]}

        expected = [
            {
                "username": username,
                "organization_name": organization_name,
                "email": email,
            },
            {
                "username": "jane_doe",
                "organization_name": organization_name,
                "email": "jane@exemple.fr",
            },
        ]

        # Check response
        self.assertListEqual(
            [clean_users_in_response(item) for item in r_data], expected
        )
        self.assertIsNotNone(r_data[0]["token"])
        self.assertIsNotNone(r_data[1]["token"])
        self.assertEqual(r.json()["updated_users"], [])

        # Check User in DB
        john = User.objects.get(username=username)
        self.assertEqual(email, john.email)
        self.assertTrue(john.groups.filter(name="ADS").exists())
        self.assertFalse(john.has_usable_password())

        jane = User.objects.get(username="jane_doe")
        self.assertEqual("jane@exemple.fr", jane.email)
        self.assertTrue(jane.groups.filter(name="ADS").exists())
        self.assertFalse(jane.has_usable_password())
        self.assertTrue(
            ApiKey.objects.filter(
                user=jane, digest=hash_key(r_data[1]["token"])
            ).exists()
        )

        # Check Organization in DB
        temp_org = Organization.objects.get(name=organization_name)
        self.assertEqual(organization_managed_cities, temp_org.managed_cities)

        # Check the API key in DB
        token = r_data[0]["token"]
        self.assertTrue(
            ApiKey.objects.filter(user=john, digest=hash_key(token)).exists()
        )

        # Create an ADS with this new user/key
        self.client.credentials(HTTP_AUTHORIZATION="Token " + token)
        data = {
            "file_number": "ADS-TEST-RIGHT-42",
            "decided_at": "2020-03-18",
            "buildings_operations": [
                {
                    "operation": "build",
                    "shape": {
                        "type": "Point",
                        "coordinates": [5.717771597834023, 45.17739684209898],
                    },
                }
            ],
        }
        r = self.client.post(
            "/api/alpha/ads/", data=json.dumps(data), content_type="application/json"
        )

        self.assertEqual(r.status_code, 201)

    def _post_ads_users(self, json_users):
        self.client.credentials(HTTP_AUTHORIZATION="Token " + self.token_superuser)
        return self.client.post(
            "/api/alpha/ads/token/",
            data=json.dumps(json_users),
            content_type="application/json",
        )

    @staticmethod
    def _ads_user(*, username, managed_cities=("38185",)):
        return {
            "username": username,
            "email": f"{username}@exemple.fr",
            "organization_name": "TempOrg",
            "organization_managed_cities": list(managed_cities),
        }

    @staticmethod
    def _existing_account(*, username, email, organization=None, is_active=True):
        user = User.objects.create_user(
            username=username,
            email=email,
            password="a-usable-password",
            is_active=is_active,
        )
        contributors, _ = Group.objects.get_or_create(
            name=settings.CONTRIBUTORS_GROUP_NAME
        )
        user.groups.add(contributors)
        UserProfile.objects.create(user=user, organization=organization)
        return user

    def test_ads_create_user_existing_username(self):
        """
        Input: batch with a new valid user (alice) and an existing one (johndoe).
        Expected: 400 listing johndoe in existing_usernames; nothing written: alice and
        TempOrg do not exist, johndoe gets no new API key and keeps its organization Test Org.
        """
        r = self._post_ads_users(
            [self._ads_user(username="alice"), self._ads_user(username="johndoe")]
        )

        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json(), {"errors": {"existing_usernames": ["johndoe"]}})
        self.assertFalse(User.objects.filter(username="alice").exists())
        self.assertFalse(Organization.objects.filter(name="TempOrg").exists())
        self.assertEqual(ApiKey.objects.filter(user=self.user).count(), 1)
        self.assertEqual(
            UserProfile.objects.get(user=self.user).organization.name, "Test Org"
        )

    def test_ads_create_user_unknown_insee_code(self):
        """
        Input: alice manages ["38185", "99999"], bob manages ["00000"] (99999 and 00000
        are not in City).
        Expected: 400 listing both unknown codes at once, sorted; neither user nor TempOrg
        is created.
        """
        r = self._post_ads_users(
            [
                self._ads_user(username="alice", managed_cities=["38185", "99999"]),
                self._ads_user(username="bob", managed_cities=["00000"]),
            ]
        )

        self.assertEqual(r.status_code, 400)
        self.assertEqual(
            r.json(), {"errors": {"unknown_insee_codes": ["00000", "99999"]}}
        )
        self.assertFalse(User.objects.filter(username__in=["alice", "bob"]).exists())
        self.assertFalse(Organization.objects.filter(name="TempOrg").exists())

    def test_ads_create_user_int_insee_code(self):
        """
        Input: INSEE codes sent as JSON integers: alice manages [38185] (in City), then
        bob manages [99999, "00000"] (int and string, neither in City).
        Expected: alice gets 200 and TempOrg stores ["38185"]; bob gets 400 listing
        both unknown codes as strings, sorted.
        """
        r = self._post_ads_users(
            [self._ads_user(username="alice", managed_cities=[38185])]
        )

        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            Organization.objects.get(name="TempOrg").managed_cities, ["38185"]
        )

        r = self._post_ads_users(
            [self._ads_user(username="bob", managed_cities=[99999, "00000"])]
        )

        self.assertEqual(r.status_code, 400)
        self.assertEqual(
            r.json(), {"errors": {"unknown_insee_codes": ["00000", "99999"]}}
        )

    def test_ads_create_user_duplicate_username(self):
        """
        Input: the same valid alice payload twice in one batch.
        Expected: 400 listing alice in duplicate_usernames and her email in
        duplicate_emails; alice is not created.
        """
        r = self._post_ads_users(
            [self._ads_user(username="alice"), self._ads_user(username="alice")]
        )

        self.assertEqual(r.status_code, 400)
        self.assertEqual(
            r.json(),
            {
                "errors": {
                    "duplicate_usernames": ["alice"],
                    "duplicate_emails": ["alice@exemple.fr"],
                }
            },
        )
        self.assertFalse(User.objects.filter(username="alice").exists())

    def test_ads_create_user_malformed_email(self):
        """
        Input: batch with alice (valid email) and bob (email "bob@").
        Expected: 400 with an email error on bob's entry only; neither alice nor bob
        is created.
        """
        r = self._post_ads_users(
            [
                self._ads_user(username="alice"),
                {**self._ads_user(username="bob"), "email": "bob@"},
            ]
        )

        self.assertEqual(r.status_code, 400)
        self.assertEqual(
            r.json(),
            {"errors": [{}, {"email": ["Saisissez une adresse e-mail valide."]}]},
        )
        self.assertFalse(User.objects.filter(username__in=["alice", "bob"]).exists())

    def test_ads_create_user_invalid_payload(self):
        """
        Input: a batch whose second entry only has a username, then a JSON object
        instead of a list, then a body that is not valid UTF-8.
        Expected: 400 with the missing fields of the second entry, 400 on the root
        type, then 400 "Invalid JSON"; no user is created.
        """
        r = self._post_ads_users(
            [self._ads_user(username="alice"), {"username": "bob"}]
        )

        self.assertEqual(r.status_code, 400)
        errors = r.json()["errors"]
        self.assertEqual(errors[0], {})
        self.assertEqual(
            set(errors[1]),
            {"email", "organization_name", "organization_managed_cities"},
        )

        r = self._post_ads_users(self._ads_user(username="alice"))

        self.assertEqual(r.status_code, 400)
        self.assertIn("non_field_errors", r.json()["errors"])

        r = self.client.post(
            "/api/alpha/ads/token/", data=b"\xff[]", content_type="application/json"
        )

        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.content, b"Invalid JSON")
        self.assertFalse(User.objects.filter(username__in=["alice", "bob"]).exists())

    def test_ads_create_user_concurrent_creation(self):
        """
        Input: alice and johndoe, as if a concurrent request created johndoe right after
        the batch check (the first check is forced to pass).
        Expected: the insert fails on the unique username, the batch is rolled back and
        the second check answers 400 listing johndoe; alice is not created.
        """
        with mock.patch(
            "api_alpha.endpoints.ads.create_token._batch_errors",
            wraps=create_token._batch_errors,
            side_effect=[{}, mock.DEFAULT],
        ):
            r = self._post_ads_users(
                [self._ads_user(username="alice"), self._ads_user(username="johndoe")]
            )

        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json(), {"errors": {"existing_usernames": ["johndoe"]}})
        self.assertFalse(User.objects.filter(username="alice").exists())

    def test_ads_create_user_concurrent_creation_same_email(self):
        """
        Input: alice (alice@exemple.fr), as if the same batch sent concurrently, or a
        signup, created her account right after the batch check (the check and the first
        lookup by email are forced to see nothing).
        Expected: the insert fails on the unique username, the second check finds no
        error and the batch is retried once: 200, alice in updated_users, not in
        created_users; still a single alice account, now in the ADS group.
        """
        alice = self._existing_account(username="alice", email="alice@exemple.fr")

        with (
            mock.patch(
                "api_alpha.endpoints.ads.create_token._batch_errors",
                wraps=create_token._batch_errors,
                side_effect=[{}, mock.DEFAULT],
            ),
            mock.patch(
                "api_alpha.endpoints.ads.create_token._accounts_by_email",
                wraps=create_token._accounts_by_email,
                side_effect=[{}, mock.DEFAULT],
            ),
        ):
            r = self._post_ads_users([self._ads_user(username="alice")])

        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["created_users"], [])
        self.assertEqual(
            [user["username"] for user in r.json()["updated_users"]], ["alice"]
        )
        self.assertEqual(User.objects.filter(username="alice").count(), 1)
        self.assertTrue(alice.groups.filter(name=ADS_GROUP_NAME).exists())

    def test_ads_token_existing_email_grants_ads(self):
        """
        Input: account marie.agglo (email Marie.Dupont@Agglo.fr, contributor, org "Agglo"
        without codes, as after a ProConnect signup); a superuser posts her email in lower
        case with username "marie.dupont@agglo.fr", org "Ignored Org" and 38185.
        Expected: 200, no created user, marie.agglo in updated_users with her stored email,
        her org, a new API key and 38185 added; no new user nor "Ignored Org"; she is
        in the ADS and contributors groups with her password kept; the new key creates an
        ADS in Grenoble and the key she had before still works.
        """
        agglo = Organization.objects.create(name="Agglo")
        marie = self._existing_account(
            username="marie.agglo", email="Marie.Dupont@Agglo.fr", organization=agglo
        )
        marie_previous_key = create_api_key_for(marie)
        user_count = User.objects.count()

        r = self._post_ads_users(
            [
                {
                    "username": "marie.dupont@agglo.fr",
                    "email": "marie.dupont@agglo.fr",
                    "organization_name": "Ignored Org",
                    "organization_managed_cities": ["38185"],
                }
            ]
        )

        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            r.json(),
            {
                "created_users": [],
                "updated_users": [
                    {
                        "username": "marie.agglo",
                        # create_user lowercases the domain only.
                        "email": "Marie.Dupont@agglo.fr",
                        "organization_name": "Agglo",
                        "token": mock.ANY,
                        "added_managed_cities": ["38185"],
                    }
                ],
            },
        )
        marie_token = r.json()["updated_users"][0]["token"]
        self.assertNotEqual(marie_token, marie_previous_key)
        self.assertEqual(User.objects.count(), user_count)
        self.assertFalse(User.objects.filter(username="marie.dupont@agglo.fr").exists())
        self.assertFalse(Organization.objects.filter(name="Ignored Org").exists())
        marie.refresh_from_db()
        self.assertEqual(
            set(marie.groups.values_list("name", flat=True)),
            {ADS_GROUP_NAME, settings.CONTRIBUTORS_GROUP_NAME},
        )
        self.assertTrue(marie.check_password("a-usable-password"))
        agglo.refresh_from_db()
        self.assertEqual(agglo.managed_cities, ["38185"])

        self.client.credentials(HTTP_AUTHORIZATION="Token " + marie_token)
        r = self.client.post(
            "/api/alpha/ads/",
            data=json.dumps(
                {
                    "file_number": "ADS-TEST-EXISTING-ACCOUNT",
                    "decided_at": "2020-03-18",
                    "buildings_operations": [
                        {
                            "operation": "build",
                            "shape": {
                                "type": "Point",
                                "coordinates": [5.717771597834023, 45.17739684209898],
                            },
                        }
                    ],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(r.status_code, 201)

        self.client.credentials(HTTP_AUTHORIZATION="Token " + marie_previous_key)
        self.assertEqual(
            self.client.get("/api/alpha/auth/mfa/status/").status_code, 200
        )

    def test_ads_token_existing_email_adds_cities_union(self):
        """
        Input: account whose org manages ["38185", "33118"]; posts its email with
        ["33118", "75056", "75056"], then the same batch again.
        Expected: first call adds only ["75056"] and the org stores
        ["38185", "33118", "75056"]; second call adds [], org unchanged; each returns a
        new API key, and the first one still works after the second call.
        """
        org = Organization.objects.create(
            name="Agglo", managed_cities=["38185", "33118"]
        )
        account = self._existing_account(
            username="marie.agglo", email="marie@agglo.fr", organization=org
        )
        batch = [
            {
                "username": "marie@agglo.fr",
                "email": "marie@agglo.fr",
                "organization_name": "Agglo",
                "organization_managed_cities": ["33118", "75056", "75056"],
            }
        ]

        first = self._post_ads_users(batch)
        second = self._post_ads_users(batch)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(
            first.json()["updated_users"][0]["added_managed_cities"], ["75056"]
        )
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["updated_users"][0]["added_managed_cities"], [])
        org.refresh_from_db()
        self.assertEqual(org.managed_cities, ["38185", "33118", "75056"])
        first_key = first.json()["updated_users"][0]["token"]
        second_key = second.json()["updated_users"][0]["token"]
        self.assertNotEqual(first_key, second_key)
        self.client.credentials(HTTP_AUTHORIZATION="Token " + first_key)
        self.assertEqual(
            self.client.get("/api/alpha/auth/mfa/status/").status_code, 200
        )

    def test_ads_token_existing_email_without_organization(self):
        """
        Input: one account with a profile but no organization, one account with no
        profile at all; both posted in one batch with org "New Agglo" and 38185.
        Expected: 200, a single "New Agglo" org managing ["38185"], both profiles point to
        it, the first entry reports ["38185"] added, the second [].
        """
        self._existing_account(username="anne", email="anne@agglo.fr")
        paul = User.objects.create_user(username="paul", email="paul@agglo.fr")

        r = self._post_ads_users(
            [
                {
                    "username": "anne@agglo.fr",
                    "email": "anne@agglo.fr",
                    "organization_name": "New Agglo",
                    "organization_managed_cities": ["38185"],
                },
                {
                    "username": "paul@agglo.fr",
                    "email": "paul@agglo.fr",
                    "organization_name": "New Agglo",
                    "organization_managed_cities": ["38185"],
                },
            ]
        )

        self.assertEqual(r.status_code, 200)
        updated = r.json()["updated_users"]
        self.assertEqual(
            [(u["username"], u["organization_name"]) for u in updated],
            [("anne", "New Agglo"), ("paul", "New Agglo")],
        )
        self.assertEqual([u["added_managed_cities"] for u in updated], [["38185"], []])
        new_agglo = Organization.objects.get(name="New Agglo")
        self.assertEqual(new_agglo.managed_cities, ["38185"])
        self.assertEqual(
            set(
                UserProfile.objects.filter(
                    user__username__in=["anne", "paul"]
                ).values_list("organization_id", flat=True)
            ),
            {new_agglo.id},
        )
        self.assertTrue(ApiKey.objects.filter(user=paul).exists())

    def test_ads_token_existing_email_username_of_other_account(self):
        """
        Input: account marie.agglo; an entry with her email but username johndoe
        (another account), then the same entry with her own username.
        Expected: first call 400 listing johndoe in existing_usernames and marie is not
        in the ADS group; second call 200 (her own username is not a conflict).
        """
        marie = self._existing_account(username="marie.agglo", email="marie@agglo.fr")
        entry = {
            "username": "johndoe",
            "email": "marie@agglo.fr",
            "organization_name": "Agglo",
            "organization_managed_cities": ["38185"],
        }

        r = self._post_ads_users([entry])

        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json(), {"errors": {"existing_usernames": ["johndoe"]}})
        self.assertFalse(marie.groups.filter(name=ADS_GROUP_NAME).exists())

        r = self._post_ads_users([{**entry, "username": "marie.agglo"}])

        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["updated_users"][0]["username"], "marie.agglo")

    def test_ads_token_email_errors(self):
        """
        Input: one batch with (a) an email matching two accounts, one of them spelled
        with the Kelvin sign, (b) the email of a deactivated account, (c) a new email
        sent twice in different case, plus a valid known account (marie).
        Expected: 400 with ambiguous_emails, inactive_emails and duplicate_emails (emails
        as sent, sorted); nothing written: no new user, marie not in the ADS group, her
        org codes unchanged.
        """
        self._existing_account(username="kim1", email="kim@agglo.fr")
        # Lowercased to "k" but has no other uppercase: still two accounts for an email
        # unique on UPPER(email).
        self._existing_account(username="kim2", email="\N{KELVIN SIGN}im@agglo.fr")
        self._existing_account(username="gone", email="gone@agglo.fr", is_active=False)
        org = Organization.objects.create(name="Agglo", managed_cities=["33118"])
        marie = self._existing_account(
            username="marie.agglo", email="marie@agglo.fr", organization=org
        )
        user_count = User.objects.count()

        r = self._post_ads_users(
            [
                {**self._ads_user(username="kim"), "email": "kim@agglo.fr"},
                {**self._ads_user(username="gone2"), "email": "gone@agglo.fr"},
                {**self._ads_user(username="new1"), "email": "new@agglo.fr"},
                {**self._ads_user(username="new2"), "email": "New@Agglo.fr"},
                {**self._ads_user(username="marie"), "email": "marie@agglo.fr"},
            ]
        )

        self.assertEqual(r.status_code, 400)
        self.assertEqual(
            r.json(),
            {
                "errors": {
                    "ambiguous_emails": ["kim@agglo.fr"],
                    "inactive_emails": ["gone@agglo.fr"],
                    "duplicate_emails": ["New@Agglo.fr", "new@agglo.fr"],
                }
            },
        )
        self.assertEqual(User.objects.count(), user_count)
        self.assertFalse(marie.groups.filter(name=ADS_GROUP_NAME).exists())
        org.refresh_from_db()
        self.assertEqual(org.managed_cities, ["33118"])

    def test_ads_token_mixed_batch(self):
        """
        Input: one batch with a new user (alice) and a known email (marie, org managing
        ["33118"]); then the same batch plus an unknown INSEE code on marie's entry.
        Expected: first call 200, alice in created_users with an unusable password, marie
        in updated_users with 38185 added; second call 400 unknown_insee_codes and marie's
        org codes unchanged.
        """
        org = Organization.objects.create(name="Agglo", managed_cities=["33118"])
        self._existing_account(
            username="marie.agglo", email="marie@agglo.fr", organization=org
        )
        marie_entry = {**self._ads_user(username="marie"), "email": "marie@agglo.fr"}

        r = self._post_ads_users([self._ads_user(username="alice"), marie_entry])

        self.assertEqual(r.status_code, 200)
        self.assertEqual([u["username"] for u in r.json()["created_users"]], ["alice"])
        self.assertEqual(
            [u["username"] for u in r.json()["updated_users"]], ["marie.agglo"]
        )
        self.assertFalse(User.objects.get(username="alice").has_usable_password())
        org.refresh_from_db()
        self.assertEqual(org.managed_cities, ["33118", "38185"])

        r = self._post_ads_users(
            [
                self._ads_user(username="bob"),
                {**marie_entry, "organization_managed_cities": ["75056", "99999"]},
            ]
        )

        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json(), {"errors": {"unknown_insee_codes": ["99999"]}})
        self.assertFalse(User.objects.filter(username="bob").exists())
        org.refresh_from_db()
        self.assertEqual(org.managed_cities, ["33118", "38185"])

    def test_ads_token_ambiguous_organization_name(self):
        """
        Input: two organizations named "Agglo" and a third "Agglo Sud"; "Agglo" sent by a
        new user alone, then by an account without organization alone, then by an account
        already in "Agglo Sud".
        Expected: 400 listing "Agglo" in ambiguous_organization_names for each of the
        first two batches, nothing written; 200 for the third, the name is not looked up
        for an account that has an organization.
        """
        Organization.objects.create(name="Agglo")
        Organization.objects.create(name="Agglo")
        anne = self._existing_account(username="anne", email="anne@agglo.fr")
        sud = Organization.objects.create(name="Agglo Sud")
        self._existing_account(
            username="marie", email="marie@agglo.fr", organization=sud
        )
        new_user = {**self._ads_user(username="alice"), "organization_name": "Agglo"}
        account_without_organization = {
            **self._ads_user(username="anne"),
            "email": "anne@agglo.fr",
            "organization_name": "Agglo",
        }

        for entry in (new_user, account_without_organization):
            with self.subTest(username=entry["username"]):
                r = self._post_ads_users([entry])

                self.assertEqual(r.status_code, 400)
                self.assertEqual(
                    r.json(), {"errors": {"ambiguous_organization_names": ["Agglo"]}}
                )
        self.assertFalse(User.objects.filter(username="alice").exists())
        self.assertFalse(anne.groups.filter(name=ADS_GROUP_NAME).exists())
        self.assertIsNone(UserProfile.objects.get(user=anne).organization)

        r = self._post_ads_users(
            [
                {
                    **self._ads_user(username="marie"),
                    "email": "marie@agglo.fr",
                    "organization_name": "Agglo",
                }
            ]
        )

        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["updated_users"][0]["organization_name"], "Agglo Sud")

    def test_ads_token_organization_name_made_ambiguous_after_check(self):
        """
        Input: a new user with organization "Agglo" (absent); another path creates two
        "Agglo" organizations right after the batch check.
        Expected: 400 listing "Agglo" in ambiguous_organization_names; alice is not
        created.
        """
        batch_errors = create_token._batch_errors

        def check_then_duplicate(**kwargs):
            errors = batch_errors(**kwargs)
            Organization.objects.create(name="Agglo")
            Organization.objects.create(name="Agglo")
            return errors

        with mock.patch(
            "api_alpha.endpoints.ads.create_token._batch_errors",
            side_effect=check_then_duplicate,
        ):
            r = self._post_ads_users(
                [{**self._ads_user(username="alice"), "organization_name": "Agglo"}]
            )

        self.assertEqual(r.status_code, 400)
        self.assertEqual(
            r.json(), {"errors": {"ambiguous_organization_names": ["Agglo"]}}
        )
        self.assertFalse(User.objects.filter(username="alice").exists())

    def test_ads_token_signup_before_apply_is_checked(self):
        """
        Input: an entry for a new email; a signup creates a deactivated account with this
        email just before the batch is applied, after the request has started.
        Expected: 400 listing the email in inactive_emails; the deactivated account is not
        in the ADS group and has no organization.
        """
        apply_batch = create_token._apply_batch

        def signup_then_apply(ads_users):
            self._existing_account(
                username="alice.signup", email="alice@exemple.fr", is_active=False
            )
            return apply_batch(ads_users)

        with mock.patch(
            "api_alpha.endpoints.ads.create_token._apply_batch",
            side_effect=signup_then_apply,
        ):
            r = self._post_ads_users([self._ads_user(username="alice")])

        self.assertEqual(r.status_code, 400)
        self.assertEqual(
            r.json(), {"errors": {"inactive_emails": ["alice@exemple.fr"]}}
        )
        signup = User.objects.get(username="alice.signup")
        self.assertFalse(signup.groups.filter(name=ADS_GROUP_NAME).exists())
        self.assertIsNone(UserProfile.objects.get(user=signup).organization)

    def test_ads_token_empty_email_refused(self):
        """
        Input: batch with alice (valid email) and bob (empty email, johndoe's email is
        empty too).
        Expected: 400 with an email error on bob's entry only; neither alice nor bob nor
        TempOrg is created; johndoe keeps his organization Test Org and gets no new API key.
        """
        r = self._post_ads_users(
            [
                self._ads_user(username="alice"),
                {**self._ads_user(username="bob"), "email": ""},
            ]
        )

        self.assertEqual(r.status_code, 400)
        self.assertEqual(
            r.json(),
            {"errors": [{}, {"email": ["Ce champ ne peut être vide."]}]},
        )
        self.assertFalse(User.objects.filter(username__in=["alice", "bob"]).exists())
        self.assertFalse(Organization.objects.filter(name="TempOrg").exists())
        self.assertEqual(ApiKey.objects.filter(user=self.user).count(), 1)
        self.assertEqual(
            UserProfile.objects.get(user=self.user).organization.name, "Test Org"
        )

    # def test_batch_create(self):
    #     data = [
    #         {
    #             "file_number": "ADS-TEST-BATCH-1",
    #             "decided_at": "2019-01-02",
    #             "buildings_operations": [
    #                 {
    #                     "operation": "build",
    #                     "rnb_id": None,
    #                     "shape": {
    #                         "type": "Point",
    #                         "coordinates": [5.718634111400531, 45.183134802624544],
    #                     },
    #                 }
    #             ],
    #         },
    #         {
    #             "file_number": "ADS-TEST-BATCH-2",
    #             "decided_at": "2019-01-02",
    #             "buildings_operations": [
    #                 {
    #                     "operation": "build",
    #                     "rnb_id": None,
    #                     "shape": {
    #                         "type": "Point",
    #                         "coordinates": [5.718254905289841, 45.18335144905792],
    #                     },
    #                 }
    #             ],
    #         },
    #     ]
    #
    #     r = self.client.post(
    #         "/api/alpha/ads/batch/",
    #         data=json.dumps(data),
    #         content_type="application/json",
    #     )
    #
    #     self.assertEqual(r.status_code, 201)
    #
    #     r = self.client.get("/api/alpha/ads/ADS-TEST-BATCH-1/")
    #     self.assertEqual(r.status_code, 200)
    #
    #     r = self.client.get("/api/alpha/ads/ADS-TEST-BATCH-2/")
    #     self.assertEqual(r.status_code, 200)

    # def test_batch_update(self):
    #     existing = ADS.objects.get(file_number="BATCH-UPDATE").id
    #
    #     data = [
    #         {
    #             "file_number": "BATCH-UPDATE",
    #             "decided_at": "2019-01-02",
    #             "buildings_operations": [
    #                 {
    #                     "operation": "build",
    #                     "rnb_id": "BDGSRNBBIDID",
    #                 }
    #             ],
    #         },
    #         {
    #             "file_number": "BATCH-UP-NEW",
    #             "decided_at": "2019-01-02",
    #             "buildings_operations": [
    #                 {
    #                     "operation": "build",
    #                     "rnb_id": "BDGSADSSONE1",
    #                 }
    #             ],
    #         },
    #     ]
    #
    #     r = self.client.post(
    #         "/api/alpha/ads/batch/",
    #         data=json.dumps(data),
    #         content_type="application/json",
    #     )
    #
    #     # We check there is still the same id
    #     kept_id = ADS.objects.get(file_number="BATCH-UPDATE").id
    #
    #     r = self.client.get("/api/alpha/ads/BATCH-UPDATE/")
    #     self.assertEqual(r.status_code, 200)
    #     data = r.json()
    #     self.assertEqual("2019-01-02", data["decided_at"])
    #
    #     self.assertEqual(existing, kept_id)

    # def test_empty_batch(self):
    #     data = []
    #     r = self.client.post(
    #         "/api/alpha/ads/batch/",
    #         data=json.dumps(data),
    #         content_type="application/json",
    #     )
    #
    #     self.assertEqual(r.status_code, 400)

    def __insert_data(self):
        # ############
        # Cities
        grenoble = create_grenoble()
        create_paris()
        cenac = create_cenac()

        # ############
        # Building
        coords = {
            "coordinates": [
                [
                    [
                        [5.717918517856731, 45.178820091145724],
                        [5.718008279271032, 45.17865980057857],
                        [5.7184092135875915, 45.17866401875747],
                        [5.7184451181529425, 45.17884961830637],
                        [5.717924501950705, 45.17893819969589],
                        [5.717918517856731, 45.178820091145724],
                    ]
                ]
            ],
            "type": "MultiPolygon",
        }
        geom = GEOSGeometry(json.dumps(coords), srid=4326)

        # # Grenoble
        b = Building.objects.create(
            rnb_id="BDGSRNBBIDID",
            shape=geom,
            point=geom.point_on_surface,
        )

        bdg_ads_one = Building.objects.create(
            rnb_id="BDGSADSSONE1",
            shape=geom,
            point=geom.point_on_surface,
        )
        bdg_ads_two = Building.objects.create(
            rnb_id="BDGSADSSTWO2",
            shape=geom,
            point=geom.point_on_surface,
        )

        # Create a building in Paris
        create_from_geojson_feature(
            {
                "type": "Feature",
                "properties": {"rnb_id": "GOPARISPARIS"},
                "geometry": {
                    "coordinates": [
                        [
                            [2.337174593125127, 48.855123481710905],
                            [2.337174593125127, 48.85417864062413],
                            [2.338546762256243, 48.85417864062413],
                            [2.338546762256243, 48.855123481710905],
                            [2.337174593125127, 48.855123481710905],
                        ]
                    ],
                    "type": "Polygon",
                },
            }
        )

        # ############
        # ADS
        ads = ADS.objects.create(file_number="BATCH-UPDATE", decided_at="2019-01-01")
        BuildingADS.objects.create(rnb_id="BDGSRNBBIDID", ads=ads, operation="build")

        ads = ADS.objects.create(file_number="MODIFY-GUESS", decided_at="2019-01-01")
        BuildingADS.objects.create(rnb_id="BDGSRNBBIDID", ads=ads, operation="build")

        ads = ADS.objects.create(file_number="ADS-TEST", decided_at="2019-01-01")
        BuildingADS.objects.create(rnb_id="BDGSRNBBIDID", ads=ads, operation="build")

        ADS.objects.create(file_number="ADS-TEST-FUTURE", decided_at="2035-01-02")

        ads = ADS.objects.create(
            file_number="ADS-TEST-UPDATE",
            decided_at="2025-01-01",
        )
        BuildingADS.objects.create(rnb_id="BDGSRNBBIDID", ads=ads, operation="build")

        ADS.objects.create(
            file_number="ADS-TEST-UPDATE-BDG",
            decided_at="2025-01-01",
        )

        ads = ADS.objects.create(
            file_number="ADS-TEST-DELETE-YES",
            decided_at="2025-01-01",
        )
        BuildingADS.objects.create(
            rnb_id="BDGSRNBBIDID",
            ads=ads,
            operation="build",
            shape=None,
        )

        ads_in_paris = ADS.objects.create(
            file_number="ADS-TEST-DELETE-NO", decided_at="2025-01-01"
        )
        BuildingADS.objects.create(
            rnb_id="GOPARISPARIS", ads=ads_in_paris, operation="build"
        )

        # For many buildings in one ADS (for update and delete test)
        many_bdg_ads = ADS.objects.create(
            file_number="ADS-TEST-UPDATE-MANY-BDG", decided_at="2025-01-01"
        )
        BuildingADS.objects.create(
            rnb_id="BDGSADSSONE1", ads=many_bdg_ads, operation="build"
        )
        BuildingADS.objects.create(
            rnb_id="BDGSADSSTWO2", ads=many_bdg_ads, operation="demolish"
        )

        # User, Org & Token
        self.user = User.objects.create_user(
            first_name="John", last_name="Doe", username="johndoe"
        )
        org = Organization.objects.create(name="Test Org", managed_cities=["38185"])
        profile, _ = UserProfile.objects.get_or_create(user=self.user)
        profile.organization = org
        profile.save(update_fields=["organization"])
        self.token = create_api_key_for(self.user)
        self.client.credentials(HTTP_AUTHORIZATION="Token " + self.token)

        # Add John to a group and add all permissions on ADS to this group
        group, created = Group.objects.get_or_create(name=ADS_GROUP_NAME)
        self.user.groups.add(group)
        self.user.save()
        content_type = ContentType.objects.get_for_model(ADS)
        permissions = Permission.objects.filter(content_type=content_type)
        for permission in permissions:
            group.permissions.add(permission)
        group.save()

        # User, Org & Token for superuser
        self.superuser = User.objects.create_user(
            first_name="Super-John",
            last_name="Doe",
            username="johndoe_superuser",
            email="superuser@ilovepower.fr",
            is_superuser=True,
        )
        profile, _ = UserProfile.objects.get_or_create(user=self.superuser)
        profile.organization = org
        profile.save(update_fields=["organization"])
        self.token_superuser = create_api_key_for(self.superuser)


class ADSEnpointsNoAuthTest(APITestCase):
    def setUp(self) -> None:
        create_grenoble()

        ADS.objects.create(file_number="ADS-TEST-UPDATE-BDG", decided_at="2025-01-01")

        ADS.objects.create(file_number="ADS-TEST-DELETE", decided_at="2025-01-01")

    def test_ads_root(self):
        r = self.client.get("/api/alpha/ads/")
        self.assertEqual(r.status_code, 200)

    def test_ads_detail(self):
        r = self.client.get("/api/alpha/ads/ADS-TEST-UPDATE-BDG/")
        self.assertEqual(r.status_code, 200)

    def test_ads_cant_delete(self):
        r = self.client.delete("/api/alpha/ads/ADS-TEST-DELETE/")

        self.assertEqual(r.status_code, 401)

    # Adblockers are blocking requests where "ads" is in the URL
    # We created a new endpoint to provide the ADS data on the website

    def test_permis_root(self):
        r = self.client.get("/api/alpha/permis/")
        self.assertEqual(r.status_code, 200)

    def test_permis_detail(self):
        r = self.client.get("/api/alpha/permis/ADS-TEST-UPDATE-BDG/")
        self.assertEqual(r.status_code, 200)


class AdsTokenConcurrencyTest(TransactionTestCase):
    def setUp(self):
        # Created by a batch, the group would make the other batch wait on its insert.
        self.ads_group, _ = Group.objects.get_or_create(name=ADS_GROUP_NAME)

    def _race(self, *, pause_before: str, call: int, first, second):
        """Run first until its call-th call of create_token.<pause_before>, then second;
        release first once second waits on a lock held by first or is over, or after 10 s.
        Return each thread's result or exception, and whether second waited on first."""
        paused = threading.Event()
        release = threading.Event()
        pids: dict[str, int] = {}
        outcomes: dict[str, Any] = {}
        calls = 0
        real = getattr(create_token, pause_before)

        def pausing(*args, **kwargs):
            nonlocal calls
            if threading.current_thread().name == "first":
                calls += 1
                if calls == call:
                    paused.set()
                    release.wait(10)
            return real(*args, **kwargs)

        def run(work):
            name = threading.current_thread().name
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    pids[name] = cursor.fetchone()[0]
                outcomes[name] = work()
            except Exception as error:
                outcomes[name] = error
            finally:
                connection.close()

        def second_waits_on_first() -> bool:
            if "second" not in pids:
                return False
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT %s = ANY(pg_blocking_pids(%s))",
                    [pids["first"], pids["second"]],
                )
                return cursor.fetchone()[0]

        first_thread = threading.Thread(target=run, args=(first,), name="first")
        second_thread = threading.Thread(target=run, args=(second,), name="second")
        waited = False
        with mock.patch(
            f"api_alpha.endpoints.ads.create_token.{pause_before}",
            side_effect=pausing,
        ):
            try:
                first_thread.start()
                if paused.wait(10):
                    second_thread.start()
                    deadline = time.monotonic() + 10
                    while (
                        not waited
                        and second_thread.is_alive()
                        and time.monotonic() < deadline
                    ):
                        waited = second_waits_on_first()
                        time.sleep(0.05)
            finally:
                release.set()
                first_thread.join(10)
                if second_thread.ident is not None:
                    second_thread.join(10)
        return outcomes, waited

    @staticmethod
    def _entry(*, username, email, organization_name):
        return {
            "username": username,
            "email": email,
            "organization_name": organization_name,
            "organization_managed_cities": [],
        }

    @staticmethod
    def _account(*, username, organization=None):
        user = User.objects.create_user(username=username, email=f"{username}@agglo.fr")
        UserProfile.objects.create(user=user, organization=organization)
        return user

    def test_concurrent_grants_to_account_without_organization(self):
        """
        Input: an account already in the ADS group, without organization; two batches
        grant it ADS at once, with "Org first" and "Org second"; the first is paused
        inside its transaction until the second waits on it.
        Expected: the second waits on the first; both responses and the stored profile
        name "Org first".
        """
        marie = self._account(username="marie")
        marie.groups.add(self.ads_group)

        def grant(organization_name):
            return lambda: create_token._apply_batch(
                [
                    self._entry(
                        username="marie",
                        email="marie@agglo.fr",
                        organization_name=organization_name,
                    )
                ]
            )

        outcomes, waited = self._race(
            pause_before="_add_managed_cities",
            call=1,
            first=grant("Org first"),
            second=grant("Org second"),
        )

        self.assertTrue(waited)
        announced = {
            name: outcome[1][0]["organization_name"]
            for name, outcome in outcomes.items()
        }
        self.assertEqual(announced, {"first": "Org first", "second": "Org first"})
        self.assertEqual(
            UserProfile.objects.get(user=marie).organization.name, "Org first"
        )

    def test_concurrent_batches_on_crossed_organizations(self):
        """
        Input: accounts a and d in organization X, b and c in organization Y; batch
        [a, b] and batch [c, d] at once, the first paused after extending X.
        Expected: the second waits on the first; both batches succeed (no deadlock).
        """
        x = Organization.objects.create(name="X")
        y = Organization.objects.create(name="Y")
        for username, organization in (("a", x), ("b", y), ("c", y), ("d", x)):
            self._account(username=username, organization=organization)

        outcomes, waited = self._race(
            pause_before="_add_managed_cities",
            call=2,
            first=self._grant("a", "b"),
            second=self._grant("c", "d"),
        )

        self.assertTrue(waited)
        for name in ("first", "second"):
            self.assertIsInstance(outcomes[name], tuple, outcomes[name])

    def test_concurrent_creations_same_email_and_organization(self):
        """
        Input: a batch creating alice@exemple.fr (organization "Agglo") then zed, paused
        before zed; meanwhile a batch creating Alice@Exemple.fr as alice2, also "Agglo".
        Expected: the second waits on the first, then grants ADS to the account the first
        created: a single account for this email and a single "Agglo" organization.
        """
        outcomes, waited = self._race(
            pause_before="_create_ads_user",
            call=2,
            first=lambda: create_token._apply_batch(
                [
                    self._entry(
                        username="alice",
                        email="alice@exemple.fr",
                        organization_name="Agglo",
                    ),
                    self._entry(
                        username="zed", email="zed@exemple.fr", organization_name="Z"
                    ),
                ]
            ),
            second=lambda: create_token._apply_batch(
                [
                    self._entry(
                        username="alice2",
                        email="Alice@Exemple.fr",
                        organization_name="Agglo",
                    )
                ]
            ),
        )

        self.assertTrue(waited)
        self.assertEqual(
            [user["username"] for user in outcomes["second"][1]], ["alice"]
        )
        self.assertEqual(
            User.objects.filter(email__iexact="alice@exemple.fr").count(), 1
        )
        self.assertEqual(Organization.objects.filter(name="Agglo").count(), 1)

    def _grant(self, *usernames):
        """Batch granting ADS to these accounts, in this order."""
        return lambda: create_token._apply_batch(
            [
                self._entry(
                    username=username,
                    email=f"{username}@agglo.fr",
                    organization_name="Ignored",
                )
                for username in usernames
            ]
        )

    def _login_to_django_admin(self):
        superuser = User.objects.create_superuser(
            username="root", email="root@rnb.fr", password="pw"
        )
        login_with_otp(client=self.client, user=superuser)

    def test_organization_merged_during_grant(self):
        """
        Input: marie in organization Y, paul in X; a batch grants ADS to both and is
        paused before paul; meanwhile X is merged into Y in Django Admin.
        Expected: the merge waits on the batch, then both succeed (no deadlock): the batch
        reports X for paul, the merge moves paul to Y and deletes X.
        """
        x = Organization.objects.create(name="X")
        y = Organization.objects.create(name="Y")
        self._account(username="marie", organization=y)
        paul = self._account(username="paul", organization=x)
        self._login_to_django_admin()

        outcomes, waited = self._race(
            pause_before="_grant_ads_to_account",
            call=2,
            first=self._grant("marie", "paul"),
            second=lambda: self.client.post(
                reverse("admin:batid_organization_merge", args=[y.pk]),
                {"absorbed": x.pk, "confirm": "1", "name": "Y"},
            ).status_code,
        )

        self.assertTrue(waited)
        self.assertIsInstance(outcomes["first"], tuple, outcomes["first"])
        self.assertEqual(outcomes["first"][1][1]["organization_name"], "X")
        self.assertEqual(outcomes["second"], 302)
        self.assertEqual(UserProfile.objects.get(user=paul).organization, y)
        self.assertFalse(Organization.objects.filter(pk=x.pk).exists())

    def test_django_admin_writes_during_grant(self):
        """
        Input: marie and paul, created in this order, each in an organization; a batch
        grants ADS to paul then marie and is paused before marie; meanwhile Django Admin
        saves marie's organization with their email domain, deletes both organizations
        from the list, or deletes marie.
        Expected: each write waits on the batch, then both succeed (no deadlock).
        """
        self._login_to_django_admin()

        def save(marie):
            organization = marie.profile.organization
            return (
                reverse("admin:batid_organization_change", args=[organization.pk]),
                {"name": organization.name, "email_domain": "agglo.fr"},
            )

        def delete_from_list(marie):
            return (
                reverse("admin:batid_organization_changelist"),
                {
                    "action": "delete_selected",
                    "_selected_action": list(
                        Organization.objects.values_list("pk", flat=True)
                    ),
                    "post": "yes",
                },
            )

        def delete_account(marie):
            return reverse("admin:auth_user_delete", args=[marie.pk]), {"post": "yes"}

        for write in (save, delete_from_list, delete_account):
            with self.subTest(write=write.__name__):
                User.objects.filter(email__endswith="@agglo.fr").delete()
                Organization.objects.all().delete()
                x, y = [Organization.objects.create(name=name) for name in "XY"]
                marie = self._account(username="marie", organization=x)
                self._account(username="paul", organization=y)
                url, data = write(marie)

                outcomes, waited = self._race(
                    pause_before="_grant_ads_to_account",
                    call=2,
                    first=self._grant("paul", "marie"),
                    second=lambda: self.client.post(url, data).status_code,
                )

                self.assertTrue(waited)
                self.assertIsInstance(outcomes["first"], tuple, outcomes["first"])
                self.assertEqual(outcomes["second"], 302)

    def _proconnect_account(self, *, username, organization, siren):
        """Account of this organization whose next ProConnect login links it to this SIREN."""
        user = self._account(username=username, organization=organization)
        ProConnectIdentity.objects.create(
            user=user, sub=username, siret=f"{siren}00013"
        )
        return user

    def test_proconnect_relink_of_account_being_granted(self):
        """
        Input: marie in organization X, whose ProConnect SIREN is the one of Y; a batch
        grants her ADS and is paused before extending X; meanwhile she logs in.
        Expected: the relink waits on the batch, which reports X; she ends in Y.
        """
        x = Organization.objects.create(name="X")
        y = Organization.objects.create(
            name="Y", siren="130025265", email_domain="y.fr"
        )
        marie = self._proconnect_account(
            username="marie", organization=x, siren="130025265"
        )

        outcomes, waited = self._race(
            pause_before="_add_managed_cities",
            call=1,
            first=self._grant("marie"),
            second=lambda: link_user_to_organization(marie),
        )

        self.assertTrue(waited)
        self.assertIsInstance(outcomes["first"], tuple, outcomes["first"])
        self.assertEqual(outcomes["first"][1][0]["organization_name"], "X")
        self.assertIsNone(outcomes["second"])
        self.assertEqual(UserProfile.objects.get(user=marie).organization, y)

    def test_proconnect_relink_to_organization_being_extended(self):
        """
        Input: paul in organization Y, marie in X, whose ProConnect SIREN is the one of Y;
        a batch grants ADS to paul then marie and is paused before marie, Y locked;
        meanwhile marie logs in.
        Expected: the relink to Y does not wait on the batch, and both succeed (no
        deadlock); the batch reports Y for marie.
        """
        x = Organization.objects.create(name="X")
        y = Organization.objects.create(
            name="Y", siren="130025265", email_domain="y.fr"
        )
        self._account(username="paul", organization=y)
        marie = self._proconnect_account(
            username="marie", organization=x, siren="130025265"
        )

        outcomes, waited = self._race(
            pause_before="_grant_ads_to_account",
            call=2,
            first=self._grant("paul", "marie"),
            second=lambda: link_user_to_organization(marie),
        )

        self.assertFalse(waited)
        self.assertIsInstance(outcomes["first"], tuple, outcomes["first"])
        self.assertEqual(outcomes["first"][1][1]["organization_name"], "Y")
        self.assertIsNone(outcomes["second"])

    def test_account_deactivated_after_check(self):
        """
        Input: an account read by a batch paused before its checks; meanwhile the account
        is deactivated.
        Expected: the deactivation waits on the batch, which grants ADS to an account still
        active.
        """
        marie = self._account(username="marie")

        outcomes, waited = self._race(
            pause_before="_batch_errors",
            call=1,
            first=self._grant("marie"),
            second=lambda: User.objects.filter(pk=marie.pk).update(is_active=False),
        )

        self.assertTrue(waited)
        self.assertIsInstance(outcomes["first"], tuple, outcomes["first"])
        self.assertEqual(outcomes["second"], 1)
