import importlib

from batid.models import ApiKey
from batid.services.api_keys import hash_key
from django.contrib.admin.models import ADDITION, LogEntry
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from rest_framework.test import APITestCase

empty_migration = importlib.import_module("batid.migrations.0169_empty_legacy_tokens")

LEGACY_KEY = "0123456789abcdef0123456789abcdef01234567"

# As rest_framework.authtoken created it: the test database is created without the app
CREATE_LEGACY_TABLE = """
CREATE TABLE authtoken_token (
    key varchar(40) PRIMARY KEY,
    created timestamptz NOT NULL,
    user_id integer NOT NULL UNIQUE
        REFERENCES auth_user (id) DEFERRABLE INITIALLY DEFERRED
)
"""


class LegacyTokensEmptiedTest(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="jdupont")
        with connection.cursor() as cursor:
            cursor.execute(CREATE_LEGACY_TABLE)
            cursor.execute(
                "INSERT INTO authtoken_token (key, created, user_id) "
                "VALUES (%s, now(), %s)",
                [LEGACY_KEY, self.user.pk],
            )
            # PostgreSQL refuses to truncate a table with a pending foreign key check
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")

    def empty_legacy_tokens(self) -> None:
        with connection.cursor() as cursor:
            cursor.execute(empty_migration.EMPTY_LEGACY_TOKENS)

    def log_addition(self, *, content_type: ContentType, object_repr: str) -> LogEntry:
        return LogEntry.objects.create(
            user=self.user,
            content_type=content_type,
            object_id=str(self.user.pk),
            object_repr=object_repr,
            action_flag=ADDITION,
        )

    def test_emptied_token_still_authenticates(self):
        """
        Input: a DRF token without its copy as an API key, then migration 0169.
        Expected: no DRF token left, and its value still authenticates.
        """
        self.empty_legacy_tokens()

        with connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM authtoken_token")
            self.assertEqual(cursor.fetchone()[0], 0)
        response = self.client.get(
            "/api/alpha/auth/mfa/status/", HTTP_AUTHORIZATION=f"Token {LEGACY_KEY}"
        )
        self.assertEqual(response.status_code, 200)

    def test_token_already_copied_is_not_copied_twice(self):
        """
        Input: a DRF token already copied as an API key, then migration 0169.
        Expected: still one API key, and the token value authenticates.
        """
        ApiKey.objects.create(
            user=self.user, name="Clé historique", digest=hash_key(LEGACY_KEY)
        )

        self.empty_legacy_tokens()

        self.assertEqual(ApiKey.objects.filter(user=self.user).count(), 1)
        response = self.client.get(
            "/api/alpha/auth/mfa/status/", HTTP_AUTHORIZATION=f"Token {LEGACY_KEY}"
        )
        self.assertEqual(response.status_code, 200)

    def test_account_with_a_legacy_token_can_be_deleted(self):
        """
        Input: an account with a DRF token, then migration 0169; the account is deleted.
        Expected: the account and its API key are gone.
        """
        self.empty_legacy_tokens()

        self.user.delete()

        self.assertFalse(User.objects.filter(username="jdupont").exists())
        self.assertFalse(ApiKey.objects.exists())

    def test_admin_log_no_longer_shows_the_token(self):
        """
        Input: two Django Admin log lines, a DRF token shown in clear and an account, then
        migration 0169.
        Expected: the token line shows the id of its account, the other one is unchanged.
        """
        token_line = self.log_addition(
            content_type=ContentType.objects.create(
                app_label="authtoken", model="tokenproxy"
            ),
            object_repr=LEGACY_KEY,
        )
        account_line = self.log_addition(
            content_type=ContentType.objects.get_for_model(User),
            object_repr="jdupont",
        )

        self.empty_legacy_tokens()

        token_line.refresh_from_db()
        account_line.refresh_from_db()
        self.assertEqual(token_line.object_repr, str(self.user.pk))
        self.assertEqual(account_line.object_repr, "jdupont")
