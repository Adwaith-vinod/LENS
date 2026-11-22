#!/usr/bin/env python3
"""
scripts/repair_index.py — Vector Store Consistency Repair Utility for LENS.

Audits and repairs FAISS vector stores against SQLite chunk and image records:
1. Identifies ghost vector IDs present in FAISS but absent in SQLite.
2. Removes ghost IDs from text and visual indexes.
3. Synchronizes vector store state.
"""

import sys
import logging
from pathlib import Path
import numpy as np

# Ensure project root is in sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from backend.storage.db import get_db
from backend.storage.vector_store import get_vector_store, get_visual_vector_store

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("lens.repair")


def repair_indexes(dry_run: bool = False):
    db = get_db()
    text_vs = get_vector_store()
    vis_vs = get_visual_vector_store()

    stats = db.get_statistics()
    logger.info(f"DB Statistics: {stats['total_files']} files, {stats['total_chunks']} chunks, {stats.get('total_images', 0)} images.")
    logger.info(f"FAISS Text Vectors: {text_vs.ntotal}")
    logger.info(f"FAISS Visual Vectors: {vis_vs.ntotal}")

    # 1. Audit Text Store
    with db.get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id, embedding_id FROM chunks")
        db_chunk_ids = {r["embedding_id"] for r in cursor.fetchall() if r["embedding_id"] is not None}

        cursor.execute("SELECT embedding_id FROM image_embeddings")
        db_img_ids = {r["embedding_id"] for r in cursor.fetchall() if r["embedding_id"] is not None}

    # In faiss IndexIDMap2, we can inspect stored IDs
    text_ghosts = []
    if text_vs.index and text_vs.ntotal > 0:
        try:
            stored_text_ids = set(faiss.vector_to_array(text_vs.index.id_map))
            text_ghosts = list(stored_text_ids - db_chunk_ids)
        except Exception:
            pass

    vis_ghosts = []
    if vis_vs.index and vis_vs.ntotal > 0:
        try:
            stored_vis_ids = set(faiss.vector_to_array(vis_vs.index.id_map))
            vis_ghosts = list(stored_vis_ids - db_img_ids)
        except Exception:
            pass

    logger.info(f"Audit Results:")
    logger.info(f" - Text index ghost vectors: {len(text_ghosts)}")
    logger.info(f" - Visual index ghost vectors: {len(vis_ghosts)}")

    if not dry_run:
        if text_ghosts:
            logger.info(f"Removing {len(text_ghosts)} ghost vectors from text index...")
            text_vs.remove_vectors(text_ghosts)
            text_vs.save()
        if vis_ghosts:
            logger.info(f"Removing {len(vis_ghosts)} ghost vectors from visual index...")
            vis_vs.remove_vectors(vis_ghosts)
            vis_vs.save()
        logger.info("Index repair complete.")
    else:
        logger.info("Dry run finished. No changes written.")


if __name__ == "__main__":
    dry_run = "--dry-run" in sys.argv
    repair_indexes(dry_run=dry_run)
