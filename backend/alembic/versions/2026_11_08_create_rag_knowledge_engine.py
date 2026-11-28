"""Create RAG Knowledge Engine tables, cosine similarity function, and RLS policies.

Revision ID: 2026_11_08_rag_knowledge_engine
Revises: 2026_11_08_rls_hardening
Create Date: 2026-11-08 22:30:00.000000
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = '2026_11_08_rag_knowledge_engine'
down_revision: Union[str, None] = '2026_11_08_rls_hardening'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Create native PostgreSQL cosine_similarity function
    op.execute("""
        CREATE OR REPLACE FUNCTION public.cosine_similarity(a float8[], b float8[])
        RETURNS float8 AS $$
        DECLARE
            dot float8 := 0;
            norm_a float8 := 0;
            norm_b float8 := 0;
            i int;
            len int;
        BEGIN
            IF a IS NULL OR b IS NULL THEN
                RETURN 0;
            END IF;
            len := array_length(a, 1);
            IF len IS NULL OR len != array_length(b, 1) THEN
                RETURN 0;
            END IF;
            FOR i IN 1..len LOOP
                dot := dot + (a[i] * b[i]);
                norm_a := norm_a + (a[i] * a[i]);
                norm_b := norm_b + (b[i] * b[i]);
            END LOOP;
            IF norm_a = 0 OR norm_b = 0 THEN
                RETURN 0;
            END IF;
            RETURN dot / (sqrt(norm_a) * sqrt(norm_b));
        END;
        $$ LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE;
    """)

    # 2. Create knowledge_documents table
    op.create_table(
        'knowledge_documents',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column('project_id', postgresql.UUID(as_uuid=True), sa.ForeignKey('projects.id', ondelete='CASCADE'), nullable=False),
        sa.Column('title', sa.String(length=255), nullable=False),
        sa.Column('source_type', sa.String(length=50), nullable=False, server_default='document'),
        sa.Column('source_id', sa.String(length=255), nullable=True),
        sa.Column('raw_content', sa.Text(), nullable=False),
        sa.Column('content_hash', sa.String(length=64), nullable=False),
        sa.Column('file_type', sa.String(length=20), nullable=True),
        sa.Column('file_size_bytes', sa.Integer(), nullable=True),
        sa.Column('metadata_info', postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default='{}'),
        sa.Column('ingestion_status', sa.String(length=50), nullable=False, server_default='pending'),
        sa.Column('error_message', sa.Text(), nullable=True),
        sa.Column('is_active', sa.Boolean(), nullable=False, server_default='true'),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=True)
    )
    op.create_index('idx_kdocs_project_status', 'knowledge_documents', ['project_id', 'ingestion_status'])
    op.create_index('idx_kdocs_project_hash', 'knowledge_documents', ['project_id', 'content_hash'])

    # 3. Create knowledge_chunks table
    op.create_table(
        'knowledge_chunks',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column('project_id', postgresql.UUID(as_uuid=True), sa.ForeignKey('projects.id', ondelete='CASCADE'), nullable=False),
        sa.Column('document_id', postgresql.UUID(as_uuid=True), sa.ForeignKey('knowledge_documents.id', ondelete='CASCADE'), nullable=False),
        sa.Column('chunk_index', sa.Integer(), nullable=False),
        sa.Column('content', sa.Text(), nullable=False),
        sa.Column('token_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('embedding', postgresql.ARRAY(sa.Float()), nullable=True),
        sa.Column('embedding_model', sa.String(length=100), nullable=True),
        sa.Column('embedding_version', sa.String(length=50), nullable=True),
        sa.Column('metadata_info', postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default='{}'),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False)
    )
    op.create_index('idx_kchunks_project_doc', 'knowledge_chunks', ['project_id', 'document_id'])
    op.create_index('idx_kchunks_project_idx', 'knowledge_chunks', ['project_id', 'chunk_index'])

    # Full text search GIN index on knowledge_chunks.content
    op.execute("""
        CREATE INDEX idx_kchunks_fts ON public.knowledge_chunks 
        USING gin(to_tsvector('english', content));
    """)

    # 4. Enable RLS and define isolation policies
    op.execute("""
        DO $$ BEGIN
            ALTER TABLE public.knowledge_documents ENABLE ROW LEVEL SECURITY;
            ALTER TABLE public.knowledge_chunks ENABLE ROW LEVEL SECURITY;

            DROP POLICY IF EXISTS tenant_isolation_policy ON public.knowledge_documents;
            CREATE POLICY tenant_isolation_policy ON public.knowledge_documents FOR ALL TO automio_app
                USING (project_id::text = current_setting('app.current_project_id', true))
                WITH CHECK (project_id::text = current_setting('app.current_project_id', true));

            DROP POLICY IF EXISTS tenant_isolation_policy ON public.knowledge_chunks;
            CREATE POLICY tenant_isolation_policy ON public.knowledge_chunks FOR ALL TO automio_app
                USING (project_id::text = current_setting('app.current_project_id', true))
                WITH CHECK (project_id::text = current_setting('app.current_project_id', true));

            -- Role grants
            GRANT SELECT, INSERT, UPDATE, DELETE ON public.knowledge_documents TO automio_app;
            GRANT SELECT, INSERT, UPDATE, DELETE ON public.knowledge_chunks TO automio_app;
            GRANT SELECT ON public.knowledge_documents TO automio_scheduler;
            GRANT SELECT ON public.knowledge_chunks TO automio_scheduler;
            GRANT EXECUTE ON FUNCTION public.cosine_similarity(float8[], float8[]) TO automio_app, automio_scheduler;
        END $$;
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            DROP POLICY IF EXISTS tenant_isolation_policy ON public.knowledge_chunks;
            DROP POLICY IF EXISTS tenant_isolation_policy ON public.knowledge_documents;
            DROP FUNCTION IF EXISTS public.cosine_similarity(float8[], float8[]);
        END $$;
    """)
    op.drop_table('knowledge_chunks')
    op.drop_table('knowledge_documents')
