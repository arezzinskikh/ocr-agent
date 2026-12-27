"""Unit tests for the document-type extraction layer. No OCR, no Ollama: the LLM is a fake that
returns canned *raw strings*, because what we're testing is everything around the model —
parsing, grounding, validation and review flagging."""
import datetime
import json

import pytest

from ocr_app import doctypes, extract, validators
from ocr_app import normalize as N

TODAY = datetime.date(2026, 12, 23)

INVOICE_TEXT = """חשבונית מס מספר 4521
תאריך: 12/11/2026
חברת דוגמה בע"מ
ח.פ. 123456782
לכבוד: לקוח לדוגמה
שירותי ייעוץ 10 100.00 1,000.00
סה"כ לפני מע"מ: 1,000.00
מע"מ 18%: 180.00
סה"כ לתשלום: 1,180.00"""

GOOD = {
    "document_kind": "חשבונית מס", "invoice_number": "4521", "issue_date": "12/11/2026", "due_date": None,
    "supplier_name": "חברת דוגמה בע\"מ", "supplier_tax_id": "123456782",
    "customer_name": "לקוח לדוגמה", "customer_tax_id": None,
    "subtotal": "1,000.00", "vat_amount": "180.00", "total": "1,180.00", "allocation_number": None,
    "line_items": [{"description": "שירותי ייעוץ", "quantity": "10", "unit_price": "100.00", "total": "1,000.00"}],
}


def pages(text=INVOICE_TEXT, conf=90.0):
    return [{"page": 1, "text": text,
             "lines": [{"text": t, "conf": conf, "bbox": [0, i * 10, 100, i * 10 + 9]} for i, t in enumerate(text.split("\n"))]}]


def fake(payload):
    return lambda model, system, user, schema: payload


def run(payload, text=INVOICE_TEXT, doctype="invoice"):
    return extract.extract(doctype, pages(text), llm=fake(payload), today=TODAY)


# ---------- normalize ----------
@pytest.mark.parametrize("raw,expected", [
    ("₪385,000.50", 385000.5), ("1,234.50", 1234.5), ("1.234,50", 1234.5), ("1,234", 1234.0),
    ("12,5", 12.5), ("(120.00)", -120.0), ("120.00-", -120.0), ("1 180.00 ש\"ח", 1180.0), ("abc", None),
])
def test_parse_money(raw, expected):
    assert N.parse_money(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    ("12/11/2026", "2026-11-12"), ("12.11.26", "2026-11-12"), ("2026-11-12", "2026-11-12"),
    ("12 בנובמבר 2026", "2026-11-12"), ("31/02/2026", None), ("nothing", None),
])
def test_parse_date_is_day_first(raw, expected):
    assert N.parse_date(raw) == expected


def test_parse_period_and_id():
    assert N.parse_period("03/2026") == "2026-03" and N.parse_period("מרץ 2026") == "2026-03"
    assert N.clean_id("ח.פ. 18") == "000000018"


# ---------- validators ----------
def test_il_id_checksum():
    assert validators.valid_il_id("123456782") and validators.valid_il_id("000000018")
    assert not validators.valid_il_id("123456783") and not validators.valid_il_id("000000000")


def test_vat_rate_depends_on_invoice_date():
    rates = [{"from": "2015-10-01", "rate": 0.17}, {"from": "2025-01-01", "rate": 0.18}]
    rule = [{"rule": "vat_consistency", "net": "n", "vat": "v", "date": "d", "rates": rates}]
    ok_2024 = validators.run_rules(rule, validators.Ctx({"n": 1000.0, "v": 170.0, "d": "2024-06-01"}))
    bad_2024 = validators.run_rules(rule, validators.Ctx({"n": 1000.0, "v": 180.0, "d": "2024-06-01"}))
    ok_2026 = validators.run_rules(rule, validators.Ctx({"n": 1000.0, "v": 180.0, "d": "2026-06-01"}))
    assert ok_2024 == [] and ok_2026 == [] and len(bad_2024) == 1


def test_rules_skip_when_inputs_missing():
    rule = [{"rule": "sum_equals", "terms": ["a", "b"], "equals": "c"}]
    assert validators.run_rules(rule, validators.Ctx({"a": 1.0, "b": None, "c": 5.0})) == []


# ---------- packs ----------
@pytest.mark.parametrize("pack", [d["id"] for d in doctypes.list_doctypes()])
def test_every_shipped_pack_is_valid(pack):
    assert doctypes.lint(doctypes.get_doctype(pack)) == []


def test_lint_catches_bad_packs():
    base = doctypes.get_doctype("invoice")
    assert any("unknown rule" in e for e in doctypes.lint({**base, "rules": [{"rule": "nope"}]}))
    assert any("not a field" in e for e in doctypes.lint({**base, "rules": [{"rule": "il_id_checksum", "field": "ghost"}]}))
    assert any("unknown type" in e for e in doctypes.lint({**base, "fields": [{"name": "x", "type": "blob", "label": "x"}]}))
    assert any("role" in e for e in doctypes.lint({**base, "role": "no_such_role"}))


def test_list_and_get_doctypes():
    ids = {d["id"] for d in doctypes.list_doctypes()}
    assert {"invoice", "payslip"} <= ids
    assert doctypes.get_doctype("../etc/passwd") is None and doctypes.get_doctype("nope") is None


# ---------- extraction ----------
def test_clean_invoice_passes_without_review():
    r = run(GOOD)
    assert r["values"]["total"] == 1180.0 and r["values"]["issue_date"] == "2026-11-12"
    assert r["values"]["document_kind"] == "tax_invoice" and r["values"]["supplier_tax_id"] == "123456782"
    assert r["validation"]["passed"] and r["review_reasons"] == [] and r["needs_review"] is False
    ev = r["fields"]["total"]["evidence"]
    assert ev["line"] == 8 and ev["bbox"] and ev["ocr_conf"] == 90.0
    assert r["values"]["line_items"][0]["total"] == 1000.0


def test_tax_invoice_receipt_wins_over_the_shorter_synonym():
    r = run({**GOOD, "document_kind": "חשבונית מס קבלה"}, text=INVOICE_TEXT.replace("חשבונית מס מספר", "חשבונית מס קבלה מספר"))
    assert r["values"]["document_kind"] == "tax_invoice_receipt"


def test_total_that_the_document_itself_prints_wrong_is_flagged_not_fixed():
    # the invoice really says 1,280.00 although 1,000 + 180 = 1,180: nothing may be "corrected" to a number that is not on it
    r = run({**GOOD, "total": "1,280.00"}, text=INVOICE_TEXT.replace("1,180.00", "1,280.00"))
    assert r["corrections"] == [] and r["values"]["total"] == 1280.0
    codes = {(x["code"], x.get("field") or x.get("rule")) for x in r["review_reasons"]}
    assert ("validation_failed", "sum_equals") in codes and r["needs_review"]


def test_misread_total_is_repaired_when_the_page_proves_the_right_one():
    r = run({**GOOD, "total": "1,280.00"})
    assert r["values"]["total"] == 1180.0
    assert [c["field"] for c in r["corrections"]] == ["total"] and r["fields"]["total"]["corrected"]["from"] == 1280.0
    assert r["needs_review"] is False


def test_value_not_in_the_document_is_flagged_as_ungrounded():
    r = run({**GOOD, "total": "9,999.00"}, text=INVOICE_TEXT.replace("1,180.00", "").replace("סה\"כ לתשלום", "סיכום")
                 .replace("סה\"כ לפני מע\"מ", "x").replace("מע\"מ 18%", "y"))
    codes = {(x["code"], x.get("field") or x.get("rule")) for x in r["review_reasons"]}
    assert ("ungrounded", "total") in codes and ("validation_failed", "sum_equals") in codes
    assert r["needs_review"] and r["fields"]["total"]["confidence"] <= 0.4


def test_misread_tax_id_is_caught_by_the_checksum():
    text = INVOICE_TEXT.replace("123456782", "123456783")  # OCR misread one digit
    r = run({**GOOD, "supplier_tax_id": "123456783"}, text=text)
    assert r["fields"]["supplier_tax_id"]["grounded"] is True      # it IS in the text...
    assert ("validation_failed", "il_id_checksum") in {(x["code"], x.get("rule")) for x in r["review_reasons"]}  # ...but invalid


def test_missing_required_field_needs_review():
    r = run({**GOOD, "invoice_number": None}, text=INVOICE_TEXT.replace(" מספר 4521", ""))
    assert {"code": "missing_required", "field": "invoice_number"} in r["review_reasons"]


def test_future_date_is_an_error():
    r = run({**GOOD, "issue_date": "12/11/2027"}, text=INVOICE_TEXT.replace("12/11/2026", "12/11/2027"))
    assert any(i["rule"] == "date_range" for i in r["validation"]["issues"]) and not r["validation"]["passed"]


def test_line_item_total_mismatch_is_an_error_and_forces_review():
    bad = {**GOOD, "line_items": [{"description": "שירותי ייעוץ", "quantity": "10", "unit_price": "100.00", "total": "1,000.00"},
                                   {"description": "שירותי ייעוץ", "quantity": "1", "unit_price": "100.00", "total": "100.00"}]}
    r = run(bad)
    assert any(i["rule"] == "line_items_sum" and i["severity"] == "error" for i in r["validation"]["issues"])
    assert r["needs_review"]


def test_prompt_contains_document_text_and_every_field():
    seen = {}

    def spy(model, system, user, schema):
        seen.update(system=system, user=user, schema=schema)
        return GOOD
    extract.extract("invoice", pages(), llm=spy, today=TODAY)
    assert "1,180.00" in seen["user"] and "supplier_tax_id" in seen["user"] and "Copy every value EXACTLY" in seen["system"]
    assert set(seen["schema"]["properties"]) == {f["name"] for f in doctypes.get_doctype("invoice")["fields"] if not f.get("anchor_only")}


def test_payslip_pack_runs_through_the_same_engine():
    text = "תלוש שכר לחודש 03/2026\nשם העובד: ישראל ישראלי\nת.ז. 123456782\nמעסיק: חברת דוגמה בע\"מ\nשכר ברוטו 10,000.00\nסה\"כ ניכויים 2,000.00\nשכר נטו 8,000.00"
    payload = {"employee_name": "ישראל ישראלי", "employee_id": "123456782", "employer_name": "חברת דוגמה בע\"מ",
               "period": "03/2026", "gross_salary": "10,000.00", "total_deductions": "2,000.00", "net_salary": "8,000.00"}
    full = {f["name"]: None for f in doctypes.get_doctype("payslip")["fields"]}
    r = extract.extract("payslip", pages(text), llm=fake({**full, **payload}), today=TODAY)
    assert r["values"]["period"] == "2026-03" and r["values"]["net_salary"] == 8000.0 and not r["needs_review"]


def test_llm_errors_become_extraction_errors():
    with pytest.raises(extract.ExtractionError):
        extract.extract("invoice", pages(), llm=lambda *a: (_ for _ in ()).throw(OSError("connection refused")))
    with pytest.raises(extract.ExtractionError):
        extract.extract("invoice", pages(), llm=lambda *a: (_ for _ in ()).throw(json.JSONDecodeError("bad", "", 0)))
    with pytest.raises(extract.UnknownDocType):
        extract.extract("nope", pages(), llm=fake({}))
    with pytest.raises(extract.ExtractionError):
        extract.extract("invoice", [{"page": 1, "text": "  "}], llm=fake({}))


def test_one_retry_after_a_truncated_json_response():
    calls = []

    def flaky(model, system, user, schema):
        calls.append(1)
        if len(calls) == 1:
            raise json.JSONDecodeError("truncated", "", 0)
        return GOOD
    assert extract.extract("invoice", pages(), llm=flaky, today=TODAY)["values"]["total"] == 1180.0
    assert len(calls) == 2


def test_a_labelled_total_in_the_text_beats_a_value_the_model_invented():
    r = run({**GOOD, "total": "9,999.00"})
    assert r["values"]["total"] == 1180.0 and r["fields"]["total"]["corrected"]["from"] == 9999.0


def test_a_labelled_invoice_number_is_read_even_if_the_model_missed_it():
    r = run({**GOOD, "invoice_number": None})
    assert r["values"]["invoice_number"] and not [x for x in r["review_reasons"] if x.get("field") == "invoice_number"]


# ---- lenient JSON from small local models (raw quotes inside Hebrew abbreviations) ----
import pytest as _pytest
from ocr_app.extract import loads_lenient as _loads_lenient


@_pytest.mark.parametrize("raw,expected", [
    ('{"employer": "חברת אלפא בע"מ", "net": "7,512.30", "x": null}',
     {"employer": 'חברת אלפא בע"מ', "net": "7,512.30", "x": None}),
    ('```json\n{"a": "ש"ח 100", "b": "c",}\n```', {"a": 'ש"ח 100', "b": "c"}),
    ('{"a": "plain", "b": ["x", "y"]}', {"a": "plain", "b": ["x", "y"]}),
    ('{"a": "line1\nline2", "b": "ok"}', {"a": "line1\nline2", "b": "ok"}),
])
def test_lenient_json_repairs_common_model_slips(raw, expected):
    assert _loads_lenient(raw) == expected


def test_lenient_json_still_rejects_garbage():
    with _pytest.raises(ValueError):
        _loads_lenient('{"a": ')
