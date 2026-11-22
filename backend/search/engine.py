import time
import re
import logging
from typing import List, Dict, Any, Optional

from backend.config.settings import config
from backend.embeddings.engine import get_embedding_engine
from backend.storage.db import get_db
from backend.storage.vector_store import get_vector_store, get_visual_vector_store
from backend.search.models import SearchResultItem, MatchingSnippet, SearchResponse

logger = logging.getLogger(__name__)


def calibrate_text_score(score: float) -> float:
    """
    Calibrate hybrid text retrieval score (MiniLM dense + FTS5 RRF + boosts) into [0.0, 1.0].
    Maps high-confidence matches (raw >= 0.55) to >= 0.70 (Strong/Best Match),
    and marginal or unrelated matches (raw < 0.40) to < 0.50.
    """
    if score <= 0.20:
        return max(0.0, score * 1.1)
    elif score <= 0.40:
        # 0.20 -> 0.22, 0.40 -> 0.48
        return 0.22 + (score - 0.20) * ((0.48 - 0.22) / (0.40 - 0.20))
    elif score <= 0.60:
        # 0.40 -> 0.48, 0.60 -> 0.76
        return 0.48 + (score - 0.40) * ((0.76 - 0.48) / (0.60 - 0.40))
    elif score <= 0.80:
        # 0.60 -> 0.76, 0.80 -> 0.92
        return 0.76 + (score - 0.60) * ((0.92 - 0.76) / (0.80 - 0.60))
    else:
        return min(1.0, 0.92 + (score - 0.80) * 0.40)


def calibrate_clip_score(cos_sim: float) -> float:
    """
    Calibrate raw CLIP ViT-B-32 cosine similarity into [0.0, 1.0].
    CLIP text-to-image cosine similarities typically range 0.18 - 0.35:
      cos <= 0.23 -> negative/irrelevant (< 0.50)
      cos ~ 0.25-0.27 -> borderline (~ 0.55 - 0.68)
      cos >= 0.28 -> relevant (>= 0.70)
      cos >= 0.32 -> high relevance (>= 0.80)
    """
    if cos_sim <= 0.18:
        return max(0.0, cos_sim * 1.5)
    elif cos_sim <= 0.24:
        # 0.18 -> 0.27, 0.24 -> 0.48
        return 0.27 + (cos_sim - 0.18) * ((0.48 - 0.27) / (0.24 - 0.18))
    elif cos_sim <= 0.30:
        # 0.24 -> 0.48, 0.30 -> 0.75 (at 0.29 -> 0.705)
        return 0.48 + (cos_sim - 0.24) * ((0.75 - 0.48) / (0.30 - 0.24))
    elif cos_sim <= 0.35:
        # 0.30 -> 0.75, 0.35 -> 0.90
        return 0.75 + (cos_sim - 0.30) * ((0.90 - 0.75) / (0.35 - 0.30))
    else:
        return min(1.0, 0.90 + (cos_sim - 0.35) * 1.5)

# Intent keyword registry mapping to supported categories
INTENT_KEYWORDS = {
    "presentations": [
        "presentation", "presentations", "ppt", "pptx", "slide", "slides",
        "powerpoint", "slide deck", "deck"
    ],
    "spreadsheets": [
        "spreadsheet", "spreadsheets", "excel", "sheet", "sheets", "csv",
        "workbook", "workbooks", "xlsx", "xls"
    ],
    "documents": [
        "document", "documents", "doc", "docx", "pdf", "report", "paper",
        "article", "notes", "txt", "text file"
    ],
    "images": [
        "image", "images", "photo", "photos", "picture", "pictures",
        "png", "jpg", "jpeg", "diagram"
    ]
}


def detect_query_intent(query: str) -> Optional[str]:
    """
    Detect explicit file-type or category intent from the natural language query.
    For example: 'find me the presentation file about docker and kubernetes' -> 'presentations'.
    """
    lower_query = f" {query.lower()} "
    for category, keywords in INTENT_KEYWORDS.items():
        for kw in keywords:
            # Match whole words or phrases
            pattern = r'\b' + re.escape(kw) + r'\b'
            if re.search(pattern, lower_query):
                return category
    return None


def extract_keywords(query: str) -> List[str]:
    """Extract significant keywords from a search query, stripping conversational filler."""
    stopwords = {
        "find", "me", "the", "a", "an", "about", "file", "files", "document",
        "presentation", "spreadsheet", "image", "containing", "where", "i",
        "wrote", "discussing", "details", "information", "with", "for", "in",
        "on", "at", "to", "and", "or", "of", "is", "are", "show", "get"
    }
    words = re.findall(r'[a-zA-Z0-9_\-\.]+', query.lower())
    return [w for w in words if w not in stopwords and len(w) >= 3]


class SearchEngine:
    """
    Unified semantic search engine for LENS.
    Performs vector similarity search across indexed document chunks and ranks matching files
    using content relevance, multi-chunk support, filename signals, and user intent.
    """

    def __init__(self):
        self.db = get_db()
        self.vector_store = get_vector_store()
        self.visual_vector_store = get_visual_vector_store()
        self.embedding_engine = get_embedding_engine()

    def search(
        self,
        query: str,
        category: Optional[str] = None,
        top_k: int = 20,
        min_score: Optional[float] = None
    ) -> SearchResponse:
        start_time = time.perf_counter()
        query = query.strip()
        if not query:
            return SearchResponse(query="", total_results=0, results=[], duration_ms=0.0, hidden_count=0)

        # Detect user intent (e.g. asking for a presentation, spreadsheet, etc.)
        detected_intent = detect_query_intent(query)
        effective_category = category or (detected_intent if category else None)
        query_keywords = extract_keywords(query)
        is_image_intent = (detected_intent == "images" or category == "images")

        all_candidates: List[SearchResultItem] = []

        # --- 1. VISUAL SEARCH (CLIP) ---
        # Search visual index if image intent, or if category is not specified (dual search for ambiguous queries)
        if (is_image_intent or not category) and self.visual_vector_store.ntotal > 0:
            try:
                clip_vec = self.embedding_engine.encode_clip_text(query)
                if clip_vec is not None:
                    v_scores, v_ids = self.visual_vector_store.search(clip_vec, top_k=50)
                    if len(v_scores) > 0 and len(v_scores[0]) > 0:
                        valid_pairs = [(float(s), int(i)) for s, i in zip(v_scores[0], v_ids[0]) if i != -1]
                        emb_ids = [p[1] for p in valid_pairs]
                        img_records = {r["embedding_id"]: r for r in self.db.get_image_embeddings_by_ids(emb_ids)}

                        for raw_cos, emb_id in valid_pairs:
                            rec = img_records.get(emb_id)
                            if not rec:
                                continue
                            if category and rec["category"].lower() != category.lower():
                                continue

                            cal_score = calibrate_clip_score(raw_cos)
                            # Intent boost for images if user specifically asked for image/photo
                            if is_image_intent and cal_score >= 0.50:
                                cal_score = min(1.0, cal_score + 0.08)

                            w = rec.get("width", 0)
                            h = rec.get("height", 0)
                            fmt = (rec.get("format") or rec.get("extension", "")).replace(".", "").upper()

                            all_candidates.append(SearchResultItem(
                                file_id=rec["file_id"],
                                file_name=rec["file_name"],
                                file_path=rec["file_path"],
                                extension=rec["extension"],
                                category=rec["category"],
                                file_size_bytes=rec["file_size_bytes"],
                                modified_at=rec["modified_at"],
                                relevance_score=round(cal_score, 4),
                                primary_snippet=f"Visual image match ({w}x{h} {fmt})",
                                primary_source="Image",
                                matching_snippets=[],
                                preview_url=f"/api/files/{rec['file_id']}/preview",
                                result_type="image",
                                thumbnail_url=f"/api/files/{rec['file_id']}/thumbnail"
                            ))
            except Exception as e:
                logger.warning(f"Error during visual search: {e}")

        # --- 2. TEXT SEARCH (Hybrid Dense + Sparse) ---
        # Search text index if not strictly image category or if no visual candidates
        if category != "images" or not all_candidates:
            query_vector = self.embedding_engine.encode_query(query)
            dense_scores_raw, dense_ids_raw = self.vector_store.search(query_vector, top_k=50)

            dense_ranks: Dict[int, int] = {}
            dense_scores: Dict[int, float] = {}
            if len(dense_scores_raw) > 0 and len(dense_scores_raw[0]) > 0:
                for rank_idx, (score, chunk_id) in enumerate(zip(dense_scores_raw[0], dense_ids_raw[0]), start=1):
                    if chunk_id != -1:
                        cid = int(chunk_id)
                        dense_ranks[cid] = rank_idx
                        dense_scores[cid] = float(score)

            # Retrieve Sparse Candidates from SQLite FTS5 (top 50)
            fts_matches = self.db.search_fts(query, limit=50)
            sparse_ranks: Dict[int, int] = {}
            for rank_idx, match in enumerate(fts_matches, start=1):
                sparse_ranks[match["chunk_id"]] = rank_idx

            # Reciprocal Rank Fusion (k=60)
            candidate_ids = set(dense_ranks.keys()) | set(sparse_ranks.keys())
            if candidate_ids:
                score_map: Dict[int, float] = {}
                max_rrf = 2.0 / 61.0
                for cid in candidate_ids:
                    rrf = 0.0
                    if cid in dense_ranks:
                        rrf += 1.0 / (60.0 + dense_ranks[cid])
                    if cid in sparse_ranks:
                        rrf += 1.0 / (60.0 + sparse_ranks[cid])

                    rrf_norm = min(rrf / max_rrf, 1.0)
                    if cid in dense_scores:
                        dense_cos = max(dense_scores[cid], 0.0)
                        fused = 0.65 * dense_cos + 0.35 * rrf_norm
                    else:
                        fused = 0.45 * rrf_norm + 0.20

                    score_map[cid] = round(fused, 4)

                # Retrieve chunk data from database
                chunk_records = self.db.get_chunks_by_ids(list(candidate_ids))

                # Group chunks by file_path
                files_map: Dict[str, Dict[str, Any]] = {}
                for chunk in chunk_records:
                    f_path = chunk["file_path"]
                    cid = chunk["id"]
                    c_score = score_map.get(cid, 0.0)

                    # Strict category filter if user clicked a specific category tab
                    if category and chunk["category"].lower() != category.lower():
                        continue

                    if f_path not in files_map:
                        files_map[f_path] = {
                            "file_id": chunk["file_id"],
                            "file_name": chunk["file_name"],
                            "file_path": f_path,
                            "extension": chunk["extension"],
                            "category": chunk["category"],
                            "file_size_bytes": chunk["file_size_bytes"],
                            "modified_at": chunk["modified_at"],
                            "chunks": []
                        }

                    files_map[f_path]["chunks"].append({
                        "chunk_id": chunk["id"],
                        "unit_type": chunk["unit_type"],
                        "unit_number": chunk["unit_number"],
                        "source_info": chunk["source_info"] or f"{chunk['unit_type']} {chunk['unit_number']}",
                        "text": chunk["chunk_text"],
                        "score": c_score
                    })

                for f_path, f_data in files_map.items():
                    chunks = sorted(f_data["chunks"], key=lambda c: c["score"], reverse=True)
                    if not chunks:
                        continue

                    best_chunk = chunks[0]
                    base_score = best_chunk["score"]

                    # Multi-chunk contextual boost (up to +0.06)
                    multi_chunk_boost = min(len(chunks) - 1, 3) * 0.02

                    # Filename keyword match bonus (up to +0.08)
                    f_name_lower = f_data["file_name"].lower()
                    keyword_matches = sum(1 for kw in query_keywords if kw in f_name_lower)
                    filename_boost = min(keyword_matches * 0.04, 0.08)

                    # Intent category alignment boost
                    intent_boost = 0.0
                    if detected_intent and f_data["category"].lower() == detected_intent.lower() and base_score >= 0.25:
                        intent_boost = 0.12

                    raw_final = min(base_score + multi_chunk_boost + filename_boost + intent_boost, 1.0)
                    cal_score = calibrate_text_score(raw_final)

                    matching_snippets = [
                        MatchingSnippet(
                            chunk_id=c["chunk_id"],
                            unit_type=c["unit_type"],
                            unit_number=c["unit_number"],
                            source_info=c["source_info"],
                            text_snippet=c["text"][:300] + ("..." if len(c["text"]) > 300 else ""),
                            score=round(c["score"], 4)
                        )
                        for c in chunks[:3]
                    ]

                    all_candidates.append(SearchResultItem(
                        file_id=f_data["file_id"],
                        file_name=f_data["file_name"],
                        file_path=f_data["file_path"],
                        extension=f_data["extension"],
                        category=f_data["category"],
                        file_size_bytes=f_data["file_size_bytes"],
                        modified_at=f_data["modified_at"],
                        relevance_score=round(cal_score, 4),
                        primary_snippet=best_chunk["text"][:350] + ("..." if len(best_chunk["text"]) > 350 else ""),
                        primary_source=best_chunk["source_info"],
                        matching_snippets=matching_snippets,
                        preview_url=f"/api/files/{f_data['file_id']}/preview",
                        result_type="text"
                    ))

        # --- 3. DEDUPLICATION BY CONTENT HASH (D2) ---
        grouped_results: Dict[str, SearchResultItem] = {}
        for item in all_candidates:
            f_rec = self.db.get_file_by_id(item.file_id)
            c_hash = f_rec.get("content_hash") if f_rec else None
            group_key = f"hash_{c_hash}" if c_hash else f"path_{item.file_path}"

            if group_key not in grouped_results:
                if c_hash:
                    dup_locs = self.db.get_duplicate_locations_by_hash(c_hash)
                    item.also_found_at = [p for p in dup_locs if p != item.file_path]
                grouped_results[group_key] = item
            else:
                existing_item = grouped_results[group_key]
                if item.file_path not in existing_item.also_found_at and item.file_path != existing_item.file_path:
                    existing_item.also_found_at.append(item.file_path)
                if item.relevance_score > existing_item.relevance_score:
                    existing_item.relevance_score = item.relevance_score

        deduped = list(grouped_results.values())
        deduped.sort(key=lambda x: x.relevance_score, reverse=True)

        # --- 4. CALIBRATED THRESHOLDING AND HIDDEN COUNT (C4) ---
        target_min = min_score if min_score is not None else getattr(config, "min_relevance", 0.70)
        visible_results = [r for r in deduped if r.relevance_score >= target_min]
        hidden_count = len(deduped) - len(visible_results)

        final_results = visible_results[:top_k]
        duration = (time.perf_counter() - start_time) * 1000

        return SearchResponse(
            query=query,
            total_results=len(final_results),
            results=final_results,
            duration_ms=round(duration, 2),
            hidden_count=hidden_count
        )

    def search_diagnostics(self, query: str, category: Optional[str] = None) -> Dict[str, Any]:
        """
        Step 9 Diagnostic Mode: Provides full retrieval pipeline diagnostics for debugging.
        """
        start_time = time.perf_counter()
        detected_intent = detect_query_intent(query)
        keywords = extract_keywords(query)
        stats = self.db.get_statistics()

        query_vector = self.embedding_engine.encode_query(query)
        scores, ids = self.vector_store.search(query_vector, top_k=150)
        raw_candidates_count = len(scores[0]) if len(scores) > 0 else 0

        search_res = self.search(query=query, category=category, top_k=20)
        duration = (time.perf_counter() - start_time) * 1000

        return {
            "query": query,
            "detected_intent": detected_intent,
            "extracted_keywords": keywords,
            "total_indexed_files": stats["total_files"],
            "total_indexed_chunks": stats["total_chunks"],
            "files_by_category": stats.get("categories", {}),
            "faiss_candidates_retrieved": raw_candidates_count,
            "final_results_count": search_res.total_results,
            "top_matching_files": [
                {
                    "rank": idx + 1,
                    "file_name": r.file_name,
                    "category": r.category,
                    "relevance_score": r.relevance_score,
                    "primary_source": r.primary_source,
                    "file_path": r.file_path
                }
                for idx, r in enumerate(search_res.results[:10])
            ],
            "duration_ms": round(duration, 2)
        }


_search_engine_instance = None


def get_search_engine() -> SearchEngine:
    global _search_engine_instance
    if _search_engine_instance is None:
        _search_engine_instance = SearchEngine()
    return _search_engine_instance


def reset_search_engine():
    global _search_engine_instance
    _search_engine_instance = None
