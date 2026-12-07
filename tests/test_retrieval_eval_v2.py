"""Harness-integrity gates for the retrieval evaluation (NOT quality thresholds).

These assert pipeline invariants that must hold regardless of embedding quality:
no cross-tenant results, valid citations, deleted documents never returned, and
that the dataset has the shape its documentation claims.
"""
from __future__ import annotations

import json
import subprocess
import sys
from collections import Counter

from tests.eval.retrieval_dataset import ORGS, chunks, queries


def test_dataset_shape_matches_documentation():
    cs, qs = chunks(), queries()
    assert len(cs) == 30 and sum(c.is_fact for c in cs) == 18
    assert {c.org for c in cs} == set(ORGS)
    kinds = Counter(q.kind for q in qs)
    assert kinds == {"exact": 18, "paraphrase": 18, "ambiguous": 6, "cross_tenant": 6, "no_answer": 24, "deleted": 4}
    ids = {c.chunk_id for c in cs}
    assert len(ids) == len(cs), "chunk ids must be unique"


def test_gold_chunks_exist_belong_to_the_asking_org_and_state_the_fact():
    by_id = {c.chunk_id: c for c in chunks()}
    for q in queries():
        for gid in q.gold:
            assert gid in by_id and by_id[gid].org == q.org and by_id[gid].is_fact, q.qid
    # every exact query's key phrase literally appears in its gold chunk (the relevance criterion is checkable)
    for q in (x for x in queries() if x.kind == "exact"):
        words = q.text.lower().split()
        text = by_id[q.gold[0]].text.lower()
        assert sum(w in text for w in words) / len(words) > 0.8, q.qid


def test_same_topic_different_values_across_tenants_is_present():
    by_id = {c.chunk_id: c for c in chunks()}
    assert "90 days" in by_id["n1"].text and "60 days" in by_id["s1"].text and "120 days" in by_id["e5"].text


def test_pipeline_invariants_hold_for_every_strategy(tmp_path):
    out = tmp_path / "r.json"
    r = subprocess.run([sys.executable, "scripts/retrieval_eval_v2.py", "--output", str(out)],
                       capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr[-500:]
    report = json.loads(out.read_text())
    assert set(report["strategies"]) == {"vector", "lexical", "hybrid", "vector+gate", "lexical+gate", "hybrid+gate"}
    for name, s in report["strategies"].items():
        inv = s["invariants"]
        assert inv["tenant_leakage"] == 0, name
        assert inv["citation_validity"] == 1.0 and inv["citations_checked"] > 0, name
        assert inv["deleted_leakage"] == 0, name
        for kind in ("exact", "paraphrase", "ambiguous"):
            assert 0.0 <= s["by_kind"][kind]["recall"]["mean"] <= 1.0


def test_gate_never_adds_leakage_and_improves_unanswerable_handling(tmp_path):
    out = tmp_path / "g.json"
    r = subprocess.run([sys.executable, "scripts/retrieval_eval_v2.py", "--output", str(out)], capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr[-400:]
    st = json.loads(out.read_text())["strategies"]
    for name in ("vector", "lexical", "hybrid"):
        raw, gated = st[name]["invariants"], st[f"{name}+gate"]["invariants"]
        assert gated["tenant_leakage"] == 0 and gated["deleted_leakage"] == 0 and gated["citation_validity"] == 1.0
        assert gated["unanswerable_accuracy"] >= raw["unanswerable_accuracy"]
        # exact-match queries must stay answerable under the gate
        assert st[f"{name}+gate"]["by_kind"]["exact"]["recall"]["mean"] == 1.0
