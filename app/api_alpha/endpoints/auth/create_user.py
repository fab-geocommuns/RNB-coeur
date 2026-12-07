import re

import requests
from api_alpha.exceptions import BadRequest
from api_alpha.serializers.serializers import UserSerializer
from api_alpha.utils.sandbox_client import has_sandbox_secret
from batid.services.sandbox import mirror_user_to_sandbox
from django.conf import settings
from django.db import transaction
from django.http import QueryDict
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

GEOCAPTCHA_VALIDATION_URL = (
    "https://geocaptcha.ign.fr/api/v1/challenge/{token}/validation"
)
# A compact JWE token; the first character excludes the "." and ".." path segments.
GEOCAPTCHA_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,4095}")


class GeoCaptchaUnavailable(Exception):
    """Géocaptcha answered with a status that means a configuration or service failure."""


def is_captcha_valid(captcha_solution: object) -> bool:
    if not settings.GEOCAPTCHA_APP_ID or not settings.GEOCAPTCHA_API_KEY:
        raise AssertionError(
            "GEOCAPTCHA_APP_ID or GEOCAPTCHA_API_KEY is not set but ENABLE_CAPTCHA is True. Please check your settings."
        )
    if not isinstance(captcha_solution, str) or not GEOCAPTCHA_TOKEN_PATTERN.fullmatch(
        captcha_solution
    ):
        return False

    response = requests.get(
        GEOCAPTCHA_VALIDATION_URL.format(token=captcha_solution),
        headers={
            "x-app-id": settings.GEOCAPTCHA_APP_ID,
            "x-api-key": settings.GEOCAPTCHA_API_KEY,
        },
        timeout=10,
        # requests forwards custom headers on redirects: the API key would leak.
        allow_redirects=False,
    )
    # 400: unreadable, unknown or expired token, or a session started on an unregistered site.
    if response.status_code == 400:
        return False
    if response.status_code != 200:
        raise GeoCaptchaUnavailable(
            f"Géocaptcha validation returned HTTP {response.status_code}"
        )
    try:
        body = response.json()
    except requests.JSONDecodeError as error:
        raise GeoCaptchaUnavailable(
            "Géocaptcha validation returned a body that is not JSON"
        ) from error
    result = body.get("result") if isinstance(body, dict) else None
    if not isinstance(result, bool):
        raise GeoCaptchaUnavailable("Géocaptcha validation returned an unexpected body")
    return result


def validate_captcha(captcha_solution: object) -> None:
    if not settings.ENABLE_CAPTCHA:
        return

    if not is_captcha_valid(captcha_solution):
        raise BadRequest(detail="Captcha verification failed")


class CreateUserView(APIView):
    throttle_scope = "create_user"

    def get_throttles(self):
        # The production instance mirrors every new account here. That is trusted
        # server-to-server traffic, not the public signups the throttle protects
        # against, and it shares a single IP: leaving it throttled silently drops
        # accounts as soon as signups outpace the limit.
        if settings.ENVIRONMENT == "sandbox" and has_sandbox_secret(self.request):
            return []
        return super().get_throttles()

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        request_data = request.data
        if isinstance(request_data, QueryDict):
            request_data = request_data.dict()
        validate_captcha(request_data.get("captcha_solution"))
        user_serializer = UserSerializer(data=request_data)
        user_serializer.is_valid(raise_exception=True)
        user = user_serializer.save()

        # on_commit: the worker must never see the task before the user is committed.
        transaction.on_commit(lambda: mirror_user_to_sandbox(user))

        return Response(
            {"user": user_serializer.data},
            status=status.HTTP_201_CREATED,
        )
