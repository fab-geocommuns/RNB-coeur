import json
import uuid
from copy import deepcopy
from datetime import datetime
from enum import Enum
from typing import Optional, cast

from api_alpha.typeddict import SplitCreatedBuilding
from batid.exceptions import (
    DatabaseInconsistency,
    EventUnknown,
    ForbiddenDjangoNativeFunction,
    NotEnoughBuildings,
    OperationOnInactiveBuilding,
    RevertNotAllowed,
)
from batid.services.bdg_status import BuildingStatus as BuildingStatusModel
from batid.services.building_overlap import check_building_overlap
from batid.services.rnb_id import generate_rnb_id
from batid.services.user import check_and_increment_contribution_count
from batid.utils.db import from_now_to_infinity
from batid.utils.geo import assert_new_shape_is_close_enough, assert_shape_is_valid
from batid.validators import validate_one_ext_id
from django.contrib.auth.models import User
from django.contrib.gis.db import models
from django.contrib.gis.geos import GEOSGeometry, Point
from django.contrib.postgres.fields import ArrayField, DateTimeRangeField
from django.contrib.postgres.indexes import GinIndex, GistIndex
from django.db import connection, transaction
from django.db.models import CheckConstraint, F, Func, Q, UniqueConstraint
from django.db.models.functions import Lower
from django.db.models.indexes import Index

from .others import Address, SummerChallenge


class EventType(str, Enum):
    """
    the possible event types
    creation: the building is created for the first time
    update: some fields of an existing building are modified
    deactivation: the rnb id is deactivated, because the corresponding building had no reason to be in the RNB in the first place
    WARNING : a deactivation is different from a real building demolition, which would be a change of the status (a thus an event_type: update).
    merge: two or more buildings are merged into one
    split: one building is split into two or more"""

    CREATION = "creation"
    REVERT_CREATION = "revert_creation"
    DEACTIVATION = "deactivation"
    # should have been REVERT_DEACTIVATION
    REACTIVATION = "reactivation"
    UPDATE = "update"
    REVERT_UPDATE = "revert_update"
    MERGE = "merge"
    REVERT_MERGE = "revert_merge"
    SPLIT = "split"
    REVERT_SPLIT = "revert_split"

    @classmethod
    def values(cls):
        return [e.value for e in cls]


class BuildingAbstract(models.Model):
    rnb_id = models.CharField(max_length=12, null=False, unique=True, db_index=True)
    point = models.PointField(null=True, spatial_index=True, srid=4326)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    shape = models.GeometryField(null=True, spatial_index=True, srid=4326)
    ext_ids = models.JSONField(null=True)
    event_origin = models.JSONField(null=True)
    # temporal table field
    sys_period = DateTimeRangeField(null=False, default=from_now_to_infinity)
    # in case of building merge, we want in the future to keep the list of the parent buildings
    # not implemented for now
    parent_buildings = models.JSONField(null=True)
    # enum field for the building status
    status = models.CharField(
        choices=BuildingStatusModel.TYPES_CHOICES,
        null=False,
        max_length=30,
        default=BuildingStatusModel.DEFAULT_STATUS,
    )
    # an event can modify several buildings at once
    # all the buildings modified by the same event will have the same event_id
    event_id = models.UUIDField(null=True, db_index=True)
    event_type = models.CharField(
        choices=[(e.value, e.value) for e in EventType],
        max_length=15,
        null=True,
    )
    # the user at the origin of the event
    event_user = models.ForeignKey(User, on_delete=models.PROTECT, null=True)
    # in case of a revert operation, the event_id of the reverted event
    revert_event_id = models.UUIDField(null=True, db_index=True)
    # only currently active buildings are considered part of the RNB
    is_active = models.BooleanField(db_index=True, default=True)
    # the building <> address link: it contains batid_address.internal_id values
    addresses_internal_id = ArrayField(models.BigIntegerField(), null=True)
    validated_by = ArrayField(models.IntegerField(), null=True, default=list)

    class Meta:
        abstract = True


class PGPoint(Func):
    function = "point"
    template = "%(function)s(%(expressions)s)"
    output_field = models.Field()


class BuildingQuerySet(models.QuerySet):
    # Locks Django's native queryset write operations on Building.
    # All building writes must go through the RNB business functions:
    # Building.create_new(), building.update(), building.deactivate(), ...

    def _check_native_functions_allowed(self, function_name: str):
        if not getattr(self.model, "_native_functions_allowed", False):
            raise ForbiddenDjangoNativeFunction(
                f"{function_name} is forbidden on Building. "
                "Buildings must be written through the RNB business functions: "
                "Building.create_new(), building.update(), building.deactivate(), ..."
            )

    def update(self, **kwargs):
        self._check_native_functions_allowed("QuerySet.update()")
        return super().update(**kwargs)

    def delete(self):
        # No test bypass here: deleting a building row is impossible in any
        # environment, the prevent_building_deletion() Postgres trigger blocks it.
        raise ForbiddenDjangoNativeFunction(
            "QuerySet.delete() is forbidden on Building. A building is never "
            "deleted from the RNB: deactivate it with building.deactivate() instead."
        )

    def bulk_create(self, *args, **kwargs):
        self._check_native_functions_allowed("QuerySet.bulk_create()")
        return super().bulk_create(*args, **kwargs)

    def bulk_update(self, *args, **kwargs):
        self._check_native_functions_allowed("QuerySet.bulk_update()")
        return super().bulk_update(*args, **kwargs)


class Building(BuildingAbstract):
    # Django's native write functions are locked on this model: creating, updating
    # or deleting a building must go through the RNB dedicated functions
    # (create_new, update, deactivate, ...) which guarantee the correct filling
    # of the database (event_id, event_type, event_user, history).
    # Tests are allowed to use the native functions: the test runner
    # (app.test_runner.RNBTestRunner) sets this flag to True. The only exception
    # is delete(), forbidden everywhere including in tests.
    _native_functions_allowed = False

    # We define a custom object manager to lock bulk_create, bulk_update functions
    objects = BuildingQuerySet.as_manager()

    # this only exists to make it possible for the Django ORM to access the associated addresses
    # but this field is read-only : you should not attempt to save a building/address association through this field
    # use the business functions (create_new, update, ...), which write in the correct place (addresses_internal_id).
    # It joins on batid_address.internal_id, through addresses_internal_id.
    addresses_internal_read_only = models.ManyToManyField(  # type: ignore[var-annotated]
        "Address",
        blank=True,
        related_name="buildings_internal_read_only",
        through="BuildingAddressesInternalIdReadOnly",
    )
    validated_by_read_only = models.ManyToManyField(  # type: ignore[var-annotated]
        User,
        blank=True,
        related_name="buildings_validated_by_read_only",
        through="BuildingValidatedByReadOnly",
    )

    def save(self, *args, **kwargs):
        if not Building._native_functions_allowed:
            raise ForbiddenDjangoNativeFunction(
                "save() is forbidden on Building. Create or update buildings with the "
                "RNB dedicated functions: Building.create_new(), building.update(), ..."
            )
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        # No test bypass here: deleting a building row is impossible in any
        # environment, the prevent_building_deletion() Postgres trigger blocks it.
        raise ForbiddenDjangoNativeFunction(
            "delete() is forbidden on Building. A building is never deleted from "
            "the RNB: deactivate it with building.deactivate() instead."
        )

    def _dangerously_save_forever(self, *args, **kwargs):
        """
        The only authorized way to persist a building, reserved to the RNB business
        functions of this class. "Forever" is literal: any write enters the RNB
        history permanently, nothing is ever erased.
        """
        super().save(*args, **kwargs)

    def _lock_and_refresh(self):
        """
        Locks the building row until the end of the current transaction and
        reloads this instance from it. Every RNB business function that checks
        the building state (is_active, event_type, ...) before writing must call
        this first: concurrent writes on the same building are then serialized by
        Postgres, the second one waits for the first commit and re-reads the fresh
        state, so its check fails instead of overwriting (issue #955).
        Plain reads (SELECT without FOR UPDATE) are never blocked.
        Any unsaved in-memory change on this instance is discarded.
        """
        self.refresh_from_db(from_queryset=Building.objects.select_for_update())

    @staticmethod
    def _get_locked(rnb_id: str) -> "Building":
        """
        Returns the current version of a building, locked until the end of the
        current transaction (see _lock_and_refresh).
        """
        return Building.objects.select_for_update().get(rnb_id=rnb_id)

    def contains_ext_id(
        self, source: str, source_version: Optional[str], id: str
    ) -> bool:
        if not self.ext_ids:
            return False

        for ext_id in self.ext_ids:
            if (
                ext_id["source"] == source
                and ext_id["source_version"] == source_version
                and ext_id["id"] == id
            ):
                return True

        return False

    def point_geojson(self):
        # todo : is there a better way to go from a PointField to geojson dict ?
        # We are doing points > dict > json str > dict. It is inefficient.
        return json.loads(self.point.transform(4326, clone=True).geojson)

    def shape_geojson(self):
        if not self.shape:
            return None

        # todo : is there a better way to go from a GeometryField to geojson dict ?
        # We are doing points > dict > json str > dict. It is inefficient.
        return json.loads(self.shape.transform(4326, clone=True).geojson)

    def ads_geojson(self):
        return json.loads(self.point.transform(4326, clone=True).geojson)

    def point_lat(self):
        return self.point_geojson()["coordinates"][1]

    def point_lng(self):
        return self.point_geojson()["coordinates"][0]

    @transaction.atomic
    def deactivate(self, user: User, event_origin, revert_event_id=None):
        """
        IMPORTANT NOTICE: this method must only be used in the case the building was never meant to be in the RNB.
        eg: some trees were visually considered as a building and added to the RNB.
        ----
        It is not expected to delete anything in the RNB, as it would break our capacity to audit its history.
        This deactivate method is used to mark a RNB_ID as inactive, with an associated event_type "deactivation"

        revert_event_id is expected when reverting a reactivation.
        """
        self._lock_and_refresh()
        check_and_increment_contribution_count(user)

        if self.is_active:
            new_event_id = uuid.uuid4()
            self.event_type = EventType.DEACTIVATION.value
            self.revert_event_id = revert_event_id
            self.is_active = False
            self.event_id = new_event_id
            self.event_user = user
            self.event_origin = event_origin
            self._dangerously_save_forever()

            if isinstance(event_origin, dict):
                source = event_origin.get("source")
                if source == "contribution":
                    SummerChallenge.score_deactivation(
                        user, self.point, self.rnb_id, self.event_id
                    )
        else:
            raise OperationOnInactiveBuilding(
                f"Impossible de désactiver un identifiant déjà inactif : {self.rnb_id}"
            )

    @transaction.atomic
    @staticmethod
    def revert_creation(
        user: User,
        event_origin: dict,
        event_id_to_revert: uuid.UUID,
    ) -> uuid.UUID:
        """a wrapper around the existing deactivate method, to deactivate a building based on an event_id"""
        buildings_to_revert = BuildingWithHistory.get_by_event_id(event_id_to_revert)
        building_to_revert = buildings_to_revert[0]

        if building_to_revert.event_type != EventType.CREATION.value:
            raise RevertNotAllowed("The event_id does not correspond to a creation.")

        if len(buildings_to_revert) != 1:
            raise DatabaseInconsistency(
                "A building creation involves exactly one building."
            )

        rnb_id = building_to_revert.rnb_id

        # lock the current version BEFORE checking the event history: a
        # concurrent write on this building would otherwise slip in between
        # the check and our write
        building = Building._get_locked(rnb_id)

        if not Event.event_can_be_reverted_immediately(event_id_to_revert):
            raise RevertNotAllowed(
                "Impossible to revert the building creation, because it has been modified."
            )

        new_event_id = uuid.uuid4()
        building.event_type = EventType.REVERT_CREATION.value
        building.revert_event_id = event_id_to_revert
        building.event_id = new_event_id
        building.is_active = False
        building.event_user = user
        building.event_origin = event_origin
        building._dangerously_save_forever()

        return new_event_id

    @transaction.atomic
    def reactivate(self, user: User, event_origin, revert_event_id=None):
        """
        This method allows a user to undo a RNB ID deactivation made by mistake.
        We may add some checks in the future, like only allowing to reactivate a recently deactivated ID.
        """
        self._lock_and_refresh()
        check_and_increment_contribution_count(user)

        if self.is_active == False and self.event_type == EventType.DEACTIVATION.value:
            self.event_type = EventType.REACTIVATION.value
            self.is_active = True
            self.revert_event_id = revert_event_id if revert_event_id else self.event_id
            self.event_id = uuid.uuid4()
            self.event_user = user
            self.event_origin = event_origin
            self._dangerously_save_forever()
        else:
            raise RevertNotAllowed()

    @transaction.atomic
    @staticmethod
    def revert_deactivation(
        user: User,
        event_origin: dict,
        event_id_to_revert: uuid.UUID,
    ) -> uuid.UUID:
        """a wrapper around the existing reactivate method, to reactivate a building based on an event_id"""
        buildings_to_revert = BuildingWithHistory.get_by_event_id(event_id_to_revert)

        if len(buildings_to_revert) != 1:
            raise DatabaseInconsistency(
                "A building deactivation involves exactly one building."
            )

        building_to_revert = buildings_to_revert[0]

        if building_to_revert.event_type != EventType.DEACTIVATION.value:
            raise RevertNotAllowed(
                "The event_id does not correspond to a deactivation."
            )

        # lock the current version BEFORE checking the event history (see revert_creation)
        current_building = Building._get_locked(building_to_revert.rnb_id)

        if not Event.event_can_be_reverted_immediately(event_id_to_revert):
            raise RevertNotAllowed(
                "Impossible to revert the building deactivation, because it has been modified."
            )

        current_building.reactivate(user, event_origin)

        # reactivate() always assigns a new event_id (or raises), so it is never None here
        return cast(uuid.UUID, current_building.event_id)

    @transaction.atomic
    @staticmethod
    def revert_reactivation(
        user: User,
        event_origin: dict,
        event_id_to_revert: uuid.UUID,
    ) -> uuid.UUID:
        buildings_to_revert = BuildingWithHistory.get_by_event_id(event_id_to_revert)

        if len(buildings_to_revert) != 1:
            raise DatabaseInconsistency(
                "A building reactivation involvles exactly one building."
            )

        building_to_revert = buildings_to_revert[0]

        if building_to_revert.event_type != EventType.REACTIVATION.value:
            raise RevertNotAllowed(
                "The event_id does not correspond to a reactivation."
            )

        # lock the current version BEFORE checking the event history (see revert_creation)
        current_building = Building._get_locked(building_to_revert.rnb_id)

        if not Event.event_can_be_reverted_immediately(event_id_to_revert):
            raise RevertNotAllowed(
                "Impossible to revert the building reactivation, because it has been modified."
            )

        current_building.deactivate(
            user, event_origin, revert_event_id=event_id_to_revert
        )
        # deactivate() always assigns a new event_id (or raises), so it is never None here
        return cast(uuid.UUID, current_building.event_id)

    @transaction.atomic
    def update(
        self,
        user: User,
        event_origin: dict | None,
        status: str | None,
        addresses_cle_interop: list | None,
        ext_ids: list | None = None,
        shape: GEOSGeometry | None = None,
        validate: bool | None = None,
    ):
        # the "identical" comparison and the is_active check below must be made
        # against the current state of the building, not the caller's instance
        self._lock_and_refresh()
        check_and_increment_contribution_count(user)

        # Compared by internal_id: a key may resolve to an address holding it in
        # another case, or holding another key (found by its BAN ID).
        # The keys are resolved locally first. The BAN is queried for the keys
        # unknown locally only once the update is known to be allowed: a
        # forbidden update is refused without querying the BAN nor creating
        # addresses
        update_checked = False
        addresses_internal_id = Address.local_internal_ids(addresses_cle_interop)
        if addresses_internal_id is None and addresses_cle_interop is not None:
            self._check_update_allowed(shape)
            update_checked = True
            addresses_internal_id = Address.internal_ids_creating_if_needed(
                addresses_cle_interop
            )

        building_identical = (
            (status is None or status == self.status)
            and (
                addresses_internal_id is None
                or set(addresses_internal_id) == set(self.addresses_internal_id or [])
            )
            and (shape is None or shape == self.shape)
        )

        ext_ids_identical = ext_ids is None or ext_ids == self.ext_ids

        if building_identical and ext_ids_identical and validate is None:
            # Nothing happens at all
            return

        # whether this update is a genuinely new validation by this user
        # (used to avoid scoring a no-op re-validation in the Summer Challenge)
        newly_validated = False

        if not building_identical:
            # the building itself is updated, so existing validations are removed
            validated_by: list[int] = []

            if validate:
                # this is a building update + a validation in the same request
                validated_by.append(user.id)
                newly_validated = True
        else:

            # The building itself (status, shape, adresses) dit not change
            # Still, the update can concern a validation and/or and ext_ids change

            validated_by = self.validated_by or []

            if validate:
                # The building is being validated
                if user.id not in validated_by:
                    validated_by.append(user.id)
                    newly_validated = True
            elif validate is False and user.id in validated_by:
                # the existing validation of this user is removed
                validated_by.remove(user.id)
            elif ext_ids_identical:
                # No update at all
                return

        self.validated_by = validated_by

        if not update_checked:
            self._check_update_allowed(shape)

        self.event_type = "update"
        self.event_id = uuid.uuid4()
        self.event_user = user
        self.event_origin = event_origin
        self.revert_event_id = None

        # Summer Challenge! Only contributions are scored: update() is also
        # called by imports and data fixes (eg. the replacement of obsolete BAN
        # addresses), which must not count as contributions
        is_contribution = (
            isinstance(event_origin, dict)
            and event_origin.get("source") == "contribution"
        )

        if status is not None and self.status != status:
            self.status = status
            if is_contribution:
                SummerChallenge.score_status(
                    user, self.point, self.rnb_id, self.event_id
                )

        if ext_ids is not None:
            self.ext_ids = ext_ids

        if shape is not None and self.shape != shape:
            self.shape = shape
            self.point = shape.point_on_surface
            if is_contribution:
                SummerChallenge.score_shape(
                    user, self.point, self.rnb_id, self.event_id
                )

        if addresses_internal_id is not None:
            if is_contribution and self.addresses_internal_id != addresses_internal_id:
                SummerChallenge.score_address(
                    user, self.point, self.rnb_id, self.event_id
                )

            self.addresses_internal_id = addresses_internal_id

        if is_contribution and newly_validated:
            SummerChallenge.score_validation(
                user, self.point, self.rnb_id, self.event_id
            )

        self._dangerously_save_forever()

    def _check_update_allowed(self, shape: GEOSGeometry | None) -> None:
        """Raise if the building can not be updated: it is inactive, or the new
        shape is invalid, too far from the current one or overlaps another
        building."""
        if not self.is_active:
            raise OperationOnInactiveBuilding(
                f"Impossible de mettre à jour un identifiant inactif : {self.rnb_id}"
            )
        if shape:
            assert_shape_is_valid(shape)
            if self.shape:
                assert_new_shape_is_close_enough(self.shape, shape)

            check_building_overlap(shape, exclude_rnb_id=self.rnb_id)

    @transaction.atomic
    @staticmethod
    def revert_update(
        user: User, event_origin: dict, event_id_to_revert: uuid.UUID
    ) -> uuid.UUID:
        buildings_to_revert = BuildingWithHistory.get_by_event_id(event_id_to_revert)

        if len(buildings_to_revert) != 1:
            raise DatabaseInconsistency(
                "A building update involves exactly one building."
            )

        building_to_revert = buildings_to_revert[0]

        if building_to_revert.event_type != EventType.UPDATE.value:
            raise RevertNotAllowed("The event_id does not correspond to an update.")

        # get prior version of the building
        building_prior_versions = (
            BuildingWithHistory.objects.order_by("-sys_period")
            .filter(rnb_id=building_to_revert.rnb_id)
            .filter(sys_period__lt=building_to_revert.sys_period)
        )
        building_prior_version = building_prior_versions[0]

        # lock the current version BEFORE checking the event history (see revert_creation)
        building_to_revert = Building._get_locked(building_prior_version.rnb_id)

        if not Event.event_can_be_reverted_immediately(event_id_to_revert):
            raise RevertNotAllowed(
                "Impossible to revert the building update, because it has been modified."
            )

        new_event_id = uuid.uuid4()

        building_to_revert.is_active = True
        building_to_revert.event_type = EventType.REVERT_UPDATE.value
        building_to_revert.event_id = new_event_id
        building_to_revert.event_user = user
        building_to_revert.event_origin = event_origin
        building_to_revert.revert_event_id = event_id_to_revert
        building_to_revert.point = building_prior_version.point
        building_to_revert.shape = building_prior_version.shape
        building_to_revert.ext_ids = building_prior_version.ext_ids
        building_to_revert.parent_buildings = building_prior_version.parent_buildings
        building_to_revert.status = building_prior_version.status
        building_to_revert.is_active = (
            building_prior_version.is_active
        )  # expected to be True anyway
        building_to_revert.addresses_internal_id = (
            building_prior_version.addresses_internal_id
        )
        building_to_revert._dangerously_save_forever()

        return new_event_id

    @staticmethod
    def add_ext_id(
        existing_ext_ids: list | None,
        source: str,
        source_version: Optional[str],
        id: str,
        created_at: str,
    ) -> list[dict]:
        ext_id = {
            "source": source,
            "source_version": source_version,
            "id": id,
            "created_at": created_at,
        }

        validate_one_ext_id(ext_id)

        if not existing_ext_ids:
            existing_ext_ids = []

        # we don't want to directly modify existing_ext_ids
        # in case it is a reference to the object ext_ids
        existing_ext_ids = deepcopy(existing_ext_ids)

        existing_ext_ids.append(ext_id)
        new_ext_ids = sorted(existing_ext_ids, key=lambda k: k["created_at"])
        return new_ext_ids

    @staticmethod
    @transaction.atomic
    def create_new(
        user: User,
        event_origin: dict | None,
        status: str,
        addresses_cle_interop: list,
        shape: GEOSGeometry,
        ext_ids: list,
        is_valid: bool = False,
    ):
        check_and_increment_contribution_count(user)

        if (
            not event_origin
            or not status
            or addresses_cle_interop is None
            or not shape
            or ext_ids is None
        ):
            raise Exception("Missing information to create a new building")

        assert_shape_is_valid(shape)
        check_building_overlap(shape)

        # the Point branch and point_on_surface both always yield a Point
        point = cast(
            Point, shape if shape.geom_type == "Point" else shape.point_on_surface
        )
        rnb_id = generate_rnb_id()
        event_id = uuid.uuid4()

        # Summer Challenge!
        SummerChallenge.score_creation(user, point, rnb_id, event_id)

        # Summer Challenge!
        if is_valid:
            SummerChallenge.score_validation(user, point, rnb_id, event_id)

        addresses_internal_id = Address.internal_ids_creating_if_needed(
            addresses_cle_interop
        )

        if addresses_internal_id:
            # Summer Challenge!
            SummerChallenge.score_address(user, point, rnb_id, event_id)

        building = Building(
            rnb_id=rnb_id,
            point=point,
            shape=shape,
            ext_ids=ext_ids,
            event_origin=event_origin,
            status=status,
            event_id=event_id,
            event_type=EventType.CREATION.value,
            event_user=user,
            is_active=True,
            addresses_internal_id=addresses_internal_id,
            validated_by=[user.id] if is_valid else [],
        )
        building._dangerously_save_forever()
        return building

    @staticmethod
    @transaction.atomic
    def merge(buildings: list, user, event_origin, status, addresses_cle_interop):
        check_and_increment_contribution_count(user)

        from batid.utils.geo import merge_contiguous_shapes

        if not isinstance(buildings, list) or len(buildings) < 2:
            raise NotEnoughBuildings()

        if any([not building.is_active for building in buildings]):
            raise OperationOnInactiveBuilding(
                "Impossible de fusionner des identifiants inactifs"
            )

        event_id = uuid.uuid4()
        parent_buildings = [building.rnb_id for building in buildings]
        merged_shape = merge_contiguous_shapes(
            [GEOSGeometry(building.shape) for building in buildings if building.shape]
        )
        merged_ext_ids = [
            ext_id for building in buildings for ext_id in building.ext_ids or []
        ]
        # remove eventual duplicates
        merged_ext_ids = [
            ext_id
            for i, ext_id in enumerate(merged_ext_ids)
            if ext_id not in merged_ext_ids[i + 1 :]
        ]

        addresses_internal_id = Address.internal_ids_creating_if_needed(
            addresses_cle_interop
        )

        def remove_existing_builing(building):
            building.is_active = False
            building.event_type = EventType.MERGE.value
            building.event_id = event_id
            building.revert_event_id = None
            building.event_user = user
            building.event_origin = event_origin
            building._dangerously_save_forever()

        for building in buildings:
            remove_existing_builing(building)

        # Create the new merged building
        building = Building()
        building.rnb_id = generate_rnb_id()
        building.status = status
        building.is_active = True
        building.event_type = EventType.MERGE.value
        building.event_id = event_id
        building.event_user = user
        building.event_origin = event_origin
        building.parent_buildings = parent_buildings
        building.addresses_internal_id = addresses_internal_id
        building.shape = merged_shape
        building.point = merged_shape.point_on_surface
        building.ext_ids = merged_ext_ids
        building._dangerously_save_forever()

        SummerChallenge.score_merge(user, building.point, building.rnb_id, event_id)

        return building

    @transaction.atomic
    @staticmethod
    def revert_merge(
        user: User,
        event_origin: dict,
        event_id_to_revert: uuid.UUID,
    ) -> uuid.UUID:
        if not Event.event_can_be_reverted_immediately(event_id_to_revert):
            raise RevertNotAllowed(
                "Impossible to revert the building merge, because it has been modified."
            )

        buildings_to_revert = BuildingWithHistory.get_by_event_id(event_id_to_revert)

        # should not happen, a merge involves at least 3 buildings
        if len(buildings_to_revert) < 3:
            raise DatabaseInconsistency(
                "A merge must involve at least 3 buildings (2 parents and 1 child)."
            )

        if any([b.event_type != EventType.MERGE.value for b in buildings_to_revert]):
            raise DatabaseInconsistency(
                "Something wrong is going on there, all rows of this event are expected to be 'merge'."
            )

        deactivated_buildings_rnb_id = [
            b.rnb_id for b in buildings_to_revert if not b.is_active
        ]
        [created_building_rnb_id] = [
            b.rnb_id for b in buildings_to_revert if b.is_active
        ]

        new_event_id = uuid.uuid4()

        for rnb_id in deactivated_buildings_rnb_id:
            building = Building.objects.get(rnb_id=rnb_id)
            building.is_active = True
            building.event_type = EventType.REVERT_MERGE.value
            building.event_id = new_event_id
            building.event_user = user
            building.event_origin = event_origin
            building.revert_event_id = event_id_to_revert
            building._dangerously_save_forever()

        created_building = Building.objects.get(rnb_id=created_building_rnb_id)
        created_building.is_active = False
        created_building.event_type = EventType.REVERT_MERGE.value
        created_building.event_id = new_event_id
        created_building.event_user = user
        created_building.event_origin = event_origin
        created_building.revert_event_id = event_id_to_revert
        created_building._dangerously_save_forever()

        return new_event_id

    @transaction.atomic
    def split(
        self,
        created_buildings: list[SplitCreatedBuilding],
        user: User,
        event_origin: dict,
    ):
        check_and_increment_contribution_count(user)

        if not event_origin or not user:
            raise Exception("Missing information to split the building")

        if not self.is_active:
            raise OperationOnInactiveBuilding(
                f"Impossible de diviser un identifiant inactif : {self.rnb_id}"
            )

        if not isinstance(created_buildings, list) or len(created_buildings) < 2:
            raise NotEnoughBuildings()

        event_id = uuid.uuid4()

        # deactivate the parent building
        self.is_active = False
        self.event_type = EventType.SPLIT.value
        self.event_id = event_id
        self.revert_event_id = None
        self.event_user = user
        self.event_origin = event_origin
        self._dangerously_save_forever()

        def create_child_building(
            status: str, addresses_cle_interop: list[str], shape: str
        ):
            addresses_cle_interop = list(set(addresses_cle_interop))
            addresses_internal_id = Address.internal_ids_creating_if_needed(
                addresses_cle_interop
            )
            geos_shape = GEOSGeometry(shape)
            assert_shape_is_valid(geos_shape)
            if self.shape:
                assert_new_shape_is_close_enough(self.shape, geos_shape, max_dist=100)

            check_building_overlap(geos_shape)

            child_building = Building()
            child_building.rnb_id = generate_rnb_id()
            child_building.status = status
            child_building.is_active = True
            child_building.event_type = EventType.SPLIT.value
            child_building.event_id = event_id
            child_building.event_user = user
            child_building.event_origin = event_origin
            child_building.parent_buildings = [self.rnb_id]
            child_building.addresses_internal_id = addresses_internal_id
            child_building.shape = geos_shape
            child_building.point = geos_shape.point_on_surface
            child_building.ext_ids = self.ext_ids
            child_building._dangerously_save_forever()

            return child_building

        child_buildings = []

        for building_info in created_buildings:
            status = building_info["status"]
            addresses_cle_interop = building_info["addresses_cle_interop"]
            shape = building_info["shape"]
            child_buildings.append(
                create_child_building(status, addresses_cle_interop, shape)
            )

        SummerChallenge.score_split(user, self.point, self.rnb_id, event_id)

        return child_buildings

    @transaction.atomic
    @staticmethod
    def revert_split(
        user: User,
        event_origin: dict,
        event_id_to_revert: uuid.UUID,
    ) -> uuid.UUID:
        if not Event.event_can_be_reverted_immediately(event_id_to_revert):
            raise RevertNotAllowed(
                "Impossible to revert the building split, because it has been modified."
            )

        buildings_to_revert = BuildingWithHistory.get_by_event_id(event_id_to_revert)

        # should not happen, split involves at least 3 buildings
        if len(buildings_to_revert) < 3:
            raise DatabaseInconsistency(
                "A split must involve at least 3 buildings (1 parent and 2 childs)."
            )

        if any([b.event_type != EventType.SPLIT.value for b in buildings_to_revert]):
            raise DatabaseInconsistency(
                "Something wrong is going on there, all rows of this event are expected to be 'split'."
            )

        [split_parent] = [b for b in buildings_to_revert if not b.is_active]
        split_childs = [b for b in buildings_to_revert if b.is_active]

        new_event_id = uuid.uuid4()

        for building in split_childs:
            current_building = Building.objects.get(rnb_id=building.rnb_id)
            current_building.is_active = False
            current_building.event_type = EventType.REVERT_SPLIT.value
            current_building.event_id = new_event_id
            current_building.event_user = user
            current_building.event_origin = event_origin
            current_building.revert_event_id = event_id_to_revert
            current_building._dangerously_save_forever()

        current_split_parent = Building.objects.get(rnb_id=split_parent.rnb_id)
        current_split_parent.is_active = True
        current_split_parent.event_type = EventType.REVERT_SPLIT.value
        current_split_parent.event_id = new_event_id
        current_split_parent.event_user = user
        current_split_parent.event_origin = event_origin
        current_split_parent.revert_event_id = event_id_to_revert
        current_split_parent._dangerously_save_forever()

        return new_event_id

    class Meta:
        # ordering = ["rnb_id"]
        indexes = [
            GinIndex(
                fields=["event_origin"], name="bdg_event_origin_idx", fastupdate=False
            ),
            GinIndex(
                fields=["addresses_internal_id"],
                name="bdg_addresses_internal_id_idx",
                fastupdate=False,
            ),
            models.Index(fields=("status",), name="bdg_status_idx"),
            GinIndex(fields=("ext_ids",), name="bdg_ext_ids_idx", fastupdate=False),
            # lower is used to create an index on the start of the time range
            Index(Lower("sys_period"), name="bdg_sys_period_start_idx"),
            models.Index(fields=("event_type",), name="bdg_event_type_idx"),
            GinIndex(
                fields=["parent_buildings"],
                name="bdg_parent_buildings_idx",
                fastupdate=False,
            ),
            models.Index(fields=["event_id"], name="bdg_event_id_idx"),
            models.Index(
                fields=(
                    "is_active",
                    "status",
                ),
                name="batid_building_active_status",
            ),
            # this index is a bit strange for performance reasons
            # we need to write queries that filter both on point (geometry) and on the building id
            # queries look like point && bbox and id > XXX
            # treating the id as a geographical point (point(id, 0)) allows us to create a gist index
            # on both point and id columns.
            # queries can be written like point && bbox AND point(id,0) >> point(XXX, 0) order by point(id, 0) <-> point(XXX, 0)
            # tests with the btree_gist extension have been disapointing, so we ended up using this solution.
            GistIndex(
                F("point"),
                PGPoint(F("id"), 0),
                name="bdg_point_id_gist_idx",
            ),
        ]
        constraints = [
            # a DB level constraint on the authorized values for the event_type columns
            CheckConstraint(
                condition=Q(event_type__in=EventType.values()),
                name="valid_event_type_check",
            ),
        ]


class BuildingWithHistory(BuildingAbstract):
    # this read-only model is used to access the corresponding view
    # it contains current AND previous versions of the buildings
    class Meta:
        managed = False
        # We could add an default ordering based on the temporal field (https://docs.djangoproject.com/en/4.2/ref/models/options/#ordering). It almost sure we will have to present chronologically the history of a building
        db_table = "batid_building_with_history"

    @staticmethod
    def get_by_event_id(event_id: uuid.UUID) -> list:
        return list(
            BuildingWithHistory.objects.filter(event_id=event_id).order_by("rnb_id")
        )


class Event:
    @staticmethod
    def get_event_type(event_id: uuid.UUID) -> str | None:
        building = BuildingWithHistory.objects.all().filter(event_id=event_id).first()

        if building is None:
            raise EventUnknown(f'The event_id "{event_id}" is not in the RNB database')

        return building.event_type

    @staticmethod
    def event_can_be_reverted_immediately(event_id) -> bool:
        """the event can be immediately reverted"""
        if not BuildingHistoryOnly.objects.all().filter(event_id=event_id).exists():
            # event can be reverted if the event_id is not is the history table => it means nothing happend after
            return True

        # if all the child events have been reverted, we can revert this one
        child_events = Event.child_events_from_event_id(event_id)
        return all(
            [
                Event.event_has_been_reverted(e) or Event.event_is_a_revert(e)
                for e in child_events
            ]
        )

    @staticmethod
    def event_datetime(event_id: uuid.UUID) -> datetime | None:
        building = BuildingWithHistory.objects.filter(event_id=event_id).first()

        if not building:
            raise EventUnknown(f'The event_id "{event_id}" is not in the RNB database')

        return building.sys_period.lower

    @staticmethod
    def event_could_be_reverted(
        event_id: uuid.UUID | None, end_time: datetime | None = None
    ) -> bool:
        """the event could be reverted, after all child events are reverted. Or it is already a revert.
        Useful to predict the outcome of a rollback."""
        if event_id is None:
            return True
        if not BuildingHistoryOnly.objects.all().filter(event_id=event_id).exists():
            # event can be reverted if the event_id is not is the history table => it means nothing happend after
            return True

        # if all the child events have been reverted, we can revert this one
        child_events = Event.child_events_from_event_id(event_id)
        user = Event.get_event_user(event_id)

        def event_in_range(event_id, end_time):
            if end_time == None:
                return True
            return Event.event_datetime(event_id) <= end_time

        return all(
            [
                (
                    Event.event_could_be_reverted(e)
                    and Event.get_event_user(e) == user
                    and event_in_range(e, end_time)
                )
                or Event.event_is_a_revert(e)
                or Event.event_has_been_reverted(e)
                for e in child_events
            ]
        )

    @staticmethod
    def child_events_from_event_id(event_id: uuid.UUID) -> list[uuid.UUID]:
        buildings = BuildingWithHistory.get_by_event_id(event_id)

        if len(buildings) == 0:
            return []

        child_rnb_ids = [b.rnb_id for b in buildings]
        after_this_time = buildings[0].sys_period.lower

        child_events = Event.childs_events_from_rnb_ids(child_rnb_ids, after_this_time)
        return list(set(child_events))

    @staticmethod
    def childs_events_from_rnb_ids(
        rnb_ids: list, after_this_time: datetime
    ) -> list[uuid.UUID]:
        raw_sql = """
            WITH RECURSIVE childs AS (
            SELECT *
            FROM
                batid_building_with_history
            WHERE
                rnb_id = ANY(%s)
            UNION
            SELECT bb.*
            FROM
                batid_building_with_history bb
            INNER JOIN childs c ON bb.parent_buildings @> jsonb_build_array(c.rnb_id)
            )
            select c.event_id from childs c where lower(c.sys_period) > %s order by lower(sys_period) asc;
            """

        with connection.cursor() as cursor:
            cursor.execute(raw_sql, [rnb_ids, after_this_time])
            results = cursor.fetchall()
            return [row[0] for row in results]

    @staticmethod
    def event_has_been_reverted(event_id: uuid.UUID) -> bool:
        return BuildingWithHistory.objects.filter(revert_event_id=event_id).exists()

    @staticmethod
    def event_is_a_revert(event_id: uuid.UUID) -> bool:
        building = BuildingWithHistory.objects.filter(event_id=event_id).first()
        if building is None:
            raise EventUnknown(f'The event_id "{event_id}" is not in the RNB database')
        return building.revert_event_id is not None

    @staticmethod
    def raise_if_incoherent_event(event_id: uuid.UUID):
        """
        Some context: building deactivation/reactivation have been implemented long before all the other revert_* events were created.
        (This is why reactivation is not called revert_deactivation.)
        The revert_event_id column did not exist initially and deactivation/reactivations have been made with this information lacking.
        The probability to revert some "old-style" reactivation seems small. And correcting the DB (disable the trigger, run a script)
        is always a tricky/risky operation. So we just keep an eye on this, and raise an Exception if the situation arises.
        """
        building = BuildingWithHistory.objects.filter(event_id=event_id).first()
        if (
            building
            and building.event_type == EventType.REACTIVATION.value
            and not building.revert_event_id
        ):
            raise DatabaseInconsistency(
                """This is unlucky: you are trying to rollback a deactivation/reactivation
                made before the revert_event_id field existed and this could damage the database.
                The solution is to disable the DB trigger and manually populate the revert_event_id field
                of the reactivation (with the event_id of the corresponding deactivation), and then try again.
                """
            )

    @staticmethod
    def get_event_user(event_id: uuid.UUID) -> User | None:
        building = BuildingWithHistory.objects.filter(event_id=event_id).first()
        if building is None:
            raise EventUnknown(f'The event_id "{event_id}" is not in the RNB database')

        return building.event_user

    @staticmethod
    def revert_event(
        event_origin: dict, event_id: uuid.UUID | None, user_making_revert: User
    ) -> uuid.UUID | None:
        """
        Returns the event_id of the revert event if it was successful.
        Returns None in case of a no-op.
        """
        if event_id is None or Event.event_has_been_reverted(event_id):
            return None

        event_type = Event.get_event_type(event_id)

        match event_type:
            case EventType.CREATION.value:
                return Building.revert_creation(
                    user_making_revert, event_origin, event_id
                )
            case EventType.DEACTIVATION.value:
                return Building.revert_deactivation(
                    user_making_revert, event_origin, event_id
                )
            case EventType.REACTIVATION.value:
                return Building.revert_reactivation(
                    user_making_revert, event_origin, event_id
                )
            case EventType.UPDATE.value:
                return Building.revert_update(
                    user_making_revert, event_origin, event_id
                )
            case EventType.MERGE.value:
                return Building.revert_merge(user_making_revert, event_origin, event_id)
            case EventType.SPLIT.value:
                return Building.revert_split(user_making_revert, event_origin, event_id)
            case _:
                raise RevertNotAllowed()


class BuildingHistoryOnly(BuildingAbstract):
    # this model is probably not going to be used in the app
    # use BuildingWithHistory instead
    # it is created only so that any change in the Building model is reflected in the history table

    # primary key for this table, because Django ORM wants one
    bh_id = models.BigAutoField(
        auto_created=True, primary_key=True, serialize=False, verbose_name="BH_ID"
    )
    # primary key coming from the Building table, but not unique here.
    id = models.BigIntegerField()
    rnb_id = models.CharField(max_length=12, null=False, unique=False, db_index=True)

    def delete(self, *args, **kwargs):
        raise NotImplementedError("Deleting a building history is forbidden.")

    class Meta:
        managed = True
        db_table = "batid_building_history"
        indexes = [
            GinIndex(
                fields=["event_origin"],
                name="bdg_history_event_origin_idx",
                fastupdate=False,
            ),
            GinIndex(
                fields=["addresses_internal_id"],
                name="bdg_hist_addr_internal_id_idx",
                fastupdate=False,
            ),
            models.Index(fields=("status",), name="bdg_history_status_idx"),
            Index(Lower("sys_period"), name="bdg_hist_sys_period_start_idx"),
            models.Index(fields=("event_type",), name="bdg_history_event_type_idx"),
            GinIndex(
                fields=["parent_buildings"],
                name="bdg_hist_parent_buildings_idx",
                fastupdate=False,
            ),
        ]

        constraints = [
            # verify the couple rnb_id/event_id is unique
            UniqueConstraint(
                fields=["rnb_id", "event_id"],
                name="unique_rnb_id_event_id",
            )
        ]
