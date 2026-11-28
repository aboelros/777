"""
Tenant-Scoped Retrieval and Query Embedding Cache.
Guarantees zero cross-tenant key collisions, exact serialization, and generation consistency.
"""
import hashlib
import time
from typing import Dict, List, Optional, Tuple
from uuid import UUID
from .schemas import RetrievalResult


class TenantRAGCache:
    """In-memory tenant-scoped cache for RAG results and embeddings with generation tracking."""

    def __init__(self, max_entries_per_tenant: int = 250):
        # project_id -> {query_hash: (RetrievalResult, generation, expiry_timestamp)}
        self._retrieval_cache: Dict[UUID, Dict[str, Tuple[RetrievalResult, int, float]]] = {}
        # query_hash -> (embedding_vector, expiry_timestamp)
        self._embedding_cache: Dict[str, Tuple[List[float], float]] = {}
        self.max_entries_per_tenant = max_entries_per_tenant

    @staticmethod
    def _hash_retrieval_key(
        query: str,
        top_k: int = 4,
        semantic_weight: float = 0.6,
        min_similarity_threshold: float = 0.15,
        provider: str = "deterministic",
        model_name: str = "deterministic-v1",
        model_version: str = "1.0.0",
        dimension: int = 768,
        normalizer_version: str = "v1"
    ) -> str:
        """Deterministic exact representation without lossy float formatting."""
        exact_sem = repr(float(semantic_weight))
        exact_thresh = repr(float(min_similarity_threshold))
        exact_text = query.strip()  # preserve exact casing / SKU tokens
        key_raw = (
            f"{exact_text}|top_k={top_k}|sw={exact_sem}|th={exact_thresh}|"
            f"prov={provider}|m={model_name}|v={model_version}|dim={dimension}|norm={normalizer_version}"
        )
        return hashlib.sha256(key_raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _hash_embedding_key(
        text: str,
        provider: str = "deterministic",
        model_name: str = "deterministic-v1",
        model_version: str = "1.0.0",
        dimension: int = 768
    ) -> str:
        """Hash for query embedding caching (tenant-independent)."""
        key_raw = f"{text.strip()}|prov={provider}|m={model_name}|v={model_version}|dim={dimension}"
        return hashlib.sha256(key_raw.encode("utf-8")).hexdigest()

    def get_retrieval(
        self,
        project_id: UUID,
        query: str,
        current_generation: int = 1,
        top_k: int = 4,
        semantic_weight: float = 0.6,
        min_similarity_threshold: float = 0.15,
        provider: str = "deterministic",
        model_name: str = "deterministic-v1",
        model_version: str = "1.0.0",
        dimension: int = 768,
        normalizer_version: str = "v1"
    ) -> Optional[RetrievalResult]:
        """Returns cached retrieval result strictly matching project_id and valid generation."""
        tenant_entries = self._retrieval_cache.get(project_id)
        if not tenant_entries:
            return None
        q_hash = self._hash_retrieval_key(
            query=query, top_k=top_k, semantic_weight=semantic_weight,
            min_similarity_threshold=min_similarity_threshold,
            provider=provider, model_name=model_name, model_version=model_version,
            dimension=dimension, normalizer_version=normalizer_version
        )
        entry = tenant_entries.get(q_hash)
        if not entry:
            return None
        result, gen, expiry = entry
        # Generation check: reject if tenant generation moved forward
        if gen < current_generation:
            del tenant_entries[q_hash]
            return None
        if time.time() > expiry:
            del tenant_entries[q_hash]
            return None
        return result

    def set_retrieval(
        self,
        project_id: UUID,
        query: str,
        result: RetrievalResult,
        current_generation: int = 1,
        top_k: int = 4,
        semantic_weight: float = 0.6,
        min_similarity_threshold: float = 0.15,
        provider: str = "deterministic",
        model_name: str = "deterministic-v1",
        model_version: str = "1.0.0",
        dimension: int = 768,
        normalizer_version: str = "v1",
        ttl_seconds: int = 300
    ) -> None:
        """Stores retrieval result tagged with tenant retrieval generation."""
        if project_id not in self._retrieval_cache:
            self._retrieval_cache[project_id] = {}
        tenant_entries = self._retrieval_cache[project_id]
        if len(tenant_entries) >= self.max_entries_per_tenant:
            oldest_key = next(iter(tenant_entries))
            del tenant_entries[oldest_key]
        q_hash = self._hash_retrieval_key(
            query=query, top_k=top_k, semantic_weight=semantic_weight,
            min_similarity_threshold=min_similarity_threshold,
            provider=provider, model_name=model_name, model_version=model_version,
            dimension=dimension, normalizer_version=normalizer_version
        )
        tenant_entries[q_hash] = (result, current_generation, time.time() + ttl_seconds)

    def invalidate_tenant(self, project_id: UUID) -> int:
        """Purges cached query results for a specific project tenant."""
        evicted = self._retrieval_cache.pop(project_id, None)
        return len(evicted) if evicted else 0

    def get_embedding(
        self,
        text: str,
        provider: str = "deterministic",
        model_name: str = "deterministic-v1",
        model_version: str = "1.0.0",
        dimension: int = 768
    ) -> Optional[List[float]]:
        """Returns cached embedding for identical normalized text string and model parameters."""
        q_hash = self._hash_embedding_key(text, provider, model_name, model_version, dimension)
        entry = self._embedding_cache.get(q_hash)
        if not entry:
            return None
        vec, expiry = entry
        if time.time() > expiry:
            del self._embedding_cache[q_hash]
            return None
        return vec

    def set_embedding(
        self,
        text: str,
        vector: List[float],
        provider: str = "deterministic",
        model_name: str = "deterministic-v1",
        model_version: str = "1.0.0",
        dimension: int = 768,
        ttl_seconds: int = 3600
    ) -> None:
        """Caches embedding vector for identical query text reuse."""
        if len(self._embedding_cache) >= 5000:
            oldest_key = next(iter(self._embedding_cache))
            del self._embedding_cache[oldest_key]
        q_hash = self._hash_embedding_key(text, provider, model_name, model_version, dimension)
        self._embedding_cache[q_hash] = (vector, time.time() + ttl_seconds)

    def clear(self) -> None:
        """Flushes all caches."""
        self._retrieval_cache.clear()
        self._embedding_cache.clear()


# Global singleton instance
rag_cache = TenantRAGCache()
