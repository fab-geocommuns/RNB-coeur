import datetime
import json
import smtplib
import uuid
from unittest.mock import patch

from batid.models import Organization
from batid.models.building import Building
from batid.services.email import build_monthly_leaderboard_email
from batid.services.leaderboard import (
    get_monthly_edit_leaderboard,
    get_monthly_new_users,
    send_monthly_leaderboard_emails,
)
from batid.services.tchap import TchapLevel
from batid.tasks import (
    send_monthly_leaderboard_emails as send_monthly_leaderboard_emails_task,
)
from batid.tests.factories.users import ContributorUserFactory
from batid.utils.date import french_month_year_label
from django.contrib.auth.models import User
from django.contrib.gis.geos import GEOSGeometry
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.core.mail.backends import locmem
from django.test import TestCase, override_settings
from django.utils import timezone

SIMPLE_POLYGON = GEOSGeometry(
    json.dumps(
        {
            "type": "Polygon",
            "coordinates": [[[0, 0], [0, 0.001], [0.001, 0.001], [0.001, 0], [0, 0]]],
        }
    )
)

OTHER_POLYGON = GEOSGeometry(
    json.dumps(
        {
            "type": "Polygon",
            "coordinates": [[[1, 1], [1, 1.001], [1.001, 1.001], [1.001, 1], [1, 1]]],
        }
    )
)


# We do NOT use freezegun for tests that query batid_building_with_history.sys_period.
# That column is set by a PostgreSQL versioning() trigger using CURRENT_TIMESTAMP,
# which is unaffected by Python's freezegun. Using freeze_time would create a mismatch
# between the month queried (frozen) and the actual sys_period stored by PostgreSQL (real time).
@override_settings(MAX_BUILDING_AREA=float("inf"))
class LeaderboardQueryTestCase(TestCase):
    def test_leaderboard_counts_distinct_events(self):
        """
        Input: user A creates 1 building then updates it (2 contribution events); user B creates 1 building (1 contribution event).
        Expected: user A has edit_count=2, user B has edit_count=1, ordered desc.
        """
        now = timezone.now()
        user_a = ContributorUserFactory(username="user_a", email="a@example.com")
        user_b = ContributorUserFactory(username="user_b", email="b@example.com")

        b1 = Building.create_new(
            user=user_a,
            event_origin={"source": "contribution"},
            status="constructed",
            addresses_cle_interop=[],
            shape=SIMPLE_POLYGON,
            ext_ids=[],
        )
        b1.update(
            user=user_a,
            event_origin={"source": "contribution"},
            status="demolished",
            addresses_cle_interop=None,
            shape=None,
        )
        Building.create_new(
            user=user_b,
            event_origin={"source": "contribution"},
            status="constructed",
            addresses_cle_interop=[],
            shape=OTHER_POLYGON,
            ext_ids=[],
        )

        results = get_monthly_edit_leaderboard(now.year, now.month)

        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["username"], "user_a")
        self.assertEqual(results[0]["edit_count"], 2)
        self.assertEqual(results[1]["username"], "user_b")
        self.assertEqual(results[1]["edit_count"], 1)

    def test_leaderboard_includes_organization_name(self):
        """
        Input: user A belongs to organization "Mairie de Test", user B has no organization; each has 1 contribution event.
        Expected: user A's row has organization_name="Mairie de Test", user B's row has organization_name=None.
        """
        now = timezone.now()
        user_a = ContributorUserFactory(username="user_a", email="a@example.com")
        user_b = ContributorUserFactory(username="user_b", email="b@example.com")
        organization = Organization.objects.create(name="Mairie de Test")
        user_a.profile.organization = organization
        user_a.profile.save()

        for user, shape in [(user_a, SIMPLE_POLYGON), (user_b, OTHER_POLYGON)]:
            Building.create_new(
                user=user,
                event_origin={"source": "contribution"},
                status="constructed",
                addresses_cle_interop=[],
                shape=shape,
                ext_ids=[],
            )

        results = get_monthly_edit_leaderboard(now.year, now.month)

        by_username = {row["username"]: row for row in results}
        self.assertEqual(len(results), 2)
        self.assertEqual(by_username["user_a"]["organization_name"], "Mairie de Test")
        self.assertIsNone(by_username["user_b"]["organization_name"])

    def test_leaderboard_excludes_other_months(self):
        """
        Input: 1 building created now with source=contribution.
        Expected: current month query returns 1 result; next month query returns 0.
        """
        now = timezone.now()
        next_month = now.month % 12 + 1
        next_year = now.year + (1 if now.month == 12 else 0)

        user = ContributorUserFactory(username="user_c", email="c@example.com")
        Building.create_new(
            user=user,
            event_origin={"source": "contribution"},
            status="constructed",
            addresses_cle_interop=[],
            shape=SIMPLE_POLYGON,
            ext_ids=[],
        )

        results = get_monthly_edit_leaderboard(now.year, now.month)
        self.assertEqual(len(results), 1)

        results_next = get_monthly_edit_leaderboard(next_year, next_month)
        self.assertEqual(len(results_next), 0)

    def test_leaderboard_excludes_non_contribution_source(self):
        """
        Input: 1 building created by a logged-in user with event_origin source != 'contribution'.
        Expected: leaderboard is empty (non-contribution edits are excluded).
        """
        now = timezone.now()
        user = ContributorUserFactory(
            username="user_import", email="import@example.com"
        )
        Building.create_new(
            user=user,
            event_origin={"source": "import"},
            status="constructed",
            addresses_cle_interop=[],
            shape=SIMPLE_POLYGON,
            ext_ids=[],
        )

        results = get_monthly_edit_leaderboard(now.year, now.month)
        self.assertEqual(len(results), 0)

    def test_leaderboard_excludes_null_event_user(self):
        """
        Input: 1 building whose event_user is null (e.g. an automated edit), with a
        'import' event_origin.
        Expected: leaderboard is empty (rows without event_user are excluded by the
        INNER JOIN on auth_user).
        """
        now = timezone.now()
        Building.objects.create(
            rnb_id="BDGNOUSER001",
            shape=SIMPLE_POLYGON,
            point=SIMPLE_POLYGON.point_on_surface,
            status="constructed",
            event_type="creation",
            event_id=uuid.uuid4(),
            event_origin={"source": "import"},
            event_user=None,
            is_active=True,
            addresses_internal_id=[],
            ext_ids=[],
        )

        results = get_monthly_edit_leaderboard(now.year, now.month)
        self.assertEqual(len(results), 0)

    def test_get_monthly_new_users(self):
        """
        Input: user A joined this month (default), user B's date_joined set to last month.
        Expected: this month query returns user A only; last month query returns user B only.
        """
        now = timezone.now()
        last_month_num = (now.month - 2) % 12 + 1
        last_month_year = now.year - (1 if now.month == 1 else 0)

        user_joined_this_month = User.objects.create_user(
            username="user_d", email="d@example.com"
        )
        user_last_month = User.objects.create_user(
            username="user_e", email="e@example.com"
        )

        last_month_date = datetime.datetime(
            last_month_year, last_month_num, 15, tzinfo=datetime.timezone.utc
        )
        User.objects.filter(pk=user_last_month.pk).update(date_joined=last_month_date)

        # check this month new user
        this_month_users = get_monthly_new_users(now.year, now.month)
        self.assertIn(user_joined_this_month, this_month_users)
        self.assertNotIn(user_last_month, this_month_users)

        # check last month new user
        last_month_users = get_monthly_new_users(last_month_year, last_month_num)
        self.assertNotIn(user_joined_this_month, last_month_users)
        self.assertIn(user_last_month, last_month_users)


# We do NOT use freezegun for tests that query batid_building_with_history.sys_period.
# That column is set by a PostgreSQL versioning() trigger using CURRENT_TIMESTAMP,
# which is unaffected by Python's freezegun. Using freeze_time would create a mismatch
# between the month queried (frozen) and the actual sys_period stored by PostgreSQL (real time).
@override_settings(
    MAX_BUILDING_AREA=float("inf"),
    RNB_SEND_ADDRESS="rnb@example.com",
    RNB_REPLY_TO_ADDRESS="reply@example.com",
)
class LeaderboardEmailTestCase(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.year = self.now.year
        self.month = self.now.month
        self.month_label = french_month_year_label(self.year, self.month)

        # alice joined last month so she doesn't count as a new user this month
        self.alice = ContributorUserFactory(username="alice", email="alice@example.com")
        last_month_num = (self.month - 2) % 12 + 1
        last_month_year = self.year - (1 if self.month == 1 else 0)
        User.objects.filter(pk=self.alice.pk).update(
            date_joined=datetime.datetime(
                last_month_year, last_month_num, 1, tzinfo=datetime.timezone.utc
            )
        )
        # 1 create + 4 updates = 5 distinct contribution events for alice this month
        b = Building.create_new(
            user=self.alice,
            event_origin={"source": "contribution"},
            status="constructed",
            addresses_cle_interop=[],
            shape=SIMPLE_POLYGON,
            ext_ids=[],
        )
        for status in ["demolished", "constructed", "demolished", "constructed"]:
            b.update(
                user=self.alice,
                event_origin={"source": "contribution"},
                status=status,
                addresses_cle_interop=None,
                shape=None,
            )

    def test_build_monthly_leaderboard_email_has_no_recipient(self):
        """
        Input: current year/month.
        Expected: returned EmailMultiAlternatives has to=[] (no recipient pre-set).
        """
        msg = build_monthly_leaderboard_email(self.year, self.month)

        self.assertEqual(msg.to, [])

    def test_build_monthly_leaderboard_email(self):
        """
        Input: current year/month; alice has 5 contribution edits, no new users this month.
        Expected: EmailMultiAlternatives with subject and HTML body containing month label,
        alice's username, and edit count 5.
        """
        msg = build_monthly_leaderboard_email(self.year, self.month)

        self.assertIsInstance(msg, EmailMultiAlternatives)
        self.assertIn(self.month_label, msg.subject)
        html_body = str(msg.alternatives[0][0])
        self.assertIn("alice", html_body)
        self.assertIn("5", html_body)
        self.assertIn(self.month_label, html_body)

    def test_build_monthly_leaderboard_email_with_new_users(self):
        """
        Input: current year/month; alice has 5 edits; bob and charlie joined this month.
        Expected: HTML body contains "Bienvenue aux nouveaux inscrits" and both new usernames.
        """
        ContributorUserFactory(username="bob", email="bob@example.com")
        ContributorUserFactory(username="charlie", email="charlie@example.com")

        msg = build_monthly_leaderboard_email(self.year, self.month)

        html_body = str(msg.alternatives[0][0])
        self.assertIn("Bienvenue aux nouveaux inscrits", html_body)
        self.assertIn("bob", html_body)
        self.assertIn("charlie", html_body)

    def test_build_monthly_leaderboard_email_with_organization_names(self):
        """
        Input: current year/month; alice (5 edits) belongs to "Mairie de Test"; new user bob belongs to "IGN"; new user charlie has no organization.
        Expected: HTML body contains "alice (Mairie de Test)", "bob (IGN)" and "charlie" without parentheses.
        """
        self.alice.profile.organization = Organization.objects.create(
            name="Mairie de Test"
        )
        self.alice.profile.save()
        bob = ContributorUserFactory(username="bob", email="bob@example.com")
        bob.profile.organization = Organization.objects.create(name="IGN")
        bob.profile.save()
        ContributorUserFactory(username="charlie", email="charlie@example.com")

        msg = build_monthly_leaderboard_email(self.year, self.month)

        html_body = str(msg.alternatives[0][0])
        self.assertIn("alice (Mairie de Test)", html_body)
        self.assertIn("bob (IGN)", html_body)
        self.assertIn("charlie", html_body)
        self.assertNotIn("charlie (", html_body)

    def test_build_monthly_leaderboard_email_no_new_users(self):
        """
        Input: current year/month; alice has 5 edits, no users joined this month.
        Expected: HTML body does not contain "Bienvenue aux nouveaux inscrits".
        """
        msg = build_monthly_leaderboard_email(self.year, self.month)

        html_body = str(msg.alternatives[0][0])
        self.assertNotIn("Bienvenue aux nouveaux inscrits", html_body)

    def test_send_monthly_leaderboard_emails_single_recipient(self):
        """
        Input: previous month patched to the current month; alice (non-staff, joined last month) is the only editor; no staff, no new users.
        Expected: exactly 1 email sent to alice; returned summary uses the singular "1 envoi pour <mois>".
        """
        with patch(
            "batid.services.leaderboard.previous_month",
            return_value=(self.year, self.month),
        ):
            result = send_monthly_leaderboard_emails()

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["alice@example.com"])
        self.assertEqual(
            result.summary, f"1 envoyé, 0 en échec pour {self.month_label}"
        )
        self.assertEqual(result.failed_user_ids, [])


class FlakySMTPBackend(locmem.EmailBackend):
    """
    locmem backend that behaves like an SMTP connection: counts the connections
    opened, refuses the recipients listed in `refused`, and refuses to open more
    than `max_opens` connections. State is class-level so tests can read it.
    """

    opened = 0
    refused: set[str] = set()
    max_opens: int | None = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.is_open = False

    def open(self):
        if self.is_open:
            return False
        cls = type(self)
        if cls.max_opens is not None and cls.opened >= cls.max_opens:
            raise smtplib.SMTPConnectError(421, "Service not available")
        cls.opened += 1
        self.is_open = True
        return True

    def close(self):
        self.is_open = False

    def send_messages(self, messages):
        for message in messages:
            refused = set(message.to) & type(self).refused
            if refused:
                raise smtplib.SMTPRecipientsRefused(
                    {email: (550, b"Mailbox unavailable") for email in refused}
                )
        return super().send_messages(messages)


@override_settings(
    MAX_BUILDING_AREA=float("inf"),
    EMAIL_BACKEND="batid.tests.test_leaderboard.FlakySMTPBackend",
)
class LeaderboardSendingTestCase(TestCase):
    """
    Sending loop of the monthly leaderboard email. The recipients are alice (the
    only editor of the month) and 5 staff members whose emails are created out
    of alphabetical order.
    """

    STAFF_EMAILS = [
        "emma@example.com",
        "bob@example.com",
        "dave@example.com",
        "carol@example.com",
        "fred@example.com",
    ]

    def setUp(self):
        FlakySMTPBackend.opened = 0
        FlakySMTPBackend.refused = set()
        FlakySMTPBackend.max_opens = None

        now = timezone.now()
        self.year, self.month = now.year, now.month
        self.month_label = french_month_year_label(self.year, self.month)

        alice = ContributorUserFactory(username="alice", email="alice@example.com")
        # alice joined before this month, the staff did too: no new users
        User.objects.filter(pk=alice.pk).update(
            date_joined=datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc)
        )
        Building.create_new(
            user=alice,
            event_origin={"source": "contribution"},
            status="constructed",
            addresses_cle_interop=[],
            shape=SIMPLE_POLYGON,
            ext_ids=[],
        )
        self.staff = {}
        for email in self.STAFF_EMAILS:
            self.staff[email] = User.objects.create(
                username=email.split("@")[0],
                email=email,
                is_staff=True,
                date_joined=datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc),
            )
        self.all_emails = sorted(["alice@example.com", *self.STAFF_EMAILS])

        self.previous_month = patch(
            "batid.services.leaderboard.previous_month",
            return_value=(self.year, self.month),
        )
        self.previous_month.start()
        self.addCleanup(self.previous_month.stop)

    def received_by(self, email):
        return sum(1 for message in mail.outbox if message.to == [email])

    def test_one_failure_does_not_block_the_others(self):
        """
        Input: the SMTP server refuses carol, placed in the middle of the 6 recipients.
        Expected: each other recipient gets exactly 1 email, carol gets none; the
        report counts 5 sent and 1 failure and gives carol's user id (not her email).
        """
        FlakySMTPBackend.refused = {"carol@example.com"}

        with self.assertLogs("batid.services.leaderboard", level="ERROR"):
            result = send_monthly_leaderboard_emails()

        for email in self.all_emails:
            expected = 0 if email == "carol@example.com" else 1
            self.assertEqual(self.received_by(email), expected, email)
        self.assertEqual(
            result.summary, f"5 envoyés, 1 en échec pour {self.month_label}"
        )
        self.assertEqual(result.failed_user_ids, [self.staff["carol@example.com"].id])

    @patch("batid.tasks.notify_tech")
    def test_invalid_address_is_skipped(self, notify):
        """
        Input: a staff member with a malformed address ("dan@example") sits in the
        middle of the 7 recipients; the task runs.
        Expected: the malformed address is not tried; each of the 6 others gets
        exactly 1 email; the summary counts 1 ignored address and the Tchap alert
        gives the user's id, never an address.
        """
        dan = User.objects.create(
            username="dan",
            email="dan@example",
            is_staff=True,
            date_joined=datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc),
        )

        result = send_monthly_leaderboard_emails_task.apply()

        summary = (
            f"6 envoyés, 0 en échec, 1 ignorée (adresse invalide) "
            f"pour {self.month_label}"
        )
        self.assertEqual(result.result, summary)
        self.assertEqual(self.received_by("dan@example"), 0)
        for email in self.all_emails:
            self.assertEqual(self.received_by(email), 1, email)
        notify.assert_called_once_with(
            level=TchapLevel.ALERT,
            title="Mail mensuel du classement",
            details=[
                ("Bilan", summary),
                ("Utilisateurs à l'adresse invalide (id)", str(dan.id)),
            ],
        )
        self.assertNotIn("@", str(notify.call_args))

    def test_all_emails_use_one_connection(self):
        """
        Input: 6 recipients, no SMTP error.
        Expected: 6 emails sent over a single SMTP connection.
        """
        send_monthly_leaderboard_emails()

        self.assertEqual(len(mail.outbox), 6)
        self.assertEqual(FlakySMTPBackend.opened, 1)

    def test_reconnects_after_a_failure(self):
        """
        Input: the SMTP server refuses bob (2nd recipient).
        Expected: the connection is reset after the failure and a second one sends
        the remaining 4 emails: 2 connections in total.
        """
        FlakySMTPBackend.refused = {"bob@example.com"}

        with self.assertLogs("batid.services.leaderboard", level="ERROR"):
            send_monthly_leaderboard_emails()

        self.assertEqual(len(mail.outbox), 5)
        self.assertEqual(FlakySMTPBackend.opened, 2)

    def test_remaining_emails_failed_when_reconnection_fails(self):
        """
        Input: the SMTP server refuses bob (2nd recipient), then refuses any new connection.
        Expected: only alice gets the email; bob and the 4 next recipients count as
        failures, with their user ids; no email is attempted after the reconnection failed.
        """
        FlakySMTPBackend.refused = {"bob@example.com"}
        FlakySMTPBackend.max_opens = 1

        with self.assertLogs("batid.services.leaderboard", level="ERROR"):
            result = send_monthly_leaderboard_emails()

        self.assertEqual([m.to for m in mail.outbox], [["alice@example.com"]])
        self.assertEqual(
            result.summary, f"1 envoyé, 5 en échec pour {self.month_label}"
        )
        self.assertEqual(
            result.failed_user_ids, sorted(user.id for user in self.staff.values())
        )

    def test_recipients_are_sorted(self):
        """
        Input: 6 recipients, staff created out of alphabetical order.
        Expected: the emails leave in alphabetical order of the recipient address,
        so two runs always send in the same order.
        """
        send_monthly_leaderboard_emails()

        self.assertEqual([m.to[0] for m in mail.outbox], self.all_emails)

    @patch("batid.tasks.notify_tech")
    def test_task_reports_failures_to_tchap(self, notify):
        """
        Input: the task runs, the SMTP server refuses carol.
        Expected: the task succeeds with the summary; the Tchap report is an alert
        with the summary and carol's user id, and no email address.
        """
        FlakySMTPBackend.refused = {"carol@example.com"}

        with self.assertLogs("batid.services.leaderboard", level="ERROR"):
            result = send_monthly_leaderboard_emails_task.apply()

        summary = f"5 envoyés, 1 en échec pour {self.month_label}"
        self.assertEqual(result.state, "SUCCESS")
        self.assertEqual(result.result, summary)
        notify.assert_called_once_with(
            level=TchapLevel.ALERT,
            title="Mail mensuel du classement",
            details=[
                ("Bilan", summary),
                (
                    "Utilisateurs en échec (id)",
                    str(self.staff["carol@example.com"].id),
                ),
            ],
        )
        self.assertNotIn("@", str(notify.call_args))

    @patch("batid.tasks.notify_tech", side_effect=Exception("tchap down"))
    def test_task_tchap_down_sends_each_email_once(self, notify):
        """
        Input: the task runs, every email goes through, then the Tchap report raises.
        Expected: the task succeeds, each recipient gets exactly 1 email.
        """
        with self.assertLogs("batid.tasks", level="ERROR"):
            result = send_monthly_leaderboard_emails_task.apply()

        self.assertEqual(result.state, "SUCCESS")
        for email in self.all_emails:
            self.assertEqual(self.received_by(email), 1, email)

    @patch("batid.services.tchap.notify_tech")
    @patch.object(send_monthly_leaderboard_emails_task, "retry")
    @patch(
        "batid.services.leaderboard.send_monthly_leaderboard_emails",
        side_effect=Exception("unexpected"),
    )
    def test_task_never_retries(self, send, retry, failure_notify):
        """
        Input: the sending service raises.
        Expected: the task has no autoretry, it fails once without retry and the
        service is called once.
        """
        self.assertFalse(
            getattr(send_monthly_leaderboard_emails_task, "autoretry_for", ())
        )

        result = send_monthly_leaderboard_emails_task.apply()

        self.assertEqual(result.state, "FAILURE")
        retry.assert_not_called()
        send.assert_called_once()
