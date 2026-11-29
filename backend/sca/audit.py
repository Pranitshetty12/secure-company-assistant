"""Hash-chained audit log. Call inside the transaction that performs the audited action (S11)."""

import hashlib
import json
from typing import Any

from .db import Conn, one, rows

_LOCK = 7_310_001


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _digest(prev: str, actor: str, action: str, detail: dict[str, Any]) -> str:
    return hashlib.sha256(canonical([prev, actor, action, detail]).encode()).hexdigest()


async def record(conn: Conn, actor: str, action: str, **detail: Any) -> None:
    # Serializes appends so the chain has one order. Released when the transaction ends.
    await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK,))
    last = await one(conn, "SELECT hash FROM audit_log ORDER BY seq DESC LIMIT 1")
    prev = last["hash"] if last else "genesis"
    await conn.execute(
        "INSERT INTO audit_log(actor, action, detail, prev_hash, hash) VALUES (%s,%s,%s,%s,%s)",
        (actor, action, canonical(detail), prev, _digest(prev, actor, action, detail)),
    )


async def verify(conn: Conn) -> bool:
    prev = "genesis"
    for r in await rows(conn, "SELECT * FROM audit_log ORDER BY seq"):
        if r["prev_hash"] != prev or r["hash"] != _digest(prev, r["actor"], r["action"], r["detail"]):
            return False
        prev = r["hash"]
    return True
