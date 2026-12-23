"""Unit tests for ocr_app.roles — role definitions + per-role knowledge base."""
import pytest

from ocr_app import roles


@pytest.fixture
def isolated_role_dirs(tmp_path, monkeypatch):
    """Roles themselves (roles/*.json) are real project data; only redirect the per-role
    user-added knowledge store so tests don't touch the user's real .knowledge/ directory."""
    added = tmp_path / ".knowledge"
    monkeypatch.setattr(roles, "ADDED", added)
    return added


def test_list_roles_includes_general_first():
    out = roles.list_roles()
    ids = [r["id"] for r in out]
    assert "general" in ids
    assert ids[0] == "general"  # sorted so 'general' always comes first


def test_get_role_rejects_bad_ids():
    assert roles.get_role(None) is None
    assert roles.get_role("") is None
    assert roles.get_role("../../etc/passwd") is None
    assert roles.get_role("no-such-role") is None


def test_get_role_returns_instructions_and_skills():
    r = roles.get_role("general")
    assert r is not None
    assert "instructions" in r
    assert isinstance(r.get("skills", []), list)


def test_add_and_delete_knowledge(isolated_role_dirs):
    kid = roles.add_knowledge("general", "כותרת", "טקסט ידע שרלוונטי לבדיקה באורך מספיק")
    items = roles.knowledge_items("general")
    assert any(i["id"] == f"added:{kid}" for i in items)

    chunks = roles.knowledge_chunks("general")
    assert any("טקסט ידע" in c["text"] for c in chunks)

    assert roles.delete_knowledge("general", f"added:{kid}") is True
    assert roles.knowledge_items("general") == []
    assert roles.delete_knowledge("general", f"added:{kid}") is False  # already gone


def test_add_knowledge_rejects_short_text(isolated_role_dirs):
    with pytest.raises(ValueError):
        roles.add_knowledge("general", "כותרת", "קצר מדי")


def test_add_knowledge_rejects_unknown_role(isolated_role_dirs):
    with pytest.raises(ValueError):
        roles.add_knowledge("no-such-role", "כותרת", "טקסט ארוך מספיק בשביל הבדיקה הזו כן")


def test_retrieve_ranks_relevant_chunk_first(isolated_role_dirs):
    roles.add_knowledge("general", "נושא א", "פרטים על חופשה שנתית וימי מחלה")
    roles.add_knowledge("general", "נושא ב", "פרטים שלא קשורים בכלל לשום דבר אחר")
    out = roles.retrieve("general", "כמה ימי חופשה מגיעים", k=1)
    assert len(out) == 1
    assert "חופשה" in out[0]["text"]
