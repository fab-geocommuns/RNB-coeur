import importlib
from datetime import timedelta
from io import StringIO

from batid.models import ApiKey
from batid.services.api_keys import LEGACY_KEY_NAME, hash_key
from django.apps import apps
from django.contrib.auth.models import User
from django.core.management import call_command
from django.db.migrations.recorder import MigrationRecorder
from rest_framework.authtoken.models import Token
from rest_framework.test import APITestCase

copy_migration = importlib.import_module("batid.migrations.0168_copy_legacy_tokens")


class CopyMigrationTest(APITestCase):
    def test_legacy_token_is_copied_and_authenticates(self):
        """
        Input: a DRF token created on 01/01/2024, then the copy of migration 0168.
        Expected: one "Clé historique" key of the same user, with the token's
        creation date, and the token value authenticates.
        """
        user = User.objects.create_user(username="jdupont")
        token = Token.objects.create(user=user)
        Token.objects.filter(pk=token.pk).update(created="2024-01-01T10:00:00Z")
        token.refresh_from_db()

        copy_migration.copy_legacy_tokens(apps, None)

        api_key = ApiKey.objects.get(user=user)
        self.assertEqual(api_key.name, LEGACY_KEY_NAME)
        self.assertEqual(api_key.created_at, token.created)
        self.assertEqual(api_key.digest, hash_key(token.key))
        response = self.client.get(
            "/api/alpha/auth/mfa/status/", HTTP_AUTHORIZATION=f"Token {token.key}"
        )
        self.assertEqual(response.status_code, 200)


class CopyLegacyApiKeysCommandTest(APITestCase):
    def run_command(self) -> str:
        out = StringIO()
        call_command("copy_legacy_api_keys", stdout=out)
        return out.getvalue()

    def test_copies_only_tokens_created_during_the_deploy(self):
        """
        Input: a token created after migration 0168 was recorded, and one created a
        day before it whose copy its owner deleted; the command runs twice.
        Expected: the first run copies the recent token only, the second copies
        nothing.
        """
        applied = MigrationRecorder.Migration.objects.get(
            app="batid", name="0168_copy_legacy_tokens"
        ).applied
        recent = Token.objects.create(
            user=User.objects.create_user(username="a", email="a@exemple.fr")
        )
        old = Token.objects.create(
            user=User.objects.create_user(username="b", email="b@exemple.fr")
        )
        Token.objects.filter(pk=old.pk).update(created=applied - timedelta(days=1))

        first = self.run_command()
        second = self.run_command()

        self.assertEqual(
            list(ApiKey.objects.values_list("digest", flat=True)),
            [hash_key(recent.key)],
        )
        self.assertIn("1 legacy token(s) copied", first)
        self.assertIn("0 legacy token(s) copied", second)
