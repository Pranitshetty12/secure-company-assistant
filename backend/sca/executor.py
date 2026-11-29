"""Executes approved refunds. The only process that holds the provider credential (S7)."""

import asyncio
import os
import selectors
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

import httpx
import psycopg

from . import audit, authz, db, fence, refunds
from .config import settings
from .provider import ProviderError, ProviderTimeout

RESEND_MARGIN = 0.5  # only resend while well inside the provider's key retention


class Crash(BaseException):
    """Test-only: the process dies here."""


Hook = Callable[[str], Awaitable[None]]


async def no_hook(point: str) -> None:
    return None


class Provider(Protocol):
    idempotent: bool
    retention_s: float

    async def refund(self, key: str, body: dict[str, Any]) -> dict[str, Any]: ...
    async def lookup(self, key: str) -> dict[str, Any]: ...


class HttpProvider:
    def __init__(self, url: str, credential: str) -> None:
        self.http = httpx.AsyncClient(base_url=url, timeout=5, headers={"Authorization": f"Bearer {credential}"})
        self.idempotent, self.retention_s = False, 0.0

    async def verify_fake(self) -> None:
        """S12: refuse to run against anything that does not identify itself as the fake provider."""
        info = (await self.http.get("/")).raise_for_status().json()
        if info.get("fake") is not True:
            raise RuntimeError("provider is not the fake provider; refusing to start")
        self.idempotent, self.retention_s = bool(info["idempotent"]), float(info["retention_s"])

    async def refund(self, key: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            r = await self.http.post("/refunds", json=body, headers={"Idempotency-Key": key})
        except httpx.HTTPError as exc:
            raise ProviderTimeout from exc
        if r.status_code != 200:
            raise ProviderError(str(r.status_code))
        return dict(r.json())

    async def lookup(self, key: str) -> dict[str, Any]:
        try:
            r = await self.http.get(f"/refunds/{key}")
        except httpx.HTTPError as exc:
            raise ProviderTimeout from exc
        if r.status_code != 200:
            raise ProviderError(str(r.status_code))
        return dict(r.json())


def _body(p: dict[str, Any]) -> dict[str, Any]:
    return {
        "invoice": p["invoice_id"],
        "recipient": p["recipient_ref"],
        "amount": p["amount_minor"],
        "currency": p["currency"],
    }


async def _send(provider: Provider, p: dict[str, Any], hook: Hook) -> None:
    await hook("before_send")
    try:
        result = await provider.refund(p["idempotency_key"], _body(p))
    except (ProviderTimeout, ProviderError) as exc:
        await hook("after_send")
        await refunds.finish(p["id"], "UNKNOWN", note=f"no definite answer: {type(exc).__name__}")
        return
    await hook("after_send")
    if result["status"] == "succeeded":
        await refunds.finish(p["id"], "SUCCEEDED", ref=str(result["ref"]))
    elif result["status"] == "declined":
        await refunds.finish(p["id"], "FAILED", note="declined by provider")
    else:
        await refunds.finish(p["id"], "UNKNOWN", note="unrecognised provider answer")


async def _still_mine(proposal_id: str, worker: str) -> bool:
    """A worker that stalled past its lease must not send: reconciliation may already own this refund."""
    async with db.tx() as conn:
        row = await db.one(
            conn,
            "SELECT 1 AS ok FROM proposals WHERE id = %s AND state = 'EXECUTING' AND lease_owner = %s "
            "AND lease_until > now()",
            proposal_id,
            worker,
        )
    return row is not None


async def execute_one(
    provider: Provider, worker: str, hook: Hook = no_hook, lease_s: float = 30.0, only: str | None = None
) -> bool:
    p = await refunds.claim(worker, lease_s, only)
    if p is None:
        return False
    if p["state"] == "EXECUTING":
        await hook("after_claim")
        if await _still_mine(p["id"], worker):
            await _send(provider, p, hook)
    return True


async def recover(lease_grace_s: float = 0.0) -> int:
    """A worker died mid-refund. We cannot know whether it sent, so the outcome is UNKNOWN."""
    async with fence.shared() as conn:
        lost = await db.rows(
            conn,
            "UPDATE proposals SET state = 'UNKNOWN', note = 'worker lost', lease_owner = NULL, lease_until = NULL "
            "WHERE id IN (SELECT id FROM proposals WHERE state = 'EXECUTING' "
            "AND lease_until + make_interval(secs => %s) <= now() ORDER BY id FOR UPDATE SKIP LOCKED) RETURNING id",
            lease_grace_s,
        )
        for r in lost:
            await audit.record(conn, "executor", "refund.unknown", proposal=r["id"], note="worker lost")
    return len(lost)


async def reconcile_one(
    provider: Provider, p: dict[str, Any], hook: Hook = no_hook, clock: Callable[[], float] = time.time
) -> None:
    """Ask first. Resend only with the same key, inside its retention, to a provider that honors keys (S9)."""
    try:
        found = await provider.lookup(p["idempotency_key"])
    except (ProviderTimeout, ProviderError):
        return
    if found["status"] == "succeeded":
        await refunds.finish(p["id"], "SUCCEEDED", ref=str(found["ref"]), note="found by reconciliation")
        return
    if found["status"] == "declined":
        await refunds.finish(p["id"], "FAILED", note="declined, found by reconciliation")
        return
    if found["status"] == "processing":
        return
    age = clock() - p["first_sent_at"].timestamp()
    if not provider.idempotent or age > provider.retention_s * RESEND_MARGIN:
        await _needs_person(p, "provider has no record and a resend would not be safe")
        return
    async with fence.shared() as conn:
        # Resending moves money, so the approval must still stand.
        row = await db.one(conn, "SELECT * FROM proposals WHERE id = %s AND state = 'UNKNOWN' FOR UPDATE", p["id"])
        if row is None:
            return
        why = await refunds.still_valid(conn, row, row["approver"])
        if why is None and not (row["approved_hash"] == row["hash"] == refunds.proposal_hash(row)):
            why = "approval does not match the proposal"
        if why is None:
            await conn.execute("UPDATE proposals SET attempts = attempts + 1 WHERE id = %s", (p["id"],))
            await audit.record(conn, "executor", "refund.resend", proposal=p["id"])
    if why:
        await _needs_person(p, f"not resent: {why}")
        return
    await _send(provider, p, hook)


async def _needs_person(p: dict[str, Any], why: str) -> None:
    async with fence.shared() as conn:
        note = f"needs a person: {why}"
        changed = await db.one(
            conn,
            "UPDATE proposals SET note = %s WHERE id = %s AND state = 'UNKNOWN' AND note IS DISTINCT FROM %s "
            "RETURNING id",
            note,
            p["id"],
            note,
        )
        if changed:
            await audit.record(conn, "executor", "refund.needs_person", proposal=p["id"], why=why)


async def reconcile(provider: Provider, hook: Hook = no_hook, clock: Callable[[], float] = time.time) -> None:
    async with db.tx() as conn:
        unknown = await db.rows(conn, "SELECT * FROM proposals WHERE state = 'UNKNOWN' ORDER BY created_at")
    for p in unknown:
        await reconcile_one(provider, p, hook, clock)


async def _crash_hook(point: str) -> None:
    """Demo only: SCA_CRASH_AT=after_send kills this process at that point."""
    if os.environ.get("SCA_CRASH_AT") == point:
        os._exit(9)


async def main() -> None:
    await db.open_pool(4)
    provider = HttpProvider(settings.provider_url, os.environ.get("SCA_PROVIDER_KEY", "local-dev-only"))
    await provider.verify_fake()
    worker = f"executor-{uuid.uuid4()}"
    lease = float(os.environ.get("SCA_LEASE_S", "30"))
    while True:
        try:
            await recover()
            while await execute_one(provider, worker, _crash_hook, lease):
                pass
            await reconcile(provider)
        except authz.AuthzUnavailable:
            print("permissions cannot be verified; nothing executed", flush=True)
        except (psycopg.OperationalError, httpx.HTTPError) as exc:
            print(f"will retry: {type(exc).__name__}", flush=True)  # rolled back; recovery handles the rest
        await asyncio.sleep(1)


if __name__ == "__main__":
    asyncio.run(main(), loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()))
