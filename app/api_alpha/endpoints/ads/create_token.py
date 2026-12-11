import json
from collections import Counter, defaultdict
from typing import Any

from batid.models import City, Organization, UserProfile
from batid.utils.constants import ADS_GROUP_NAME
from django.contrib.auth.models import Group, User
from django.db import IntegrityError, transaction
from django.db.models.functions import Lower
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from rest_framework import serializers
from rest_framework.authtoken.models import Token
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


def _accounts_by_email(ads_users: list[dict]) -> dict[str, list[User]]:
    """Map each email of the batch, lowercased, to the accounts using it."""
    emails = {ads_user["email"].lower() for ads_user in ads_users}
    accounts: dict[str, list[User]] = defaultdict(list)
    for user in User.objects.annotate(email_lower=Lower("email")).filter(
        email_lower__in=emails
    ):
        accounts[user.email_lower].append(user)
    return accounts


def _batch_errors(ads_users: list[dict]) -> dict[str, list[str]]:
    """Return every problem of the batch by kind; empty dict when the batch is valid."""
    accounts = _accounts_by_email(ads_users)

    def matched_accounts(ads_user: dict) -> list[User]:
        return accounts.get(ads_user["email"].lower(), [])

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
    }
    return {kind: values for kind, values in errors.items() if values}


def _create_ads_user(ads_user: dict) -> dict:
    """Create the user, its ADS group membership, organization and token."""
    user = User.objects.create(
        username=ads_user["username"],
        email=ads_user["email"],
    )

    group, _ = Group.objects.get_or_create(name=ADS_GROUP_NAME)
    user.groups.add(group)
    user.set_unusable_password()
    user.save()

    organization, _ = Organization.objects.get_or_create(
        name=ads_user["organization_name"],
        defaults={"managed_cities": ads_user["organization_managed_cities"]},
    )

    profile, _ = UserProfile.objects.get_or_create(user=user)
    profile.organization = organization
    profile.save(update_fields=["organization"])

    token, _ = Token.objects.get_or_create(user=user)

    return {
        "username": user.username,
        "organization_name": ads_user["organization_name"],
        "email": user.email,
        "token": token.key,
    }


def _add_managed_cities(*, organization: Organization, codes: list[str]) -> list[str]:
    """Append the codes the organization does not manage yet, in request order; return them."""
    # Locked re-read: two entries of the batch, or two requests, may extend the same organization.
    current = (
        Organization.objects.select_for_update()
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

    profile, _ = UserProfile.objects.get_or_create(user=user)
    if profile.organization is None:
        organization, _ = Organization.objects.get_or_create(
            name=ads_user["organization_name"]
        )
        profile.organization = organization
        profile.save(update_fields=["organization"])
    else:
        organization = profile.organization

    added = _add_managed_cities(
        organization=organization, codes=ads_user["organization_managed_cities"]
    )
    token, _ = Token.objects.get_or_create(user=user)

    return {
        "username": user.username,
        "email": user.email,
        "organization_name": organization.name,
        "token": token.key,
        "added_managed_cities": added,
    }


@transaction.atomic
def _apply_batch(ads_users: list[dict]) -> tuple[list[dict], list[dict]]:
    """Grant ADS to the accounts matched by email, create the others; all or nothing."""
    accounts = _accounts_by_email(ads_users)
    created_users = []
    updated_users = []
    for ads_user in ads_users:
        # Validation left at most one account per email.
        matched = accounts.get(ads_user["email"].lower())
        if matched:
            updated_users.append(
                _grant_ads_to_account(user=matched[0], ads_user=ads_user)
            )
        else:
            created_users.append(_create_ads_user(ads_user))
    return created_users, updated_users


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

        errors = _batch_errors(ads_users)
        if errors:
            return JsonResponse({"errors": errors}, status=400)

        try:
            created_users, updated_users = _apply_batch(ads_users)
        except IntegrityError:
            # A concurrent request or signup created one of these accounts since the check:
            # refuse a username now taken by another email, else retry once (existing-account path).
            errors = _batch_errors(ads_users)
            if errors:
                return JsonResponse({"errors": errors}, status=400)
            created_users, updated_users = _apply_batch(ads_users)

        return JsonResponse(
            {"created_users": created_users, "updated_users": updated_users}
        )
