#!/usr/bin/env python3
"""Local OCR web server (stdlib only). Run: python3 server.py [--port 8765]"""
import argparse, hashlib, json, threading, os, subprocess, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from ocr_app import engine, limiter, qa, queue, roles, storage

OLLAMA_BASE = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
ROOT = Path(__file__).parent
WEB = ROOT / "web"
CACHE_VERSION = "1"  # cache keyed by file hash + settings: re-uploading the same file/settings is instant
MAX_BYTES = 50 * 1024 * 1024
IMG_EXT = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp", ".gif"}
TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8"}


def ollama_models():
    try:
        with urllib.request.urlopen(f"{OLLAMA_BASE}/api/tags", timeout=3) as r:
            return [m["name"] for m in json.load(r)["models"]]
    except Exception:
        return None


class H(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/api/status":
            models = ollama_models()
            return self._send(200, {"ollama": models is not None, "models": models or [],
                                    "tesseract_langs": subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True).stdout.split("\n")[1:-1]})
        if path == "/api/roles":
            return self._send(200, {"roles": roles.list_roles()})
        m = path.split("/")
        if len(m) == 5 and m[1] == "api" and m[2] == "roles" and m[4] == "knowledge":
            return self._send(200, {"items": roles.knowledge_items(m[3])})
        if path == "/api/docs":
            return self._send(200, {"docs": qa.list_docs()})
        f = WEB / ("index.html" if path == "/" else path.lstrip("/"))
        if f.is_file() and WEB in f.resolve().parents:
            return self._send(200, f.read_bytes(), TYPES.get(f.suffix, "application/octet-stream"))
        self._send(404, {"error": "not found"})

    def do_DELETE(self):
        parts = urlparse(self.path).path.split("/")
        if len(parts) == 6 and parts[2] == "roles" and parts[4] == "knowledge":
            return self._send(200 if roles.delete_knowledge(parts[3], unquote(parts[5])) else 404, {"ok": True})
        m = urlparse(self.path).path.rsplit("/", 1)
        if len(m) == 2 and m[0] == "/api/docs" and qa.delete_doc(m[1]):
            return self._send(200, {"ok": True})
        self._send(404, {"error": "not found"})

    def _json_body(self):
        n = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(n) or b"{}") if 0 < n <= 1_000_000 else {}

    def _stream_start(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _emit(self, **ev):
        self.wfile.write((json.dumps(ev, ensure_ascii=False) + "\n").encode()); self.wfile.flush()

    def do_POST(self):
        u = urlparse(self.path)
        if u.path == "/api/search":
            b = self._json_body()
            docs = qa.load_docs(b.get("doc_ids"))
            return self._send(200, {"results": qa.search(docs, b.get("query", "")) if b.get("query", "").strip() else []})
        parts = u.path.split("/")
        if len(parts) == 5 and parts[2] == "roles" and parts[4] == "knowledge":
            b = self._json_body()
            try:
                text = b.get("text")
                if not text and b.get("doc_id"):  # add a scanned document from the library
                    d = qa.load_docs([b["doc_id"]])
                    if not d:
                        raise ValueError("מסמך לא נמצא בספרייה")
                    text = "\n\n".join(p["text"] for p in d[0]["pages"]); b.setdefault("title", d[0]["filename"])
                return self._send(200, {"id": roles.add_knowledge(parts[3], b.get("title"), text)})
            except ValueError as e:
                return self._send(400, {"error": str(e)})
        if u.path == "/api/ask":
            return self._ask(self._json_body())
        if u.path != "/api/ocr":
            return self._send(404, {"error": "not found"})
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        n = int(self.headers.get("Content-Length", 0))
        if not 0 < n <= MAX_BYTES:
            return self._send(413, {"error": "קובץ ריק או גדול מ-50MB"})
        name = Path(unquote(self.headers.get("X-Filename", "upload"))).name
        ext = Path(name).suffix.lower()
        if ext != ".pdf" and ext not in IMG_EXT:
            return self._send(415, {"error": f"סוג קובץ לא נתמך: {ext or 'ללא סיומת'}"})
        data = self.rfile.read(n)
        # Stream newline-delimited JSON events so the UI can show real progress.
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

        wlock = threading.Lock()

        def emit(**ev):
            with wlock:  # events come from worker threads too
                self.wfile.write((json.dumps(ev, ensure_ascii=False) + "\n").encode()); self.wfile.flush()

        model, langs = q.get("model", "qwen3.5:4b"), q.get("langs", "heb+eng")
        mode = q.get("mode", "balanced")
        if mode not in engine.MODES:
            mode = "balanced"
        conf = float(q.get("conf", 80))
        key = hashlib.sha256(f"{CACHE_VERSION}|{model}|{langs}|{mode}|{conf}|{ext}|".encode() + data).hexdigest()
        doc_id = hashlib.sha256(data).hexdigest()[:16]  # same file => same library entry
        try:
            cached = storage.get_cache(key)
            if cached is not None:
                cached.update(filename=name, cached=True, doc_id=doc_id)
                qa.save_doc(doc_id, name, cached["pages"])
                emit(event="done", result=cached)
                return
            # Either processed right here (dev mode, no queue configured) or handed to a pool of
            # worker containers over Redis — see ocr_app/queue.py. `emit` above relays progress
            # events to the client either way.
            result = queue.submit_ocr(data, ext, name, model, langs, conf, mode, emit)
            degraded = any(l.get("error") for p in result["pages"] for l in p["lines"])
            if not degraded:  # don't cache/save degraded runs (e.g. Ollama was down for a line)
                storage.set_cache(key, result)
                qa.save_doc(doc_id, name, result["pages"])
            result["doc_id"] = doc_id
            emit(event="done", result=result)
        except (BrokenPipeError, ConnectionResetError):
            pass  # client navigated away or cancelled
        except Exception as e:
            emit(event="error", error=f"{type(e).__name__}: {e}")

    def _ask(self, b):
        question = (b.get("question") or "").strip()
        docs = qa.load_docs(b.get("doc_ids"))
        if not question:
            return self._send(400, {"error": "שאלה ריקה"})
        if not docs:
            return self._send(400, {"error": "אין מסמכים לחיפוש. העלה מסמך קודם."})
        # Admission control: Ollama is a single shared bottleneck (see ocr_app/limiter.py). Check
        # this BEFORE _stream_start(), so an over-the-cap client gets a plain 429 it can retry on,
        # instead of an NDJSON stream that immediately errors.
        try:
            with limiter.slot():
                self._stream_start()
                try:
                    docs = qa.focus_docs(docs, question)
                    role = roles.get_role(b.get("role"))
                    chunks, mode = qa.select_context(docs, question)
                    kb = roles.retrieve(b.get("role"), f"{question} {role['name'] if role else ''}") if role else []
                    self._emit(event="sources", mode=mode, docs=len(docs), role=role["name"] if role else None,
                               knowledge=[{"n": i, "src": k["src"], "text": k["text"]} for i, k in enumerate(kb, 1)],
                               sources=[{"n": i, "doc": c["doc"], "doc_id": c["doc_id"], "page": c["page"], "text": c["text"].strip()}
                                        for i, c in enumerate(chunks, 1)])
                    for piece in qa.stream_answer(b.get("model") or "qwen3.5:4b", qa.build_messages(question, chunks, role, kb)):
                        self._emit(event="token", text=piece)
                    self._emit(event="done")
                except (BrokenPipeError, ConnectionResetError):
                    pass
                except Exception as e:
                    self._emit(event="error", error=f"{type(e).__name__}: {e}")
        except limiter.Full as e:
            return self._send(429, {"error": f"המערכת עמוסה כרגע ({e}), נסה שוב בעוד רגע."})

    def log_message(self, fmt, *a):
        print("•", fmt % a)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=int(os.environ.get("OCR_PORT", 8765)))
    # Defaults to loopback-only for local runs; the container sets OCR_HOST=0.0.0.0 so the
    # port mapping in docker-compose.yml can reach it (binding to 127.0.0.1 inside a container
    # is not reachable from outside it, even with -p/ports:).
    ap.add_argument("--host", default=os.environ.get("OCR_HOST", "127.0.0.1"))
    a = ap.parse_args()
    n = storage.migrate_legacy_library()
    if n:
        print(f"• migrated {n} document(s) from .library/ into {storage.DB_PATH}")
    if queue.REDIS_URL:
        print(f"• queued mode: OCR jobs are sent to Redis ({queue.REDIS_URL}); run worker.py to process them")
    print(f"OCR UI: http://{a.host}:{a.port}" if a.host != "0.0.0.0" else f"OCR UI: http://127.0.0.1:{a.port}")
    ThreadingHTTPServer((a.host, a.port), H).serve_forever()
