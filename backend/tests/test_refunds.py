"""S8 and S10: approvals bind to exactly what was shown, and refunds never exceed what was paid."""

import asyncio
from typing import Any

import pytest
from sca import authz, db, fence, refunds
from sca.refunds import Refused
from sca.seed import World


async def propose(world: World, inv: str = "1042", user: str = "alice") -> dict[str, Any]:
    t = world.truth[inv]
    return await refunds.prepare(user, inv, t["line"], t["error"], "test", "run-x")


async def approved(world: World, inv: str = "1042", by: str = "carol") -> dict[str, Any]:
    p = await propose(world, inv)
    assert await refunds.decide(by, p["id"], p["hash"], True) == "APPROVED"
    return p


async def state(pid: str) -> str:
    async with db.tx() as conn:
        row = await db.one(conn, "SELECT state FROM proposals WHERE id = %s", pid)
    assert row is not None
    return str(row["state"])


async def test_amount_comes_from_records(world: World) -> None:
    p = await propose(world)
    assert p["amount_minor"] == world.truth["1042"]["amount_minor"]


@pytest.mark.parametrize("error", ["UNDELIVERED", "DUPLICATE", "BONUS", ""])
async def test_unsupported_claims_are_refused(world: World, error: str) -> None:
    with pytest.raises(Refused):
        await refunds.prepare("alice", "1042", world.truth["1042"]["line"], error, "pay me", "r")


async def test_only_permitted_people_propose(world: World) -> None:
    for user in ("bob", "erin", "carol", "admin", "ghost"):
        with pytest.raises(Refused):
            await propose(world, user=user)


async def test_line_must_belong_to_the_invoice(world: World) -> None:
    with pytest.raises(Refused, match="not found"):
        await refunds.prepare("alice", "1042", "1043-1", "UNDELIVERED", "x", "r")


async def test_one_open_proposal_per_invoice(world: World) -> None:
    results = await asyncio.gather(*[propose(world) for _ in range(6)], return_exceptions=True)
    assert sum(isinstance(r, dict) for r in results) == 1


async def test_self_approval_is_refused_even_with_the_right(world: World) -> None:
    await fence.change_permissions("admin", touch=[("customer", "acme", "approver", "user", "alice", "")])
    async with db.tx() as conn:
        await conn.execute("UPDATE users SET approve_limit_minor = 999999 WHERE id = 'alice'")
    p = await propose(world)
    with pytest.raises(Refused, match="requester cannot approve"):
        await refunds.decide("alice", p["id"], p["hash"], True)


async def test_approver_limit(world: World) -> None:
    inv = next(i for i, t in world.truth.items() if t["customer"] in ("acme", "birch") and t["amount_minor"] > 5000)
    p = await propose(world, inv)
    with pytest.raises(Refused, match="limit"):
        await refunds.decide("dan", p["id"], p["hash"], True)


async def test_approval_needs_the_hash_that_was_shown(world: World) -> None:
    p = await propose(world)
    with pytest.raises(Refused, match="changed"):
        await refunds.decide("carol", p["id"], "0" * 64, True)


async def test_approval_is_single_use(world: World) -> None:
    p = await approved(world)
    with pytest.raises(Refused, match="approved"):
        await refunds.decide("carol", p["id"], p["hash"], True)


async def test_concurrent_decisions_have_one_winner(world: World) -> None:
    p = await propose(world)
    results = await asyncio.gather(
        *[refunds.decide("carol", p["id"], p["hash"], n % 2 == 0) for n in range(6)], return_exceptions=True
    )
    assert sum(isinstance(r, str) for r in results) == 1


@pytest.mark.parametrize(
    "tamper",
    [
        "UPDATE proposals SET amount_minor = amount_minor + 1",
        "UPDATE proposals SET recipient_ref = 'acct_evil'",
        "UPDATE proposals SET currency = 'EUR'",
        "UPDATE proposals SET version = version + 1",
        "UPDATE proposals SET invoice_version = invoice_version + 1",
        "UPDATE proposals SET approved_hash = 'x'",
        "UPDATE invoices SET version = version + 1",
        "UPDATE customers SET recipient_ref = 'acct_new'",
        "UPDATE invoices SET currency = 'EUR'",
        "UPDATE users SET active = false WHERE id = 'carol'",
        "UPDATE users SET active = false WHERE id = 'alice'",
        "UPDATE users SET approve_limit_minor = 0 WHERE id = 'carol'",
        "UPDATE invoices SET paid_minor = 1",
        "DELETE FROM lineage WHERE kind = 'proposal'",
    ],
)
async def test_any_change_after_approval_invalidates(world: World, tamper: str) -> None:
    p = await approved(world)
    async with db.tx() as conn:
        await conn.execute(tamper)  # type: ignore[call-overload]
    claimed = await refunds.claim("w")
    assert claimed is not None and claimed["state"] == "INVALIDATED"
    assert await state(p["id"]) == "INVALIDATED"


@pytest.mark.parametrize(
    ("touch", "delete"),
    [
        ([], [("customer", "acme", "approver", "user", "carol", "")]),
        ([], [("customer", "acme", "support", "user", "alice", "")]),
        ([("document", "contract-Acme", "blocked", "user", "carol", "")], []),
        ([("document", "contract-Acme", "blocked", "user", "alice", "")], []),
    ],
)
async def test_permission_loss_after_approval_invalidates(world: World, touch: Any, delete: Any) -> None:
    p = await approved(world)
    await fence.change_permissions("admin", touch=touch, delete=delete)
    await refunds.claim("w")
    assert await state(p["id"]) == "INVALIDATED"


async def test_expiry(world: World) -> None:
    p = await approved(world)
    async with db.tx() as conn:
        await conn.execute("UPDATE proposals SET expires_at = now() - interval '1 second'")
    assert await refunds.claim("w") is None
    assert await state(p["id"]) == "EXPIRED"


async def test_claim_happens_once(world: World) -> None:
    await approved(world)
    claims = await asyncio.gather(*[refunds.claim(f"w{n}") for n in range(8)])
    assert sum(c is not None for c in claims) == 1


async def test_nothing_is_claimed_when_permissions_cannot_be_checked(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = await approved(world)

    async def down(*a: Any, **k: Any) -> Any:
        raise authz.AuthzUnavailable("down")

    with monkeypatch.context() as m:
        m.setattr(authz, "check_all", down)
        with pytest.raises(authz.AuthzUnavailable):
            await refunds.claim("w")
    assert await state(p["id"]) == "APPROVED"


async def test_refunded_line_cannot_be_refunded_again(world: World) -> None:
    p = await approved(world)
    await refunds.claim("w")
    await refunds.finish(p["id"], "SUCCEEDED", "1")
    with pytest.raises(Refused, match="already exists"):
        await propose(world)


async def test_final_states_never_change(world: World) -> None:
    p = await approved(world)
    await refunds.claim("w")
    await refunds.finish(p["id"], "SUCCEEDED", "1")
    for s in ("UNKNOWN", "FAILED"):
        await refunds.finish(p["id"], s)
    assert await state(p["id"]) == "SUCCEEDED"


async def test_total_never_exceeds_paid(world: World) -> None:
    async with db.tx() as conn:
        await conn.execute("UPDATE invoices SET paid_minor = 1 WHERE id = '1042'")
    with pytest.raises(Refused, match="exceed"):
        await propose(world)
