import os
import sys
import tempfile
from pathlib import Path
from PIL import Image, ImageDraw

PROJECT_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT))

def run_acceptance_demo():
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        data_dir = tmp_path / "data"
        scan_dir = tmp_path / "scan_root"
        data_dir.mkdir()
        scan_dir.mkdir()

        os.environ["LENS_DATA_DIR"] = str(data_dir)
        os.environ["LENS_TEST_MODE"] = "1"

        from backend.storage.db import reset_db, get_db
        from backend.storage.vector_store import reset_vector_store, get_vector_store, get_visual_vector_store
        from backend.indexing.indexer import reset_indexer, get_indexer
        from backend.search.engine import get_search_engine

        reset_db()
        reset_vector_store()
        reset_indexer()

        # Create sample files
        # 1. Ship image
        ship = Image.new("RGB", (600, 600), "white")
        d = ImageDraw.Draw(ship)
        d.polygon([(100, 400), (500, 400), (440, 500), (160, 500)], fill="navy")
        d.polygon([(300, 100), (300, 380), (480, 380)], fill="deepskyblue")
        ship.save(str(scan_dir / "ship_sailing.jpg"), "JPEG", quality=95)

        # 2. Red circle image
        circle = Image.new("RGB", (600, 600), "white")
        d = ImageDraw.Draw(circle)
        d.ellipse([100, 100, 500, 500], fill="red")
        circle.save(str(scan_dir / "red_circle.jpg"), "JPEG", quality=95)

        # 3. Docker Kubernetes document
        k8s_content = "Docker containerization and Kubernetes orchestration managing pods, services, and deployments."
        (scan_dir / "docker_kubernetes_guide.txt").write_text(k8s_content, encoding="utf-8")
        # Duplicate copy
        (scan_dir / "docker_k8s_duplicate.txt").write_text(k8s_content, encoding="utf-8")

        # 4. Decision trees document
        (scan_dir / "decision_trees.md").write_text("Decision tree algorithms, random forests, and gradient boosting trees.", encoding="utf-8")

        print("--- Indexing Sample Set ---")
        indexer = get_indexer()
        status = indexer.start_indexing(custom_directories=[str(scan_dir)], background=False)
        print(f"Indexing completed: {status['indexed_files']} indexed, {status['failed_files']} failed.")

        search_engine = get_search_engine()

        queries = [
            "image of a ship",
            "a red circle",
            "find me the file about docker and kubernetes"
        ]

        print("\n--- Search Evaluation with Calibrated Scores ---")
        for q in queries:
            print(f"\nQuery: '{q}'")
            res = search_engine.search(q, min_score=0.0)
            print(f"Total matching: {res.total_results} (hidden below 70%: {res.hidden_count})")
            for idx, item in enumerate(res.results[:3], start=1):
                dups = f" [Also at: {item.also_found_at}]" if item.also_found_at else ""
                print(f"  #{idx} [{item.result_type.upper()}] {item.file_name} -> {item.relevance_score * 100:.1f}% ({item.primary_snippet[:50]}...){dups}")

if __name__ == "__main__":
    run_acceptance_demo()
