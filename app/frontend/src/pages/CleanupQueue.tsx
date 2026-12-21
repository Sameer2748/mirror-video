import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api";
import { ErrorBox } from "../ui";

type Row = {
  id: number; batch_id: number; show_name?: string; show_code?: string; number: number;
  state: string; progress?: number; message?: string; pod_name?: string;
};
type Machine = {
  name: string; status: string; gpu?: string; keep?: boolean; episode?: Row | null;
};
type Queue = {
  machines: Machine[]; working: Row[]; queued: Row[];
  elastic?: { queued?: number; in_flight?: number; max_gpu_slots?: number };
  gpu_error?: string;
};

export default function CleanupQueue() {
  const [q, setQ] = useState<Queue | null>(null);
  const [err, setErr] = useState<string | null>(null);
  useEffect(() => {
    const load = () => api.get<Queue>("/api/cleanup/queue").then(setQ).catch((e) => setErr(e.message));
    load();
    const t = setInterval(load, 2500);
    return () => clearInterval(t);
  }, []);

  const machines = q?.machines || [];
  const busy = machines.filter((m) => m.episode).length;
  const free = machines.filter((m) => (m.status || "").toUpperCase() === "RUNNING" && !m.episode).length;

  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h1>Cleaning queue</h1>
          <div className="page-sub">Which episodes have a cleaning machine, and which are still waiting for one.</div>
        </div>
      </div>
      <ErrorBox error={err} />
      {q?.gpu_error && <div className="warn">{q.gpu_error}</div>}
      <div className="stats">
        <div className="stat"><b>{busy}</b><span>episodes on a machine</span></div>
        <div className="stat"><b>{q?.queued.length ?? "—"}</b><span>queued, no machine yet</span></div>
        <div className="stat"><b>{free}</b><span>machines free</span></div>
        <div className="stat"><b>{q?.elastic?.max_gpu_slots ?? "—"}</b><span>machine cap</span></div>
      </div>

      <h3>Machines</h3>
      <table className="table">
        <thead><tr><th>Machine</th><th>Status</th><th>Episode</th><th>Now</th><th></th></tr></thead>
        <tbody>
          {machines.map((m) => (
            <tr key={m.name}>
              <td>{m.name.replace("subtitle-platform-", "")}{m.keep ? " · keep" : ""}</td>
              <td><span className={`chip ${m.episode ? "chip-blue" : "chip-grey"}`}>{m.episode ? "Cleaning" : (m.status || "—")}</span></td>
              <td>{m.episode ? <b>{m.episode.show_name || m.episode.show_code} · EP {m.episode.number}</b> : <span className="muted">none</span>}</td>
              <td className="muted small-text">{m.episode?.message || (m.episode ? `${Math.round((m.episode.progress || 0) * 100)}%` : "")}</td>
              <td className="right">{m.episode && <Link className="button small" to={`/cleanup/episodes/${m.episode.id}`}>Open</Link>}</td>
            </tr>
          ))}
          {!machines.length && <tr><td colSpan={5} className="muted">No cleaning machines listed.</td></tr>}
        </tbody>
      </table>

      <h3>On a machine</h3>
      <table className="table">
        <thead><tr><th>Show</th><th>Episode</th><th>Machine</th><th>Progress</th><th></th></tr></thead>
        <tbody>
          {(q?.working || []).map((e) => (
            <tr key={e.id}>
              <td><Link to={`/cleanup/shows/${e.batch_id}`}>{e.show_name || e.show_code}</Link></td>
              <td><b>EP {e.number}</b></td>
              <td>{(e.pod_name || "sending").replace("subtitle-platform-", "")}</td>
              <td style={{ width: 180 }}>
                <div className="bar"><div className="bar-fill" style={{ width: `${Math.round((e.progress || 0) * 100)}%` }} /></div>
                <div className="muted small-text">{e.message || e.state}</div>
              </td>
              <td className="right"><Link className="button small" to={`/cleanup/episodes/${e.id}`}>Open</Link></td>
            </tr>
          ))}
          {q && !q.working.length && <tr><td colSpan={5} className="muted">No episode is on a machine.</td></tr>}
        </tbody>
      </table>

      <h3>Queued</h3>
      <table className="table">
        <thead><tr><th>Show</th><th>Episode</th><th>Waiting</th><th></th></tr></thead>
        <tbody>
          {(q?.queued || []).map((e, i) => (
            <tr key={e.id}>
              <td><Link to={`/cleanup/shows/${e.batch_id}`}>{e.show_name || e.show_code}</Link></td>
              <td><b>EP {e.number}</b></td>
              <td className="muted small-text">#{i + 1} · {e.message || "waiting for a machine"}</td>
              <td className="right"><Link className="button small" to={`/cleanup/episodes/${e.id}`}>Open</Link></td>
            </tr>
          ))}
          {q && !q.queued.length && <tr><td colSpan={4} className="muted">Nothing is queued.</td></tr>}
        </tbody>
      </table>
    </div>
  );
}
