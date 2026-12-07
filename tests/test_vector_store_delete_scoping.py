"""Regression: pgvector delete_by_document must be document-scoped.

`vector_embeddings` stores the document linkage in the metadata JSONB (there
is no document_id column). `PgVectorStore.delete_by_document` must therefore
filter on `metadata->>'document_id'` in addition to the fail-closed
organization_id / owner_id predicates. Before the fix the predicate omitted
the document entirely, so deleting one document deleted every embedding for
the owner.

This test runs without PostgreSQL: it records the SQL and parameters the store
would execute, so the document-scoping invariant is enforced in the normal
unit suite (the real database behaviour is covered by
tests/integration/test_pgvector_integration.py::test_delete_by_document_is_document_scoped
when infrastructure is available).
"""
from __future__ import annotations

from typing import Any

from aegisforge.rag.vector_store import PgVectorStore


class _FakeResult:
    def __init__(self, rowcount: int) -> None:
        self.rowcount = rowcount


class _FakeSession:
    """Captures executed statement + params; never touches a database."""

    def __init__(self, captured: list[tuple[str, dict[str, Any]]]) -> None:
        self._captured = captured

    def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _FakeResult:
        self._captured.append((str(statement), params or {}))
        return _FakeResult(2)

    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None

    def close(self) -> None:
        return None


def _store(captured: list[tuple[str, dict[str, Any]]]) -> PgVectorStore:
    store = PgVectorStore(
        db_session_factory=lambda: _FakeSession(captured), dimension=384
    )
    # Skip real table initialization (CREATE TABLE / ALTER ... vector type).
    store._initialized = True
    return store


def test_delete_by_document_scopes_to_document_metadata() -> None:
    captured: list[tuple[str, dict[str, Any]]] = []
    store = _store(captured)

    rowcount = store.delete_by_document("doc-a", "org-1", owner_id="user-1")

    assert rowcount == 2
    sql, params = captured[-1]
    assert "DELETE FROM vector_embeddings" in sql
    # Document linkage is enforced through the metadata JSONB.
    assert "metadata->>'document_id' = :doc_id" in sql
    # Fail-closed tenant/owner predicates remain present.
    assert "organization_id = :org_id" in sql
    assert "owner_id = :owner_id" in sql
    assert params["doc_id"] == "doc-a"
    assert params["org_id"] == "org-1"
    assert params["owner_id"] == "user-1"


def test_delete_by_document_still_fails_closed_without_owner() -> None:
    """An empty owner scope must not widen the delete to other owners."""
    captured: list[tuple[str, dict[str, Any]]] = []
    store = _store(captured)

    store.delete_by_document("doc-a", "org-1")

    _sql, params = captured[-1]
    assert params["owner_id"] == ""
    assert params["org_id"] == "org-1"
