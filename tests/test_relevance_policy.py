"""Answerability gate: terms, coverage, policy decisions and settings mapping."""
from __future__ import annotations

import logging

import pytest

from aegisforge.config import Settings
from aegisforge.domain.models import RetrievalQuery
from aegisforge.rag.embeddings import DeterministicEmbeddingProvider
from aegisforge.rag.relevance import (
    DISABLED,
    STOPWORDS,
    AnswerabilityPolicy,
    content_terms,
    policy_from_settings,
    term_coverage,
)
from aegisforge.rag.retrieval import RetrievalService
from aegisforge.rag.vector_store import InMemoryVectorStore, VectorStoreEntry


def _s(**kw):
    return Settings(_env_file=None, database_url="sqlite:///:memory:", secret_key="x" * 40, **kw)


def test_stopwords_are_removed_but_domain_words_are_kept():
    assert content_terms("What is the policy on remote work?") == ["policy", "remote", "work"]
    assert "policy" not in STOPWORDS and "support" not in STOPWORDS and "retention" not in STOPWORDS


def test_light_stemming_matches_inflections():
    assert term_coverage("approvals for purchases", "purchase approval is required")[:2] == (1.0, 2)
    assert content_terms("retained")[0] == content_terms("retains")[0]


def test_coverage_counts_distinct_terms():
    cov, matched, total = term_coverage("support tickets retained 24 months", "Customer support tickets are retained for 24 months.")
    assert (matched, total) == (5, 5) and cov == 1.0
    assert term_coverage("dress code policy", "The company picnic is in July")[:2] == (0.0, 0)
    assert term_coverage("", "anything") == (0.0, 0, 0)


def test_policy_gates_on_score_or_coverage():
    p = AnswerabilityPolicy(min_vector_score=0.9, min_term_coverage=0.5, min_matched_terms=2)
    assert p.supports("x y z", "unrelated", 0.95)  # strong semantic score alone is enough
    assert not p.supports("what is the dress code", "The company picnic is held in July", 0.3)
    assert p.supports("backup retention days", "Backups are kept for 35 retention days", 0.1)  # coverage path


def test_short_queries_must_match_all_their_terms():
    p = AnswerabilityPolicy(min_vector_score=0.99, min_term_coverage=0.5, min_matched_terms=3)
    assert p.supports("dress code", "The dress code is business casual", None)
    assert not p.supports("dress code", "The code of conduct applies", None)  # only 1 of 2 terms
    assert not p.supports("", "anything", 0.0)


def test_disabled_policy_keeps_everything():
    assert DISABLED.supports("zzz", "nothing in common", 0.0) and DISABLED.supports_lexical("zzz", "nope")


def _service(policy):
    prov = DeterministicEmbeddingProvider(dimension=384)
    store = InMemoryVectorStore()
    for cid, text in (("c1", "Customer support tickets are retained for 24 months."), ("c2", "The picnic is held every July.")):
        store.add([VectorStoreEntry(id=cid, content=text, embedding=prov.embed_text(text),
                                    metadata={"document_id": cid, "source": "s", "organization_id": "o"})], organization_id="o")
    return RetrievalService(prov, store, policy=policy)


def _ids(service, text):
    return [r.chunk_id for r in service.retrieve(RetrievalQuery(query=text, organization_id="o", top_k=5, similarity_threshold=0.0))]


def test_service_without_policy_returns_unrelated_chunks_but_with_policy_returns_nothing():
    q = "what is the company dress code"
    assert _ids(_service(None), q), "legacy behaviour returns something for any query"
    assert _ids(_service(AnswerabilityPolicy()), q) == []


def test_service_with_policy_keeps_supported_hits_and_tenant_scope():
    svc = _service(AnswerabilityPolicy())
    assert _ids(svc, "support tickets retained for 24 months") == ["c1"]
    other = RetrievalQuery(query="support tickets retained for 24 months", organization_id="other-org", top_k=5)
    assert svc.retrieve(other) == []


def test_settings_defaults_calibrated_for_deterministic_provider():
    p = policy_from_settings(_s())
    assert p.enabled and (p.min_vector_score, p.min_term_coverage, p.min_matched_terms) == (0.95, 0.5, 3)


def test_uncalibrated_real_embedding_provider_disables_the_gate_with_a_warning(caplog):
    with caplog.at_level(logging.WARNING):
        p = policy_from_settings(_s(embedding_provider="openai"))
    assert not p.enabled and "calibrate" in caplog.text.lower()


def test_explicit_threshold_for_real_provider_enables_the_gate():
    p = policy_from_settings(_s(embedding_provider="openai", rag_min_vector_score=0.62))
    assert p.enabled and p.min_vector_score == 0.62


def test_gate_can_be_turned_off_explicitly():
    assert not policy_from_settings(_s(rag_answerability_enabled=False)).enabled


@pytest.mark.parametrize("bad", [-0.1, 1.5])
def test_threshold_out_of_range_is_rejected(bad):
    with pytest.raises(ValueError):
        _s(rag_min_vector_score=bad)


# --- compound questions -----------------------------------------------------

_LONG = (
    "Conduct enterprise knowledge research on the Acme Systems data platform procurement "
    "decision: compare Northwind Streamline and Helios Fabric against our internal "
    "architecture, security, data governance, infrastructure and cost requirements, "
    "identify the conflicts between vendor claims and internal policy, and synthesize "
    "a recommendation."
)
_RETENTION = (
    "Regulated event data has a seven-year retention requirement. Deletion requests must be "
    "honoured within thirty days. Residency commitments must be contractual."
)
_VENDOR = (
    "Northwind Streamline and Helios Fabric are compared against the internal architecture "
    "requirements of the platform."
)


def test_long_compound_question_is_supported_by_a_chunk_covering_one_clause():
    p = AnswerabilityPolicy(min_vector_score=1.1, min_term_coverage=0.8, min_matched_terms=3)
    assert p.supports_lexical(_LONG, _VENDOR)


def test_long_compound_question_is_not_supported_by_an_unrelated_chunk():
    p = AnswerabilityPolicy(min_vector_score=1.1, min_term_coverage=0.8, min_matched_terms=3)
    assert not p.supports_lexical(_LONG, _RETENTION)
    assert not p.supports_lexical(_LONG, "The cafeteria menu changes every Tuesday and Friday.")


def test_generic_single_word_clause_does_not_support_a_chunk():
    p = AnswerabilityPolicy(min_vector_score=1.1, min_term_coverage=0.8, min_matched_terms=3)
    # "security" is one of the clauses of _LONG but is too short to stand alone.
    assert not p.supports_lexical(_LONG, "Security is important. Security is everyone's job.")


def test_short_question_behaviour_is_unchanged():
    p = AnswerabilityPolicy(min_vector_score=1.1, min_term_coverage=0.8, min_matched_terms=3)
    assert p.supports_lexical("What are the data retention and deletion requirements?", "Data retention and deletion requirements are seven years.")
    assert not p.supports_lexical("What is the parental leave policy, vacation and sick pay?", _RETENTION)
