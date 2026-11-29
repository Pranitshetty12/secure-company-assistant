import { FormEvent, useState } from "react";
import { call, Directory } from "./api";
import { Notice, problem, sourceName, useData } from "./ui";

export function Access() {
  const { data, error } = useData<Directory>("/api/admin/directory");
  const [result, setResult] = useState<{ tone: "good" | "bad"; text: string } | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const submitter = (e.nativeEvent as SubmitEvent).submitter as HTMLButtonElement;
    const form = new FormData(e.currentTarget);
    const user = String(form.get("user"));
    const doc = String(form.get("doc"));
    const blocked = submitter.value === "revoke";
    const name = data?.people.find((p) => p.id === user)?.name ?? user;
    setBusy(true);
    setResult(null);
    try {
      await call("/api/admin/access", { user, doc_id: doc, blocked });
      const text = blocked
        ? `Revoked. ${name} can no longer open ${sourceName(doc)}. Answers that used it have been cut off.`
        : `Restored. The block on ${sourceName(doc)} for ${name} is gone. Their team permissions apply again.`;
      setResult({ tone: "good", text });
    } catch (x) {
      setResult({ tone: "bad", text: problem(x) });
    }
    setBusy(false);
  }

  return (
    <>
      <h1>Access</h1>
      {error && <Notice tone="bad">{error}</Notice>}
      {!data && !error && <p className="quiet">Loading people and documents…</p>}
      {data && (
        <form className="stack" onSubmit={submit}>
          <label>
            Person
            <select name="user" defaultValue="bob">
              {data.people.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
            </select>
          </label>
          <label>
            Document
            <input name="doc" list="documents" defaultValue="contract-Acme" required autoComplete="off" spellCheck={false} />
          </label>
          <datalist id="documents">
            {data.documents.map((d) => <option key={d.id} value={d.id}>{d.kind}</option>)}
          </datalist>
          {result && <Notice tone={result.tone}>{result.text}</Notice>}
          <div className="row">
            <button value="revoke" disabled={busy}>Revoke access</button>
            <button value="restore" className="plain" disabled={busy}>Restore access</button>
          </div>
          <p className="quiet small">
            Revoking takes effect before this page confirms it. Text a person has already seen cannot be recalled.
          </p>
        </form>
      )}
    </>
  );
}
