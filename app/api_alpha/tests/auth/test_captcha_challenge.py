import time

import altcha
from django.conf import settings
from django.contrib.auth.models import Group, User
from django.core.exceptions import ImproperlyConfigured
from rest_framework.test import APITestCase

CHALLENGE_URL = "/api/alpha/auth/captcha/challenge/"
SECRET = "test-secret"


class CaptchaChallenge(APITestCase):
    def setUp(self):
        # No migration creates it: user creation needs it.
        Group.objects.get_or_create(name=settings.CONTRIBUTORS_GROUP_NAME)

    def test_anonymous_get_returns_a_signed_challenge(self):
        """Anonymous GET with the captcha on and the secret set: 200, a signed
        PBKDF2/SHA-256 challenge of cost 5000 expiring in 5 minutes, never
        cached."""
        with self.settings(ENABLE_CAPTCHA=True, ALTCHA_HMAC_SECRET=SECRET):
            response = self.client.get(CHALLENGE_URL)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "no-store")
        body = response.json()
        self.assertIsInstance(body["signature"], str)
        self.assertEqual(body["parameters"]["algorithm"], "PBKDF2/SHA-256")
        self.assertEqual(body["parameters"]["cost"], 5000)
        self.assertAlmostEqual(
            body["parameters"]["expiresAt"], int(time.time()) + 300, delta=2
        )

    def test_missing_secret_raises(self):
        """GET with the captcha on and ALTCHA_HMAC_SECRET empty:
        ImproperlyConfigured is raised (a 500) instead of serving an unsigned
        challenge."""
        with self.settings(ENABLE_CAPTCHA=True, ALTCHA_HMAC_SECRET=""):
            with self.assertRaises(ImproperlyConfigured):
                self.client.get(CHALLENGE_URL)

    def test_captcha_disabled_returns_404(self):
        """GET with the captcha off and ALTCHA_HMAC_SECRET empty: 404, the
        secret is never read."""
        with self.settings(ENABLE_CAPTCHA=False, ALTCHA_HMAC_SECRET=""):
            response = self.client.get(CHALLENGE_URL)

        self.assertEqual(response.status_code, 404)

    def test_solved_challenge_creates_the_user(self):
        """Challenge served by this route, solved as the widget does and posted
        as captcha_solution with the captcha on: the user is created (201)."""
        with self.settings(ALTCHA_HMAC_SECRET=SECRET, ENABLE_CAPTCHA=True):
            challenge = altcha.Challenge.from_dict(
                self.client.get(CHALLENGE_URL).json()
            )
            solution = altcha.solve_challenge(challenge)
            assert solution is not None
            response = self.client.post(
                "/api/alpha/auth/users/",
                {
                    "first_name": "Julie",
                    "last_name": "B",
                    "email": "julie.b+captcha@exemple.com",
                    "username": "juju-captcha",
                    "password": "tajine1234!",
                    "captcha_solution": altcha.Payload(challenge, solution).to_base64(),
                },
            )

        self.assertEqual(response.status_code, 201)
        self.assertTrue(User.objects.filter(username="juju-captcha").exists())
