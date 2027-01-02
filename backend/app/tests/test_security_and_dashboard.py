from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from app.core.dependencies import get_current_user
from app.main import app


@pytest.fixture
def auth_as_user_1():
    app.dependency_overrides[get_current_user] = lambda: "user-1"
    yield
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_automations_require_auth_and_enforce_ownership(monkeypatch):
    from app.api import automations as auto_api

    monkeypatch.setattr(
        auto_api.AutomationRepository,
        "get_automation_by_id",
        lambda aid: {"id": aid, "user_id": "user-2", "name": "Secret", "automation_type": "auto_dm_comments", "created_at": "2026-12-01T00:00:00Z"},
    )

    # 1. Unauthenticated requests are rejected
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        assert (await client.get("/api/automations/auto-1")).status_code in (401, 403)
        assert (await client.put("/api/automations/auto-1", json={"name": "hack"})).status_code in (401, 403)
        assert (await client.delete("/api/automations/auto-1")).status_code in (401, 403)

    # 2. Authenticated as user-1 cannot access user-2's automation (404)
    app.dependency_overrides[get_current_user] = lambda: "user-1"
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            assert (await client.get("/api/automations/auto-1")).status_code == 404
            assert (await client.put("/api/automations/auto-1", json={"name": "hack"})).status_code == 404
            assert (await client.delete("/api/automations/auto-1")).status_code == 404
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_knowledge_endpoints_require_auth_and_enforce_ownership(monkeypatch):
    from app.api import knowledge as kb_api

    # 1. Unauthenticated request rejected
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        assert (await client.get("/api/knowledge")).status_code in (401, 403)
        assert (await client.delete("/api/knowledge/kb-1")).status_code in (401, 403)

    # 2. Authenticated as user-1 cannot view/delete user-2's entry
    monkeypatch.setattr(kb_api.KnowledgeRepository, "get_by_id_for_user", lambda **_kw: None)
    app.dependency_overrides[get_current_user] = lambda: "user-1"
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            assert (await client.get("/api/knowledge/kb-other")).status_code == 404
            assert (await client.delete("/api/knowledge/kb-other")).status_code == 404
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_dashboard_chart_aggregates_real_runs(auth_as_user_1, monkeypatch):
    from app.api import dashboard as dash_api

    today = datetime.now(timezone.utc).date()
    yesterday = today - timedelta(days=1)

    mock_supabase = MagicMock()

    def table_side_effect(name: str):
        q = MagicMock()
        q.select.return_value = q
        q.eq.return_value = q
        q.in_.return_value = q
        q.gte.return_value = q
        if name == "automations":
            q.execute.return_value = SimpleNamespace(data=[{"id": "auto-1"}])
        elif name == "automation_runs":
            q.execute.return_value = SimpleNamespace(
                data=[
                    {"created_at": f"{today.isoformat()}T10:00:00+00:00"},
                    {"created_at": f"{today.isoformat()}T11:00:00+00:00"},
                    {"created_at": f"{yesterday.isoformat()}T09:00:00+00:00"},
                ]
            )
        else:
            q.execute.return_value = SimpleNamespace(data=[])
        return q

    mock_supabase.table.side_effect = table_side_effect
    monkeypatch.setattr(dash_api, "supabase", mock_supabase)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        res = await client.get("/api/dashboard/chart")
        assert res.status_code == 200
        series = res.json()
        assert len(series) == 7
        assert series[-1]["total"] == 2
        assert series[-2]["total"] == 1
        assert sum(point["total"] for point in series[:-2]) == 0
