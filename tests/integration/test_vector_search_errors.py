"""Real PostgreSQL: retrieval success, empty success and each failure mode are distinct."""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from aegisforge.rag.errors import (
    KnowledgeQueryError,
    KnowledgeTimeoutError,
    KnowledgeUnavailableError,
)
from aegisforge.rag.vector_store import PgVectorStore, VectorStoreEntry

from .conftest import PG_URL, requires_infra


def _vec(i: int, dim: int = 384) -> list[float]:
    v = [0.0] * dim
    v[i % dim] = 1.0
    return v


def _org() -> str:
    return f"org-err-{uuid.uuid4().hex[:8]}"


@pytest.fixture()
def store(pg_session_factory):
    return PgVectorStore(db_session_factory=pg_session_factory, dimension=384)


def _add(store, org, owner="owner-1", n=3, doc="doc-1"):
    store.add(
        [
            VectorStoreEntry(
                id=f"{org}-c{i}", content=f"policy chunk {i}", embedding=_vec(i),
                metadata={"document_id": doc, "source": "policy.pdf"},
            )
            for i in range(n)
        ],
        organization_id=org,
        owner_id=owner,
    )


@requires_infra
class TestRealPostgresOutcomes:
    def test_valid_search_with_results(self, store):
        org = _org()
        _add(store, org)
        hits = store.search(_vec(0), top_k=3, organization_id=org, owner_id="owner-1")
        assert hits and hits[0].id == f"{org}-c0"

    def test_valid_search_with_zero_results_is_an_empty_list_not_an_error(self, store):
        assert store.search(_vec(1), top_k=3, organization_id=_org(), owner_id="owner-1") == []
        assert store.lexical_search("anything", organization_id=_org(), owner_id="owner-1") == []

    def test_other_tenants_data_is_zero_results_not_error(self, store):
        org = _org()
        _add(store, org)
        assert store.search(_vec(0), organization_id=_org(), owner_id="owner-1") == []
        assert store.search(_vec(0), organization_id=org, owner_id="someone-else") == []

    def test_missing_tenant_context_fails_safely(self, store):
        with pytest.raises(KnowledgeQueryError):
            store.search(_vec(0), organization_id="", owner_id="owner-1")
        with pytest.raises(KnowledgeQueryError):
            store.lexical_search("policy", organization_id="", owner_id="owner-1")

    def test_invalid_vector_dimension_is_a_query_error(self, store):
        org = _org()
        _add(store, org)
        with pytest.raises(KnowledgeQueryError):
            store.search([0.1, 0.2, 0.3], organization_id=org, owner_id="owner-1")

    def test_connection_failure_is_unavailable(self):
        dead = create_engine("postgresql+psycopg://x:y@127.0.0.1:1/none", connect_args={"connect_timeout": 2})
        broken = PgVectorStore(db_session_factory=sessionmaker(bind=dead), dimension=384)
        with pytest.raises(KnowledgeUnavailableError):
            broken.search(_vec(0), organization_id="o", owner_id="u")
        with pytest.raises(KnowledgeUnavailableError):
            broken.lexical_search("q", organization_id="o", owner_id="u")

    def test_query_timeout_is_a_timeout_error(self, pg_session_factory):
        org = _org()
        slow_store = PgVectorStore(db_session_factory=pg_session_factory, dimension=384, statement_timeout_ms=100)
        _add(slow_store, org)

        class SlowSession:
            """Adds server-side delay inside the same transaction as the search query."""

            def __init__(self, inner):
                self._inner = inner

            def execute(self, stmt, *a, **k):
                if "FROM vector_embeddings" in str(stmt) and "ORDER BY embedding" in str(stmt):
                    self._inner.execute(text("SELECT pg_sleep(1.0)"))
                return self._inner.execute(stmt, *a, **k)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        slow_store._session_factory = lambda: SlowSession(pg_session_factory())
        with pytest.raises(KnowledgeTimeoutError):
            slow_store.search(_vec(0), organization_id=org, owner_id="owner-1")

    def test_missing_vector_extension_or_table_is_a_query_error(self, pg_engine):
        """A database where the vector type cannot be created/used is a configuration error."""
        name = f"noext_{uuid.uuid4().hex[:8]}"
        admin = pg_engine.execution_options(isolation_level="AUTOCOMMIT")
        with admin.connect() as c:
            c.execute(text(f'CREATE DATABASE "{name}"'))
            c.execute(text("CREATE ROLE restricted_" + name + " LOGIN PASSWORD 'pw' NOSUPERUSER"))
            c.execute(text(f'GRANT ALL ON DATABASE "{name}" TO restricted_{name}'))
        try:
            base = PG_URL.rsplit("/", 1)[0]
            restricted = create_engine(
                base.replace(base.split("://", 1)[1].split("@", 1)[0], f"restricted_{name}:pw") + f"/{name}"
            )
            broken = PgVectorStore(db_session_factory=sessionmaker(bind=restricted), dimension=384)
            with pytest.raises((KnowledgeQueryError, KnowledgeUnavailableError)) as err:
                broken.search(_vec(0), organization_id="o", owner_id="u")
            # Must be reported, never an empty list.
            assert err.value.kind in ("invalid_query", "unavailable")
        finally:
            with admin.connect() as c:
                c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
                c.execute(text("DROP ROLE IF EXISTS restricted_" + name))

    def test_deleted_document_returns_zero_results_not_stale_hits(self, store):
        org = _org()
        _add(store, org, doc="doc-del")
        assert store.search(_vec(0), organization_id=org, owner_id="owner-1")
        store.delete_by_document("doc-del", organization_id=org, owner_id="owner-1")
        assert store.search(_vec(0), organization_id=org, owner_id="owner-1") == []

    def test_recovery_after_reconnect_without_retry_amplification(self, pg_session_factory):
        org = _org()
        good = PgVectorStore(db_session_factory=pg_session_factory, dimension=384)
        _add(good, org)
        calls = {"n": 0, "fail": True}

        def flaky_factory():
            calls["n"] += 1
            if calls["fail"]:
                raise OperationalError("SELECT 1", {}, Exception("connection refused"))
            return pg_session_factory()

        store = PgVectorStore(db_session_factory=flaky_factory, dimension=384)
        with pytest.raises(KnowledgeUnavailableError):
            store.search(_vec(0), organization_id=org, owner_id="owner-1")
        failed_attempts = calls["n"]
        assert failed_attempts <= 2, "one failed search must not trigger a retry storm"
        calls["fail"] = False  # database is back
        hits = store.search(_vec(0), organization_id=org, owner_id="owner-1")
        assert hits and hits[0].id == f"{org}-c0"
