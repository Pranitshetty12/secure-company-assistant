# Interview notes

**M1. Why a hash chain for the audit log?** Editing one row breaks every later hash. It does not stop someone who can
rewrite the whole table; that needs an external anchor.

**M2. Where does plain RAG leak?** At retrieval: the index has no idea who is asking.

**M2. Is post-filtering bad?** It did not leak in my tests when nothing changed. It can lose results, because forbidden
hits use up the top k.

**M3. Why filter before and check after?** The filter gives recall; the check is the guarantee. Without the check, a
stale filter returned 8 forbidden documents.

**M4. What does a token audience prevent?** Using one server's token at another. Without it, 2 servers accepted one.

**M4. Why not pass the user id as a tool argument?** The model writes arguments, and documents can steer the model.

**M5. How do you verify a citation?** The source must have been retrieved and every number must appear in it. That
catches invention, not misleading wording.

**M6. Why is a consistent check not enough?** Time passes between check and send. My first race test did not catch the
unsafe design, so I made it harsher until it did. Without the fence, 97 and 55 chunks were late in two runs; with it, 0.

**M6. What is the exact guarantee, and what breaks it?** After revoke returns, no dependent chunk is passed to the
transport. Losing the lock's connection mid-send, or writing to SpiceDB around our API, breaks it.

**M7. Timeout on a refund: retry?** No. UNKNOWN, look up by key, then resend the same key only if that is safe.

**M7. Is that exactly-once?** No. At most one while the provider honors the key. Without idempotency, a duplicating
network still makes two, and a test shows it.

**M7. A bug you found?** Two recoveries could deadlock by locking refunds in different orders. A concurrent fault run
exposed it. Fixed with ordered `SKIP LOCKED` and by not holding the audit lock while waiting for rows.

**M8. Which protections were redundant?** Lookup before resend when the provider honors keys, and the self-approval code
check, because a database constraint also blocks it.

**M8. Does this stop prompt injection?** It limits what a fooled model can do. It does not make its words true.

**M9. What changes at scale?** Partition the fence by resource, anchor and shard the audit chain, and run the MCP
servers as separate processes with separate keys.

**M9. What was the worst bug you found?** My own cross-site middleware used Starlette's `BaseHTTPMiddleware`, which queues
chunks between a response and the server. The fence unlocked before the chunk reached the transport, so S4 did not hold,
although the race test and the demo both passed. I proved it with a test that checks the lock is held when the server
receives each claim, then replaced the middleware with plain ASGI.

**M9. Why no local storage or token in the browser?** The session is an HttpOnly, SameSite=Strict cookie, so page scripts
cannot read it. Document text is rendered as text only, and the content security policy blocks outside scripts.
