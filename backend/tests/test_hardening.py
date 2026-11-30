"""Issues found in review: audit coverage, login, session storage, half-finished changes, default secrets."""

import asyncio
import threading
from typing import Any

import pytest
from argon2.exceptions import VerifyMismatchError
from conftest import session_for
from sca import audit, auth, authz, config, db, fence
from sca.seed import World

DOC = "contract-Acme"
BLOCK: authz.Rel = ("document", DOC, "blocked", "user", "bob", "")


async def _write(sql: str) -> None:
    async with db.tx() as conn:
        await conn.execute(sql)


async def _log(action: str) -> list[dict[str, Any]]:
    async with db.tx() as conn:
        return await db.rows(conn, "SELECT actor, detail FROM audit_log WHERE action = %s ORDER BY seq", action)


async def _intact() -> bool:
    async with db.tx() as conn:
        return await audit.verify(conn)


async def _epoch() -> int:
    async with db.tx() as conn:
        row = await db.one(conn, "SELECT epoch FROM permission_epoch")
    assert row is not None
    return int(row["epoch"])


async def _pending() -> int:
    async with db.tx() as conn:
        return len(await db.rows(conn, "SELECT id FROM permission_intents"))


# Audit log


@pytest.mark.parametrize(
    "tamper",
    [
        "UPDATE audit_log SET at = at - interval '1 day' WHERE seq = (SELECT max(seq) FROM audit_log)",
        "DELETE FROM audit_log WHERE seq = (SELECT max(seq) FROM audit_log)",
        "DELETE FROM audit_log",
        "DELETE FROM audit_head",
        "UPDATE audit_head SET count = count - 1",
    ],
)
async def test_audit_tampering_is_detected(world: World, tamper: str) -> None:
    async with db.tx() as conn:
        for n in range(3):
            await audit.record(conn, "alice", "test", n=n)
    assert await _intact()
    await _write(tamper)
    assert not await _intact()


async def test_empty_log_is_intact(world: World) -> None:
    assert await _intact()


async def test_chain_cannot_be_rebuilt_without_the_key(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async with db.tx() as conn:
        await audit.record(conn, "alice", "real")
    with monkeypatch.context() as m:
        m.setattr(config.settings, "audit_key", "attacker")
        async with db.tx() as conn:
            await audit.reset(conn)
            await audit.record(conn, "alice", "fake")
        assert await _intact()
    assert not await _intact()


async def test_nothing_is_appended_to_a_forged_head(world: World) -> None:
    await _write("UPDATE audit_head SET hash = 'forged'")
    with pytest.raises(RuntimeError):
        async with db.tx() as conn:
            await audit.record(conn, "alice", "test")


async def test_parallel_appends_keep_one_chain(world: World) -> None:
    async def add(n: int) -> None:
        async with db.tx() as conn:
            await audit.record(conn, "alice", "test", n=n)

    await asyncio.gather(*(add(n) for n in range(20)))
    assert await _intact() and len(await _log("test")) == 20


# Login


class CountingHasher:
    def __init__(self) -> None:
        self.calls, self.threads = 0, set[int]()

    def verify(self, *_: str) -> bool:
        self.calls += 1
        self.threads.add(threading.get_ident())
        raise VerifyMismatchError


async def test_password_check_is_off_the_event_loop(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    hasher = CountingHasher()
    monkeypatch.setattr(auth, "_hasher", hasher)
    assert await auth.login("alice", "x") is None
    assert hasher.threads and threading.get_ident() not in hasher.threads


async def test_malformed_stored_hash_is_a_failed_login(world: World) -> None:
    await _write("UPDATE users SET pw_hash = 'not a hash' WHERE id = 'alice'")
    assert await auth.login("alice", "demo-alice") is None


async def test_failed_logins_can_be_traced_without_storing_names(world: World) -> None:
    for user in ("alice", "alice", "bob", "nobody"):
        assert await auth.login(user, "wrong") is None
    who = [r["detail"]["who"] for r in await _log("login.failed")]
    assert who[0] == who[1] and len(set(who)) == 3
    assert not {"alice", "bob", "nobody"} & set(who)


async def test_repeated_failures_are_limited_per_account(world: World) -> None:
    for _ in range(auth.MAX_FAILURES):
        assert await auth.login("alice", "wrong") is None
    assert await auth.login("alice", "demo-alice") is None
    assert len(await _log("login.limited")) == 1
    assert await auth.login("bob", "demo-bob") is not None
    await _write("UPDATE login_attempts SET at = at - interval '1 hour'")
    assert await auth.login("alice", "demo-alice") is not None


async def test_parallel_guesses_cannot_pass_the_limit(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    hasher = CountingHasher()
    monkeypatch.setattr(auth, "_hasher", hasher)
    await asyncio.gather(*(auth.login("alice", f"guess{n}") for n in range(30)))
    assert hasher.calls == auth.MAX_FAILURES


async def test_success_clears_earlier_failures(world: World) -> None:
    for _ in range(3):
        for _ in range(auth.MAX_FAILURES - 1):
            assert await auth.login("alice", "wrong") is None
        assert await auth.login("alice", "demo-alice") is not None


async def test_account_disabled_during_the_check_gets_no_session(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    real = auth._check

    async def slow(stored: str, password: str) -> bool:
        ok = await real(stored, password)
        await _write("UPDATE users SET active = false WHERE id = 'alice'")
        return ok

    monkeypatch.setattr(auth, "_check", slow)
    assert await auth.login("alice", "demo-alice") is None
    async with db.tx() as conn:
        assert await db.one(conn, "SELECT 1 AS ok FROM sessions") is None


# Sessions


async def test_stored_session_id_cannot_be_used(world: World) -> None:
    sid = await session_for("alice")
    async with db.tx() as conn:
        row = await db.one(conn, "SELECT id FROM sessions")
    assert row is not None and row["id"] != sid
    assert await auth.session_user(row["id"]) is None
    assert await auth.session_user(sid) is not None


async def test_logout_ends_the_session(world: World) -> None:
    sid = await session_for("alice")
    await auth.end_session(sid)
    assert await auth.session_user(sid) is None


async def test_release_accepts_the_cookie_value(world: World) -> None:
    sent: list[int] = []

    async def send() -> None:
        sent.append(1)

    await fence.release("bob", await session_for("bob"), [DOC], send)
    assert sent
    with pytest.raises(fence.Revoked):
        await fence.release("bob", "forged", [DOC], send)


# Permission changes that stop half way


def _fail_on(monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    real = audit.record

    async def record(conn: db.Conn, actor: str, name: str, **detail: Any) -> None:
        if name == action:
            raise RuntimeError("database failed")
        await real(conn, actor, name, **detail)

    monkeypatch.setattr(audit, "record", record)


async def _half_finished(monkeypatch: pytest.MonkeyPatch, **change: list[authz.Rel]) -> None:
    with monkeypatch.context() as m:
        _fail_on(m, "permission.changed")
        with pytest.raises(RuntimeError):
            await fence.change_permissions("admin", **change)


async def test_change_that_lost_its_record_is_reconciled(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    before = await _epoch()
    await _half_finished(monkeypatch, touch=[BLOCK])
    assert not await authz.can("bob", "document", DOC, "read")
    assert await _epoch() == before and await _pending() == 1
    assert await fence.reconcile(min_age_s=0) == 1
    assert await _epoch() == before + 1 and await _pending() == 0
    assert [r["detail"]["outcome"] for r in await _log("permission.reconciled")] == ["applied"]
    assert await fence.reconcile(min_age_s=0) == 0
    assert await _intact()


async def test_change_that_never_happened_is_not_applied_later(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def down(*_: object) -> str:
        raise authz.AuthzUnavailable("down")

    before = await _epoch()
    with monkeypatch.context() as m:
        m.setattr(authz, "write", down)
        with pytest.raises(authz.AuthzUnavailable):
            await fence.change_permissions("admin", touch=[BLOCK])
    assert await fence.reconcile(min_age_s=0) == 1
    assert await authz.can("bob", "document", DOC, "read")
    assert await _epoch() == before
    assert [r["detail"]["outcome"] for r in await _log("permission.reconciled")] == ["not_applied"]


async def test_reconciling_an_old_grant_keeps_a_later_revoke(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await fence.change_permissions("admin", touch=[BLOCK])
    await _half_finished(monkeypatch, delete=[BLOCK])
    await fence.change_permissions("admin", touch=[BLOCK])
    assert await fence.reconcile(min_age_s=0) == 1
    assert not await authz.can("bob", "document", DOC, "read")


async def test_settled_intent_can_no_longer_be_written(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    real = audit.record

    async def record(conn: db.Conn, actor: str, name: str, **detail: Any) -> None:
        await real(conn, actor, name, **detail)
        if name == "permission.intent":
            await conn.execute("DELETE FROM permission_intents")

    monkeypatch.setattr(audit, "record", record)
    with pytest.raises(fence.Settled):
        await fence.change_permissions("admin", touch=[BLOCK])
    assert await authz.can("bob", "document", DOC, "read")


async def test_recent_intents_and_outages_are_left_alone(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await _half_finished(monkeypatch, touch=[BLOCK])
    assert await fence.reconcile() == 0

    async def down(*_: object) -> bool:
        raise authz.AuthzUnavailable("down")

    with monkeypatch.context() as m:
        m.setattr(authz, "exists", down)
        with pytest.raises(authz.AuthzUnavailable):
            await fence.reconcile(min_age_s=0)
    assert await _pending() == 1


async def test_normal_change_leaves_nothing_pending(world: World) -> None:
    await fence.change_permissions("admin", touch=[BLOCK])
    assert await _pending() == 0 and await fence.reconcile(min_age_s=0) == 0


# Default secrets


def test_default_secrets_need_development_mode() -> None:
    with pytest.raises(RuntimeError, match="SCA_SPICEDB_KEY"):
        config.Settings(dev=False, db_url="postgresql://u:p@h/d").require_secrets()
    config.Settings(dev=True).require_secrets()
    config.Settings(dev=False, db_url="postgresql://u:p@h/d", spicedb_key="k", audit_key="a").require_secrets()


def test_blank_secrets_are_refused() -> None:
    with pytest.raises(RuntimeError, match="SCA_AUDIT_KEY"):
        config.Settings(dev=False, db_url="postgresql://u:p@h/d", spicedb_key="k", audit_key=" ").require_secrets()


def test_provider_key_needs_development_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SCA_PROVIDER_KEY", raising=False)
    monkeypatch.setattr(config.settings, "dev", False)
    with pytest.raises(RuntimeError, match="SCA_PROVIDER_KEY"):
        config.provider_key()
    monkeypatch.setenv("SCA_PROVIDER_KEY", "own")
    assert config.provider_key() == "own"
