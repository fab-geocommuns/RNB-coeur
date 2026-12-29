from base64 import b32encode
from io import BytesIO

from api_alpha.endpoints.auth.pro_connect import issue_login_code
from api_alpha.utils.login_throttle import LoginRateThrottle
from api_alpha.utils.rnb_doc import TOKEN_REQUIRED_RESPONSE, rnb_doc
from batid.services.mfa import (
    MFAError,
    confirm_enrollment,
    confirm_replacement,
    has_confirmed_app,
    regenerate_backup_codes,
    start_enrollment,
    start_replacement,
)
from django.contrib.auth.models import User
from django_otp.plugins.otp_totp.models import TOTPDevice
from django_otp.qr import write_qrcode_image
from rest_framework import status
from rest_framework.authtoken.views import ObtainAuthToken
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

MFA_ERRORS = {
    MFAError.REQUIRED: (
        status.HTTP_401_UNAUTHORIZED,
        "Code d'authentification requis.",
    ),
    MFAError.INVALID: (
        status.HTTP_401_UNAUTHORIZED,
        "Code d'authentification invalide ou expiré. Patientez quelques secondes avant de réessayer.",
    ),
    MFAError.SETUP_REQUIRED: (
        status.HTTP_401_UNAUTHORIZED,
        "Configurez une application d'authentification pour vous connecter.",
    ),
    MFAError.ALREADY_CONFIGURED: (
        status.HTTP_409_CONFLICT,
        "Une application d'authentification est déjà configurée. Contactez le support pour la réinitialiser.",
    ),
    MFAError.SETUP_NOT_STARTED: (
        status.HTTP_400_BAD_REQUEST,
        "Commencez par configurer l'application d'authentification.",
    ),
}


# The login code waits in the page while the user saves the backup codes, and
# opens the session on "Continuer": the 60 s of Pro Connect's redirect are too short.
ENROLLMENT_LOGIN_CODE_TTL_SECONDS = 600


def mfa_error_response(error: MFAError) -> Response:
    status_code, detail = MFA_ERRORS[error]
    return Response({"error": error.value, "detail": detail}, status=status_code)


def mfa_error_doc(*errors: MFAError) -> dict:
    """OpenAPI response listing the given MFA error codes."""
    return {
        "description": " ".join(
            f"`{error}` : {MFA_ERRORS[error][1]}" for error in errors
        ),
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "properties": {
                        "error": {
                            "type": "string",
                            "enum": [error.value for error in errors],
                        },
                        "detail": {"type": "string"},
                    },
                }
            }
        },
    }


CREDENTIALS_PROPERTIES = {
    "username": {
        "type": "string",
        "description": "Identifiant ou adresse e-mail du compte.",
        "example": "jdupont@exemple.fr",
    },
    "password": {"type": "string", "description": "Mot de passe du compte."},
}

LOGIN_BODY_PROPERTIES = {
    "id": {"type": "integer", "example": 12},
    "token": {
        "type": "string",
        "description": "Identifiant d'une nouvelle session, à envoyer dans l'en-tête `Authorization: Token <identifiant>`. La session est fermée après 30 jours sans utilisation. Pour un script, préférez une clé d'API créée dans « Mes clés d'API ».",
        "example": "session_4f1c2a9e0b7d3c58a6e2f19d0c4b7a83e5d2f6a1b9c0e7d4f3a2b1c0d9e8f7a6",
    },
    "username": {"type": "string", "example": "jdupont"},
    "groups": {
        "type": "array",
        "items": {"type": "string"},
        "example": ["Contributors"],
    },
}

BAD_CREDENTIALS_DOC = {"description": "Identifiant ou mot de passe incorrect."}

AUTH_TAGS = ["Authentification"]

# Endpoints authenticated by password: no token required.
PASSWORD_AUTH_DOC = {"tags": AUTH_TAGS, "security": []}

LOGIN_THROTTLE_DOC = {
    "description": "Plus de 20 tentatives sur le même compte dans la même minute d'horloge (sur la même adresse IP si aucun identifiant valide n'est envoyé). L'en-tête `Retry-After` indique le délai à attendre, en secondes. Le quota général de 20 requêtes par seconde et par adresse IP s'applique aussi."
}

INVALID_AUTH_HEADER_DETAIL = "Un en-tête `Authorization: Token <…>` invalide est refusé, bien que cet endpoint n'ait pas besoin de token."


def password_auth_401_doc(*errors: MFAError) -> dict:
    """401 of an endpoint authenticated by password: the given MFA errors, and an
    invalid token header, which DRF rejects before the view runs."""
    if not errors:
        return {"description": INVALID_AUTH_HEADER_DETAIL}
    doc = mfa_error_doc(*errors)
    return {**doc, "description": f"{doc['description']} {INVALID_AUTH_HEADER_DETAIL}"}


def credentials_body_doc(
    *, properties: dict, required: tuple[str, ...] = ("username", "password")
) -> dict:
    return {
        "required": True,
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "properties": properties,
                    "required": list(required),
                }
            }
        },
    }


SETUP_200_DOC = {
    "description": "Données à saisir dans l'application d'authentification.",
    "content": {
        "application/json": {
            "schema": {
                "type": "object",
                "properties": {
                    "otpauth_uri": {
                        "type": "string",
                        "example": "otpauth://totp/RNB%3Ajdupont?secret=JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP&algorithm=SHA1&digits=6&period=30&issuer=RNB",
                    },
                    "secret": {
                        "type": "string",
                        "description": "Clé en base32, pour une saisie manuelle.",
                        "example": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
                    },
                    "qr_code_svg": {
                        "type": "string",
                        "description": "QR code de `otpauth_uri`, au format SVG.",
                    },
                },
            }
        }
    },
}

NEW_APP_OTP_PROPERTY = {
    "type": "string",
    "description": "Code à 6 chiffres affiché par l'application.",
    "example": "123456",
}

CURRENT_OTP_PROPERTY = {
    "type": "string",
    "description": "Code affiché par l'application d'authentification actuelle, ou l'un des codes de secours, qui est alors consommé.",
    "example": "123456",
}

BACKUP_CODES_PROPERTY = {
    "type": "array",
    "items": {"type": "string"},
    "description": "Codes de secours à usage unique.",
    "example": ["k3m7qz2a"],
}

SETUP_NOT_STARTED_400_DOC = {
    "description": f"Identifiant ou mot de passe incorrect, ou `{MFAError.SETUP_NOT_STARTED}` : {MFA_ERRORS[MFAError.SETUP_NOT_STARTED][1]}"
}

NEW_APP_OTP_BODY_DOC = credentials_body_doc(
    properties={**CREDENTIALS_PROPERTIES, "otp": NEW_APP_OTP_PROPERTY},
    required=("username", "password", "otp"),
)

CURRENT_FACTOR_BODY_DOC = credentials_body_doc(
    properties={**CREDENTIALS_PROPERTIES, "otp": CURRENT_OTP_PROPERTY},
    required=("username", "password", "otp"),
)


def setup_response(device: TOTPDevice) -> Response:
    qr_code = BytesIO()
    write_qrcode_image(device.config_url, qr_code)
    return Response(
        {
            "otpauth_uri": device.config_url,
            "secret": b32encode(device.bin_key).decode(),
            "qr_code_svg": qr_code.getvalue().decode(),
        }
    )


class MFAView(ObtainAuthToken):
    """Endpoint authenticated by the username and password of the body, counted
    with /login/ in the per-account limit."""

    throttle_classes = [LoginRateThrottle]
    throttle_scope = "login"

    def authenticated_user(self, request) -> User:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data["user"]


class MFASetupView(MFAView):
    @rnb_doc(
        {
            "post": {
                "summary": "Configuration de la double authentification",
                "description": "Génère une nouvelle application d'authentification (TOTP) non confirmée pour le compte, à confirmer avec `/auth/mfa/confirm/`. Refusé si une application est déjà confirmée.",
                "operationId": "setupMFA",
                **PASSWORD_AUTH_DOC,
                "requestBody": credentials_body_doc(properties=CREDENTIALS_PROPERTIES),
                "responses": {
                    "200": SETUP_200_DOC,
                    "400": BAD_CREDENTIALS_DOC,
                    "401": password_auth_401_doc(),
                    "409": mfa_error_doc(MFAError.ALREADY_CONFIGURED),
                    "429": LOGIN_THROTTLE_DOC,
                },
            }
        }
    )
    def post(self, request, *args, **kwargs):
        device = start_enrollment(self.authenticated_user(request))
        if isinstance(device, MFAError):
            return mfa_error_response(device)
        return setup_response(device)


class MFAConfirmView(MFAView):
    @rnb_doc(
        {
            "post": {
                "summary": "Confirmation de la double authentification",
                "description": "Confirme l'application d'authentification avec son premier code et renvoie 10 codes de secours, affichés une seule fois. Les sessions ouvertes du compte sont fermées ; ses clés d'API restent valables.",
                "operationId": "confirmMFA",
                **PASSWORD_AUTH_DOC,
                "requestBody": NEW_APP_OTP_BODY_DOC,
                "responses": {
                    "200": {
                        "description": "Application confirmée.",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "login_code": {
                                            "type": "string",
                                            "description": f"Code à usage unique, valable {ENROLLMENT_LOGIN_CODE_TTL_SECONDS // 60} minutes, à échanger contre un identifiant de session avec `/auth/pro_connect/exchange/`.",
                                        },
                                        "backup_codes": BACKUP_CODES_PROPERTY,
                                    },
                                }
                            }
                        },
                    },
                    "400": SETUP_NOT_STARTED_400_DOC,
                    "401": password_auth_401_doc(MFAError.INVALID),
                    "409": mfa_error_doc(MFAError.ALREADY_CONFIGURED),
                    "429": LOGIN_THROTTLE_DOC,
                },
            }
        }
    )
    def post(self, request, *args, **kwargs):
        user = self.authenticated_user(request)
        codes = confirm_enrollment(user=user, otp=request.data.get("otp"))
        if isinstance(codes, MFAError):
            return mfa_error_response(codes)

        return Response(
            {
                "login_code": issue_login_code(
                    user, ttl_seconds=ENROLLMENT_LOGIN_CODE_TTL_SECONDS
                ),
                "backup_codes": codes,
            }
        )


def backup_codes_200_doc(description: str) -> dict:
    return {
        "description": description,
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "properties": {"backup_codes": BACKUP_CODES_PROPERTY},
                }
            }
        },
    }


class MFAReplaceSetupView(MFAView):
    @rnb_doc(
        {
            "post": {
                "summary": "Changement d'application d'authentification",
                "description": "Génère une nouvelle application d'authentification (TOTP) non confirmée, à confirmer avec `/auth/mfa/replace/confirm/`. L'application actuelle reste valable jusqu'à cette confirmation. Refusé si aucune application n'est confirmée.",
                "operationId": "replaceMFASetup",
                **PASSWORD_AUTH_DOC,
                "requestBody": CURRENT_FACTOR_BODY_DOC,
                "responses": {
                    "200": SETUP_200_DOC,
                    "400": SETUP_NOT_STARTED_400_DOC,
                    "401": password_auth_401_doc(MFAError.INVALID),
                    "429": LOGIN_THROTTLE_DOC,
                },
            }
        }
    )
    def post(self, request, *args, **kwargs):
        user = self.authenticated_user(request)
        device = start_replacement(user=user, otp=request.data.get("otp"))
        if isinstance(device, MFAError):
            return mfa_error_response(device)
        return setup_response(device)


class MFAReplaceConfirmView(MFAView):
    @rnb_doc(
        {
            "post": {
                "summary": "Confirmation du changement d'application d'authentification",
                "description": "Confirme la nouvelle application d'authentification avec son premier code, supprime l'ancienne et renvoie 10 nouveaux codes de secours, affichés une seule fois : les anciens sont refusés. Les sessions et les clés d'API du compte restent valables.",
                "operationId": "replaceMFAConfirm",
                **PASSWORD_AUTH_DOC,
                "requestBody": NEW_APP_OTP_BODY_DOC,
                "responses": {
                    "200": backup_codes_200_doc("Nouvelle application confirmée."),
                    "400": SETUP_NOT_STARTED_400_DOC,
                    "401": password_auth_401_doc(MFAError.INVALID),
                    "429": LOGIN_THROTTLE_DOC,
                },
            }
        }
    )
    def post(self, request, *args, **kwargs):
        user = self.authenticated_user(request)
        codes = confirm_replacement(user=user, otp=request.data.get("otp"))
        if isinstance(codes, MFAError):
            return mfa_error_response(codes)
        return Response({"backup_codes": codes})


class MFABackupCodesView(MFAView):
    @rnb_doc(
        {
            "post": {
                "summary": "Régénération des codes de secours",
                "description": "Remplace les codes de secours par 10 nouveaux, affichés une seule fois : les anciens sont refusés. Refusé si aucune application d'authentification n'est confirmée.",
                "operationId": "regenerateMFABackupCodes",
                **PASSWORD_AUTH_DOC,
                "requestBody": CURRENT_FACTOR_BODY_DOC,
                "responses": {
                    "200": backup_codes_200_doc("Nouveaux codes de secours."),
                    "400": SETUP_NOT_STARTED_400_DOC,
                    "401": password_auth_401_doc(MFAError.INVALID),
                    "429": LOGIN_THROTTLE_DOC,
                },
            }
        }
    )
    def post(self, request, *args, **kwargs):
        user = self.authenticated_user(request)
        codes = regenerate_backup_codes(user=user, otp=request.data.get("otp"))
        if isinstance(codes, MFAError):
            return mfa_error_response(codes)
        return Response({"backup_codes": codes})


class MFAStatusView(APIView):
    permission_classes = [IsAuthenticated]

    @rnb_doc(
        {
            "get": {
                "summary": "État de la double authentification",
                "description": "Indique si une application d'authentification est confirmée pour le compte du jeton, et si ce compte a un mot de passe.",
                "operationId": "getMFAStatus",
                "tags": AUTH_TAGS,
                "security": [{"tokenAuth": []}],
                "responses": {
                    "200": {
                        "description": "État de la double authentification du compte.",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "configured": {
                                            "type": "boolean",
                                            "description": "`true` si une application d'authentification est confirmée. Une application en attente de confirmation ou des codes de secours seuls ne comptent pas.",
                                        },
                                        "has_password": {
                                            "type": "boolean",
                                            "description": "`true` si le compte a un mot de passe. Un compte créé avec ProConnect n'en a pas, jusqu'à ce que son utilisateur en choisisse un avec « Mot de passe oublié ».",
                                        },
                                    },
                                }
                            }
                        },
                    },
                    "401": TOKEN_REQUIRED_RESPONSE,
                },
            }
        },
        with_400=False,
    )
    def get(self, request):
        return Response(
            {
                "configured": has_confirmed_app(request.user),
                "has_password": request.user.has_usable_password(),
            }
        )
