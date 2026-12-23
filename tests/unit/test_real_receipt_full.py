"""The original (clean) scan of the 17% tax-invoice-receipt: everything printed on it must come out right,
using real Tesseract passes and a deliberately bad model answer."""
import os, pathlib, shutil, stat, sys, tempfile
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
IMG = ROOT / "tests" / "fixtures" / "invoice_receipt_original.jpg"
pytestmark = pytest.mark.skipif(not shutil.which("tesseract"), reason="needs tesseract")

BAD_MODEL = {"document_kind": "קבלה", "invoice_number": "02/00001", "issue_date": "01/12/21", "due_date": None,
             "supplier_name": "עסק לניסיון עוסק מורשה ראשוני הראשונים, 1 ראשון לציון", "supplier_tax_id": "305288508",
             "customer_name": "ישראל שם טוב", "customer_tax_id": "00066", "allocation_number": None,
             "subtotal": "4.00", "vat_amount": "0.00", "total": "0.00",
             "line_items": [{"description": "כיסא", "quantity": "1", "unit_price": "660", "total": "660.00"}]}


@pytest.fixture(scope="module")
def result():
    if not shutil.which("magick"):
        d = tempfile.mkdtemp(); sh = pathlib.Path(d) / "magick"
        sh.write_text('#!/bin/sh\nif [ "$1" = identify ]; then shift; exec identify "$@"; fi\nexec convert "$@"\n')
        sh.chmod(sh.stat().st_mode | stat.S_IEXEC); os.environ["PATH"] = d + os.pathsep + os.environ["PATH"]
    from ocr_app import engine, extract
    _, lines = engine.prepare(IMG, tempfile.mkdtemp(), "heb+eng")
    for l in lines:
        l["text"] = l["tess"]
    pages = [{"page": 1, "text": "\n".join(l["text"] for l in lines), "lines": lines}]
    return extract.extract("invoice", pages, llm=lambda *a, **k: BAD_MODEL), pages


EXPECTED = {
    "document_kind": "tax_invoice_receipt", "invoice_number": "02/000001", "issue_date": "2021-12-01",
    "supplier_name": "עסק לניסיון", "supplier_tax_id": "305288508", "supplier_address": "ראשוני הראשונים, 1 ראשון לציון",
    "customer_name": "ישראל שם טוב", "customer_tax_id": None, "customer_number": "00066",
    "customer_address": "חשמונאים 16, הרצליה", "customer_phone": "050 77774852", "issue_time": "10:35",
    "document_copy": "העתק", "subtotal": 6600.0, "discount_amount": 0.0, "vat_rate": 17.0, "vat_amount": 1122.0, "total": 7722.0,
}


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_field(result, name):
    assert result[0]["values"][name] == EXPECTED[name]


def test_line_items_and_payments(result):
    v = result[0]["values"]
    assert [(r["quantity"], r["unit_price"], r["total"]) for r in v["line_items"]] == [
        (1.0, 660.0, 660.0), (1.0, 2600.0, 2600.0), (1.0, 2560.0, 2560.0), (1.0, 780.0, 780.0)]
    assert [r["description"] for r in v["line_items"]][3] == "שידה דגם אטלנטה"
    assert v["payments"] == [{"method": "ישראכרט", "voucher_no": "222222", "due_date": "2022-01-02", "amount": 7722.0}]


def test_verdict_is_clean(result):
    r = result[0]
    assert r["validation"]["passed"] and not r["needs_review"], r["review_reasons"]


def test_every_highlight_points_at_a_line_that_really_shows_the_value(result):
    """The preview draws a box from `evidence`; it must be the labelled line, not some unrelated one."""
    r, pages = result
    lines = pages[0]["lines"]
    for name, needle in (("vat_amount", "1,122.00"), ("subtotal", "6,600.00"), ("total", "7,722.00"),
                         ("invoice_number", "02/000001"), ("supplier_tax_id", "305288508"), ("issue_time", "10:35")):
        ev = r["fields"][name]["evidence"]
        assert ev and needle in lines[ev["line"]]["text"], (name, ev)
    assert "מע" in lines[r["fields"]["vat_amount"]["evidence"]["line"]]["text"]
    assert "לתשלום" in lines[r["fields"]["total"]["evidence"]["line"]]["text"]


def test_a_zero_amount_is_not_grounded_in_an_id_like_00000000_0(result):
    from ocr_app import normalize as N
    assert N.money_tokens("ע.מ./ת.ז: 00000000-0") == []
