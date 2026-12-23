"""Professional roles: instructions + skills (roles/*.json) and a per-role knowledge base.

Knowledge comes from two places:
  knowledge/<role>/*.md      starter material shipped with the project (edit freely)
  .knowledge/<role>/*.json   material added from the UI (pasted text or a scanned document)
Retrieval reuses the BM25 character-trigram ranking from qa.py.
"""
import hashlib, json, re, time
from pathlib import Path

from . import qa

ROOT = Path(__file__).resolve().parent.parent
ROLES_DIR = ROOT / "roles"
SEED = ROOT / "knowledge"
ADDED = ROOT / ".knowledge"
KB_CHARS = 3500   # knowledge budget in the prompt, on top of the document excerpts
KB_TOPK = 4
_ID = re.compile(r"^[a-z0-9_]{1,40}$")


def list_roles():
    out = []
    for f in sorted(ROLES_DIR.glob("*.json")):
        try:
            r = json.loads(f.read_text(encoding="utf-8"))
            out.append({"id": r["id"], "name": r["name"], "description": r.get("description", ""),
                        "skills": r.get("skills", [])})
        except Exception:
            continue
    out.sort(key=lambda r: (r["id"] != "general", r["name"]))
    return out


def get_role(role_id):
    if not role_id or not _ID.match(role_id):
        return None
    f = ROLES_DIR / f"{role_id}.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else None


def _split(text, title, limit=650):
    """Split markdown into chunks at headings/paragraphs, keeping the heading with its text."""
    chunks, head, buf = [], "", ""
    for block in re.split(r"\n\s*\n", text):
        block = block.strip()
        if not block:
            continue
        if block.startswith("#"):
            first, _, rest = block.partition("\n")
            head = first.lstrip("# ").strip()
            block = rest.strip()
            if not block:
                continue
        if buf and len(buf) + len(block) > limit:
            chunks.append({"src": title, "text": (f"{head}\n" if head else "") + buf}); buf = ""
        buf += (block + "\n")
    if buf.strip():
        chunks.append({"src": title, "text": (f"{head}\n" if head else "") + buf})
    return chunks


def knowledge_items(role_id):
    """[{id, title, kind, chars}] for the UI."""
    if not role_id or not _ID.match(role_id):
        return []
    items = []
    for f in sorted((SEED / role_id).glob("*.md")) if (SEED / role_id).exists() else []:
        items.append({"id": f"seed:{f.name}", "title": f.stem, "kind": "seed", "chars": len(f.read_text(encoding="utf-8"))})
    for f in sorted((ADDED / role_id).glob("*.json")) if (ADDED / role_id).exists() else []:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            items.append({"id": f"added:{f.stem}", "title": d["title"], "kind": "added", "chars": len(d["text"])})
        except Exception:
            pass
    return items


def knowledge_chunks(role_id):
    if not role_id or not _ID.match(role_id):
        return []
    chunks = []
    for f in sorted((SEED / role_id).glob("*.md")) if (SEED / role_id).exists() else []:
        chunks += _split(f.read_text(encoding="utf-8"), f.stem)
    for f in sorted((ADDED / role_id).glob("*.json")) if (ADDED / role_id).exists() else []:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            chunks += _split(d["text"], d["title"])
        except Exception:
            pass
    return chunks


def retrieve(role_id, query, k=KB_TOPK, budget=KB_CHARS):
    chunks = knowledge_chunks(role_id)
    if not chunks:
        return []
    scored = qa.rank([{"text": c["text"], **c} for c in chunks], query)
    out, used = [], 0
    for s, c in scored:
        if len(out) >= k or (s <= 0 and out):
            break
        if used + len(c["text"]) > budget:
            continue
        out.append({"src": c["src"], "text": c["text"].strip()}); used += len(c["text"])
    return out


def add_knowledge(role_id, title, text):
    if not role_id or not _ID.match(role_id) or get_role(role_id) is None:
        raise ValueError("תפקיד לא קיים")
    title, text = (title or "").strip()[:120], (text or "").strip()
    if not title or len(text) < 20:
        raise ValueError("נדרשים כותרת וטקסט (לפחות 20 תווים)")
    kid = hashlib.sha1((title + text).encode()).hexdigest()[:12]
    d = ADDED / role_id
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{kid}.json").write_text(json.dumps({"id": kid, "title": title, "text": text, "added": int(time.time())},
                                              ensure_ascii=False), encoding="utf-8")
    return kid


def delete_knowledge(role_id, item_id):
    m = re.fullmatch(r"added:([0-9a-f]{12})", item_id or "")
    if not m or not _ID.match(role_id or ""):
        return False
    f = ADDED / role_id / f"{m.group(1)}.json"
    if f.exists():
        f.unlink()
        return True
    return False
