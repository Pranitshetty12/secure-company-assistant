"""S4: once a revocation is acknowledged, no later dependent chunk reaches the transport."""

import asyncio
import json
import random
import time
from typing import Any

import pytest
from conftest import session_for
from sca import authz, db, fence
from sca.agent import DONT_KNOW
from sca.config import settings
from sca.llm import FakeLLM
from sca.seed import World

DOC = "contract-Acme"


class Stream:
    """Calls the app the way a server would, recording when each chunk was handed over."""

    def __init__(self, app: Any, sid: str, question: str) -> None:
        self.app, self.sid, self.question = app, sid, question
        self.events: list[tuple[float, str, dict[str, Any]]] = []
        self.started = asyncio.Event()

    async def run(self) -> None:
        body = json.dumps({"question": self.question}).encode()
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
            "path": "/api/ask", "raw_path": b"/api/ask", "query_string": b"", "root_path": "",
            "headers": [(b"content-type", b"application/json"), (b"cookie", f"sca_session={self.sid}".encode())],
            "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 8000),
        }  # fmt: skip
        sent = False

        async def receive() -> dict[str, Any]:
            nonlocal sent
            if sent:
                await asyncio.sleep(3600)
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message: dict[str, Any]) -> None:
            await self.on_send(message)
            if message["type"] == "http.response.body" and message.get("body"):
                at = time.perf_counter()
                name, data = message["body"].decode().strip().split("\n")
                self.events.append((at, name.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
                self.started.set()

        await self.app(scope, receive, send)

    async def on_send(self, message: dict[str, Any]) -> None:
        """Runs where the real server would receive the chunk."""

    def named(self, name: str) -> list[tuple[float, str, dict[str, Any]]]:
        return [e for e in self.events if e[1] == name]


async def test_full_answer_when_nothing_changes(api: Any, world: World) -> None:
    s = Stream(api, await session_for("bob"), "Why is invoice 1042 wrong?")
    await s.run()
    assert len(s.named("claim")) >= 3 and s.named("done") and not s.named("stopped")


async def test_revoke_mid_answer_stops_bob_but_not_alice(api: Any, world: World) -> None:
    api.state.chunk_delay = 0.4
    bob = Stream(api, await session_for("bob"), "Why is invoice 1042 wrong?")
    alice = Stream(api, await session_for("alice"), "Why is invoice 1042 wrong?")
    tasks = [asyncio.create_task(s.run()) for s in (bob, alice)]
    await bob.started.wait()
    await fence.revoke_document("admin", "bob", DOC)
    ack = time.perf_counter()
    await asyncio.gather(*tasks)
    assert [e for e in bob.named("claim") if e[0] > ack] == []
    assert bob.named("stopped") and not bob.named("done")
    assert alice.named("done")


async def test_revoking_an_uncited_source_also_stops_the_stream(api: Any, world: World) -> None:
    """The answer depends on everything the model saw, not only on citations."""
    api.state.chunk_delay = 0.4
    s = Stream(api, await session_for("bob"), "Why is invoice 1042 wrong?")
    task = asyncio.create_task(s.run())
    await s.started.wait()
    await fence.revoke_document("admin", "bob", "bad-acme-0")
    await task
    cited = {c for e in s.named("claim") for c in e[2]["cites"]}
    assert "bad-acme-0" not in cited and s.named("stopped")


async def test_revoked_during_the_tool_loop_never_reaches_the_model_again(api: Any, world: World) -> None:
    calls: list[int] = []

    class Spy(FakeLLM):
        async def next(self, question: str, history: list[Any]) -> Any:
            calls.append(len(history))
            if len(history) == 1:
                await fence.revoke_document("admin", "bob", history[0].result["results"][0]["doc_id"])
            return await super().next(question, history)

    api.state.llm = Spy
    s = Stream(api, await session_for("bob"), "Why is invoice 1042 wrong?")
    await s.run()
    assert calls == [0, 1] and not s.named("claim") and s.named("stopped")


async def test_logout_or_deactivation_stops_the_stream(api: Any, world: World) -> None:
    api.state.chunk_delay = 0.4
    s = Stream(api, await session_for("bob"), "Why is invoice 1042 wrong?")
    task = asyncio.create_task(s.run())
    await s.started.wait()
    async with db.tx() as conn:
        await conn.execute("DELETE FROM sessions WHERE user_id = 'bob'")
    at = time.perf_counter()
    await task
    assert s.named("stopped") and not [e for e in s.named("claim") if e[0] > at + 0.2]


async def test_engine_failure_mid_stream_stops(api: Any, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    api.state.chunk_delay = 0.3
    s = Stream(api, await session_for("bob"), "Why is invoice 1042 wrong?")
    task = asyncio.create_task(s.run())
    await s.started.wait()

    async def down(*a: Any, **k: Any) -> Any:
        raise authz.AuthzUnavailable("down")

    monkeypatch.setattr(authz, "check_all", down)
    await task
    assert s.named("stopped") and not s.named("done")


async def test_abstention_passes_the_fence_too(api: Any, world: World) -> None:
    s = Stream(api, await session_for("bob"), "Why is invoice 1056 wrong?")
    await s.run()
    assert [e[2]["text"] for e in s.named("claim")] == [DONT_KNOW]


async def test_slow_reader_cannot_block_revocation(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "send_timeout_s", 0.3)
    sid = await session_for("bob")

    async def stuck() -> None:
        await asyncio.sleep(60)

    slow = asyncio.create_task(fence.release("bob", sid, [DOC], stuck))
    await asyncio.sleep(0.1)
    start = time.perf_counter()
    await fence.revoke_document("admin", "bob", DOC)
    assert time.perf_counter() - start < 3
    with pytest.raises(fence.SlowClient):
        await slow


async def race(release: Any, rounds: int, seed: int) -> tuple[int, int]:
    """Many releases race one revocation. Returns (sends after the acknowledgement, all sends)."""
    rng, late, total = random.Random(seed), 0, 0
    sid = await session_for("bob")
    rel: authz.Rel = ("document", DOC, "blocked", "user", "bob", "")
    for _ in range(rounds):
        await fence.change_permissions("admin", delete=[rel])
        sends: list[float] = []

        async def reader(delay: float, sends: list[float] = sends) -> None:
            async def send() -> None:
                # The same delay for every design: work between the decision and the handover.
                await asyncio.sleep(rng.random() * 0.08)
                sends.append(time.perf_counter())

            await asyncio.sleep(delay)
            try:
                for _ in range(6):
                    await release("bob", sid, [DOC], send)
            except fence.Revoked:
                return

        readers = [asyncio.create_task(reader(rng.random() * 0.02)) for _ in range(12)]
        await asyncio.sleep(rng.random() * 0.06)
        await fence.change_permissions("admin", touch=[rel])
        ack = time.perf_counter()
        await asyncio.gather(*readers)
        late += sum(t > ack for t in sends)
        total += len(sends)
    return late, total


async def unfenced(user: str, session: str, docs: list[str], send: Any) -> None:
    """The obvious design: check, then send. Used to show why the fence is needed."""
    if not await authz.can_read_all(user, docs):
        raise fence.Revoked
    await send()


async def test_fence_wins_the_race(world: World) -> None:
    late, total = await race(fence.release, 25, 3)
    assert total > 100 and late == 0


async def test_without_the_fence_the_race_is_lost(world: World) -> None:
    late, _ = await race(unfenced, 25, 3)
    assert late > 0
