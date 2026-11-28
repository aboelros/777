"""add_product_variants_and_catalog_intelligence

Revision ID: b2c3d4e5f6a7
Revises: a1b2c3d4e5f6
Create Date: 2026-11-07 03:00:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'b2c3d4e5f6a7'
down_revision: Union[str, None] = 'a1b2c3d4e5f6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Add additive columns to products table
    op.add_column('products', sa.Column('brand', sa.String(100), nullable=True))
    op.add_column('products', sa.Column('product_type', sa.String(100), nullable=True))
    op.add_column('products', sa.Column('status', sa.String(50), nullable=False, server_default='active'))
    op.add_column('products', sa.Column('compare_at_price', sa.Numeric(10, 2), nullable=True))
    op.add_column('products', sa.Column('reserved_quantity', sa.Integer(), nullable=False, server_default='0'))
    op.add_column('products', sa.Column('inventory_tracking', sa.Boolean(), nullable=False, server_default=sa.text('true')))
    op.add_column('products', sa.Column('deleted_at', sa.DateTime(timezone=True), nullable=True))

    op.create_index('idx_product_status', 'products', ['status'])
    op.create_index('idx_product_deleted', 'products', ['deleted_at'])

    # 2. Create product_variants table
    op.create_table(
        'product_variants',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column('product_id', postgresql.UUID(as_uuid=True), sa.ForeignKey('products.id', ondelete='CASCADE'), nullable=False),
        sa.Column('project_id', postgresql.UUID(as_uuid=True), sa.ForeignKey('projects.id', ondelete='CASCADE'), nullable=False),
        sa.Column('title', sa.String(255), nullable=False),
        sa.Column('sku', sa.String(100), nullable=False),
        sa.Column('price', sa.Numeric(10, 2), nullable=True),
        sa.Column('compare_at_price', sa.Numeric(10, 2), nullable=True),
        sa.Column('currency', sa.String(3), nullable=False, server_default='USD'),
        sa.Column('stock_quantity', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('reserved_quantity', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('inventory_tracking', sa.Boolean(), nullable=False, server_default=sa.text('true')),
        sa.Column('in_stock', sa.Boolean(), nullable=False, server_default=sa.text('true')),
        sa.Column('options', postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default='{}'),
        sa.Column('status', sa.String(50), nullable=False, server_default='active'),
        sa.Column('external_id', sa.String(255), nullable=True),
        sa.Column('deleted_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), onupdate=sa.func.now())
    )

    op.create_index('idx_variant_product', 'product_variants', ['product_id'])
    op.create_index('idx_variant_project', 'product_variants', ['project_id'])
    op.create_index('idx_variant_sku_project', 'product_variants', ['project_id', 'sku'], unique=True)
    op.create_index('idx_variant_external_id', 'product_variants', ['external_id'])

    # 3. Enable Row-Level Security
    op.execute("ALTER TABLE product_variants ENABLE ROW LEVEL SECURITY;")


def downgrade() -> None:
    # 1. Drop product_variants table
    op.drop_index('idx_variant_external_id', table_name='product_variants')
    op.drop_index('idx_variant_sku_project', table_name='product_variants')
    op.drop_index('idx_variant_project', table_name='product_variants')
    op.drop_index('idx_variant_product', table_name='product_variants')
    op.drop_table('product_variants')

    # 2. Drop indexes on products
    op.drop_index('idx_product_deleted', table_name='products')
    op.drop_index('idx_product_status', table_name='products')

    # 3. Remove columns from products table
    op.drop_column('products', 'deleted_at')
    op.drop_column('products', 'inventory_tracking')
    op.drop_column('products', 'reserved_quantity')
    op.drop_column('products', 'compare_at_price')
    op.drop_column('products', 'status')
    op.drop_column('products', 'product_type')
    op.drop_column('products', 'brand')
