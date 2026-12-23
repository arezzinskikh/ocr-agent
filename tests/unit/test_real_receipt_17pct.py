"""Regression: a real tax-invoice-receipt (17% VAT, issued 2021) that the demo got badly wrong.
Real Tesseract OCR on the real image; only the language model is replaced by deliberately bad output."""
import os
import pathlib
import shutil
import stat
import sys
import tempfile

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
IMG = ROOT / "tests" / "fixtures" / "invoice_receipt_17pct.png"

pytestmark = pytest.mark.skipif(not shutil.which("tesseract"), reason="needs tesseract")


@pytest.fixture(scope="module")
def pages():
    if not shutil.which("magick"):                      # ImageMagick 6 hosts only have `convert`
        d = tempfile.mkdtemp()
        sh = pathlib.Path(d) / "magick"
        sh.write_text('#!/bin/sh\nif [ "$1" = identify ]; then shift; exec identify "$@"; fi\nexec convert "$@"\n')
        sh.chmod(sh.stat().st_mode | stat.S_IEXEC)
        os.environ["PATH"] = d + os.pathsep + os.environ["PATH"]
    from ocr_app import engine
    _, lines = engine.prepare(IMG, tempfile.mkdtemp(), "heb+eng")
    for l in lines:
        l.setdefault("text", l["tess"]); l.setdefault("conf", 90)
    return [{"page": 1, "text": "\n".join(l["text"] for l in lines), "lines": lines}]


MODEL = {"document_kind": "קבלה", "invoice_number": "02/000001", "issue_date": "01/12/21", "due_date": None,
         "supplier_name": "עסק לניסיון", "supplier_tax_id": "305288508", "customer_name": "ישראל שם טוב",
         "customer_tax_id": "00066", "allocation_number": None, "subtotal": "4.00", "vat_amount": "1.00", "total": "5.00",
         "line_items": [{"description": "x", "quantity": "1", "unit_price": "4.00", "total": "4.00"}]}


def run(pages, raw):
    from ocr_app import extract
    return extract.extract("invoice", pages, llm=lambda *a, **k: raw)


def test_a_wrong_amount_triple_that_a_loose_tolerance_would_accept_is_repaired(pages):
    v = run(pages, MODEL)["values"]
    assert (v["subtotal"], v["vat_amount"], v["total"]) == (6600.0, 1122.0, 7722.0)


def test_title_wins_over_the_models_shorter_kind(pages):
    assert run(pages, MODEL)["values"]["document_kind"] == "tax_invoice_receipt"


def test_reference_number_is_not_taken_for_a_customer_tax_id(pages):
    r = run(pages, MODEL)
    assert r["values"]["customer_tax_id"] is None
    assert not [x for x in r["review_reasons"] if x.get("field") == "customer_tax_id"]


def test_line_items_are_rebuilt_from_the_printed_rows(pages):
    rows = run(pages, MODEL)["values"]["line_items"]
    assert [(r["quantity"], r["unit_price"], r["total"]) for r in rows] == [
        (1.0, 660.0, 660.0), (1.0, 2600.0, 2600.0), (1.0, 2560.0, 2560.0), (1.0, 780.0, 780.0)]


def test_correct_model_output_is_accepted_and_the_garbled_total_is_grounded(pages):
    r = run(pages, {**MODEL, "document_kind": "חשבונית מס קבלה", "subtotal": "6,600.00", "vat_amount": "1,122.00",
                    "total": "7,722.00", "line_items": []})
    assert r["values"]["total"] == 7722.0 and not r["needs_review"] and r["validation"]["passed"]


def test_inconsistent_amounts_that_cannot_be_repaired_are_flagged_not_shown_as_fine(pages):
    r = run([{"page": 1, "text": "", "lines": [{**l, "text": "x"} if "7" in l["text"] and "," in l["text"] else l for l in pages[0]["lines"]]}],
            MODEL)
    assert r["needs_review"]
