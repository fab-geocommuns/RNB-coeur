from django.contrib import admin
from knox.models import AuthToken
from rest_framework.authtoken.models import TokenProxy
from rest_framework_tracking.admin import APIRequestLogAdmin
from rest_framework_tracking.models import APIRequestLog


class ReadOnlyAPIRequestLogAdmin(APIRequestLogAdmin):
    """API request logs are evidence: no one, superusers included, adds, edits or
    deletes one from the admin. They are only removed by the yearly purge."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


# rest_framework_tracking comes before api_alpha in INSTALLED_APPS: its admin is
# already registered.
admin.site.unregister(APIRequestLog)
admin.site.register(APIRequestLog, ReadOnlyAPIRequestLogAdmin)

# The DRF tokens page shows the legacy keys in clear to staff: API keys are managed
# in the batid ApiKey admin. Unregistered here, not in batid: rest_framework.authtoken
# is loaded after batid.
admin.site.unregister(TokenProxy)

# knox's sessions page lets a superuser open a session for any account, shown in
# clear, unknown to its holder and able to create keys in their name.
admin.site.unregister(AuthToken)
