from dataclasses import dataclass, field
import json
from typing import AsyncIterator, List, Optional

from configs.settings import get_settings
from configs.logging_config import get_logger
from src.retrieval.hybrid_retriever import HybridRetriever
from src.generation.llm_client import get_llm_client
from src.generation.prompts import build_rag_messages, format_context
from src.guardrails.guardrail import Guardrail, GuardrailResult

logger = get_logger(__name__)

# How many characters of the streamed answer are held back from the client
# at any moment, released only once confirmed clean by the PII guardrail.
# Must comfortably exceed the longest single pattern check_output_pii()
# looks for (16-digit card number, SSN, a realistic email address) so a
# match split across two LLM-stream chunks is never checked as two
# incomplete halves — see query()'s streaming loop below.
_STREAM_LAG_CHARS = 100


@dataclass
class RAGResponse:
    answer: str
    source_documents: List[dict]
    guardrail_result: Optional[GuardrailResult] = None
    query_used: str = ""
    blocked: bool = False


@dataclass
class ChatMessage:
    role: str
    content: str


class RAGChain:
    def __init__(self):
        self.retriever = HybridRetriever()
        self.llm = get_llm_client()
        self.guardrail = Guardrail()
        self.settings = get_settings()

    async def query(
    self,
    question: str,
    chat_history: Optional[List[ChatMessage]] = None,
    ) -> AsyncIterator[str]:

     input_check = self.guardrail.check_input(question)
     if input_check.blocked:
        logger.warning("query_blocked_by_guardrail", reason=input_check.reason)
        yield json.dumps({"type": "blocked", "message": input_check.message, "source_documents": [], "query_used": ""})
        return

     standalone_query = question
     if chat_history and len(chat_history) >= 2:
        last_user = next((m["content"] for m in reversed(chat_history) if m.get("role") == "user"), "")
        if last_user and last_user.lower().strip() != question.lower().strip():
            standalone_query = f"{question} (context from previous turn: {last_user[:200]})"

     retrieved = await self.retriever.retrieve(standalone_query)

     relevance_check = self.guardrail.check_relevance(standalone_query, retrieved)
     if relevance_check.blocked:
        logger.warning("low_relevance_blocked", score=relevance_check.score)
        yield json.dumps({"type": "blocked", "message": relevance_check.message, "source_documents": retrieved, "query_used": standalone_query})
        return

     context = format_context(retrieved)
     messages = build_rag_messages(standalone_query, context)

    # send metadata first before chunks
     yield json.dumps({"type": "metadata", "source_documents": retrieved, "query_used": standalone_query, "blocked": False})

     # Streamed with a trailing lag: only text that has aged past
     # _STREAM_LAG_CHARS behind the model's current output, AND has been
     # confirmed clean by the PII guardrail, is ever sent to the client.
     # The naive version of this loop (yield each chunk as it's generated,
     # guardrail-check only the complete answer afterward) already shows the
     # user a leak in real time before the after-the-fact check can catch
     # it — this holds the newest ~100 characters back so nothing reaches
     # the client before it's been checked.
     full_answer = ""
     released = ""
     midstream_block: Optional[GuardrailResult] = None

     async for chunk in await self.llm.chat(messages, temperature=0.1, max_tokens=self.settings.guardrail_max_output_tokens, stream=True):
        full_answer += chunk

        releasable_len = max(0, len(full_answer) - _STREAM_LAG_CHARS)
        if releasable_len > len(released):
            candidate = full_answer[:releasable_len]
            check = self.guardrail.check_output_pii(candidate)
            if check.blocked:
                midstream_block = check
                break
            yield json.dumps({"type": "chunk", "text": candidate[len(released):]})
            released = candidate

     if midstream_block is not None:
        logger.warning(
            "output_blocked_by_guardrail_midstream",
            reason=midstream_block.reason,
            query=standalone_query[:80],
            released_chars=len(released),
        )
        yield json.dumps({"type": "blocked", "message": midstream_block.message, "source_documents": retrieved, "query_used": standalone_query})
     else:
        # Covers the still-held-back tail (up to _STREAM_LAG_CHARS chars)
        # plus the "is this actually a non-empty answer" check — neither
        # ran on that tail yet, since it never aged past the lag window.
        output_check = self.guardrail.check_output(full_answer)
        if output_check.blocked:
            logger.warning("output_blocked_by_guardrail", reason=output_check.reason, query=standalone_query[:80])
            yield json.dumps({"type": "blocked", "message": output_check.message, "source_documents": retrieved, "query_used": standalone_query})
        elif len(full_answer) > len(released):
            yield json.dumps({"type": "chunk", "text": full_answer[len(released):]})

     logger.info("rag_query_complete", query=standalone_query[:80], sources=len(retrieved))

    @staticmethod
    def _extract_question(raw: str) -> str:
        raw = raw.strip()
        for marker in ["Standalone Question:", "standalone question:", "Question:"]:
            if marker in raw:
                raw = raw.split(marker, 1)[-1].strip()
        raw = raw.strip('"').strip("'").strip()
        lines = [l.strip() for l in raw.splitlines() if l.strip()]
        return lines[-1] if lines else raw