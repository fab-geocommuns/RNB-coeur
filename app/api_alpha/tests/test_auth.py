import base64
import logging
from unittest import mock

import requests
from api_alpha.utils.sandbox_client import _api_keys_path
from batid.services.user import _b64_to_int, _int_to_b64, get_user_id_b64
from batid.tests.factories.users import ContributorUserFactory
from batid.tests.helpers import capture_console
from django.contrib.auth.models import User
from django.contrib.auth.tokens import default_token_generator
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.test import override_settings
from knox.models import AuthToken
from nanoid import generate
from rest_framework.test import APITestCase
from rest_framework_tracking.models import APIRequestLog

from app.mfa_enforcement import MFAEnforcement


# /login/ with MFA_ENFORCEMENT=OFF behaves as before the second factor existed
@override_settings(MFA_ENFORCEMENT=MFAEnforcement.OFF)
class ADSEnpointsNoAuthTest(APITestCase):
    def __init__(self, *args, **kwargs):
        # init parent class
        super().__init__(*args, **kwargs)

        self.login = "bill"
        self.password = "billIsTheGoat"
        self.email = "bill@bill.com"

    def setUp(self) -> None:
        User.objects.create_user(
            username=self.login, email=self.email, password=self.password
        )

    def assert_new_session(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["token"].startswith("session_"))

    def test_correct_creds(self):
        data = {"username": self.login, "password": self.password}
        response = self.client.post("/api/alpha/login/", data)
        self.assert_new_session(response)

    def test_correct_creds_with_email(self):
        # user wants to connect with his mail
        data = {"username": self.email, "password": self.password}
        response = self.client.post("/api/alpha/login/", data)
        self.assert_new_session(response)

    def test_correct_creds_with_email_in_another_case(self):
        """
        Input: login with "BILL@Bill.com" for the account whose email is
        "bill@bill.com", with the right password.
        Expected: 200 and a new session id.
        """
        data = {"username": "BILL@Bill.com", "password": self.password}
        response = self.client.post("/api/alpha/login/", data)
        self.assert_new_session(response)

    def test_wrong_creds(self):
        data = {"username": "wrong", "password": "wrong"}
        response = self.client.post("/api/alpha/login/", data)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data["non_field_errors"][0],
            "Impossible de se connecter avec les informations d'identification fournies.",
        )


@override_settings(MFA_ENFORCEMENT=MFAEnforcement.OFF)
class ForgottenPassword(APITestCase):
    def setUp(self):

        User.objects.create_user(
            username="someone", email="someone@random.com", password="1234"
        )

    @mock.patch("api_alpha.views.build_reset_password_email")
    def test_full_process(self, mock_build_email):

        # ##################
        # PART 1: The user can login.

        data = {"username": "someone", "password": "1234"}
        response = self.client.post("/api/alpha/login/", data)

        self.assertEqual(response.status_code, 200)

        # ##################
        # PART 2: The user forgot its password. He makes a password request.

        # We will verify the email is well sent.
        # To do so, we have to mock the email locally
        # from the return value of build_reset_password_email() which is also mocked
        # explanation: https://chatgpt.com/share/67d4203c-b510-800b-8d82-c8ad07b2611c (start from the conversation end, the beginning is a mess)
        mock_email = mock.Mock()
        mock_build_email.return_value = mock_email

        data = {"email": "someone@random.com"}
        response = self.client.post("/api/alpha/auth/reset_password/", data)

        self.assertEqual(response.status_code, 204)

        # Check the email was built and sent
        mock_build_email.assert_called_once()
        mock_email.send.assert_called_once()

        # ##################
        # PART 3: The user is on the frontend and send the new password

        data = {"password": "new_password", "confirm_password": "new_password"}

        # We need the token to rebuild the url
        user = User.objects.get(email="someone@random.com")
        token = default_token_generator.make_token(user)
        user_id_b64 = get_user_id_b64(user)

        response = self.client.patch(
            f"/api/alpha/auth/change_password/{user_id_b64}/{token}", data
        )

        self.assertEqual(response.status_code, 204)

        # Verify the new password is not logged via rest_framework_tracking
        logs = APIRequestLog.objects.filter(
            path__startswith="/api/alpha/auth/change_password/"
        )

        self.assertEqual(len(logs), 0)

        # ##################
        # PART 4: The user can login with the new password

        # The new password works
        data = {"username": "someone", "password": "new_password"}
        response = self.client.post("/api/alpha/login/", data)

        self.assertEqual(response.status_code, 200)

        # The old password does not work
        data = {"username": "someone", "password": "1234"}
        response = self.client.post("/api/alpha/login/", data)

        self.assertEqual(response.status_code, 400)

    def test_trigger_process_wrong_email(self):
        data = {"email": "no_in_db@nowhere.com"}
        response = self.client.post("/api/alpha/auth/reset_password/", data)

        # We still return 204 to avoid leaking information
        self.assertEqual(response.status_code, 204)

    @mock.patch("api_alpha.views.build_reset_password_email")
    def test_trigger_process_email_in_another_case(self, mock_build_email):
        """
        Input: an account with the email "someone@random.com"; reset requested with
        "SomeOne@Random.com".
        Expected: 204, the reset email is built once, for the stored address
        "someone@random.com", and sent.
        """
        mock_email = mock.Mock()
        mock_build_email.return_value = mock_email

        data = {"email": "SomeOne@Random.com"}
        response = self.client.post("/api/alpha/auth/reset_password/", data)

        self.assertEqual(response.status_code, 204)
        mock_build_email.assert_called_once()
        self.assertEqual(mock_build_email.call_args.args[2], "someone@random.com")
        mock_email.send.assert_called_once()

    def test_trigger_process_no_email(self):
        data = {}
        response = self.client.post("/api/alpha/auth/reset_password/", data)

        self.assertEqual(response.status_code, 400)

    def test_change_password_wrong_id(self):

        # Get the right token
        user = User.objects.get(email="someone@random.com")
        real_token = default_token_generator.make_token(user)

        # But send the wrong id (MDk4NzY1 does not exist)
        data = {"password": "new_password", "confirm_password": "new_password"}
        response = self.client.patch(
            f"/api/alpha/auth/change_password/MDk4NzY1/{real_token}", data
        )

        # The response should be a 404
        self.assertEqual(response.status_code, 404)
        # The response should be empty (we don't want to explain why it failed)
        self.assertEqual(response.content, b"")

        # But the password should not have changed
        data = {"username": "someone", "password": "1234"}
        response = self.client.post("/api/alpha/login/", data)

        self.assertEqual(response.status_code, 200)

    def test_change_password_wrong_token(self):

        # Get the wrong token
        fake_token = "fake_token"

        # But send the right user b64 user id
        user = User.objects.get(email="someone@random.com")
        user_id_b64 = get_user_id_b64(user)

        # But send the right user b64 user id
        data = {"password": "new_password", "confirm_password": "new_password"}
        response = self.client.patch(
            f"/api/alpha/auth/change_password/{user_id_b64}/{fake_token}", data
        )

        # The response should be a 404
        self.assertEqual(response.status_code, 404)
        # The response should be empty (we don't want to explain why it failed)
        self.assertEqual(response.content, b"")

        # But the password should not have changed
        data = {"username": "someone", "password": "1234"}
        response = self.client.post("/api/alpha/login/", data)

        self.assertEqual(response.status_code, 200)

    def test_choose_weak_password(self):

        # Get the token and the user id
        user = User.objects.get(email="someone@random.com")
        token = default_token_generator.make_token(user)
        user_id_b64 = get_user_id_b64(user)

        data = {"password": "1111", "confirm_password": "1111"}

        response = self.client.patch(
            f"/api/alpha/auth/change_password/{user_id_b64}/{token}", data
        )

        self.assertEqual(response.status_code, 400)

    def test_different_passwords(self):

        # Get the token and the user id
        user = User.objects.get(email="someone@random.com")
        token = default_token_generator.make_token(user)
        user_id_b64 = get_user_id_b64(user)

        data = {
            "password": "STRONG_ozuhef875$",
            "confirm_password": "STRONG_DIFFERENT_ozuhef875$",
        }

        response = self.client.patch(
            f"/api/alpha/auth/change_password/{user_id_b64}/{token}", data
        )

        self.assertEqual(response.status_code, 400)

    def test_malformed_b64_user_id(self):

        user = User.objects.get(email="someone@random.com")
        token = default_token_generator.make_token(user)
        malformed_user_id_b64 = "WRONG_ID"

        data = {
            "password": "STRONG_ozuhef875$",
            "confirm_password": "STRONG_ozuhef875$",
        }

        response = self.client.patch(
            f"/api/alpha/auth/change_password/{malformed_user_id_b64}/{token}", data
        )

        self.assertEqual(response.status_code, 404)

    def test_b64_utils(self):

        # User id to b64
        encoded_id = _int_to_b64(42)
        self.assertEqual(encoded_id, "NDI=")

        # B64 to user id
        decoded_id = _b64_to_int("NDI=")
        self.assertEqual(decoded_id, 42)


class ForgottenPasswordThrottling(APITestCase):
    def test_throttling(self):

        code_429 = 0
        code_404 = 0

        # The throttling counter use Django cache.
        # Other auth tests (above) request "/api/alpha/auth/change_password/" which count in the throttling
        # We have to reset the cache to avoid the throttling to be already full
        cache.clear()

        for _ in range(15):

            data = {
                "password": "STRONG_zoeihfiuezhf77iuzgef$",
                "confirm_password": "STRONG_zoeihfiuezhf77iuzgef$",
            }
            random_token = generate(size=10)

            wrong_user_id = _int_to_b64(42)

            response = self.client.patch(
                f"/api/alpha/auth/change_password/{wrong_user_id}/{random_token}", data
            )

            if response.status_code == 429:
                code_429 += 1
            elif response.status_code == 404:
                code_404 += 1

        self.assertEqual(code_429, 5)
        self.assertEqual(code_404, 10)


class ContainerLogsTest(APITestCase):
    """What the console handler writes: neither the e-mail nor its base64 form."""

    def setUp(self):
        self.user = ContributorUserFactory(
            username="logged", email="logged@example.test"
        )
        _, self.session_id = AuthToken.objects.create(user=self.user)
        self.email_b64 = base64.b64encode(self.user.email.encode()).decode()
        self.console = capture_console(self)

    def _logs_without_email(self) -> str:
        logs = self.console.getvalue()
        self.assertNotIn(self.user.email, logs)
        self.assertNotIn(self.email_b64.rstrip("="), logs)
        return logs

    def _get_my_sandbox_keys(self):
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.session_id}")
        return self.client.get("/api/alpha/auth/users/me/sandbox_api_keys/")

    @override_settings(HAS_SANDBOX=True, SANDBOX_URL="https://sandbox.example.test")
    def test_sandbox_errors(self):
        """
        Input: a user asks for their sandbox keys, the sandbox answers 500, then
        404 no_sandbox_account.
        Expected: 502 then 404, both log messages name the user by id.
        """
        for status, expected in ((500, 502), (404, 404)):
            answer = requests.Response()
            answer.status_code = status
            answer._content = b'{"error": "no_sandbox_account"}'
            with mock.patch(
                "api_alpha.utils.sandbox_client.requests.request", return_value=answer
            ):
                self.assertEqual(self._get_my_sandbox_keys().status_code, expected)

        logs = self._logs_without_email()
        self.assertIn(f"Sandbox API key call failed for user {self.user.pk}\n", logs)
        self.assertIn(f"User {self.user.pk} has no sandbox account", logs)

    @override_settings(HAS_SANDBOX=True, SANDBOX_URL="http://127.0.0.1:9")
    def test_sandbox_unreachable(self):
        """
        Input: a user asks for their sandbox keys, nothing listens at the
        sandbox's address.
        Expected: 502, and a traceback where the sandbox URL is masked.
        """
        self.assertEqual(self._get_my_sandbox_keys().status_code, 502)

        logs = self._logs_without_email()
        self.assertIn("ConnectionError", logs)
        self.assertIn("auth/users/[Filtered]", logs)

    def test_calls_received_by_the_sandbox(self):
        """
        Input: the keys of an account are requested outside the sandbox, then on
        it, then once the account is deleted.
        Expected: 404, 200, 404. The e-mail is masked in the request lines and
        in Django's "Not Found" lines.
        """
        url = f"/api/alpha/{_api_keys_path(self.user.email)}"

        self.assertEqual(self.client.get(url).status_code, 404)
        with self.settings(ENVIRONMENT="sandbox", SANDBOX_SECRET_TOKEN="right_token"):
            self.client.credentials(HTTP_AUTHORIZATION="Bearer right_token")
            self.assertEqual(self.client.get(url).status_code, 200)
            User.objects.filter(pk=self.user.pk).delete()
            self.assertEqual(self.client.get(url).status_code, 404)

        logs = self._logs_without_email()
        self.assertEqual(logs.count("GET /api/alpha/auth/users/[Filtered]"), 3)
        self.assertEqual(logs.count("Not Found: /api/alpha/auth/users/[Filtered]"), 2)

    def test_duplicate_email(self):
        """
        Input: a second account with the same e-mail, the Postgres error being
        logged.
        Expected: the constraint is named, the e-mail Postgres quotes is masked.
        """
        try:
            with transaction.atomic():
                User.objects.create_user("other", self.user.email, "x")
        except IntegrityError:
            logging.getLogger("rnb.test").exception("insert failed")

        self.assertIn("unique_user_email", self._logs_without_email())

    def test_pro_connect_callback(self):
        """
        Input: the return from ProConnect, with a code and an invalid state.
        Expected: both values are masked, the rest of the URL is readable.
        """
        self.client.get(
            "/api/alpha/auth/pro_connect/callback/?code=canarycode&state=canarystate&page=2"
        )

        self.assertIn(
            "/callback/?code=[Filtered]&state=[Filtered]&page=2\n",
            self.console.getvalue(),
        )

    def test_other_lines_are_unchanged(self):
        """
        Input: a request whose URL holds no personal data.
        Expected: its path and query string are logged as sent.
        """
        self.client.get("/api/alpha/auth/users/me/api_keys/?page=2")

        self.assertIn(
            "GET /api/alpha/auth/users/me/api_keys/?page=2\n", self.console.getvalue()
        )
