import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx2
import pytest

from app.main import app
from app.repositories.knowledge_repository import KnowledgeRepository
from app.services import ai_service, knowledge_service
from app.services.automation_service import AutomationService


def test_generate_ai_agent_reply_uses_system_history_and_json_mode(monkeypatch):
    captured = {}

    def fake_create(**kwargs):
        captured.update(kwargs)
        payload = {
            "reply": "Our Pro plan is $29/mo!",
            "handoff": False,
            "handoff_reason": "",
            "lead_data": {"budget": "$50"},
        }
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))]
        )

    monkeypatch.setattr(ai_service.client.chat.completions, "create", fake_create)

    result = ai_service.generate_ai_agent_reply(
        system_prompt="You are ReplyLink sales bot.",
        history=[
            {"role": "user", "content": "Hi"},
            {"role": "assistant", "content": "Hey! What are you looking for?"},
        ],
        user_message="How much is Pro?",
    )

    assert captured["response_format"] == {"type": "json_object"}
    assert captured["messages"] == [
        {"role": "system", "content": "You are ReplyLink sales bot."},
        {"role": "user", "content": "Hi"},
        {"role": "assistant", "content": "Hey! What are you looking for?"},
        {"role": "user", "content": "How much is Pro?"},
    ]
    assert result["reply"] == "Our Pro plan is $29/mo!"
    assert result["handoff"] is False
    assert result["lead_data"] == {"budget": "$50"}


def test_parse_agent_json_handles_legacy_handoff_marker():
    parsed = ai_service._parse_agent_json("[HANDOFF_TRIGGERED]")
    assert parsed["handoff"] is True
    assert parsed["reply"] == ""


def test_search_relevant_knowledge_falls_back_to_keyword_search(monkeypatch):
    monkeypatch.setattr(knowledge_service, "generate_embedding", lambda *_a, **_kw: [])
    monkeypatch.setattr(
        KnowledgeRepository,
        "get_all_by_user",
        lambda _uid: [
            {
                "id": "k1",
                "question": "What is your refund policy?",
                "aliases": "returns|money back",
                "answer": "14-day full refund.",
            },
            {
                "id": "k2",
                "question": "Do you support Instagram Reels?",
                "aliases": "reels|comments",
                "answer": "Yes, comment triggers work on Reels.",
            },
        ],
    )

    results = knowledge_service.search_relevant_knowledge(
        user_id="user-1",
        user_message="Tell me about refund policy",
        limit=2,
    )
    assert len(results) == 1
    assert results[0]["id"] == "k1"


def test_search_relevant_knowledge_filters_low_similarity_then_falls_back(monkeypatch):
    monkeypatch.setattr(knowledge_service, "generate_embedding", lambda *_a, **_kw: [0.1, 0.2])
    monkeypatch.setattr(
        KnowledgeRepository,
        "semantic_search",
        lambda **_kw: [{"id": "k-bad", "question": "Unrelated", "answer": "Nope", "similarity": 0.12}],
    )
    monkeypatch.setattr(
        KnowledgeRepository,
        "get_all_by_user",
        lambda _uid: [{"id": "k-good", "question": "Pricing plans", "aliases": "", "answer": "$29/mo"}],
    )

    results = knowledge_service.search_relevant_knowledge(
        user_id="user-1",
        user_message="pricing",
        limit=2,
    )
    assert [r["id"] for r in results] == ["k-good"]


def test_handle_dm_ignores_empty_message(monkeypatch):
    called = []
    monkeypatch.setattr(
        "app.services.account_service.account_service.get_account_by_instagram_id",
        lambda _ig: called.append(True),
    )
    AutomationService.handle_dm(
        text="   ",
        sender_id="sender-1",
        instagram_business_id="ig-1",
        message_id="mid-1",
        is_echo=False,
    )
    assert called == []


def test_handle_dm_uses_history_enriches_rag_and_records_lead(monkeypatch):
    from app.services import automation_service as auto_mod

    sent_dms = []
    captured_ai_call = {}
    captured_rag_query = {}
    recorded_leads = []

    monkeypatch.setattr(
        auto_mod.account_service,
        "get_account_by_instagram_id",
        lambda _ig: {"user_id": "user-1", "page_access_token": "tok"},
    )
    monkeypatch.setattr(
        auto_mod.AutomationRepository,
        "get_active_automations_by_user",
        lambda _uid: [],
    )
    monkeypatch.setattr(
        "app.services.meta_service.MetaService.get_user_profile",
        lambda *_a, **_kw: "alice_ig",
    )
    monkeypatch.setattr(
        auto_mod.meta_service,
        "send_dm",
        lambda **kwargs: sent_dms.append(kwargs) or True,
    )

    def fake_search(user_id, user_message, limit=3):
        captured_rag_query["query"] = user_message
        return [{"question": "Pro pricing", "answer": "Pro costs $29/mo"}]

    monkeypatch.setattr("app.services.knowledge_service.search_relevant_knowledge", fake_search)

    def fake_agent_reply(**kwargs):
        captured_ai_call.update(kwargs)
        return {
            "reply": "Pro is $29/mo! What is your team size?",
            "handoff": False,
            "handoff_reason": "",
            "lead_data": {"email": "alice@example.com"},
        }

    monkeypatch.setattr("app.services.ai_service.generate_ai_agent_reply", fake_agent_reply)
    monkeypatch.setattr(
        AutomationService,
        "_record_qualified_lead",
        lambda **kwargs: recorded_leads.append(kwargs),
    )

    mock_supabase = MagicMock()

    def table_side_effect(name: str):
        q = MagicMock()
        q.select.return_value = q
        q.eq.return_value = q
        q.order.return_value = q
        q.limit.return_value = q
        q.insert.return_value = q

        if name == "paused_chats":
            q.execute.return_value = SimpleNamespace(data=[])
        elif name == "ai_agents":
            q.execute.return_value = SimpleNamespace(
                data=[
                    {
                        "is_active": True,
                        "persona": "Helpful assistant",
                        "fallback_message": "Fallback",
                        "cal_booking_link": "",
                        "config": {
                            "activation": "all_dms",
                            "leadQualificationEnabled": True,
                            "qualificationQuestions": ["email", "team size"],
                        },
                    }
                ]
            )
        elif name == "automation_runs":
            # Used for both history query (latest first) and final insert
            q.execute.return_value = SimpleNamespace(
                data=[
                    {"keyword": "AI_AGENT_REPLY", "comment": "Sure, which plan?"},
                    {"keyword": "AI_AGENT_DM", "comment": "Tell me about Pro plan"},
                ]
            )
        elif name == "automations":
            q.execute.return_value = SimpleNamespace(data=[{"id": "ai-auto-1"}])
        else:
            q.execute.return_value = SimpleNamespace(data=[])
        return q

    mock_supabase.table.side_effect = table_side_effect
    monkeypatch.setattr(auto_mod, "supabase", mock_supabase)

    AutomationService.handle_dm(
        text="how much?",
        sender_id="sender-1",
        instagram_business_id="ig-1",
        message_id="mid-2",
        is_echo=False,
    )

    # Short follow-up "how much?" was enriched with previous user message
    assert "Tell me about Pro plan" in captured_rag_query["query"]
    assert "how much?" in captured_rag_query["query"]

    # History was passed chronologically to Groq
    assert captured_ai_call["history"] == [
        {"role": "user", "content": "Tell me about Pro plan"},
        {"role": "assistant", "content": "Sure, which plan?"},
    ]
    assert captured_ai_call["user_message"] == "how much?"
    assert "Pro costs $29/mo" in captured_ai_call["system_prompt"]

    # Lead was recorded and DM sent
    assert len(recorded_leads) == 1
    assert recorded_leads[0]["lead_data"] == {"email": "alice@example.com"}
    assert sent_dms[0]["message"] == "Pro is $29/mo! What is your team size?"


def test_handle_dm_structured_handoff_pauses_chat_and_sends_fallback(monkeypatch):
    from app.services import automation_service as auto_mod

    sent_dms = []
    inserted_pauses = []

    monkeypatch.setattr(
        auto_mod.account_service,
        "get_account_by_instagram_id",
        lambda _ig: {"user_id": "user-1", "page_access_token": "tok"},
    )
    monkeypatch.setattr(auto_mod.AutomationRepository, "get_active_automations_by_user", lambda _u: [])
    monkeypatch.setattr("app.services.meta_service.MetaService.get_user_profile", lambda *_a, **_kw: "bob")
    monkeypatch.setattr(auto_mod.meta_service, "send_dm", lambda **kw: sent_dms.append(kw) or True)
    monkeypatch.setattr("app.services.knowledge_service.search_relevant_knowledge", lambda **_kw: [])
    monkeypatch.setattr(
        "app.services.ai_service.generate_ai_agent_reply",
        lambda **_kw: {"reply": "", "handoff": True, "handoff_reason": "support", "lead_data": {}},
    )

    mock_supabase = MagicMock()

    def table_side_effect(name: str):
        q = MagicMock()
        q.select.return_value = q
        q.eq.return_value = q
        q.order.return_value = q
        q.limit.return_value = q

        def fake_insert(payload):
            if name == "paused_chats":
                inserted_pauses.append(payload)
            return q

        q.insert.side_effect = fake_insert
        if name == "ai_agents":
            q.execute.return_value = SimpleNamespace(
                data=[
                    {
                        "is_active": True,
                        "persona": "Helper",
                        "fallback_message": "Default fallback",
                        "config": {
                            "activation": "all_dms",
                            "handoffSettings": {
                                "triggers": ["support"],
                                "fallbackMessage": "Connecting you to a human now!",
                            },
                        },
                    }
                ]
            )
        else:
            q.execute.return_value = SimpleNamespace(data=[])
        return q

    mock_supabase.table.side_effect = table_side_effect
    monkeypatch.setattr(auto_mod, "supabase", mock_supabase)

    AutomationService.handle_dm(
        text="Let me speak to a human",
        sender_id="sender-2",
        instagram_business_id="ig-1",
        message_id="mid-3",
        is_echo=False,
    )

    assert inserted_pauses == [{"instagram_account_id": "ig-1", "sender_id": "sender-2", "user_id": "user-1"}]
    assert sent_dms[0]["message"] == "Connecting you to a human now!"


@pytest.mark.asyncio
async def test_webhook_runs_in_background_tasks(monkeypatch):
    from app.handlers import webhook_handler as wh_mod

    processed = []
    monkeypatch.setattr(
        wh_mod.webhook_handler,
        "handle_instagram_webhook",
        lambda payload: processed.append(payload),
    )

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        res = await client.post("/webhook", json={"entry": [{"id": "ig-1"}]})
        assert res.status_code == 200
        assert res.json() == {"status": "received"}

    assert processed == [{"entry": [{"id": "ig-1"}]}]
