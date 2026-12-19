from datetime import timedelta

from batid.models import ApiKey
from batid.services.api_keys import hash_key
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from knox.auth import TokenAuthentication as KnoxTokenAuthentication
from knox.models import AuthToken
from knox.settings import knox_settings
from rest_framework.authentication import TokenAuthentication
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import BasePermission

# "Dernière utilisation" of a key is written at most once per interval
LAST_USED_REFRESH_INTERVAL = timedelta(hours=1)


class RNBTokenAuthentication(TokenAuthentication):
    """`Authorization: Token <x>` carries either a site session or an API key.

    A session starts with the knox prefix. Refusals keep DRF's messages ("Token
    non valide."), which knox shares.
    """

    def authenticate_credentials(self, key):
        if key.startswith(knox_settings.TOKEN_PREFIX):
            return self._session_credentials(key)
        return self._api_key_credentials(key)

    def _session_credentials(self, key):
        try:
            return KnoxTokenAuthentication().authenticate_credentials(key.encode())
        except AuthToken.NotUpdated:
            # A logout deleted the session between its lookup and its expiry push
            raise AuthenticationFailed(_("Invalid token."))

    def _api_key_credentials(self, key):
        api_key = (
            ApiKey.objects.select_related("user").filter(digest=hash_key(key)).first()
        )
        if api_key is None:
            raise AuthenticationFailed(_("Invalid token."))
        if not api_key.user.is_active:
            raise AuthenticationFailed(_("User inactive or deleted."))
        _record_use(api_key)
        return (api_key.user, api_key)


def _record_use(api_key: ApiKey) -> None:
    now = timezone.now()
    stale_before = now - LAST_USED_REFRESH_INTERVAL
    if api_key.last_used_at is not None and api_key.last_used_at >= stale_before:
        return
    # Conditional: concurrent calls write once in the interval.
    ApiKey.objects.filter(
        Q(last_used_at__isnull=True) | Q(last_used_at__lt=stale_before),
        pk=api_key.pk,
    ).update(last_used_at=now)


class IsSiteSession(BasePermission):
    """Only a site session, never an API key: a leaked key cannot manage the
    account's keys nor close its sessions."""

    message = "Cette action demande une session du site : une clé d'API est refusée."

    def has_permission(self, request, view):
        return isinstance(request.auth, AuthToken)
