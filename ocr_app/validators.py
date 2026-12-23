"""Reusable, declarative validation rules for extracted documents (stdlib only).

A document-type pack (doctypes/<id>/doctype.json) lists rules like
    {"rule": "sum_equals", "terms": ["subtotal", "vat_amount"], "equals": "total", "tolerance": 0.5}
so adding a new domain is mostly configuration, not code. Each rule returns a list of issues:
    {"rule", "severity": "error"|"warning", "fields": [...], "message": <Hebrew>}
A rule whose inputs are missing simply returns [] — "field is missing" is reported separately by
the `required` flag on the field, so one gap doesn't cascade into five confusing messages.

OCR relevance: a failed checksum / sum mismatch is a strong signal of a misread digit, which is
exactly what a human reviewer should look at first.
"""
import datetime
import re

from .normalize import clean_id

VALIDATORS = {}


def validator(name, field_params=(), list_params=()):
    def deco(fn):
        fn.field_params, fn.list_params = tuple(field_params), tuple(list_params)
        VALIDATORS[name] = fn
        return fn
    return deco


class Ctx:
    """values: normalized scalar values by field name (None when missing); items: line-item dicts."""

    def __init__(self, values, today=None):
        self.values = values
        self.today = today or datetime.date.today()

    def get(self, name):
        return self.values.get(name)


def _issue(rule, params, fields, message, default="error"):
    return {"rule": rule, "severity": params.get("severity", default), "fields": list(fields), "message": message}


def valid_il_id(digits):
    """Israeli ID / company-number check digit (also used for עוסק מורשה and ח.פ.)."""
    if not digits or not digits.isdigit() or len(digits) != 9 or digits == "0" * 9:
        return False
    total = 0
    for i, ch in enumerate(digits):
        n = int(ch) * (1 if i % 2 == 0 else 2)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


@validator("il_id_checksum", field_params=("field",))
def il_id_checksum(ctx, p):
    v = ctx.get(p["field"])
    if v is None:
        return []
    if not valid_il_id(clean_id(v)):
        return [_issue("il_id_checksum", p, [p["field"]],
                       f"מספר זיהוי/ח.פ./עוסק מורשה '{v}' אינו עובר בדיקת ספרת ביקורת — ייתכן שנקרא שגוי")]
    return []


def _tol(a, p):
    return max(p.get("tolerance", 0.02), p.get("tolerance_pct", 0.0) * abs(a))


@validator("sum_equals", list_params=("terms",), field_params=("equals",))
def sum_equals(ctx, p):
    vals = [ctx.get(t) for t in p["terms"]]
    target = ctx.get(p["equals"])
    if target is None or any(v is None for v in vals):
        return []
    s = sum(vals)
    if abs(s - target) > _tol(target, p):
        return [_issue("sum_equals", p, [*p["terms"], p["equals"]],
                       f"{' + '.join(p['terms'])} = {s:,.2f} אך {p['equals']} = {target:,.2f}")]
    return []


def _rate_for(rates, date_iso):
    chosen = None
    for r in sorted(rates, key=lambda r: r["from"]):
        if date_iso is None or r["from"] <= date_iso:
            chosen = r["rate"]
    return chosen


@validator("vat_consistency", field_params=("net", "vat", "date", "total"))
def vat_consistency(ctx, p):
    net, vat = ctx.get(p["net"]) if p.get("net") else None, ctx.get(p["vat"])
    if net is None and p.get("total") and vat is not None and ctx.get(p["total"]) is not None:
        net = ctx.get(p["total"]) - vat
    if net is None or vat is None:
        return []
    date = ctx.get(p["date"]) if p.get("date") else None
    rate = _rate_for(p["rates"], date)
    if rate is None:
        return []
    if vat == 0 and net != 0:
        return [_issue("vat_consistency", {**p, "severity": "warning"}, [p["vat"]],
                       "מע״מ 0 — ודא שמדובר בעסקה פטורה / בשיעור אפס / יצוא", "warning")]
    expect = round(net * rate, 2)
    if abs(vat - expect) > max(p.get("tolerance", 0.1), p.get("tolerance_pct", 0.002) * abs(net)):
        return [_issue("vat_consistency", p, [p["vat"]],
                       f"מע״מ {vat:,.2f} אינו תואם {rate:.0%} מ-{net:,.2f} (צפוי {expect:,.2f})")]
    return []


@validator("line_items_sum", field_params=("equals",))
def line_items_sum(ctx, p):
    items = ctx.values.get(p.get("items", "line_items")) or []
    key = p.get("item_total", "total")
    totals = [i.get(key) for i in items]
    target = ctx.get(p["equals"])
    if not items or target is None or any(t is None for t in totals):
        return []
    s = sum(totals)
    if abs(s - target) > max(p.get("tolerance", 0.5), p.get("tolerance_pct", 0.005) * abs(target)):
        return [_issue("line_items_sum", p, [p.get("items", "line_items"), p["equals"]],
                       f"סכום שורות הפריטים {s:,.2f} שונה מ-{p['equals']} = {target:,.2f}")]
    return []


@validator("date_range", field_params=("field",))
def date_range(ctx, p):
    v = ctx.get(p["field"])
    if v is None:
        return []
    d = datetime.date.fromisoformat(v)
    out = []
    if p.get("not_future") and d > ctx.today + datetime.timedelta(days=p.get("grace_days", 1)):
        out.append(_issue("date_range", p, [p["field"]], f"התאריך {v} בעתיד"))
    if p.get("max_age_days") and (ctx.today - d).days > p["max_age_days"]:
        out.append(_issue("date_range", p, [p["field"]], f"התאריך {v} ישן מ-{p['max_age_days']} ימים", "warning"))
    return out


@validator("date_order", field_params=("before", "after"))
def date_order(ctx, p):
    a, b = ctx.get(p["before"]), ctx.get(p["after"])
    if a is None or b is None or a <= b:
        return []
    return [_issue("date_order", p, [p["before"], p["after"]], f"{p['before']} ({a}) מאוחר מ-{p['after']} ({b})")]


@validator("pattern", field_params=("field",))
def pattern(ctx, p):
    v = ctx.get(p["field"])
    if v is None or re.fullmatch(p["regex"], str(v)):
        return []
    return [_issue("pattern", p, [p["field"]], p.get("message", f"הערך '{v}' בפורמט לא צפוי"))]


def run_rules(rules, ctx):
    issues = []
    for r in rules:
        params = {k: v for k, v in r.items() if k != "rule"}
        issues += VALIDATORS[r["rule"]](ctx, params)
    return issues
