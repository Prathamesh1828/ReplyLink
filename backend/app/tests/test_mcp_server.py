import base64
import hashlib
import json
import re
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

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
    monkeypatch.setenv("MCP_OAUTH_SECRET", "test-oauth-signing-secret-32-bytes")


def _make_supabase_table_mock(rows_by_table: dict[str, list[dict]]):
    mock_supabase = MagicMock()

    def table_side_effect(table_name: str):
        query = MagicMock()
        rows = rows_by_table.get(table_name, [])
        query.select.return_value = query
        query.eq.return_value = query
        query.in_.return_value = query
        query.order.return_value = query
        query.limit.return_value = query
        query.insert.return_value = query
        query.update.return_value = query
        query.delete.return_value = query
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
async def test_real_app_mcp_auth_and_expanded_tools(mcp_auth_env, monkeypatch):
    mock_supabase = _make_supabase_table_mock(
        {
            "automations": [
                {"id": "auto-1", "automation_type": "auto_dm_comments", "runs_count": 12, "clicks_count": 4},
                {"id": "auto-2", "automation_type": "auto_reply_dm", "runs_count": 8, "clicks_count": 2},
            ],
            "connected_accounts": [
                {
                    "instagram_account_id": "ig-1",
                    "instagram_username": "replylink.demo",
                    "active": True,
                }
            ],
            "automation_runs": [
                {"automation_id": "auto-1", "username": "alice", "created_at": "2026-12-01T10:00:00Z"},
                {"automation_id": "auto-2", "username": "alice", "created_at": "2026-12-02T10:00:00Z"},
                {"automation_id": "auto-1", "username": "replylink.demo", "created_at": "2026-12-03T10:00:00Z"},
            ],
            "leads": [
                {"id": "lead-1", "user_id": "user-123", "username": "alice", "status": "NEW"}
            ],
            "ai_agents": [
                {
                    "id": "agent-1",
                    "instagram_account_id": "ig-1",
                    "is_active": True,
                    "persona": "Sales helper",
                    "fallback_message": "Sorry!",
                    "cal_booking_link": "cal.com/demo",
                    "config": {"tone": "Friendly"},
                }
            ],
            "paused_chats": [],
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
    monkeypatch.setattr(
        mcp_module.AutomationRepository,
        "create_automation",
        lambda uid, payload: {
            "id": "auto-new",
            "user_id": uid,
            "name": payload.name,
            "automation_type": payload.automation_type,
            "status": payload.status,
            "active": payload.active,
            "keyword": payload.config.keywords[0],
        },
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
                        "create_automation",
                        "toggle_automation",
                        "search_knowledge_base",
                        "add_knowledge_entry",
                        "list_leads",
                        "list_contacts",
                        "get_ai_agent_config",
                        "update_ai_agent_config",
                        "list_paused_chats",
                        "pause_chat",
                        "resume_chat",
                    }.issubset(tool_names)

                    stats_res = await session.call_tool("get_dashboard_stats", {})
                    assert json.loads(stats_res.content[0].text)["messages_sent"] == 20

                    created_res = await session.call_tool(
                        "create_automation",
                        {
                            "name": "Guide Funnel",
                            "keywords": ["GUIDE"],
                            "opening_message": "Want the free guide?",
                            "final_link": "https://example.com/guide",
                        },
                    )
                    created_payload = json.loads(created_res.content[0].text)
                    assert created_payload["id"] == "auto-new"
                    assert created_payload["keyword"] == "GUIDE"
                    assert created_payload["status"] == "Draft"

                    contacts_res = await session.call_tool("list_contacts", {})
                    contacts_payload = json.loads(contacts_res.content[0].text)
                    assert contacts_payload["total"] == 1
                    assert contacts_payload["contacts"][0]["username"] == "alice"
                    assert contacts_payload["contacts"][0]["messages"] == 2

                    pause_res = await session.call_tool(
                        "pause_chat",
                        {"instagram_account_id": "ig-1", "sender_id": "sender-99"},
                    )
                    assert json.loads(pause_res.content[0].text)["paused"] is True

                    resume_res = await session.call_tool(
                        "resume_chat",
                        {"instagram_account_id": "ig-1", "sender_id": "sender-99"},
                    )
                    assert json.loads(resume_res.content[0].text)["paused"] is False

                    resources_res = await session.list_resources()
                    assert "replylink://overview" in {str(r.uri) for r in resources_res.resources}

                    prompts_res = await session.list_prompts()
                    assert "audit_automations" in {p.name for p in prompts_res.prompts}


@pytest.mark.asyncio
async def test_oauth_2_1_pkce_full_flow_for_claude_web(mcp_auth_env, monkeypatch):
    mock_supabase = _make_supabase_table_mock(
        {
            "automations": [{"id": "auto-1", "runs_count": 5, "clicks_count": 1}],
        }
    )
    async def _fake_auth(email: str, password: str) -> str:
        assert email == "founder@replylink.app"
        assert password == "super-secret-password"
        return "oauth-user-789"

    monkeypatch.setattr(mcp_module.oauth_provider, "_authenticate_user", _fake_auth)
    monkeypatch.setattr(mcp_module, "supabase", mock_supabase)

    oauth_app = _build_fresh_mcp_test_app()
    async with mcp_module.mcp.session_manager.run():
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=oauth_app),
            base_url="http://testserver",
            follow_redirects=False,
        ) as client:
            # 1. Discovery metadata endpoints
            as_meta = await client.get("/.well-known/oauth-authorization-server")
            assert as_meta.status_code == 200
            meta_json = as_meta.json()
            assert meta_json["registration_endpoint"].endswith("/register")
            assert meta_json["authorization_endpoint"].endswith("/authorize")
            assert meta_json["token_endpoint"].endswith("/token")

            rs_meta = await client.get("/.well-known/oauth-protected-resource/mcp")
            assert rs_meta.status_code == 200

            # 2. Dynamic Client Registration (DCR) simulating claude.ai
            reg_res = await client.post(
                "/register",
                json={
                    "client_name": "Claude Web",
                    "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "token_endpoint_auth_method": "client_secret_post",
                },
            )
            assert reg_res.status_code == 201
            reg_data = reg_res.json()
            client_id = reg_data["client_id"]
            client_secret = reg_data["client_secret"]

            # 3. PKCE + /authorize -> redirects to /mcp/oauth/login
            code_verifier = "test-pkce-verifier-string-with-sufficient-length-123456"
            code_challenge = (
                base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode()).digest())
                .rstrip(b"=")
                .decode()
            )
            auth_res = await client.get(
                "/authorize",
                params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
                    "code_challenge": code_challenge,
                    "code_challenge_method": "S256",
                    "state": "claude-state-1",
                    "scope": "replylink",
                },
            )
            assert auth_res.status_code == 302
            login_location = auth_res.headers["location"]
            assert "/mcp/oauth/login" in login_location
            login_path = urlparse(login_location).path + "?" + urlparse(login_location).query

            # 4. Render login form
            login_form_res = await client.get(login_path)
            assert login_form_res.status_code == 200
            assert "Claude Web" in login_form_res.text
            tx_match = re.search(r'name="tx" value="([^"]+)"', login_form_res.text)
            assert tx_match
            tx_id = tx_match.group(1)

            # 5. Submit ReplyLink email/password -> redirects back to claude.ai callback with code
            submit_res = await client.post(
                "/mcp/oauth/login",
                data={
                    "tx": tx_id,
                    "email": "founder@replylink.app",
                    "password": "super-secret-password",
                },
            )
            assert submit_res.status_code == 302
            callback_url = submit_res.headers["location"]
            assert callback_url.startswith("https://claude.ai/api/mcp/auth_callback")
            qs = parse_qs(urlparse(callback_url).query)
            assert qs["state"] == ["claude-state-1"]
            auth_code = qs["code"][0]

            # 6. Exchange authorization code + PKCE verifier for access & refresh tokens
            token_res = await client.post(
                "/token",
                data={
                    "grant_type": "authorization_code",
                    "code": auth_code,
                    "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "code_verifier": code_verifier,
                },
            )
            assert token_res.status_code == 200
            tokens = token_res.json()
            access_token = tokens["access_token"]
            refresh_token = tokens["refresh_token"]

            # 7. Use OAuth access token to call an MCP tool
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=oauth_app),
                base_url="http://testserver",
                headers={"Authorization": f"Bearer {access_token}"},
            ) as mcp_http_client:
                async with streamable_http_client(
                    "http://testserver/mcp",
                    http_client=mcp_http_client,
                ) as (read_stream, write_stream):
                    async with ClientSession(read_stream, write_stream) as session:
                        await session.initialize()
                        stats = await session.call_tool("get_dashboard_stats", {})
                        assert json.loads(stats.content[0].text)["messages_sent"] == 5

            # 8. Refresh token rotation works
            refresh_res = await client.post(
                "/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": client_id,
                    "client_secret": client_secret,
                },
            )
            assert refresh_res.status_code == 200
            assert refresh_res.json()["access_token"] != access_token

            # 9. Revoke access token -> subsequent MCP call is rejected (401)
            revoke_res = await client.post(
                "/revoke",
                data={
                    "token": access_token,
                    "client_id": client_id,
                    "client_secret": client_secret,
                },
            )
            assert revoke_res.status_code == 200

            revoked_call = await client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {access_token}"},
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
            )
            assert revoked_call.status_code == 401


@pytest.mark.asyncio
async def test_oauth_google_login_flow_for_claude_web(mcp_auth_env, monkeypatch):
    monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setenv("BACKEND_URL", "http://testserver")

    async def _fake_google_exchange(auth_code: str, code_verifier: str) -> str:
        assert auth_code == "supa-google-code-1"
        assert len(code_verifier) > 20
        return "google-user-456"

    monkeypatch.setattr(
        mcp_module.oauth_provider,
        "_exchange_supabase_pkce_code",
        _fake_google_exchange,
    )

    oauth_app = _build_fresh_mcp_test_app()
    async with mcp_module.mcp.session_manager.run():
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=oauth_app),
            base_url="http://testserver",
            follow_redirects=False,
        ) as client:
            reg_res = await client.post(
                "/register",
                json={
                    "client_name": "Claude Web",
                    "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "token_endpoint_auth_method": "client_secret_post",
                },
            )
            reg_data = reg_res.json()
            client_id = reg_data["client_id"]
            client_secret = reg_data["client_secret"]

            code_verifier = "google-pkce-verifier-string-with-sufficient-length-1234"
            code_challenge = (
                base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode()).digest())
                .rstrip(b"=")
                .decode()
            )
            auth_res = await client.get(
                "/authorize",
                params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
                    "code_challenge": code_challenge,
                    "code_challenge_method": "S256",
                    "state": "claude-google-state",
                    "scope": "replylink",
                },
            )
            login_url = urlparse(auth_res.headers["location"])
            login_form = await client.get(login_url.path + "?" + login_url.query)
            assert "Continue with Google" in login_form.text
            tx_id = re.search(r'name="tx" value="([^"]+)"', login_form.text).group(1)

            google_start = await client.get(f"/mcp/oauth/google?tx={tx_id}")
            assert google_start.status_code == 302
            assert google_start.headers["location"].startswith(
                "https://example.supabase.co/auth/v1/authorize"
            )
            assert "provider=google" in google_start.headers["location"]
            assert google_start.cookies.get("rl_mcp_tx") == tx_id

            callback_res = await client.get(
                "/mcp/oauth/google/callback?code=supa-google-code-1",
            )
            assert callback_res.status_code == 302
            cb_url = callback_res.headers["location"]
            assert cb_url.startswith("https://claude.ai/api/mcp/auth_callback")
            qs = parse_qs(urlparse(cb_url).query)
            assert qs["state"] == ["claude-google-state"]

            token_res = await client.post(
                "/token",
                data={
                    "grant_type": "authorization_code",
                    "code": qs["code"][0],
                    "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "code_verifier": code_verifier,
                },
            )
            assert token_res.status_code == 200
            assert "access_token" in token_res.json()


@pytest.mark.asyncio
async def test_mcp_tenant_isolation_blocks_other_users_resources(mcp_auth_env, monkeypatch):
    monkeypatch.setattr(
        mcp_module.AutomationRepository,
        "get_automation_by_id",
        lambda _aid: {"id": "auto-other", "user_id": "different-user"},
    )
    mock_supabase = _make_supabase_table_mock({"connected_accounts": []})
    monkeypatch.setattr(mcp_module, "supabase", mock_supabase)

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

                    toggle_res = await session.call_tool(
                        "toggle_automation",
                        {"automation_id": "auto-other", "active": False},
                    )
                    assert toggle_res.is_error is True
                    assert "not found for current user" in toggle_res.content[0].text

                    agent_res = await session.call_tool(
                        "update_ai_agent_config",
                        {"instagram_account_id": "ig-other", "is_active": True},
                    )
                    assert agent_res.is_error is True
                    assert "not found for current user" in agent_res.content[0].text
