from typing import List, Optional

from configs.logging_config import get_logger
from src.ingestion.loader import Chunk
from src.ingestion.embedder import get_embedder
from src.mcp_client import call_tool

logger = get_logger(__name__)

# Chunk storage/retrieval via mcp-backend-service's kiotel-chunks MCP tools
# — this service holds no direct database connection of its own. Embedding
# stays local (no network call needed for that part).


class VectorStore:
    def __init__(self):
        self.embedder = get_embedder()

    async def add_chunks(self, chunks: List[Chunk]) -> None:
        if not chunks:
            return
        texts = [c.content for c in chunks]
        embeddings = self.embedder.embed_documents(texts)

        rows = [
            {
                "id": c.chunk_id,
                "doc_id": c.doc_id,
                "content": c.content,
                "doc_metadata": c.metadata,
                "embedding": embeddings[i],
            }
            for i, c in enumerate(chunks)
        ]

        batch_size = 200
        for i in range(0, len(rows), batch_size):
            await call_tool("upsert_kiotel_chunks", {"chunks": rows[i : i + batch_size]})

        logger.info("upserted_chunks", count=len(chunks))

    async def similarity_search(
        self,
        query: str,
        top_k: int = 20,
        filter_metadata: Optional[dict] = None,
    ) -> List[dict]:
        query_embedding = self.embedder.embed_query(query)
        data = await call_tool(
            "search_kiotel_chunks",
            {"embedding": query_embedding, "top_k": top_k, "filter_metadata": filter_metadata},
        )
        return data.get("results", [])

    async def count(self) -> int:
        data = await call_tool("count_kiotel_chunks", {})
        return data.get("count", 0)

    async def delete_all(self) -> None:
        await call_tool("delete_all_kiotel_chunks", {})
        logger.warning("all_chunks_deleted")
