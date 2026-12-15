"""
Domain service for Knowledge Document management, chunking, and embedding persistence.
"""
from typing import List, Optional, Tuple, Dict, Any
from uuid import UUID, uuid4
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, delete, text
import structlog

from .models import KnowledgeDocument, KnowledgeChunk
import app.domains.projects.models  # noqa: F401 - Register Project model in SQLAlchemy metadata
from app.api.dependencies.tenant import set_tenant_session_context
from .ingestion import DocumentExtractor, DocumentIngestionError
from .chunking import SemanticChunker
from .embedding import BaseEmbeddingProvider, get_embedding_provider
from .cache import rag_cache
from .service_generation import increment_tenant_retrieval_generation

logger = structlog.get_logger(__name__)


class KnowledgeDocumentService:
    """Manages document lifecycle, chunking, and vector persistence."""

    def __init__(self, embedder: Optional[BaseEmbeddingProvider] = None):
        self.chunker = SemanticChunker()
        self.embedder = embedder or get_embedding_provider()

    async def ingest_document(
        self,
        session: AsyncSession,
        project_id: UUID,
        title: str,
        content: str,
        source_type: str = "document",
        source_id: Optional[str] = None,
        file_type: Optional[str] = "txt",
        file_size_bytes: Optional[int] = None,
        metadata_info: Optional[Dict[str, Any]] = None
    ) -> KnowledgeDocument:
        """Normalizes, deduplicates, chunks, embeds, and stores a document."""
        normalized = DocumentExtractor.normalize_text(content)
        if not normalized or len(normalized.strip()) < 5:
            raise DocumentIngestionError("Document text is empty or too short.")

        content_hash = DocumentExtractor.compute_hash(normalized)

        # Check for existing document with same content_hash in this project
        stmt = select(KnowledgeDocument).where(
            KnowledgeDocument.project_id == project_id,
            KnowledgeDocument.content_hash == content_hash
        )
        res = await session.execute(stmt)
        existing = res.scalar_one_or_none()
        if existing:
            # Already indexed and identical; return existing to avoid duplicate indexing
            return existing

        # Create new document record
        doc = KnowledgeDocument(
            id=uuid4(),
            project_id=project_id,
            title=title.strip(),
            source_type=source_type,
            source_id=source_id,
            raw_content=normalized,
            content_hash=content_hash,
            file_type=file_type,
            file_size_bytes=file_size_bytes or len(content.encode("utf-8")),
            metadata_info=metadata_info or {},
            ingestion_status="processing"
        )
        session.add(doc)
        await session.flush()
        doc_id = doc.id

        # Chunk and embed
        try:
            chunks = self.chunker.chunk(normalized, source_metadata={"title": title, "source_type": source_type})
            chunk_texts = [c.content for c in chunks]
            embeddings = await self.embedder.embed_batch(chunk_texts)

            for i, chunk in enumerate(chunks):
                emb = embeddings[i] if i < len(embeddings) else None
                kchunk = KnowledgeChunk(
                    id=uuid4(),
                    project_id=project_id,
                    document_id=doc_id,
                    chunk_index=chunk.chunk_index,
                    content=chunk.content,
                    token_count=chunk.token_count,
                    embedding=emb,
                    embedding_model=self.embedder.model_name,
                    embedding_version=self.embedder.model_version,
                    metadata_info=chunk.metadata_info
                )
                session.add(kchunk)

            doc.ingestion_status = "indexed"
            await increment_tenant_retrieval_generation(session, project_id)
            await session.commit()
            await set_tenant_session_context(session, project_id)
            await session.refresh(doc)
            rag_cache.invalidate_tenant(project_id)
            return doc
        except Exception as e:
            await session.rollback()
            logger.error("Failed to process chunks and embeddings", error=str(e), doc_id=str(doc_id))
            # Mark document as failed
            await set_tenant_session_context(session, project_id)
            doc.ingestion_status = "failed"
            doc.error_message = str(e)
            session.add(doc)
            await session.commit()
            raise

    async def list_documents(
        self,
        session: AsyncSession,
        project_id: UUID,
        skip: int = 0,
        limit: int = 50
    ) -> List[KnowledgeDocument]:
        """Lists active documents for a project tenant."""
        stmt = (
            select(KnowledgeDocument)
            .where(KnowledgeDocument.project_id == project_id)
            .order_by(KnowledgeDocument.created_at.desc())
            .offset(skip)
            .limit(limit)
        )
        res = await session.execute(stmt)
        return list(res.scalars().all())

    async def get_document(
        self,
        session: AsyncSession,
        project_id: UUID,
        document_id: UUID
    ) -> Optional[KnowledgeDocument]:
        """Fetches a document guaranteeing tenant isolation."""
        stmt = select(KnowledgeDocument).where(
            KnowledgeDocument.id == document_id,
            KnowledgeDocument.project_id == project_id
        )
        res = await session.execute(stmt)
        return res.scalar_one_or_none()

    async def delete_document(
        self,
        session: AsyncSession,
        project_id: UUID,
        document_id: UUID
    ) -> bool:
        """Deletes a document and its cascading chunks within tenant boundary."""
        doc = await self.get_document(session, project_id, document_id)
        if not doc:
            return False
        await session.delete(doc)
        await increment_tenant_retrieval_generation(session, project_id)
        await session.commit()
        rag_cache.invalidate_tenant(project_id)
        return True

    async def set_document_status(
        self,
        session: AsyncSession,
        project_id: UUID,
        document_id: UUID,
        is_active: bool
    ) -> bool:
        """Updates document active status and invalidates tenant cache."""
        doc = await self.get_document(session, project_id, document_id)
        if not doc:
            return False
        doc.is_active = is_active
        await increment_tenant_retrieval_generation(session, project_id)
        await session.commit()
        rag_cache.invalidate_tenant(project_id)
        return True

    async def reindex_project_documents(
        self,
        session: AsyncSession,
        project_id: UUID
    ) -> int:
        """Re-chunks and re-embeds all active documents for a project."""
        docs = await self.list_documents(session, project_id, limit=200)
        reindexed_count = 0
        for doc in docs:
            # Delete existing chunks for document
            await session.execute(
                delete(KnowledgeChunk).where(
                    KnowledgeChunk.project_id == project_id,
                    KnowledgeChunk.document_id == doc.id
                )
            )
            chunks = self.chunker.chunk(doc.raw_content, source_metadata={"title": doc.title})
            chunk_texts = [c.content for c in chunks]
            embeddings = await self.embedder.embed_batch(chunk_texts)
            for i, chunk in enumerate(chunks):
                emb = embeddings[i] if i < len(embeddings) else None
                session.add(KnowledgeChunk(
                    id=uuid4(),
                    project_id=project_id,
                    document_id=doc.id,
                    chunk_index=chunk.chunk_index,
                    content=chunk.content,
                    token_count=chunk.token_count,
                    embedding=emb,
                    embedding_model=self.embedder.model_name,
                    embedding_version=self.embedder.model_version,
                    metadata_info=chunk.metadata_info
                ))
            doc.ingestion_status = "indexed"
            reindexed_count += 1
        await increment_tenant_retrieval_generation(session, project_id)
        await session.commit()
        rag_cache.invalidate_tenant(project_id)
        return reindexed_count
