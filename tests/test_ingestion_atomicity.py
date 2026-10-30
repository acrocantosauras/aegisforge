"""Regression: ingestion must not persist vectors without their document.

`ingest_and_store_document` indexes vectors through the vector store, which
commits in its **own** transaction (a separate session/engine), and only then
persists the authoritative `documents` / `document_chunks` rows in the caller's
session. If that document commit fails (constraint violation, DB interruption,
process termination, duplicate id), the embeddings are left behind with no
matching document — a genuine orphan path, because `vector_embeddings` has no
foreign key to `documents`.

The fix persists the authoritative rows first and only then indexes vectors, so
a failed document commit cannot leave embeddings behind. These tests assert the
ordering invariant directly: the vector store is only written after the
document is durably committed, and a failed commit leaves nothing indexed.

They run without PostgreSQL (in-memory SQLite + in-memory vector store).
"""
from __future__ import annotations

from typing import Any

import pytest

from aegisforge.config import Settings
from aegisforge.db.base import Base
from aegisforge.db.models import DocumentChunkModel, DocumentModel
from aegisforge.db.session import get_engine, get_session_factory
from aegisforge.rag.vector_store import InMemoryVectorStore
from aegisforge.services.document_service import ingest_and_store_document


def _settings() -> Settings:
    return Settings(
        environment="test",
        database_url="sqlite:///:memory:",
        secret_key="ingestion-atomicity-secret",
        llm_provider="deterministic",
        embedding_provider="deterministic",
        embedding_dimension=384,
    )


def _new_db(settings: Settings) -> Any:
    get_engine.cache_clear()
    Base.metadata.create_all(bind=get_engine(settings.database_url))
    return get_session_factory(settings)()


def _ingest(db: Any, store: InMemoryVectorStore) -> Any:
    return ingest_and_store_document(
        db,
        content=b"# Platform requirements\n\nThe system must support audit trails.",
        title="Platform requirements",
        content_type="text/markdown",
        source="platform-requirements.md",
        organization_id="org-atomicity",
        owner_id="user-atomicity",
        settings=_settings(),
        document_id="doc-atomicity",
        vector_store=store,
    )


def test_failed_document_commit_leaves_no_vector_embeddings() -> None:
    """A failed authoritative commit must not leave orphan embeddings behind."""
    settings = _settings()
    db = _new_db(settings)
    store = InMemoryVectorStore()

    def _boom() -> None:
        raise RuntimeError("simulated authoritative document commit failure")

    # Instance-level shadow: only this session's commit fails.
    db.commit = _boom  # type: ignore[method-assign]

    try:
        with pytest.raises(RuntimeError):
            _ingest(db, store)
        # Discard the uncommitted, pending document rows.
        db.rollback()

        # The vector store must be empty: there is no persisted document for
        # these embeddings to belong to, so indexing them would create orphans.
        assert (
            store.count(organization_id="org-atomicity", owner_id="user-atomicity") == 0
        )

        # Verify from a fresh session that nothing durable was written.
        verifier = get_session_factory(settings)()
        try:
            assert verifier.query(DocumentModel).count() == 0
            assert verifier.query(DocumentChunkModel).count() == 0
        finally:
            verifier.close()
    finally:
        db.close()


def test_successful_ingestion_persists_document_and_vectors() -> None:
    """The happy path still persists both authoritative rows and embeddings."""
    settings = _settings()
    db = _new_db(settings)
    store = InMemoryVectorStore()
    try:
        result = _ingest(db, store)
        assert result.indexed is True
        assert result.indexing_error == ""
        assert db.query(DocumentModel).filter_by(id="doc-atomicity").count() == 1
        assert (
            store.count(organization_id="org-atomicity", owner_id="user-atomicity")
            == result.chunk_count
        )
    finally:
        db.close()
