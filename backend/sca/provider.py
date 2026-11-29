"""Fake payment provider with injectable faults. No real money. Run: python -m sca.provider"""

import json
import os
import random
import sqlite3
import time
from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, Header, HTTPException

FAULTS = ("ok", "timeout_before", "timeout_after", "late", "error_saved", "busy", "duplicate", "decline")


class ProviderTimeout(Exception):
    """No answer. The refund may or may not have happened."""


class ProviderError(Exception):
    """An answer that does not say whether the refund happened."""


class Ledger:
    """Behaviour modelled on documented idempotency rules: keys expire, parameters must match, errors are saved."""

    def __init__(
        self,
        path: str = ":memory:",
        idempotent: bool = True,
        retention_s: float = 86_400,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.idempotent, self.retention_s, self.clock = idempotent, retention_s, clock
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.executescript(
            "CREATE TABLE IF NOT EXISTS refunds (ref INTEGER PRIMARY KEY, key TEXT, invoice TEXT, recipient TEXT,"
            " amount INTEGER, currency TEXT);"
            "CREATE TABLE IF NOT EXISTS keys (key TEXT PRIMARY KEY, params TEXT, at REAL, status TEXT, ref INTEGER);"
            "CREATE TABLE IF NOT EXISTS pending (key TEXT, params TEXT, due REAL);"
        )

    def _apply(self, key: str, body: dict[str, Any]) -> int:
        cur = self.db.execute(
            "INSERT INTO refunds(key, invoice, recipient, amount, currency) VALUES (?,?,?,?,?)",
            (key, body["invoice"], body["recipient"], body["amount"], body["currency"]),
        )
        return int(cur.lastrowid or 0)

    def _save(self, key: str, body: dict[str, Any], status: str, ref: int | None) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO keys VALUES (?,?,?,?,?)",
            (key, json.dumps(body, sort_keys=True), self.clock(), status, ref),
        )

    def settle(self) -> None:
        """Apply work the provider accepted earlier but had not finished."""
        for key, params, due in self.db.execute("SELECT * FROM pending").fetchall():
            if due <= self.clock():
                self.db.execute("DELETE FROM pending WHERE key = ? AND due = ?", (key, due))
                body = dict(json.loads(params))
                self._save(key, body, "succeeded", self._apply(key, body))

    def refund(self, key: str, body: dict[str, Any], fault: str = "ok") -> dict[str, Any]:
        self.settle()
        if fault == "timeout_before":
            raise ProviderTimeout
        if self.idempotent:
            seen = self.db.execute("SELECT params, at, status, ref FROM keys WHERE key = ?", (key,)).fetchone()
            if seen and self.clock() - seen[1] <= self.retention_s:
                if seen[0] != json.dumps(body, sort_keys=True):
                    raise ProviderError("key reused with different parameters")
                if seen[2] in ("error", "processing"):
                    raise ProviderError(seen[2])
                return {"status": seen[2], "ref": seen[3]}
        if fault == "busy":
            raise ProviderError("conflict")
        if fault == "error_saved":
            self._save(key, body, "error", None)
            raise ProviderError("500")
        if fault == "decline":
            self._save(key, body, "declined", None)
            return {"status": "declined", "ref": None}
        if fault == "late":
            self._save(key, body, "processing", None)
            self.db.execute(
                "INSERT INTO pending VALUES (?,?,?)", (key, json.dumps(body, sort_keys=True), self.clock() + 60)
            )
            raise ProviderTimeout
        ref = self._apply(key, body)
        self._save(key, body, "succeeded", ref)
        if fault == "duplicate":  # the network delivered the same request twice
            self.refund(key, body)
        if fault == "timeout_after":
            raise ProviderTimeout
        return {"status": "succeeded", "ref": ref}

    def lookup(self, key: str) -> dict[str, Any]:
        """What the provider knows about a key. Reads the ledger, which outlives the key's retention."""
        self.settle()
        done = self.db.execute("SELECT ref FROM refunds WHERE key = ? ORDER BY ref LIMIT 1", (key,)).fetchone()
        if done:
            return {"status": "succeeded", "ref": done[0]}
        if self.db.execute("SELECT 1 FROM pending WHERE key = ?", (key,)).fetchone():
            return {"status": "processing", "ref": None}
        seen = self.db.execute("SELECT status FROM keys WHERE key = ?", (key,)).fetchone()
        return {"status": "declined" if seen and seen[0] == "declined" else "none", "ref": None}

    def entries(self) -> list[dict[str, Any]]:
        self.settle()
        cols = ["ref", "key", "invoice", "recipient", "amount", "currency"]
        return [dict(zip(cols, r, strict=True)) for r in self.db.execute("SELECT * FROM refunds ORDER BY ref")]


def create_app() -> FastAPI:
    app = FastAPI(title="Fake payment provider", docs_url=None, redoc_url=None)
    credential = os.environ.get("SCA_PROVIDER_KEY", "local-dev-only")
    ledger = Ledger(os.environ.get("SCA_LEDGER", ":memory:"), os.environ.get("SCA_IDEMPOTENT", "1") == "1")
    faults: list[str] = []

    def check(auth: str | None) -> None:
        if auth != f"Bearer {credential}":
            raise HTTPException(401)

    @app.get("/")
    def who() -> dict[str, Any]:
        return {"fake": True, "idempotent": ledger.idempotent, "retention_s": ledger.retention_s}

    @app.post("/refunds")
    async def refund(
        body: dict[str, Any], idempotency_key: str = Header(), authorization: str | None = Header(None)
    ) -> dict[str, Any]:
        check(authorization)
        try:
            return ledger.refund(idempotency_key, body, faults.pop(0) if faults else "ok")
        except (ProviderTimeout, ProviderError) as exc:
            raise HTTPException(504, "no definite answer") from exc

    @app.get("/refunds/{key}")
    async def lookup(key: str, authorization: str | None = Header(None)) -> dict[str, Any]:
        check(authorization)
        return ledger.lookup(key)

    @app.get("/ledger")
    async def entries() -> list[dict[str, Any]]:
        return ledger.entries()

    @app.post("/faults/{name}")
    async def add_fault(name: str, authorization: str | None = Header(None)) -> list[str]:
        check(authorization)
        if name not in FAULTS:
            raise HTTPException(404)
        faults.append(name)
        return faults

    return app


def random_fault(rng: random.Random) -> str:
    return rng.choice(FAULTS)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(create_app(), host=os.environ.get("SCA_HOST", "127.0.0.1"), port=8100)
