from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool

from .config import settings

Conn = AsyncConnection[DictRow]
_pool: AsyncConnectionPool[Conn] | None = None


async def open_pool(max_size: int = 20) -> None:
    global _pool
    settings.require_secrets()
    if _pool is None:
        pool: AsyncConnectionPool[Conn] = AsyncConnectionPool(
            settings.db_url, min_size=1, max_size=max_size, open=False, kwargs={"row_factory": dict_row}
        )
        await pool.open(wait=True)
        _pool = pool


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


@asynccontextmanager
async def tx() -> AsyncIterator[Conn]:
    """One connection, one transaction. Commits on normal exit, rolls back on error."""
    if _pool is None:
        raise RuntimeError("database pool is not open")
    async with _pool.connection() as conn:
        yield conn


async def one(conn: Conn, sql: str, *args: Any) -> dict[str, Any] | None:
    return await (await conn.execute(sql, args)).fetchone()


async def rows(conn: Conn, sql: str, *args: Any) -> list[dict[str, Any]]:
    return await (await conn.execute(sql, args)).fetchall()


async def create_schema() -> None:
    async with tx() as conn:
        await conn.execute(Path(__file__).with_name("schema.sql").read_text("utf-8"))
