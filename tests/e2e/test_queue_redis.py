"""Proves the actual production scale-out path for real: server.py enqueues an OCR job to
Redis, a separate `worker.py` process (not a mock, not an in-process thread) pulls it off the
queue, runs the real OCR pipeline, and publishes progress back over Redis pub/sub for the API
process to relay to the client — exactly as it would across containers in docker-compose.

Skipped automatically where redis-server isn't installed (see the redis_server fixture).
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from ocr_app import limiter, queue
from live_server import LiveServer

SAMPLE = Path(__file__).resolve().parent.parent.parent / "samples" / "test_he.png"
ROOT = Path(__file__).resolve().parent.parent.parent


def test_ocr_job_runs_on_a_separate_worker_process_via_redis(tmp_path, monkeypatch, redis_server):
    from ocr_app import storage

    storage.close_all()
    storage.DB_PATH = tmp_path / "queued.db"
    uploads_dir = tmp_path / "uploads"

    monkeypatch.setattr(queue, "REDIS_URL", redis_server)
    monkeypatch.setattr(queue, "UPLOADS", uploads_dir)
    monkeypatch.setattr(limiter, "REDIS_URL", redis_server)

    worker = subprocess.Popen(
        [sys.executable, str(ROOT / "worker.py")],
        env={**os.environ, "REDIS_URL": redis_server, "OCR_UPLOADS_DIR": str(uploads_dir)},
        cwd=str(ROOT),
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        deadline = time.time() + 10
        started = False
        while time.time() < deadline and worker.poll() is None:
            line = worker.stdout.readline()
            if "OCR worker started" in line:
                started = True
                break
        assert started, "worker.py did not report ready in time"

        srv = LiveServer()
        srv.start()
        try:
            status, events, _ = srv.ndjson_events(
                "POST", "/api/ocr?model=qwen3.5:4b&langs=heb%2Beng&conf=80&mode=fast",
                body=SAMPLE.read_bytes(), headers={"X-Filename": SAMPLE.name},
            )
            assert status == 200
            kinds = [e["event"] for e in events]
            # these only happen if a *worker* ran pipeline.process_ocr and published them back,
            # not if the request were (incorrectly) processed inline
            assert "start" in kinds
            assert "analyzing" in kinds
            done = [e for e in events if e["event"] == "done"]
            assert done, f"no done event: {events}"
            result = done[0]["result"]
            full_text = "".join(p["text"] for p in result["pages"])
            assert "חשבונית" in full_text or "תשלום" in full_text

            # the uploaded file was handed to the worker on the shared volume, and the worker
            # must have cleaned it up after finishing (ocr_app/jobs.py's finally block)
            assert list(uploads_dir.glob("*")) == []
        finally:
            srv.stop()
            storage.close_all()
    finally:
        worker.terminate()
        try:
            out = worker.communicate(timeout=5)[0]
        except subprocess.TimeoutExpired:
            worker.kill()
            out = worker.communicate()[0]
        if worker.returncode not in (0, None, -15):  # -15 = terminated, expected
            print("worker output:\n", out)
