"""Shared OCR orchestration: turns one uploaded file (already on disk) into the per-page,
per-line result dict, emitting progress events as it goes.

This is the single place that does the actual OCR work, used by BOTH:
  - the inline/dev path (no queue configured): server.py calls it directly, in the request's
    own thread.
  - the production/queued path: a worker process (ocr_app/jobs.py) calls it after pulling a
    job off the Redis queue.
Keeping one implementation means the two paths can never silently drift apart.
"""
import base64, os, subprocess, tempfile, threading, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import engine


def pdf_to_pngs(pdf, outdir):
    # -dSAFER: disables PostScript file/pipe operators a malicious PDF could otherwise use to
    # read or write arbitrary files on this machine. Worth having regardless, but especially once
    # PDFs can arrive from outside callers (the public REST API, api_server.py).
    subprocess.run(["gs", "-q", "-dNOPAUSE", "-dBATCH", "-dSAFER", "-sDEVICE=png16m", "-r200",
                    f"-sOutputFile={outdir}/page-%03d.png", str(pdf)], check=True, capture_output=True)
    return sorted(Path(outdir).glob("page-*.png"))


def process_ocr(src, name, model, langs, conf, mode, emit):
    """src: Path to the uploaded file on disk, with the right extension (.pdf or an image).
    emit(event=..., **kw): called for progress events only ('start', 'analyzing', 'page_start',
    per-line events, ...) — the caller is responsible for the final 'done'/'error' event and for
    any caching/library-saving decision, since those differ between the inline and queued paths.
    Returns the result dict: {filename, pages: [...], seconds}."""
    ext = src.suffix.lower()
    t0 = time.time()
    wlock = threading.Lock()
    with tempfile.TemporaryDirectory() as td:
        if ext == ".pdf":
            emit(event="rendering_pdf")
            pages = pdf_to_pngs(src, td)
        else:
            pages = [src]
        P = len(pages)
        emit(event="start", pages=P)
        # Tesseract (CPU) runs for all pages in parallel; the vision model (GPU) starts on page 1
        # as soon as it is ready instead of waiting for the rest.
        counter = {"n": 0}

        def analyze(p):
            r = engine.prepare(p, td, langs)
            with wlock:
                counter["n"] += 1
                n = counter["n"]
            emit(event="analyzing", pages=P, done=n)
            return r

        emit(event="analyzing", pages=P, done=0)
        out = []
        with ThreadPoolExecutor(max_workers=min(4, os.cpu_count() or 2)) as ex:
            futs = [ex.submit(analyze, p) for p in pages]
            for i, fut in enumerate(futs, 1):
                pre, lines = fut.result()
                emit(event="page_start", page=i, pages=P)
                cb = lambda ph, _i=i, **kw: emit(event=ph, page=_i, pages=P, **kw)
                lines = engine.recognize(pre, lines, model, conf, cb, mode=mode)
                for l in lines:
                    l.pop("words", None)
                w, h = map(int, subprocess.run(["magick", "identify", "-format", "%w %h", str(pre)],
                                               capture_output=True, check=True, text=True).stdout.split())
                entry = {"page": i, "w": w, "h": h, "lines": lines, "text": "\n".join(l["text"] for l in lines)}
                if ext == ".pdf":  # small page preview so the UI can show the PDF next to its text
                    jpg = subprocess.run(["magick", str(pages[i - 1]), "-resize", "800x>", "-quality", "65", "jpeg:-"],
                                         capture_output=True, check=True).stdout
                    entry["preview"] = "data:image/jpeg;base64," + base64.b64encode(jpg).decode()
                out.append(entry)
    return {"filename": name, "pages": out, "seconds": round(time.time() - t0, 1)}
