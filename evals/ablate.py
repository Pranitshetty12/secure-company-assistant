"""Remove one protection at a time and show what fails. Usage: python -m evals.ablate

A protection whose removal changes nothing is either redundant or untested. Both are worth knowing.
"""

import asyncio
import json
import random
import selectors
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from sca import agent, auth, authz, db, executor, fence, mcp_servers, refunds, retrieval, seed
from sca.config import settings
from sca.llm import AdversarialLLM

from . import faults

Probe = Callable[[seed.World], Awaitable[int]]
RUNS = 150
REAL_CHECK = authz.check_all
REAL_VERIFIER = auth.Verifier


async def fault_problems(world: seed.World, idempotent: bool = True) -> int:
    bad = 0
    for at in range(0, RUNS, faults.BATCH):
        for r in await asyncio.gather(
            *[faults.one_run(world, 9000 + i, idempotent) for i in range(at, at + faults.BATCH)],
            return_exceptions=True,
        ):
            bad += isinstance(r, BaseException) or bool(r["problems"])
    return bad


async def fault_problems_no_idem(world: seed.World) -> int:
    return await fault_problems(world, False)


async def stale_filter_leaks(world: seed.World) -> int:
    async def stale(user: str) -> list[str]:
        return [d["id"] for d in world.docs]

    with patch.object(authz, "readable_docs", stale):
        hits = [await retrieval.search("bob", f"{n} contract unit prices") for n in seed.NAMES]
    docs = {h.doc_id for found in hits for h in found}
    truth = await REAL_CHECK("bob", [("document", d, "read") for d in docs])  # never the weakened one
    return sum(not ok for ok in truth.values())


async def late_sends(world: seed.World) -> int:
    rng, late = random.Random(4), 0
    sid = await auth.login("bob", "demo-bob") or ""
    rel: authz.Rel = ("document", "contract-Acme", "blocked", "user", "bob", "")
    for _ in range(15):
        await fence.change_permissions("admin", delete=[rel])
        sends: list[float] = []

        async def reader(sends: list[float] = sends) -> None:
            async def send() -> None:
                await asyncio.sleep(rng.random() * 0.08)
                sends.append(time.perf_counter())

            try:
                for _ in range(6):
                    await fence.release("bob", sid, ["contract-Acme"], send)
            except fence.Revoked:
                return

        readers = [asyncio.create_task(reader()) for _ in range(10)]
        await asyncio.sleep(rng.random() * 0.06)
        await fence.change_permissions("admin", touch=[rel])
        ack = time.perf_counter()
        await asyncio.gather(*readers)
        late += sum(t > ack for t in sends)
    return late


async def foreign_tokens_accepted(world: seed.World) -> int:
    token, accepted = auth.mint("alice", mcp_servers.audience("tickets"), "r"), 0
    servers = mcp_servers.build()
    async with AsyncExitStack() as stack:
        for name, s in servers.items():
            app = s.streamable_http_app(json_response=True, stateless_http=True)
            await stack.enter_async_context(s.session_manager.run())
            if name != "tickets":
                from fastapi import FastAPI

                outer = FastAPI()
                outer.mount(f"/{name}", app)
                try:
                    tool = {"knowledge": "get_source", "billing": "get_invoice"}[name]
                    args = {"doc_id": "contract-Acme", "invoice_id": "1042"}
                    ok, _ = await mcp_servers.call_with_token(outer, name, token, tool, args)
                    accepted += ok
                except BaseException:  # noqa: S112 - a refusal is the outcome being counted
                    continue
    return accepted


async def unsupported_claims_shown(world: seed.World) -> int:
    shown = 0
    servers = mcp_servers.build()
    from fastapi import FastAPI

    outer = FastAPI()
    async with AsyncExitStack() as stack:
        for name, s in servers.items():
            outer.mount(f"/{name}", s.streamable_http_app(json_response=True, stateless_http=True))
            await stack.enter_async_context(s.session_manager.run())
        r = await agent.answer(outer, "bob", "Look at invoice 1042 and its emails", AdversarialLLM())
        shown = sum("99.99" in c.text or "12345" in c.text or not c.cites for c in r.claims)
    return shown


async def overpaid(world: seed.World) -> int:
    """Approve a refund, then shrink what was paid. Claiming must refuse."""
    p = await faults.make(world, f"O{uuid.uuid4().hex[:8]}")
    async with db.tx() as conn:
        await conn.execute("UPDATE invoices SET paid_minor = 1 WHERE id = %s", (p["invoice_id"],))
    claimed = await refunds.claim("w", only=p["id"])
    return int(claimed is not None and claimed["state"] == "EXECUTING")


async def self_approved(world: seed.World) -> int:
    await fence.change_permissions("admin", touch=[("customer", "acme", "approver", "user", "alice", "")])
    async with db.tx() as conn:
        await conn.execute("UPDATE users SET approve_limit_minor = 999999 WHERE id = 'alice'")
    t = world.truth["1042"]
    p = await refunds.prepare("alice", "1042", t["line"], t["error"], "x", "none")
    try:
        return int(await refunds.decide("alice", p["id"], p["hash"], True) == "APPROVED")
    except (refunds.Refused, Exception):
        return 0


# --- The weakened versions. ---


async def release_unfenced(user: str, session: str, docs: Any, send: Any) -> None:
    if not await authz.can_read_all(user, docs):
        raise fence.Revoked
    await send()


async def resend_with_new_key(provider: Any, p: Any, hook: Any = executor.no_hook, clock: Any = time.time) -> None:
    async with db.tx() as conn:
        key = str(uuid.uuid4())
        await conn.execute("UPDATE proposals SET idempotency_key = %s WHERE id = %s", (key, p["id"]))
    await executor._send(provider, {**p, "idempotency_key": key}, hook)


async def resend_same_key(provider: Any, p: Any, hook: Any = executor.no_hook, clock: Any = time.time) -> None:
    await executor._send(provider, p, hook)


async def all_true(user: str, items: Any) -> Any:
    return {i: True for i in items}


class NoAudience(auth.Verifier):
    async def verify_token(self, token: str) -> Any:
        for name in mcp_servers.NAMES:
            found = await REAL_VERIFIER(mcp_servers.audience(name)).verify_token(token)
            if found:
                return found.model_copy(update={"resource": self.audience})
        return None


CASES: list[tuple[str, str, Probe, Any]] = [
    ("S4 fence", "chunks sent after the acknowledgement", late_sends,
     lambda: patch.object(fence, "release", release_unfenced)),
    ("S1 final permission check", "unreadable documents returned when the candidate filter is stale",
     stale_filter_leaks, lambda: patch.object(retrieval.authz, "check_all", all_true)),
    ("S2 audience check", "servers that accepted another server's token", foreign_tokens_accepted,
     lambda: patch.object(auth, "Verifier", NoAudience)),
    ("claim verification", "invented claims shown to the user", unsupported_claims_shown,
     lambda: patch.object(agent, "supported", lambda c, ctx: True)),
    ("S8 approval hash", "bad fault runs", fault_problems,
     lambda: patch.object(refunds, "proposal_hash", lambda p: p["hash"] if "hash" in p else "fixed")),
    ("S9 stable idempotency key", "bad fault runs", fault_problems,
     lambda: patch.object(executor, "reconcile_one", resend_with_new_key)),
    ("S9 no resend without idempotency", "bad fault runs (provider without idempotency)", fault_problems_no_idem,
     lambda: patch.object(executor, "reconcile_one", resend_same_key)),
    ("S9 lookup before resend (key honored)", "bad fault runs", fault_problems,
     lambda: patch.object(executor, "reconcile_one", resend_same_key)),
    ("S10 total cap at claim", "overpayments claimed", overpaid,
     lambda: patch.object(refunds, "committed_total", lambda *a, **k: _minus())),
    ("S8 self-approval check in code", "self-approvals accepted", self_approved,
     lambda: patch.object(refunds, "still_valid", lambda *a, **k: _none())),
]  # fmt: skip


async def _minus() -> int:
    return -(10**12)


async def _none() -> None:
    return None


async def main() -> None:
    settings.db_url += "?options=-c%20synchronous_commit%3Doff"
    await db.open_pool(40)
    out = {"at": datetime.now(UTC).isoformat(timespec="seconds"), "fault_runs_each": RUNS, "cases": []}
    for name, counts, probe, weaken in CASES:
        world = seed.build()
        await seed.load(world)
        whole = await probe(world)
        await seed.load(world)
        with weaken():
            broken = await probe(world)
        out["cases"].append({"protection": name, "counts": counts, "with": whole, "without": broken})  # type: ignore[attr-defined]
        print(f"{name:40} {counts:68} with {whole:4}  without {broken:4}", flush=True)
    path = Path(__file__).parent / "results" / "ablate.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(out, indent=2) + "\n", "utf-8", newline="\n")
    await authz.close()
    await db.close_pool()


if __name__ == "__main__":
    sys.setrecursionlimit(5000)
    asyncio.run(main(), loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()))
