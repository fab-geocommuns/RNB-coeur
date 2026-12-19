import importlib
from datetime import timedelta
from io import StringIO

from batid.models import ApiKey
from batid.services.api_keys import (
    LEGACY_KEY_NAME,
    ApiKeyOrigin,
    create_api_key,
    hash_key,
)
from django.apps import apps
from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from knox.models import AuthToken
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

    def test_rollback_deletes_only_the_copies(self):
        """
        Input: a copied DRF token and a key its owner named "Clé historique" on the
        site, then migration 0168 rolled back.
        Expected: only the copy is deleted; the DRF token is kept.
        """
        user = User.objects.create_user(username="jdupont")
        token = Token.objects.create(user=user)
        copy_migration.copy_legacy_tokens(apps, None)
        own_key, _ = create_api_key(
            user=user, name=LEGACY_KEY_NAME, origin=ApiKeyOrigin.SITE
        )
        # The models a rollback gives the migration
        migration_apps = (
            MigrationExecutor(connection)
            .loader.project_state(("batid", "0168_copy_legacy_tokens"))
            .apps
        )

        copy_migration.delete_legacy_copies(migration_apps, None)

        self.assertEqual(
            list(ApiKey.objects.values_list("pk", flat=True)), [own_key.pk]
        )
        self.assertTrue(Token.objects.filter(pk=token.pk).exists())


class LegacyKeyDeletionTest(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="jdupont", email="jdupont@exemple.fr"
        )
        _, session_id = AuthToken.objects.create(user=self.user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {session_id}")

    def delete_key(self, api_key: ApiKey):
        return self.client.delete(f"/api/alpha/auth/users/me/api_keys/{api_key.pk}/")

    def test_deleted_legacy_key_stays_deleted(self):
        """
        Input: a DRF token copied by migration 0168, its copy deleted by its owner on
        the site, then the catch-up command.
        Expected: 204, the DRF token is deleted too, and the command copies nothing.
        """
        token = Token.objects.create(user=self.user)
        copy_migration.copy_legacy_tokens(apps, None)

        response = self.delete_key(ApiKey.objects.get(user=self.user))
        call_command("copy_legacy_api_keys", stdout=StringIO())

        self.assertEqual(response.status_code, 204)
        self.assertFalse(Token.objects.filter(pk=token.pk).exists())
        self.assertFalse(ApiKey.objects.filter(user=self.user).exists())

    def test_deleting_another_key_keeps_the_legacy_token(self):
        """
        Input: a copied DRF token and a key created on the site; the site key
        deleted.
        Expected: 204, the DRF token and its copy are kept.
        """
        token = Token.objects.create(user=self.user)
        copy_migration.copy_legacy_tokens(apps, None)
        site_key, _ = create_api_key(
            user=self.user, name="Script", origin=ApiKeyOrigin.SITE
        )

        response = self.delete_key(site_key)

        self.assertEqual(response.status_code, 204)
        self.assertTrue(Token.objects.filter(pk=token.pk).exists())
        self.assertTrue(ApiKey.objects.filter(digest=hash_key(token.key)).exists())


class CopyLegacyApiKeysCommandTest(APITestCase):
    def run_command(self) -> str:
        out = StringIO()
        call_command("copy_legacy_api_keys", stdout=out)
        return out.getvalue()

    def test_copies_every_token_not_copied_yet(self):
        """
        Input: a token copied by migration 0168, a token created after the migration
        was recorded, and a token created an hour before that record but committed
        after the migration read the tokens; the command runs twice.
        Expected: the first run copies the last two tokens, the second copies
        nothing.
        """
        applied = MigrationRecorder.Migration.objects.get(
            app="batid", name="0168_copy_legacy_tokens"
        ).applied
        copied = Token.objects.create(
            user=User.objects.create_user(username="a", email="a@exemple.fr")
        )
        copy_migration.copy_legacy_tokens(apps, None)
        recent = Token.objects.create(
            user=User.objects.create_user(username="b", email="b@exemple.fr")
        )
        late_commit = Token.objects.create(
            user=User.objects.create_user(username="c", email="c@exemple.fr")
        )
        Token.objects.filter(pk=late_commit.pk).update(
            created=applied - timedelta(hours=1)
        )

        first = self.run_command()
        second = self.run_command()

        self.assertCountEqual(
            ApiKey.objects.values_list("digest", flat=True),
            [hash_key(token.key) for token in (copied, recent, late_commit)],
        )
        self.assertIn("2 legacy token(s) copied", first)
        self.assertIn("0 legacy token(s) copied", second)
