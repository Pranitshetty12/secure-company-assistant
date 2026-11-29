"""Orders permission changes against answer releases (S4).

A change holds the lock exclusively. A release holds it shared while it checks permissions and hands
the chunk to the transport. So a release is either entirely before a change, or it sees the change.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager

from . import audit, authz
from .authz import Rel
from .config import settings
from .db import Conn, one, tx

LOCK = 7_310_002


class Revoked(Exception):
    """The user may no longer see something this output depends on."""


class SlowClient(Exception):
    """The reader was too slow; the stream is aborted so it cannot block revocation."""


@asynccontextmanager
async def shared() -> AsyncIterator[Conn]:
    async with tx() as conn:
        await conn.execute("SELECT pg_advisory_xact_lock_shared(%s)", (LOCK,))
        yield conn


async def release(
    user: str, session: str, doc_ids: Iterable[str], send: Callable[[], Awaitable[None]]
) -> None:
    async with shared() as conn:
        live = await one(
            conn,
            "SELECT 1 AS ok FROM sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.id = %s AND u.id = %s AND u.active AND s.expires_at > now()",
            session,
            user,
        )
        if live is None or not await authz.can_read_all(user, doc_ids):
            raise Revoked
        try:
            await asyncio.wait_for(send(), settings.send_timeout_s)
        except TimeoutError as exc:
            raise SlowClient from exc


async def change_permissions(actor: str, touch: Iterable[Rel] = (), delete: Iterable[Rel] = ()) -> int:
    """Returns the new epoch. Returning is the acknowledgement that S4 refers to."""
    touched, deleted = list(touch), list(delete)
    detail = {"touch": [list(r) for r in touched], "delete": [list(r) for r in deleted]}
    # Committed first: SpiceDB cannot join our transaction, and no change may go unaudited (S11).
    async with tx() as conn:
        await audit.record(conn, actor, "permission.intent", **detail)
    async with tx() as conn:
        await conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK,))
        token = await authz.write(touched, deleted)
        row = await one(conn, "UPDATE permission_epoch SET epoch = epoch + 1 RETURNING epoch")
        epoch = int(row["epoch"]) if row else 0
        await conn.execute(
            "INSERT INTO permission_changes(epoch, actor, change, zedtoken) VALUES (%s,%s,%s,%s)",
            (epoch, actor, audit.canonical(detail), token),
        )
        await audit.record(conn, actor, "permission.changed", epoch=epoch)
    return epoch


async def revoke_document(actor: str, user: str, doc_id: str) -> int:
    return await change_permissions(actor, touch=[("document", doc_id, "blocked", "user", user, "")])
