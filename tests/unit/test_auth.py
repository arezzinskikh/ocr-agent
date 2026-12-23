"""Unit tests for ocr_app.auth — API-key creation/verification/revocation (public REST API)."""
import pytest

from ocr_app import auth


def test_create_and_verify_key(tmp_storage):
    raw = auth.create_key("customer A")
    assert isinstance(raw, str) and len(raw) > 20

    identity = auth.verify_key(raw)
    assert identity is not None
    assert identity["name"] == "customer A"


def test_verify_rejects_unknown_or_empty_key(tmp_storage):
    assert auth.verify_key("not-a-real-key") is None
    assert auth.verify_key("") is None
    assert auth.verify_key(None) is None


def test_plaintext_key_is_never_persisted(tmp_storage):
    raw = auth.create_key("customer A")
    keys = auth.list_keys()
    assert len(keys) == 1
    # only a short hash prefix is retrievable, never the actual key
    assert raw not in str(keys)
    assert keys[0]["name"] == "customer A"


def test_create_key_requires_a_name(tmp_storage):
    with pytest.raises(ValueError):
        auth.create_key("")
    with pytest.raises(ValueError):
        auth.create_key("   ")


def test_revoke_key_disables_future_verification(tmp_storage):
    raw = auth.create_key("customer A")
    assert auth.verify_key(raw) is not None

    assert auth.revoke_key("customer A") is True
    assert auth.verify_key(raw) is None

    assert auth.revoke_key("customer A") is False  # already revoked


def test_two_keys_for_different_names_are_independent(tmp_storage):
    key_a = auth.create_key("customer A")
    key_b = auth.create_key("customer B")

    auth.revoke_key("customer A")
    assert auth.verify_key(key_a) is None
    assert auth.verify_key(key_b)["name"] == "customer B"
