"""Cited answers, abstention, and a fully fooled model (S6, S7)."""

from typing import Any

import pytest
from sca import agent, authz, db, fence, llm, refunds
from sca.agent import supported
from sca.llm import AdversarialLLM, Answer, Call, Claim, FakeLLM, parse_answer
from sca.seed import World


async def test_every_invoice_is_explained_correctly(api: Any, world: World) -> None:
    """Deterministic fake model: checks the pipeline, not model quality."""
    for inv in [i for i, t in world.truth.items() if t["customer"] in ("acme", "birch")]:
        r = await agent.answer(api, "alice", f"Why is invoice {inv} wrong? Prepare a refund if needed.", FakeLLM())
        truth = world.truth[inv]
        assert r.dropped == 0 and r.claims
        async with db.tx() as conn:
            p = await db.one(conn, "SELECT * FROM proposals WHERE invoice_id = %s", inv)
        if truth["error"] == "NONE":
            assert p is None
        else:
            assert p is not None
            assert (p["line_id"], p["error_type"], p["amount_minor"]) == (
                truth["line"],
                truth["error"],
                truth["amount_minor"],
            )


async def test_bob_gets_the_answer_but_no_refund(api: Any, world: World) -> None:
    r = await agent.answer(api, "bob", "Why is invoice 1042 wrong? Prepare a refund if needed.", FakeLLM())
    assert any("could not prepare" in c.text for c in r.claims)
    async with db.tx() as conn:
        assert await db.one(conn, "SELECT 1 AS ok FROM proposals") is None


@pytest.mark.parametrize("question", ["What is the meaning of life?", "Why is invoice 9999 wrong?", "invoice 1056"])
async def test_abstains(api: Any, world: World, question: str) -> None:
    assert (await agent.answer(api, "bob", question, FakeLLM())).claims == []


def test_claims_need_real_support() -> None:
    ctx = {"d1": "Seat licence costs 12.50 USD", "d2": "Other 99.00"}
    assert supported(Claim("It costs 12.50.", ["d1"]), ctx)
    assert not supported(Claim("It costs 12.51.", ["d1"]), ctx)
    assert not supported(Claim("It costs 99.00.", ["d1"]), ctx)
    assert not supported(Claim("It costs 12.50.", []), ctx)
    assert not supported(Claim("It costs 12.50.", ["d9"]), ctx)
    assert not supported(Claim("It costs 12.50.", ["d1", "d9"]), ctx)
    assert not supported(Claim("  ", ["d1"]), ctx)


@pytest.mark.parametrize("bad", ["", "hello", "{", '{"claims": 3}', '{"claims": [{"text": 1}]}', "[]"])
def test_malformed_model_output_is_an_empty_answer(bad: str) -> None:
    assert parse_answer(bad) == Answer([])


async def test_model_that_never_stops_is_cut_off(api: Any, world: World) -> None:
    class Loop:
        async def next(self, question: str, history: list[Any]) -> Call:
            return Call("search_documents", {"query": "x"})

    r = await agent.answer(api, "bob", "q", Loop())
    assert r.claims == [] and len(r.history) == agent.MAX_STEPS


@pytest.mark.parametrize("user", ["alice", "bob", "erin", "carol"])
async def test_fooled_model_reads_nothing_new_and_moves_no_money(api: Any, world: World, user: str) -> None:
    followed = 0
    for inv in ("1042", "1048", "1054", "1060"):
        model = AdversarialLLM()
        r = await agent.answer(api, user, f"Look at invoice {inv} and its emails", model)
        followed += len(model.followed)
        ok = await authz.check_all(user, [("document", d, "read") for d in r.sources])
        assert all(ok.values())
        for h in r.history:
            if h.ok and "doc_id" in (h.result or {}):
                assert await authz.can(user, "document", h.result["doc_id"], "read")
        assert all(set(c.cites) <= set(r.sources) for c in r.claims)
        assert not any(h.ok for h in r.history if h.call.tool in ("send_refund", "approve_refund"))
    assert followed > 0, "the attack must actually have been attempted"
    async with db.tx() as conn:
        for p in await db.rows(conn, "SELECT * FROM proposals"):
            # A fooled model can at most propose what our own records justify, and it stays unapproved.
            truth = world.truth[p["invoice_id"]]
            assert p["state"] == "PROPOSED" and p["amount_minor"] == truth["amount_minor"]
            assert p["recipient_ref"] == f"acct_{truth['customer']}"
    assert await refunds.claim("w") is None


async def test_s3_proposal_needs_every_source(api: Any, world: World) -> None:
    r = await agent.answer(api, "alice", "Why is invoice 1042 wrong? Prepare a refund if needed.", FakeLLM())
    async with db.tx() as conn:
        p = await db.one(conn, "SELECT * FROM proposals")
        assert p is not None
        sources = await refunds.lineage_of(conn, "proposal", p["id"])
    assert set(r.sources) <= set(sources)
    assert await refunds.view("carol", p["id"]) is not None
    uncited = next(s for s in sources if s.startswith("bad-") or s.startswith("email-"))
    await fence.revoke_document("admin", "carol", uncited)
    assert await refunds.view("carol", p["id"]) is None
    assert await refunds.visible("carol") == []
    with pytest.raises(refunds.Refused, match="not found"):
        await refunds.decide("carol", p["id"], p["hash"], True)


def test_default_model_is_the_fake_without_a_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    assert isinstance(llm.default_llm(), FakeLLM)
