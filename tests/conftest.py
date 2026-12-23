import importlib
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


@pytest.fixture
def tmp_storage(tmp_path, monkeypatch):
    """Point ocr_app.storage at a throwaway SQLite file for this test only."""
    db_path = tmp_path / "test.db"
    monkeypatch.setenv("OCR_DB_PATH", str(db_path))
    from ocr_app import storage
    storage.close_all()
    storage.DB_PATH = db_path
    yield storage
    storage.close_all()
