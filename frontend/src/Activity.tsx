import { useEffect, useState } from "react";
import { call, Entry } from "./api";
import { Notice, problem, when } from "./ui";

const PAGE = 50;
const LABELS: Record<string, string> = {
  "login.ok": "Signed in",
  "login.failed": "Sign-in failed",
  search: "Searched documents",
  get_source: "Opened a document",
  get_invoice: "Opened an invoice",
  "permission.intent": "Started an access change",
  "permission.changed": "Changed access",
  "refund.proposed": "Proposed a refund",
  "refund.refused": "Refund request refused",
  "refund.approved": "Approved a refund",
  "refund.rejected": "Rejected a refund",
  "refund.executing": "Sent a refund to the provider",
  "refund.succeeded": "Refund completed",
  "refund.failed": "Refund declined",
  "refund.unknown": "Refund outcome unclear",
  "refund.resend": "Sent a refund again with the same key",
  "refund.needs_person": "Refund needs a person",
  "refund.invalidated": "Refund cancelled, details changed",
  "refund.expired": "Refund proposal expired",
};

function summary(d: Record<string, unknown>): string {
  if (d.allowed === false) return "Refused";
  if (Array.isArray(d.chunks)) return `${d.chunks.length} results`;
  if (typeof d.why === "string") return d.why;
  if (typeof d.asked === "string") return d.asked;
  if (typeof d.epoch === "number") return `Change ${d.epoch}`;
  if (typeof d.proposal === "string") return `Proposal ${d.proposal.slice(0, 8)}`;
  return "";
}

export function Activity() {
  const [items, setItems] = useState<Entry[] | null>(null);
  const [more, setMore] = useState(false);
  const [error, setError] = useState("");
  const [check, setCheck] = useState<"" | "working" | "intact" | "broken">("");

  async function load(before?: number) {
    try {
      const page = await call<Entry[]>(`/api/admin/audit?limit=${PAGE}${before ? `&before=${before}` : ""}`);
      setItems((old) => (before ? [...(old ?? []), ...page] : page));
      setMore(page.length === PAGE);
      setError("");
    } catch (x) {
      setError(problem(x));
    }
  }
  useEffect(() => void load(), []);

  async function verify() {
    setCheck("working");
    try {
      const { intact } = await call<{ intact: boolean }>("/api/admin/audit/verify");
      setCheck(intact ? "intact" : "broken");
    } catch (x) {
      setCheck("");
      setError(problem(x));
    }
  }

  return (
    <>
      <div className="title-row">
        <h1>Activity</h1>
        <button className="plain" disabled={check === "working"} onClick={() => void verify()}>
          {check === "working" ? "Checking…" : "Check for tampering"}
        </button>
      </div>
      {error && <Notice tone="bad">{error}</Notice>}
      {check === "intact" && <Notice tone="good">No tampering found. Every entry matches the one before it.</Notice>}
      {check === "broken" && <Notice tone="bad">The log was altered. At least one entry does not match.</Notice>}
      {!items && !error && <p className="quiet">Loading activity…</p>}
      {items && (
        <div className="table">
          <table>
            <thead>
              <tr><th scope="col">When</th><th scope="col">Who</th><th scope="col">What</th><th scope="col">Detail</th></tr>
            </thead>
            <tbody>
              {items.map((e) => (
                <tr key={e.seq}>
                  <td className="num">{when(e.at)}</td>
                  <td>{e.actor}</td>
                  <td>{LABELS[e.action] ?? e.action}</td>
                  <td className="quiet">{summary(e.detail)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {items && more && (
        <button className="plain" onClick={() => void load(items[items.length - 1].seq)}>Show older</button>
      )}
    </>
  );
}
