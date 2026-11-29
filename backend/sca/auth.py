"""Sessions for people, short-lived audience-bound tokens for MCP calls (S2)."""

import secrets
import time
import uuid
from typing import Any

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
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


def hash_password(password: str) -> str:
    return _hasher.hash(password)


async def login(user_id: str, password: str) -> str | None:
    async with tx() as conn:
        user = await one(conn, "SELECT * FROM users WHERE id = %s AND active", user_id)
        try:
            _hasher.verify(user["pw_hash"] if user else _DUMMY, password)
        except VerifyMismatchError:
            user = None
        if user is None:
            await audit.record(conn, "anonymous", "login.failed")
            return None
        sid = secrets.token_urlsafe(32)
        await conn.execute("INSERT INTO sessions VALUES (%s, %s, now() + interval '8 hours')", (sid, user["id"]))
        await audit.record(conn, user["id"], "login.ok")
        return sid


async def session_user(sid: str | None) -> dict[str, Any] | None:
    if not sid:
        return None
    async with tx() as conn:
        return await one(
            conn,
            "SELECT u.id, u.name, u.role, u.approve_limit_minor FROM sessions s "
            "JOIN users u ON u.id = s.user_id WHERE s.id = %s AND s.expires_at > now() AND u.active",
            sid,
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
