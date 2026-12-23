"""Unit tests for the pure, no-subprocess-needed parts of ocr_app.engine."""
from ocr_app import engine


def test_fix_rtl_order_reverses_pure_hebrew():
    # VLM reads crops left-to-right, so a Hebrew-only line comes back reversed.
    visual = "שלום עולם"
    assert engine.fix_rtl_order(visual) == "עולם שלום"


def test_fix_rtl_order_moves_leading_punctuation_with_its_word():
    # punctuation stuck to the word with no space ("visual" VLM order: colon comes before it)
    visual = ":תאריך"
    assert engine.fix_rtl_order(visual) == "תאריך:"


def test_fix_rtl_order_leaves_latin_lines_alone():
    assert engine.fix_rtl_order("Hello World") == "Hello World"


def test_fix_rtl_order_leaves_mixed_script_lines_alone():
    # engine.py's docstring: lines with Latin/Cyrillic mixed in are already in the right order
    mixed = "מספר INV-123"
    assert engine.fix_rtl_order(mixed) == mixed


def test_merge_hebrew_replaces_garbled_token_with_confident_tesseract_match():
    tess_words = [("רזינצקי", 95), ("בע\"מ", 90)]
    # VLM slightly garbled "רזינצקי" -> close enough (similarity + length) to be corrected
    garbled = "רזינצקי".replace("י", "ך")
    out = engine.merge_hebrew(f"אלומיניום {garbled}", tess_words)
    assert "רזינצקי" in out


def test_merge_hebrew_leaves_short_hebrew_tokens_alone():
    # fewer than 3 Hebrew letters: too ambiguous to "correct" (e.g. מ"ר vs מרתף bug this guards)
    tess_words = [("מרתף", 95)]
    out = engine.merge_hebrew("שטח מ\"ר", tess_words)
    assert "מ\"ר" in out.split()


def test_merge_hebrew_with_no_confident_candidates_is_a_noop():
    out = engine.merge_hebrew("טקסט כלשהו", [])
    assert out == "טקסט כלשהו"
