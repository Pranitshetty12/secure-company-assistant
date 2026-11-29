import { FormEvent, KeyboardEvent, useEffect, useRef, useState } from "react";
import { ApiError, ask, call, Claim, Config, Me, PlainHit } from "./api";
import { Notice, problem, SourceReader, sourceName } from "./ui";

const EXAMPLES = ["Why is invoice 1042 wrong?", "Why is invoice 1048 wrong? Prepare a refund if needed."];
type Phase = "idle" | "working" | "done" | "stopped";

export function Ask({ me, config }: { me: Me; config: Config }) {
  const [question, setQuestion] = useState("");
  const [asked, setAsked] = useState("");
  const [claims, setClaims] = useState<Claim[]>([]);
  const [phase, setPhase] = useState<Phase>("idle");
  const [message, setMessage] = useState("");
  const [source, setSource] = useState<string | null>(null);
  const [compare, setCompare] = useState(false);
  const [plain, setPlain] = useState<PlainHit[] | null>(null);
  const running = useRef<AbortController | null>(null);
  useEffect(() => () => running.current?.abort(), []);

  async function run(text: string) {
    running.current?.abort();
    const mine = new AbortController();
    running.current = mine;
    setAsked(text);
    setClaims([]);
    setPlain(null);
    setMessage("");
    setPhase("working");
    if (compare) {
      call<{ hits: PlainHit[] }>("/api/demo/plain-rag", { question: text }, mine.signal).then(
        (r) => setPlain(r.hits),
        () => setPlain(null),
      );
    }
    try {
      await ask(
        text,
        (e) => {
          if (mine.signal.aborted) return;
          if (e.type === "claim") setClaims((c) => [...c, e.claim]);
          else if (e.type === "done") setPhase("done");
          else {
            setPhase("stopped");
            setMessage(e.message);
          }
        },
        mine.signal,
      );
    } catch (x) {
      if (mine.signal.aborted || (x instanceof ApiError && x.status === 401)) return;
      setPhase("stopped");
      setMessage(problem(x));
    }
  }

  function submit(e: FormEvent) {
    e.preventDefault();
    if (!question.trim()) return;
    void run(question.trim());
    setQuestion("");
  }

  function onKey(e: KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) submit(e);
  }

  const stop = () => {
    running.current?.abort();
    setPhase("stopped");
    setMessage("You stopped this answer.");
  };
  const proposed = claims.some((c) => c.text.includes("refund proposal of"));

  return (
    <>
      <h1>Ask about an invoice</h1>
      <form className="ask" onSubmit={submit}>
        <label className="sr" htmlFor="question">Question</label>
        <textarea
          id="question"
          rows={2}
          maxLength={2000}
          placeholder="Ask about an invoice number"
          value={question}
          onChange={(e) => setQuestion(e.target.value)}
          onKeyDown={onKey}
        />
        <div className="row">
          {phase === "working" ? (
            <button type="button" className="plain" onClick={stop}>Stop</button>
          ) : (
            <button disabled={!question.trim()}>Ask</button>
          )}
          {config.comparison && (
            <label className="check">
              <input type="checkbox" checked={compare} onChange={(e) => setCompare(e.target.checked)} />
              Compare with unprotected search
            </label>
          )}
        </div>
      </form>

      {phase === "idle" && (
        <div className="empty">
          <p>Answers use only documents {me.name} can open. Each statement shows its source.</p>
          <ul>
            {EXAMPLES.map((x) => (
              <li key={x}>
                <button
                  className="link"
                  onClick={() => void run(x)}
                >
                  {x}
                </button>
              </li>
            ))}
          </ul>
        </div>
      )}

      {phase !== "idle" && (
        <section aria-label="Answer" aria-busy={phase === "working"}>
          <h2 className="asked">{asked}</h2>
          <div className={plain ? "answer with-compare" : "answer"}>
            <div>
              <ol className="claims" aria-live="polite">
                {claims.map((c, i) => (
                  <li key={i}>
                    <p>{c.text}</p>
                    <div className="margin">
                      {c.cites.map((id) => (
                        <button key={id} className="link" onClick={() => setSource(id)}>
                          {sourceName(id)}
                        </button>
                      ))}
                    </div>
                  </li>
                ))}
              </ol>
              {phase === "working" && <p className="quiet working">Checking what {me.name} can open</p>}
              {phase === "stopped" && <div className="cut"><Notice tone="bad">{message}</Notice></div>}
              {phase === "done" && proposed && (
                <p><a href="#/approvals">See the refund proposal</a></p>
              )}
            </div>
            {plain && <Comparison hits={plain} name={me.name} />}
          </div>
        </section>
      )}
      <SourceReader id={source} onClose={() => setSource(null)} />
    </>
  );
}

function Comparison({ hits, name }: { hits: PlainHit[]; name: string }) {
  const leaked = hits.filter((h) => h.leaked).length;
  return (
    <aside className="compare" aria-label="Unprotected search">
      <h3>Unprotected search</h3>
      <p>
        {leaked === 0
          ? `Returned nothing ${name} cannot open this time.`
          : `Returned ${leaked} of ${hits.length} documents ${name} cannot open.`}
      </p>
      <ul>
        {hits.map((h) => (
          <li key={h.doc_id} className={h.leaked ? "leak" : undefined}>
            {sourceName(h.doc_id)}
            {h.leaked && <span> not allowed</span>}
          </li>
        ))}
      </ul>
    </aside>
  );
}
