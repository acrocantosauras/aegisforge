"""Vector store abstraction for AegisForge.

Provides an abstract VectorStore interface and two implementations:
- InMemoryVectorStore: for testing and development
- PgVectorStore: for production with PostgreSQL + pgvector
"""
from __future__ import annotations

import json
import logging
import math
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from aegisforge.rag.errors import (
    KnowledgeQueryError,
    KnowledgeRetrievalError,
    classify_db_error,
)

logger = logging.getLogger(__name__)


@dataclass
class VectorStoreEntry:
    """A single entry in the vector store."""

    id: str
    content: str
    embedding: list[float]
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class SearchResult:
    """A single search result from the vector store."""

    id: str
    content: str
    score: float
    metadata: dict[str, Any] = field(default_factory=dict)


class VectorStore(ABC):
    """Abstract vector store interface."""

    @abstractmethod
    def add(
        self,
        entries: list[VectorStoreEntry],
        organization_id: str = "",
        owner_id: str = "",
    ) -> None:
        """Add entries to the vector store."""
        ...

    @abstractmethod
    def search(
        self,
        query_embedding: list[float],
        top_k: int = 5,
        organization_id: str = "",
        metadata_filter: dict[str, Any] | None = None,
        similarity_threshold: float = 0.0,
        owner_id: str = "",
    ) -> list[SearchResult]:
        """Search the vector store by embedding similarity."""
        ...

    @abstractmethod
    def delete_by_document(self, document_id: str, organization_id: str = "", owner_id: str = "") -> int:
        """Delete all entries for a document. Returns count deleted."""
        ...

    @abstractmethod
    def count(self, organization_id: str = "", owner_id: str = "") -> int:
        """Count entries, optionally filtered by organization + owner."""
        ...

    def lexical_search(
        self,
        query: str,
        top_k: int = 10,
        organization_id: str = "",
        metadata_filter: dict[str, Any] | None = None,
        owner_id: str = "",
    ) -> list[SearchResult]:
        """Keyword/lexical search over entry content (Phase 5).

        Default implementation is unavailable; subclasses provide a
        PostgreSQL-native (tsvector) or in-memory token implementation.
        """
        raise NotImplementedError("lexical_search is not implemented by this store")


def _tokenize(text: str) -> list[str]:
    """Lowercase alphanumeric tokens (stop words kept out of relevance math)."""
    import re

    tokens = re.findall(r"[a-z0-9]+", text.lower())
    stop = {
        "the", "and", "for", "are", "with", "this", "that", "from", "have",
        "was", "were", "you", "your", "its", "will", "can", "has", "not",
    }
    return [t for t in tokens if t not in stop and len(t) > 1]


def _token_overlap_score(query_tokens: list[str], content: str) -> float:
    """Simple deterministic TF-IDF-lite overlap score in [0, 1]."""
    if not query_tokens:
        return 0.0
    content_tokens = _tokenize(content)
    if not content_tokens:
        return 0.0
    relevant = len(set(query_tokens) & set(content_tokens))
    if relevant == 0:
        return 0.0
    match_ratio = relevant / len(query_tokens)
    tf = sum(content_tokens.count(token) for token in query_tokens)
    return min(1.0, 0.4 + 0.6 * match_ratio + 0.2 * (tf / len(content_tokens)))


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    """Compute cosine similarity between two vectors."""
    if len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(x * x for x in b))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


class InMemoryVectorStore(VectorStore):
    """In-memory vector store for testing and development.

    NOT suitable for production — data is lost on restart.
    """

    def __init__(self) -> None:
        self._entries: list[VectorStoreEntry] = []
        self._org_map: dict[str, str] = {}  # entry_id -> organization_id
        self._owner_map: dict[str, str] = {}  # entry_id -> owning user_id

    def add(
        self,
        entries: list[VectorStoreEntry],
        organization_id: str = "",
        owner_id: str = "",
    ) -> None:
        for entry in entries:
            self._entries.append(entry)
            if organization_id:
                self._org_map[entry.id] = organization_id
            if owner_id:
                self._owner_map[entry.id] = owner_id

    def _visible(self, entry: VectorStoreEntry, organization_id: str, owner_id: str) -> bool:
        """Authorization predicate (fail-closed, org AND owner).

        Mirrors the REST authorization model: within a shared organization,
        a chunk is readable only by the user who ingested its document.
        An empty owner scope matches only owner-less chunks, so an omitted
        scope can never widen visibility.
        """
        return (
            self._org_map.get(entry.id, "") == organization_id
            and self._owner_map.get(entry.id, "") == owner_id
        )

    def search(
        self,
        query_embedding: list[float],
        top_k: int = 5,
        organization_id: str = "",
        metadata_filter: dict[str, Any] | None = None,
        similarity_threshold: float = 0.0,
        owner_id: str = "",
    ) -> list[SearchResult]:
        results: list[SearchResult] = []

        for entry in self._entries:
            # Organization + owner filtering (fail-closed): an entry is
            # visible only when BOTH scopes exactly match the caller's.
            # The org check alone leaked chunks between users while self-
            # registration shares the default organization (P0 regression).
            if not self._visible(entry, organization_id, owner_id):
                continue

            # Metadata filtering
            if metadata_filter:
                match = True
                for key, value in metadata_filter.items():
                    if entry.metadata.get(key) != value:
                        match = False
                        break
                if not match:
                    continue

            # Compute similarity
            score = _cosine_similarity(query_embedding, entry.embedding)

            if score >= similarity_threshold:
                results.append(
                    SearchResult(
                        id=entry.id,
                        content=entry.content,
                        score=score,
                        metadata=entry.metadata,
                    )
                )

        # Sort by score descending
        results.sort(key=lambda r: r.score, reverse=True)
        return results[:top_k]

    def delete_by_document(
        self,
        document_id: str,
        organization_id: str = "",
        owner_id: str = "",
    ) -> int:
        # Fail-closed: only delete chunks that belong to the caller's org
        # AND owner scope; an empty scope never widens the deletion.
        original_count = len(self._entries)
        self._entries = [
            e
            for e in self._entries
            if not (
                e.metadata.get("document_id") == document_id
                and self._visible(e, organization_id, owner_id)
            )
        ]
        return original_count - len(self._entries)

    def count(self, organization_id: str = "", owner_id: str = "") -> int:
        # Fail-closed: count only rows in the caller's org + owner scope so
        # the aggregate cannot reveal other tenants'/users' document volume.
        return sum(
            1
            for eid in self._entries
            if self._visible(eid, organization_id, owner_id)
        )

    def lexical_search(
        self,
        query: str,
        top_k: int = 10,
        organization_id: str = "",
        metadata_filter: dict[str, Any] | None = None,
        owner_id: str = "",
    ) -> list[SearchResult]:
        """Deterministic keyword search over entry content (in-memory)."""
        if not query or not query.strip():
            return []
        query_tokens = _tokenize(query)
        results: list[SearchResult] = []

        for entry in self._entries:
            # Fail-closed: exact org AND owner match required (see search()).
            if not self._visible(entry, organization_id, owner_id):
                continue
            if metadata_filter and any(
                entry.metadata.get(k) != v for k, v in metadata_filter.items()
            ):
                continue
            score = _token_overlap_score(query_tokens, entry.content)
            if score > 0:
                results.append(
                    SearchResult(
                        id=entry.id,
                        content=entry.content,
                        score=score,
                        metadata=entry.metadata,
                    )
                )

        results.sort(key=lambda r: r.score, reverse=True)
        return results[:top_k]


class PgVectorStore(VectorStore):
    """PostgreSQL + pgvector implementation.

    Requires: CREATE EXTENSION IF NOT EXISTS vector;
    """

    # Server-side bound for retrieval queries; exceeding it raises KnowledgeTimeoutError.
    statement_timeout_ms: int = 10_000

    def __init__(self, db_session_factory: Any, dimension: int = 384, statement_timeout_ms: int | None = None) -> None:
        self._session_factory = db_session_factory
        self._dimension = dimension
        self._initialized = False
        if statement_timeout_ms is not None:
            self.statement_timeout_ms = int(statement_timeout_ms)

    def _prepare_read(self, organization_id: str) -> None:
        """Common guards for read paths. Raises typed errors, never returns silently."""
        if not organization_id:
            # Fail safely: a retrieval without tenant context is a usage error, not 'no results'.
            raise KnowledgeQueryError("tenant context (organization_id) is required for retrieval")
        try:
            self._ensure_table()
        except Exception as exc:
            raise classify_db_error(exc) from exc

    def _ensure_table(self) -> None:
        """Create the vector store table if it doesn't exist.

        Raises on failure: in production the caller fails clearly instead
        of silently degrading to an in-memory vector store.
        """
        if self._initialized:
            return
        from sqlalchemy import text

        session = self._session_factory()
        try:
            session.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            session.execute(
                text(
                    f"""
                    CREATE TABLE IF NOT EXISTS vector_embeddings (
                        id VARCHAR(64) PRIMARY KEY,
                        organization_id VARCHAR(64) NOT NULL DEFAULT '',
                        owner_id VARCHAR(64) NOT NULL DEFAULT '',
                        content TEXT NOT NULL,
                        embedding vector({self._dimension}) NOT NULL,
                        metadata JSONB DEFAULT '{{}}'::jsonb,
                        created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
                    )
                """
                )
            )
            # P0 fix: add the owner column to tables created before the fix.
            # Existing rows are backfilled from document metadata / the
            # documents table where possible; anything left with an empty
            # owner stays invisible to every scoped reader (fail-closed).
            session.execute(
                text(
                    "ALTER TABLE vector_embeddings ADD COLUMN IF NOT EXISTS "
                    "owner_id VARCHAR(64) NOT NULL DEFAULT ''"
                )
            )
            try:
                session.execute(
                    text(
                        """
                        UPDATE vector_embeddings v
                        SET owner_id = COALESCE(
                            v.metadata->>'owner_id',
                            (SELECT d.uploaded_by FROM documents d
                             WHERE d.id = v.metadata->>'document_id'),
                            ''
                        )
                        WHERE v.owner_id = ''
                        """
                    )
                )
                session.commit()
            except Exception as exc:
                session.rollback()
                logger.warning("owner_id backfill skipped (non-fatal): %s", exc)
            session.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS idx_vector_embeddings_org "
                    "ON vector_embeddings (organization_id)"
                )
            )
            session.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS idx_vector_embeddings_owner "
                    "ON vector_embeddings (owner_id)"
                )
            )
            session.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS idx_vector_embeddings_embedding "
                    "ON vector_embeddings USING hnsw (embedding vector_cosine_ops)"
                )
            )
            session.commit()
            self._initialized = True
        except Exception as exc:
            logger.warning("Could not initialize pgvector table: %s", exc)
            raise RuntimeError(f"pgvector initialization failed: {exc}") from exc
        finally:
            if session is not None:
                session.close()

    def add(
        self,
        entries: list[VectorStoreEntry],
        organization_id: str = "",
        owner_id: str = "",
    ) -> None:
        self._ensure_table()
        if not entries:
            return
        try:
            from sqlalchemy import text

            session = self._session_factory()
            try:
                for entry in entries:
                    embedding_str = "[" + ",".join(str(v) for v in entry.embedding) + "]"
                    session.execute(
                        text(
                            "INSERT INTO vector_embeddings (id, organization_id, owner_id, content, embedding, metadata) "
                            "VALUES (:id, :org_id, :owner_id, :content, CAST(:embedding AS vector), "
                            "CAST(:metadata AS jsonb))"
                        ),
                        {
                            "id": entry.id,
                            "org_id": organization_id,
                            "owner_id": owner_id,
                            "content": entry.content,
                            "embedding": embedding_str,
                            "metadata": json.dumps(entry.metadata),
                        },
                    )
                session.commit()
            finally:
                session.close()
        except Exception as exc:
            logger.exception("Failed to add embeddings to pgvector")
            raise RuntimeError(f"pgvector insert failed: {exc}") from exc

    def search(
        self,
        query_embedding: list[float],
        top_k: int = 5,
        organization_id: str = "",
        metadata_filter: dict[str, Any] | None = None,
        similarity_threshold: float = 0.0,
        owner_id: str = "",
    ) -> list[SearchResult]:
        self._prepare_read(organization_id)
        try:
            from sqlalchemy import text

            session = self._session_factory()
            try:
                session.execute(text(f"SET LOCAL statement_timeout = {int(self.statement_timeout_ms)}"))
                embedding_str = "[" + ",".join(str(v) for v in query_embedding) + "]"

                # Fail-closed: org AND owner predicates are ALWAYS present.
                # Org scoping alone leaked chunks between users while self-
                # registration shares the default organization (P0 fix).
                where_clauses = ["organization_id = :org_id", "owner_id = :owner_id"]
                params: dict[str, Any] = {
                    "query_embedding": embedding_str,
                    "top_k": top_k,
                    "org_id": organization_id,
                    "owner_id": owner_id,
                }

                if similarity_threshold > 0:
                    where_clauses.append(
                        "1 - (embedding <=> CAST(:query_embedding AS vector)) >= :threshold"
                    )
                    params["threshold"] = similarity_threshold

                where_sql = " AND ".join(where_clauses)

                query = text(
                    f"SELECT id, content, 1 - (embedding <=> CAST(:query_embedding AS vector)) as score, metadata "
                    f"FROM vector_embeddings "
                    f"WHERE {where_sql} "
                    f"ORDER BY embedding <=> CAST(:query_embedding AS vector) "
                    f"LIMIT :top_k"
                )

                rows = session.execute(query, params).fetchall()
                results = []
                for row in rows:
                    # psycopg3 returns JSONB as a dict; older drivers as str.
                    meta = row.metadata
                    if isinstance(meta, str):
                        meta = json.loads(meta) if meta else {}
                    meta = meta or {}
                    # Apply metadata filter post-query if needed
                    if metadata_filter:
                        match = all(meta.get(k) == v for k, v in metadata_filter.items())
                        if not match:
                            continue
                    results.append(
                        SearchResult(
                            id=row.id,
                            content=row.content,
                            score=float(row.score),
                            metadata=meta,
                        )
                    )
                return results
            finally:
                session.close()
        except KnowledgeRetrievalError:
            raise
        except Exception as exc:
            # Never convert a failed search into an empty (successful-looking) result.
            error = classify_db_error(exc)
            logger.error("pgvector search failed: kind=%s (%s)", error.kind, type(exc).__name__)
            raise error from exc

    def delete_by_document(
        self,
        document_id: str,
        organization_id: str = "",
        owner_id: str = "",
    ) -> int:
        self._ensure_table()
        try:
            from sqlalchemy import text

            session = self._session_factory()
            try:
                # The vector_embeddings table has no document_id column: the
                # document linkage lives in the metadata JSONB (written by
                # document_service / demo seed). Without the metadata predicate
                # this DELETE would remove EVERY embedding for the org+owner,
                # not just the target document (cross-document data loss).
                where_clauses = [
                    "organization_id = :org_id",
                    "owner_id = :owner_id",
                    "metadata->>'document_id' = :doc_id",
                ]
                params: dict[str, Any] = {
                    "doc_id": document_id,
                    # Fail-closed: never delete across tenants or owners, even
                    # when the caller omits a scope.
                    "org_id": organization_id,
                    "owner_id": owner_id,
                }

                where_sql = " AND ".join(where_clauses)
                result = session.execute(
                    text(f"DELETE FROM vector_embeddings WHERE {where_sql}"), params
                )
                session.commit()
                return result.rowcount
            finally:
                session.close()
        except Exception:
            logger.exception("Failed to delete from pgvector")
            return 0

    def count(self, organization_id: str = "", owner_id: str = "") -> int:
        self._ensure_table()
        try:
            from sqlalchemy import text

            session = self._session_factory()
            try:
                # Fail-closed: always scope to the caller's org AND owner so
                # the count cannot reveal other tenants'/users' volume.
                row = session.execute(
                    text(
                        "SELECT COUNT(*) FROM vector_embeddings "
                        "WHERE organization_id = :org_id AND owner_id = :owner_id"
                    ),
                    {"org_id": organization_id, "owner_id": owner_id},
                ).fetchone()
                return row[0] if row else 0
            finally:
                session.close()
        except Exception as exc:
            # A failed count must not read as "no documents" (G-25): raise the typed error.
            error = classify_db_error(exc)
            logger.error("pgvector count failed: kind=%s (%s)", error.kind, type(exc).__name__)
            raise error from exc

    @staticmethod
    def _ensure_tsvector_index(session: Any) -> None:
        """Best-effort GIN index for lexical search; failure degrades to seq scan."""
        try:
            from sqlalchemy import text

            session.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS idx_vector_embeddings_content_tsv "
                    "ON vector_embeddings USING GIN (to_tsvector('english', content))"
                )
            )
            session.commit()
        except Exception as exc:
            logger.debug("Could not create tsvector GIN index (non-fatal): %s", exc)
            session.rollback()

    def lexical_search(
        self,
        query: str,
        top_k: int = 10,
        organization_id: str = "",
        metadata_filter: dict[str, Any] | None = None,
        owner_id: str = "",
    ) -> list[SearchResult]:
        """PostgreSQL-native lexical search via tsvector/tsquery (Phase 5)."""
        self._prepare_read(organization_id)
        if not query or not query.strip():
            return []
        try:
            from sqlalchemy import text

            session = self._session_factory()
            try:
                self._ensure_tsvector_index(session)
                session.execute(text(f"SET LOCAL statement_timeout = {int(self.statement_timeout_ms)}"))
                where_clauses: list[str] = ["organization_id = :org_id", "owner_id = :owner_id"]
                params: dict[str, Any] = {
                    "query_text": query,
                    "top_k": top_k,
                    # Fail-closed: org AND owner predicates are ALWAYS present.
                    "org_id": organization_id,
                    "owner_id": owner_id,
                }

                where_sql = " AND ".join(where_clauses)
                sql = text(
                    f"""
                    SELECT id, content, metadata,
                           ts_rank(to_tsvector('english', content),
                                   plainto_tsquery('english', :query_text)) AS score
                    FROM vector_embeddings
                    WHERE {where_sql}
                      AND to_tsvector('english', content) @@ plainto_tsquery('english', :query_text)
                    ORDER BY score DESC
                    LIMIT :top_k
                    """
                )
                rows = session.execute(sql, params).fetchall()
                results: list[SearchResult] = []
                for row in rows:
                    meta = row.metadata
                    if isinstance(meta, str):
                        meta = json.loads(meta) if meta else {}
                    meta = meta or {}
                    if metadata_filter and any(
                        meta.get(k) != v for k, v in metadata_filter.items()
                    ):
                        continue
                    results.append(
                        SearchResult(
                            id=row.id,
                            content=row.content,
                            score=float(row.score or 0.0),
                            metadata=meta,
                        )
                    )
                return results
            finally:
                session.close()
        except KnowledgeRetrievalError:
            raise
        except Exception as exc:
            error = classify_db_error(exc)
            logger.error("pgvector lexical search failed: kind=%s (%s)", error.kind, type(exc).__name__)
            raise error from exc


def get_vector_store(
    store_type: str = "memory",
    **kwargs: Any,
) -> VectorStore:
    """Factory function to create vector stores."""
    if store_type == "memory":
        return InMemoryVectorStore()
    elif store_type == "pgvector":
        return PgVectorStore(
            db_session_factory=kwargs.get("db_session_factory"),
            dimension=kwargs.get("dimension", 384),
        )
    else:
        raise ValueError(f"Unknown vector store type: {store_type}")
