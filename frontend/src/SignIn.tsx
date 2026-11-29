import { FormEvent, useState } from "react";
import { call, Config } from "./api";
import { Notice, problem } from "./ui";

export function SignIn({ config, expired, onDone }: { config: Config; expired: boolean; onDone: () => Promise<void> }) {
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const form = new FormData(e.currentTarget);
    setBusy(true);
    setError("");
    try {
      await call("/api/login", { user: String(form.get("user")).trim(), password: form.get("password") });
      await onDone();
    } catch (x) {
      setError(problem(x));
      setBusy(false);
    }
  }

  return (
    <main className="signin">
      <div>
        <h1>Secure Company Assistant</h1>
        <p>Cited answers about invoices. Refunds that a second person approves.</p>
        <form onSubmit={submit}>
          <label>
            User name
            <input name="user" autoComplete="username" autoCapitalize="none" spellCheck={false} required autoFocus />
          </label>
          <label>
            Password
            <input name="password" type="password" autoComplete="current-password" required />
          </label>
          {error && <Notice tone="bad">{error}</Notice>}
          {expired && !error && <Notice tone="warn">You have been signed out. Sign in to continue.</Notice>}
          <button disabled={busy}>{busy ? "Signing in…" : "Sign in"}</button>
        </form>
        {config.demo && (
          <p className="quiet small">
            Demo with synthetic data. Sign in as alice, bob, carol, dan, erin or admin. The password is demo- followed by
            the name.
          </p>
        )}
      </div>
    </main>
  );
}
