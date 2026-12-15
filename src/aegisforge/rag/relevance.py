"""Answerability: decide whether retrieved evidence actually supports the query.

Why this exists: similarity search always returns *something*.  Without an
evidence gate, "no relevant information found" almost never triggers, so an
unanswerable question gets confidently cited, irrelevant chunks.

The gate is deliberately embedding-agnostic and uses only the query text, the
chunk text and the retrieval score:

    keep a hit  iff   score >= min_vector_score                        (strong semantic signal)
                or   (coverage >= min_term_coverage and matched >= min_matched_terms)

``coverage`` = fraction of the query's content terms (stopwords removed, light
stemming) that appear in the chunk.  ``min_vector_score`` and the coverage
parameters MUST be calibrated per embedding model on labelled data that is
separate from any evaluation set (see ``scripts/calibrate_retrieval.py``); the
defaults below were calibrated for the DETERMINISTIC hash embedding that ships as
the default provider and are NOT valid for a real embedding model.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# Conservative English stopword list (function words and question words).  Domain
# words such as "policy", "support" or "retention" are intentionally NOT included.
STOPWORDS = frozenset(
    ["a", "about", "above", "after", "again", "against", "all", "also", "am", "an", "and", "any", "are", "as", "at", "be", "because", "been", "before", "being", "below", "between", "both", "but", "by", "can", "could", "did", "do", "does", "doing", "down", "during", "each", "few", "for", "from", "further", "had", "has", "have", "having", "he", "her", "here", "hers", "him", "his", "how", "i", "if", "in", "into", "is", "it", "its", "itself", "just", "me", "more", "most", "my", "no", "nor", "not", "now", "of", "off", "on", "once", "only", "or", "other", "our", "ours", "out", "over", "own", "same", "she", "should", "so", "some", "such", "than", "that", "the", "their", "theirs", "them", "then", "there", "these", "they", "this", "those", "through", "to", "too", "under", "until", "up", "very", "was", "we", "were", "what", "when", "where", "which", "while", "who", "whom", "why", "will", "with", "would", "you", "your", "yours", "must", "may", "might", "shall", "via", "per"]
)

_TOKEN = re.compile(r"[a-z0-9]+")


def _stem(token: str) -> str:
    """Light, rule-based stemming: standard English plurals plus common verb/noun endings.

    Deliberately conservative (no derivational stemming such as rotate/rotation):
    a wrong merge produces a false match, which the evidence gate must not allow.
    """
    if len(token) > 4 and token.endswith("ies"):
        token = token[:-3] + "y"
    elif len(token) > 5 and token.endswith(("sses", "xes", "zes", "ches", "shes")):
        token = token[:-2]
    elif len(token) > 3 and token.endswith("s") and not token.endswith(("ss", "us", "is")):
        token = token[:-1]
    for suffix in ("ations", "ation", "ments", "ment", "ings", "ing", "ed", "ly"):
        if token.endswith(suffix) and len(token) - len(suffix) >= 4:
            return token[: -len(suffix)]
    return token


def content_terms(text: str) -> list[str]:
    """Lowercased, stopword-free, lightly stemmed terms of ``text``."""
    return [_stem(t) for t in _TOKEN.findall(text.lower()) if t not in STOPWORDS and len(t) > 1]


# A question with more distinct content terms than this is treated as compound: no
# single chunk can be expected to cover every part, so each clause is judged alone.
COMPOUND_QUERY_TERMS = 8
# A clause shorter than this is too generic to count as evidence on its own
# ("security" alone would match almost any chunk).
MIN_CLAUSE_TERMS = 3
_CLAUSE_SPLIT = re.compile(r"[;:,.?!]+")


def query_clauses(query: str) -> list[str]:
    """Clauses of a compound question that have enough content terms to stand alone."""
    return [c for c in _CLAUSE_SPLIT.split(query) if len(set(content_terms(c))) >= MIN_CLAUSE_TERMS]


def term_coverage(query: str, content: str) -> tuple[float, int, int]:
    """(fraction of distinct query terms present in content, number matched, number of query terms)."""
    q = set(content_terms(query))
    if not q:
        return 0.0, 0, 0
    matched = len(q & set(content_terms(content)))
    return matched / len(q), matched, len(q)


@dataclass(frozen=True)
class AnswerabilityPolicy:
    """Thresholds for the evidence gate (calibrated for the deterministic embedding)."""

    min_vector_score: float = 0.95  # calibrated for the deterministic embedding; see calibrate_retrieval.py
    min_term_coverage: float = 0.5
    min_matched_terms: int = 3
    enabled: bool = True

    def supports(self, query: str, content: str, score: float | None) -> bool:
        """Does this single hit support the query?"""
        if not self.enabled:
            return True
        if score is not None and score >= self.min_vector_score:
            return True
        return self._covers(query, content)

    def _covers(self, query: str, content: str) -> bool:
        if self._covers_text(query, content):
            return True
        # Compound questions: one chunk rarely covers every part, so it is enough
        # that the chunk fully supports one self-contained clause.  Each clause
        # must pass exactly the same coverage and matched-term tests.
        if len(set(content_terms(query))) > COMPOUND_QUERY_TERMS:
            clauses = query_clauses(query)
            if len(clauses) > 1:
                return any(self._covers_text(c, content) for c in clauses)
        return False

    def _covers_text(self, query: str, content: str) -> bool:
        coverage, matched, n_terms = term_coverage(query, content)
        # Short queries cannot be asked to match more terms than they have, so
        # they must match ALL of them.
        return n_terms > 0 and coverage >= self.min_term_coverage and matched >= min(self.min_matched_terms, n_terms)

    def supports_lexical(self, query: str, content: str) -> bool:
        """Lexical hits carry no similarity score; only the coverage test applies."""
        if not self.enabled:
            return True
        return self._covers(query, content)


DISABLED = AnswerabilityPolicy(enabled=False)


def policy_from_settings(settings) -> AnswerabilityPolicy:  # type: ignore[no-untyped-def]
    """Build the gate from settings; never guess thresholds for an uncalibrated embedding model."""
    import logging

    if not settings.rag_answerability_enabled:
        return DISABLED
    score = settings.rag_min_vector_score
    if score is None:
        if (settings.embedding_provider or "").lower() != "deterministic":
            logging.getLogger(__name__).warning(
                "Answerability gate DISABLED: embedding provider %r has no calibrated RAG_MIN_VECTOR_SCORE. "
                "Run scripts/calibrate_retrieval.py for this model and set RAG_MIN_VECTOR_SCORE explicitly.",
                settings.embedding_provider,
            )
            return DISABLED
        score = AnswerabilityPolicy.min_vector_score
    return AnswerabilityPolicy(
        min_vector_score=score,
        min_term_coverage=settings.rag_min_term_coverage,
        min_matched_terms=settings.rag_min_matched_terms,
        enabled=True,
    )
