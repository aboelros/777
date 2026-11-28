"""enforce_numeric_price_and_sync_constraints

Revision ID: c3d4e5f6a7b8
Revises: b2c3d4e5f6a7
Create Date: 2026-11-07 12:45:00.000000
"""

from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = 'c3d4e5f6a7b8'
down_revision: Union[str, None] = 'b2c3d4e5f6a7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Authoritative Decimal Price Storage: convert Float to Numeric(10, 2) with backfill rounding
    op.execute(
        "ALTER TABLE products ALTER COLUMN price TYPE NUMERIC(10, 2) USING ROUND(price::numeric, 2);"
    )

    # 2. Add external_id column to products for idempotent sync
    op.add_column('products', sa.Column('external_id', sa.String(255), nullable=True))
    op.create_index(
        'idx_product_external_id_project',
        'products',
        ['project_id', 'external_id'],
        unique=True,
        postgresql_where=sa.text('external_id IS NOT NULL')
    )

    # Backfill products.external_id from extra_data if present
    op.execute(
        "UPDATE products SET external_id = extra_data->>'shopify_product_id' "
        "WHERE extra_data->>'shopify_product_id' IS NOT NULL AND external_id IS NULL;"
    )

    # 3. Upgrade variant external_id index to compound unique (project_id, external_id)
    op.drop_index('idx_variant_external_id', table_name='product_variants')
    op.create_index(
        'idx_variant_external_id_project',
        'product_variants',
        ['project_id', 'external_id'],
        unique=True,
        postgresql_where=sa.text('external_id IS NOT NULL')
    )

    # 4. Enforce Row-Level Security policies for tenant isolation on catalog tables
    op.execute("ALTER TABLE products ENABLE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE products FORCE ROW LEVEL SECURITY;")
    op.execute("DROP POLICY IF EXISTS tenant_isolation_policy ON products;")
    op.execute(
        "CREATE POLICY tenant_isolation_policy ON products "
        "FOR ALL USING (project_id::text = current_setting('app.current_project_id', true));"
    )
    op.execute("ALTER TABLE product_variants ENABLE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE product_variants FORCE ROW LEVEL SECURITY;")
    op.execute("DROP POLICY IF EXISTS tenant_isolation_policy ON product_variants;")
    op.execute(
        "CREATE POLICY tenant_isolation_policy ON product_variants "
        "FOR ALL USING (project_id::text = current_setting('app.current_project_id', true));"
    )


def downgrade() -> None:
    # 1. Drop RLS policies
    op.execute("DROP POLICY IF EXISTS tenant_isolation_policy ON product_variants;")
    op.execute("DROP POLICY IF EXISTS tenant_isolation_policy ON products;")
    op.execute("ALTER TABLE product_variants NO FORCE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE products NO FORCE ROW LEVEL SECURITY;")

    # 2. Revert variant external_id index to non-unique
    op.drop_index('idx_variant_external_id_project', table_name='product_variants')
    op.create_index('idx_variant_external_id', 'product_variants', ['external_id'])

    # 3. Drop product external_id column and index
    op.drop_index('idx_product_external_id_project', table_name='products')
    op.drop_column('products', 'external_id')

    # 4. Revert price back to DOUBLE PRECISION
    op.execute(
        "ALTER TABLE products ALTER COLUMN price TYPE DOUBLE PRECISION USING price::double precision;"
    )
