#!/usr/bin/env python3
"""Hybrid OCR: Tesseract for layout + confident lines, Ollama VLM for hard lines.

Usage: hybrid_ocr.py IMAGE [--model qwen3.5:4b] [--langs heb+eng] [--conf 80] [--json]
Stdlib only. Requires: tesseract, magick (ImageMagick), running Ollama.
"""
import os, argparse, base64, csv, difflib, io, json, re, subprocess, sys, tempfile, time, unicodedata, urllib.request
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

OLLAMA_BASE = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
OLLAMA = f"{OLLAMA_BASE}/api/chat"
SCRIPTS = {
    "he": re.compile(r"[֐-׿]"),
    "ar": re.compile(r"[؀-ۿ]"),
    "cy": re.compile(r"[Ѐ-ӿ]"),
    "la": re.compile(r"[A-Za-z]"),
}
LINE_PROMPT = (
    "Transcribe the text in this image of a single line exactly as written. "
    "Keep the original language and script of every word (Hebrew, English, Russian, Arabic...). "
    "Do not translate, correct or add anything. Output only the text."
)


def scripts_in(text):
    return {k for k, rx in SCRIPTS.items() if rx.search(text)}


def run(cmd, **kw):
    return subprocess.run(cmd, check=True, capture_output=True, **kw)


def preprocess(src, dst, min_width=1600):
    w = int(run(["magick", "identify", "-format", "%w", str(src)]).stdout)
    scale = [] if w >= min_width else ["-resize", f"{min_width}x"]
    run(["magick", str(src), "-colorspace", "Gray", *scale, "-normalize", str(dst)])


def tesseract_lines(img, langs, psm=3):
    base = str(img.with_suffix("")) + (f"-psm{psm}" if psm != 3 else "")  # tesseract appends .tsv; avoids relying on a "tsv" config file
    # OMP_THREAD_LIMIT=1: one thread per page, so several pages can run in parallel (4 pages: 10.6s -> 2.8s)
    run(["tesseract", str(img), base, "-l", langs, "--psm", str(psm), "-c", "tessedit_create_tsv=1"],
        env={**os.environ, "OMP_THREAD_LIMIT": "1"})
    out = Path(base + ".tsv").read_text(encoding="utf-8")
    rows = csv.DictReader(io.StringIO(out), delimiter="\t", quoting=csv.QUOTE_NONE)
    lines = defaultdict(list)
    for r in rows:
        if r["level"] != "5" or not (r["text"] or "").strip():
            continue
        lines[(r["block_num"], r["par_num"], r["line_num"])].append(r)
    res = []
    for words in lines.values():
        xs = [int(w["left"]) for w in words]; ys = [int(w["top"]) for w in words]
        xe = [int(w["left"]) + int(w["width"]) for w in words]; ye = [int(w["top"]) + int(w["height"]) for w in words]
        text = " ".join(w["text"] for w in words)
        conf = sum(float(w["conf"]) for w in words) / len(words)
        res.append({"bbox": [min(xs), min(ys), max(xe), max(ye)], "tess": text, "conf": round(conf, 1),
                    "words": [(w["text"], float(w["conf"])) for w in words],
                    "wboxes": [[int(w["left"]), int(w["top"]), int(w["left"]) + int(w["width"]), int(w["top"]) + int(w["height"])] for w in words]})
    return sorted(res, key=lambda l: (l["bbox"][1] // 20, l["bbox"][0]))


def vlm(img_bytes, model, prompt, timeout=120):
    body = {
        "model": model, "stream": False, "think": False,
        "options": {"temperature": 0, "num_predict": 256},  # cap runaway generations
        "keep_alive": "30m",  # avoid reloading the model between lines/pages
        "messages": [{"role": "user", "content": prompt, "images": [base64.b64encode(img_bytes).decode()]}],
    }
    req = urllib.request.Request(OLLAMA, json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)["message"]["content"].strip()


BIDI = dict.fromkeys(map(ord, "\u200e\u200f\u202a\u202b\u202c\u202d\u202e"))


def norm(t):
    return unicodedata.normalize("NFC", t.translate(BIDI)).strip(".,:;()\"'")


def fix_rtl_order(text):
    """The VLM reads a crop left-to-right, so a purely Hebrew line comes back in visual order
    (last word first, ':' before its word). Restore logical order. Lines with Latin/Cyrillic
    are left alone: their visual order is what the UI shows correctly."""
    if not SCRIPTS["he"].search(text) or SCRIPTS["la"].search(text) or SCRIPTS["cy"].search(text):
        return text
    toks = [re.sub(r"^([:;,.!?]+)(.+)$", r"\2\1", t) for t in text.split()]
    return " ".join(reversed(toks))


def merge_hebrew(vlm_text, tess_words, min_conf=70, min_sim=0.6):
    """VLMs read Latin/Cyrillic well but garble Hebrew letters; Tesseract is the opposite.
    Replace each Hebrew token in the VLM line by the most similar confident Tesseract Hebrew token."""
    cands = [norm(w) for w, c in tess_words if c >= min_conf and SCRIPTS["he"].search(w)]
    out = []
    for tok in vlm_text.split(" "):
        # short tokens (e.g. מ"ר, של) are too ambiguous to "correct" from similarity
        if len(re.findall(r"[\u05D0-\u05EA]", tok)) >= 3 and cands:
            best = max(cands, key=lambda c: difflib.SequenceMatcher(None, norm(tok), c).ratio())
            if (difflib.SequenceMatcher(None, norm(tok), best).ratio() >= min_sim
                    and abs(len(norm(tok)) - len(best)) <= 2):
                tok = tok.replace(norm(tok), best) if norm(tok) in tok else best
        out.append(tok)
    return " ".join(out)


def crop(img, bbox, pad=12):
    # downscale to <=1300px wide: very wide crops hit a slow path in the vision encoder; 1000px is faster but drops small words
    x0, y0, x1, y1 = bbox
    geo = f"{x1 - x0 + 2 * pad}x{y1 - y0 + 2 * pad}+{max(0, x0 - pad)}+{max(0, y0 - pad)}"
    return run(["magick", str(img), "-crop", geo, "+repage", "-bordercolor", "white", "-border", "8",
                "-resize", "1300x>", "jpeg:-"]).stdout


_DIGITS = re.compile(r"^[0-9.,:/%\-]+$")


def refine_numbers(pre, lines):
    """Tesseract often reads digits next to Hebrew wrongly *with high confidence* (2027 -> ד202).
    A word mixing digits and Hebrew letters is re-read on its own crop with the English model,
    where digits are reliable; the result is used only if it is purely numeric."""
    for ln in lines:
        changed = False
        for k, (w, c) in enumerate(ln["words"]):
            if re.search(r"\d", w) and SCRIPTS["he"].search(w):
                x0, y0, x1, y1 = ln["wboxes"][k]
                crop_png = run(["magick", str(pre), "-crop", f"{x1 - x0 + 24}x{y1 - y0 + 24}+{max(0, x0 - 12)}+{max(0, y0 - 12)}",
                                "+repage", "-bordercolor", "white", "-border", "10", "png:-"]).stdout
                out = subprocess.run(["tesseract", "stdin", "-", "-l", "eng", "--psm", "8"], input=crop_png,
                                     capture_output=True, env={**os.environ, "OMP_THREAD_LIMIT": "1"}).stdout.decode().strip()
                if _DIGITS.match(out):
                    ln["words"][k] = (out, c)
                    changed = True
        if changed:
            ln["tess"] = " ".join(w for w, _ in ln["words"])
    return lines


_AMT = re.compile(r"\d[\d,]*\.\d{2}(?!\d)")   # well-formed amount (a misread like "2000" does not count)


def _amounts(t):
    return _AMT.findall(t)


def remove_lines(src, dst):
    """Erase long horizontal / vertical rules (table borders, boxes): Tesseract drops text inside boxes."""
    d = Path(dst).parent
    ink, hz, vt, mask = (str(d / n) for n in ("_ink.png", "_h.png", "_v.png", "_mask.png"))
    run(["magick", str(src), "-negate", "-threshold", "45%", ink])
    run(["magick", ink, "-morphology", "Open", "Rectangle:80x1", hz])
    run(["magick", ink, "-morphology", "Open", "Rectangle:1x50", vt])
    run(["magick", hz, vt, "-compose", "Lighten", "-composite", "-morphology", "Dilate", "Square:2", mask])
    run(["magick", str(src), mask, "-compose", "Lighten", "-composite", str(dst)])


def _vover(a, b):
    h = min(a[3], b[3]) - max(a[1], b[1])
    return h / max(1, min(a[3] - a[1], b[3] - b[1]))


def merge_passes(base, extra):
    """Keep the psm-3 lines; where the psm-6 pass saw more amounts on a row (or a row psm 3 dropped
    entirely), take the psm-6 line. Only rows that carry amounts are touched."""
    out = list(base)
    for e in extra:
        E = _amounts(e["tess"])
        if not E:
            continue
        over = [b for b in out if _vover(b["bbox"], e["bbox"]) >= 0.5]
        have = [a for b in over for a in _amounts(b["tess"])]
        if not over or (len(E) > len(have) and all(a in E for a in have)):
            out = [b for b in out if b not in over] + [e]      # a row psm 3 dropped, or the same row with more amounts
    return sorted(out, key=lambda l: (l["bbox"][1] // 20, l["bbox"][0]))


def prepare(path, workdir, langs):
    """CPU stage: preprocess + Tesseract. Safe to run for many pages in parallel."""
    pre = Path(workdir) / (Path(path).stem + "-pre.png")
    preprocess(path, pre)
    lines = tesseract_lines(pre, langs)
    # extra passes: boxed totals / table rows that psm 3 drops (psm 6, and psm 6 with the table borders erased)
    try:
        lines = merge_passes(lines, tesseract_lines(pre, langs, psm=6))
    except Exception:
        pass
    try:
        nl = Path(workdir) / (Path(path).stem + "-nolines.png")
        remove_lines(pre, nl)
        lines = merge_passes(lines, tesseract_lines(nl, langs, psm=6))
    except Exception:
        pass
    return pre, refine_numbers(pre, lines)


MODES = ("fast", "balanced", "accurate")


def recognize(pre, lines, model, conf_min, on_progress=None, workers=2, mode="balanced"):
    """Model stage. fast: Tesseract only. balanced: VLM only for mixed-script lines.
    accurate: also VLM for low-confidence lines."""
    note = on_progress or (lambda *a, **k: None)
    total = len(lines)
    note("lines_found", total=total)
    done = 0
    lock = threading.Lock()

    def finish(ln):
        nonlocal done
        with lock:
            done += 1
            note("line_done", done=done, total=total, source=ln["source"])

    def hard(ln, mixed):
        try:
            raw = vlm(crop(pre, ln["bbox"]), model, LINE_PROMPT)
            ln.update(vlm_raw=raw, text=merge_hebrew(fix_rtl_order(raw), ln["words"]), source="vlm+tess",
                      reason="mixed-script" if mixed else "low-conf")
        except Exception as e:  # fall back gracefully if Ollama is down
            ln.update(text=ln["tess"], source="tesseract-fallback", error=str(e))
        finish(ln)

    pending = []
    for ln in lines:
        mixed = len(scripts_in(ln["tess"])) > 1
        low = ln["conf"] < conf_min
        broken = min((c for _, c in ln["words"]), default=100) < 50  # a clearly misread word in the line
        needs_vlm = mode != "fast" and (mixed or broken or (mode == "accurate" and low))
        if needs_vlm:
            pending.append((ln, mixed))
        else:
            ln.update(text=ln["tess"], source="tesseract")
            finish(ln)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        list(ex.map(lambda a: hard(*a), pending))
    return lines


def ocr(path, model, langs, conf_min, on_progress=None, workers=2, mode="balanced"):
    with tempfile.TemporaryDirectory() as td:
        pre, lines = prepare(path, td, langs)
        return recognize(pre, lines, model, conf_min, on_progress, workers, mode)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("image"); ap.add_argument("--model", default="qwen3.5:4b")
    ap.add_argument("--langs", default="heb+eng"); ap.add_argument("--conf", type=float, default=80)
    ap.add_argument("--json", action="store_true"); ap.add_argument("--mode", default="balanced", choices=MODES)
    a = ap.parse_args()
    t = time.time()
    lines = ocr(a.image, a.model, a.langs, a.conf, mode=a.mode)
    if a.json:
        print(json.dumps({"lines": lines, "seconds": round(time.time() - t, 2)}, ensure_ascii=False, indent=2))
    else:
        for l in lines:
            print(f"[{l['source']:<9} {l['conf']:>5}] {l['text']}")
        print(f"-- {time.time() - t:.1f}s", file=sys.stderr)


if __name__ == "__main__":
    main()
