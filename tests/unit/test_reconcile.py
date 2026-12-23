"""Arithmetic reconciliation: fixes OCR/model misreads only when the document's own numbers prove it."""
import copy

import pytest

from ocr_app import extract

TEXT = """01/12/2026
שעות כ"א
R&D-Cons-B 1 קורל סטון - בודקת תוכנה 24,583.00 ₪24,583.00
R&D-Cons-B 1 גיא עפרי - מפתח Fullstack 150,500.00 50,500.00
R&D-Cons-H 90 שעות ייעוץ 400.00 136,000.00
סה"כ 111,083.00
19,994.94 18%
131,077.94"""


def pages(text=TEXT):
    return [{"page": 1, "text": text, "lines": [{"text": t, "conf": 90, "bbox": [0, i * 20, 100, i * 20 + 15]} for i, t in enumerate(text.split("\n"))]}]


BASE = {"issue_date": "01/12/2026", "subtotal": "111,083.00", "vat_amount": "119,994.94", "total": "131,077.94",
        "line_items": [
            {"description": "a", "quantity": "1", "unit_price": "24,583.00", "total": "124,583.00"},
            {"description": "b", "quantity": "1", "unit_price": "150,500.00", "total": "150,500.00"},
            {"description": "c", "quantity": "90", "unit_price": "400.00", "total": "136,000.00"}]}


def run(raw, text=TEXT):
    return extract.extract("invoice", pages(text), llm=lambda *a: copy.deepcopy(raw))


def test_shekel_sign_read_as_one_is_corrected_everywhere_and_reported():
    ex = run(BASE)
    v = ex["values"]
    assert v["vat_amount"] == 19994.94 and v["subtotal"] == 111083.0 and v["total"] == 131077.94
    assert [r["total"] for r in v["line_items"]] == [24583.0, 50500.0, 36000.0]
    assert v["line_items"][1]["unit_price"] == 50500.0
    assert ex["validation"]["passed"] and not [i for i in ex["validation"]["issues"] if i["rule"] in ("sum_equals", "vat_consistency", "line_items_sum")]
    got = {c["field"]: c for c in ex["corrections"]}
    assert got["vat_amount"]["from"] == 119994.94 and got["vat_amount"]["reason"] == "currency_sign_read_as_digit"
    assert "line_items[0].total" in got and "line_items[2].total" in got
    assert ex["fields"]["vat_amount"]["corrected"]["from"] == 119994.94
    assert not any(r["code"] == "ungrounded" for r in ex["review_reasons"])


def test_correct_numbers_are_never_touched():
    ok = copy.deepcopy(BASE)
    ok["vat_amount"] = "19,994.94"
    ok["line_items"][0]["total"] = "24,583.00"
    ok["line_items"][1]["unit_price"] = "50,500.00"; ok["line_items"][1]["total"] = "50,500.00"
    ok["line_items"][2]["total"] = "36,000.00"
    ex = run(ok)
    assert ex["corrections"] == []
    assert "corrected" not in ex["fields"]["total"]


def test_a_misread_that_the_arithmetic_cannot_explain_is_left_flagged():
    bad = copy.deepcopy(BASE)
    bad["total"] = "999,999.00"; bad["vat_amount"] = "777.00"; bad["subtotal"] = "555.00"
    ex = run(bad, "תאריך 01/12/2026\nסה\"כ 555.00")
    assert ex["corrections"] == []
    assert ex["needs_review"]


def test_does_not_invent_numbers_that_are_not_in_the_document():
    # nothing on the page supports 111,083 / 19,994.94 / 131,077.94, so nothing may be "fixed" to them
    ex = run(BASE, "01/12/2026\nשורה ללא סכומים")
    assert ex["values"]["vat_amount"] == 119994.94 and ex["corrections"] == []


def test_misread_quantity_is_repaired_from_price_and_total():
    r = copy.deepcopy(BASE)
    r["line_items"][0]["quantity"] = "24"
    ex = run(r)
    assert ex["values"]["line_items"][0]["quantity"] == 1.0
    assert any(c["field"] == "line_items[0].quantity" for c in ex["corrections"])


def test_ambiguity_means_no_change():
    # two equally good readings of the net amount: refuse to choose
    text = "01/12/2026\n1,000.00\n180.00\n1,180.00\n2,000.00\n360.00\n2,360.00"
    ex = run({"issue_date": "01/12/2026", "subtotal": "3,000.00", "vat_amount": "5.00", "total": "9.00", "line_items": []}, text)
    assert ex["corrections"] == []


def test_strip1_helper():
    from ocr_app.reconcile import _strip1
    assert _strip1(124583.0) == 24583.0 and _strip1(119994.94) == 19994.94
    assert _strip1(1000.0) is None and _strip1(24583.0) is None and _strip1(99.0) is None
