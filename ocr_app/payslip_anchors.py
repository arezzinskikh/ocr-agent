"""Label-anchored reading of Israeli payslips (stdlib only), the counterpart of anchors.py for invoices.

A payslip is three tables and a set of boxes: pay components (right/centre), mandatory and voluntary
deductions (below), employer contributions and totals (left column). OCR returns each printed row as one line
of text, so rows are recognised by their label and by where they sit on the page (bbox), and every value is
checked afterwards by the pack's arithmetic rules (components = gross, deductions = total, gross - deductions =
net). Anything that does not add up goes to manual review instead of being shown as correct.
"""
import re

from . import normalize as N

Q = "[\"״”'׳]"
QC = "\"״”'׳"   # the same characters, for use inside a character class
AMOUNT = re.compile(r"(?<!\d)-?\d[\d,]*\.\d{2}(?!\d)")
DATE = re.compile(r"\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}")
HEB = re.compile(r"[\u05D0-\u05EA]")

MONEY_LABELS = {
    "gross_salary": re.compile(rf"סה{Q}כ\s*תשלומים|שכר\s*ברוטו|סה{Q}כ\s*ברוטו|סה{Q}כ\s*שכר\s*ברוטו"),
    "total_deductions": re.compile(rf"סה{Q}כ\s*ניכויים"),
    "net_payable": re.compile(r"(?<!ה)לתשלום(?!ים)"),
    "net_salary": re.compile(r"שכר\s*נטו|נטו\s*שכר"),
    "employer_pension": re.compile(rf"קופ{Q}?ג\s*מעסיק|(?:פנסיה|תגמולים)\s*מעסיק|מעסיק\s*(?:פנסיה|תגמולים)"),
    "employer_severance": re.compile(r"פיצויים\s*חודש"),
    "employer_study_fund": re.compile(rf"קה{Q}?ל\s*מעסיק|השתלמות\s*מעסיק|מעסיק\s*השתלמות"),
}

# deduction rows: first match wins (study fund before pension: "קרן השתלמות מגדל" is a study fund)
KINDS = [
    ("income_tax", re.compile(r"מס\s*הכנסה")),
    ("health_tax", re.compile(r"בריאות")),
    ("national_insurance", re.compile(r"לאומי|ב\.?ל\.?\b")),
    ("study_fund", re.compile(rf"השתלמות|קה{Q}?ל|אנליסט|השת\b")),
    ("pension", re.compile(rf"פנסיה|פנס\b|מקפת|גמל|קופ{Q}?ג|תגמולים|הראל|מגדל|מנורה|הפניקס|כלל\b|מיטב|אלטשולר|איילון|הלמן|אקסלנס")),
]
KIND_FIELD = {"income_tax": "income_tax", "national_insurance": "national_insurance", "health_tax": "health_tax",
              "pension": "employee_pension", "study_fund": "employee_study_fund"}
LABEL_WORDS = {"שם", "עובד", "מחלקה", "תעודת", "זהות", "תת", "דרוג", "דרגה", "וותק", "תחילת", "עבודה"}


def _txt(l):
    return l["text"].replace("\u200e", "").replace("\u200f", "")


def _x0(l):
    return (l.get("bbox") or [0])[0]


def _y(l):
    b = l.get("bbox") or [0, 0, 0, 0]
    return b[1]


def _width(lines):
    return max([(l.get("bbox") or [0, 0, 0])[2] for l in lines] + [1])


def _amounts(t):
    return [(N.parse_money(a), a) for a in AMOUNT.findall(t)]


def money(lines):
    """{field: (value, raw, line)} for amounts printed on the same line as their label."""
    out = {}
    for name, rx in MONEY_LABELS.items():
        for l in lines:
            t = _txt(l)
            m = rx.search(t)
            if not m:
                continue
            am = _amounts(t)
            if am:
                v, raw = am[-1] if name in ("gross_salary", "total_deductions", "net_payable", "net_salary") else am[-1]
                if v is not None:
                    out[name] = (v, raw, l)
                    break
    return out


_ID9 = re.compile(r"(?<![\d.,/-])(\d{9})(?![\d.,/-])")
_NOT_AN_EMPLOYEE_ID = re.compile(r"תיק|ניכויים|תאגיד|מספר|ח\.?\s?פ|עוסק|מס\s*הכנסה|ביטוח|פנסיה|קופ")


def _employee_row(lines, employer_id=""):
    """The line holding the employee's 9-digit id. The header ('תעודת זהות') is the anchor, but OCR can sort the
    header and its data row in either order, so the window is geometric; the employer's company number and the
    tax / national-insurance file numbers printed in the same corner are never an employee id."""
    cands = []
    for i, l in enumerate(lines[:40]):
        t = _txt(l)
        if _NOT_AN_EMPLOYEE_ID.search(t):
            continue
        for m in _ID9.finditer(t):
            if m.group(1) != employer_id:
                cands.append((i, l, m.group(1)))
    if not cands:
        return None
    hdr = next((l for l in lines[:40] if re.search(r"תעודת\s*זהות", _txt(l))), None)
    named = [c for c in cands if len(re.findall(r"[\u05D0-\u05EA]{2,}", _txt(c[1]))) >= 2]
    if hdr is not None:
        below = [c for c in cands if -15 <= _y(c[1]) - _y(hdr) <= 110]    # the data row sits right under its header
        pool = [c for c in below if c in named] or below or []
        pool = sorted(pool, key=lambda c: _y(c[1]))
    else:
        pool = named                                   # no header: only a row that carries a person's name
    if not pool:
        return None                                    # never guess: the corner holds tax-file numbers
    return pool[0][1], pool[0][2]


def texts(lines):
    out = {}
    W = _width(lines)
    head = lines[:14]
    for l in lines[:10]:                               # title: "תלוש משכורת לחודש 11/2026"
        t = _txt(l)
        if re.search(r"תלוש|משכורת|לחודש", t):
            m = re.search(r"(?<!\d)(\d{1,2})\s*/\s*(20\d{2})(?!\d)", t)
            if m:
                out["period"] = (f"{m.group(1)}/{m.group(2)}", l)
                break
    for l in head:                                     # employer: "<name> בע"מ כתובת: ..."
        t = _txt(l)
        pre = re.split(r"כתובת\s*[:：]", t)[0]
        m = re.findall(rf"([\u05D0-\u05EA{QC} .\-]{{2,40}}?\s*בע{Q}?מ)", pre)
        if m:
            name = re.sub(r"^(?:שם\s*החברה\s*)", "", m[-1].strip(" :|-"))
            out["employer_name"] = (name, l)
            break
    for l in head:
        m = re.search(rf"(?:מספר\s*תאגיד|ח\.?\s?פ\.?|עוסק\s*מורשה)\s*[-:：]?\s*(\d{{8,9}})\b", _txt(l))
        if m:
            out["employer_tax_id"] = (m.group(1), l)
            break
    emp = _employee_row(lines, out.get("employer_tax_id", ("",))[0])
    if emp:
        l, idn = emp
        t = _txt(l)
        out["employee_id"] = (idn, l)
        words = [w for w in re.findall(rf"[\u05D0-\u05EA{QC}\-]{{2,}}", t) if w not in LABEL_WORDS]
        if words:
            out["employee_name"] = (" ".join(words[:3]), l)
        nums = re.findall(r"(?<![\d.,/])\d{1,6}(?![\d.,/])", t[t.index(idn) + 9:])
        if nums:
            out["employee_number"] = (nums[-1], l)
    for i, l in enumerate(lines[:20]):
        if re.search(r"תחילת\s*עבודה", _txt(l)):
            for j in range(i, min(i + 5, len(lines))):
                d = DATE.search(_txt(lines[j]))
                if d:
                    out["start_date"] = (d.group(), lines[j])
                    break
            break
    for l in lines:
        m = re.search(r"(?<![\d/])(\d+(?:\.\d+)?)/(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)/(\d+(?:\.\d+)?)(?![\d/])", _txt(l))
        if m:
            hours, days = m.group(1), m.group(3)
            if float(hours) <= 31 < float(days):       # columns read in the other order
                hours, days = days, hours
            out["work_hours"] = (hours, l)
            out["work_days"] = (days, l)
            break
    return out


def _region(lines, start_rx, end_rx, x_min=0.0, x_max=1.0):
    """Lines after the header matching start_rx and before the first closing line matching end_rx,
    restricted to a horizontal band of the page (fractions of the page width)."""
    W = _width(lines)
    start = next((i for i, l in enumerate(lines) if start_rx.search(_txt(l))), None)
    if start is None:
        return []
    out = []
    for l in lines[start + 1:]:
        if not (x_min * W <= _x0(l) <= x_max * W):      # a total printed in the left column is not this table's end
            continue
        if end_rx.search(_txt(l)):
            break
        out.append(l)
    return out


def _row(l, amount_at="first"):
    t = _txt(l)
    am = _amounts(t)
    if not am:
        return None
    words = [w for w in re.findall(rf"[\u05D0-\u05EA][\u05D0-\u05EA{QC}\-\.]*", t) if len(w) >= 2]
    if not words:
        return None
    return am, " ".join(words)


def rows(lines):
    """{"earnings": [...], "deductions": [...]}; each row keeps its OCR line as evidence."""
    out = {"earnings": [], "deductions": []}
    W = _width(lines)
    start = next((i for i, l in enumerate(lines) if re.search(r"תאור\s*התשלום|תיאור\s*התשלום", _txt(l))), None)
    if start is not None:
        for l in lines[start + 1:]:
            t = _txt(l)
            if re.search(rf"סה{Q}כ\s*תשלומים|אינפורמטיבי|ניכויי", t):
                break
            if _x0(l) < 0.25 * W:                       # the boxes on the left are not pay components
                continue
            r = _row(l)
            if not r:
                continue
            am, desc = r
            amount = am[0][0]
            row = {"line": l, "description": desc, "amount": am[0][1]}
            if len(am) >= 3:
                row["rate"], row["quantity"] = am[1][1], am[-1][1]
            elif len(am) == 2:
                row["quantity"] = am[-1][1]
            if amount is not None:
                out["earnings"].append(row)
    for band in ((0.55, 1.0), (0.2, 0.55)):            # mandatory deductions (right), voluntary (centre)
        for l in _region(lines, re.compile(r"ניכויי\s*(?:חובה|רשות)|הסכום"), re.compile(rf"^\s*סה{Q}כ|סה{Q}כ\s*[\d,.]+\s*סה{Q}כ|^\s*הערות|נתונים\s*מצטברים"), *band):
            r = _row(l)
            if not r or re.search(rf"סה{Q}כ|סכום|הסכום|יתרה|כמות", _txt(l)):
                continue
            am, desc = r
            kind = next((k for k, rx in KINDS if rx.search(desc)), "other")
            out["deductions"].append({"line": l, "description": desc, "kind": kind, "amount": am[0][1]})
        if out["deductions"]:
            break
    return out
