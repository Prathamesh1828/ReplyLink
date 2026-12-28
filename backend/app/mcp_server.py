"""
ReplyLink MCP Server
====================

Exposes ReplyLink's Instagram automation, knowledge base, lead tracking,
contacts, paused chats (human handoffs), and AI agent configuration to
external MCP clients (claude.ai, Claude Desktop, Cursor, Antigravity, etc.).

Supports two transports using the exact same tools/resources/prompts:
1. Streamable HTTP (`/mcp` mounted inside FastAPI in `app/main.py`)
   - Supports OAuth 2.1 + PKCE + Dynamic Client Registration (for claude.ai web)
   - Also accepts `MCP_API_TOKEN` or Supabase JWT Bearer tokens
2. `stdio` (`python -m app.mcp_server`)
   - Ideal for local desktop AI clients; uses `REPLYLINK_USER_ID` from `.env`.
"""

import json
import os
from typing import Any, Optional
from urllib.parse import urlparse

from dotenv import load_dotenv
from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import (
    AuthSettings,
    ClientRegistrationOptions,
    RevocationOptions,
)
from mcp.server.mcpserver.exceptions import ResourceNotFoundError, ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import Response

from app.mcp_oauth import DEFAULT_SCOPE, ReplyLinkOAuthProvider
from app.repositories.automation_repository import AutomationRepository
from app.schemas.automation import (
    AutomationCreate,
    AutomationUpdate,
    BuilderStateSchema,
)
from app.services import knowledge_service
from app.services.supabase_service import supabase

load_dotenv()

_STDIO_MODE = False


# ---------------------------------------------------------------------------
# 1. Tenant Resolution & Auth/Transport Configuration
# ---------------------------------------------------------------------------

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
        required_scopes=[DEFAULT_SCOPE],
        scopes_supported=[DEFAULT_SCOPE],
        validate_token_resource=False,
        client_registration_options=ClientRegistrationOptions(
            enabled=True,
            valid_scopes=[DEFAULT_SCOPE],
            default_scopes=[DEFAULT_SCOPE],
        ),
        revocation_options=RevocationOptions(enabled=True),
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
        "https://claude.ai",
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
# 2. MCP Server Instance & OAuth Login Route
# ---------------------------------------------------------------------------

oauth_provider = ReplyLinkOAuthProvider()

mcp = MCPServer(
    name="ReplyLink",
    title="ReplyLink Instagram Automation MCP",
    description=(
        "Manage Instagram DM/comment automations, search the business knowledge base, "
        "inspect captured leads & contacts, manage paused chats, and configure AI agents."
    ),
    instructions=(
        "Use these tools to inspect and manage the authenticated user's ReplyLink "
        "Instagram automations, knowledge base FAQs, leads, contacts, paused chats, "
        "and AI DM agent settings."
    ),
    version="1.1.0",
    auth_server_provider=oauth_provider,
    auth=_build_auth_settings(),
)


@mcp.custom_route("/mcp/oauth/login", methods=["GET", "POST"])
async def mcp_oauth_login(request: Request) -> Response:
    """ReplyLink sign-in form for OAuth 2.1 authorization requests."""
    return await oauth_provider.handle_login_page(request)


@mcp.custom_route("/mcp/oauth/google", methods=["GET"])
async def mcp_oauth_google(request: Request) -> Response:
    """Starts Supabase Google OAuth PKCE flow for MCP login."""
    return await oauth_provider.handle_google_login(request)


@mcp.custom_route("/mcp/oauth/google/callback", methods=["GET"])
async def mcp_oauth_google_callback(request: Request) -> Response:
    """Handles Supabase Google OAuth callback and redirects back to the MCP client."""
    return await oauth_provider.handle_google_callback(request)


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
def create_automation(
    name: str,
    keywords: list[str],
    opening_message: str,
    final_link: str = "",
    final_message: str = "Here is the link you requested!",
    automation_type: str = "auto_dm_comments",
    public_reply_enabled: bool = False,
    public_replies: Optional[list[str]] = None,
    button_label: str = "Send me the link",
    final_link_label: str = "Open Link",
    activate_immediately: bool = False,
) -> dict[str, Any]:
    """
    Create a new Instagram automation (comment-to-DM, story reply, or DM reply).
    Defaults to Draft unless `activate_immediately=True`.
    """
    user_id = _resolve_user_id()
    cleaned_keywords = [k.strip() for k in keywords if k and k.strip()]
    if not cleaned_keywords:
        raise ToolError("At least one non-empty keyword is required.")

    allowed_types = {"auto_dm_comments", "auto_reply_story", "auto_reply_dm"}
    if automation_type not in allowed_types:
        raise ToolError(
            f"Unsupported automation_type '{automation_type}'. Use one of: {sorted(allowed_types)}."
        )

    builder_config = BuilderStateSchema(
        automationName=name,
        postSelection="all",
        keywordType="specific",
        keywords=cleaned_keywords,
        publicReplyEnabled=public_reply_enabled,
        publicReplies=public_replies or ["Check your DMs!"],
        openingMessageEnabled=True,
        openingMessage=opening_message,
        buttonLabel=button_label,
        askToFollowEnabled=False,
        askToFollowMessage="Please follow us first to unlock the link!",
        profileButtonLabel="View Profile",
        imFollowingButtonLabel="I'm Following",
        finalMessage=final_message,
        finalLink=final_link,
        finalLinkLabel=final_link_label,
    )
    payload = AutomationCreate(
        name=name,
        automation_type=automation_type,
        status="Active" if activate_immediately else "Draft",
        config=builder_config,
        active=activate_immediately,
    )
    created = AutomationRepository.create_automation(user_id, payload)
    if not created:
        raise ToolError("Failed to create automation.")

    return {
        "id": created.get("id"),
        "name": created.get("name"),
        "automation_type": created.get("automation_type"),
        "status": created.get("status"),
        "active": created.get("active"),
        "keyword": created.get("keyword"),
    }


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
    query = supabase.table("leads").select("*").eq("user_id", user_id)
    if status:
        query = query.eq("status", status)
    response = query.order("created_at", desc=True).limit(clamped_limit).execute()
    leads = response.data or []
    return {"leads": leads, "total": len(leads)}


@mcp.tool()
def list_contacts(limit: int = 25) -> dict[str, Any]:
    """
    List Instagram users who interacted with the user's ReplyLink automations
    along with their source (Comment, Story Reply, DM, AI Agent) and message counts.
    """
    user_id = _resolve_user_id()
    clamped_limit = max(1, min(limit, 100))

    autos_res = (
        supabase.table("automations")
        .select("id, automation_type")
        .eq("user_id", user_id)
        .execute()
    )
    automations = autos_res.data or []
    if not automations:
        return {"contacts": [], "total": 0}

    account_res = (
        supabase.table("connected_accounts")
        .select("instagram_username")
        .eq("user_id", user_id)
        .execute()
    )
    business_username = (
        account_res.data[0].get("instagram_username") if account_res.data else None
    )

    auto_types = {a["id"]: a.get("automation_type") for a in automations}
    runs_res = (
        supabase.table("automation_runs")
        .select("automation_id, username, created_at")
        .in_("automation_id", list(auto_types.keys()))
        .order("created_at", desc=False)
        .execute()
    )

    source_labels = {
        "auto_dm_comments": "Comment",
        "auto_reply_story": "Story Reply",
        "auto_reply_dm": "DM",
        "dm_reply": "DM",
        "ai_agent": "AI Agent",
    }

    contacts_map: dict[str, dict[str, Any]] = {}
    for run in runs_res.data or []:
        username = run.get("username")
        if not username or username == business_username:
            continue
        source = source_labels.get(auto_types.get(run.get("automation_id")), "Unknown")
        if username not in contacts_map:
            contacts_map[username] = {
                "username": username,
                "handle": f"@{username}",
                "source": source,
                "first_contact": run.get("created_at"),
                "last_active": run.get("created_at"),
                "messages": 1,
            }
        else:
            contacts_map[username]["messages"] += 1
            contacts_map[username]["last_active"] = run.get("created_at")

    contacts = sorted(
        contacts_map.values(),
        key=lambda c: c.get("last_active") or "",
        reverse=True,
    )[:clamped_limit]
    return {"contacts": contacts, "total": len(contacts)}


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


@mcp.tool()
def update_ai_agent_config(
    instagram_account_id: str,
    is_active: Optional[bool] = None,
    persona: Optional[str] = None,
    fallback_message: Optional[str] = None,
    cal_booking_link: Optional[str] = None,
    config_updates: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """
    Update the AI DM agent settings for one of the user's connected Instagram accounts.
    Only fields provided are changed; existing settings are preserved.
    """
    user_id = _resolve_user_id()

    account_check = (
        supabase.table("connected_accounts")
        .select("instagram_account_id")
        .eq("user_id", user_id)
        .eq("instagram_account_id", instagram_account_id)
        .execute()
    )
    if not account_check.data:
        raise ToolError(
            f"Connected Instagram account '{instagram_account_id}' not found for current user."
        )

    existing_res = (
        supabase.table("ai_agents")
        .select("*")
        .eq("user_id", user_id)
        .eq("instagram_account_id", instagram_account_id)
        .execute()
    )
    existing = existing_res.data[0] if existing_res.data else {}

    merged_config = dict(existing.get("config") or {})
    if config_updates:
        merged_config.update(config_updates)

    payload = {
        "user_id": user_id,
        "instagram_account_id": instagram_account_id,
        "is_active": is_active if is_active is not None else existing.get("is_active", False),
        "persona": (
            persona
            if persona is not None
            else existing.get("persona", "You are a helpful and polite sales assistant.")
        ),
        "fallback_message": (
            fallback_message
            if fallback_message is not None
            else existing.get(
                "fallback_message",
                "I'm having trouble understanding right now. Please try again later.",
            )
        ),
        "cal_booking_link": (
            cal_booking_link
            if cal_booking_link is not None
            else existing.get("cal_booking_link", "")
        ),
        "config": merged_config,
    }

    if existing.get("id"):
        res = (
            supabase.table("ai_agents")
            .update(payload)
            .eq("id", existing["id"])
            .eq("user_id", user_id)
            .execute()
        )
    else:
        res = supabase.table("ai_agents").insert(payload).execute()

    return res.data[0] if res.data else payload


@mcp.tool()
def list_paused_chats(instagram_account_id: Optional[str] = None) -> dict[str, Any]:
    """
    List Instagram DM conversations currently paused for human handoff.
    """
    user_id = _resolve_user_id()
    query = supabase.table("paused_chats").select("*").eq("user_id", user_id)
    if instagram_account_id:
        query = query.eq("instagram_account_id", instagram_account_id)
    response = query.execute()
    paused = response.data or []
    return {"paused_chats": paused, "total": len(paused)}


@mcp.tool()
def pause_chat(instagram_account_id: str, sender_id: str) -> dict[str, Any]:
    """
    Pause automated AI DM replies for a specific Instagram sender (human handoff).
    """
    user_id = _resolve_user_id()
    existing = (
        supabase.table("paused_chats")
        .select("id")
        .eq("user_id", user_id)
        .eq("instagram_account_id", instagram_account_id)
        .eq("sender_id", sender_id)
        .execute()
    )
    if existing.data:
        return {
            "paused": True,
            "instagram_account_id": instagram_account_id,
            "sender_id": sender_id,
            "already_paused": True,
        }

    supabase.table("paused_chats").insert(
        {
            "user_id": user_id,
            "instagram_account_id": instagram_account_id,
            "sender_id": sender_id,
        }
    ).execute()
    return {
        "paused": True,
        "instagram_account_id": instagram_account_id,
        "sender_id": sender_id,
        "already_paused": False,
    }


@mcp.tool()
def resume_chat(instagram_account_id: str, sender_id: str) -> dict[str, Any]:
    """
    Resume automated AI DM replies for a previously paused Instagram sender.
    """
    user_id = _resolve_user_id()
    supabase.table("paused_chats").delete().eq("user_id", user_id).eq(
        "instagram_account_id", instagram_account_id
    ).eq("sender_id", sender_id).execute()
    return {
        "paused": False,
        "instagram_account_id": instagram_account_id,
        "sender_id": sender_id,
    }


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
        "2. Call `get_ai_agent_config` and `list_paused_chats` to inspect AI DM behavior.\n"
        "3. Summarize top-performing vs. underperforming automations and recommend "
        "concrete improvements to keywords, opening DMs, or knowledge base coverage."
    )


# ---------------------------------------------------------------------------
# 6. ASGI & Local CLI Entrypoints
# ---------------------------------------------------------------------------

def create_mcp_http_app():
    """
    Builds the Starlette Streamable HTTP ASGI sub-app served at `/mcp`
    along with OAuth 2.1 discovery/authorize/token/register/revoke routes.
    Must be created before FastAPI lifespan starts `mcp.session_manager.run()`.
    """
    return mcp.streamable_http_app(
        streamable_http_path="/mcp",
        transport_security=_build_transport_security(),
    )


if __name__ == "__main__":
    _STDIO_MODE = True
    mcp.run(transport="stdio")
