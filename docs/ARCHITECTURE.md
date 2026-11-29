# Architecture

```mermaid
flowchart LR
  U[Browser] -->|session cookie| API
  subgraph api process
    API[API + agent loop] -->|60 s token, one audience| K[Knowledge MCP]
    API --> B[Billing MCP]
    API --> T[Tickets MCP]
  end
  API <-->|question, retrieved text| LLM[Model: fake or Gemini]
  K & B & T --> PG[(Postgres + pgvector)]
  K & B & T -->|fully consistent checks| S[(SpiceDB)]
  X[Executor process] -->|claims approved refunds| PG
  X --> S
  X -->|idempotency key, only holder of the credential| P[Fake provider]
```

**Trust boundaries.** The model and all document text are untrusted. The model can only name tools from a closed list.
Identity is the verified token's subject. Money moves only in the executor process, which never talks to the model.

## How an answer is produced
1. The API verifies the session and creates a run id. It mints a 60-second token per tool call with one audience.
2. Search filters by readable documents inside the SQL query, then checks exactly the hits again, fully consistent.
3. Before returning text, the server records it in the run's lineage. The model cannot influence lineage.
4. Before every model call, the whole lineage is checked again. If anything was lost, the run ends.
5. Claims that cite nothing, cite something not retrieved, or contain a number absent from the cited text are dropped.
6. Each remaining claim is released through the fence.

## The fence
A permission change takes an exclusive Postgres advisory lock, writes SpiceDB, commits and only then acknowledges.
A release takes the shared lock, checks permissions on the whole lineage, hands the chunk to the transport, and
unlocks. So a release is completely before a change, or it sees the change. A stuck reader is cut off after 2 seconds.

## Refund states
`PROPOSED -> APPROVED -> EXECUTING -> SUCCEEDED | FAILED | UNKNOWN`, plus `REJECTED`, `EXPIRED`, `INVALIDATED`.
UNKNOWN is left only by reconciliation: look up by key; resend only with the same key, well inside its retention, to
a provider that honors keys, while the approval is still valid. Otherwise a person decides.

## Data
`documents/chunks` (text), `invoices/invoice_lines/contract_terms` (the records that decide amounts), `proposals`,
`lineage(kind, object_id, doc_id, doc_version)`, `audit_log` (hash chain), `permission_changes` (epoch, ZedToken).
