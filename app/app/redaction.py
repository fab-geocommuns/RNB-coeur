"""Masks personal data in free text, for the logs and for Sentry."""

import logging
import re

FILTERED = "[Filtered]"

# The local part is bounded to keep the search linear on long texts.
EMAIL = re.compile(r"[\w.+%'-]{1,64}(?:@|%40)[\w-]+(?:\.[\w-]+)+")
# Masks past "/", which base64 may contain, but not route templates ("{").
PRIVATE_PATH = re.compile(
    r"((?:auth/(?:users|activate|change_password)|webhook/scaleway)/)(?!me/)[^\s?#\"'{]+"
)
# A username may hold a quote, but not start with one.
USERNAME_PATH = re.compile(
    r"((?:alpha/user|editions/ranking)/)[^\s/?#\"'{][^\s/?#\"{]*"
)
PRIVATE_QUERY_PARAM = re.compile(r"([?&](?:code|state|token)=)[^\s&#\"']+")


def redact(text: str) -> str:
    """Mask e-mails, and the private parts of URLs: username, code, token."""
    text = EMAIL.sub(FILTERED, text)
    for pattern in (PRIVATE_PATH, USERNAME_PATH, PRIVATE_QUERY_PARAM):
        text = pattern.sub(rf"\1{FILTERED}", text)
    return text


class RedactingFormatter(logging.Formatter):
    """Redacts the whole output: message and traceback."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))
