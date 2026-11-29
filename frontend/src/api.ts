export type Claim = { text: string; cites: string[] };
export type Proposal = {
  id: string; invoice_id: string; line_id: string; error_type: string; amount: string; currency: string;
  recipient_ref: string; requester: string; approver: string | null; reason: string; state: string;
  hash: string; note: string | null; sources: string[];
};

export async function call<T>(path: string, body?: unknown): Promise<T> {
  const r = await fetch(path, body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.detail ?? `Request failed (${r.status})`);
  return data as T;
}

/** Reads the fenced event stream. The server decides what may be sent; nothing is buffered ahead here. */
export async function ask(question: string, on: (event: string, data: any) => void): Promise<void> {
  const r = await fetch("/api/ask", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ question }),
  });
  if (!r.ok || !r.body) throw new Error(`Request failed (${r.status})`);
  const reader = r.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) return;
    buffer += value;
    let end: number;
    while ((end = buffer.indexOf("\n\n")) >= 0) {
      const [event, data] = buffer.slice(0, end).split("\n");
      buffer = buffer.slice(end + 2);
      on(event.slice(7), JSON.parse(data.slice(6)));
    }
  }
}
