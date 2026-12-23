import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from ocr_app import limiter, queue, storage  # noqa: E402
from live_server import LiveServer  # noqa: E402


@pytest.fixture
def live_server(tmp_path, monkeypatch):
    """A fresh server per test, sharing this process's already-imported modules (server.py,
    ocr_app.*) — NOT re-imported per test. Re-importing/popping sys.modules entries between
    tests is a trap here: `from ocr_app import qa` inside server.py only re-runs the submodule
    import when the `ocr_app` package doesn't already have a `.qa` attribute, so a naive
    pop-and-reimport leaves server.py holding a stale module while a test's own fresh
    `import ocr_app.qa` produces an orphaned second instance nothing else uses — monkeypatches
    on it silently do nothing. Mutating the shared singletons' state in place avoids that.
    """
    storage.close_all()
    storage.DB_PATH = tmp_path / "e2e.db"
    monkeypatch.setattr(queue, "REDIS_URL", None)
    monkeypatch.setattr(limiter, "REDIS_URL", None)
    monkeypatch.setattr(limiter, "_local_counts", {})

    srv = LiveServer()
    srv.start()
    yield srv
    srv.stop()
    storage.close_all()


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def redis_server(tmp_path):
    """A real, throwaway Redis instance — used to prove the actual queued-OCR code path
    (ocr_app/queue.py <-> ocr_app/jobs.py over Redis pub/sub + RQ) end to end, rather than just
    that each half works against a mock. Skipped where redis-server isn't installed."""
    if shutil.which("redis-server") is None:
        pytest.skip("redis-server not installed")
    port = _free_port()
    proc = subprocess.Popen(
        ["redis-server", "--port", str(port), "--save", "", "--appendonly", "no", "--dir", str(tmp_path)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    url = f"redis://127.0.0.1:{port}/0"
    try:
        import redis
        r = redis.from_url(url)
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                r.ping()
                break
            except Exception:
                time.sleep(0.05)
        else:
            proc.terminate()
            pytest.fail("redis-server did not come up in time")
        yield url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
