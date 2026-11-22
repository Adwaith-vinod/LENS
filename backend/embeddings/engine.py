import logging
import re
import threading
from typing import List, Union, Optional
import numpy as np

logger = logging.getLogger(__name__)

_model_lock = threading.Lock()
_text_model_instance = None
_visual_model_instance = None
_clip_available = None


def normalize_vectors(vectors: np.ndarray) -> np.ndarray:
    """Normalize vectors to unit length for exact cosine similarity with inner product."""
    if len(vectors.shape) == 1:
        vectors = vectors.reshape(1, -1)
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return (vectors / norms).astype("float32")


def extract_image_query_subject(query: str) -> str:
    """
    Extract the visual subject from natural language image search queries.
    E.g. 'image of a ship' -> 'ship'
         'find a picture showing a red circle' -> 'red circle'
         'photo of a green plant' -> 'green plant'
    """
    q = query.strip()
    # Strip common conversational prefixes
    q = re.sub(r'^(?:find\s+(?:me\s+)?(?:a\s+|an\s+|the\s+)?|search\s+for\s+|show\s+(?:me\s+)?)', '', q, flags=re.IGNORECASE).strip()
    # Strip image keywords
    q = re.sub(r'^(?:image|photo|photograph|picture|pic|drawing|screenshot|diagram)\s+(?:of|showing|with|depicting|having)?\s*', '', q, flags=re.IGNORECASE).strip()
    q = re.sub(r'\s+(?:image|photo|picture|pic)$', '', q, flags=re.IGNORECASE).strip()
    # Remove leading articles
    q = re.sub(r'^(?:a|an|the)\s+', '', q, flags=re.IGNORECASE).strip()
    return q or query.strip()


class EmbeddingEngine:
    """
    Singleton Embedding Engine for LENS.
    Reuses models across all indexing and search operations.
    """
    _instance = None

    def __new__(cls, *args, **kwargs):
        if not cls._instance:
            with _model_lock:
                if not cls._instance:
                    cls._instance = super(EmbeddingEngine, cls).__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    def __init__(self, model_name: str = "all-MiniLM-L6-v2"):
        if getattr(self, "_initialized", False):
            return
        self.model_name = model_name
        self._text_model = None
        self._initialized = True

    @property
    def text_model(self):
        if self._text_model is None:
            with _model_lock:
                if self._text_model is None:
                    from sentence_transformers import SentenceTransformer
                    logger.info(f"Loading SentenceTransformer: {self.model_name}")
                    self._text_model = SentenceTransformer(self.model_name)
        return self._text_model

    def encode_texts(self, texts: List[str], batch_size: int = 64) -> np.ndarray:
        """
        Encode a list of text strings into normalized 384-dimensional embeddings.
        """
        if not texts:
            return np.empty((0, 384), dtype="float32")

        cleaned = [t if t.strip() else "empty document" for t in texts]
        embeddings = self.text_model.encode(
            cleaned,
            batch_size=batch_size,
            show_progress_bar=False,
            convert_to_numpy=True
        )
        return normalize_vectors(np.array(embeddings, dtype="float32"))

    def encode_query(self, query: str) -> np.ndarray:
        """
        Encode a single search query into a normalized 1D or 2D vector.
        """
        if not query.strip():
            query = "empty"
        emb = self.text_model.encode([query], show_progress_bar=False, convert_to_numpy=True)
        return normalize_vectors(np.array(emb, dtype="float32"))

    def get_clip_model(self):
        """Get or lazily load the CLIP model."""
        global _clip_available, _visual_model_instance
        if _clip_available is False:
            return None
        if _visual_model_instance is None:
            with _model_lock:
                if _visual_model_instance is None and _clip_available is not False:
                    try:
                        from sentence_transformers import SentenceTransformer
                        logger.info("Initializing visual CLIP model: clip-ViT-B-32")
                        _visual_model_instance = SentenceTransformer("clip-ViT-B-32")
                        _clip_available = True
                    except Exception as clip_err:
                        logger.warning(f"CLIP model could not be loaded: {clip_err}")
                        _clip_available = False
                        return None
        return _visual_model_instance

    def encode_image(self, image_path: str) -> Optional[np.ndarray]:
        """
        Encode an image into a normalized 512-dimensional CLIP embedding.
        Returns None if image cannot be processed or CLIP is unavailable.
        """
        clip_model = self.get_clip_model()
        if clip_model is None:
            return None
        try:
            from PIL import Image
            with Image.open(image_path) as raw_img:
                img = raw_img.convert("RGB")
                emb = clip_model.encode(img, show_progress_bar=False, convert_to_numpy=True)
                return normalize_vectors(np.array(emb, dtype="float32"))
        except Exception as e:
            logger.warning(f"Failed to encode image {image_path}: {e}")
            return None

    def encode_clip_text(self, query: str, extract_subject: bool = True) -> Optional[np.ndarray]:
        """
        Encode a text search query using CLIP text encoder with prompt ensembling.
        Returns normalized 512-dimensional vector or None if CLIP is unavailable.
        """
        clip_model = self.get_clip_model()
        if clip_model is None:
            return None
        try:
            subject = extract_image_query_subject(query) if extract_subject else query.strip()
            if not subject:
                subject = query.strip() or "image"

            # Ensembled prompt templates for higher zero-shot retrieval accuracy
            prompts = [
                subject,
                f"a photo of {subject}",
                f"a picture of {subject}",
                f"an image showing {subject}"
            ]
            embs = clip_model.encode(prompts, show_progress_bar=False, convert_to_numpy=True)
            norm_embs = normalize_vectors(np.array(embs, dtype="float32"))
            avg_emb = np.mean(norm_embs, axis=0, keepdims=True)
            return normalize_vectors(avg_emb)
        except Exception as e:
            logger.warning(f"Failed to encode CLIP text query '{query}': {e}")
            return None


def get_embedding_engine() -> EmbeddingEngine:
    return EmbeddingEngine()
