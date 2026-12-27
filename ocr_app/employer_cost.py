"""What a payslip costs the employer: contributions printed on the slip plus the national insurance the slip does
not print, computed from rates that are dated and sourced in rates/il_payroll.json.

Nothing here guesses: a period no rate entry covers gives no figure, and the rate table is cross-checked against the
employee's own national insurance and health tax printed on the same slip. If those do not match the table (a
pensioner, a minor, a second job, a foreign resident), the employer figure is returned flagged as unreliable."""
import json
import pathlib
import re

RATES_FILE = pathlib.Path(__file__).resolve().parent.parent / "rates" / "il_payroll.json"
_CACHE = {}


def load_rates(path=None):
    p = pathlib.Path(path or RATES_FILE)
    if p not in _CACHE:
        _CACHE[p] = json.loads(p.read_text(encoding="utf8"))
    return _CACHE[p]


def _entry(entries, ym):
    for e in entries:
        if e["valid_from"][:7] <= ym and (e["valid_to"] is None or ym <= e["valid_to"][:7]):
            return e
    return None


def _split(base, ceiling, cap):
    base = max(0.0, min(base, cap))
    red = min(base, ceiling)
    return red, base - red


def _r(x):
    return None if x is None else round(x + 1e-9, 2)


def compute(values, rates=None):
    """values: the extracted payslip values. Returns the employer-cost breakdown (JSON-able)."""
    rates = rates or load_rates()
    period = values.get("period")                              # "2026-11"
    out = {"period": period, "verified_on": rates["verified_on"], "currency": "ILS", "sources": []}
    if not (isinstance(period, str) and re.fullmatch(r"\d{4}-\d{2}", period)):
        return {**out, "status": "no_period", "message": "pay period unknown"}
    ni = _entry(rates["national_insurance"], period)
    if ni is None:
        return {**out, "status": "no_rates_for_period",
                "message": f"no verified national insurance rates for {period} (table covers "
                           f"{', '.join(e['valid_from'][:7] + '..' + (e['valid_to'] or '')[:7] for e in rates['national_insurance'])})"}
    out["sources"] = ni["sources"]
    gross = values.get("gross_salary")
    base = values.get("ni_taxable") if values.get("ni_taxable") is not None else gross
    if base is None:
        return {**out, "status": "no_salary", "message": "gross salary unknown"}
    cap, ceil = ni["max_income"], ni["reduced_ceiling"]
    red, full = _split(base, ceil, cap)
    emp = ni["employer"]
    employer_ni = red * emp["reduced"] + full * emp["full"]
    exp_ni = red * ni["employee_ni"]["reduced"] + full * ni["employee_ni"]["full"]
    exp_health = red * ni["employee_health"]["reduced"] + full * ni["employee_health"]["full"]

    # cross-check of the table against what this slip itself deducted from the employee
    printed_ni, printed_h = values.get("national_insurance"), values.get("health_tax")
    check = {"employee_national_insurance": {"expected": _r(exp_ni), "printed": printed_ni},
             "employee_health_tax": {"expected": _r(exp_health), "printed": printed_h}}
    verdicts = [abs(check[k]["expected"] - check[k]["printed"]) <= 1.5
                for k in check if check[k]["printed"] is not None]
    check["matches_slip"] = (all(verdicts) if verdicts else None)
    reliable = check["matches_slip"] is True

    pension = values.get("employer_pension")
    severance = values.get("employer_severance")
    study = values.get("employer_study_fund")
    parts = [gross, employer_ni, pension, severance, study]
    total = sum(x for x in parts if x is not None) if gross is not None else None

    # statutory minimum for pension and severance (an estimate: the slip does not say which pay is "regular salary")
    po = _entry(rates["pension_order"], period)
    aw = rates["average_wage"].get(period[:4], {}).get("value")
    minimum = None
    if po and aw and gross is not None:
        b = min(gross, aw)
        minimum = {"base": _r(b), "employer_benefits": _r(b * po["employer_benefits"]),
                   "employer_severance": _r(b * po["employer_severance"]),
                   "benefits_ok": None if pension is None else pension + 0.5 >= b * po["employer_benefits"],
                   "severance_ok": None if severance is None else severance + 0.5 >= b * po["employer_severance"],
                   "note": "estimate on gross salary up to the average wage; regular salary may be lower"}

    income_tax = values.get("income_tax")
    emp_ni_h = None if printed_ni is None or printed_h is None else printed_ni + printed_h
    out.update(
        status="ok" if reliable else "unverified",
        message=None if reliable else "rates could not be confirmed against the employee deductions printed on this slip",
        ni_base=_r(base), ni_base_source="חייב ב.ל. on the slip" if values.get("ni_taxable") is not None else "gross salary (the 'liable for NI' amount was not read)",
        employer_national_insurance={"amount": _r(employer_ni), "reduced_part": _r(red), "full_part": _r(full),
                                     "rates": emp, "basis": "computed from the dated rate table"},
        employer_pension=pension, employer_severance=severance, employer_study_fund=study,
        statutory_minimum=minimum, rates_check=check,
        remittances={"tax_authority_income_tax_withheld": income_tax,
                     "national_insurance_institute": None if emp_ni_h is None else _r(emp_ni_h + employer_ni),
                     "national_insurance_institute_parts": {"employee_national_insurance": printed_ni, "employee_health_tax": printed_h,
                                                            "employer_national_insurance": _r(employer_ni)},
                     "pension_and_study_funds": _r(sum(x for x in (values.get("employee_pension"), values.get("employee_study_fund"), pension, severance, study) if x is not None))},
        total_employer_cost=_r(total),
        study_fund_note=rates["study_fund"]["note"],
    )
    return out
