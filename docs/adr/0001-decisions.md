# Decisions and rejected alternatives

1. **SpiceDB plus a Postgres fence.** A fully consistent check is true as of the call's start, so a revoke can land
   between check and send. Consistency tokens do not fix that. *Rejected:* Postgres-only permissions (simpler, one
   transaction, less reusable); OpenFGA (no consistency tokens; list calls default to 1,000 results and 3 s).
2. **Postgres state machine, not Temporal.** Approval, claim and audit share one transaction. *Rejected:* Temporal
   (another service; its docs call the light server dev/test only), DBOS (good fit, but hides what I want to show).
3. **Exact vector search.** Perfect recall at this size. *Rejected:* HNSW, where filters apply after the index scan.
4. **Backend computes the amount.** *Rejected:* model-proposed amount with a cap, which lets injection steer money.
5. **Lineage is everything in context.** *Rejected:* cited sources only; uncited text influences the model too.
6. **Approver must read every source.** *Rejected:* hiding evidence, which encourages blind approval. Cost: a proposal
   can have no eligible approver and expire.
7. **MCP over HTTP, three audiences, one process.** *Rejected:* stdio (no per-call token), three containers (memory).
8. **UNKNOWN instead of retry.** *Rejected:* retry on timeout, which duplicates refunds on some providers.
