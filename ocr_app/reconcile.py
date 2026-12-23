"""Arithmetic reconciliation of extracted amounts (stdlib only).

OCR makes systematic mistakes on amounts. The commonest in Hebrew invoices: the shekel sign next to a
number is read as the digit "1" (₪24,583.00 -> 124,583.00). Such a value fails the document's own
arithmetic (lines sum = net, net x VAT rate = VAT, net + VAT = total), while the corrected one satisfies
all three at once - which almost never happens by chance.

So, only when the extracted numbers are NOT already consistent, we look for a combination of amounts that
the document itself supports (numbers present in the OCR text, or those numbers without a leading "1")
and that satisfies every relation. We change values only if exactly one best combination exists, and every
change is reported in `corrections` so the UI / the person reviewing can see what was altered and why.
"""
import itertools
import re

from . import normalize as N
from . import validators

VAT_TOL = 0.06     # VAT is rounded to agorot; anything looser lets tiny numbers (quantities) pass as an invoice
TOL = 0.5          # currency units, same as the sum_equals rule


def _strip1(v):
    """124583.0 -> 24583.0 (leading digit 1 removed); None if that does not apply."""
    s = f"{abs(v):.2f}"
    ip, _, dp = s.partition(".")
    if len(ip) >= 3 and ip[0] == "1" and ip[1:].lstrip("0") != "":
        return float(ip[1:] + "." + dp) * (1 if v >= 0 else -1)
    return None


def _rule(pack, name):
    for r in pack.get("rules", []):
        if r.get("rule") == name:
            return r
    return None


def _pool(lines):
    """value -> (line, kind) for every amount in the OCR text, plus its 'leading 1 removed' reading."""
    pool = {}
    for l in lines:
        for v in N.money_tokens(l["text"]):
            if v > 0:
                pool.setdefault(round(v, 2), (l, "text"))
    for v, (l, _) in list(pool.items()):
        s = _strip1(v)
        if s is not None:
            pool.setdefault(round(s, 2), (l, "strip1"))
    # decimal point lost or misplaced ("7.72200" -> 7,722.00): a candidate reading, only usable when the arithmetic proves it
    for l in lines:
        for tok in re.findall(r"\d[\d.,]*\d", l["text"]):
            d = re.sub(r"\D", "", tok)
            if 4 <= len(d) <= 11 and re.search(r"[.,]\d{3,}$", tok):
                pool.setdefault(round(int(d) / 100, 2), (l, "decimal_lost"))
    return pool


def _near(pool, x, tol):
    return [(v, pool[v]) for v in pool if abs(v - x) <= tol]


def apply(pack, fields, values, lines, anchored=None):
    """Mutates `fields` / `values` in place when a unique consistent reading exists. Returns the corrections."""
    vr = _rule(pack, "vat_consistency")
    if not vr:
        return []
    nf, vf, tf = vr.get("net"), vr["vat"], vr.get("total")
    if not (nf and tf):
        return []
    date = values.get(vr.get("date")) if vr.get("date") else None
    rates = {validators._rate_for(vr["rates"], date)} if date else {r["rate"] for r in vr["rates"]}
    rates.discard(None)
    if not rates:
        return []
    lr = _rule(pack, "line_items_sum")
    items_name = lr.get("items", "line_items") if lr else None
    item_key = lr.get("item_total", "total") if lr else None

    def consistent(S, V, T, totals):
        if S is None or V is None or T is None:
            return False
        if abs(S + V - T) > TOL or not any(abs(V - S * r) <= VAT_TOL for r in rates):
            return False
        return totals is None or abs(sum(totals) - S) <= TOL

    rows = values.get(items_name) or [] if items_name else []
    totals0 = [r.get(item_key) for r in rows]
    totals0 = totals0 if rows and all(t is not None for t in totals0) else None
    S0, V0, T0 = values.get(nf), values.get(vf), values.get(tf)
    if consistent(S0, V0, T0, totals0) and all(fields[x].get("grounded") for x in (nf, vf, tf) if fields.get(x)):
        return []                                    # already adds up: touch nothing

    out_pre = []
    pool = _pool(lines)
    A = anchored or {}                               # amounts printed next to their labels ("סה"כ לתשלום" ...)
    aS, aV, aT = (A[k][0] if k in A else None for k in ("subtotal", "vat_amount", "total"))
    if aS is None and aT is not None and aV is not None:
        aS = round(aT - aV, 2)
    if aV is None and aS is not None and aT is not None:
        aV = round(aT - aS, 2)
    if aT is None and aS is not None and aV is not None:
        aT = round(aS + aV, 2)
    for k, v in (("subtotal", aS), ("vat_amount", aV), ("total", aT)):
        if k in A and v is not None and abs(A[k][0] - v) < 0.005:
            pool[round(v, 2)] = (A[k][2], "text")      # evidence = the labelled line
    if consistent(aS, aV, aT, None):
        S, V, T = aS, aV, aT
    elif consistent(S0, V0, T0, None):
        S, V, T = S0, V0, T0                         # amounts are fine; only the lines are off
        for fname in (nf, vf, tf):                   # ...but a total the OCR garbled is now proven by the arithmetic
            res = fields.get(fname)
            hit = pool.get(round(values[fname], 2)) if res is not None else None
            if res is not None and not res.get("grounded") and hit:
                res.update(grounded=True, confidence=0.7, corrected={"from": res["value"], "reason": "decimal_point_misread" if hit[1] == "decimal_lost" else "arithmetic"},
                           evidence={"page": hit[0]["page"], "line": hit[0]["line"], "bbox": hit[0]["bbox"], "ocr_conf": hit[0].get("conf")})
                out_pre.append({"field": fname, "from": res["value"], "to": res["value"], "reason": res["corrected"]["reason"]})
    else:
        sols = []
        for S in pool:
            for rate in rates:
                for V, _ in _near(pool, S * rate, VAT_TOL):
                    T = round(S + V, 2)
                    if T in pool or any(abs(T - t) <= TOL for t in pool):
                        sols.append((S, V, next((t for t in pool if abs(T - t) <= TOL), T)))
        if not sols:
            return []

        def score(sol):
            S, V, T = sol
            same = sum(1 for a, b in zip(sol, (S0, V0, T0)) if b is not None and abs(a - b) <= TOL)
            text = sum(1 for a in sol if pool.get(a, (0, ""))[1] == "text")
            return (same, text)

        sols = sorted(set(sols), key=score, reverse=True)
        best = [s for s in sols if score(s) == score(sols[0])]
        if len(best) != 1:
            return []
        S, V, T = best[0]

    # line items: each total is either as read or with its leading "1" removed; need the sum to hit S
    new_totals = list(totals0) if totals0 else None
    if totals0:
        opts = [[t] + ([_strip1(t)] if _strip1(t) is not None else []) for t in totals0]
        fits = [c for c in itertools.product(*opts) if abs(sum(c) - S) <= TOL]
        if fits:
            fits.sort(key=lambda c: sum(1 for a, b in zip(c, totals0) if a != b))
            if len(fits) > 1 and sum(a != b for a, b in zip(fits[0], totals0)) == sum(a != b for a, b in zip(fits[1], totals0)):
                fits = []
            if fits:
                new_totals = list(fits[0])
        else:
            new_totals = None                            # lines cannot be explained: leave them, they stay flagged

    out = out_pre

    def fix(res, name, new, why):
        old = res.get("value")
        if old is not None and abs(old - new) <= 0.005:
            return
        line, kind = pool.get(round(new, 2), (None, "arith"))
        res.update(value=round(new, 2), raw=f"{new:,.2f}", grounded=True, confidence=0.7,
                   corrected={"from": old, "reason": "decimal_point_misread" if kind == "decimal_lost" else "currency_sign_read_as_digit" if kind == "strip1" or
                              (old is not None and _strip1(old) is not None and abs(_strip1(old) - new) <= 0.005)
                              else "arithmetic"})
        res.pop("parse_error", None)
        if line is not None:
            res["evidence"] = {"page": line["page"], "line": line["line"], "bbox": line["bbox"], "ocr_conf": line.get("conf")}
        out.append({"field": name, "from": old, "to": res["value"], "reason": res["corrected"]["reason"]})

    for fname, val in ((nf, S), (vf, V), (tf, T)):
        res = fields.get(fname)
        if res is not None:
            fix(res, fname, val, None)
            values[fname] = res["value"]
    if new_totals and items_name:
        for i, (row, nt) in enumerate(zip(fields[items_name], new_totals)):
            fix(row[item_key], f"{items_name}[{i}].{item_key}", nt, None)
            rows[i][item_key] = row[item_key]["value"]
            # quantity x unit price must equal the line total; a misread quantity is repaired the same way
            q, p, t = row.get("quantity"), row.get("unit_price"), row[item_key]["value"]
            if p and p["value"]:
                pv = p["value"]
                if abs(pv - t) > TOL and _strip1(pv) is not None and abs(_strip1(pv) - t) <= TOL:
                    fix(p, f"{items_name}[{i}].unit_price", t, None)
                    pv = p["value"]
                    rows[i]["unit_price"] = pv
                if q is not None and pv and abs((q["value"] or 0) * pv - t) > TOL:
                    n = t / pv
                    if 0 < n <= 10000 and abs(n - round(n)) < 0.01:
                        old = q["value"]
                        q.update(value=float(round(n)), raw=str(round(n)), grounded=True, confidence=0.7,
                                 corrected={"from": old, "reason": "arithmetic"})
                        rows[i]["quantity"] = q["value"]
                        out.append({"field": f"{items_name}[{i}].quantity", "from": old, "to": q["value"], "reason": "arithmetic"})
    if items_name:
        cur = [r.get(item_key) for r in values.get(items_name) or []]
        if not cur or any(t is None for t in cur) or abs(sum(cur) - S) > TOL:
            rebuilt = _rebuild_rows(lines, S)
            if rebuilt:
                _apply_rows(fields, values, items_name, rebuilt, out)
    return out


_MONEY = re.compile(r"\d[\d,]*\.\d{2}(?!\d)")


def _rebuild_rows(lines, subtotal):
    """Rows read straight from the OCR text: a line ending in quantity, unit price and total where
    quantity x unit price = total. Used only if those totals add up to the document's subtotal."""
    rows = []
    for l in lines:
        toks = list(_MONEY.finditer(l["text"]))
        if len(toks) < 3:
            continue
        vals = [N.parse_money(m.group()) for m in toks[-3:]]
        if None in vals:
            continue
        pick = None
        for q, u, t in itertools.permutations(vals):
            if t > 0 and abs(q * u - t) <= 0.011 and t >= max(vals) - 0.005 and q <= 10000:
                pick = (q, u, t)
                break
        if not pick:
            continue
        desc = " ".join(w for w in l["text"][:toks[-3].start()].split() if not re.fullmatch(r"[\d:.,|\-]+", w))
        rows.append({"line": l, "q": pick[0], "u": pick[1], "t": pick[2], "desc": desc.strip()})
    if rows and abs(sum(r["t"] for r in rows) - subtotal) <= TOL:
        return rows
    return None


def _fix_latin_noise(rows):
    """Tesseract reads a bold Hebrew word like "דגם" as "OAT". If that Hebrew word is printed in the other rows,
    a short Latin-only token inside a Hebrew description is replaced by it (only when exactly one candidate)."""
    descs = [(r["description"]["value"] or "").replace("\u200f", "").replace("\u200e", "") for r in rows]
    for i, d in enumerate(descs):
        toks = d.split()
        bad = [k for k, t in enumerate(toks) if re.fullmatch(r"[A-Za-z]{2,4}", t)]
        if len(bad) != 1 or not any(re.search(r"[\u05D0-\u05EA]", t) for t in toks):
            continue
        others = [set(x.split()) for j, x in enumerate(descs) if j != i]
        common = {w for w in set().union(*others) if re.fullmatch(r"[\u05D0-\u05EA]{2,}", w) and sum(w in o for o in others) >= 2 and w not in toks}
        cnt = sorted(((sum(w in o for o in others), w) for w in common), reverse=True)
        if cnt and (len(cnt) == 1 or cnt[0][0] > cnt[1][0]):          # the most widespread word, if unambiguous
            toks[bad[0]] = cnt[0][1]
            rows[i]["description"]["value"] = rows[i]["description"]["raw"] = " ".join(toks)


def _apply_rows(fields, values, items_name, rebuilt, out):
    def cell(raw, value, line):
        ev = {"page": line["page"], "line": line["line"], "bbox": line["bbox"], "ocr_conf": line.get("conf")}
        return {"raw": raw, "value": value, "grounded": True, "confidence": 0.7, "evidence": ev,
                "corrected": {"from": None, "reason": "rebuilt_from_text"}}

    old = fields.get(items_name) or []
    new = []
    for r in rebuilt:
        l = r["line"]
        new.append({"description": cell(r["desc"], r["desc"], l) if r["desc"] else
                    {"raw": None, "value": None, "grounded": False, "confidence": 0.0, "evidence": None},
                    "quantity": cell(f"{r['q']:g}", float(r["q"]), l),
                    "unit_price": cell(f"{r['u']:,.2f}", round(r["u"], 2), l),
                    "total": cell(f"{r['t']:,.2f}", round(r["t"], 2), l)})
    _fix_latin_noise(new)
    fields[items_name] = new
    values[items_name] = [{k: c["value"] for k, c in row.items()} for row in new]
    out.append({"field": items_name, "from": len(old), "to": len(new), "reason": "rebuilt_from_text"})
