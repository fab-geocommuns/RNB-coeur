import hashlib
import secrets
from datetime import datetime
from enum import StrEnum

from batid.models import ApiKey
from batid.services.brevo import BrevoTemplate, send_transactional_email
from batid.services.mfa import paris_time
from django.conf import settings
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone
from rest_framework.authtoken.models import Token

LEGACY_KEY_NAME = "Clé historique"


class ApiKeyOrigin(StrEnum):
    """Who created a key, named in the email sent to its owner."""

    SITE = "site"
    RNB_TEAM = "rnb_team"


class ApiKeyEnvironment(StrEnum):
    PRODUCTION = "production"
    SANDBOX = "sandbox"


_ORIGIN_TEXTS = {
    ApiKeyOrigin.SITE: "depuis le site du RNB",
    ApiKeyOrigin.RNB_TEAM: "par l'équipe RNB",
}

_ENVIRONMENT_TEXTS = {
    ApiKeyEnvironment.PRODUCTION: "en production",
    ApiKeyEnvironment.SANDBOX: "dans le bac à sable",
}


def hash_key(key: str) -> str:
    """Unsalted SHA-256: a key carries 160 random bits, so no salt is needed, and
    the authentication looks a key up by its digest, which must be deterministic."""
    return hashlib.sha256(key.encode()).hexdigest()


def create_api_key(
    *, user: User, name: str, origin: ApiKeyOrigin, notify_owner: bool = True
) -> tuple[ApiKey, str]:
    """Create a key and return it with its clear value, readable only now.

    The owner is emailed once the creation is saved. Only the sandbox endpoint
    skips it: production sends that email after the sandbox confirms.
    """
    # Same 40 hex characters as the legacy DRF tokens: integrations checking the
    # format keep working.
    key = secrets.token_hex(20)
    api_key = ApiKey.objects.create(user=user, name=name, digest=hash_key(key))
    if notify_owner:
        notify_owner_after_commit(
            user=user,
            key_name=name,
            environment=ApiKeyEnvironment.PRODUCTION,
            origin=origin,
        )
    return api_key, key


def list_api_keys(user: User) -> QuerySet[ApiKey]:
    return ApiKey.objects.filter(user=user).order_by("created_at", "id")


def delete_api_key(*, user: User, key_id: int) -> bool:
    """Delete one of the user's keys; False when the user has no key with this id."""
    deleted, _ = ApiKey.objects.filter(user=user, pk=key_id).delete()
    return deleted > 0


def copy_legacy_tokens(*, since: datetime) -> int:
    """Copy as API keys the DRF tokens created since `since` and not copied yet.

    Catches the tokens the previous code created during the deploy, after the copy
    migration. A legacy key its owner deleted is not copied back: its DRF token went
    with it (see batid.signals).
    """
    copied_digests = set(ApiKey.objects.values_list("digest", flat=True))
    new_keys = [
        ApiKey(
            user_id=token.user_id,
            name=LEGACY_KEY_NAME,
            digest=hash_key(token.key),
            created_at=token.created,
        )
        for token in Token.objects.filter(created__gte=since)
        if hash_key(token.key) not in copied_digests
    ]
    ApiKey.objects.bulk_create(new_keys)
    return len(new_keys)


def notify_owner_after_commit(
    *,
    user: User,
    key_name: str,
    environment: ApiKeyEnvironment,
    origin: ApiKeyOrigin,
) -> None:
    """Queue the email to the owner once the key is saved: a key they did not ask
    for is noticed now."""
    from batid.tasks import send_api_key_created_notification

    user_id = user.pk
    # Taken now: a delayed or retried task must still show when the key was created.
    created_at = timezone.now().isoformat()
    # robust: a broker outage must not turn an already created key into a 500.
    transaction.on_commit(
        lambda: send_api_key_created_notification.delay(
            user_id=user_id,
            key_name=key_name,
            environment=environment,
            origin=origin,
            created_at=created_at,
        ),
        robust=True,
    )


def notify_api_key_created(
    *,
    user_id: int,
    key_name: str,
    environment: ApiKeyEnvironment,
    origin: ApiKeyOrigin,
    created_at: datetime,
) -> None:
    """Email the owner about a new key through Brevo. Security email: no opt-out.
    Skipped for an account without email."""
    user = User.objects.get(pk=user_id)
    if not user.email:
        return
    send_transactional_email(
        template=BrevoTemplate.API_KEY_CREATED,
        to=user.email,
        params={
            "SUBJECT": "Nouvelle clé d'API sur votre compte RNB",
            "CHANGE_TEXT": (
                f"La clé d'API « {key_name} » a été créée "
                f"{_ENVIRONMENT_TEXTS[environment]} {_ORIGIN_TEXTS[origin]}. "
                "Si vous ne l'avez pas demandée, supprimez-la dans « Mes clés d'API » "
                "et changez votre mot de passe."
            ),
            "ACCOUNT": user.username,
            "CHANGED_AT": paris_time(created_at),
            "KEYS_URL": f"{settings.FRONTEND_URL}/mon-compte/cles-api",
            "PASSWORD_RESET_URL": f"{settings.FRONTEND_URL}/auth/mdp-oublie",
        },
    )
