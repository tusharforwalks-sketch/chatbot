"""Hybrid (lexical + semantic) retrieval backing Vanna's training-data
store: pgvector for embeddings + Postgres full-text search for keyword
matching, combined via reciprocal rank fusion (RRF).

This service holds no direct database connection or credentials of its
own. The vanna_ddl / vanna_documentation / vanna_sql tables (schema DDL/
documentation/example SQL only — never real business data) live in the one
Kiotel Dashboard database, reached via mcp-backend-service's vanna_* MCP
tools (see src/mcp_client.py), same reasoning as src/db.py's
execute_readonly_query. The RRF query itself is unchanged — it just runs
inside mcp-backend-service now instead of over a local psycopg2 connection
or a REST call to dashboard-gateway-api.

Deliberately fast (<200ms retrieval budget): a small local ONNX embedding
model (fastembed, no network call for that part) and RRF instead of a
cross-encoder reranker, which would add a second, much slower model
inference pass.
"""
import hashlib
import json

from fastembed import TextEmbedding
from vanna.legacy.base import VannaBase

from src.config import settings
from src.mcp_client import call_tool

_KINDS = ("ddl", "documentation", "sql")


class HybridPGVectorStore(VannaBase):
    def __init__(self, config=None):
        VannaBase.__init__(self, config=config)
        self.n_results = (config or {}).get("n_results", settings.retrieval_top_k)
        self._embedder = TextEmbedding(model_name=settings.embedding_model)

    def generate_embedding(self, data: str, **kwargs) -> list:
        return next(self._embedder.embed([data])).tolist()

    @staticmethod
    def _content_id(kind: str, content: str) -> str:
        """Deterministic id from content, not a random UUID — makes
        retraining idempotent. Re-inserting identical content (e.g. running
        train_vanna.py again) is a no-op instead of piling up duplicates.
        """
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:32]
        return f"{digest}-{kind}"

    def _insert(self, kind: str, content: str) -> str:
        _id = self._content_id(kind, content)
        embedding = self.generate_embedding(content)
        call_tool("vanna_insert", {"kind": kind, "id": _id, "content": content, "embedding": embedding})
        return _id

    def _hybrid_search(self, kind: str, query: str) -> list:
        """Reciprocal rank fusion over a text-search ranked list and a
        vector-similarity ranked list, each pulled from a wider candidate
        pool than the final result count. The fusion math itself lives
        inside mcp-backend-service's vanna_hybrid_search tool (see module
        docstring) — this just supplies the query text/embedding and
        pool/k/n parameters.
        """
        query_embedding = self.generate_embedding(query)
        pool = self.n_results * 4
        data = call_tool(
            "vanna_hybrid_search",
            {
                "kind": kind,
                "query_text": query,
                "embedding": query_embedding,
                "pool": pool,
                "k": 60,  # standard reciprocal-rank-fusion damping constant
                "n": self.n_results,
            },
        )
        return data.get("results", [])

    # --- Vanna interface ---

    def add_ddl(self, ddl: str, **kwargs) -> str:
        return self._insert("ddl", ddl)

    def add_documentation(self, documentation: str, **kwargs) -> str:
        return self._insert("documentation", documentation)

    def add_question_sql(self, question: str, sql: str, **kwargs) -> str:
        payload = json.dumps({"question": question, "sql": sql})
        return self._insert("sql", payload)

    def get_related_ddl(self, question: str, **kwargs) -> list:
        return self._hybrid_search("ddl", question)

    def get_related_documentation(self, question: str, **kwargs) -> list:
        return self._hybrid_search("documentation", question)

    def get_similar_question_sql(self, question: str, **kwargs) -> list:
        return [json.loads(r) for r in self._hybrid_search("sql", question)]

    def get_training_data(self, **kwargs):
        import pandas as pd

        data = call_tool("vanna_training_data", {})
        return pd.DataFrame(data.get("rows", []))

    def remove_training_data(self, id: str, **kwargs) -> bool:
        kind = id.rsplit("-", 1)[-1]
        if kind not in _KINDS:
            return False
        data = call_tool("vanna_delete", {"kind": kind, "id": id})
        return bool(data.get("deleted", False))
