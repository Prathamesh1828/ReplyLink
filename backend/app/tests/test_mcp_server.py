import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx2
import pytest
from fastapi import FastAPI
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from app import mcp_server as mcp_module
from app.main import app as real_app


@pytest.fixture
def mcp_auth_env(monkeypatch):
    monkeypatch.setenv("MCP_API_TOKEN", "test-secret-token")
    monkeypatch.setenv("REPLYLINK_USER_ID", "user-123")


def _make_supabase_table_mock(rows_by_table: dict[str, list[dict]]):
    mock_supabase = MagicMock()

    def table_side_effect(table_name: str):
        query = MagicMock()
        rows = rows_by_table.get(table_name, [])
        query.select.return_value = query
        query.eq.return_value = query
        query.order.return_value = query
        query.limit.return_value = query
        query.execute.return_value = SimpleNamespace(data=rows)
        return query

    mock_supabase.table.side_effect = table_side_effect
    return mock_supabase


def _build_fresh_mcp_test_app() -> FastAPI:
    test_app = FastAPI()
    test_app.mount("/", mcp_module.create_mcp_http_app())
    return test_app


@pytest.mark.asyncio
async def test_existing_fastapi_home_route_still_works():
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=real_app),
        base_url="http://testserver",
    ) as client:
        response = await client.get("/")
        assert response.status_code == 200
        assert response.json() == {"status": "ReplyLink Running"}


@pytest.mark.asyncio
async def test_real_app_mcp_auth_and_roundtrip_tools_resources_prompts(mcp_auth_env, monkeypatch):
    mock_supabase = _make_supabase_table_mock(
        {
            "automations": [
                {"id": "auto-1", "runs_count": 12, "clicks_count": 4},
                {"id": "auto-2", "runs_count": 8, "clicks_count": 2},
            ],
            "connected_accounts": [
                {
                    "instagram_account_id": "ig-1",
                    "instagram_username": "replylink.demo",
                    "active": True,
                }
            ],
            "leads": [
                {"id": "lead-1", "user_id": "user-123", "username": "alice", "status": "NEW"}
            ],
            "ai_agents": [
                {"instagram_account_id": "ig-1", "is_active": True, "persona": "Sales helper"}
            ],
        }
    )
    monkeypatch.setattr(mcp_module, "supabase", mock_supabase)
    monkeypatch.setattr(
        mcp_module.AutomationRepository,
        "get_automations_by_user",
        lambda uid: [
            {
                "id": "auto-1",
                "user_id": uid,
                "name": "Pricing DM",
                "automation_type": "auto_dm_comments",
                "status": "Active",
                "active": True,
                "keyword": "PRICE",
                "runs_count": 12,
                "clicks_count": 4,
                "created_at": "2026-12-01T00:00:00Z",
            }
        ],
    )

    async with mcp_module.mcp.session_manager.run():
        # 1. Unauthenticated call on the real FastAPI app is rejected
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=real_app),
            base_url="http://testserver",
        ) as unauth_client:
            unauth_res = await unauth_client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
            )
            assert unauth_res.status_code == 401

        # 2. Authenticated MCP client round-trip against the real FastAPI app
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=real_app),
            base_url="http://testserver",
            headers={"Authorization": "Bearer test-secret-token"},
        ) as http_client:
            async with streamable_http_client(
                "http://testserver/mcp",
                http_client=http_client,
            ) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()

                    tools_result = await session.list_tools()
                    tool_names = {t.name for t in tools_result.tools}
                    assert {
                        "get_dashboard_stats",
                        "list_automations",
                        "toggle_automation",
                        "search_knowledge_base",
                        "add_knowledge_entry",
                        "list_leads",
                        "get_ai_agent_config",
                    }.issubset(tool_names)

                    stats_res = await session.call_tool("get_dashboard_stats", {})
                    stats_payload = json.loads(stats_res.content[0].text)
                    assert stats_payload == {
                        "total_automations": 2,
                        "messages_sent": 20,
                        "conversations_started": 20,
                        "link_clicks": 6,
                    }

                    autos_res = await session.call_tool("list_automations", {})
                    autos_payload = json.loads(autos_res.content[0].text)
                    assert autos_payload["total"] == 1
                    assert autos_payload["automations"][0]["keyword"] == "PRICE"

                    leads_res = await session.call_tool("list_leads", {})
                    leads_payload = json.loads(leads_res.content[0].text)
                    assert leads_payload["total"] == 1
                    assert leads_payload["leads"][0]["username"] == "alice"

                    resources_res = await session.list_resources()
                    resource_uris = {str(r.uri) for r in resources_res.resources}
                    assert "replylink://overview" in resource_uris

                    overview_res = await session.read_resource("replylink://overview")
                    overview_payload = json.loads(overview_res.contents[0].text)
                    assert overview_payload["user_id"] == "user-123"
                    assert (
                        overview_payload["connected_accounts"][0]["instagram_username"]
                        == "replylink.demo"
                    )

                    prompts_res = await session.list_prompts()
                    prompt_names = {p.name for p in prompts_res.prompts}
                    assert "audit_automations" in prompt_names


@pytest.mark.asyncio
async def test_mcp_tenant_isolation_blocks_other_users_automation(mcp_auth_env, monkeypatch):
    monkeypatch.setattr(
        mcp_module.AutomationRepository,
        "get_automation_by_id",
        lambda _aid: {"id": "auto-other", "user_id": "different-user"},
    )

    isolated_app = _build_fresh_mcp_test_app()
    async with mcp_module.mcp.session_manager.run():
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=isolated_app),
            base_url="http://testserver",
            headers={"Authorization": "Bearer test-secret-token"},
        ) as http_client:
            async with streamable_http_client(
                "http://testserver/mcp",
                http_client=http_client,
            ) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    result = await session.call_tool(
                        "toggle_automation",
                        {"automation_id": "auto-other", "active": False},
                    )
                    assert result.is_error is True
                    assert "not found for current user" in result.content[0].text
