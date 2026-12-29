from base64 import b32decode
from unittest import mock
from urllib.parse import quote

from batid.services.mfa import MFAChange
from batid.tests.factories.users import create_api_key_for
from batid.tests.helpers import assert_notified, current_code, wrong_code
from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django_otp.plugins.otp_static.models import StaticDevice, StaticToken
from django_otp.plugins.otp_totp.models import TOTPDevice
from knox.models import AuthToken
from rest_framework.test import APITestCase

from app.mfa_enforcement import MFAEnforcement

PASSWORD = "Str0ng-Passw0rd-9x!"


@override_settings(MFA_ENFORCEMENT=MFAEnforcement.OPTIONAL)
class MFAEnrollmentTest(APITestCase):
    def setUp(self):
        # ScopedRateThrottle counts through the default cache: start from scratch.
        cache.clear()
        self.user = User.objects.create_user(
            username="jdupont", email="jdupont@exemple.fr", password=PASSWORD
        )

    def setup_app(self, password=PASSWORD):
        return self.client.post(
            "/api/alpha/auth/mfa/setup/",
            {"username": "jdupont", "password": password},
            format="json",
        )

    def confirm(self, *, otp, password=PASSWORD):
        return self.client.post(
            "/api/alpha/auth/mfa/confirm/",
            {"username": "jdupont", "password": password, "otp": otp},
            format="json",
        )

    def login(self, **extra):
        return self.client.post(
            "/api/alpha/login/",
            {"username": "jdupont", "password": PASSWORD, **extra},
            format="json",
        )

    def pending_device(self) -> TOTPDevice:
        return TOTPDevice.objects.get(user=self.user, confirmed=False)

    def test_setup(self):
        """Setup with valid credentials: 200 with an otpauth URI carrying the issuer,
        the base32 secret of the new unconfirmed device and an SVG QR code."""
        response = self.setup_app()

        self.assertEqual(response.status_code, 200)
        body = response.json()
        device = self.pending_device()
        self.assertTrue(body["otpauth_uri"].startswith("otpauth://totp/"))
        self.assertIn(f"issuer={quote(settings.OTP_TOTP_ISSUER)}", body["otpauth_uri"])
        self.assertEqual(b32decode(body["secret"]), device.bin_key)
        self.assertIn("<svg", body["qr_code_svg"])

    def test_setup_twice_replaces_the_pending_app(self):
        """Setup called twice: still one unconfirmed device, with a new key."""
        first_secret = self.setup_app().json()["secret"]
        second_secret = self.setup_app().json()["secret"]

        self.assertNotEqual(first_secret, second_secret)
        self.assertEqual(TOTPDevice.objects.filter(user=self.user).count(), 1)
        self.assertEqual(b32decode(second_secret), self.pending_device().bin_key)

    def test_refused_when_an_app_is_confirmed(self):
        """User with a confirmed app: setup and confirm answer 409
        mfa_already_configured and the device is left as is."""
        device = TOTPDevice.objects.create(user=self.user, name="app", confirmed=True)

        setup_response = self.setup_app()
        confirm_response = self.confirm(otp=current_code(device))

        for response in (setup_response, confirm_response):
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["error"], "mfa_already_configured")
        self.assertEqual(list(TOTPDevice.objects.filter(user=self.user)), [device])

    def test_setup_and_confirm_lock_the_user_first(self):
        """Setup, then confirm with the current code: each one locks the user row
        (SELECT ... FOR UPDATE on auth_user) before reading the user's apps, so a
        setup and a confirm of the same user run one after the other and a setup
        never answers 200 for an app being confirmed."""
        with CaptureQueriesContext(connection) as setup_queries:
            self.assertEqual(self.setup_app().status_code, 200)
        code = current_code(self.pending_device())
        with CaptureQueriesContext(connection) as confirm_queries:
            self.assertEqual(self.confirm(otp=code).status_code, 200)

        for queries in (setup_queries, confirm_queries):
            sqls = [query["sql"] for query in queries.captured_queries]
            user_locks = [
                i
                for i, sql in enumerate(sqls)
                if 'FROM "auth_user"' in sql and "FOR UPDATE" in sql
            ]
            device_reads = [
                i for i, sql in enumerate(sqls) if '"otp_totp_totpdevice"' in sql
            ]
            self.assertTrue(user_locks)
            self.assertLess(user_locks[0], device_reads[0])

    def test_wrong_password(self):
        """Wrong password on setup and confirm: 400 non_field_errors, nothing created."""
        for response in (
            self.setup_app(password="wrong"),
            self.confirm(otp="123456", password="wrong"),
        ):
            self.assertEqual(response.status_code, 400)
            self.assertIn("non_field_errors", response.json())
        self.assertFalse(TOTPDevice.objects.filter(user=self.user).exists())

    def test_confirm_without_setup(self):
        """Confirm before any setup: 400 mfa_setup_not_started."""
        response = self.confirm(otp="123456")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "mfa_setup_not_started")

    def test_confirm_when_the_app_vanishes(self):
        """Setup, then confirm while the pending app is deleted between the code check
        and the confirmation (verify_token mocked to delete it and accept): 400
        mfa_setup_not_started, no app and no backup codes left."""
        self.setup_app()

        def delete_and_accept(user, persistent_id, token):
            TOTPDevice.objects.filter(user=user).delete()
            return True

        with mock.patch("django_otp.verify_token", side_effect=delete_and_accept):
            response = self.confirm(otp="123456")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "mfa_setup_not_started")
        self.assertFalse(TOTPDevice.objects.filter(user=self.user).exists())
        self.assertFalse(StaticDevice.objects.filter(user=self.user).exists())

    def test_confirm_wrong_code(self):
        """Setup, confirm with a wrong code, then with the current code at the same
        instant: the wrong code gets 401 mfa_invalid and leaves one throttling
        failure on the pending device, so the right code is refused too (401
        mfa_invalid, 1 s delay) and the device stays unconfirmed."""
        self.setup_app()
        start = timezone.now()

        # Fixed clock: the time a confirm takes must not eat into the delay under test.
        with mock.patch("django.utils.timezone.now", return_value=start):
            response = self.confirm(otp=wrong_code(self.pending_device()))

            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.json()["error"], "mfa_invalid")
            self.assertEqual(self.pending_device().throttling_failure_count, 1)

            response = self.confirm(otp=current_code(self.pending_device()))

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"], "mfa_invalid")
        self.assertFalse(self.pending_device().confirmed)

    def test_confirm_takes_the_latest_pending_app(self):
        """Two unconfirmed devices, as left by two concurrent setups, confirm with the
        code of the latest one: 200; the latest one is confirmed, the older one is not.
        """
        older = TOTPDevice.objects.create(user=self.user, name="app", confirmed=False)
        latest = TOTPDevice.objects.create(user=self.user, name="app", confirmed=False)

        response = self.confirm(otp=current_code(latest))

        self.assertEqual(response.status_code, 200)
        latest.refresh_from_db()
        older.refresh_from_db()
        self.assertTrue(latest.confirmed)
        self.assertFalse(older.confirmed)

    def exchange(self, code):
        return self.client.post(
            "/api/alpha/auth/pro_connect/exchange/", {"code": code}, format="json"
        )

    def test_confirm_valid_code(self):
        """Confirm with the current code: 200 with a one-time login code and 10
        distinct backup codes, no API token; the app is confirmed, an older static
        device is replaced by one holding these 10 codes, and /login/ now asks for a
        code."""
        old_backup = StaticDevice.objects.create(user=self.user, name="old")
        self.setup_app()

        response = self.confirm(otp=current_code(self.pending_device()))

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(set(body), {"login_code", "backup_codes"})
        self.assertEqual(len(set(body["backup_codes"])), 10)
        self.assertTrue(TOTPDevice.objects.get(user=self.user).confirmed)
        self.assertFalse(StaticDevice.objects.filter(pk=old_backup.pk).exists())
        backup_device = StaticDevice.objects.get(user=self.user)
        self.assertEqual(
            set(
                StaticToken.objects.filter(device=backup_device).values_list(
                    "token", flat=True
                )
            ),
            set(body["backup_codes"]),
        )

        login_response = self.login()
        self.assertEqual(login_response.status_code, 401)
        self.assertEqual(login_response.json()["error"], "mfa_required")

    def test_confirm_notifies_the_owner(self):
        """Confirm with a wrong code, then with the current code: nothing queued for
        the refusal, one notification queued after commit for the success, for the
        owner, as an app activation, with the time of the confirmation."""
        self.setup_app()
        device = self.pending_device()

        with mock.patch("batid.tasks.send_mfa_change_notification.delay") as notify:
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.confirm(otp=wrong_code(device)).status_code, 401)
            notify.assert_not_called()

            # The refusal delays the next attempt: lift the delay.
            device.refresh_from_db()
            device.throttle_reset()
            before = timezone.now()
            with self.captureOnCommitCallbacks(execute=True):
                response = self.confirm(otp=current_code(device))

        self.assertEqual(response.status_code, 200)
        assert_notified(
            test=self,
            notify=notify,
            user=self.user,
            change=MFAChange.APP_ACTIVATED,
            between=(before, timezone.now()),
        )

    def test_confirm_login_code_opens_one_session(self):
        """Login code returned by confirm, exchanged twice: the first exchange
        answers 200 with a new session id that authenticates, the second 400
        invalid_code."""
        self.setup_app()
        code = self.confirm(otp=current_code(self.pending_device())).json()[
            "login_code"
        ]

        first = self.exchange(code)
        second = self.exchange(code)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(self.status_code(first.json()["token"]), 200)
        self.assertEqual(first.json()["username"], "jdupont")
        self.assertEqual(second.status_code, 400)
        self.assertEqual(second.json()["error"], "invalid_code")

    def test_confirm_login_code_lasts_ten_minutes(self):
        """Confirm with the current code: the login code is stored for 600 s, long
        enough to save the backup codes before opening the session."""
        self.setup_app()

        with mock.patch.object(cache, "set", wraps=cache.set) as cache_set:
            code = self.confirm(otp=current_code(self.pending_device())).json()[
                "login_code"
            ]

        cache_set.assert_any_call(
            f"site_login_code:{code}",
            (self.user.pk, self.user.get_session_auth_hash()),
            timeout=600,
        )

    def status_code(self, credential: str) -> int:
        """Status of an authenticated call made with this session id or API key."""
        return self.client.get(
            "/api/alpha/auth/mfa/status/", HTTP_AUTHORIZATION=f"Token {credential}"
        ).status_code

    def test_confirm_closes_the_sessions_and_keeps_the_keys(self):
        """
        Input: a session opened with the password alone and an API key, then the
        app is confirmed (200).
        Expected: the session gets 401, the API key still gets 200.
        """
        _, session_id = AuthToken.objects.create(user=self.user)
        api_key = create_api_key_for(self.user)
        self.setup_app()

        response = self.confirm(otp=current_code(self.pending_device()))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.status_code(session_id), 401)
        self.assertEqual(self.status_code(api_key), 200)

    def test_refused_confirm_keeps_the_sessions(self):
        """Confirm with a wrong code: 401 and the existing session still works."""
        _, session_id = AuthToken.objects.create(user=self.user)
        self.setup_app()

        response = self.confirm(otp=wrong_code(self.pending_device()))

        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.status_code(session_id), 200)

    def test_confirm_code_with_spaces(self):
        """Setup, then confirm with the current code split by spaces and wrapped in
        whitespace, as copied from an app (" 123 456\t"): 200, the device is
        confirmed."""
        self.setup_app()
        code = current_code(self.pending_device())

        response = self.confirm(otp=f" {code[:3]} {code[3:]}\t")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(TOTPDevice.objects.get(user=self.user).confirmed)

    def test_confirm_without_otp(self):
        """Setup, then confirm with no otp field: 401 mfa_invalid, one throttling
        failure recorded and the device stays unconfirmed."""
        self.setup_app()

        response = self.client.post(
            "/api/alpha/auth/mfa/confirm/",
            {"username": "jdupont", "password": PASSWORD},
            format="json",
        )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"], "mfa_invalid")
        device = self.pending_device()
        self.assertFalse(device.confirmed)
        self.assertEqual(device.throttling_failure_count, 1)

    def test_pending_app_does_not_count_at_login(self):
        """OPTIONAL, setup without confirm: /login/ with no otp and with the current
        code of the pending app both answer 200 with mfa_setup_suggested; the code
        is ignored and the device stays unconfirmed."""
        self.setup_app()

        for extra in ({}, {"otp": current_code(self.pending_device())}):
            response = self.login(**extra)

            self.assertEqual(response.status_code, 200)
            self.assertIs(response.json()["mfa_setup_suggested"], True)
        self.assertFalse(self.pending_device().confirmed)

    @override_settings(MFA_ENFORCEMENT=MFAEnforcement.REQUIRED)
    def test_pending_app_does_not_count_at_login_when_required(self):
        """REQUIRED, setup without confirm: /login/ with no otp and with the current
        code of the pending app both answer 401 mfa_setup_required, no token."""
        self.setup_app()

        for extra in ({}, {"otp": current_code(self.pending_device())}):
            response = self.login(**extra)

            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.json()["error"], "mfa_setup_required")
            self.assertNotIn("token", response.json())

    @override_settings(MFA_ENFORCEMENT=MFAEnforcement.REQUIRED)
    def test_enrollment_journey_when_required(self):
        """REQUIRED, user without app: /login/ answers 401 mfa_setup_required; setup
        then confirm with the first code answer 200 with a login code and 10 backup
        codes; the login code opens a session; /login/ with one of these backup
        codes then answers 200 with another session, and no mfa_setup_suggested
        key."""
        response = self.login()
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"], "mfa_setup_required")

        self.assertEqual(self.setup_app().status_code, 200)
        response = self.confirm(otp=current_code(self.pending_device()))
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(len(body["backup_codes"]), 10)

        session_id = self.exchange(body["login_code"]).json()["token"]

        response = self.login(otp=body["backup_codes"][0])

        self.assertEqual(response.status_code, 200)
        self.assertTrue(session_id.startswith("session_"))
        self.assertTrue(response.json()["token"].startswith("session_"))
        self.assertNotEqual(response.json()["token"], session_id)
        self.assertNotIn("mfa_setup_suggested", response.json())

    @override_settings(MFA_ENFORCEMENT=MFAEnforcement.OFF)
    def test_enrollment_available_when_off(self):
        """OFF: setup then confirm with the current code both answer 200."""
        self.assertEqual(self.setup_app().status_code, 200)

        response = self.confirm(otp=current_code(self.pending_device()))

        self.assertEqual(response.status_code, 200)


class MFAStatusTest(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="jdupont", email="jdupont@exemple.fr", password=PASSWORD
        )
        self.api_key = create_api_key_for(self.user)

    def status(self):
        return self.client.get(
            "/api/alpha/auth/mfa/status/",
            HTTP_AUTHORIZATION=f"Token {self.api_key}",
        )

    def test_configured_with_a_confirmed_app(self):
        """User with a password and a confirmed app, GET with its token: 200, both
        `configured` and `has_password` true."""
        TOTPDevice.objects.create(user=self.user, name="app", confirmed=True)

        response = self.status()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"configured": True, "has_password": True})

    def test_not_configured_without_a_confirmed_app(self):
        """User with a password, a pending app and a backup-code device, no confirmed
        app, GET with its token: 200, `configured` false and `has_password` true."""
        TOTPDevice.objects.create(user=self.user, name="app", confirmed=False)
        StaticDevice.objects.create(user=self.user, name="backup")

        response = self.status()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"configured": False, "has_password": True})

    def test_account_without_a_password(self):
        """User without a usable password, like an account created by Pro Connect,
        GET with its token: 200, `configured` and `has_password` false."""
        self.user.set_unusable_password()
        self.user.save()

        response = self.status()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"configured": False, "has_password": False})
