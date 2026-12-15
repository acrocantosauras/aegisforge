# AI Evaluation Report (updated 2026-12-05)

## Update (2026-12-15): real-model run with Gemini, PARTIALLY VERIFIED

Run with `gemini-3.5-flash-lite` (chat, planning, critic) and `gemini-embedding-001` (384 dimensions) on the Google free tier, against PostgreSQL + pgvector. It is a small test: one uploaded 3-sentence policy document, 7 questions (4 answerable, 3 not), run 4 times. After the fixes in this change it scored **28/28** (correct fact in a cited answer for every answerable question; an honest "not enough information" for every unanswerable one). Before the last three fixes one run scored 5/7, so output varies.

- Retrieval, held-out synthetic set (76 queries) with real embeddings: answerable recall 0.98 (paraphrase 0.94), 32/32 unanswerable queries declined with the calibrated gate (vector score 0.7, coverage 0.8, 3 terms), no cross-tenant or deleted-document results. The calibration set is small and synthetic.
- Not covered: OpenAI models, multi-document or long documents, tenant isolation under real models, load, the production stack, cost. The answer step sends retrieved passage text to the model provider; on Google's free tier that data may be used to improve their products (`SYNTHESIS_LLM_ENABLED=false` turns the step off).

Everything below this section describes the earlier deterministic-only evaluation.

**Model-quality status (before this update): NOT TESTED.** No LLM provider or real embedding model is configured (`LLM_PROVIDER=deterministic`, `EMBEDDING_PROVIDER=deterministic`), and no credential was supplied or searched for. Nothing here measures real-model planning, answer correctness, groundedness, token use or cost.

**Important context:** the deterministic hash embedding is not only a test fixture; it is the **shipped default** embedding provider, and hybrid retrieval is off by default. The retrieval numbers below therefore describe what the product does out of the box today.

## Root causes found (Mission 4)

1. **Paraphrase recall was 0.0 at the production threshold (0.3).** The default embedding is a hash bag-of-words, so a paraphrase that shares no words with the fact has essentially no similarity. No threshold can fix that; only a semantic embedding model can.
2. **Lexical/hybrid answered 79 to 83% of no-answer queries.** The in-memory lexical scorer had an 18-word stopword list and gave a constant floor of 0.4 to any single shared token, so "what is the company dress code" matched on "is". The hash embedding likewise counts stopwords in its cosine. Raw vector retrieval also always returns top-k, so with about 10 chunks per tenant it returned half the corpus for every query; the raw 0.83 paraphrase recall was largely recall **by chance** (precision 0.18).

## What was implemented

- **Answerability gate** (`src/aegisforge/rag/relevance.py`): a hit is kept only if its vector score passes a calibrated threshold, or it covers the query's content terms (real stopword list, conservative plural/verb stemming; short queries must match all their terms). Applied in `RetrievalService` (vector path) and to lexical hits in hybrid retrieval; wired into the API and worker retrieval services.
- **Calibration kept separate from evaluation.** Thresholds were chosen on `tests/eval/calibration_dataset.py` (2 organizations, 12 facts, 6 distractors, 44 queries, independently authored topics and wording) with a selection rule fixed in advance: maximize balanced accuracy (mean of answerable recall and no-answer accuracy), ties broken toward the more conservative setting. Result for the deterministic provider: `min_vector_score=0.95` (the vector signal is not useful for hash embeddings), `min_term_coverage=0.5`, `min_matched_terms=3`. The evaluation dataset was **not** used to choose or adjust anything. (One disclosure: the stemmer's plural rule was corrected after a unit test exposed a bug; calibration was re-run after that change and selected the same thresholds.)
- **Fail-safe for real models:** thresholds are explicit per provider. For any embedding provider other than `deterministic`, the gate is **disabled with a logged warning** until `RAG_MIN_VECTOR_SCORE` is set from `scripts/calibrate_retrieval.py` run against that model. It never silently applies hash-calibrated thresholds to a semantic model.

## Results on the unchanged evaluation dataset

Dataset: `tests/eval/retrieval_dataset.py` (3 organizations, 30 chunks, 76 queries; relevance criterion written before running). Command: `python scripts/retrieval_eval_v2.py --threshold 0.0` (raw and gated); raw at the old production threshold: `--threshold 0.3 --gate off`. Raw files: `test_output/overnight3/retrieval_eval_v3_gated.json`, `retrieval_eval_v3_raw_thr0.3.json`.

| Strategy | Recall@5 (95% bootstrap CI) | Precision@5 | MRR | nDCG@5 | Exact recall | Paraphrase recall | No-answer accuracy (Wilson 95%, n=24) | Unanswerable accuracy (Wilson 95%, n=32) |
|---|---|---:|---:|---:|---:|---:|---|---|
| vector (raw, thr 0.0) | 0.886 (0.80 to 0.98) | 0.177 | 0.687 | 0.736 | 1.00 | 0.83 | 0.00 (0.00 to 0.14) | 0.00 (0.00 to 0.11) |
| lexical (raw) | 0.659 (0.50 to 0.80) | 0.132 | 0.603 | 0.617 | 1.00 | 0.39 | 0.21 (0.09 to 0.41) | 0.19 (0.09 to 0.35) |
| hybrid (raw) | 0.886 (0.80 to 0.98) | 0.177 | 0.684 | 0.734 | 1.00 | 0.83 | 0.00 (0.00 to 0.14) | 0.00 (0.00 to 0.11) |
| vector (raw, old production thr 0.3) | 0.477 | n/a | n/a | n/a | 1.00 | 0.00 | n/a | 0.69 |
| **vector + gate** | 0.500 (0.36 to 0.64) | 0.100 | 0.500 | 0.500 | 1.00 | 0.00 | **1.00 (0.86 to 1.00)** | **1.00 (0.89 to 1.00)** |
| **lexical + gate** | 0.500 (0.36 to 0.64) | 0.100 | 0.500 | 0.500 | 1.00 | 0.00 | **1.00 (0.86 to 1.00)** | **1.00 (0.89 to 1.00)** |
| **hybrid + gate** | 0.500 (0.36 to 0.64) | 0.100 | 0.500 | 0.500 | 1.00 | 0.00 | **1.00 (0.86 to 1.00)** | **1.00 (0.89 to 1.00)** |

Invariants for **every** strategy and setting: tenant leakage 0, citation validity 100% (every returned id exists in the asking organization's authorized corpus), deleted-document leakage 0. "Unanswerable" covers no-answer queries, cross-tenant questions whose answer exists only in another tenant, and questions about a deleted document. Latency is about 1 ms per query in memory.

What this shows, without overstating it:
- With the gate, the system says "no relevant information" for **every** unanswerable query in the held-out set (32/32), instead of returning arbitrary chunks. Exact-match questions stay fully answerable.
- The price is paraphrase recall: 0.83 (mostly chance) becomes 0.0. With hash embeddings, a reworded question that shares no content words with the document **cannot** be answered by any of the three strategies; that is a limitation of the default embedding, not of the gate.
- Ambiguous questions (the same wording asked by every tenant) reach 0.33 recall under the gate: the conservative stemmer deliberately does not merge derivational forms (for example "rotation"/"rotate"), because a wrong merge would be a false match.
- After gating, vector, lexical and hybrid give identical results on this dataset, so this evaluation **cannot distinguish the strategies**; hybrid's value can only be assessed with a semantic embedding model.
- With 44 answerable and 32 unanswerable queries the intervals are wide; differences of a few points are not meaningful.

## Production recommendation

Keep the gate on. Treat the default deterministic embedding as unsuitable for real users who phrase questions in their own words. Before production use: configure a real embedding model, re-embed documents, run `scripts/calibrate_retrieval.py` against it on a calibration set from your own domain, set `RAG_MIN_VECTOR_SCORE`, then re-run `scripts/retrieval_eval_v2.py` and the model-quality evaluation below.

## Evidence-integrity checks (software behaviour, VERIFIED)

Synthetic sample knowledge is labelled and never served in production (production refuses to start with it enabled); retrieval failures raise typed errors and fail the task instead of reading as "no results" (unit tests plus 10 tests on real PostgreSQL); citations carry `provenance`; tenant and owner filters are enforced in every retrieval path.

## Not measured (NOT TESTED)

Real-model planning quality, agent and tool selection, answer correctness and groundedness, citation accuracy against real documents, retrieval with a real embedding model, latency, tokens and cost per task.
