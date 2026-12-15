"""Contract test validating FastAPI health routes and Docker Compose healthcheck configuration."""

import re
from pathlib import Path
import pytest
from httpx import AsyncClient, ASGITransport
from app.main import app


@pytest.mark.asyncio
async def test_fastapi_health_endpoint_contract():
    """Verify that /health responds with 200 OK and healthy status without database dependency."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data.get("status") == "healthy"
        assert "timestamp" in data


@pytest.mark.asyncio
async def test_fastapi_api_v1_health_returns_404():
    """Prove that legacy /api/v1/health does not exist, guarding against accidental route regression."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/api/v1/health")
        assert resp.status_code == 404


def test_docker_compose_healthcheck_targets_registered_health_endpoint():
    """Verify that docker-compose.prod.yml queries /health and not /api/v1/health."""
    compose_path = Path(__file__).resolve().parents[3] / "docker-compose.prod.yml"
    assert compose_path.exists(), "docker-compose.prod.yml must exist at repo root"
    content = compose_path.read_text(encoding="utf-8")

    # Match the backend healthcheck command
    backend_hc = re.search(r"backend:.*?healthcheck:.*?test:\s*\[(.*?)\]", content, re.DOTALL)
    assert backend_hc is not None, "backend healthcheck test definition not found"
    hc_command = backend_hc.group(1)

    assert "http://127.0.0.1:8000/health" in hc_command
    assert "http://127.0.0.1:8000/api/v1/health" not in hc_command
