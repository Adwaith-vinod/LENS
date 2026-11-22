import os
import pytest
from pathlib import Path
from PIL import Image, ImageDraw
from fastapi.testclient import TestClient

from backend.config.settings import config
from backend.discovery.file_filters import is_eligible_image, is_supported_file
from backend.storage.db import get_db
from backend.indexing.indexer import get_indexer
from backend.search.engine import get_search_engine
from backend.api.app import app


@pytest.fixture
def sample_images_dir(tmp_path):
    img_dir = tmp_path / "images"
    img_dir.mkdir()

    # 1. Red circle image (>128px, >10KB)
    red_circle = Image.new("RGB", (600, 600), color="white")
    d1 = ImageDraw.Draw(red_circle)
    for i in range(10):
        d1.line([(i * 60, 0), (600, i * 60)], fill=(240, 240, 240), width=2)
    d1.ellipse([100, 100, 500, 500], fill="red", outline="darkred", width=4)
    red_path = img_dir / "red_circle.jpg"
    red_circle.save(str(red_path), "JPEG", quality=95)

    # 2. Blue boat / ship silhouette image (>128px, >10KB)
    ship_img = Image.new("RGB", (600, 600), color="white")
    d2 = ImageDraw.Draw(ship_img)
    for i in range(10):
        d2.line([(0, i * 60), (i * 60, 600)], fill=(240, 240, 240), width=2)
    d2.polygon([(100, 400), (500, 400), (440, 500), (160, 500)], fill="blue", outline="darkblue")
    d2.polygon([(300, 120), (300, 380), (460, 380)], fill="deepskyblue", outline="navy")
    ship_path = img_dir / "blue_ship.jpg"
    ship_img.save(str(ship_path), "JPEG", quality=95)

    # 3. Tiny icon (<128px or <10KB) - should be skipped
    tiny_icon = Image.new("RGB", (32, 32), color="white")
    tiny_path = img_dir / "tiny_icon.png"
    tiny_icon.save(str(tiny_path), "PNG")

    # 4. Icon in an icons subfolder - should be skipped
    icons_sub = img_dir / "icons"
    icons_sub.mkdir()
    sub_icon = Image.new("RGB", (200, 200), color="yellow")
    sub_icon_path = icons_sub / "star.png"
    sub_icon.save(str(sub_icon_path), "PNG")

    return img_dir


def test_image_eligibility_filters(sample_images_dir):
    red_path = sample_images_dir / "red_circle.jpg"
    tiny_path = sample_images_dir / "tiny_icon.png"
    sub_icon_path = sample_images_dir / "icons" / "star.png"

    # Red circle is large and > 10KB -> eligible
    eligible, reason = is_eligible_image(red_path)
    assert eligible is True, f"Expected red_circle to be eligible, got: {reason}"

    # Tiny icon is 32x32 -> ineligible
    eligible, reason = is_eligible_image(tiny_path)
    assert eligible is False
    assert "small" in reason

    # Icon in icons/ folder -> ineligible
    eligible, reason = is_eligible_image(sub_icon_path)
    assert eligible is False
    assert "icon" in reason or "junk" in reason


def test_visual_indexing_and_search(sample_images_dir):
    try:
        from sentence_transformers import SentenceTransformer
        # Check if CLIP is functional
        clip = SentenceTransformer("clip-ViT-B-32")
    except Exception as e:
        pytest.skip(f"CLIP model unavailable or cannot be loaded in test environment: {e}")

    indexer = get_indexer()
    search_engine = get_search_engine()

    # Index sample images directory
    status = indexer.start_indexing(custom_directories=[str(sample_images_dir)], background=False)
    assert status["status"] == "completed"

    db = get_db()
    stats = db.get_statistics()
    # At least the 2 eligible images should be indexed
    assert stats["total_files"] >= 2
    assert stats["total_images"] >= 2

    # Query specifically for the red circle
    res_circle = search_engine.search("a red circle", min_score=0.0)
    assert len(res_circle.results) > 0
    top_hit = res_circle.results[0]
    assert "red_circle" in top_hit.file_name.lower()
    assert top_hit.result_type == "image"
    assert top_hit.relevance_score >= 0.70

    # Query for the blue ship
    res_ship = search_engine.search("image of a ship", min_score=0.0)
    assert len(res_ship.results) > 0
    top_ship = res_ship.results[0]
    assert "blue_ship" in top_ship.file_name.lower()
    assert top_ship.result_type == "image"
    assert top_ship.relevance_score >= 0.70


def test_thumbnail_endpoint(sample_images_dir):
    client = TestClient(app)
    db = get_db()

    red_path = sample_images_dir / "red_circle.jpg"
    file_id = db.upsert_file(
        file_path=str(red_path.resolve()),
        file_name="red_circle.jpg",
        extension=".jpg",
        category="images",
        file_size_bytes=red_path.stat().st_size,
        modified_at="2026-11-22T00:00:00Z",
        status="indexed"
    )

    # Request thumbnail
    res = client.get(f"/api/files/{file_id}/thumbnail")
    assert res.status_code == 200
    assert res.headers["content-type"] == "image/jpeg"
    assert len(res.content) > 100

    # Unknown file id returns 404
    res_404 = client.get("/api/files/999999/thumbnail")
    assert res_404.status_code == 404
