"""E2E tests for api_server.py — the public REST API — through FastAPI's TestClient.

Uses real tesseract/ghostscript via mode="fast" (no Ollama dependency, so these run anywhere
the rest of the suite does). Shares the tmp_storage fixture's pattern: mutate the already-
imported ocr_app.storage/limiter singletons in place rather than re-importing them (see
tests/e2e/conftest.py's live_server fixture docstring for why that matters).
"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

SAMPLE = ROOT / "samples" / "test_he.png"


@pytest.fixture
def api_client(tmp_path, monkeypatch):
    from ocr_app import limiter, queue, storage
    storage.close_all()
    storage.DB_PATH = tmp_path / "api_e2e.db"
    monkeypatch.setattr(queue, "REDIS_URL", None)
    monkeypatch.setattr(limiter, "REDIS_URL", None)
    monkeypatch.setattr(limiter, "_local_counts", {})

    import api_server
    from fastapi.testclient import TestClient
    client = TestClient(api_server.app)
    yield client
    storage.close_all()


@pytest.fixture
def api_key():
    from ocr_app import auth
    return auth.create_key("test-customer")


def _upload(client, key, filename="invoice.png", content_type="image/png", mode="fast", path=SAMPLE):
    with open(path, "rb") as f:
        headers = {"X-API-Key": key} if key else {}
        return client.post(
            "/v1/documents",
            headers=headers,
            files={"file": (filename, f, content_type)},
            data={"mode": mode},
        )


def test_upload_without_key_is_rejected(api_client):
    r = _upload(api_client, key=None)
    assert r.status_code == 401


def test_upload_with_invalid_key_is_rejected(api_client):
    r = _upload(api_client, key="not-a-real-key")
    assert r.status_code == 401


def test_upload_with_valid_key_returns_extracted_text(api_client, api_key):
    r = _upload(api_client, api_key)
    assert r.status_code == 200
    body = r.json()
    assert body["filename"] == "invoice.png"
    assert body["document_id"]
    assert body["pages"][0]["text"]
    assert body["cached"] is False


def test_repeated_upload_of_same_bytes_is_served_from_cache(api_client, api_key):
    r1 = _upload(api_client, api_key)
    r2 = _upload(api_client, api_key)
    assert r1.json()["document_id"] == r2.json()["document_id"]
    assert r2.json()["cached"] is True


def test_unsupported_file_extension_is_rejected(api_client, api_key, tmp_path):
    bogus = tmp_path / "virus.exe"
    bogus.write_bytes(b"not an image")
    r = _upload(api_client, api_key, filename="virus.exe", content_type="application/octet-stream", path=bogus)
    assert r.status_code == 415


def test_oversized_file_is_rejected(api_client, api_key, monkeypatch):
    import api_server
    monkeypatch.setattr(api_server, "MAX_BYTES", 10)
    r = _upload(api_client, api_key)
    assert r.status_code == 413


def test_get_document_after_upload_returns_full_text(api_client, api_key):
    uploaded = _upload(api_client, api_key).json()
    r = api_client.get(f"/v1/documents/{uploaded['document_id']}", headers={"X-API-Key": api_key})
    assert r.status_code == 200
    assert r.json()["pages"][0]["text"] == uploaded["pages"][0]["text"]


def test_get_unknown_document_is_404(api_client, api_key):
    r = api_client.get("/v1/documents/does-not-exist", headers={"X-API-Key": api_key})
    assert r.status_code == 404


def test_revoked_key_is_rejected(api_client):
    from ocr_app import auth
    key = auth.create_key("to-be-revoked")
    assert _upload(api_client, key).status_code == 200
    auth.revoke_key("to-be-revoked")
    assert _upload(api_client, key).status_code == 401


def test_per_key_rate_limit_returns_429(api_client, api_key, monkeypatch):
    from ocr_app import limiter

    class _raising_ctx:
        def __enter__(self):
            raise limiter.Full("simulated: cap already reached")

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(limiter, "slot", lambda name, max_concurrent: _raising_ctx())
    r = _upload(api_client, api_key)
    assert r.status_code == 429


def test_one_keys_rate_limit_does_not_affect_another_key(api_client, monkeypatch):
    from ocr_app import auth, limiter
    monkeypatch.setattr(limiter, "API_MAX_CONCURRENT_PER_KEY", 1)
    key_a = auth.create_key("customer-a")
    key_b = auth.create_key("customer-b")
    assert _upload(api_client, key_a).status_code == 200
    assert _upload(api_client, key_b).status_code == 200


def test_openapi_schema_documents_public_endpoints(api_client):
    spec = api_client.get("/openapi.json").json()
    # exact set on purpose: a new public route must be added here consciously
    assert set(spec["paths"]) == {
        "/v1/documents", "/v1/documents/{document_id}",
        "/v1/documents/{document_id}/extract",
        "/v1/doc-types", "/v1/doc-types/{doc_type}",
        "/v1/demo/extract", "/v1/demo/extract-stream", "/v1/demo/warm",
    }
    assert api_client.get("/docs").status_code == 200
