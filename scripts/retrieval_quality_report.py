"""Deterministic retrieval-quality report (vector vs lexical vs hybrid).

Reuses the curated corpus in ``aegisforge.rag.retrieval_quality`` and the
retrieval helpers from ``tests/test_phase5_1_rag_quality.py``. Uses the
DETERMINISTIC embedding provider and reranker, so the numbers measure the
retrieval pipeline on a small synthetic corpus, NOT real-model semantic quality.

    python scripts/retrieval_quality_report.py
"""
from __future__ import annotations

import json
import sys
import time

sys.path.insert(0, ".")

from aegisforge.rag.hybrid import HybridRetrievalService, get_reranker
from aegisforge.rag.retrieval import RetrievalService
from aegisforge.rag.retrieval_quality import (
    RETRIEVAL_QUALITY_CORPUS,
    build_retrieval_quality_report,
    quality_evidence_corpus,
)
from tests import test_phase5_1_rag_quality as t


def main() -> int:
    corpus = quality_evidence_corpus()
    out: dict[str, object] = {"queries": len(RETRIEVAL_QUALITY_CORPUS), "evidence_chunks": len(corpus)}

    def run(name, fn):
        started = time.perf_counter()
        results = {c.name: fn(c) for c in RETRIEVAL_QUALITY_CORPUS}
        elapsed = time.perf_counter() - started
        rep = build_retrieval_quality_report(RETRIEVAL_QUALITY_CORPUS, results).to_dict()
        rep.pop("case_metrics")
        rep["total_seconds"] = round(elapsed, 3)
        out[name] = rep

    run("vector", lambda c: t._vector_only_retrieve(
        RetrievalService(t._embedding_provider(), t._vector_store_with_evidence(corpus)), c.query, c.organization_id, c.top_k))
    run("lexical", lambda c: t._lexical_only_retrieve(t._vector_store_with_evidence(corpus), c.query, c.organization_id, c.top_k))

    def hybrid(c):
        store = t._vector_store_with_evidence(corpus)
        h = HybridRetrievalService(
            semantic=RetrievalService(t._embedding_provider(), store),
            vector_store=store, reranker=get_reranker("deterministic"), lexical_top_k=10)
        return t._hybrid_retrieve(h, c.query, c.organization_id, c.top_k)

    run("hybrid", hybrid)
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
