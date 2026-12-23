"""Unit tests for ocr_app.queue's inline fallback path (no Redis configured/reachable) — the
mode a plain `python3 server.py` with no infra runs in. The Redis-backed queued path is covered
by tests/e2e/test_queue_redis.py, which needs a real Redis and is skipped otherwise.
"""
from pathlib import Path

import pytest

from ocr_app import queue


@pytest.fixture(autouse=True)
def no_redis(monkeypatch):
    monkeypatch.setattr(queue, "REDIS_URL", None)
    yield


def test_submit_ocr_runs_inline_without_redis(monkeypatch):
    calls = {}

    def fake_process_ocr(src, name, model, langs, conf, mode, emit):
        calls["src_exists"] = src.exists()
        calls["ext"] = src.suffix
        emit(event="start", pages=1)
        return {"filename": name, "pages": [{"page": 1, "lines": [], "text": "hi"}], "seconds": 0.1}

    monkeypatch.setattr(queue.pipeline, "process_ocr", fake_process_ocr)

    events = []
    result = queue.submit_ocr(b"fake-bytes", ".png", "doc.png", "model", "heb+eng", 80, "fast",
                               emit=lambda **ev: events.append(ev))

    assert result["filename"] == "doc.png"
    assert calls["src_exists"] is True
    assert calls["ext"] == ".png"
    assert events == [{"event": "start", "pages": 1}]


def test_submit_ocr_cleans_up_temp_file(monkeypatch):
    """The inline path writes the upload to a TemporaryDirectory; it must not leak the file."""
    captured_path = {}

    def fake_process_ocr(src, name, model, langs, conf, mode, emit):
        captured_path["path"] = src
        return {"filename": name, "pages": [], "seconds": 0}

    monkeypatch.setattr(queue.pipeline, "process_ocr", fake_process_ocr)
    queue.submit_ocr(b"x", ".png", "a.png", "m", "heb+eng", 80, "fast", emit=lambda **ev: None)

    assert not captured_path["path"].exists()  # the TemporaryDirectory was cleaned up after return


def test_submit_ocr_propagates_processing_errors(monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("tesseract exploded")

    monkeypatch.setattr(queue.pipeline, "process_ocr", boom)
    with pytest.raises(RuntimeError, match="tesseract exploded"):
        queue.submit_ocr(b"x", ".png", "a.png", "m", "heb+eng", 80, "fast", emit=lambda **ev: None)


def test_redis_unreachable_falls_back_to_inline(monkeypatch):
    """If REDIS_URL is set but nothing is listening, we must not hang or crash the request —
    just do the work inline, same as if no queue were configured at all."""
    monkeypatch.setattr(queue, "REDIS_URL", "redis://127.0.0.1:1/0")  # nothing listens on db 1 here
    calls = []
    monkeypatch.setattr(queue.pipeline, "process_ocr",
                         lambda src, *a, **kw: calls.append(1) or {"filename": "x", "pages": [], "seconds": 0})
    queue.submit_ocr(b"x", ".png", "a.png", "m", "heb+eng", 80, "fast", emit=lambda **ev: None)
    assert calls == [1]
