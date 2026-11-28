"""create_business_persona_and_versions

Revision ID: a1b2c3d4e5f6
Revises: f3a2b1c4e5d6
Create Date: 2026-11-07 00:00:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'a1b2c3d4e5f6'
down_revision: Union[str, None] = 'f3a2b1c4e5d6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Create business_personas table
    op.create_table(
        'business_personas',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column('project_id', postgresql.UUID(as_uuid=True), sa.ForeignKey('projects.id', ondelete='CASCADE'), nullable=False, unique=True),
        sa.Column('name', sa.String(100), nullable=False, server_default='Alex'),
        sa.Column('role_title', sa.String(100), nullable=False, server_default='مستشار مبيعات'),
        sa.Column('brand_name', sa.String(255), nullable=True),
        sa.Column('brand_bio', sa.Text(), nullable=True),
        sa.Column('industry', sa.String(100), nullable=False, server_default='general'),
        sa.Column('primary_language', sa.String(10), nullable=False, server_default='ar'),
        sa.Column('preferred_dialect', sa.String(50), nullable=False, server_default='egyptian_arabic'),
        sa.Column('formality_level', sa.Integer(), nullable=False, server_default='3'),
        sa.Column('personality_traits', postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default='{"friendliness": 4, "enthusiasm": 4, "conciseness": 3, "humor": 2, "premium": 3}'),
        sa.Column('sales_objectives', postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default='{"lead_qualification": true, "product_discovery": true, "conversion": true, "upselling": true, "cross_selling": true, "cart_recovery": true, "customer_support": true, "retention": true}'),
        sa.Column('objection_guidelines', sa.Text(), nullable=True),
        sa.Column('system_instructions', sa.Text(), nullable=True),
        sa.Column('draft_config', postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default='{}'),
        sa.Column('active_version_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('version_lock', sa.Integer(), nullable=False, server_default='1'),
        sa.Column('is_active', sa.Boolean(), nullable=False, server_default=sa.text('true')),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), onupdate=sa.func.now())
    )

    op.create_index('idx_persona_project', 'business_personas', ['project_id'])
    op.create_index('idx_persona_active', 'business_personas', ['is_active'])

    # 2. Create persona_versions table
    op.create_table(
        'persona_versions',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column('persona_id', postgresql.UUID(as_uuid=True), sa.ForeignKey('business_personas.id', ondelete='CASCADE'), nullable=False),
        sa.Column('project_id', postgresql.UUID(as_uuid=True), sa.ForeignKey('projects.id', ondelete='CASCADE'), nullable=False),
        sa.Column('version_number', sa.Integer(), nullable=False),
        sa.Column('snapshot', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('change_summary', sa.Text(), nullable=True),
        sa.Column('created_by', postgresql.UUID(as_uuid=True), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint('persona_id', 'version_number', name='uq_persona_version_number')
    )

    op.create_index('idx_persona_version_project', 'persona_versions', ['project_id'])
    op.create_index('idx_persona_version_created', 'persona_versions', ['created_at'])

    # 3. Add deferred foreign key from business_personas to persona_versions
    op.create_foreign_key(
        'fk_persona_active_version',
        'business_personas',
        'persona_versions',
        ['active_version_id'],
        ['id'],
        ondelete='SET NULL'
    )

    # 4. Enable Supabase Row-Level Security
    op.execute("ALTER TABLE business_personas ENABLE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE persona_versions ENABLE ROW LEVEL SECURITY;")

    # 5. Database-level immutability trigger for persona_versions
    op.execute("""
    CREATE OR REPLACE FUNCTION prevent_persona_version_mutation()
    RETURNS TRIGGER AS $$
    BEGIN
        IF TG_OP = 'UPDATE' THEN
            RAISE EXCEPTION 'persona_versions records are immutable and cannot be updated.';
        ELSIF TG_OP = 'DELETE' AND pg_trigger_depth() <= 1 THEN
            RAISE EXCEPTION 'persona_versions records are immutable and cannot be deleted directly.';
        END IF;
        RETURN OLD;
    END;
    $$ LANGUAGE plpgsql;
    """)

    op.execute("""
    CREATE TRIGGER trg_protect_persona_version_immutability
    BEFORE UPDATE OR DELETE ON persona_versions
    FOR EACH ROW
    EXECUTE FUNCTION prevent_persona_version_mutation();
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_protect_persona_version_immutability ON persona_versions;")
    op.execute("DROP FUNCTION IF EXISTS prevent_persona_version_mutation();")
    op.drop_constraint('fk_persona_active_version', 'business_personas', type_='foreignkey')
    op.drop_table('persona_versions')
    op.drop_table('business_personas')
