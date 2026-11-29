"""Refund proposals and approvals. Nothing here talks to the payment provider.

The caller names an invoice line and an error type. Amount, recipient, currency and evidence come from
our own records, so text in a document cannot choose them.
"""

import hashlib
import uuid
from datetime import UTC, datetime
from typing import Any

from . import audit, authz, fence
from .db import Conn, one, rows, tx

EXPIRY = "24 hours"
ERRORS = ("OVERCHARGE", "UNDELIVERED", "DUPLICATE")
COMMITTED = ["EXECUTING", "UNKNOWN", "SUCCEEDED"]


class Refused(Exception):
    """The request is not allowed or not justified. The message is safe to show."""


def proposal_hash(p: dict[str, Any]) -> str:
    """Covers everything that decides where money goes. Any change gives a different hash (S8)."""
    fields = ["id", "version", "invoice_id", "invoice_version", "recipient_ref", "amount_minor", "currency"]
    return hashlib.sha256(audit.canonical({f: p[f] for f in fields}).encode()).hexdigest()


async def justified_amount(conn: Conn, invoice: dict[str, Any], line: dict[str, Any], error: str) -> int:
    """What our own records say is owed for this error. Zero means the claim is not supported."""
    term = await one(
        conn,
        "SELECT * FROM contract_terms WHERE customer_id = %s AND sku = %s",
        invoice["customer_id"],
        line["sku"],
    )
    if error == "OVERCHARGE":
        return max(0, line["unit_minor"] - term["unit_minor"]) * line["qty"] if term else 0
    if error == "UNDELIVERED":
        return int(max(0, line["qty"] - line["delivered_qty"]) * int(line["unit_minor"]))
    if error == "DUPLICATE":
        twin = await one(
            conn,
            "SELECT 1 AS ok FROM invoice_lines WHERE invoice_id = %s AND id < %s AND sku = %s "
            "AND qty = %s AND unit_minor = %s",
            invoice["id"],
            line["id"],
            line["sku"],
            line["qty"],
            line["unit_minor"],
        )
        return line["qty"] * int(line["unit_minor"]) if twin and line["delivered_qty"] == 0 else 0
    return 0


async def committed_total(conn: Conn, invoice_id: str, exclude: str = "") -> int:
    row = await one(
        conn,
        "SELECT coalesce(sum(amount_minor), 0)::bigint AS n FROM proposals "
        "WHERE invoice_id = %s AND state = ANY(%s) AND id <> %s",
        invoice_id,
        COMMITTED,
        exclude,
    )
    return int(row["n"]) if row else 0


async def lineage_of(conn: Conn, kind: str, object_id: str) -> list[str]:
    found = await rows(conn, "SELECT doc_id FROM lineage WHERE kind = %s AND object_id = %s", kind, object_id)
    return [r["doc_id"] for r in found]


async def add_lineage(conn: Conn, kind: str, object_id: str, doc_ids: list[str]) -> None:
    await conn.execute(
        "INSERT INTO lineage SELECT %s, %s, id, version FROM documents WHERE id = ANY(%s) ON CONFLICT DO NOTHING",
        (kind, object_id, doc_ids),
    )


async def expire() -> None:
    """Its own transaction, so the audit lock is never held while another row lock is still wanted."""
    async with tx() as conn:
        gone = await rows(
            conn,
            "UPDATE proposals SET state = 'EXPIRED' WHERE id IN (SELECT id FROM proposals "
            "WHERE state IN ('PROPOSED','APPROVED') AND expires_at <= now() ORDER BY id FOR UPDATE SKIP LOCKED) "
            "RETURNING id",
        )
        for r in gone:
            await audit.record(conn, "system", "refund.expired", proposal=r["id"])


async def prepare(user: str, invoice_id: str, line_id: str, error: str, reason: str, run: str) -> dict[str, Any]:
    if error not in ERRORS:
        raise Refused("unknown error type")
    await expire()
    async with fence.shared() as conn:
        invoice = await one(
            conn,
            "SELECT i.*, c.recipient_ref FROM invoices i JOIN customers c ON c.id = i.customer_id "
            "WHERE i.id = %s FOR UPDATE OF i",
            invoice_id,
        )
        line = await one(conn, "SELECT * FROM invoice_lines WHERE id = %s AND invoice_id = %s", line_id, invoice_id)
        if invoice is None or not await authz.can(user, "document", invoice["doc_id"], "read"):
            raise Refused("not found")
        if not await authz.can(user, "customer", invoice["customer_id"], "propose_refund"):
            raise Refused("you may not propose refunds for this customer")
        if line is None:
            raise Refused("not found")
        contract = await one(
            conn, "SELECT doc_id FROM contract_terms WHERE customer_id = %s LIMIT 1", invoice["customer_id"]
        )
        sources = set(await lineage_of(conn, "run", run)) | {invoice["doc_id"]}
        if contract:
            sources.add(contract["doc_id"])
        if not await authz.can_read_all(user, sources):
            raise Refused("not found")
        amount = await justified_amount(conn, invoice, line, error)
        if amount <= 0:
            raise Refused("our records do not support this refund")
        if await one(
            conn,
            "SELECT 1 AS ok FROM proposals WHERE state IN ('PROPOSED','APPROVED','EXECUTING','UNKNOWN') "
            "AND invoice_id = %s OR state = 'SUCCEEDED' AND line_id = %s",
            invoice_id,
            line_id,
        ):
            raise Refused("a refund for this invoice or line already exists")
        if amount + await committed_total(conn, invoice_id) > invoice["paid_minor"]:
            raise Refused("refund would exceed the amount paid")
        p = {
            "id": str(uuid.uuid4()),
            "version": 1,
            "invoice_id": invoice_id,
            "invoice_version": invoice["version"],
            "line_id": line_id,
            "error_type": error,
            "recipient_ref": invoice["recipient_ref"],
            "amount_minor": amount,
            "currency": invoice["currency"],
            "requester": user,
            "reason": reason[:500],
            "state": "PROPOSED",
            "idempotency_key": str(uuid.uuid4()),
        }
        p["hash"] = proposal_hash(p)
        await conn.execute(
            "INSERT INTO proposals (id, version, invoice_id, invoice_version, line_id, error_type, "
            "recipient_ref, amount_minor, currency, requester, reason, state, idempotency_key, hash, expires_at) "
            "VALUES (%(id)s, %(version)s, %(invoice_id)s, %(invoice_version)s, %(line_id)s, %(error_type)s, "
            "%(recipient_ref)s, %(amount_minor)s, %(currency)s, %(requester)s, %(reason)s, %(state)s, "
            "%(idempotency_key)s, %(hash)s, now() + %(expiry)s::interval)",
            {**p, "expiry": EXPIRY},
        )
        await add_lineage(conn, "proposal", p["id"], sorted(sources))
        await audit.record(conn, user, "refund.proposed", proposal=p["id"], hash=p["hash"], sources=sorted(sources))
    return {k: p[k] for k in ("id", "invoice_id", "line_id", "error_type", "amount_minor", "currency", "state", "hash")}


async def still_valid(conn: Conn, p: dict[str, Any], approver: str) -> str | None:
    """Everything that must be true to approve or execute. Returns why not, or None. Caller holds the fence."""
    invoice = await one(
        conn,
        "SELECT i.*, c.recipient_ref AS current_recipient FROM invoices i "
        "JOIN customers c ON c.id = i.customer_id WHERE i.id = %s FOR UPDATE OF i",
        p["invoice_id"],
    )
    if invoice is None or invoice["version"] != p["invoice_version"]:
        return "invoice changed"
    if p["expires_at"] <= datetime.now(UTC):
        return "expired"
    if invoice["current_recipient"] != p["recipient_ref"] or invoice["currency"] != p["currency"]:
        return "recipient or currency changed"
    if approver == p["requester"]:
        return "requester cannot approve"
    people = await rows(
        conn,
        "SELECT id, approve_limit_minor FROM users WHERE id = ANY(%s) AND active",
        [approver, p["requester"]],
    )
    limits = {r["id"]: r["approve_limit_minor"] for r in people}
    if len(limits) != 2:
        return "requester or approver is no longer active"
    if limits[approver] < p["amount_minor"]:
        return "amount is above the approver's limit"
    sources = await lineage_of(conn, "proposal", p["id"])
    customer = invoice["customer_id"]
    if not sources:
        return "no sources recorded"
    reads = [("document", s, "read") for s in sources]
    approve, propose = ("customer", customer, "approve_refund"), ("customer", customer, "propose_refund")
    ok = await authz.check_all(approver, [approve, *reads])
    if not ok[approve]:
        return "approver lacks permission"
    if not all(ok.values()):
        return "approver cannot read every source"
    ok = await authz.check_all(p["requester"], [propose, *reads])
    if not ok[propose]:
        return "requester lacks permission"
    if not all(ok.values()):
        return "requester cannot read every source"
    if p["amount_minor"] + await committed_total(conn, p["invoice_id"], p["id"]) > invoice["paid_minor"]:
        return "refund would exceed the amount paid"
    return None


async def view(user: str, proposal_id: str) -> dict[str, Any] | None:
    """A proposal is derived data: visible only to someone who can read every source now (S3)."""
    await expire()
    async with fence.shared() as conn:
        p = await one(conn, "SELECT * FROM proposals WHERE id = %s", proposal_id)
        sources = await lineage_of(conn, "proposal", proposal_id)
        if p is None or not sources or not await authz.can_read_all(user, sources):
            return None
        return {**p, "sources": sources}


async def visible(user: str) -> list[dict[str, Any]]:
    await expire()
    async with fence.shared() as conn:
        found = []
        for p in await rows(conn, "SELECT * FROM proposals ORDER BY created_at DESC LIMIT 50"):
            sources = await lineage_of(conn, "proposal", p["id"])
            if sources and await authz.can_read_all(user, sources):
                found.append({**p, "sources": sources})
        return found


async def decide(user: str, proposal_id: str, seen_hash: str, approve: bool) -> str:
    """Approve or reject exactly what was shown. Called only from the human UI, never by a tool."""
    await expire()
    async with fence.shared() as conn:
        p = await one(conn, "SELECT * FROM proposals WHERE id = %s FOR UPDATE", proposal_id)
        sources = await lineage_of(conn, "proposal", proposal_id)
        if p is None or not sources or not await authz.can_read_all(user, sources):
            raise Refused("not found")
        if p["state"] != "PROPOSED":
            raise Refused(f"proposal is {p['state'].lower()}")
        if seen_hash != p["hash"] or proposal_hash(p) != p["hash"]:
            raise Refused("the proposal changed; review it again")
        why = await still_valid(conn, p, user)
        if why:
            raise Refused(why)
        state = "APPROVED" if approve else "REJECTED"
        await conn.execute(
            "UPDATE proposals SET state = %s, approver = %s, approved_hash = %s, approved_at = now() WHERE id = %s",
            (state, user, p["hash"] if approve else None, proposal_id),
        )
        await audit.record(conn, user, f"refund.{state.lower()}", proposal=proposal_id, hash=p["hash"])
        return state


async def claim(worker: str, lease_s: float = 30.0, only: str | None = None) -> dict[str, Any] | None:
    """Take one approved proposal for execution, rechecking everything in the same transaction (S8, S10)."""
    await expire()
    async with fence.shared() as conn:
        p = await one(
            conn,
            "SELECT * FROM proposals WHERE state = 'APPROVED' AND (%s::text IS NULL OR id = %s) "
            "ORDER BY approved_at LIMIT 1 FOR UPDATE SKIP LOCKED",
            only,
            only,
        )
        if p is None:
            return None
        why = await still_valid(conn, p, p["approver"])
        if why is None and not (p["approved_hash"] == p["hash"] == proposal_hash(p)):
            why = "approval does not match the proposal"
        if why:
            await conn.execute("UPDATE proposals SET state = 'INVALIDATED', note = %s WHERE id = %s", (why, p["id"]))
            await audit.record(conn, "executor", "refund.invalidated", proposal=p["id"], why=why)
            return {**p, "state": "INVALIDATED"}
        await conn.execute(
            "UPDATE proposals SET state = 'EXECUTING', lease_owner = %s, attempts = 1, first_sent_at = now(), "
            "lease_until = now() + make_interval(secs => %s) WHERE id = %s",
            (worker, lease_s, p["id"]),
        )
        await audit.record(conn, "executor", "refund.executing", proposal=p["id"], hash=p["hash"])
        return {**p, "state": "EXECUTING", "lease_owner": worker}


async def finish(proposal_id: str, state: str, ref: str | None = None, note: str | None = None) -> None:
    """Record an outcome. SUCCEEDED and FAILED are final; UNKNOWN may only leave through reconciliation."""
    async with fence.shared() as conn:
        done = await one(
            conn,
            "UPDATE proposals SET state = %s, provider_ref = coalesce(%s, provider_ref), note = %s, "
            "lease_owner = NULL, lease_until = NULL "
            "WHERE id = %s AND state IN ('EXECUTING','UNKNOWN') RETURNING id",
            state,
            ref,
            note,
            proposal_id,
        )
        if done:
            await audit.record(conn, "executor", f"refund.{state.lower()}", proposal=proposal_id, ref=ref, note=note)
