import { FormEvent, useCallback, useEffect, useState } from "react";
import { ask, call, Claim, Proposal } from "./api";

type Me = { id: string; name: string; role: string };
type Plain = { doc_id: string; text: string; leaked: boolean };
const EXAMPLE = "Why is invoice 1042 wrong? Prepare a refund if needed.";

export function App() {
  const [me, setMe] = useState<Me | null>(null);
  const [ready, setReady] = useState(false);
  const refresh = useCallback(
    () => call<Me>("/api/me").then(setMe, () => setMe(null)).finally(() => setReady(true)),
    [],
  );
  useEffect(() => void refresh(), [refresh]);
  if (!ready) return null;
  return (
    <main>
      <header>
        <div>
          <h1>Secure Company Assistant</h1>
          <span className="dim">Synthetic data and a fake payment provider. No real money moves.</span>
        </div>
        {me && (
          <span>
            Signed in as <b>{me.name}</b>{" "}
            <button onClick={() => call("/api/logout", {}).finally(() => void refresh())}>Sign out</button>
          </span>
        )}
      </header>
      {!me && <Login done={refresh} />}
      {me && me.role !== "admin" && <Ask me={me} />}
      {me && me.role !== "admin" && <Proposals me={me} />}
      {me?.role === "admin" && <Admin />}
    </main>
  );
}

function Login({ done }: { done: () => Promise<void> }) {
  const [error, setError] = useState("");
  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const f = new FormData(e.currentTarget);
    try {
      await call("/api/login", { user: f.get("user"), password: f.get("password") });
      await done();
    } catch (x) {
      setError((x as Error).message);
    }
  }
  return (
    <section>
      <h2>Sign in</h2>
      <form onSubmit={submit}>
        <label>User<input name="user" autoComplete="username" required /></label>
        <label>Password<input name="password" type="password" autoComplete="current-password" required /></label>
        <button className="main">Sign in</button>
      </form>
      <p className="dim">Demo people: alice, bob, carol, dan, erin, admin. Password: demo-name.</p>
      {error && <p className="bad" role="alert">{error}</p>}
    </section>
  );
}

function Ask({ me }: { me: Me }) {
  const [question, setQuestion] = useState(EXAMPLE);
  const [claims, setClaims] = useState<Claim[]>([]);
  const [status, setStatus] = useState<"" | "working" | "done" | string>("");
  const [plain, setPlain] = useState<Plain[] | null>(null);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setClaims([]);
    setPlain(null);
    setStatus("working");
    call<{ hits: Plain[] }>("/api/demo/plain-rag", { question }).then((r) => setPlain(r.hits), () => setPlain(null));
    try {
      await ask(question, (event, data) => {
        if (event === "claim") setClaims((c) => [...c, data]);
        else setStatus(event === "done" ? "done" : data.message);
      });
    } catch (x) {
      setStatus((x as Error).message);
    }
  }
  return (
    <>
      <section>
        <h2>Ask about an invoice</h2>
        <form onSubmit={submit}>
          <input aria-label="Question" value={question} onChange={(e) => setQuestion(e.target.value)} />
          <button className="main" disabled={status === "working" || !question.trim()}>Ask</button>
        </form>
      </section>
      <div className="two">
        <section aria-live="polite">
          <h2>Answer for {me.name}</h2>
          {status === "" && <p className="dim">Answers show only what {me.name} may read, with sources.</p>}
          <ol>
            {claims.map((c, i) => (
              <li key={i}>{c.text}{c.cites.map((d) => <span key={d} className="dim"> [{d}]</span>)}</li>
            ))}
          </ol>
          {status === "working" && <p className="dim">Working…</p>}
          {status === "done" && <p className="ok">Complete.</p>}
          {status && status !== "working" && status !== "done" && <p className="bad" role="alert">{status}</p>}
        </section>
        {plain && (
          <section>
            <h2>Plain RAG, for comparison</h2>
            <p className="dim">Retrieved with no permission checks. Demo only.</p>
            <ol>
              {plain.map((h) => (
                <li key={h.doc_id}>
                  <span className={h.leaked ? "bad" : ""}>{h.doc_id}{h.leaked && " (leaked: not allowed)"}</span>
                </li>
              ))}
            </ol>
          </section>
        )}
      </div>
    </>
  );
}

function Proposals({ me }: { me: Me }) {
  const [items, setItems] = useState<Proposal[]>([]);
  const [error, setError] = useState("");
  const load = useCallback(() => call<Proposal[]>("/api/proposals").then(setItems, () => setItems([])), []);
  useEffect(() => {
    void load();
    const t = setInterval(() => void load(), 2000);
    return () => clearInterval(t);
  }, [load]);
  async function decide(p: Proposal, approve: boolean) {
    setError("");
    try {
      await call(`/api/proposals/${p.id}/decide`, { hash: p.hash, approve });
    } catch (x) {
      setError((x as Error).message);
    }
    await load();
  }
  return (
    <section>
      <h2>Refund proposals</h2>
      {error && <p className="bad" role="alert">{error}</p>}
      {items.length === 0 && <p className="dim">No proposals you may see.</p>}
      {items.map((p) => (
        <article key={p.id}>
          <dl>
            <dt>Refund</dt><dd><b>{p.amount} {p.currency}</b> to {p.recipient_ref}</dd>
            <dt>Invoice</dt><dd>{p.invoice_id}, line {p.line_id}, {p.error_type.toLowerCase()}</dd>
            <dt>Requested by</dt><dd>{p.requester}</dd>
            <dt>State</dt>
            <dd className={p.state === "SUCCEEDED" ? "ok" : p.state === "UNKNOWN" ? "warn" : ""}>
              {p.state.toLowerCase()}{p.note && ` (${p.note})`}
            </dd>
            <dt>Evidence</dt><dd className="dim">{p.sources.join(", ")}</dd>
            <dt>Approves exactly</dt><dd><code>{p.hash}</code></dd>
          </dl>
          {p.state === "PROPOSED" && p.requester !== me.id && (
            <p>
              <button className="main" onClick={() => void decide(p, true)}>Approve this refund</button>{" "}
              <button onClick={() => void decide(p, false)}>Reject</button>
            </p>
          )}
        </article>
      ))}
    </section>
  );
}

function Admin() {
  const [message, setMessage] = useState("");
  const [log, setLog] = useState<{ seq: number; at: string; actor: string; action: string }[]>([]);
  const load = useCallback(() => call<typeof log>("/api/admin/audit").then(setLog, () => setLog([])), []);
  useEffect(() => void load(), [load]);
  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const f = new FormData(e.currentTarget, (e.nativeEvent as SubmitEvent).submitter);
    const blocked = f.get("do") === "revoke";
    try {
      await call("/api/admin/access", { user: f.get("user"), doc_id: f.get("doc"), blocked });
      setMessage(`${blocked ? "Revoked" : "Restored"}. Acknowledged by the server.`);
    } catch (x) {
      setMessage((x as Error).message);
    }
    await load();
  }
  return (
    <>
      <section>
        <h2>Change access</h2>
        <form onSubmit={submit}>
          <label>Person<input name="user" defaultValue="bob" required /></label>
          <label>Document<input name="doc" defaultValue="contract-Acme" required /></label>
          <button className="main" name="do" value="revoke">Revoke</button>
          <button name="do" value="restore">Restore</button>
        </form>
        {message && <p role="status">{message}</p>}
      </section>
      <section>
        <h2>Audit log</h2>
        <ol>{log.slice(0, 30).map((r) => <li key={r.seq} value={r.seq}>{r.action} <span className="dim">{r.actor}, {r.at.slice(0, 19)}</span></li>)}</ol>
      </section>
    </>
  );
}
