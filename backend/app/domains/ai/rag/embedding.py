"""
Embedding provider abstraction and implementations.
Provides Gemini embedding integration and deterministic testing adapter.
"""
import math
import hashlib
import asyncio
import os
from abc import ABC, abstractmethod
from typing import List, Optional
import structlog
from app.core.config import settings
from .arabic_normalizer import normalize_arabic_searchable

logger = structlog.get_logger(__name__)


class EmbeddingProviderError(Exception):
    """Raised when an embedding provider fails to initialize or generate embeddings."""
    pass


class BaseEmbeddingProvider(ABC):
    """Abstract interface for text embedding generation."""

    @property
    @abstractmethod
    def model_name(self) -> str:
        """Name of the embedding model."""
        pass

    @property
    @abstractmethod
    def model_version(self) -> str:
        """Version tag of the embedding model."""
        pass

    @property
    @abstractmethod
    def dimension(self) -> int:
        """Vector output dimensionality."""
        pass

    @abstractmethod
    async def embed_text(self, text: str) -> List[float]:
        """Generate a normalized embedding vector for single text input."""
        pass

    @abstractmethod
    async def embed_batch(self, texts: List[str]) -> List[List[float]]:
        """Generate normalized embedding vectors for a batch of text inputs."""
        pass


class DeterministicEmbeddingProvider(BaseEmbeddingProvider):
    """
    Deterministic pseudo-embedding provider for testing, evaluation,
    and offline operation without external API calls or fees.
    """

    def __init__(self, dimension: int = 768, version: str = "v1-deterministic"):
        self._dim = dimension
        self._version = version

    @property
    def model_name(self) -> str:
        return "deterministic-hash-embedder"

    @property
    def model_version(self) -> str:
        return self._version

    @property
    def dimension(self) -> int:
        return self._dim

    async def embed_text(self, text: str) -> List[float]:
        return self._compute_vector(text)

    async def embed_batch(self, texts: List[str]) -> List[List[float]]:
        return [self._compute_vector(t) for t in texts]

    def _compute_vector(self, text: str) -> List[float]:
        """Computes a unit-normalized vector with semantic term density."""
        cleaned = normalize_arabic_searchable(text)
        if not cleaned:
            return [0.0] * self._dim

        words = cleaned.split()
        vec = [0.0] * self._dim

        for w in words:
            digest = hashlib.sha256(w.encode("utf-8")).digest()
            bucket = int.from_bytes(digest[:4], "big") % self._dim
            sign = 1.0 if digest[4] % 2 == 0 else -1.0
            vec[bucket] += sign

        full_digest = hashlib.sha256(cleaned.encode("utf-8")).digest()
        for i in range(min(32, self._dim)):
            vec[i] += (full_digest[i] / 255.0) - 0.5

        norm = math.sqrt(sum(x * x for x in vec))
        if norm > 0.0:
            return [round(x / norm, 6) for x in vec]
        return [0.0] * self._dim


class GeminiEmbeddingProvider(BaseEmbeddingProvider):
    """Production Google Gemini embedding provider with dimension validation and retry."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: str = "models/gemini-embedding-001",
        dimension: int = 768
    ):
        self._api_key = (api_key or getattr(settings, "GEMINI_API_KEY", "") or "").strip()
        if not self._api_key:
            raise EmbeddingProviderError("Missing GEMINI_API_KEY for Gemini embedding provider.")
        self._model = model
        self._dim = dimension
        self._version = "001"

    @property
    def model_name(self) -> str:
        return self._model

    @property
    def model_version(self) -> str:
        return self._version

    @property
    def dimension(self) -> int:
        return self._dim

    def _validate_vector(self, vec: List[float]) -> List[float]:
        if not vec or len(vec) != self._dim:
            raise EmbeddingProviderError(f"Dimension mismatch: expected {self._dim}, got {len(vec) if vec else 0}")
        if any(math.isnan(x) or math.isinf(x) for x in vec):
            raise EmbeddingProviderError("Vector contains NaN or Infinite value.")
        norm = math.sqrt(sum(x * x for x in vec))
        if norm > 0.0:
            return [x / norm for x in vec]
        return vec

    async def embed_text(self, text: str, task_type: str = "retrieval_query") -> List[float]:
        if not text or not text.strip():
            return [0.0] * self._dim
        batch = await self.embed_batch([text], task_type=task_type)
        return batch[0] if batch else [0.0] * self._dim

    async def embed_batch(self, texts: List[str], task_type: str = "retrieval_document") -> List[List[float]]:
        if not texts:
            return []
        cleaned_texts = [t if (t and t.strip()) else "empty" for t in texts]
        import google.generativeai as genai
        genai.configure(api_key=self._api_key, transport="rest")
        results = []
        for i in range(0, len(cleaned_texts), 10):
            sub_texts = cleaned_texts[i:i + 10]
            last_err = None
            for attempt in range(3):
                try:
                    resp = genai.embed_content(
                        model=self._model, content=sub_texts,
                        task_type=task_type, output_dimensionality=self._dim
                    )
                    embeddings = resp.get("embedding", [])
                    if embeddings and isinstance(embeddings[0], list):
                        for emb in embeddings:
                            results.append(self._validate_vector(emb))
                    elif embeddings and isinstance(embeddings[0], (int, float)):
                        results.append(self._validate_vector(embeddings))
                    break
                except EmbeddingProviderError:
                    raise
                except Exception as e:
                    last_err = e
                    if attempt < 2:
                        await asyncio.sleep(0.5 * (2 ** attempt))
            else:
                raise EmbeddingProviderError(f"Gemini embedding API failed after retries: {last_err}")
        return results


def get_embedding_provider(allow_test_fallback: bool = True, force_real: bool = False) -> BaseEmbeddingProvider:
    """Returns active embedding provider. When force_real=True, uses Gemini."""
    key = getattr(settings, "GEMINI_API_KEY", None) or os.getenv("GEMINI_API_KEY")
    if force_real or (key and not allow_test_fallback):
        if not key or key.startswith("test_") or "mock" in key:
            raise EmbeddingProviderError("Valid GEMINI_API_KEY required for real embedding provider.")
        return GeminiEmbeddingProvider(api_key=key, model="models/gemini-embedding-001", dimension=768)

    is_prod = getattr(settings, "ENVIRONMENT", "").lower() == "production"
    if is_prod:
        if not key or key.startswith("test_") or "mock" in key:
            raise EmbeddingProviderError("Production environment requires a valid GEMINI_API_KEY.")
        return GeminiEmbeddingProvider(api_key=key, model="models/gemini-embedding-001", dimension=768)

    is_test = getattr(settings, "TESTING", False) or os.getenv("TESTING", "").lower() in ("true", "1", "yes")
    if key and not is_test and not key.startswith("test_") and "fake" not in key:
        return GeminiEmbeddingProvider(api_key=key, model="models/gemini-embedding-001", dimension=768)

    if allow_test_fallback:
        return DeterministicEmbeddingProvider()

    raise EmbeddingProviderError("No valid embedding provider configured.")
