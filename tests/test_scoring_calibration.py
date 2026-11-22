import pytest
from backend.search.engine import calibrate_text_score, calibrate_clip_score, get_search_engine
from backend.storage.db import get_db
from backend.indexing.indexer import get_indexer


def test_calibration_mathematical_properties():
    # 1. Monotonicity checks
    text_inputs = [0.10, 0.25, 0.40, 0.55, 0.70, 0.85]
    text_outputs = [calibrate_text_score(x) for x in text_inputs]
    assert text_outputs == sorted(text_outputs)
    assert all(0.0 <= y <= 1.0 for y in text_outputs)

    # 2. CLIP monotonicity checks
    clip_inputs = [0.15, 0.20, 0.24, 0.28, 0.32, 0.38]
    clip_outputs = [calibrate_clip_score(x) for x in clip_inputs]
    assert clip_outputs == sorted(clip_outputs)
    assert all(0.0 <= y <= 1.0 for y in clip_outputs)

    # 3. 70% rule boundary alignment
    # Positive CLIP similarity (~0.29 - 0.34) must land >= 0.70
    assert calibrate_clip_score(0.29) >= 0.70
    assert calibrate_clip_score(0.33) >= 0.80

    # Negative CLIP similarity (<= 0.23) must land < 0.50
    assert calibrate_clip_score(0.20) < 0.50
    assert calibrate_clip_score(0.23) < 0.50


def test_search_threshold_and_hidden_count(tmp_path):
    # Create two test files: one highly matching, one weakly matching
    d = tmp_path / "docs"
    d.mkdir()

    strong_file = d / "strong_kubernetes.txt"
    strong_file.write_text("Docker containers and Kubernetes orchestration clusters with pods and services.", encoding="utf-8")

    weak_file = d / "weak_unrelated.txt"
    weak_file.write_text("A simple recipe for chocolate cake with flour and sugar.", encoding="utf-8")

    indexer = get_indexer()
    search_engine = get_search_engine()
    indexer.start_indexing(custom_directories=[str(d)], background=False)

    # Search with default 70% threshold (min_score=None uses config.min_relevance 0.70)
    res_default = search_engine.search("Kubernetes clusters and docker containers")
    # Strong file should be returned
    assert any("strong_kubernetes" in item.file_name for item in res_default.results)
    # Weak file should NOT be in results
    assert not any("weak_unrelated" in item.file_name for item in res_default.results)

    # Search with min_score=0.0 to reveal weaker matches
    res_all = search_engine.search("Kubernetes clusters and docker containers", min_score=0.0)
    assert len(res_all.results) >= len(res_default.results)
