"""End-to-end tests: a real server.H instance (the exact class server.py runs), real tesseract/
magick/ghostscript, a throwaway SQLite DB. mode="fast" skips the VLM entirely, so these need no
Ollama; /api/ask mocks ocr_app.qa.stream_answer for the same reason.
"""
import json
import threading
import time
from pathlib import Path

import pytest

SAMPLE = Path(__file__).resolve().parent.parent.parent / "samples" / "test_he.png"


def upload(live_server, path=SAMPLE, mode="fast"):
    status, events, _ = live_server.ndjson_events(
        "POST", f"/api/ocr?model=qwen3.5:4b&langs=heb%2Beng&conf=80&mode={mode}",
        body=path.read_bytes(), headers={"X-Filename": path.name},
    )
    assert status == 200
    done = [e for e in events if e.get("event") == "done"]
    assert done, f"no 'done' event in {events}"
    return done[0]["result"]


def test_api_status_reports_ollama_and_tesseract(live_server):
    status, body = live_server.request("GET", "/api/status")
    assert status == 200
    data = json.loads(body)
    assert "ollama" in data and "tesseract_langs" in data
    assert "heb" in data["tesseract_langs"]


def test_api_roles_lists_general_first(live_server):
    status, body = live_server.request("GET", "/api/roles")
    assert status == 200
    roles = json.loads(body)["roles"]
    assert roles[0]["id"] == "general"


def test_docs_list_starts_empty(live_server):
    status, body = live_server.request("GET", "/api/docs")
    assert status == 200
    assert json.loads(body)["docs"] == []


def test_full_ocr_pipeline_fast_mode_and_library_save(live_server):
    result = upload(live_server)
    assert result["pages"], "expected at least one page"
    full_text = "".join(p["text"] for p in result["pages"])
    assert "חשבונית" in full_text or "תשלום" in full_text  # sample invoice content
    assert result.get("cached") is not True  # first upload: not served from cache

    status, body = live_server.request("GET", "/api/docs")
    docs = json.loads(body)["docs"]
    assert any(d["id"] == result["doc_id"] for d in docs)


def test_second_upload_of_same_file_is_cached(live_server):
    first = upload(live_server)
    second = upload(live_server)
    assert second["doc_id"] == first["doc_id"]
    assert second.get("cached") is True


def test_delete_doc(live_server):
    result = upload(live_server)
    status, _ = live_server.request("DELETE", f"/api/docs/{result['doc_id']}")
    assert status == 200
    status, body = live_server.request("GET", "/api/docs")
    assert json.loads(body)["docs"] == []


def test_ocr_rejects_oversized_or_unsupported_files(live_server):
    status, body = live_server.request(
        "POST", "/api/ocr?mode=fast", body=b"not an image",
        headers={"X-Filename": "upload.exe"},
    )
    assert status == 415


def test_ask_without_any_uploaded_docs_returns_400(live_server):
    status, body = live_server.request("POST", "/api/ask", json_body={"question": "מה הסכום?", "doc_ids": []})
    assert status == 400


def test_ask_streams_sources_tokens_and_done(live_server, monkeypatch):
    doc = upload(live_server)

    def fake_stream_answer(model, messages):
        yield "התשובה "
        yield "היא ארבע מאות."

    import ocr_app.qa as qa
    monkeypatch.setattr(qa, "stream_answer", fake_stream_answer)

    status, events, _ = live_server.ndjson_events(
        "POST", "/api/ask",
        body=json.dumps({"question": "מה הסכום לתשלום?", "doc_ids": [doc["doc_id"]]}).encode(),
        headers={"Content-Type": "application/json"},
    )
    assert status == 200
    kinds = [e["event"] for e in events]
    assert kinds[0] == "sources"
    assert "token" in kinds
    assert kinds[-1] == "done"
    answer = "".join(e["text"] for e in events if e["event"] == "token")
    assert answer == "התשובה היא ארבע מאות."


def test_ask_with_role_adds_knowledge_citation(live_server, monkeypatch):
    doc = upload(live_server)

    status, body = live_server.request(
        "POST", "/api/roles/general/knowledge",
        json_body={"title": "כלל בדיקה", "text": "זהו טקסט ידע ייחודי לצורך הבדיקה האוטומטית הזו"},
    )
    assert status == 200

    import ocr_app.qa as qa
    monkeypatch.setattr(qa, "stream_answer", lambda model, messages: iter(["תשובה"]))

    status, events, _ = live_server.ndjson_events(
        "POST", "/api/ask",
        body=json.dumps({"question": "ייחודי לצורך הבדיקה", "doc_ids": [doc["doc_id"]], "role": "general"}).encode(),
        headers={"Content-Type": "application/json"},
    )
    sources_event = events[0]
    assert sources_event["event"] == "sources"
    assert sources_event["role"] is not None
    assert any("ייחודי" in k["text"] for k in sources_event["knowledge"])


def test_search_endpoint(live_server):
    doc = upload(live_server)
    status, body = live_server.request(
        "POST", "/api/search", json_body={"query": "תשלום", "doc_ids": [doc["doc_id"]]}
    )
    assert status == 200
    results = json.loads(body)["results"]
    assert isinstance(results, list)


def test_ask_concurrency_cap_returns_429(live_server, monkeypatch):
    """Admission control: with the cap set to 1, a second concurrent /api/ask must be turned
    away with 429 instead of piling up behind Ollama."""
    doc = upload(live_server)

    release = threading.Event()
    entered = threading.Event()

    def blocking_stream_answer(model, messages):
        entered.set()
        release.wait(timeout=5)
        yield "done"

    import ocr_app.limiter as limiter
    import ocr_app.qa as qa
    monkeypatch.setattr(limiter, "MAX_CONCURRENT_ASK", 1)
    monkeypatch.setattr(qa, "stream_answer", blocking_stream_answer)

    results = {}

    def first_request():
        status, events, _ = live_server.ndjson_events(
            "POST", "/api/ask",
            body=json.dumps({"question": "שאלה א", "doc_ids": [doc["doc_id"]]}).encode(),
            headers={"Content-Type": "application/json"},
        )
        results["first_status"] = status

    t = threading.Thread(target=first_request)
    t.start()
    assert entered.wait(timeout=5), "first request never reached the model call"

    status, body = live_server.request(
        "POST", "/api/ask", json_body={"question": "שאלה ב", "doc_ids": [doc["doc_id"]]}
    )
    assert status == 429

    release.set()
    t.join(timeout=5)
    assert results["first_status"] == 200
