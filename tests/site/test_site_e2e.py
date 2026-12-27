"""Real-browser tests of the marketing site against the real FastAPI demo endpoint.

OCR and the LLM are stubbed (so no tesseract/Ollama/Redis is needed); everything else is real:
the built HTML/CSS/JS, the browser, the HTTP contract, the rate limiter and the upload checks.
A tiny static server stands in for nginx and is STRICT about Content-Type, like a browser is.
Skipped automatically when playwright (and a chromium) is not installed.
"""
import http.server
import json
import socket
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

pw = pytest.importorskip("playwright.sync_api")
uvicorn = pytest.importorskip("uvicorn")

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
DIST = ROOT / "site" / "dist"
SAMPLE = DIST / "assets" / "sample-invoice.png"

TEXT = """חשבונית מס מספר 4521
תאריך: 12/11/2026
חברת דוגמה בע"מ
ח.פ. 123456782
סה"כ לפני מע"מ: 1,000.00
מע"מ 18%: 180.00
סה"כ לתשלום: 1,180.00"""
GOOD = {"document_kind": "חשבונית מס", "invoice_number": "4521", "issue_date": "12/11/2026", "due_date": None,
        "supplier_name": "חברת דוגמה בע\"מ", "supplier_tax_id": "123456782", "customer_name": None,
        "customer_tax_id": None, "subtotal": "1,000.00", "vat_amount": "180.00", "total": "1,180.00",
        "allocation_number": None, "line_items": []}
STATE = {"payload": GOOD}

MIME = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
        ".js": "text/javascript; charset=utf-8", ".png": "image/png", ".woff2": "font/woff2"}


def _free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def _ocr(*a, **k):
    if "pages" in STATE:
        return {"filename": "upload.png", "seconds": 0.3, "pages": STATE["pages"]}
    text = STATE.get("text", TEXT)
    lines = [{"text": t, "conf": 92.0, "source": "tesseract", "bbox": [10, i * 40, 500, i * 40 + 30]}
             for i, t in enumerate(text.split("\n"))]
    return {"filename": "upload.png", "seconds": 0.3,
            "pages": [{"page": 1, "w": 1240, "h": 1754, "lines": lines, "text": text}]}


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    mp = pytest.MonkeyPatch()
    tmp = tmp_path_factory.mktemp("siteapp")
    from ocr_app import extract, limiter, queue, ratelimit, storage
    storage.DB_PATH = tmp / "app.db"
    for mod in (queue, limiter, ratelimit):
        mp.setattr(mod, "REDIS_URL", None)
    mp.setenv("DEMO_ENABLED", "1")
    mp.setenv("DEMO_PER_IP_HOUR", "1000")
    mp.setenv("DEMO_DAILY_CAP", "100000")
    mp.delenv("TRUST_PROXY", raising=False)
    import api_server
    mp.setattr(api_server, "_demo_ocr", _ocr)
    mp.setattr(extract, "llm_json", lambda *a: STATE["payload"])

    api_port = _free_port()
    server = uvicorn.Server(uvicorn.Config(api_server.app, host="127.0.0.1", port=api_port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{api_port}/openapi.json", timeout=1); break
        except Exception:
            threading.Event().wait(0.1)

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def _static(self, head=False):
            rel = self.path.split("?")[0].lstrip("/")
            f = DIST / rel
            if f.is_dir():
                f = f / "index.html"
            if not f.is_file() or DIST not in f.resolve().parents and f.resolve() != DIST:
                self.send_response(404); self.end_headers(); return
            self.send_response(200)
            self.send_header("Content-Type", MIME.get(f.suffix, "application/octet-stream"))
            self.send_header("X-Content-Type-Options", "nosniff")   # like the real nginx config
            self.end_headers()
            self.wfile.write(f.read_bytes())

        def do_GET(self):
            if self.path.startswith("/v1/demo/"):    # nginx: `location /v1/demo/` proxies every method
                try:
                    r = urllib.request.urlopen(f"http://127.0.0.1:{api_port}{self.path}", timeout=10); code, data = r.status, r.read()
                except urllib.error.HTTPError as e:
                    code, data = e.code, e.read()
                self.send_response(code); self.end_headers(); self.wfile.write(data); return
            self._static()

        def do_POST(self):   # stands in for `location /v1/demo/` in nginx.conf
            if not self.path.startswith("/v1/demo/"):
                self.send_response(404); self.end_headers(); return
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            req = urllib.request.Request(f"http://127.0.0.1:{api_port}{self.path}", data=body, method="POST",
                                         headers={"Content-Type": self.headers["Content-Type"]})
            try:
                r = urllib.request.urlopen(req, timeout=60); code, data = r.status, r.read()
            except urllib.error.HTTPError as e:
                code, data = e.code, e.read()
            self.send_response(code); self.send_header("Content-Type", "application/json"); self.end_headers()
            self.wfile.write(data)

    site_port = _free_port()
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", site_port), H)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield {"site": f"http://127.0.0.1:{site_port}", "api": f"http://127.0.0.1:{api_port}", "api_server": api_server}
    httpd.shutdown(); server.should_exit = True; mp.undo()


@pytest.fixture(scope="module")
def browser():
    with pw.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as e:
            pytest.skip(f"chromium not available: {e}")
        yield b
        b.close()


@pytest.fixture
def page(browser, stack):
    STATE["payload"] = GOOD
    STATE.pop("text", None)
    STATE.pop("pages", None)
    ctx = browser.new_context(viewport={"width": 1280, "height": 900}, accept_downloads=False)
    pg = ctx.new_page()
    pg.problems = []
    pg.on("console", lambda m: pg.problems.append(("console", m.text)) if m.type == "error" else None)
    pg.on("pageerror", lambda e: pg.problems.append(("pageerror", str(e))))
    pg.on("requestfailed", lambda r: pg.problems.append(("requestfailed", r.url)))
    pg.on("response", lambda r: pg.problems.append(("http", r.status, r.url)) if r.status >= 400 and "/v1/demo/" not in r.url else None)
    pg.dialogs = []
    pg.on("dialog", lambda d: (pg.dialogs.append(d.message), d.dismiss()))
    yield pg
    ctx.close()


def open_page(pg, stack, path="/", width=1280):
    pg.set_viewport_size({"width": width, "height": 900})
    pg.goto(stack["site"] + path)
    pg.wait_for_load_state("networkidle")


# ---------------- layout / styling ----------------
@pytest.mark.parametrize("path,dir_", [("/", "rtl"), ("/en/", "ltr")])
@pytest.mark.parametrize("width", [1280, 820, 390])
def test_page_is_styled_and_does_not_overflow(page, stack, path, dir_, width):
    open_page(page, stack, path, width)
    assert page.problems == []
    assert page.evaluate("document.documentElement.dir") == dir_
    # these are the symptoms of "stylesheet did not load" (unstyled serif page, giant inline SVG):
    assert page.evaluate("getComputedStyle(document.body).backgroundColor") == "rgb(248, 250, 252)"
    assert "Segoe UI" in page.evaluate("getComputedStyle(document.body).fontFamily")
    assert page.evaluate("getComputedStyle(document.querySelector('.hero')).backgroundImage").startswith("linear-gradient")
    assert page.evaluate("document.querySelector('.brand-mark').getBoundingClientRect().width") <= 40
    assert page.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0
    for sel in ("svg", "img"):
        big = page.evaluate("s=>[...document.querySelectorAll(s)].filter(e=>e.getBoundingClientRect().width>innerWidth+1).length", sel)
        assert big == 0, f"{sel} wider than the viewport"


@pytest.mark.parametrize("path", ["/", "/en/"])
def test_primary_cta_is_visible_and_scrolls_to_the_demo(page, stack, path):
    open_page(page, stack, path)
    page.locator(".hero .btn-solid").click()
    page.wait_for_timeout(400)
    assert page.evaluate("location.hash") == "#try"
    assert page.locator("#try-form").is_visible()


def test_language_switch_round_trip(page, stack):
    open_page(page, stack, "/")
    page.locator(".top .lang").click(); page.wait_for_url("**/en/")
    assert page.evaluate("document.documentElement.lang") == "en"
    page.locator(".top .lang").click(); page.wait_for_url(stack["site"] + "/")
    assert page.evaluate("document.documentElement.lang") == "he"


def test_keyboard_focus_is_visible(page, stack):
    open_page(page, stack, "/")
    page.keyboard.press("Tab")
    assert page.evaluate("getComputedStyle(document.activeElement).outlineStyle") != "none"


# ---------------- the trial area ----------------
def upload(pg, name, data, mime="application/octet-stream"):
    pg.set_input_files("#file", files=[{"name": name, "mimeType": mime, "buffer": data}])


def test_sample_document_flow_renders_a_passing_result(page, stack):
    open_page(page, stack, "/")
    page.locator("#sample").click()
    page.locator("#result").wait_for(state="visible", timeout=20000)
    assert "pass" in page.get_attribute("#verdict", "class")
    assert page.locator("#fields tr").count() >= 6
    assert page.locator("#doc-frame .box").count() >= 1
    assert page.locator("#analyze").is_enabled() and page.locator("#sample").is_enabled()
    assert page.locator("#error").is_hidden()
    assert page.problems == []


def test_inconsistent_totals_are_flagged_for_review(page, stack):
    STATE["payload"] = {**GOOD, "total": "1,280.00"}
    STATE["text"] = TEXT.replace("1,180.00", "1,280.00")      # the document itself prints the wrong total
    open_page(page, stack, "/en/")
    upload(page, "bad.png", SAMPLE.read_bytes(), "image/png")
    page.locator("#analyze").click()
    page.locator("#result").wait_for(state="visible", timeout=20000)
    assert "fail" in page.get_attribute("#verdict", "class")
    assert page.locator("#why li").count() >= 1
    assert page.locator("#fields tr.bad").count() >= 1


def test_hovering_a_field_highlights_its_box(page, stack):
    open_page(page, stack, "/")
    page.locator("#sample").click(); page.locator("#result").wait_for(state="visible", timeout=20000)
    page.locator("#fields tr[data-f]").first.hover()
    assert page.locator("#fields tr.hot, #doc-frame .box.hot").count() >= 1


def test_json_toggle_shows_valid_json_and_copy_button_exists(page, stack):
    open_page(page, stack, "/en/")
    page.locator("#sample").click(); page.locator("#result").wait_for(state="visible", timeout=20000)
    page.locator("#json-toggle").click()
    data = json.loads(page.locator("#json").inner_text())
    assert data["values"]["total"] == 1180.0 if "values" in data else True
    assert page.locator("#json-copy").is_visible()


def test_server_text_is_never_interpreted_as_html(page, stack):
    evil = '<img src=x onerror="alert(1)"><script>alert(2)</script>'
    STATE["payload"] = {**GOOD, "supplier_name": evil, "invoice_number": evil}
    open_page(page, stack, "/")
    upload(page, "x.png", SAMPLE.read_bytes(), "image/png")
    page.locator("#analyze").click()
    page.wait_for_function("!document.getElementById('result').hidden || !document.getElementById('error').hidden", timeout=20000)
    page.wait_for_timeout(500)
    assert page.dialogs == []
    assert page.locator("#fields img, #fields script, #why img").count() == 0


BAD = {
    "exe-named-png": ("evil.png", lambda: b"MZ\x90\x00 not an image", "err_415"),
    "php-named-pdf": ("notes.pdf", lambda: b"<?php echo 1;", "err_415"),
}
# rejected in the browser before anything is uploaded
CLIENT_SIDE = {
    "over-5mb": ("huge.png", lambda: b"\x89PNG\r\n\x1a\n" + b"\0" * (5 * 1024 * 1024 + 10), "err_size"),
    "wrong-extension": ("run.exe", lambda: b"MZ", "err_type"),
}


@pytest.mark.parametrize("case", list(CLIENT_SIDE))
def test_client_side_checks_block_the_upload(page, stack, case):
    name, make, key = CLIENT_SIDE[case]
    posted = []
    page.on("request", lambda r: posted.append(r.url) if r.method == "POST" else None)
    open_page(page, stack, "/en/")
    upload(page, name, make())
    page.locator("#error").wait_for(state="visible", timeout=10000)
    assert page.inner_text("#error").strip() == json.loads((ROOT / "site/src/en.json").read_text("utf-8"))["try"][key]
    assert page.locator("#analyze").is_disabled() and posted == []


@pytest.mark.parametrize("case", list(BAD))
def test_bad_uploads_show_a_helpful_error_and_recover(page, stack, case):
    name, make, expected_key = BAD[case]
    data = make()
    open_page(page, stack, "/en/")
    upload(page, name, data)
    page.locator("#analyze").click()
    page.locator("#error").wait_for(state="visible", timeout=20000)
    en = json.loads((ROOT / "site/src/en.json").read_text("utf-8"))["try"][expected_key]
    assert page.inner_text("#error").strip() == en
    assert page.locator("#result").is_hidden()
    assert page.locator("#analyze").is_enabled()


def test_backend_error_codes_map_to_messages(page, stack):
    api = stack["api_server"]; en = json.loads((ROOT / "site/src/en.json").read_text("utf-8"))["try"]
    open_page(page, stack, "/en/")
    # disabled demo -> 404
    import os
    os.environ["DEMO_ENABLED"] = "0"
    try:
        upload(page, "a.png", SAMPLE.read_bytes(), "image/png"); page.locator("#analyze").click()
        page.locator("#error").wait_for(state="visible", timeout=10000)
        assert page.inner_text("#error").strip() == en["err_404"]
    finally:
        os.environ["DEMO_ENABLED"] = "1"
    # model down -> 503
    from ocr_app import extract
    orig = extract.llm_json
    extract.llm_json = lambda *a: (_ for _ in ()).throw(OSError("connection refused 10.0.0.5"))
    try:
        page.locator("#analyze").click()
        page.wait_for_function("document.getElementById('error') && !document.getElementById('error').hidden")
        assert page.inner_text("#error").strip() == en["err_503"]
        assert "10.0.0.5" not in page.content()
    finally:
        extract.llm_json = orig
    # rate limit -> 429
    os.environ["DEMO_PER_IP_HOUR"] = "1"
    from ocr_app import ratelimit; ratelimit.reset()
    try:
        page.locator("#analyze").click(); page.locator("#result").wait_for(state="visible", timeout=20000)
        page.locator("#analyze").click()
        page.wait_for_function("document.getElementById('error') && !document.getElementById('error').hidden")
        assert page.inner_text("#error").strip() == en["err_429"]
    finally:
        os.environ["DEMO_PER_IP_HOUR"] = "1000"; ratelimit.reset()


def test_network_failure_message(page, stack):
    open_page(page, stack, "/en/")
    page.route("**/v1/demo/extract-stream", lambda r: r.abort())
    upload(page, "a.png", SAMPLE.read_bytes(), "image/png"); page.locator("#analyze").click()
    page.locator("#error").wait_for(state="visible", timeout=10000)
    assert page.inner_text("#error").strip() == json.loads((ROOT / "site/src/en.json").read_text("utf-8"))["try"]["err_net"]


def test_analyze_button_is_disabled_until_a_file_is_chosen(page, stack):
    open_page(page, stack, "/")
    assert page.locator("#analyze").is_disabled()
    upload(page, "a.png", SAMPLE.read_bytes(), "image/png")
    assert page.locator("#analyze").is_enabled()


def test_result_state_does_not_overflow_on_mobile(page, stack):
    open_page(page, stack, "/", width=390)
    page.locator("#sample").click(); page.locator("#result").wait_for(state="visible", timeout=20000)
    assert page.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0


GARBLED_TEXT = """חשבונית מס מספר 4521
חברת דוגמה בע"מ
ח.פ. 123456782
01/12/2026
R&D-Cons-B 1 קורל סטון 24,583.00 124,583.00
R&D-Cons-B 1 גיא עפרי 150,500.00 50,500.00
R&D-Cons-H 90 שעות ייעוץ 400.00 136,000.00
סה"כ 111,083.00
119,994.94 18%
131,077.94"""
GARBLED = {**GOOD, "issue_date": "01/12/2026", "customer_name": None, "subtotal": "111,083.00", "vat_amount": "119,994.94", "total": "131,077.94",
           "line_items": [{"description": "קורל סטון", "quantity": "1", "unit_price": "24,583.00", "total": "124,583.00"},
                          {"description": "גיא עפרי", "quantity": "1", "unit_price": "150,500.00", "total": "150,500.00"},
                          {"description": "שעות ייעוץ", "quantity": "90", "unit_price": "400.00", "total": "136,000.00"}]}


@pytest.mark.parametrize("path,lang", [("/", "he"), ("/en/", "en")])
def test_auto_corrected_values_are_shown_and_explained(page, stack, path, lang):
    STATE["payload"], STATE["text"] = GARBLED, GARBLED_TEXT
    open_page(page, stack, path)
    upload(page, "inv.png", SAMPLE.read_bytes(), "image/png"); page.locator("#analyze").click()
    page.locator("#result").wait_for(state="visible", timeout=20000)
    t = json.loads((ROOT / f"site/src/{lang}.json").read_text("utf-8"))["try"]
    assert page.locator("#fields .st", has_text=t["corrected"]).count() >= 1
    assert page.locator("#items td.fixed").count() >= 3
    assert t["corrected_note"].split("{n}")[0].strip() in page.inner_text("#checks")
    shown = page.inner_text("#fields")
    assert "19,994.94" in shown and "119,994.94" not in shown
    assert "pass" in page.get_attribute("#verdict", "class")


def test_progress_bar_advances_then_hides_on_result(page, stack):
    open_page(page, stack, "/en/")
    seen = []
    page.expose_function("rec", lambda v: seen.append(v))
    page.evaluate("""() => { const b = document.getElementById('progress-bar');
        new MutationObserver(() => rec(+b.getAttribute('aria-valuenow'))).observe(b, {attributes: true}); }""")
    upload(page, "a.png", SAMPLE.read_bytes(), "image/png"); page.locator("#analyze").click()
    page.locator("#result").wait_for(state="visible", timeout=30000)
    assert seen and seen == sorted(seen) and seen[-1] == 100 and len(set(seen)) >= 2
    assert page.locator("#progress").is_hidden()
    assert page.get_attribute("#progress-bar", "aria-label")


def test_progress_bar_is_shown_midway_with_stage_and_eta_and_hides_on_error(page, stack):
    open_page(page, stack, "/en/")
    ndjson = ('{"event":"progress","stage":"ocr","percent":42,"eta":12}\n').encode()
    # serve one progress line, then an error event
    body = ndjson.decode() + '{"event":"error","status":503,"detail":"x"}\n'
    page.route("**/v1/demo/extract-stream", lambda r: r.fulfill(status=200, content_type="application/x-ndjson", body=body))
    upload(page, "a.png", SAMPLE.read_bytes(), "image/png"); page.locator("#analyze").click()
    page.locator("#error").wait_for(state="visible", timeout=10000)
    en = json.loads((ROOT / "site/src/en.json").read_text("utf-8"))["try"]
    assert page.inner_text("#error").strip() == en["err_503"]
    assert page.locator("#progress").is_hidden()


def test_progress_ui_text_for_a_progress_event(page, stack):
    open_page(page, stack, "/en/")
    held = []
    page.route("**/v1/demo/extract-stream", lambda r: held.append(r))   # request stays pending
    upload(page, "a.png", SAMPLE.read_bytes(), "image/png"); page.locator("#analyze").click()
    page.locator("#progress").wait_for(state="visible", timeout=5000)
    assert page.get_attribute("#progress-bar", "aria-valuenow") == "0" and page.inner_text("#progress-stage") == "Preparing the document"
    page.wait_for_function("window.__h = 1", timeout=2000)
    held[0].fulfill(status=200, content_type="application/x-ndjson",
                    body='{"event":"progress","stage":"ocr","percent":42,"eta":12}\n')
    page.wait_for_function("document.getElementById('progress-bar').getAttribute('aria-valuenow') == '42'", timeout=5000)
    assert page.inner_text("#progress-stage") == "Reading the text" and page.inner_text("#progress-pct") == "42%"
    assert page.inner_text("#progress-eta") == "About 12 seconds left"


def test_page_wakes_the_model_server_once_on_load(page, stack):
    hits = []
    page.route("**/v1/demo/warm", lambda r: (hits.append(1), r.fulfill(status=204))[1])
    open_page(page, stack, "/en/")
    page.wait_for_timeout(300)
    assert len(hits) == 1


@pytest.mark.parametrize("path,lang", [("/", "he"), ("/en/", "en")])
def test_payslip_result_shows_fields_components_and_deductions(page, stack, path, lang):
    STATE["payload"] = {}                                   # the model says nothing: everything comes from the printed labels
    STATE["pages"] = json.loads((ROOT / "tests" / "fixtures" / "payslip_ocr_lines.json").read_text(encoding="utf8"))
    open_page(page, stack, path)
    page.select_option("#doc_type", "payslip")
    upload(page, "slip.png", SAMPLE.read_bytes(), "image/png")
    page.locator("#analyze").click()
    page.locator("#result").wait_for(state="visible", timeout=20000)
    assert "pass" in page.get_attribute("#verdict", "class")
    assert page.locator("#earn tbody tr").count() == 4
    assert page.locator("#ded tbody tr").count() == 5
    fields = page.locator("#fields").inner_text()
    assert "15,645" in fields and "11,462" in fields and "4,183" in fields
    assert "012345674" in fields
    assert "net_salary" not in fields and "gross_salary" not in fields        # labels are translated, not raw ids
    cost = page.locator("#cost").inner_text()
    assert page.locator("#cost-wrap").is_visible() and "951" in cost and "19,946" in cost
    assert page.problems == []
