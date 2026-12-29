import logging

import requests
import sentry_sdk
from api_alpha.utils.authentication import IsSiteSession
from api_alpha.utils.sandbox_client import (
    SandboxClient,
    SandboxClientError,
    sandbox_only,
)
from batid.models import ApiKey
from batid.services.api_keys import (
    ApiKeyEnvironment,
    ApiKeyOrigin,
    create_api_key,
    delete_api_key,
    list_api_keys,
    notify_owner_after_commit,
)
from django.conf import settings
from django.contrib.auth.models import User
from django.utils.http import urlsafe_base64_decode
from rest_framework import serializers, status
from rest_framework.exceptions import NotFound
from rest_framework.response import Response
from rest_framework.views import APIView

logger = logging.getLogger(__name__)

NO_SANDBOX_ACCOUNT = "no_sandbox_account"


class ApiKeySerializer(serializers.ModelSerializer):
    class Meta:
        model = ApiKey
        fields = ["id", "name", "created_at", "last_used_at"]


class ApiKeyNameSerializer(serializers.Serializer):
    # Trimmed, then 1 to 100 characters
    name = serializers.CharField(max_length=100)


def _validated_name(request) -> str:
    serializer = ApiKeyNameSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data["name"]


def _created_response(*, api_key: ApiKey, key: str) -> Response:
    """The only answer carrying the clear key."""
    return Response(
        {**ApiKeySerializer(api_key).data, "key": key},
        status=status.HTTP_201_CREATED,
    )


def _delete_response(*, user: User, key_id: int) -> Response:
    if not delete_api_key(user=user, key_id=key_id):
        raise NotFound()
    return Response(status=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Production: keys of the signed-in user
# ---------------------------------------------------------------------------


class MyApiKeysView(APIView):
    permission_classes = [IsSiteSession]

    def get(self, request):
        return Response(ApiKeySerializer(list_api_keys(request.user), many=True).data)

    def post(self, request):
        api_key, key = create_api_key(
            user=request.user,
            name=_validated_name(request),
            origin=ApiKeyOrigin.SITE,
        )
        return _created_response(api_key=api_key, key=key)


class MyApiKeyView(APIView):
    permission_classes = [IsSiteSession]

    def delete(self, request, key_id):
        return _delete_response(user=request.user, key_id=key_id)


class MySandboxApiKeysView(APIView):
    """Keys of the user's sandbox account, relayed with the server-to-server secret."""

    permission_classes = [IsSiteSession]

    def get(self, request):
        return _relay_to_sandbox(
            lambda client: Response(client.list_api_keys(request.user.email)),
            user=request.user,
        )

    def post(self, request):
        name = _validated_name(request)

        def create(client: SandboxClient) -> Response:
            created = client.create_api_key(request.user.email, name)
            # Sent by production: the sandbox does not email its users
            notify_owner_after_commit(
                user=request.user,
                key_name=name,
                environment=ApiKeyEnvironment.SANDBOX,
                origin=ApiKeyOrigin.SITE,
            )
            return Response(created, status=status.HTTP_201_CREATED)

        return _relay_to_sandbox(create, user=request.user)


class MySandboxApiKeyView(APIView):
    permission_classes = [IsSiteSession]

    def delete(self, request, key_id):
        return _relay_to_sandbox(
            lambda client: _deleted(client, email=request.user.email, key_id=key_id),
            user=request.user,
        )


def _deleted(client: SandboxClient, *, email: str, key_id: int) -> Response:
    client.delete_api_key(email, key_id)
    return Response(status=status.HTTP_204_NO_CONTENT)


def _relay_to_sandbox(call, *, user: User) -> Response:
    """Run a sandbox call. A missing sandbox account answers 404 with
    `no_sandbox_account`, an unknown key 404, any other failure 502 (sandbox
    down or frozen included): each is reported, as none of them should happen."""
    if not settings.HAS_SANDBOX:
        raise NotFound()
    try:
        return call(SandboxClient())
    except requests.RequestException as error:
        logger.exception("Sandbox unreachable for user %s", user.pk)
        sentry_sdk.capture_exception(error)
        return Response(status=status.HTTP_502_BAD_GATEWAY)
    except SandboxClientError as error:
        if error.status_code != status.HTTP_404_NOT_FOUND:
            logger.exception("Sandbox API key call failed for user %s", user.pk)
            sentry_sdk.capture_exception(error)
            return Response(status=status.HTTP_502_BAD_GATEWAY)
        if NO_SANDBOX_ACCOUNT not in error.body:
            raise NotFound()
        logger.warning(
            "User %s has no sandbox account: they were never mirrored", user.pk
        )
        sentry_sdk.capture_message(
            "A production user has no sandbox account", level="warning"
        )
        return _no_sandbox_account()


# ---------------------------------------------------------------------------
# Sandbox: called by production with the server-to-server secret
# ---------------------------------------------------------------------------


def _sandbox_user(user_email_b64: str) -> User | None:
    user_email = urlsafe_base64_decode(user_email_b64).decode()
    return User.objects.filter(email__iexact=user_email).first()


def _no_sandbox_account() -> Response:
    # Told apart from an unknown key: production reports it as a mirroring gap
    return Response({"error": NO_SANDBOX_ACCOUNT}, status=status.HTTP_404_NOT_FOUND)


class SandboxUserApiKeysView(APIView):
    @sandbox_only
    def get(self, request, user_email_b64):
        user = _sandbox_user(user_email_b64)
        if user is None:
            return _no_sandbox_account()
        return Response(ApiKeySerializer(list_api_keys(user), many=True).data)

    @sandbox_only
    def post(self, request, user_email_b64):
        user = _sandbox_user(user_email_b64)
        if user is None:
            return _no_sandbox_account()
        api_key, key = create_api_key(
            user=user,
            name=_validated_name(request),
            origin=ApiKeyOrigin.SITE,
            notify_owner=False,
        )
        return _created_response(api_key=api_key, key=key)


class SandboxUserApiKeyView(APIView):
    @sandbox_only
    def delete(self, request, user_email_b64, key_id):
        user = _sandbox_user(user_email_b64)
        if user is None:
            return _no_sandbox_account()
        return _delete_response(user=user, key_id=key_id)
