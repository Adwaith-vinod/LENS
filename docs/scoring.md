# LENS Relevance Scoring & Calibration (The 70% Rule)

## 1. Overview
In LENS, retrieval similarity is computed across two distinct vector spaces and a sparse lexical index:
1. **Dense Text Search**: 384-dimensional vectors from `all-MiniLM-L6-v2`.
2. **Dense Visual Search**: 512-dimensional vectors from `clip-ViT-B-32`.
3. **Sparse Lexical Search**: BM25 ranking via SQLite FTS5.

Raw cosine similarities and raw BM25 scores do **not** represent human-interpretable percentages. For example, in MiniLM, a strong text match often tops out at cosine similarity ~0.55–0.70. In CLIP text-to-image matching, valid pairs typically land around cosine 0.28–0.35, while irrelevant pairs hover around 0.20–0.24.

If raw similarity scores were treated directly as percentages, genuine positive matches would appear to score "30%" or "55%", and a naive filter requiring $\ge 70\%$ would hide almost all correct files.

---

## 2. Empirical Score Distributions

Based on real-world measurements on the LENS evaluation suite:

| Modality / Query Type | Positive Match (Cosine) | Negative Match (Cosine) | Calibrated Score Range |
| :--- | :--- | :--- | :--- |
| **MiniLM Text (Dense)** | 0.55 – 0.70 | 0.05 – 0.32 | 70% – 95% (Positives) / <50% (Negatives) |
| **CLIP Image (Visual)** | 0.28 – 0.36 | 0.18 – 0.23 | 70% – 98% (Positives) / <48% (Negatives) |
| **FTS5 (BM25 RRF)** | Rank 1–5 | Unranked | Boosts hybrid score proportionally |

---

## 3. Calibration Functions

### A. CLIP Text-to-Image Calibration
`calibrate_clip_score(cos_sim)` applies a monotonic piecewise mapping:
- $\text{cos} \le 0.18 \implies \text{score} = \max(0.0, \text{cos} \times 1.5) \quad (<0.27)$
- $0.18 < \text{cos} \le 0.24 \implies \text{score} \in [0.27, 0.48]$ (irrelevant negatives remain below 50%)
- $0.24 < \text{cos} \le 0.32 \implies \text{score} \in [0.48, 0.82]$ (true visual matches land above 70%)
- $\text{cos} > 0.32 \implies \text{score} \in [0.82, 1.00]$ (highest-confidence visual matches)

### B. Hybrid Text Retrieval Calibration
`calibrate_text_score(raw_score)` fuses dense cosine, FTS5 reciprocal rank fusion ($k=60$), multi-chunk support, and filename signals into $[0, 1]$:
- High-confidence content matches (raw $\ge 0.55$) map to $\ge 0.70$ (Strong Match).
- Borderline or single-word keyword hits map to $0.48 - 0.65$.
- Irrelevant content falls below $0.40$.

---

## 4. The 70% Rule & Hidden Count

LENS enforces `config.min_relevance` (default **0.70**):
- By default, `/api/search` returns **only** results with calibrated relevance $\ge 70\%$.
- Sub-threshold matches are not discarded permanently; they are tallied in `hidden_count`.
- In the user interface:
  - If results satisfy $\ge 70\%$, only those high-confidence hits are shown, with a toggle *"Show N weaker matches"* when weaker candidates exist.
  - If no hits satisfy $70\%$, LENS renders a clear informative empty state rather than showing random irrelevant files.
