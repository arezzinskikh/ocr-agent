"""Document-type packs: one folder per document type under doctypes/<id>/doctype.json.

A pack declares WHAT to extract (fields) and HOW to sanity-check it (rules), nothing else.
Supporting a new domain / document type = adding a folder. No code change, no redeploy of logic:
the extraction engine (extract.py) and the public API (api_server.py) are generic.

`lint()` is run over every pack by the test-suite, so a malformed pack fails CI instead of
failing in front of a customer.
"""
import json
import re
from pathlib import Path

from . import validators

ROOT = Path(__file__).resolve().parent.parent
DOCTYPES_DIR = ROOT / "doctypes"
ROLES_DIR = ROOT / "roles"
_ID = re.compile(r"^[a-z0-9_]{1,40}$")
FIELD_TYPES = {"string", "id_il", "date", "period", "money", "number", "integer", "enum"}
STATUSES = {"alpha", "beta", "stable"}  # how far the pack has been validated against real documents


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def get_doctype(doctype_id):
    if not doctype_id or not _ID.match(doctype_id):
        return None
    f = DOCTYPES_DIR / doctype_id / "doctype.json"
    return _read(f) if f.exists() else None


def list_doctypes():
    out = []
    for f in sorted(DOCTYPES_DIR.glob("*/doctype.json")):
        try:
            p = _read(f)
        except Exception:
            continue
        out.append({"id": p["id"], "name": p["name"], "domain": p.get("domain", ""),
                    "status": p.get("status", "alpha"), "description": p.get("description", ""),
                    "fields": [fl["name"] for fl in p.get("fields", [])]})
    return sorted(out, key=lambda d: (d["domain"], d["id"]))


def _lint_field(f, where, errors, allow_array=True):
    name = f.get("name", "")
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,40}", name):
        errors.append(f"{where}: invalid field name {name!r}")
    t = f.get("type")
    if t == "array":
        if not allow_array:
            errors.append(f"{where}.{name}: nested arrays are not supported")
        elif not f.get("items"):
            errors.append(f"{where}.{name}: array needs a non-empty 'items' list")
        else:
            seen = set()
            for sub in f["items"]:
                if sub.get("name") in seen:
                    errors.append(f"{where}.{name}: duplicate item field {sub.get('name')!r}")
                seen.add(sub.get("name"))
                _lint_field(sub, f"{where}.{name}", errors, allow_array=False)
    elif t not in FIELD_TYPES:
        errors.append(f"{where}.{name}: unknown type {t!r}")
    elif t == "enum":
        vals = f.get("values")
        if not isinstance(vals, dict) or not vals or not all(isinstance(v, list) and v for v in vals.values()):
            errors.append(f"{where}.{name}: enum needs 'values': {{id: [synonyms...]}}")
    if not f.get("label"):
        errors.append(f"{where}.{name}: missing Hebrew 'label'")


def lint(pack):
    """Return a list of problems (empty = valid)."""
    errors = []
    for k in ("id", "name", "domain", "status", "fields"):
        if k not in pack:
            errors.append(f"missing key {k!r}")
    if errors:
        return errors
    if not _ID.match(pack["id"]):
        errors.append(f"invalid id {pack['id']!r}")
    if pack["status"] not in STATUSES:
        errors.append(f"status must be one of {sorted(STATUSES)}")
    names = [f.get("name") for f in pack["fields"]]
    if len(set(names)) != len(names):
        errors.append("duplicate field names")
    for f in pack["fields"]:
        _lint_field(f, pack["id"], errors)
    if pack.get("role") and not (ROLES_DIR / f"{pack['role']}.json").exists():
        errors.append(f"role {pack['role']!r} has no roles/{pack['role']}.json")
    known = set(names)
    for i, r in enumerate(pack.get("rules", [])):
        fn = validators.VALIDATORS.get(r.get("rule"))
        if fn is None:
            errors.append(f"rule #{i}: unknown rule {r.get('rule')!r}")
            continue
        for p in fn.field_params:
            if r.get(p) is not None and r[p] not in known:
                errors.append(f"rule #{i} ({r['rule']}): {p}={r[p]!r} is not a field")
        for p in fn.list_params:
            for fld in r.get(p, []):
                if fld not in known:
                    errors.append(f"rule #{i} ({r['rule']}): {p} contains unknown field {fld!r}")
        if r["rule"] == "vat_consistency" and not r.get("rates"):
            errors.append(f"rule #{i}: vat_consistency needs a 'rates' list")
    return errors
