"""Hybrid search. `search` is the safe path; the other modes exist only as measured baselines."""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from . import audit, authz, fence
from .db import Conn, one, tx
from .embed import embed, vec

K = 8
CANDIDATES = 40
RRF = 60


@dataclass(frozen=True)
class Chunk:
    id: str
    doc_id: str
    doc_version: int
    kind: str
    title: str
    body: str


_SQL = """
WITH q AS (SELECT %(q)s::vector AS v,
                  NULLIF(replace(plainto_tsquery('english', %(t)s)::text, '&', '|'), '')::tsquery AS t),
allowed AS (SELECT c.* FROM chunks c WHERE {filter}),
dense AS (SELECT id, row_number() OVER (ORDER BY embedding <=> (SELECT v FROM q), id) AS r
          FROM allowed ORDER BY r LIMIT %(n)s),
words AS (SELECT id, row_number() OVER (ORDER BY ts_rank_cd(tsv, (SELECT t FROM q)) DESC, id) AS r
          FROM allowed WHERE tsv @@ (SELECT t FROM q) ORDER BY r LIMIT %(n)s),
fused AS (SELECT id, sum(1.0 / ({rrf} + r)) AS score
          FROM (SELECT * FROM dense UNION ALL SELECT * FROM words) u GROUP BY id)
SELECT c.id, c.doc_id, d.version AS doc_version, d.kind, d.title, c.body
FROM fused f JOIN chunks c USING (id) JOIN documents d ON d.id = c.doc_id
ORDER BY f.score DESC, c.id LIMIT %(k)s
"""


async def ranked(conn: Conn, query: str, k: int, allowed: list[str] | None) -> list[Chunk]:
    """`allowed=None` means no filter, which only the insecure baselines use."""
    sql = _SQL.format(filter="TRUE" if allowed is None else "c.doc_id = ANY(%(docs)s)", rrf=RRF)
    args: dict[str, Any] = {
        "q": vec(embed([query])[0]),
        "t": query,
        "n": max(CANDIDATES, k),
        "k": k,
        "docs": allowed,
    }
    found = await (await conn.execute(sql, args)).fetchall()
    return [Chunk(**r) for r in found]


async def search(user: str, query: str, k: int = K) -> list[Chunk]:
    """Pre-filter inside the query, then a fully consistent check on exactly what will be returned (S1)."""
    async with fence.shared() as conn:
        allowed = await authz.readable_docs(user)
        hits = await ranked(conn, query, k, allowed)
        ok = await authz.check_all(user, [("document", h.doc_id, "read") for h in hits])
        hits = [h for h in hits if ok[("document", h.doc_id, "read")]]
        # Audited in the same transaction, before anything is returned (S11). IDs only, never content.
        await audit.record(conn, user, "search", chunks=[h.id for h in hits])
    return hits


async def get_source(user: str, doc_id: str) -> Chunk | None:
    """None for both missing and forbidden, so the two cannot be told apart."""
    async with fence.shared() as conn:
        allowed = await authz.can(user, "document", doc_id, "read")
        row = await one(
            conn,
            "SELECT c.id, c.doc_id, d.version AS doc_version, d.kind, d.title, c.body "
            "FROM chunks c JOIN documents d ON d.id = c.doc_id WHERE c.doc_id = %s AND c.ord = 0",
            doc_id,
        )
        hit = Chunk(**row) if row and allowed else None
        await audit.record(conn, user, "get_source", asked=doc_id[:100], allowed=hit is not None)
    return hit


# --- Baselines. Never reachable from the API or MCP servers. ---


async def baseline_plain(user: str, query: str, k: int = K) -> list[Chunk]:
    """Ordinary RAG: one shared index, no permissions."""
    async with tx() as conn:
        return await ranked(conn, query, k, None)


async def baseline_post_filter(user: str, query: str, k: int = K, overfetch: int = 1) -> list[Chunk]:
    async with tx() as conn:
        hits = await ranked(conn, query, k * overfetch, None)
    ok = await authz.check_all(user, [("document", h.doc_id, "read") for h in hits])
    return [h for h in hits if ok[("document", h.doc_id, "read")]][:k]


async def baseline_pre_filter(user: str, query: str, k: int = K) -> list[Chunk]:
    async with tx() as conn:
        return await ranked(conn, query, k, await authz.readable_docs(user))


class Snapshot:
    """Periodic permission sync: correct when taken, stale afterwards."""

    def __init__(self) -> None:
        self.allowed: dict[str, list[str]] = {}

    async def sync(self, users: Iterable[str]) -> None:
        self.allowed = {u: await authz.readable_docs(u) for u in users}

    async def search(self, user: str, query: str, k: int = K) -> list[Chunk]:
        async with tx() as conn:
            return await ranked(conn, query, k, self.allowed.get(user, []))


async def leaked(user: str, hits: Iterable[Chunk]) -> list[str]:
    """Documents in `hits` this user cannot read right now."""
    ids = list({h.doc_id for h in hits})
    ok = await authz.check_all(user, [("document", i, "read") for i in ids])
    return [i for i in ids if not ok[("document", i, "read")]]


__all__ = ["Chunk", "Snapshot", "get_source", "leaked", "search"]
