"""Standard Webhooks v1 verification (https://www.standardwebhooks.com), as
calmo.cloud signs its webhook deliveries.

Every delivery carries ``webhook-id``, ``webhook-timestamp`` (Unix seconds,
new for every attempt) and ``webhook-signature``: a space-separated list of
``v1,<base64 HMAC-SHA256 of "{id}.{timestamp}.{raw body}">``, one per secret
in use, so two while a rotated-out secret is in its grace period.
"""
import base64
import binascii
import hashlib
import hmac
import time

SECRET_PREFIX = 'whsec_'
# how far the signed timestamp may be from this server's clock, in seconds
TIMESTAMP_TOLERANCE = 5 * 60
# Unix seconds have 10 digits until the year 2286; a longer header is
# refused before Python is asked to convert it (at most 4300 digits)
TIMESTAMP_MAX_DIGITS = 12


def secret_key(secret):
    """Return the HMAC key of a webhook secret: the base64-decoded part
    after ``whsec_``, or the secret itself (UTF-8) when it has no prefix or
    the rest is not base64, as calmo.cloud's ``WebhookSignature::key``."""
    if secret.startswith(SECRET_PREFIX):
        try:
            return base64.b64decode(secret[len(SECRET_PREFIX):], validate=True)
        except (binascii.Error, ValueError):
            pass
    return secret.encode()


def verify(secrets, body, webhook_id, timestamp, signatures, now=None):
    """Tell whether a delivery is signed with one of ``secrets``.

    :param secrets: the webhook secrets to accept
    :param bytes body: the raw request body, as it arrived
    :param webhook_id: the ``webhook-id`` header
    :param timestamp: the ``webhook-timestamp`` header
    :param signatures: the ``webhook-signature`` header
    :param now: the current Unix time, for tests
    :return: False for a missing or malformed header, a timestamp more than
        5 minutes away from ``now``, or no matching signature
    """
    secrets = [secret for secret in secrets or () if secret]
    if not (secrets and webhook_id and timestamp and signatures):
        return False
    if not (timestamp.isascii() and timestamp.isdigit() and len(timestamp) <= TIMESTAMP_MAX_DIGITS):
        return False
    now = time.time() if now is None else now
    if abs(now - int(timestamp)) > TIMESTAMP_TOLERANCE:
        return False
    signed = f'{webhook_id}.{timestamp}.'.encode() + body
    expected = [
        base64.b64encode(hmac.new(secret_key(secret), signed, hashlib.sha256).digest())
        for secret in secrets
    ]
    for signature in signatures.split(' '):
        version, _comma, value = signature.partition(',')
        if version != 'v1' or not value:
            continue
        value = value.encode()
        # constant-time comparisons; any secret may match any listed signature
        if any(hmac.compare_digest(candidate, value) for candidate in expected):
            return True
    return False
