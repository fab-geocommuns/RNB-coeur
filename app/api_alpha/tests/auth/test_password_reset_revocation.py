from unittest import mock

from batid.services.user import get_user_id_b64
from batid.tests.helpers import current_code
from django.contrib.auth.models import User
from django.contrib.auth.tokens import default_token_generator
from django.core.cache import cache
from django.test import override_settings
from django_otp.plugins.otp_totp.models import TOTPDevice
from rest_framework.authtoken.models import Token
from rest_framework.test import APITestCase

from app.mfa_enforcement import MFAEnforcement

PASSWORD = "Str0ng-Passw0rd-9x!"
NEW_PASSWORD = "An0ther-Str0ng-Pass-7y!"


@override_settings(MFA_ENFORCEMENT=MFAEnforcement.OPTIONAL)
@mock.patch("batid.tasks.send_mfa_change_notification.delay")
class PasswordResetRevokesTokenTest(APITestCase):
    def setUp(self):
        # ScopedRateThrottle counts through the default cache: start from scratch.
        cache.clear()
        self.user = User.objects.create_user(
            username="jdupont", email="jdupont@exemple.fr", password=PASSWORD
        )

    def login(self, password=PASSWORD):
        return self.client.post(
            "/api/alpha/login/",
            {"username": "jdupont", "password": password},
            format="json",
        )

    def reset_link_token(self) -> str:
        """Token of the reset link emailed now. It hashes last_login, which a
        login updates: read the account as it is now."""
        self.user.refresh_from_db()
        return default_token_generator.make_token(self.user)

    def reset_password(
        self, password=NEW_PASSWORD, confirm=NEW_PASSWORD, *, link_token=None
    ):
        link_token = link_token or self.reset_link_token()
        return self.client.patch(
            f"/api/alpha/auth/change_password/{get_user_id_b64(self.user)}/{link_token}",
            {"password": password, "confirm_password": confirm},
            format="json",
        )

    def authenticated_status(self, key) -> int:
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {key}")
        response = self.client.get("/api/alpha/auth/users/me/tokens")
        self.client.credentials()
        return response.status_code

    def enroll_app_with_password_only(self) -> str:
        """MFA setup and confirm with the password alone, then the login code
        exchanged: returns the API token handed to whoever did it."""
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
        exchange = self.client.post(
            "/api/alpha/auth/pro_connect/exchange/",
            {"code": confirm.json()["login_code"]},
            format="json",
        )
        return exchange.json()["token"]

    def test_reset_revokes_token(self, _notify):
        """Input: token from /login/, then a password reset by the email link.
        Expected: 204, the old token is refused (401), and the login with the new
        password hands back a different token, which works."""
        old_key = self.login().json()["token"]
        self.assertEqual(self.authenticated_status(old_key), 200)

        self.assertEqual(self.reset_password().status_code, 204)

        self.assertFalse(Token.objects.filter(key=old_key).exists())
        self.assertEqual(self.authenticated_status(old_key), 401)
        new_key = self.login(password=NEW_PASSWORD).json()["token"]
        self.assertNotEqual(new_key, old_key)
        self.assertEqual(self.authenticated_status(new_key), 200)

    def test_refused_reset_keeps_token(self, _notify):
        """Input: token from /login/, then a reset whose two passwords differ.
        Expected: 400, the password is unchanged and the token still works."""
        key = self.login().json()["token"]

        response = self.reset_password(confirm="Something-else-42!")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.authenticated_status(key), 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(PASSWORD))

    def test_reset_revokes_token_of_password_holder_who_enrolled_an_app(self, _notify):
        """Input: someone holding only the password enrolls their own app on an
        account without app and gets a fresh token; then the owner resets the
        password. Expected: that token is refused (401)."""
        intruder_key = self.enroll_app_with_password_only()
        self.assertEqual(self.authenticated_status(intruder_key), 200)

        self.assertEqual(self.reset_password().status_code, 204)

        self.assertEqual(self.authenticated_status(intruder_key), 401)

    def test_login_after_reset_request_expires_the_link(self, _notify):
        """Input: reset link emailed, then a successful /login/ (last_login moves),
        then the link used. Expected: 404, as Django's reset tokens hash
        last_login; the password is unchanged."""
        link_token = self.reset_link_token()
        self.assertEqual(self.login().status_code, 200)

        response = self.reset_password(link_token=link_token)

        self.assertEqual(response.status_code, 404)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(PASSWORD))
