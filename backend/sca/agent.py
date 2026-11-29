"""Runs the model's tool loop, then keeps only claims that check out against what was actually retrieved."""

import json
import re
import uuid
from dataclasses import dataclass
from typing import Any

from . import authz, fence, refunds
from .db import tx
from .llm import LLM, Answer, Call, Claim, Seen
from .mcp_servers import Tools

MAX_STEPS = 10
DONT_KNOW = "I don't know. I could not find that in what you are allowed to read."
_number = re.compile(r"\d+(?:[.,]\d+)*(?:-\d+)?")


@dataclass
class Result:
    run: str
    claims: list[Claim]
    dropped: int
    sources: list[str]  # everything the model saw, not only what it cited
    history: list[Seen]


def _context(history: list[Seen]) -> dict[str, str]:
    """doc_id -> text the model saw from it."""
    seen: dict[str, str] = {}

    def add(doc: str | None, value: Any) -> None:
        if doc:
            seen[doc] = seen.get(doc, "") + " " + (value if isinstance(value, str) else json.dumps(value))

    for h in history:
        if not h.ok or not isinstance(h.result, dict):
            continue
        r = h.result
        for hit in r.get("results", []):
            add(hit["doc_id"], hit["text"])
        if "text" in r:
            add(r["doc_id"], r["text"])
        if h.call.tool == "get_invoice":
            add(r["doc_id"], r)
            add(r["contract_doc_id"], [x["contract_price"] for x in r["lines"]])
        if h.call.tool == "prepare_refund":
            add(f"invoice-{r['invoice_id']}", r)
    return seen


def supported(claim: Claim, context: dict[str, str]) -> bool:
    """Cites only documents in context, and every number in the claim appears in a cited one.

    This catches invented sources and figures. It does not prove the wording is a fair reading.
    """
    if not claim.text.strip() or not claim.cites or any(c not in context for c in claim.cites):
        return False
    cited = set(_number.findall(" ".join(context[c] for c in claim.cites)))
    return all(n in cited for n in _number.findall(claim.text))


async def answer(app: Any, user: str, question: str, llm: LLM) -> Result:
    run = str(uuid.uuid4())
    tools, history = Tools(app, user, run), list[Seen]()
    claims: list[Claim] = []
    for _ in range(MAX_STEPS):
        # Anything lost since the last step must not reach the model again (S1).
        await ensure_readable(user, run)
        step = await llm.next(question, history)
        if isinstance(step, Answer):
            claims = step.claims
            break
        history.append(await _call(tools, step))
    context = _context(history)
    kept = [c for c in claims if supported(c, context)]
    return Result(run, kept, len(claims) - len(kept), await sources_of(run), history)


async def _call(tools: Tools, step: Call) -> Seen:
    try:
        ok, result = await tools.call(step.tool, step.args)
    except Exception as exc:  # a tool failure is an unusable result, never a reason to proceed
        ok, result = False, f"tool failed: {type(exc).__name__}"
    return Seen(step, ok, result)


async def sources_of(run: str) -> list[str]:
    async with tx() as conn:
        return await refunds.lineage_of(conn, "run", run)


async def ensure_readable(user: str, run: str) -> None:
    if not await authz.can_read_all(user, await sources_of(run)):
        raise fence.Revoked
