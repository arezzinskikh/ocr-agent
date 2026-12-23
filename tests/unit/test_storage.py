"""Unit tests for ocr_app.storage — the SQLite-backed document library + OCR result cache."""
import json
import time


def test_save_and_list_doc(tmp_storage):
    tmp_storage.save_doc("abc123", "invoice.pdf", [{"page": 1, "text": "hello world"}])
    docs = tmp_storage.list_docs()
    assert len(docs) == 1
    assert docs[0]["id"] == "abc123"
    assert docs[0]["filename"] == "invoice.pdf"
    assert docs[0]["pages"] == 1
    assert docs[0]["chars"] == len("hello world")


def test_save_doc_is_idempotent_upsert(tmp_storage):
    tmp_storage.save_doc("abc123", "v1.pdf", [{"page": 1, "text": "old"}])
    tmp_storage.save_doc("abc123", "v2.pdf", [{"page": 1, "text": "new"}])
    docs = tmp_storage.list_docs()
    assert len(docs) == 1  # same id => update, not a second row
    assert docs[0]["filename"] == "v2.pdf"


def test_load_docs_filters_by_id(tmp_storage):
    tmp_storage.save_doc("aaaaaaaa", "a.pdf", [{"page": 1, "text": "a"}])
    tmp_storage.save_doc("bbbbbbbb", "b.pdf", [{"page": 1, "text": "b"}])
    only_a = tmp_storage.load_docs(["aaaaaaaa"])
    assert [d["id"] for d in only_a] == ["aaaaaaaa"]
    everyone = tmp_storage.load_docs(None)
    assert {d["id"] for d in everyone} == {"aaaaaaaa", "bbbbbbbb"}


def test_load_docs_ignores_malformed_ids(tmp_storage):
    tmp_storage.save_doc("aaaaaaaa", "a.pdf", [{"page": 1, "text": "a"}])
    # an id that isn't a valid hex doc id (e.g. a path-traversal/SQL-ish attempt) is dropped,
    # not passed into the query
    assert tmp_storage.load_docs(["aaaaaaaa", "'; DROP TABLE documents; --"]) != []
    assert tmp_storage.load_docs(["not-a-real-id"]) == []


def test_delete_doc(tmp_storage):
    tmp_storage.save_doc("aaaaaaaa", "a.pdf", [{"page": 1, "text": "a"}])
    assert tmp_storage.delete_doc("aaaaaaaa") is True
    assert tmp_storage.list_docs() == []
    assert tmp_storage.delete_doc("aaaaaaaa") is False  # already gone


def test_delete_doc_rejects_bad_id(tmp_storage):
    assert tmp_storage.delete_doc("../../etc/passwd") is False
    assert tmp_storage.delete_doc("") is False
    assert tmp_storage.delete_doc(None) is False


def test_cache_roundtrip(tmp_storage):
    assert tmp_storage.get_cache("missing-key") is None
    tmp_storage.set_cache("k1", {"filename": "x.png", "pages": []})
    assert tmp_storage.get_cache("k1") == {"filename": "x.png", "pages": []}
    tmp_storage.set_cache("k1", {"filename": "y.png", "pages": []})  # overwrite
    assert tmp_storage.get_cache("k1")["filename"] == "y.png"


def test_migrate_legacy_library(tmp_storage, tmp_path, monkeypatch):
    legacy = tmp_path / "legacy_library"
    legacy.mkdir()
    (legacy / "deadbeefdeadbeef.json").write_text(json.dumps({
        "id": "deadbeefdeadbeef", "filename": "old.pdf", "added": int(time.time()),
        "pages": [{"page": 1, "text": "migrated text"}],
    }), encoding="utf-8")
    monkeypatch.setattr(tmp_storage, "LEGACY_LIBRARY", legacy)

    n = tmp_storage.migrate_legacy_library()
    assert n == 1
    docs = tmp_storage.list_docs()
    assert len(docs) == 1 and docs[0]["id"] == "deadbeefdeadbeef"

    # idempotent: running it again imports nothing new
    assert tmp_storage.migrate_legacy_library() == 0
    assert len(tmp_storage.list_docs()) == 1


def test_concurrent_writes_from_multiple_threads(tmp_storage):
    """A real worry at scale: several API/worker threads (or processes, via WAL) writing at once."""
    import threading

    errors = []

    def write(i):
        try:
            tmp_storage.save_doc(f"{i:08x}", f"doc{i}.pdf", [{"page": 1, "text": f"text {i}"}])
        except Exception as e:  # pragma: no cover - failure path
            errors.append(e)

    threads = [threading.Thread(target=write, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert len(tmp_storage.list_docs()) == 20
