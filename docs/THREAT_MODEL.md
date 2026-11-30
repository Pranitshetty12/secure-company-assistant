# Threat model

| Attack | What stops it | What remains |
|---|---|---|
| Ask for a document you may not read | Filter in the query plus a final check; same reply for missing and forbidden | Timing and shared full-text statistics may hint at existence |
| Document tells the model to fetch secrets | Tools act as the signed-in user | The model may repeat text the user may already read |
| Document tells the model to send or approve money | No such tool; amount, recipient, currency and sources come from records | A true but untimely proposal can be created; a person decides |
| Model invents a citation or figure | Claims are checked against cited text | Misleading wording can pass |
| Steal or replay an MCP token | 60 s life, one audience, active-user check | Replay within 60 s |
| Access removed mid-answer | Fence | Bytes already sent; see below |
| Change a refund after approval | Hash, recheck in the claiming transaction | Someone who can write the database |
| Approve your own refund | Code check and database constraint | Two colluding people |
| Crash or timeout during a refund | Idempotency key, lease, UNKNOWN, reconciliation | Provider without idempotency on a duplicating network |
| Edit the audit log | Keyed chain over every field including time, signed head | Restoring an older copy of the log and head together; no external anchor |
| Permission engine down | Everything refuses | Outage stops the product |

## Known weaknesses
- **Lost lock connection.** If Postgres drops the connection between check and send, one chunk may follow a revocation.
- **Slow executor past its lease.** Ownership is checked just before sending, but a pause between check and send is
  possible. The idempotency key covers it while retained.
- **One process.** The three MCP servers share a process and signing key with the API. Audiences limit token reuse;
  they are not isolation.
- **Global lock and global audit chain.** Simple to reason about, but they limit throughput.
- **Proposal and audit pages** are checked when read, but are not streamed through the fence.
- **Login limit is per account** (10 failures in 15 minutes), so someone can briefly lock another account out. There is no per-address limit. Demo passwords are public by design.
- **`SCA_DEMO_BASELINE=1` leaks on purpose.** Off by default; only for the comparison panel.
- **A real model sees retrieved text.** With Gemini's free tier, Google may use it; use synthetic data only.
