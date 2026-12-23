"""Structured extraction: OCR text + a document-type pack -> typed fields, evidence, validation.

Pipeline (same for every domain; only the pack differs):
  1. The LLM is asked to COPY each field's value exactly as written (raw strings, JSON-schema
     constrained output). It is never asked to compute, convert or interpret.
  2. Deterministic code (normalize.py) turns raw strings into numbers / ISO dates / clean ids.
  3. Grounding: every value must be found in the OCR text. A value the model "made up" or
     "repaired" is flagged — this is the main defense against hallucination.
  4. The pack's rules (validators.py) cross-check the values: sums, VAT, ID check digits, dates.
  5. Anything missing / ungrounded / failing a rule marks the document `needs_review` with the
     exact reasons, so a human only looks at the documents (and fields) that need it.

`confidence` is a transparent heuristic, NOT a calibrated probability: it must be calibrated
against a labeled benchmark before being quoted to customers.
"""
import difflib
import json
import os
import re
import time
import urllib.request

from . import anchors, doctypes, reconcile, validators
from . import normalize as N

OLLAMA_BASE = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
OLLAMA = f"{OLLAMA_BASE}/api/chat"
DEFAULT_MODEL = os.environ.get("EXTRACT_MODEL", "qwen3.5:4b")
MAX_CHARS = 14000          # head+tail kept for long documents (totals are usually at the end)
MAX_ROWS = 200
REVIEW_CONF = 0.5          # a required field below this sends the document to review

SYSTEM_PROMPT = (
    "You extract structured data from the OCR text of a business document (usually Hebrew, sometimes "
    "mixed with English). Rules: (1) Copy every value EXACTLY as written in the text: same digits, same "
    "spelling, same punctuation. (2) If a field is absent or you are not sure, return null. Never guess, "
    "compute, convert or translate. (3) The text comes from OCR and may contain mistakes; copy them as "
    "they are instead of fixing them. (4) For amounts, copy the number as printed. (5) Output only JSON "
    "matching the schema."
)


class ExtractionError(Exception):
    pass


class UnknownDocType(ExtractionError):
    pass


# ---------- prompt / schema ----------
def _nullable_string():
    return {"anyOf": [{"type": "string"}, {"type": "null"}]}


def build_schema(pack):
    props = {}
    for f in pack["fields"]:
        if f.get("anchor_only"):
            continue
        if f["type"] == "array":
            cols = {s["name"]: _nullable_string() for s in f["items"]}
            props[f["name"]] = {"type": "array", "items": {
                "type": "object", "properties": cols, "required": list(cols), "additionalProperties": False}}
        else:
            props[f["name"]] = _nullable_string()
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


def _describe(f, indent=""):
    extra = ""
    if f["type"] == "enum":
        extra = " One of: " + " | ".join(f"{k} ({', '.join(v[:2])})" for k, v in f["values"].items()) + "."
    return f"{indent}- {f['name']} ({f['label']}): {f.get('description', '')}{extra}".rstrip()


def doc_text(pages):
    parts = [f"--- page {p.get('page', i)} ---\n{p.get('text', '')}" for i, p in enumerate(pages, 1)]
    text = "\n".join(parts)
    if len(text) > MAX_CHARS:
        h = MAX_CHARS // 2
        text = text[:h] + "\n[... middle of the document omitted ...]\n" + text[-h:]
    return text


def build_prompt(pack, text):
    lines = [f"Document type: {pack['name']} ({pack.get('name_en', pack['id'])})", "Fields to extract:"]
    for f in pack["fields"]:
        if f.get("anchor_only"):
            continue
        lines.append(_describe(f))
        for s in f.get("items", []):
            lines.append(_describe(s, "    "))
    if pack.get("hints"):
        lines += ["", "Guidance: " + pack["hints"]]
    lines += ["", "Document text:", "<<<", text, ">>>"]
    return SYSTEM_PROMPT, "\n".join(lines)


def llm_json(model, system, user, schema, timeout=300):
    """One constrained-JSON chat call to Ollama. Tests replace this with a fake."""
    body = {"model": model, "stream": False, "think": False, "format": schema, "keep_alive": "30m",
            "options": {"temperature": 0, "num_ctx": 16384, "num_predict": 2048},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    req = urllib.request.Request(OLLAMA, json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(json.load(r)["message"]["content"])


def _call_llm(llm, model, system, user, schema):
    last = None
    for _ in range(2):  # one retry: a constrained generation can occasionally come back truncated
        try:
            out = llm(model, system, user, schema)
            if isinstance(out, dict):
                return out
            last = ValueError("model did not return a JSON object")
        except ValueError as e:
            last = e
        except (OSError, KeyError) as e:
            raise ExtractionError(f"vision/LLM model unavailable: {e}") from e
    raise ExtractionError(f"model returned invalid JSON: {last}")


# ---------- parsing + grounding ----------
_DATE_RX = re.compile(r"\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}|\d{1,2}\s*ב?[\u05D0-\u05EA]+\s*,?\s*\d{4}")


def _dates_in(text):
    return {N.parse_date(m) for m in _DATE_RX.findall(N.norm_text(text))} - {None}


def _flatten(pages):
    out = []
    for p in pages:
        src = p.get("lines") or [{"text": t} for t in (p.get("text") or "").split("\n")]
        for i, l in enumerate(src):
            t = l.get("text") or ""
            if t.strip():
                out.append({"page": p.get("page", 1), "line": i, "text": t, "norm": N.norm_text(t),
                            "conf": l.get("conf"), "bbox": l.get("bbox")})
    return out


def _parse(field, raw):
    t = field["type"]
    if t in ("money", "number"):
        return N.parse_money(raw)
    if t == "integer":
        return N.parse_int(raw)
    if t == "date":
        return N.parse_date(raw)
    if t == "period":
        return N.parse_period(raw)
    if t == "id_il":
        v = N.clean_id(raw)
        # all zeros / a tiny number is a placeholder or another reference number (e.g. "מספרכם 00066"), not an id
        return v if v and v.isdigit() and int(v) >= 1_000_000 else None
    if t == "enum":
        n, best, best_len = N.norm_text(raw), None, 0
        for key, syns in field["values"].items():
            for s in syns:
                s = N.norm_text(s)
                if s and s in n and len(s) > best_len:
                    best, best_len = key, len(s)
        return best
    return raw.strip()


def _ground(ftype, raw, value, lines, prefer=None):
    """Is this value really in the OCR text? -> (bool, matching line or None)."""
    if ftype in ("money", "number", "integer"):
        hits = [l for l in lines if any(abs(v - value) < 0.005 for v in N.money_tokens(l["text"]))]
        if not hits:
            return False, None
        if prefer:                                     # several lines print this number: point at the one with the field's label
            hits.sort(key=lambda l: 0 if prefer.search(l["text"]) else 1)
        return True, hits[0]
    if ftype == "date":
        for l in lines:
            if value in _dates_in(l["text"]):
                return True, l
        return False, None
    if ftype == "id_il":
        digits = re.sub(r"\D", "", raw)
        for l in lines:
            if digits and digits in re.sub(r"\D", "", l["text"]):
                return True, l
        return False, None
    n = N.norm_text(raw)
    if not n:
        return False, None
    for l in lines:
        if n in l["norm"]:
            return True, l
    toks = set(n.split())
    for l in lines:
        if toks and toks <= set(l["norm"].split()):
            return True, l
    for l in lines[:400]:
        if len(l["norm"]) <= 2.5 * len(n) and difflib.SequenceMatcher(None, n, l["norm"]).ratio() >= 0.85:
            return True, l
    if toks and toks <= set().union(*(set(l["norm"].split()) for l in lines)):  # words spread over several lines
        return True, None
    return False, None


def _result(field, raw, lines):
    raw = None if raw is None or not str(raw).strip() else str(raw).strip()
    if raw is None:
        return {"raw": None, "value": None, "grounded": False, "confidence": 0.0, "evidence": None}
    value = _parse(field, raw)
    if value is None and field["type"] == "id_il":     # placeholder / not an id: same as not printed
        return {"raw": None, "value": None, "grounded": False, "confidence": 0.0, "evidence": None}
    if value is None:
        return {"raw": raw, "value": None, "grounded": False, "confidence": 0.1, "evidence": None, "parse_error": True}
    grounded, line = _ground(field["type"], raw, value, lines, anchors.MONEY_LABELS.get(field["name"]))
    ocr_conf = line.get("conf") if line else None
    conf = 0.9 if grounded else 0.25
    if ocr_conf is not None:
        conf *= 0.7 + 0.3 * min(max(ocr_conf, 0), 100) / 100
    ev = {"page": line["page"], "line": line["line"], "bbox": line["bbox"], "ocr_conf": ocr_conf} if line else None
    return {"raw": raw, "value": value, "grounded": grounded, "confidence": round(conf, 2), "evidence": ev}


def _set(res, new, line, reason):
    old = res.get("value")
    res.update(new)
    res.update(grounded=True, confidence=0.9,
               evidence={"page": line["page"], "line": line["line"], "bbox": line["bbox"], "ocr_conf": line.get("conf")})
    res.pop("parse_error", None)
    if old is not None and old != res["value"]:
        res["corrected"] = {"from": old, "reason": reason}
        return {"field": None, "from": old, "to": res["value"], "reason": reason}
    return None


ANCHOR_WINS = {"invoice_number", "issue_date", "supplier_tax_id"}          # a labelled value beats the model's
ANCHOR_FILLS = {"supplier_name", "customer_name"}                          # ...these only if the model is empty/ungrounded/padded


def _apply_text_anchors(pack, fields, values, lines, A):
    out = []
    by = {f["name"]: f for f in pack["fields"] if f["type"] != "array"}
    for name, (raw, line) in A.items():
        f = by.get(name)
        if f is None:
            continue
        new = _result(f, raw, lines)
        if new["value"] is None:
            continue
        cur = fields[name]
        same = cur.get("value") == new["value"]
        if f.get("anchor_only") or cur.get("value") is None or not cur.get("grounded"):
            take = True
        elif name in ANCHOR_WINS:
            take = not same
        elif name in ANCHOR_FILLS:
            take = not same and N.norm_text(raw) in N.norm_text(str(cur["value"]))
        else:
            take = False
        if take:
            c = _set(cur, new, line, "label_in_document")
            values[name] = cur["value"]
            if c:
                c["field"] = name
                out.append(c)
    return out


def _apply_money_anchors(pack, fields, values, M):
    """The labelled line is the evidence for an amount (6,600.00 is printed twice: before and after the discount)."""
    out = []
    by = {f["name"]: f for f in pack["fields"] if f["type"] != "array"}
    for name in ("subtotal", "vat_amount", "total", "discount_amount", "vat_rate"):
        f = by.get(name)
        if f is None or name not in M:
            continue
        v, raw, line = M[name]
        cur = fields[name]
        if f.get("anchor_only") or cur.get("value") is None:
            _set(cur, {"raw": raw, "value": v}, line, "label_in_document")
            values[name] = v
        elif abs((cur.get("value") or 0) - v) < 0.005:
            cur["evidence"] = {"page": line["page"], "line": line["line"], "bbox": line["bbox"], "ocr_conf": line.get("conf")}
            cur["grounded"] = True
    return out


def _apply_payments(pack, fields, values, lines):
    f = next((x for x in pack["fields"] if x["name"] == "payments" and x["type"] == "array"), None)
    if f is None:
        return []
    rows = []
    for p in anchors.payments(lines)[:MAX_ROWS]:
        row = {}
        for sub in f["items"]:
            res = _result(sub, p.get(sub["name"]), lines)
            if res["value"] is not None:
                res.update(grounded=True, confidence=0.9,
                           evidence={"page": p["line"]["page"], "line": p["line"]["line"], "bbox": p["line"]["bbox"], "ocr_conf": p["line"].get("conf")})
            row[sub["name"]] = res
        rows.append(row)
    fields["payments"] = rows
    values["payments"] = [{k: c["value"] for k, c in r.items()} for r in rows]
    return []


def _title_kind(pack, fields, values, lines):
    """The document title is printed near the top; the longest known title there wins over the model's pick
    (e.g. "חשבונית מס קבלה" must not become just "קבלה")."""
    out = []
    head = " ".join(l["norm"] for l in lines[:14])
    for f in pack["fields"]:
        if f["type"] != "enum":
            continue
        best, best_len, best_syn = None, 0, None
        for key, syns in f["values"].items():
            for syn in syns:
                n = N.norm_text(syn)
                if n and n in head and len(n) > best_len:
                    best, best_len, best_syn = key, len(n), syn
        old = values.get(f["name"])
        if best and best != old:
            ln = next((l for l in lines[:14] if N.norm_text(best_syn) in l["norm"]), None)
            res = fields[f["name"]]
            res.update(value=best, raw=best_syn, grounded=True, confidence=0.8,
                       evidence={"page": ln["page"], "line": ln["line"], "bbox": ln["bbox"], "ocr_conf": ln.get("conf")} if ln else None,
                       corrected={"from": old, "reason": "document_title"})
            res.pop("parse_error", None)
            values[f["name"]] = best
            out.append({"field": f["name"], "from": old, "to": best, "reason": "document_title"})
    return out


# ---------- main entry ----------
def extract(doctype_id, pages, model=None, *, llm=None, today=None):
    """pages: [{"page": n, "text": str, "lines": [{"text", "conf", "bbox"}]}] (lines optional)."""
    pack = doctypes.get_doctype(doctype_id)
    if pack is None:
        raise UnknownDocType(f"unknown doc_type {doctype_id!r}")
    t0 = time.time()
    lines = _flatten(pages)
    if not lines:
        raise ExtractionError("document has no text to extract from")
    system, user = build_prompt(pack, doc_text(pages))
    model = model or DEFAULT_MODEL
    raw = _call_llm(llm or llm_json, model, system, user, build_schema(pack))

    fields, values = {}, {}
    for f in pack["fields"]:
        if f["type"] == "array":
            rows = [] if f.get("anchor_only") else [r for r in (raw.get(f["name"]) or []) if isinstance(r, dict)][:MAX_ROWS]
            res_rows = [{s["name"]: _result(s, r.get(s["name"]), lines) for s in f["items"]} for r in rows]
            res_rows = [r for r in res_rows if any(c["raw"] for c in r.values())]
            fields[f["name"]] = res_rows
            values[f["name"]] = [{k: c["value"] for k, c in r.items()} for r in res_rows]
        else:
            fields[f["name"]] = _result(f, raw.get(f["name"]), lines)
            values[f["name"]] = fields[f["name"]]["value"]

    A_money, A_text = anchors.money(lines), anchors.texts(lines)
    corrections = _apply_text_anchors(pack, fields, values, lines, A_text)
    corrections += reconcile.apply(pack, fields, values, lines, A_money)
    corrections += _title_kind(pack, fields, values, lines)
    corrections += _apply_money_anchors(pack, fields, values, A_money)
    corrections += _apply_payments(pack, fields, values, lines)
    issues = validators.run_rules(pack.get("rules", []), validators.Ctx(values, today))
    bad_fields = {fl for i in issues if i["severity"] == "error" for fl in i["fields"]}
    for name in bad_fields & set(fields):
        if not isinstance(fields[name], list):
            fields[name]["confidence"] = min(fields[name]["confidence"], 0.4)

    reasons = []
    for f in pack["fields"]:
        res = fields[f["name"]]
        if f["type"] == "array":
            if f.get("required") and not res:
                reasons.append({"code": "missing_required", "field": f["name"]})
            for i, row in enumerate(res):
                for col, c in row.items():
                    if c["raw"] and not c["grounded"]:
                        reasons.append({"code": "ungrounded", "field": f"{f['name']}[{i}].{col}"})
            continue
        if f.get("required") and res["raw"] is None:
            reasons.append({"code": "missing_required", "field": f["name"]})
        elif res.get("parse_error"):
            reasons.append({"code": "unparseable", "field": f["name"]})
        elif res["raw"] and not res["grounded"]:
            reasons.append({"code": "ungrounded", "field": f["name"]})
        elif f.get("required") and res["confidence"] < REVIEW_CONF:
            reasons.append({"code": "low_confidence", "field": f["name"]})
    reasons += [{"code": "validation_failed", "rule": i["rule"], "fields": i["fields"]}
                for i in issues if i["severity"] == "error"]

    return {
        "doc_type": {"id": pack["id"], "name": pack["name"], "version": pack.get("version", 1), "status": pack["status"]},
        "fields": fields, "values": values,
        "validation": {"passed": not any(i["severity"] == "error" for i in issues), "issues": issues},
        "needs_review": bool(reasons), "review_reasons": reasons, "corrections": corrections,
        "model": model, "seconds": round(time.time() - t0, 2),
    }
