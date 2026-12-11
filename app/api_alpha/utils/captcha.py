import secrets
import time

import altcha
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

# Same values as the site's own challenges: 0.6 to 1.4 s of solving in a browser.
CHALLENGE_ALGORITHM = "PBKDF2/SHA-256"
CHALLENGE_COST = 5_000
CHALLENGE_COUNTER_MIN = 200
CHALLENGE_COUNTER_MAX = 500
# No record of used challenges: a solved payload can be replayed until it expires.
CHALLENGE_TTL_SECONDS = 300


def _hmac_secret() -> str:
    # Without it, altcha would serve unsigned challenges.
    secret = settings.ALTCHA_HMAC_SECRET
    if not secret:
        raise ImproperlyConfigured("ALTCHA_HMAC_SECRET is not set")
    return secret


def create_captcha_challenge() -> dict:
    counter = CHALLENGE_COUNTER_MIN + secrets.randbelow(
        CHALLENGE_COUNTER_MAX - CHALLENGE_COUNTER_MIN + 1
    )
    challenge = altcha.create_challenge(
        CHALLENGE_ALGORITHM,
        CHALLENGE_COST,
        counter=counter,
        expires_at=int(time.time()) + CHALLENGE_TTL_SECONDS,
        hmac_secret=_hmac_secret(),
    )
    return challenge.to_dict()


def is_captcha_valid(solution: object) -> bool:
    secret = _hmac_secret()
    # A JSON body can carry any type: altcha only handles a base64 string.
    if not isinstance(solution, str):
        return False
    try:
        return altcha.verify_solution(solution, hmac_secret=secret).verified
    except TypeError:
        # A float sent for an integer parameter (5000.0 for 5000) keeps the
        # signature valid but breaks the key derivation.
        return False
