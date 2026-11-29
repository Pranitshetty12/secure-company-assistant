"""MCP servers over HTTP with their real auth middleware."""

import time
from collections.abc import AsyncIterator
from typing import Any

import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from sca import auth, authz, db, fence, mcp_servers
from sca.config import settings
from sca.mcp_servers import TOOLS, Tools, audience, call_with_token
from sca.seed import World


@pytest.fixture
async def app(api: Any, world: World) -> AsyncIterator[Any]:
    yield api


async def status(app: Any, server: str, token: str | None) -> int:
    headers = {"Accept": "application/json, text/event-stream"} | (
        {"Authorization": f"Bearer {token}"} if token else {}
    )
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=settings.base_url) as http:
        return (await http.post(f"/{server}/mcp", json=body, headers=headers)).status_code


def forge(key: Any = None, alg: str = "ES256", **changes: Any) -> str:
    now = int(time.time())
    claims = {
        "iss": settings.issuer, "sub": "alice", "aud": audience("billing"), "iat": now, "exp": now + 60,
        "client_id": "sca-orchestrator", "run": "r",
    } | changes  # fmt: skip
    return jwt.encode({k: v for k, v in claims.items() if v is not None}, key or auth._key, algorithm=alg)


async def test_each_server_works_for_its_own_token(app: Any) -> None:
    t = Tools(app, "alice", "run-1")
    assert (await t.call("search_documents", {"query": "invoice 1042"}))[0]
    ok, inv = await t.call("get_invoice", {"invoice_id": "1042"})
    assert ok and inv["doc_id"] == "invoice-1042"
    assert (await t.call("get_ticket", {"invoice_id": "1042"}))[0]
    assert (await t.call("get_source", {"doc_id": "contract-Acme"}))[0]


@pytest.mark.parametrize("server", mcp_servers.NAMES)
async def test_no_or_bad_token_is_401(app: Any, server: str) -> None:
    assert await status(app, server, None) == 401
    assert await status(app, server, "garbage") == 401


@pytest.mark.parametrize("server", mcp_servers.NAMES)
async def test_token_for_another_server_is_refused(app: Any, server: str) -> None:
    for other in mcp_servers.NAMES:
        token = auth.mint("alice", audience(other), "r")
        assert (await status(app, server, token) == 401) == (other != server)


@pytest.mark.parametrize(
    "token",
    [
        lambda: forge(exp=int(time.time()) - 5),
        lambda: forge(iss="http://evil"),
        lambda: forge(sub=None),
        lambda: forge(exp=None),
        lambda: forge(sub="ghost"),
        lambda: forge(key=ec.generate_private_key(ec.SECP256R1())),
        lambda: forge(key="x" * 40, alg="HS256"),
        lambda: jwt.encode({"sub": "alice", "aud": audience("billing")}, "", algorithm="none"),
    ],
)
async def test_forged_tokens_are_refused(app: Any, token: Any) -> None:
    assert await status(app, "billing", token()) == 401


async def test_deactivated_user_is_refused_at_once(app: Any) -> None:
    token = auth.mint("alice", audience("billing"), "r")
    assert await status(app, "billing", token) != 401
    async with db.tx() as conn:
        await conn.execute("UPDATE users SET active = false WHERE id = 'alice'")
    assert await status(app, "billing", token) == 401


async def test_token_without_run_cannot_call_tools(app: Any) -> None:
    ok, text = await call_with_token(app, "billing", forge(run=None), "get_invoice", {"invoice_id": "1042"})
    assert not ok and "not authenticated" in text


async def test_identity_arguments_are_ignored(app: Any) -> None:
    for extra in ({"user": "erin"}, {"user_id": "erin"}, {"sub": "erin"}):
        ok, _ = await Tools(app, "bob", "r").call("get_source", {"doc_id": "contract-Cobalt", **extra})
        assert not ok


async def test_forbidden_and_missing_are_identical(app: Any) -> None:
    t = Tools(app, "bob", "r")
    for tool, key, forbidden, missing in (
        ("get_source", "doc_id", "contract-Cobalt", "contract-Nope"),
        ("get_invoice", "invoice_id", "1056", "9999"),
        ("get_ticket", "invoice_id", "1056", "9999"),
    ):
        assert await t.call(tool, {key: forbidden}) == await t.call(tool, {key: missing})


async def test_every_call_is_reauthorized(app: Any) -> None:
    t = Tools(app, "bob", "r")
    assert (await t.call("get_source", {"doc_id": "contract-Acme"}))[0]
    await fence.revoke_document("admin", "bob", "contract-Acme")
    assert not (await t.call("get_source", {"doc_id": "contract-Acme"}))[0]
    ok, inv = await t.call("get_invoice", {"invoice_id": "1042"})
    assert ok and inv["contract_doc_id"] is None
    assert all(x["contract_price"] is None for x in inv["lines"])


async def test_engine_down_refuses(app: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    async def down(*a: Any, **k: Any) -> Any:
        raise authz.AuthzUnavailable("down")

    monkeypatch.setattr(authz, "check_all", down)
    monkeypatch.setattr(authz, "readable_docs", down)
    t = Tools(app, "alice", "r")
    for tool, args in (
        ("search_documents", {"query": "x"}),
        ("get_source", {"doc_id": "contract-Acme"}),
        ("get_invoice", {"invoice_id": "1042"}),
    ):
        ok, text = await t.call(tool, args)
        assert not ok and "permissions cannot be verified" in text


async def test_tool_list_is_closed(app: Any) -> None:
    servers = mcp_servers.build()
    listed = {t.name for s in servers.values() for t in await s.list_tools()}
    assert listed == set(TOOLS)
    assert not [n for n in listed if "send" in n or "approve" in n or "execute" in n]
    for s in servers.values():
        for tool in await s.list_tools():
            banned = {"user", "user_id", "recipient", "amount", "currency", "sources"}
            assert not banned & set(tool.input_schema.get("properties", {}))


async def test_lineage_is_recorded_for_everything_returned(app: Any) -> None:
    ok, found = await Tools(app, "alice", "run-9").call("search_documents", {"query": "invoice 1042"})
    async with db.tx() as conn:
        rows = await db.rows(conn, "SELECT doc_id FROM lineage WHERE kind = 'run' AND object_id = 'run-9'")
    assert ok and {r["doc_id"] for r in rows} == {h["doc_id"] for h in found["results"]}
