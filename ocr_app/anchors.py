"""Label-anchored reading of the OCR text (stdlib only).

The language model is the general reader; this module is the deterministic one. It looks for the printed
labels of Israeli invoices ("סה"כ ללא מע"מ", "מספרכם", "תאריך:" ...) and takes the value printed next to
them. A value found this way is as good as the OCR text itself, so it is used to fill what the model
missed and to correct what it got wrong; every such change is reported in `corrections`.
"""
import re

from . import normalize as N

Q = "[\"״”'׳]"
AMOUNT = re.compile(r"(?<!\d)-?\d[\d,]*\.\d{2}(?!\d)")
DATE = re.compile(r"\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}")

MONEY_LABELS = {
    "subtotal": re.compile(rf"סה{Q}כ\s*(?:ללא|לפני)\s*מע{Q}מ|סכום\s*חייב\s*במע{Q}מ|סה{Q}כ\s*חייב\s*במע{Q}מ"),
    "vat_amount": re.compile(rf"(?<!ללא )(?<!לפני )(?<!חייב ב)(?<!חייב )מע{Q}מ"),
    "total": re.compile(rf"סה{Q}כ\s*לתשלום|סה{Q}כ\s*כולל\s*מע{Q}מ|סה{Q}כ\s*לחיוב"),
    "discount_amount": re.compile(r"(?<!לאחר )הנחה"),
}


def _txt(l):
    return l["text"].replace("\u200e", "").replace("\u200f", "")


def _amount_after(text, m):
    tail = re.sub(r"\d+(?:\.\d+)?\s*%", " ", text[m.end():])
    a = AMOUNT.findall(tail)
    return (N.parse_money(a[-1]), a[-1]) if a else (None, None)


def money(lines):
    """{field: (value, raw, line)} for the amounts printed next to their labels."""
    out = {}
    for name, rx in MONEY_LABELS.items():
        for l in lines:
            t = _txt(l)
            m = rx.search(t)
            if not m:
                continue
            v, raw = _amount_after(t, m)
            if v is not None:
                out[name] = (v, raw, l)
                break
            if name == "vat_amount" and re.search(rf"מע{Q}מ", t):
                continue
    for l in lines:                                   # printed VAT rate: "מע"מ 17.00%"
        t = _txt(l)
        m = MONEY_LABELS["vat_amount"].search(t)
        r = re.search(r"(\d+(?:\.\d+)?)\s*%", t[m.end():]) if m else None
        if r and 0 < float(r.group(1)) < 50:
            out["vat_rate"] = (float(r.group(1)), r.group(1), l)
            break
    return out


def _first(lines, rx, upto=None, group=1):
    for l in lines[:upto]:
        m = rx.search(_txt(l))
        if m:
            return m.group(group).strip(), l
    return None


def texts(lines):
    """{field: (raw, line)} for the identifying fields printed with a clear label."""
    out = {}
    head = lines[:14]
    t = _first(head, re.compile(r"מספר(?![א-ת])\s*[:：]?\s*(\d[\d/\-]*\d|\d)"))
    if t:
        out["invoice_number"] = t
    for l in head:
        t = _txt(l)
        if re.search(r"תאריך\s*(?:פרעון|תשלום|ערך)", t):
            continue
        m = re.search(r"תאריך\s*[:：]?\s*(" + DATE.pattern + ")", t)
        if m:
            out["issue_date"] = (m.group(1), l)
            break
    for i, l in enumerate(head[:8]):
        t = _txt(l)
        m = re.search(r"(עוסק\s*מורשה|ע\.?\s?מ\.?|ח\.?\s?פ\.?)\s*[:：]?\s*(\d{8,9})\b", t)
        if m:
            out["supplier_tax_id"] = (m.group(2), l)
            name = t[:m.start()].strip(" :|-")
            if name and not re.search(r"\d", name) and len(name) >= 2:
                out["supplier_name"] = (name, l)
            if i + 1 < len(head):
                nxt = _txt(head[i + 1]).strip()
                if nxt and not re.search(r"חשבונית|קבלה|תאריך|מספר|לכבוד", nxt):
                    out["supplier_address"] = (nxt, head[i + 1])
            break
    t = _first(lines, re.compile(r"מספרכם\s*[:：]?\s*(\d+)"), 20)
    if t:
        out["customer_number"] = t
    t = _first(lines, re.compile(r"שעה\s*[:：]?\s*(\d{1,2}:\d{2})"), 20)
    if t:
        out["issue_time"] = t
    for l in head[:8]:
        m = re.search(r"\b(העתק(?: נאמן למקור)?|נאמן למקור|מקור)\b", _txt(l))
        if m:
            out["document_copy"] = (m.group(1), l)
            break
    for i, l in enumerate(lines[:20]):
        if re.search(r"לכבוד", _txt(l)) and i + 1 < len(lines):
            stop = r"\s*(?:תאריך|שעה|טלפון|טל\.|פקס|דף|ע\.?מ|מספרכם)"
            nm = re.split(stop, _txt(lines[i + 1]))[0].strip(" :|")
            if nm and not re.search(r"\d", nm):
                out["customer_name"] = (nm, lines[i + 1])
            parts = []
            for j in (i + 2, i + 3):
                if j < len(lines):
                    seg = re.split(r"\s*(?:טלפון|טל\.|פקס|דף|ע\.?מ|תאריך|שעה)", _txt(lines[j]))[0].strip(" :|")
                    if seg and not re.search(r"סה|מס'|פריט", seg):
                        parts.append(seg)
            if parts:
                out["customer_address"] = (", ".join(parts[:2]), lines[i + 2])
            for j in range(i + 1, min(i + 5, len(lines))):
                m = re.search(r"(?:טלפון|טל\.)\s*[:：]?\s*([\d\s\-]{7,})", _txt(lines[j]))
                if m:
                    toks = m.group(1).split()
                    if len(toks) == 2 and len(toks[1]) >= 7 and toks[0].startswith("0"):
                        out["customer_phone"] = (f"{toks[0]} {toks[1]}", lines[j])
                    elif len(toks) == 2 and len(toks[0]) >= 7 and toks[1].startswith("0"):
                        out["customer_phone"] = (f"{toks[1]} {toks[0]}", lines[j])   # OCR put the area code last
                    else:
                        out["customer_phone"] = (" ".join(toks), lines[j])
                    break
            break
    return out


KNOWN_METHODS = ["ישראכרט", "ויזה", "מאסטרקארד", "מסטרקארד", "אמריקן אקספרס", "דיינרס", "מזומן", "שיק", "העברה בנקאית", "העברה", "ביט", "פייבוקס", "paybox", "bit", "אשראי"]


def payments(lines):
    """Rows of the payment table of a receipt (after "פרטי תשלום")."""
    start = next((i for i, l in enumerate(lines) if re.search(r"פרטי\s*תשלום", _txt(l))), None)
    if start is None:
        return []
    rows = []
    for l in lines[start + 1:]:
        t = _txt(l)
        if re.match(r"\s*סה.?כ", t):
            break
        d = DATE.search(t)
        am = AMOUNT.findall(t)
        if not (d and am) or not re.match(r"\s*\d{1,2}\s", t):
            continue
        amounts = [N.parse_money(a) for a in am]
        pos = [a for a in amounts if a and a > 0]
        if not pos:
            continue
        rest = t.replace(d.group(), " ")
        voucher = next((w for w in rest.split() if re.fullmatch(r"\d{4,9}", w)), None)
        method = next((m for m in KNOWN_METHODS if m.lower() in t.lower()), None)
        rows.append({"line": l, "method": method, "voucher_no": voucher, "due_date": d.group(), "amount": f"{max(pos):,.2f}"})
    return rows
