import re
from unittest import mock
from urllib.parse import urlparse

import requests
from api_alpha.endpoints.auth.create_user import GeoCaptchaUnavailable
from django.conf import settings
from django.contrib.auth.models import Group, User
from django.core import mail
from rest_framework.authtoken.models import Token
from rest_framework.test import APITestCase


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
        # Julie is a contributor and has a token
        self.assertTrue(
            julie.groups.filter(name=settings.CONTRIBUTORS_GROUP_NAME).exists()
        )
        self.assertTrue(Token.objects.filter(user=julie).exists)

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

    def _post_with_captcha(self, captcha_solution):
        with self.settings(
            ENABLE_CAPTCHA=True,
            GEOCAPTCHA_APP_ID="test-app",
            GEOCAPTCHA_API_KEY="test-key",
        ):
            return self.client.post(
                "/api/alpha/auth/users/",
                {**self.julie_data, "captcha_solution": captcha_solution},
                content_type="application/json",
            )

    def _assert_captcha_refused(self, response):
        self.assertEqual(response.status_code, 400)
        self.assertIn("Captcha verification failed", response.json()["detail"])
        self.assertFalse(User.objects.filter(first_name="Julie").exists())

    @mock.patch("batid.tasks.create_sandbox_user.delay")
    @mock.patch("api_alpha.endpoints.auth.create_user.requests.get")
    def test_when_captcha_is_valid(self, mock_get, _):
        """
        Input: a well-formed token that Géocaptcha validates (200, result true).
        Expected: 201 and the user is created; the validation call carries the token in the
        URL, both credential headers, a timeout and no redirect following.
        """
        mock_get.return_value = mock.Mock(
            status_code=200, json=mock.Mock(return_value={"result": True})
        )

        response = self._post_with_captcha("aBc-1_2.dEf")

        self.assertEqual(response.status_code, 201)
        self.assertTrue(User.objects.filter(first_name="Julie").exists())
        mock_get.assert_called_once_with(
            "https://geocaptcha.ign.fr/api/v1/challenge/aBc-1_2.dEf/validation",
            headers={"x-app-id": "test-app", "x-api-key": "test-key"},
            timeout=10,
            allow_redirects=False,
        )

    @mock.patch("api_alpha.endpoints.auth.create_user.requests.get")
    def test_when_captcha_is_not_solved(self, mock_get):
        """
        Input: a token that Géocaptcha does not validate (200, result false).
        Expected: 400 "Captcha verification failed", no user created.
        """
        mock_get.return_value = mock.Mock(
            status_code=200, json=mock.Mock(return_value={"result": False})
        )

        self._assert_captcha_refused(self._post_with_captcha("abc"))

    @mock.patch("api_alpha.endpoints.auth.create_user.requests.get")
    def test_when_captcha_token_is_rejected(self, mock_get):
        """
        Input: a token Géocaptcha cannot read, does not know or considers expired (HTTP 400).
        Expected: 400 "Captcha verification failed", no user created.
        """
        mock_get.return_value = mock.Mock(status_code=400)

        self._assert_captcha_refused(self._post_with_captcha("abc"))

    @mock.patch("api_alpha.endpoints.auth.create_user.requests.get")
    def test_when_geocaptcha_refuses_credentials_raises(self, mock_get):
        """
        Input: Géocaptcha answers 403 (wrong application id or key).
        Expected: GeoCaptchaUnavailable is raised without the token in its message, no user
        created.
        """
        mock_get.return_value = mock.Mock(status_code=403)

        with self.assertRaises(GeoCaptchaUnavailable) as raised:
            self._post_with_captcha("secret-token")

        self.assertNotIn("secret-token", str(raised.exception))
        self.assertFalse(User.objects.filter(first_name="Julie").exists())

    @mock.patch("api_alpha.endpoints.auth.create_user.requests.get")
    def test_when_geocaptcha_answers_200_without_json_raises(self, mock_get):
        """
        Input: Géocaptcha answers 200 with an HTML body.
        Expected: GeoCaptchaUnavailable is raised, no user created.
        """
        response = requests.Response()
        response.status_code = 200
        response._content = b"<html></html>"
        mock_get.return_value = response

        with self.assertRaises(GeoCaptchaUnavailable):
            self._post_with_captcha("abc")

        self.assertFalse(User.objects.filter(first_name="Julie").exists())

    @mock.patch("api_alpha.endpoints.auth.create_user.requests.get")
    def test_when_geocaptcha_answers_200_with_an_unexpected_body_raises(self, mock_get):
        """
        Input: Géocaptcha answers 200 with JSON that is not an object holding a boolean result.
        Expected: GeoCaptchaUnavailable is raised for each, no user created.
        """
        for body in ([], {}, None, {"success": True}, {"result": "true"}):
            with self.subTest(body=body):
                mock_get.return_value = mock.Mock(
                    status_code=200, json=mock.Mock(return_value=body)
                )

                with self.assertRaises(GeoCaptchaUnavailable):
                    self._post_with_captcha("abc")

                self.assertFalse(User.objects.filter(first_name="Julie").exists())

    @mock.patch("api_alpha.endpoints.auth.create_user.requests.get")
    def test_when_captcha_token_is_missing_or_malformed(self, mock_get):
        """
        Input: no token, a non-string token, path segments and a token over 4096 characters.
        Expected: 400 "Captcha verification failed" for each, without calling Géocaptcha.
        """
        for captcha_solution in [None, "", 123, ["abc"], "..", "../x", "a" * 4097]:
            with self.subTest(captcha_solution=captcha_solution):
                self._assert_captcha_refused(self._post_with_captcha(captcha_solution))

        mock_get.assert_not_called()

    def test_when_captcha_configuration_is_erroneous_raises_assertion_error(self):
        """
        Input: captcha enabled while the Géocaptcha application id and key are missing.
        Expected: AssertionError, the signup never passes silently.
        """
        with self.settings(
            ENABLE_CAPTCHA=True,
            GEOCAPTCHA_APP_ID=None,
            GEOCAPTCHA_API_KEY=None,
        ):
            with self.assertRaises(AssertionError):
                self.client.post("/api/alpha/auth/users/", self.julie_data)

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
        # Julie is a contributor and has a token
        self.assertTrue(
            julie.groups.filter(name=settings.CONTRIBUTORS_GROUP_NAME).exists()
        )
        self.assertTrue(Token.objects.filter(user=julie).exists)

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
