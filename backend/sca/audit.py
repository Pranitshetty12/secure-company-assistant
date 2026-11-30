"""Keyed, hash-chained audit log. Call inside the transaction that performs the audited action (S11).

Each entry is authenticated with a key that is not in the database, and audit_head signs how long the chain is. Someone
who can write to the database but lacks the key cannot change, add or remove entries unnoticed. They could restore an
older copy of the whole log together with its head: noticing that needs a copy of the head kept elsewhere.
"""

import hashlib
import hmac
import json
from datetime import UTC, datetime
from typing import Any

from .config import settings
from .db import Conn, one, rows

_LOCK = 7_310_001
_GENESIS = "genesis"


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def mac(purpose: str, value: Any) -> str:
    message = canonical([purpose, value]).encode()
    return hmac.new(settings.audit_key.encode(), message, hashlib.sha256).hexdigest()


def _digest(prev: str, at: datetime, actor: str, action: str, detail: dict[str, Any]) -> str:
    return mac("audit.entry", [prev, at.astimezone(UTC).isoformat(), actor, action, detail])


def _seal(count: int, last: str) -> str:
    return mac("audit.head", [count, last])


async def _head(conn: Conn) -> dict[str, Any] | None:
    """The end of the chain, or None if it is missing or was not written with our key."""
    head = await one(conn, "SELECT count, hash, mac FROM audit_head")
    if head is None or not hmac.compare_digest(head["mac"], _seal(head["count"], head["hash"])):
        return None
    return head


async def reset(conn: Conn) -> None:
    """Start an empty log. For seeding and tests only."""
    await conn.execute("TRUNCATE audit_log, audit_head")
    await conn.execute("INSERT INTO audit_head(count, hash, mac) VALUES (0, %s, %s)", (_GENESIS, _seal(0, _GENESIS)))


async def record(conn: Conn, actor: str, action: str, **detail: Any) -> None:
    # Serializes appends so the chain has one order. Released when the transaction ends.
    await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK,))
    head = await _head(conn)
    clock = await one(conn, "SELECT clock_timestamp() AS at")
    if head is None or clock is None:
        raise RuntimeError("audit head is missing or forged")
    digest = _digest(head["hash"], clock["at"], actor, action, detail)
    await conn.execute(
        "INSERT INTO audit_log(at, actor, action, detail, prev_hash, hash) VALUES (%s,%s,%s,%s,%s,%s)",
        (clock["at"], actor, action, canonical(detail), head["hash"], digest),
    )
    count = head["count"] + 1
    await conn.execute("UPDATE audit_head SET count = %s, hash = %s, mac = %s", (count, digest, _seal(count, digest)))


async def verify(conn: Conn) -> bool:
    # Same lock as record, so the entries and the head are read at one moment.
    await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK,))
    head = await _head(conn)
    if head is None:
        return False
    prev, count = _GENESIS, 0
    for r in await rows(conn, "SELECT * FROM audit_log ORDER BY seq"):
        if r["prev_hash"] != prev or r["hash"] != _digest(prev, r["at"], r["actor"], r["action"], r["detail"]):
            return False
        prev, count = r["hash"], count + 1
    return bool(head["hash"] == prev and head["count"] == count)
