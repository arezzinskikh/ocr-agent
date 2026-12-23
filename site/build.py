#!/usr/bin/env python3
"""Builds the bilingual static site into site/dist/ (Hebrew at /, English at /en/). Stdlib only.

    python3 site/build.py                          # uses the defaults below
    SITE_URL=https://example.com CONTACT_EMAIL=sales@example.com python3 site/build.py

Text lives in src/he.json and src/en.json, markup in src/template.html. To rename the product,
change "brand" and the "meta" / "footer" strings in both JSON files.
"""
import html
import json
import os
import re
import shutil
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC, DIST = ROOT / "src", ROOT / "dist"
CONTACT_EMAIL = os.environ.get("CONTACT_EMAIL", "hello@example.com")  # placeholder: replace before launch
SITE_URL = os.environ.get("SITE_URL", "").rstrip("/")                  # enables hreflang links when set
LANGS = {"he": "", "en": "en/"}                                        # language -> output sub-folder


def lookup(data, path):
    cur = data
    for part in path.split("."):
        cur = cur[part]
    return cur


def esc(v):
    return html.escape(str(v), quote=True)


def blocks(t):
    s = t["solutions"]
    return {
        "points": "".join(f'<div class="pt"><h3>{esc(i["t"])}</h3><p>{esc(i["p"])}</p></div>' for i in t["points"]["items"]),
        "steps": "".join(f'<li><h3>{esc(i["t"])}</h3><p>{esc(i["p"])}</p></li>' for i in t["how"]["steps"]),
        "solutions": "".join(
            f'<div class="lg-row" role="row"><span class="lg-n" role="cell">{esc(i["n"])}</span>'
            f'<span class="lg-d" role="cell">{esc(i["d"])}</span>'
            f'<span role="cell"><span class="chip {i["s"]}">{esc(s["st"][i["s"]])}</span></span></div>'
            for i in s["items"]),
        "saas": "".join(f"<li>{esc(x)}</li>" for x in t["deploy"]["saas"]["items"]),
        "onprem": "".join(f"<li>{esc(x)}</li>" for x in t["deploy"]["onprem"]["items"]),
        "pilot": "".join(f"<li>{esc(x)}</li>" for x in t["contact"]["steps"]),
    }


def render(lang, template):
    t = json.loads((SRC / f"{lang}.json").read_text(encoding="utf-8"))
    base = "" if LANGS[lang] == "" else "../"
    t["base"] = base
    t["contact_email"] = CONTACT_EMAIL
    t["contact"]["subject_q"] = urllib.parse.quote(t["contact"]["subject"])
    t["contact"]["body_q"] = urllib.parse.quote(t["contact"]["body"])
    b = blocks(t)
    if SITE_URL:
        b["hreflang"] = "".join(
            f'<link rel="alternate" hreflang="{l}" href="{SITE_URL}/{p}">' for l, p in LANGS.items()
        ) + f'<link rel="alternate" hreflang="x-default" href="{SITE_URL}/">'
    else:
        b["hreflang"] = ""
    ui = {"lang": lang, "base": base, "try": t["try"]}
    b["ui"] = "<script>window.SIMAN_UI=" + json.dumps(ui, ensure_ascii=False).replace("</", "<\\/") + ";</script>"
    out = re.sub(r"\{\{@(\w+)\}\}", lambda m: b[m.group(1)], template)
    out = re.sub(r"\{\{([\w.]+)\}\}", lambda m: esc(lookup(t, m.group(1))), out)
    return out


def main():
    template = (SRC / "template.html").read_text(encoding="utf-8")
    if DIST.exists():
        shutil.rmtree(DIST)
    DIST.mkdir(parents=True)
    for lang, sub in LANGS.items():
        target = DIST / sub
        target.mkdir(parents=True, exist_ok=True)
        (target / "index.html").write_text(render(lang, template), encoding="utf-8")
    for name in ("styles.css", "app.js", "config.js"):
        shutil.copy(ROOT / name, DIST / name)
    for folder in ("assets",):
        shutil.copytree(ROOT / folder, DIST / folder)
    # The nginx container runs as another user and reads dist/ through a bind mount, so every file must
    # be world-readable (755/644). Editors and sync tools often leave 600/700, which gives 403 Forbidden.
    for p in [DIST, *DIST.rglob("*")]:
        p.chmod(0o755 if p.is_dir() else 0o644)
    print(f"built {DIST} (he: /, en: /en/) contact={CONTACT_EMAIL} site_url={SITE_URL or '(not set)'}")


if __name__ == "__main__":
    main()
