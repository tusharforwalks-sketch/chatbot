from functools import lru_cache
from typing import AsyncIterator, List, Union

from openai import AsyncOpenAI

from configs.settings import get_settings
from configs.logging_config import get_logger

logger = get_logger(__name__)


class LLMClient:
    """Async end to end. This used to wrap the sync `openai.OpenAI` client,
    and rag_chain.py's query() — an async generator — iterated its
    streaming response with a plain `for` loop. That blocked this service's
    single event loop (single uvicorn worker, no --workers) for the entire
    duration of every streamed LLM response: while one request was
    streaming, this process could not serve any other request, including
    unrelated concurrent RAG queries or /health. AsyncOpenAI + `async for`
    fixes that — matches the async LLM client pattern already used
    elsewhere in this repo (packages/ai_layer/gateway.py's
    ChatOpenAI.astream()).
    """

    def __init__(self):
        settings = get_settings()
        self.client = AsyncOpenAI(
            api_key=settings.llm_api_key,
            base_url=settings.llm_base_url,
        )
        self.model = settings.llm_model
        logger.info("llm_client_initialized", model=self.model, base_url=settings.llm_base_url)

    async def chat(
        self,
        messages: List[dict],
        temperature: float = 0.1,
        max_tokens: int = 1024,
        stream: bool = False,
    ) -> Union[str, AsyncIterator[str]]:
        response = await self.client.chat.completions.create(
            model=self.model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            stream=stream,
        )
        if stream:
            async def _stream_chunks() -> AsyncIterator[str]:
                async for chunk in response:
                    try:
                        if not chunk.choices:
                            continue
                        delta = chunk.choices[0].delta
                        if delta is None or delta.content is None:
                            continue
                        yield delta.content
                    except Exception:
                        logger.exception("llm_stream_chunk_error", chunk=chunk)
                        break
            return _stream_chunks()
        content = response.choices[0].message.content or ""
        logger.info(
            "llm_response",
            prompt_tokens=response.usage.prompt_tokens,
            completion_tokens=response.usage.completion_tokens,
        )
        return content


@lru_cache(maxsize=1)
def get_llm_client() -> LLMClient:
    return LLMClient()
