import shutil
import pytest
from pathlib import Path

from backend.storage.db import get_db
from backend.storage.vector_store import get_vector_store
from backend.indexing.indexer import get_indexer
from backend.search.engine import get_search_engine
from scripts.repair_index import repair_indexes


def test_idempotent_rescans_no_ghost_vectors(tmp_path):
    scan_dir = tmp_path / "scan_target"
    scan_dir.mkdir()

    f1 = scan_dir / "sample1.txt"
    f1.write_text("Unique text content about distributed systems and raft consensus.", encoding="utf-8")

    f2 = scan_dir / "sample2.txt"
    f2.write_text("Analysis of convolutional neural networks and visual feature maps.", encoding="utf-8")

    indexer = get_indexer()
    db = get_db()
    vs = get_vector_store()

    # Scan 1
    indexer.start_indexing(custom_directories=[str(scan_dir)], background=False)
    stats1 = db.get_statistics()
    ntotal1 = vs.ntotal
    assert stats1["total_files"] == 2
    assert stats1["total_chunks"] == ntotal1

    # Scan 2 (Unchanged files)
    indexer.start_indexing(custom_directories=[str(scan_dir)], background=False)
    stats2 = db.get_statistics()
    ntotal2 = vs.ntotal
    assert stats2["total_files"] == 2
    assert stats2["total_chunks"] == stats1["total_chunks"]
    assert ntotal2 == ntotal1

    # Scan 3 (Unchanged files)
    indexer.start_indexing(custom_directories=[str(scan_dir)], background=False)
    stats3 = db.get_statistics()
    ntotal3 = vs.ntotal
    assert stats3["total_files"] == 2
    assert stats3["total_chunks"] == stats1["total_chunks"]
    assert ntotal3 == ntotal1


def test_duplicate_file_content_grouped_with_also_found_at(tmp_path):
    scan_dir = tmp_path / "dup_target"
    scan_dir.mkdir()

    # Create two identical files at different paths
    f1 = scan_dir / "README.md"
    content = "Detailed architectural overview of semantic vector search and neural indexing."
    f1.write_text(content, encoding="utf-8")

    f2 = scan_dir / "README_1.md"
    f2.write_text(content, encoding="utf-8")

    indexer = get_indexer()
    search_engine = get_search_engine()

    indexer.start_indexing(custom_directories=[str(scan_dir)], background=False)

    # Search for the content
    res = search_engine.search("neural indexing and vector search", min_score=0.0)
    assert len(res.results) > 0

    # Ensure duplicate file was grouped into single result card with also_found_at
    top_hit = res.results[0]
    all_paths = [top_hit.file_path] + top_hit.also_found_at
    assert any("README.md" in p for p in all_paths)
    assert any("README_1.md" in p for p in all_paths)


def test_file_rename_move_detection(tmp_path):
    scan_dir = tmp_path / "rename_target"
    scan_dir.mkdir()

    original_file = scan_dir / "original_notes.txt"
    original_file.write_text("Specific discussion regarding B-trees and database indexing algorithms.", encoding="utf-8")

    indexer = get_indexer()
    db = get_db()
    indexer.start_indexing(custom_directories=[str(scan_dir)], background=False)

    file_row = db.get_file_by_path(str(original_file.resolve()))
    assert file_row is not None
    original_id = file_row["id"]

    # Rename file
    renamed_file = scan_dir / "renamed_notes.txt"
    original_file.rename(renamed_file)

    # Rescan
    indexer.start_indexing(custom_directories=[str(scan_dir)], background=False)

    # File should have its path updated, retaining its database identity
    updated_row = db.get_file_by_path(str(renamed_file.resolve()))
    assert updated_row is not None
    assert updated_row["id"] == original_id
    assert db.get_file_by_path(str(original_file.resolve())) is None
