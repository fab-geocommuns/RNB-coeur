import base64

from django.contrib.auth.models import User
from django.contrib.auth.signals import user_logged_in
from rest_framework.authtoken.models import Token


def get_user_id_b64(user: User) -> str:
    return _int_to_b64(user.id)  # type: ignore[attr-defined]


def get_user_id_from_b64(user_id_b64: str) -> int:
    return _b64_to_int(user_id_b64)


def get_staff_emails() -> list[str]:
    return list(
        User.objects.filter(is_staff=True, is_active=True)
        .exclude(email="")
        .values_list("email", flat=True)
    )


def get_user_organization_name(user: User) -> str | None:
    """
    Returns the name of the user's organization, or None if the user has no profile or no organization.
    """
    profile = getattr(user, "profile", None)
    if profile is None or profile.organization is None:
        return None
    return profile.organization.name


def login_response_body(request, user: User) -> dict:
    """Body returned to a client that just logged in: its API token and identity.

    Every token handed out goes through here, so the login is recorded here:
    `user_logged_in` sets last_login (django.contrib.auth's update_last_login),
    which tells whether an account was used when investigating a leak.
    """
    user_logged_in.send(sender=user.__class__, request=request, user=user)
    token, _ = Token.objects.get_or_create(user=user)
    return {
        "id": user.id,  # type: ignore[attr-defined]
        "token": token.key,
        "username": user.username,
        "groups": [group.name for group in user.groups.all()],
    }


def check_and_increment_contribution_count(user: User | None) -> None:
    if user is None:
        return

    user.profile.check_and_increment_contribution_count()  # type: ignore[attr-defined]


def _int_to_b64(i: int) -> str:

    # Convert integer to string
    i_string = str(i)

    encoded_bytes = base64.b64encode(i_string.encode("utf-8"))
    # Convert bytes back to string
    return encoded_bytes.decode("utf-8")


def _b64_to_int(b64: str) -> int:
    decoded_bytes = base64.b64decode(b64)
    return int(decoded_bytes.decode("utf-8"))
