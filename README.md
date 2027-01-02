# ReplyLink

**ReplyLink** is an Instagram DM & Comment Automation SaaS platform built with **FastAPI**, **Next.js**, and **Supabase**. It lets businesses and creators automate Instagram comment-to-DM funnels, story replies, lead qualification, RAG-powered AI DM responses, and manage everything directly from AI assistants via its built-in **Model Context Protocol (MCP) Server**.

---

## Architecture Overview

- **Frontend (`frontend/`):** Next.js 16 (App Router), React 19, Tailwind CSS 4, Shadcn UI, React Query — hosted on **Vercel** (`https://replylink.vercel.app`)
- **Backend (`backend/`):** FastAPI (Python), Groq LLM, HuggingFace Inference API embeddings, Meta Graph API webhooks, and a Streamable HTTP + `stdio` **MCP Server** — hosted on **Render** (`https://replylink.onrender.com`)
- **Database & Auth:** Supabase (PostgreSQL + pgvector + Supabase Auth)

See [SYSTEM_DESIGN.md](SYSTEM_DESIGN.md) for the full system design overview.

---

## Project Structure

```text
ReplyLink/
├── backend/
│   ├── app/
│   │   ├── api/            # REST endpoints (automations, knowledge, ai_agents, contacts, dashboard, auth)
│   │   ├── core/           # Config, JWT dependencies
│   │   ├── handlers/       # Meta webhook event handler
│   │   ├── repositories/   # Supabase data-access layer
│   │   ├── schemas/        # Pydantic models
│   │   ├── services/       # Business logic (AI, embeddings, Meta API, automation engine)
│   │   ├── tests/          # Pytest suites (test_mcp_server.py, test_ai_agent_pipeline.py, test_security_and_dashboard.py)
│   │   ├── main.py         # FastAPI app + mounted MCP Streamable HTTP server (/mcp)
│   │   ├── mcp_server.py   # ReplyLink MCP Server (Tools, Resources, Prompts, stdio & HTTP)
│   │   └── mcp_oauth.py    # OAuth 2.1 + PKCE + DCR + Google/Email login provider
│   ├── Dockerfile
│   └── requirements.txt
├── frontend/               # Next.js web dashboard
├── supabase/               # PostgreSQL + pgvector schema, match_knowledge RPC, and RLS policies
└── SYSTEM_DESIGN.md
```

---

## AI DM Agent Pipeline

ReplyLink's Instagram DM AI agent (`backend/app/services/automation_service.py` + `ai_service.py`) uses **Groq (`llama-3.3-70b-versatile`)** with:

- **Multi-Turn Conversation Memory:** Loads recent incoming DMs (`AI_AGENT_DM`) and outgoing replies (`AI_AGENT_REPLY`) from `automation_runs` so follow-up questions and step-by-step lead qualification retain thread context.
- **Role-Separated System Prompts & Few-Shot Voice:** Separates `system` instructions, RAG knowledge, and optional `fewShotExamples` (in `ai_agents.config`) from `user`/`assistant` turns, with strict anti-hallucination rules when no FAQ matches.
- **Structured JSON Responses:** Returns `{reply, handoff, handoff_reason, lead_data}` for reliable human handoffs (`paused_chats`) and automatic lead capture/scoring (`IN_PROGRESS` → `QUALIFIED`) in `leads`.
- **Resilient RAG Lookup:** Combines HuggingFace `bge-base-en-v1.5` vector search (`api-inference` + `router.huggingface.co` fallback) with context-enriched short-query expansion and an automatic lexical keyword fallback (`KnowledgeRepository.keyword_search`).
- **Non-Blocking Meta Webhooks:** `POST /webhook` dispatches event handling via FastAPI `BackgroundTasks` so Meta receives an immediate `200 OK` without duplicate retries.

---

## ReplyLink MCP Server

ReplyLink exposes a multi-tenant **MCP Server** (`MCPServer("ReplyLink")`) over both **Streamable HTTP** (`/mcp`, mounted inside FastAPI) and **`stdio`** (`python -m app.mcp_server`).

- **Live MCP URL:** `https://replylink.onrender.com/mcp`

### Exposed MCP Capabilities

#### Tools (13)
| Tool | Description |
| :--- | :--- |
| `get_dashboard_stats` | Aggregate metrics (`total_automations`, `messages_sent`, `conversations_started`, `link_clicks`) |
| `list_automations` | List Instagram automations with trigger keywords and performance counters |
| `create_automation` | Create a comment, story-reply, or DM automation (`Draft` by default, or `Active`) |
| `toggle_automation` | Activate or pause an automation by ID (ownership-verified) |
| `search_knowledge_base` | Semantic vector search over business FAQs |
| `add_knowledge_entry` | Add a new FAQ entry and auto-generate its search embedding |
| `list_leads` | List captured leads (optionally filtered by status) |
| `list_contacts` | Aggregate unique Instagram contacts, sources, and message counts |
| `get_ai_agent_config` | Read AI DM agent persona, active status, booking link, and config |
| `update_ai_agent_config` | Update AI DM agent settings for a connected Instagram account |
| `list_paused_chats` | List DM threads paused for human handoff |
| `pause_chat` | Pause automated AI DM replies for a specific `sender_id` |
| `resume_chat` | Resume automated AI DM replies for a previously paused `sender_id` |

#### Resources & Prompts
- **Resources:**
  - `replylink://overview` — Snapshot of connected Instagram accounts and aggregate stats
  - `replylink://automations/{automation_id}` — Full JSON configuration for a specific automation
- **Prompts:**
  - `audit_automations` — Guided prompt workflow to audit ReplyLink funnel performance and AI agent behavior

---

### Authentication (OAuth 2.1 + Bearer Tokens)

`ReplyLinkOAuthProvider` in `backend/app/mcp_oauth.py` supports multiple authentication methods simultaneously:

1. **OAuth 2.1 + PKCE + Dynamic Client Registration (DCR)** — Used by **Claude.ai** and **ChatGPT** web connectors:
   - Discovery: `/.well-known/oauth-protected-resource/mcp`, `/.well-known/oauth-authorization-server`
   - Endpoints: `/register`, `/authorize`, `/token`, `/revoke`
   - Sign-in UI (`/mcp/oauth/login`): Supports **Continue with Google** (`/mcp/oauth/google` → `/mcp/oauth/google/callback`) as well as ReplyLink email/password via Supabase Auth.
2. **Static Bearer Token** — `MCP_API_TOKEN` + `REPLYLINK_USER_ID` for CLI/IDE/automated testing.
3. **Supabase User JWT** — Standard `Authorization: Bearer <supabase_jwt>` validated via Supabase Auth.

> **Important for Google OAuth:** Ensure `https://replylink.onrender.com/mcp/oauth/google/callback` is added under **Supabase Dashboard → Authentication → URL Configuration → Redirect URLs**.

---

## Connecting to AI Clients

### 1. Claude.ai (Web)
1. Go to **claude.ai → Settings → Connectors → Add custom connector**.
2. Set **Server URL** to `https://replylink.onrender.com/mcp`.
3. Select **OAuth** (with **Automatic registration (DCR)**) and click **Add → Connect**.
4. Sign in via **Continue with Google** (or email/password) on the ReplyLink authorization screen.

### 2. ChatGPT (Web — Developer Mode)
1. Open **ChatGPT → Settings → Apps & Connectors → Advanced settings** and enable **Developer mode**.
2. Click **Create** (or **`+` → Create an MCP app**).
3. Enter `https://replylink.onrender.com/mcp` as the **MCP Server URL** and choose **OAuth**.
4. Authorize using **Continue with Google** (or email/password).

### 3. Local `stdio` (Claude Desktop / Cursor / IDE)
Set `REPLYLINK_USER_ID` in `backend/.env` and configure your MCP client:

```json
{
  "mcpServers": {
    "replylink": {
      "command": "python",
      "args": ["-m", "app.mcp_server"],
      "cwd": "path/to/ReplyLink/backend"
    }
  }
}
```

---

## Local Development & Environment Variables

### Backend Setup

```powershell
cd backend
pip install -r requirements.txt
uvicorn app.main:app --reload
```

Create `backend/.env` (never commit `.env` to git):

```env
# Supabase
SUPABASE_URL=https://your-project.supabase.co
SUPABASE_SERVICE_KEY=your-service-role-key

# Backend / Meta / AI
BACKEND_URL=http://localhost:8000
FRONTEND_URL=http://localhost:3000
VERIFY_TOKEN=your-meta-webhook-verify-token
META_APP_ID=your-meta-app-id
META_APP_SECRET=your-meta-app-secret
META_REDIRECT_URI=http://localhost:8000/api/auth/meta/callback
GROQ_API_KEY=your-groq-api-key
HF_TOKEN=your-huggingface-api-token

# MCP Server (Optional / Production)
MCP_OAUTH_SECRET=your-random-32-byte-secret
MCP_API_TOKEN=your-static-mcp-api-token
REPLYLINK_USER_ID=your-supabase-user-uuid
# MCP_ALLOWED_HOSTS=custom.domain.com
```

### Frontend Setup

```powershell
cd frontend
npm install
npm run dev
```

---

## Running Tests

Run the automated test suites from `backend/`:

```powershell
python -m pytest app/tests/ -v
```
