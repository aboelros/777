"""Shared test helpers for catalog integration tests."""

import uuid
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
import app.main  # Forces SQLAlchemy registry to load all models including Project
from tests.db_test_config import set_tenant_seed_context


async def create_isolated_project_with_user(session: AsyncSession) -> tuple[uuid.UUID, uuid.UUID]:
    """Inserts a real user and project into the isolated test PostgreSQL and returns both IDs."""
    user_id = uuid.uuid4()
    proj_id = uuid.uuid4()
    code = f"PRJ_{uuid.uuid4().hex[:6].upper()}"

    await set_tenant_seed_context(session, user_id=user_id, project_id=proj_id)
    await session.execute(
        text("""
        INSERT INTO users (id, email, password_hash, subscription_tier, subscription_status, role, created_at)
        VALUES (:uid, :email, 'hash', 'PRO', 'ACTIVE', 'ADMIN', NOW())
        """),
        {"uid": user_id, "email": f"test_{uuid.uuid4().hex[:8]}@example.com"},
    )

    await session.execute(
        text("""
        INSERT INTO projects (id, owner_id, name, project_code, created_at)
        VALUES (:pid, :uid, 'Test Proj', :code, NOW())
        """),
        {"pid": proj_id, "uid": user_id, "code": code},
    )
    await session.commit()
    await set_tenant_seed_context(session, user_id=user_id, project_id=proj_id)
    return proj_id, user_id


async def create_isolated_project(session: AsyncSession) -> uuid.UUID:
    """Inserts a real user and project into the isolated test PostgreSQL."""
    proj_id, _ = await create_isolated_project_with_user(session)
    return proj_id
