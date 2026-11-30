"""Tests run against real Postgres and SpiceDB (docker compose up) and reset their contents."""

import asyncio
import os
import sys
from collections.abc import AsyncIterator
from typing import Any

import pytest

os.environ.setdefault("SCA_DEV", "1")  # before sca reads its settings

from sca import auth, authz, db, seed
from sca.api import create_app
from sca.llm import FakeLLM
from sca.seed import World


@pytest.fixture(scope="session")
def event_loop_policy() -> asyncio.AbstractEventLoopPolicy:
    if sys.platform == "win32":  # psycopg's async mode needs a selector loop
        return asyncio.WindowsSelectorEventLoopPolicy()
    return asyncio.DefaultEventLoopPolicy()


_hashes: dict[str, str] = {}
_real_hash = auth.hash_password


def _cached_hash(password: str) -> str:
    if password not in _hashes:
        _hashes[password] = _real_hash(password)
    return _hashes[password]


@pytest.fixture(scope="session", autouse=True)
async def stack() -> AsyncIterator[None]:
    auth.hash_password = _cached_hash
    await db.open_pool(60)
    yield
    await authz.close()
    await db.close_pool()


@pytest.fixture
async def world(stack: None) -> World:
    """Freshly loaded company data and permissions."""
    w = seed.build()
    await seed.load(w)
    return w


async def session_for(user: str) -> str:
    sid = await auth.login(user, f"demo-{user}")
    assert sid is not None
    return sid


@pytest.fixture(scope="session")
async def running_api(stack: None) -> AsyncIterator[Any]:
    app, up, stop = create_app(), asyncio.Event(), asyncio.Event()

    async def hold() -> None:  # task groups must be entered and left by the same task
        async with app.router.lifespan_context(app):
            up.set()
            await stop.wait()

    task = asyncio.create_task(hold())
    await up.wait()
    yield app
    stop.set()
    await task


@pytest.fixture
async def api(running_api: Any) -> AsyncIterator[Any]:
    running_api.state.llm = FakeLLM
    running_api.state.chunk_delay = 0
    yield running_api
    running_api.state.llm = FakeLLM
    running_api.state.chunk_delay = 0
