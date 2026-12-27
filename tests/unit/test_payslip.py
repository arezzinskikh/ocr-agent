"""Israeli payslip pack: label-anchored reading, row tables and arithmetic checks.

The fixture is the Tesseract output of a real Hilan-style ("שיקלולית") November payslip, with the employee and
company details replaced by test values. The model answer is deliberately wrong or empty: every value must come
from the printed labels, and a slip that does not add up must go to review, never be shown as correct."""
import copy, json, pathlib, sys
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from ocr_app import extract  # noqa: E402

PAGES = json.loads((ROOT / "tests" / "fixtures" / "payslip_ocr_lines.json").read_text(encoding="utf8"))
BAD_MODEL = {"employee_name": "לא נכון", "employee_id": "123456789", "employer_name": "X", "period": "2026",
             "gross_salary": "15,000", "total_deductions": "4,000", "net_salary": "11,000"}


def run(pages=PAGES, model=BAD_MODEL):
    return extract.extract("payslip", copy.deepcopy(pages), llm=lambda *a, **k: dict(model))


def test_every_field_of_the_real_slip_is_read_from_its_label():
    r = run()
    v = r["values"]
    assert (v["employee_name"], v["employee_id"], v["employee_number"]) == ("כהן דנה", "012345674", "14")
    assert (v["employer_name"], v["employer_tax_id"]) == ('חברת בדיקה בע"מ', "515000016")
    assert v["period"] == "2026-11" and v["start_date"] == "2026-02-15"
    assert (v["work_days"], v["work_hours"]) == (22, 194)
    assert (v["gross_salary"], v["total_deductions"], v["net_salary"], v["net_payable"]) == (15645, 4183, 11462, 11462)
    assert (v["income_tax"], v["national_insurance"], v["health_tax"]) == (1463, 636, 659)
    assert (v["employee_pension"], v["employee_study_fund"]) == (1050, 375)
    assert (v["employer_pension"], v["employer_severance"], v["employer_study_fund"]) == (975, 1250, 1125)


def test_pay_components_and_deductions_are_listed_and_add_up():
    v = run()["values"]
    assert [(e["description"], e["amount"]) for e in v["earnings"]] == [
        ("שכר יסוד", 12000), ("נסיעות", 315), ("החזר הוצאות אש\"ל", 330), ("שעות גלובליות", 3000)]
    assert [(d["kind"], d["amount"]) for d in v["deductions"]] == [
        ("income_tax", 1463), ("national_insurance", 636), ("health_tax", 659), ("pension", 1050), ("study_fund", 375)]
    assert sum(e["amount"] for e in v["earnings"]) == v["gross_salary"]
    assert sum(d["amount"] for d in v["deductions"]) == v["total_deductions"]


def test_clean_slip_passes_validation_without_review():
    r = run()
    assert r["validation"] == {"passed": True, "issues": []}
    assert r["needs_review"] is False and r["review_reasons"] == []


def test_wrong_model_answers_are_corrected_and_reported():
    r = run()
    fixed = {c["field"] for c in r["corrections"]}
    assert {"employee_id", "employee_name", "employer_name", "gross_salary", "total_deductions", "net_salary"} <= fixed


def test_an_empty_model_answer_still_gives_the_full_result():
    r = run(model={})
    assert r["values"]["net_salary"] == 11462 and r["values"]["employee_id"] == "012345674"
    assert r["needs_review"] is False


def test_evidence_points_at_the_labelled_line():
    f = run()["fields"]
    assert "סה\"כ ניכויים" in PAGES[0]["lines"][f["total_deductions"]["evidence"]["line"]]["text"]
    assert "סה\"כ תשלומים" in PAGES[0]["lines"][f["gross_salary"]["evidence"]["line"]]["text"]


def _without(pred):
    pages = copy.deepcopy(PAGES)
    pages[0]["lines"] = [l for l in pages[0]["lines"] if not pred(l["text"])]
    return pages


def test_a_dropped_deduction_row_sends_the_slip_to_review():
    r = run(_without(lambda t: "דמי בריאות" in t))
    assert r["needs_review"] is True
    assert any(i["rule"] == "line_items_sum" for i in r["validation"]["issues"])


def test_a_dropped_pay_component_sends_the_slip_to_review():
    r = run(_without(lambda t: "נסיעות" in t))
    assert r["needs_review"] is True and not r["validation"]["passed"]


def test_a_misread_total_sends_the_slip_to_review():
    pages = copy.deepcopy(PAGES)
    for l in pages[0]["lines"]:
        if "סה\"כ ניכויים" in l["text"]:
            l["text"] = l["text"].replace("4,183.00", "4,138.00")
    r = run(pages)
    assert r["needs_review"] is True
    assert {i["rule"] for i in r["validation"]["issues"]} & {"sum_equals", "line_items_sum"}


def test_an_invalid_employee_id_is_flagged():
    pages = copy.deepcopy(PAGES)
    for l in pages[0]["lines"]:
        l["text"] = l["text"].replace("012345674", "012345675")
    r = run(pages)
    assert r["needs_review"] is True
    assert any(i["rule"] == "il_id_checksum" and i["severity"] == "error" for i in r["validation"]["issues"])


@pytest.mark.parametrize("gross_label", ["שכר ברוטו", "סה\"כ ברוטו"])
def test_other_names_of_the_gross_total(gross_label):
    pages = copy.deepcopy(PAGES)
    for l in pages[0]["lines"]:
        l["text"] = l["text"].replace("סה\"כ תשלומים", gross_label)
    assert run(pages)["values"]["gross_salary"] == 15645


def test_the_pack_lints_clean():
    from ocr_app import doctypes
    assert doctypes.lint(doctypes.get_doctype("payslip")) == []


def _broken_model(*a, **k):
    raise ValueError("Expecting ',' delimiter: line 4 column 45")


def test_unusable_model_json_still_gives_the_full_slip_and_says_so():
    r = extract.extract("payslip", copy.deepcopy(PAGES), llm=_broken_model)
    assert r["degraded"] == "model_output_unusable"
    assert r["values"]["net_salary"] == 11462 and r["values"]["employee_id"] == "012345674"
    assert r["needs_review"] is False and r["validation"]["passed"]


def test_an_unreachable_model_is_still_an_error_not_a_silent_fallback():
    def down(*a, **k):
        raise OSError("connection refused")
    with pytest.raises(extract.ExtractionError):
        extract.extract("payslip", copy.deepcopy(PAGES), llm=down)


def test_other_packs_still_fail_on_unusable_model_json():
    with pytest.raises(extract.ModelOutputError):
        extract.extract("invoice", [{"page": 1, "text": "חשבונית מס 1"}], llm=_broken_model)


# ---- the employee id is the id on the employee row, never the company number ----
def _lines():
    return copy.deepcopy(PAGES)


def _idx(pages, needle):
    return next(i for i, l in enumerate(pages[0]["lines"]) if needle in l["text"])


EMPLOYER_ID = "515000016"


def test_the_model_picking_the_company_number_as_employee_id_is_overridden_by_the_employee_row():
    r = run(model={**BAD_MODEL, "employee_id": EMPLOYER_ID})
    assert r["values"]["employee_id"] == "012345674" and r["values"]["employer_tax_id"] == EMPLOYER_ID


def test_employee_row_sorted_before_its_header_is_still_found():
    pages = _lines()
    i, j = _idx(pages, "תעודת זהות"), _idx(pages, "012345674")
    pages[0]["lines"][i], pages[0]["lines"][j] = pages[0]["lines"][j], pages[0]["lines"][i]
    assert run(pages, {**BAD_MODEL, "employee_id": EMPLOYER_ID})["values"]["employee_id"] == "012345674"


def test_employee_row_is_found_even_if_the_header_is_misread():
    pages = _lines()
    i = _idx(pages, "תעודת זהות")
    pages[0]["lines"][i]["text"] = "mow .xxx"
    assert run(pages, {**BAD_MODEL, "employee_id": EMPLOYER_ID})["values"]["employee_id"] == "012345674"


def test_company_number_is_never_accepted_as_employee_id_when_the_employee_row_is_unreadable():
    pages = _lines()
    pages[0]["lines"] = [l for l in pages[0]["lines"] if "012345674" not in l["text"]]
    r = run(pages, {**BAD_MODEL, "employee_id": EMPLOYER_ID})
    assert r["values"]["employee_id"] is None
    assert r["needs_review"] is True
    assert any(c.get("reason") == "same_as_employer_tax_id" for c in r["corrections"])


def test_a_misread_company_number_label_does_not_turn_the_company_into_the_employee():
    pages = _lines()
    i = _idx(pages, "515000016")
    pages[0]["lines"][i]["text"] = "מפסר תגאיד - 515000016"      # label unreadable, so the company number is not recognised as such
    r = run(pages, {**BAD_MODEL, "employee_id": EMPLOYER_ID})
    assert r["values"]["employee_id"] == "012345674"


# ---- employer cost -------------------------------------------------------------------------------------------
from ocr_app import employer_cost


def _vals(**kw):
    v = dict(period="2026-11", gross_salary=15645, national_insurance=636, health_tax=659, income_tax=1463,
             employee_pension=1050, employee_study_fund=375, employer_pension=975, employer_severance=1250,
             employer_study_fund=1125)
    v.update(kw)
    return v


def test_employer_ni_on_real_slip_figures():
    c = employer_cost.compute(_vals())
    assert c["status"] == "ok" and c["rates_check"]["matches_slip"] is True
    assert c["employer_national_insurance"]["amount"] == pytest.approx(951.0, abs=0.5)  # 4.51%*7703 + 7.6%*7942
    assert c["total_employer_cost"] == pytest.approx(15645 + 951 + 975 + 1250 + 1125, abs=0.5)
    assert c["remittances"]["national_insurance_institute"] == pytest.approx(636 + 659 + 951, abs=0.5)


def test_employer_ni_caps_at_max_income():
    g = 80000
    c = employer_cost.compute(_vals(gross_salary=g, national_insurance=None, health_tax=None))
    assert c["employer_national_insurance"]["amount"] == pytest.approx(7703 * 0.0451 + (51910 - 7703) * 0.076, abs=0.01)
    assert c["status"] == "unverified"  # nothing on the slip to confirm the table against


def test_no_rates_for_uncovered_period():
    c = employer_cost.compute(_vals(period="2027-01"))
    assert c["status"] == "no_rates_for_period" and "employer_national_insurance" not in c


def test_rates_mismatch_is_flagged_not_hidden():
    c = employer_cost.compute(_vals(national_insurance=300))
    assert c["status"] == "unverified" and c["rates_check"]["matches_slip"] is False


def test_statutory_minimum_detects_underpayment():
    c = employer_cost.compute(_vals(employer_pension=500))
    assert c["statutory_minimum"]["benefits_ok"] is False and c["statutory_minimum"]["severance_ok"] is True


def test_unknown_period_or_salary():
    assert employer_cost.compute({"gross_salary": 1})["status"] == "no_period"
    assert employer_cost.compute({"period": "2026-11"})["status"] == "no_salary"


def test_rates_table_is_well_formed():
    r = employer_cost.load_rates()
    for e in r["national_insurance"]:
        assert e["valid_from"] <= (e["valid_to"] or "9999") and e["sources"]
        assert e["reduced_ceiling"] < e["max_income"]


def test_rates_table_is_not_stale():
    """Fails when the table no longer covers the current month: a reminder to re-verify and extend it, so a stale table
    cannot silently go on producing figures (the code itself already refuses uncovered periods)."""
    import datetime
    r = employer_cost.load_rates()
    ym = datetime.date.today().strftime("%Y-%m")
    assert employer_cost._entry(r["national_insurance"], ym), f"no verified national insurance rates for {ym}: update rates/il_payroll.json"
