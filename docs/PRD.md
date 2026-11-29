# Product requirements

**Users.** Support staff ask about invoices. Approvers decide refunds. Admins change access and read the log.

**Workflow (the only one in version 1).** Ask about an invoice, get a cited explanation or "I don't know", optionally
get a refund proposal, have a different authorized person approve exactly that proposal, and let the backend execute it.

**Success criteria (targets, not results)**
- No observed unauthorized disclosure and no duplicate refund in 100,000 seeded fault runs.
- At least 85% correct resolutions on 200 labelled cases with a held-out set. *Not measured: needs a real model.*
- Revocation stops a running answer. Every protection is shown to matter, or is reported as redundant.

**Out of scope.** Knowledge graph, sharding, multiple regions, mobile, real integrations, model training, other
workflows, Kubernetes. Cut to save time: `draft_reply`, reranking, answer cache, chat memory, OpenTelemetry.
