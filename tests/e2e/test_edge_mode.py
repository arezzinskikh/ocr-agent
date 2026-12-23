"""Single-container edge mode used on Azure: site + trial endpoints only, nothing else reachable."""
import importlib
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
httpx = pytest.importorskip("httpx")


@pytest.fixture()
def edge(monkeypatch, tmp_path):
    from starlette.testclient import TestClient
    site = tmp_path / "site"; (site / "en").mkdir(parents=True)
    (site / "index.html").write_text("<h1>he</h1>"); (site / "en" / "index.html").write_text("<h1>en</h1>")
    monkeypatch.setenv("SITE_DIR", str(site)); monkeypatch.setenv("EDGE_ONLY_DEMO", "1")
    monkeypatch.setenv("DEMO_ENABLED", "1")
    monkeypatch.setenv("OCR_DB_PATH", str(tmp_path / "t.db")); monkeypatch.setenv("OCR_UPLOADS_DIR", str(tmp_path / "up"))
    monkeypatch.delenv("REDIS_URL", raising=False)
    import api_server
    importlib.reload(api_server)
    yield TestClient(api_server.app), api_server
    monkeypatch.delenv("SITE_DIR"); monkeypatch.delenv("EDGE_ONLY_DEMO")
    importlib.reload(api_server)


def test_site_and_health_are_served_with_revalidation(edge):
    c, _ = edge
    for path, body in (("/", "he"), ("/en/", "en")):
        r = c.get(path)
        assert r.status_code == 200 and body in r.text and r.headers["cache-control"] == "no-cache"
    assert c.get("/healthz").json() == {"ok": True}


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/v1/doc-types", "/v1/documents/x/extract", "/internal/x"])
def test_nothing_but_the_trial_is_reachable(edge, path):
    c, _ = edge
    assert c.get(path).status_code == 404 and c.post(path).status_code == 404


def test_trial_endpoints_still_reach_the_app(edge):
    c, _ = edge
    assert c.post("/v1/demo/extract").status_code == 422          # validation error = the real route answered, not the guard
    assert c.get("/v1/demo/warm").status_code == 204


def test_warm_pings_the_model_server_and_survives_it_being_down(edge, monkeypatch):
    import threading, time, urllib.request
    c, api = edge
    seen = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda url, timeout=0: seen.append(url) or (_ for _ in ()).throw(OSError("down")))
    assert c.get("/v1/demo/warm").status_code == 204
    time.sleep(0.3)
    assert seen and seen[0].endswith("/api/version")


def test_warm_does_nothing_but_answers_204_when_the_trial_is_off(edge, monkeypatch):
    import time, urllib.request
    c, _ = edge
    monkeypatch.setenv("DEMO_ENABLED", "0")
    seen = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: seen.append(a))
    assert c.get("/v1/demo/warm").status_code == 204
    time.sleep(0.2)
    assert not seen


def test_without_edge_mode_nothing_changes(monkeypatch, tmp_path):
    from starlette.testclient import TestClient
    monkeypatch.delenv("SITE_DIR", raising=False); monkeypatch.delenv("EDGE_ONLY_DEMO", raising=False)
    monkeypatch.setenv("OCR_DB_PATH", str(tmp_path / "t.db")); monkeypatch.setenv("OCR_UPLOADS_DIR", str(tmp_path / "up"))
    import api_server
    importlib.reload(api_server)
    c = TestClient(api_server.app)
    assert c.get("/docs").status_code == 200 and c.get("/").status_code == 404
