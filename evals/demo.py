"""End-to-end check against the running app: docker compose --profile app up (SCA_CHUNK_DELAY=1.5)."""

import asyncio
import json
import time

import httpx

API, PROVIDER, Q = (
    "http://127.0.0.1:8000",
    "http://127.0.0.1:8100",
    "Why is invoice 1042 wrong? Prepare a refund if needed.",
)


async def login(user: str) -> httpx.AsyncClient:
    c = httpx.AsyncClient(base_url=API, timeout=60)
    (await c.post("/api/login", json={"user": user, "password": f"demo-{user}"})).raise_for_status()
    return c


async def ask(c: httpx.AsyncClient, out: list[tuple[float, str, str]], question: str = Q) -> None:
    async with c.stream("POST", "/api/ask", json={"question": question}) as r:
        event = ""
        async for line in r.aiter_lines():
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                d = json.loads(line[6:])
                out.append((time.perf_counter(), event, d.get("text") or d.get("message") or ""))


async def main() -> None:
    alice, bob, admin, carol = [await login(u) for u in ("alice", "bob", "admin", "carol")]
    a: list[tuple[float, str, str]] = []
    b: list[tuple[float, str, str]] = []
    tasks = [asyncio.create_task(ask(alice, a)), asyncio.create_task(ask(bob, b))]
    for _ in range(600):
        if b:
            break
        await asyncio.sleep(0.05)
    r = await admin.post("/api/admin/access", json={"user": "bob", "doc_id": "contract-Acme", "blocked": True})
    ack = time.perf_counter()
    await asyncio.gather(*tasks)
    for who, seen in (("alice", a), ("bob", b)):
        print(f"\n{who}:")
        for at, event, text in seen:
            print(f"  {at - ack:+6.2f}s {event:8} {text}")
    print("\nrevoke acknowledged:", r.json(), "| bob claims after it:", sum(e == "claim" and t > ack for t, e, _ in b))
    for who, c in (("bob", bob), ("carol", carol)):
        print(f"{who} sees {len((await c.get('/api/proposals')).json())} proposal(s)")
    p = (await carol.get("/api/proposals")).json()[0]
    print(
        "self-approval:",
        (await alice.post(f"/api/proposals/{p['id']}/decide", json={"hash": p["hash"], "approve": True})).json(),
    )
    print(
        "wrong hash:   ",
        (await carol.post(f"/api/proposals/{p['id']}/decide", json={"hash": "0" * 64, "approve": True})).json(),
    )
    print(
        "carol approves",
        p["amount"],
        (await carol.post(f"/api/proposals/{p['id']}/decide", json={"hash": p["hash"], "approve": True})).json(),
    )
    last = ""
    for _ in range(60):
        now = (await carol.get("/api/proposals")).json()[0]
        if now["state"] != last:
            last = now["state"]
            print("  state:", last, now["note"] or "")
        if last in ("SUCCEEDED", "FAILED"):
            break
        await asyncio.sleep(0.5)
    async with httpx.AsyncClient() as c:
        print("provider ledger:", (await c.get(f"{PROVIDER}/ledger")).json())


asyncio.run(main())
