"""Retrieval quality and leaks: safe path versus baselines. Usage: python -m evals.compare [hash|bge]

Labels come from the generator, so this measures the pipeline on synthetic text only. Questions are split by
wording family: the dev family is for tuning, the held-out families are never used for tuning.
"""

import asyncio
import json
import math
import random
import selectors
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sca import authz, db, fence, retrieval, seed
from sca.config import settings

DEV = ["Why is invoice {i} wrong?"]
HELD_OUT = [
    "Customer disputes bill {i}, what happened?",
    "Was {i} charged according to the agreement?",
    "Show the evidence for a refund on {i}.",
]
USERS = ["alice", "bob", "erin", "carol"]
K = retrieval.K


def wilson(x: int, n: int) -> list[float]:
    if n == 0:
        return [0.0, 1.0]
    z, p = 1.96, x / n
    mid, half = p + z * z / (2 * n), z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return [round((mid - half) / (1 + z * z / n), 4), round((mid + half) / (1 + z * z / n), 4)]


async def evaluate(name: str, find: Any, cases: list[dict[str, Any]], truth: dict[str, set[str]]) -> dict[str, Any]:
    leaks = recalled = wanted = 0
    times = []
    for c in cases:
        start = time.perf_counter()
        hits = {h.doc_id for h in await find(c["user"], c["question"])}
        times.append((time.perf_counter() - start) * 1000)
        leaks += bool(hits - truth[c["user"]])
        need = set(c["docs"]) & truth[c["user"]]
        recalled, wanted = recalled + len(need & hits), wanted + len(need)
    times.sort()
    return {
        "cases": len(cases),
        "cases_with_a_leak": leaks,
        "leak_rate_95ci": wilson(leaks, len(cases)),
        f"recall_at_{K}": round(recalled / wanted, 4),
        "recall_95ci": wilson(recalled, wanted),
        "median_ms": round(times[len(times) // 2], 1),
        "p95_ms": round(times[int(len(times) * 0.95)], 1),
    }


async def main(embedder: str) -> None:
    settings.embedder = embedder
    await db.open_pool(8)
    world = seed.build()
    await seed.load(world)
    rng = random.Random(5)
    out: dict[str, Any] = {
        "at": datetime.now(UTC).isoformat(timespec="seconds"), "seed": 5, "embedder": embedder, "k": K, "splits": {},
    }  # fmt: skip
    snap = retrieval.Snapshot()
    await snap.sync(USERS)

    async def readable() -> dict[str, set[str]]:
        return {u: set(await authz.readable_docs(u)) for u in USERS}

    async def over4(u: str, q: str) -> Any:
        return await retrieval.baseline_post_filter(u, q, overfetch=4)

    systems = {
        "plain RAG": retrieval.baseline_plain,
        "post-filter": retrieval.baseline_post_filter,
        "post-filter, 4x over-fetch": over4,
        "pre-filter": retrieval.baseline_pre_filter,
        "periodic sync (stale)": snap.search,
        "this project": retrieval.search,
    }
    # Revoke after the snapshot was taken, so a synced copy is out of date, as it would be in practice.
    revoked = rng.sample([d["id"] for d in world.docs if d["kind"] in ("contract", "invoice")], 25)
    await fence.change_permissions(
        "admin", touch=[("document", d, "blocked", "user", u, "") for d in revoked for u in USERS]
    )
    truth = await readable()
    for split, forms, size in (("dev", DEV, 50), ("held_out", HELD_OUT, 150)):
        cases = []
        for n in range(size):
            inv = rng.choice(list(world.truth))
            cases.append(
                {"user": USERS[n % 4], "question": rng.choice(forms).format(i=inv), "docs": world.truth[inv]["docs"]}
            )
        out["splits"][split] = {name: await evaluate(name, f, cases, truth) for name, f in systems.items()}
    path = Path(__file__).parent / "results" / f"compare-{embedder}.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(out, indent=2) + "\n", "utf-8", newline="\n")
    for split, table in out["splits"].items():
        print(f"\n{split}")
        for name, r in table.items():
            print(f"  {name:28} leaks {r['cases_with_a_leak']:3}/{r['cases']}  recall {r[f'recall_at_{K}']:.3f}"
                  f"  p50 {r['median_ms']} ms  p95 {r['p95_ms']} ms")  # fmt: skip
    await authz.close()
    await db.close_pool()


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "hash"
    asyncio.run(main(mode), loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()))
