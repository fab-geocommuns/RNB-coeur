from batid.forms import UserPasswordChangeForm
from batid.models import (
    ADS,
    Address,
    ApiKey,
    BuildingImport,
    Contribution,
    DiffusionDatabase,
    EventAnnotation,
    Organization,
    UserProfile,
)
from batid.services import mfa
from batid.services.api_keys import ApiKeyOrigin, create_api_key
from batid.services.organization import lock_organization_memberships
from batid.services.tchap import TchapLevel, notify_tech_or_log
from batid.views import (
    export_ads,
    export_contributions,
    rollback_confirm_view,
    rollback_view,
    worker,
)
from django import forms
from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count
from django.db.models.fields.json import JSONField
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path
from jsoneditor.forms import JSONEditor  # type: ignore[import-untyped]

# Fields the admin reconciles when merging two organizations.
MERGE_FIELDS = ("name", "short_name", "siren", "email_domain", "managed_cities")


def _parse_managed_cities(raw):
    """Parse the comma-separated managed_cities input into a list, or None if empty."""
    if not raw:
        return None
    cities = [c.strip() for c in raw.split(",") if c.strip()]
    return cities or None


class MembershipLockMixin:
    """Make the writes of a Django Admin page wait for a running ADS token batch."""

    def save_model(self, request, obj, form, change):
        lock_organization_memberships()
        super().save_model(request, obj, form, change)

    def delete_model(self, request, obj):
        lock_organization_memberships()
        super().delete_model(request, obj)

    # Unlike the two others, not called inside a transaction by Django.
    @transaction.atomic
    def delete_queryset(self, request, queryset):
        lock_organization_memberships()
        super().delete_queryset(request, queryset)


class OrganizationAdmin(MembershipLockMixin, admin.ModelAdmin):
    list_display = ("name", "siren", "email_domain", "get_user_count", "managed_cities")
    search_fields = ("name", "siren", "email_domain")
    change_form_template = "admin/batid/organization/change_form.html"

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(user_count=Count("user_profiles"))

    @admin.display(description="Utilisateurs", ordering="user_count")
    def get_user_count(self, obj):
        return obj.user_count

    def get_urls(self):
        custom = [
            path(
                "<int:target_id>/merge/",
                self.admin_site.admin_view(self.merge_view),
                name="batid_organization_merge",
            ),
        ]
        return custom + super().get_urls()

    def merge_view(self, request, target_id):
        """Merge another organization into the one being viewed (the target survives).

        The target's user profiles are kept; the absorbed org's profiles are moved onto
        the target, the chosen field values are applied, and the absorbed org is deleted
        — atomically. A SIREN guard refuses the merge when both orgs carry different,
        non-empty SIRENs (two distinct legal entities).
        """
        if not self.has_change_permission(request):
            raise PermissionDenied

        target = get_object_or_404(Organization, pk=target_id)

        absorbed_id = request.POST.get("absorbed") or request.GET.get("absorbed")
        absorbed = None
        if absorbed_id:
            absorbed = (
                Organization.objects.exclude(pk=target.pk)
                .filter(pk=absorbed_id)
                .first()
            )

        # SIREN guard — on the original DB values, regardless of what the admin typed.
        siren_conflict = bool(
            absorbed
            and target.siren
            and absorbed.siren
            and target.siren != absorbed.siren
        )

        if (
            request.method == "POST"
            and absorbed
            and "confirm" in request.POST
            and not siren_conflict
        ):
            absorbed_name = absorbed.name
            with transaction.atomic():
                lock_organization_memberships()
                # Move profiles before deleting the absorbed org, otherwise
                # on_delete=SET_NULL would null them out.
                moved = UserProfile.objects.filter(organization=absorbed).update(
                    organization=target
                )
                # Delete the absorbed org before writing the chosen unique fields
                # (siren/email_domain), to avoid a unique-constraint conflict when the
                # retained value comes from the absorbed org.
                absorbed.delete()
                target.name = (request.POST.get("name") or "").strip() or target.name
                target.short_name = (
                    request.POST.get("short_name") or ""
                ).strip() or None
                target.siren = (request.POST.get("siren") or "").strip() or None
                target.email_domain = (
                    request.POST.get("email_domain") or ""
                ).strip() or None
                target.managed_cities = _parse_managed_cities(
                    request.POST.get("managed_cities")
                )
                target.save()  # replays link_organization_to_users
            messages.success(
                request,
                f"{moved} utilisateur(s) déplacé(s). Organisation "
                f"« {absorbed_name} » fusionnée puis supprimée.",
            )
            return redirect("admin:batid_organization_change", target.pk)

        if siren_conflict:
            messages.error(
                request,
                "Fusion refusée : les deux organisations portent des SIREN "
                "différents (entités légales distinctes).",
            )

        rows = []
        for field in MERGE_FIELDS:
            rows.append(
                {
                    "name": field,
                    "target": getattr(target, field),
                    "absorbed": getattr(absorbed, field) if absorbed else None,
                }
            )

        context = {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": f"Fusionner une organisation dans « {target.name} »",
            "target": target,
            "absorbed": absorbed,
            "siren_conflict": siren_conflict,
            "rows": rows,
            "candidates": Organization.objects.exclude(pk=target.pk).order_by("name"),
        }
        return render(request, "admin/batid/organization/merge.html", context)


admin.site.register(Organization, OrganizationAdmin)


class BuildingImportAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "import_source",
        "departement",
        "created_at",
        "updated_at",
        "candidate_created_count",
        "building_created_count",
        "building_updated_count",
        "building_refused_count",
        "bulk_launch_uuid",
    )


admin.site.register(BuildingImport, BuildingImportAdmin)


class AddressAdmin(admin.ModelAdmin):
    list_display = (
        "cle_interop",
        "source",
        "street_number",
        "street_rep",
        "street",
        "city_name",
        "city_zipcode",
        "city_insee_code",
        "created_at",
    )


admin.site.register(Address, AddressAdmin)


class ContributionAdmin(admin.ModelAdmin):
    list_display = (
        "rnb_id",
        "text",
        "created_at",
        "user",
    )


admin.site.register(Contribution, ContributionAdmin)


class EventAnnotationAdmin(admin.ModelAdmin):
    list_display = (
        "event_id",
        "reviewer",
        "status",
        "created_at",
    )
    list_filter = ("status",)


admin.site.register(EventAnnotation, EventAnnotationAdmin)


class ADSAdmin(admin.ModelAdmin):
    list_filter = ["creator"]
    list_display = ("file_number", "created_at", "creator")


admin.site.register(ADS, ADSAdmin)


class DiffusionDatabaseAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "display_order",
        "documentation_url",
        "publisher",
        "licence",
        "tags",
        "image_url",
        "is_featured",
        "featured_summary",
        "attributes",
        "created_at",
        "updated_at",
    )
    formfield_overrides = {
        JSONField: {
            "widget": JSONEditor(
                init_options={"mode": "code", "modes": ["code", "text"]}
            )
        }
    }


admin.site.register(DiffusionDatabase, DiffusionDatabaseAdmin)


class UserProfileInline(admin.StackedInline):
    model = UserProfile
    can_delete = False
    verbose_name_plural = "Profile"
    fields = (
        "organization",
        "job_title",
        "max_allowed_contributions",
        "total_contributions",
        "comment_from_reviewer",
    )
    readonly_fields = ("total_contributions",)
    autocomplete_fields = ("organization",)


class UserProfileAdmin(admin.ModelAdmin):
    list_display = (
        "user",
        "job_title",
        "max_allowed_contributions",
        "total_contributions",
    )
    list_filter = ("job_title",)
    search_fields = (
        "user__username",
        "user__email",
        "user__first_name",
        "user__last_name",
    )
    readonly_fields = ("total_contributions",)


admin.site.register(UserProfile, UserProfileAdmin)


class ApiKeyAdmin(admin.ModelAdmin):
    """Keys are created here with a new value, shown once; the digest is never shown
    and only the name can be changed."""

    list_display = ("user", "name", "created_at", "last_used_at")
    search_fields = ("user__username", "user__email")
    autocomplete_fields = ("user",)

    def get_fields(self, request, obj=None):
        if obj is None:
            return ("user", "name")
        return ("user", "name", "created_at", "last_used_at")

    def get_readonly_fields(self, request, obj=None):
        if obj is None:
            return ()
        return ("user", "created_at", "last_used_at")

    def save_model(self, request, obj, form, change):
        if change:
            # Name only: a full save would write back a stale last use, and insert
            # again a key its owner deleted meanwhile.
            obj.save(update_fields=["name"])
            return
        api_key, key = create_api_key(
            user=obj.user, name=obj.name, origin=ApiKeyOrigin.RNB_TEAM
        )
        # The admin then logs and links the object it was given
        obj.pk = api_key.pk
        messages.success(
            request,
            f"Clé d'API créée pour {obj.user} : {key} . Copiez-la maintenant : elle ne sera plus affichée.",
        )


admin.site.register(ApiKey, ApiKeyAdmin)


class CustomUserAdmin(MembershipLockMixin, BaseUserAdmin):
    inlines = (UserProfileInline,)
    list_display = [*BaseUserAdmin.list_display, "get_organization_name"]  # type: ignore[misc]
    actions = ["reset_mfa"]
    change_password_form = UserPasswordChangeForm

    @admin.display(description="Organisation", ordering="profile__organization__name")
    def get_organization_name(self, obj):

        if obj is None or obj.profile is None or obj.profile.organization is None:
            return "-"

        return obj.profile.organization.name

    @admin.action(
        description="Réinitialiser la double authentification", permissions=["change"]
    )
    def reset_mfa(self, request, queryset):
        """Delete the authenticator app and backup codes of the selected users (support)."""
        usernames = []
        with transaction.atomic():
            # Locks taken in pk order: two overlapping resets cannot deadlock.
            for user in queryset.order_by("pk"):
                mfa.reset_mfa(user)
                self.log_change(request, user, "Double authentification réinitialisée.")
                usernames.append(user.username)
        notify_tech_or_log(
            level=TchapLevel.ALERT,
            title="Double authentification réinitialisée",
            details=[
                ("Auteur", request.user.username),
                ("Comptes", ", ".join(usernames)),
            ],
        )
        self.message_user(
            request,
            f"Double authentification réinitialisée pour {queryset.count()} utilisateur(s).",
            messages.SUCCESS,
        )


# Unregister the default User admin and register the custom one
admin.site.unregister(User)
admin.site.register(User, CustomUserAdmin)


def get_admin_urls(get_urls):
    def wrapped_get_urls():
        my_urls = [
            path(r"worker/", admin.site.admin_view(worker)),
            path(r"export_ads/", admin.site.admin_view(export_ads)),
            path(r"export_contributions/", admin.site.admin_view(export_contributions)),
            path(
                r"rollback/",
                admin.site.admin_view(rollback_view),
                name="rollback",
            ),
            path(
                r"rollback/confirm/",
                admin.site.admin_view(rollback_confirm_view),
                name="rollback_confirm",
            ),
        ]
        # Call the wrapped get_urls() fresh each time (not once at import
        # time): it rebuilds the app_list URL's app_label regex from
        # whatever is currently in admin.site._registry, which depends on
        # admin.py import order across INSTALLED_APPS.
        return my_urls + get_urls()

    return wrapped_get_urls


admin.site.get_urls = get_admin_urls(admin.site.get_urls)  # type: ignore[method-assign]


class CustomUserCreationForm(UserCreationForm):
    email = forms.EmailField(required=True)

    class Meta:
        model = User
        fields = ("username", "email", "password1", "password2")


BaseUserAdmin.add_form = CustomUserCreationForm
BaseUserAdmin.add_fieldsets = (
    (
        None,
        {
            "classes": ("wide",),
            "fields": ("username", "email", "password1", "password2"),
        },
    ),
)
