"""
FastAPI REST API endpoints for tenant-isolated RAG Knowledge Base management.
"""
from typing import List, Any
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, status, UploadFile, File, Query
from sqlalchemy.ext.asyncio import AsyncSession
import structlog

from app.core.database import get_db
from app.core.context import TenantContext
from app.api.dependencies.tenant import get_tenant_context, training_editor
from app.domains.ai.rag.service_document import KnowledgeDocumentService
from app.domains.ai.rag.ingestion import DocumentExtractor, DocumentIngestionError
from app.domains.ai.rag.hybrid_retriever import HybridRetriever
from app.domains.ai.rag.schemas_api import (
    DocumentTextIngestRequest,
    KnowledgeDocumentResponse,
    RetrievalQueryRequest,
    RetrievalQueryResponse,
    RetrievedSourceResponse,
    RetrievedChunkResponse
)

router = APIRouter()
logger = structlog.get_logger(__name__)


@router.post("/{project_id}/documents/upload", response_model=KnowledgeDocumentResponse, status_code=status.HTTP_201_CREATED)
async def upload_document_file(
    project_id: UUID,
    file: UploadFile = File(...),
    tenant: TenantContext = Depends(training_editor),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """Uploads and ingests a TXT, DOCX, or PDF document file for the project."""
    content_bytes = await file.read()
    try:
        text, file_type, size_bytes = DocumentExtractor.extract(content_bytes, file.filename or "uploaded.txt")
    except DocumentIngestionError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    service = KnowledgeDocumentService()
    doc = await service.ingest_document(
        session=db,
        project_id=tenant.project_id,
        title=file.filename or "Uploaded Document",
        content=text,
        source_type="document",
        file_type=file_type,
        file_size_bytes=size_bytes,
        metadata_info={"filename": file.filename, "content_type": file.content_type}
    )
    return doc


@router.post("/{project_id}/documents/text", response_model=KnowledgeDocumentResponse, status_code=status.HTTP_201_CREATED)
async def ingest_document_text(
    project_id: UUID,
    request: DocumentTextIngestRequest,
    tenant: TenantContext = Depends(training_editor),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """Directly ingests structured text, policy, or FAQ for the project."""
    service = KnowledgeDocumentService()
    try:
        doc = await service.ingest_document(
            session=db,
            project_id=tenant.project_id,
            title=request.title,
            content=request.content,
            source_type=request.source_type,
            source_id=request.source_id,
            file_type="text",
            metadata_info=request.metadata_info
        )
        return doc
    except DocumentIngestionError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.get("/{project_id}/documents", response_model=List[KnowledgeDocumentResponse])
async def list_project_documents(
    project_id: UUID,
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    tenant: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """Lists all knowledge documents belonging to the project."""
    service = KnowledgeDocumentService()
    return await service.list_documents(db, tenant.project_id, skip=skip, limit=limit)


@router.get("/{project_id}/documents/{document_id}", response_model=KnowledgeDocumentResponse)
async def get_project_document(
    project_id: UUID,
    document_id: UUID,
    tenant: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """Retrieves single document metadata and ingestion status."""
    service = KnowledgeDocumentService()
    doc = await service.get_document(db, tenant.project_id, document_id)
    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
    return doc


@router.delete("/{project_id}/documents/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_project_document(
    project_id: UUID,
    document_id: UUID,
    tenant: TenantContext = Depends(training_editor),
    db: AsyncSession = Depends(get_db)
) -> None:
    """Deletes a document and all cascading chunks."""
    service = KnowledgeDocumentService()
    deleted = await service.delete_document(db, tenant.project_id, document_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")


@router.post("/{project_id}/reindex", status_code=status.HTTP_200_OK)
async def reindex_project_documents(
    project_id: UUID,
    tenant: TenantContext = Depends(training_editor),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """Triggers synchronous or background re-indexing of all tenant documents."""
    service = KnowledgeDocumentService()
    count = await service.reindex_project_documents(db, tenant.project_id)
    return {"status": "success", "reindexed_count": count}


@router.post("/{project_id}/retrieve", response_model=RetrievalQueryResponse)
async def test_retrieval(
    project_id: UUID,
    request: RetrievalQueryRequest,
    tenant: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """Tests hybrid semantic and keyword retrieval against project knowledge."""
    retriever = HybridRetriever()
    res = await retriever.retrieve(
        session=db,
        project_id=tenant.project_id,
        query=request.query,
        min_similarity_threshold=0.25,  # Same confidence threshold as customer replies.
        top_k=request.top_k
    )

    sources = [
        RetrievedSourceResponse(
            document_id=s.document_id,
            title=s.title,
            relevance_score=s.relevance_score
        )
        for s in res.sources
    ]

    chunks = [
        RetrievedChunkResponse(
            chunk_id=c.chunk_id,
            document_id=c.document_id,
            title=c.title,
            content=c.text,
            chunk_index=c.chunk_index
        )
        for c in res.chunks
    ]

    return RetrievalQueryResponse(
        query=res.query,
        has_sufficient_evidence=res.has_sufficient_evidence,
        is_conflicting=res.is_conflicting,
        formatted_context=res.formatted_context,
        sources=sources,
        chunks=chunks
    )
