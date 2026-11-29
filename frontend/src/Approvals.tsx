import { useState } from "react";
import { call, Me, Proposal } from "./api";
import { Dialog, money, Notice, problem, SourceReader, sourceName, Status, useData, when } from "./ui";

const REASONS: Record<string, string> = {
  OVERCHARGE: "Charged above the contract price",
  UNDELIVERED: "Billed for units that were not delivered",
  DUPLICATE: "The same line was billed twice",
};
const OPEN = ["PROPOSED", "APPROVED", "EXECUTING", "UNKNOWN"];

export function Approvals({ me, selected }: { me: Me; selected?: string }) {
  const { data, error, load } = useData<Proposal[]>("/api/proposals", 2500);
  if (error && !data) return <><h1>Refunds</h1><Notice tone="bad">{error}</Notice></>;
  if (!data) return <><h1>Refunds</h1><p className="quiet">Loading refunds…</p></>;

  const open = data.filter((p) => OPEN.includes(p.state));
  const settled = data.filter((p) => !OPEN.includes(p.state));
  const current = data.find((p) => p.id === selected) ?? open[0] ?? settled[0];

  return (
    <>
      <h1>Refunds</h1>
      {error && <Notice tone="warn">This list may be out of date. {error}</Notice>}
      {!current ? (
        <div className="empty">
          <p>
            {me.role === "approver"
              ? "Nothing is waiting for you. Proposals appear here when you can open every source behind them."
              : "No refunds yet. Ask about an invoice and request a refund to create one."}
          </p>
          {me.role !== "approver" && <a href="#/ask">Ask about an invoice</a>}
        </div>
      ) : (
        <div className="split">
          <nav aria-label="Refunds">
            <Group title="Open" items={open} current={current.id} />
            <Group title="Settled" items={settled} current={current.id} />
          </nav>
          <Detail key={current.id} p={current} me={me} onChange={load} />
        </div>
      )}
    </>
  );
}

function Group({ title, items, current }: { title: string; items: Proposal[]; current: string }) {
  if (items.length === 0) return null;
  return (
    <>
      <h2 className="group">{title}</h2>
      <ul className="picker">
        {items.map((p) => (
          <li key={p.id}>
            <a href={`#/approvals/${p.id}`} aria-current={p.id === current ? "true" : undefined}>
              <span>Invoice {p.invoice_id}</span>
              <span className="num">{money(p.amount, p.currency)}</span>
              <Status state={p.state} />
            </a>
          </li>
        ))}
      </ul>
    </>
  );
}

function Detail({ p, me, onChange }: { p: Proposal; me: Me; onChange: () => Promise<void> }) {
  const [source, setSource] = useState<string | null>(null);
  // What the person reviewed. If it changes while the dialog is open, the server refuses the old hash.
  const [reviewing, setReviewing] = useState<{ approve: boolean; p: Proposal } | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const mine = p.requester === me.id;

  async function decide() {
    if (!reviewing) return;
    setBusy(true);
    setError("");
    try {
      await call(`/api/proposals/${p.id}/decide`, { hash: reviewing.p.hash, approve: reviewing.approve });
    } catch (x) {
      setError(problem(x));
    }
    setBusy(false);
    setReviewing(null);
    await onChange();
  }

  return (
    <article className="slip" aria-label={`Refund for invoice ${p.invoice_id}`}>
      <header>
        <p className="amount">{money(p.amount, p.currency)}</p>
        <Status state={p.state} />
      </header>
      <dl>
        <dt>Pay to</dt>
        <dd>{p.recipient_ref}</dd>
        <dt>For</dt>
        <dd>Invoice {p.invoice_id}, line {p.line_id.split("-").pop()}</dd>
        <dt>Reason</dt>
        <dd>{REASONS[p.error_type] ?? p.error_type}</dd>
        <dt>Requested by</dt>
        <dd>{p.requester}, {when(p.created_at)}</dd>
        {p.approver && (
          <>
            <dt>{p.state === "REJECTED" ? "Rejected by" : "Approved by"}</dt>
            <dd>{p.approver}</dd>
          </>
        )}
        {p.state === "PROPOSED" && (
          <>
            <dt>Expires</dt>
            <dd>{when(p.expires_at)}</dd>
          </>
        )}
        {p.note && (
          <>
            <dt>Note</dt>
            <dd>{p.note}</dd>
          </>
        )}
        <dt>Sources</dt>
        <dd className="sources">
          {p.sources.map((s) => (
            <button key={s} className="link" onClick={() => setSource(s)}>{sourceName(s)}</button>
          ))}
        </dd>
        <dt>Fingerprint</dt>
        <dd><span className="fingerprint" title={p.hash}>{p.hash.slice(0, 16)}</span></dd>
      </dl>
      {error && <Notice tone="bad">{error}</Notice>}
      {p.state === "PROPOSED" && mine && <p className="quiet">You requested this, so someone else must approve it.</p>}
      {p.state === "PROPOSED" && !mine && me.role === "approver" && (
        <div className="row">
          <button onClick={() => setReviewing({ approve: true, p })}>Approve refund</button>
          <button className="plain" onClick={() => setReviewing({ approve: false, p })}>Reject</button>
        </div>
      )}
      {p.state === "UNKNOWN" && (
        <p className="quiet">The provider did not give a clear answer. It will not be sent again until that is resolved.</p>
      )}

      <Dialog
        open={reviewing !== null}
        onClose={() => setReviewing(null)}
        label={reviewing?.approve ? "Approve refund" : "Reject refund"}
      >
        {reviewing && (
          <>
            <h2>
              {reviewing.approve ? "Approve" : "Reject"} {money(reviewing.p.amount, reviewing.p.currency)}
              {" to "}
              {reviewing.p.recipient_ref}?
            </h2>
            <p>
              {reviewing.approve
                ? "The refund is sent as soon as you approve. Any change to it before then cancels your approval."
                : "The request closes. A new one can be made later."}
            </p>
            <div className="row">
              <button disabled={busy} onClick={() => void decide()}>
                {reviewing.approve ? "Approve refund" : "Reject"}
              </button>
              <button className="plain" disabled={busy} onClick={() => setReviewing(null)}>Go back</button>
            </div>
          </>
        )}
      </Dialog>
      <SourceReader id={source} onClose={() => setSource(null)} />
    </article>
  );
}
