"""Encrypts payout gateway secrets at rest.

The key comes from the PAYOUT_SECRETS_KEY environment variable, set only on the
server. Secrets are never returned to any client; the API only says whether one
is stored.
"""
import base64
import hashlib
import os

from cryptography.fernet import Fernet, InvalidToken


class SecretsKeyMissing(RuntimeError):
    pass


def _fernet() -> Fernet:
    raw = (os.getenv("PAYOUT_SECRETS_KEY") or "").strip()
    if len(raw) < 32:
        raise SecretsKeyMissing(
            "Set PAYOUT_SECRETS_KEY (32+ random characters) on the hfg-onboard server before saving payout keys."
        )
    digest = hashlib.sha256(raw.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def is_configured() -> bool:
    try:
        _fernet()
        return True
    except SecretsKeyMissing:
        return False


def encrypt(plain: str) -> str:
    return _fernet().encrypt(plain.encode("utf-8")).decode("ascii")


def decrypt(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise SecretsKeyMissing("Stored payout keys can't be read with the current PAYOUT_SECRETS_KEY. Save the keys again.") from exc


def mask(value: str, keep: int = 4) -> str:
    value = str(value or "")
    if len(value) <= keep:
        return "*" * len(value)
    prefix = value[:9] if value.startswith(("rzp_live_", "rzp_test_")) else ""
    return f"{prefix}{'*' * max(len(value) - len(prefix) - keep, 4)}{value[-keep:]}"
