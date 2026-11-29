"""Kill real executor processes while they refund. Usage: python -m evals.kills [cycles]

Each cycle approves 5 refunds, starts an executor process and kills it at a random moment, sometimes exactly at
a dangerous point. Then a healthy executor finishes. The provider is a separate process with a ledger on disk.
"""

import asyncio
import json
import os
import random
import selectors
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from sca import authz, db, seed

from . import faults

PER_CYCLE = 5
BACKEND = Path(__file__).parent.parent / "backend"


def spawn(module: str, **env: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(  # noqa: S603 - fixed arguments
        [sys.executable, "-m", module],
        cwd=BACKEND,
        env={**os.environ, **env},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


async def states(ids: list[str]) -> list[str]:
    async with db.tx() as conn:
        return [r["state"] for r in await db.rows(conn, "SELECT state FROM proposals WHERE id = ANY(%s)", ids)]


async def main(cycles: int) -> None:
    rng = random.Random(21)
    await db.open_pool(8)
    world = seed.build()
    await seed.load(world)
    ledger_file = Path(tempfile.mkdtemp()) / "ledger.db"
    provider = spawn("sca.provider", SCA_LEDGER=str(ledger_file))
    killed_at: dict[str, int] = {}
    problems: list[str] = []
    total = 0
    start = time.time()
    try:
        async with httpx.AsyncClient(base_url="http://127.0.0.1:8100", timeout=10) as http:
            for _ in range(60):
                try:
                    await http.get("/")
                    break
                except httpx.HTTPError:
                    await asyncio.sleep(0.5)
            for c in range(cycles):
                made = [await faults.make(world, f"K{uuid.uuid4().hex[:10]}") for _ in range(PER_CYCLE)]
                ids = [p["id"] for p in made]
                point = rng.choice(["after_claim", "before_send", "after_send", "random"])
                worker = spawn("sca.executor", SCA_LEASE_S="2", SCA_CRASH_AT="" if point == "random" else point)
                if point == "random":
                    for _ in range(100):  # wait until it starts working, then kill within its busy window
                        if "EXECUTING" in (s := await states(ids)) or "SUCCEEDED" in s:
                            break
                        await asyncio.sleep(0.02)
                    await asyncio.sleep(rng.random() * 0.15)
                    worker.kill()
                worker.wait(30)
                killed_at[point] = killed_at.get(point, 0) + 1
                healthy = spawn("sca.executor", SCA_LEASE_S="2")
                for _ in range(80):
                    if all(s == "SUCCEEDED" for s in await states(ids)):
                        break
                    await asyncio.sleep(0.25)
                healthy.kill()
                healthy.wait(10)
                ledger = (await http.get("/ledger")).json()
                total += len(ids)
                for p, s in zip(made, await states(ids), strict=True):
                    entries = [e for e in ledger if e["invoice"] == p["invoice_id"]]
                    if len(entries) != 1 or s != "SUCCEEDED" or entries[0]["amount"] != p["amount_minor"]:
                        problems.append(f"cycle {c} {point}: state {s}, {len(entries)} ledger entries")
                print(f"cycle {c + 1}/{cycles} killed {point}, problems {len(problems)}", flush=True)
    finally:
        provider.kill()
    out: dict[str, Any] = {
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "seed": 21,
        "process_kills": cycles,
        "refunds": total,
        "killed_at": killed_at,
        "problems": problems,
        "upper_bound_95_per_kill_if_zero": None if problems else round(1 - 0.05 ** (1 / cycles), 4),
        "seconds": round(time.time() - start, 1),
    }
    path = Path(__file__).parent / "results" / "kills.json"
    path.write_text(json.dumps(out, indent=2) + "\n", "utf-8", newline="\n")
    print(json.dumps(out))
    await authz.close()
    await db.close_pool()


if __name__ == "__main__":
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 20
    asyncio.run(main(n), loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()))
