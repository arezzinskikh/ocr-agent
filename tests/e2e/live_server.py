"""Plain helper module (not a conftest — imported directly by tests that need it outside the
`live_server` fixture, e.g. test_queue_redis.py)."""
import http.client
import json
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import server as server_module  # noqa: E402


class LiveServer:
    """Runs the real server.H handler (stdlib ThreadingHTTPServer) on a throwaway port — i.e.
    the actual production request-handling code, not a reimplementation of it."""

    def __init__(self):
        from http.server import ThreadingHTTPServer
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server_module.H)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self):
        self.thread.start()
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                self.request("GET", "/api/status")
                return
            except Exception:
                time.sleep(0.05)
        raise RuntimeError("server did not come up in time")

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def request(self, method, path, body=None, headers=None, json_body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        hdrs = dict(headers or {})
        if json_body is not None:
            body = json.dumps(json_body).encode()
            hdrs["Content-Type"] = "application/json"
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, data

    def ndjson_events(self, method, path, body=None, headers=None):
        """Collect every NDJSON event from a streaming endpoint (/api/ocr, /api/ask)."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        events = []
        if resp.status != 200:
            data = resp.read()
            conn.close()
            return resp.status, events, data
        buf = b""
        while True:
            chunk = resp.read(4096)
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                if line.strip():
                    events.append(json.loads(line))
        conn.close()
        return resp.status, events, b""
