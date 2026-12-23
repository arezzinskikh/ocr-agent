"""Unit tests for ocr_app.qa — BM25 retrieval, context selection, focus_docs, prompt building."""
from ocr_app import qa


def doc(doc_id, filename, text, page=1):
    return {"id": doc_id, "filename": filename, "pages": [{"page": page, "text": text}]}


def test_tokens_handles_hebrew_prefixes_via_trigrams():
    # BM25 over character 3-grams is meant to match a word regardless of a prepended ה/ב/ל/ו/מ/ש/כ
    base = qa.tokens("חוזה")
    with_prefix = qa.tokens("בחוזה")
    overlap = set(base) & set(with_prefix)
    assert len(overlap) >= 2  # several shared trigrams despite the prefix


def test_rank_scores_matching_chunk_higher():
    chunks = [
        {"doc_id": "a", "doc": "a.pdf", "page": 1, "text": "סכום לתשלום חמש מאות שקלים"},
        {"doc_id": "b", "doc": "b.pdf", "page": 1, "text": "טקסט שלא קשור בכלל לנושא"},
    ]
    scored = qa.rank(chunks, "סכום לתשלום")
    assert scored[0][1]["doc_id"] == "a"
    assert scored[0][0] > scored[1][0]


def test_rank_empty_chunks_returns_empty():
    assert qa.rank([], "any query") == []


def test_select_context_full_mode_for_small_corpus():
    docs = [doc("a1234567", "a.pdf", "short text")]
    chunks, mode = qa.select_context(docs, "question")
    assert mode == "full"
    assert len(chunks) == 1


def test_select_context_top_mode_for_large_corpus():
    big_text = "מילה " * 10000  # comfortably over CONTEXT_CHARS
    docs = [doc("a1234567", "a.pdf", big_text), doc("b1234567", "b.pdf", "מילה אחרת לגמרי שונה כאן")]
    chunks, mode = qa.select_context(docs, "מילה אחרת")
    assert mode == "top"
    assert sum(len(c["text"]) for c in chunks) <= qa.CONTEXT_CHARS


def test_search_only_returns_positive_scores():
    docs = [doc("a1234567", "a.pdf", "חתול יושב על המחשב")]
    assert qa.search(docs, "מילה שלא קיימת כלל בשום מקום") == []
    assert len(qa.search(docs, "חתול מחשב")) == 1


def test_focus_docs_narrows_to_matching_filename():
    docs = [
        {"id": "a1234567", "filename": "תלוש גיא פאר.pdf", "pages": [{"page": 1, "text": "x"}]},
        {"id": "b1234567", "filename": "תלוש דנה כהן.pdf", "pages": [{"page": 1, "text": "y"}]},
    ]
    only_guy = qa.focus_docs(docs, "מה המשכורת של גיא פאר החודש?")
    assert [d["id"] for d in only_guy] == ["a1234567"]


def test_focus_docs_returns_all_when_no_name_matches():
    docs = [
        {"id": "a1234567", "filename": "doc1.pdf", "pages": [{"page": 1, "text": "x"}]},
        {"id": "b1234567", "filename": "doc2.pdf", "pages": [{"page": 1, "text": "y"}]},
    ]
    assert qa.focus_docs(docs, "שאלה כללית") == docs


def test_build_messages_includes_citations_role_and_knowledge():
    chunks = [{"doc": "a.pdf", "page": 1, "text": "טקסט לדוגמה"}]
    role = {"name": "חשב/ת שכר", "instructions": "בדוק רכיבי שכר."}
    kb = [{"src": "glossary", "text": "מונח: הגדרה"}]
    msgs = qa.build_messages("מה הסכום?", chunks, role, kb)
    assert msgs[0]["role"] == "system"
    assert "חשב/ת שכר" in msgs[0]["content"]
    user = msgs[1]["content"]
    assert "[1]" in user and "a.pdf" in user
    assert "K1" in user and "מונח" in user
    assert "מה הסכום?" in user


def test_build_messages_without_role_or_knowledge():
    chunks = [{"doc": "a.pdf", "page": 1, "text": "טקסט"}]
    msgs = qa.build_messages("שאלה", chunks, None, None)
    assert "ידע מקצועי" not in msgs[1]["content"]
