import threading
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import timedelta
from unittest import mock

from api_alpha.endpoints.auth.pro_connect import issue_login_code
from batid.services.mfa import confirm_enrollment, login_mfa_outcome, start_enrollment
from batid.services.user import close_sessions, get_user_id_b64
from batid.tests.factories.users import create_api_key_for
from batid.tests.helpers import current_code, login_with_otp
from django.contrib.auth import authenticate
from django.contrib.auth.models import User
from django.contrib.auth.tokens import default_token_generator
from django.core.cache import cache
from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from django_otp.plugins.otp_totp.models import TOTPDevice
from knox.auth import TokenAuthentication as KnoxTokenAuthentication
from knox.models import AuthToken
from rest_framework.test import APIClient, APITestCase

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

    def test_login_code_is_refused_after_a_password_change(self):
        """
        Input: a one-time login code issued, then the password changed, then the code
        exchanged.
        Expected: 400 invalid_code, and no session is opened.
        """
        code = issue_login_code(self.user)
        self.user.set_password("Another-Passw0rd-7!")
        self.user.save()

        response = self.client.post(
            "/api/alpha/auth/pro_connect/exchange/", {"code": code}, format="json"
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "invalid_code")
        self.assertFalse(AuthToken.objects.filter(user=self.user).exists())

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
        # The reset token hashes last_login, which the logins have just moved
        self.user.refresh_from_db()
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

    def test_login_expires_an_earlier_reset_link(self):
        """
        Input: a reset link sent, then a login, then the link used.
        Expected: 404 and the password is unchanged.
        """
        token = default_token_generator.make_token(self.user)
        self.login()

        response = self.client.patch(
            f"/api/alpha/auth/change_password/{get_user_id_b64(self.user)}/{token}",
            {
                "password": "An0ther-Passw0rd-7y!",
                "confirm_password": "An0ther-Passw0rd-7y!",
            },
        )

        self.assertEqual(response.status_code, 404)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(PASSWORD))

    def test_password_change_in_django_admin_closes_sessions_and_keeps_keys(self):
        """
        Input: a superuser sets a new password for the user in Django Admin, then
        disables it; a session is open each time.
        Expected: the password changes; the session gets 401, the API key still
        gets 200 and the session of the superuser stays open.
        """
        superuser = User.objects.create_superuser(username="root", password=PASSWORD)
        _, superuser_session = AuthToken.objects.create(user=superuser)
        login_with_otp(client=self.client, user=superuser)
        new_password = "An0ther-Passw0rd-7y!"

        for usable, data in (
            (True, {"password1": new_password, "password2": new_password}),
            (False, {"unset-password": "1"}),
        ):
            with self.subTest(usable_password=usable):
                _, session_id = AuthToken.objects.create(user=self.user)

                response = self.client.post(
                    f"/admin/auth/user/{self.user.pk}/password/",
                    {"usable_password": str(usable).lower(), **data},
                )

                self.assertRedirects(
                    response, f"/admin/auth/user/{self.user.pk}/change/"
                )
                self.user.refresh_from_db()
                self.assertEqual(self.user.has_usable_password(), usable)
                self.assertEqual(self.user.check_password(new_password), usable)
                self.assertEqual(self.get(STATUS_URL, session_id).status_code, 401)
        self.assertEqual(self.get(STATUS_URL, self.api_key).status_code, 200)
        self.assertEqual(self.get(STATUS_URL, superuser_session).status_code, 200)

    def test_own_password_change_in_django_admin_closes_sessions_and_keeps_keys(self):
        """
        Input: a staff member with an open site session changes their own password
        in Django Admin.
        Expected: the password changes; the site session gets 401, the API key
        still gets 200 and Django Admin stays open.
        """
        self.user.is_staff = True
        self.user.save()
        session_id = self.login()
        login_with_otp(client=self.client, user=self.user)
        new_password = "An0ther-Passw0rd-7y!"

        response = self.client.post(
            "/admin/password_change/",
            {
                "old_password": PASSWORD,
                "new_password1": new_password,
                "new_password2": new_password,
            },
        )

        self.assertRedirects(response, "/admin/password_change/done/")
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(new_password))
        self.assertEqual(self.get(STATUS_URL, session_id).status_code, 401)
        self.assertEqual(self.get(STATUS_URL, self.api_key).status_code, 200)

    def test_password_changed_during_login_opens_no_session(self):
        """
        Input: a login whose password is checked, then changed with the sessions
        closed by another request, before the login opens its session.
        Expected: 400 as for a wrong password, and the account has no session.
        """

        def check_then_change_password(*args, **kwargs):
            checked_user = authenticate(*args, **kwargs)
            # Changed once, right after the first check
            if checked_user is not None:
                changed = User.objects.get(pk=checked_user.pk)
                changed.set_password("An0ther-Passw0rd-7y!")
                changed.save()
                close_sessions(changed)
            return checked_user

        with mock.patch(
            "rest_framework.authtoken.serializers.authenticate",
            side_effect=check_then_change_password,
        ):
            response = self.client.post(
                "/api/alpha/login/",
                {"username": "jdupont", "password": PASSWORD},
                format="json",
            )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(AuthToken.objects.filter(user=self.user).exists())

    def test_session_closed_while_its_expiry_is_pushed_back(self):
        """
        Input: a session due for an expiry push, closed by a logout between its
        lookup and the push.
        Expected: 401 "Token non valide.", not a server error.
        """
        auth_token, session_id = AuthToken.objects.create(user=self.user)
        AuthToken.objects.filter(pk=auth_token.pk).update(
            expiry=timezone.now() + timedelta(days=10)
        )
        renew_token = KnoxTokenAuthentication.renew_token

        def close_then_renew(authentication, token):
            AuthToken.objects.filter(pk=token.pk).delete()
            renew_token(authentication, token)

        with mock.patch.object(
            KnoxTokenAuthentication,
            "renew_token",
            autospec=True,
            side_effect=close_then_renew,
        ):
            response = self.get(STATUS_URL, session_id)

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"detail": "Token non valide."})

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


@override_settings(MFA_ENFORCEMENT=MFAEnforcement.OPTIONAL)
class LoginDuringTwoFactorActivationTest(TransactionTestCase):
    """Two requests on their own connections: the activation of an app is
    confirmed while a password login is past its second factor check."""

    def test_session_opened_during_the_activation_is_closed(self):
        """
        Input: a password login whose second factor check passes while the account
        has no app, then the app activation confirmed by another request before the
        login opens its session.
        Expected: the login answers 200, the activation returns backup codes, and
        the account has no session left.
        """
        cache.clear()
        user = User.objects.create_user(
            username="jdupont", email="jdupont@exemple.fr", password=PASSWORD
        )
        device = start_enrollment(user)
        checked = threading.Event()
        resume = threading.Event()

        def check_then_wait(**kwargs):
            outcome = login_mfa_outcome(**kwargs)
            checked.set()
            resume.wait(5)
            return outcome

        def login():
            try:
                return APIClient().post(
                    "/api/alpha/login/",
                    {"username": "jdupont", "password": PASSWORD},
                    format="json",
                )
            finally:
                connection.close()

        def activate():
            try:
                return confirm_enrollment(user=user, otp=current_code(device))
            finally:
                connection.close()

        with (
            mock.patch("batid.tasks.send_mfa_change_notification.delay"),
            mock.patch(
                "api_alpha.views.login_mfa_outcome", side_effect=check_then_wait
            ),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            login_future = executor.submit(login)
            self.assertTrue(checked.wait(5))
            activation_future = executor.submit(activate)
            # Long enough for an activation that does not wait for the login to end
            wait([activation_future], timeout=1)
            resume.set()
            # result() raises what the thread raised
            login_response = login_future.result(timeout=10)
            backup_codes = activation_future.result(timeout=10)

        self.assertEqual(login_response.status_code, 200)
        self.assertIsInstance(backup_codes, list)
        self.assertTrue(TOTPDevice.objects.filter(user=user, confirmed=True).exists())
        self.assertFalse(AuthToken.objects.filter(user=user).exists())
