"""Orders permission changes against answer releases (S4).

A change holds the lock exclusively. A release holds it shared while it checks permissions and hands
the chunk to the transport. So a release is either entirely before a change, or it sees the change.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from typing import Any

import psycopg

from . import audit, auth, authz
from .authz import Rel
from .config import settings
from .db import Conn, one, rows, tx

LOCK = 7_310_002


class Revoked(Exception):
    """The user may no longer see something this output depends on."""


class Settled(Exception):
    """This change was already settled by reconcile, so it must not be written now."""


class SlowClient(Exception):
    """The reader was too slow; the stream is aborted so it cannot block revocation."""


@asynccontextmanager
async def shared() -> AsyncIterator[Conn]:
    async with tx() as conn:
        await conn.execute("SELECT pg_advisory_xact_lock_shared(%s)", (LOCK,))
        yield conn


async def release(user: str, session: str, doc_ids: Iterable[str], send: Callable[[], Awaitable[None]]) -> None:
    async with shared() as conn:
        live = await one(
            conn,
            "SELECT 1 AS ok FROM sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.id = %s AND u.id = %s AND u.active AND s.expires_at > now()",
            auth.session_key(session),
            user,
        )
        if live is None or not await authz.can_read_all(user, doc_ids):
            raise Revoked
        try:
            await asyncio.wait_for(send(), settings.send_timeout_s)
        except TimeoutError as exc:
            raise SlowClient from exc


async def _recorded(conn: Conn, actor: str, change: dict[str, Any], token: str) -> int:
    row = await one(conn, "UPDATE permission_epoch SET epoch = epoch + 1 RETURNING epoch")
    epoch = int(row["epoch"]) if row else 0
    await conn.execute(
        "INSERT INTO permission_changes(epoch, actor, change, zedtoken) VALUES (%s,%s,%s,%s)",
        (epoch, actor, audit.canonical(change), token),
    )
    return epoch


async def change_permissions(actor: str, touch: Iterable[Rel] = (), delete: Iterable[Rel] = ()) -> int:
    """Returns the new epoch. Returning is the acknowledgement that S4 refers to."""
    touched, deleted, intent = list(touch), list(delete), str(uuid.uuid4())
    detail = {"touch": [list(r) for r in touched], "delete": [list(r) for r in deleted]}
    # Committed first: SpiceDB cannot join our transaction, and no change may go unaudited (S11).
    async with tx() as conn:
        await conn.execute(
            "INSERT INTO permission_intents(id, actor, change) VALUES (%s,%s,%s)",
            (intent, actor, audit.canonical(detail)),
        )
        await audit.record(conn, actor, "permission.intent", intent=intent, **detail)
    async with tx() as conn:
        await conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK,))
        # Comes back if anything below fails, and then reconcile finds it.
        if await one(conn, "DELETE FROM permission_intents WHERE id = %s RETURNING id", intent) is None:
            raise Settled
        token = await authz.write(touched, deleted)
        epoch = await _recorded(conn, actor, detail, token)
        await audit.record(conn, actor, "permission.changed", intent=intent, epoch=epoch)
    return epoch


async def reconcile(min_age_s: float = 30.0) -> int:
    """Settle changes that stopped half way, by recording what SpiceDB holds. Returns how many were settled.

    It never writes permissions. Replaying an old grant could undo a revocation made since.
    """
    async with tx() as conn:
        waiting = await rows(
            conn,
            "SELECT id FROM permission_intents WHERE at < clock_timestamp() - make_interval(secs => %s) ORDER BY at",
            min_age_s,
        )
    settled = 0
    for item in waiting:
        async with tx() as conn:
            await conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK,))
            row = await one(conn, "DELETE FROM permission_intents WHERE id = %s RETURNING actor, change", item["id"])
            if row is None:
                continue
            done = [await authz.exists(tuple(r)) for r in row["change"]["touch"]]
            done += [not await authz.exists(tuple(r)) for r in row["change"]["delete"]]
            outcome = "applied" if all(done) else "mixed" if any(done) else "not_applied"
            detail: dict[str, Any] = {"intent": item["id"], "outcome": outcome}
            if any(done):
                detail["epoch"] = await _recorded(conn, row["actor"], row["change"], "")
            await audit.record(conn, "system", "permission.reconciled", **detail)
            settled += 1
    return settled


async def reconcile_forever(every_s: float = 30.0) -> None:
    while True:
        try:
            await reconcile()
        except (authz.AuthzUnavailable, psycopg.Error, RuntimeError) as exc:
            print(f"permission changes not reconciled, will retry: {type(exc).__name__}", flush=True)
        await asyncio.sleep(every_s)


async def revoke_document(actor: str, user: str, doc_id: str) -> int:
    return await change_permissions(actor, touch=[("document", doc_id, "blocked", "user", user, "")])
