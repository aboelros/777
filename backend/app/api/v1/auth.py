from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4
from fastapi import APIRouter, Depends, HTTPException, status, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, text, delete as sa_delete
import structlog

from app.core.database import get_db
from app.core.security import (
    get_current_user_id, create_access_token, create_refresh_token,
    verify_password, decode_token,
)
from app.core.uow import UnitOfWork
from app.domains.auth.service import AuthService
from app.core.rate_limit import limiter
from app.domains.auth.schemas import (
    UserRegister, UserLogin, TokenResponse, RefreshTokenRequest, UserResponse
)
from app.domains.auth.models import User, RefreshToken, UserRole
from app.core.config import settings
from app.api.dependencies.tenant import set_user_session_context
from app.api.v1.auth_cookies import set_auth_cookies, clear_auth_cookies

router = APIRouter()
logger = structlog.get_logger(__name__)


async def get_auth_service(db: AsyncSession = Depends(get_db)) -> AuthService:
    return AuthService(UnitOfWork(db))


@router.post("/register", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
@limiter.limit("5/minute")
async def register(
    request: Request,
    user_data: UserRegister,
    auth_service: AuthService = Depends(get_auth_service),
) -> Any:
    from app.core.config import settings
    if not getattr(settings, "ALLOW_PUBLIC_SIGNUP", False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Public registration is disabled. Invitation-only onboarding is active.",
        )
    return await auth_service.register_user(user_data)


@router.post("/login", response_model=TokenResponse)
@limiter.limit("10/minute")
async def login(
    request: Request,
    response: Response,
    login_data: UserLogin,
    db: AsyncSession = Depends(get_db),
) -> Any:
    clean_email = login_data.email.lower().strip()
    clean_password = login_data.password.strip()

    lookup_stmt = text(
        "SELECT id, email, password_hash, role, is_active "
        "FROM public.auth_lookup_user_by_email(:email)"
    )
    result = await db.execute(lookup_stmt, {"email": clean_email})
    user_record = result.mappings().first()

    if not user_record or not verify_password(clean_password, user_record["password_hash"]):
        logger.warning("Failed login attempt", email=clean_email)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not user_record["is_active"]:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Inactive user")

    user_id = user_record["id"]
    await set_user_session_context(db, user_id)
    now_utc = datetime.now(timezone.utc)
    await db.execute(
        text("UPDATE public.users SET last_login = :now_utc WHERE id = :user_id"),
        {"now_utc": now_utc, "user_id": user_id},
    )

    role_val = user_record["role"]
    role_str = role_val.value if hasattr(role_val, "value") else str(role_val)
    token_data = {
        "sub": str(user_id),
        "email": user_record["email"],
        "role": role_str,
    }
    access_token = create_access_token(token_data)
    refresh_token_str = create_refresh_token({"sub": str(user_id), "jti": uuid4().hex})

    new_db_token = RefreshToken(
        user_id=user_id,
        token=refresh_token_str,
        expires_at=now_utc + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
    )
    await db.execute(sa_delete(RefreshToken).where(RefreshToken.user_id == user_id))
    db.add(new_db_token)
    await db.commit()

    set_auth_cookies(response, access_token, refresh_token_str)
    logger.info("User logged in", user_id=str(user_id))

    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token_str,
        token_type="bearer",
        expires_in=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    )


@router.post("/refresh", response_model=TokenResponse)
@limiter.limit("20/minute")
async def refresh_access_token(
    request: Request,
    response: Response,
    body: RefreshTokenRequest = None,
    db: AsyncSession = Depends(get_db),
) -> Any:
    refresh_token_str = (body.refresh_token.strip() if body and body.refresh_token else None) or request.cookies.get("refresh_token")

    if not refresh_token_str:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token required")

    try:
        payload = decode_token(refresh_token_str)
    except HTTPException:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")

    if payload.get("type") != "refresh":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token type")

    user_id = payload.get("sub")
    await set_user_session_context(db, user_id)

    result = await db.execute(
        select(RefreshToken)
        .where(RefreshToken.token == refresh_token_str)
        .where(RefreshToken.user_id == user_id)
        .with_for_update()
    )
    db_token = result.scalar_one_or_none()
    if not db_token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token not found or already used")

    now_utc = datetime.now(timezone.utc)
    token_exp = db_token.expires_at if db_token.expires_at.tzinfo else db_token.expires_at.replace(tzinfo=timezone.utc)
    if token_exp < now_utc:
        await db.delete(db_token)
        await db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token expired")

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user or not user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found or disabled")

    token_data = {
        "sub": str(user.id),
        "email": user.email,
        "role": user.role.value if isinstance(user.role, UserRole) else str(user.role),
    }
    new_access_token = create_access_token(token_data)
    new_refresh_token_str = create_refresh_token({"sub": str(user.id), "jti": uuid4().hex})

    await db.delete(db_token)
    await db.flush()

    new_db_token = RefreshToken(
        user_id=user.id,
        token=new_refresh_token_str,
        expires_at=now_utc + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
    )
    db.add(new_db_token)
    await db.commit()

    set_auth_cookies(response, new_access_token, new_refresh_token_str)
    logger.info("Token refreshed", user_id=str(user.id))

    return TokenResponse(
        access_token=new_access_token,
        refresh_token=new_refresh_token_str,
        token_type="bearer",
        expires_in=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    )


@router.post("/logout", status_code=status.HTTP_200_OK)
async def logout(
    response: Response,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user_id: str = Depends(get_current_user_id),
) -> Any:
    try:
        await set_user_session_context(db, user_id)
        refresh_token_str = None
        try:
            body = await request.json()
            if body and isinstance(body, dict):
                refresh_token_str = body.get("refresh_token")
        except Exception:
            pass
        if not refresh_token_str:
            refresh_token_str = request.cookies.get("refresh_token")

        if refresh_token_str:
            await db.execute(
                sa_delete(RefreshToken)
                .where(RefreshToken.token == refresh_token_str)
                .where(RefreshToken.user_id == user_id)
            )
            await db.commit()

        clear_auth_cookies(response)
        logger.info("User logged out", user_id=user_id)
        return {"message": "Logged out successfully"}
    except Exception as e:
        logger.error("Logout error", error=str(e), user_id=user_id)
        clear_auth_cookies(response)
        return {"message": "Logged out successfully"}


@router.get("/me", response_model=UserResponse)
async def get_current_user(
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
) -> Any:
    await set_user_session_context(db, user_id)
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    return user
