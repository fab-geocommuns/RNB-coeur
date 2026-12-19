import json
import logging
import re
from collections.abc import Iterator
from unittest import mock

import requests
import sentry_sdk
from api_alpha.endpoints.auth.pro_connect import issue_login_code
from batid.services.user import get_user_id_b64
from batid.tasks import create_sandbox_user
from batid.tests.factories.users import ContributorUserFactory, create_api_key_for
from batid.tests.helpers import capture_sentry
from django.contrib.auth.models import User
from django.contrib.auth.tokens import default_token_generator
from django.core.handlers.wsgi import WSGIHandler, WSGIRequest
from django.core.signals import request_started
from django.db import (
    IntegrityError,
    ProgrammingError,
    close_old_connections,
    connection,
    transaction,
)
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import URLPattern, get_resolver
from knox.models import AuthToken
from sentry_sdk.integrations.redis import RedisIntegration

from app.sentry import _scrub, keep_user_id_only

logger = logging.getLogger("rnb.test")

# Sentry joins the source code around each stack frame: here, the test itself.
SOURCE_KEYS = {"pre_context", "context_line", "post_context"}
PRIVATE_PARAMETER = re.compile(
    r"<(?:\w+:)?\w*(?:email|token|secret|user_id_b64|username)\w*>"
)


def _without_source(value):
    if isinstance(value, dict):
        return {
            key: _without_source(item)
            for key, item in value.items()
            if key not in SOURCE_KEYS
        }
    if isinstance(value, list):
        return [_without_source(item) for item in value]
    return value


def _routes(*, patterns, prefix: str = "") -> Iterator[str]:
    for pattern in patterns:
        route = prefix + str(pattern.pattern)
        if isinstance(pattern, URLPattern):
            yield route
        else:
            yield from _routes(patterns=pattern.url_patterns, prefix=route)


class SentryFiltersTest(SimpleTestCase):
    def test_only_the_user_id_is_kept(self):
        """
        Input: an error, and a transaction with a span, each with a user (id,
        e-mail, username, IP), the client's REMOTE_ADDR and a private URL.
        Expected: the user is reduced to the id, REMOTE_ADDR is gone, the URLs
        are masked.
        """
        url = "https://api.example/api/alpha/auth/users/Y2FuYXJ5/token"
        common = {
            "user": {
                "id": "7",
                "email": "canary@example.test",
                "username": "canary",
                "ip_address": "203.0.113.9",
            },
            "request": {"url": url, "env": {"REMOTE_ADDR": "203.0.113.9"}},
        }
        error = {**common, "logentry": {"message": f"GET {url}"}}
        trace = {
            **common,
            "type": "transaction",
            "spans": [{"description": f"GET {url}", "data": {"url": url}}],
        }
        masked = "https://api.example/api/alpha/auth/users/[Filtered]"
        cleaned = {"user": {"id": "7"}, "request": {"url": masked, "env": {}}}

        self.assertEqual(
            keep_user_id_only(error, {}),
            {**cleaned, "logentry": {"message": f"GET {masked}"}},
        )
        self.assertEqual(
            keep_user_id_only(trace, {}),
            {
                **cleaned,
                "type": "transaction",
                "spans": [{"description": f"GET {masked}", "data": {"url": masked}}],
            },
        )

    def test_private_routes_are_masked(self):
        """
        Input: every route whose parameter holds an e-mail, a token, a secret,
        a username or a user id in base64, with a recognisable value in it.
        Expected: the value is masked. A failure here means a new private route
        is missing from PRIVATE_PATH or USERNAME_PATH.
        """
        private_routes = [
            route
            for route in _routes(patterns=get_resolver().url_patterns)
            if PRIVATE_PARAMETER.search(route)
        ]

        self.assertGreaterEqual(len(private_routes), 4)
        for route in private_routes:
            with self.subTest(route=route):
                url = "https://api.example/" + PRIVATE_PARAMETER.sub("canary", route)
                self.assertNotIn("canary", _scrub(url))


class SentryPrivacyTest(TestCase):
    """What leaves for Sentry, with the configuration of the settings."""

    def setUp(self):
        self.user = ContributorUserFactory(
            username="canaryname", email="canary@example.test"
        )
        self.api_key = create_api_key_for(self.user)
        self.transport = capture_sentry(self)

    def _assert_not_sent(self, *values: str) -> str:
        """Search everything sent, whatever its type, and return it."""
        sent = json.dumps(_without_source(self.transport.payloads()))
        for value in values:
            self.assertNotIn(value, sent)
        return sent

    def _call(self, request: WSGIRequest) -> None:
        """Go through the WSGI layer, which Django's test client bypasses: it
        is where Sentry opens the transaction and reads the IP."""
        # This signal would close the connection holding the test's transaction.
        request_started.disconnect(close_old_connections)
        try:
            list(WSGIHandler()(request.environ, lambda *args, **kwargs: None))
        finally:
            request_started.connect(close_old_connections)

    def test_crash_in_a_request(self):
        """
        Input: a password change that crashes, with a valid reset token, an API
        key, a query string, a client IP and a cookie.
        Expected: one error and one transaction, both with the user's id, and
        none of the other values.
        """
        reset_token = default_token_generator.make_token(self.user)
        user_id_b64 = get_user_id_b64(self.user)
        request = RequestFactory().patch(
            f"/api/alpha/auth/change_password/{user_id_b64}/{reset_token}?code=canarycode",
            json.dumps(
                {"password": "canarypassword", "confirm_password": "canarypassword"}
            ),
            content_type="application/json",
            headers={
                "authorization": f"Token {self.api_key}",
                "x-forwarded-for": "203.0.113.9",
                "cookie": "messages=canarycookie",
            },
        )

        with mock.patch(
            "api_alpha.views.validate_password", side_effect=RuntimeError("boom")
        ):
            self._call(request)

        self._assert_not_sent(
            "canary", reset_token, self.api_key, "203.0.113.9", "127.0.0.1"
        )
        for item_type in ("event", "transaction"):
            (payload,) = self.transport.payloads(item_type)
            self.assertEqual(payload["user"], {"id": str(self.user.pk)})

    def test_username_in_the_url(self):
        """
        Input: a request for the trophies of 'o'canary. ProConnect accounts take
        their username from the e-mail, which may hold quotes.
        Expected: one transaction, without the username.
        """
        self._call(RequestFactory().get("/api/alpha/user/'o'canary/trophies/"))

        self._assert_not_sent("canary")
        self.assertEqual(len(self.transport.payloads("transaction")), 1)

    def test_duplicate_account(self):
        """
        Input: an account created with a username already taken, the Postgres
        error being logged.
        Expected: one error naming the constraint, without the username, the
        e-mail or the password hash.
        """
        try:
            with transaction.atomic():
                User.objects.create_user("canaryname", "canary2@example.test", "x")
        except IntegrityError:
            logger.exception("insert failed")

        sent = self._assert_not_sent("canary", "pbkdf2")
        self.assertIn("auth_user_username_key", sent)
        self.assertEqual(len(self.transport.payloads("event")), 1)

    def test_query_quoted_by_postgres(self):
        """
        Input: a query on an unknown column, with a username and a password
        hash as parameters, the Postgres error being logged.
        Expected: one error naming the column, without the parameters.
        """
        try:
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute(
                    "SELECT * FROM auth_user"
                    " WHERE username = %s AND password = %s AND unknown_column = 1",
                    ["canaryname", "pbkdf2_canary"],
                )
        except ProgrammingError:
            logger.exception("query failed")

        sent = self._assert_not_sent("canary", "pbkdf2")
        self.assertIn("unknown_column", sent)
        self.assertEqual(len(self.transport.payloads("event")), 1)

    @override_settings(ALLOWED_HOSTS=["api.example"])
    def test_refused_host(self):
        """
        Input: a request on an unknown host, whose query string holds a code
        and a name. Django attaches the request to the error it logs.
        Expected: one error, without either value.
        """
        self._call(
            RequestFactory().get("/api/alpha/buildings/?code=canarycode&q=canaryname")
        )

        self._assert_not_sent("canary")
        self.assertEqual(len(self.transport.payloads("event")), 1)

    @override_settings(SANDBOX_URL="https://sandbox.example.test")
    def test_celery_arguments(self):
        """
        Input: the task creating the sandbox account, the sandbox answering 500.
        Expected: one error with the name of the task, without its arguments.
        """
        answer = requests.Response()
        answer.status_code = 500

        with mock.patch(
            "api_alpha.utils.sandbox_client.requests.request", return_value=answer
        ):
            create_sandbox_user.apply(
                args=[{"email": self.user.email, "username": self.user.username}]
            )

        self.assertIn("create_sandbox_user", self._assert_not_sent("canary"))
        self.assertEqual(len(self.transport.payloads("event")), 1)

    @override_settings(HAS_SANDBOX=True, SANDBOX_URL="http://127.0.0.1:9")
    def test_sandbox_unreachable(self):
        """
        Input: a user asks for their sandbox keys, nothing listens at the
        sandbox's address, whose URL holds the e-mail in base64.
        Expected: one error, without the e-mail, its base64 form or the session
        id.
        """
        _, session_id = AuthToken.objects.create(user=self.user)
        self._call(
            RequestFactory().get(
                "/api/alpha/auth/users/me/sandbox_api_keys/",
                headers={"authorization": f"Token {session_id}"},
            )
        )

        # "Y2FuYXJ5" is "canary" in base64.
        self._assert_not_sent("canary", "Y2FuYXJ5", session_id)
        self.assertEqual(len(self.transport.payloads("event")), 1)

    def test_outgoing_call(self):
        """
        Input: a failed call to another service, with a token in the query
        string, inside a transaction, the error being logged.
        Expected: the path is sent, the token is not.
        """
        with sentry_sdk.start_transaction(name="outgoing call"):
            try:
                requests.get("http://127.0.0.1:9/path?token=canarytoken", timeout=3)
            except requests.ConnectionError:
                logger.exception("call failed")

        self.assertIn("/path", self._assert_not_sent("canary"))
        self.assertEqual(len(self.transport.payloads("event")), 1)
        self.assertEqual(len(self.transport.payloads("transaction")), 1)

    def test_login_code(self):
        """
        Input: a one-time login code written in the cache, inside a transaction.
        Expected: the code is not sent. Tests do not use Redis: the integration
        that would send its commands is checked to be off.
        """
        with sentry_sdk.start_transaction(name="login"):
            with sentry_sdk.start_span(name="code"):
                code = issue_login_code(self.user)

        self._assert_not_sent(code)
        self.assertEqual(len(self.transport.payloads("transaction")), 1)
        self.assertIsNone(sentry_sdk.get_client().get_integration(RedisIntegration))

    def test_command_line(self):
        """
        Input: an error logged by `manage.py changepassword <username>`.
        Expected: one error, without the command line, which holds the username.
        """
        with mock.patch("sys.argv", ["manage.py", "changepassword", "canaryname"]):
            logger.error("command failed")

        self._assert_not_sent("canary")
        self.assertEqual(len(self.transport.payloads("event")), 1)

    def test_log_levels(self):
        """
        Input: a log at INFO, one at WARNING, then one at ERROR.
        Expected: one error, for the last one, with the warning as its only
        breadcrumb. The INFO log is not sent.
        """
        logger.info("canary info")
        logger.warning("kept warning")
        logger.error("plain error")

        self._assert_not_sent("canary")
        (event,) = self.transport.payloads("event")
        self.assertEqual(event["logentry"]["message"], "plain error")
        self.assertEqual(
            [crumb["message"] for crumb in event["breadcrumbs"]["values"]],
            ["kept warning"],
        )
        self.assertEqual(self.transport.payloads("log"), [])
