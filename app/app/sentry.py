"""Sentry setup: errors and traces carry the user's id, no other personal data."""

import logging
import re
from typing import Any

import sentry_sdk
from sentry_sdk.consts import SPANDATA
from sentry_sdk.integrations.argv import ArgvIntegration
from sentry_sdk.integrations.django import DjangoIntegration
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.integrations.redis import RedisIntegration
from sentry_sdk.transport import Transport
from sentry_sdk.types import Event, Hint

from app.redaction import FILTERED, redact

# The SDK matches these terms as substrings.
READABLE_HEADERS = ["accept", "content-type", "content-length", "host", "user-agent"]
READABLE_QUERY_PARAMS = [
    "ban_id",
    "bb",
    "cle_interop_ban",
    "cursor",
    "days",
    "format",
    "from",
    "insee_code",
    "limit",
    "min_score",
    "page",
    "plot_id",
    "point",
    "radius",
    "rnb_id",
    "since",
    "status",
    "until",
    "withPlots",
]

# Postgres quotes the row, the parameter or the query itself in its message.
DATABASE_VALUES = re.compile(
    r"(DETAIL:|HINT:|CONTEXT:|LINE \d+:"
    r"|invalid input (?:syntax|value) for [^:\n]+:"
    r"|malformed [^:\n]+ literal:|field value out of range:"
    r"|\bvalue(?= \"[^\"]*\" is out of range)).*",
    re.DOTALL,
)
# Django's security logs and requests' errors quote URLs with their query string.
QUERY_STRING = re.compile(r"(?<=[\w/])\?\S+")


def _scrub(value: Any) -> Any:
    if isinstance(value, str):
        value = redact(QUERY_STRING.sub(f"?{FILTERED}", value))
        return DATABASE_VALUES.sub(rf"\1 {FILTERED}", value)
    if isinstance(value, dict):
        # The SDK does not apply url_query_params to outgoing requests.
        return {
            key: _scrub(item)
            for key, item in value.items()
            if key != SPANDATA.HTTP_QUERY
        }
    if isinstance(value, (list, tuple)):
        return [_scrub(item) for item in value]
    return value


def keep_user_id_only(event: Event, hint: Hint) -> Event:
    """Clean an error, or a transaction with its spans."""
    scrubbed = _scrub(event)
    user_id = (scrubbed.pop("user", None) or {}).get("id")
    if user_id:
        scrubbed["user"] = {"id": user_id}
    scrubbed.get("request", {}).get("env", {}).pop("REMOTE_ADDR", None)
    return scrubbed


def init_sentry(
    *,
    dsn: str,
    environment: str | None,
    traces_sample_rate: float = 0.01,
    transport: Transport | None = None,
) -> None:
    sentry_sdk.init(
        dsn=dsn,
        environment=environment,
        traces_sample_rate=traces_sample_rate,
        transport=transport,
        integrations=[
            DjangoIntegration(cache_spans=False),
            # level is the breadcrumb threshold.
            LoggingIntegration(level=logging.WARNING, event_level=logging.ERROR),
        ],
        disabled_integrations=[
            # Command lines hold usernames (`manage.py changepassword <username>`).
            ArgvIntegration,
            # Cache keys hold one-time login codes and client IPs.
            RedisIntegration,
        ],
        before_send=keep_user_id_only,
        before_send_transaction=keep_user_id_only,
        data_collection={
            "http_bodies": [],
            "cookies": {"mode": "off"},
            "http_headers": {
                "request": {"mode": "allowlist", "terms": READABLE_HEADERS}
            },
            "url_query_params": {
                "mode": "allowlist",
                "terms": READABLE_QUERY_PARAMS,
            },
            "database_query_data": False,
            "queues": False,
            "stack_frame_variables": False,
        },
    )
