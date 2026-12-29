"""Exercise real HTTP, JWTs and a migrated Postgres schema under runtime RLS."""

import asyncio
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.api.v1 import admin, bot_training, projects, rag, subscriptions
from app.core.database import AsyncSessionLocal, get_db
from app.core.security import create_access_token
from app.domains.auth.models import User, UserRole
from app.domains.projects.models import Project
from tests.db_test_config import set_tenant_seed_context


@pytest.fixture
async def workspace():
    users = {
        key: User(id=uuid4(), name=key, email=f"{key}{uuid4()}@example.com", password_hash="unused",
                  role=UserRole.ADMIN if key == "staff" else UserRole.USER)
        for key in ("owner", "alice", "bob", "staff")
    }
    async with AsyncSessionLocal() as db:
        for user in users.values():
            await set_tenant_seed_context(db, user_id=user.id)
            db.add(user)
            await db.flush()
        ids = [uuid4(), uuid4()]
        for pid in ids:
            await set_tenant_seed_context(db, user_id=users["owner"].id, project_id=pid)
            db.add(Project(id=pid, owner_id=users["owner"].id, name="Private project", project_code=pid.hex))
            await db.flush()
        await db.commit()

    async def runtime_db():
        async with AsyncSessionLocal() as session:
            await session.execute(text("SET LOCAL ROLE automio_app"))
            assert await session.scalar(text("SELECT row_security_active('public.users')"))
            yield session

    api = FastAPI()
    api.include_router(projects.router, prefix="/projects")
    api.include_router(subscriptions.router, prefix="/subscriptions")
    api.include_router(admin.router, prefix="/admin")
    api.include_router(rag.router, prefix="/projects")
    api.include_router(bot_training.router, prefix="/training")
    api.dependency_overrides[get_db] = runtime_db
    async with AsyncClient(transport=ASGITransport(app=api), base_url="http://test") as client:
        async def call(who, method, path, **kwargs):
            u = users[who]
            jwt = create_access_token({"sub": str(u.id), "role": u.role.value})
            return await client.request(method, path, headers={"Authorization": f"Bearer {jwt}"}, **kwargs)
        yield call, users, [f"/projects/{pid}" for pid in ids]


@pytest.mark.asyncio
async def test_account_bound_invitation_and_revocation(workspace):
    call, users, (p, other) = workspace
    invite = {"email": users["alice"].email.upper(), "role": "admin"}
    response = await call("owner", "POST", p + "/invitations", json=invite)
    assert response.status_code == 201
    link = "/projects/team/invitations/" + response.json()["id"]
    assert (await call("owner", "POST", p + "/invitations", json=invite)).status_code == 409
    assert (await call("alice", "GET", p)).status_code == 404
    assert (await call("bob", "GET", "/projects/team/invitations")).json() == []
    assert (await call("bob", "POST", link + "/accept")).status_code == 404
    assert (await call("alice", "GET", "/projects/team/invitations")).json()[0]["role"] == "admin"
    assert (await call("alice", "POST", link + "/accept")).status_code == 200
    assert (await call("alice", "POST", link + "/accept")).status_code == 404
    assert (await call("alice", "GET", other)).status_code == 404
    assert (await call("alice", "GET", "/projects")).json()[0]["role"] == "admin"
    assert (await call("alice", "POST", p + "/invitations", json=invite)).status_code == 403
    owner_list = (await call("owner", "GET", p + "/members")).json()
    assert {row["email"] for row in owner_list} == {users["alice"].email, users["owner"].email}
    assert (await call("alice", "GET", p + "/members")).json()[0]["email"] is None
    target = p + "/members/" + str(users["alice"].id)
    assert (await call("owner", "PATCH", target + "?role=moderator")).status_code == 200
    assert (await call("alice", "GET", p)).json()["role"] == "moderator"
    assert (await call("owner", "DELETE", target)).status_code == 204
    assert (await call("alice", "GET", p)).status_code == 404


@pytest.mark.asyncio
async def test_team_limit_concurrency_and_distinct_accounts(workspace):
    call, users, (p, other) = workspace

    async def add(person, project):
        return await call("owner", "POST", project + "/invitations",
                          json={"email": users[person].email, "mode": "add"})

    a, b = await asyncio.gather(add("alice", p), add("bob", other))
    assert sorted([a.status_code, b.status_code]) == [201, 409]
    winner, second = ("alice", other) if a.status_code == 201 else ("bob", p)
    assert (await add(winner, second)).status_code == 201
    assert (await call("owner", "GET", p + "/invitations")).json()["seats"] == {"used": 1, "limit": 1}


@pytest.mark.asyncio
async def test_decline_revoke_expire_and_rollback_on_full(workspace):
    call, users, (p, other) = workspace
    endpoint = p + "/invitations"
    inbox = "/projects/team/invitations/"
    payload = {"email": users["alice"].email}
    assert (await call("owner", "POST", endpoint, json={**payload, "role": "owner"})).status_code == 400
    for action in ("decline", "revoke", "expire", "full"):
        key = (await call("owner", "POST", endpoint, json=payload)).json()["id"]
        if action == "decline":
            assert (await call("alice", "POST", inbox + key + "/decline")).status_code == 200
        elif action == "revoke":
            assert (await call("owner", "DELETE", other + "/invitations/" + key)).status_code == 404
            assert (await call("owner", "DELETE", endpoint + "/" + key)).status_code == 204
        elif action == "expire":
            async with AsyncSessionLocal() as db:
                await db.execute(text("UPDATE team_invitations SET expires_at=now()-interval '1 hour' WHERE id=:id"),
                                 {"id": key})
                await db.commit()
        else:
            assert (await call("owner", "POST", p + "/members", params={"member_email": users["bob"].email})).status_code == 201
            assert (await call("alice", "POST", inbox + key + "/accept")).status_code == 409
            assert (await call("alice", "GET", inbox.rstrip("/"))).json()[0]["id"] == key
            break
        assert (await call("alice", "POST", inbox + key + "/accept")).status_code == 404


@pytest.mark.asyncio
async def test_billing_request_and_manual_review(workspace):
    call, users, _ = workspace
    url = "/subscriptions/change-requests"
    queue = "/admin/billing/change-requests"
    plan = {"tier": "growth", "billing_cycle": "annually"}
    current = "/subscriptions/my-subscription"
    assert (await call("owner", "GET", current)).json()["subscription"]["tier"] == "free"
    assert (await call("owner", "POST", url, json={**plan, "price_usd": 1})).status_code == 422
    assert (await call("owner", "POST", "/subscriptions/upgrade", json=plan)).status_code == 403
    r1, r2 = await asyncio.gather(*(call("owner", "POST", url, json=plan) for _ in range(2)))
    assert sorted([r1.status_code, r2.status_code]) == [201, 409]
    row = (await call("owner", "GET", url + "/latest")).json()["request"]
    assert float(row["price_usd"]) == 590 and row["status"] == "pending"
    assert (await call("owner", "GET", current)).json()["subscription"]["tier"] == "free"
    assert (await call("bob", "GET", url + "/latest")).json()["request"] is None
    assert (await call("bob", "POST", url + "/" + row["id"] + "/cancel")).status_code == 404
    assert (await call("owner", "GET", queue)).status_code == 403
    assert row["id"] in [r["id"] for r in (await call("staff", "GET", queue)).json()["items"]]
    review = queue + "/" + row["id"] + "/review"
    approval = {"decision": "approve", "reference": "test-" + uuid4().hex}
    assert (await call("bob", "POST", review, json=approval)).status_code == 403
    assert (await call("staff", "POST", review, json={"decision": "approve"})).status_code == 422
    assert (await call("staff", "POST", review, json=approval)).status_code == 200
    assert (await call("staff", "POST", review, json=approval)).status_code == 409
    result = (await call("owner", "GET", current)).json()["subscription"]
    assert result["tier"] == "growth" and result["subscription"]["billing_cycle"] == "annually"
    assert result["subscription"]["expires_at"] and result["subscription"]["total_paid"] == 0
    assert (await call("owner", "GET", url + "/latest")).json()["request"]["status"] == "completed"
    assert (await call("owner", "POST", url, json=plan)).status_code == 409
    listing = "/admin/billing/subscriptions"
    assert (await call("owner", "GET", listing)).status_code == 403
    summary = (await call("staff", "GET", listing)).json()
    approved = next(item for item in summary["items"] if item["user_id"] == str(users["owner"].id))
    assert approved["tier"] == "growth" and approved["limit_team_members"] == 2
    assert summary["active_paid_tiers"] >= 1
    assert not {"stripe_customer_id", "extra_data", "password_hash"} & set(approved)
    async with AsyncSessionLocal() as restricted:
        await restricted.execute(text("SET LOCAL ROLE automio_app"))
        await set_tenant_seed_context(restricted, user_id=users["owner"].id)
        assert await restricted.scalar(text("SELECT count(*) FROM public.admin_subscription_directory")) == 0
    async with AsyncSessionLocal() as db:
        assert await db.scalar(text("""
            SELECT count(*) FROM admin_audit_logs WHERE safe_metadata->>'request'=:id
        """), {"id": row["id"]}) == 1


@pytest.mark.asyncio
async def test_cancellation_and_decline_never_change_access(workspace):
    call, users, _ = workspace
    url = "/subscriptions/change-requests"
    for decision in ("cancel", "decline"):
        response = await call("owner", "POST", url, json={"tier": "scale", "billing_cycle": "monthly"})
        key = response.json()["request"]["id"]
        if decision == "cancel":
            r = await call("owner", "POST", url + "/" + key + "/cancel")
        else:
            r = await call("staff", "POST", "/admin/billing/change-requests/" + key + "/review",
                           json={"decision": "decline"})
        assert r.status_code == 200
        assert (await call("owner", "GET", "/subscriptions/my-subscription")).json()["subscription"]["tier"] == "free"
