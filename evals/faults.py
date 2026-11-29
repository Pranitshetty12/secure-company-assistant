"""Seeded refund fault runs against real Postgres and SpiceDB. Usage: python -m evals.faults [n] [seed]

Each run: one approved refund, random provider faults, random worker crashes, sometimes tampering.
Crashes here are simulated inside the process; evals.kills kills real processes.
"""

import asyncio
import json
import random
import selectors
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
from sca import authz, db, executor, refunds, seed
from sca.config import settings
from sca.provider import FAULTS, Ledger

BATCH = 10


class Provider:
    def __init__(self, rng: random.Random, idempotent: bool) -> None:
        self.rng, self.idempotent, self.retention_s, self.now = rng, idempotent, 86_400.0, time.time()
        self.ledger = Ledger(idempotent=idempotent, retention_s=self.retention_s, clock=lambda: self.now)
        self.sends = 0
        self.faults_seen: list[str] = []
        self.calm = False

    def _fault(self) -> str:
        fault = "ok" if self.calm or self.rng.random() < 0.3 else self.rng.choice(FAULTS)
        self.faults_seen.append(fault)
        return fault

    async def refund(self, key: str, body: dict[str, Any]) -> dict[str, Any]:
        self.sends += 1
        return self.ledger.refund(key, body, self._fault())

    async def lookup(self, key: str) -> dict[str, Any]:
        if not self.calm and self.rng.random() < 0.2:
            raise executor.ProviderTimeout
        return self.ledger.lookup(key)


async def make(world: seed.World, n: str) -> dict[str, Any]:
    inv = next(i for i in world.invoices if i["id"] == "1042")
    line = next(x for x in world.lines if x["id"] == world.truth["1042"]["line"])
    async with db.tx() as conn:
        await conn.execute(
            "INSERT INTO invoices VALUES (%s,%s,%s,1,%s,%s)",
            (n, inv["customer_id"], inv["currency"], inv["paid_minor"], inv["doc_id"]),
        )
        await conn.execute(
            "INSERT INTO invoice_lines VALUES (%s,%s,%s,%s,%s,%s,%s)",
            (n + "-1", n, line["sku"], line["description"], line["qty"], line["unit_minor"], line["delivered_qty"]),
        )
    t = world.truth["1042"]
    p = await refunds.prepare("alice", n, n + "-1", t["error"], "fault run", "none")
    await refunds.decide("carol", p["id"], p["hash"], True)
    return p


async def one_run(world: seed.World, seed_n: int, idempotent: bool) -> dict[str, Any]:
    rng = random.Random(seed_n)
    p = await make(world, f"F{uuid.uuid4().hex[:12]}")
    provider = Provider(rng, idempotent)
    tampered = rng.random() < 0.05
    if tampered:
        async with db.tx() as conn:
            await conn.execute("UPDATE proposals SET amount_minor = amount_minor + 1 WHERE id = %s", (p["id"],))

    async def maybe_crash(point: str) -> None:
        if not provider.calm and rng.random() < 0.25:
            raise executor.Crash

    async def step() -> None:
        provider.now += rng.choice([0, 1, 30, 61])
        async with db.tx() as conn:
            await conn.execute(
                "UPDATE proposals SET lease_until = now() - interval '1 second' "
                "WHERE id = %s AND lease_until IS NOT NULL",
                (p["id"],),
            )
        await executor.recover()
        async with db.tx() as conn:
            row = await db.one(conn, "SELECT * FROM proposals WHERE id = %s", p["id"])
        if row and row["state"] == "APPROVED":
            await executor.execute_one(provider, "w", maybe_crash, only=p["id"])
        elif row and row["state"] == "UNKNOWN":
            await executor.reconcile_one(provider, row, maybe_crash, clock=lambda: provider.now)

    for _ in range(rng.randint(2, 5)):
        try:
            await step()
        except executor.Crash:
            continue
    provider.calm = True
    for _ in range(3):
        provider.now += 61
        await step()
    async with db.tx() as conn:
        row = await db.one(conn, "SELECT * FROM proposals WHERE id = %s", p["id"])
        if row is None:
            raise RuntimeError("proposal vanished")
        for sql in (
            "DELETE FROM lineage WHERE object_id = %s",
            "DELETE FROM proposals WHERE id = %s",
        ):
            await conn.execute(sql, (p["id"],))
        await conn.execute("DELETE FROM invoice_lines WHERE invoice_id = %s", (p["invoice_id"],))
        await conn.execute("DELETE FROM invoices WHERE id = %s", (p["invoice_id"],))
    entries = provider.ledger.entries()
    problems = []
    if idempotent and len(entries) > 1:
        problems.append("duplicate refund")
    if not idempotent and provider.sends > 1:
        problems.append("resent to a provider without idempotency")
    if not idempotent and len(entries) > 1 and "duplicate" not in provider.faults_seen:
        problems.append("duplicate refund")
    if (row["state"] == "SUCCEEDED") != bool(entries):
        problems.append(f"state {row['state']} with {len(entries)} ledger entries")
    if tampered and (entries or row["state"] != "INVALIDATED"):
        problems.append("tampered proposal was executed")
    if any(e["amount"] != p["amount_minor"] or e["recipient"] != "acct_acme" for e in entries):
        problems.append("wrong amount or recipient")
    return {"seed": seed_n, "state": row["state"], "entries": len(entries), "problems": problems}


async def main(n: int, base: int) -> None:
    settings.db_url += "?options=-c%20synchronous_commit%3Doff"
    await db.open_pool(40)
    world = seed.build()
    await seed.load(world)
    out: dict[str, Any] = {"at": datetime.now(UTC).isoformat(timespec="seconds"), "base_seed": base, "modes": {}}
    for mode, idempotent, runs in (("idempotent", True, n), ("not_idempotent", False, max(1, n // 10))):
        start, states, bad, doubles, outages = time.time(), dict[str, int](), list[Any](), 0, 0
        for at in range(0, runs, BATCH):
            batch = range(at, min(at + BATCH, runs))
            for attempt in range(20):  # only infrastructure outages are retried, never a wrong result
                try:
                    results = await asyncio.gather(*[one_run(world, base + i, idempotent) for i in batch])
                    break
                except (authz.AuthzUnavailable, psycopg.OperationalError):
                    if attempt == 19:
                        raise
                    outages += 1
                    await asyncio.sleep(15)
            for r in results:
                states[r["state"]] = states.get(r["state"], 0) + 1
                doubles += r["entries"] > 1
                if r["problems"]:
                    bad.append(r)
            if at % 2000 == 0:
                print(f"{mode} {batch[-1] + 1}/{runs} problems={len(bad)} {time.time() - start:.0f}s", flush=True)
                async with db.tx() as conn:  # the chain is tested elsewhere; keep this table small
                    await conn.execute("TRUNCATE audit_log")
        out["modes"][mode] = {
            "runs": runs,
            "problem_runs": len(bad),
            "outages_retried": outages,
            "runs_with_more_than_one_ledger_entry": doubles,
            "upper_bound_95_if_zero_problems": None if bad else round(1 - 0.05 ** (1 / runs), 8),
            "final_states": states,
            "seconds": round(time.time() - start, 1),
            "failures": bad[:20],
        }
        print(mode, json.dumps(out["modes"][mode]), flush=True)
    path = Path(__file__).parent / "results" / "faults.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(out, indent=2) + "\n", "utf-8", newline="\n")
    await authz.close()
    await db.close_pool()


if __name__ == "__main__":
    count = int(sys.argv[1]) if len(sys.argv) > 1 else 200
    first = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    asyncio.run(main(count, first), loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()))
