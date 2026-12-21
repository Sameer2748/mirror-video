import { useEffect, useState } from "react";
import { Link, Navigate, NavLink, Route, Routes, useLocation } from "react-router-dom";
import { api, auth, isManas, onSignedOut, Show, useLive, User } from "./api";
import Shows from "./pages/Shows";
import NewShow from "./pages/NewShow";
import ShowPage from "./pages/Show";
import NewEpisode from "./pages/NewEpisode";
import BulkNew from "./pages/BulkNew";
import BulkStatus from "./pages/BulkStatus";
import EpisodePage from "./pages/Episode";
import Editor from "./pages/Editor";
import Renders from "./pages/Renders";
import Settings from "./pages/Settings";
import Login from "./pages/Login";
import Accounts from "./pages/Accounts";
import Cleanup from "./pages/Cleanup";
import CleanupNew from "./pages/CleanupNew";
import CleanupShow from "./pages/CleanupShow";
import CleanupQueue from "./pages/CleanupQueue";
import CleanupEpisode from "./pages/CleanupEpisode";

type AiStatus = {
  configured: boolean; model?: string; spend?: number; max_budget?: number; error?: string;
  credits_left?: number; credits_used?: number; credits_total?: number;
  hour_cap?: { hold?: boolean; paused?: boolean; processing_off?: boolean; hour_usd?: number; hour_eps?: number; usd_cap?: number;
               eps_cap?: number; reason?: string | null; message?: string | null; paused_by?: string | null };
  runpod?: { balance?: number; spend_per_hr?: number; lifetime?: number;
             cpu?: { running: number; idle: number }; gpu?: { running: number; idle: number } };
};

function money(n?: number | null, d = 2) {
  if (n == null || Number.isNaN(Number(n))) return null;
  return Number(n).toFixed(d);
}

function AiBadge() {
  const [s, setS] = useState<AiStatus | null>(null);
  useEffect(() => {
    const load = () => api.get<AiStatus>("/api/ai/status").then(setS).catch(() => setS(null));
    load();
    const t = setInterval(load, 60000);
    return () => clearInterval(t);
  }, []);
  if (!s) return null;
  const chips = [];
  if (!s.configured) {
    chips.push(<span key="ai" className="chip chip-grey" title="No AI gateway key in app/.env">AI off</span>);
  } else {
    const used = money(s.spend);
    const left = money(s.credits_left);
    const tot = money(s.credits_total, 0);
    const label = left != null
      ? `Claude · $${used ?? "?"} used · $${left} left`
      : used != null ? `Claude · $${used}${s.max_budget ? ` / $${money(s.max_budget)}` : ""}` : "Claude";
    const title = s.error || [
      s.model && `this key, all time (not daily): $${used}`,
      tot && s.credits_used != null && `account credits $${money(s.credits_used)} / $${tot}`,
    ].filter(Boolean).join(" · ");
    chips.push(<span key="ai" className={`chip ${s.error || (s.credits_left != null && s.credits_left < 50) ? "chip-red" : "chip-green"}`} title={title}>{label}</span>);
  }
  const rp = s.runpod;
  if (rp && (rp.balance != null || rp.spend_per_hr != null)) {
    const bal = money(rp.balance);
    const hr = money(rp.spend_per_hr);
    const cpu = rp.cpu, gpu = rp.gpu;
    const boxes = [cpu && `${cpu.running} CPU`, gpu && gpu.running ? `${gpu.running} GPU` : null].filter(Boolean).join(", ");
    chips.push(
      <span key="rp" className={`chip ${rp.balance != null && rp.balance < 20 ? "chip-red" : "chip-green"}`}
            title={`RunPod prepaid balance. Lifetime $${money(rp.lifetime) ?? "?"}. Now $${hr ?? "0"}/hr.`}>
        RunPod{bal != null ? ` · $${bal} left` : ""}{hr != null && Number(hr) > 0 ? ` · $${hr}/hr` : ""}{boxes ? ` · ${boxes}` : ""}
      </span>
    );
  }
  return <span className="spend-badges">{chips}</span>;
}

const HOUR_CAP_BANNER_MS = 3 * 60 * 1000;

function HourCapBanner() {
  const [s, setS] = useState<AiStatus | null>(null);
  const [hide, setHide] = useState(false);
  useEffect(() => {
    const load = () => api.get<AiStatus>("/api/ai/status").then(setS).catch(() => setS(null));
    load();
    const t = setInterval(load, 20000);
    return () => clearInterval(t);
  }, []);
  const cap = s?.hour_cap;
  const key = cap?.hold ? (cap.reason || cap.message || "hold") : "";
  useEffect(() => {
    if (!key) { setHide(false); return; }
    const sk = `hour-cap-shown:${key}`;
    let started = Number(sessionStorage.getItem(sk) || 0);
    if (!started) {
      started = Date.now();
      sessionStorage.setItem(sk, String(started));
    }
    const left = HOUR_CAP_BANNER_MS - (Date.now() - started);
    if (left <= 0) { setHide(true); return; }
    setHide(false);
    const t = setTimeout(() => setHide(true), left);
    return () => clearTimeout(t);
  }, [key]);
  if (cap?.paused) return null;
  if (!cap?.hold || !cap.message || hide) return null;
  return <div className="error hour-cap-banner">{cap.message}</div>;
}

function PauseBanner() {
  const [s, setS] = useState<AiStatus | null>(null);
  useEffect(() => {
    const load = () => api.get<AiStatus>("/api/ai/status").then(setS).catch(() => setS(null));
    load();
    const t = setInterval(load, 20000);
    return () => clearInterval(t);
  }, []);
  const cap = s?.hour_cap;
  if (!cap?.paused) return null;
  return <div className="error hour-cap-banner">{cap.message || "Processing is off. Episodes can still queue until Sameer turns processing on."}</div>;
}

export function BrandMark() {
  return (
    <span className="brand-mark">
      <svg viewBox="0 0 16 16"><path d="M5 3.2l8 4.8-8 4.8z" fill="#fff" /></svg>
    </span>
  );
}

function WhoAmI({ me, onOut }: { me: User | null; onOut: () => void }) {
  if (!me) return null;
  return (
    <div className="who">
      <span className="who-name" title={`Signed in as ${me.username}${me.role === "admin" ? " (owner)" : ""}`}>
        <span className="who-dot">{(me.name || me.username).slice(0, 1).toUpperCase()}</span>
        <span className="grow">{me.name || me.username}</span>
      </span>
      <button className="small ghost" onClick={onOut}>Sign out</button>
    </div>
  );
}

function ProcessingSwitch() {
  const [paused, setPaused] = useState<boolean | null>(null);
  const [busy, setBusy] = useState(false);
  const load = () => api.get<AiStatus>("/api/ai/status").then((s) => setPaused(!!s.hour_cap?.paused)).catch(() => {});
  useEffect(() => {
    load();
    const t = setInterval(load, 20000);
    return () => clearInterval(t);
  }, []);
  async function toggle() {
    if (paused == null || busy) return;
    const next = !paused;
    if (next && !confirm("Turn processing off? People can still add shows from a sheet. Episodes wait in the queue and OpenRouter is not spent until Sameer turns processing on.")) return;
    setBusy(true);
    try {
      const r = await api.post<{ paused: boolean }>("/api/queue/pause", { paused: next });
      setPaused(!!r.paused);
    } catch { /* keep last */ }
    setBusy(false);
  }
  if (paused == null) return null;
  return (
    <button className={`nav-item processing-switch ${paused ? "is-off" : ""}`} onClick={toggle} disabled={busy}
      title={paused ? "Processing is off. Sheet uploads still queue." : "Processing is on. Click to hold the queue."}>
      {paused ? "⏸ Processing off" : "▶ Processing on"}
    </button>
  );
}

function Sidebar({ me, onOut }: { me: User | null; onOut: () => void }) {
  const [shows, setShows] = useState<Show[]>([]);
  const [active, setActive] = useState(0);
  const manas = isManas(me);
  const load = () => {
    api.get<Show[]>("/api/shows").then(setShows).catch(() => {});
    if (!manas) { setActive(0); return; }
    api.get<{ status: string }[]>("/api/renders?limit=20").then((r) => setActive(r.filter((x) => x.status === "running" || x.status === "waiting").length)).catch(() => {});
  };
  useEffect(() => { load(); }, [manas]); // eslint-disable-line react-hooks/exhaustive-deps
  useLive((e) => { if (e.kind === "episode_status") load(); });
  const { pathname } = useLocation();
  useEffect(() => { load(); }, [pathname, manas]); // eslint-disable-line react-hooks/exhaustive-deps
  return (
    <aside className="side">
      <Link to="/" className="brand"><BrandMark /><span>Mirror Video<small>review · edit · render</small></span></Link>
      <NavLink to="/" end className="nav-item">◫ All shows</NavLink>
      <NavLink to="/shows/new" className="nav-item">＋ New show</NavLink>
      {manas && <NavLink to="/cleanup" className="nav-item">▣ Cleaning</NavLink>}
      {manas && <NavLink to="/cleanup/queue" className="nav-item">▤ Cleaning queue</NavLink>}
      {manas && <NavLink to="/renders" className="nav-item">▤ Render queue{active ? <><span className="grow" /><span className="chip chip-blue" style={{ padding: "1px 7px" }}>{active}</span></> : null}</NavLink>}
      {manas && <NavLink to="/account" className="nav-item">◉ Accounts</NavLink>}
      <NavLink to="/settings" className="nav-item">⚙ Settings</NavLink>
      {manas && <ProcessingSwitch />}
      {shows.length > 0 && <div className="side-label">Shows</div>}
      <div className="side-shows">
      {shows.map((s) => {
        const c = s.episode_counts || {};
        const wait = (c.review || 0) + (c.needs_input || 0);
        return (
          <NavLink key={s.id} to={`/shows/${s.id}`} className="nav-item">
            <span className="dot" /><span className="code">{s.code}</span>
            <span className="grow" />
            {wait ? <span className="chip chip-violet" style={{ padding: "1px 7px" }}>{wait}</span> : null}
          </NavLink>
        );
      })}
      </div>
      <div className="side-foot"><AiBadge /><WhoAmI me={me} onOut={onOut} /><div className="built-by">Built by Sameer</div></div>
    </aside>
  );
}

export default function App() {
  const { pathname } = useLocation();
  const [me, setMe] = useState<User | null>(null);
  const [need, setNeed] = useState<boolean | null>(null);      // null = we have not asked the server yet
  useEffect(() => { window.scrollTo(0, 0); }, [pathname]);
  useEffect(() => {
    auth.me().then((m) => { setMe(m.user); setNeed(m.required && !m.user); })
      .catch(() => { setMe(null); setNeed(true); });
    onSignedOut(() => { setMe(null); setNeed(true); });
    return () => onSignedOut(null);
  }, []);
  async function signOut() {
    try { await auth.logout(); } catch { /* the cookie is gone either way */ }
    setMe(null); setNeed(true);
  }

  if (need === null) return <div className="signin"><div className="muted">…</div></div>;
  if (need) return <Login onDone={(u) => { setMe(u); setNeed(false); }} />;
  if (/^\/episodes\/\d+\/editor/.test(pathname)) {
    return <Routes><Route path="/episodes/:eid/editor" element={<Editor />} /></Routes>;
  }
  return (
    <div className="app">
      <Sidebar me={me} onOut={signOut} />
      <main className="main">
        <div className="main-body">
          <PauseBanner />
          <HourCapBanner />
          <Routes>
            <Route path="/" element={<Shows />} />
            <Route path="/shows/new" element={<NewShow />} />
            <Route path="/renders" element={isManas(me) ? <Renders /> : <Navigate to="/" replace />} />
            <Route path="/account" element={isManas(me) ? <Accounts me={me} onMe={setMe} /> : <Navigate to="/" replace />} />
            <Route path="/cleanup" element={isManas(me) ? <Cleanup /> : <Navigate to="/" replace />} />
            <Route path="/cleanup/new" element={isManas(me) ? <CleanupNew /> : <Navigate to="/" replace />} />
            <Route path="/cleanup/queue" element={isManas(me) ? <CleanupQueue /> : <Navigate to="/" replace />} />
            <Route path="/cleanup/shows/:bid" element={isManas(me) ? <CleanupShow /> : <Navigate to="/" replace />} />
            <Route path="/cleanup/episodes/:eid" element={isManas(me) ? <CleanupEpisode /> : <Navigate to="/" replace />} />
            <Route path="/settings" element={<Settings me={me} />} />
            <Route path="/shows/:sid" element={<ShowPage />} />
            <Route path="/shows/:sid/new-episode" element={<NewEpisode />} />
            <Route path="/shows/:sid/bulk/:bid" element={<BulkStatus />} />
            <Route path="/shows/:sid/bulk" element={<BulkNew />} />
            <Route path="/episodes/:eid" element={<EpisodePage />} />
            <Route path="/episodes/:eid/:tab" element={<EpisodePage />} />
            <Route path="*" element={<div className="page"><h1>Not found</h1><Link to="/">Back to shows</Link></div>} />
          </Routes>
        </div>
        <div className="built-by page-built">Built by Sameer</div>
      </main>
    </div>
  );
}
