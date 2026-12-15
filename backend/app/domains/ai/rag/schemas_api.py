"""
Pydantic API request/response schemas for RAG knowledge documents.
"""
from typing import List, Optional, Dict, Any
from uuid import UUID
from datetime import datetime
from pydantic import BaseModel, Field


class DocumentTextIngestRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=255)
    content: str = Field(..., min_length=5)
    source_type: str = Field(default="document", max_length=50)  # document, catalog, faq, policy, web
    source_id: Optional[str] = None
    metadata_info: Dict[str, Any] = Field(default_factory=dict)


class KnowledgeDocumentResponse(BaseModel):
    id: UUID
    project_id: UUID
    title: str
    source_type: str
    source_id: Optional[str] = None
    content_hash: str
    file_type: Optional[str] = None
    file_size_bytes: Optional[int] = None
    metadata_info: Dict[str, Any] = Field(default_factory=dict)
    ingestion_status: str
    error_message: Optional[str] = None
    is_active: bool
    created_at: datetime
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class RetrievalQueryRequest(BaseModel):
    query: str = Field(..., min_length=1)
    top_k: int = Field(default=4, ge=1, le=20)


class RetrievedChunkResponse(BaseModel):
    chunk_id: UUID
    document_id: UUID
    title: str
    content: str
    chunk_index: int


class RetrievedSourceResponse(BaseModel):
    document_id: UUID
    title: str
    relevance_score: float


class RetrievalQueryResponse(BaseModel):
    query: str
    has_sufficient_evidence: bool
    is_conflicting: bool
    formatted_context: str
    sources: List[RetrievedSourceResponse]
    chunks: List[RetrievedChunkResponse]
