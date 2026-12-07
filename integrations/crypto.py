"""Symmetric encryption for credentials at rest, keyed from SECRET_KEY.

Note: rotating SECRET_KEY invalidates stored tokens; platform connections
then need to re-authenticate (for Shopify: automatic via token exchange on
next embedded app load)."""

import base64
import hashlib
import logging

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings

logger = logging.getLogger(__name__)


def _fernet():
    key = base64.urlsafe_b64encode(hashlib.sha256(settings.SECRET_KEY.encode()).digest())
    return Fernet(key)


def encrypt(value):
    if not value:
        return ''
    return _fernet().encrypt(value.encode()).decode()


def decrypt(value):
    if not value:
        return ''
    try:
        return _fernet().decrypt(value.encode()).decode()
    except InvalidToken:
        # Returning '' keeps a single unreadable credential from taking the
        # worker down, but it is indistinguishable from "no credential set" at
        # every call site — so the one signal that SECRET_KEY was rotated has
        # to be logged here. Never log the ciphertext.
        logger.warning(
            "Stored credential could not be decrypted; SECRET_KEY may have "
            "been rotated. The connection will not authenticate until it is "
            "re-paired.")
        return ''
