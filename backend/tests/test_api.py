"""HTTP surface: sessions, cross-site refusal, headers, and that the fence reaches the real transport."""

from typing import Any

import httpx
import pytest
from conftest import session_for
from sca import db, fence
from sca.config import settings
from sca.seed import World
from test_fence import Stream
from test_refunds import propose


def client(api: Any, sid: str | None = None) -> httpx.AsyncClient:
    cookies = {"sca_session": sid} if sid else {}
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url=settings.base_url, cookies=cookies)


async def test_fence_lock_is_held_when_the_server_gets_each_claim(api: Any, world: World) -> None:
    """Middleware must not buffer between the fence and the server's own send call (S4)."""
    held: list[bool] = []

    class Watching(Stream):
        async def on_send(self, message: dict[str, Any]) -> None:
            if b"event: claim" in message.get("body", b""):
                async with db.tx() as conn:
                    row = await db.one(
                        conn,
                        "SELECT count(*) AS n FROM pg_locks WHERE locktype = 'advisory' AND objid = %s "
                        "AND mode = 'ShareLock' AND granted",
                        fence.LOCK,
                    )
                held.append(bool(row and row["n"]))

    s = Watching(api, await session_for("bob"), "Why is invoice 1042 wrong?")
    await s.run()
    assert len(held) >= 3 and all(held)


@pytest.mark.parametrize(
    "path", ["/api/me", "/api/proposals", "/api/sources/contract-Acme", "/api/admin/audit", "/api/admin/directory"]
)
async def test_signed_out_is_401(api: Any, world: World, path: str) -> None:
    async with client(api) as c:
        assert (await c.get(path)).status_code == 401


@pytest.mark.parametrize("path", ["/api/admin/audit", "/api/admin/directory", "/api/admin/audit/verify"])
async def test_admin_pages_are_admin_only(api: Any, world: World, path: str) -> None:
    async with client(api, await session_for("alice")) as c:
        assert (await c.get(path)).status_code == 403
    async with client(api, await session_for("admin")) as c:
        assert (await c.get(path)).status_code == 200


async def test_cross_site_posts_are_refused(api: Any, world: World) -> None:
    async with client(api, await session_for("alice")) as c:
        body = {"question": "x"}
        assert (await c.post("/api/ask", json=body, headers={"Origin": "http://evil.test"})).status_code == 403
        assert (await c.post("/api/ask", content="question=x")).status_code == 403


async def test_security_headers(api: Any, world: World) -> None:
    async with client(api) as c:
        h = (await c.get("/api/config")).headers
    assert "default-src 'self'" in h["content-security-policy"]
    assert h["x-content-type-options"] == "nosniff" and h["x-frame-options"] == "DENY"
    assert h["cache-control"] == "no-store"


async def test_sources_are_checked_and_look_the_same_when_refused(api: Any, world: World) -> None:
    async with client(api, await session_for("bob")) as c:
        ok = await c.get("/api/sources/contract-Acme")
        assert ok.status_code == 200 and "Acme contract" in ok.json()["text"]
        refused, missing = await c.get("/api/sources/contract-Cobalt"), await c.get("/api/sources/contract-None")
        assert refused.status_code == missing.status_code == 404 and refused.json() == missing.json()
        await fence.revoke_document("admin", "bob", "contract-Acme")
        assert (await c.get("/api/sources/contract-Acme")).status_code == 404


async def test_directory_shows_ids_only(api: Any, world: World) -> None:
    async with client(api, await session_for("admin")) as c:
        d = (await c.get("/api/admin/directory")).json()
    assert {"id", "name"} == set(d["people"][0]) and {"id", "kind"} == set(d["documents"][0])


async def test_audit_pages_and_verifies(api: Any, world: World) -> None:
    for _ in range(3):
        await fence.revoke_document("admin", "bob", "contract-Acme")
    async with client(api, await session_for("admin")) as c:
        first = (await c.get("/api/admin/audit?limit=2")).json()
        older = (await c.get(f"/api/admin/audit?limit=2&before={first[-1]['seq']}")).json()
        assert len(first) == 2 and max(r["seq"] for r in older) < first[-1]["seq"]
        assert (await c.get("/api/admin/audit/verify")).json() == {"intact": True}


async def test_me_says_who_may_decide(api: Any, world: World) -> None:
    p = await propose(world)
    async with client(api, await session_for("carol")) as c:
        shown = (await c.get("/api/proposals")).json()[0]
        assert shown["id"] == p["id"] and shown["created_at"] and shown["expires_at"]
        bad = await c.post(f"/api/proposals/{p['id']}/decide", json={"hash": "0" * 64, "approve": True})
        assert bad.status_code == 409
        good = await c.post(f"/api/proposals/{p['id']}/decide", json={"hash": p["hash"], "approve": True})
        assert good.json() == {"state": "APPROVED"}
