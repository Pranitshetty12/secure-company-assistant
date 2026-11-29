# Secure Company Assistant

**Status: Work in progress, milestone 9 of 9**

- [x] M1 Project setup, seeded data, login, CI
- [x] M2 Plain RAG baseline and demonstrated leaks
- [x] M3 Permission-aware retrieval
- [x] M4 MCP servers with per-call authorization and audit log
- [x] M5 Cited answers and abstention (cache and memory not built)
- [x] M6 Revocation with streaming cutoff
- [x] M7 Refund proposals, approval, execution, recovery
- [ ] M8 Injection tests and evaluation (done except answer quality with a real model)
- [x] M9 Demo UI and documentation

An assistant that answers from private company data and prepares refunds that a different person must approve.
**All data is synthetic and all payments are fake.**

## Works now
- Search limited to what the signed-in person may read, checked again on every call by three MCP servers
- Answers whose citations and figures are verified, or "I don't know"
- Streaming answers that stop when access is revoked
- Refund proposals with backend-computed amounts, approval bound to a hash, crash recovery and reconciliation
- A React interface: sources beside each claim, confirmation before approval, light and dark, phone to desktop
- Hash-chained audit log, and tests with a model that obeys every malicious document

## Planned
Answer quality with a real model, answer cache and chat memory with lineage, reranking, tracing, login rate limit.
The Gemini adapter is written but has never been run against the live API.

## Results
Synthetic data, one laptop. Raw files: [evals/results](evals/results). Method and limits:
[docs/EVALUATION.md](docs/EVALUATION.md). **Answer quality with a real model: Not measured yet.**
**The 100,000-run fault test: Not measured yet.** One attempt stopped at 22,010 runs (0 problems so far) when the laptop ran
out of memory. It did not finish and left no raw file, so it is not counted as a result.

Held-out retrieval, 150 questions, real embedding model, after 25 documents were revoked:

| System | Questions with a leak | Recall at 8 |
|---|---|---|
| Plain RAG | 125 | 0.707 |
| Periodic permission sync (stale) | 73 | 0.722 |
| Post-filter | 0 | 0.707 |
| Pre-filter | 0 | 0.726 |
| This project | 0 | 0.726 |

Pre- and post-filtering did **not** leak while nothing was changing, and this project is slower (median 200 ms against
62-88 ms, measured on a busy laptop). Its advantage is under change. Removing one protection at a time:

| Protection removed | Counts | With | Without |
|---|---|---|---|
| Streaming fence | chunks sent after revocation was acknowledged | 0 | 55 |
| Final permission check | forbidden documents with a stale filter | 0 | 8 |
| Token audience check | servers accepting a foreign token | 0 | 2 |
| Claim verification | invented claims shown | 0 | 3 |
| Approval hash | bad runs of 150 | 0 | 12 |
| Stable idempotency key | bad runs of 150 | 0 | 38 |
| No resend without idempotency | bad runs of 150 | 0 | 69 |
| Total cap at claim | overpayments | 0 | 1 |
| Lookup before resend | bad runs of 150 (key still covers it) | 0 | 0 |
| Self-approval code check | accepted (a database rule also blocks it) | 0 | 0 |

Killing real executor processes: 40 kills, 200 refunds, each refunded exactly once (95% upper bound 7.2% per kill).

## Setup
Needs Docker. Python 3.13 and Node 24 only for development.

    docker compose --profile app up -d --build      # then open http://127.0.0.1:8000
    SCA_CHUNK_DELAY=1.5 SCA_DEMO_BASELINE=1 docker compose --profile app up -d    # slow stream, comparison panel

Demo logins: `alice`, `bob`, `carol`, `dan`, `erin`, `admin`, password `demo-<name>`.

    python -m venv .venv && .venv/Scripts/pip install -r requirements.txt
    docker compose up -d && .venv/Scripts/python -m pytest     # resets the local databases

## Architecture and known limits
[Architecture](docs/ARCHITECTURE.md), [invariants](docs/INVARIANTS.md), [threat model](docs/THREAT_MODEL.md),
[decisions](docs/adr/0001-decisions.md), [interview notes](docs/INTERVIEW.md). Main limits: one process for all MCP
servers, a global lock, no login rate limit, and no protection against misleading but well-cited wording.
