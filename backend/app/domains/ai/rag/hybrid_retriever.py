"""
Hybrid Retrieval Engine combining PostgreSQL Vector Similarity and Full-Text Search.
Supports Arabic normalization, Arabizi expansion, and cross-lingual matching.
"""
import re
from typing import List, Dict, Any, Optional
from uuid import UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text
import structlog

from .embedding import BaseEmbeddingProvider, EmbeddingProviderError, get_embedding_provider
from .arabic_normalizer import normalize_arabic_searchable, build_search_tokens
from .schemas import KnowledgeChunk, RetrievalResult, SourceReference
from .cache import rag_cache
from .service_generation import get_tenant_retrieval_generation
from .evidence_verifier import EvidenceVerifier
from .conflict_detector import PolicyConflictDetector

logger = structlog.get_logger(__name__)


class HybridRetriever:
    """Executes multilingual hybrid vector + full-text search partitioned by project_id."""

    def __init__(
        self,
        embedder: Optional[BaseEmbeddingProvider] = None,
        strict_embedding_match: bool = False
    ):
        self.embedder = embedder or get_embedding_provider()
        self.strict_embedding_match = strict_embedding_match

    async def retrieve(
        self,
        session: AsyncSession,
        project_id: UUID,
        query: str,
        top_k: int = 4,
        semantic_weight: float = 0.6,
        min_similarity_threshold: float = 0.15
    ) -> RetrievalResult:
        cleaned_query = (query or "").strip()
        if not cleaned_query:
            return RetrievalResult(query=query, has_sufficient_evidence=False, formatted_context="Empty query provided.")

        m_name = getattr(self.embedder, "model_name", "deterministic-v1")
        m_version = getattr(self.embedder, "model_version", "1.0.0")
        dim = getattr(self.embedder, "dimension", 768)
        current_gen = await get_tenant_retrieval_generation(session, project_id)

        # Check tenant-partitioned retrieval cache with generation and parameter sensitivity
        cached = rag_cache.get_retrieval(
            project_id=project_id, query=cleaned_query, current_generation=current_gen,
            top_k=top_k, semantic_weight=semantic_weight, min_similarity_threshold=min_similarity_threshold,
            model_name=m_name, model_version=m_version, dimension=dim
        )
        if cached is not None:
            return cached

        # Multilingual and Arabic expansion
        search_tokens = build_search_tokens(cleaned_query)
        safe_tokens = [re.sub(r"[^\w]", "", t) for t in search_tokens if re.sub(r"[^\w]", "", t)]
        tsquery_simple = " | ".join(safe_tokens) if safe_tokens else ""

        # Query embedding with text cache (tenant-independent)
        cached_vec = rag_cache.get_embedding(cleaned_query, model_name=m_name, model_version=m_version, dimension=dim)
        is_degraded = False
        try:
            if cached_vec is not None:
                query_vector = cached_vec
            else:
                query_vector = await self.embedder.embed_text(cleaned_query)
                rag_cache.set_embedding(cleaned_query, query_vector, model_name=m_name, model_version=m_version, dimension=dim)
        except Exception as emb_err:
            logger.warning("Embedding provider unavailable; falling back to zero-vector", error=str(emb_err))
            query_vector = [0.0] * dim
            is_degraded = True

        # Database-level hybrid query combining cosine_similarity and dual FTS
        sql = text("""
            WITH vector_matches AS (
                SELECT
                    kc.id AS chunk_id,
                    kc.document_id,
                    kc.project_id,
                    kc.chunk_index,
                    kc.content,
                    kd.title,
                    kd.source_type,
                    kd.metadata_info,
                    kc.embedding_model,
                    CASE
                        WHEN (kc.embedding IS NOT NULL
                              AND kc.embedding_model IS NOT NULL
                              AND kc.embedding_model = :expected_model
                              AND array_length(kc.embedding, 1) = :expected_dim)
                        THEN COALESCE(public.cosine_similarity(kc.embedding, :query_vec), 0.0)
                        ELSE 0.0
                    END AS vec_score,
                    GREATEST(
                        ts_rank(to_tsvector('english', kc.content), plainto_tsquery('english', :text_query)),
                        CASE WHEN :tsquery_simple <> ''
                             THEN GREATEST(
                                 ts_rank(to_tsvector('simple', kc.content), to_tsquery('simple', :tsquery_simple)),
                                 ts_rank(to_tsvector('english', kc.content), to_tsquery('english', :tsquery_simple))
                             )
                             ELSE 0.0 END
                    ) AS text_score
                FROM public.knowledge_chunks kc
                JOIN public.knowledge_documents kd ON kc.document_id = kd.id
                WHERE kc.project_id = :pid
                  AND kd.is_active = true
                  AND (kc.embedding IS NULL OR array_length(kc.embedding, 1) = :expected_dim)
            )
            SELECT
                chunk_id, document_id, project_id, chunk_index, content,
                title, source_type, metadata_info, embedding_model, vec_score, text_score,
                ((:sem_weight * vec_score) + ((1.0 - :sem_weight) * LEAST(text_score, 1.0))) AS hybrid_score
            FROM vector_matches
            ORDER BY hybrid_score DESC, chunk_id ASC
            LIMIT :fetch_limit;
        """)

        result = await session.execute(
            sql,
            {
                "pid": str(project_id),
                "query_vec": query_vector,
                "text_query": cleaned_query,
                "tsquery_simple": tsquery_simple,
                "expected_dim": self.embedder.dimension,
                "expected_model": m_name,
                "sem_weight": semantic_weight,
                "fetch_limit": top_k * 3,
            }
        )
        rows = result.fetchall()

        if rows:
            incompatible = [r for r in rows if (r.embedding_model is None or r.embedding_model != m_name)]
            if incompatible:
                if self.strict_embedding_match:
                    model_labels = {r.embedding_model or "UNKNOWN_OR_NULL" for r in incompatible}
                    raise EmbeddingProviderError(
                        f"Embedding model mismatch: query provider '{m_name}' "
                        f"cannot establish vector compatibility with chunk model(s): {model_labels}"
                    )
                logger.warning(
                    "Embedding metadata incompatible; vector scoring disabled, relying on lexical search",
                    query_model=m_name,
                    incompatible_count=len(incompatible)
                )
                if len(incompatible) == len(rows):
                    is_degraded = True

        if not rows:
            return RetrievalResult(
                query=query, has_sufficient_evidence=False,
                formatted_context="No verified business documentation available.",
                retrieval_mode="lexical_degraded" if is_degraded else "semantic_hybrid"
            )

        ranked = self._rerank(rows, cleaned_query, search_tokens)
        top_score = ranked[0]["score"] if ranked else 0.0
        effective_floor = max(min_similarity_threshold, top_score * 0.65) if top_score >= 0.80 else min_similarity_threshold
        has_active_policy = any(r.get("policy_status") == "active" and r["score"] >= effective_floor for r in ranked)
        top_candidates = [
            r for r in ranked
            if r["score"] >= effective_floor and not (has_active_policy and r.get("policy_status") == "superseded")
        ][:top_k]
        top_candidates = self._ensure_multi_intent_coverage(
            cleaned_query, ranked, top_candidates, top_k, min_similarity_threshold, has_active_policy
        )

        if not top_candidates:
            return RetrievalResult(
                query=query, has_sufficient_evidence=False,
                formatted_context="No relevant verified business documentation found.",
                retrieval_mode="lexical_degraded" if is_degraded else "semantic_hybrid"
            )

        chunks: List[KnowledgeChunk] = []
        sources: List[SourceReference] = []
        context_blocks: List[str] = []
        seen_docs = set()

        for c in top_candidates:
            chunks.append(KnowledgeChunk(
                chunk_id=c["chunk_id"], document_id=c["document_id"], project_id=c["project_id"],
                title=c["title"], text=c["content"], chunk_index=c["chunk_index"], vector=None
            ))
            if c["document_id"] not in seen_docs:
                sources.append(SourceReference(
                    document_id=c["document_id"], title=c["title"], relevance_score=round(c["score"], 3)
                ))
                seen_docs.add(c["document_id"])
            context_blocks.append(f"[Source: {c['title']} ({c['source_type']})]\n{c['content']}")

        # Check cross-document conflicts
        is_conflicting = PolicyConflictDetector.detect_conflicts(top_candidates, cleaned_query)

        # Verify factual alignment and detect query ambiguity or out-of-scope intent
        evidence_eval = EvidenceVerifier.verify(cleaned_query, top_candidates)
        has_sufficient = evidence_eval.has_sufficient_evidence and not is_conflicting

        final_result = RetrievalResult(
            query=query, chunks=chunks, sources=sources, has_sufficient_evidence=has_sufficient,
            requires_clarification=evidence_eval.requires_clarification, is_conflicting=is_conflicting,
            rejection_reason=evidence_eval.rejection_reason, formatted_context="\n\n".join(context_blocks),
            retrieval_mode="lexical_degraded" if is_degraded else "semantic_hybrid"
        )
        rag_cache.set_retrieval(
            project_id=project_id, query=cleaned_query, result=final_result, current_generation=current_gen,
            top_k=top_k, semantic_weight=semantic_weight, min_similarity_threshold=min_similarity_threshold,
            model_name=m_name, model_version=m_version, dimension=dim
        )
        return final_result

    def _rerank(self, rows: list, query: str, search_tokens: List[str]) -> List[Dict[str, Any]]:
        query_lower = query.lower()
        boosted = []

        for r in rows:
            content_lower = r.content.lower()
            content_searchable = normalize_arabic_searchable(r.content).lower()
            base_score = float(r.hybrid_score or 0.0)

            # Substring boost
            if query_lower in content_lower:
                base_score += 0.35

            # Search tokens overlap boost
            if search_tokens:
                matches = sum(1 for t in search_tokens if t in content_searchable)
                denom = min(float(len(search_tokens)), 4.0)
                overlap_ratio = min(1.0, matches / denom) if denom > 0 else 0.0
                base_score += 0.30 * overlap_ratio

            if r.source_type in ("policy", "faq", "catalog"):
                base_score += 0.05

            meta = getattr(r, "metadata_info", None) or {}
            policy_status = meta.get("policy_status") if isinstance(meta, dict) else None
            if policy_status == "superseded":
                base_score *= 0.35
            elif policy_status == "active":
                base_score += 0.08

            boosted.append({
                "chunk_id": r.chunk_id, "document_id": r.document_id,
                "project_id": r.project_id, "chunk_index": r.chunk_index,
                "content": r.content, "title": r.title,
                "source_type": r.source_type, "score": base_score,
                "policy_status": policy_status,
            })

        boosted.sort(key=lambda x: (-x["score"], str(x["chunk_id"])))
        return boosted

    @staticmethod
    def _ensure_multi_intent_coverage(
        query: str,
        ranked: List[Dict[str, Any]],
        top_candidates: List[Dict[str, Any]],
        top_k: int,
        min_similarity_threshold: float,
        has_active_policy: bool,
    ) -> List[Dict[str, Any]]:
        """Bounded multi-intent promotion: ensures each distinct policy intent in a multi-intent query has coverage."""
        q_low = query.lower()
        intent_specs = {
            "shipping": (("shipping", "delivery", "شحن", "توصيل"), ("shipping", "delivery", "شحن", "توصيل")),
            "payment": (("pay", "cod", "cash on delivery", "visa", "instapay", "دفع", "كاش"), ("payment", "cod", "cash on delivery", "instapay", "الدفع")),
            "warranty": (("warranty", "ضمان", "كفالة"), ("warranty", "ضمان", "كفالة")),
            "return": (("return", "refund", "استرجاع", "استرداد"), ("return", "refund", "استرجاع", "استرداد")),
        }
        active_intents = [
            name for name, (q_terms, _) in intent_specs.items()
            if any(t in q_low for t in q_terms)
        ]
        if len(active_intents) < 2:
            return top_candidates

        result = list(top_candidates)
        seen_docs = {c["document_id"] for c in result}
        max_budget = min(top_k + 1, 6)

        for intent in active_intents:
            if len(result) >= max_budget:
                break
            _, doc_terms = intent_specs[intent]
            already_covered = any(
                any(dt in f"{c.get('title', '')} {c.get('content', '')}".lower() for dt in doc_terms)
                for c in result
            )
            if already_covered:
                continue
            for cand in ranked:
                if cand["document_id"] in seen_docs:
                    continue
                if cand["score"] < min_similarity_threshold:
                    continue
                if has_active_policy and cand.get("policy_status") == "superseded":
                    continue
                c_text = f"{cand.get('title', '')} {cand.get('content', '')}".lower()
                if any(dt in c_text for dt in doc_terms):
                    result.append(cand)
                    seen_docs.add(cand["document_id"])
                    break

        return result
