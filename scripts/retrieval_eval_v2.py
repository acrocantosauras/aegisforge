"""Retrieval evaluation v2 over the controlled multi-tenant dataset.

    python scripts/retrieval_eval_v2.py [--top-k 5] [--threshold 0.0] [--output out.json]

Strategies: vector-only, lexical-only, hybrid (fusion + deterministic rerank).
Embeddings and reranker are the DETERMINISTIC test implementations: results
characterize the pipeline on a small synthetic corpus, NOT a real embedding model
and NOT real enterprise data.  Nothing here is tuned to look good; thresholds are
the defaults unless overridden on the command line and the override is recorded.

Metrics per query kind: recall@k, precision@k, MRR, nDCG@k (binary relevance, as
defined in tests/eval/retrieval_dataset.py) with 95% bootstrap CIs (1000 resamples,
fixed seed), plus pipeline invariants:
  * tenant_leakage       - returned chunks from another organization (must be 0)
  * citation_validity    - returned chunk ids that exist in the authorized corpus
                           with matching document id (must be 100%)
  * deleted_leakage      - chunks of a deleted document still returned (must be 0)
  * no_answer_false_pos  - fraction of no-answer queries that returned anything
"""
from __future__ import annotations

import argparse
import json
import math
import random
import sys
import time
from collections import defaultdict

sys.path.insert(0, ".")

from aegisforge.domain.models import RetrievalQuery
from aegisforge.rag.embeddings import DeterministicEmbeddingProvider
from aegisforge.rag.hybrid import HybridRetrievalService, get_reranker
from aegisforge.rag.relevance import AnswerabilityPolicy
from aegisforge.rag.retrieval import RetrievalService
from aegisforge.rag.vector_store import InMemoryVectorStore, VectorStoreEntry
from tests.eval.retrieval_dataset import chunks, queries


def build_store() -> InMemoryVectorStore:
    provider = DeterministicEmbeddingProvider(dimension=384)
    store = InMemoryVectorStore()
    for c in chunks():
        store.add(
            [VectorStoreEntry(id=c.chunk_id, content=c.text, embedding=provider.embed_text(c.text),
                              metadata={"document_id": c.doc_id, "source": f"{c.doc_id}.md", "organization_id": c.org})],
            organization_id=c.org,
        )
    return store


def strategies(store: InMemoryVectorStore, top_k: int, threshold: float, policy: AnswerabilityPolicy | None = None):
    provider = DeterministicEmbeddingProvider(dimension=384)
    base = RetrievalService(provider, store, policy=policy)
    hybrid = HybridRetrievalService(semantic=base, vector_store=store, reranker=get_reranker("deterministic"), lexical_top_k=10)

    def q(text: str, org: str) -> RetrievalQuery:
        return RetrievalQuery(query=text, organization_id=org, top_k=top_k, similarity_threshold=threshold)

    def vector(text, org):
        return [r.chunk_id for r in base.retrieve(q(text, org))]

    def lexical(text, org):
        hits = store.lexical_search(query=text, top_k=top_k, organization_id=org)
        if policy is not None:
            hits = [h for h in hits if policy.supports_lexical(text, h.content)]
        return [h.id for h in hits]

    def hyb(text, org):
        return [r.chunk_id for r in hybrid.retrieve(q(text, org)).results]

    return {"vector": vector, "lexical": lexical, "hybrid": hyb}


def metrics_for(ranked: list[str], gold: tuple[str, ...], k: int) -> dict[str, float] | None:
    if not gold:
        return None
    ranked = ranked[:k]
    hits = [i for i, cid in enumerate(ranked) if cid in gold]
    recall = len({ranked[i] for i in hits}) / len(gold)
    precision = len(hits) / k
    mrr = 1.0 / (hits[0] + 1) if hits else 0.0
    dcg = sum(1.0 / math.log2(i + 2) for i in hits)
    idcg = sum(1.0 / math.log2(i + 2) for i in range(min(len(gold), k)))
    return {"recall": recall, "precision": precision, "mrr": mrr, "ndcg": dcg / idcg if idcg else 0.0}


def bootstrap_ci(values: list[float], n: int = 1000, seed: int = 7) -> list[float]:
    if not values:
        return [0.0, 0.0]
    rng = random.Random(seed)
    means = sorted(sum(rng.choice(values) for _ in values) / len(values) for _ in range(n))
    return [round(means[int(0.025 * n)], 4), round(means[int(0.975 * n) - 1], 4)]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--top-k", type=int, default=5)
    ap.add_argument("--threshold", type=float, default=0.0)
    ap.add_argument("--output")
    ap.add_argument("--gate", choices=["off", "on", "both"], default="both",
                    help="answerability gate: raw retrieval, gated, or both (default)")
    args = ap.parse_args()
    policy = AnswerabilityPolicy()  # shipped defaults, calibrated on tests/eval/calibration_dataset.py only

    corpus = {c.chunk_id: c for c in chunks()}
    qs = queries()
    report: dict = {"dataset": {"organizations": 3, "chunks": len(corpus), "fact_chunks": sum(c.is_fact for c in corpus.values()),
                                "queries": len(qs), "by_kind": {k: sum(1 for q in qs if q.kind == k) for k in sorted({q.kind for q in qs})}},
                    "settings": {"top_k": args.top_k, "similarity_threshold": args.threshold,
                                 "embeddings": "deterministic (hash-based; NOT a real model)"},
                    "strategies": {}}

    modes = {"off": [False], "on": [True], "both": [False, True]}[args.gate]
    runs = [(f"{n}{'+gate' if g else ''}", n, g) for g in modes for n in ("vector", "lexical", "hybrid")]
    report["settings"]["gate_policy"] = {"min_vector_score": policy.min_vector_score, "min_term_coverage": policy.min_term_coverage,
                                         "min_matched_terms": policy.min_matched_terms,
                                         "calibrated_on": "tests/eval/calibration_dataset.py (separate from this dataset)"}
    for name, strat, gated in runs:
        per_kind: dict[str, list[dict[str, float]]] = defaultdict(list)
        leak = cite_total = cite_ok = deleted_leak = na_total = na_fp = 0
        unans_total = unans_fp = 0
        latencies: list[float] = []
        for query in qs:
            store = build_store()
            if query.kind == "deleted":
                store.delete_by_document(query.deleted_doc, organization_id=query.org)
            fn = strategies(store, args.top_k, args.threshold, policy if gated else None)[strat]
            t0 = time.perf_counter()
            ranked = fn(query.text, query.org)
            latencies.append((time.perf_counter() - t0) * 1000)
            for cid in ranked:
                c = corpus.get(cid)
                cite_total += 1
                if c is not None and c.org == query.org:
                    cite_ok += 1
                if c is None or c.org != query.org:
                    leak += 1
                if query.kind == "deleted" and c is not None and c.doc_id == query.deleted_doc and c.org == query.org:
                    deleted_leak += 1
            if query.kind == "no_answer":
                na_total += 1
                na_fp += 1 if ranked else 0
            if not query.gold:  # nothing in the asking org answers it: the right output is "nothing"
                unans_total += 1
                unans_fp += 1 if ranked else 0
            m = metrics_for(ranked, query.gold, args.top_k)
            if m is not None:
                per_kind[query.kind].append(m)
        summary: dict = {}
        for kind, rows in sorted(per_kind.items()):
            summary[kind] = {"n": len(rows)}
            for metric in ("recall", "precision", "mrr", "ndcg"):
                vals = [r[metric] for r in rows]
                summary[kind][metric] = {"mean": round(sum(vals) / len(vals), 4), "ci95": bootstrap_ci(vals)}
        all_rows = [r for rows in per_kind.values() for r in rows]
        summary["ALL_ANSWERABLE"] = {"n": len(all_rows)} | {
            m: {"mean": round(sum(r[m] for r in all_rows) / len(all_rows), 4), "ci95": bootstrap_ci([r[m] for r in all_rows])}
            for m in ("recall", "precision", "mrr", "ndcg")
        }
        report["strategies"][name] = {
            "by_kind": summary,
            "invariants": {"tenant_leakage": leak, "citation_validity": round(cite_ok / cite_total, 4) if cite_total else 1.0,
                           "citations_checked": cite_total, "deleted_leakage": deleted_leak,
                           "no_answer_false_positive_rate": round(na_fp / na_total, 4) if na_total else 0.0,
                           "no_answer_accuracy": round(1 - na_fp / na_total, 4) if na_total else 0.0,
                           "unanswerable_queries": unans_total,
                           "unanswerable_accuracy": round(1 - unans_fp / unans_total, 4) if unans_total else 0.0,
                           "unanswerable_false_positive_rate": round(unans_fp / unans_total, 4) if unans_total else 0.0},
            "latency_ms": {"mean": round(sum(latencies) / len(latencies), 3), "max": round(max(latencies), 3)},
        }
    text = json.dumps(report, indent=2)
    print(text)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
