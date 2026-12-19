import base64
import json
import re
import time
from unittest import mock
from urllib.parse import urlparse

import altcha
from batid.models import ApiKey
from django.conf import settings
from django.contrib.auth.models import Group, User
from django.core import mail
from django.core.exceptions import ImproperlyConfigured
from rest_framework.test import APITestCase

CAPTCHA_SECRET = "test-secret"


def solved_captcha(
    *, secret: str = CAPTCHA_SECRET, expires_in_seconds: int = 60
) -> str:
    # Cheap challenge (cost 1, counter 5): solved in a few milliseconds.
    challenge = altcha.create_challenge(
        "PBKDF2/SHA-256",
        1,
        counter=5,
        expires_at=int(time.time()) + expires_in_seconds,
        hmac_secret=secret,
    )
    solution = altcha.solve_challenge(challenge)
    assert solution is not None
    return altcha.Payload(challenge, solution).to_base64()


class UserCreation(APITestCase):
    def setUp(self):
        Group.objects.get_or_create(name=settings.CONTRIBUTORS_GROUP_NAME)
        self.julie_data = {
            "last_name": "B",
            "first_name": "Julie",
            "email": "julie.b+test@exemple.com",
            "username": "juju",
            "password": "tajine1234!",
            "job_title": "responsable SIG",
        }
        self.override = self.settings(
            RNB_SEND_ADDRESS="coucou@rnb.beta.gouv.fr",
            RNB_REPLY_TO_ADDRESS="reply@rnb.beta.gouv.fr",
            FRONTEND_URL="https://rnb.beta.gouv.fr",
        )

        self.override.enable()

    def tearDown(self):
        self.override.disable()

    @mock.patch("api_alpha.endpoints.auth.create_user.validate_captcha")
    def test_create_user(self, mock_validate_captcha):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post("/api/alpha/auth/users/", self.julie_data)
        self.assertEqual(response.status_code, 201)
        julie = User.objects.prefetch_related("profile").get(first_name="Julie")
        self.assertEqual(julie.last_name, "B")
        self.assertEqual(julie.email, "julie.b+test@exemple.com")
        # we check the password is properly hashed
        self.assertNotEqual(julie.password, "tajine1234!")
        self.assertIsNotNone(julie.password)
        self.assertEqual(julie.username, "juju")
        self.assertEqual(julie.profile.job_title, "responsable SIG")
        # Julie is a contributor
        self.assertTrue(
            julie.groups.filter(name=settings.CONTRIBUTORS_GROUP_NAME).exists()
        )
        # Keys are created by the user on "Mes clés d'API", not at signup
        self.assertFalse(ApiKey.objects.filter(user=julie).exists())

        # the user is not active yet
        self.assertFalse(julie.is_active)
        # activation email has been sent
        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.to, [julie.email])

        # check for unicity constraints
        response = self.client.post("/api/alpha/auth/users/", self.julie_data)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json(),
            {
                "email": ["Un utilisateur avec cette adresse email existe déjà."],
                "username": ["Un utilisateur avec ce nom existe déjà."],
            },
        )
        # check also that you cannot create a new user with a username being an existing email address
        new_data = self.julie_data.copy()
        new_data["username"] = self.julie_data["email"]
        new_data["email"] = "another_email@exemple.fr"
        response = self.client.post("/api/alpha/auth/users/", new_data)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json(),
            {
                "username": ["Un utilisateur avec ce nom existe déjà."],
            },
        )

        # check also that you cannot create a new user with an email being an existing username
        User.objects.create_user(username="old.account@exemple.fr")
        new_data = self.julie_data.copy()
        new_data["email"] = "old.account@exemple.fr"
        new_data["username"] = "another_username"
        response = self.client.post("/api/alpha/auth/users/", new_data)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json(),
            {
                "email": ["Un utilisateur avec cette adresse email existe déjà."],
            },
        )

    @mock.patch("api_alpha.endpoints.auth.create_user.validate_captcha")
    def test_existing_email_in_another_case_is_rejected(self, mock_validate_captcha):
        """
        Input: an account with the email "julie.b+test@exemple.com" exists; signup with
        the email "Julie.B+Test@Exemple.COM" and another username.
        Expected: 400 with the existing-email error only, still one account.
        """
        User.objects.create_user(username="julie", email="julie.b+test@exemple.com")
        data = {**self.julie_data, "email": "Julie.B+Test@Exemple.COM"}

        response = self.client.post("/api/alpha/auth/users/", data)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json(),
            {"email": ["Un utilisateur avec cette adresse email existe déjà."]},
        )
        self.assertEqual(User.objects.count(), 1)

    @mock.patch("api_alpha.endpoints.auth.create_user.validate_captcha")
    def test_username_equal_to_an_email_in_another_case_is_rejected(
        self, mock_validate_captcha
    ):
        """
        Input: an account with the email "julie.b+test@exemple.com" exists; signup with
        the username "JULIE.B+TEST@exemple.com" and a new email.
        Expected: 400 with the existing-username error only, still one account.
        """
        User.objects.create_user(username="julie", email="julie.b+test@exemple.com")
        data = {
            **self.julie_data,
            "username": "JULIE.B+TEST@exemple.com",
            "email": "another_email@exemple.fr",
        }

        response = self.client.post("/api/alpha/auth/users/", data)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json(),
            {"username": ["Un utilisateur avec ce nom existe déjà."]},
        )
        self.assertEqual(User.objects.count(), 1)

    @mock.patch("api_alpha.endpoints.auth.create_user.validate_captcha")
    def test_email_equal_to_a_username_in_another_case_is_rejected(
        self, mock_validate_captcha
    ):
        """
        Input: an account with the username "Julie.B@Exemple.com" exists; signup with
        the email "julie.b@exemple.com" and another username.
        Expected: 400 with the existing-email error only, still one account.
        """
        User.objects.create_user(username="Julie.B@Exemple.com")
        data = {**self.julie_data, "email": "julie.b@exemple.com"}

        response = self.client.post("/api/alpha/auth/users/", data)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json(),
            {"email": ["Un utilisateur avec cette adresse email existe déjà."]},
        )
        self.assertEqual(User.objects.count(), 1)

    @mock.patch("api_alpha.endpoints.auth.create_user.validate_captcha")
    def test_malformed_email_is_rejected(self, mock_validate_captcha):
        """
        Input: signups whose email is not an address ("juju", "julie@", "julie b@exemple.com",
        "julie@exemple").
        Expected: 400 with an error on the email field only, no user created, no email sent.
        """
        for malformed in ["juju", "julie@", "julie b@exemple.com", "julie@exemple"]:
            with self.subTest(email=malformed):
                data = {**self.julie_data, "email": malformed}
                with self.captureOnCommitCallbacks(execute=True):
                    response = self.client.post("/api/alpha/auth/users/", data)

                self.assertEqual(response.status_code, 400)
                self.assertEqual(
                    response.json(),
                    {"email": ["Saisissez une adresse e-mail valide."]},
                )
                self.assertFalse(User.objects.exists())
                self.assertEqual(len(mail.outbox), 0)

    @mock.patch("api_alpha.endpoints.auth.create_user.validate_captcha")
    def test_mandatory_info(self, mock_validate_captcha):
        data = {}
        response = self.client.post("/api/alpha/auth/users/", data)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json(),
            {
                "last_name": ["Ce champ est obligatoire."],
                "first_name": ["Ce champ est obligatoire."],
                "email": ["Ce champ est obligatoire."],
                "username": ["Ce champ est obligatoire."],
                "password": ["Ce champ est obligatoire."],
            },
        )

    @mock.patch("api_alpha.endpoints.auth.create_user.validate_captcha")
    def test_full_account_activation_scenario(self, mock_validate_captcha):
        # julie creates her account
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post("/api/alpha/auth/users/", self.julie_data)

        julie = User.objects.prefetch_related("profile").get(first_name="Julie")

        # the account is inactive
        self.assertFalse(julie.is_active)
        # but she has received an email
        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.to, [julie.email])
        self.assertTrue(
            email.alternatives, "error : email has no HTML version available"
        )

        html_content = email.alternatives[0][0]

        # the mail contains an activation link
        match = re.search(r'"([^"]+)"', html_content)
        self.assertIsNotNone(match, "No link found in email")
        activation_link = match.group(1)
        activation_link = urlparse(activation_link)
        activation_link = activation_link.path

        # Julie clicks on the link
        resp = self.client.get(activation_link)

        # She is redirected to the website where she will be notified of the activation success
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            resp["Location"],
            f"https://rnb.beta.gouv.fr/activation?status=success&email=julie.b%2Btest%40exemple.com",
        )

        # her account is now active!
        julie.refresh_from_db()
        self.assertTrue(julie.is_active)

    @mock.patch("api_alpha.endpoints.auth.create_user.validate_captcha")
    def test_dont_mess_with_activation_to(self, mock_validate_captcha):
        # julie creates her account
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post("/api/alpha/auth/users/", self.julie_data)

        julie = User.objects.prefetch_related("profile").get(first_name="Julie")

        # the account is inactive
        self.assertFalse(julie.is_active)
        # but she has received an email
        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.to, [julie.email])
        self.assertTrue(
            email.alternatives, "error : email has no HTML version available"
        )

        html_content = email.alternatives[0][0]

        # the mail contains an activation link
        match = re.search(r'"([^"]+)"', html_content)
        self.assertIsNotNone(match, "No link found in email")
        activation_link = match.group(1)
        activation_link = urlparse(activation_link)
        activation_link = activation_link.path

        # sneaky Julie modifies the token
        activation_link = activation_link[:-5]
        activation_link = activation_link + "xxxx/"

        # Julie clicks on the modified link
        resp = self.client.get(activation_link)

        # She is redirected to the website where she will be notified of the activation error
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            resp["Location"], "https://rnb.beta.gouv.fr/activation?status=error"
        )

        # her account is still inactive
        julie.refresh_from_db()
        self.assertFalse(julie.is_active)

    def _post_with_captcha(self, *, captcha_solution, data=None):
        with self.settings(ENABLE_CAPTCHA=True, ALTCHA_HMAC_SECRET=CAPTCHA_SECRET):
            return self.client.post(
                "/api/alpha/auth/users/",
                {**(data or self.julie_data), "captcha_solution": captcha_solution},
                format="json",
            )

    def _assert_captcha_refused(self, response):
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"detail": "Captcha verification failed"})
        self.assertFalse(User.objects.filter(first_name="Julie").exists())

    def test_when_captcha_is_valid(self):
        """Captcha on, payload solving a challenge signed with our secret: the
        user is created (201)."""
        response = self._post_with_captcha(captcha_solution=solved_captcha())
        self.assertEqual(response.status_code, 201)
        self.assertTrue(User.objects.filter(first_name="Julie").exists())

    def test_when_captcha_is_invalid(self):
        """Captcha on, a string that is not an ALTCHA payload: 400 "Captcha
        verification failed", no user."""
        self._assert_captcha_refused(
            self._post_with_captcha(captcha_solution="garbage")
        )

    def test_when_captcha_solution_is_missing_or_not_a_string(self):
        """Captcha on, captcha_solution missing, null, a JSON object or a number:
        400 "Captcha verification failed" (never a 500), no user."""
        for captcha_solution in [None, {"challenge": {}}, 42]:
            with self.subTest(captcha_solution=captcha_solution):
                self._assert_captcha_refused(
                    self._post_with_captcha(captcha_solution=captcha_solution)
                )
        with self.settings(ENABLE_CAPTCHA=True, ALTCHA_HMAC_SECRET=CAPTCHA_SECRET):
            response = self.client.post(
                "/api/alpha/auth/users/", self.julie_data, format="json"
            )
        self._assert_captcha_refused(response)

    def test_when_captcha_is_signed_with_another_secret(self):
        """Captcha on, payload of a challenge signed with another secret: 400,
        no user."""
        self._assert_captcha_refused(
            self._post_with_captcha(
                captcha_solution=solved_captcha(secret="other-secret")
            )
        )

    def test_when_captcha_has_expired(self):
        """Captcha on, payload of a challenge whose expiry is past: 400, no
        user."""
        self._assert_captcha_refused(
            self._post_with_captcha(
                captcha_solution=solved_captcha(expires_in_seconds=-1)
            )
        )

    def test_when_captcha_parameter_is_a_float(self):
        """Captcha on, a genuine payload whose cost or key length is sent as a
        float (1.0 for 1): 400, never a 500, no user. The signature still
        matches, the key derivation would raise."""
        for parameter in ["cost", "keyLength"]:
            with self.subTest(parameter=parameter):
                payload = json.loads(base64.b64decode(solved_captcha()))
                parameters = payload["challenge"]["parameters"]
                parameters[parameter] = float(parameters[parameter])
                self._assert_captcha_refused(
                    self._post_with_captcha(
                        captcha_solution=base64.b64encode(
                            json.dumps(payload).encode()
                        ).decode()
                    )
                )

    def test_same_captcha_is_accepted_until_it_expires(self):
        """Captcha on, the same valid payload posted for two different accounts:
        both are created (no record of used challenges, accepted ceiling)."""
        payload = solved_captcha()
        first = self._post_with_captcha(captcha_solution=payload)
        second = self._post_with_captcha(
            captcha_solution=payload,
            data={
                **self.julie_data,
                "email": "julie.b+replay@exemple.com",
                "username": "juju-replay",
            },
        )
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 201)

    def test_when_captcha_secret_is_missing_raises(self):
        """Captcha on and ALTCHA_HMAC_SECRET empty: ImproperlyConfigured is
        raised (a 500), no user."""
        with self.settings(ENABLE_CAPTCHA=True, ALTCHA_HMAC_SECRET=""):
            with self.assertRaises(ImproperlyConfigured):
                self.client.post(
                    "/api/alpha/auth/users/",
                    {**self.julie_data, "captcha_solution": solved_captcha()},
                )
        self.assertFalse(User.objects.filter(first_name="Julie").exists())

    @mock.patch("batid.tasks.create_sandbox_user.delay")
    @mock.patch("api_alpha.endpoints.auth.create_user.is_captcha_valid")
    def test_skips_captcha_if_disabled(self, mock_is_captcha_valid, _):
        with self.settings(ENABLE_CAPTCHA=False):
            mock_is_captcha_valid.return_value = False
            response = self.client.post("/api/alpha/auth/users/", self.julie_data)
            self.assertEqual(response.status_code, 201)
            self.assertTrue(User.objects.filter(first_name="Julie").exists())

    @mock.patch("api_alpha.endpoints.auth.create_user.validate_captcha")
    def test_is_active_by_default_in_sandbox(self, mock_validate_captcha):
        with self.settings(ENVIRONMENT="sandbox"):
            data = self.julie_data.copy()
            response = self.client.post("/api/alpha/auth/users/", data)
            self.assertEqual(response.status_code, 201)
            user = User.objects.get(first_name="Julie")
            self.assertTrue(user.is_active)

    @mock.patch("batid.tasks.create_sandbox_user.delay")
    @mock.patch("api_alpha.endpoints.auth.create_user.validate_captcha")
    def test_account_creation_forwarded_to_sandbox(
        self, mock_validate_captcha, mock_create_sandbox_user
    ):
        with self.settings(
            ENVIRONMENT="production",
            HAS_SANDBOX=True,
            SANDBOX_URL="https://sandbox.example.test",
        ):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post("/api/alpha/auth/users/", self.julie_data)
                self.assertEqual(response.status_code, 201)

            # The task is queued on commit, so it is only sent once the block exits.
            expected_user_data = {
                "first_name": self.julie_data["first_name"],
                "last_name": self.julie_data["last_name"],
                "email": self.julie_data["email"],
                "username": self.julie_data["username"],
                "job_title": self.julie_data.get("job_title"),
            }
            mock_create_sandbox_user.assert_called_once_with(expected_user_data)

            self.assertTrue(User.objects.filter(first_name="Julie").exists())

    @mock.patch("batid.tasks.create_sandbox_user.delay")
    @mock.patch("api_alpha.endpoints.auth.create_user.validate_captcha")
    def test_no_additional_params_are_sent_to_sandbox(
        self, mock_validate_captcha, mock_create_sandbox_user
    ):
        with self.settings(
            ENVIRONMENT="production",
            HAS_SANDBOX=True,
            SANDBOX_URL="https://sandbox.example.test",
        ):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    "/api/alpha/auth/users/",
                    {**self.julie_data, "captcha_solution": "valid_solution"},
                )
                self.assertEqual(response.status_code, 201)

            # The task is queued on commit, so it is only sent once the block exits.
            expected_user_data = {
                "first_name": self.julie_data["first_name"],
                "last_name": self.julie_data["last_name"],
                "email": self.julie_data["email"],
                "username": self.julie_data["username"],
                "job_title": self.julie_data.get("job_title"),
            }
            mock_create_sandbox_user.assert_called_once_with(expected_user_data)

            self.assertTrue(User.objects.filter(first_name="Julie").exists())

    @mock.patch("batid.tasks.create_sandbox_user.delay")
    @mock.patch("api_alpha.endpoints.auth.create_user.validate_captcha")
    def test_works_with_empty_job_title(
        self, mock_validate_captcha, mock_create_sandbox_user
    ):
        self.julie_data = {
            "last_name": "B",
            "first_name": "Julie",
            "email": "julie.b+test@exemple.com",
            "username": "juju",
            "password": "tajine1234!",
            "job_title": None,
        }
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                "/api/alpha/auth/users/",
                self.julie_data,
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 201)
        julie = User.objects.prefetch_related("profile").get(first_name="Julie")
        self.assertEqual(julie.last_name, "B")
        self.assertEqual(julie.email, "julie.b+test@exemple.com")
        # we check the password is properly hashed
        self.assertNotEqual(julie.password, "tajine")
        self.assertIsNotNone(julie.password)
        self.assertEqual(julie.username, "juju")
        self.assertEqual(julie.profile.job_title, None)
        # Julie is a contributor
        self.assertTrue(
            julie.groups.filter(name=settings.CONTRIBUTORS_GROUP_NAME).exists()
        )
        # Keys are created by the user on "Mes clés d'API", not at signup
        self.assertFalse(ApiKey.objects.filter(user=julie).exists())

        # the user is not active yet
        self.assertFalse(julie.is_active)
        # activation email has been sent
        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.to, [julie.email])

    @mock.patch("batid.tasks.create_sandbox_user.delay")
    @mock.patch("api_alpha.endpoints.auth.create_user.validate_captcha")
    def test_password_requirements(
        self, mock_validate_captcha, mock_create_sandbox_user
    ):
        self.julie_data = {
            "last_name": "Beach",
            "first_name": "Julie",
            "email": "Superjuju+test@exemple.com",
            "username": "juju",
            "password": "Superjuju+test@exemple.com",
            "job_title": None,
        }
        response = self.client.post(
            "/api/alpha/auth/users/",
            self.julie_data,
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertDictEqual(
            response.json(),
            {
                "password": [
                    "Le mot de passe est trop semblable au champ « adresse électronique »."
                ]
            },
        )

        self.julie_data["password"] = "Julie"
        response = self.client.post(
            "/api/alpha/auth/users/",
            self.julie_data,
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertDictEqual(
            response.json(),
            {
                "password": [
                    "Le mot de passe est trop semblable au champ « prénom ».",
                    "Ce mot de passe est trop court. Il doit contenir au minimum 8 caractères.",
                    "Ce mot de passe est trop courant.",
                ]
            },
        )

        self.julie_data["password"] = "15487922584"
        response = self.client.post(
            "/api/alpha/auth/users/",
            self.julie_data,
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertDictEqual(
            response.json(),
            {"password": ["Ce mot de passe est entièrement numérique."]},
        )
