"""API-key auth for the public REST API (api_server.py).

Keys are stored as a SHA-256 hash, never in plaintext — the same SQLite database everything
else lives in (ocr_app/storage.py), so a leaked database backup doesn't hand out live keys, only
hashes that can't be turned back into the original key. The plaintext key is shown exactly once,
at creation time:

    python3 api_server.py create-key --name "customer A"
"""
import hashlib
import secrets

from . import storage


def _hash(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode()).hexdigest()


def create_key(name: str) -> str:
    """Generates a new key for `name` and returns the PLAINTEXT key — the only time it's ever
    visible. Only its hash is persisted."""
    name = (name or "").strip()
    if not name:
        raise ValueError("a name is required (used for rate-limit accounting and auditing)")
    raw = secrets.token_urlsafe(32)
    storage.save_api_key(_hash(raw), name)
    return raw


def verify_key(raw_key):
    """Returns {"name": ..., "created": ...} for a valid, active key, else None. Constant-time
    comparison isn't needed here: the lookup key is a SHA-256 hash, which already gives an
    attacker nothing to time against (unlike comparing raw secret bytes)."""
    if not raw_key:
        return None
    return storage.get_api_key(_hash(raw_key))


def list_keys():
    return storage.list_api_keys()


def revoke_key(name) -> bool:
    return storage.revoke_api_key(name)
