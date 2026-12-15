"""Deterministic unit tests for TenantSession transaction, savepoint, and RLS state contracts."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest


@pytest.fixture(autouse=True)
def _isolated_mock_test_env(monkeypatch: pytest.MonkeyPatch):
    """Scope mock test env strictly to each test without mutating process env at import time."""
    if not os.environ.get("TEST_DATABASE_URL"):
        mock_url = "postgresql+asyncpg://automio_app:mock@localhost:5432/mock_test"
        monkeypatch.setenv("TEST_DATABASE_URL", mock_url)
        monkeypatch.setenv("APPROVED_TEST_DATABASE_URL", mock_url)
    from app.core.config import get_settings
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _tenant_session_cls():
    from app.core.tenant_session import TenantSession
    return TenantSession


class _FakeRLSSession:
    """In-memory AsyncSession model tracking transaction-local GUCs and savepoint rollbacks."""

    def __init__(self, *, fail_commit: bool = False) -> None:
        self.in_tx = False
        self.tx_guc: str | None = None
        self.savepoints: list[str | None] = []
        self.events: list[str] = []
        self.fail_commit = fail_commit
        self.closed = False

    async def execute(self, statement, params=None, *args, **kwargs):
        sql = str(statement)
        if not self.in_tx:
            self.in_tx = True
            self.events.append("autobegin")
        if "set_config('app.current_project_id'" in sql:
            self.tx_guc = str((params or {}).get("pid"))
            self.events.append(f"set_config:{self.tx_guc}")
            return None
        target_pid = (params or {}).get("row_pid")
        if self.tx_guc is None:
            raise PermissionError("missing app.current_project_id")
        if target_pid is not None and str(target_pid) != self.tx_guc:
            raise PermissionError("cross-tenant RLS violation")
        self.events.append(f"query:{self.tx_guc}")
        return f"ok:{self.tx_guc}"

    async def commit(self) -> None:
        self.events.append("commit")
        if self.fail_commit:
            raise RuntimeError("simulated commit failure")
        self.in_tx = False
        self.tx_guc = None
        self.savepoints.clear()

    async def rollback(self) -> None:
        self.events.append("rollback")
        self.in_tx = False
        self.tx_guc = None
        self.savepoints.clear()

    async def close(self) -> None:
        self.closed = True

    @asynccontextmanager
    async def begin(self):
        if self.in_tx:
            raise RuntimeError("transaction already active")
        self.in_tx = True
        self.events.append("begin")
        try:
            yield self
            await self.commit()
        except Exception:
            await self.rollback()
            raise

    @asynccontextmanager
    async def begin_nested(self):
        if not self.in_tx:
            self.in_tx = True
            self.events.append("autobegin_for_savepoint")
        self.savepoints.append(self.tx_guc)
        self.events.append("savepoint_enter")
        try:
            yield self
            self.savepoints.pop()
            self.events.append("savepoint_release")
        except Exception:
            self.tx_guc = self.savepoints.pop()
            self.events.append("savepoint_rollback")
            raise


@pytest.mark.asyncio
async def test_context_established_before_savepoint_and_first_query() -> None:
    TenantSession = _tenant_session_cls()
    pid = uuid4()
    raw = _FakeRLSSession()
    ts = TenantSession(raw, pid)

    async with ts.begin_nested():
        res = await ts.execute("SELECT 1", {"row_pid": pid})
        assert res == f"ok:{pid}"

    assert raw.events.index(f"set_config:{pid}") < raw.events.index("savepoint_enter")
    assert raw.events.count(f"set_config:{pid}") == 1


@pytest.mark.asyncio
async def test_nested_rollback_preserves_outer_context_for_next_query() -> None:
    TenantSession = _tenant_session_cls()
    pid = uuid4()
    raw = _FakeRLSSession()
    ts = TenantSession(raw, pid)

    with pytest.raises(ValueError, match="boom"):
        async with ts.begin_nested():
            await ts.execute("SELECT 1", {"row_pid": pid})
            raise ValueError("boom")

    assert "savepoint_rollback" in raw.events
    res = await ts.execute("SELECT 2", {"row_pid": pid})
    assert res == f"ok:{pid}"


@pytest.mark.asyncio
async def test_nested_commit_and_outer_commit_rebinds_new_tx() -> None:
    TenantSession = _tenant_session_cls()
    pid = uuid4()
    raw = _FakeRLSSession()
    ts = TenantSession(raw, pid)

    async with ts.begin_nested():
        await ts.execute("SELECT 1", {"row_pid": pid})
    await ts.commit()
    assert ts._context_set is False

    res = await ts.execute("SELECT 2", {"row_pid": pid})
    assert res == f"ok:{pid}"
    assert raw.events.count(f"set_config:{pid}") == 2


@pytest.mark.asyncio
async def test_outer_rollback_and_failed_commit_recovery() -> None:
    TenantSession = _tenant_session_cls()
    pid = uuid4()
    raw = _FakeRLSSession(fail_commit=True)
    ts = TenantSession(raw, pid)

    await ts.execute("SELECT 1", {"row_pid": pid})
    with pytest.raises(RuntimeError, match="simulated commit failure"):
        await ts.commit()
    assert ts._context_set is False

    await ts.rollback()
    assert ts._context_set is False
    raw.fail_commit = False
    res = await ts.execute("SELECT 2", {"row_pid": pid})
    assert res == f"ok:{pid}"


@pytest.mark.asyncio
async def test_begin_wrapper_binds_and_resets_context_on_exit() -> None:
    TenantSession = _tenant_session_cls()
    pid = uuid4()
    raw = _FakeRLSSession()
    ts = TenantSession(raw, pid)

    async with ts.begin():
        assert await ts.execute("SELECT 1", {"row_pid": pid}) == f"ok:{pid}"
    assert ts._context_set is False
    assert raw.tx_guc is None


@pytest.mark.asyncio
async def test_two_tenant_sessions_isolated_and_cross_tenant_or_missing_denied() -> None:
    TenantSession = _tenant_session_cls()
    pid_a, pid_b = uuid4(), uuid4()
    raw_a, raw_b, raw_unbound = _FakeRLSSession(), _FakeRLSSession(), _FakeRLSSession()
    ts_a = TenantSession(raw_a, pid_a)
    ts_b = TenantSession(raw_b, pid_b)

    assert await ts_a.execute("SELECT 1", {"row_pid": pid_a}) == f"ok:{pid_a}"
    assert await ts_b.execute("SELECT 1", {"row_pid": pid_b}) == f"ok:{pid_b}"
    with pytest.raises(PermissionError, match="cross-tenant RLS violation"):
        await ts_a.execute("SELECT 1", {"row_pid": pid_b})
    with pytest.raises(PermissionError, match="missing app.current_project_id"):
        await raw_unbound.execute("SELECT 1", {"row_pid": pid_a})
