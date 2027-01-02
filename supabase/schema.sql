-- ReplyLink Supabase PostgreSQL Schema
-- Reconstructed from backend/app & frontend/src queries.
-- Run in Supabase SQL Editor on a fresh project.

create extension if not exists "pgcrypto";
create extension if not exists "vector";

-- 1. Connected Instagram / Facebook Page accounts
create table if not exists public.connected_accounts (
    id uuid primary key default gen_random_uuid(),
    user_id uuid not null references auth.users(id) on delete cascade,
    instagram_account_id text not null,
    instagram_username text,
    facebook_page_id text not null,
    facebook_page_name text,
    page_access_token text not null,
    active boolean not null default true,
    created_at timestamptz not null default now(),
    updated_at timestamptz default now(),
    unique (user_id, facebook_page_id)
);

-- 2. Short-lived Meta OAuth CSRF state tokens
create table if not exists public.oauth_sessions (
    id uuid primary key default gen_random_uuid(),
    user_id uuid not null references auth.users(id) on delete cascade,
    created_at timestamptz not null default now()
);

-- 3. Automations (keyword funnels + synthetic ai_agent record)
create table if not exists public.automations (
    id uuid primary key default gen_random_uuid(),
    user_id uuid not null references auth.users(id) on delete cascade,
    name text not null,
    automation_type text not null default 'auto_dm_comments',
    status text not null default 'Draft',
    config jsonb not null default '{}'::jsonb,
    active boolean not null default true,
    keyword text default 'default',
    dm_message text default '',
    link text default '',
    runs_count integer not null default 0,
    clicks_count integer not null default 0,
    created_at timestamptz not null default now(),
    updated_at timestamptz default now(),
    last_run_at timestamptz
);

-- 4. Execution & DM conversation log (used for activity feed, contacts, and AI multi-turn history)
create table if not exists public.automation_runs (
    id uuid primary key default gen_random_uuid(),
    automation_id uuid not null references public.automations(id) on delete cascade,
    comment_id text,
    username text,
    status text not null default 'pending',
    error text,
    instagram_account text,
    keyword text,
    comment text,
    dm_sent boolean not null default false,
    public_reply_sent boolean not null default false,
    link_clicked boolean not null default false,
    created_at timestamptz not null default now()
);

-- Prevent duplicate comment automation runs for the same comment + automation
create unique index if not exists idx_automation_runs_unique_comment
    on public.automation_runs (automation_id, comment_id)
    where comment_id is not null;

create index if not exists idx_automation_runs_history
    on public.automation_runs (instagram_account, username, created_at desc);

-- 5. Knowledge Base FAQs with pgvector embeddings (BAAI/bge-base-en-v1.5 -> 768 dims)
create table if not exists public.knowledge_base (
    id uuid primary key default gen_random_uuid(),
    user_id uuid not null references auth.users(id) on delete cascade,
    question text not null,
    aliases text[] not null default '{}',
    answer text not null,
    embedding vector(768),
    created_at timestamptz not null default now(),
    updated_at timestamptz default now()
);

create index if not exists idx_knowledge_base_user
    on public.knowledge_base (user_id);

-- 6. Per-Instagram-account AI DM Agent configuration
create table if not exists public.ai_agents (
    id uuid primary key default gen_random_uuid(),
    user_id uuid not null references auth.users(id) on delete cascade,
    instagram_account_id text not null,
    is_active boolean not null default false,
    persona text not null default 'You are a helpful and polite sales assistant.',
    fallback_message text default 'I''m having trouble understanding right now. Please try again later.',
    cal_booking_link text default '',
    config jsonb not null default '{}'::jsonb,
    created_at timestamptz not null default now(),
    updated_at timestamptz default now(),
    unique (user_id, instagram_account_id)
);

-- 7. Captured & qualified leads
create table if not exists public.leads (
    id uuid primary key default gen_random_uuid(),
    user_id uuid not null references auth.users(id) on delete cascade,
    username text not null,
    keyword text not null,
    status text not null default 'NEW',
    lead_score integer not null default 0,
    created_at timestamptz not null default now()
);

-- 8. Human handoff paused DM threads
create table if not exists public.paused_chats (
    id uuid primary key default gen_random_uuid(),
    user_id uuid not null references auth.users(id) on delete cascade,
    instagram_account_id text not null,
    sender_id text not null,
    created_at timestamptz not null default now(),
    unique (instagram_account_id, sender_id)
);

-- 9. Semantic vector search RPC used by KnowledgeRepository.semantic_search
create or replace function public.match_knowledge (
    input_user_id uuid,
    query_embedding vector(768),
    match_count int default 5
)
returns table (
    id uuid,
    question text,
    aliases text[],
    answer text,
    similarity float
)
language sql stable
as $$
    select
        kb.id,
        kb.question,
        kb.aliases,
        kb.answer,
        1 - (kb.embedding <=> query_embedding) as similarity
    from public.knowledge_base kb
    where kb.user_id = input_user_id
      and kb.embedding is not null
    order by kb.embedding <=> query_embedding
    limit match_count;
$$;

-- 10. Row Level Security (RLS) policies for direct Supabase client queries
alter table public.connected_accounts enable row level security;
alter table public.automations enable row level security;
alter table public.knowledge_base enable row level security;
alter table public.ai_agents enable row level security;
alter table public.leads enable row level security;
alter table public.paused_chats enable row level security;

create policy "Users manage own connected_accounts"
    on public.connected_accounts for all
    using (auth.uid() = user_id)
    with check (auth.uid() = user_id);

create policy "Users manage own automations"
    on public.automations for all
    using (auth.uid() = user_id)
    with check (auth.uid() = user_id);

create policy "Users manage own knowledge_base"
    on public.knowledge_base for all
    using (auth.uid() = user_id)
    with check (auth.uid() = user_id);

create policy "Users manage own ai_agents"
    on public.ai_agents for all
    using (auth.uid() = user_id)
    with check (auth.uid() = user_id);

create policy "Users manage own leads"
    on public.leads for all
    using (auth.uid() = user_id)
    with check (auth.uid() = user_id);

create policy "Users manage own paused_chats"
    on public.paused_chats for all
    using (auth.uid() = user_id)
    with check (auth.uid() = user_id);
