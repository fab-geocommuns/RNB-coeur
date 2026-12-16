from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.test import TestCase


class UserEmailUniqueCaseInsensitiveTest(TestCase):
    def setUp(self):
        User.objects.create_user("marie", email="marie@agglo.fr")

    def test_same_email_in_another_case_is_refused(self):
        """
        Input: an account with "marie@agglo.fr" exists; another account is created
        with "Marie@Agglo.FR".
        Expected: the database refuses it with an IntegrityError, one account left.
        """
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                User.objects.create_user("marie2", email="Marie@Agglo.FR")

        self.assertEqual(User.objects.count(), 1)

    def test_different_email_is_accepted(self):
        """
        Input: an account with "marie@agglo.fr" exists; another account is created
        with "paul@agglo.fr".
        Expected: both accounts exist.
        """
        User.objects.create_user("paul", email="paul@agglo.fr")

        self.assertEqual(User.objects.count(), 2)
