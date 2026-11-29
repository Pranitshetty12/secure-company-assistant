"""Login, audit chain, permission checks, and that everything fails closed."""

import pytest
from conftest import session_for
from sca import audit, auth, authz, db, fence, seed
from sca.config import settings
from sca.seed import World


def test_seed_is_deterministic() -> None:
    assert seed.build() == seed.build()
    assert seed.build(8) != seed.build()


def test_seed_truth_matches_structured_data() -> None:
    w = seed.build()
    assert {t["error"] for t in w.truth.values()} == set(seed.KINDS)
    for inv in w.invoices:
        lines = [x for x in w.lines if x["invoice_id"] == inv["id"]]
        assert sum(x["qty"] * x["unit_minor"] for x in lines) == inv["paid_minor"]
        assert 0 <= w.truth[inv["id"]]["amount_minor"] < inv["paid_minor"]


async def test_login(world: World) -> None:
    assert await auth.login("alice", "wrong") is None
    assert await auth.login("nobody", "demo-nobody") is None
    sid = await session_for("alice")
    user = await auth.session_user(sid)
    assert user is not None and user["id"] == "alice"
    assert await auth.session_user("forged") is None
    async with db.tx() as conn:
        await conn.execute("UPDATE users SET active = false WHERE id = 'alice'")
    assert await auth.session_user(sid) is None


async def test_expired_session_is_refused(world: World) -> None:
    sid = await session_for("alice")
    async with db.tx() as conn:
        await conn.execute("UPDATE sessions SET expires_at = now() - interval '1 second'")
    assert await auth.session_user(sid) is None


async def test_permissions(world: World) -> None:
    assert await authz.can_read_all("alice", ["invoice-1042", "contract-Acme"])
    assert await authz.can("bob", "document", "invoice-1042", "read")
    assert await authz.can("alice", "customer", "acme", "propose_refund")
    assert not await authz.can("bob", "customer", "acme", "propose_refund")
    assert not await authz.can("bob", "document", "contract-Cobalt", "read")
    assert not await authz.can("admin", "document", "invoice-1042", "read")
    assert not await authz.can("alice", "document", "does-not-exist", "read")


async def test_lookup_agrees_with_checks(world: World) -> None:
    for user in ("alice", "bob", "carol", "erin", "admin"):
        listed = set(await authz.readable_docs(user))
        checks = await authz.check_all(user, [("document", d["id"], "read") for d in world.docs])
        assert listed == {key[1] for key, ok in checks.items() if ok}


async def test_unreachable_engine_fails_closed(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await authz.close()
    monkeypatch.setattr(settings, "spicedb_addr", "127.0.0.1:1")
    monkeypatch.setattr(settings, "authz_timeout_s", 0.5)
    try:
        with pytest.raises(authz.AuthzUnavailable):
            await authz.can("alice", "document", "invoice-1042", "read")
        with pytest.raises(authz.AuthzUnavailable):
            await authz.readable_docs("alice")
    finally:
        await authz.close()


async def test_revoke_takes_effect_and_is_audited(world: World) -> None:
    assert await authz.can("bob", "document", "contract-Acme", "read")
    assert await fence.revoke_document("admin", "bob", "contract-Acme") > 0
    assert not await authz.can("bob", "document", "contract-Acme", "read")
    assert await authz.can("alice", "document", "contract-Acme", "read")
    async with db.tx() as conn:
        actions = [r["action"] for r in await db.rows(conn, "SELECT action FROM audit_log ORDER BY seq")]
    assert actions[-2:] == ["permission.intent", "permission.changed"]


async def test_audit_chain_detects_tampering(world: World) -> None:
    async with db.tx() as conn:
        for n in range(3):
            await audit.record(conn, "alice", "test", n=n)
    async with db.tx() as conn:
        assert await audit.verify(conn)
        await conn.execute("UPDATE audit_log SET detail = '{\"n\": 99}' WHERE detail = '{\"n\": 1}'")
        assert not await audit.verify(conn)


async def test_action_rolls_back_when_audit_fails(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*a: object, **k: object) -> None:
        raise RuntimeError("audit store down")

    monkeypatch.setattr(audit, "record", broken)
    with pytest.raises(RuntimeError):
        await fence.revoke_document("admin", "bob", "contract-Acme")
    assert await authz.can("bob", "document", "contract-Acme", "read")
    with pytest.raises(RuntimeError):
        await auth.login("alice", "demo-alice")
    async with db.tx() as conn:
        assert await db.one(conn, "SELECT 1 AS ok FROM sessions") is None
