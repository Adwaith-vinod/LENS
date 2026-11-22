import time
import pytest
from pathlib import Path

from backend.indexing.monitor import LensDirectoryWatcher, is_temp_file
from backend.storage.db import get_db
from backend.storage.vector_store import get_vector_store
from backend.search.engine import get_search_engine


def test_temp_file_filter():
    assert is_temp_file(Path("download.pdf.crdownload")) is True
    assert is_temp_file(Path("document.docx.part")) is True
    assert is_temp_file(Path("~$presentation.pptx")) is True
    assert is_temp_file(Path("notes.tmp")) is True
    assert is_temp_file(Path("valid_document.pdf")) is False
    assert is_temp_file(Path("report.docx")) is False


def test_directory_watcher_lifecycle_and_events(tmp_path):
    watch_dir = tmp_path / "watch_target"
    watch_dir.mkdir()

    watcher = LensDirectoryWatcher()
    watcher.start(directories=[str(watch_dir)])
    assert watcher.running is True

    db = get_db()
    vs = get_vector_store()
    search_engine = get_search_engine()

    try:
        # 1. Create a new supported file
        test_file = watch_dir / "quantum_computing.txt"
        test_file.write_text("Quantum superposition and entanglement principles in qubit circuits.", encoding="utf-8")

        # Wait for watcher settlement and processing
        start = time.time()
        found = False
        while time.time() - start < 10.0:
            rec = db.get_file_by_path(str(test_file.resolve()))
            if rec and rec["status"] == "indexed":
                found = True
                break
            time.sleep(0.5)

        assert found is True, "Watcher did not index newly created file within timeout"
        res = search_engine.search("superposition qubit quantum circuits", min_score=0.0)
        assert any("quantum_computing" in item.file_name for item in res.results)

        # 2. Modify file content
        test_file.write_text("Quantum decoherence and Shor factoring algorithm implementations.", encoding="utf-8")
        start = time.time()
        updated = False
        while time.time() - start < 10.0:
            res_updated = search_engine.search("Shor factoring algorithm", min_score=0.0)
            if any("quantum_computing" in item.file_name for item in res_updated.results):
                updated = True
                break
            time.sleep(0.5)
        assert updated is True, "Watcher did not re-index modified file within timeout"

        # 3. Create .crdownload file -> should be ignored
        cr_file = watch_dir / "large_dataset.csv.crdownload"
        cr_file.write_text("col1,col2\n1,2", encoding="utf-8")
        time.sleep(2.0)
        assert db.get_file_by_path(str(cr_file.resolve())) is None

        # 4. Delete file -> should be removed from DB and FAISS
        test_file.unlink()
        start = time.time()
        deleted = False
        while time.time() - start < 10.0:
            if db.get_file_by_path(str(test_file.resolve())) is None:
                deleted = True
                break
            time.sleep(0.5)

        assert deleted is True, "Watcher did not prune deleted file within timeout"

    finally:
        watcher.stop()
        assert watcher.running is False
