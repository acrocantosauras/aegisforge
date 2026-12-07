"""Calibrate the answerability gate on the CALIBRATION dataset (never the evaluation set).

    python scripts/calibrate_retrieval.py [--provider deterministic] [--output out.json]

Grid-searches (min_vector_score, min_term_coverage, min_matched_terms) for the
vector strategy and reports, per configuration, answerable recall@k (any gold chunk
returned) and no-answer accuracy (nothing returned).  Selection rule, fixed before
looking at results: maximise balanced accuracy = mean(answerable recall, no-answer
accuracy); ties are broken toward the MORE conservative configuration (higher vector
threshold, then higher coverage, then more matched terms).

Run it again with your real embedding provider to obtain thresholds valid for that
model: the shipped defaults are calibrated for the DETERMINISTIC provider only.
"""
from __future__ import annotations

import argparse
import itertools
import json
import os
import sys

sys.path.insert(0, ".")

from aegisforge.domain.models import RetrievalQuery
from aegisforge.rag.embeddings import get_embedding_provider
from aegisforge.rag.relevance import AnswerabilityPolicy
from aegisforge.rag.retrieval import RetrievalService
from aegisforge.rag.vector_store import InMemoryVectorStore, VectorStoreEntry
from tests.eval.calibration_dataset import chunks, queries

TOP_K = 5


def build(provider) -> InMemoryVectorStore:
    store = InMemoryVectorStore()
    for c in chunks():
        store.add(
            [VectorStoreEntry(id=c.chunk_id, content=c.text, embedding=provider.embed_text(c.text),
                              metadata={"document_id": c.doc_id, "source": f"{c.doc_id}.md", "organization_id": c.org})],
            organization_id=c.org,
        )
    return store


def evaluate(service_factory, qs) -> dict:
    answerable = hit = no_answer = clean = 0
    for q in qs:
        ids = [r.chunk_id for r in service_factory().retrieve(
            RetrievalQuery(query=q.text, organization_id=q.org, top_k=TOP_K, similarity_threshold=0.0))]
        if q.gold:
            answerable += 1
            hit += 1 if set(ids) & set(q.gold) else 0
        else:
            no_answer += 1
            clean += 1 if not ids else 0
    recall = hit / answerable if answerable else 0.0
    na_acc = clean / no_answer if no_answer else 0.0
    return {"answerable_recall": round(recall, 4), "no_answer_accuracy": round(na_acc, 4),
            "balanced_accuracy": round((recall + na_acc) / 2, 4)}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--provider", default="deterministic")
    ap.add_argument("--output")
    args = ap.parse_args()
    provider = get_embedding_provider(args.provider, api_key=os.environ.get("EMBEDDING_API_KEY", ""), dimension=384)
    store = build(provider)
    qs = queries()

    baseline = evaluate(lambda: RetrievalService(provider, store), qs)  # legacy behaviour, threshold 0.0
    rows = []
    for vs, cov, m in itertools.product(
        [round(0.30 + 0.05 * i, 2) for i in range(14)], [0.3, 0.4, 0.5, 0.6, 0.7, 0.8], [1, 2, 3]
    ):
        pol = AnswerabilityPolicy(min_vector_score=vs, min_term_coverage=cov, min_matched_terms=m)
        rows.append({"min_vector_score": vs, "min_term_coverage": cov, "min_matched_terms": m,
                     **evaluate(lambda pol=pol: RetrievalService(provider, store, policy=pol), qs)})
    rows.sort(key=lambda r: (-r["balanced_accuracy"], -r["min_vector_score"], -r["min_term_coverage"], -r["min_matched_terms"]))
    best = rows[0]
    out = {"provider": args.provider, "calibration_queries": len(qs),
           "baseline_no_gate": baseline, "chosen": best, "top10": rows[:10]}
    print(json.dumps(out, indent=2))
    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            json.dump(out, fh, indent=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
