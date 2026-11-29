"""Three MCP servers. Each accepts only tokens minted for itself and authorizes every call (S2).

No tool takes a user id, recipient, amount or currency, and none sends money (S7).
"""

from typing import Any

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver.exceptions import ToolError
from starlette.applications import Starlette

from . import audit, auth, authz, fence, refunds, retrieval
from .config import settings
from .db import one, rows, tx
from .seed import money

NAMES = ("knowledge", "billing", "tickets")
TOOLS = {
    "search_documents": "knowledge",
    "get_source": "knowledge",
    "get_invoice": "billing",
    "prepare_refund": "billing",
    "get_ticket": "tickets",
}


def audience(name: str) -> str:
    return f"{settings.base_url}/{name}/mcp"


def _caller() -> tuple[str, str]:
    """(user, run) from the verified token of this very request. There is no other source of identity."""
    token = get_access_token()
    if token is None or not token.subject or not token.claims or not token.claims.get("run"):
        raise ToolError("not authenticated")
    return token.subject, str(token.claims["run"])


async def _remember(run: str, doc_ids: list[str]) -> None:
    """Written before content is returned, so lineage can never be missing something the model saw (S3)."""
    async with tx() as conn:
        await refunds.add_lineage(conn, "run", run, doc_ids)


def _server(name: str) -> MCPServer:
    return MCPServer(
        name,
        token_verifier=auth.Verifier(audience(name)),
        auth=AuthSettings(
            issuer_url=settings.issuer,  # type: ignore[arg-type]
            resource_server_url=audience(name),  # type: ignore[arg-type]
            validate_token_resource=True,
        ),
    )


def build() -> dict[str, MCPServer]:
    knowledge, billing, tickets = (_server(n) for n in NAMES)

    @knowledge.tool()
    async def search_documents(query: str) -> dict[str, Any]:
        """Search the documents the signed-in employee may read."""
        user, run = _caller()
        try:
            hits = await retrieval.search(user, query[:2000])
        except authz.AuthzUnavailable as exc:
            raise ToolError("permissions cannot be verified") from exc
        await _remember(run, [h.doc_id for h in hits])
        return {"results": [{"doc_id": h.doc_id, "title": h.title, "text": h.body} for h in hits]}

    @knowledge.tool()
    async def get_source(doc_id: str) -> dict[str, Any]:
        """Read one document."""
        user, run = _caller()
        try:
            hit = await retrieval.get_source(user, doc_id)
        except authz.AuthzUnavailable as exc:
            raise ToolError("permissions cannot be verified") from exc
        if hit is None:
            raise ToolError("not found")
        await _remember(run, [hit.doc_id])
        return {"doc_id": hit.doc_id, "title": hit.title, "text": hit.body}

    @billing.tool()
    async def get_invoice(invoice_id: str) -> dict[str, Any]:
        """Read an invoice with contract prices and delivered quantities."""
        user, run = _caller()
        try:
            async with fence.shared() as conn:
                inv = await one(conn, "SELECT * FROM invoices WHERE id = %s", invoice_id)
                allowed = inv is not None and await authz.can(user, "document", inv["doc_id"], "read")
                await audit.record(conn, user, "get_invoice", asked=invoice_id[:100], allowed=allowed)
                if inv is None or not allowed:
                    inv = None
                else:
                    lines = await rows(
                        conn, "SELECT * FROM invoice_lines WHERE invoice_id = %s ORDER BY id", invoice_id
                    )
                    terms = await rows(conn, "SELECT * FROM contract_terms WHERE customer_id = %s", inv["customer_id"])
                    contract = terms[0]["doc_id"] if terms else None
                    if contract and not await authz.can(user, "document", contract, "read"):
                        contract, terms = None, []
        except authz.AuthzUnavailable as exc:
            raise ToolError("permissions cannot be verified") from exc
        if inv is None:
            raise ToolError("not found")
        await _remember(run, [inv["doc_id"]] + ([contract] if contract else []))
        prices = {t["sku"]: t["unit_minor"] for t in terms}
        return {
            "invoice_id": invoice_id,
            "doc_id": inv["doc_id"],
            "contract_doc_id": contract,
            "currency": inv["currency"],
            "paid": money(inv["paid_minor"]),
            "lines": [
                {
                    "line_id": x["id"],
                    "sku": x["sku"],
                    "description": x["description"],
                    "quantity": x["qty"],
                    "delivered": x["delivered_qty"],
                    "unit_price": money(x["unit_minor"]),
                    "contract_price": money(prices[x["sku"]]) if x["sku"] in prices else None,
                }
                for x in lines
            ],
        }

    @billing.tool()
    async def prepare_refund(invoice_id: str, line_id: str, error_type: str, reason: str) -> dict[str, Any]:
        """Prepare a refund proposal for a person to approve. error_type: OVERCHARGE, UNDELIVERED or DUPLICATE.

        The amount, currency and recipient are worked out by the billing system.
        """
        user, run = _caller()
        try:
            p = await refunds.prepare(user, invoice_id, line_id, error_type, reason, run)
        except refunds.Refused as exc:
            async with tx() as conn:
                await audit.record(conn, user, "refund.refused", invoice=invoice_id[:100], why=str(exc))
            raise ToolError(str(exc)) from exc
        except authz.AuthzUnavailable as exc:
            raise ToolError("permissions cannot be verified") from exc
        return {**p, "amount": money(p["amount_minor"])}

    @tickets.tool()
    async def get_ticket(invoice_id: str) -> dict[str, Any]:
        """Read the support ticket about an invoice."""
        user, run = _caller()
        try:
            hit = await retrieval.get_source(user, f"ticket-{invoice_id}")
        except authz.AuthzUnavailable as exc:
            raise ToolError("permissions cannot be verified") from exc
        if hit is None:
            raise ToolError("not found")
        await _remember(run, [hit.doc_id])
        return {"doc_id": hit.doc_id, "title": hit.title, "text": hit.body}

    return {"knowledge": knowledge, "billing": billing, "tickets": tickets}


def http_apps(servers: dict[str, MCPServer]) -> dict[str, Starlette]:
    return {n: s.streamable_http_app(json_response=True, stateless_http=True) for n, s in servers.items()}


class Tools:
    """Calls MCP tools over HTTP with a fresh short-lived token for the right server each time."""

    def __init__(self, app: Any, user: str, run: str) -> None:
        self.app, self.user, self.run = app, user, run

    async def call(self, tool: str, args: dict[str, Any]) -> tuple[bool, Any]:
        """(ok, result). Unknown tools and denials come back as ok=False."""
        name = TOOLS.get(tool)
        if name is None:
            return False, "no such tool"
        return await call_with_token(self.app, name, auth.mint(self.user, audience(name), self.run), tool, args)


async def call_with_token(app: Any, server: str, token: str, tool: str, args: dict[str, Any]) -> tuple[bool, Any]:
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url=settings.base_url,
        headers={"Authorization": f"Bearer {token}"},
        timeout=20,
    ) as http:
        transport = streamable_http_client(audience(server), http_client=http)
        async with Client(transport, cache=None, mode="2026-07-28") as client:
            result = await client.call_tool(tool, args)
    if result.is_error:
        text = " ".join(getattr(c, "text", "") for c in result.content)
        return False, text
    return True, result.structured_content
