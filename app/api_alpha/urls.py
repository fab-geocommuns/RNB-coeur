from api_alpha.endpoints.ads.create_token import CreateAdsTokenView
from api_alpha.endpoints.auth.api_keys import (
    MyApiKeysView,
    MyApiKeyView,
    MySandboxApiKeysView,
    MySandboxApiKeyView,
    SandboxUserApiKeysView,
    SandboxUserApiKeyView,
)
from api_alpha.endpoints.auth.captcha_challenge import CaptchaChallengeView
from api_alpha.endpoints.auth.create_user import CreateUserView
from api_alpha.endpoints.auth.logout import SessionCheckView, SessionLogoutView
from api_alpha.endpoints.auth.mfa import (
    MFABackupCodesView,
    MFAConfirmView,
    MFAReplaceConfirmView,
    MFAReplaceSetupView,
    MFASetupView,
    MFAStatusView,
)
from api_alpha.endpoints.auth.pro_connect import (
    AuthorizeView,
    CallbackView,
    ExchangeView,
    LogoutCallbackView,
    LogoutView,
)
from api_alpha.endpoints.buildings.change_stats import BuildingChangeStatsView
from api_alpha.endpoints.buildings.get_diff import DiffView
from api_alpha.endpoints.buildings.intersect import BuildingIntersectView
from api_alpha.endpoints.buildings.list_create_buildings import ListCreateBuildings
from api_alpha.endpoints.buildings.plot import BuildingPlotView
from api_alpha.endpoints.buildings.single_building import (
    SingleBuilding,
    SingleBuildingAboutId,
    SingleBuildingHistory,
)
from api_alpha.endpoints.contributions.summary import (
    ContributionRankingsView,
    ContributionSummariesView,
    ContributionSummaryView,
)
from api_alpha.endpoints.debug import RaiseExceptionView
from api_alpha.endpoints.editions.annotations import EventAnnotationView
from api_alpha.endpoints.editions.rollback import RollbackEventView
from api_alpha.endpoints.notifications.preferences import NotificationPreferencesView
from api_alpha.endpoints.notifications.unsubscribe import UnsubscribeView
from api_alpha.endpoints.ogc.views import (
    OGCBuildingItemsView,
    OGCBuildingsCollectionView,
    OGCCollectionsView,
    OGCConformanceView,
    OGCIndexView,
    OGCOpenAPIDefinitionView,
    OGCSingleBuildingItemView,
)
from api_alpha.endpoints.reports.create_report import CreateReportView
from api_alpha.endpoints.reports.get_report import GetReport
from api_alpha.endpoints.reports.reply_to_report import ReplyToReportView
from api_alpha.endpoints.reports.stats import ReportStatsView
from api_alpha.endpoints.summer_challenge.leaderboard import FevesView, LeaderboardView
from api_alpha.endpoints.summer_challenge.user_score import UserScoreView
from api_alpha.endpoints.summer_challenge.validation_ranking import (
    ValidationRankingView,
)
from api_alpha.endpoints.tiles.ads_vector_tile import ADSVectorTileView
from api_alpha.endpoints.tiles.building_vector_tile import (
    BuildingsShapeVectorTileView,
    BuildingsVectorTileView,
)
from api_alpha.endpoints.tiles.plots_vector_tile import PlotsVectorTileView
from api_alpha.endpoints.tiles.report_vector_tile import ReportVectorTileView
from api_alpha.endpoints.trophies import TrophiesView
from api_alpha.endpoints.user.trophies import UserTrophiesView
from api_alpha.views import (
    ActivateUser,
    ADSViewSet,
    BuildingAddressView,
    BuildingClosestView,
    BuildingGuessView,
    ChangePassword,
    DiffusionDatabaseView,
    MergeBuildings,
    OrganizationView,
    RequestPasswordReset,
    RNBAuthToken,
    SplitBuildings,
    get_all_endpoints_schema,
)
from django.conf import settings
from django.urls import URLPattern, URLResolver, include, path, re_path
from rest_framework import routers

# An RNB ID, with or without dashes
RNB_ID_PATTERN = r"(?P<rnb_id>[0-9a-zA-Z]{4}-?[0-9a-zA-Z]{4}-?[0-9a-zA-Z]{4})"

# Routers provide an easy way of automatically determining the URL conf.
router = routers.DefaultRouter()
router.register(r"ads", ADSViewSet)


# Wire up our API using automatic URL routing.
# Additionally, we include login URLs for the browsable API.
urlpatterns: list[URLPattern | URLResolver] = [
    path("schema/", get_all_endpoints_schema, name="schema"),
    # OGC API Features minimal endpoints
    path("ogc/", OGCIndexView.as_view(), name="ogc_root"),
    path("ogc/openapi", OGCOpenAPIDefinitionView.as_view(), name="ogc_openapi"),
    path("ogc/conformance", OGCConformanceView.as_view(), name="ogc_conformance"),
    path("ogc/collections", OGCCollectionsView.as_view(), name="ogc_collections"),
    path(
        "ogc/collections/buildings",
        OGCBuildingsCollectionView.as_view(),
        name="ogc_buildings_collection",
    ),
    path(
        "ogc/collections/buildings/items",
        OGCBuildingItemsView.as_view(),
        name="ogc_buildings_items",
    ),
    path(
        "ogc/collections/buildings/items/<str:featureId>",
        OGCSingleBuildingItemView.as_view(),
        name="ogc_single_building_item",
    ),
    # For site
    path("diffusion_databases", DiffusionDatabaseView.as_view()),
    path("organization_names", OrganizationView.as_view()),
    # Buildings
    path("buildings/", ListCreateBuildings.as_view()),
    path("buildings/guess/", BuildingGuessView.as_view()),
    path("buildings/closest/", BuildingClosestView.as_view()),
    path("buildings/intersect/", BuildingIntersectView.as_view()),
    path("buildings/address/", BuildingAddressView.as_view()),
    path("buildings/plot/<str:plot_id>/", BuildingPlotView.as_view()),
    path("buildings/diff/", DiffView.as_view()),
    path("buildings/change_stats/", BuildingChangeStatsView.as_view()),
    path("buildings/merge/", MergeBuildings.as_view()),
    re_path(
        rf"buildings/{RNB_ID_PATTERN}/split/",
        SplitBuildings.as_view(),
    ),
    path(
        "buildings/<str:rnb_id>/history/",
        SingleBuildingHistory.as_view(),
    ),
    re_path(
        rf"buildings/{RNB_ID_PATTERN}/about_id/",
        SingleBuildingAboutId.as_view(),
    ),
    re_path(
        rf"buildings/{RNB_ID_PATTERN}/",
        SingleBuilding.as_view(),
    ),
    # ADS
    path("ads/token/", CreateAdsTokenView.as_view()),
    # Vector tiles
    path("ads/tiles/<int:x>/<int:y>/<int:z>.pbf", ADSVectorTileView.as_view()),
    path("tiles/<int:x>/<int:y>/<int:z>.pbf", BuildingsVectorTileView.as_view()),
    path(
        "tiles/shapes/<int:x>/<int:y>/<int:z>.pbf",
        BuildingsShapeVectorTileView.as_view(),
    ),
    path("plots/tiles/<int:x>/<int:y>/<int:z>.pbf", PlotsVectorTileView.as_view()),
    path("reports/tiles/<int:x>/<int:y>/<int:z>.pbf", ReportVectorTileView.as_view()),
    # Authentification
    path("login/", RNBAuthToken.as_view()),
    path("auth/users/", CreateUserView.as_view()),
    path("auth/captcha/challenge/", CaptchaChallengeView.as_view()),
    path("auth/logout/", SessionLogoutView.as_view()),
    path("auth/session/", SessionCheckView.as_view()),
    # "me" routes first: the sandbox routes below would match them
    path("auth/users/me/api_keys/", MyApiKeysView.as_view()),
    path("auth/users/me/api_keys/<int:key_id>/", MyApiKeyView.as_view()),
    path("auth/users/me/sandbox_api_keys/", MySandboxApiKeysView.as_view()),
    path(
        "auth/users/me/sandbox_api_keys/<int:key_id>/",
        MySandboxApiKeyView.as_view(),
    ),
    path("auth/users/<str:user_email_b64>/api_keys/", SandboxUserApiKeysView.as_view()),
    path(
        "auth/users/<str:user_email_b64>/api_keys/<int:key_id>/",
        SandboxUserApiKeyView.as_view(),
    ),
    path("auth/activate/<str:user_id_b64>/<str:token>/", ActivateUser.as_view()),
    path("auth/reset_password/", RequestPasswordReset.as_view()),
    path(
        "auth/change_password/<str:user_id_b64>/<str:token>", ChangePassword.as_view()
    ),
    path("auth/mfa/setup/", MFASetupView.as_view()),
    path("auth/mfa/confirm/", MFAConfirmView.as_view()),
    path("auth/mfa/status/", MFAStatusView.as_view()),
    path("auth/mfa/replace/setup/", MFAReplaceSetupView.as_view()),
    path("auth/mfa/replace/confirm/", MFAReplaceConfirmView.as_view()),
    path("auth/mfa/backup_codes/", MFABackupCodesView.as_view()),
    path("auth/pro_connect/authorize/", AuthorizeView.as_view()),
    path("auth/pro_connect/callback/", CallbackView.as_view()),
    path("auth/pro_connect/exchange/", ExchangeView.as_view()),
    path("auth/pro_connect/logout/callback/", LogoutCallbackView.as_view()),
    path("auth/pro_connect/logout/", LogoutView.as_view()),
    path("contributions/summary/", ContributionSummaryView.as_view()),
    path("contributions/summaries/", ContributionSummariesView.as_view()),
    path("contributions/rankings/", ContributionRankingsView.as_view()),
    path("editions/ranking/", LeaderboardView.as_view()),
    path("validation/ranking/", ValidationRankingView.as_view()),
    path("feves/", FevesView.as_view()),
    path("editions/ranking/<str:username>/", UserScoreView.as_view()),
    re_path(
        r"editions/(?P<event_id>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})/annotations/",
        EventAnnotationView.as_view(),
    ),
    re_path(
        r"editions/(?P<event_id>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})/rollback/",
        RollbackEventView.as_view(),
    ),
    path("trophies/", TrophiesView.as_view()),
    path("user/<str:username>/trophies/", UserTrophiesView.as_view()),
    # Reports
    path("reports/", CreateReportView.as_view()),
    path(
        "contributions/", CreateReportView.as_view()
    ),  # For backward compatibility of frontend
    path("reports/stats/", ReportStatsView.as_view()),
    path("reports/<int:report_id>/", GetReport.as_view()),
    path("reports/<int:report_id>/reply/", ReplyToReportView.as_view()),
    # Notifications
    path("notifications/unsubscribe/", UnsubscribeView.as_view()),
    path("notifications/preferences/", NotificationPreferencesView.as_view()),
]


# The /ads/ prefix is blocked by the adblockers
# We create two sets of URLs to serve ADS on urls without /ads/ prefix
# They will be used on the website but do not have to be in the documentation
urlpatterns.append(
    path("permis/tiles/<int:x>/<int:y>/<int:z>.pbf", ADSVectorTileView.as_view())
)
router.register(r"permis", ADSViewSet, basename="permis")

# Add the router URLs to the urlpatterns
urlpatterns.append(path("", include(router.urls)))

if settings.ENVIRONMENT not in ["production", "sandbox"]:
    urlpatterns.append(path("raise_exception", RaiseExceptionView.as_view()))
