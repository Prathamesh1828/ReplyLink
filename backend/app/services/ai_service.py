import json
import os
from typing import Any, Optional

from dotenv import load_dotenv
from groq import Groq

load_dotenv()

client = Groq(
    api_key=os.getenv("GROQ_API_KEY")
)

DEFAULT_MODEL = "llama-3.3-70b-versatile"


def generate_ai_response(prompt: str) -> str:
    """
    Sends a single-turn prompt to Groq and returns the AI response.
    Preserved for backward compatibility with FAQ and standalone callers.
    """
    response = client.chat.completions.create(
        model=DEFAULT_MODEL,
        messages=[
            {
                "role": "user",
                "content": prompt,
            }
        ],
        temperature=0.4,
    )

    return response.choices[0].message.content


def _parse_agent_json(raw_content: str) -> dict[str, Any]:
    """
    Parses the structured JSON reply from the AI DM agent, with a safe
    fallback if the model returns plain text.
    """
    cleaned = (raw_content or "").strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return {
                "reply": str(parsed.get("reply") or "").strip(),
                "handoff": bool(parsed.get("handoff", False)),
                "handoff_reason": str(parsed.get("handoff_reason") or "").strip(),
                "lead_data": parsed.get("lead_data") if isinstance(parsed.get("lead_data"), dict) else {},
            }
    except (json.JSONDecodeError, TypeError, ValueError):
        pass

    handoff = "[HANDOFF_TRIGGERED]" in cleaned.upper()
    return {
        "reply": "" if handoff else cleaned,
        "handoff": handoff,
        "handoff_reason": "legacy_marker" if handoff else "",
        "lead_data": {},
    }


def generate_ai_agent_reply(
    *,
    system_prompt: str,
    user_message: str,
    history: Optional[list[dict[str, str]]] = None,
    temperature: float = 0.3,
) -> dict[str, Any]:
    """
    Generates a multi-turn, structured JSON response for the Instagram AI DM agent.

    Separates system instructions/RAG context from conversation history and the
    customer's latest message, and enforces JSON output for reliable handoff and
    lead qualification tracking.
    """
    messages: list[dict[str, str]] = [
        {"role": "system", "content": system_prompt},
    ]

    for turn in history or []:
        role = turn.get("role")
        content = (turn.get("content") or "").strip()
        if role in {"user", "assistant"} and content:
            messages.append({"role": role, "content": content})

    messages.append({"role": "user", "content": user_message})

    try:
        response = client.chat.completions.create(
            model=DEFAULT_MODEL,
            messages=messages,
            temperature=temperature,
            response_format={"type": "json_object"},
        )
    except Exception:
        # Fallback without response_format in case a model/endpoint rejects json_object
        response = client.chat.completions.create(
            model=DEFAULT_MODEL,
            messages=messages,
            temperature=temperature,
        )

    raw_content = response.choices[0].message.content or ""
    return _parse_agent_json(raw_content)
