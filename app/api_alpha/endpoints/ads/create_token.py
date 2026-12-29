import json
from collections import Counter, defaultdict
from typing import Any

from batid.models import City, Organization, UserProfile
from batid.services.api_keys import ApiKeyOrigin, create_api_key
from batid.services.mfa import PARIS_TZ
from batid.services.organization import lock_organization_memberships
from batid.utils.constants import ADS_GROUP_NAME
from django.contrib.auth.models import Group, User
from django.db import IntegrityError, transaction
from django.db.models import Count
from django.db.models.functions import Lower
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from rest_framework import serializers
from rest_framework.permissions import BasePermission
from rest_framework.request import Request
from rest_framework.views import APIView


class IsSuperUser(BasePermission):
    def has_permission(self, request, view):
        return bool(request.user and request.user.is_superuser)


class _AdsUserSerializer(serializers.Serializer):
    # Lengths mirror the User and Organization columns, so a valid entry cannot fail on insert.
    username = serializers.CharField(max_length=150)
    # Not blank: auth_user.email is UNIQUE, a blank email collides with any account having one.
    email = serializers.EmailField(max_length=254)
    organization_name = serializers.CharField(max_length=100)
    # CharField also turns INSEE codes sent as JSON integers into strings.
    organization_managed_cities = serializers.ListField(child=serializers.CharField())


class _BatchRejected(Exception):
    """The batch fails a check; nothing is written."""

    def __init__(self, errors: dict[str, list[str]]):
        super().__init__(errors)
        self.errors = errors


def _accounts_by_email(ads_users: list[dict]) -> dict[str, list[User]]:
    """Map each email of the batch, lowercased, to the accounts using it, locked until commit."""
    emails = {ads_user["email"].lower() for ads_user in ads_users}
    accounts: dict[str, list[User]] = defaultdict(list)
    # Locked: a deactivation or an email change waits for the batch that checked the account.
    for user in (
        User.objects.select_for_update(no_key=True)
        .annotate(email_lower=Lower("email"))
        .filter(email_lower__in=emails)
        .order_by("id")
    ):
        accounts[user.email_lower].append(user)
    return accounts


def _batch_errors(
    *, ads_users: list[dict], accounts: dict[str, list[User]]
) -> dict[str, list[str]]:
    """Return every problem of the batch by kind; empty dict when the batch is valid."""

    def matched_accounts(ads_user: dict) -> list[User]:
        return accounts.get(ads_user["email"].lower(), [])

    organized_user_ids = set(
        UserProfile.objects.filter(
            user__in=[user for users in accounts.values() for user in users],
            organization__isnull=False,
        ).values_list("user_id", flat=True)
    )
    # Organization names are not unique; one is looked up by name for a new account or an
    # account without organization.
    looked_up_names = {
        ads_user["organization_name"]
        for ads_user in ads_users
        if not any(user.id in organized_user_ids for user in matched_accounts(ads_user))
    }

    usernames = [ads_user["username"] for ads_user in ads_users]
    username_owner_ids = dict(
        User.objects.filter(username__in=usernames).values_list("username", "id")
    )
    email_counts = Counter(ads_user["email"].lower() for ads_user in ads_users)
    insee_codes = {
        code
        for ads_user in ads_users
        for code in ads_user["organization_managed_cities"]
    }
    known_codes = set(
        City.objects.filter(code_insee__in=insee_codes).values_list(
            "code_insee", flat=True
        )
    )
    errors = {
        # The username of the account matched by the entry's email is not a conflict.
        "existing_usernames": sorted(
            {
                ads_user["username"]
                for ads_user in ads_users
                if ads_user["username"] in username_owner_ids
                and [user.id for user in matched_accounts(ads_user)]
                != [username_owner_ids[ads_user["username"]]]
            }
        ),
        "duplicate_usernames": sorted(
            username for username, count in Counter(usernames).items() if count > 1
        ),
        "ambiguous_emails": sorted(
            {
                ads_user["email"]
                for ads_user in ads_users
                if len(matched_accounts(ads_user)) > 1
            }
        ),
        "inactive_emails": sorted(
            {
                ads_user["email"]
                for ads_user in ads_users
                if len(matched_accounts(ads_user)) == 1
                and not matched_accounts(ads_user)[0].is_active
            }
        ),
        "duplicate_emails": sorted(
            {
                ads_user["email"]
                for ads_user in ads_users
                if email_counts[ads_user["email"].lower()] > 1
            }
        ),
        "unknown_insee_codes": sorted(insee_codes - known_codes),
        "ambiguous_organization_names": sorted(
            Organization.objects.filter(name__in=looked_up_names)
            .values("name")
            .annotate(count=Count("id"))
            .filter(count__gt=1)
            .values_list("name", flat=True)
        ),
    }
    return {kind: values for kind, values in errors.items() if values}


def _organization_named(*, name: str, defaults: dict) -> Organization:
    """Return the organization with this name, created with these defaults if absent."""
    try:
        organization, _ = Organization.objects.get_or_create(
            name=name, defaults=defaults
        )
    except Organization.MultipleObjectsReturned:
        # Names are not unique: ProConnect or Django Admin may add a homonym after the check.
        raise _BatchRejected({"ambiguous_organization_names": [name]})
    return organization


def _create_ads_user(ads_user: dict) -> dict:
    """Create the user, its ADS group membership, organization and API key."""
    user = User.objects.create(
        username=ads_user["username"],
        email=ads_user["email"],
    )

    group, _ = Group.objects.get_or_create(name=ADS_GROUP_NAME)
    user.groups.add(group)
    user.set_unusable_password()
    user.save()

    organization = _organization_named(
        name=ads_user["organization_name"],
        defaults={"managed_cities": ads_user["organization_managed_cities"]},
    )

    profile, _ = UserProfile.objects.get_or_create(user=user)
    profile.organization = organization
    profile.save(update_fields=["organization"])

    return {
        "username": user.username,
        "organization_name": ads_user["organization_name"],
        "email": user.email,
        "token": _create_ads_key(user),
    }


def _create_ads_key(user: User) -> str:
    """A new key for each ADS access: the account's other keys keep working. Its
    owner is emailed only if the batch commits."""
    _, key = create_api_key(
        user=user,
        name=f"Accès ADS du {timezone.localdate(timezone=PARIS_TZ):%d/%m/%Y}",
        origin=ApiKeyOrigin.RNB_TEAM,
    )
    return key


def _add_managed_cities(*, organization: Organization, codes: list[str]) -> list[str]:
    """Append the codes the organization does not manage yet, in request order; return them."""
    # Locked re-read: an earlier entry of the batch may have changed the codes. no_key: a
    # ProConnect login linking a profile to this organization would otherwise deadlock.
    current = (
        Organization.objects.select_for_update(no_key=True)
        .values_list("managed_cities", flat=True)
        .get(pk=organization.pk)
    ) or []
    added = [code for code in dict.fromkeys(codes) if code not in current]
    if added:
        # Not save(), which relinks the users of its SIREN or email domain; update() skips auto_now.
        Organization.objects.filter(pk=organization.pk).update(
            managed_cities=current + added, updated_at=timezone.now()
        )
    return added


def _grant_ads_to_account(*, user: User, ads_user: dict) -> dict:
    """Give an existing account ADS access; its password, other groups and fields are kept."""
    group, _ = Group.objects.get_or_create(name=ADS_GROUP_NAME)
    user.groups.add(group)

    # Locked: a ProConnect relink waits for the batch.
    profile, _ = UserProfile.objects.select_for_update().get_or_create(user=user)
    if profile.organization is None:
        organization = _organization_named(
            name=ads_user["organization_name"], defaults={}
        )
        profile.organization = organization
        profile.save(update_fields=["organization"])
    else:
        organization = profile.organization

    added = _add_managed_cities(
        organization=organization, codes=ads_user["organization_managed_cities"]
    )
    return {
        "username": user.username,
        "email": user.email,
        "organization_name": organization.name,
        "token": _create_ads_key(user),
        "added_managed_cities": added,
    }


@transaction.atomic
def _apply_batch(ads_users: list[dict]) -> tuple[list[dict], list[dict]]:
    """Check the batch, grant ADS to the accounts matched by email, create the others; all or nothing."""
    # Also one batch at a time: two could create the same email or organization name twice.
    lock_organization_memberships()
    # Checked on the same read as the writes: an account a signup created after the request
    # started is checked too.
    accounts = _accounts_by_email(ads_users)
    errors = _batch_errors(ads_users=ads_users, accounts=accounts)
    if errors:
        raise _BatchRejected(errors)
    created_users = []
    updated_users = []
    for ads_user in ads_users:
        # The checks left at most one account per email.
        matched = accounts.get(ads_user["email"].lower())
        if matched:
            updated_users.append(
                _grant_ads_to_account(user=matched[0], ads_user=ads_user)
            )
        else:
            created_users.append(_create_ads_user(ads_user))
    return created_users, updated_users


def _apply_batch_with_retry(ads_users: list[dict]) -> tuple[list[dict], list[dict]]:
    """Apply the batch, once more if an account it creates appeared after its read."""
    try:
        return _apply_batch(ads_users)
    except IntegrityError:
        # A signup created one of these accounts after the read: the retry checks it, then refuses a username taken by another email or takes the existing-account path.
        return _apply_batch(ads_users)


class CreateAdsTokenView(APIView):
    permission_classes = [IsSuperUser]

    def post(self, request: Request, *args: Any, **kwargs: Any) -> HttpResponse:
        try:
            json_users = json.loads(request.body)
        # ValueError covers both JSONDecodeError and a body that is not valid UTF-8.
        except ValueError:
            return HttpResponse("Invalid JSON", status=400)

        serializer = _AdsUserSerializer(data=json_users, many=True)
        if not serializer.is_valid():
            return JsonResponse({"errors": serializer.errors}, status=400)
        ads_users = serializer.validated_data

        try:
            created_users, updated_users = _apply_batch_with_retry(ads_users)
        except _BatchRejected as rejected:
            return JsonResponse({"errors": rejected.errors}, status=400)

        return JsonResponse(
            {"created_users": created_users, "updated_users": updated_users}
        )
