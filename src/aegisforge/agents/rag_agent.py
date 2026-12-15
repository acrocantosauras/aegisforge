"""RAG / Knowledge Agent for AegisForge.

Retrieves authorized content, builds grounded context, and produces
structured responses with citations.  Handles insufficient context
gracefully rather than hallucinating.
"""
from __future__ import annotations

import logging
from typing import Any

from aegisforge.agents.base import AgentExecutionContext, BaseAgent, PermissionSpec
from aegisforge.domain.models import (
    AgentExecutionStatus,
    AgentResult,
    AgentType,
)
from aegisforge.rag.errors import KnowledgeRetrievalError
from aegisforge.rag.retrieval import RetrievalService

logger = logging.getLogger(__name__)

MAX_PASSAGES = 6
MAX_PASSAGE_CHARS = 1500


class RAGAgent(BaseAgent):
    """RAG / Knowledge Agent.

    Workflow:
        Task → Retrieve relevant chunks → Build grounded context →
        Produce structured response → Citations/evidence

    The agent:
    - Retrieves only authorized content (tenant-scoped)
    - Provides source references (citations)
    - Distinguishes retrieved evidence from generated reasoning
    - Handles insufficient context gracefully

    When a hybrid retrieval adapter is used, the final evidence set may be
    produced by a retrieval service that already performed fusion, reranking,
    and context optimization. This agent does not duplicate that work; it
    consumes the retrieval service's results and the context it returns.
    """

    def __init__(
        self,
        name: str = "rag-agent",
        description: str = "Retrieves authorized knowledge and produces grounded responses.",
        permissions: list[PermissionSpec] | None = None,
        retrieval_service: RetrievalService | None = None,
    ) -> None:
        super().__init__(
            name=name,
            agent_type=AgentType.RAG,
            description=description,
            permissions=permissions or [],
        )
        self._retrieval_service = retrieval_service

    def _execute(self, input_data: dict[str, Any], context: AgentExecutionContext) -> AgentResult:
        query = input_data.get("query", "")
        if not query:
            return AgentResult(
                agent_name=self.name,
                agent_type=self.agent_type,
                status=AgentExecutionStatus.FAILED,
                summary="No query provided for RAG execution",
                errors=["Query is required for RAG execution"],
            )

        if self._retrieval_service is None:
            return AgentResult(
                agent_name=self.name,
                agent_type=self.agent_type,
                status=AgentExecutionStatus.FAILED,
                summary="RAG retrieval service not configured",
                errors=["Retrieval service is required for RAG execution"],
            )

        # Build retrieval query with tenant scoping
        from aegisforge.domain.models import RetrievalQuery

        top_k = input_data.get("top_k", 5)
        similarity_threshold = input_data.get("similarity_threshold", 0.3)

        retrieval_query = RetrievalQuery(
            query=query,
            organization_id=context.organization_id,
            # Owner scope: the RAG agent may only retrieve the requesting
            # user's own chunks (mirrors REST document authorization; P0 fix
            # for the shared-default-org retrieval leak).
            user_id=context.user_id,
            top_k=top_k,
            similarity_threshold=similarity_threshold,
        )

        # Retrieve authorized content.  A failed retrieval is reported as a failed
        # task with a typed reason; it is never reported as "no results found".
        try:
            retrieval_results = self._retrieval_service.retrieve(retrieval_query)
            fallback_query = str(input_data.get("fallback_query") or "")
            if not retrieval_results and fallback_query and fallback_query != query:
                retrieval_results = self._retrieval_service.retrieve(
                    retrieval_query.model_copy(update={"query": fallback_query})
                )
                if retrieval_results:
                    query = fallback_query
        except KnowledgeRetrievalError as exc:
            logger.error("Knowledge retrieval %s for task query (org=%s)", exc.kind, context.organization_id)
            retrieval_status = "unavailable" if exc.kind in ("unavailable", "timeout") else "failed"
            return AgentResult(
                agent_name=self.name,
                agent_type=self.agent_type,
                status=AgentExecutionStatus.FAILED,
                summary=(
                    "Knowledge retrieval was unavailable; enterprise knowledge could not be searched."
                    if retrieval_status == "unavailable"
                    else "Knowledge retrieval failed; enterprise knowledge could not be searched."
                ),
                result={
                    "query": query,
                    "answer": "",
                    "citations": [],
                    "context_available": False,
                    "retrieval_status": retrieval_status,
                    "retrieval_error_kind": exc.kind,
                    "retrieval_count": 0,
                },
                evidence=[],
                errors=[f"knowledge_retrieval_{exc.kind}: {exc}"],
                confidence=0.0,
                tool_calls=[],
            )

        # Build final grounded context from the retrieval service.
        # Hybrid retrieval adapters may already perform reranking and context
        # optimization; the agent consumes the result without duplicating it.
        context_text = self._retrieval_service.build_context(
            retrieval_results,
            max_context_length=input_data.get("max_context_length", 4000),
        )

        # Build citations
        citations: list[dict[str, Any]] = []
        evidence_texts: list[str] = []

        for result in retrieval_results:
            citation = {
                "chunk_id": result.chunk_id,
                "document_id": result.document_id,
                "source": result.source,
                "provenance": result.metadata.get("provenance")
                or ("synthetic-demo" if result.metadata.get("demo") else "organization-document"),
                "score": result.score,
                "snippet": result.content[:200] + "..." if len(result.content) > 200 else result.content,
            }
            citations.append(citation)
            evidence_texts.append(result.content)

        # Handle insufficient context
        if not retrieval_results:
            return AgentResult(
                agent_name=self.name,
                agent_type=self.agent_type,
                status=AgentExecutionStatus.COMPLETED,
                summary=(
                    f"No relevant knowledge found for query: '{query}'. "
                    "The organization may need to ingest documents covering this topic."
                ),
                result={
                    "query": query,
                    "answer": "Insufficient context available to answer this question.",
                    "citations": [],
                    "context_available": False,
                    "retrieval_status": "no_results",
                    "retrieval_count": 0,
                },
                evidence=[],
                confidence=0.0,
                tool_calls=[],
            )

        # Build structured response with evidence
        answer_parts: list[str] = []
        answer_parts.append(f"Based on {len(retrieval_results)} retrieved document(s):\n")

        for i, result in enumerate(retrieval_results, 1):
            source = result.source or f"Document {result.document_id}"
            answer_parts.append(f"{i}. [{source}] (relevance: {result.score:.2f})")
            answer_parts.append(f"   {result.content[:300]}")
            answer_parts.append("")

        # Distinguish evidence from reasoning
        answer_parts.append("---")
        answer_parts.append(
            "Note: The above is based on retrieved document evidence. "
            "It reflects the content of indexed documents and should be verified "
            "against the original sources."
        )

        summary = f"Retrieved {len(retrieval_results)} relevant chunk(s) for: {query}"
        # Bounded copy of the authorized passages for answer generation.
        passages = [
            {
                "source": r.source or f"Document {r.document_id}",
                "chunk_id": r.chunk_id,
                "score": round(float(r.score), 4),
                "content": r.content[:MAX_PASSAGE_CHARS],
            }
            for r in retrieval_results[:MAX_PASSAGES]
        ]

        return AgentResult(
            agent_name=self.name,
            agent_type=self.agent_type,
            status=AgentExecutionStatus.COMPLETED,
            summary=summary,
            result={
                "query": query,
                "answer": "\n".join(answer_parts),
                "citations": citations,
                "context_available": True,
                "retrieval_status": "ok",
                "retrieval_count": len(retrieval_results),
                "passages": passages,
                "grounded_context_preview": context_text[:500] if context_text else "",
            },
            evidence=citations,
            confidence=min(1.0, max(r.score for r in retrieval_results)) if retrieval_results else 0.0,
            tool_calls=[],
        )
