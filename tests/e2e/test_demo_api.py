"""E2E tests for the public trial endpoint (POST /v1/demo/extract) used by the marketing site.

It is unauthenticated, so the tests focus on what makes that safe: off by default, content-based
file checks, size/rate/concurrency limits, forged-header resistance, no persistence, no leaks.
OCR and the LLM are stubbed; the full stack is exercised separately against real tesseract.
"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 200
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


def _ocr(*a, **k):
    lines = [{"text": t, "conf": 92.0, "source": "tesseract", "bbox": [10, i * 20, 400, i * 20 + 18]} for i, t in enumerate(TEXT.split("\n"))]
    return {"filename": "upload.png", "seconds": 0.3, "pages": [{"page": 1, "w": 1240, "h": 1754, "lines": lines, "text": TEXT}]}


@pytest.fixture
def demo(tmp_path, monkeypatch):
    from ocr_app import extract, limiter, queue, ratelimit, storage
    storage.close_all()
    storage.DB_PATH = tmp_path / "demo.db"
    for mod in (queue, limiter, ratelimit):
        monkeypatch.setattr(mod, "REDIS_URL", None)
    monkeypatch.setattr(limiter, "_local_counts", {})
    ratelimit.reset()
    monkeypatch.setenv("DEMO_ENABLED", "1")
    monkeypatch.delenv("TRUST_PROXY", raising=False)
    import api_server
    from fastapi.testclient import TestClient
    monkeypatch.setattr(api_server, "_demo_ocr", _ocr)
    monkeypatch.setattr(extract, "llm_json", lambda *a: PAYLOAD)
    yield TestClient(api_server.app), monkeypatch
    storage.close_all()


def post(client, data=PNG, name="x.png", doc_type="invoice", headers=None):
    return client.post("/v1/demo/extract", files={"file": (name, data, "application/octet-stream")},
                       data={"doc_type": doc_type}, headers=headers or {})


def test_disabled_unless_explicitly_enabled(demo):
    client, mp = demo
    mp.delenv("DEMO_ENABLED")
    assert post(client).status_code == 404
    mp.setenv("DEMO_ENABLED", "0")
    assert post(client).status_code == 404


def test_works_without_an_api_key_and_returns_fields_with_page_geometry(demo):
    client, _ = demo
    r = post(client)
    assert r.status_code == 200
    body = r.json()
    assert body["extraction"]["values"]["total"] == 1180.0 and body["extraction"]["needs_review"] is False
    assert body["pages"][0]["w"] == 1240 and body["extraction"]["fields"]["total"]["evidence"]["bbox"]


def test_nothing_is_stored(demo):
    from ocr_app import qa, storage
    client, _ = demo
    assert post(client).status_code == 200
    assert qa.list_docs() == []
    n = storage._conn().execute("SELECT COUNT(*) FROM cache").fetchone()[0]
    assert n == 0


def test_file_type_is_decided_by_content_not_by_name(demo):
    client, _ = demo
    assert post(client, data=b"MZ\x90\x00 not an image", name="invoice.png").status_code == 415
    assert post(client, data=b"<?php echo 1;", name="x.pdf").status_code == 415
    assert post(client, data=PNG, name="whatever.exe").status_code == 200  # real PNG content is fine


def test_size_limit(demo):
    client, _ = demo
    assert post(client, data=PNG + b"\x00" * (5 * 1024 * 1024)).status_code == 413


def test_only_allowed_document_types(demo):
    client, mp = demo
    assert post(client, doc_type="nope").status_code == 422
    mp.setenv("DEMO_DOC_TYPES", "invoice")
    assert post(client, doc_type="payslip").status_code == 422


def test_per_ip_limit_and_forged_forwarding_headers(demo):
    client, mp = demo
    mp.setenv("DEMO_PER_IP_HOUR", "2")
    assert [post(client).status_code for _ in range(3)] == [200, 200, 429]
    # Without TRUST_PROXY a forged header must not buy a fresh quota.
    assert post(client, headers={"X-Forwarded-For": "9.9.9.9"}).status_code == 429
    # Behind our proxy only the LAST entry counts (the one the proxy added), not the forgeable first.
    mp.setenv("TRUST_PROXY", "1")
    assert post(client, headers={"X-Forwarded-For": "1.2.3.4, 10.0.0.1"}).status_code == 200
    assert post(client, headers={"X-Forwarded-For": "5.6.7.8, 10.0.0.1"}).status_code == 200  # same last hop...
    assert post(client, headers={"X-Forwarded-For": "6.6.6.6, 10.0.0.1"}).status_code == 429  # ...3rd hit, over the limit
    assert post(client, headers={"X-Forwarded-For": "1.2.3.4, 10.0.0.2"}).status_code == 200  # different last hop


def test_global_daily_cap(demo):
    client, mp = demo
    mp.setenv("DEMO_DAILY_CAP", "2")
    mp.setenv("TRUST_PROXY", "1")
    codes = [post(client, headers={"X-Forwarded-For": f"10.0.0.{i}"}).status_code for i in range(1, 4)]
    assert codes == [200, 200, 429]


def test_concurrency_pool_is_separate_and_capped(demo):
    from ocr_app import limiter
    client, mp = demo
    mp.setenv("DEMO_MAX_CONCURRENT", "1")
    with limiter.slot(name="demo", max_concurrent=1):  # someone else already holds the only slot
        assert post(client).status_code == 429


def test_model_outage_is_a_503_that_leaks_nothing(demo):
    from ocr_app import extract
    client, mp = demo

    def down(*a):
        raise OSError("connection refused to 10.0.0.5:11434")
    mp.setattr(extract, "llm_json", down)
    r = post(client)
    assert r.status_code == 503 and "10.0.0.5" not in r.text


def test_ocr_crash_is_a_generic_500(demo):
    import api_server
    client, mp = demo

    def boom(*a, **k):
        raise RuntimeError("tesseract exploded at /app/secret/path")
    mp.setattr(api_server, "_demo_ocr", boom)
    r = post(client)
    assert r.status_code == 500 and "secret" not in r.text


# ---------------- progress / streaming ----------------
def stream(client, data=PNG, name="x.png", doc_type="invoice", headers=None):
    import json as _j
    r = client.post("/v1/demo/extract-stream", files={"file": (name, data, "application/octet-stream")},
                    data={"doc_type": doc_type}, headers=headers or {})
    events = [_j.loads(l) for l in r.text.splitlines() if l.strip()] if r.headers.get("content-type", "").startswith("application/x-ndjson") else []
    return r, events


def test_stream_emits_progress_then_the_same_result_as_the_plain_endpoint(demo):
    client, _ = demo
    r, ev = stream(client)
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/x-ndjson")
    assert r.headers["cache-control"] == "no-store" and r.headers["x-accel-buffering"] == "no"
    kinds = [e["event"] for e in ev]
    assert kinds[0] == "progress" and kinds[-1] == "result" and kinds.count("result") == 1
    pcts = [e["percent"] for e in ev if e["event"] == "progress"]
    assert pcts == sorted(pcts) and pcts[-1] == 100 and all(0 <= p <= 100 for p in pcts)
    plain = post(client).json()
    assert ev[-1]["data"]["extraction"]["values"] == plain["extraction"]["values"]


def test_stream_validation_errors_are_real_http_errors_not_events(demo):
    client, mp = demo
    assert stream(client, data=b"MZ not an image")[0].status_code == 415
    assert stream(client, doc_type="nope")[0].status_code == 422
    assert stream(client, data=PNG + b"\0" * (5 * 1024 * 1024))[0].status_code == 413
    mp.delenv("DEMO_ENABLED")
    assert stream(client)[0].status_code == 404


def test_stream_rate_limit_is_an_http_429(demo):
    client, mp = demo
    mp.setenv("DEMO_PER_IP_HOUR", "1")
    assert stream(client)[0].status_code == 200
    assert stream(client)[0].status_code == 429


def test_failure_after_processing_started_arrives_as_an_error_event_without_internals(demo):
    from ocr_app import extract
    client, mp = demo
    mp.setattr(extract, "llm_json", lambda *a: (_ for _ in ()).throw(OSError("connection refused 10.0.0.5")))
    r, ev = stream(client)
    assert r.status_code == 200 and ev[-1]["event"] == "error" and ev[-1]["status"] == 503
    assert "10.0.0.5" not in r.text and "result" not in [e["event"] for e in ev]


def test_progress_model_is_monotonic_bounded_and_gives_a_shrinking_eta():
    import time
    import api_server
    p = api_server.DemoProgress()
    seen = [p.snapshot()["percent"]]
    p.set_stage("ocr")
    for ev in ({"event": "analyzing", "pages": 1, "done": 0}, {"event": "analyzing", "pages": 1, "done": 1},
               {"event": "line_done", "page": 1, "pages": 1, "done": 3, "total": 10},
               {"event": "line_done", "page": 1, "pages": 1, "done": 10, "total": 10}):
        p.ocr_event(**ev)
        seen.append(p.snapshot()["percent"])
    s = p.snapshot()
    assert s["stage"] == "ocr" and s["eta"] is not None and s["eta"] >= 1
    p.set_stage("extract")
    seen.append(p.snapshot()["percent"])
    assert seen == sorted(seen) and 0 < seen[0] < seen[-1] < 100
    assert p.snapshot()["percent"] >= 70
    p.ocr_event(event="line_done", page=1, pages=1, done=1, total=10)        # an out-of-order event must not move the bar back
    assert p.snapshot()["percent"] >= seen[-1]


def test_limits_of_zero_disable_rate_limiting(demo):
    client, mp = demo
    mp.setenv("DEMO_PER_IP_HOUR", "0")
    mp.setenv("DEMO_DAILY_CAP", "0")
    assert all(post(client).status_code == 200 for _ in range(12))
