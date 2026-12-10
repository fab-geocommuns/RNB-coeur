from datetime import datetime
from datetime import timezone as dt_timezone
from unittest import mock

from api_alpha.endpoints.auth.pro_connect import issue_login_code
from batid.tests.helpers import current_code
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone
from django_otp.plugins.otp_totp.models import TOTPDevice
from rest_framework.test import APITestCase

from app.mfa_enforcement import MFAEnforcement

PASSWORD = "Str0ng-Passw0rd-9x!"
OLD_LOGIN = datetime(2025, 1, 1, tzinfo=dt_timezone.utc)


@override_settings(MFA_ENFORCEMENT=MFAEnforcement.OPTIONAL)
class LastLoginTest(APITestCase):
    def setUp(self):
        # ScopedRateThrottle counts through the default cache: start from scratch.
        cache.clear()
        self.user = User.objects.create_user(
            username="jdupont", email="jdupont@exemple.fr", password=PASSWORD
        )

    def login(self, password=PASSWORD, **extra):
        return self.client.post(
            "/api/alpha/login/",
            {"username": "jdupont", "password": password, **extra},
            format="json",
        )

    def assert_last_login_now(self, before):
        self.user.refresh_from_db()
        self.assertIsNotNone(self.user.last_login)
        self.assertGreaterEqual(self.user.last_login, before)

    def test_password_login_sets_last_login(self):
        """Input: account last seen on 2025-01-01, successful /login/.
        Expected: 200 and last_login moved to now."""
        User.objects.filter(pk=self.user.pk).update(last_login=OLD_LOGIN)
        before = timezone.now()

        self.assertEqual(self.login().status_code, 200)

        self.assert_last_login_now(before)

    def test_refused_login_keeps_last_login(self):
        """Input: /login/ with a wrong password. Expected: 400, last_login None."""
        self.assertEqual(self.login(password="wrong").status_code, 400)

        self.user.refresh_from_db()
        self.assertIsNone(self.user.last_login)

    def test_login_refused_by_mfa_keeps_last_login(self):
        """Input: account with a confirmed app, /login/ with the right password but
        no code. Expected: 401 mfa_required, last_login None."""
        TOTPDevice.objects.create(user=self.user, confirmed=True)

        response = self.login()

        self.assertEqual(response.status_code, 401)
        self.user.refresh_from_db()
        self.assertIsNone(self.user.last_login)

    def test_login_with_otp_sets_last_login(self):
        """Input: account with a confirmed app, /login/ with password and current
        code. Expected: 200 and last_login set."""
        device = TOTPDevice.objects.create(user=self.user, confirmed=True)
        before = timezone.now()

        self.assertEqual(self.login(otp=current_code(device)).status_code, 200)

        self.assert_last_login_now(before)

    @mock.patch("batid.tasks.send_mfa_change_notification.delay")
    def test_mfa_enrollment_sets_last_login_at_exchange(self, _notify):
        """Input: MFA setup then confirm (login code returned), then the code
        exchanged. Expected: last_login None until the exchange, set after it."""
        self.client.post(
            "/api/alpha/auth/mfa/setup/",
            {"username": "jdupont", "password": PASSWORD},
            format="json",
        )
        device = TOTPDevice.objects.get(user=self.user, confirmed=False)
        confirm = self.client.post(
            "/api/alpha/auth/mfa/confirm/",
            {"username": "jdupont", "password": PASSWORD, "otp": current_code(device)},
            format="json",
        )
        self.user.refresh_from_db()
        self.assertIsNone(self.user.last_login)
        before = timezone.now()

        exchange = self.client.post(
            "/api/alpha/auth/pro_connect/exchange/",
            {"code": confirm.json()["login_code"]},
            format="json",
        )

        self.assertEqual(exchange.status_code, 200)
        self.assert_last_login_now(before)

    def test_invalid_exchange_keeps_last_login(self):
        """Input: /exchange/ with an unknown code. Expected: 400, last_login None."""
        response = self.client.post(
            "/api/alpha/auth/pro_connect/exchange/", {"code": "nope"}, format="json"
        )

        self.assertEqual(response.status_code, 400)
        self.user.refresh_from_db()
        self.assertIsNone(self.user.last_login)

    def test_exchange_for_inactive_user_keeps_last_login(self):
        """Input: a login code issued, then the account disabled, then the code
        exchanged. Expected: 400 invalid_code, last_login None."""
        code = issue_login_code(self.user)
        User.objects.filter(pk=self.user.pk).update(is_active=False)

        response = self.client.post(
            "/api/alpha/auth/pro_connect/exchange/", {"code": code}, format="json"
        )

        self.assertEqual(response.status_code, 400)
        self.user.refresh_from_db()
        self.assertIsNone(self.user.last_login)
