import json
from datetime import timedelta
from unittest import mock

import requests
from api_alpha.utils.sandbox_client import SandboxClientError, _api_keys_path
from batid.models import ApiKey
from batid.services.api_keys import ApiKeyEnvironment, ApiKeyOrigin, hash_key
from batid.tests.factories.users import UserFactory, create_api_key_for
from django.contrib.auth.models import User
from django.test import override_settings
from django.utils import timezone
from knox.models import AuthToken
from rest_framework.test import APIClient, APITestCase

KEYS_URL = "/api/alpha/auth/users/me/api_keys/"
SANDBOX_KEYS_URL = "/api/alpha/auth/users/me/sandbox_api_keys/"
STATUS_URL = "/api/alpha/auth/mfa/status/"
SANDBOX_SECRET = "right_token"


class ApiKeyTestCase(APITestCase):
    def setUp(self):
        self.user = UserFactory(email="jdupont@exemple.fr")
        _, self.session_id = AuthToken.objects.create(user=self.user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.session_id}")

    def status_with(self, key: str) -> int:
        # A separate client: the credentials set on self.client would win over the header.
        return (
            APIClient().get(STATUS_URL, HTTP_AUTHORIZATION=f"Token {key}").status_code
        )


class MyApiKeysTest(ApiKeyTestCase):
    def create(self, name="Script FME"):
        return self.client.post(KEYS_URL, {"name": name}, format="json")

    def test_create_shows_the_key_once(self):
        """
        Input: POST a key named "  Script FME  ", then list the keys.
        Expected: 201 with the trimmed name and the key, which authenticates and is
        stored as its SHA-256 digest only; the list has no key value.
        """
        response = self.create("  Script FME  ")

        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertEqual(body["name"], "Script FME")
        self.assertIsNone(body["last_used_at"])
        self.assertRegex(body["key"], r"^[0-9a-f]{40}$")
        stored = ApiKey.objects.get(pk=body["id"])
        self.assertEqual(stored.digest, hash_key(body["key"]))
        self.assertEqual(self.status_with(body["key"]), 200)

        listed = self.client.get(KEYS_URL).json()
        self.assertEqual(
            listed,
            [
                {
                    "id": body["id"],
                    "name": "Script FME",
                    "created_at": body["created_at"],
                    "last_used_at": mock.ANY,
                }
            ],
        )

    def test_invalid_names_are_refused(self):
        """
        Input: POST without name, with a blank name, with 101 characters.
        Expected: 400 on the name field each time, no key created.
        """
        for body in ({}, {"name": "   "}, {"name": "x" * 101}):
            with self.subTest(body=body):
                response = self.client.post(KEYS_URL, body, format="json")
                self.assertEqual(response.status_code, 400)
                self.assertIn("name", response.json())
        self.assertFalse(ApiKey.objects.exists())

    def test_several_keys_and_delete_one(self):
        """
        Input: two keys created, then the first one deleted.
        Expected: 204; the first key gets 401 at once, the second still 200, and the
        list holds the second one only.
        """
        first = self.create("Un").json()
        second = self.create("Deux").json()

        response = self.client.delete(f"{KEYS_URL}{first['id']}/")

        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.status_with(first["key"]), 401)
        self.assertEqual(self.status_with(second["key"]), 200)
        self.assertEqual(
            [key["id"] for key in self.client.get(KEYS_URL).json()], [second["id"]]
        )

    def test_keys_of_another_user_are_out_of_reach(self):
        """
        Input: another user's key, listed and deleted by this user.
        Expected: it is not listed, the delete answers 404 and the key still works.
        """
        other_key = create_api_key_for(UserFactory())
        other_id = ApiKey.objects.get(digest=hash_key(other_key)).pk

        listed = self.client.get(KEYS_URL).json()
        response = self.client.delete(f"{KEYS_URL}{other_id}/")

        self.assertEqual(listed, [])
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.status_with(other_key), 200)

    def test_api_key_cannot_manage_keys(self):
        """
        Input: an API key on the list, create and delete routes.
        Expected: 403 each time, no key created nor deleted.
        """
        api_key = create_api_key_for(self.user)
        key_id = ApiKey.objects.get(user=self.user).pk
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {api_key}")

        responses = [
            self.client.get(KEYS_URL),
            self.create(),
            self.client.delete(f"{KEYS_URL}{key_id}/"),
            self.client.get(SANDBOX_KEYS_URL),
        ]

        self.assertEqual([r.status_code for r in responses], [403] * 4)
        self.assertEqual(ApiKey.objects.filter(user=self.user).count(), 1)

    def test_anonymous_is_refused(self):
        """Input: list without credentials. Expected: 401."""
        self.client.credentials()

        self.assertEqual(self.client.get(KEYS_URL).status_code, 401)

    def test_creation_email_is_queued_on_commit(self):
        """
        Input: a key created from the site.
        Expected: one email task queued after commit for the owner, naming the key,
        production and the site as origin.
        """
        with mock.patch(
            "batid.tasks.send_api_key_created_notification.delay"
        ) as notify:
            with self.captureOnCommitCallbacks(execute=True):
                self.create("Script FME")

        notify.assert_called_once_with(
            user_id=self.user.pk,
            key_name="Script FME",
            environment=ApiKeyEnvironment.PRODUCTION,
            origin=ApiKeyOrigin.SITE,
            created_at=mock.ANY,
        )

    def test_last_used_is_recorded_at_most_once_an_hour(self):
        """
        Input: a new key used once, then again 30 minutes later, then 2 hours later.
        Expected: last_used_at is set at the first use, unchanged at the second,
        updated at the third.
        """
        key = create_api_key_for(self.user)
        api_key = ApiKey.objects.get(digest=hash_key(key))
        start = timezone.now()

        with mock.patch("django.utils.timezone.now", return_value=start):
            self.status_with(key)
        api_key.refresh_from_db()
        self.assertEqual(api_key.last_used_at, start)

        with mock.patch(
            "django.utils.timezone.now", return_value=start + timedelta(minutes=30)
        ):
            self.status_with(key)
        api_key.refresh_from_db()
        self.assertEqual(api_key.last_used_at, start)

        later = start + timedelta(hours=2)
        with mock.patch("django.utils.timezone.now", return_value=later):
            self.status_with(key)
        api_key.refresh_from_db()
        self.assertEqual(api_key.last_used_at, later)

    def test_key_of_an_inactive_user_is_refused(self):
        """Input: the key of a deactivated user. Expected: 401."""
        key = create_api_key_for(self.user)
        User.objects.filter(pk=self.user.pk).update(is_active=False)

        self.assertEqual(self.status_with(key), 401)

    def test_account_without_group_still_cannot_edit_a_building(self):
        """Input: key of an account in no group patches a building. Expected: 403."""
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Token {create_api_key_for(self.user)}"
        )

        response = self.client.patch(
            "/api/alpha/buildings/AAAABBBBCCCC/",
            data=json.dumps({"is_active": False, "comment": "x"}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 403)


@override_settings(HAS_SANDBOX=True)
class MySandboxApiKeysTest(ApiKeyTestCase):
    """Production relays the sandbox keys with SandboxClient (mocked here)."""

    @mock.patch("api_alpha.utils.sandbox_client.SandboxClient.list_api_keys")
    def test_list(self, list_keys):
        """Input: the sandbox lists one key. Expected: 200 with that list, asked
        with the user's email."""
        sandbox_keys = [
            {"id": 3, "name": "Test", "created_at": "x", "last_used_at": None}
        ]
        list_keys.return_value = sandbox_keys

        response = self.client.get(SANDBOX_KEYS_URL)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), sandbox_keys)
        list_keys.assert_called_once_with("jdupont@exemple.fr")

    @mock.patch("api_alpha.utils.sandbox_client.SandboxClient.create_api_key")
    def test_create_emails_from_production(self, create_key):
        """
        Input: a sandbox key created through production.
        Expected: 201 with the sandbox answer; production queues the email naming
        the sandbox.
        """
        created = {"id": 3, "name": "Test", "key": "k" * 40}
        create_key.return_value = created

        with mock.patch(
            "batid.tasks.send_api_key_created_notification.delay"
        ) as notify:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    SANDBOX_KEYS_URL, {"name": "Test"}, format="json"
                )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json(), created)
        create_key.assert_called_once_with("jdupont@exemple.fr", "Test")
        self.assertEqual(
            notify.call_args.kwargs["environment"], ApiKeyEnvironment.SANDBOX
        )

    @mock.patch("api_alpha.utils.sandbox_client.SandboxClient.delete_api_key")
    def test_delete(self, delete_key):
        """Input: delete of sandbox key 3. Expected: 204, relayed with the email."""
        response = self.client.delete(f"{SANDBOX_KEYS_URL}3/")

        self.assertEqual(response.status_code, 204)
        delete_key.assert_called_once_with("jdupont@exemple.fr", 3)

    @mock.patch("api_alpha.endpoints.auth.api_keys.sentry_sdk.capture_message")
    @mock.patch("api_alpha.utils.sandbox_client.SandboxClient.list_api_keys")
    def test_missing_sandbox_account(self, list_keys, capture):
        """
        Input: the sandbox answers 404 no_sandbox_account.
        Expected: 404 {"error": "no_sandbox_account"}, reported as a warning.
        """
        list_keys.side_effect = SandboxClientError(
            "x", status_code=404, body='{"error": "no_sandbox_account"}'
        )

        response = self.client.get(SANDBOX_KEYS_URL)

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"error": "no_sandbox_account"})
        self.assertEqual(capture.call_args.kwargs["level"], "warning")

    @mock.patch("api_alpha.endpoints.auth.api_keys.sentry_sdk.capture_exception")
    @mock.patch("api_alpha.utils.sandbox_client.SandboxClient.list_api_keys")
    def test_sandbox_failure(self, list_keys, capture):
        """Input: the sandbox answers 500. Expected: 502, reported as an exception."""
        error = SandboxClientError("boom", status_code=500, body="server error")
        list_keys.side_effect = error

        response = self.client.get(SANDBOX_KEYS_URL)

        self.assertEqual(response.status_code, 502)
        capture.assert_called_once_with(error)

    @override_settings(SANDBOX_URL="http://sandbox.test")
    @mock.patch("api_alpha.endpoints.auth.api_keys.sentry_sdk.capture_exception")
    @mock.patch("api_alpha.utils.sandbox_client.requests.request")
    def test_sandbox_unreachable(self, request, capture):
        """
        Input: the sandbox refuses the connection, then times out (list, create, delete).
        Expected: 502 each time, reported as an exception; every call has a 10 s timeout.
        """
        for error in (requests.ConnectionError("refused"), requests.Timeout("frozen")):
            request.reset_mock()
            capture.reset_mock()
            request.side_effect = error

            responses = [
                self.client.get(SANDBOX_KEYS_URL),
                self.client.post(SANDBOX_KEYS_URL, {"name": "Script"}, format="json"),
                self.client.delete(f"{SANDBOX_KEYS_URL}1/"),
            ]

            self.assertEqual([r.status_code for r in responses], [502, 502, 502])
            self.assertEqual(capture.call_count, 3)
            for call in request.call_args_list:
                self.assertEqual(call.kwargs["timeout"], 10)

    @override_settings(HAS_SANDBOX=False)
    def test_no_sandbox(self):
        """Input: production without sandbox. Expected: 404."""
        self.assertEqual(self.client.get(SANDBOX_KEYS_URL).status_code, 404)


def _sandbox_url(email: str) -> str:
    # Built like production's client builds it
    return f"/api/alpha/{_api_keys_path(email)}"


@override_settings(ENVIRONMENT="sandbox", SANDBOX_SECRET_TOKEN=SANDBOX_SECRET)
class SandboxUserApiKeysTest(APITestCase):
    """Routes of the sandbox called by production with the shared secret."""

    def setUp(self):
        self.user = UserFactory(email="mirrored@example.test")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {SANDBOX_SECRET}")

    def test_create_list_delete(self):
        """
        Input: create a key for the account found by email in another case, list,
        then delete it.
        Expected: 201 with the key and no email queued, 200 listing it without the
        key, 204, then an empty list.
        """
        url = _sandbox_url("Mirrored@Example.test")

        with mock.patch(
            "batid.tasks.send_api_key_created_notification.delay"
        ) as notify:
            with self.captureOnCommitCallbacks(execute=True):
                created = self.client.post(url, {"name": "Test"}, format="json")
        listed = self.client.get(url)
        deleted = self.client.delete(f"{url}{created.json()['id']}/")

        self.assertEqual(created.status_code, 201)
        self.assertIn("key", created.json())
        notify.assert_not_called()
        self.assertEqual(listed.status_code, 200)
        self.assertNotIn("key", listed.json()[0])
        self.assertEqual(deleted.status_code, 204)
        self.assertEqual(self.client.get(url).json(), [])

    def test_email_whose_base64_holds_a_slash(self):
        """
        Input: an account whose email, aa?@example.fr, gives a "/" in standard
        base64; its keys listed.
        Expected: 200 with its key.
        """
        user = UserFactory(email="aa?@example.fr")
        create_api_key_for(user)

        response = self.client.get(_sandbox_url(user.email))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)

    def test_unknown_account(self):
        """Input: an email the sandbox does not know. Expected: 404
        no_sandbox_account."""
        response = self.client.get(_sandbox_url("never-mirrored@example.test"))

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"error": "no_sandbox_account"})

    def test_unknown_key(self):
        """Input: delete of a key id the account does not have. Expected: plain 404."""
        response = self.client.delete(f"{_sandbox_url(self.user.email)}999/")

        self.assertEqual(response.status_code, 404)
        self.assertNotIn("error", response.json())

    def test_refused_without_the_secret(self):
        """Input: wrong secret, then no secret. Expected: 401 both times."""
        self.client.credentials(HTTP_AUTHORIZATION="Bearer wrong")
        self.assertEqual(
            self.client.get(_sandbox_url(self.user.email)).status_code, 401
        )
        self.client.credentials()
        self.assertEqual(
            self.client.get(_sandbox_url(self.user.email)).status_code, 401
        )

    @override_settings(ENVIRONMENT="production")
    def test_refused_outside_the_sandbox(self):
        """Input: the right secret in production. Expected: 404."""
        self.assertEqual(
            self.client.get(_sandbox_url(self.user.email)).status_code, 404
        )
