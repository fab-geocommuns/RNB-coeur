import binascii
import logging
import urllib.parse
from typing import Any

import sentry_sdk
import yaml
from api_alpha.apps import LiteralStr
from api_alpha.endpoints.auth.mfa import (
    BAD_CREDENTIALS_DOC,
    CREDENTIALS_PROPERTIES,
    LOGIN_BODY_PROPERTIES,
    LOGIN_THROTTLE_DOC,
    PASSWORD_AUTH_DOC,
    credentials_body_doc,
    mfa_error_response,
    password_auth_401_doc,
)
from api_alpha.exceptions import BadRequest, ServiceUnavailable
from api_alpha.pagination import (
    BuildingAddressCursorPagination,
    BuildingCursorPagination,
)
from api_alpha.permissions import ADSPermission, RNBContributorPermission
from api_alpha.serializers.serializers import (
    ADSSerializer,
    BuildingAddressQuerySerializer,
    BuildingClosestQuerySerializer,
    BuildingClosestSerializer,
    BuildingMergeSerializer,
    BuildingSerializer,
    BuildingSplitSerializer,
    DiffusionDatabaseSerializer,
)
from api_alpha.typeddict import SplitCreatedBuilding
from api_alpha.utils.logging_mixin import RNBLoggingMixin
from api_alpha.utils.login_throttle import LoginRateThrottle
from api_alpha.utils.rnb_doc import (
    EDITION_AUTH_RESPONSES,
    PAGINATION_PARAMETERS,
    build_schema_all_endpoints,
    building_fields_schema,
    get_shape_rules,
    get_status_list,
    rnb_doc,
)
from api_alpha.utils.sandbox_client import (
    SandboxClient,
    SandboxClientError,
    has_sandbox_secret,
)
from batid.exceptions import (
    BANAPIDown,
    BANBadRequest,
    BANBadResultType,
    BANInvalidBanId,
    BANUnknownCleInterop,
    InvalidOperation,
)
from batid.list_bdg import filter_bdgs_by_addresses
from batid.models import (
    ADS,
    Address,
    Building,
    Contribution,
    DiffusionDatabase,
    Organization,
)
from batid.services.ban_address import BanAddressMatch, resolve_ban_address
from batid.services.closest_bdg import get_closest_from_point
from batid.services.email import build_reset_password_email
from batid.services.geocoders import BanGeocoder
from batid.services.mfa import LoginMFAOutcome, MFAError, login_mfa_outcome
from batid.services.organization import link_user_to_organization
from batid.services.rnb_id import clean_rnb_id
from batid.services.search_ads import ADSSearch
from batid.services.user import (
    get_user_id_b64,
    get_user_id_from_b64,
    login_response_body,
)
from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Prefetch
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.utils.http import urlsafe_base64_decode
from rest_framework import status, viewsets
from rest_framework import status as http_status
from rest_framework.authtoken.models import Token
from rest_framework.authtoken.views import ObtainAuthToken
from rest_framework.exceptions import AuthenticationFailed, NotFound, ParseError
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

logger = logging.getLogger(__name__)


class BuildingGuessView(RNBLoggingMixin, APIView):
    def get(self, request, *args, **kwargs):
        return Response(
            {
                "errors": "Cet endpoint n'est plus disponible. Veuillez utiliser nos autres endpoints pour identifier des bâtiments grâce à un point ou une adresse."
            },
            status=status.HTTP_410_GONE,
        )


class BuildingClosestView(RNBLoggingMixin, APIView):
    @rnb_doc(
        {
            "get": {
                "summary": "Bâtiments les plus proches d'un point",
                "description": "Cet endpoint permet d'obtenir une liste paginée des bâtiments présents dans un rayon donné autour d'un point donné. Les bâtiments sont triés par distance croissante par rapport au point donné. NB : l'URL se termine nécessairement par un slash (/).",
                "operationId": "closestBuildings",
                "parameters": [
                    {
                        "name": "point",
                        "in": "query",
                        "description": "Latitude et longitude, séparées par une virgule, du point de recherche.",
                        "required": True,
                        "schema": {"type": "string"},
                        "example": "44.8201164915397,-0.5717449803671368",
                    },
                    {
                        "name": "radius",
                        "in": "query",
                        "description": "Rayon de recherche en mètres, autour du point. Compris entre 0 et 1000 mètres.",
                        "required": True,
                        "schema": {"type": "number"},
                        "example": 1000,
                    },
                    *PAGINATION_PARAMETERS,
                ],
                "responses": {
                    "200": {
                        "description": "Liste paginée des bâtiments les plus proches du point donné",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "next": {
                                            "type": ["string", "null"],
                                            "description": "URL de la page de résultats suivante",
                                        },
                                        "previous": {
                                            "type": ["string", "null"],
                                            "description": "URL de la page de résultats précédente",
                                        },
                                        "results": {
                                            "type": "array",
                                            "items": {
                                                "allOf": [
                                                    building_fields_schema(
                                                        *(
                                                            f
                                                            for f in BuildingClosestSerializer.Meta.fields
                                                            if f != "distance"
                                                        )
                                                    ),
                                                    {
                                                        "type": "object",
                                                        "properties": {
                                                            "distance": {
                                                                "type": "number",
                                                                "format": "float",
                                                                "example": 6.78,
                                                                "description": "Distance en mètres entre le bâtiment et le point donné",
                                                            },
                                                        },
                                                    },
                                                ]
                                            },
                                        },
                                    },
                                }
                            }
                        },
                    }
                },
            }
        }
    )
    def get(self, request, *args, **kwargs):
        query_serializer = BuildingClosestQuerySerializer(data=request.query_params)

        if query_serializer.is_valid():

            point = request.query_params.get("point")
            radius = request.query_params.get("radius")
            lat, lng = point.split(",")
            lat = float(lat)
            lng = float(lng)
            radius = float(radius)

            # Get results and paginate
            bdgs = get_closest_from_point(lat, lng, radius)
            paginator = BuildingCursorPagination()
            paginated_bdgs = paginator.paginate_queryset(bdgs, request)
            serializer = BuildingClosestSerializer(paginated_bdgs, many=True)

            return paginator.get_paginated_response(serializer.data)

        else:
            # Invalid data, return validation errors
            return Response(query_serializer.errors, status=400)


class BuildingAddressView(RNBLoggingMixin, APIView):
    @rnb_doc(
        {
            "get": {
                "summary": "Identification de bâtiments par leur adresse",
                "description": "Cet endpoint permet d'obtenir une liste paginée des bâtiments associés à une adresse. Renseignez un et un seul des paramètres `q`, `cle_interop_ban` et `ban_id`, sinon la requête est refusée (erreur 400). `min_score` ne s'utilise qu'avec `q`. NB : l'URL se termine nécessairement par un slash (/).",
                "operationId": "address",
                "parameters": [
                    {
                        "name": "q",
                        "in": "query",
                        "description": "Adresse texte non structurée, recherchée dans la BAN. Si la BAN renvoie un identifiant BAN porté par une adresse du RNB, les bâtiments sont filtrés par cet identifiant. Les adresses sont filtrées grâce à leur identifiant BAN ou leur clé d'interopérabilité, par ordre de priorité. Si le geocodage échoue aucun résultat n'est renvoyé et le champ **status** de la réponse contient **geocoding_no_result**. Requis si `cle_interop_ban` et `ban_id` sont absents, interdit sinon.",
                        "required": False,
                        "schema": {"type": "string"},
                        "example": "4 rue scipion, 75005 Paris",
                    },
                    {
                        "name": "min_score",
                        "in": "query",
                        "description": "Score minimal attendu du géocodage BAN, entre 0 et 1. Valeur par défaut : **0.8**. Si le score est strictement inférieur à cette limite, aucun résultat n'est renvoyé et le champ **status** de la réponse contient **geocoding_score_is_too_low**. Uniquement avec `q`.",
                        "required": False,
                        "schema": {"type": "number", "minimum": 0, "maximum": 1},
                        "example": "0.9",
                    },
                    {
                        "name": "ban_id",
                        "in": "query",
                        "description": "Identifiant BAN de l'adresse. Si vous êtes en possession d'un identifiant BAN, il est plus efficace de faire une recherche grâce à lui que via une adresse textuelle. Requis si `q` et `cle_interop_ban` sont absents, interdit sinon.",
                        "required": False,
                        "schema": {"type": "string", "format": "uuid"},
                        "example": "207eecbf-689c-4d90-a755-cb193ad537cb",
                    },
                    {
                        "name": "cle_interop_ban",
                        "in": "query",
                        "description": "Clé d'interopérabilité BAN, comparée sans tenir compte de la casse. Si vous êtes en possession d'une clé d'interoperabilité, il est plus efficace de faire une recherche grâce à elle que via une adresse textuelle. Si vous avez accès à une clé d'interoperabilité et à un identifiant BAN, nous vous suggérons d'utiliser l'identifiant BAN. Requis si `q` et `ban_id` sont absents, interdit sinon.",
                        "required": False,
                        "schema": {"type": "string"},
                        "example": "75105_8884_00004",
                    },
                    *PAGINATION_PARAMETERS,
                ],
                "responses": {
                    "200": {
                        "description": "Liste paginée des bâtiments associés à l'adresse donnée.",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "next": {
                                            "type": ["string", "null"],
                                            "description": "URL de la page de résultats suivante",
                                        },
                                        "previous": {
                                            "type": ["string", "null"],
                                            "description": "URL de la page de résultats précédente",
                                        },
                                        "cle_interop_ban": {
                                            "type": ["string", "null"],
                                            "description": "Clé d'interopérabilité BAN reçue ou issue du géocodage. `null` pour une recherche par `ban_id`, ou si le géocodage ne renvoie pas de résultat (**geocoding_no_result**).",
                                        },
                                        "ban_id": {
                                            "type": ["string", "null"],
                                            "format": "uuid",
                                            "description": "Identifiant BAN reçu ou issu du géocodage, s'il a servi à lister les bâtiments. `null` pour une recherche par `cle_interop_ban`, si le géocodage n'a pas abouti (**geocoding_no_result**, **geocoding_score_is_too_low**), ou si les bâtiments ont été trouvés par leur clé d'interopérabilité.",
                                        },
                                        "status": {
                                            "type": "string",
                                            "enum": [
                                                "ok",
                                                "geocoding_no_result",
                                                "geocoding_score_is_too_low",
                                            ],
                                            "description": "'geocoding_score_is_too_low' si le géocodage BAN renvoie un score inférieur à 'min_score'. 'geocoding_no_result' si le géocodage ne renvoie pas de résultats. 'ok' sinon",
                                        },
                                        "score_ban": {
                                            "type": ["number", "null"],
                                            "description": "Si un géocodage a lieu, renvoie le score du meilleur résultat, celui utilisé pour lister les bâtiments. Ce score doit être supérieur à 'min_score' pour que des bâtiments soient renvoyés.",
                                        },
                                        "results": {
                                            "type": ["array", "null"],
                                            "items": {
                                                "$ref": "#/components/schemas/Building"
                                            },
                                        },
                                    },
                                }
                            }
                        },
                    },
                    "400": {
                        "description": "Requête invalide : paramètre manquant, interdit ou mal formaté, ou texte `q` refusé par la BAN (il doit contenir entre 3 et 200 caractères et commencer par une lettre ou un chiffre)."
                    },
                    "503": {
                        "description": "Recherche par `q` uniquement : la BAN est injoignable, trop lente ou en erreur, ou elle a renvoyé un identifiant BAN invalide."
                    },
                },
            }
        }
    )
    def get(self, request, *args, **kwargs):
        query_serializer = BuildingAddressQuerySerializer(data=request.query_params)
        infos: dict[str, Any] = {
            "cle_interop_ban": None,
            "ban_id": None,
            "score_ban": None,
            "status": None,
        }

        if query_serializer.is_valid():
            # Validated values: trimmed, typed, and empty ones treated as absent
            params = query_serializer.validated_data
            q = params.get("q")
            ban_id = params.get("ban_id")
            paginator = BuildingAddressCursorPagination()

            # 1. Find the addresses matching what we received
            if q:
                # 0.8 is the default value
                min_score = params.get("min_score", 0.8)
                geocoder = BanGeocoder()
                try:
                    best_result = geocoder.cle_interop_ban_best_result({"q": q})
                except BANBadRequest:
                    return Response(
                        {
                            "q": [
                                "Texte refusé par la BAN : il doit contenir entre 3 et 200 caractères et commencer par une lettre ou un chiffre."
                            ]
                        },
                        status=400,
                    )
                except BANAPIDown:
                    raise ServiceUnavailable(detail="BAN API is currently down")
                except BANInvalidBanId as error:
                    # A BAN data error: reported to us, and explained to the user
                    sentry_sdk.capture_exception(error)
                    raise ServiceUnavailable(
                        detail="La BAN a renvoyé un identifiant BAN invalide pour cette adresse."
                    )
                cle_interop_ban = best_result["cle_interop_ban"]
                score = best_result["score"]

                infos["cle_interop_ban"] = cle_interop_ban
                infos["score_ban"] = score

                if cle_interop_ban is None:
                    infos["status"] = "geocoding_no_result"
                    return paginator.get_paginated_response(None, infos)
                if score is not None and score < min_score:
                    infos["status"] = "geocoding_score_is_too_low"
                    return paginator.get_paginated_response(None, infos)

                # q and ban_id are exclusive: ban_id now holds the geocoded one
                ban_id = best_result["ban_id"]
                addresses_match = resolve_ban_address(cle_interop_ban, ban_id)
            elif ban_id:
                addresses_match = BanAddressMatch(
                    addresses=Address.objects.filter(ban_id=ban_id),
                    found_with="ban_id",
                )
            else:
                cle_interop_ban = params.get("cle_interop_ban")
                infos["cle_interop_ban"] = cle_interop_ban
                addresses_match = BanAddressMatch(
                    addresses=Address.objects.filter(
                        cle_interop__iexact=cle_interop_ban
                    ),
                    found_with="cle_interop",
                )

            # 2. Find their buildings
            buildings = filter_bdgs_by_addresses(
                Building.objects.filter(is_active=True), addresses_match.addresses
            )
            # The response only gives the BAN ID if it was used to find them
            if addresses_match.found_with == "ban_id":
                infos["ban_id"] = str(ban_id)

            infos["status"] = "ok"
            buildings = (
                # The offset pagination needs a total order. The address filter is a
                # subquery, which no longer gives the rows in any incidental order.
                buildings.order_by("id")
                .prefetch_related("addresses_internal_read_only")
                .prefetch_related(
                    Prefetch(
                        "validated_by_read_only",
                        queryset=User.objects.order_by("id"),
                    )
                )
            )
            paginated_bdgs = paginator.paginate_queryset(buildings, request)
            serialized_buildings = BuildingSerializer(paginated_bdgs, many=True)

            return paginator.get_paginated_response(serialized_buildings.data, infos)
        else:
            # Invalid data, return validation errors
            return Response(query_serializer.errors, status=400)


class MergeBuildings(RNBLoggingMixin, APIView):
    permission_classes = [RNBContributorPermission]

    @rnb_doc(
        {
            "post": {
                "summary": "Fusion de bâtiments",
                "description": LiteralStr("""\
Permet de corriger le RNB en fusionnant plusieurs bâtiments existants, donnant lieu à la création d'un nouveau bâtiment.

Cet endpoint nécessite d'être identifié (en-tête `Authorization: Token <votre token>`) et d'avoir des droits d'édition du RNB.

Les adresses du nouveau bâtiment sont définies par l'un des deux champs suivants, obligatoirement :
* `merge_existing_addresses` à `true` : le nouveau bâtiment reprend les adresses des bâtiments fusionnés ;
* `addresses_cle_interop` : liste des adresses du nouveau bâtiment, éventuellement vide (`[]`).

La fusion est refusée (400) si :
* `rnb_ids` contient moins de 2 identifiants, ou un identifiant qui ne fait pas 12 caractères (les identifiants s'écrivent sans tirets) ;
* `addresses_cle_interop` est absent alors que `merge_existing_addresses` n'est pas à `true`, ou contient des adresses alors que `merge_existing_addresses` est à `true` ;
* une clé d'interopérabilité ne fait pas entre 5 et 30 caractères ;
* une clé d'interopérabilité désigne autre chose qu'un numéro (voie, lieu-dit ou commune) ;
* l'un des bâtiments est inactif ;
* la géométrie de l'un des bâtiments n'est pas un polygone ou un multipolygone ;
* les bâtiments ne sont pas contigus : leurs géométries doivent se toucher pour former un seul polygone.
                """),
                "operationId": "mergeBuildings",
                "parameters": [],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "example": {
                                "comment": "un seul et même bâtiment",
                                "rnb_ids": ["XXXXYYYYZZZZ", "AAAABBBBCCCC"],
                                "merge_existing_addresses": True,
                                "status": "constructed",
                            },
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "comment": {
                                        "type": "string",
                                        "description": """Commentaire optionnel associé à l'opération""",
                                    },
                                    "rnb_ids": {
                                        "type": "array",
                                        "description": "Liste des ID-RNB des bâtiments à fusionner : au moins 2 identifiants de 12 caractères, sans tirets.",
                                        "minItems": 2,
                                        "example": ["XXXXYYYYZZZZ", "AAAABBBBCCCC"],
                                    },
                                    "merge_existing_addresses": {
                                        "type": "boolean",
                                        "description": LiteralStr(
                                            """\
- `true` : le bâtiment nouvellement créé hérite des adresses des bâtiments dont il est issu. `addresses_cle_interop` ne doit alors contenir aucune adresse.
- `false` ou absent : le champ `addresses_cle_interop` est obligatoire et détermine les adresses du bâtiment."""
                                        ),
                                    },
                                    "addresses_cle_interop": {
                                        "type": "array",
                                        "description": "Liste des clés d'interopérabilité BAN liées au nouveau bâtiment créé, chacune entre 5 et 30 caractères. Si une liste vide est passée sans `merge_existing_addresses` à `true`, le bâtiment ne sera lié à aucune adresse. Obligatoire si `merge_existing_addresses` n'est pas à `true`.",
                                        "example": [
                                            "75105_8884_00004",
                                            "75105_8884_00006",
                                        ],
                                    },
                                    "status": {
                                        "type": "string",
                                        "enum": get_status_list(),
                                        "description": "Statut du bâtiment.",
                                        "example": "constructed",
                                    },
                                },
                                "required": ["rnb_ids", "status"],
                            },
                        }
                    },
                },
                "responses": {
                    "201": {
                        "description": "Détails du bâtiment nouvellement créé",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "allOf": [
                                        {"$ref": "#/components/schemas/Building"},
                                    ]
                                }
                            }
                        },
                    },
                    "400": {
                        "description": "Requête invalide ou fusion refusée (voir les cas de refus dans la description)."
                    },
                    **EDITION_AUTH_RESPONSES,
                    "503": {
                        "description": "Service temporairement indisponible (l'API de la BAN répond en erreur)"
                    },
                    "404": {
                        "description": "ID-RNB inconnu ou une clé d'interopérabilité n'a pas été trouvée auprès de la BAN"
                    },
                },
            }
        }
    )
    def post(self, request):
        serializer = BuildingMergeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        data = serializer.data
        user = request.user

        with transaction.atomic():
            contribution = Contribution(
                text=data.get("comment"),
                user=user,
            )
            contribution.save()

            event_origin = {
                "source": "contribution",
                "contribution_id": contribution.id,
            }

            rnb_ids = data.get("rnb_ids")
            buildings = []
            for rnb_id in rnb_ids:
                building = get_object_or_404(Building, rnb_id=rnb_id)
                buildings.append(building)

            status = data.get("status")

            merge_existing_addresses = data.get("merge_existing_addresses")
            if merge_existing_addresses:
                addresses_cle_interop = Address.cle_interop_from_internal_ids(
                    [
                        internal_id
                        for building in buildings
                        for internal_id in (building.addresses_internal_id or [])
                    ]
                )
            else:
                addresses_cle_interop = data.get("addresses_cle_interop")

            # remove possible duplicates
            addresses_cle_interop = list(set(addresses_cle_interop))

            try:
                new_building = Building.merge(
                    buildings, user, event_origin, status, addresses_cle_interop
                )
            except BANAPIDown:
                raise ServiceUnavailable(detail="BAN API is currently down")
            except BANUnknownCleInterop:
                raise NotFound(detail="Cle d'intéropérabilité not found on the BAN API")
            except BANBadResultType:
                raise BadRequest(
                    detail="BAN result has not the expected type (must be 'numero')"
                )
            except InvalidOperation as e:
                raise BadRequest(detail=e.api_message_with_details())

            # update the contribution now that the rnb_id is known
            contribution.rnb_id = new_building.rnb_id
            contribution.save()

        serializer = BuildingSerializer(new_building, with_plots=False)
        return Response(serializer.data, status=http_status.HTTP_201_CREATED)


class SplitBuildings(RNBLoggingMixin, APIView):
    permission_classes = [RNBContributorPermission]

    @rnb_doc(
        {
            "post": {
                "summary": "Scission de bâtiments",
                "description": LiteralStr(
                    """\
Permet de corriger le RNB en scindant un bâtiment existant, donnant lieu à la création de plusieurs nouveaux bâtiments.

Cet endpoint nécessite d'être identifié (en-tête `Authorization: Token <votre token>`) et d'avoir des droits d'édition du RNB.

La scission est refusée (400) si :
* `created_buildings` contient moins de 2 bâtiments ;
* le bâtiment à scinder est inactif ;
* une clé d'interopérabilité ne fait pas entre 5 et 30 caractères ;
* une clé d'interopérabilité désigne autre chose qu'un numéro (voie, lieu-dit ou commune) ;
* la géométrie de l'un des bâtiments créés ne respecte pas les règles décrites pour le champ `shape`."""
                ),
                "operationId": "splitBuildings",
                "parameters": [
                    {
                        "name": "rnb_id",
                        "in": "path",
                        "description": "Identifiant unique du bâtiment dans le RNB (ID-RNB)",
                        "required": True,
                        "schema": {"type": "string"},
                        "example": "MFD5CFNA7GX5",
                    },
                ],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "example": {
                                "comment": "deux bâtiments distincts",
                                "created_buildings": [
                                    {
                                        "status": "constructed",
                                        "shape": "POLYGON((-0.280518618884989 47.18802712764387, -0.280312563687183 47.18800773707939, -0.280354544338391 47.18778578845762, -0.280374443008843 47.18780865208074, -0.28033686595634 47.18799443363734, -0.280496410208815 47.18800973584818, -0.280518618884989 47.18802712764387))",
                                        "addresses_cle_interop": ["49125_0355_00024"],
                                    },
                                    {
                                        "status": "constructed",
                                        "shape": "POLYGON((-0.280518618884989 47.18802712764387, -0.280496410208815 47.18800973584818, -0.28053964857276 47.187830101194784, -0.280374443008843 47.18780865208074, -0.280354544338391 47.18778578845762, -0.280580994183435 47.18781451259896, -0.280518618884989 47.18802712764387))",
                                        "addresses_cle_interop": ["49125_0355_00030"],
                                    },
                                ],
                            },
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "comment": {
                                        "type": "string",
                                        "description": """Commentaire optionnel associé à l'opération""",
                                    },
                                    "created_buildings": {
                                        "type": "array",
                                        "description": "Liste des bâtiments issus de la scission (au moins 2).",
                                        "minItems": 2,
                                        "items": {
                                            "type": "object",
                                            "properties": {
                                                "status": {
                                                    "type": "string",
                                                    "enum": get_status_list(),
                                                    "description": "Statut du bâtiment.",
                                                    "example": "constructed",
                                                },
                                                "shape": {
                                                    "type": "string",
                                                    "description": LiteralStr(
                                                        "Géométrie du bâtiment au format WKT ou HEX, en WGS84.\n\nLa géométrie doit :\n"
                                                        + get_shape_rules(
                                                            max_move_meters=100
                                                        )
                                                    ),
                                                    "example": "POLYGON((-0.280581 47.187815, -0.280519 47.188027, -0.280313 47.188008, -0.280355 47.187786, -0.280581 47.187815))",
                                                },
                                                "addresses_cle_interop": {
                                                    "type": "array",
                                                    "description": "Liste des clés d'interopérabilité BAN des adresses associées, chacune entre 5 et 30 caractères. Peut être vide (`[]`).",
                                                    # "items": {"type": "string"},
                                                    "example": [
                                                        "75105_8884_00004",
                                                        "75105_8884_00006",
                                                    ],
                                                },
                                            },
                                            "required": [
                                                "status",
                                                "shape",
                                                "addresses_cle_interop",
                                            ],
                                        },
                                    },
                                },
                                "required": ["created_buildings"],
                            },
                        }
                    },
                },
                "responses": {
                    "201": {
                        "description": "Détails des bâtiments nouvellement créés",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "array",
                                    "items": {"$ref": "#/components/schemas/Building"},
                                }
                            }
                        },
                    },
                    "400": {
                        "description": "Requête invalide ou scission refusée (voir les cas de refus dans la description)."
                    },
                    **EDITION_AUTH_RESPONSES,
                    "503": {
                        "description": "Service temporairement indisponible (l'API de la BAN répond en erreur)"
                    },
                    "404": {
                        "description": "ID-RNB inconnu ou une clé d'interopérabilité n'a pas été trouvée auprès de la BAN"
                    },
                },
            },
        }
    )
    def post(self, request, rnb_id):
        serializer = BuildingSplitSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        data = serializer.data
        user = request.user

        with transaction.atomic():
            rnb_id = clean_rnb_id(rnb_id)
            comment = data.get("comment")

            contribution = Contribution(
                text=comment,
                user=user,
                rnb_id=rnb_id,
            )
            contribution.save()

            event_origin = {
                "source": "contribution",
                "contribution_id": contribution.id,
            }

            created_buildings: list[SplitCreatedBuilding] = data.get(
                "created_buildings"
            )

            try:
                building = get_object_or_404(Building, rnb_id=rnb_id)
                new_buildings = building.split(created_buildings, user, event_origin)
            except BANAPIDown:
                raise ServiceUnavailable(detail="BAN API is currently down")
            except BANUnknownCleInterop:
                raise NotFound(detail="Cle d'intéropérabilité not found on the BAN API")
            except BANBadResultType:
                raise BadRequest(
                    detail="BAN result has not the expected type (must be 'numero')"
                )
            except InvalidOperation as e:
                raise BadRequest(detail=e.api_message_with_details())

        serializer = BuildingSerializer(new_buildings, with_plots=False, many=True)
        return Response(serializer.data, status=http_status.HTTP_201_CREATED)


class ADSViewSet(RNBLoggingMixin, viewsets.ModelViewSet):
    queryset = ADS.objects.all()
    serializer_class = ADSSerializer
    lookup_field = "file_number"
    pagination_class = PageNumberPagination
    permission_classes = [ADSPermission]
    http_method_names = ["get", "post", "put", "delete"]

    def get_queryset(self):
        search = ADSSearch(**self.request.query_params.dict())

        if not search.is_valid():
            raise ParseError({"errors": search.errors})

        return search.get_queryset()

    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    def retrieve(self, request, *args, **kwargs):
        return super().retrieve(request, *args, **kwargs)

    def create(self, request, *args, **kwargs):
        return super().create(request, *args, **kwargs)

    def update(self, request, *args, **kwargs):
        return super().update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        return super().destroy(request, *args, **kwargs)


class RNBAuthToken(ObtainAuthToken):
    throttle_classes = [LoginRateThrottle]
    throttle_scope = "login"

    @rnb_doc(
        {
            "post": {
                "summary": "Connexion",
                "description": LiteralStr(
                    """Échange un identifiant et un mot de passe contre un jeton d'API.

Si le compte a configuré une application d'authentification, le champ `otp` est requis : code à 6 chiffres de l'application ou l'un des codes de secours.
                """
                ),
                "operationId": "login",
                **PASSWORD_AUTH_DOC,
                "requestBody": credentials_body_doc(
                    properties={
                        **CREDENTIALS_PROPERTIES,
                        "otp": {
                            "type": "string",
                            "description": "Code à 6 chiffres de l'application d'authentification, ou code de secours.",
                            "example": "123456",
                        },
                    }
                ),
                "responses": {
                    "200": {
                        "description": "Connexion réussie.",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        **LOGIN_BODY_PROPERTIES,
                                        "mfa_setup_suggested": {
                                            "type": "boolean",
                                            "description": "Présent (`true`) quand la configuration d'une application d'authentification est proposée sans être obligatoire.",
                                        },
                                    },
                                }
                            }
                        },
                    },
                    "400": BAD_CREDENTIALS_DOC,
                    "401": password_auth_401_doc(
                        MFAError.REQUIRED, MFAError.INVALID, MFAError.SETUP_REQUIRED
                    ),
                    "429": LOGIN_THROTTLE_DOC,
                },
            }
        }
    )
    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.validated_data["user"]

        outcome = login_mfa_outcome(user=user, otp=request.data.get("otp"))
        if isinstance(outcome, MFAError):
            return mfa_error_response(outcome)

        body = login_response_body(user)
        if outcome == LoginMFAOutcome.SETUP_SUGGESTED:
            body["mfa_setup_suggested"] = True
        return Response(body)


class SandboxAuthenticationError(AuthenticationFailed):
    pass


def sandbox_only(func):
    def wrapper(self, request, *args, **kwargs):
        if settings.ENVIRONMENT != "sandbox":
            print("Sandbox only endpoint called in non-sandbox environment")
            raise NotFound()

        if not has_sandbox_secret(request):
            raise SandboxAuthenticationError()
        return func(self, request, *args, **kwargs)

    return wrapper


class GetUserToken(APIView):
    @sandbox_only
    def get(self, request, user_email_b64):
        user_email = urlsafe_base64_decode(user_email_b64).decode()
        # A production account that was never mirrored here is a "not found",
        # not a server error: production turns it into a reported gap.
        user = get_object_or_404(User, email__iexact=user_email)
        try:
            token = Token.objects.get(user=user)
        except Token.DoesNotExist:
            token = None
        return Response({"token": token.key if token else None})


class GetCurrentUserTokens(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request) -> Response:
        user = request.user
        token = Token.objects.get(
            user=user
        )  # Exists because it's used to authenticate the request

        sandbox_token = self._get_sandbox_token(user)

        return Response(
            {
                "production_token": token.key if token else None,
                "sandbox_token": sandbox_token,
            }
        )

    def _get_sandbox_token(self, user: User) -> str | None:
        if not settings.HAS_SANDBOX:
            return None

        try:
            return SandboxClient().get_user_token(user.email)
        except SandboxClientError as error:
            # Answering without a token is the right call either way: the user
            # sees their production token instead of an error page. But the two
            # causes are not equivalent, and swallowing them both is what let a
            # mirroring gap go unnoticed for months.
            if error.status_code == http_status.HTTP_404_NOT_FOUND:
                logger.warning(
                    "User %s has no sandbox account: they were never mirrored",
                    user.pk,
                )
                sentry_sdk.capture_message(
                    "A production user has no sandbox account", level="warning"
                )
            else:
                logger.exception(
                    "Failed to fetch the sandbox token of user %s", user.pk
                )
                sentry_sdk.capture_exception(error)
            return None


class DiffusionDatabaseView(APIView):
    def get(self, request):
        """Lists all databases in which ID-RNBs are published and available attributes"""
        databases = DiffusionDatabase.objects.filter(is_displayed=True)
        serializer = DiffusionDatabaseSerializer(databases, many=True)
        return Response(serializer.data)


class OrganizationView(APIView):
    def get(self, request):
        """Lists all organization names"""
        organizations = Organization.objects.all()
        names = [org.name for org in organizations]
        return Response(names)


def get_all_endpoints_schema(request):
    schema_dict = build_schema_all_endpoints()
    schema_yml = yaml.dump(
        schema_dict, default_flow_style=False, allow_unicode=True, sort_keys=False
    )

    response = HttpResponse(schema_yml, content_type="application/x-yaml")
    response["Content-Disposition"] = 'attachment; filename="schema.yml"'

    return response


class ActivateUser(APIView):
    def get(self, request, user_id_b64, token):
        try:
            uid = urlsafe_base64_decode(user_id_b64).decode()
            user = User.objects.get(pk=uid)
        except (TypeError, ValueError, OverflowError, User.DoesNotExist) as e:
            user = None

        site_url = settings.FRONTEND_URL

        if user and default_token_generator.check_token(user, token):
            user.is_active = True
            user.save()
            link_user_to_organization(user)
            return redirect(
                f"{site_url}/activation?status=success&email={urllib.parse.quote(user.email)}"
            )
        else:
            return redirect(f"{site_url}/activation?status=error")


class RequestPasswordReset(APIView):
    def post(self, request):

        email = request.data.get("email")
        if email is None:
            return JsonResponse({"error": "L'adresse email est requise"}, status=400)

        try:
            user = User.objects.get(email__iexact=email)
        except User.DoesNotExist:
            # We do not want someone to know if an email is in the database or not:
            # even if the user does not exist, we still return a 204 status code
            return Response(None, status=204)

        # We found a user with the email, we continue

        # We generate the token. Note, Django does not need to store the "request new password" token in the database
        # (explanation: https://stackoverflow.com/questions/46234627/how-does-default-token-generator-store-tokens)
        token = default_token_generator.make_token(user)

        # We also need the user id in base 64
        user_id_b64 = get_user_id_b64(user)

        # Send to the stored address: the submitted one may differ in case
        email = build_reset_password_email(token, user_id_b64, user.email)

        # Send the email
        # Might do: use a queue to send the email instead of a synchronous call
        email.send()

        return Response(None, status=204)


class ChangePassword(APIView):

    # About security:
    # This endpoint is used to change the password of a user. It is very sensitive. It should be hardened.
    # - In case of wrong user id/token couple, always return a 404 status code
    # - Throttle the endpoint to avoid brute force attacks
    # - Do not log the use of this endpoint, the risk would be to log the new password in the logs, which is a security risk.
    # - Validate the new password is strong enough (validated against the AUTH_PASSWORD_VALIDATORS validators set in settings.py)

    # about scoped throttles in DRF: https://www.django-rest-framework.org/api-guide/throttling/#scopedratethrottle
    throttle_scope = "change_password"

    def patch(self, request, user_id_b64, token):

        # #################
        # First, we verify the couple user_id/token is valid, otherwise we return a 404 status code

        try:
            # Convert Base 64 user id to string
            user_id = get_user_id_from_b64(user_id_b64)
        except binascii.Error:
            # We return a 404 status code if the user does not exist.
            # We do not provide information about the user or the token.
            return Response(None, status=404)

        # Retrieve the user
        try:

            user = User.objects.get(pk=user_id)
        except User.DoesNotExist:
            # We return a 404 status code if the user does not exist.
            # We do not provide information about the user or the token.
            return Response(None, status=404)

        # We check if the token is valid
        if not default_token_generator.check_token(user, token):
            # We return a 404 status code if the token is not valid for this user.
            # We do not provide information about the user or the token.
            return Response(None, status=404)

        # #################
        # Second, we verify the new password is valid

        password = request.data.get("password")
        if password is None:
            return JsonResponse(
                {"error": ["Le nouveau mot de passe est requis"]}, status=400
            )

        confirm_password = request.data.get("confirm_password")
        if confirm_password is None:
            return JsonResponse(
                {"error": ["La confirmation du nouveau mot de passe est requise"]},
                status=400,
            )

        if password != confirm_password:
            return JsonResponse(
                {"error": ["Les deux mots de passe ne correspondent pas"]}, status=400
            )

        # Verify the password is strong enough (validated against the AUTH_PASSWORD_VALIDATORS validators set in settings.py)
        try:
            validate_password(password, user)
        except ValidationError as e:
            return JsonResponse({"error": e.messages}, status=400)

        # We change the password
        user.set_password(password)
        user.save()

        return Response(None, status=204)
