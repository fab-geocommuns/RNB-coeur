from datetime import timedelta

from api_alpha.endpoints.auth.pro_connect import issue_login_code
from batid.services.user import get_user_id_b64
from batid.tests.factories.users import create_api_key_for
from batid.tests.helpers import current_code
from django.contrib.auth.models import User
from django.contrib.auth.tokens import default_token_generator
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone
from django_otp.plugins.otp_totp.models import TOTPDevice
from knox.models import AuthToken
from rest_framework.test import APITestCase

from app.mfa_enforcement import MFAEnforcement

PASSWORD = "Str0ng-Passw0rd-9x!"
STATUS_URL = "/api/alpha/auth/mfa/status/"
LOGOUT_URL = "/api/alpha/auth/logout/"
SESSION_URL = "/api/alpha/auth/session/"


@override_settings(MFA_ENFORCEMENT=MFAEnforcement.OFF)
class SessionTest(APITestCase):
    def setUp(self):
        # ScopedRateThrottle counts through the default cache: start from scratch.
        cache.clear()
        self.user = User.objects.create_user(
            username="jdupont", email="jdupont@exemple.fr", password=PASSWORD
        )
        self.api_key = create_api_key_for(self.user)

    def login(self) -> str:
        response = self.client.post(
            "/api/alpha/login/",
            {"username": "jdupont", "password": PASSWORD},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        return response.json()["token"]

    def get(self, url: str, credential: str):
        return self.client.get(url, HTTP_AUTHORIZATION=f"Token {credential}")

    def logout(self, credential: str):
        return self.client.post(LOGOUT_URL, HTTP_AUTHORIZATION=f"Token {credential}")

    def assert_session(self, session_id: str):
        """A session id distinct from the API key, which authenticates."""
        self.assertTrue(session_id.startswith("session_"))
        self.assertNotEqual(session_id, self.api_key)
        self.assertEqual(self.get(STATUS_URL, session_id).status_code, 200)

    def test_password_login_opens_a_session(self):
        """
        Input: /login/ with the account's username and password.
        Expected: the token is a new session id, distinct from the account's API
        key, and it authenticates.
        """
        self.assert_session(self.login())

    def test_pro_connect_exchange_opens_a_session(self):
        """
        Input: a one-time login code exchanged at /auth/pro_connect/exchange/.
        Expected: the token is a new session id, distinct from the API key, and it
        authenticates.
        """
        response = self.client.post(
            "/api/alpha/auth/pro_connect/exchange/",
            {"code": issue_login_code(self.user)},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assert_session(response.json()["token"])

    @override_settings(MFA_ENFORCEMENT=MFAEnforcement.OPTIONAL)
    def test_two_factor_activation_closes_sessions_and_keeps_keys(self):
        """
        Input: a session open, then 2FA set up and confirmed with the body
        credentials, then the returned login code exchanged.
        Expected: the session gets 401, the API key 200, and the login code opens a
        new working session.
        """
        session_id = self.login()
        credentials = {"username": "jdupont", "password": PASSWORD}
        self.client.post("/api/alpha/auth/mfa/setup/", credentials, format="json")
        device = TOTPDevice.objects.get(user=self.user, confirmed=False)

        confirm = self.client.post(
            "/api/alpha/auth/mfa/confirm/",
            {**credentials, "otp": current_code(device)},
            format="json",
        )
        exchange = self.client.post(
            "/api/alpha/auth/pro_connect/exchange/",
            {"code": confirm.json()["login_code"]},
            format="json",
        )

        self.assertEqual(confirm.status_code, 200)
        self.assertEqual(self.get(STATUS_URL, session_id).status_code, 401)
        self.assertEqual(self.get(STATUS_URL, self.api_key).status_code, 200)
        self.assert_session(exchange.json()["token"])

    def test_logout_closes_only_its_session(self):
        """
        Input: two logins, then a logout with the first session.
        Expected: 204; the first session gets 401, the second one and the API key
        still get 200.
        """
        first = self.login()
        second = self.login()

        response = self.logout(first)

        self.assertNotEqual(first, second)
        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.get(STATUS_URL, first).status_code, 401)
        self.assertEqual(self.get(STATUS_URL, second).status_code, 200)
        self.assertEqual(self.get(STATUS_URL, self.api_key).status_code, 200)

    def test_password_change_closes_sessions_and_keeps_keys(self):
        """
        Input: two sessions open, then the password changed with a reset link.
        Expected: 204; both sessions get 401, the API key still gets 200.
        """
        sessions = [self.login(), self.login()]
        token = default_token_generator.make_token(self.user)

        response = self.client.patch(
            f"/api/alpha/auth/change_password/{get_user_id_b64(self.user)}/{token}",
            {
                "password": "An0ther-Passw0rd-7y!",
                "confirm_password": "An0ther-Passw0rd-7y!",
            },
        )

        self.assertEqual(response.status_code, 204)
        for session_id in sessions:
            self.assertEqual(self.get(STATUS_URL, session_id).status_code, 401)
        self.assertEqual(self.get(STATUS_URL, self.api_key).status_code, 200)

    def test_expired_session_is_refused(self):
        """
        Input: a session whose expiry is in the past.
        Expected: 401 "Token non valide." and the session is deleted.
        """
        auth_token, session_id = AuthToken.objects.create(user=self.user)
        AuthToken.objects.filter(pk=auth_token.pk).update(
            expiry=timezone.now() - timedelta(seconds=1)
        )

        response = self.get(STATUS_URL, session_id)

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"detail": "Token non valide."})
        self.assertFalse(AuthToken.objects.filter(pk=auth_token.pk).exists())

    def test_a_call_pushes_back_the_expiry(self):
        """
        Input: a session expiring in 10 days (last move older than one hour), then
        one authenticated call.
        Expected: its expiry is moved to about now + 30 days.
        """
        auth_token, session_id = AuthToken.objects.create(user=self.user)
        AuthToken.objects.filter(pk=auth_token.pk).update(
            expiry=timezone.now() + timedelta(days=10)
        )

        self.get(STATUS_URL, session_id)

        auth_token.refresh_from_db()
        self.assertAlmostEqual(
            auth_token.expiry,
            timezone.now() + timedelta(days=30),
            delta=timedelta(minutes=1),
        )

    def test_session_check_keeps_the_session_alive(self):
        """
        Input: GET /auth/session/ with a session expiring in 10 days, then with a
        session closed by logout.
        Expected: 204 and the expiry moved to about now + 30 days, then 401.
        """
        auth_token, session_id = AuthToken.objects.create(user=self.user)
        AuthToken.objects.filter(pk=auth_token.pk).update(
            expiry=timezone.now() + timedelta(days=10)
        )

        response = self.get(SESSION_URL, session_id)
        auth_token.refresh_from_db()
        self.logout(session_id)
        closed = self.get(SESSION_URL, session_id)

        self.assertEqual(response.status_code, 204)
        self.assertAlmostEqual(
            auth_token.expiry,
            timezone.now() + timedelta(days=30),
            delta=timedelta(minutes=1),
        )
        self.assertEqual(closed.status_code, 401)

    def test_api_key_cannot_use_the_session_routes(self):
        """
        Input: the API key on POST /auth/logout/ and GET /auth/session/.
        Expected: 403 on both; the key still works.
        """
        self.assertEqual(self.logout(self.api_key).status_code, 403)
        self.assertEqual(self.get(SESSION_URL, self.api_key).status_code, 403)
        self.assertEqual(self.get(STATUS_URL, self.api_key).status_code, 200)

    def test_anonymous_session_routes(self):
        """
        Input: POST /auth/logout/ and GET /auth/session/ without credentials.
        Expected: 401 on both.
        """
        self.assertEqual(self.client.post(LOGOUT_URL).status_code, 401)
        self.assertEqual(self.client.get(SESSION_URL).status_code, 401)
