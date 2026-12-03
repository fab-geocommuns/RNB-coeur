from uuid import UUID

import requests
from batid.exceptions import (
    BANAPIDown,
    BANBadRequest,
    BANBadResultType,
    BANCleInteropConflict,
    BANUnknownCleInterop,
    DatabaseInconsistency,
)
from batid.validators import JSONSchemaValidator
from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.gis.db import models
from django.contrib.gis.geos import Point
from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.indexes import OpClass
from django.db.models.functions import Upper

# Lookup of an address by its interop key, in the format of save_new_address
BAN_LOOKUP_URL = "https://plateforme.adresse.data.gouv.fr/lookup/"
# Address by its BAN ID, in the BAN-plateforme format
BAN_ADDRESS_URL = "https://plateforme.adresse.data.gouv.fr/api/address/"
# Seconds before a BAN API request is given up (BANAPIDown)
BAN_API_TIMEOUT = 30


class BuildingAddressesInternalIdReadOnly(models.Model):
    # building <> address join table, keyed on batid_address.internal_id. Kept in
    # sync with Building.addresses_internal_id by the
    # keep_building_address_link_updated() trigger.
    building = models.ForeignKey("Building", on_delete=models.CASCADE, db_index=True)
    address = models.ForeignKey("Address", on_delete=models.CASCADE, db_index=True)

    class Meta:
        unique_together = ("building", "address")


class BuildingValidatedByReadOnly(models.Model):
    building = models.ForeignKey("Building", on_delete=models.PROTECT, db_index=True)
    user = models.ForeignKey(User, on_delete=models.PROTECT, db_index=True)

    class Meta:
        unique_together = ("building", "user")


class City(models.Model):
    id = models.AutoField(primary_key=True)
    code_insee = models.CharField(max_length=10, null=False, db_index=True, unique=True)
    name = models.CharField(max_length=200, null=False, db_index=True)
    shape = models.MultiPolygonField(null=True, spatial_index=True, srid=4326)
    # Are the BAN IDs of this city reliable enough to be imported?
    # None means the reliability has never been (successfully) checked.
    has_reliable_ban_ids = models.BooleanField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class Department(models.Model):
    id = models.AutoField(primary_key=True)
    code = models.CharField(max_length=3, null=False, db_index=True, unique=True)
    name = models.CharField(max_length=200, null=False)
    shape = models.MultiPolygonField(null=True, spatial_index=True, srid=4326)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class Department_subdivided(models.Model):
    # this model exists for performance reasons
    # it is much faster to query on the shape of a department if it is subdivided
    code = models.CharField(max_length=3, null=False)
    name = models.CharField(max_length=200, null=False)
    shape = models.PolygonField(null=True, spatial_index=True, srid=4326)


class ADSAchievement(models.Model):
    file_number = models.CharField(
        max_length=40, null=False, unique=True, db_index=True
    )
    achieved_at = models.DateField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class ADS(models.Model):
    file_number = models.CharField(
        max_length=40, null=False, unique=True, db_index=True
    )
    decided_at = models.DateField(null=True)
    achieved_at = models.DateField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    creator = models.ForeignKey(User, on_delete=models.PROTECT, null=True)

    class Meta:
        ordering = ["decided_at"]
        verbose_name = "ADS"
        verbose_name_plural = "ADS"


class BuildingADS(models.Model):
    # building = models.ForeignKey(Building, on_delete=models.CASCADE)
    rnb_id = models.CharField(max_length=12, null=True)
    shape = models.GeometryField(null=True, srid=4326)
    ads = models.ForeignKey(
        ADS, related_name="buildings_operations", on_delete=models.CASCADE
    )

    operation = models.CharField(max_length=10, null=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("rnb_id", "ads")


class Candidate(models.Model):
    shape = models.GeometryField(null=True, srid=4326, spatial_index=False)
    source = models.CharField(max_length=20, null=False)
    source_version = models.CharField(max_length=20, null=True)
    source_id = models.CharField(max_length=40, null=False)
    address_keys = ArrayField(models.CharField(max_length=40), null=True)
    # information coming from the BDTOPO
    # see https://geoservices.ign.fr/sites/default/files/2021-07/DC_BDTOPO_3-0.pdf
    # Indique qu'il s'agit d'une structure légère, non attachée au sol par l'intermédiaire de fondations, ou d'un
    # bâtiment ou partie de bâtiment ouvert sur au moins un côté.
    is_light = models.BooleanField(null=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    inspected_at = models.DateTimeField(null=True, db_index=True)
    inspection_details = models.JSONField(null=True)
    created_by = models.JSONField(null=True)
    random = models.IntegerField(db_index=True, null=False, default=0)


class Plot(models.Model):
    id = models.CharField(max_length=40, primary_key=True, db_index=True)
    shape = models.MultiPolygonField(null=True, srid=4326)

    source_version = models.CharField(max_length=20, null=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class Address(models.Model):
    # RNB internal key, the anchor of the building <-> address link. Drawn from
    # batid_address_internal_id_seq by the column DEFAULT.
    internal_id = models.BigAutoField(primary_key=True)
    # BAN "clé d'interopérabilité". Meant to be replaced by ban_id once every
    # address has one.
    cle_interop = models.CharField(max_length=40, unique=True)
    source = models.CharField(max_length=10, null=False)  # BAN or other origin
    point = models.PointField(null=True, spatial_index=True, srid=4326)
    street_number = models.CharField(max_length=10, null=True)
    street_rep = models.CharField(max_length=100, null=True)
    street = models.CharField(max_length=200, null=True)
    city_name = models.CharField(max_length=100, null=True)
    city_zipcode = models.CharField(max_length=5, null=True)
    city_insee_code = models.CharField(max_length=5, null=True)
    ban_id = models.UUIDField(db_index=True, null=True, blank=True, unique=True)
    # Does the cle d'interop still exists in the BAN?
    # None = not yet checked, True = exists, False = explicitly absent
    still_exists = models.BooleanField(db_index=True, null=True, default=None)
    ban_update_flag = models.CharField(
        max_length=20, null=True, default=None, db_index=True
    )
    ban_update_details = models.JSONField(null=True, default=None)
    # Has the address been handled by the BAN update?
    # None = never handled, True = done, False = not done (still to be handled)
    ban_update_done = models.BooleanField(null=True, default=None)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            # Case-insensitive lookups on cle_interop: some keys in db are uppercase
            # while the BAN files hold lowercase ones. text_pattern_ops serves both
            # the equality (IN) and the prefix (istartswith) lookups on
            # UPPER(cle_interop).
            models.Index(
                OpClass(Upper("cle_interop"), name="text_pattern_ops"),
                name="address_cle_interop_upper_idx",
            ),
            models.Index(
                fields=["ban_update_done"],
                name="address_ban_update_done_idx",
            ),
        ]

    @staticmethod
    def add_addresses_to_db_if_needed(
        addresses_cle_interop: list[str],
    ) -> list["Address"]:
        """Given a list of BAN "clés d'interopérabilité", return their addresses,
        creating from the BAN API those missing from our Address table (see
        add_address_to_db_if_needed).

        The addresses are in the order of the keys. Two keys may resolve to the
        same address (e.g. keys differing only by their case): it is returned
        once."""
        addresses = []
        seen_internal_ids = set()
        for cle_interop in addresses_cle_interop:
            address = Address.add_address_to_db_if_needed(cle_interop)
            if address.internal_id not in seen_internal_ids:
                seen_internal_ids.add(address.internal_id)
                addresses.append(address)
        return addresses

    @staticmethod
    def internal_ids_creating_if_needed(
        addresses_cle_interop: list[str] | None,
    ) -> list[int] | None:
        """The internal_id of the addresses of these BAN interop keys, the missing
        ones being created from the BAN API (see add_addresses_to_db_if_needed).

        Used by the building business functions, which receive interop keys (API
        contract) and write addresses_internal_id. None if addresses_cle_interop
        is None."""
        if addresses_cle_interop is None:
            return None
        return [
            address.internal_id
            for address in Address.add_addresses_to_db_if_needed(addresses_cle_interop)
        ]

    @staticmethod
    def add_address_to_db_if_needed(
        cle_interop: str, ban_id: UUID | str | None = None
    ) -> "Address":
        """
        Return the local address of a BAN address, given by its interop key and
        optionally by its BAN ID. It is created from the BAN API if missing.

        1. A local address matching the key and the BAN ID (see
           resolve_ban_address) is returned, nothing is created.
        2. Otherwise the address is fetched from the BAN API (by BAN ID first,
           then by interop key) and saved, see add_new_address_from_ban_api and
           save_new_address.

        The returned address may hold another key than the given one: another
        case, or the key the BAN now gives to this BAN ID.
        """
        from batid.services.ban_address import resolve_ban_address

        if ban_id is not None:
            ban_id = Address._valid_ban_id(ban_id)

        local = Address._pick_match(
            resolve_ban_address(cle_interop, ban_id).addresses, cle_interop
        )
        if local is not None:
            return local

        return Address.add_new_address_from_ban_api(cle_interop, ban_id)

    @staticmethod
    def internal_ids_from_cle_interop(
        addresses_cle_interop: list[str] | None,
    ) -> list[int] | None:
        """Resolve BAN "clé d'interopérabilité" keys to their batid_address.internal_id
        values, preserving order and length so the result mirrors
        addresses_cle_interop 1:1.

        The keys are matched exactly. A key without matching address raises
        DatabaseInconsistency. To write a building's addresses, use
        internal_ids_creating_if_needed instead, which also matches keys in
        another case and creates the missing addresses.
        """
        if addresses_cle_interop is None:
            return None

        internal_id_by_cle = dict(
            Address.objects.filter(cle_interop__in=addresses_cle_interop).values_list(
                "cle_interop", "internal_id"
            )
        )

        try:
            return [internal_id_by_cle[cle] for cle in addresses_cle_interop]
        except KeyError as missing_cle:
            raise DatabaseInconsistency(
                f"L'adresse {missing_cle} n'existe pas dans batid_address"
            )

    @staticmethod
    def cle_interop_from_internal_ids(
        internal_ids: list[int] | None,
    ) -> list[str] | None:
        """Resolve batid_address.internal_id values to their BAN "clé d'interopérabilité",
        preserving order and length so the result mirrors internal_ids 1:1.

        Used to read the building <> address link from addresses_internal_id while
        the rest of the code (API contract, business functions) still speaks interop
        keys.
        """

        if internal_ids is None:
            return None

        cle_by_internal_id = dict(
            Address.objects.filter(internal_id__in=internal_ids).values_list(
                "internal_id", "cle_interop"
            )
        )

        try:
            return [cle_by_internal_id[internal_id] for internal_id in internal_ids]
        except KeyError as missing_internal_id:
            raise DatabaseInconsistency(
                f"L'adresse d'internal_id {missing_internal_id} n'existe pas dans batid_address"
            )

    @staticmethod
    def add_new_address_from_ban_api(
        cle_interop: str, ban_id: UUID | str | None = None
    ) -> "Address":
        """
        Fetch an address from the BAN API and save it (see save_new_address).

        With a BAN ID, the address is looked up by this BAN ID first. If the BAN
        does not know it (or it is inactive, or has no interop key), the address
        is looked up by the given interop key.

        Raises:
        - BANBadRequest if the BAN ID is not a UUID or the BAN API answers 400;
        - BANUnknownCleInterop if the BAN knows neither the BAN ID nor the key;
        - BANAPIDown if the BAN API answers another error;
        - the exceptions of save_new_address.
        """
        if ban_id is not None:
            ban_id = Address._valid_ban_id(ban_id)

        data = None
        if ban_id is not None:
            data = Address._fetch_ban_address_by_ban_id(ban_id)
        if data is None:
            data = Address._fetch_ban_address_by_cle_interop(cle_interop)
        if data is None:
            raise BANUnknownCleInterop

        return Address.save_new_address(data)

    @staticmethod
    def save_new_address(data: dict) -> "Address":
        """
        Save an address returned by the BAN lookup API
        (https://plateforme.adresse.data.gouv.fr/lookup/<cle_interop>) and return
        it.

        Its BAN ID is kept only if the BAN IDs of its city are reliable (see
        has_city_reliable_ban_ids). Otherwise the address is saved without BAN
        ID.

        No interop key (whatever its case) nor BAN ID is ever held by two
        addresses:
        - if a local address matches the BAN data (same rules as
          resolve_ban_address, with the kept BAN ID), it is returned and nothing
          is created. It may hold the key in another case, or another key if
          it holds the BAN ID;
        - if the key is held by a local address with another BAN ID (the BAN
          has given the key to another address), BANCleInteropConflict is
          raised. The BAN import settles it.

        Raises BANBadResultType if the BAN result is not an address ("numero").
        """
        from batid.services.ban_address import resolve_ban_address
        from batid.services.imports.import_ban import has_city_reliable_ban_ids

        if data["type"] != "numero":
            raise BANBadResultType

        cle_interop = data["cleInterop"]
        city_insee_code = data["commune"]["code"]

        ban_id = None
        if data.get("banId") and has_city_reliable_ban_ids(city_insee_code):
            try:
                ban_id = Address._valid_ban_id(data["banId"])
            except BANBadRequest:
                ban_id = None

        existing = Address._pick_match(
            resolve_ban_address(cle_interop, ban_id).addresses, cle_interop
        )
        if existing is not None:
            return existing

        if Address.objects.filter(cle_interop__iexact=cle_interop).exists():
            raise BANCleInteropConflict(
                f"L'adresse {cle_interop} (BAN ID {ban_id}) a la clé d'une autre adresse"
            )

        return Address.objects.create(
            cle_interop=cle_interop,
            source="ban",
            point=Point(data["lon"], data["lat"], srid=4326),
            street_number=data["numero"],
            street_rep=data["suffixe"],
            street=data["voie"]["nomVoie"],
            city_name=data["commune"]["nom"],
            city_zipcode=data["codePostal"],
            city_insee_code=city_insee_code,
            ban_id=ban_id,
        )

    @staticmethod
    def _valid_ban_id(ban_id: UUID | str) -> UUID:
        """The BAN ID as a UUID. Raises BANBadRequest if it is not one."""
        try:
            return UUID(str(ban_id))
        except ValueError:
            raise BANBadRequest(f"BAN ID invalide : {ban_id}")

    @staticmethod
    def _pick_match(addresses, cle_interop: str) -> "Address | None":
        """One address among the matches of resolve_ban_address: the one holding
        the exact key if any, else the oldest one. None if there is no match."""
        addresses = list(addresses.order_by("internal_id"))
        for address in addresses:
            if address.cle_interop == cle_interop:
                return address
        return addresses[0] if addresses else None

    @staticmethod
    def _ban_api_get(url: str) -> requests.Response:
        """GET a BAN API URL. Raises BANAPIDown if the BAN cannot be reached or
        does not answer within BAN_API_TIMEOUT."""
        try:
            return requests.get(url, timeout=BAN_API_TIMEOUT)
        except (requests.ConnectionError, requests.Timeout):
            raise BANAPIDown

    @staticmethod
    def _fetch_ban_address_by_cle_interop(cle_interop: str) -> dict | None:
        """The BAN lookup of an interop key (case-sensitive), None if the BAN
        does not know it."""
        r = Address._ban_api_get(f"{BAN_LOOKUP_URL}{cle_interop}")

        if r.status_code == 200:
            return r.json()
        elif r.status_code == 404:
            return None
        elif r.status_code == 400:
            raise BANBadRequest
        else:
            raise BANAPIDown

    @staticmethod
    def _fetch_ban_address_by_ban_id(ban_id: UUID) -> dict | None:
        """
        The BAN lookup of an address BAN ID, None if the BAN does not know it.

        The lookup API does not accept BAN IDs: the BAN ID is first resolved to
        its interop key by the BAN address API, then the key is looked up. None
        if the BAN ID is unknown or inactive, has no interop key, or if the
        lookup of its key returns another BAN ID.
        """
        r = Address._ban_api_get(f"{BAN_ADDRESS_URL}{ban_id}")

        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise BANAPIDown

        ban_address = r.json().get("response") or {}
        cle_interop = ((ban_address.get("meta") or {}).get("bal") or {}).get(
            "cleInterop"
        )
        if not ban_address.get("isActive") or not cle_interop:
            return None

        data = Address._fetch_ban_address_by_cle_interop(cle_interop)
        if data is None or str(data.get("banId") or "").lower() != str(ban_id):
            return None
        return data


class Organization(models.Model):
    name = models.CharField(max_length=100, null=False)
    short_name = models.CharField(max_length=30, null=True, blank=True)
    managed_cities = ArrayField(models.CharField(max_length=6), null=True, blank=True)
    siren = models.CharField(max_length=9, blank=True, null=True, unique=True)
    email_domain = models.CharField(max_length=255, blank=True, null=True, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        from batid.services.organization import link_organization_to_users

        link_organization_to_users(self)


class UserProfile(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="profile")
    organization = models.ForeignKey(
        "Organization",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="user_profiles",
    )
    job_title = models.CharField(max_length=255, blank=True, null=True)
    max_allowed_contributions = models.IntegerField(null=False, default=500)
    total_contributions = models.IntegerField(null=False, default=0)
    # allow a Reviewer to leave a comment about the user
    # e.g. "I sent an email to this user because he demolishes buildings instead of deactivating ID-RNB. Waiting for his reply before raising his quota."
    # Comments are intended for the RNB team only to help keep the user review process in sync
    comment_from_reviewer = models.TextField(blank=True)

    def check_and_increment_contribution_count(self) -> None:
        from api_alpha.exceptions import TooManyContributions

        if (
            settings.ENVIRONMENT != "sandbox"
            and not self.user.is_staff
            and self.total_contributions >= self.max_allowed_contributions
        ):
            raise TooManyContributions(
                detail=f"{self.user.username} a atteint ou dépassé le nombre maximum de contributions autorisées ({self.max_allowed_contributions}). Veuillez nous contacter à rnb@beta.gouv.fr pour plus d'informations."
            )

        self.total_contributions += 1
        self.save(update_fields=["total_contributions"])


class ProConnectIdentity(models.Model):
    user = models.OneToOneField(
        User, on_delete=models.CASCADE, related_name="pro_connect"
    )
    # sub
    # ID sent by the ID provider, unique for each user and stable over time. We use it to identify the user and link it to their account in the RNB.
    # documentation: https://partenaires.proconnect.gouv.fr/docs/fournisseur-service/donnees_fournies
    sub = models.CharField(max_length=255, unique=True, db_index=True)

    # last_id_token
    # Raw JWT id_token from the last login, kept to pass as id_token_hint during logout
    last_id_token = models.TextField(blank=True)

    # SIRET of the user's employer, provided by Pro Connect in the userinfo claims
    siret = models.CharField(max_length=14, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class BuildingImport(models.Model):
    id = models.AutoField(primary_key=True)
    import_source = models.CharField(max_length=20, null=False)
    # the id of the "bulk launch"
    # a bulk launch will typically launch an import on the country and will generate an import for each department
    bulk_launch_uuid = models.UUIDField(null=True)
    departement = models.CharField(max_length=3, null=True)
    created_at = models.DateTimeField(auto_now_add=True, null=True)
    updated_at = models.DateTimeField(auto_now=True)
    # number of candidates created by the import
    candidate_created_count = models.IntegerField(null=True)
    # what happened to the candidates
    building_created_count = models.IntegerField(null=True)
    building_updated_count = models.IntegerField(null=True)
    building_refused_count = models.IntegerField(null=True)


class DataFix(models.Model):
    """
    Sometimes we need to fix the data in the RNB.
    We identify a problem, run queries to find the corresponding buildings
    and then fix them.
    """

    # a message explaining the problem and the associated fix
    # the text will be displayed to our users
    # and should be written in French.
    # ex : "Suppression des bâtiments légers importés par erreur"
    text = models.TextField(null=True)
    # the user who created the fix
    user = models.ForeignKey(User, on_delete=models.PROTECT, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, null=True)
    updated_at = models.DateTimeField(auto_now=True)


DIFFUSION_DATABASE_ATTRIBUTES_SCHEMA = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
            },
            "description": {
                "type": "string",
            },
        },
        "required": ["name", "description"],
        "additionalProperties": False,
    },
}


class DiffusionDatabase(models.Model):
    display_order = models.FloatField(null=False, default=0)
    name = models.CharField(max_length=255)
    documentation_url = models.URLField(null=True)
    publisher = models.CharField(max_length=255, null=True)
    licence = models.CharField(max_length=255, null=True)
    tags = ArrayField(
        models.CharField(max_length=255), null=False, default=list, blank=True
    )
    description = models.TextField(blank=True)
    image_url = models.URLField(null=True)
    # featured on the home page
    is_featured = models.BooleanField(
        default=False, verbose_name="visible sur la home (featured)"
    )
    featured_summary = models.TextField(blank=True)
    # displayed on the website on outils-services/rapprochement
    # if not displayed, still used for the stat page
    is_displayed = models.BooleanField(default=True, verbose_name="visible sur le site")
    attributes = models.JSONField(
        null=False,
        default=list,
        blank=True,
        validators=[JSONSchemaValidator(DIFFUSION_DATABASE_ATTRIBUTES_SCHEMA)],
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["display_order"]


class KPI(models.Model):
    name = models.CharField(max_length=255, null=False, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    value = models.FloatField(null=False)
    value_date = models.DateField(null=True)

    class Meta:
        ordering = ["value_date"]
        unique_together = ("name", "value_date")


class SummerChallenge(models.Model):
    user = models.ForeignKey(User, on_delete=models.PROTECT, null=False, db_index=True)
    rnb_id = models.CharField(max_length=12, null=False, db_index=True)

    ACTIONS = [
        "set_address",
        "update_shape",
        "update_status",
        "creation",
        "merge",
        "split",
        "deactivation",
        "validation",
    ]
    action = models.CharField(
        choices=[(e, e) for e in ACTIONS], max_length=14, null=False, db_index=True
    )
    city = models.ForeignKey(City, on_delete=models.PROTECT, null=True, db_index=True)
    department = models.ForeignKey(
        Department, on_delete=models.PROTECT, null=True, db_index=True
    )
    event_id = models.UUIDField(null=False, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            # The contribution summary counts the distinct events of each city
            # in one pass: rows read in (city, event) order from the index
            # alone, without visiting the table (1 s -> 0.4 s)
            models.Index(
                fields=["city", "event_id"],
                include=["created_at", "user"],
                condition=models.Q(city__isnull=False),
                name="sc_city_event_idx",
            ),
        ]

    @staticmethod
    def get_dpt(point):
        d = Department_subdivided.objects.filter(shape__intersects=point).first()
        return Department.objects.filter(code=d.code).first() if d else None

    @staticmethod
    def get_city(point):
        return City.objects.filter(shape__intersects=point).first()

    @staticmethod
    def get_areas(point):
        if point:
            return (SummerChallenge.get_city(point), SummerChallenge.get_dpt(point))
        else:
            return (None, None)

    @staticmethod
    def score_address(user, point, rnb_id, event_id):
        if user:
            city, dpt = SummerChallenge.get_areas(point)
            sc = SummerChallenge(
                user=user,
                action="set_address",
                city=city,
                department=dpt,
                rnb_id=rnb_id,
                event_id=event_id,
            )
            sc.save()

    @staticmethod
    def score_creation(user, point, rnb_id, event_id):
        if user:
            city, dpt = SummerChallenge.get_areas(point)
            sc = SummerChallenge(
                user=user,
                action="creation",
                city=city,
                department=dpt,
                rnb_id=rnb_id,
                event_id=event_id,
            )
            sc.save()

    @staticmethod
    def score_shape(user, point, rnb_id, event_id):
        if user:
            city, dpt = SummerChallenge.get_areas(point)
            sc = SummerChallenge(
                user=user,
                action="update_shape",
                city=city,
                department=dpt,
                rnb_id=rnb_id,
                event_id=event_id,
            )
            sc.save()

    @staticmethod
    def score_status(user, point, rnb_id, event_id):
        if user:
            city, dpt = SummerChallenge.get_areas(point)
            sc = SummerChallenge(
                user=user,
                action="update_status",
                city=city,
                department=dpt,
                rnb_id=rnb_id,
                event_id=event_id,
            )
            sc.save()

    @staticmethod
    def score_deactivation(user, point, rnb_id, event_id):
        if user:
            city, dpt = SummerChallenge.get_areas(point)
            sc = SummerChallenge(
                user=user,
                action="deactivation",
                city=city,
                department=dpt,
                rnb_id=rnb_id,
                event_id=event_id,
            )
            sc.save()

    @staticmethod
    def score_split(user, point, rnb_id, event_id):
        if user:
            city, dpt = SummerChallenge.get_areas(point)
            sc = SummerChallenge(
                user=user,
                action="split",
                city=city,
                department=dpt,
                rnb_id=rnb_id,
                event_id=event_id,
            )
            sc.save()

    @staticmethod
    def score_merge(user, point, rnb_id, event_id):
        if user:
            city, dpt = SummerChallenge.get_areas(point)
            sc = SummerChallenge(
                user=user,
                action="merge",
                city=city,
                department=dpt,
                rnb_id=rnb_id,
                event_id=event_id,
            )
            sc.save()

    @staticmethod
    def score_validation(user, point, rnb_id, event_id):
        if user:
            city, dpt = SummerChallenge.get_areas(point)
            sc = SummerChallenge(
                user=user,
                action="validation",
                city=city,
                department=dpt,
                rnb_id=rnb_id,
                event_id=event_id,
            )
            sc.save()
