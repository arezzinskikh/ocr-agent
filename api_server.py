#!/usr/bin/env python3
"""Public REST API: upload a document, get back the text OCR extracted from it.

This is a separate app from server.py (the internal web UI): different audience (external API
callers vs. a trusted local UI), different auth model (this one requires an API key; the UI
assumes a trusted local network), and a documented, versioned contract instead of the UI's
internal NDJSON streaming protocol.

Run:            uvicorn api_server:app --host 0.0.0.0 --port 8000
Swagger UI:     http://localhost:8000/docs
Create a key:   python3 api_server.py create-key --name "customer A"

Reuses the exact same OCR engine as the internal server (ocr_app.pipeline / queue / storage):
same Redis queue + worker pool when REDIS_URL is set, same inline fallback otherwise, same
SQLite-backed document library and result cache.
"""
import asyncio
import hashlib
import json
import math
import os
import queue as std_queue
import subprocess
import tempfile
import urllib.request
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, Security, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from ocr_app import auth, doctypes, engine, extract, limiter, qa, queue, ratelimit, storage

MAX_BYTES = 50 * 1024 * 1024
IMG_EXT = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp", ".gif"}
CACHE_VERSION = "1"

app = FastAPI(
    title="OCR Public API",
    version="1.0.0",
    description=(
        "Upload a document (image or PDF) and get back the text a hybrid OCR pipeline "
        "(Tesseract + an Ollama vision model) extracted from it. Hebrew-focused, but works for "
        "other languages/scripts Tesseract supports.\n\n"
        "### Auth\n"
        "Every request needs an `X-API-Key` header. Create one on the server with:\n\n"
        "```\npython3 api_server.py create-key --name \"customer A\"\n```\n\n"
        "The key is shown once, at creation time, and only its hash is ever stored.\n\n"
        "### Rate limits\n"
        "Each API key gets its own cap on concurrent requests "
        "(`API_MAX_CONCURRENCY_PER_KEY`, default 3) so one caller can't starve the others. "
        "Going over it returns `429`."
    ),
)

_origins = [o for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o]
if _origins:
    app.add_middleware(CORSMiddleware, allow_origins=_origins, allow_methods=["POST", "GET"], allow_headers=["*"])

_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False, description="Create one with `python3 api_server.py create-key --name ...`")


async def require_api_key(x_api_key: Optional[str] = Security(_api_key_header)):
    identity = auth.verify_key(x_api_key)
    if not identity:
        raise HTTPException(status_code=401, detail="Missing or invalid X-API-Key header")
    return identity


# ---------- schemas ----------
class LineResult(BaseModel):
    text: str = Field(..., description="Recognized text for this line.")
    conf: Optional[float] = Field(None, description="Tesseract confidence (0-100), when this line came from Tesseract.")
    source: str = Field(..., description="Which engine produced this line's final text: 'tesseract' or 'vlm'.")


class PageResult(BaseModel):
    page: int = Field(..., description="1-based page number.")
    text: str = Field(..., description="Full page text, lines joined with newlines.")
    lines: List[LineResult] = Field(default_factory=list, description="Per-line detail; empty when fetched later via GET (only full page text is kept in the document library).")


class ExtractionResult(BaseModel):
    doc_type: Dict[str, Any] = Field(..., description="Which document-type pack produced this: {id, name, version, status}. `status` says how far the pack has been validated: alpha < beta < stable.")
    values: Dict[str, Any] = Field(..., description="Clean, typed values by field name (numbers, ISO dates, ids). `null` = not found. Array fields (e.g. line_items) are lists of such objects. This is what most integrations should read.")
    fields: Dict[str, Any] = Field(..., description="Per-field detail: {raw, value, grounded, confidence, evidence:{page,line,bbox,ocr_conf}}. `grounded` = the value was found in the OCR text. `confidence` is a heuristic, not a calibrated probability.")
    validation: Dict[str, Any] = Field(..., description="Business-rule checks: {passed, issues:[{rule, severity: error|warning, fields, message}]} — e.g. total = subtotal + VAT, tax-id check digit.")
    needs_review: bool = Field(..., description="True when a human should look: a required field is missing, a value isn't in the text, or an error-level rule failed.")
    review_reasons: List[Dict[str, Any]] = Field(default_factory=list, description="Exactly why: [{code: missing_required|ungrounded|unparseable|low_confidence|validation_failed, field|rule}].")
    corrections: List[Dict[str, Any]] = Field(default_factory=list, description="Values that were changed automatically because only then did the document's own arithmetic add up: [{field, from, to, reason}]. Typical cause: a currency sign read as the digit 1.")
    model: str
    seconds: float
    degraded: Optional[str] = Field(None, description="Set (e.g. `model_output_unusable`) when the language model's answer could not be used and the result comes from the deterministic readers only.")
    employer_cost: Optional[Dict[str, Any]] = Field(None, description="Payslips only: what the employee costs the employer. {status: ok|unverified|no_rates_for_period|..., employer_national_insurance, employer_pension, employer_severance, employer_study_fund, remittances, total_employer_cost, rates_check, verified_on, sources}. National insurance is computed from rates/il_payroll.json (dated and sourced); `unverified` means the rates did not match the employee deductions printed on the slip.")


class DocTypeSummary(BaseModel):
    id: str
    name: str
    domain: str
    status: str = Field(..., description="alpha | beta | stable — how far this pack has been validated on real documents.")
    description: str
    fields: List[str]


class DocumentResult(BaseModel):
    document_id: str = Field(..., description="Stable id derived from the file's content. Re-uploading the exact same bytes returns this same id instantly from cache.")
    filename: str
    pages: List[PageResult]
    seconds: float = Field(..., description="Processing time in seconds (0 when served from cache).")
    cached: bool = Field(False, description="True if this result came from a prior identical upload instead of being reprocessed.")
    extraction: Optional[ExtractionResult] = Field(None, description="Structured fields — present only when `doc_type` was given. See GET /v1/doc-types.")

    model_config = {
        "json_schema_extra": {
            "example": {
                "document_id": "91858dca9b65c5d8",
                "filename": "invoice.png",
                "seconds": 0.3,
                "cached": False,
                "pages": [{
                    "page": 1,
                    "text": "חשבונית מס מספר 4521\nתאריך: 12/11/2026\nסה\"כ לתשלום: ₪385,000 כולל מע\"מ",
                    "lines": [
                        {"text": "חשבונית מס מספר 4521", "conf": 91.3, "source": "tesseract"},
                        {"text": "תאריך: 12/11/2026", "conf": 95.0, "source": "tesseract"},
                        {"text": "סה\"כ לתשלום: ₪385,000 כולל מע\"מ", "conf": 88.2, "source": "tesseract"},
                    ],
                }],
            }
        }
    }


class ErrorResponse(BaseModel):
    detail: str


_ERROR_RESPONSES = {
    401: {"model": ErrorResponse, "description": "Missing or invalid API key"},
    413: {"model": ErrorResponse, "description": "File larger than 50MB"},
    415: {"model": ErrorResponse, "description": "Unsupported file type"},
    429: {"model": ErrorResponse, "description": "Too many concurrent requests for this API key"},
    422: {"model": ErrorResponse, "description": "Unknown `doc_type` (see GET /v1/doc-types)"},
    503: {"model": ErrorResponse, "description": "Structured extraction unavailable (model down or returned invalid output)"},
    504: {"model": ErrorResponse, "description": "Processing timed out"},
}


def _run_extraction(doc_type, pages, identity):
    """Structured extraction behind the same Ollama admission control as /api/ask (shared pool)."""
    try:
        with limiter.slot():
            return extract.extract(doc_type, pages)
    except limiter.Full:
        raise HTTPException(429, "Model is busy; retry shortly")
    except extract.UnknownDocType as e:
        raise HTTPException(422, str(e))
    except extract.ExtractionError as e:
        print(f"• [api:{identity['name']}] extraction failed: {e}")
        raise HTTPException(503, "Structured extraction is unavailable right now")


# ---------- endpoints ----------
@app.post(
    "/v1/documents",
    response_model=DocumentResult,
    summary="Upload a document and extract its text",
    responses=_ERROR_RESPONSES,
    tags=["documents"],
)
async def upload_document(
    file: UploadFile = File(..., description="Image (png/jpg/tiff/bmp/webp/gif) or PDF, up to 50MB."),
    langs: str = Form("heb+eng", description="Tesseract language codes, e.g. 'heb+eng'."),
    mode: str = Form("balanced", description="'fast' (Tesseract only, no Ollama calls), 'balanced' (vision model only for hard/mixed-script lines), or 'accurate' (also re-checks low-confidence lines)."),
    model: str = Form("qwen3.5:4b", description="Ollama vision model used for hard/mixed-script lines."),
    conf: float = Form(80, description="Tesseract confidence threshold (0-100) below which a line is sent to the vision model."),
    doc_type: Optional[str] = Form(None, description="Optional. Also return structured fields for this document type (e.g. 'invoice', 'payslip'). List them with GET /v1/doc-types."),
    identity: dict = Depends(require_api_key),
):
    if doc_type and doctypes.get_doctype(doc_type) is None:  # fail before spending OCR time
        raise HTTPException(422, f"unknown doc_type {doc_type!r}")
    name = Path(file.filename or "upload").name
    ext = Path(name).suffix.lower()
    if ext != ".pdf" and ext not in IMG_EXT:
        raise HTTPException(415, f"Unsupported file type: {ext or '(none)'}")
    data = await file.read()
    if not data:
        raise HTTPException(400, "Empty file")
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "File larger than 50MB")
    if mode not in engine.MODES:
        mode = "balanced"

    try:
        with limiter.slot(name=f"api:{identity['name']}", max_concurrent=limiter.API_MAX_CONCURRENT_PER_KEY):
            result = _process(data, ext, name, model, langs, conf, mode)
            if doc_type:
                result = dict(result, extraction=_run_extraction(doc_type, result["pages"], identity))
    except limiter.Full:
        raise HTTPException(429, "Too many concurrent requests for this API key; retry shortly")
    except TimeoutError:
        raise HTTPException(504, "Processing timed out")
    except HTTPException:
        raise
    except Exception as e:
        # log full detail server-side; an external caller gets a generic message, not internals
        print(f"• [api:{identity['name']}] {type(e).__name__}: {e}")
        raise HTTPException(500, "Internal error processing the document")
    return result


@app.get("/v1/doc-types", response_model=List[DocTypeSummary], summary="List supported document types",
         responses={401: _ERROR_RESPONSES[401]}, tags=["document types"])
async def list_doc_types(identity: dict = Depends(require_api_key)):
    return doctypes.list_doctypes()


@app.get("/v1/doc-types/{doc_type}", summary="Full definition of a document type (fields + validation rules)",
         responses={401: _ERROR_RESPONSES[401], 404: {"model": ErrorResponse, "description": "Unknown doc_type"}},
         tags=["document types"])
async def get_doc_type(doc_type: str, identity: dict = Depends(require_api_key)):
    pack = doctypes.get_doctype(doc_type)
    if pack is None:
        raise HTTPException(404, "Unknown doc_type")
    return pack


@app.post("/v1/documents/{document_id}/extract", response_model=ExtractionResult,
          summary="Extract structured fields from an already-processed document",
          responses={**_ERROR_RESPONSES, 404: {"model": ErrorResponse, "description": "No document with this id"}},
          tags=["documents"])
async def extract_document(document_id: str, doc_type: str = Form(..., description="Document type id, see GET /v1/doc-types."),
                           identity: dict = Depends(require_api_key)):
    """Runs on the stored text only, so `evidence` has no line position/bbox (those exist only on the upload response)."""
    docs = qa.load_docs([document_id])
    if not docs:
        raise HTTPException(404, "Document not found")
    try:
        with limiter.slot(name=f"api:{identity['name']}", max_concurrent=limiter.API_MAX_CONCURRENT_PER_KEY):
            return _run_extraction(doc_type, docs[0]["pages"], identity)
    except limiter.Full:
        raise HTTPException(429, "Too many concurrent requests for this API key; retry shortly")


@app.get(
    "/v1/documents/{document_id}",
    response_model=DocumentResult,
    summary="Fetch a previously processed document's text",
    responses={**_ERROR_RESPONSES, 404: {"model": ErrorResponse, "description": "No document with this id"}},
    tags=["documents"],
)
async def get_document(document_id: str, identity: dict = Depends(require_api_key)):
    docs = qa.load_docs([document_id])
    if not docs:
        raise HTTPException(404, "Document not found")
    d = docs[0]
    return DocumentResult(
        document_id=d["id"], filename=d["filename"], seconds=0, cached=True,
        pages=[PageResult(page=p["page"], text=p["text"], lines=[]) for p in d["pages"]],
    )


def _process(data, ext, name, model, langs, conf, mode):
    key = hashlib.sha256(f"{CACHE_VERSION}|{model}|{langs}|{mode}|{conf}|{ext}|".encode() + data).hexdigest()
    doc_id = hashlib.sha256(data).hexdigest()[:16]

    cached = storage.get_cache(key)
    if cached is not None:
        cached = dict(cached, filename=name, document_id=doc_id, cached=True)
        qa.save_doc(doc_id, name, cached["pages"])
        return cached

    result = queue.submit_ocr(data, ext, name, model, langs, conf, mode, emit=lambda **_: None)
    degraded = any(l.get("error") for p in result["pages"] for l in p["lines"])
    if not degraded:  # don't cache/save a run degraded by e.g. Ollama being briefly unavailable
        storage.set_cache(key, result)
        qa.save_doc(doc_id, name, result["pages"])
    result["document_id"] = doc_id
    result["cached"] = False
    return result


# ---------- public trial endpoint (for the marketing site) ----------
# Unauthenticated by design, so it is OFF unless DEMO_ENABLED=1, and deliberately narrow:
# images/PDF up to 5MB and 2 pages, fast OCR mode by default, per-IP and daily request caps, a
# small concurrency pool of its own, and NOTHING is stored (no library entry, no result cache).
# Run it on an instance that holds no customer data and has no API keys worth stealing.
DEMO_MAX_BYTES = 5 * 1024 * 1024
DEMO_MAX_PAGES = 2


def _demo_cfg():
    env = os.environ.get
    return {
        "enabled": env("DEMO_ENABLED") == "1",
        "per_ip_hour": int(env("DEMO_PER_IP_HOUR", 6)),
        "daily_cap": int(env("DEMO_DAILY_CAP", 300)),
        "max_concurrent": int(env("DEMO_MAX_CONCURRENT", 2)),
        "mode": env("DEMO_MODE", "balanced") if env("DEMO_MODE", "balanced") in engine.MODES else "balanced",
        "model": env("DEMO_MODEL", "qwen3.5:4b"),
        "doc_types": [d.strip() for d in env("DEMO_DOC_TYPES", "invoice,payslip").split(",") if d.strip()],
    }


def _client_ip(request: Request):
    """Behind our own nginx (TRUST_PROXY=1) the caller's address is the LAST X-Forwarded-For entry,
    the one the proxy appended itself. Earlier entries are client-supplied and can be forged."""
    if os.environ.get("TRUST_PROXY") == "1":
        xff = request.headers.get("x-forwarded-for", "")
        if xff:
            return xff.split(",")[-1].strip()
    return request.client.host if request.client else "unknown"


def _sniff(data: bytes):
    """File type from the content itself, not from the name the caller gave it."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:5] == b"%PDF-":
        return ".pdf"
    return None


def _trim_pdf(data: bytes, pages: int) -> bytes:
    with tempfile.TemporaryDirectory() as td:
        src, out = Path(td) / "in.pdf", Path(td) / "out.pdf"
        src.write_bytes(data)
        subprocess.run(["gs", "-q", "-dNOPAUSE", "-dBATCH", "-dSAFER", "-dFirstPage=1", f"-dLastPage={pages}",
                        "-sDEVICE=pdfwrite", f"-sOutputFile={out}", str(src)],
                       check=True, capture_output=True, timeout=60)
        return out.read_bytes()


class _NoWorker(Exception):
    pass


def _demo_ocr(data, ext, cfg, emit=None):
    """OCR without touching the library or the cache: nothing about the upload is kept."""
    r = queue._redis()
    if r is not None:   # fail fast instead of making a visitor wait two minutes for a job nobody will run
        from rq import Worker
        if Worker.count(connection=r) == 0:
            raise _NoWorker()
    return queue.submit_ocr(data, ext, f"upload{ext}", cfg["model"], "heb+eng", 80, cfg["mode"],
                            emit=emit or (lambda **_: None), job_timeout=int(os.environ.get("DEMO_JOB_TIMEOUT", "120")))


class DemoPage(BaseModel):
    page: int
    w: int = Field(..., description="Width in pixels of the page image the field boxes refer to.")
    h: int
    text: str
    preview: Optional[str] = Field(None, description="Page image as a data URL. Only for PDFs; images are previewed by the caller.")


class DemoResult(BaseModel):
    pages: List[DemoPage]
    extraction: ExtractionResult
    seconds: float


# Typical durations (seconds) of the two slow stages, learned from the runs this process has served. They
# only shape the progress bar / time-remaining estimate; a wrong guess makes the bar slower or faster, never wrong.
_EMA = {"ocr": 6.0, "extract": 10.0}
_EMA_LOCK = threading.Lock()


def _ema_update(key, secs):
    with _EMA_LOCK:
        _EMA[key] = 0.7 * _EMA[key] + 0.3 * min(max(secs, 0.5), 120.0)


class DemoProgress:
    """Turns pipeline events + elapsed time into {stage, percent, eta}. Monotonic: the bar never moves back.
    Windows: prepare 0-5%, OCR 5-70%, field extraction 70-97%, finishing 97-100%."""

    def __init__(self):
        self.stage, self.t_stage, self.t0 = "prepare", time.time(), time.time()
        self.ocr_frac, self.last = 0.0, 0

    def set_stage(self, stage):
        self.stage, self.t_stage = stage, time.time()

    def ocr_event(self, event=None, **kw):
        pages = max(int(kw.get("pages") or 1), 1)
        if event == "rendering_pdf":
            f = 0.05
        elif event == "analyzing":
            f = 0.25 * (kw.get("done", 0) / pages)
        elif event == "line_done" and kw.get("total"):
            f = 0.25 + 0.75 * (((kw.get("page") or 1) - 1) + kw.get("done", 0) / kw["total"]) / pages
        else:
            return
        self.ocr_frac = max(self.ocr_frac, min(f, 1.0))

    def snapshot(self):
        now = time.time()
        t = now - self.t_stage
        eta = None
        if self.stage == "prepare":
            pct = 2
        elif self.stage == "ocr":
            ema = _EMA["ocr"]
            p = min(0.98, max(self.ocr_frac, 0.9 * (1 - math.exp(-t / ema))))
            pct = 5 + 65 * p
            rem = t * (1 - self.ocr_frac) / self.ocr_frac if self.ocr_frac >= 0.2 else ema * (1 - p)
            eta = rem + _EMA["extract"]
        elif self.stage == "extract":
            ema = _EMA["extract"]
            p = min(0.95, 1 - math.exp(-t / ema))
            pct = 70 + 27 * p
            eta = max(2.0, ema - t) if t < ema else 2.0
        else:
            pct, eta = 99, 1.0
        self.last = max(self.last, int(pct))
        return {"stage": self.stage, "percent": self.last, "eta": None if eta is None else int(math.ceil(eta))}


def _demo_error(e):
    """Exception -> (http status, safe message). Details stay in the server log."""
    if isinstance(e, HTTPException):
        return e.status_code, e.detail
    if isinstance(e, limiter.Full):
        return 429, "The trial is busy; retry shortly"
    if isinstance(e, _NoWorker):
        print("• [demo] no OCR worker is listening on the queue")
        return 503, "The trial is temporarily unavailable"
    if isinstance(e, TimeoutError):
        return 504, "Processing timed out"
    print(f"• [demo] {type(e).__name__}: {e}")
    return 500, "Internal error processing the document"


async def _demo_prepare(request, file, doc_type):
    """Everything that must be answered with a plain HTTP status before any work starts."""
    cfg = _demo_cfg()
    if not cfg["enabled"]:
        raise HTTPException(404, "Not found")
    if doc_type not in cfg["doc_types"] or doctypes.get_doctype(doc_type) is None:
        raise HTTPException(422, "Unsupported doc_type for the trial")
    data = await file.read(DEMO_MAX_BYTES + 1)
    if len(data) > DEMO_MAX_BYTES:
        raise HTTPException(413, "File larger than 5MB")
    ext = _sniff(data)
    if ext is None:
        raise HTTPException(415, "Only PNG, JPG and PDF files are supported")
    ip = _client_ip(request)
    # a limit of 0 (or less) disables that check (DEMO_PER_IP_HOUR=0 / DEMO_DAILY_CAP=0)
    over_ip = cfg["per_ip_hour"] > 0 and not ratelimit.hit(f"demo:ip:{ip}", cfg["per_ip_hour"], 3600)
    over_day = cfg["daily_cap"] > 0 and not ratelimit.hit("demo:day", cfg["daily_cap"], 86400)
    if over_ip or over_day:
        raise HTTPException(429, "Trial limit reached; try again later")
    return data, ext, cfg


def _demo_job(data, ext, doc_type, cfg, prog=None):
    """The blocking part: OCR + extraction. Runs in a worker thread, never on the event loop."""
    prog = prog or DemoProgress()
    with limiter.slot(name="demo", max_concurrent=cfg["max_concurrent"]):
        if ext == ".pdf":
            try:
                data = _trim_pdf(data, DEMO_MAX_PAGES)
            except Exception:
                raise HTTPException(400, "Could not read the PDF")
        prog.set_stage("ocr")
        t = time.time()
        ocr = _demo_ocr(data, ext, cfg, emit=prog.ocr_event)
        _ema_update("ocr", time.time() - t)
        prog.set_stage("extract")
        t = time.time()
        extraction = _run_extraction(doc_type, ocr["pages"], {"name": "demo"})
        _ema_update("extract", time.time() - t)
    pages = [DemoPage(page=p["page"], w=p["w"], h=p["h"], text=p["text"], preview=p.get("preview")) for p in ocr["pages"]]
    return DemoResult(pages=pages, extraction=extraction, seconds=ocr.get("seconds", 0))


_DEMO_RESPONSES = {404: {"model": ErrorResponse, "description": "Trial not enabled on this server"},
                   **{k: v for k, v in _ERROR_RESPONSES.items() if k in (413, 415, 422, 429, 503)},
                   400: {"model": ErrorResponse, "description": "File could not be read"}}


@app.post("/v1/demo/extract", response_model=DemoResult, tags=["demo"],
          summary="Public trial: upload a document, get structured fields (nothing is stored)",
          responses=_DEMO_RESPONSES)
async def demo_extract(request: Request, file: UploadFile = File(...),
                       doc_type: str = Form("invoice", description="invoice or payslip")):
    data, ext, cfg = await _demo_prepare(request, file, doc_type)
    try:
        return await run_in_threadpool(_demo_job, data, ext, doc_type, cfg)
    except Exception as e:
        code, detail = _demo_error(e)
        raise HTTPException(code, detail)


@app.post("/v1/demo/extract-stream", tags=["demo"],
          summary="Same as /v1/demo/extract, but streams progress as newline-delimited JSON",
          description="Validation errors are normal HTTP errors. Once processing starts the response is 200 and a stream of lines: "
                      "`{event:'progress', stage, percent, eta}` ... then `{event:'result', data}` or `{event:'error', status, detail}`.",
          responses=_DEMO_RESPONSES)
async def demo_extract_stream(request: Request, file: UploadFile = File(...),
                              doc_type: str = Form("invoice", description="invoice or payslip")):
    data, ext, cfg = await _demo_prepare(request, file, doc_type)
    prog, out = DemoProgress(), std_queue.Queue()

    def work():
        try:
            out.put(("result", _demo_job(data, ext, doc_type, cfg, prog).model_dump(mode="json")))
        except Exception as e:
            out.put(("error", _demo_error(e)))

    threading.Thread(target=work, daemon=True).start()

    def line(obj):
        return (json.dumps(obj, ensure_ascii=False) + "\n").encode()

    async def gen():
        yield line({"event": "progress", **prog.snapshot()})
        last = None
        while True:
            try:
                kind, payload = await asyncio.to_thread(out.get, True, 0.4)
            except std_queue.Empty:
                snap = prog.snapshot()
                if snap != last:
                    last = snap
                    yield line({"event": "progress", **snap})
                continue
            if kind == "result":
                prog.set_stage("finish")
                yield line({"event": "progress", **prog.snapshot(), "percent": 100, "eta": 0})
                yield line({"event": "result", "data": payload})
            else:
                yield line({"event": "error", "status": payload[0], "detail": payload[1]})
            return

    return StreamingResponse(gen(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


# ---------- single-container "edge" mode (Azure Container Apps) ----------
# SITE_DIR=<dir>      also serve the marketing site (site/dist) from this app, so one container is the whole front.
# EDGE_ONLY_DEMO=1    expose nothing but the trial endpoints, the site and /healthz (docs, key-protected API and
#                     everything else answer 404) - the internet-facing deployment must not publish the full API.
EDGE_ONLY_DEMO = os.environ.get("EDGE_ONLY_DEMO") == "1"
_EDGE_ALLOWED = ("/v1/demo/", "/healthz")


@app.middleware("http")
async def _edge_guard(request: Request, call_next):
    if EDGE_ONLY_DEMO:
        path = request.url.path
        site = bool(os.environ.get("SITE_DIR"))
        allowed = path.startswith(_EDGE_ALLOWED[0]) or path == "/healthz" or (
            site and not path.startswith(("/v1/", "/docs", "/redoc", "/openapi", "/internal")))
        if not allowed:
            from starlette.responses import JSONResponse
            return JSONResponse({"detail": "Not found"}, status_code=404)
    resp = await call_next(request)
    if os.environ.get("SITE_DIR") and not request.url.path.startswith(("/v1/", "/healthz")):
        resp.headers.setdefault("Cache-Control", "no-cache")     # a new deploy must show up on reload
    return resp


@app.get("/healthz", include_in_schema=False)
def healthz():
    return {"ok": True}


@app.get("/v1/demo/warm", status_code=204, tags=["demo"], summary="Wake the model server (called when the trial page opens)")
async def demo_warm():
    """On Azure the GPU app scales to zero. The page calls this on load, so the GPU starts while the visitor picks a file."""
    if not _demo_cfg()["enabled"]:
        return                                   # 204 either way: a 404 would show up as a console error on the page

    def ping():
        try:
            urllib.request.urlopen(f"{engine.OLLAMA_BASE}/api/version", timeout=3).read()
        except Exception:
            pass
    threading.Thread(target=ping, daemon=True).start()


def _mount_site():
    d = os.environ.get("SITE_DIR")
    if d and Path(d).is_dir():
        from fastapi.staticfiles import StaticFiles
        app.mount("/", StaticFiles(directory=d, html=True), name="site")


_mount_site()


if __name__ == "__main__":
    import argparse
    import sys

    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("create-key", help="Create a new API key (shown once).")
    p.add_argument("--name", required=True, help="Label for this key (used for rate-limit accounting and audit logging).")

    sub.add_parser("list-keys", help="List API keys (names + creation time + active status; never the key itself).")

    p = sub.add_parser("revoke-key", help="Revoke an API key by name.")
    p.add_argument("--name", required=True)

    sub.add_parser("serve", help="Run the API server (same as running this script with no subcommand).")

    args = ap.parse_args()
    if args.cmd == "create-key":
        try:
            raw = auth.create_key(args.name)
        except ValueError as e:
            sys.exit(f"error: {e}")
        print(f"API key for '{args.name}' — store this now, it will not be shown again:\n{raw}")
    elif args.cmd == "list-keys":
        for k in auth.list_keys():
            print(f"{'active' if k['active'] else 'revoked':8} {k['name']:30} created={k['created']} hash={k['key_hash_prefix']}…")
    elif args.cmd == "revoke-key":
        print("revoked" if auth.revoke_key(args.name) else "no such active key")
    else:
        import uvicorn
        uvicorn.run("api_server:app",
                     host=os.environ.get("OCR_API_HOST", "0.0.0.0"),
                     port=int(os.environ.get("OCR_API_PORT", 8000)))
