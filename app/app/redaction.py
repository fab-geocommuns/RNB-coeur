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


def redact(text: str) -> str:
    """Mask e-mails, and URL segments holding a base64 e-mail or a token."""
    text = EMAIL.sub(FILTERED, text)
    return PRIVATE_PATH.sub(rf"\1{FILTERED}", text)


class RedactingFormatter(logging.Formatter):
    """Redacts the whole output: message and traceback."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))
