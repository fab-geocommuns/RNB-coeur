import json
from unittest.mock import patch

from api_alpha.serializers.serializers import ListBuildingQuerySerializer
from batid.list_bdg import filter_bdgs_by_address
from batid.models import Address, Building, Organization, Plot, User, UserProfile
from batid.tests.helpers import create_bdg, create_grenoble
from django.contrib.gis.geos import GEOSGeometry
from django.db import connection
from rest_framework.authtoken.models import Token
from rest_framework.test import APITestCase


class BuildingsEndpointsTest(APITestCase):
    def setUp(self) -> None:

        self.user = User.objects.create_user(username="user")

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

        b = Building.objects.create(
            rnb_id="BDGSRNBBIDID",
            shape=geom,
            point=geom.point_on_surface,
            status="constructed",
        )
        b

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

        b = Building.objects.create(
            rnb_id="BDGPROJ",
            shape=geom,
            point=geom.point_on_surface,
            status="demolished",
        )

        # Check buildings in a city
        create_grenoble()
        bdg = create_bdg(
            "INGRENOBLEGO",
            [
                [5.721187072129851, 45.18439363812283],
                [5.721094925229238, 45.184330511384644],
                [5.721122483180295, 45.184274061453465],
                [5.721241326846666, 45.18428316628476],
                [5.721244771590875, 45.184325048490564],
                [5.7212697459849835, 45.18433718825423],
                [5.721187072129851, 45.18439363812283],
            ],
        )
        bdg.validated_by = [self.user.id]
        bdg.save(update_fields=["validated_by"])

    def test_bdg_in_bbox(self):

        r = self.client.get(
            "/api/alpha/buildings/?bbox=5.7211808330356,45.18355043319679,5.722614035153486,45.18468473541278"
        )
        self.assertEqual(r.status_code, 200)

        expected = {
            "previous": None,
            "next": None,
            "results": [
                {
                    "addresses": [],
                    "ext_ids": None,
                    "status": "constructed",
                    "point": {
                        "coordinates": [5.721181338205954, 45.18433384981944],
                        "type": "Point",
                    },
                    "shape": {
                        "type": "MultiPolygon",
                        "coordinates": [
                            [
                                [
                                    [5.721187072129851, 45.18439363812283],
                                    [5.721094925229238, 45.184330511384644],
                                    [5.721122483180295, 45.184274061453465],
                                    [5.721241326846666, 45.18428316628476],
                                    [5.721244771590875, 45.184325048490564],
                                    [5.721269745984984, 45.18433718825423],
                                    [5.721187072129851, 45.18439363812283],
                                ]
                            ]
                        ],
                    },
                    "rnb_id": "INGRENOBLEGO",
                    "is_active": True,
                    "validated_by": [
                        {
                            "id": self.user.id,
                            "username": "user",
                            "organization_name": None,
                            "organization_short_name": None,
                        }
                    ],
                }
            ],
        }

        data = r.json()

        self.assertEqual(len(data["results"]), 1)
        self.assertDictEqual(data, expected)

    def test_bdg_in_bbox_with_negative_lon(self):
        r = self.client.get("/api/alpha/buildings/?bbox=-1.0,45.845782,-0.5,46.0")
        self.assertEqual(r.status_code, 200)

    def test_bdg_in_bbox_invalid_lat(self):
        r = self.client.get("/api/alpha/buildings/?bbox=-1.0,45.845782,-0.5,coucou")
        self.assertEqual(r.status_code, 400)

    def test_bdg_in_bbox_too_big(self):
        r = self.client.get(
            "/api/alpha/buildings/?bbox=5.7211808330356,45.18355043319679,8.722614035153486,47.18468473541278"
        )
        self.assertEqual(r.status_code, 400)
        data = r.json()
        self.assertDictEqual(
            data,
            {
                "bbox": [
                    "La bbox est trop grande, (max_lon - min_lon) * (max_lat - min_lat) doit être inférieur à 4. Si vous avez besoin de bbox plus grandes, merci de nous contacter."
                ]
            },
        )

    def test_bdg_in_bbox_obsolote(self):

        # This test uses the legacy "bb" parameter which is now marked as obsolete in the API documentation

        r = self.client.get(
            "/api/alpha/buildings/?bb=45.18468473541278,5.7211808330356,45.18355043319679,5.722614035153486"
        )
        self.assertEqual(r.status_code, 200)

        expected = {
            "previous": None,
            "next": None,
            "results": [
                {
                    "addresses": [],
                    "ext_ids": None,
                    "status": "constructed",
                    "point": {
                        "coordinates": [5.721181338205954, 45.18433384981944],
                        "type": "Point",
                    },
                    "shape": {
                        "type": "MultiPolygon",
                        "coordinates": [
                            [
                                [
                                    [5.721187072129851, 45.18439363812283],
                                    [5.721094925229238, 45.184330511384644],
                                    [5.721122483180295, 45.184274061453465],
                                    [5.721241326846666, 45.18428316628476],
                                    [5.721244771590875, 45.184325048490564],
                                    [5.721269745984984, 45.18433718825423],
                                    [5.721187072129851, 45.18439363812283],
                                ]
                            ]
                        ],
                    },
                    "rnb_id": "INGRENOBLEGO",
                    "is_active": True,
                    "validated_by": [
                        {
                            "id": self.user.id,
                            "username": "user",
                            "organization_name": None,
                            "organization_short_name": None,
                        }
                    ],
                }
            ],
        }

        data = r.json()

        self.assertEqual(len(data["results"]), 1)
        self.assertDictEqual(data, expected)

    def test_bdg_in_obsolete_bbox_too_big(self):
        r = self.client.get(
            "/api/alpha/buildings/?bb=48.18468473541278,5.7211808330356,45.18355043319679,7.722614035153486"
        )
        self.assertEqual(r.status_code, 400)
        data = r.json()
        self.assertDictEqual(
            data,
            {
                "bb": [
                    "La bounding box est trop grande, (se_lon - nw_lon) * (nw_lat - se_lat) doit être inférieur à 4."
                ]
            },
        )

    def test_bgs_listing_needs_filtering(self):
        """
        Input: listing without any filter.
        Expected: 400, the message names the accepted filters, ban_id included.
        """
        r = self.client.get("/api/alpha/buildings/")
        self.assertEqual(r.status_code, 400)
        data = r.json()
        self.assertDictEqual(
            data,
            {
                "non_field_errors": [
                    "Choisissez au moins un paramètre de filtrage parmi 'bbox', 'insee_code', 'cle_interop_ban' ou 'ban_id'."
                ]
            },
        )

    def test_bdg_in_city(self):
        r = self.client.get("/api/alpha/buildings/?insee_code=38185")
        self.assertEqual(r.status_code, 200)

        expected = {
            "previous": None,
            "next": None,
            "results": [
                {
                    "addresses": [],
                    "ext_ids": None,
                    "status": "constructed",
                    "point": {
                        "coordinates": [5.721181338205954, 45.18433384981944],
                        "type": "Point",
                    },
                    "shape": {
                        "type": "MultiPolygon",
                        "coordinates": [
                            [
                                [
                                    [5.721187072129851, 45.18439363812283],
                                    [5.721094925229238, 45.184330511384644],
                                    [5.721122483180295, 45.184274061453465],
                                    [5.721241326846666, 45.18428316628476],
                                    [5.721244771590875, 45.184325048490564],
                                    [5.721269745984984, 45.18433718825423],
                                    [5.721187072129851, 45.18439363812283],
                                ]
                            ]
                        ],
                    },
                    "rnb_id": "INGRENOBLEGO",
                    "is_active": True,
                    "validated_by": [
                        {
                            "id": self.user.id,
                            "username": "user",
                            "organization_name": None,
                            "organization_short_name": None,
                        }
                    ],
                }
            ],
        }

        data = r.json()

        self.assertEqual(len(data["results"]), 1)
        self.assertDictEqual(data, expected)

        building = Building.objects.get(rnb_id="INGRENOBLEGO")
        building.is_active = False
        building.save()

        r = self.client.get("/api/alpha/buildings/?insee_code=38185")
        # No building should be returned
        self.assertEqual(len(r.json()["results"]), 0)

    def test_bdg_with_cle_interop_ban(self):
        cle_interop_ban = "33522_2620_00021"
        ban_id = "fd9736e8-9970-4127-84eb-f2886043c122"
        adr = Address.objects.create(cle_interop=cle_interop_ban, ban_id=ban_id)
        other_adr = Address.objects.create(cle_interop="123")

        bdg = Building.objects.create(
            rnb_id="XXX",
            point=GEOSGeometry("POINT(0 0)"),
            addresses_internal_id=[adr.internal_id],
        )

        # other buildings
        Building.objects.create(
            rnb_id="YYY",
            addresses_internal_id=[other_adr.internal_id],
        )
        Building.objects.create(rnb_id="ZZZ", addresses_internal_id=[])

        r = self.client.get(f"/api/alpha/buildings/?cle_interop_ban={cle_interop_ban}")
        self.assertEqual(r.status_code, 200)

        expected = {
            "previous": None,
            "next": None,
            "results": [
                {
                    "addresses": [
                        {
                            "id": "33522_2620_00021",
                            "ban_id": ban_id,
                            "source": "",
                            "street_number": None,
                            "street_rep": None,
                            "street": None,
                            "city_name": None,
                            "city_zipcode": None,
                            "city_insee_code": None,
                        }
                    ],
                    "ext_ids": None,
                    "status": "constructed",
                    "point": {
                        "coordinates": [0.0, 0.0],
                        "type": "Point",
                    },
                    "shape": None,
                    "rnb_id": "XXX",
                    "is_active": True,
                    "validated_by": [],
                }
            ],
        }

        data = r.json()

        self.assertEqual(len(data["results"]), 1)
        self.assertDictEqual(data, expected)

        bdg.is_active = False
        bdg.save()

        r = self.client.get(f"/api/alpha/buildings/?cle_interop_ban={cle_interop_ban}")
        # No building should be returned
        self.assertEqual(len(r.json()["results"]), 0)

    @patch.object(ListBuildingQuerySerializer, "validate", lambda self, data: data)
    def test_buildings_root(self):
        r = self.client.get("/api/alpha/buildings/")
        self.assertEqual(r.status_code, 200)

        expected = {
            "previous": None,
            "next": None,
            "results": [
                {
                    "ext_ids": None,
                    "status": "constructed",
                    "rnb_id": "BDGSRNBBIDID",
                    "point": {
                        "type": "Point",
                        "coordinates": [1.065566787499344, 46.634163236377134],
                    },
                    "shape": {
                        "type": "MultiPolygon",
                        "coordinates": [
                            [
                                [
                                    [1.065470595587726, 46.63423852982024],
                                    [1.065454930919401, 46.634105152847496],
                                    [1.065664837466102, 46.63409009413692],
                                    [1.065677369200159, 46.63422131990677],
                                    [1.065470595587726, 46.63423852982024],
                                ]
                            ]
                        ],
                    },
                    "addresses": [],
                    "is_active": True,
                    "validated_by": [],
                },
                {
                    "addresses": [],
                    "ext_ids": None,
                    "status": "constructed",
                    "point": {
                        "coordinates": [5.721181338205954, 45.18433384981944],
                        "type": "Point",
                    },
                    "shape": {
                        "type": "MultiPolygon",
                        "coordinates": [
                            [
                                [
                                    [5.721187072129851, 45.18439363812283],
                                    [5.721094925229238, 45.184330511384644],
                                    [5.721122483180295, 45.184274061453465],
                                    [5.721241326846666, 45.18428316628476],
                                    [5.721244771590875, 45.184325048490564],
                                    [5.721269745984984, 45.18433718825423],
                                    [5.721187072129851, 45.18439363812283],
                                ]
                            ]
                        ],
                    },
                    "rnb_id": "INGRENOBLEGO",
                    "is_active": True,
                    "validated_by": [
                        {
                            "id": self.user.id,
                            "username": "user",
                            "organization_name": None,
                            "organization_short_name": None,
                        }
                    ],
                },
            ],
        }

        self.assertDictEqual(r.json(), expected)

    @patch.object(ListBuildingQuerySerializer, "validate", lambda self, data: data)
    def test_buildings_root_geojson(self):

        r = self.client.get("/api/alpha/buildings/?format=geojson")
        self.assertEqual(r.status_code, 200)

        self.maxDiff = None

        data = r.json()
        self.assertEqual(data["type"], "FeatureCollection")

        response_timestamp = data["timeStamp"]

        expected = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "id": "BDGSRNBBIDID",
                    "geometry": {
                        "type": "MultiPolygon",
                        "coordinates": [
                            [
                                [
                                    [1.065470595587726, 46.63423852982024],
                                    [1.065454930919401, 46.634105152847496],
                                    [1.065664837466102, 46.63409009413692],
                                    [1.065677369200159, 46.63422131990677],
                                    [1.065470595587726, 46.63423852982024],
                                ]
                            ]
                        ],
                    },
                    "properties": {
                        "status": "constructed",
                        "ext_ids": None,
                        "addresses": [],
                        "is_active": True,
                        "validated_by": [],
                    },
                },
                {
                    "type": "Feature",
                    "id": "INGRENOBLEGO",
                    "geometry": {
                        "type": "MultiPolygon",
                        "coordinates": [
                            [
                                [
                                    [5.721187072129851, 45.18439363812283],
                                    [5.721094925229238, 45.184330511384644],
                                    [5.721122483180295, 45.184274061453465],
                                    [5.721241326846666, 45.18428316628476],
                                    [5.721244771590875, 45.184325048490564],
                                    [5.721269745984984, 45.18433718825423],
                                    [5.721187072129851, 45.18439363812283],
                                ]
                            ]
                        ],
                    },
                    "properties": {
                        "status": "constructed",
                        "ext_ids": None,
                        "addresses": [],
                        "is_active": True,
                        "validated_by": [
                            {
                                "id": self.user.id,
                                "username": "user",
                                "organization_name": None,
                                "organization_short_name": None,
                            }
                        ],
                    },
                },
            ],
            "links": [
                {
                    "rel": "self",
                    "title": "Current page of results",
                    "href": "http://testserver/api/alpha/buildings/?format=geojson",
                    "type": "application/geo+json",
                }
            ],
            "numberReturned": 2,
            "timeStamp": response_timestamp,  # response timestamp is dynamic, we just check its presence
        }

        self.assertDictEqual(data, expected)

    def test_one_bdg_with_dash(self):
        r = self.client.get("/api/alpha/buildings/BDGS-RNBB-IDID/")
        # r = self.client.get("/api/alpha/buildings/BDGSRNBBIDID/")
        self.assertEqual(r.status_code, 200)

        expected = {
            "ext_ids": None,
            "rnb_id": "BDGSRNBBIDID",
            "status": "constructed",
            "point": {
                "type": "Point",
                "coordinates": [1.065566787499344, 46.634163236377134],
            },
            "shape": {
                "type": "MultiPolygon",
                "coordinates": [
                    [
                        [
                            [1.065470595587726, 46.63423852982024],
                            [1.065454930919401, 46.634105152847496],
                            [1.065664837466102, 46.63409009413692],
                            [1.065677369200159, 46.63422131990677],
                            [1.065470595587726, 46.63423852982024],
                        ]
                    ]
                ],
            },
            "addresses": [],
            "is_active": True,
            "validated_by": [],
        }

        self.assertEqual(r.json(), expected)

    @patch.object(ListBuildingQuerySerializer, "validate", lambda self, data: data)
    def test_non_active_buildings_are_excluded_from_list(self):
        building = Building.objects.get(rnb_id="BDGSRNBBIDID")

        r = self.client.get("/api/alpha/buildings/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.json()["results"]), 2)

        building.is_active = False
        building.save()

        r = self.client.get("/api/alpha/buildings/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.json()["results"]), 1)

    def test_non_active_building_individual_request_ok(self):
        Building.objects.create(
            rnb_id="XXXXYYYYZZZZ", point=GEOSGeometry("POINT (0 0)"), is_active=False
        )
        r = self.client.get("/api/alpha/buildings/XXXXYYYYZZZZ/")
        self.assertEqual(r.status_code, 200)
        result = r.json()
        self.assertEqual(result["is_active"], False)


class BuildingsEndpointsWithAuthTest(BuildingsEndpointsTest):
    def setUp(self):
        super().setUp()

        u = User.objects.create_user(
            first_name="John",
            last_name="Doe",
            username="johndoe",
            email="johndoe@example.com",
        )
        org = Organization.objects.create(name="Test Org", managed_cities=["38185"])
        profile, _ = UserProfile.objects.get_or_create(user=u)
        profile.organization = org
        profile.save(update_fields=["organization"])

        token = Token.objects.create(user=u)
        self.client.credentials(HTTP_AUTHORIZATION="Token " + token.key)

    @patch.object(ListBuildingQuerySerializer, "validate", lambda self, data: data)
    def test_buildings_root(self):
        super().test_buildings_root()

    @patch.object(ListBuildingQuerySerializer, "validate", lambda self, data: data)
    def test_bdg_all_signal(self):
        r = self.client.get("/api/alpha/buildings/?status=all")
        data = r.json()

        self.assertEqual(r.status_code, 200)

        expected = {
            "previous": None,
            "next": None,
            "results": [
                {
                    "ext_ids": None,
                    "rnb_id": "BDGSRNBBIDID",
                    "status": "constructed",
                    "point": {
                        "type": "Point",
                        "coordinates": [1.065566787499344, 46.634163236377134],
                    },
                    "shape": {
                        "type": "MultiPolygon",
                        "coordinates": [
                            [
                                [
                                    [1.065470595587726, 46.63423852982024],
                                    [1.065454930919401, 46.634105152847496],
                                    [1.065664837466102, 46.63409009413692],
                                    [1.065677369200159, 46.63422131990677],
                                    [1.065470595587726, 46.63423852982024],
                                ]
                            ]
                        ],
                    },
                    "addresses": [],
                    "is_active": True,
                    "validated_by": [],
                },
                {
                    "ext_ids": None,
                    "rnb_id": "BDGPROJ",
                    "status": "demolished",
                    "point": {
                        "type": "Point",
                        "coordinates": [1.065566787499344, 46.634163236377134],
                    },
                    "shape": {
                        "type": "MultiPolygon",
                        "coordinates": [
                            [
                                [
                                    [1.065470595587726, 46.63423852982024],
                                    [1.065454930919401, 46.634105152847496],
                                    [1.065664837466102, 46.63409009413692],
                                    [1.065677369200159, 46.63422131990677],
                                    [1.065470595587726, 46.63423852982024],
                                ]
                            ]
                        ],
                    },
                    "addresses": [],
                    "is_active": True,
                    "validated_by": [],
                },
                {
                    "addresses": [],
                    "ext_ids": None,
                    "status": "constructed",
                    "point": {
                        "coordinates": [5.721181338205954, 45.18433384981944],
                        "type": "Point",
                    },
                    "shape": {
                        "type": "MultiPolygon",
                        "coordinates": [
                            [
                                [
                                    [5.721187072129851, 45.18439363812283],
                                    [5.721094925229238, 45.184330511384644],
                                    [5.721122483180295, 45.184274061453465],
                                    [5.721241326846666, 45.18428316628476],
                                    [5.721244771590875, 45.184325048490564],
                                    [5.721269745984984, 45.18433718825423],
                                    [5.721187072129851, 45.18439363812283],
                                ]
                            ]
                        ],
                    },
                    "rnb_id": "INGRENOBLEGO",
                    "is_active": True,
                    "validated_by": [
                        {
                            "id": self.user.id,
                            "username": "user",
                            "organization_name": None,
                            "organization_short_name": None,
                        }
                    ],
                },
            ],
        }

        self.assertEqual(len(data["results"]), 3)
        self.assertDictEqual(data, expected)


class BuildingsWithPlots(APITestCase):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.bdg_one = None
        self.bdg_two = None

    def setUp(self):
        # The two plots are side by side

        user = User.objects.create_user(username="user")
        UserProfile.objects.create(user=user)

        Plot.objects.create(
            id="one",
            shape=GEOSGeometry(
                json.dumps(
                    {
                        "coordinates": [
                            [
                                [
                                    [0.9105774090996306, 44.84936803275076],
                                    [0.9102857535320368, 44.84879419445585],
                                    [0.9104349726604539, 44.84847040607977],
                                    [0.9109969204173751, 44.848225799624316],
                                    [0.9112463293299982, 44.84857273425834],
                                    [0.9113505129542716, 44.84894428770244],
                                    [0.9113883978533295, 44.84920168780678],
                                    [0.9105774090996306, 44.84936803275076],
                                ]
                            ]
                        ],
                        "type": "MultiPolygon",
                    }
                ),
                srid=4326,
            ),
        )

        Plot.objects.create(
            id="two",
            shape=GEOSGeometry(
                json.dumps(
                    {
                        "coordinates": [
                            [
                                [
                                    [0.910571664716457, 44.84936946559145],
                                    [0.9103209027180412, 44.84944151365943],
                                    [0.9100424249191121, 44.84885483391221],
                                    [0.9102799889177788, 44.84879588489878],
                                    [0.910571664716457, 44.84936946559145],
                                ]
                            ]
                        ],
                        "type": "MultiPolygon",
                    }
                ),
                srid=4326,
            ),
        )

        self.bdg_one = Building.create_new(
            user=user,
            event_origin={"dummy": "dummy"},
            status="constructed",
            addresses_cle_interop=[],
            ext_ids=[],
            shape=GEOSGeometry(
                json.dumps(
                    {
                        "coordinates": [
                            [
                                [0.9104005886575237, 44.84928501664322],
                                [0.9102901511915604, 44.84910387339187],
                                [0.9105699884996739, 44.84904017453093],
                                [0.910669195036661, 44.84922264503825],
                                [0.9104005886575237, 44.84928501664322],
                            ]
                        ],
                        "type": "Polygon",
                    }
                ),
                srid=4326,
            ),
        )

        self.bdg_two = Building.create_new(
            user=user,
            event_origin={"dummy": "dummy"},
            status="constructed",
            addresses_cle_interop=[],
            ext_ids=[],
            shape=GEOSGeometry(
                json.dumps(
                    {
                        "coordinates": [
                            [
                                [0.9101392761545242, 44.849463423418655],
                                [0.9103279421314028, 44.849432783031574],
                                [0.9103827965568883, 44.84963842685542],
                                [0.9101484185592597, 44.84964255150933],
                                [0.9101392761545242, 44.849463423418655],
                            ]
                        ],
                        "type": "Polygon",
                    }
                )
            ),
        )

    @patch.object(ListBuildingQuerySerializer, "validate", lambda self, data: data)
    def test_with_plots(self):

        expected_w_plots = {
            "next": None,
            "previous": None,
            "results": [
                {
                    "rnb_id": self.bdg_one.rnb_id,
                    "status": "constructed",
                    "point": {
                        "type": "Point",
                        "coordinates": [0.910481632368284, 44.84916325921506],
                    },
                    "shape": {
                        "type": "Polygon",
                        "coordinates": [
                            [
                                [0.910400588657524, 44.84928501664322],
                                [0.91029015119156, 44.84910387339187],
                                [0.910569988499674, 44.84904017453093],
                                [0.910669195036661, 44.84922264503825],
                                [0.910400588657524, 44.84928501664322],
                            ]
                        ],
                    },
                    "addresses": [],
                    "ext_ids": [],
                    "is_active": True,
                    "plots": [
                        {"id": "one", "bdg_cover_ratio": 0.529665644404105},
                        {"id": "two", "bdg_cover_ratio": 0.4490196151882506},
                    ],
                    "validated_by": [],
                },
                {
                    "rnb_id": self.bdg_two.rnb_id,
                    "status": "constructed",
                    "point": {
                        "type": "Point",
                        "coordinates": [0.910251599012782, 44.84955092513704],
                    },
                    "shape": {
                        "type": "Polygon",
                        "coordinates": [
                            [
                                [0.910139276154524, 44.849463423418655],
                                [0.910327942131403, 44.849432783031574],
                                [0.910382796556888, 44.84963842685542],
                                [0.91014841855926, 44.84964255150933],
                                [0.910139276154524, 44.849463423418655],
                            ]
                        ],
                    },
                    "addresses": [],
                    "ext_ids": [],
                    "is_active": True,
                    "plots": [{"id": "two", "bdg_cover_ratio": 0.0016624281607746448}],
                    "validated_by": [],
                },
            ],
        }

        # ###############
        # First we check with "withPlots" parameter
        r = self.client.get("/api/alpha/buildings/?withPlots=1")
        self.assertEqual(r.status_code, 200)

        data = r.json()
        self.assertDictEqual(data, expected_w_plots)

        # ###############
        # Then we test the same request without the "withPlots" parameter
        expected_wo_plots = expected_w_plots.copy()
        for bdg in expected_wo_plots["results"]:
            bdg.pop("plots")

        r = self.client.get("/api/alpha/buildings/")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertDictEqual(data, expected_wo_plots)

        # ###############
        # Finally, we test the request with "withPlots=0"
        r = self.client.get("/api/alpha/buildings/?withPlots=0")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertDictEqual(data, expected_wo_plots)

    @patch.object(ListBuildingQuerySerializer, "validate", lambda self, data: data)
    def test_no_n_plus_1_query(self):
        """
        Input: 2 buildings, each linked to its own address, listed via /api/alpha/buildings/.
        Expected: a constant number of queries (4), addresses being prefetched.
        """
        add_1 = Address.objects.create(cle_interop="add_1")
        Building.objects.create(
            rnb_id="A",
            addresses_internal_id=[add_1.internal_id],
            point="POINT(0 0)",
        )

        add_2 = Address.objects.create(cle_interop="add_2")
        Building.objects.create(
            rnb_id="B",
            addresses_internal_id=[add_2.internal_id],
            point="POINT(0 0)",
        )

        def list_buildings():
            self.client.get("/api/alpha/buildings/")

        # 1 for the buildings, 1 for the related addresses, 1 for the validated_by fields, 1 to log the call in rest_framework_tracking_apirequestlog
        self.assertNumQueries(4, list_buildings)

    def test_single_bdg(self):

        expected_w_plots = {
            "rnb_id": self.bdg_one.rnb_id,
            "status": "constructed",
            "point": {
                "type": "Point",
                "coordinates": [0.910481632368284, 44.84916325921506],
            },
            "shape": {
                "type": "Polygon",
                "coordinates": [
                    [
                        [0.910400588657524, 44.84928501664322],
                        [0.91029015119156, 44.84910387339187],
                        [0.910569988499674, 44.84904017453093],
                        [0.910669195036661, 44.84922264503825],
                        [0.910400588657524, 44.84928501664322],
                    ]
                ],
            },
            "addresses": [],
            "ext_ids": [],
            "is_active": True,
            "plots": [
                {"id": "one", "bdg_cover_ratio": 0.529665644404105},
                {"id": "two", "bdg_cover_ratio": 0.4490196151882506},
            ],
            "validated_by": [],
        }

        # First we test with "withPlots" parameter = 1
        r = self.client.get(f"/api/alpha/buildings/{self.bdg_one.rnb_id}/?withPlots=1")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertDictEqual(data, expected_w_plots)

        # Then we test without the "withPlots" parameter
        expected_wo_plots = expected_w_plots.copy()
        expected_wo_plots.pop("plots")
        r = self.client.get(f"/api/alpha/buildings/{self.bdg_one.rnb_id}/")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertDictEqual(data, expected_wo_plots)

        # Finally, we test with "withPlots=0"
        r = self.client.get(f"/api/alpha/buildings/{self.bdg_one.rnb_id}/?withPlots=0")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertDictEqual(data, expected_wo_plots)


class ListingStatusAndActivityTest(APITestCase):
    BBOX = "1.06,46.63,1.07,46.64"

    def setUp(self):
        point = GEOSGeometry("POINT(1.0655 46.6341)", srid=4326)
        for rnb_id, status, is_active in (
            ("CONSTRUCTED1", "constructed", True),
            ("NOTUSABLE001", "notUsable", True),
            ("DEMOLISHED01", "demolished", True),
            ("INACTIVE0001", "constructed", False),
        ):
            Building.objects.create(
                rnb_id=rnb_id,
                shape=point,
                point=point,
                status=status,
                is_active=is_active,
            )

    def _rnb_ids(self, query: str) -> set[str]:
        r = self.client.get(f"/api/alpha/buildings/?bbox={self.BBOX}{query}")
        self.assertEqual(r.status_code, 200, r.content)
        return {b["rnb_id"] for b in r.json()["results"]}

    def test_default_status_and_all(self):
        """
        Input: listing without status, then with status=all.
        Expected: real buildings (constructed, notUsable) by default, every status
        with "all".
        """
        self.assertEqual(self._rnb_ids(""), {"CONSTRUCTED1", "NOTUSABLE001"})
        self.assertEqual(
            self._rnb_ids("&status=all"),
            {"CONSTRUCTED1", "NOTUSABLE001", "DEMOLISHED01"},
        )

    def test_inactive_excluded_from_list_but_returned_by_lookup(self):
        """
        Input: an inactive building, listed then looked up by its RNB ID.
        Expected: absent from the listing, even with status=all; returned by the
        lookup with is_active false.
        """
        self.assertNotIn("INACTIVE0001", self._rnb_ids("&status=all"))

        r = self.client.get("/api/alpha/buildings/INACTIVE0001/")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["is_active"])

    def test_geojson_format_has_feature_collection_at_root(self):
        """
        Input: listing with format=geojson.
        Expected: a FeatureCollection at the root of the response, paginated through
        "links", without "results", "next" or "previous".
        """
        r = self.client.get(f"/api/alpha/buildings/?bbox={self.BBOX}&format=geojson")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertEqual(data["type"], "FeatureCollection")
        self.assertEqual(len(data["features"]), 2)
        self.assertIn("links", data)
        for key in ("results", "next", "previous"):
            self.assertNotIn(key, data)

    def test_unknown_insee_code_is_404(self):
        """
        Input: listing filtered on an INSEE code matching no city.
        Expected: 404.
        """
        r = self.client.get("/api/alpha/buildings/?insee_code=99999")
        self.assertEqual(r.status_code, 404)


class ListingMultipleStatusTest(APITestCase):
    BBOX = "1.06,46.63,1.07,46.64"

    def setUp(self):
        point = GEOSGeometry("POINT(1.0655 46.6341)", srid=4326)
        for rnb_id, status in (
            ("CONSTRUCTED1", "constructed"),
            ("NOTUSABLE001", "notUsable"),
            ("DEMOLISHED01", "demolished"),
        ):
            Building.objects.create(
                rnb_id=rnb_id, shape=point, point=point, status=status
            )

    def _get(self, status: str):
        return self.client.get(
            "/api/alpha/buildings/", {"bbox": self.BBOX, "status": status}
        )

    def test_multiple_status(self):
        """
        Input: listing with status=constructed,demolished.
        Expected: 200, with the buildings of both statuses and only them.
        """
        r = self._get("constructed,demolished")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(
            {b["rnb_id"] for b in r.json()["results"]},
            {"CONSTRUCTED1", "DEMOLISHED01"},
        )

    def test_unknown_status_is_named(self):
        """
        Input: a list of statuses with one unknown value, repeated.
        Expected: 400, the error names the unknown value once between quotes,
        and not the known one.
        """
        r = self._get("constructed,unknown,unknown")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(
            r.json()["status"],
            [
                "Statut(s) inconnu(s) : « unknown ». "
                "Valeurs possibles : constructed, notUsable, demolished ou all."
            ],
        )

    def test_status_whitespace_is_trimmed(self):
        """
        Input: statuses with spaces around them ("constructed, demolished",
        " demolished", "all ").
        Expected: 200, the spaces are ignored and the buildings are filtered
        as without them.
        """
        cases = (
            ("constructed, demolished", {"CONSTRUCTED1", "DEMOLISHED01"}),
            (" demolished", {"DEMOLISHED01"}),
            ("all ", {"CONSTRUCTED1", "NOTUSABLE001", "DEMOLISHED01"}),
        )
        for status, expected in cases:
            with self.subTest(status=status):
                r = self._get(status)
                self.assertEqual(r.status_code, 200, r.content)
                self.assertEqual({b["rnb_id"] for b in r.json()["results"]}, expected)

    def test_duplicated_status(self):
        """
        Input: status=demolished,demolished.
        Expected: 200, with the demolished building only.
        """
        r = self._get("demolished,demolished")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual({b["rnb_id"] for b in r.json()["results"]}, {"DEMOLISHED01"})

    def test_empty_status_keeps_its_behaviour(self):
        """
        Input: status= (empty value).
        Expected: 200 with no building, as before this change (API contract kept).
        """
        r = self._get("")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["results"], [])

    def test_empty_item_is_named(self):
        """
        Input: a list with an empty item ("constructed,", "constructed, ,demolished").
        Expected: 400 for each, the error shows the empty value between quotes.
        """
        for status in ("constructed,", "constructed, ,demolished"):
            with self.subTest(status=status):
                r = self._get(status)
                self.assertEqual(r.status_code, 400)
                self.assertEqual(
                    r.json()["status"],
                    [
                        "Statut(s) inconnu(s) : «  ». "
                        "Valeurs possibles : constructed, notUsable, demolished ou all."
                    ],
                )

    def test_all_cannot_be_combined(self):
        """
        Input: status=constructed,all.
        Expected: 400 with a message saying "all" cannot be combined.
        """
        r = self._get("constructed,all")
        self.assertEqual(r.status_code, 400)
        self.assertIn("ne se combine pas", r.json()["status"][0])

    def test_format_is_case_insensitive(self):
        """
        Input: format=GeoJSON and format="geojson " (trailing space), then format=XML.
        Expected: 200 with a FeatureCollection for both, as with "geojson";
        400 naming the value for XML.
        """
        for format in ("GeoJSON", "geojson "):
            with self.subTest(format=format):
                r = self.client.get(
                    "/api/alpha/buildings/", {"bbox": self.BBOX, "format": format}
                )
                self.assertEqual(r.status_code, 200, r.content)
                self.assertEqual(r.json()["type"], "FeatureCollection")

        r = self.client.get(
            "/api/alpha/buildings/", {"bbox": self.BBOX, "format": "XML"}
        )
        self.assertEqual(r.status_code, 400)
        self.assertEqual(
            r.json()["format"],
            ["« XML » n'est pas un choix valide. Valeurs possibles : json ou geojson."],
        )


class ListingAddressFilterTest(APITestCase):
    URL = "/api/alpha/buildings/"
    BAN_ID = "fd9736e8-9970-4127-84eb-f2886043c122"

    def setUp(self):
        # Both spellings can coexist: cle_interop is unique with respect to case
        self.lower = Address.objects.create(
            cle_interop="2a004_abcd_00001", ban_id=self.BAN_ID
        )
        self.upper = Address.objects.create(cle_interop="2A004_ABCD_00001")
        other = Address.objects.create(cle_interop="33522_2620_00021")

        point = GEOSGeometry("POINT(0 0)", srid=4326)
        self.both = Building.objects.create(
            rnb_id="BOTH",
            point=point,
            shape=point,
            addresses_internal_id=[self.lower.internal_id, self.upper.internal_id],
        )
        self.upper_only = Building.objects.create(
            rnb_id="UPPER",
            point=point,
            shape=point,
            addresses_internal_id=[self.upper.internal_id],
        )
        Building.objects.create(
            rnb_id="OTHER", point=point, addresses_internal_id=[other.internal_id]
        )

    def _rnb_ids(self, params):
        r = self.client.get(self.URL, params)
        self.assertEqual(r.status_code, 200, r.content)
        return [bdg["rnb_id"] for bdg in r.json()["results"]]

    def test_filter_by_ban_id(self):
        """
        Input: ban_id of the address linked to one building, in several spellings.
        Expected: 200 with this building only, ban_id being a sufficient filter.
        """
        for ban_id in (self.BAN_ID, self.BAN_ID.upper(), self.BAN_ID.replace("-", "")):
            with self.subTest(ban_id=ban_id):
                self.assertEqual(self._rnb_ids({"ban_id": ban_id}), ["BOTH"])

    def test_unknown_ban_id(self):
        """
        Input: a well-formed ban_id matching no address.
        Expected: 200 with no result.
        """
        ban_id = "00000000-0000-4000-8000-000000000000"
        self.assertEqual(self._rnb_ids({"ban_id": ban_id}), [])

    def test_invalid_ban_id(self):
        """
        Input: ban_id values which are not UUIDs (text, truncated, NUL character).
        Expected: 400 on the ban_id field.
        """
        for ban_id in ("nope", self.BAN_ID[:-1], "\x00"):
            with self.subTest(ban_id=ban_id):
                r = self.client.get(self.URL, {"ban_id": ban_id})
                self.assertEqual(r.status_code, 400, r.content)
                self.assertIn("ban_id", r.json())

    def test_ban_id_and_cle_interop_are_exclusive(self):
        """
        Input: ban_id and cle_interop_ban together.
        Expected: 400 naming both parameters.
        """
        r = self.client.get(
            self.URL, {"ban_id": self.BAN_ID, "cle_interop_ban": "2a004_abcd_00001"}
        )
        self.assertEqual(r.status_code, 400)
        self.assertEqual(
            r.json(),
            {
                "non_field_errors": [
                    "Vous devez choisir soit 'cle_interop_ban' soit 'ban_id'."
                ]
            },
        )

    def test_empty_ban_id_is_not_a_filter(self):
        """
        Input: empty ban_id, alone then with a cle_interop_ban.
        Expected: 400 (no filter) alone; otherwise only cle_interop_ban applies.
        """
        r = self.client.get(self.URL, {"ban_id": ""})
        self.assertEqual(r.status_code, 400)
        self.assertIn("non_field_errors", r.json())

        rnb_ids = self._rnb_ids({"ban_id": "", "cle_interop_ban": "33522_2620_00021"})
        self.assertEqual(rnb_ids, ["OTHER"])

    def test_cle_interop_is_case_insensitive_without_duplicate(self):
        """
        Input: cle_interop_ban in lower, upper and mixed case; a building is linked
        to both the lowercase and the uppercase address.
        Expected: each building comes out exactly once, in JSON and in GeoJSON.
        """
        for cle_interop in ("2a004_abcd_00001", "2A004_ABCD_00001", "2A004_aBcD_00001"):
            with self.subTest(cle_interop=cle_interop):
                rnb_ids = self._rnb_ids({"cle_interop_ban": cle_interop})
                self._assert_both_spellings_matched_without_duplicate(rnb_ids)

                r = self.client.get(
                    self.URL, {"cle_interop_ban": cle_interop, "format": "geojson"}
                )
                geojson_rnb_ids = [f["id"] for f in r.json()["features"]]
                self._assert_both_spellings_matched_without_duplicate(geojson_rnb_ids)

    def _assert_both_spellings_matched_without_duplicate(self, rnb_ids):
        self.assertEqual(
            set(rnb_ids),
            {"BOTH", "UPPER"},
            "Any spelling of the key must match the buildings of both spellings",
        )
        self.assertEqual(
            len(rnb_ids),
            len(set(rnb_ids)),
            "A building linked to both spellings must come out only once",
        )

    def test_pagination_with_case_variants(self):
        """
        Input: limit=1 on a key whose two spellings are linked to the first building.
        Expected: two pages of one building each, then no next page.
        """
        r = self.client.get(
            self.URL, {"cle_interop_ban": "2A004_ABCD_00001", "limit": 1}
        )
        first = r.json()
        self.assertEqual([b["rnb_id"] for b in first["results"]], ["BOTH"])
        self.assertIsNotNone(first["next"])

        second = self.client.get(first["next"]).json()
        self.assertEqual([b["rnb_id"] for b in second["results"]], ["UPPER"])
        self.assertIsNone(second["next"])

    def test_filter_can_use_upper_index(self):
        """
        Input: helper called with a cle_interop; then the same lookup on
        batid_address alone, sequential scans disabled.
        Expected: the helper filters on UPPER(cle_interop), and that expression is
        served by address_cle_interop_upper_idx.
        """
        # The plan of the helper's own query is not asserted: on a few rows,
        # reaching the addresses through their primary key from the link table is
        # as cheap as the upper index, and the tie depends on the table statistics.
        # The table alias differs: "U1" in the helper's subquery
        upper_expr = r'UPPER\("\w+"\."cle_interop"::text\)'
        qs = filter_bdgs_by_address(
            Building.objects.all(), cle_interop="2a004_abcd_00001"
        )
        self.assertRegex(str(qs.query), upper_expr)

        # On a single table with no ordering, an index without a matching condition
        # is never considered: the only alternative left is the disabled seq scan.
        addresses = Address.objects.filter(
            cle_interop__iexact="2a004_abcd_00001"
        ).order_by()
        self.assertRegex(str(addresses.query), upper_expr)
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL enable_seqscan = off")

        self.assertIn("address_cle_interop_upper_idx", addresses.explain())

    def test_helper_without_criterion(self):
        """
        Input: helper called without cle_interop nor ban_id.
        Expected: the queryset is returned unfiltered.
        """
        qs = Building.objects.all()
        self.assertEqual(filter_bdgs_by_address(qs).count(), 3)

    def test_helper_with_invalid_ban_id(self):
        """
        Input: helper called with a ban_id which is not a UUID.
        Expected: no building, and no exception.
        """
        qs = filter_bdgs_by_address(Building.objects.all(), ban_id="nope")
        self.assertEqual(list(qs), [])

    def test_ogc_with_invalid_ban_id(self):
        """
        Input: OGC items endpoint, which does not validate ban_id yet, with an
        invalid ban_id.
        Expected: 200 with no feature, not a 500.
        """
        r = self.client.get(
            "/api/alpha/ogc/collections/buildings/items",
            {"bbox": "-1,-1,1,1", "ban_id": "nope"},
        )
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["features"], [])
