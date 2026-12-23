"""E2E tests for the structured-extraction part of the public API (doc_type).

OCR itself and the LLM are stubbed (both are covered elsewhere); what's under test here is the HTTP
contract: auth, validation, error mapping, the response shape, and that nothing internal leaks.
"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TEXT = """חשבונית מס מספר 4521
תאריך: 12/11/2026
חברת דוגמה בע"מ
ח.פ. 123456782
סה"כ לפני מע"מ: 1,000.00
מע"מ 18%: 180.00
סה"כ לתשלום: 1,180.00"""

PAYLOAD = {
    "document_kind": "חשבונית מס", "invoice_number": "4521", "issue_date": "12/11/2026", "due_date": None,
    "supplier_name": "חברת דוגמה בע\"מ", "supplier_tax_id": "123456782", "customer_name": None, "customer_tax_id": None,
    "subtotal": "1,000.00", "vat_amount": "180.00", "total": "1,180.00", "allocation_number": None, "line_items": [],
}


def _ocr_result():
    lines = [{"text": t, "conf": 92.0, "source": "tesseract", "bbox": [0, i * 10, 90, i * 10 + 9]} for i, t in enumerate(TEXT.split("\n"))]
    return {"document_id": "abcdef0123456789", "filename": "inv.png", "seconds": 0.2, "cached": False,
            "pages": [{"page": 1, "text": TEXT, "lines": lines}]}


@pytest.fixture
def api(tmp_path, monkeypatch):
    from ocr_app import auth, extract, limiter, queue, storage
    storage.close_all()
    storage.DB_PATH = tmp_path / "doctype_e2e.db"
    monkeypatch.setattr(queue, "REDIS_URL", None)
    monkeypatch.setattr(limiter, "REDIS_URL", None)
    monkeypatch.setattr(limiter, "_local_counts", {})
    import api_server
    from fastapi.testclient import TestClient
    monkeypatch.setattr(api_server, "_process", lambda *a, **k: _ocr_result())
    monkeypatch.setattr(extract, "llm_json", lambda model, system, user, schema: PAYLOAD)
    client = TestClient(api_server.app)
    key = auth.create_key("doctype-customer")
    yield client, {"X-API-Key": key}, api_server
    storage.close_all()


def _upload(client, headers, **data):
    return client.post("/v1/documents", headers=headers, files={"file": ("inv.png", b"\x89PNG fake", "image/png")}, data=data)


def test_doc_types_require_a_key_and_list_the_packs(api):
    client, headers, _ = api
    assert client.get("/v1/doc-types").status_code == 401
    r = client.get("/v1/doc-types", headers=headers)
    assert r.status_code == 200 and {"invoice", "payslip"} <= {d["id"] for d in r.json()}
    full = client.get("/v1/doc-types/invoice", headers=headers).json()
    assert any(f["name"] == "supplier_tax_id" for f in full["fields"]) and full["rules"]
    assert client.get("/v1/doc-types/nope", headers=headers).status_code == 404


def test_upload_without_doc_type_is_unchanged(api):
    client, headers, _ = api
    r = _upload(client, headers, mode="fast")
    assert r.status_code == 200 and r.json()["extraction"] is None


def test_upload_with_doc_type_returns_structured_fields(api):
    client, headers, _ = api
    r = _upload(client, headers, mode="fast", doc_type="invoice")
    assert r.status_code == 200
    ex = r.json()["extraction"]
    assert ex["values"]["total"] == 1180.0 and ex["values"]["issue_date"] == "2026-11-12"
    assert ex["doc_type"]["id"] == "invoice" and ex["validation"]["passed"] is True
    assert ex["fields"]["total"]["evidence"]["bbox"]


def test_unknown_doc_type_is_rejected_before_any_ocr(api, monkeypatch):
    client, headers, api_server = api
    monkeypatch.setattr(api_server, "_process", lambda *a, **k: pytest.fail("OCR must not run"))
    assert _upload(client, headers, doc_type="nope").status_code == 422


def test_extract_from_an_existing_document(api):
    from ocr_app import qa
    client, headers, _ = api
    qa.save_doc("abcdef0123456789", "inv.png", [{"page": 1, "text": TEXT}])
    r = client.post("/v1/documents/abcdef0123456789/extract", headers=headers, data={"doc_type": "invoice"})
    assert r.status_code == 200 and r.json()["values"]["vat_amount"] == 180.0
    assert client.post("/v1/documents/ffffffffffff/extract", headers=headers, data={"doc_type": "invoice"}).status_code == 404
    assert client.post("/v1/documents/abcdef0123456789/extract", headers=headers, data={"doc_type": "nope"}).status_code == 422


def test_model_outage_is_a_503_that_leaks_nothing(api, monkeypatch):
    from ocr_app import extract
    client, headers, _ = api

    def down(*a, **k):
        raise OSError("connection refused to 10.0.0.5:11434")
    monkeypatch.setattr(extract, "llm_json", down)
    r = _upload(client, headers, doc_type="invoice")
    assert r.status_code == 503 and "10.0.0.5" not in r.text
