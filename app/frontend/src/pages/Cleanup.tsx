import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api";
import { ErrorBox } from "../ui";

type Batch = {
  id: number; show_code?: string; show_name?: string; state: string; created?: number;
  episodes?: number; counts?: Record<string, number>;
};

const WORKING = ["QUEUED", "ASSIGNED", "RUNNING"];
const REVIEW = ["REVIEW", "NEEDS_REVIEW"];

function n(counts: Record<string, number> | undefined, keys: string[]) {
  return keys.reduce((a, k) => a + (counts?.[k] || 0), 0);
}

export default function Cleanup() {
  const [shows, setShows] = useState<Batch[] | null>(null);
  const [err, setErr] = useState<string | null>(null);
  useEffect(() => {
    const load = () => api.get<Batch[]>("/api/cleanup/batches").then(setShows).catch((e) => setErr(e.message));
    load();
    const t = setInterval(load, 3000);
    return () => clearInterval(t);
  }, []);

  const all = (shows || []).reduce((a, s) => {
    Object.entries(s.counts || {}).forEach(([k, v]) => { a[k] = (a[k] || 0) + v; });
    return a;
  }, {} as Record<string, number>);

  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h1>Subtitle cleaning</h1>
          <div className="page-sub">Create a show, upload the episode sheet, and open the show to see which episodes are cleaning or waiting.</div>
        </div>
        <Link to="/cleanup/new" className="button primary">+ New show</Link>
      </div>
      <ErrorBox error={err} />
      {shows && shows.length > 0 && (
        <div className="stats">
          <div className="stat"><b>{shows.length}</b><span>shows</span></div>
          <div className="stat"><b>{Object.values(all).reduce((a, b) => a + b, 0)}</b><span>episodes</span></div>
          <div className="stat"><b style={{ color: "var(--blue, #3b82f6)" }}>{n(all, WORKING)}</b><span>cleaning or queued</span></div>
          <div className="stat"><b style={{ color: "var(--violet)" }}>{n(all, REVIEW)}</b><span>need review</span></div>
          <div className="stat"><b style={{ color: "var(--green)" }}>{all.DONE || 0}</b><span>cleaned</span></div>
        </div>
      )}
      {shows && !shows.length && (
        <div className="empty">
          <p style={{ fontSize: 16, fontWeight: 600 }}>No cleaning shows yet.</p>
          <p className="muted">Name the show and upload a sheet with the episode number and the source video link.</p>
          <Link to="/cleanup/new" className="button primary">Create the first show</Link>
        </div>
      )}
      <div className="cards">
        {shows?.map((s) => {
          const c = s.counts || {};
          const total = s.episodes || Object.values(c).reduce((a, b) => a + b, 0);
          const name = s.show_name || s.show_code || `Show ${s.id}`;
          return (
            <Link key={s.id} to={`/cleanup/shows/${s.id}`} className="card show-card">
              <span className="card-art" />
              <div className="card-title">{name}</div>
              <div className="card-stats">
                <span>{total} episode{total === 1 ? "" : "s"}</span>
                {n(c, ["RUNNING", "ASSIGNED"]) ? <span className="chip chip-blue">{n(c, ["RUNNING", "ASSIGNED"])} cleaning</span> : null}
                {c.QUEUED ? <span className="chip chip-grey">{c.QUEUED} queued</span> : null}
                {n(c, REVIEW) ? <span className="chip chip-violet">{n(c, REVIEW)} to review</span> : null}
                {c.FAILED ? <span className="chip chip-red">{c.FAILED} failed</span> : null}
                {c.DONE ? <span className="chip chip-green">{c.DONE} cleaned</span> : null}
              </div>
            </Link>
          );
        })}
        {shows && shows.length > 0 && (
          <Link to="/cleanup/new" className="card card-new"><span className="plus">+</span><span>New show</span></Link>
        )}
      </div>
    </div>
  );
}
