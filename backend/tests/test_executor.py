"""S9 and S12: crashes, timeouts and duplicates must not refund twice."""

from typing import Any

import pytest
from sca import db, executor, refunds
from sca.executor import Crash
from sca.provider import FAULTS, Ledger
from sca.seed import World
from test_refunds import approved, state


class FaultyProvider:
    """The fake ledger with a scripted list of faults."""

    def __init__(self, faults: list[str], idempotent: bool = True, retention_s: float = 86_400) -> None:
        self.now = 1_000.0
        self.ledger = Ledger(idempotent=idempotent, retention_s=retention_s, clock=lambda: self.now)
        self.faults, self.idempotent, self.retention_s = faults, idempotent, retention_s
        self.sends = 0

    async def refund(self, key: str, body: dict[str, Any]) -> dict[str, Any]:
        self.sends += 1
        return self.ledger.refund(key, body, self.faults.pop(0) if self.faults else "ok")

    async def lookup(self, key: str) -> dict[str, Any]:
        return self.ledger.lookup(key)


async def settle(provider: FaultyProvider, rounds: int = 6) -> None:
    for _ in range(rounds):
        provider.now += 61
        await executor.recover()
        while await executor.execute_one(provider, "w"):
            pass
        await executor.reconcile(provider)


@pytest.mark.parametrize("fault", FAULTS)
async def test_each_fault_gives_at_most_one_refund(world: World, fault: str) -> None:
    p = await approved(world)
    provider = FaultyProvider([fault])
    await settle(provider)
    entries = provider.ledger.entries()
    assert len(entries) <= 1
    final = await state(p["id"])
    assert (final == "SUCCEEDED") == (len(entries) == 1)
    expected = {"decline": "FAILED", "error_saved": "UNKNOWN"}.get(fault, "SUCCEEDED")
    assert final == expected
    if entries:
        assert entries[0]["amount"] == p["amount_minor"] and entries[0]["recipient"] == "acct_acme"


@pytest.mark.parametrize("point", ["after_claim", "before_send", "after_send"])
async def test_crash_at_each_point_recovers_to_one_refund(world: World, point: str) -> None:
    p = await approved(world)
    provider = FaultyProvider([])

    async def die(at: str) -> None:
        if at == point:
            raise Crash

    with pytest.raises(Crash):
        await executor.execute_one(provider, "w1", die)
    assert await state(p["id"]) == "EXECUTING"
    assert provider.sends == (1 if point == "after_send" else 0)
    async with db.tx() as conn:
        await conn.execute("UPDATE proposals SET lease_until = now() - interval '1 second'")
    await settle(provider)
    assert len(provider.ledger.entries()) == 1 and await state(p["id"]) == "SUCCEEDED"


async def test_stalled_worker_does_not_send_after_losing_its_lease(world: World) -> None:
    p = await approved(world)
    provider = FaultyProvider([])

    async def stall(at: str) -> None:
        if at == "after_claim":
            await executor.recover()

    await executor.execute_one(provider, "w1", stall, lease_s=0)
    assert provider.sends == 0 and await state(p["id"]) == "UNKNOWN"


async def test_unknown_is_looked_up_before_any_resend(world: World) -> None:
    await approved(world)
    provider = FaultyProvider(["timeout_after"])
    await settle(provider)
    assert provider.sends == 1


async def test_no_resend_after_the_key_may_have_expired(world: World) -> None:
    p = await approved(world)
    provider = FaultyProvider(["timeout_before"], retention_s=0)
    await settle(provider)
    assert provider.sends == 1 and await state(p["id"]) == "UNKNOWN"


async def test_no_resend_if_the_approver_lost_access(world: World) -> None:
    p = await approved(world)
    provider = FaultyProvider(["timeout_before"])
    await executor.execute_one(provider, "w")
    async with db.tx() as conn:
        await conn.execute("UPDATE users SET active = false WHERE id = 'carol'")
    await settle(provider)
    assert provider.sends == 1 and await state(p["id"]) == "UNKNOWN"


async def test_unknown_still_counts_against_the_invoice(world: World) -> None:
    p = await approved(world)
    await executor.execute_one(FaultyProvider(["timeout_before"]), "w")
    async with db.tx() as conn:
        assert await refunds.committed_total(conn, "1042") == p["amount_minor"]


@pytest.mark.parametrize("fault", [f for f in FAULTS if f != "duplicate"])
async def test_provider_without_idempotency_is_sent_to_once(world: World, fault: str) -> None:
    await approved(world)
    provider = FaultyProvider([fault], idempotent=False)
    await settle(provider)
    assert provider.sends == 1 and len(provider.ledger.entries()) <= 1


async def test_known_limit_network_duplicate_without_idempotency(world: World) -> None:
    """Honest limit: if the network itself repeats the request, only the provider can prevent two refunds."""
    await approved(world)
    provider = FaultyProvider(["duplicate"], idempotent=False)
    await settle(provider)
    assert provider.sends == 1 and len(provider.ledger.entries()) == 2


async def test_reused_key_with_other_parameters_is_an_error() -> None:
    ledger = Ledger()
    body = {"invoice": "1", "recipient": "a", "amount": 5, "currency": "USD"}
    ledger.refund("k", body)
    with pytest.raises(Exception, match="different parameters"):
        ledger.refund("k", {**body, "amount": 6})
    assert len(ledger.entries()) == 1


async def test_refuses_a_provider_that_is_not_the_fake_one(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    p = executor.HttpProvider("http://x", "k")
    p.http = httpx.AsyncClient(
        base_url="http://x", transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"live": True}))
    )
    with pytest.raises(RuntimeError, match="refusing"):
        await p.verify_fake()
