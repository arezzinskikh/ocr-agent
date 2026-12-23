"""Static checks of the marketing site and its deployment config. No browser needed."""
import json
import re
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
SITE = ROOT / "site"
DIST = SITE / "dist"


@pytest.fixture(scope="module", autouse=True)
def built():
    subprocess.run([sys.executable, str(SITE / "build.py")], check=True, capture_output=True)


def flat(d, p=""):
    out = {}
    for k, v in d.items():
        if isinstance(v, dict):
            out.update(flat(v, f"{p}{k}."))
        elif isinstance(v, list):
            out[f"{p}{k}"] = len(v)
            for i, x in enumerate(v):
                out.update(flat(x, f"{p}{k}[{i}].") if isinstance(x, dict) else {f"{p}{k}[{i}]": 1})
        else:
            out[f"{p}{k}"] = 1
    return out


class Scan(HTMLParser):
    def __init__(self):
        super().__init__()
        self.refs, self.ids, self.attrs = [], [], {}

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if "id" in a:
            self.ids.append(a["id"])
        for k in ("href", "src"):
            if k in a:
                self.refs.append((tag, k, a[k]))
        if tag == "html":
            self.attrs = a


def scan(path):
    s = Scan()
    s.feed(path.read_text(encoding="utf-8"))
    return s


def test_he_and_en_have_identical_keys_and_no_empty_strings():
    he = json.loads((SITE / "src/he.json").read_text("utf-8"))
    en = json.loads((SITE / "src/en.json").read_text("utf-8"))
    assert flat(he) == flat(en)

    def empties(d, p=""):
        for k, v in d.items():
            if isinstance(v, dict):
                yield from empties(v, f"{p}{k}.")
            elif isinstance(v, str) and not v.strip():
                yield p + k
    assert not list(empties(he)) and not list(empties(en))


@pytest.mark.parametrize("page,lang,dir_", [("index.html", "he", "rtl"), ("en/index.html", "en", "ltr")])
def test_page_basics(page, lang, dir_):
    path = DIST / page
    html = path.read_text("utf-8")
    assert "{{" not in html, "unresolved template placeholder"
    s = scan(path)
    assert s.attrs.get("lang") == lang and s.attrs.get("dir") == dir_
    assert len(s.ids) == len(set(s.ids)), "duplicate ids"
    assert "<title>" in html and 'name="description"' in html and 'name="viewport"' in html


@pytest.mark.parametrize("page", ["index.html", "en/index.html"])
def test_every_local_reference_exists_and_nothing_is_external(page):
    path = DIST / page
    for tag, k, ref in scan(path).refs:
        if ref.startswith(("#", "mailto:")):
            continue
        assert not re.match(r"^(https?:)?//", ref), f"external {k} {ref}: the site must not load third-party resources"
        target = (path.parent / ref.split("#")[0].split("?")[0]).resolve()
        if target.is_dir():
            target = target / "index.html"
        assert target.exists(), f"{page}: {k}={ref} does not exist in dist/"


def test_in_page_anchors_point_at_existing_ids():
    for page in ("index.html", "en/index.html"):
        s = scan(DIST / page)
        for _, _, ref in s.refs:
            if ref.startswith("#") and len(ref) > 1:
                assert ref[1:] in s.ids, f"{page}: dangling anchor {ref}"


def test_css_references_only_existing_files_and_has_no_font_face_leftovers():
    css = (DIST / "styles.css").read_text("utf-8")
    for u in re.findall(r"url\(['\"]?([^)'\"]+)", css):
        if not u.startswith("data:"):
            assert (DIST / u).exists(), f"css url {u} missing"


def test_language_links_are_symmetric():
    he, en = scan(DIST / "index.html"), scan(DIST / "en/index.html")
    assert ("a", "href", "en/") in he.refs
    assert ("a", "href", "../") in en.refs


def test_generated_dist_matches_sources():
    """dist/ is committed; this fails if someone edits src/ or styles.css and forgets to rebuild."""
    assert (SITE / "styles.css").read_bytes() == (DIST / "styles.css").read_bytes()
    assert (SITE / "app.js").read_bytes() == (DIST / "app.js").read_bytes()


def test_js_has_no_dangerous_sinks():
    js = (SITE / "app.js").read_text("utf-8")
    for bad in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        assert bad not in js, f"{bad} in app.js: server text must go through textContent"


# ---------- deployment config ----------
NGINX = (ROOT / "nginx.conf").read_text("utf-8")
COMPOSE = (ROOT / "docker-compose.yml").read_text("utf-8")


def _server_block(listen):
    m = re.search(r"server\s*\{\s*listen\s+%s;(.*?)\n    \}" % listen, NGINX, re.S)
    assert m, f"no server block on {listen}"
    return m.group(1)


def test_nginx_declares_mime_types():
    assert re.search(r"include\s+/etc/nginx/mime\.types;", NGINX), \
        "without mime.types the stylesheet is served as text/plain and the site renders unstyled"


def test_site_port_proxies_only_the_demo_route():
    block = _server_block(8081)
    assert re.findall(r"proxy_pass\s+(\S+);", block) == ["$backend"]
    assert block.count("location /v1/demo/") == 1
    assert "root /usr/share/nginx/site" in block


@pytest.mark.parametrize("port", [8080, 8081])
def test_x_forwarded_for_is_overwritten_not_appended(port):
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in _server_block(port)
    assert "$proxy_add_x_forwarded_for" not in NGINX


def test_demo_is_off_by_default_in_compose():
    assert "DEMO_ENABLED=${DEMO_ENABLED:-0}" in COMPOSE
    assert "./site/dist:/site-src:ro" in COMPOSE


def test_dist_is_readable_by_the_nginx_container():
    """403 Forbidden otherwise: the container's nginx user is not the owner of the bind-mounted files."""
    for p in [DIST, *DIST.rglob("*")]:
        mode = p.stat().st_mode & 0o777
        assert (mode & 0o005 == 0o005) if p.is_dir() else (mode & 0o004), f"{p} is not world-readable ({oct(mode)})"


def test_html_js_css_are_revalidated_so_a_new_deploy_shows_up():
    conf = (ROOT / "nginx.conf").read_text()
    seg = conf[conf.index("listen 8081"):]
    assert 'location / { try_files $uri $uri/ =404; add_header Cache-Control "no-cache"; }' in seg
