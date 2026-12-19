import re
from unittest import mock

from batid.admin import ApiKeyAdmin
from batid.models import ApiKey
from batid.services.api_keys import ApiKeyOrigin, hash_key
from batid.tests.factories.users import create_api_key_for
from batid.tests.helpers import login_with_otp
from django.contrib import admin
from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.db import transaction
from django.test import TestCase
from django.utils import timezone
from knox.models import AuthToken


class ApiKeyAdminTest(TestCase):
    def setUp(self):
        self.superuser = User.objects.create_superuser(
            username="admin", email="admin@exemple.fr", password="x"
        )
        login_with_otp(client=self.client, user=self.superuser)
        self.user = User.objects.create_user(username="jdupont")

    def test_add_shows_the_key_once_and_keeps_the_others(self):
        """
        Input: the user has a key; Django Admin adds a key "Accès partenaire" for him.
        Expected: the success message shows a new 40-hex key stored as its digest,
        the email to the owner is queued with the RNB team as origin, and the
        previous key still authenticates; the change page never shows the digest.
        """
        previous_key = create_api_key_for(self.user)

        with mock.patch(
            "batid.tasks.send_api_key_created_notification.delay"
        ) as notify:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    "/admin/batid/apikey/add/",
                    {"user": self.user.pk, "name": "Accès partenaire"},
                    follow=True,
                )

        messages = [str(m) for m in get_messages(response.wsgi_request)]
        new_key = re.search(r"\b[0-9a-f]{40}\b", " ".join(messages)).group(0)
        api_key = ApiKey.objects.get(name="Accès partenaire")
        self.assertEqual(api_key.digest, hash_key(new_key))
        self.assertEqual(notify.call_args.kwargs["origin"], ApiKeyOrigin.RNB_TEAM)
        for key in (previous_key, new_key):
            self.assertEqual(
                self.client.get(
                    "/api/alpha/auth/mfa/status/", HTTP_AUTHORIZATION=f"Token {key}"
                ).status_code,
                200,
            )
        change_page = self.client.get(f"/admin/batid/apikey/{api_key.pk}/change/")
        self.assertNotContains(change_page, api_key.digest)

    def test_rename_of_a_key_deleted_meanwhile_does_not_bring_it_back(self):
        """
        Input: Django Admin renames a key its owner deleted after the change page
        read it.
        Expected: the save fails and the key stays deleted.
        """
        key = create_api_key_for(self.user)
        api_key = ApiKey.objects.get(user=self.user)
        ApiKey.objects.filter(pk=api_key.pk).delete()
        api_key.name = "Renommée"

        with self.assertRaises(ApiKey.NotUpdated), transaction.atomic():
            ApiKeyAdmin(ApiKey, admin.site).save_model(
                request=None, obj=api_key, form=None, change=True
            )

        self.assertFalse(ApiKey.objects.filter(digest=hash_key(key)).exists())

    def test_rename_keeps_the_last_use(self):
        """
        Input: Django Admin renames a key used after the change page read it.
        Expected: the new name, and the last use recorded meanwhile.
        """
        create_api_key_for(self.user)
        api_key = ApiKey.objects.get(user=self.user)
        used_at = timezone.now()
        ApiKey.objects.filter(pk=api_key.pk).update(last_used_at=used_at)
        api_key.name = "Renommée"

        ApiKeyAdmin(ApiKey, admin.site).save_model(
            request=None, obj=api_key, form=None, change=True
        )

        api_key.refresh_from_db()
        self.assertEqual(api_key.name, "Renommée")
        self.assertEqual(api_key.last_used_at, used_at)

    def test_drf_tokens_page_is_gone(self):
        """Input: the DRF tokens admin page. Expected: 404."""
        response = self.client.get("/admin/authtoken/tokenproxy/")

        self.assertEqual(response.status_code, 404)

    def test_knox_sessions_page_is_gone(self):
        """
        Input: a superuser GETs then POSTs the add page of knox sessions for a user.
        Expected: 404 on both, no session created.
        """
        add_url = "/admin/knox/authtoken/add/"

        self.assertEqual(self.client.get(add_url).status_code, 404)
        self.assertEqual(
            self.client.post(add_url, {"user": self.user.pk}).status_code, 404
        )
        self.assertFalse(AuthToken.objects.filter(user=self.user).exists())
