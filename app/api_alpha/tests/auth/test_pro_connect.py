import json
import secrets
from datetime import timedelta
from unittest import mock
from urllib.parse import parse_qs, urlparse

from api_alpha.endpoints.auth.pro_connect import issue_login_code
from batid.models import ApiKey, ProConnectIdentity
from batid.tests.factories.users import ContributorUserFactory, create_api_key_for
from django.core import signing
from django.test import override_settings
from freezegun import freeze_time
from knox.models import AuthToken
from rest_framework.test import APITestCase

FAKE_OIDC_CONFIG = {
    "authorization_endpoint": "https://proconnect.example/authorize",
    "token_endpoint": "https://proconnect.example/token",
    "userinfo_endpoint": "https://proconnect.example/userinfo",
    "end_session_endpoint": "https://proconnect.example/logout",
    "jwks_uri": "https://proconnect.example/jwks",
}


@override_settings(
    PRO_CONNECT_CLIENT_ID="test-client-id",
    PRO_CONNECT_REDIRECT_URI="http://localhost:8000/api/alpha/auth/pro_connect/callback/",
    PRO_CONNECT_SCOPES="openid email given_name usual_name",
    PRO_CONNECT_ALLOWED_REDIRECT_URIS=["http://localhost:3000"],
)
class AuthorizeTest(APITestCase):
    """GET /authorize/ returns an authorization URL with state containing nonce and redirect_uri."""

    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.get_oidc_config",
        return_value=FAKE_OIDC_CONFIG,
    )
    def test_authorize_returns_authorization_url(self, mock_config):
        response = self.client.get(
            "/api/alpha/auth/pro_connect/authorize/",
            {"redirect_uri": "http://localhost:3000"},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("authorization_url", data)
        self.assertIn("proconnect.example/authorize", data["authorization_url"])
        self.assertIn("state=", data["authorization_url"])

        # Verify state is decodable and contains nonce + redirect_uri
        parsed = urlparse(data["authorization_url"])
        params = parse_qs(parsed.query)
        state = params["state"][0]
        payload = signing.loads(state, salt="pro_connect", max_age=300)
        self.assertIn("nonce", payload)
        self.assertIn("redirect_uri", payload)
        self.assertEqual(payload["redirect_uri"], "http://localhost:3000")

    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.get_oidc_config",
        return_value=FAKE_OIDC_CONFIG,
    )
    def test_authorize_rejects_invalid_redirect_uri(self, mock_config):
        """Authorize rejects redirect_uri not in allowlist → 400."""
        response = self.client.get(
            "/api/alpha/auth/pro_connect/authorize/",
            {"redirect_uri": "https://evil.com"},
        )
        self.assertEqual(response.status_code, 400)

    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.get_oidc_config",
        return_value=FAKE_OIDC_CONFIG,
    )
    def test_authorize_rejects_missing_redirect_uri(self, mock_config):
        """Authorize rejects missing redirect_uri → 400."""
        response = self.client.get("/api/alpha/auth/pro_connect/authorize/")
        self.assertEqual(response.status_code, 400)

    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.get_oidc_config",
        return_value=FAKE_OIDC_CONFIG,
    )
    @override_settings(
        PRO_CONNECT_ALLOWED_REDIRECT_URIS=[
            "http://localhost:3000/auth/proconnect/callback"
        ]
    )
    def test_authorize_accepts_redirect_uri_with_query_params(self, mock_config):
        """Input: redirect_uri with an embedded ?redirect= query param whose base path is in the allowlist.
        Expected: 200 and the full redirect_uri (including the query param) is stored in the state.
        """
        full_redirect_uri = "http://localhost:3000/auth/proconnect/callback?redirect=http%3A%2F%2Flocalhost%3A3000%2Fcas"
        response = self.client.get(
            "/api/alpha/auth/pro_connect/authorize/",
            {"redirect_uri": full_redirect_uri},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        parsed = urlparse(data["authorization_url"])
        params = parse_qs(parsed.query)
        state = params["state"][0]
        payload = signing.loads(state, salt="pro_connect", max_age=300)
        self.assertEqual(payload["redirect_uri"], full_redirect_uri)

    def _authorize_params(self):
        response = self.client.get(
            "/api/alpha/auth/pro_connect/authorize/",
            {"redirect_uri": "http://localhost:3000"},
        )
        self.assertEqual(response.status_code, 200)
        return parse_qs(urlparse(response.json()["authorization_url"]).query)

    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.get_oidc_config",
        return_value=FAKE_OIDC_CONFIG,
    )
    @override_settings(PRO_CONNECT_REQUIRE_MFA=True)
    def test_authorize_requests_mfa_claims_when_enabled(self, mock_config):
        """Input: authorize with PRO_CONNECT_REQUIRE_MFA on.
        Expected: the URL carries a claims param requiring an essential two-factor acr,
        and no acr_values."""
        params = self._authorize_params()

        self.assertEqual(
            json.loads(params["claims"][0]),
            {
                "id_token": {
                    "acr": {
                        "essential": True,
                        "values": ["eidas0-mfa", "eidas1-mfa", "eidas2", "eidas3"],
                    }
                }
            },
        )
        self.assertNotIn("acr_values", params)

    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.get_oidc_config",
        return_value=FAKE_OIDC_CONFIG,
    )
    @override_settings(PRO_CONNECT_REQUIRE_MFA=False)
    def test_authorize_keeps_eidas1_when_mfa_disabled(self, mock_config):
        """Input: authorize with PRO_CONNECT_REQUIRE_MFA off.
        Expected: the URL carries acr_values=eidas1 and no claims param."""
        params = self._authorize_params()

        self.assertEqual(params["acr_values"], ["eidas1"])
        self.assertNotIn("claims", params)


FAKE_JWKS = {"keys": [{"kty": "RSA", "kid": "test-key", "n": "fake", "e": "AQAB"}]}

FAKE_USERINFO = {
    "sub": "pro-connect-sub-123",
    "email": "agent@gouv.fr",
    "given_name": "Marie",
    "usual_name": "Dupont",
    "siret": "13002526500013",
}


def _make_state(redirect_uri="http://localhost:3000", nonce="test-nonce"):
    return signing.dumps(
        {"nonce": nonce, "redirect_uri": redirect_uri},
        salt="pro_connect",
    )


@override_settings(
    PRO_CONNECT_CLIENT_ID="test-client-id",
    PRO_CONNECT_CLIENT_SECRET="test-client-secret",
    PRO_CONNECT_REDIRECT_URI="http://localhost:8000/api/alpha/auth/pro_connect/callback/",
    PRO_CONNECT_SCOPES="openid email given_name usual_name",
    PRO_CONNECT_ALLOWED_REDIRECT_URIS=["http://localhost:3000"],
    CONTRIBUTORS_GROUP_NAME="Contributors",
    FRONTEND_URL="http://localhost:3000",
    PRO_CONNECT_REQUIRE_MFA=False,
)
@mock.patch(
    "batid.services.organization.fetch_siren_data",
    return_value=None,
)
class CallbackTest(APITestCase):
    def _call_callback(self, code="auth-code", state=None):
        if state is None:
            state = _make_state()
        return self.client.get(
            "/api/alpha/auth/pro_connect/callback/",
            {"code": code, "state": state},
        )

    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.fetch_userinfo",
        return_value=FAKE_USERINFO,
    )
    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.verify_id_token",
        return_value={"nonce": "test-nonce"},
    )
    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.exchange_code_for_tokens",
        return_value=("fake-access-token", "fake-id-token"),
    )
    def test_callback_creates_new_user(
        self, mock_exchange, mock_verify, mock_userinfo, mock_siren
    ):
        """Input: callback with unknown sub and email, then the returned code POSTed to /exchange/.
        Expected: User + UserProfile + ProConnectIdentity + Contributors group are created,
        no API key, the redirect carries only a one-time code (no token, user_id,
        username), and the exchange returns the user's id, a new session id and groups.
        """
        from django.contrib.auth.models import Group, User

        Group.objects.get_or_create(name="Contributors")

        response = self._call_callback()

        self.assertEqual(response.status_code, 302)
        self.assertIn("http://localhost:3000", response.url)
        params = parse_qs(urlparse(response.url).query)
        self.assertIn("code", params)
        self.assertNotIn("token", params)
        self.assertNotIn("user_id", params)
        self.assertNotIn("username", params)

        user = User.objects.get(email="agent@gouv.fr")
        self.assertTrue(user.is_active)
        self.assertFalse(user.has_usable_password())
        self.assertEqual(user.first_name, "Marie")
        self.assertEqual(user.last_name, "Dupont")
        self.assertTrue(user.groups.filter(name="Contributors").exists())
        self.assertTrue(hasattr(user, "profile"))
        self.assertTrue(hasattr(user, "pro_connect"))
        self.assertEqual(user.pro_connect.sub, "pro-connect-sub-123")
        self.assertEqual(user.pro_connect.siret, "13002526500013")
        self.assertFalse(ApiKey.objects.filter(user=user).exists())

        exchange = self.client.post(
            "/api/alpha/auth/pro_connect/exchange/",
            {"code": params["code"][0]},
            format="json",
        )
        self.assertEqual(exchange.status_code, 200)
        data = exchange.json()
        self.assertEqual(data["id"], user.id)
        self.assertEqual(data["groups"], ["Contributors"])
        session = AuthToken.objects.get(user=user)
        self.assertTrue(data["token"].startswith("session_"))
        self.assertEqual(session.token_key, data["token"][:15])

    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.fetch_userinfo",
        return_value=FAKE_USERINFO,
    )
    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.verify_id_token",
        return_value={"nonce": "test-nonce"},
    )
    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.exchange_code_for_tokens",
        return_value=("fake-access-token", "fake-id-token"),
    )
    def test_callback_links_existing_user_by_email(
        self, mock_exchange, mock_verify, mock_userinfo, mock_siren
    ):
        """Callback with unknown sub but known email links ProConnectIdentity to existing user."""
        from django.contrib.auth.models import Group, User

        Group.objects.get_or_create(name="Contributors")
        existing_user = User.objects.create_user(
            username="existing",
            email="agent@gouv.fr",
            password="testpass123",
            is_active=True,
        )

        response = self._call_callback()

        self.assertEqual(response.status_code, 302)
        existing_user.refresh_from_db()
        self.assertTrue(hasattr(existing_user, "pro_connect"))
        self.assertEqual(existing_user.pro_connect.sub, "pro-connect-sub-123")
        # User keeps their password
        self.assertTrue(existing_user.has_usable_password())

    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.fetch_userinfo",
        return_value=FAKE_USERINFO,
    )
    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.verify_id_token",
        return_value={"nonce": "test-nonce"},
    )
    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.exchange_code_for_tokens",
        return_value=("fake-access-token", "fake-id-token"),
    )
    def test_callback_links_existing_user_by_email_in_another_case(
        self, mock_exchange, mock_verify, mock_userinfo, mock_siren
    ):
        """
        Input: unknown sub, Pro Connect email "agent@gouv.fr", an existing account
        with the email "Agent@gouv.fr".
        Expected: 302, the Pro Connect identity is linked to that account, still one
        account, its email unchanged.
        """
        from django.contrib.auth.models import Group, User

        Group.objects.get_or_create(name="Contributors")
        existing_user = User.objects.create_user(
            username="existing",
            email="Agent@gouv.fr",
            password="testpass123",
            is_active=True,
        )

        response = self._call_callback()

        self.assertEqual(response.status_code, 302)
        existing_user.refresh_from_db()
        self.assertEqual(existing_user.pro_connect.sub, "pro-connect-sub-123")
        self.assertEqual(existing_user.email, "Agent@gouv.fr")
        self.assertEqual(User.objects.count(), 1)

    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.fetch_userinfo",
        return_value=FAKE_USERINFO,
    )
    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.verify_id_token",
        return_value={"nonce": "test-nonce"},
    )
    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.exchange_code_for_tokens",
        return_value=("fake-access-token", "fake-id-token"),
    )
    def test_callback_links_inactive_account_activates_and_removes_password(
        self, mock_exchange, mock_verify, mock_userinfo, _mock_siren
    ):
        """Callback with unknown sub but known email matching an inactive account:
        links ProConnectIdentity, activates the account, and removes the password."""
        from django.contrib.auth.models import Group, User

        Group.objects.get_or_create(name="Contributors")
        existing_user = User.objects.create_user(
            username="existing",
            email="agent@gouv.fr",
            password="testpass123",
            is_active=False,
        )

        response = self._call_callback()

        self.assertEqual(response.status_code, 302)
        existing_user.refresh_from_db()
        self.assertTrue(hasattr(existing_user, "pro_connect"))
        self.assertEqual(existing_user.pro_connect.sub, "pro-connect-sub-123")
        self.assertTrue(existing_user.is_active)
        self.assertFalse(existing_user.has_usable_password())

    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.fetch_userinfo",
        return_value=FAKE_USERINFO,
    )
    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.verify_id_token",
        return_value={"nonce": "test-nonce"},
    )
    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.exchange_code_for_tokens",
        return_value=("fake-access-token", "fake-id-token"),
    )
    def test_callback_returns_existing_pro_connect_user(
        self, mock_exchange, mock_verify, mock_userinfo, mock_siren
    ):
        """Callback with known sub updates User fields and last_id_token."""
        from django.contrib.auth.models import Group, User

        Group.objects.get_or_create(name="Contributors")
        user = User.objects.create_user(
            username="existing",
            email="agent@gouv.fr",
            password="testpass123",
            first_name="Old",
            last_name="Name",
        )
        ProConnectIdentity.objects.create(
            user=user,
            sub="pro-connect-sub-123",
            last_id_token="old-token",
            siret="00000000000000",
        )

        response = self._call_callback()

        self.assertEqual(response.status_code, 302)
        user.refresh_from_db()
        self.assertEqual(user.first_name, "Marie")
        self.assertEqual(user.last_name, "Dupont")
        self.assertEqual(user.pro_connect.last_id_token, "fake-id-token")
        self.assertEqual(
            user.pro_connect.siret, "13002526500013"
        )  # siret is updated from userinfo

    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.fetch_userinfo",
        return_value=FAKE_USERINFO,
    )
    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.verify_id_token",
        return_value={"nonce": "test-nonce"},
    )
    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.exchange_code_for_tokens",
        return_value=("fake-access-token", "fake-id-token"),
    )
    def test_exchange_updates_last_login(
        self, mock_exchange, mock_verify, mock_userinfo, mock_siren
    ):
        """
        Input: a successful callback, then its login code exchanged.
        Expected: last_login is still empty after the callback, and set after the
        exchange, which opens the session.
        """
        from django.contrib.auth.models import Group, User

        Group.objects.get_or_create(name="Contributors")

        response = self._call_callback()

        user = User.objects.get(email="agent@gouv.fr")
        self.assertIsNone(user.last_login)

        code = parse_qs(urlparse(response["Location"]).query)["code"][0]
        exchange = self.client.post(
            "/api/alpha/auth/pro_connect/exchange/", {"code": code}, format="json"
        )

        self.assertEqual(exchange.status_code, 200)
        user.refresh_from_db()
        self.assertIsNotNone(user.last_login)

    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.fetch_userinfo",
        return_value=FAKE_USERINFO,
    )
    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.verify_id_token",
        return_value={"nonce": "test-nonce"},
    )
    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.exchange_code_for_tokens",
        return_value=("fake-access-token", "fake-id-token"),
    )
    def test_callback_rejects_disabled_user(
        self, mock_exchange, mock_verify, mock_userinfo, mock_siren
    ):
        """Callback for a disabled user (is_active=False) redirects with account_disabled error."""
        from django.contrib.auth.models import User

        user = User.objects.create_user(
            username="disabled", email="agent@gouv.fr", is_active=False
        )
        ProConnectIdentity.objects.create(
            user=user, sub="pro-connect-sub-123", last_id_token="old-token"
        )

        response = self._call_callback()

        self.assertEqual(response.status_code, 302)
        self.assertIn("error=account_disabled", response.url)
        self.assertNotIn("token=", response.url)
        self.assertNotIn("code=", response.url)

    def test_callback_invalid_state(self, mock_siren):
        """Callback with tampered state redirects with error."""
        response = self._call_callback(state="tampered-state")

        self.assertEqual(response.status_code, 302)
        self.assertIn("error=", response.url)

    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.fetch_userinfo",
        return_value={
            "sub": "pro-connect-sub-123",
            "email": "agent@gouv.fr",
            "given_name": "Marie",
            "usual_name": "Dupont",
        },
    )
    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.verify_id_token",
        return_value={"nonce": "test-nonce"},
    )
    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.exchange_code_for_tokens",
        return_value=("fake-access-token", "fake-id-token"),
    )
    def test_callback_without_siret_claim_stores_empty_string(
        self, mock_exchange, mock_verify, mock_userinfo, mock_siren
    ):
        """Input: userinfo with no siret claim. Expected: ProConnectIdentity is still created with siret as empty string (claim is optional)."""
        from django.contrib.auth.models import Group, User

        Group.objects.get_or_create(name="Contributors")

        self._call_callback()

        user = User.objects.get(email="agent@gouv.fr")
        self.assertEqual(user.pro_connect.siret, "")

    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.fetch_userinfo",
        return_value=FAKE_USERINFO,
    )
    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.verify_id_token",
        return_value={"nonce": "test-nonce"},
    )
    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.exchange_code_for_tokens",
        return_value=("fake-access-token", "fake-id-token"),
    )
    def test_callback_preserves_redirect_param_in_final_url(
        self, mock_exchange, mock_verify, mock_userinfo, _mock_siren
    ):
        """Input: state contains a redirect_uri with an embedded ?redirect= query param.
        Expected: final redirect URL contains both the original redirect param and the code param,
        no token, with exactly one '?' and no malformed URL."""
        from django.contrib.auth.models import Group

        Group.objects.get_or_create(name="Contributors")
        redirect_uri_with_param = "http://localhost:3000/auth/proconnect/callback?redirect=http%3A%2F%2Flocalhost%3A3000%2Fcas"
        state = _make_state(redirect_uri=redirect_uri_with_param)

        response = self._call_callback(state=state)

        self.assertEqual(response.status_code, 302)
        final_url = response.url
        self.assertEqual(final_url.count("?"), 1)
        parsed = urlparse(final_url)
        params = parse_qs(parsed.query)
        self.assertIn("redirect", params)
        self.assertIn("code", params)
        self.assertNotIn("token", params)

    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.fetch_userinfo",
        return_value=FAKE_USERINFO,
    )
    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.verify_id_token",
        return_value={"nonce": "test-nonce", "acr": "eidas1-mfa"},
    )
    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.exchange_code_for_tokens",
        return_value=("fake-access-token", "fake-id-token"),
    )
    @override_settings(PRO_CONNECT_REQUIRE_MFA=True)
    def test_callback_accepts_mfa_acr(
        self, mock_exchange, mock_verify, mock_userinfo, mock_siren
    ):
        """Input: MFA required, id_token with acr=eidas1-mfa.
        Expected: redirect carries a login code and the user is created."""
        from django.contrib.auth.models import User

        response = self._call_callback()

        self.assertEqual(response.status_code, 302)
        self.assertIn("code", parse_qs(urlparse(response.url).query))
        self.assertTrue(User.objects.filter(email="agent@gouv.fr").exists())

    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.fetch_userinfo",
        return_value=FAKE_USERINFO,
    )
    @mock.patch("api_alpha.endpoints.auth.pro_connect.verify_id_token")
    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.exchange_code_for_tokens",
        return_value=("fake-access-token", "fake-id-token"),
    )
    @override_settings(PRO_CONNECT_REQUIRE_MFA=True)
    def test_callback_rejects_non_mfa_acr(
        self, mock_exchange, mock_verify, mock_userinfo, mock_siren
    ):
        """Input: MFA required, id_token with acr=eidas1, then with no acr at all.
        Expected: redirect to the site with error=mfa_required and no code,
        userinfo never fetched, no user created."""
        from django.contrib.auth.models import User

        for id_claims in (
            {"nonce": "test-nonce", "acr": "eidas1"},
            {"nonce": "test-nonce"},
        ):
            with self.subTest(id_claims=id_claims):
                mock_verify.return_value = id_claims

                response = self._call_callback()

                self.assertEqual(response.status_code, 302)
                self.assertEqual(
                    response.url, "http://localhost:3000?error=mfa_required"
                )
                mock_userinfo.assert_not_called()
                self.assertFalse(User.objects.filter(email="agent@gouv.fr").exists())

    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.fetch_userinfo",
        return_value=FAKE_USERINFO,
    )
    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.verify_id_token",
        return_value={"nonce": "test-nonce", "acr": "eidas1"},
    )
    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.exchange_code_for_tokens",
        return_value=("fake-access-token", "fake-id-token"),
    )
    def test_callback_ignores_acr_when_mfa_disabled(
        self, mock_exchange, mock_verify, mock_userinfo, mock_siren
    ):
        """Input: MFA not required, id_token with acr=eidas1.
        Expected: login goes through, redirect carries a login code."""
        response = self._call_callback()

        self.assertEqual(response.status_code, 302)
        self.assertIn("code", parse_qs(urlparse(response.url).query))

    @mock.patch("api_alpha.endpoints.auth.pro_connect.exchange_code_for_tokens")
    def test_callback_relays_access_denied(self, mock_exchange, mock_siren):
        """Input: Pro Connect returns error=access_denied with an error_description
        other than the unsatisfied-ACR one, a valid state and no code.
        Expected: redirect to the redirect_uri of the state with error=access_denied,
        no token exchange attempted."""
        response = self.client.get(
            "/api/alpha/auth/pro_connect/callback/",
            {
                "error": "access_denied",
                "error_description": "account blocked",
                "state": _make_state(),
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "http://localhost:3000?error=access_denied")
        mock_exchange.assert_not_called()

    @mock.patch("api_alpha.endpoints.auth.pro_connect.exchange_code_for_tokens")
    def test_callback_maps_unsatisfied_acr_to_mfa_required(
        self, mock_exchange, mock_siren
    ):
        """Input: Pro Connect returns error=access_denied with
        error_description="requested ACRs could not be satisfied" and a valid state.
        Expected: redirect to the redirect_uri of the state with error=mfa_required,
        no token exchange attempted."""
        response = self.client.get(
            "/api/alpha/auth/pro_connect/callback/",
            {
                "error": "access_denied",
                "error_description": "requested ACRs could not be satisfied",
                "state": _make_state(),
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "http://localhost:3000?error=mfa_required")
        mock_exchange.assert_not_called()

    def test_callback_maps_other_idp_error_to_authentication_failed(self, mock_siren):
        """Input: Pro Connect returns error=server_error with a valid state.
        Expected: redirect to the redirect_uri of the state with error=authentication_failed.
        """
        response = self.client.get(
            "/api/alpha/auth/pro_connect/callback/",
            {"error": "server_error", "state": _make_state()},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.url, "http://localhost:3000?error=authentication_failed"
        )

    def test_callback_logs_idp_error_escaped(self, mock_siren):
        """Input: Pro Connect returns access_denied with an error_description containing
        a newline and a forged log line.
        Expected: one warning holding the error and the escaped description, no raw newline.
        """
        with self.assertLogs(
            "api_alpha.endpoints.auth.pro_connect", level="WARNING"
        ) as logs:
            self.client.get(
                "/api/alpha/auth/pro_connect/callback/",
                {
                    "error": "access_denied",
                    "error_description": "x\nCRITICAL forged",
                    "state": _make_state(),
                },
            )

        self.assertEqual(len(logs.records), 1)
        message = logs.records[0].getMessage()
        self.assertNotIn("\n", message)
        self.assertIn("'access_denied'", message)
        self.assertIn("'x\\nCRITICAL forged'", message)

    def test_callback_idp_error_with_tampered_state(self, mock_siren):
        """Input: error=access_denied with a tampered state.
        Expected: redirect to FRONTEND_URL with error=invalid_state, never to a URI from the request.
        """
        response = self.client.get(
            "/api/alpha/auth/pro_connect/callback/",
            {"error": "access_denied", "state": "tampered"},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "http://localhost:3000?error=invalid_state")

    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.fetch_userinfo",
        return_value=FAKE_USERINFO,
    )
    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.verify_id_token",
        return_value={"nonce": "test-nonce"},
    )
    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.exchange_code_for_tokens",
        return_value=("fake-access-token", "fake-id-token"),
    )
    def test_callback_accepts_state_issued_fifty_nine_minutes_ago(
        self, mock_exchange, mock_verify, mock_userinfo, mock_siren
    ):
        """Input: callback with a state signed 59 minutes earlier (time spent enrolling a second factor).
        Expected: state still valid, redirect carries a login code."""
        with freeze_time() as frozen:
            state = _make_state()
            frozen.tick(timedelta(minutes=59))

            response = self._call_callback(state=state)

        self.assertEqual(response.status_code, 302)
        self.assertIn("code", parse_qs(urlparse(response.url).query))

    @mock.patch("api_alpha.endpoints.auth.pro_connect.exchange_code_for_tokens")
    def test_callback_rejects_state_issued_sixty_one_minutes_ago(
        self, mock_exchange, mock_siren
    ):
        """Input: callback with a state signed 61 minutes earlier.
        Expected: redirect to FRONTEND_URL with error=invalid_state, no token exchange attempted.
        """
        with freeze_time() as frozen:
            state = _make_state()
            frozen.tick(timedelta(minutes=61))

            response = self._call_callback(state=state)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "http://localhost:3000?error=invalid_state")
        mock_exchange.assert_not_called()


@override_settings(
    PRO_CONNECT_POST_LOGOUT_REDIRECT_URI="http://localhost:8000/api/alpha/auth/pro_connect/logout/callback/",
    PRO_CONNECT_ALLOWED_REDIRECT_URIS=["http://localhost:3000"],
)
class LogoutTest(APITestCase):
    @mock.patch(
        "api_alpha.endpoints.auth.pro_connect.get_oidc_config",
        return_value=FAKE_OIDC_CONFIG,
    )
    def test_logout_redirects_to_pro_connect(self, mock_config):
        """Authenticated user with ProConnectIdentity → redirect 302 to Pro Connect end_session_endpoint."""
        user = ContributorUserFactory(is_active=True)
        ProConnectIdentity.objects.create(
            user=user, sub="sub-123", last_id_token="the-id-token"
        )
        _, session_id = AuthToken.objects.create(user=user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {session_id}")

        response = self.client.get(
            "/api/alpha/auth/pro_connect/logout/",
            {"post_logout_redirect_uri": "http://localhost:3000"},
        )

        self.assertEqual(response.status_code, 302)
        self.assertIn("proconnect.example/logout", response.url)
        self.assertIn("id_token_hint=the-id-token", response.url)
        self.assertIn("state=", response.url)

    def test_logout_without_pro_connect_identity(self):
        """Authenticated user without ProConnectIdentity → 400."""
        user = ContributorUserFactory(is_active=True)
        _, session_id = AuthToken.objects.create(user=user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {session_id}")

        response = self.client.get(
            "/api/alpha/auth/pro_connect/logout/",
            {"post_logout_redirect_uri": "http://localhost:3000"},
        )

        self.assertEqual(response.status_code, 400)

    def test_logout_refuses_an_api_key(self):
        """
        Input: a user with a ProConnect identity calls the logout with an API key.
        Expected: 403, no redirect to Pro Connect.
        """
        user = ContributorUserFactory(is_active=True)
        ProConnectIdentity.objects.create(
            user=user, sub="sub-123", last_id_token="the-id-token"
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {create_api_key_for(user)}")

        response = self.client.get("/api/alpha/auth/pro_connect/logout/")

        self.assertEqual(response.status_code, 403)


class LogoutCallbackTest(APITestCase):
    def test_logout_callback_redirects_to_frontend(self):
        """Logout callback with valid state → redirect 302 to frontend post_logout_redirect_uri."""
        state = signing.dumps(
            {"post_logout_redirect_uri": "http://localhost:3000"},
            salt="pro_connect_logout",
        )

        response = self.client.get(
            "/api/alpha/auth/pro_connect/logout/callback/",
            {"state": state},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "http://localhost:3000")

    @override_settings(FRONTEND_URL="http://localhost:3000")
    def test_logout_callback_without_redirect_uri_goes_to_frontend(self):
        """Input: logout callback with a valid state holding an empty post_logout_redirect_uri.
        Expected: redirect 302 to FRONTEND_URL."""
        state = signing.dumps(
            {"post_logout_redirect_uri": ""},
            salt="pro_connect_logout",
        )

        response = self.client.get(
            "/api/alpha/auth/pro_connect/logout/callback/",
            {"state": state},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "http://localhost:3000")

    @override_settings(FRONTEND_URL="http://localhost:3000")
    def test_logout_callback_invalid_state(self):
        """Input: logout callback with a tampered state.
        Expected: redirect 302 to FRONTEND_URL, never to a URI from the request."""
        response = self.client.get(
            "/api/alpha/auth/pro_connect/logout/callback/",
            {"state": "tampered"},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "http://localhost:3000")

    @override_settings(FRONTEND_URL="http://localhost:3000")
    def test_logout_callback_expired_state(self):
        """Input: logout callback with a valid state signed more than 300 s ago.
        Expected: redirect 302 to FRONTEND_URL, not to the redirect URI of the state."""
        with freeze_time("2026-01-01 12:00:00"):
            state = signing.dumps(
                {"post_logout_redirect_uri": "http://elsewhere.example.test"},
                salt="pro_connect_logout",
            )

        with freeze_time("2026-01-01 12:05:01"):
            response = self.client.get(
                "/api/alpha/auth/pro_connect/logout/callback/",
                {"state": state},
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "http://localhost:3000")

    @override_settings(FRONTEND_URL="http://localhost:3000")
    def test_logout_callback_missing_state(self):
        """Input: logout callback without any state parameter.
        Expected: redirect 302 to FRONTEND_URL."""
        response = self.client.get("/api/alpha/auth/pro_connect/logout/callback/")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "http://localhost:3000")


@override_settings(
    PRO_CONNECT_CLIENT_ID="test-client-id",
    PRO_CONNECT_CLIENT_SECRET="test-client-secret",
    PRO_CONNECT_REDIRECT_URI="http://localhost:8000/api/alpha/auth/pro_connect/callback/",
    PRO_CONNECT_SCOPES="openid email given_name usual_name",
    PRO_CONNECT_ALLOWED_REDIRECT_URIS=["http://localhost:3000"],
    CONTRIBUTORS_GROUP_NAME="Contributors",
    FRONTEND_URL="http://localhost:3000",
    HAS_SANDBOX=True,
    SANDBOX_URL="https://sandbox.example.test",
    PRO_CONNECT_REQUIRE_MFA=False,
)
@mock.patch("batid.services.organization.fetch_siren_data", return_value=None)
@mock.patch(
    "api_alpha.endpoints.auth.pro_connect.fetch_userinfo", return_value=FAKE_USERINFO
)
@mock.patch(
    "api_alpha.endpoints.auth.pro_connect.verify_id_token",
    return_value={"nonce": "test-nonce"},
)
@mock.patch(
    "api_alpha.endpoints.auth.pro_connect.exchange_code_for_tokens",
    return_value=("fake-access-token", "fake-id-token"),
)
class ProConnectSandboxMirroringTest(APITestCase):
    """Pro Connect account creation must be mirrored to the sandbox, like the
    classic signup endpoint is. Only the branch that creates a new production
    account mirrors; the branches that attach an identity to an existing account
    must not, since that account was already mirrored when it was created."""

    def setUp(self):
        from django.contrib.auth.models import Group

        Group.objects.get_or_create(name="Contributors")

    def _call_callback(self):
        return self.client.get(
            "/api/alpha/auth/pro_connect/callback/",
            {"code": "auth-code", "state": _make_state()},
        )

    @mock.patch("batid.tasks.create_sandbox_user.delay")
    def test_new_user_is_mirrored_to_sandbox(
        self, mock_delay, mock_exchange, mock_verify, mock_userinfo, mock_siren
    ):
        """Unknown sub and unknown email: the sandbox task is queued exactly once,
        with the identity of the freshly created user and no password."""
        from django.contrib.auth.models import User

        with self.captureOnCommitCallbacks(execute=True):
            response = self._call_callback()
        self.assertEqual(response.status_code, 302)

        user = User.objects.get(email="agent@gouv.fr")
        mock_delay.assert_called_once_with(
            {
                "first_name": "Marie",
                "last_name": "Dupont",
                "email": "agent@gouv.fr",
                "username": user.username,
                "job_title": None,
            }
        )

    @mock.patch("batid.tasks.create_sandbox_user.delay")
    def test_existing_email_is_not_mirrored(
        self, mock_delay, mock_exchange, mock_verify, mock_userinfo, mock_siren
    ):
        """Unknown sub but known email: the identity is attached to the existing
        production account, so no sandbox account has to be created."""
        from django.contrib.auth.models import User

        User.objects.create_user(
            username="existing",
            email="agent@gouv.fr",
            password="testpass123",
            is_active=True,
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self._call_callback()
        self.assertEqual(response.status_code, 302)

        mock_delay.assert_not_called()

    @mock.patch("batid.tasks.create_sandbox_user.delay")
    def test_known_pro_connect_identity_is_not_mirrored(
        self, mock_delay, mock_exchange, mock_verify, mock_userinfo, mock_siren
    ):
        """Known sub: this is a plain login, no production account is created,
        so nothing is sent to the sandbox."""
        from django.contrib.auth.models import User

        user = User.objects.create_user(
            username="existing", email="agent@gouv.fr", password="testpass123"
        )
        ProConnectIdentity.objects.create(
            user=user, sub="pro-connect-sub-123", last_id_token="old-token", siret=""
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self._call_callback()
        self.assertEqual(response.status_code, 302)

        mock_delay.assert_not_called()

    @override_settings(HAS_SANDBOX=False)
    @mock.patch("batid.tasks.create_sandbox_user.delay")
    def test_no_mirroring_when_instance_has_no_sandbox(
        self, mock_delay, mock_exchange, mock_verify, mock_userinfo, mock_siren
    ):
        """On an instance without a sandbox (the sandbox itself, staging, dev),
        creating a Pro Connect user queues nothing."""
        from django.contrib.auth.models import User

        with self.captureOnCommitCallbacks(execute=True):
            response = self._call_callback()
        self.assertEqual(response.status_code, 302)

        self.assertTrue(User.objects.filter(email="agent@gouv.fr").exists())
        mock_delay.assert_not_called()

    @mock.patch(
        "batid.tasks.create_sandbox_user.delay",
        side_effect=Exception("broker unreachable"),
    )
    def test_broker_failure_does_not_break_login(
        self, mock_delay, mock_exchange, mock_verify, mock_userinfo, mock_siren
    ):
        """If queuing the sandbox task fails (broker down), the Pro Connect login
        still succeeds and the production account is created."""
        from django.contrib.auth.models import User

        with self.captureOnCommitCallbacks(execute=True):
            response = self._call_callback()

        self.assertEqual(response.status_code, 302)
        self.assertIn("code=", response.url)
        self.assertTrue(User.objects.filter(email="agent@gouv.fr").exists())
        mock_delay.assert_called_once()


class ExchangeTest(APITestCase):
    """POST /exchange/ consumes a one-time Pro Connect login code."""

    url = "/api/alpha/auth/pro_connect/exchange/"

    def setUp(self):
        self.user = ContributorUserFactory()

    def _exchange(self, body):
        return self.client.post(self.url, body, format="json")

    def test_valid_code_returns_login_payload(self):
        """Input: a freshly issued code.
        Expected: 200 with exactly {id, token, username, groups}, as /login/ returns,
        the token being a new session id."""
        code = issue_login_code(self.user)

        response = self._exchange({"code": code})

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body.pop("token").startswith("session_"))
        self.assertEqual(
            body,
            {
                "id": self.user.id,
                "username": self.user.username,
                "groups": [group.name for group in self.user.groups.all()],
            },
        )

    def test_reused_code_is_rejected(self):
        """Input: the same code POSTed twice.
        Expected: second call is 400 invalid_code, without a token."""
        code = issue_login_code(self.user)
        self._exchange({"code": code})

        response = self._exchange({"code": code})

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"error": "invalid_code"})

    def test_code_lost_to_concurrent_exchange_is_rejected(self):
        """Input: a live code whose cache.delete() returns False, as when a
        concurrent exchange deleted it first.
        Expected: 400 invalid_code, without a token."""
        code = issue_login_code(self.user)

        with mock.patch(
            "api_alpha.endpoints.auth.pro_connect.cache.delete", return_value=False
        ):
            response = self._exchange({"code": code})

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"error": "invalid_code"})

    def test_expired_code_is_rejected(self):
        """Input: a code POSTed 61 seconds after being issued.
        Expected: 400 invalid_code."""
        with freeze_time() as frozen:
            code = issue_login_code(self.user)
            frozen.tick(61)

            response = self._exchange({"code": code})

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"error": "invalid_code"})

    def test_unknown_code_is_rejected(self):
        """Input: a well-formed code that was never issued.
        Expected: 400 invalid_code."""
        response = self._exchange({"code": secrets.token_urlsafe(32)})

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"error": "invalid_code"})

    def test_missing_code_is_rejected(self):
        """Input: no code, an empty code, a non-string code.
        Expected: 400 missing_code for each."""
        for body in ({}, {"code": ""}, {"code": 123}):
            with self.subTest(body=body):
                response = self._exchange(body)

                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json(), {"error": "missing_code"})

    def test_code_of_deactivated_user_is_rejected(self):
        """Input: a code issued for a user deactivated before the exchange.
        Expected: 400 invalid_code, as /login/ rejects inactive users."""
        code = issue_login_code(self.user)
        self.user.is_active = False
        self.user.save()

        response = self._exchange({"code": code})

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"error": "invalid_code"})
