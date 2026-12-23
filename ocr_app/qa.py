"""Document library + search + question answering over OCR results (stdlib only).

Retrieval is BM25 over character 3-grams, which copes with Hebrew prefixes/inflections
(ה/ב/ל/ו/מ/ש/כ + word) without a stemmer or an embedding model. If the selected documents
are short enough they are sent to the model in full; otherwise only the best chunks are.
"""
import datetime, json, math, os, re, time, unicodedata, urllib.request
from collections import Counter
from pathlib import Path

from . import storage

OLLAMA_BASE = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
OLLAMA = f"{OLLAMA_BASE}/api/chat"
CHUNK_CHARS = 700
CONTEXT_CHARS = 12000  # ~5-6k tokens of Hebrew/English text; fits comfortably in num_ctx below
NUM_CTX = 16384

_NIQQUD = re.compile(r"[֑-ׇ]")
_WORD = re.compile(r"[\w֐-׿]+", re.UNICODE)


# ---------- library (SQLite-backed; see ocr_app/storage.py) ----------
save_doc = storage.save_doc
list_docs = storage.list_docs
load_docs = storage.load_docs
delete_doc = storage.delete_doc


# ---------- retrieval ----------
def _norm(t):
    return unicodedata.normalize("NFKC", _NIQQUD.sub("", t)).lower().replace("‎", "").replace("‏", "")


def tokens(text):
    out = []
    for w in _WORD.findall(_norm(text)):
        if len(w) <= 2:
            out.append(w)
        else:
            s = f"^{w}$"
            out += [s[i:i + 3] for i in range(len(s) - 2)]
    return out


def chunk_docs(docs):
    chunks = []
    for d in docs:
        for p in d["pages"]:
            buf = ""
            for line in p["text"].split("\n"):
                if buf and len(buf) + len(line) > CHUNK_CHARS:
                    chunks.append({"doc_id": d["id"], "doc": d["filename"], "page": p["page"], "text": buf})
                    buf = ""
                buf += line + "\n"
            if buf.strip():
                chunks.append({"doc_id": d["id"], "doc": d["filename"], "page": p["page"], "text": buf})
    return chunks


def rank(chunks, query, k1=1.5, b=0.75):
    docs = [Counter(tokens(c["text"])) for c in chunks]
    n = len(docs)
    if not n:
        return []
    avg = sum(sum(d.values()) for d in docs) / n or 1
    df = Counter(t for d in docs for t in d)
    q = Counter(tokens(query))
    scored = []
    for c, d in zip(chunks, docs):
        ln = sum(d.values()) or 1
        s = 0.0
        for t in q:
            f = d.get(t, 0)
            if f:
                idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
                s += idf * f * (k1 + 1) / (f + k1 * (1 - b + b * ln / avg))
        scored.append((s, c))
    scored.sort(key=lambda x: -x[0])
    return scored


def select_context(docs, query):
    """Return (chunks_in_reading_order, mode). 'full' = every chunk, 'top' = best-matching ones."""
    chunks = chunk_docs(docs)
    if sum(len(c["text"]) for c in chunks) <= CONTEXT_CHARS:
        return chunks, "full"
    picked, used = [], 0
    for s, c in rank(chunks, query):
        if s <= 0 and picked:
            break
        if used + len(c["text"]) > CONTEXT_CHARS:
            continue
        picked.append(c); used += len(c["text"])
    order = {id(c): i for i, c in enumerate(chunks)}
    picked.sort(key=lambda c: order[id(c)])
    return picked, "top"


def search(docs, query, limit=12):
    chunks = chunk_docs(docs)
    res = []
    for s, c in rank(chunks, query)[:limit]:
        if s > 0:
            res.append({"doc_id": c["doc_id"], "doc": c["doc"], "page": c["page"], "score": round(s, 2), "text": c["text"].strip()})
    return res


# ---------- answering ----------
SYSTEM = (
    "אתה עוזר שעונה על שאלות על מסמכים שנסרקו באמצעות OCR. השתמש אך ורק בקטעים הממוספרים שניתנו לך. "
    "כתוב בעברית תקנית, פשוטה וברורה, במשפטים קצרים ובלי להמציא מילים. אם מילה לא מוכרת לך, השתמש במילה פשוטה יותר. "
    "שמות, מספרים, תאריכים וסכומים: העתק בדיוק כפי שהם כתובים בקטעים, ואל תנחש. אל תערבב בין אנשים או בין מסמכים שונים. "
    "אם התשובה לא מופיעה בקטעים, כתוב: ״המידע לא מופיע במסמכים״ והסבר במשפט אחד מה כן יש בהם. "
    "ייתכנו שגיאות OCR קטנות (אות שגויה, ספרות שהוחלפו); אם נתון נראה לא אמין, ציין זאת. "
    "בסוף כל טענה הוסף את מספר הקטע שעליו היא מבוססת, כך: [1]. אם השאלה בשפה אחרת, ענה בשפת השאלה."
)

_STOP = {"תלוש", "מסמך", "הצעת", "מחיר", "חוזה", "חשבונית", "של", "עבור", "על", "את", "pdf", "png", "jpg", "jpeg", "tif", "tiff", "webp"}


def focus_docs(docs, question):
    """If the question names a document or a person that appears in file names (e.g. 'גיא פאר'),
    keep only those documents: the model otherwise mixes people up."""
    q = set(w for w in _WORD.findall(_norm(question)) if len(w) >= 2)
    best, scores = 0, []
    for d in docs:
        words = [w for w in _WORD.findall(_norm(Path(d["filename"]).stem)) if len(w) >= 2 and w not in _STOP and not w.isdigit()]
        sc = sum(1 for w in words if w in q)
        scores.append(sc); best = max(best, sc)
    if best >= 2:
        return [d for d, sc in zip(docs, scores) if sc == best]
    return docs


def build_messages(question, chunks, role=None, knowledge=None):
    ctx = "\n\n".join(f"[{i}] (מסמך: {c['doc']}, עמוד {c['page']})\n{c['text'].strip()}" for i, c in enumerate(chunks, 1))
    system = SYSTEM + f"\n\nתאריך היום: {datetime.date.today().isoformat()}. תאריכים עד היום הם בעבר ולא \"עתידיים\"."
    if role:
        system += f"\n\nהתפקיד שלך בשיחה זו: {role['name']}.\n{role['instructions']}"
    parts = [f"הקטעים מהמסמכים:\n\n{ctx}"]
    if knowledge:
        kb = "\n\n".join(f"[K{i}] ({k['src']})\n{k['text']}" for i, k in enumerate(knowledge, 1))
        parts.append(f"ידע מקצועי רלוונטי (רקע ורשימות בדיקה, לא עובדות על המסמכים):\n\n{kb}")
    parts.append(f"השאלה: {question}")
    return [{"role": "system", "content": system}, {"role": "user", "content": "\n\n".join(parts)}]


def stream_answer(model, messages):
    body = {"model": model, "stream": True, "think": False, "keep_alive": "30m",
            "options": {"temperature": 0.2, "top_p": 0.8, "top_k": 20, "presence_penalty": 0,  # qwen default (1.5) distorts Hebrew words
                        "num_ctx": NUM_CTX, "num_predict": 700}, "messages": messages}
    req = urllib.request.Request(OLLAMA, json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as r:
        for raw in r:
            if not raw.strip():
                continue
            d = json.loads(raw)
            piece = d.get("message", {}).get("content", "")
            if piece:
                yield piece
            if d.get("done"):
                break
