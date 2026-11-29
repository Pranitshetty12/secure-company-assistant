# Progress

Read this first in a new session. Rules: work on `milestone/*`, never weaken a test, ask before going public.

**State:** M1-M9 built. Cut: cache, memory, reranking, tracing, `draft_reply`, hosting, answer quality on a real model.

**Run:** `docker compose up -d`, then `python -m pytest`. Full app: `docker compose --profile app up -d --build`.
**Tests and evals wipe the database** they point at. Stop the `executor` container before running tests.

**Waiting on the owner:** optional Gemini key in `.env`. The repo is private; going public needs the owner's yes.

**Front end:** `frontend/` (React, TypeScript, one stylesheet, self-hosted font). `npm run dev` proxies to port 8000,
`npm test` runs Vitest. Never use `BaseHTTPMiddleware`: it breaks the fence (see `Guard` in `api.py`).
