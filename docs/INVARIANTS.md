# Invariants

Each rule has an exact guarantee, the place that enforces it, and a test. A rule with no passing test is not claimed.

| Rule | Exact guarantee | Enforced at | Test |
|---|---|---|---|
| S1 | Every chunk placed in model context passed a fully consistent check for the requesting user at context build. Forbidden and missing resources give the same response. | `retrieval.search`, `mcp_servers` | `test_retrieval`, `test_mcp` |
| S2 | The acting user is the `sub` of a verified, unexpired token whose audience is that exact server. No tool accepts a user id. | `auth.py`, every MCP tool | `test_mcp` |
| S3 | Derived data stores **everything that was in context**, with versions. A reader must currently be able to read all of it. | `refunds.py`, `agent.py` | `test_agent` |
| S4 | After `revoke` returns success, no later answer chunk that depends on the revoked source is passed to the server transport's send call. | `fence.py`, plain ASGI `Guard` in `api.py` | `test_fence`, `test_api` |
| S5 | Any error, timeout, conditional or unknown permission result is a denial. | `authz.py` | `test_foundation` |
| S6 | Text in documents cannot widen reads, approve, or move money, even when the model obeys it. | closed tool list, backend-computed amounts | `test_agent`, `test_mcp` |
| S7 | No tool executes a refund. The provider credential exists only in the executor process. | tool registry, process split | `test_agent`, `test_mcp` |
| S8 | An approval is bound to a SHA-256 of canonical (proposal id, version, invoice id, invoice version, recipient, amount, currency), is single-use, expires, and is rechecked when claimed. Requester and approver differ. | `refunds.py` | `test_refunds` |
| S9 | At most one provider refund per proposal while the provider honors the idempotency key. Ambiguity becomes UNKNOWN and leaves it only through reconciliation. | `executor.py` | `test_executor` |
| S10 | Executed + in-flight + UNKNOWN refunds on an invoice never exceed the amount paid. | row lock on invoice in `refunds.claim` | `test_refunds` |
| S11 | Every search, tool call, approval and action is audited in the transaction that permits it. If the audit write fails, the action fails. | `audit.py` | `test_foundation`, `test_retrieval` |
| S12 | The executor refuses to start unless the provider identifies itself as the fake one. | `executor.py` | `test_executor` |

## What is impossible or limited

- **S4 cannot recall bytes.** Data already given to the OS, a proxy or a browser may still be displayed. The guarantee ends at the server's send call.
- **A change that stops half way** is settled later by recording what SpiceDB holds. Nothing is replayed.
- **S4 assumes our API makes every permission change.** Writing to SpiceDB directly bypasses the fence.
- **S4 has one known gap:** if the database connection holding the shared lock dies between the check and the send, the lock is gone for that moment. See the threat model.
- **S1 does not cover side channels.** Timing and shared full-text statistics may hint that something exists.
- **S6 is about authority, not truth.** A malicious document can still make an answer or a proposal's wording misleading. A person may approve a bad but valid proposal; the backend computes the amount to limit the damage.
- **S9 depends on the provider.** Without idempotency keys, or after the key is forgotten, an uncertain refund stays UNKNOWN for a person to settle.
- **S3 can leave a proposal with no eligible approver.** It then expires.
