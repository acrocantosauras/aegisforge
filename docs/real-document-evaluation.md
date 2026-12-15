# Retrieval evaluation on real documents

Status: measured on 2026-12-16 with `scripts/eval_real_documents.py`. Raw numbers:
[`docs/evaluation/real-documents-gemini.json`](evaluation/real-documents-gemini.json).

## Why this exists

Earlier retrieval numbers (recall 0.98, 32/32 unanswerable declined) came from a small synthetic corpus that the project's own
authors wrote. This run uses documents nobody wrote for this project, to see how much of that holds up.

## Setup

| | |
|---|---|
| Corpus | 7 open-source licence texts that ship inside the Python environment: GPL-3.0, GPL-2.0, LGPL-2.1, LGPL-3.0, MPL-2.0, Apache-2.0 and the PSF licence. 129 KB, 367 chunks of 512 characters (50 overlap). |
| Why licences | Real, independently written, public, no download needed. They are hard on purpose: GPL, LGPL, MPL and Apache repeat each other's wording on patents, warranty and termination. |
| Questions | 40 answerable (20 in the document's own words, 20 in plain-language paraphrase) and 22 unanswerable (18 off-topic, 4 near-miss such as "What fine in dollars is charged for violating the license?"). |
| Ground truth | Each answerable question names the gold document(s) and an evidence phrase. A returned chunk is a hit only if it comes from a gold document and contains the phrase. Every phrase is checked against the real text, and must fit inside one chunk, before the run starts (3 of my first guesses were wrong and were caught this way). |
| Embeddings | Gemini `gemini-embedding-001`, 384 dimensions (free tier). |
| Gate | The shipped Gemini settings: vector score 0.7, term coverage 0.8, 3 matched terms. These were calibrated on the synthetic corpus, not on this one. |
| Retrieval | top-5, `vector` (semantic) and `hybrid` (semantic + lexical, deterministic rerank). |

## Results (top-5)

| Configuration | Recall@1 | Recall@3 | Recall@5 (95% CI) | MRR | Answerable wrongly declined | Unanswerable declined | Near-misses declined |
|---|---|---|---|---|---|---|---|
| vector, no gate | 0.43 | 0.68 | 0.80 (0.68 to 0.93) | 0.57 | 0/40 | 0/22 | 0/4 |
| hybrid, no gate | 0.45 | 0.63 | 0.73 (0.60 to 0.85) | 0.55 | 0/40 | 0/22 | 0/4 |
| **vector, gate** | 0.43 | 0.65 | **0.75** (0.63 to 0.88) | 0.56 | 1/40 | **22/22** | **4/4** |
| **hybrid, gate** | 0.50 | 0.68 | **0.75** (0.63 to 0.88) | 0.59 | 1/40 | **22/22** | **4/4** |

For comparison, the built-in hash embedding (no network) reaches recall@5 of 0.55 (vector) and 0.73 (hybrid) without the gate.

## What this says

1. **The gate does its main job on real text.** With the shipped settings, all 22 unanswerable questions, including the 4 near-misses, return nothing. Without it, none are declined: similarity search always returns something.
2. **Recall is much lower than the synthetic 0.98.** About three in four answerable questions have the evidence in the top 5, and only 43% to 50% have it at rank 1. The synthetic number should not be quoted as the real-world expectation.
3. **Paraphrase hurts hybrid more than vector.** With the gate, vector recall@5 is 0.75 on both direct and paraphrased questions, while hybrid is 0.85 direct and 0.65 paraphrase.
4. **Some misses are retrieval, some are a close call.** For "Does the Apache license come with any warranty?" the top hit is Apache Section 9 ("Accepting Warranty or Additional Liability"), not the Section 7 disclaimer. A "lenient" score that accepts the evidence phrase in any returned chunk of any document is almost the same (0.75 vector, 0.83 hybrid), so strict ground truth is not the main cause.
5. **The shipped gate sits on a knife edge on this text.** Scores for the best passages cluster between 0.70 and 0.72, right at the 0.7 threshold.

### Gate sensitivity (same embeddings, vector retrieval)

| Gate (vector / coverage / terms) | Recall@5 | Answerable wrongly declined | Unanswerable declined | Near-misses declined |
|---|---|---|---|---|
| 0.60 / 0.8 / 3 | 0.80 | 0/40 | 9/22 | 0/4 |
| 0.65 / 0.8 / 3 | 0.78 | 0/40 | 19/22 | 3/4 |
| **0.70 / 0.8 / 3 (shipped)** | 0.75 | 1/40 | 22/22 | 4/4 |
| 0.75 / 0.8 / 3 | 0.55 | 15/40 | 22/22 | 4/4 |
| 0.70 / 0.5 / 3 | 0.78 | 0/40 | 22/22 | 4/4 |

A small move in either direction costs something real: 0.65 lets 3 unanswerable questions through, 0.75 wrongly declines 15 of 40 answerable ones.
The last row (lower term coverage) looks better on this corpus, but it was found by looking at these same questions, so it is a **hint to test on held-out data, not a recommendation**. The shipped defaults are unchanged.

## Limits

- 7 documents and 62 questions. The confidence interval on recall@5 is about 0.25 wide.
- The questions were written by the project author, not by independent people.
- One embedding model (Gemini free tier). OpenAI models were not tested.
- Gate thresholds come from a different corpus, so this is also a test of how well they transfer. They transferred acceptably for declining, less well for recall.
- Retrieval only. It does not test the model-written answer.
- Legal prose is only one kind of text. Policies, support tickets, and technical docs may behave differently.

## Reproduce

```powershell
# optional: write the exact documents to a folder so the run can be repeated on another machine
python scripts/eval_real_documents.py --dump-docs real_docs --output unused.json

# no network, hash embeddings (smoke test of the ground truth)
$env:EMBEDDING_PROVIDER="deterministic"
python scripts/eval_real_documents.py --docs-dir real_docs --output out.json

# real embeddings (any OpenAI-compatible endpoint), cached so a re-run costs nothing
$env:EMBEDDING_PROVIDER="openai"; $env:EMBEDDING_API_KEY="..."; $env:EMBEDDING_MODEL="gemini-embedding-001"
$env:EMBEDDING_BASE_URL="https://generativelanguage.googleapis.com/v1beta/openai"
python scripts/eval_real_documents.py --docs-dir real_docs --cache emb_cache.json --output out.json
```

Document fingerprints (first 16 hex characters of SHA-256 of the UTF-8 text): gpl3 `1e4d0c2eb111b851`, gpl2 `8177f97513213526`,
lgpl21 `bfadf1e499859cd2`, lgpl3 `e3a994d82e644b03`, mpl2 `fab3dd6bdab226f1`, apache2 `cb5e8e7e5f4a3988`, psf `3b2f81fe21d181c4`.
