export type Me = { id: string; name: string; role: "support" | "approver" | "admin" };
export type Config = { demo: boolean; comparison: boolean };
export type Claim = { text: string; cites: string[] };
export type Source = { id: string; kind: string; title: string; text: string };
export type State =
  | "PROPOSED" | "APPROVED" | "EXECUTING" | "SUCCEEDED" | "FAILED" | "UNKNOWN" | "REJECTED" | "EXPIRED" | "INVALIDATED";
export type Proposal = {
  id: string; invoice_id: string; line_id: string; error_type: string; amount: string; currency: string;
  recipient_ref: string; requester: string; approver: string | null; reason: string; state: State;
  hash: string; note: string | null; sources: string[]; created_at: string; expires_at: string;
};
export type Entry = { seq: number; at: string; actor: string; action: string; detail: Record<string, unknown> };
export type Directory = { people: { id: string; name: string }[]; documents: { id: string; kind: string }[] };
export type PlainHit = { doc_id: string; leaked: boolean };

export class ApiError extends Error {
  constructor(message: string, readonly status: number) {
    super(message);
  }
}

export const SIGNED_OUT = "sca:signed-out";

async function send(path: string, body?: unknown, signal?: AbortSignal): Promise<Response> {
  let r: Response;
  try {
    r = await fetch(path, {
      signal,
      credentials: "same-origin",
      ...(body === undefined
        ? {}
        : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }),
    });
  } catch (x) {
    if ((x as Error).name === "AbortError") throw x;
    throw new ApiError("The server cannot be reached. Check your connection and try again.", 0);
  }
  if (r.ok) return r;
  const data = (await r.json().catch(() => ({}))) as { detail?: unknown };
  if (r.status === 401 && path !== "/api/login") window.dispatchEvent(new Event(SIGNED_OUT));
  throw new ApiError(typeof data.detail === "string" ? data.detail : `The request failed (${r.status}).`, r.status);
}

export async function call<T>(path: string, body?: unknown, signal?: AbortSignal): Promise<T> {
  return (await send(path, body, signal)).json() as Promise<T>;
}

export type StreamEvent =
  | { type: "claim"; claim: Claim }
  | { type: "done" }
  | { type: "stopped"; message: string };

/** Splits server-sent events out of a growing buffer. Returns the events and what is left over. */
export function parseEvents(buffer: string): [StreamEvent[], string] {
  const events: StreamEvent[] = [];
  let end: number;
  while ((end = buffer.indexOf("\n\n")) >= 0) {
    const lines = buffer.slice(0, end).split("\n");
    buffer = buffer.slice(end + 2);
    const type = lines.find((l) => l.startsWith("event: "))?.slice(7);
    const data = JSON.parse(lines.find((l) => l.startsWith("data: "))?.slice(6) ?? "{}");
    if (type === "claim") events.push({ type, claim: data });
    else if (type === "done") events.push({ type });
    else if (type === "stopped") events.push({ type, message: data.message });
  }
  return [events, buffer];
}

/** The server decides what may be sent, claim by claim. A stream that ends without a verdict is incomplete. */
export async function ask(question: string, on: (e: StreamEvent) => void, signal: AbortSignal): Promise<void> {
  const r = await send("/api/ask", { question }, signal);
  const reader = r.body!.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  let finished = false;
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    const [events, rest] = parseEvents(buffer + value);
    buffer = rest;
    for (const e of events) {
      finished ||= e.type !== "claim";
      on(e);
    }
  }
  if (!finished) on({ type: "stopped", message: "The connection closed before the answer finished." });
}
