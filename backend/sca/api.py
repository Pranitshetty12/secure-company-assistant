"""HTTP API. Streams answers one claim at a time, each passing the revocation fence."""

import asyncio
import json
import os
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Cookie, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.types import Receive, Scope, Send

from . import agent, auth, authz, db, fence, mcp_servers, refunds, retrieval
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
    return {k: p[k] for k in keys} | {"amount": money(p["amount_minor"])}


def create_app() -> FastAPI:
    servers = mcp_servers.build()
    mounted = mcp_servers.http_apps(servers)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await db.open_pool()
        async with AsyncExitStack() as stack:
            for s in servers.values():
                await stack.enter_async_context(s.session_manager.run())
            yield

    app = FastAPI(title="Secure Company Assistant", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.llm = default_llm
    app.state.chunk_delay = float(os.environ.get("SCA_CHUNK_DELAY", "0"))

    @app.middleware("http")
    async def same_origin(request: Request, call_next: Any) -> Any:
        origin = request.headers.get("origin")
        if request.method != "GET" and request.url.path.startswith("/api/"):
            json_body = request.headers.get("content-type", "").startswith("application/json")
            if not json_body or (origin and origin != settings.base_url):
                return JSONResponse({"detail": "cross-site request refused"}, 403)
        return await call_next(request)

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
        async with db.tx() as conn:
            await conn.execute("DELETE FROM sessions WHERE id = %s", (user["session"],))
        r = JSONResponse({})
        r.delete_cookie(COOKIE)
        return r

    @app.get("/api/me")
    async def me(user: dict[str, Any] = Depends(current)) -> dict[str, Any]:  # noqa: B008
        return {"id": user["id"], "name": user["name"], "role": user["role"]}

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

    @app.get("/api/admin/audit")
    async def audit_log(user: dict[str, Any] = Depends(admin)) -> list[dict[str, Any]]:  # noqa: B008
        async with db.tx() as conn:
            return await db.rows(
                conn, "SELECT seq, at::text, actor, action, detail FROM audit_log ORDER BY seq DESC LIMIT 100"
            )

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
