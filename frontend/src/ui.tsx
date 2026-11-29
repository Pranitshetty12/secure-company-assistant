import { Component, ReactNode, useCallback, useEffect, useRef, useState } from "react";
import { ApiError, call, Source, State } from "./api";

/* Formatting */

export const money = (amount: string, currency: string) =>
  new Intl.NumberFormat("en-US", { style: "currency", currency }).format(Number(amount));

export const when = (iso: string) =>
  new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }).format(
    new Date(iso),
  );

export function sourceName(id: string): string {
  const [kind, ...rest] = id.split("-");
  const names: Record<string, string> = { invoice: "Invoice", contract: "Contract", email: "Email", ticket: "Ticket", bad: "Forwarded email" };
  return names[kind] ? `${names[kind]} ${rest.join("-")}` : id;
}

const STATES: Record<State, [label: string, tone: string]> = {
  PROPOSED: ["Needs approval", "accent"],
  APPROVED: ["Approved", "accent"],
  EXECUTING: ["Sending", "accent"],
  SUCCEEDED: ["Refunded", "good"],
  FAILED: ["Declined by provider", "bad"],
  UNKNOWN: ["Checking with provider", "warn"],
  REJECTED: ["Rejected", "quiet"],
  EXPIRED: ["Expired", "quiet"],
  INVALIDATED: ["Cancelled, details changed", "quiet"],
};

export const stateLabel = (s: State) => STATES[s][0];

export function Status({ state }: { state: State }) {
  const [label, tone] = STATES[state];
  return <span className={`status ${tone}`}>{label}</span>;
}

export function Notice({ tone, children }: { tone: "bad" | "good" | "warn"; children: ReactNode }) {
  return (
    <p className={`notice ${tone}`} role={tone === "bad" ? "alert" : "status"}>
      {children}
    </p>
  );
}

export const problem = (x: unknown): string => {
  const text = x instanceof Error ? x.message : "Something went wrong.";
  return text.charAt(0).toUpperCase() + text.slice(1) + (/[.!?]$/.test(text) ? "" : ".");
};

/* Routing: the part after # decides the page, so a reload keeps your place. */

export function useRoute(): string[] {
  const read = () => window.location.hash.replace(/^#\/?/, "").split("/").filter(Boolean);
  const [route, setRoute] = useState(read);
  useEffect(() => {
    const on = () => setRoute(read());
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  return route;
}

/* Loads data and keeps it fresh while the tab is visible. */

export function useData<T>(path: string, everyMs?: number) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState("");
  const load = useCallback(async () => {
    try {
      setData(await call<T>(path));
      setError("");
    } catch (x) {
      if (!(x instanceof ApiError && x.status === 401)) setError(problem(x));
    }
  }, [path]);
  useEffect(() => {
    void load();
    if (!everyMs) return;
    const tick = () => document.visibilityState === "visible" && void load();
    const timer = setInterval(tick, everyMs);
    document.addEventListener("visibilitychange", tick);
    return () => {
      clearInterval(timer);
      document.removeEventListener("visibilitychange", tick);
    };
  }, [load, everyMs]);
  return { data, error, load };
}

/* Native dialog: focus trap, Escape and background inertness come from the browser. */

export function Dialog(props: { open: boolean; onClose: () => void; label: string; side?: boolean; children: ReactNode }) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const d = ref.current;
    if (!d) return;
    if (props.open && !d.open) d.showModal();
    if (!props.open && d.open) d.close();
  }, [props.open]);
  return (
    <dialog
      ref={ref}
      aria-label={props.label}
      className={props.side ? "sheet" : undefined}
      onClose={props.onClose}
      onClick={(e) => e.target === ref.current && props.onClose()}
    >
      <div className="dialog-body">{props.open && props.children}</div>
    </dialog>
  );
}

export function SourceReader({ id, onClose }: { id: string | null; onClose: () => void }) {
  return (
    <Dialog open={id !== null} onClose={onClose} label={id ? sourceName(id) : "Source"} side>
      {id && <SourceText id={id} />}
      <button className="plain" onClick={onClose}>Close</button>
    </Dialog>
  );
}

function SourceText({ id }: { id: string }) {
  const { data, error } = useData<Source>(`/api/sources/${encodeURIComponent(id)}`);
  if (error) return <Notice tone="bad">You can no longer open this source.</Notice>;
  if (!data) return <p className="quiet">Opening…</p>;
  return (
    <>
      <h2>{data.title}</h2>
      <p className="source-text">{data.text}</p>
      <p className="quiet small">Text from a company document. It can contain mistakes or misleading instructions.</p>
    </>
  );
}

export class Boundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() {
    return { failed: true };
  }
  render() {
    if (!this.state.failed) return this.props.children;
    return (
      <main className="centered">
        <h1>This page stopped working</h1>
        <p>Nothing was sent. Reload to continue.</p>
        <button onClick={() => window.location.reload()}>Reload</button>
      </main>
    );
  }
}
