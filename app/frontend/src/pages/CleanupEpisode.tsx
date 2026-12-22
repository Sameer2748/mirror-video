import { useCallback, useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api } from "../api";
import { ErrorBox } from "../ui";

type Target = { id: number; number: number; code: string; status: string; same_show: boolean };

type Review = { id: number; cue_or_frame?: string; reason?: string; decision?: string | null; mask_version?: number };

type Episode = {
  id: number; batch_id?: number; number: number; show_code?: string; state: string; message?: string; reason?: string;
  hits?: number; flags?: number; cue_count?: number; frames_checked?: number; progress?: number;
  cleaned_url?: string; geometry_url?: string; qc_url?: string;
  public_cleaned?: string; public_geometry?: string; public_qc?: string; preview_url?: string;
  cleaned_key?: string; r2?: { configured?: boolean; cleaned_key?: string };
  caption_style?: string;
  job?: { attempt?: number; pod_name?: string; job_id?: string; started?: number };
  sheets?: Record<string, string>;
  reviews?: Review[];
};

const ACTIVE = ["QUEUED", "ASSIGNED", "RUNNING"];

export default function CleanupEpisode() {
  const { eid } = useParams();
  const [ep, setEp] = useState<Episode | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const load = useCallback(() => {
    if (!eid) return;
    api.get<Episode>(`/api/cleanup/episodes/${eid}`).then(setEp).catch((e) => setErr(e.message));
  }, [eid]);
  useEffect(() => { load(); }, [load]);
  useEffect(() => {
    if (!ep || !ACTIVE.includes(ep.state)) return;
    const t = setInterval(load, 10000);
    return () => clearInterval(t);
  }, [ep, load]);

  async function decide(rid: number, decision: string) {
    setBusy(true); setErr(null);
    try { await api.post(`/api/cleanup/reviews/${rid}/decision`, { decision }); load(); }
    catch (e: any) { setErr(e.message); } finally { setBusy(false); }
  }

  async function retry() {
    setBusy(true); setErr(null);
    try { await api.post(`/api/cleanup/episodes/${eid}/retry`); load(); }
    catch (e: any) { setErr(e.message); } finally { setBusy(false); }
  }

  async function cancel() {
    setBusy(true); setErr(null);
    try { await api.post(`/api/cleanup/episodes/${eid}/cancel`); load(); }
    catch (e: any) { setErr(e.message); } finally { setBusy(false); }
  }

  const play = ep?.public_cleaned?.startsWith("http") ? ep.public_cleaned : (ep?.preview_url || ep?.cleaned_url || "");
  const r2ok = !!(ep?.public_cleaned?.startsWith("http"));
  const open = (ep?.reviews || []).filter((r) => !r.decision);
  const masks = open.filter((r) => (r.reason || "").startsWith("mask:"));
  const leftovers = open.filter((r) => !(r.reason || "").startsWith("mask:"));
  const showVideo = ep && ["DONE", "REVIEW"].includes(ep.state);
  return (
    <div className="page">
      <div className="page-head">
        <div>
          <Link to={ep?.batch_id ? `/cleanup/shows/${ep.batch_id}` : "/cleanup"} className="muted small-text">← Show</Link>
          <h1>Cleanup · {ep?.show_code || "—"} EP{ep?.number ?? eid}</h1>
          <div className="page-sub">
            Burned-in subtitles removed on a subtitle-platform L40S. Every output is on R2.
          </div>
        </div>
      </div>
      <ErrorBox error={err} />
      {!ep && !err && <div className="muted">Loading…</div>}
      {ep && (
        <>
          <div className="stats">
            <div className="stat"><b>{ep.state}</b><span>state</span></div>
            <div className="stat"><b>{Math.round((ep.progress || 0) * 100)}%</b><span>progress</span></div>
            <div className="stat"><b>{ep.hits ?? "—"}</b><span>caption frames</span></div>
            <div className="stat"><b>{ep.cue_count ?? "—"}</b><span>frames</span></div>
            <div className="stat"><b>{ep.flags ?? 0}</b><span>leftover flags</span></div>
            <div className="stat"><b>{ep.job?.pod_name?.replace("subtitle-platform-", "") || "—"}</b><span>pod · try {ep.job?.attempt ?? 0}</span></div>
          </div>
          {ep.message && (
            <p className="muted small-text">{ep.message}{ep.reason && ep.reason !== ep.message ? ` · ${ep.reason}` : ""}</p>
          )}
          {["QUEUED", "ASSIGNED", "RUNNING", "NEEDS_REVIEW", "REVIEW"].includes(ep.state) && (
            <div className="row" style={{ gap: 8, marginBottom: 16 }}>
              <button className="small ghost" disabled={busy} onClick={cancel}>Cancel cleaning</button>
            </div>
          )}
          {["FAILED", "CANCELLED", "REVIEW", "NEEDS_REVIEW", "DONE"].includes(ep.state) && (
            <div className="row" style={{ gap: 8, marginBottom: 16 }}>
              <button className="small ghost" disabled={busy} onClick={retry}>Clean again from the start</button>
            </div>
          )}

          {!!masks.length && (
            <div className="card" style={{ marginBottom: 22 }}>
              <h3 style={{ marginTop: 0 }}>Masks need a person ({masks.length} ranges)</h3>
              <p className="muted small-text">
                Nothing is cleaned yet. Caption = clean these frames; Blank = leave them as they are (scene text).
                When every range is decided the masks are rebuilt on the pod and the episode is cleaned.
              </p>
              {ep.sheets?.["review.jpg"] && (
                <img src={ep.sheets["review.jpg"]} alt="frames to review" style={{ width: "100%", borderRadius: 8, marginBottom: 12 }} />
              )}
              <ReviewTable rows={masks} busy={busy} actions={[["caption", "Caption"], ["blank", "Blank"]]} onDecide={decide} />
            </div>
          )}

          {!!leftovers.length && (
            <div className="card" style={{ marginBottom: 22 }}>
              <h3 style={{ marginTop: 0 }}>Leftover check flagged {leftovers.length} ranges</h3>
              <p className="muted small-text">
                Source on the left, cleaned on the right. Approve when the cleaned frames are clean;
                Re-clean runs the whole episode again.
              </p>
              {ep.sheets?.["residual.jpg"] && (
                <img src={ep.sheets["residual.jpg"]} alt="flagged frames" style={{ width: "100%", borderRadius: 8, marginBottom: 12 }} />
              )}
              <ReviewTable rows={leftovers} busy={busy} actions={[["approve", "Approve"], ["reclean", "Re-clean"]]} onDecide={decide} />
            </div>
          )}

          <div className="card" style={{ marginBottom: 22 }}>
            {showVideo && play ? (
              <video key={play} controls playsInline preload="metadata"
                     src={play} style={{ width: "100%", maxHeight: 640, background: "#000", borderRadius: 8 }} />
            ) : (
              <div className="muted">No cleaned video yet.</div>
            )}
          </div>
          {ep.state === "DONE" && <UseInDub cid={ep.id} />}

          <div className="card">
            <h3 style={{ marginTop: 0 }}>Files (R2)</h3>
            <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
              {showVideo && ep.cleaned_url && <a className="button" href={ep.cleaned_url}>Play / download cleaned</a>}
              {showVideo && ep.geometry_url && <a className="button ghost" href={ep.geometry_url}>geometry.json</a>}
              {showVideo && ep.qc_url && <a className="button ghost" href={ep.qc_url}>leftover check</a>}
              {r2ok && <a className="button ghost" href={ep.public_cleaned} target="_blank" rel="noreferrer">Open R2 link</a>}
            </div>
            {ep.cleaned_key && <p className="muted small-text" style={{ marginTop: 12 }}>Object: <code>{ep.cleaned_key}</code></p>}
          </div>
        </>
      )}
    </div>
  );
}

function UseInDub({ cid }: { cid: number }) {
  const [rows, setRows] = useState<Target[] | null>(null);
  const [pick, setPick] = useState<number | null>(null);
  const [on, setOn] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  useEffect(() => {
    api.get<{ episodes: Target[] }>(`/api/cleanup-targets/${cid}`).then((r) => {
      setRows(r.episodes);
      const same = r.episodes.filter((x) => x.same_show);
      if (same.length === 1) setPick(same[0].id);
    }).catch((e) => setErr(e.message));
  }, [cid]);
  useEffect(() => {
    if (!pick) { setOn(false); return; }
    api.get<{ on: boolean; cleanup_episode_id?: number }>(`/api/episodes/${pick}/cleaned-source`)
      .then((r) => setOn(r.on && r.cleanup_episode_id === cid)).catch(() => setOn(false));
  }, [pick, cid]);
  async function change(use: boolean) {
    if (!pick) return;
    setBusy(true); setErr(null);
    try {
      if (use) await api.post(`/api/episodes/${pick}/cleaned-source`, { cleanup_episode_id: cid });
      else await api.del(`/api/episodes/${pick}/cleaned-source`);
      setOn(use);
    } catch (e: any) { setErr(e.message); } finally { setBusy(false); }
  }
  return (
    <div className="card" style={{ marginBottom: 22 }}>
      <h3 style={{ marginTop: 0 }}>Use in the dub episode</h3>
      <p className="muted small-text">
        The render then uses this cleaned video, zooms each shot by the cleaning data (up to 1.18×) and sizes the
        subtitle box over the repaired area. Matching, groups and scene edit do not change. Press Render in the editor after this.
      </p>
      <ErrorBox error={err} />
      {rows && !rows.length && <div className="muted">No dub episode has this number.</div>}
      {!!rows?.length && (
        <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
          <select value={pick ?? ""} disabled={busy} onChange={(e) => setPick(Number(e.target.value) || null)}>
            <option value="">Choose the show…</option>
            {rows.map((r) => <option key={r.id} value={r.id}>{r.code} EP{r.number} · {r.status}</option>)}
          </select>
          {on
            ? <button className="small ghost" disabled={busy} onClick={() => change(false)}>Go back to the original source</button>
            : <button className="small" disabled={busy || !pick} onClick={() => change(true)}>{busy ? "Switching…" : "Use this cleaned video"}</button>}
          {on && pick && <Link className="button ghost" to={`/episodes/${pick}`}>Open the episode</Link>}
        </div>
      )}
    </div>
  );
}

function ReviewTable({ rows, busy, actions, onDecide }: {
  rows: Review[]; busy: boolean; actions: [string, string][]; onDecide: (id: number, d: string) => void;
}) {
  return (
    <table className="table">
      <thead><tr><th>Frames</th><th>Why</th><th></th></tr></thead>
      <tbody>
        {rows.map((r) => (
          <tr key={r.id}>
            <td>{r.cue_or_frame}</td>
            <td className="small-text">{(r.reason || "").replace(/^(mask|leftover): /, "")}</td>
            <td className="right">
              {actions.map(([d, label], i) => (
                <button key={d} className={`small${i ? " ghost" : ""}`} disabled={busy} onClick={() => onDecide(r.id, d)}>{label}</button>
              ))}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}
