import uuid
from datetime import datetime

from batid.models import (
    Building,
    BuildingImport,
    DataFix,
    Organization,
    UserProfile,
)
from batid.models.building import Event
from batid.tests.factories.users import ContributorUserFactory
from django.contrib.gis.geos import GEOSGeometry
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APITestCase, APITransactionTestCase

SQUARE_SIZE = 0.0001
ORIGIN = {"source": "contribution", "contribution_id": 1}


def square(x: int, y: int = 0, width: int = 1) -> GEOSGeometry:
    """A polygon of `width` adjacent squares, starting at the (x, y) square of a grid"""
    min_lon = 2.35 + x * SQUARE_SIZE
    min_lat = 48.85 + y * SQUARE_SIZE
    max_lon = min_lon + width * SQUARE_SIZE
    max_lat = min_lat + SQUARE_SIZE
    return GEOSGeometry(
        f"POLYGON(({min_lon} {min_lat}, {min_lon} {max_lat}, {max_lon} {max_lat}, {max_lon} {min_lat}, {min_lon} {min_lat}))",
        srid=4326,
    )


class AboutIdTestMixin:
    def setUp(self):
        self.user = ContributorUserFactory(username="ju_sig")
        org = Organization.objects.create(name="Mairie de Dreux", short_name="Dreux")
        profile, _ = UserProfile.objects.get_or_create(user=self.user)
        profile.organization = org
        profile.save(update_fields=["organization"])

        self.team_rnb = ContributorUserFactory(username="RNB")
        UserProfile.objects.get_or_create(user=self.team_rnb)

    def _create(self, shape: GEOSGeometry, event_origin: dict = ORIGIN) -> Building:
        return Building.create_new(
            user=self.user,
            event_origin=event_origin,
            status="constructed",
            addresses_cle_interop=[],
            shape=shape,
            ext_ids=[],
        )

    def _merge(self, buildings: list[Building]) -> Building:
        for bdg in buildings:
            bdg.refresh_from_db()
        return Building.merge(
            buildings,
            self.user,
            ORIGIN,
            status="constructed",
            addresses_cle_interop=[],
        )

    def _split(self, building: Building, shapes: list[GEOSGeometry]) -> list[Building]:
        building.refresh_from_db()
        return building.split(
            [
                {"status": "constructed", "addresses_cle_interop": [], "shape": s.wkt}
                for s in shapes
            ],
            self.user,
            ORIGIN,
        )

    def _revert(self, building: Building):
        building.refresh_from_db()
        Event.revert_event(
            {"source": "rollback"}, building.event_id, user_making_revert=self.team_rnb
        )

    def _get(self, rnb_id: str) -> dict:
        r = self.client.get(f"/api/alpha/buildings/{rnb_id}/about_id/")
        self.assertEqual(r.status_code, 200)
        return r.json()


@override_settings(MAX_BUILDING_AREA=float("inf"))
class BuildingAboutIdTest(AboutIdTestMixin, APITestCase):
    def test_active(self):
        """
        Input: a freshly created building, queried with its dashed RNB ID.
        Expected: the ID is active, has no active children nor lineage events, and the
        response describes its creation (status, event type, ISO date with timezone matching the creation
        date, origin, author).
        """
        bdg = self._create(square(0))
        dashed_id = f"{bdg.rnb_id[:4]}-{bdg.rnb_id[4:8]}-{bdg.rnb_id[8:]}"

        data = self._get(dashed_id)

        self.assertEqual(data["rnb_id"], bdg.rnb_id)
        self.assertTrue(data["is_active"])
        self.assertEqual(data["status"], "constructed")
        self.assertEqual(data["event_type"], "creation")
        self.assertTrue(data["updated_at"].endswith("Z"))
        bdg.refresh_from_db()
        self.assertEqual(
            datetime.fromisoformat(data["updated_at"]), bdg.sys_period.lower
        )
        self.assertEqual(data["event_origin"], {"type": "contribution", "id": 1})
        self.assertEqual(
            data["author"],
            {
                "id": self.user.id,
                "username": "ju_sig",
                "organization_name": "Mairie de Dreux",
                "organization_short_name": "Dreux",
            },
        )
        self.assertEqual(data["last_active_children"], [])
        self.assertEqual(data["lineage_events"], [])

    def test_merge(self):
        """
        Input: A and B merged into C, A is queried.
        Expected: A is inactive, its last event is the merge and C is its only active child.
        """
        a = self._create(square(0))
        b = self._create(square(1))
        c = self._merge([a, b])

        data = self._get(a.rnb_id)

        self.assertFalse(data["is_active"])
        self.assertEqual(data["event_type"], "merge")
        self.assertEqual(data["last_active_children"], [c.rnb_id])

    def test_split(self):
        """
        Input: A split into C and D, A is queried.
        Expected: A is inactive, its last event is the split and C, D are its active children.
        """
        a = self._create(square(0, width=2))
        children = self._split(a, [square(0), square(1)])

        data = self._get(a.rnb_id)

        self.assertFalse(data["is_active"])
        self.assertEqual(data["event_type"], "split")
        self.assertEqual(
            data["last_active_children"], sorted(child.rnb_id for child in children)
        )

    def test_lineage_chain(self):
        """
        Input: A and B merged into C, C and E merged into F, F split into G, H, I. A is queried.
        Expected: the active children are the last descendants G, H, I, and the event
        described is the merge of A, not the last event of the chain.
        """
        a = self._create(square(0))
        b = self._create(square(1))
        e = self._create(square(2))
        c = self._merge([a, b])
        f = self._merge([c, e])
        children = self._split(f, [square(0), square(1), square(2)])

        data = self._get(a.rnb_id)

        self.assertFalse(data["is_active"])
        self.assertEqual(data["event_type"], "merge")
        self.assertEqual(
            data["last_active_children"], sorted(child.rnb_id for child in children)
        )

    def test_merge_three_parents(self):
        """
        Input: A, B and E merged into C, A is queried.
        Expected: C is the only active child, the co-parents B and E are not returned.
        """
        a = self._create(square(0))
        b = self._create(square(1))
        e = self._create(square(2))
        c = self._merge([a, b, e])

        data = self._get(a.rnb_id)

        self.assertEqual(data["last_active_children"], [c.rnb_id])

    def test_lineage_two_paths_to_same_descendant(self):
        """
        Input: A split into B and C, then B and C merged into D. A is queried.
        Expected: D, reached through both B and C, is returned only once.
        """
        a = self._create(square(0, width=2))
        b, c = self._split(a, [square(0), square(1)])
        d = self._merge([b, c])

        data = self._get(a.rnb_id)

        self.assertEqual(data["last_active_children"], [d.rnb_id])

    def test_lineage_with_deactivation(self):
        """
        Input: A split into C and D, then D is deactivated. A is queried.
        Expected: only C is an active child of A.
        """
        a = self._create(square(0, width=2))
        c, d = self._split(a, [square(0), square(1)])
        d.refresh_from_db()
        d.deactivate(self.user, ORIGIN)

        data = self._get(a.rnb_id)

        self.assertEqual(data["last_active_children"], [c.rnb_id])

    def test_lineage_without_active_descendant(self):
        """
        Input: A and B merged into C, then C is deactivated. A is queried.
        Expected: A is inactive and has no active children left.
        """
        a = self._create(square(0))
        b = self._create(square(1))
        c = self._merge([a, b])
        c.refresh_from_db()
        c.deactivate(self.user, ORIGIN)

        data = self._get(a.rnb_id)

        self.assertFalse(data["is_active"])
        self.assertEqual(data["last_active_children"], [])

    def test_deactivation(self):
        """
        Input: A is deactivated, A is queried.
        Expected: A is inactive, its last event is the deactivation and it has no active children.
        """
        a = self._create(square(0))
        a.deactivate(self.user, ORIGIN)

        data = self._get(a.rnb_id)

        self.assertFalse(data["is_active"])
        self.assertEqual(data["event_type"], "deactivation")
        self.assertEqual(data["last_active_children"], [])

    def test_reverted_merge(self):
        """
        Input: A and B merged into C, then the merge is reverted.
        Expected: A is active again with no active children (last event: revert_merge),
        and C leads back to the reactivated A and B.
        """
        a = self._create(square(0))
        b = self._create(square(1))
        c = self._merge([a, b])
        self._revert(c)

        data_a = self._get(a.rnb_id)
        self.assertTrue(data_a["is_active"])
        self.assertEqual(data_a["event_type"], "revert_merge")
        self.assertEqual(data_a["last_active_children"], [])

        data_c = self._get(c.rnb_id)
        self.assertFalse(data_c["is_active"])
        self.assertEqual(data_c["event_type"], "revert_merge")
        self.assertEqual(data_c["last_active_children"], sorted([a.rnb_id, b.rnb_id]))

    def test_reverted_split(self):
        """
        Input: A split into C and D, then the split is reverted. C is queried.
        Expected: C is inactive and leads back to the reactivated A.
        """
        a = self._create(square(0, width=2))
        c, d = self._split(a, [square(0), square(1)])
        a.refresh_from_db()
        self._revert(a)

        data = self._get(c.rnb_id)

        self.assertFalse(data["is_active"])
        self.assertEqual(data["event_type"], "revert_split")
        self.assertEqual(data["last_active_children"], [a.rnb_id])

    def test_reverted_merge_then_split(self):
        """
        Input: A and B merged into C, the merge is reverted, then the reactivated A
        is split into D and E. C is queried.
        Expected: the lineage goes back to A and B, then down to A's split children:
        the active children are B, D and E.
        """
        a = self._create(square(0, width=2))
        b = self._create(square(2))
        c = self._merge([a, b])
        self._revert(c)
        d, e = self._split(a, [square(0), square(1)])

        data = self._get(c.rnb_id)

        self.assertEqual(
            data["last_active_children"], sorted([b.rnb_id, d.rnb_id, e.rnb_id])
        )

    def test_import_origin(self):
        """
        Input: a building created by an import.
        Expected: the event origin gives the import type and id, and there is no author.
        """
        bdg_import = BuildingImport.objects.create(
            departement="75",
            import_source="bdtopo",
            building_created_count=0,
            building_updated_count=0,
            building_refused_count=0,
            candidate_created_count=0,
        )
        bdg = Building.create_new(
            user=None,
            event_origin={"source": "import", "id": bdg_import.id},
            status="constructed",
            addresses_cle_interop=[],
            shape=square(0),
            ext_ids=[],
        )

        data = self._get(bdg.rnb_id)

        self.assertEqual(data["event_origin"], {"type": "import", "id": bdg_import.id})
        self.assertIsNone(data["author"])

    def test_data_fix_origin(self):
        """
        Input: a building created by a data fix.
        Expected: the event origin gives the data_fix type and id.
        """
        data_fix = DataFix.objects.create(text="Correction de bâtiments")
        bdg = self._create(square(0), {"source": "data_fix", "id": data_fix.id})

        data = self._get(bdg.rnb_id)

        self.assertEqual(data["event_origin"], {"type": "data_fix", "id": data_fix.id})

    def test_unknown_rnb_id(self):
        """
        Input: an RNB ID which does not exist.
        Expected: a 404 error.
        """
        r = self.client.get("/api/alpha/buildings/AAAABBBBCCCC/about_id/")
        self.assertEqual(r.status_code, 404)

    def test_malformed_rnb_id(self):
        """
        Input: malformed RNB IDs (too short, NUL byte).
        Expected: a 404 error, not a server error.
        """
        for rnb_id in ["ABC", "%00"]:
            with self.subTest(rnb_id=rnb_id):
                r = self.client.get(f"/api/alpha/buildings/{rnb_id}/about_id/")
                self.assertEqual(r.status_code, 404)


@override_settings(MAX_BUILDING_AREA=float("inf"))
class BuildingAboutIdLineageEventsTest(AboutIdTestMixin, APITransactionTestCase):
    """
    Each building operation runs in its own transaction here: the versions written by
    successive events get distinct dates, so the order of the events can be checked.
    """

    def _events(self, rnb_id: str) -> list[tuple[str, list[str], list[str]]]:
        """The lineage events of rnb_id, as (event_type, from, to) tuples"""
        events = self._get(rnb_id)["lineage_events"]
        return [(e["event_type"], e["from"], e["to"]) for e in events]

    def test_merge(self):
        """
        Input: A and B merged into C, A is queried.
        Expected: one merge event, from A and B to C, with the merge event id, date,
        origin and author.
        """
        a = self._create(square(0))
        b = self._create(square(1))
        c = self._merge([a, b])
        c.refresh_from_db()

        [event] = self._get(a.rnb_id)["lineage_events"]

        self.assertEqual(
            event,
            {
                "event_id": str(c.event_id),
                "event_type": "merge",
                "date": event["date"],
                "from": sorted([a.rnb_id, b.rnb_id]),
                "to": [c.rnb_id],
                "event_origin": {"type": "contribution", "id": 1},
                "author": {
                    "id": self.user.id,
                    "username": "ju_sig",
                    "organization_name": "Mairie de Dreux",
                    "organization_short_name": "Dreux",
                },
            },
        )
        self.assertEqual(datetime.fromisoformat(event["date"]), c.sys_period.lower)

    def test_split(self):
        """
        Input: A split into C and D, A is queried.
        Expected: one split event, from A to C and D.
        """
        a = self._create(square(0, width=2))
        c, d = self._split(a, [square(0), square(1)])

        self.assertEqual(
            self._events(a.rnb_id),
            [("split", [a.rnb_id], sorted([c.rnb_id, d.rnb_id]))],
        )

    def test_merge_then_split(self):
        """
        Input: A and B merged into C, then C split into D and E. A, C and D are queried.
        Expected: the merge then the split, the same from any of the three IDs: the
        intermediate C is described, and D gets its ancestors.
        """
        a = self._create(square(0))
        b = self._create(square(1))
        c = self._merge([a, b])
        d, e = self._split(c, [square(0), square(1)])

        expected = [
            ("merge", sorted([a.rnb_id, b.rnb_id]), [c.rnb_id]),
            ("split", [c.rnb_id], sorted([d.rnb_id, e.rnb_id])),
        ]
        for rnb_id in [a.rnb_id, c.rnb_id, d.rnb_id]:
            with self.subTest(rnb_id=rnb_id):
                self.assertEqual(self._events(rnb_id), expected)

    def test_co_parent_lineage(self):
        """
        Input: A and B merged into C, and an unrelated building F. B is queried.
        Expected: the merge B took part in, and nothing about F.
        """
        a = self._create(square(0))
        b = self._create(square(1))
        c = self._merge([a, b])
        f = self._create(square(3))

        events = self._get(b.rnb_id)["lineage_events"]

        self.assertEqual(
            [(e["event_type"], e["from"], e["to"]) for e in events],
            [("merge", sorted([a.rnb_id, b.rnb_id]), [c.rnb_id])],
        )
        self.assertNotIn(f.rnb_id, str(events))

    def test_reverted_merge(self):
        """
        Input: A and B merged into C, then the merge is reverted. A and C are queried.
        Expected: the lineage loops back to A and B (a cycle) and the response is
        finite: the merge, then its revert from C back to A and B.
        """
        a = self._create(square(0))
        b = self._create(square(1))
        c = self._merge([a, b])
        self._revert(c)

        expected = [
            ("merge", sorted([a.rnb_id, b.rnb_id]), [c.rnb_id]),
            ("revert_merge", [c.rnb_id], sorted([a.rnb_id, b.rnb_id])),
        ]
        for rnb_id in [a.rnb_id, c.rnb_id]:
            with self.subTest(rnb_id=rnb_id):
                self.assertEqual(self._events(rnb_id), expected)

    def test_reverted_merge_then_merge(self):
        """
        Input: A and B merged into C, the merge is reverted, then A and B are merged
        again into D. D is queried.
        Expected: the three events in order, each listed once.
        """
        a = self._create(square(0))
        b = self._create(square(1))
        c = self._merge([a, b])
        self._revert(c)
        d = self._merge([a, b])

        parents = sorted([a.rnb_id, b.rnb_id])
        self.assertEqual(
            self._events(d.rnb_id),
            [
                ("merge", parents, [c.rnb_id]),
                ("revert_merge", [c.rnb_id], parents),
                ("merge", parents, [d.rnb_id]),
            ],
        )

    def test_reverted_split(self):
        """
        Input: A split into C and D, then the split is reverted. C is queried.
        Expected: the split, then its revert from C and D back to A.
        """
        a = self._create(square(0, width=2))
        c, d = self._split(a, [square(0), square(1)])
        a.refresh_from_db()
        self._revert(a)

        children = sorted([c.rnb_id, d.rnb_id])
        self.assertEqual(
            self._events(c.rnb_id),
            [("split", [a.rnb_id], children), ("revert_split", children, [a.rnb_id])],
        )

    def test_sibling_lineage_excluded(self):
        """
        Input: A split into C and D, then D and F merged into G. C is queried.
        Expected: only the split, from its parent A: the merge of its sibling D is
        neither an ancestor nor a descendant event of C.
        """
        a = self._create(square(0, width=2))
        f = self._create(square(2))
        c, d = self._split(a, [square(0), square(1)])
        g = self._merge([d, f])

        self.assertEqual(
            self._events(c.rnb_id),
            [("split", [a.rnb_id], sorted([c.rnb_id, d.rnb_id]))],
        )
        self.assertEqual(
            self._events(g.rnb_id),
            [
                ("split", [a.rnb_id], sorted([c.rnb_id, d.rnb_id])),
                ("merge", sorted([d.rnb_id, f.rnb_id]), [g.rnb_id]),
            ],
        )

    def test_co_parent_ancestors(self):
        """
        Input: A and B merged into C, then C and D merged into E. D is queried.
        Expected: only the merge into E: D is a co-parent of C, so the merge which
        created C is not part of D's lineage. E gets both merges.
        """
        a = self._create(square(0))
        b = self._create(square(1))
        d = self._create(square(2))
        c = self._merge([a, b])
        e = self._merge([c, d])

        merge_into_e = ("merge", sorted([c.rnb_id, d.rnb_id]), [e.rnb_id])
        self.assertEqual(self._events(d.rnb_id), [merge_into_e])
        self.assertEqual(
            self._events(e.rnb_id),
            [("merge", sorted([a.rnb_id, b.rnb_id]), [c.rnb_id]), merge_into_e],
        )

    def test_reverted_merge_co_parent(self):
        """
        Input: A and B merged into C, the merge is reverted, then A and Z merged into W.
        Z is queried.
        Expected: only the merge into W: the reverted merge of A and B is not part of
        Z's lineage.
        """
        a = self._create(square(0))
        b = self._create(square(1))
        z = self._create(square(-1))
        c = self._merge([a, b])
        self._revert(c)
        w = self._merge([a, z])

        self.assertEqual(
            self._events(z.rnb_id),
            [("merge", sorted([a.rnb_id, z.rnb_id]), [w.rnb_id])],
        )

    def test_merge_without_child(self):
        """
        Input: A and B deactivated by a merge event whose child was lost (state of some
        merges made in prod on 2025-02-25, where the child was rewritten without
        history). A is queried.
        Expected: the merge is listed, from A and B, with an empty "to".
        """
        a = self._create(square(0))
        b = self._create(square(1))
        event_id = uuid.uuid4()
        for bdg in [a, b]:
            bdg.refresh_from_db()
            bdg.is_active = False
            bdg.event_type = "merge"
            bdg.event_id = event_id
            bdg._dangerously_save_forever()

        self.assertEqual(
            self._events(a.rnb_id), [("merge", sorted([a.rnb_id, b.rnb_id]), [])]
        )

    def test_event_author_and_origin(self):
        """
        Input: A and B merged into C by a contributor, then the merge is reverted by
        the RNB team, without organization. C is queried.
        Expected: each event gives its own origin and author.
        """
        a = self._create(square(0))
        b = self._create(square(1))
        c = self._merge([a, b])
        self._revert(c)

        events = self._get(c.rnb_id)["lineage_events"]

        self.assertEqual(
            [(e["event_type"], e["event_origin"], e["author"]) for e in events],
            [
                (
                    "merge",
                    {"type": "contribution", "id": 1},
                    {
                        "id": self.user.id,
                        "username": "ju_sig",
                        "organization_name": "Mairie de Dreux",
                        "organization_short_name": "Dreux",
                    },
                ),
                (
                    "revert_merge",
                    {"type": "rollback", "id": None},
                    {
                        "id": self.team_rnb.id,
                        "username": "RNB",
                        "organization_name": None,
                        "organization_short_name": None,
                    },
                ),
            ],
        )

    def test_snapshot_is_repeatable_read(self):
        """
        Input: A and B merged into C, A is queried while capturing queries.
        Expected: the transaction is set to REPEATABLE READ right after BEGIN (Postgres
        accepts it only before any other query of the transaction), and the three
        queries of about_id run after it, before COMMIT: they read one snapshot.
        """
        a = self._create(square(0))
        b = self._create(square(1))
        self._merge([a, b])

        with CaptureQueriesContext(connection) as queries:
            self._get(a.rnb_id)

        sqls = [query["sql"] for query in queries.captured_queries]
        start = sqls.index("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        end = sqls.index("COMMIT", start)
        self.assertEqual(sqls[start - 1], "BEGIN")
        snapshot_sqls = sqls[start + 1 : end]
        self.assertEqual(len(snapshot_sqls), 3)
        self.assertIn("FROM batid_building AS bdg", snapshot_sqls[0])
        self.assertIn("next_bdg", snapshot_sqls[1])
        self.assertIn("upward", snapshot_sqls[2])
