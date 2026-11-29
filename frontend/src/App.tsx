import { useCallback, useEffect, useState } from "react";
import { Access } from "./Access";
import { Activity } from "./Activity";
import { ApiError, call, Config, Me, SIGNED_OUT } from "./api";
import { Approvals } from "./Approvals";
import { Ask } from "./Ask";
import { SignIn } from "./SignIn";
import { problem, useRoute } from "./ui";

const PAGES: Record<Me["role"], [path: string, label: string][]> = {
  support: [["ask", "Ask"], ["approvals", "Refunds"]],
  approver: [["approvals", "Refunds"], ["ask", "Ask"]],
  admin: [["access", "Access"], ["activity", "Activity"]],
};

export function App() {
  const [me, setMe] = useState<Me | null>(null);
  const [config, setConfig] = useState<Config | null>(null);
  const [failure, setFailure] = useState("");
  const [expired, setExpired] = useState(false);
  const route = useRoute();

  const refresh = useCallback(async () => {
    try {
      setMe(await call<Me>("/api/me"));
      setExpired(false);
    } catch (x) {
      if (!(x instanceof ApiError && x.status === 401)) throw x;
      setMe(null);
      setExpired(false);
    }
  }, []);

  const start = useCallback(() => {
    setFailure("");
    Promise.all([call<Config>("/api/config"), refresh()]).then(
      ([c]) => setConfig(c),
      (x) => setFailure(problem(x)),
    );
  }, [refresh]);
  useEffect(start, [start]);

  useEffect(() => {
    const out = () => setMe((was) => {
      if (was) setExpired(true);
      return null;
    });
    window.addEventListener(SIGNED_OUT, out);
    return () => window.removeEventListener(SIGNED_OUT, out);
  }, []);

  if (failure) {
    return (
      <main className="centered">
        <h1>Secure Company Assistant is not available</h1>
        <p>{failure}</p>
        <button onClick={start}>Try again</button>
      </main>
    );
  }
  if (!config) return null;
  if (!me) return <SignIn config={config} expired={expired} onDone={refresh} />;

  const pages = PAGES[me.role];
  const page = pages.some(([p]) => p === route[0]) ? route[0] : pages[0][0];

  async function signOut() {
    await call("/api/logout", {}).catch(() => undefined);
    window.location.hash = "";
    setMe(null);
    setExpired(false);
  }

  return (
    <div className="shell">
      <a className="skip" href="#content" onClick={(e) => {
        e.preventDefault();
        document.getElementById("content")?.focus();
      }}>
        Skip to content
      </a>
      <header className="rail">
        <p className="brand">Secure Company Assistant</p>
        <nav aria-label="Main">
          {pages.map(([path, label]) => (
            <a key={path} href={`#/${path}`} aria-current={page === path ? "page" : undefined}>{label}</a>
          ))}
        </nav>
        <div className="who">
          <span>{me.name}</span>
          <button className="link" onClick={() => void signOut()}>Sign out</button>
        </div>
      </header>
      <main id="content" tabIndex={-1}>
        {page === "ask" && <Ask key={me.id} me={me} config={config} />}
        {page === "approvals" && <Approvals key={me.id} me={me} selected={route[1]} />}
        {page === "access" && <Access />}
        {page === "activity" && <Activity />}
        {config.demo && <footer className="quiet small">Synthetic data and a fake payment provider. No real money moves.</footer>}
      </main>
    </div>
  );
}
