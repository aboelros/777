"""Beta quota review endpoints mounted under the existing admin-only router."""
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import get_current_user_id
from app.services import beta_quota_review as review

router = APIRouter(prefix="/billing/beta-quota/{owner_id}")


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    evidence_ref: str = Field(min_length=5, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]+$")


class OpeningDecision(Evidence):
    revision: str = Field(pattern="^[0-9a-f]{64}$")
    ai_requests: int = Field(ge=0, le=1000)
    messages: int = Field(ge=0, le=1000)


class GenerationDecision(Evidence):
    case_id: str = Field(pattern="^[0-9a-f]{64}$")
    outcome: Literal["generation_succeeded", "generation_failed", "never_executed"]


async def _run(db, action, *args):
    try:
        result = await action(db, *args)
        await db.commit()
        return result
    except review.ReviewConflict as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except review.ReviewNotFound as exc:
        await db.rollback()
        raise HTTPException(status_code=404, detail="Beta subscription not found") from exc
    except Exception:
        await db.rollback()
        raise


@router.get("")
async def get_review(owner_id: UUID, db: AsyncSession = Depends(get_db)):
    return await _run(db, review.inspect_quota, owner_id)


@router.post("/initialize")
async def initialize(owner_id: UUID, actor: str = Depends(get_current_user_id),
                     db: AsyncSession = Depends(get_db)):
    return await _run(db, review.freeze_opening, owner_id, actor)


@router.post("/opening")
async def opening(owner_id: UUID, decision: OpeningDecision, actor: str = Depends(get_current_user_id),
                  db: AsyncSession = Depends(get_db)):
    return await _run(db, review.verify_opening, owner_id, actor, decision)


@router.post("/resolve-ai")
async def resolve_ai(owner_id: UUID, decision: GenerationDecision, actor: str = Depends(get_current_user_id),
                     db: AsyncSession = Depends(get_db)):
    return await _run(db, review.resolve_ai, owner_id, actor, decision)
