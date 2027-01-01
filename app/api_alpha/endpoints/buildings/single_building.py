from collections import defaultdict

from api_alpha.apps import LiteralStr
from api_alpha.exceptions import BadRequest, ServiceUnavailable
from api_alpha.permissions import ReadOnly, RNBContributorPermission
from api_alpha.serializers.building_history import BuildingHistorySerializer
from api_alpha.serializers.serializers import (
    BuildingGeoJSONSerializer,
    BuildingSerializer,
    BuildingUpdateSerializer,
)
from api_alpha.utils.logging_mixin import RNBLoggingMixin
from api_alpha.utils.rnb_doc import (
    ALL_STATUS_MD,
    EDITION_AUTH_RESPONSES,
    get_shape_rules,
    get_status_list,
    rnb_doc,
)
from batid.exceptions import (
    BANAPIDown,
    BANBadResultType,
    BANUnknownCleInterop,
    InvalidOperation,
)
from batid.list_bdg import attach_plots, list_bdgs
from batid.models import Building, Contribution, EventAnnotation, Trophy
from batid.services.bdg_about_id import get_about_id
from batid.services.bdg_history import get_bdg_history
from batid.services.rnb_id import clean_rnb_id
from django.contrib.gis.geos import GEOSGeometry
from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework import status as http_status
from rest_framework.exceptions import NotFound
from rest_framework.response import Response
from rest_framework.views import APIView


class SingleBuildingHistory(RNBLoggingMixin, APIView):
    def get(self, request, rnb_id):

        rnb_id = clean_rnb_id(rnb_id)

        # check the building exists
        get_object_or_404(Building, rnb_id=rnb_id)

        rows = get_bdg_history(rnb_id=rnb_id)

        annotations_by_event_id = self._get_annotations_by_event_id(rows)

        serializer = BuildingHistorySerializer(
            rows,
            many=True,
            context={"annotations_by_event_id": annotations_by_event_id},
        )

        return Response(serializer.data)

    def _get_annotations_by_event_id(self, rows: list[dict]) -> dict[str, list]:
        """Preload all annotations of the history events grouped by event_id.

        A single query collects the annotations of every event_id present in the
        history, avoiding a N+1 query when serializing each event.
        """
        event_ids = {
            row["event"]["id"]
            for row in rows
            if row.get("event") and row["event"].get("id")
        }

        annotations_by_event_id: dict[str, list] = defaultdict(list)
        annotations = EventAnnotation.objects.filter(
            event_id__in=event_ids
        ).select_related("reviewer__profile__organization")
        for annotation in annotations:
            annotations_by_event_id[str(annotation.event_id)].append(annotation)

        return annotations_by_event_id


class SingleBuildingAboutId(RNBLoggingMixin, APIView):
    @rnb_doc(
        {
            "get": {
                "summary": "Devenir d'un identifiant RNB",
                "description": LiteralStr("""\
Cet endpoint permet de savoir ce qu'est devenu un identifiant RNB que vous connaissez déjà, par exemple après un rapprochement de votre base de données avec le RNB.

* Si l'identifiant est toujours actif, `last_active_children` est vide.
* Si l'identifiant a été fusionné ou scindé, `last_active_children` contient les identifiants actifs qui en sont issus. La filiation est suivie jusqu'au bout : si un bâtiment issu de la fusion ou de la scission a lui-même été fusionné, scindé ou désactivé, ce sont ses descendants actifs qui sont indiqués.
* Si une fusion ou une scission a été annulée, les identifiants d'origine, réactivés, sont indiqués à la place de ceux qui avaient été créés.
* Si l'identifiant a été désactivé, ou si aucun descendant actif n'a été retrouvé, `last_active_children` est vide.

`event_type`, `updated_at`, `event_origin` et `author` décrivent le dernier événement subi par l'identifiant interrogé.

`lineage_events` décrit la filiation de l'identifiant : la liste des fusions, scissions et annulations dont sont issus ses ancêtres et ses descendants, bâtiments inactifs intermédiaires inclus, triée par date. Chaque événement indique les identifiants qu'il a désactivés (`from`) et ceux qu'il a rendus actifs (`to`), son origine (`event_origin`) et son auteur (`author`). Une annulation inverse l'événement annulé : ses `from` et `to` sont ceux de cet événement, échangés. La liste est vide si l'identifiant n'a jamais pris part à une fusion ou une scission.

Pour quelques fusions anciennes dont l'historique est incomplet, `to` est vide et la filiation s'arrête à cet événement.

NB : l'URL se termine nécessairement par un slash (/).
"""),
                "operationId": "getBuildingAboutId",
                "parameters": [
                    {
                        "name": "rnb_id",
                        "in": "path",
                        "description": "Identifiant unique du bâtiment dans le RNB (ID-RNB)",
                        "required": True,
                        "schema": {"type": "string"},
                        "example": "W44348A6F5JT",
                    }
                ],
                "responses": {
                    "200": {
                        "description": "Devenir de l'identifiant RNB",
                        "content": {
                            "application/json": {
                                # Without it, the example is built from the shared
                                # schemas: an active building, child of itself.
                                "example": {
                                    "rnb_id": "W44348A6F5JT",
                                    "is_active": False,
                                    "status": "constructed",
                                    "event_type": "merge",
                                    "updated_at": "2025-07-16T15:55:38.150140Z",
                                    "event_origin": {
                                        "type": "contribution",
                                        "id": 14131,
                                    },
                                    "author": {
                                        "id": 1,
                                        "username": "n.martin",
                                        "organization_name": "Mairie de Dreux",
                                        "organization_short_name": "Dreux",
                                    },
                                    "last_active_children": ["7YCCXR7VXDQW"],
                                    "lineage_events": [
                                        {
                                            "event_id": "13a2d136-6141-4cbf-9d56-66d014bc8e07",
                                            "event_type": "merge",
                                            "date": "2025-07-16T15:55:38.150140Z",
                                            "from": [
                                                "G4YTT81VRJB4",
                                                "NP9FYX5P54FV",
                                                "TCKVJ4KMFJH3",
                                                "W44348A6F5JT",
                                            ],
                                            "to": ["7YCCXR7VXDQW"],
                                            "event_origin": {
                                                "type": "contribution",
                                                "id": 14131,
                                            },
                                            "author": {
                                                "id": 1,
                                                "username": "n.martin",
                                                "organization_name": "Mairie de Dreux",
                                                "organization_short_name": "Dreux",
                                            },
                                        }
                                    ],
                                },
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "rnb_id": {
                                            "$ref": "#/components/schemas/RNBID"
                                        },
                                        "is_active": {
                                            "$ref": "#/components/schemas/BuildingIsActive"
                                        },
                                        "status": {
                                            "$ref": "#/components/schemas/BuildingStatus"
                                        },
                                        "event_type": {
                                            "type": ["string", "null"],
                                            "description": "Type du dernier événement subi par l'identifiant.",
                                            "example": "merge",
                                        },
                                        "updated_at": {
                                            "type": "string",
                                            "format": "date-time",
                                            "description": "Date du dernier événement subi par l'identifiant.",
                                            "example": "2026-12-31T00:00:00Z",
                                        },
                                        "event_origin": {
                                            "type": "object",
                                            "description": "Origine du dernier événement : contribution, import, correction de données (data_fix), etc.",
                                            "properties": {
                                                "type": {
                                                    "type": ["string", "null"],
                                                    "example": "contribution",
                                                },
                                                "id": {
                                                    "type": ["integer", "null"],
                                                    "example": 1234,
                                                },
                                            },
                                        },
                                        "author": {
                                            "anyOf": [
                                                {
                                                    "$ref": "#/components/schemas/PublicUser"
                                                },
                                                {"type": "null"},
                                            ],
                                            "description": "Auteur du dernier événement, s'il est connu.",
                                        },
                                        "last_active_children": {
                                            "type": "array",
                                            "description": "Identifiants RNB actifs au bout de la filiation de l'identifiant interrogé. Vide si l'identifiant est actif ou si aucun descendant actif n'a été retrouvé.",
                                            "items": {
                                                "$ref": "#/components/schemas/RNBID"
                                            },
                                        },
                                        "lineage_events": {
                                            "type": "array",
                                            "description": "Fusions, scissions et annulations dont sont issus les ancêtres et les descendants de l'identifiant interrogé, triées par date. Des événements faits ensemble, dans une même opération, ont la même date.",
                                            "items": {
                                                "type": "object",
                                                "properties": {
                                                    "event_id": {
                                                        "type": "string",
                                                        "format": "uuid",
                                                        "description": "Identifiant de l'événement.",
                                                    },
                                                    "event_type": {
                                                        "type": "string",
                                                        "enum": [
                                                            "merge",
                                                            "split",
                                                            "revert_merge",
                                                            "revert_split",
                                                        ],
                                                        "description": "Type de l'événement.",
                                                        "example": "merge",
                                                    },
                                                    "date": {
                                                        "type": "string",
                                                        "format": "date-time",
                                                        "description": "Date de l'événement.",
                                                        "example": "2026-12-31T00:00:00Z",
                                                    },
                                                    "from": {
                                                        "type": "array",
                                                        "description": "Identifiants RNB désactivés par l'événement.",
                                                        "items": {
                                                            "$ref": "#/components/schemas/RNBID"
                                                        },
                                                    },
                                                    "to": {
                                                        "type": "array",
                                                        "description": "Identifiants RNB rendus actifs par l'événement : créés par une fusion ou une scission, réactivés par une annulation. Vide pour quelques fusions anciennes dont l'historique est incomplet.",
                                                        "items": {
                                                            "$ref": "#/components/schemas/RNBID"
                                                        },
                                                    },
                                                    "event_origin": {
                                                        "type": "object",
                                                        "description": "Origine de l'événement, au même format que `event_origin` ci-dessus.",
                                                        "properties": {
                                                            "type": {
                                                                "type": [
                                                                    "string",
                                                                    "null",
                                                                ],
                                                                "example": "contribution",
                                                            },
                                                            "id": {
                                                                "type": [
                                                                    "integer",
                                                                    "null",
                                                                ],
                                                                "example": 1234,
                                                            },
                                                        },
                                                    },
                                                    "author": {
                                                        "anyOf": [
                                                            {
                                                                "$ref": "#/components/schemas/PublicUser"
                                                            },
                                                            {"type": "null"},
                                                        ],
                                                        "description": "Auteur de l'événement, s'il est connu.",
                                                    },
                                                },
                                            },
                                        },
                                    },
                                },
                            }
                        },
                    },
                    "404": {"description": "Identifiant RNB inconnu"},
                },
            }
        }
    )
    def get(self, request, rnb_id):

        about = get_about_id(clean_rnb_id(rnb_id))

        if about is None:
            raise NotFound()

        return Response(about)


class SingleBuilding(RNBLoggingMixin, APIView):
    permission_classes = [ReadOnly | RNBContributorPermission]

    @rnb_doc(
        {
            "get": {
                "summary": "Consultation d'un bâtiment",
                "description": f"Cet endpoint permet de récupérer l'ensemble des attributs d'un bâtiment à partir de son identifiant RNB. Il renvoie les bâtiments de statut {ALL_STATUS_MD}, qu'ils soient actifs ou désactivés (`is_active` à `false`), alors que la liste des bâtiments n'affiche jamais les désactivés et, par défaut, que les statuts `constructed` et `notUsable`. NB : l'URL se termine nécessairement par un slash (/).",
                "operationId": "getBuilding",
                "parameters": [
                    {
                        "name": "rnb_id",
                        "in": "path",
                        "description": "Identifiant unique du bâtiment dans le RNB (ID-RNB)",
                        "required": True,
                        "schema": {"type": "string"},
                        "example": "MFD5CFNA7GX5",
                    },
                    {
                        "name": "withPlots",
                        "in": "query",
                        "description": "Inclure les parcelles intersectant le bâtiment. Valeur attendue : 1. Chaque parcelle associée intersecte le bâtiment correspondant. Elle contient son identifiant ainsi que le taux de couverture du bâtiment par cette parcelle.",
                        "required": False,
                        "schema": {"type": "string"},
                        "example": "1",
                    },
                    {
                        "name": "format",
                        "in": "query",
                        "description": "Format de la réponse. Valeurs possibles : `json` (par défaut) ou `geojson`. En format `geojson`, la réponse est un objet de type Feature tel que défini dans le standard GeoJSON.",
                        "required": False,
                        "schema": {"type": "string"},
                        "example": "geojson",
                    },
                ],
                "responses": {
                    "200": {
                        "description": "Détails du bâtiment",
                        "content": {
                            # Both formats are sent as application/json: "required"
                            # tells them apart in the oneOf
                            "application/json": {
                                "schema": {
                                    "oneOf": [
                                        {
                                            "title": "Building (format=json)",
                                            "description": "Réponse par défaut, ou avec le paramètre `format=json`",
                                            "required": ["rnb_id"],
                                            "allOf": [
                                                {
                                                    "$ref": "#/components/schemas/Building"
                                                },
                                                {
                                                    "$ref": "#/components/schemas/BuildingWPlots"
                                                },
                                            ],
                                        },
                                        {
                                            "title": "BuildingFeature (format=geojson)",
                                            "description": "Réponse avec le paramètre `format=geojson`",
                                            "required": ["type", "geometry"],
                                            # allOf rather than a $ref with siblings,
                                            # which tools following OpenAPI 3.0 ignore
                                            "allOf": [
                                                {
                                                    "$ref": "#/components/schemas/BuildingGeoJSON"
                                                }
                                            ],
                                        },
                                    ]
                                }
                            },
                        },
                    },
                    "404": {
                        "description": f"Aucun bâtiment de statut {ALL_STATUS_MD} ne correspond à cet identifiant RNB."
                    },
                },
            }
        },
        with_400=False,
    )
    def get(self, request, rnb_id):

        # check if we need to include plots
        with_plots_param = request.query_params.get("withPlots", False)
        with_plots = with_plots_param == "1"

        qs = list_bdgs(
            {"user": request.user, "status": "all"},
            only_active=False,
        )
        building = get_object_or_404(qs, rnb_id=clean_rnb_id(rnb_id))
        if with_plots:
            attach_plots([building])

        # get the "format" query parameter
        format_param = request.query_params.get("format", "json").lower()

        if format_param == "geojson":
            serializer = BuildingGeoJSONSerializer(building, with_plots=with_plots)
        else:
            serializer = BuildingSerializer(building, with_plots=with_plots)

        return Response(serializer.data)

    @rnb_doc(
        {
            "patch": {
                "summary": "Mise à jour ou désactivation/réactivation d'un bâtiment",
                "description": LiteralStr("""\
Cet endpoint permet de :
* mettre à jour un bâtiment existant (status, addresses_cle_interop, shape)
* désactiver son ID-RNB s'il s'avère qu'il ne devrait pas faire partie du
  RNB. Par exemple un arbre qui aurait été par erreur répertorié comme un
  bâtiment du RNB.
* réactiver un ID-RNB, si celui-ci a été désactivé par erreur.
* valider un bâtiment.

Il n'est pas possible de simultanément mettre à jour un bâtiment et de le désactiver/réactiver.
Il n'est pas possible de simultanément valider un bâtiment et de le désactiver/réactiver.

Cet endpoint nécessite d'être identifié (en-tête `Authorization: Token <votre token>`) et d'avoir des droits d'édition du RNB.

Exemples valides:
* ```{"comment": "faux bâtiment", "is_active": false}```
* ```{"comment": "RNB ID désactivé par erreur, on le réactive", "is_active": true}```
* ```{"comment": "bâtiment démoli", "status": "demolished"}```
* ```{"comment": "bâtiment en ruine", "status": "notUsable", "addresses_cle_interop": ["75105_8884_00004"]}```
* ```{"comment": "je valide ce bâtiment", "is_valid": true}```

La requête est refusée (400) si :
* le corps est vide ou ne contient que `comment`, ou combine `is_active` avec `status`, `addresses_cle_interop`, `shape` ou `is_valid` ;
* le bâtiment est inactif et la requête ne demande pas sa réactivation (une requête qui ne change rien peut répondre 204) ;
* `is_active` vaut `false` alors que le bâtiment est déjà inactif ;
* `is_active` vaut `true` alors que la dernière opération sur le bâtiment n'est pas une désactivation (par exemple un bâtiment désactivé par une fusion ou une scission) ;
* une clé d'interopérabilité ne fait pas entre 5 et 30 caractères ;
* une clé d'interopérabilité désigne autre chose qu'un numéro (voie, lieu-dit ou commune) ;
* la nouvelle géométrie ne respecte pas les règles décrites pour le champ `shape`.
"""),
                "operationId": "patchBuilding",
                "parameters": [
                    {
                        "name": "rnb_id",
                        "in": "path",
                        "description": "Identifiant unique du bâtiment dans le RNB (ID-RNB)",
                        "required": True,
                        "schema": {"type": "string"},
                        "example": "MFD5CFNA7GX5",
                    }
                ],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "example": {
                                "comment": "bâtiment démoli",
                                "status": "demolished",
                            },
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "comment": {
                                        "type": "string",
                                        "description": "Texte associé à la modification et la justifiant.",
                                        "example": "Le bâtiment est démoli.",
                                    },
                                    "is_active": {
                                        "type": "boolean",
                                        "description": LiteralStr(
                                            """\
* `false` : l'ID-RNB est désactivé, car sa présence dans le RNB est une erreur. Ne permet *pas* de signaler une démolition, qui doit se faire par une mise à jour du statut.
* `true` : l'ID-RNB est réactivé. À utiliser uniquement pour annuler une désactivation accidentelle : la réactivation est refusée si la dernière opération sur le bâtiment n'est pas une désactivation."""
                                        ),
                                    },
                                    "status": {
                                        "type": "string",
                                        "enum": get_status_list(),
                                        "description": f"Statut du bâtiment.",
                                        "example": "demolished",
                                    },
                                    "addresses_cle_interop": {
                                        "type": "array",
                                        # currently a bug in gitbook, addding info on items hides the description
                                        # "items": {"type": "string"},
                                        "description": LiteralStr(
                                            """\
Liste des clés d'interopérabilité BAN liées au bâtiment.

Chaque clé fait entre 5 et 30 caractères.

Si ce paramètre est :
* absent, alors les clés ne sont pas modifiées.
* présent et que sa valeur est une liste vide (`[]`), alors le bâtiment ne sera plus lié à aucune adresse."""
                                        ),
                                        "example": [
                                            "49125_0355_00024",
                                            "49125_0355_00030",
                                        ],
                                    },
                                    "shape": {
                                        "type": "string",
                                        "description": LiteralStr(
                                            "Géométrie du bâtiment au format WKT ou HEX, en WGS84. La géométrie attendue est idéalement un polygone représentant le bâtiment, mais il est également possible de ne donner qu'un point.\n\nLa géométrie doit :\n"
                                            + get_shape_rules(max_move_meters=20)
                                        ),
                                        "example": "POLYGON((-0.2805 47.1880, -0.2803 47.1880, -0.2803 47.1878, -0.2805 47.1880))",
                                    },
                                    "is_valid": {
                                        "type": "boolean",
                                        "description": LiteralStr(
                                            """\
Permet à l'utilisateur de valider l'état actuel du bâtiment (`true`) ou de retirer cette validation s'il l'avait précédemment posée (`false`).

* Peut être envoyé seul ou en complément d'une modification (`status`, `addresses_cle_interop`, `shape`).
* Lorsqu'un bâtiment est modifié, la liste des utilisateurs l'ayant validé est réinitialisée."""
                                        ),
                                    },
                                },
                                "required": [],
                            },
                        }
                    },
                },
                "responses": {
                    "204": {
                        "description": "Pas de contenu attendu dans la réponse en cas de succès"
                    },
                    "400": {
                        "description": "Requête invalide ou modification refusée (voir les cas de refus dans la description)."
                    },
                    **EDITION_AUTH_RESPONSES,
                    "404": {
                        "description": "ID-RNB inconnu ou une clé d'interopérabilité n'a pas été trouvée auprès de la BAN"
                    },
                    "503": {
                        "description": "Service temporairement indisponible (l'API de la BAN répond en erreur)"
                    },
                },
            }
        }
    )
    def patch(self, request, rnb_id):
        serializer = BuildingUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        data = serializer.data
        user = request.user

        with transaction.atomic():
            contribution = Contribution(
                rnb_id=rnb_id,
                text=data.get("comment"),
                user=user,
            )
            contribution.save()

            event_origin = {
                "source": "contribution",
                "contribution_id": contribution.id,
            }

            # no lock needed here: deactivate/reactivate/update lock the row
            # and reload it themselves before checking its state (issue #955)
            building = get_object_or_404(Building, rnb_id=rnb_id)

            try:
                if data.get("is_active") == False:
                    # a building that is not a building has its RNB ID deactivated from the base
                    building.deactivate(user, event_origin)
                elif data.get("is_active") == True:
                    # a building is reactivated, after a deactivation that should not have
                    building.reactivate(user, event_origin)
                else:
                    status = data.get("status")
                    addresses_cle_interop = data.get("addresses_cle_interop")

                    # remove possible duplicates
                    if isinstance(addresses_cle_interop, list):
                        addresses_cle_interop = list(set(addresses_cle_interop))

                    shape = (
                        GEOSGeometry(data.get("shape")) if data.get("shape") else None
                    )
                    building.update(
                        user,
                        event_origin,
                        status,
                        addresses_cle_interop,
                        shape=shape,
                        validate=data.get("is_valid"),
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

        # a validation may unlock new trophies; they are awarded in the database but
        # not returned here. The user retrieves them via the user trophies endpoint.
        if data.get("is_valid"):
            Trophy.check_and_award_all(user)

        # request is successful, no content to send back
        return Response(status=http_status.HTTP_204_NO_CONTENT)
