import { useCallback, useEffect, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { api } from "../api";
import { ErrorBox, uploadFile } from "../ui";

type Episode = {
  id: number; number: number; state: string; message?: string; reason?: string; progress?: number;
  cleaned_url?: string; geometry_url?: string; job?: { pod_name?: string };
};
type Batch = {
  id: number; show_code?: string; show_name?: string; state: string;
  counts?: Record<string, number>; episodes?: Episode[];
};
type Review = { id: number; episode_id: number; number?: number; cue_or_frame?: string; reason?: string };

const LABEL: Record<string, [string, string]> = {
  IMPORTED: ["Ready", "grey"],
  QUEUED: ["Queued", "grey"],
  ASSIGNED: ["Cleaning", "blue"],
  RUNNING: ["Cleaning", "blue"],
  NEEDS_REVIEW: ["Needs review", "violet"],
  REVIEW: ["Needs review", "violet"],
  DONE: ["Cleaned", "green"],
  FAILED: ["Failed", "red"],
  CANCELLED: ["Cancelled", "grey"],
};

function chip(state: string) {
  const [label, color] = LABEL[state] || [state, "grey"];
  return <span className={`chip chip-${color}`}>{label}</span>;
}

export default function CleanupShow() {
  const { bid } = useParams();
  const nav = useNavigate();
  const [show, setShow] = useState<Batch | null>(null);
  const [reviews, setReviews] = useState<Review[]>([]);
  const [err, setErr] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [busy, setBusy] = useState("");
  const sheetRef = useRef<HTMLInputElement>(null);

  const load = useCallback(() => {
    if (!bid) return;
    api.get<Batch>(`/api/cleanup/batches/${bid}`).then(setShow).catch((e) => setErr(e.message));
    api.get<Review[]>("/api/cleanup/reviews").then(setReviews).catch(() => setReviews([]));
  }, [bid]);

  useEffect(() => { load(); }, [bid]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    const t = setInterval(() => {
      if (!bid) return;
      api.get<Batch>(`/api/cleanup/batches/${bid}`).then(setShow).catch(() => {});
    }, 2500);
    return () => clearInterval(t);
  }, [bid]);

  async function start() {
    if (!bid) return;
    setBusy("start"); setErr(null);
    try {
      await api.post(`/api/cleanup/batches/${bid}/start`);
      load();
    } catch (e: any) { setErr(e.message); } finally { setBusy(""); }
  }

  async function retry(eid: number) {
    setBusy(`retry-${eid}`); setErr(null);
    try { await api.post(`/api/cleanup/episodes/${eid}/retry`); load(); }
    catch (e: any) { setErr(e.message); } finally { setBusy(""); }
  }

  async function cancel(eid: number) {
    setBusy(`cancel-${eid}`); setErr(null);
    try { await api.post(`/api/cleanup/episodes/${eid}/cancel`); load(); }
    catch (e: any) { setErr(e.message); } finally { setBusy(""); }
  }

  async function removeEpisode(e: Episode) {
    if (!confirm(`Remove EP ${e.number} from this show?\n\nYou can add it again with a new sheet.`)) return;
    setBusy(`remove-${e.id}`); setErr(null);
    try { await api.del(`/api/cleanup/episodes/${e.id}`); load(); }
    catch (x: any) { setErr(x.message); } finally { setBusy(""); }
  }

  async function uploadSheet(file: File) {
    if (!bid) return;
    setBusy("sheet"); setErr(null); setNote(null);
    try {
      const r = await uploadFile<{ added: { number: number }[]; skipped: { reason: string }[]; bad: { row: number; error: string }[] }>(
        `/api/cleanup/batches/${bid}/sheet`, file);
      const added = (r.added || []).map((x) => x.number);
      const skipped = (r.skipped || []).map((x) => x.reason);
      const bad = (r.bad || []).map((x) => `row ${x.row}: ${x.error}`);
      setNote([
        added.length ? `Queued EP ${added.join(", ")}.` : "No new episodes were added.",
        skipped.length ? `Skipped: ${skipped.join("; ")}.` : "",
        bad.length ? `Not read: ${bad.join("; ")}.` : "",
      ].filter(Boolean).join(" "));
      load();
    } catch (e: any) { setErr(e.message); } finally { setBusy(""); }
  }

  async function removeShow() {
    if (!show) return;
    const name = show.show_name || show.show_code || `Show ${show.id}`;
    if (!confirm(`Remove ${name} from cleaning?\n\nThe show leaves this list. Cleaned files already stored are not deleted.`)) return;
    setBusy("remove"); setErr(null);
    try {
      await api.del(`/api/cleanup/batches/${show.id}`);
      nav("/cleanup");
    } catch (e: any) { setErr(e.message); setBusy(""); }
  }

  if (!show) return <div className="page">{err ? <ErrorBox error={err} /> : <div className="muted">Loading…</div>}</div>;

  const name = show.show_name || show.show_code || `Show ${show.id}`;
  const eps = show.episodes || [];
  const mine = reviews.filter((r) => eps.some((e) => e.id === r.episode_id));
  const waiting = eps.filter((e) => e.state === "IMPORTED" || e.state === "FAILED").length;
  const c = show.counts || {};

  return (
    <div className="page">
      <div className="crumbs"><Link to="/cleanup">Subtitle cleaning</Link> / {name}</div>
      <div className="page-head">
        <div>
          <h1>{name}</h1>
          <div className="page-sub">
            {eps.length} episode{eps.length === 1 ? "" : "s"}
            {c.RUNNING || c.ASSIGNED ? ` · ${(c.RUNNING || 0) + (c.ASSIGNED || 0)} cleaning` : ""}
            {c.QUEUED ? ` · ${c.QUEUED} queued` : ""}
            {c.DONE ? ` · ${c.DONE} cleaned` : ""}
          </div>
        </div>
        <div className="row">
          {waiting > 0 && (
            <button className="primary" disabled={!!busy} onClick={start}>
              {busy === "start" ? "Starting…" : "Start cleaning"}
            </button>
          )}
          <button className="button" disabled={!!busy} onClick={() => sheetRef.current?.click()}
            title="Episode number and Source video link. Same columns as a new show.">
            {busy === "sheet" ? "Reading the sheet…" : "Sheet upload"}
          </button>
          <input ref={sheetRef} type="file" accept=".csv,.xlsx,.xls" hidden
            onChange={(e) => { const f = e.target.files?.[0]; e.target.value = ""; if (f) uploadSheet(f); }} />
          <a className="button" href={`/api/cleanup/batches/${show.id}/results.xlsx`}>Download results sheet</a>
          <button className="ghost danger" disabled={!!busy} onClick={removeShow}>
            {busy === "remove" ? "Removing…" : "Remove show"}
          </button>
        </div>
      </div>
      <ErrorBox error={err} />
      {note && <div className="ok-box">{note}</div>}
      <div className="stats">
        <div className="stat"><b>{(c.RUNNING || 0) + (c.ASSIGNED || 0)}</b><span>cleaning</span></div>
        <div className="stat"><b>{c.QUEUED || 0}</b><span>queued</span></div>
        <div className="stat"><b style={{ color: "var(--violet)" }}>{(c.REVIEW || 0) + (c.NEEDS_REVIEW || 0)}</b><span>need review</span></div>
        <div className="stat"><b style={{ color: "var(--green)" }}>{c.DONE || 0}</b><span>cleaned</span></div>
      </div>
      <table className="table">
        <thead><tr><th>Episode</th><th>Status</th><th>Now</th><th>Progress</th><th>Files</th><th></th></tr></thead>
        <tbody>
          {eps.map((e) => (
            <tr key={e.id} className="clickable" onClick={() => nav(`/cleanup/episodes/${e.id}`)}>
              <td><b>EP {e.number}</b></td>
              <td>{chip(e.state)}</td>
              <td className="muted small-text">{e.message || e.reason || (e.job?.pod_name ? e.job.pod_name.replace("subtitle-platform-", "") : "")}</td>
              <td style={{ width: 160 }}>
                {["ASSIGNED", "RUNNING", "QUEUED"].includes(e.state) && (
                  <div className="bar"><div className="bar-fill" style={{ width: `${Math.round((e.progress || 0) * 100)}%` }} /></div>
                )}
              </td>
              <td className="small-text" onClick={(ev) => ev.stopPropagation()}>
                {e.state === "DONE" || e.state === "REVIEW" ? (
                  <>
                    {e.cleaned_url && <a href={e.cleaned_url}>cleaned video</a>}
                    {e.cleaned_url && e.geometry_url ? " · " : ""}
                    {e.geometry_url && <a href={e.geometry_url}>cleaning data</a>}
                  </>
                ) : "—"}
              </td>
              <td className="right" onClick={(ev) => ev.stopPropagation()}>
                <Link className="button small" to={`/cleanup/episodes/${e.id}`}>Open</Link>
                {e.state === "FAILED" && <button className="small" disabled={!!busy} onClick={() => retry(e.id)}>Retry</button>}
                {["FAILED", "CANCELLED"].includes(e.state) && (
                  <button className="small ghost danger" disabled={!!busy} onClick={() => removeEpisode(e)}>Remove</button>
                )}
                {["QUEUED", "ASSIGNED", "RUNNING", "NEEDS_REVIEW", "REVIEW"].includes(e.state) && (
                  <button className="small ghost" disabled={!!busy} onClick={() => cancel(e.id)}>Cancel</button>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {!!mine.length && (
        <div className="card" style={{ marginTop: 22 }}>
          <h3 style={{ marginTop: 0 }}>Needs a look</h3>
          <table className="table">
            <thead><tr><th>Episode</th><th>Frames</th><th>Why</th><th></th></tr></thead>
            <tbody>
              {mine.map((r) => (
                <tr key={r.id}>
                  <td>EP {r.number}</td>
                  <td>{r.cue_or_frame}</td>
                  <td className="small-text">{r.reason}</td>
                  <td className="right"><Link className="button small" to={`/cleanup/episodes/${r.episode_id}`}>Open</Link></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
