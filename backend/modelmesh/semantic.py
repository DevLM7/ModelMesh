import json
import math
from typing import Any

from sqlalchemy import text

from .database import Database, now


class SemanticCache:
    def __init__(self, database: Database):
        self.database = database

    async def initialize(self) -> None:
        async with self.database.write() as db:
            await db.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            await db.execute(
                text("""
                CREATE TABLE IF NOT EXISTS semantic_cache (
                    id text PRIMARY KEY,
                    tenant varchar(63) NOT NULL REFERENCES tenants(id),
                    namespace text NOT NULL,
                    dimensions integer NOT NULL,
                    expires double precision NOT NULL,
                    embedding vector NOT NULL,
                    result jsonb NOT NULL
                )
            """)
            )
            await db.execute(
                text("""
                CREATE INDEX IF NOT EXISTS ix_semantic_namespace
                ON semantic_cache(tenant, namespace, dimensions, expires)
            """)
            )

    @staticmethod
    def vector(value: Any) -> str:
        if (
            not isinstance(value, list)
            or not 1 <= len(value) <= 4096
            or not all(
                type(x) in (int, float) and math.isfinite(x) and abs(x) <= 1e20 for x in value
            )
            or not any(value)
        ):
            raise ValueError("Invalid embedding vector")
        return json.dumps(value, separators=(",", ":"))

    async def lookup(
        self,
        tenant: str,
        namespace: str,
        vector: list[float],
        threshold: float,
    ) -> dict | None:
        query = text("""
            SELECT result, 1 - (embedding <=> CAST(CAST(:embedding AS text) AS vector)) AS similarity
            FROM semantic_cache
            WHERE tenant = :tenant AND namespace = :namespace AND expires > :now
              AND dimensions = :dimensions
            ORDER BY similarity DESC, id
            LIMIT 1
        """)
        async with self.database.session() as db:
            row = (
                await db.execute(
                    query,
                    {
                        "tenant": tenant,
                        "namespace": namespace,
                        "now": now(),
                        "dimensions": len(vector),
                        "embedding": self.vector(vector),
                    },
                )
            ).first()
        if row and row.similarity >= threshold:
            return {**row.result, "similarity": row.similarity}
        return None

    async def store(
        self,
        id: str,
        tenant: str,
        namespace: str,
        vector: list[float],
        ttl: int,
        result: dict,
    ) -> None:
        query = text("""
            INSERT INTO semantic_cache (id, tenant, namespace, dimensions, expires, embedding, result)
            VALUES (
                :id, :tenant, :namespace, :dimensions, :expires,
                CAST(CAST(:embedding AS text) AS vector), CAST(CAST(:result AS text) AS jsonb)
            )
            ON CONFLICT (id) DO UPDATE SET expires = EXCLUDED.expires, result = EXCLUDED.result
        """)
        async with self.database.session.begin() as db:
            await db.execute(
                query,
                {
                    "id": id,
                    "tenant": tenant,
                    "namespace": namespace,
                    "dimensions": len(vector),
                    "expires": now() + ttl,
                    "embedding": self.vector(vector),
                    "result": json.dumps(result),
                },
            )

    async def cleanup(self) -> None:
        async with self.database.session.begin() as db:
            await db.execute(
                text("DELETE FROM semantic_cache WHERE expires <= :now"), {"now": now()}
            )
