"""
ReplyLink MCP Server
====================

Exposes ReplyLink's Instagram automation, knowledge base, lead tracking,
and AI agent configuration to external MCP clients (Claude Desktop, Cursor,
Antigravity, etc.).

Supports two transports using the exact same tools/resources/prompts:
1. Streamable HTTP (`/mcp` mounted inside FastAPI in `app/main.py`)
   - Protected by Bearer token auth (`ReplyLinkTokenVerifier`):
     accepts either a Supabase user JWT or a static `MCP_API_TOKEN`
     (paired with `REPLYLINK_USER_ID` for local/CLI testing).
2. `stdio` (`python -m app.mcp_server`)
   - Ideal for local desktop AI clients; uses `REPLYLINK_USER_ID` from `.env`.
"""

import hmac
import json
import os
from typing import Any, Optional
from urllib.parse import urlparse

from dotenv import load_dotenv
from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver.exceptions import ResourceNotFoundError, ToolError
from mcp.server.transport_security import TransportSecuritySettings

from app.repositories.automation_repository import AutomationRepository
from app.schemas.automation import AutomationUpdate
from app.services import knowledge_service
from app.services.supabase_service import supabase

load_dotenv()

_STDIO_MODE = False


# ---------------------------------------------------------------------------
# 1. Authentication & Tenant Resolution
# ---------------------------------------------------------------------------

class ReplyLinkTokenVerifier(TokenVerifier):
    """
    Verifies incoming HTTP Bearer tokens for the `/mcp` endpoint.

    Resolution order:
    1. Optional static dev/API token (`MCP_API_TOKEN` + `REPLYLINK_USER_ID` in `.env`).
    2. Standard Supabase Auth JWT (`supabase.auth.get_user(token)`).
    """

    async def verify_token(self, token: str) -> AccessToken | None:
        if not token:
            return None

        configured_api_token = os.getenv("MCP_API_TOKEN")
        configured_user_id = os.getenv("REPLYLINK_USER_ID")

        if configured_api_token and configured_user_id:
            if hmac.compare_digest(token, configured_api_token):
                return AccessToken(
                    token=token,
                    client_id=configured_user_id,
                    subject=configured_user_id,
                    scopes=["replylink"],
                )

        try:
            user_response = supabase.auth.get_user(token)
            if user_response and user_response.user:
                user_id = str(user_response.user.id)
                return AccessToken(
                    token=token,
                    client_id=user_id,
                    subject=user_id,
                    scopes=["replylink"],
                )
        except Exception as exc:
            print(f"[MCP Auth] Supabase token verification failed: {exc}")

        return None


def _resolve_user_id() -> str:
    """
    Returns the authenticated ReplyLink `user_id` for the current MCP call.

    - Over HTTP: reads `subject` from the verified `AccessToken` context.
    - Over stdio: reads `REPLYLINK_USER_ID` from environment variables.
    """
    access_token = get_access_token()
    if access_token and access_token.subject:
        return access_token.subject

    if _STDIO_MODE:
        env_user_id = os.getenv("REPLYLINK_USER_ID")
        if env_user_id:
            return env_user_id
        raise ValueError(
            "REPLYLINK_USER_ID must be set in .env when running MCP over stdio."
        )

    raise PermissionError("Authentication required: missing valid ReplyLink token.")


def _build_auth_settings() -> AuthSettings:
    backend_url = os.getenv("BACKEND_URL", "http://localhost:8000").rstrip("/")
    return AuthSettings(
        issuer_url=backend_url,
        resource_server_url=f"{backend_url}/mcp",
        required_scopes=["replylink"],
        validate_token_resource=False,
    )


def _build_transport_security() -> TransportSecuritySettings:
    """
    Allows localhost, pytest's `testserver`, BACKEND_URL host, and any
    comma-separated entries in `MCP_ALLOWED_HOSTS`.
    """
    allowed_hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*", "testserver", "testserver:*"]
    allowed_origins = [
        "http://127.0.0.1:*",
        "http://localhost:*",
        "http://[::1]:*",
        "http://testserver",
    ]

    backend_url = os.getenv("BACKEND_URL", "").strip()
    if backend_url:
        parsed = urlparse(backend_url)
        if parsed.netloc and parsed.netloc not in allowed_hosts:
            allowed_hosts.append(parsed.netloc)
        if parsed.scheme and parsed.netloc:
            origin = f"{parsed.scheme}://{parsed.netloc}"
            if origin not in allowed_origins:
                allowed_origins.append(origin)

    extra_hosts = os.getenv("MCP_ALLOWED_HOSTS", "")
    for host in extra_hosts.split(","):
        host = host.strip()
        if host and host not in allowed_hosts:
            allowed_hosts.append(host)

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )


# ---------------------------------------------------------------------------
# 2. MCP Server Instance
# ---------------------------------------------------------------------------

mcp = MCPServer(
    name="ReplyLink",
    title="ReplyLink Instagram Automation MCP",
    description=(
        "Manage Instagram DM/comment automations, search the business knowledge base, "
        "inspect captured leads, and audit AI agent configuration."
    ),
    instructions=(
        "Use these tools to inspect and manage the authenticated user's ReplyLink "
        "Instagram automations, knowledge base FAQs, leads, and AI DM agent settings."
    ),
    version="1.0.0",
    token_verifier=ReplyLinkTokenVerifier(),
    auth=_build_auth_settings(),
)


# ---------------------------------------------------------------------------
# 3. MCP Tools (Model-Controlled Actions)
# ---------------------------------------------------------------------------

@mcp.tool()
def get_dashboard_stats() -> dict[str, Any]:
    """
    Get aggregate ReplyLink metrics (total automations, messages sent,
    conversations started, and link clicks) for the authenticated user.
    """
    user_id = _resolve_user_id()
    response = (
        supabase.table("automations")
        .select("id, runs_count, clicks_count")
        .eq("user_id", user_id)
        .execute()
    )
    rows = response.data or []
    messages_sent = sum((row.get("runs_count") or 0) for row in rows)
    link_clicks = sum((row.get("clicks_count") or 0) for row in rows)

    return {
        "total_automations": len(rows),
        "messages_sent": messages_sent,
        "conversations_started": messages_sent,
        "link_clicks": link_clicks,
    }


@mcp.tool()
def list_automations(include_inactive: bool = True) -> dict[str, Any]:
    """
    List the authenticated user's Instagram automations with trigger keywords
    and performance counters.
    """
    user_id = _resolve_user_id()
    automations = AutomationRepository.get_automations_by_user(user_id) or []

    results: list[dict[str, Any]] = []
    for item in automations:
        is_active = bool(item.get("active")) and item.get("status") == "Active"
        if not include_inactive and not is_active:
            continue
        results.append(
            {
                "id": item.get("id"),
                "name": item.get("name"),
                "automation_type": item.get("automation_type"),
                "status": item.get("status"),
                "active": item.get("active"),
                "keyword": item.get("keyword"),
                "runs_count": item.get("runs_count", 0),
                "clicks_count": item.get("clicks_count", 0),
                "created_at": item.get("created_at"),
            }
        )
    return {"automations": results, "total": len(results)}


@mcp.tool()
def toggle_automation(automation_id: str, active: bool) -> dict[str, Any]:
    """
    Activate or pause one of the user's Instagram automations by ID.
    """
    user_id = _resolve_user_id()
    existing = AutomationRepository.get_automation_by_id(automation_id)
    if not existing or existing.get("user_id") != user_id:
        raise ToolError(f"Automation '{automation_id}' not found for current user.")

    new_status = "Active" if active else "Draft"
    updated = AutomationRepository.update_automation(
        automation_id,
        AutomationUpdate(active=active, status=new_status),
    )
    if not updated:
        raise ToolError(f"Failed to update automation '{automation_id}'.")

    return {
        "id": updated.get("id"),
        "name": updated.get("name"),
        "active": updated.get("active"),
        "status": updated.get("status"),
    }


@mcp.tool()
def search_knowledge_base(query: str, limit: int = 5) -> dict[str, Any]:
    """
    Run semantic vector search across the user's ReplyLink knowledge base
    to find matching FAQs and product answers.
    """
    user_id = _resolve_user_id()
    clamped_limit = max(1, min(limit, 20))
    matches = (
        knowledge_service.search_relevant_knowledge(
            user_id=user_id,
            user_message=query,
            limit=clamped_limit,
        )
        or []
    )
    return {"matches": matches, "total": len(matches)}


@mcp.tool()
def add_knowledge_entry(
    question: str,
    answer: str,
    aliases: Optional[list[str]] = None,
) -> dict[str, Any]:
    """
    Add a new FAQ entry to the user's ReplyLink knowledge base and automatically
    generate its search embedding.
    """
    user_id = _resolve_user_id()
    created = knowledge_service.create_knowledge(
        user_id=user_id,
        question=question,
        aliases=aliases or [],
        answer=answer,
    )
    if not created:
        raise ToolError("Failed to create knowledge base entry.")
    return created


@mcp.tool()
def list_leads(status: Optional[str] = None, limit: int = 20) -> dict[str, Any]:
    """
    List leads captured by ReplyLink automations for the authenticated user,
    optionally filtered by status (e.g., NEW).
    """
    user_id = _resolve_user_id()
    clamped_limit = max(1, min(limit, 100))
    query = (
        supabase.table("leads")
        .select("*")
        .eq("user_id", user_id)
    )
    if status:
        query = query.eq("status", status)
    response = query.order("created_at", desc=True).limit(clamped_limit).execute()
    leads = response.data or []
    return {"leads": leads, "total": len(leads)}


@mcp.tool()
def get_ai_agent_config(instagram_account_id: Optional[str] = None) -> dict[str, Any]:
    """
    Fetch AI DM agent configurations (persona, active state, booking link,
    and handoff rules) for the user's connected Instagram accounts.
    """
    user_id = _resolve_user_id()
    query = supabase.table("ai_agents").select("*").eq("user_id", user_id)
    if instagram_account_id:
        query = query.eq("instagram_account_id", instagram_account_id)
    response = query.execute()
    agents = response.data or []
    return {"agents": agents, "total": len(agents)}


# ---------------------------------------------------------------------------
# 4. MCP Resources (Read-Only Context URIs)
# ---------------------------------------------------------------------------

@mcp.resource("replylink://overview", mime_type="application/json")
def get_account_overview() -> str:
    """
    Snapshot of connected Instagram accounts and aggregate automation metrics.
    """
    user_id = _resolve_user_id()
    accounts_res = (
        supabase.table("connected_accounts")
        .select("instagram_account_id, instagram_username, active")
        .eq("user_id", user_id)
        .execute()
    )
    stats = get_dashboard_stats()
    payload = {
        "user_id": user_id,
        "connected_accounts": accounts_res.data or [],
        "stats": stats,
    }
    return json.dumps(payload, indent=2, default=str)


@mcp.resource("replylink://automations/{automation_id}", mime_type="application/json")
def get_automation_resource(automation_id: str) -> str:
    """
    Full JSON configuration of a specific ReplyLink automation owned by the user.
    """
    user_id = _resolve_user_id()
    automation = AutomationRepository.get_automation_by_id(automation_id)
    if not automation or automation.get("user_id") != user_id:
        raise ResourceNotFoundError(
            f"Automation '{automation_id}' not found for current user."
        )
    return json.dumps(automation, indent=2, default=str)


# ---------------------------------------------------------------------------
# 5. MCP Prompts (Reusable Workflows)
# ---------------------------------------------------------------------------

@mcp.prompt()
def audit_automations(focus_area: str = "conversions") -> str:
    """
    Prompt template asking the AI assistant to audit the user's ReplyLink
    automations, AI agent settings, and knowledge base.
    """
    return (
        f"Please audit my ReplyLink Instagram setup with a focus on '{focus_area}'.\n"
        "1. Call `get_dashboard_stats` and `list_automations` to review performance.\n"
        "2. Call `get_ai_agent_config` to inspect my AI DM persona and handoff rules.\n"
        "3. Summarize top-performing vs. underperforming automations and recommend "
        "concrete improvements to keywords, opening DMs, or knowledge base coverage."
    )


# ---------------------------------------------------------------------------
# 6. ASGI & Local CLI Entrypoints
# ---------------------------------------------------------------------------

def create_mcp_http_app():
    """
    Builds the Starlette Streamable HTTP ASGI sub-app served at `/mcp`.
    Must be created before FastAPI lifespan starts `mcp.session_manager.run()`.
    """
    return mcp.streamable_http_app(
        streamable_http_path="/mcp",
        transport_security=_build_transport_security(),
    )


if __name__ == "__main__":
    _STDIO_MODE = True
    mcp.run(transport="stdio")
