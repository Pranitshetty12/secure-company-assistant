"""Sessions for people, short-lived audience-bound tokens for MCP calls (S2)."""

import asyncio
import hashlib
import secrets
import time
import uuid
from typing import Any

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from cryptography.hazmat.primitives.asymmetric import ec
from mcp.server.auth.provider import AccessToken

from . import audit
from .config import settings
from .db import one, tx

_hasher = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1)
# Generated per process: nothing to store or leak. Restarting invalidates tokens, which live 60 s anyway.
_key = ec.generate_private_key(ec.SECP256R1())
_DUMMY = _hasher.hash("no such user")
TOKEN_TTL_S = 60
MAX_FAILURES, WINDOW_S = 10, 900.0  # per account
_hashing = asyncio.Semaphore(4)  # each check uses 19 MB


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def session_key(sid: str) -> str:
    """What the database stores. The cookie value itself is never written down."""
    return hashlib.sha256(sid.encode()).hexdigest()


async def _check(stored: str, password: str) -> bool:
    async with _hashing:
        try:
            return await asyncio.to_thread(_hasher.verify, stored, password)
        except (VerificationError, InvalidHashError):
            return False


async def _reserve(user_id: str, who: str) -> dict[str, Any] | None:
    """Count this attempt before checking it, so parallel guesses cannot pass the limit. None means refused."""
    async with tx() as conn:
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (who,))
        await conn.execute(
            "DELETE FROM login_attempts WHERE who = %s AND at < now() - make_interval(secs => %s)", (who, WINDOW_S)
        )
        used = await one(conn, "SELECT count(*) AS n FROM login_attempts WHERE who = %s", who)
        if used is None or used["n"] >= MAX_FAILURES:
            await audit.record(conn, "anonymous", "login.limited", who=who)
            return None
        await conn.execute("INSERT INTO login_attempts(who) VALUES (%s)", (who,))
        return await one(conn, "SELECT * FROM users WHERE id = %s AND active", user_id) or {"pw_hash": _DUMMY}


async def login(user_id: str, password: str) -> str | None:
    who = audit.mac("login", user_id)[:32]  # traceable per account, without storing what was typed
    user = await _reserve(user_id, who)
    if user is None:
        return None
    # No connection is held here: hashing is slow on purpose.
    ok = await _check(user["pw_hash"], password) and "id" in user
    async with tx() as conn:
        # The account may have changed while the password was being checked.
        same = ok and await one(
            conn,
            "SELECT 1 AS ok FROM users WHERE id = %s AND active AND pw_hash = %s FOR SHARE",
            user["id"],
            user["pw_hash"],
        )
        if not same:
            await audit.record(conn, "anonymous", "login.failed", who=who)
            return None
        sid = secrets.token_urlsafe(32)
        await conn.execute("DELETE FROM login_attempts WHERE who = %s", (who,))
        await conn.execute(
            "INSERT INTO sessions VALUES (%s, %s, now() + interval '8 hours')", (session_key(sid), user["id"])
        )
        await audit.record(conn, user["id"], "login.ok")
        return sid


async def end_session(sid: str) -> None:
    async with tx() as conn:
        await conn.execute("DELETE FROM sessions WHERE id = %s", (session_key(sid),))


async def session_user(sid: str | None) -> dict[str, Any] | None:
    if not sid:
        return None
    async with tx() as conn:
        return await one(
            conn,
            "SELECT u.id, u.name, u.role, u.approve_limit_minor FROM sessions s "
            "JOIN users u ON u.id = s.user_id WHERE s.id = %s AND s.expires_at > now() AND u.active",
            session_key(sid),
        )


def mint(user_id: str, audience: str, run: str, ttl: int = TOKEN_TTL_S) -> str:
    now = int(time.time())
    claims = {
        "iss": settings.issuer,
        "sub": user_id,
        "aud": audience,
        "run": run,
        "iat": now,
        "exp": now + ttl,
        "jti": str(uuid.uuid4()),
        "client_id": "sca-orchestrator",
    }
    return jwt.encode(claims, _key, algorithm="ES256")


class Verifier:
    """One per MCP server. Rejects tokens minted for any other server."""

    def __init__(self, audience: str) -> None:
        self.audience = audience

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            c = jwt.decode(
                token,
                _key.public_key(),
                algorithms=["ES256"],
                audience=self.audience,
                issuer=settings.issuer,
                options={"require": ["exp", "aud", "sub", "iss"]},
            )
        except jwt.PyJWTError:
            return None
        async with tx() as conn:
            if await one(conn, "SELECT 1 AS ok FROM users WHERE id = %s AND active", c["sub"]) is None:
                return None
        return AccessToken(
            token=token,
            client_id=c["client_id"],
            scopes=[],
            expires_at=c["exp"],
            resource=self.audience,
            subject=c["sub"],
            claims={"iss": c["iss"], "run": c.get("run")},
        )
