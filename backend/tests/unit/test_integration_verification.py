"""Provider verification has no persistence authority beyond its saved revision."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError

from app.domains.integrations.models import IntegrationStatus
from app.domains.integrations.verification import finish_verification


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [True, False])
async def test_changed_or_deleted_snapshot_never_commits(failed):
    context = SimpleNamespace(project_id=uuid4(), user_id=uuid4())
    row = SimpleNamespace(id=uuid4(), provider="facebook", _verification_version="15",
                          status=IntegrationStatus.CONNECTED, extra_data={}, error_message=None)
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    db = AsyncMock()
    db.execute.return_value = result
    with pytest.raises(HTTPException) as conflict:
        await finish_verification(db, context, row, failed=failed)
    assert conflict.value.status_code == 409
    assert conflict.value.detail == "integration_verification_superseded"
    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_verification_storage_error():
    db = AsyncMock()
    db.execute.side_effect = SQLAlchemyError("fixture")
    context = SimpleNamespace(project_id=uuid4(), user_id=uuid4())
    with pytest.raises(HTTPException) as denied:
        await finish_verification(db, context, None)
    assert denied.value.status_code == 503
    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()
