import base64

from django.contrib.auth.models import User, update_last_login
from knox.models import AuthToken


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


def login_response_body(user: User) -> dict:
    """Body returned to a client that just logged in: a new session id and its
    identity. Each login opens its own session.

    Every login goes through here, so last_login is written here: it tells whether
    an account was used when investigating a leak.
    """
    update_last_login(sender=User, user=user)
    _, session_id = AuthToken.objects.create(user=user)
    return {
        "id": user.id,  # type: ignore[attr-defined]
        "token": session_id,
        "username": user.username,
        "groups": [group.name for group in user.groups.all()],
    }


def lock_if_password_unchanged(user: User) -> bool:
    """Lock the user row until the end of the transaction; False when the password
    changed since `user` was read.

    A login checks the password, then opens its session under this lock: a password
    change or an app activation, which closes the sessions, then waits for it to
    commit, or this check sees the new password.
    """
    current_password = (
        User.objects.select_for_update()
        .values_list("password", flat=True)
        .get(pk=user.pk)
    )
    return current_password == user.password


def close_sessions(user: User) -> None:
    """Close every site session of the user. API keys are kept."""
    AuthToken.objects.filter(user=user).delete()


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
