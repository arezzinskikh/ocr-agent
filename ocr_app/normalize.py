"""Deterministic parsing/normalization of raw strings copied out of OCR text (stdlib only).

The LLM is only ever asked to *copy* a value exactly as written in the document. Turning that
raw string into a number / ISO date / clean id happens here, in plain code, so the result is
reproducible, testable, and can be checked against the OCR text ("grounding").
"""
import datetime
import re
import unicodedata

_BIDI = dict.fromkeys(map(ord, "\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"))
_NIQQUD = re.compile(r"[\u0591-\u05C7]")
_CURRENCY = re.compile(r"(₪|\bNIS\b|\bILS\b|ש\"ח|ש״ח|שקל(?:ים)?|\$|€|USD|EUR)", re.IGNORECASE)

HEBREW_MONTHS = {
    "ינואר": 1, "פברואר": 2, "מרץ": 3, "מרס": 3, "אפריל": 4, "מאי": 5, "יוני": 6,
    "יולי": 7, "אוגוסט": 8, "ספטמבר": 9, "אוקטובר": 10, "נובמבר": 11, "דצמבר": 12,
}


def norm_text(t):
    """Canonical form for comparing strings: NFKC, no bidi marks/niqqud/quotes, collapsed spaces."""
    t = unicodedata.normalize("NFKC", _NIQQUD.sub("", str(t or "")).translate(_BIDI))
    t = re.sub(r"[\"'`´״׳]", "", t)
    return re.sub(r"\s+", " ", t).strip().lower()


def parse_money(raw):
    """'₪385,000.50' -> 385000.5 ; '1.234,50' -> 1234.5 ; '(120.00)' / '120.00-' -> -120.0. None if no number."""
    if raw is None:
        return None
    s = norm_text(raw)
    neg = s.startswith("(") and s.endswith(")") or s.endswith("-") or s.startswith("-") or s.startswith("−")
    s = _CURRENCY.sub("", s)
    s = re.sub(r"[^\d.,]", "", s)
    if not re.search(r"\d", s):
        return None
    if "," in s and "." in s:
        dec = "," if s.rfind(",") > s.rfind(".") else "."
        thou = "." if dec == "," else ","
        s = s.replace(thou, "").replace(dec, ".")
    elif "," in s:
        head, _, tail = s.rpartition(",")
        s = s.replace(",", "") if (len(tail) == 3 and head) or s.count(",") > 1 else s.replace(",", ".")
    elif s.count(".") > 1:
        s = s.replace(".", "")
    try:
        v = float(s)
    except ValueError:
        return None
    return -v if neg else v


def parse_int(raw):
    v = parse_money(raw)
    return int(round(v)) if v is not None else None


def clean_id(raw, width=9):
    """Digits only; Israeli ids/company numbers are zero-padded to 9 digits. None if no digits."""
    d = re.sub(r"\D", "", norm_text(raw))
    if not d:
        return None
    return d.zfill(width) if len(d) <= width else d


def parse_date(raw):
    """Day-first (Israeli) numeric dates, ISO, and '12 בנובמבר 2026'. Returns 'YYYY-MM-DD' or None."""
    if raw is None:
        return None
    s = norm_text(raw)
    m = re.search(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", s)
    if m:
        y, mo, d = map(int, m.groups())
        return _iso(y, mo, d)
    m = re.search(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})", s)
    if m:
        d, mo, y = map(int, m.groups())
        return _iso(y + 2000 if y < 100 else y, mo, d)
    m = re.search(r"(\d{1,2})\s*ב?([\u05D0-\u05EA]+)\s*,?\s*(\d{4})", s)
    if m and m.group(2) in HEBREW_MONTHS:
        return _iso(int(m.group(3)), HEBREW_MONTHS[m.group(2)], int(m.group(1)))
    return None


def parse_period(raw):
    """Month period for payslips etc.: '03/2026' / '2026-03' / 'מרץ 2026' -> '2026-03'."""
    if raw is None:
        return None
    s = norm_text(raw)
    m = re.search(r"(\d{4})[-/.](\d{1,2})", s)
    if m and 1 <= int(m.group(2)) <= 12:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}"
    m = re.search(r"(\d{1,2})[-/.](\d{4})", s)
    if m and 1 <= int(m.group(1)) <= 12:
        return f"{int(m.group(2)):04d}-{int(m.group(1)):02d}"
    m = re.search(r"([\u05D0-\u05EA]+)\s*,?\s*(\d{4})", s)
    if m and m.group(1) in HEBREW_MONTHS:
        return f"{int(m.group(2)):04d}-{HEBREW_MONTHS[m.group(1)]:02d}"
    return None


def _iso(y, mo, d):
    try:
        return datetime.date(y, mo, d).isoformat()
    except ValueError:
        return None


def money_tokens(text):
    """All numeric tokens in `text`, parsed — used to check that an extracted amount really appears."""
    out = []
    for tok in re.findall(r"(?<!\d)(?<!\d-)(?<!\d/)(?:\d[\d,.]*\d|\d)(?!\d|[-/]\d)", norm_text(text)):
        v = parse_money(tok)
        if v is not None:
            out.append(v)
    return out
