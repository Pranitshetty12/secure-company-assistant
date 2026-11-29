# Secure Company Assistant

**Status: Work in progress, milestone 1 of 9**

- [x] M1 Project setup, seeded data, login, CI
- [ ] M2 Plain RAG baseline and demonstrated leaks
- [ ] M3 Permission-aware retrieval
- [ ] M4 MCP servers with per-call authorization and audit log
- [ ] M5 Cited answers and abstention
- [ ] M6 Revocation with streaming cutoff
- [ ] M7 Refund proposals, approval, execution, recovery
- [ ] M8 Prompt-injection tests and evaluation
- [ ] M9 Demo UI and documentation

An assistant that answers from private company data and prepares refunds that a different person must approve.
**All data is synthetic and all payments are fake.**

## Works now
Synthetic company data from a fixed seed, login, a hash-chained audit log, fail-closed permission checks
(SpiceDB), and a lock that orders permission changes against answer releases.

## Planned
Everything unticked above.

## Results
Not measured yet.

## Setup
Needs Docker and Python 3.13.

    docker compose up -d
    python -m venv .venv && .venv/Scripts/pip install -r requirements.txt
    cd backend && ../.venv/Scripts/python -m sca.seed
    cd .. && .venv/Scripts/python -m pytest

The tests reset the local databases. Demo logins are `alice`, `bob`, `carol`, `dan`, `erin` and `admin`, with
password `demo-<name>`.

## Architecture and known limits
See [docs/INVARIANTS.md](docs/INVARIANTS.md).
