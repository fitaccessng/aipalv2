import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app


@pytest.mark.asyncio
async def test_health():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/api/v2/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["version"] == "2.0.0"
    assert "configured_provider" in data
    assert "active_provider" in data
    assert "active_model" in data
    assert "provider_ready" in data
    assert "fallback_active" in data
    assert "fallback_reason" in data
    assert "api_key" not in str(data).lower()
