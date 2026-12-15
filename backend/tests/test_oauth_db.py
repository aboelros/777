import pytest
import uuid
import asyncio
from datetime import datetime, timedelta, timezone

from app.domains.integrations.models import OAuthState
from app.domains.integrations.oauth_state_service import OAuthStateService
from app.core.database import AsyncSessionLocal
from app.db.models import User, Project
from tests.db_test_config import set_tenant_seed_context


@pytest.mark.asyncio
async def test_oauth_db():
    async with AsyncSessionLocal() as db:
        user_id = uuid.uuid4()
        project_id = uuid.uuid4()
        await set_tenant_seed_context(db, user_id=user_id, project_id=project_id)
        user = User(
            id=user_id,
            email=f"oauth_test_{uuid.uuid4().hex[:8]}@example.com",
            password_hash="hash",
            is_active=True,
        )
        db.add(user)
        await db.flush()

        project = Project(
            id=project_id,
            name="OAuth Test Project",
            owner_id=user.id,
            project_code=uuid.uuid4().hex[:8],
        )
        db.add(project)
        await db.commit()

        await set_tenant_seed_context(db, user_id=user.id, project_id=project.id)
        token = await OAuthStateService.create_state(db, project.id, user.id, "facebook")
        assert token is not None

    async with AsyncSessionLocal() as db2:
        consumed = await OAuthStateService.consume_state(db2, token, "facebook")
        assert consumed is not None
        assert consumed.project_id == project.id
        assert consumed.user_id == user.id
