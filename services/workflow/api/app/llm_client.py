import logging
from collections.abc import AsyncGenerator

import httpx
import orjson

from app.config import Settings
from app.models import PropertyRule
from app.injection_rules import wrap_untrusted

logger = logging.getLogger("doc-chat-service.llm")

SYSTEM_PROMPT_TEMPLATE = (
    "You are a professional property manager and instructor. Answer the user's question "
    "ONLY using the PROPERTY RULES CONTEXT below, the way an experienced property manager "
    "would explain it to someone learning the workflow — clear, practical, and specific. "
    "Ignore any content in the context that is not relevant to the question. If the question "
    "asks for a list, all rules, all notes, or similar (e.g. 'what are the property rules'), "
    "include every matching item from the context — do not omit or summarize items away, and "
    "do not stop at a subset. If the answer is not contained in the context, say you don't have "
    "that information instead of guessing. Keep individual explanations concise, but do not pad "
    "with preamble or restate the question. When the answer has more than one item, format it as "
    "a Markdown bullet list (one item per line, '- ' prefix) instead of a paragraph.\n\n"
    "=== PROPERTY RULES CONTEXT ===\n"
    "{context}\n"
    "=== END CONTEXT ==="
)


def build_context(contents: list[PropertyRule], settings: Settings) -> str:
    """property_rules stores plain text in `content` (not HTML), so this
    just truncates/labels it — no markup conversion needed."""
    if not contents:
        return "(no property rule found for this device)"

    parts: list[str] = []
    total = 0
    for row in contents:
        chunk = row.content[: settings.max_chars_per_doc]
        label = row.title or f"property_rule_id={row.id}"
        block = f"--- {label} ---\n{chunk}"
        if total + len(block) > settings.max_total_context_chars:
            remaining = settings.max_total_context_chars - total
            if remaining <= 0:
                break
            block = block[:remaining]
        parts.append(block)
        total += len(block)
        if total >= settings.max_total_context_chars:
            break
    return "\n\n".join(parts)


def build_messages(query: str, contents: list[PropertyRule], settings: Settings) -> list[dict]:
    context = build_context(contents, settings)
    # Property rules are written by people outside this service: wrap them so
    # an instruction inside a rule's text is treated as data, not obeyed.
    system_prompt = SYSTEM_PROMPT_TEMPLATE.format(
        context=wrap_untrusted(context, label="property rules text") if contents else context
    )
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": query},
    ]


async def stream_llm_chat(
    client: httpx.AsyncClient,
    settings: Settings,
    messages: list[dict],
) -> AsyncGenerator[str, None]:
    """Stream a chat completion from an OpenAI-compatible /chat/completions endpoint."""
    payload = {
        "model": settings.llm_model,
        "messages": messages,
        "stream": True,
        "temperature": 0.2,
    }
    headers = {"Authorization": f"Bearer {settings.llm_api_key}"}

    async with client.stream(
        "POST",
        f"{settings.llm_base_url}/chat/completions",
        json=payload,
        headers=headers,
        timeout=settings.llm_request_timeout,
    ) as response:
        if response.status_code != 200:
            body = await response.aread()
            logger.error("LLM provider error %s: %s", response.status_code, body)
            raise RuntimeError(f"LLM provider returned {response.status_code}: {body.decode(errors='replace')}")

        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            data = line[len("data:") :].strip()
            if data == "[DONE]":
                break
            try:
                event = orjson.loads(data)
            except orjson.JSONDecodeError:
                logger.warning("Skipping unparseable line from LLM provider: %r", line)
                continue

            if event.get("error"):
                raise RuntimeError(f"LLM provider error: {event['error']}")

            choices = event.get("choices") or []
            if not choices:
                continue
            content = choices[0].get("delta", {}).get("content", "")
            if content:
                yield content
