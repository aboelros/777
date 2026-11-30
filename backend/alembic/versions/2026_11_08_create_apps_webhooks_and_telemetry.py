"""Create apps, webhooks, and AI telemetry tables with schema compatibility validation.

Revision ID: 2026_11_08_apps_webhooks
Revises: 2026_11_08_scheduler_role
Create Date: 2026-11-08 12:00:00.000000
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect
from sqlalchemy.dialects import postgresql

revision: str = "2026_11_08_apps_webhooks"
down_revision: Union[str, None] = "2026_11_08_scheduler_role"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA_SPEC = {
    "developer_apps": {
        "required_cols": {
            "id": (False, ("UUID",)),
            "developer_id": (False, ("UUID",)),
            "name": (False, ("VARCHAR", "TEXT")),
            "api_key": (False, ("VARCHAR", "TEXT")),
            "api_secret": (False, ("VARCHAR", "TEXT")),
            "is_active": (False, ("BOOLEAN",)),
        },
        "pk": "id",
        "fks": [("developer_id", "users")],
    },
    "app_installations": {
        "required_cols": {
            "id": (False, ("UUID",)),
            "app_id": (False, ("UUID",)),
            "project_id": (False, ("UUID",)),
            "scopes": (False, ("JSON",)),
            "is_active": (False, ("BOOLEAN",)),
        },
        "pk": "id",
        "fks": [("app_id", "developer_apps"), ("project_id", "projects")],
    },
    "webhook_endpoints": {
        "required_cols": {
            "id": (False, ("UUID",)),
            "project_id": (False, ("UUID",)),
            "url": (False, ("VARCHAR", "TEXT")),
            "secret": (False, ("VARCHAR", "TEXT")),
            "events": (False, ("JSON",)),
            "is_active": (False, ("BOOLEAN",)),
        },
        "pk": "id",
        "fks": [("project_id", "projects")],
    },
    "webhook_deliveries": {
        "required_cols": {
            "id": (False, ("UUID",)),
            "endpoint_id": (False, ("UUID",)),
            "event_type": (False, ("VARCHAR", "TEXT")),
            "payload": (False, ("JSON",)),
            "status": (False, ("VARCHAR", "TEXT")),
        },
        "pk": "id",
        "fks": [("endpoint_id", "webhook_endpoints")],
    },
    "ai_trace_logs": {
        "required_cols": {
            "id": (False, ("UUID",)),
            "project_id": (False, ("UUID",)),
            "provider": (False, ("VARCHAR", "TEXT")),
            "model_version": (False, ("VARCHAR", "TEXT")),
            "prompt_tokens": (False, ("INTEGER",)),
            "completion_tokens": (False, ("INTEGER",)),
            "total_tokens": (False, ("INTEGER",)),
            "estimated_cost": (False, ("DOUBLE", "FLOAT", "NUMERIC")),
        },
        "pk": "id",
        "fks": [("project_id", "projects")],
    },
}


def _verify_existing_table_compatibility(inspector, table_name: str) -> None:
    """Verifies that an existing table satisfies required PK, column nullability, types, and FKs."""
    spec = SCHEMA_SPEC.get(table_name)
    if not spec:
        return

    # Check PK
    pk = inspector.get_pk_constraint(table_name)
    pk_cols = pk.get("constrained_columns") or []
    if spec["pk"] not in pk_cols:
        raise RuntimeError(
            f"Schema compatibility error: table '{table_name}' is missing expected primary key on '{spec['pk']}'"
        )

    # Check Columns, Nullability, and Types
    existing_cols = {c["name"]: c for c in inspector.get_columns(table_name)}
    for col_name, (req_nullable, allowed_types) in spec["required_cols"].items():
        if col_name not in existing_cols:
            raise RuntimeError(
                f"Schema compatibility error: table '{table_name}' is missing required column '{col_name}'"
            )
        col_info = existing_cols[col_name]
        if req_nullable is False and col_info.get("nullable") is True:
            if any("BOOL" in t for t in allowed_types):
                op.execute(f"ALTER TABLE public.{table_name} ALTER COLUMN {col_name} SET DEFAULT true;")
            elif any("JSON" in t for t in allowed_types):
                op.execute(f"ALTER TABLE public.{table_name} ALTER COLUMN {col_name} SET DEFAULT '{{}}'::jsonb;")
            op.execute(f"ALTER TABLE public.{table_name} ALTER COLUMN {col_name} SET NOT NULL;")
        col_type_str = str(col_info.get("type", "")).upper()
        if not any(t in col_type_str for t in allowed_types):
            raise RuntimeError(
                f"Schema compatibility error: column '{table_name}.{col_name}' type mismatch "
                f"(expected one of {allowed_types}, found {col_type_str})"
            )

    # Check Foreign Keys
    fks = inspector.get_foreign_keys(table_name)
    for constrained_col, ref_table in spec["fks"]:
        has_fk = any(
            constrained_col in fk.get("constrained_columns", [])
            and fk.get("referred_table") == ref_table
            for fk in fks
        )
        if not has_fk:
            raise RuntimeError(
                f"Schema compatibility error: table '{table_name}' is missing FK from '{constrained_col}' to '{ref_table}'"
            )


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)

    # 1. developer_apps
    if inspector.has_table("developer_apps"):
        _verify_existing_table_compatibility(inspector, "developer_apps")
    else:
        op.create_table(
            "developer_apps",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
            sa.Column("developer_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("name", sa.String(length=255), nullable=False, unique=True),
            sa.Column("description", sa.String(length=1000), nullable=True),
            sa.Column("website_url", sa.String(length=255), nullable=True),
            sa.Column("api_key", sa.String(length=255), nullable=False, unique=True),
            sa.Column("api_secret", sa.String(length=255), nullable=False),
            sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("idx_developer_apps_api_key", "developer_apps", ["api_key"], unique=True)

    # 2. app_installations
    if inspector.has_table("app_installations"):
        _verify_existing_table_compatibility(inspector, "app_installations")
    else:
        op.create_table(
            "app_installations",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
            sa.Column("app_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("developer_apps.id", ondelete="CASCADE"), nullable=False),
            sa.Column("project_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
            sa.Column("scopes", postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'[]'::jsonb"), nullable=False),
            sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
            sa.Column("installed_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
            sa.UniqueConstraint("app_id", "project_id", name="idx_app_installation"),
        )
        op.create_index("idx_app_inst_project", "app_installations", ["project_id"], unique=False)

    # 3. webhook_endpoints
    if inspector.has_table("webhook_endpoints"):
        _verify_existing_table_compatibility(inspector, "webhook_endpoints")
    else:
        op.create_table(
            "webhook_endpoints",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
            sa.Column("project_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
            sa.Column("app_installation_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("app_installations.id", ondelete="CASCADE"), nullable=True),
            sa.Column("url", sa.String(length=1000), nullable=False),
            sa.Column("secret", sa.String(length=255), nullable=False),
            sa.Column("events", postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'[]'::jsonb"), nullable=False),
            sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("idx_webhook_endpoints_project", "webhook_endpoints", ["project_id"], unique=False)

    # 4. webhook_deliveries
    if inspector.has_table("webhook_deliveries"):
        _verify_existing_table_compatibility(inspector, "webhook_deliveries")
    else:
        op.create_table(
            "webhook_deliveries",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
            sa.Column("endpoint_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("webhook_endpoints.id", ondelete="CASCADE"), nullable=False),
            sa.Column("event_type", sa.String(length=255), nullable=False),
            sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
            sa.Column("status", sa.String(length=50), nullable=False),
            sa.Column("status_code", sa.String(length=10), nullable=True),
            sa.Column("response_body", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        )
        op.create_index("idx_webhook_deliv_endpoint", "webhook_deliveries", ["endpoint_id"], unique=False)

    # 5. ai_trace_logs
    if inspector.has_table("ai_trace_logs"):
        _verify_existing_table_compatibility(inspector, "ai_trace_logs")
    else:
        op.create_table(
            "ai_trace_logs",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
            sa.Column("project_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
            sa.Column("trace_id", sa.String(length=255), nullable=True),
            sa.Column("provider", sa.String(length=50), nullable=False),
            sa.Column("model_version", sa.String(length=100), nullable=False),
            sa.Column("system_prompt", sa.Text(), nullable=True),
            sa.Column("user_prompt", sa.Text(), nullable=True),
            sa.Column("completion", sa.Text(), nullable=True),
            sa.Column("prompt_tokens", sa.Integer(), server_default="0", nullable=False),
            sa.Column("completion_tokens", sa.Integer(), server_default="0", nullable=False),
            sa.Column("total_tokens", sa.Integer(), server_default="0", nullable=False),
            sa.Column("latency_ms", sa.Float(), nullable=True),
            sa.Column("estimated_cost", sa.Float(), server_default="0.0", nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        )
        op.create_index("idx_ai_trace_project_created", "ai_trace_logs", ["project_id", "created_at"], unique=False)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)

    tables = ["ai_trace_logs", "webhook_deliveries", "webhook_endpoints", "app_installations", "developer_apps"]
    for tbl in tables:
        if inspector.has_table(tbl):
            op.drop_table(tbl)
