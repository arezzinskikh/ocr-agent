"""The whole trial path with REAL components: nginx (rendered from the repo's nginx.conf) -> uvicorn
(api_server) -> Redis -> RQ worker -> tesseract + ImageMagick. Only the LLM is a tiny fake HTTP server
speaking Ollama's API. This is the layer where "works in unit tests, 502 in Docker" bugs live.

Skipped unless redis-server, nginx, tesseract and convert/magick are installed.
"""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import http.server
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
NGINX_BIN = shutil.which("nginx") or "/usr/sbin/nginx"
need = {"redis-server": shutil.which("redis-server"), "nginx": NGINX_BIN if Path(NGINX_BIN).exists() else None,
        "tesseract": shutil.which("tesseract"), "convert": shutil.which("convert") or shutil.which("magick")}
missing = [k for k, v in need.items() if not v]
pytestmark = pytest.mark.skipif(bool(missing), reason=f"needs {', '.join(missing)}")

SAMPLE = ROOT / "site" / "dist" / "assets" / "sample-invoice.png"
PAYLOAD = {}
FAKE = {"document_kind": "חשבונית מס", "invoice_number": "4521", "issue_date": "12/11/2026", "due_date": None,
        "supplier_name": "חברת דוגמה בע\"מ", "supplier_tax_id": "123456782", "customer_name": None, "customer_tax_id": None,
        "subtotal": "1,500.00", "vat_amount": "270.00", "total": "1,770.00", "allocation_number": None, "line_items": []}


def port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def wait_port(p, t=30):
    end = time.time() + t
    while time.time() < end:
        try:
            socket.create_connection(("127.0.0.1", p), 0.3).close(); return
        except OSError:
            time.sleep(0.15)
    raise TimeoutError(p)


def http_req(url, data=None, headers=None, timeout=120):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method="POST" if data is not None else "GET")
    try:
        r = urllib.request.urlopen(req, timeout=timeout)
        return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def multipart(name, data, doc_type="invoice"):
    b = uuid.uuid4().hex
    body = (f"--{b}\r\nContent-Disposition: form-data; name=\"doc_type\"\r\n\r\n{doc_type}\r\n"
            f"--{b}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{name}\"\r\n"
            f"Content-Type: application/octet-stream\r\n\r\n").encode() + data + f"\r\n--{b}--\r\n".encode()
    return body, {"Content-Type": f"multipart/form-data; boundary={b}"}


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    t = tmp_path_factory.mktemp("stack")
    procs, ports = [], {k: port() for k in ("redis", "ollama", "api", "nginx")}

    class Fake(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            time.sleep(PAYLOAD.get("delay", 0))
            fake = PAYLOAD.get("v", FAKE)
            body = json.dumps({"message": {"role": "assistant", "content": json.dumps(fake, ensure_ascii=False)},
                               "response": json.dumps(fake, ensure_ascii=False), "done": True}).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(body)

        def do_GET(self):
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(b'{"models":[]}')

    fake = http.server.ThreadingHTTPServer(("127.0.0.1", ports["ollama"]), Fake)
    threading.Thread(target=fake.serve_forever, daemon=True).start()

    shims = t / "bin"; shims.mkdir()
    if not shutil.which("magick"):   # the Dockerfile ships the same shim
        (shims / "magick").write_text('#!/bin/sh\ncase "$1" in identify|convert|mogrify|compare|composite|montage) c="$1"; shift; exec "$c" "$@";; *) exec convert "$@";; esac\n')
        (shims / "magick").chmod(0o755)
    env = {**os.environ, "PATH": f"{shims}:{os.environ['PATH']}", "PYTHONUNBUFFERED": "1",
           "REDIS_URL": f"redis://127.0.0.1:{ports['redis']}/0", "OLLAMA_HOST": f"http://127.0.0.1:{ports['ollama']}",
           "OCR_DB_PATH": str(t / "app.db"), "OCR_UPLOADS_DIR": str(t / "uploads"),
           "DEMO_ENABLED": "1", "TRUST_PROXY": "1", "DEMO_PER_IP_HOUR": "50", "DEMO_MODE": "fast"}

    def run(name, args, **kw):
        log = open(t / f"{name}.log", "w")
        p = subprocess.Popen(args, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, **kw)
        procs.append(p); return p

    run("redis", ["redis-server", "--port", str(ports["redis"]), "--save", ""]); wait_port(ports["redis"])
    run("worker", [sys.executable, "worker.py"])
    run("api", [sys.executable, "-m", "uvicorn", "api_server:app", "--host", "127.0.0.1", "--port", str(ports["api"])])
    wait_port(ports["api"], 60)

    conf = (ROOT / "nginx.conf").read_text("utf-8")
    conf = (conf.replace("resolver 127.0.0.11 valid=10s;", "").replace("http://public-api:8000", f"http://127.0.0.1:{ports['api']}")
            .replace("http://api:8765", "http://127.0.0.1:1").replace("listen 8081;", f"listen {ports['nginx']};")
            .replace("listen 8080;", f"listen {port()};").replace("listen 80;", f"listen {port()};")
            .replace("/usr/share/nginx/site", str(ROOT / "site" / "dist")))
    conf = ("user root;\ndaemon off;\nerror_log %s/nginx_err.log info;\npid %s/nginx.pid;\n" % (t, t)) + conf.replace(
        "http {", "http {\n access_log %s/nginx_acc.log;\n client_body_temp_path %s/b; proxy_temp_path %s/p; fastcgi_temp_path %s/f; uwsgi_temp_path %s/u; scgi_temp_path %s/s;" % ((t,) * 6), 1)
    for d in "bpfus":
        (t / d).mkdir(); (t / d).chmod(0o777)
    (t / "nginx.conf").write_text(conf)
    if "include /etc/nginx/mime.types" in conf and not Path("/etc/nginx/mime.types").exists():
        pytest.skip("no /etc/nginx/mime.types on this machine")
    run("nginx", [NGINX_BIN, "-c", str(t / "nginx.conf")]); wait_port(ports["nginx"])
    yield {"url": f"http://127.0.0.1:{ports['nginx']}", "dir": t, "env": env, "run": run, "procs": procs}
    for p in procs:
        p.terminate()
    for p in procs:
        try: p.wait(5)
        except Exception: p.kill()
    fake.shutdown()


def logs(stack):
    return "\n".join(f"--- {f.name}\n{f.read_text(errors='replace')[-1500:]}" for f in sorted(stack["dir"].glob("*.log")))


def test_site_is_served_with_correct_content_types(stack):
    for path, ctype in [("/", "text/html"), ("/en/", "text/html"), ("/styles.css", "text/css"),
                        ("/app.js", "javascript"), ("/assets/sample-invoice.png", "image/png")]:
        code, h, _ = http_req(stack["url"] + path)
        assert code == 200, f"{path} -> {code}"
        assert ctype in h.get("Content-Type", ""), f"{path}: {h.get('Content-Type')}"


def test_only_the_demo_route_reaches_the_api(stack):
    for path in ("/v1/documents", "/docs", "/openapi.json", "/v1/doc-types"):
        assert http_req(stack["url"] + path)[0] == 404, path


def test_real_upload_end_to_end(stack):
    body, h = multipart("sample-invoice.png", SAMPLE.read_bytes())
    code, _, raw = http_req(stack["url"] + "/v1/demo/extract", body, h)
    assert code == 200, f"{code} {raw[:300]!r}\n{logs(stack)}"
    d = json.loads(raw)
    assert d["pages"][0]["w"] > 0 and "1,770.00" in d["pages"][0]["text"]       # real tesseract ran in the worker
    ex = d["extraction"]
    assert ex["values"]["total"] == 1770.0 and ex["needs_review"] is False
    assert ex["fields"]["total"]["evidence"]["bbox"]


SHEKEL = ROOT / "tests" / "fixtures" / "invoice_shekel_sign.png"
GARBLED = {"document_kind": None, "invoice_number": None, "issue_date": "01/12/2026", "due_date": None, "supplier_name": None,
           "supplier_tax_id": None, "customer_name": None, "customer_tax_id": None, "allocation_number": "336335436",
           "subtotal": "111,083.00", "vat_amount": "119,994.94", "total": "131,077.94",
           "line_items": [{"description": "a", "quantity": "1", "unit_price": "24,583.00", "total": "124,583.00"},
                          {"description": "b", "quantity": "1", "unit_price": "150,500.00", "total": "150,500.00"},
                          {"description": "c", "quantity": "90", "unit_price": "400.00", "total": "136,000.00"}]}


def test_real_ocr_of_an_invoice_whose_shekel_signs_are_read_as_ones(stack):
    """The failure a customer actually hit: tesseract turns the shekel sign into a '1' and the model copies it."""
    PAYLOAD["v"] = GARBLED
    try:
        body, h = multipart("invoice.png", SHEKEL.read_bytes())
        code, _, raw = http_req(stack["url"] + "/v1/demo/extract", body, h)
    finally:
        PAYLOAD.pop("v", None)
    assert code == 200, raw[:300]
    ex = json.loads(raw)["extraction"]
    v = ex["values"]
    assert (v["subtotal"], v["vat_amount"], v["total"]) == (111083.0, 19994.94, 131077.94)
    assert [r["total"] for r in v["line_items"]] == [24583.0, 50500.0, 36000.0]
    assert ex["validation"]["passed"] and ex["corrections"]
    assert not [r for r in ex["review_reasons"] if r["code"] in ("ungrounded", "validation_failed")]


def test_progress_arrives_incrementally_through_real_nginx_before_the_result(stack):
    """nginx must not buffer the NDJSON stream: progress lines show up while the model is still working."""
    PAYLOAD["delay"] = 4
    try:
        body, h = multipart("sample-invoice.png", SAMPLE.read_bytes())
        req = urllib.request.Request(stack["url"] + "/v1/demo/extract-stream", data=body, headers=h, method="POST")
        r = urllib.request.urlopen(req, timeout=60)
        assert r.status == 200 and r.headers["Content-Type"].startswith("application/x-ndjson")
        t0 = time.time(); got = []
        for line in r:
            if line.strip():
                got.append((time.time() - t0, json.loads(line)))
    finally:
        PAYLOAD.pop("delay", None)
    kinds = [e["event"] for _, e in got]
    assert kinds[-1] == "result", f"{got[-1]}\n{logs(stack)}" and kinds.count("result") == 1
    first_progress = next(t for t, e in got if e["event"] == "progress")
    t_result = got[-1][0]
    assert t_result - first_progress >= 2.0, f"stream was buffered: {[(round(t,1), e['event']) for t, e in got]}"
    pcts = [e["percent"] for _, e in got if e["event"] == "progress"]
    assert pcts == sorted(pcts) and pcts[-1] == 100 and len(set(pcts)) >= 3
    assert got[-1][1]["data"]["extraction"]["values"]["total"] == 1770.0


def test_nothing_is_persisted(stack):
    import sqlite3
    body, h = multipart("a.png", SAMPLE.read_bytes())
    assert http_req(stack["url"] + "/v1/demo/extract", body, h)[0] in (200, 429)
    db = stack["dir"] / "app.db"
    if db.exists():
        c = sqlite3.connect(db)
        tables = {r[0] for r in c.execute("select name from sqlite_master where type='table'")}
        for t in ("documents", "ocr_cache", "cache"):
            if t in tables:
                assert c.execute(f"select count(*) from {t}").fetchone()[0] == 0, t
    assert not list((stack["dir"] / "uploads").glob("*")), "uploaded file left behind on disk"


@pytest.mark.timeout(400)
def test_rate_limit_holds_through_nginx_and_forged_headers_do_not_help(stack):
    # earlier tests consumed some of the 3/hour for 127.0.0.1; keep going until the limit trips
    codes = []
    for i in range(80):
        body, h = multipart("a.png", SAMPLE.read_bytes())
        h["X-Forwarded-For"] = f"6.6.6.{i}"        # forged: nginx must overwrite it with the real peer
        codes.append(http_req(stack["url"] + "/v1/demo/extract", body, h)[0])
        if codes[-1] == 429:
            break
    assert codes[-1] == 429 and set(codes[:-1]) == {200}, codes
    assert len(codes) > 5, "limit tripped suspiciously early"


def test_bad_file_is_rejected_by_content(stack):
    body, h = multipart("invoice.png", b"MZ\x90\x00 not an image")
    assert http_req(stack["url"] + "/v1/demo/extract", body, h)[0] in (415, 429)


def test_a_dead_worker_gives_a_clean_error_not_a_502(stack):
    """If the worker container is down the API must still answer (timeout/5xx JSON), never drop the connection."""
    for p in stack["procs"]:
        if "worker.py" in " ".join(map(str, p.args)):
            p.terminate(); p.wait(5)
    import redis
    redis.from_url(stack["env"]["REDIS_URL"]).flushdb()   # also resets the rate limiter
    body, h = multipart("a.png", SAMPLE.read_bytes())
    start = time.time()
    code, _, raw = http_req(stack["url"] + "/v1/demo/extract", body, h, timeout=150)
    assert code == 503, f"{code} {raw[:200]!r}"
    assert time.time() - start < 15, 'must fail fast, not make the visitor wait for the job timeout'
    assert json.loads(raw)["detail"]
