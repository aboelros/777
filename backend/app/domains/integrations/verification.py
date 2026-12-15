"""Short DB transactions surrounding a detached provider verification."""
from fastapi import HTTPException
from sqlalchemy import String, literal_column, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.domains.integrations.admission import bind_after_commit, unavailable
from app.domains.integrations.models import Integration

# PostgreSQL gives every committed update a new row version, including a
# reconnect with identical config. Only compare versions within one request.
_ROW_VERSION = literal_column("integrations.xmin::text", String)


async def take_snapshot(db: AsyncSession, record: Integration) -> Integration:
    """Called while holding the admission/write lock, before committing."""
    await db.flush()
    row, version = (await db.execute(
        select(Integration, _ROW_VERSION).where(
            Integration.id == record.id, Integration.project_id == record.project_id
        ).execution_options(populate_existing=True)
    )).one()
    db.expunge(row)
    row._verification_version = version
    return row


async def finish_verification(db, context, snapshot, *, failed=False):
    """Never flush a provider's stale ORM instance back into the session."""
    try:
        await bind_after_commit(db, context)
        conditions = (
            Integration.project_id == context.project_id,
            Integration.id == snapshot.id,
            Integration.provider == snapshot.provider,
            _ROW_VERSION == snapshot._verification_version,
        )
        if failed:
            # Ignore partial changes made by a provider that raised.
            stmt = select(Integration).where(*conditions).with_for_update()
        else:
            stmt = (update(Integration).where(*conditions)
                    .values(status=snapshot.status, extra_data=snapshot.extra_data,
                            error_message=snapshot.error_message)
                    .returning(Integration).execution_options(synchronize_session=False))
        saved = (await db.execute(stmt.execution_options(populate_existing=True))).scalar_one_or_none()
        if saved is None:
            await db.rollback()
            raise HTTPException(409, detail="integration_verification_superseded")
        db.expunge(saved)
        await db.commit()
        await bind_after_commit(db, context)
        return saved
    except SQLAlchemyError as exc:
        await db.rollback()
        raise unavailable() from exc
