"""
Celery tasks for background Knowledge Document ingestion and embedding generation.
Enforces strict project-level tenant context isolation.
"""
from uuid import UUID
from celery import shared_task
import asyncio
import structlog
from app.core.tenant_session import tenant_database_session

logger = structlog.get_logger(__name__)


@shared_task(name="rag_process_document_background", bind=True, max_retries=3)
def rag_process_document_background(
    self,
    project_id: str,
    title: str,
    content: str,
    source_type: str = "document",
    source_id: str = None,
    file_type: str = "txt",
    file_size_bytes: int = None
):
    """
    Background worker task to chunk and embed documents asynchronously.
    Enforces transaction-local tenant context inside PostgreSQL.
    """
    from app.domains.ai.rag.service_document import KnowledgeDocumentService

    async def _run():
        async with tenant_database_session(project_id) as db:
            service = KnowledgeDocumentService()
            doc = await service.ingest_document(
                session=db,
                project_id=UUID(project_id),
                title=title,
                content=content,
                source_type=source_type,
                source_id=source_id,
                file_type=file_type,
                file_size_bytes=file_size_bytes
            )
            logger.info("RAG document processed via Celery", doc_id=str(doc.id), project_id=project_id)
            return str(doc.id)

    try:
        return asyncio.run(_run())
    except Exception as exc:
        logger.error("RAG background document processing failed", error=str(exc), project_id=project_id)
        raise self.retry(exc=exc, countdown=2 ** self.request.retries)


@shared_task(name="rag_reindex_project_background", bind=True, max_retries=2)
def rag_reindex_project_background(self, project_id: str):
    """Reindexes all knowledge documents for a tenant in background."""
    from app.domains.ai.rag.service_document import KnowledgeDocumentService

    async def _run():
        async with tenant_database_session(project_id) as db:
            service = KnowledgeDocumentService()
            count = await service.reindex_project_documents(db, UUID(project_id))
            logger.info("RAG project reindexed via Celery", count=count, project_id=project_id)
            return count

    try:
        return asyncio.run(_run())
    except Exception as exc:
        logger.error("RAG background reindexing failed", error=str(exc), project_id=project_id)
        raise self.retry(exc=exc, countdown=3)
