import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { App } from "./App";
import { parseEvents, Proposal } from "./api";

type Reply = { status?: number; body?: unknown; stream?: string[] };
let routes: Record<string, (body: unknown) => Reply>;
let sent: { path: string; body: unknown }[];

const proposal: Proposal = {
  id: "p1", invoice_id: "1042", line_id: "1042-1", error_type: "OVERCHARGE", amount: "25.00", currency: "USD",
  recipient_ref: "acct_acme", requester: "alice", approver: null, reason: "", state: "PROPOSED", hash: "a".repeat(64),
  note: null, sources: ["invoice-1042"], created_at: "2026-11-29T10:00:00Z", expires_at: "2026-11-30T10:00:00Z",
};
const signIn = (id: string, role: string) => (routes["/api/me"] = () => ({ body: { id, name: id, role } }));

beforeEach(() => {
  HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  HTMLDialogElement.prototype.close = function () { this.open = false; };
  window.location.hash = "";
  sent = [];
  routes = {
    "/api/config": () => ({ body: { demo: false, comparison: false } }),
    "/api/me": () => ({ status: 401, body: { detail: "sign in first" } }),
    "/api/proposals": () => ({ body: [] }),
  };
  vi.stubGlobal("fetch", async (path: string, init?: RequestInit) => {
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    if (init?.method === "POST") sent.push({ path, body });
    const r = routes[path]?.(body) ?? { status: 404, body: { detail: "not found" } };
    if (r.stream) {
      const bytes = r.stream.map((s) => new TextEncoder().encode(s));
      return new Response(new ReadableStream({ start: (c) => { bytes.forEach((b) => c.enqueue(b)); c.close(); } }));
    }
    return new Response(JSON.stringify(r.body), { status: r.status ?? 200 });
  });
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

const claim = (text: string, cites: string[]) => `event: claim\ndata: ${JSON.stringify({ text, cites })}\n\n`;

async function askAs(stream: string[]) {
  signIn("bob", "support");
  routes["/api/ask"] = () => ({ stream });
  render(<App />);
  await userEvent.type(await screen.findByLabelText("Question"), "Why is 1042 wrong?{Enter}");
}

test("events split across chunks are reassembled", () => {
  const whole = claim("A", ["d"]) + "event: done\ndata: {}\n\n";
  const [first, rest] = parseEvents(whole.slice(0, 20));
  const [second] = parseEvents(rest + whole.slice(20));
  expect(first).toEqual([]);
  expect(second.map((e) => e.type)).toEqual(["claim", "done"]);
});

test("a wrong password is explained and a right one opens the app", async () => {
  routes["/api/login"] = (b) =>
    (b as { password: string }).password === "good" ? { body: {} } : { status: 401, body: { detail: "wrong user or password" } };
  render(<App />);
  await userEvent.type(await screen.findByLabelText("User name"), "bob");
  await userEvent.type(screen.getByLabelText("Password"), "bad{Enter}");
  expect((await screen.findByRole("alert")).textContent).toBe("Wrong user or password.");
  await userEvent.clear(screen.getByLabelText("Password"));
  signIn("bob", "support");
  await userEvent.type(screen.getByLabelText("Password"), "good{Enter}");
  await screen.findByLabelText("Question");
});

test("each claim shows its source", async () => {
  await askAs([claim("Line charges 53.50.", ["invoice-1042"]), "event: done\ndata: {}\n\n"]);
  const item = (await screen.findByText("Line charges 53.50.")).closest("li")!;
  within(item).getByRole("button", { name: "Invoice 1042" });
});

test("a revoked answer says it stopped", async () => {
  await askAs([claim("One.", ["d"]), 'event: stopped\ndata: {"message":"Stopped: your access changed."}\n\n']);
  expect((await screen.findByRole("alert")).textContent).toContain("your access changed");
});

test("a dropped connection is not shown as a complete answer", async () => {
  await askAs([claim("One.", ["d"])]);
  expect((await screen.findByRole("alert")).textContent).toContain("before the answer finished");
});

test("document text is shown as text, never as markup", async () => {
  await askAs([claim("<img src=x onerror=alert(1)>", ["d"]), "event: done\ndata: {}\n\n"]);
  await screen.findByText("<img src=x onerror=alert(1)>");
  expect(document.querySelector("img")).toBeNull();
});

test("approving sends exactly the hash that was reviewed, after confirmation", async () => {
  signIn("carol", "approver");
  let current = proposal;
  routes["/api/proposals"] = () => ({ body: [current] });
  routes["/api/proposals/p1/decide"] = () => ({ status: 409, body: { detail: "the proposal changed; review it again" } });
  render(<App />);
  await userEvent.click(await screen.findByRole("button", { name: "Approve refund" }));
  expect(sent).toEqual([]);
  const dialog = screen.getByRole("dialog", { name: "Approve refund" });
  expect(dialog.textContent).toContain("$25.00 to acct_acme");
  current = { ...proposal, amount: "99.00", hash: "b".repeat(64) };
  await userEvent.click(within(dialog).getByRole("button", { name: "Approve refund" }));
  expect(sent).toEqual([{ path: "/api/proposals/p1/decide", body: { hash: proposal.hash, approve: true } }]);
  expect((await screen.findByRole("alert")).textContent).toContain("proposal changed");
});

test("the requester cannot approve their own refund", async () => {
  signIn("alice", "support");
  window.location.hash = "#/approvals";
  routes["/api/proposals"] = () => ({ body: [proposal] });
  render(<App />);
  await screen.findByText(/someone else must approve/);
  expect(screen.queryByRole("button", { name: "Approve refund" })).toBeNull();
});

test("people without the role do not see admin pages", async () => {
  signIn("bob", "support");
  window.location.hash = "#/access";
  render(<App />);
  await screen.findByLabelText("Question");
  expect(screen.queryByRole("link", { name: "Access" })).toBeNull();
});

test("an expired session returns to sign in", async () => {
  signIn("carol", "approver");
  routes["/api/proposals"] = () => ({ status: 401, body: { detail: "sign in first" } });
  render(<App />);
  await waitFor(() => screen.getByText(/You have been signed out/));
});

test("a server failure offers a retry", async () => {
  routes["/api/config"] = () => ({ status: 503, body: { detail: "permissions cannot be verified" } });
  render(<App />);
  await screen.findByText("Permissions cannot be verified.");
  routes["/api/config"] = () => ({ body: { demo: false, comparison: false } });
  await userEvent.click(screen.getByRole("button", { name: "Try again" }));
  await screen.findByLabelText("User name");
});
