import logging
from dataclasses import dataclass, field

from batid.services.user import get_staff_emails
from batid.utils.date import french_month_year_label, month_bounds, previous_month
from batid.utils.db import dictfetchall
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.mail import EmailMessage, get_connection
from django.core.mail.backends.base import BaseEmailBackend
from django.core.validators import validate_email
from django.db import connection

logger = logging.getLogger(__name__)


@dataclass
class LeaderboardSendReport:
    summary: str
    failed_count: int = 0
    # Ids of the users whose email failed. Ids, not emails, so the report can go to Tchap.
    failed_user_ids: list[int] = field(default_factory=list)
    # Malformed addresses, not tried
    skipped_count: int = 0
    skipped_user_ids: list[int] = field(default_factory=list)


def get_monthly_edit_leaderboard(year: int, month: int) -> list[dict]:
    """
    Input: year and month (e.g. 2026, 2 for February 2026).
    Returns: list of dicts sorted by edit_count desc, e.g.:
        [{"username": "alice", "email": "alice@example.com", "organization_name": "Mairie de Paris", "edit_count": 42}, ...]
    organization_name is None when the user has no organization.
    A single event_id touching N buildings counts as 1 edit.
    Excludes rows with no event_user.
    """
    start, end = month_bounds(year, month)

    with connection.cursor() as cursor:

        cursor.execute("SET statement_timeout = 600000;")

        q = """
            SELECT u.username, u.email, o.name as organization_name, COUNT(DISTINCT bdg.event_id) as edit_count
            FROM batid_building_with_history bdg
            INNER JOIN auth_user u on u.id = bdg.event_user_id
            LEFT JOIN batid_userprofile up on up.user_id = u.id
            LEFT JOIN batid_organization o on o.id = up.organization_id
            WHERE lower(bdg.sys_period) >= %(start)s AND lower(bdg.sys_period) < %(end)s
            AND bdg.event_origin ->> 'source' = 'contribution'
            GROUP BY u.username, u.email, o.name
            ORDER BY edit_count DESC;
        """

        params = {"start": start, "end": end}

        return dictfetchall(cursor, q, params)


def get_monthly_new_users(year: int, month: int):
    """
    Input: year and month.
    Returns: User queryset of non-staff users who joined in the given month and have an email.
    """
    start, end = month_bounds(year, month)
    return (
        User.objects.filter(
            date_joined__gte=start,
            date_joined__lt=end,
            is_staff=False,
        )
        .exclude(email="")
        .select_related("profile__organization")
    )


def send_monthly_leaderboard_emails() -> LeaderboardSendReport:
    """
    Computes the leaderboard for the previous month and sends an email to each eligible recipient
    (users who edited the RNB or created an account that month, with a non-empty email).
    Each recipient is tried once: a failure is reported, never retried, so that no one
    gets the email twice.
    Returns the report: a summary message and the ids of the users whose email failed.
    """
    from batid.services.email import build_monthly_leaderboard_email

    year, month = previous_month()

    leaderboard = get_monthly_edit_leaderboard(year, month)
    if not leaderboard:
        return LeaderboardSendReport(
            summary="Aucune modification ce mois-ci, aucun envoi"
        )

    label = french_month_year_label(year, month)
    new_users = get_monthly_new_users(year, month)

    # Sets to deduplicate: a user can be both staff and editor
    editor_emails = {entry["email"] for entry in leaderboard if entry.get("email")}
    new_user_emails = set(new_users.values_list("email", flat=True))
    staff_emails = set(get_staff_emails())
    # Sorted so that the sending order does not depend on the set order
    recipient_emails = sorted(editor_emails | new_user_emails | staff_emails)

    valid_emails, skipped_emails = _split_valid(recipient_emails)

    msg = build_monthly_leaderboard_email(year, month)
    sent, failed_emails = _send_to_each(msg, valid_emails)

    summary = (
        f"{sent} {'envoyé' if sent <= 1 else 'envoyés'}, "
        f"{len(failed_emails)} en échec"
    )
    if skipped_emails:
        summary += (
            f", {len(skipped_emails)} "
            f"{'ignorée' if len(skipped_emails) <= 1 else 'ignorées'} (adresse invalide)"
        )
    summary += f" pour {label}"
    return LeaderboardSendReport(
        summary=summary,
        failed_count=len(failed_emails),
        failed_user_ids=_user_ids(failed_emails),
        skipped_count=len(skipped_emails),
        skipped_user_ids=_user_ids(skipped_emails),
    )


def _split_valid(emails: list[str]) -> tuple[list[str], list[str]]:
    """
    Splits emails into well-formed ones and malformed ones (Django validate_email).
    A malformed address makes Django raise at sending time: it is not tried.
    """
    valid: list[str] = []
    invalid: list[str] = []
    for email in emails:
        try:
            validate_email(email)
        except ValidationError:
            invalid.append(email)
        else:
            valid.append(email)
    return valid, invalid


def _user_ids(emails: list[str]) -> list[int]:
    return list(
        User.objects.filter(email__in=emails)
        .order_by("id")
        .values_list("id", flat=True)
    )


def _send_to_each(msg: EmailMessage, emails: list[str]) -> tuple[int, list[str]]:
    """
    Sends msg to each email in turn, over a single SMTP connection.
    A failed email is logged and skipped. The connection is then reset, as its state
    is unknown after an error, and reopened for the next email. If it cannot be
    reopened, the remaining emails are counted as failed without being tried.
    Returns the number of emails sent and the list of failed emails.
    """
    sent = 0
    failed: list[str] = []
    smtp = get_connection()
    msg.connection = smtp
    try:
        for index, email in enumerate(emails):
            try:
                # No-op while the connection is open
                smtp.open()
            except Exception:
                logger.exception(
                    "Leaderboard emails: SMTP connection failed, %d emails not sent",
                    len(emails) - index,
                )
                failed.extend(emails[index:])
                break

            msg.to = [email]
            try:
                msg.send()
            except Exception:
                logger.exception("Leaderboard email failed")
                failed.append(email)
                _close_quietly(smtp)
            else:
                sent += 1
    finally:
        _close_quietly(smtp)
    return sent, failed


def _close_quietly(smtp: BaseEmailBackend) -> None:
    try:
        smtp.close()
    except Exception:
        logger.exception("Leaderboard emails: closing the SMTP connection failed")
