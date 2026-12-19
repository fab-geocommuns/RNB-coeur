import inspect

from batid.services.bdg_status import BuildingStatus
from django.conf import settings
from django.urls import get_resolver, reverse
from rest_framework.schemas.generators import BaseSchemaGenerator, EndpointEnumerator
from rest_framework.views import APIView
from rest_framework.viewsets import ViewSetMixin

COMMON_RESPONSES = {
    "400": {"description": "Requête invalide (données mal formatées ou incomplètes)."},
    "429": {
        "description": "Le quota de requêtes a été atteint : 20 requêtes par seconde et par adresse IP. Les en-têtes `RateLimit-Limit` et `RateLimit-Policy` de la réponse indiquent le quota appliqué."
    },
}

TOKEN_REQUIRED_RESPONSE = {
    "description": "Token absent ou invalide. Le token doit être envoyé dans l'en-tête `Authorization: Token <votre token>`."
}

INVALID_TOKEN_RESPONSE = {
    "description": "Token invalide. Une lecture peut se faire sans token, mais un en-tête `Authorization: Token <…>` invalide est refusé."
}

# Response shared by the endpoints editing the RNB (rnb_doc adds their 401).
EDITION_AUTH_RESPONSES = {
    "403": {
        "description": "L'utilisateur n'a pas les droits d'édition du RNB, ou il a atteint son quota de contributions (500 par défaut, pas de quota dans le bac à sable)."
    },
}


def get_shape_rules(max_move_meters: int | None = None) -> str:
    """Markdown list of the rules a building geometry must follow to be accepted."""
    overlap_percent = round(settings.BUILDING_OVERLAP_THRESHOLD * 100)
    rules = [
        "être valide, en 2D (les géométries avec une coordonnée Z sont refusées) et en WGS84",
        f"pour un polygone ou un multipolygone, avoir une surface comprise entre {settings.MIN_BUILDING_AREA} m² et {settings.MAX_BUILDING_AREA} m²",
        f"ne pas recouvrir à plus de {overlap_percent} % un autre bâtiment actif au statut `constructed` ou `notUsable`, ni être recouverte par lui à plus de {overlap_percent} % (un point situé dans un tel bâtiment est refusé)",
    ]
    if max_move_meters is not None:
        rules.append(
            f"toucher la géométrie actuelle du bâtiment ou en être à moins de {max_move_meters} m"
        )
    return " ;\n".join(f"* {rule}" for rule in rules) + "."


# Public URL of the sandbox, listed as a second server in the schema.
SANDBOX_PUBLIC_URL = "https://sandbox.rnb-api.beta.gouv.fr"

# HTTP methods that only read data: they never require a token.
READ_ONLY_METHODS = ("get", "head", "options")

# Query parameters of the endpoints paginated with BuildingCursorPagination
PAGINATION_PARAMETERS = [
    {
        "name": "limit",
        "in": "query",
        "description": "Nombre maximum de bâtiments par page.",
        "required": False,
        "schema": {"type": "integer", "default": 20, "minimum": 1, "maximum": 100},
        "example": 50,
    },
    {
        "name": "cursor",
        "in": "query",
        "description": "Page de résultats à récupérer. Inutile de le construire : utilisez les URL des attributs `next` et `previous` de la réponse.",
        "required": False,
        "schema": {"type": "string"},
    },
]


def building_fields_schema(*fields: str) -> dict:
    """Object schema declaring only the given properties of the Building component."""
    return {
        "type": "object",
        "properties": {
            field: {"$ref": f"#/components/schemas/Building/properties/{field}"}
            for field in fields
        },
    }


def rnb_doc(path_desc, schemes=[], with_400=True):
    """
    Attach an OpenAPI description to an endpoint method.

    The common responses are added to each method, the 400 only if with_400 is True
    (set it to False on endpoints that never return one). Methods writing data
    require a token unless their description declares its own "security".
    """
    for method, desc in path_desc.items():
        method_responses = desc.get("responses", {})
        for code, response in COMMON_RESPONSES.items():
            if code == "400" and not with_400:
                continue
            if code not in method_responses:
                method_responses[code] = response

        if method.lower() not in READ_ONLY_METHODS and "security" not in desc:
            desc["security"] = [{"tokenAuth": []}]
            method_responses.setdefault("401", TOKEN_REQUIRED_RESPONSE)
        else:
            method_responses.setdefault("401", INVALID_TOKEN_RESPONSE)

        desc["responses"] = method_responses
        desc.setdefault("tags", [_get_tag(method, schemes)])

    def decorator(fn):
        fn._in_rnb_doc = True
        fn._path_desc = path_desc

        schemes.append("all")
        fn._schemes = schemes

        return fn

    return decorator


def _get_tag(method: str, schemes: list[str]) -> str:
    if "ogc" in schemes:
        return "OGC"
    return "Bâtiments" if method.lower() in READ_ONLY_METHODS else "Édition"


def build_schema_all_endpoints() -> dict:
    # goes through all methods and checks if they have add_to_doc attribute
    # if they do, it adds them to the schema

    schema = {
        # Specs of the 3.1.0 version of the OpenAPI: https://spec.openapis.org/oas/latest.html
        "openapi": "3.1.0",
        "info": {
            "title": "API du Référentiel National des Bâtiments",
            "version": "alpha",
        },
        "servers": _get_servers(),
        "paths": _get_paths("all"),
        "components": _get_components(),
    }

    return schema


def build_schema_ogc_endpoints(request=None) -> dict:

    # OGC standard seems to require that the server url is the path to the API root
    # and all paths are relative to that root
    # In order to do so, we have to make a bit of a hack here

    ogc_root = reverse("ogc_root")

    # For each path, we remove the ogc_root prefix
    paths = _get_paths("ogc")
    ogc_rooted_paths = {}
    for path, path_desc in paths.items():

        new_key = path.replace(ogc_root, "/")
        ogc_rooted_paths[new_key] = path_desc

    # We need to build the right server url. There are two cases:
    # - if we have a request, we use it to build the absolute uri
    # - if we don't have a request (e.g. in tests), we use the settings.URL
    if request is None:
        server_url = settings.URL.rstrip("/") + ogc_root  # type: ignore
    else:
        server_url = request.build_absolute_uri(ogc_root)

    schema = {
        # Specs of the 3.1.0 version of the OpenAPI: https://spec.openapis.org/oas/latest.html
        "openapi": "3.1.0",
        "info": {
            "title": "RNB OGC API",
            "version": "ogc",
            "description": "API Référentiel National des Bâtiments au standard OGC",
        },
        "servers": [
            {
                "url": server_url.rstrip(
                    "/"
                ),  # We HAVE TO provide a server url WITHOUT a trailing slash
            }
        ],
        "paths": ogc_rooted_paths,
        "components": _get_components(),
    }

    return schema


def _get_servers() -> list[dict]:
    servers = [
        {
            "url": settings.URL,
            "description": "API du Référentiel National des Bâtiments",
        }
    ]
    if settings.ENVIRONMENT != "sandbox":
        servers.append(
            {
                "url": SANDBOX_PUBLIC_URL,
                "description": "Bac à sable, pour tester l'API sans modifier le RNB. Les écritures y demandent une clé d'API du bac à sable, créée sur la page « Mes clés d'API » du site du RNB.",
            }
        )
    return servers


def get_status_html_list():
    all_stats = [(status["key"], status["label"]) for status in BuildingStatus.TYPES]
    html_list = "<ul>"
    for status in all_stats:
        html_list += f"<li><b>{status[0]}</b> : {status[1]}</li>"
    html_list += "</ul>"

    return html_list


def get_status_list():
    return [status["key"] for status in BuildingStatus.TYPES]


# Statuses served by the building lookup, as markdown:
# `constructed`, `notUsable` ou `demolished`
ALL_STATUS_MD = (
    ", ".join(f"`{s}`" for s in BuildingStatus.ALL_TYPES_KEYS[:-1])
    + f" ou `{BuildingStatus.ALL_TYPES_KEYS[-1]}`"
)


def _get_components() -> dict:
    return {
        "securitySchemes": {
            "tokenAuth": {
                "type": "apiKey",
                "in": "header",
                "name": "Authorization",
                "x-gitbook-prefix": "Token",
                "description": "Clé d'API créée dans « Mes clés d'API » sur le site du RNB, ou identifiant de session renvoyé par `/login/`, envoyé sous la forme `Token <votre clé>`. Il est nécessaire pour modifier le RNB.",
            }
        },
        "schemas": {
            "RNBID": {
                "type": "string",
                "description": "Identifiant unique du bâtiment dans le RNB",
                "example": "MFD5CFNA7GX5",
            },
            "BuildingIsActive": {
                "type": "boolean",
                "description": "Indique si l'identifiant RNB est actif (`true`) ou inactif (`false`). Un identifiant inactif désigne un objet ne correspondant pas à la définition d'un bâtiment, un bâtiment remplacé par une fusion ou une scission, ou un bâtiment dont la création a été annulée.",
                "example": True,
            },
            "BuildingStatus": {
                "type": "string",
                "description": "Statut du bâtiment",
                "enum": BuildingStatus.ALL_TYPES_KEYS,
                "example": BuildingStatus.DEFAULT_STATUS,
            },
            "BuildingPlots": {
                "type": ["array", "null"],
                "description": "Liste des parcelles cadastrales intersectant le bâtiment. Disponible si le paramètre <pre>withPlots=1</pre> est intégré à l'URL de requête. Vaut `null` si aucune parcelle n'intersecte le bâtiment. NB: il s'agit d'un croisement géométrique et non d'une donnée fiscale. Il arrive parfois qu'un bâtiment intersecte une mauvaise parcelle du fait d'un décalage géographique entre les bâtiments du cadastre et ceux du RNB. Nous fournissons avec chaque parcelle cadastrale le taux d'intersection du bâtiment avec celle-ci. Les parcelles intersectant largement un bâtiment sont plus susceptibles d'être réellement associées à ce bâtiment d'un point de vue fiscal.",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {
                            "type": "string",
                            "description": "Identifiant de la parcelle.",
                            "example": "01402000AB0051",
                        },
                        "bdg_cover_ratio": {
                            "type": "number",
                            "description": "Taux d'intersection du bâtiment par la parcelle. Ce taux est compris entre 0 et 1. Un taux de 1 signifie que la parcelle couvre entièrement le bâtiment.",
                            "example": 0.403,
                        },
                    },
                },
            },
            "BuildingPoint": {
                "type": "object",
                "description": "Coordonnées géographiques du bâtiment au format GeoJSON. Le système de référence géodésique est le WGS84.",
                "properties": {
                    "type": {"type": "string", "example": "Point"},
                    "coordinates": {
                        "type": "array",
                        "items": {"type": "number"},
                        "example": [-0.280536093341573, 47.18791226741607],
                    },
                },
            },
            "BuildingShape": {
                "type": "object",
                "description": "Géométrie représentative du bâtiment. Elle peut être un multipolygone, un polygone ou un point et correspond à notre meilleure connaissance de la réalité.",
                "properties": {
                    "type": {
                        "type": "string",
                        "enum": ["Point", "Polygon", "MultiPolygon"],
                        "example": "MultiPolygon",
                    },
                    "coordinates": {
                        "oneOf": [
                            {
                                "type": "array",
                                "description": "Coordonnées pour un Point",
                                "items": {"type": "number"},
                                "example": [
                                    -0.280536093341573,
                                    47.18791226741607,
                                ],
                            },
                            {
                                "type": "array",
                                "description": "Coordonnées pour un Polygon",
                                "items": {
                                    "type": "array",
                                    "items": {
                                        "type": "array",
                                        "items": {"type": "number"},
                                    },
                                },
                                "example": [
                                    [
                                        [-0.280580994183435, 47.18781451259896],
                                        [-0.280518618884989, 47.18802712764387],
                                        [-0.280312563687183, 47.18800773707939],
                                        [-0.280354544338391, 47.18778578845762],
                                        [-0.280580994183435, 47.18781451259896],
                                    ],
                                    [
                                        [-0.28053964857276, 47.187830101194784],
                                        [-0.280374443008843, 47.18780865208074],
                                        [-0.28033686595634, 47.18799443363734],
                                        [-0.280496410208815, 47.18800973584818],
                                        [-0.28053964857276, 47.187830101194784],
                                    ],
                                ],
                            },
                            {
                                "type": "array",
                                "description": "Coordonnées pour un MultiPolygon",
                                "items": {
                                    "type": "array",
                                    "items": {
                                        "type": "array",
                                        "items": {
                                            "type": "array",
                                            "items": {"type": "number"},
                                        },
                                    },
                                },
                                "example": [
                                    [
                                        [
                                            [-0.280580994183435, 47.18781451259896],
                                            [-0.280518618884989, 47.18802712764387],
                                            [-0.280312563687183, 47.18800773707939],
                                            [-0.280354544338391, 47.18778578845762],
                                            [-0.280580994183435, 47.18781451259896],
                                        ],
                                        [
                                            [-0.28053964857276, 47.187830101194784],
                                            [-0.280374443008843, 47.18780865208074],
                                            [-0.28033686595634, 47.18799443363734],
                                            [-0.280496410208815, 47.18800973584818],
                                            [-0.28053964857276, 47.187830101194784],
                                        ],
                                    ]
                                ],
                            },
                        ],
                        "example": [
                            [
                                [
                                    [-0.280580994183435, 47.18781451259896],
                                    [-0.280518618884989, 47.18802712764387],
                                    [-0.280312563687183, 47.18800773707939],
                                    [-0.280354544338391, 47.18778578845762],
                                    [-0.280580994183435, 47.18781451259896],
                                ],
                                [
                                    [-0.28053964857276, 47.187830101194784],
                                    [-0.280374443008843, 47.18780865208074],
                                    [-0.28033686595634, 47.18799443363734],
                                    [-0.280496410208815, 47.18800973584818],
                                    [-0.28053964857276, 47.187830101194784],
                                ],
                            ]
                        ],
                    },
                },
            },
            "ExtId": {
                "type": "object",
                "properties": {
                    "id": {
                        "type": "string",
                        "description": "Identifiant de ce bâtiment au sein de la BD Topo ou de la BDNB",
                        "example": "bdnb-bc-3B85-TYM9-FDSX",
                    },
                    "source": {
                        "type": "string",
                        "description": "Base de donnée contenant de l'identifiant",
                        "example": "bdnb",
                    },
                    "source_version": {
                        "type": ["string", "null"],
                        "description": "Version de la base de donnée contenant l'identifiant",
                        "example": "2023_01",
                    },
                    "created_at": {
                        "type": "string",
                        "description": "Date de création du lien entre l'identifiant RNB et l'identifiant externe",
                        "example": "2023-12-07T13:20:58.310444+00:00",
                    },
                },
            },
            "PublicUser": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer", "example": 1},
                    "username": {"type": "string", "example": "n.martin"},
                    "organization_name": {
                        "type": ["string", "null"],
                        "description": "Nom de l'organisation à laquelle appartient l'utilisateur. Cette information est gérée et vérifiée par l'équipe du RNB. Vaut `null` si l'utilisateur n'est rattaché à aucune organisation.",
                        "example": "Mairie de Dreux",
                    },
                    "organization_short_name": {
                        "type": ["string", "null"],
                        "description": "Nom court de l'organisation de l'utilisateur. Vaut `null` si l'utilisateur n'est rattaché à aucune organisation ou si l'organisation n'a pas de nom court.",
                        "example": "Dreux",
                    },
                },
            },
            "BuildingAddress": {
                "type": "object",
                "properties": {
                    "id": {
                        "type": "string",
                        "description": "Identifiant de l'adresse au sein de la Base Adresse Nationale (BAN)",
                        "example": "02191_0020_00003",
                    },
                    "ban_id": {
                        "type": ["string", "null"],
                        "format": "uuid",
                        "description": "Identifiant UUID de l'adresse au sein de la Base Adresse Nationale (BAN)",
                        "example": "a2ef3456-7890-1234-abcd-ef1234567890",
                    },
                    "source": {
                        "type": "string",
                        "description": "Source du lien bâtiment ↔ adresse",
                        "example": "bdnb",
                    },
                    "street_number": {
                        "type": ["string", "null"],
                        "description": "Numéro de la voie",
                        "example": "3",
                    },
                    "street_rep": {
                        "type": ["string", "null"],
                        "description": "Indice de répétition du numéro de la voie",
                        "example": "bis",
                    },
                    "street": {
                        "type": ["string", "null"],
                        "description": "Nom de la voie",
                        "example": "rue de l'église",
                    },
                    "city_name": {
                        "type": ["string", "null"],
                        "description": "Nom de la commune",
                        "example": "Chivy-lès-Étouvelles",
                    },
                    "city_zipcode": {
                        "type": ["string", "null"],
                        "description": "Code postal de la commune",
                        "example": "02000",
                    },
                    "city_insee_code": {
                        "type": ["string", "null"],
                        "description": "Code INSEE de la commune",
                        "example": "02191",
                    },
                },
            },
            "BuildingWPlots": {
                "type": "object",
                "properties": {"plots": {"$ref": "#/components/schemas/BuildingPlots"}},
            },
            "Building": {
                "type": "object",
                "properties": {
                    "rnb_id": {"$ref": "#/components/schemas/RNBID"},
                    "status": {"$ref": "#/components/schemas/BuildingStatus"},
                    "point": {"$ref": "#/components/schemas/BuildingPoint"},
                    "shape": {
                        "oneOf": [
                            {"$ref": "#/components/schemas/BuildingShape"},
                            {"type": "null"},
                        ]
                    },
                    "addresses": {
                        "type": "array",
                        "description": "Liste des adresses du bâtiment",
                        "items": {"$ref": "#/components/schemas/BuildingAddress"},
                    },
                    "validated_by": {
                        "type": "array",
                        "description": "Liste des utilisateurs ayant validé ce bâtiment. Un bâtiment validé par un utilisateur est un bâtiment que cet utilisateur considère comme correspondant à la définition d'un bâtiment et dont il pense que les attributs statut, géométrie et adresses sont corrects.",
                        "items": {"$ref": "#/components/schemas/PublicUser"},
                    },
                    "ext_ids": {
                        "type": ["array", "null"],
                        "description": "Le ou les identifiants de ce bâtiment au sein de la BD Topo et de la BDNB",
                        "items": {"$ref": "#/components/schemas/ExtId"},
                    },
                    "is_active": {"$ref": "#/components/schemas/BuildingIsActive"},
                },
            },
            "BuildingGeoJSON": {
                "type": "object",
                "description": "Représentation GeoJSON du bâtiment",
                "properties": {
                    "type": {"type": "string", "example": "Feature"},
                    "geometry": {"$ref": "#/components/schemas/BuildingShape"},
                    "id": {"$ref": "#/components/schemas/RNBID"},
                    "properties": {
                        "type": "object",
                        "properties": {
                            "status": {"$ref": "#/components/schemas/BuildingStatus"},
                            "addresses": {
                                "type": "array",
                                "items": {
                                    "$ref": "#/components/schemas/BuildingAddress"
                                },
                            },
                            "ext_ids": {
                                "type": ["array", "null"],
                                "items": {"$ref": "#/components/schemas/ExtId"},
                            },
                            "is_active": {
                                "$ref": "#/components/schemas/BuildingIsActive"
                            },
                            "plots": {"$ref": "#/components/schemas/BuildingPlots"},
                            "validated_by": {
                                "type": "array",
                                "description": "Liste des utilisateurs ayant validé ce bâtiment.",
                                "items": {"$ref": "#/components/schemas/PublicUser"},
                            },
                        },
                    },
                },
            },
        },
    }


def _get_endpoints() -> list:

    url_resolver = get_resolver()
    all_patterns = url_resolver.url_patterns

    inspector = EndpointEnumerator()
    return inspector.get_api_endpoints(all_patterns)


def _add_fn_doc(schema_to_build, path, fn, schema_paths) -> dict:

    if hasattr(fn, "_in_rnb_doc"):

        if schema_to_build in fn._schemes:

            if path not in schema_paths:
                schema_paths[path] = {}

            schema_paths[path].update(fn._path_desc)

    return schema_paths


def _get_paths(schema_to_build: str) -> dict:

    schema_paths = {}  # type: ignore[var-annotated]

    generator = BaseSchemaGenerator()

    for path, method, callback in _get_endpoints():

        # We have to instantiate the view to get the action and its associated method
        view = generator.create_view(callback, method)

        if isinstance(view, ViewSetMixin):
            action = getattr(view, view.action)
        elif isinstance(view, APIView):
            action = getattr(view, method.lower())
        else:
            raise Exception("Unknown view type when generating schema")

        # We attach the function/method rnb_doc if it has any
        if inspect.ismethod(action):
            fn = action.__func__
            schema_paths = _add_fn_doc(schema_to_build, path, fn, schema_paths)

        if inspect.isfunction(action):
            schema_paths = _add_fn_doc(schema_to_build, path, action, schema_paths)

    return schema_paths
