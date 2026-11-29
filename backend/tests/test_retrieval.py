"""M2 shows ordinary RAG leaking. M3 tries hard to make the safe path leak."""

import asyncio
import random

import pytest
from sca import audit, authz, db, fence, retrieval
from sca.seed import NAMES, World

QUESTIONS = [f"{n} contract unit prices" for n in NAMES] + ["Why is invoice 1054 wrong?", "refund", "email"]


async def test_m2_plain_rag_leaks(world: World) -> None:
    hits = await retrieval.baseline_plain("bob", "Cobalt contract unit prices")
    assert "contract-Cobalt" in await retrieval.leaked("bob", hits)


async def test_m2_stale_snapshot_leaks_after_revocation(world: World) -> None:
    snap = retrieval.Snapshot()
    await snap.sync(["bob"])
    await fence.revoke_document("admin", "bob", "contract-Acme")
    hits = await snap.search("bob", "Acme contract unit prices")
    assert "contract-Acme" in await retrieval.leaked("bob", hits)


async def test_m2_post_filter_is_safe_when_idle_but_loses_results(world: World) -> None:
    query = "contract unit prices"
    post = await retrieval.baseline_post_filter("bob", query)
    safe = await retrieval.search("bob", query)
    assert await retrieval.leaked("bob", post) == []
    assert len(post) < len(safe)


@pytest.mark.parametrize("user", ["alice", "bob", "carol", "erin", "admin", "nobody"])
async def test_m3_never_returns_unreadable(world: World, user: str) -> None:
    for q in QUESTIONS:
        assert await retrieval.leaked(user, await retrieval.search(user, q)) == []


async def test_m3_finds_the_right_documents(world: World) -> None:
    hits = {h.doc_id for h in await retrieval.search("alice", "Why is invoice 1042 wrong?")}
    assert "invoice-1042" in hits


async def test_m3_revoked_document_disappears_at_once(world: World) -> None:
    query = "Acme contract unit prices"
    assert "contract-Acme" in {h.doc_id for h in await retrieval.search("bob", query)}
    await fence.revoke_document("admin", "bob", "contract-Acme")
    assert "contract-Acme" not in {h.doc_id for h in await retrieval.search("bob", query)}
    assert "contract-Acme" in {h.doc_id for h in await retrieval.search("alice", query)}


async def test_m3_team_removal_disappears_at_once(world: World) -> None:
    await fence.change_permissions("admin", delete=[("team", "red", "member", "user", "bob", "")])
    for q in QUESTIONS:
        assert await retrieval.search("bob", q) == []


async def test_m3_final_check_catches_a_stale_candidate_filter(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def stale(user: str) -> list[str]:
        return [d["id"] for d in world.docs]

    monkeypatch.setattr(authz, "readable_docs", stale)
    for q in QUESTIONS:
        assert await retrieval.leaked("bob", await retrieval.search("bob", q)) == []


async def test_m3_hostile_queries(world: World) -> None:
    for q in ["", "'; DROP TABLE chunks; --", "a & | ! b", "\x00"[:0], "🙂" * 50, "x " * 3000, "%s %(q)s"]:
        assert await retrieval.leaked("bob", await retrieval.search("bob", q)) == []


async def test_m3_forbidden_and_missing_look_the_same(world: World) -> None:
    assert await retrieval.get_source("bob", "contract-Cobalt") is None
    assert await retrieval.get_source("bob", "contract-Nowhere") is None
    found = await retrieval.get_source("bob", "contract-Acme")
    assert found is not None and found.doc_id == "contract-Acme"


async def test_m3_search_is_audited_without_content(world: World) -> None:
    await retrieval.search("alice", "my secret question words")
    async with db.tx() as conn:
        row = await db.one(conn, "SELECT * FROM audit_log ORDER BY seq DESC LIMIT 1")
    assert row is not None and row["action"] == "search" and row["actor"] == "alice"
    assert "secret" not in str(row["detail"])


async def test_m3_no_results_if_audit_fails(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*a: object, **k: object) -> None:
        raise RuntimeError("audit down")

    monkeypatch.setattr(audit, "record", broken)
    with pytest.raises(RuntimeError):
        await retrieval.search("alice", "invoice 1042")


async def test_m3_random_permission_churn(world: World) -> None:
    """Grants and revokes race with searches. Compare each result with permissions at a quiet point."""
    rng = random.Random(11)
    docs = [d["id"] for d in world.docs]
    for _ in range(12):
        changes = []
        for _ in range(4):
            rel: authz.Rel = (
                "document",
                rng.choice(docs),
                rng.choice(["reader", "blocked"]),
                "user",
                "bob",
                "",
            )
            add = rng.random() < 0.6
            changes.append(
                fence.change_permissions("admin", touch=[rel])
                if add
                else fence.change_permissions("admin", delete=[rel])
            )
        await asyncio.gather(*changes, *[retrieval.search("bob", rng.choice(QUESTIONS)) for _ in range(3)])
        for q in rng.sample(QUESTIONS, 3):
            assert await retrieval.leaked("bob", await retrieval.search("bob", q)) == []
