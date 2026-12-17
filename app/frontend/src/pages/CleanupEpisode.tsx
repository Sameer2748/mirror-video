import { useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api } from "../api";
import { ErrorBox } from "../ui";

type Episode = {
  id: number; number: number; show_code?: string; state: string; message?: string; reason?: string;
  hits?: number; flags?: number; cue_count?: number; frames_checked?: number; progress?: number;
  cleaned_url?: string; geometry_url?: string; qc_url?: string;
  public_cleaned?: string; public_geometry?: string; public_qc?: string; preview_url?: string;
  cleaned_key?: string; r2?: { configured?: boolean; cleaned_key?: string };
  caption_style?: string;
};

export default function CleanupEpisode() {
  const { eid } = useParams();
  const [ep, setEp] = useState<Episode | null>(null);
  const [err, setErr] = useState<string | null>(null);
  useEffect(() => {
    if (!eid) return;
    api.get<Episode>(`/api/cleanup/episodes/${eid}`).then(setEp).catch((e) => setErr(e.message));
  }, [eid]);
  const play = ep?.public_cleaned?.startsWith("http") ? ep.public_cleaned : (ep?.preview_url || ep?.cleaned_url || "");
  const r2ok = !!(ep?.public_cleaned?.startsWith("http"));
  return (
    <div className="page">
      <div className="page-head">
        <div>
          <Link to="/cleanup" className="muted small-text">← Cleanup</Link>
          <h1>Cleanup preview · {ep?.show_code || "—"} EP{ep?.number ?? eid}</h1>
          <div className="page-sub">
            Cleaned source video (burned-in captions removed). Stored on R2 so it is not lost if this Mac is wiped.
          </div>
        </div>
      </div>
      <ErrorBox error={err} />
      {!ep && !err && <div className="muted">Loading…</div>}
      {ep && (
        <>
          <div className="stats">
            <div className="stat"><b>{ep.state}</b><span>state</span></div>
            <div className="stat"><b>{ep.hits ?? "—"}</b><span>caption hits</span></div>
            <div className="stat"><b>{ep.cue_count ?? "—"}</b><span>frames</span></div>
            <div className="stat"><b>{ep.flags ?? 0}</b><span>QC flags</span></div>
            <div className="stat"><b>{ep.caption_style || "auto"}</b><span>mask style</span></div>
          </div>
          <div className="card" style={{ marginBottom: 22 }}>
            {play ? (
              <video key={play} controls playsInline preload="metadata"
                     src={play} style={{ width: "100%", maxHeight: 640, background: "#000", borderRadius: 8 }} />
            ) : (
              <div className="muted">No cleaned video yet. Start cleanup on the batch, then open this page.</div>
            )}
            {ep.message && <p className="muted small-text" style={{ marginTop: 10 }}>{ep.message}{ep.reason && ep.reason !== ep.message ? ` · ${ep.reason}` : ""}</p>}
          </div>
          <div className="card">
            <h3 style={{ marginTop: 0 }}>Files (R2)</h3>
            <p className="muted small-text">
              {r2ok ? "These links are on Cloudflare R2. Bookmark them — the GPU job folder can be deleted."
                    : "R2 is not configured or this episode still has only a local file."}
            </p>
            <div className="form" style={{ maxWidth: 720 }}>
              {r2ok && (
                <label>Public cleaned mp4
                  <input readOnly value={ep.public_cleaned} onFocus={(e) => e.target.select()} />
                </label>
              )}
              <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
                {ep.cleaned_url && <a className="button" href={ep.cleaned_url}>Play / download cleaned</a>}
                {ep.geometry_url && <a className="button ghost" href={ep.geometry_url}>geometry.json</a>}
                {ep.qc_url && <a className="button ghost" href={ep.qc_url}>qc.json</a>}
                {r2ok && <a className="button ghost" href={ep.public_cleaned} target="_blank" rel="noreferrer">Open R2 link</a>}
              </div>
              {ep.cleaned_key && <p className="muted small-text" style={{ marginTop: 12 }}>Object: <code>{ep.cleaned_key}</code></p>}
            </div>
          </div>
        </>
      )}
    </div>
  );
}
