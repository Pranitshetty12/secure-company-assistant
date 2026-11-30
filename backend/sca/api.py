"""HTTP API. Streams answers one claim at a time, each passing the revocation fence."""

import asyncio
import json
import os
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from pathlib import Path
from typing import Any

from fastapi import Cookie, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import agent, audit, auth, authz, db, fence, mcp_servers, refunds, retrieval
from .config import settings
from .llm import default_llm
from .seed import money

COOKIE = "sca_session"
STOPPED = "Stopped: your access changed."


class Login(BaseModel):
    user: str = Field(max_length=64)
    password: str = Field(max_length=128)


class Ask(BaseModel):
    question: str = Field(min_length=1, max_length=2000)


class Decision(BaseModel):
    hash: str = Field(max_length=64)
    approve: bool


class Access(BaseModel):
    user: str = Field(max_length=64)
    doc_id: str = Field(max_length=100)
    blocked: bool


async def current(sca_session: str | None = Cookie(None)) -> dict[str, Any]:
    user = await auth.session_user(sca_session)
    if user is None:
        raise HTTPException(401, "sign in first")
    return {**user, "session": sca_session}


async def admin(user: dict[str, Any] = Depends(current)) -> dict[str, Any]:  # noqa: B008
    if user["role"] != "admin":
        raise HTTPException(403)
    return user


CSP = (
    "default-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; "
    "form-action 'self'; frame-ancestors 'none'"
)
HEADERS = {
    "content-security-policy": CSP,
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
}


class Guard:
    """Cross-site refusal and security headers.

    Plain ASGI on purpose. Starlette's BaseHTTPMiddleware puts a queue between a response and the server, so the
    fence would unlock before the chunk really reached the transport (S4). Test: test_fence_lock_is_held...
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path, api = scope["path"], scope["path"].startswith("/api/")

        async def guarded(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for k, v in HEADERS.items():
                    headers[k] = v
                if api:
                    headers["cache-control"] = "no-store"
                elif path.startswith("/assets/"):
                    headers["cache-control"] = "public, max-age=31536000, immutable"
                else:
                    headers["cache-control"] = "no-cache"
            await send(message)

        sent = Headers(scope=scope)
        origin = sent.get("origin")
        if api and scope["method"] not in ("GET", "HEAD"):
            if not sent.get("content-type", "").startswith("application/json") or (
                origin and origin != settings.base_url
            ):
                await JSONResponse({"detail": "Cross-site request refused"}, 403)(scope, receive, guarded)
                return
        await self.app(scope, receive, guarded)


class FencedStream(Response):
    """Server-sent events. Every chunk that depends on documents goes through fence.release."""

    def __init__(self, user: dict[str, Any], question: str, app: FastAPI) -> None:
        super().__init__()
        self.user, self.question, self.app = user, question, app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        headers = [
            (b"content-type", b"text/event-stream"),
            (b"cache-control", b"no-store"),
            (b"x-accel-buffering", b"no"),
        ]
        await send({"type": "http.response.start", "status": 200, "headers": headers})

        async def emit(event: str, data: dict[str, Any], last: bool = False) -> None:
            body = f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()
            await send({"type": "http.response.body", "body": body, "more_body": not last})

        user, session = self.user["id"], self.user["session"]
        try:
            result = await agent.answer(self.app, user, self.question, self.app.state.llm())
            claims = [{"text": c.text, "cites": c.cites} for c in result.claims]
            for claim in claims or [{"text": agent.DONT_KNOW, "cites": []}]:
                await fence.release(user, session, result.sources, lambda claim=claim: emit("claim", claim))  # type: ignore[misc]
                await asyncio.sleep(self.app.state.chunk_delay)
        except fence.Revoked:
            await emit("stopped", {"message": STOPPED}, last=True)
            return
        except fence.SlowClient:
            return
        except authz.AuthzUnavailable:
            await emit("stopped", {"message": "Stopped: permissions cannot be verified."}, last=True)
            return
        except Exception:
            await emit("stopped", {"message": "Something went wrong."}, last=True)
            raise
        await emit("done", {}, last=True)


def show(p: dict[str, Any]) -> dict[str, Any]:
    keys = ("id", "invoice_id", "line_id", "error_type", "currency", "recipient_ref", "requester", "approver",
            "reason", "state", "hash", "note", "sources")  # fmt: skip
    times = {k: p[k].isoformat() for k in ("created_at", "expires_at")}
    return {k: p[k] for k in keys} | times | {"amount": money(p["amount_minor"])}


def create_app() -> FastAPI:
    servers = mcp_servers.build()
    mounted = mcp_servers.http_apps(servers)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await db.open_pool()
        async with AsyncExitStack() as stack:
            for s in servers.values():
                await stack.enter_async_context(s.session_manager.run())
            repair = asyncio.create_task(fence.reconcile_forever())
            try:
                yield
            finally:
                repair.cancel()
                with suppress(asyncio.CancelledError):
                    await repair

    app = FastAPI(title="Secure Company Assistant", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.llm = default_llm
    app.state.chunk_delay = float(os.environ.get("SCA_CHUNK_DELAY", "0"))

    app.add_middleware(Guard)

    @app.exception_handler(authz.AuthzUnavailable)
    async def closed(request: Request, exc: authz.AuthzUnavailable) -> JSONResponse:
        return JSONResponse({"detail": "permissions cannot be verified"}, 503)

    @app.exception_handler(refunds.Refused)
    async def refused(request: Request, exc: refunds.Refused) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, 404 if str(exc) == "not found" else 409)

    @app.post("/api/login")
    async def login(body: Login) -> Response:
        sid = await auth.login(body.user, body.password)
        if sid is None:
            raise HTTPException(401, "wrong user or password")
        r = JSONResponse({"user": body.user})
        r.set_cookie(COOKIE, sid, httponly=True, samesite="strict", secure=settings.base_url.startswith("https"))
        return r

    @app.post("/api/logout")
    async def logout(user: dict[str, Any] = Depends(current)) -> Response:  # noqa: B008
        await auth.end_session(user["session"])
        r = JSONResponse({})
        r.delete_cookie(COOKIE)
        return r

    @app.get("/api/me")
    async def me(user: dict[str, Any] = Depends(current)) -> dict[str, Any]:  # noqa: B008
        return {"id": user["id"], "name": user["name"], "role": user["role"]}

    @app.get("/api/config")
    async def config() -> dict[str, bool]:
        on = os.environ.get
        return {"demo": on("SCA_DEMO") == "1", "comparison": on("SCA_DEMO_BASELINE") == "1"}

    @app.get("/api/sources/{doc_id}")
    async def source(doc_id: str, user: dict[str, Any] = Depends(current)) -> dict[str, Any]:  # noqa: B008
        hit = await retrieval.get_source(user["id"], doc_id)
        if hit is None:
            raise HTTPException(404, "not found")
        return {"id": hit.doc_id, "kind": hit.kind, "title": hit.title, "text": hit.body}

    @app.post("/api/ask")
    async def ask(body: Ask, user: dict[str, Any] = Depends(current)) -> Response:  # noqa: B008
        return FencedStream(user, body.question, app)

    @app.get("/api/proposals")
    async def proposals(user: dict[str, Any] = Depends(current)) -> list[dict[str, Any]]:  # noqa: B008
        return [show(p) for p in await refunds.visible(user["id"])]

    @app.post("/api/proposals/{pid}/decide")
    async def decide(pid: str, body: Decision, user: dict[str, Any] = Depends(current)) -> dict[str, Any]:  # noqa: B008
        return {"state": await refunds.decide(user["id"], pid, body.hash, body.approve)}

    @app.post("/api/admin/access")
    async def access(body: Access, user: dict[str, Any] = Depends(admin)) -> dict[str, Any]:  # noqa: B008
        rel: authz.Rel = ("document", body.doc_id, "blocked", "user", body.user, "")
        change = {"touch": [rel]} if body.blocked else {"delete": [rel]}
        return {"epoch": await fence.change_permissions(user["id"], **change)}

    @app.get("/api/admin/directory")
    async def directory(user: dict[str, Any] = Depends(admin)) -> dict[str, Any]:  # noqa: B008
        """Ids only: being an administrator does not include reading documents."""
        async with db.tx() as conn:
            return {
                "people": await db.rows(
                    conn, "SELECT id, name FROM users WHERE active AND role <> 'admin' ORDER BY name"
                ),
                "documents": await db.rows(conn, "SELECT id, kind FROM documents ORDER BY kind, id"),
            }

    @app.get("/api/admin/audit")
    async def audit_log(
        before: int | None = None,
        limit: int = Query(50, ge=1, le=200),
        user: dict[str, Any] = Depends(admin),  # noqa: B008
    ) -> list[dict[str, Any]]:
        async with db.tx() as conn:
            return await db.rows(
                conn,
                "SELECT seq, at, actor, action, detail FROM audit_log "
                "WHERE %s::bigint IS NULL OR seq < %s ORDER BY seq DESC LIMIT %s",
                before,
                before,
                limit,
            )

    @app.get("/api/admin/audit/verify")
    async def verify(user: dict[str, Any] = Depends(admin)) -> dict[str, bool]:  # noqa: B008
        async with db.tx() as conn:
            return {"intact": await audit.verify(conn)}

    if os.environ.get("SCA_DEMO_BASELINE") == "1":  # leaks on purpose; off unless the demo asks for it

        @app.post("/api/demo/plain-rag")
        async def plain(body: Ask, user: dict[str, Any] = Depends(current)) -> dict[str, Any]:  # noqa: B008
            hits = await retrieval.baseline_plain(user["id"], body.question)
            bad = await retrieval.leaked(user["id"], hits)
            return {"hits": [{"doc_id": h.doc_id, "text": h.body, "leaked": h.doc_id in bad} for h in hits]}

    for name, sub in mounted.items():
        app.mount(f"/{name}", sub)
    dist = Path(os.environ.get("SCA_FRONTEND", "../frontend/dist"))
    if dist.is_dir():
        app.mount("/", StaticFiles(directory=dist, html=True))
    return app
