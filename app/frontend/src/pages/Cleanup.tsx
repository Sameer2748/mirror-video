import { useCallback, useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api";
import { ErrorBox, uploadFile } from "../ui";

type Status = {
  r2: { configured: boolean; bucket?: string };
  gpu: { attached: boolean; name?: string; pods?: { name: string; status: string; gpu?: string; keep?: boolean }[]; keep_1?: string; error?: string };
  counts: Record<string, number>;
  batches: number;
  engine: string;
  caption_styles?: { id: string; label: string }[];
  note?: string;
  elastic?: { want?: number; queued?: number; in_flight?: number; max_gpu_slots?: number; idle_grace_s?: number };
};
type Episode = {
  id: number; number: number; state: string; show_code?: string; message?: string; reason?: string;
  progress?: number; flags?: number; hits?: number; cleaned_url?: string; geometry_url?: string; qc_url?: string;
  public_cleaned?: string; caption_style?: string;
};
type Batch = {
  id: number; show_code?: string; state: string; created?: number; counts?: Record<string, number>;
  episodes?: Episode[];
  policy?: { caption_style?: string; max_seconds?: number };
};
type Review = { id: number; episode_id: number; show_code?: string; number?: number; cue_or_frame?: string; reason?: string };

function chipFor(state: string) {
  const s = (state || "").toUpperCase();
  if (s === "DONE") return "chip-green";
  if (s === "FAILED" || s === "CANCELLED") return "chip-red";
  if (s === "REVIEW" || s === "NEEDS_REVIEW") return "chip-violet";
  if (s === "RUNNING" || s === "ASSIGNED") return "chip-blue";
  return "chip-grey";
}

export default function Cleanup() {
  const [st, setSt] = useState<Status | null>(null);
  const [batches, setBatches] = useState<Batch[]>([]);
  const [open, setOpen] = useState<Batch | null>(null);
  const [reviews, setReviews] = useState<Review[]>([]);
  const [err, setErr] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [busy, setBusy] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const [preview, setPreview] = useState<any>(null);
  const [tab, setTab] = useState("");
  const [showId, setShowId] = useState("");
  const [allowFile, setAllowFile] = useState(false);
  const [clipS, setClipS] = useState("10");
  const [clipFiles, setClipFiles] = useState<File[]>([]);
  const [captionStyle, setCaptionStyle] = useState("auto");
  const [detected, setDetected] = useState<{ style: string; label: string } | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);
  const detectRef = useRef<HTMLInputElement>(null);

  const load = useCallback(() => {
    api.get<Status>("/api/cleanup/status").then(setSt).catch((e) => setErr(e.message));
    api.get<Batch[]>("/api/cleanup/batches").then(setBatches).catch(() => setBatches([]));
    api.get<Review[]>("/api/cleanup/reviews").then(setReviews).catch(() => setReviews([]));
  }, []);
  useEffect(load, [load]);
  useEffect(() => {
    if (!open) return;
    const t = setInterval(() => {
      api.get<Batch>(`/api/cleanup/batches/${open.id}`).then(setOpen).catch(() => {});
      load();
    }, 2000);
    return () => clearInterval(t);
  }, [open?.id, load]);

  async function previewSheet(f: File) {
    setBusy("preview"); setErr(null); setNote(null);
    try {
      const r = await uploadFile<any>("/api/cleanup/imports", f);
      setPreview(r); setFile(f); setTab(r.tab || r.tabs?.[0] || "");
    } catch (e: any) { setErr(e.message); } finally { setBusy(""); }
  }

  async function apply() {
    if (!file || !preview) return;
    setBusy("apply"); setErr(null);
    try {
      const fd = new FormData();
      fd.append("file", file);
      if (tab) fd.append("tab", tab);
      fd.append("defaults", JSON.stringify({
        show_id: showId, allow_file: allowFile, max_seconds: Number(clipS) || 0,
        caption_style: captionStyle,
      }));
      const r = await fetch(`/api/cleanup/imports/${preview.import_id}/apply`, { method: "POST", body: fd, credentials: "same-origin" });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.detail || `apply failed (${r.status})`);
      setNote(`Imported ${j.ok} episode${j.ok === 1 ? "" : "s"}${j.bad?.length ? `. Skipped ${j.bad.length}: ${j.bad.map((b: any) => `row ${b.row} ${b.error}`).join("; ")}` : ""}.`);
      setPreview(null); setFile(null);
      const b = await api.get<Batch>(`/api/cleanup/batches/${j.batch_id}`);
      setOpen(b); load();
    } catch (e: any) { setErr(e.message); } finally { setBusy(""); }
  }

  async function uploadClips() {
    if (!clipFiles.length) return;
    setBusy("clips"); setErr(null);
    try {
      const fd = new FormData();
      clipFiles.forEach((f) => fd.append("files", f));
      fd.append("caption_style", captionStyle || "auto");
      fd.append("max_seconds", String(Number(clipS) || 10));
      fd.append("show_code", showId || "LIVE");
      fd.append("start", "1");
      const r = await fetch("/api/cleanup/clips", { method: "POST", body: fd, credentials: "same-origin" });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.detail || `upload failed (${r.status})`);
      setNote(`Queued ${j.ok} clip${j.ok === 1 ? "" : "s"} · auto-detect ${j.caption_style} · ${j.max_seconds}s each.`);
      setClipFiles([]);
      const b = await api.get<Batch>(`/api/cleanup/batches/${j.batch_id}`);
      setOpen(b); load();
    } catch (e: any) { setErr(e.message); } finally { setBusy(""); }
  }

  async function start(bid: number) {
    setBusy("start"); setErr(null);
    try {
      await api.post(`/api/cleanup/batches/${bid}/start`);
      setNote("Cleanup started on a subtitle-platform L40S. This Mac is not inpainting.");
      setOpen(await api.get<Batch>(`/api/cleanup/batches/${bid}`));
      load();
    } catch (e: any) { setErr(e.message); } finally { setBusy(""); }
  }

  async function retry(eid: number) {
    setBusy(`retry-${eid}`); setErr(null);
    try {
      await api.post(`/api/cleanup/episodes/${eid}/retry`);
      if (open) setOpen(await api.get<Batch>(`/api/cleanup/batches/${open.id}`));
      load();
    } catch (e: any) { setErr(e.message); } finally { setBusy(""); }
  }

  async function cancelEp(eid: number) {
    setBusy(`cancel-${eid}`); setErr(null);
    try {
      await api.post(`/api/cleanup/episodes/${eid}/cancel`);
      if (open) setOpen(await api.get<Batch>(`/api/cleanup/batches/${open.id}`));
      load();
    } catch (e: any) { setErr(e.message); } finally { setBusy(""); }
  }

  async function decide(rid: number, decision: string) {
    await api.post(`/api/cleanup/reviews/${rid}/decision`, { decision });
    load();
    if (open) setOpen(await api.get<Batch>(`/api/cleanup/batches/${open.id}`));
  }

  const counts = st?.counts || {};
  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h1>Source subtitle cleanup</h1>
          <div className="page-sub">
            Separate from matching. Import source videos here, auto-detect the burned-in look, run MiniMax.
            The results sheet’s cleanup_data / source cleaned column is what the stitch uses per episode.
          </div>
        </div>
      </div>
      <ErrorBox error={err} />
      {note && <div className="ok-box">{note}</div>}
      <div className="stats">
        <div className="stat"><b>{st?.engine || "—"}</b><span>engine</span></div>
        <div className="stat"><b>{counts.DONE || 0}</b><span>cleaned</span></div>
        <div className="stat"><b style={{ color: "var(--violet)" }}>{(counts.REVIEW || 0) + (counts.NEEDS_REVIEW || 0)}</b><span>need review</span></div>
        <div className="stat"><b style={{ color: "var(--red)" }}>{counts.FAILED || 0}</b><span>failed</span></div>
      </div>
      <div className="muted small-text" style={{ marginBottom: 16 }}>
        {st?.note} Attached: {st?.gpu?.attached ? st.gpu.name : "none"}.
        R2: {st?.r2?.configured ? st.r2.bucket : "not configured — files stay on this machine"}.
      </div>

      <div className="card" style={{ marginBottom: 22 }}>
        <h3 style={{ marginTop: 0 }}>GPU (MiniMax on L40S)</h3>
        <p className="muted small-text">
          Queue fills <code>subtitle-platform-*</code> L40S boxes up to max GPU slots
          (want {st?.elastic?.want ?? "—"} · queued {st?.elastic?.queued ?? "—"} ·
          in flight {st?.elastic?.in_flight ?? "—"} · cap {st?.elastic?.max_gpu_slots ?? "—"}).
          Resume keep-1 first, then create autos. Idle extras stop after{" "}
          {st?.elastic?.idle_grace_s ? Math.round(st.elastic.idle_grace_s / 60) : 12} min.
          keep-1 is never stopped. Dub CPU/GPU are not used.
        </p>
        {st?.gpu?.error && <div className="warn">{st.gpu.error}</div>}
        <table className="table">
          <thead><tr><th>Pod</th><th>Status</th><th>GPU</th></tr></thead>
          <tbody>
            {(st?.gpu?.pods || []).map((p) => (
              <tr key={p.name}><td>{p.name}{p.keep ? " (keep)" : ""}</td><td>{p.status}</td><td>{p.gpu || "—"}</td></tr>
            ))}
            {!st?.gpu?.pods?.length && <tr><td colSpan={3} className="muted">No subtitle-platform pods listed yet — press Ensure GPU.</td></tr>}
          </tbody>
        </table>
        <button className="primary" style={{ marginTop: 10 }} disabled={!!busy} onClick={async () => {
          setBusy("gpu"); setErr(null);
          try {
            const r = await api.post<any>("/api/cleanup/gpu/ensure", { create: true, max_new: 1 });
            setNote(`GPU ${r.action || "ready"}: ${r.name || r.id || "attached"}. MiniMax will run on that box.`);
            load();
          } catch (e: any) { setErr(e.message); } finally { setBusy(""); }
        }}>{busy === "gpu" ? "Waiting for L40S…" : "Ensure GPU"}</button>
      </div>

      <div className="card" style={{ marginBottom: 22 }}>
        <h3 style={{ marginTop: 0 }}>1. Queue clips</h3>
        <p className="muted small-text">Manas only. Auto-detect the burned-in look. Default 10 seconds per clip. One L40S per clip, up to the GPU cap.</p>
        <div className="form" style={{ maxWidth: 520 }}>
          <label>Videos
            <input type="file" accept="video/*" multiple onChange={(e) => setClipFiles(Array.from(e.target.files || []))} />
          </label>
          {clipFiles.length > 0 && <p className="muted small-text">{clipFiles.map((f) => f.name).join(" · ")}</p>}
          <button className="primary" disabled={!!busy || !clipFiles.length} onClick={uploadClips}>
            {busy === "clips" ? "Queuing…" : "Queue and start (auto-detect)"}
          </button>
        </div>
      </div>

      <div className="card" style={{ marginBottom: 22 }}>
        <h3 style={{ marginTop: 0 }}>2. Or import a sheet</h3>
        <p className="muted small-text">Required columns: <code>Episode number</code>, <code>Source video</code> (https link). Optional: SRT, show code.</p>
        <div className="form" style={{ maxWidth: 520 }}>
          <label>Show code (optional, written on every row)
            <input value={showId} onChange={(e) => setShowId(e.target.value)} placeholder="KOTU" />
          </label>
          <label>Burned-in subtitle look
            <select value={captionStyle} onChange={(e) => { setCaptionStyle(e.target.value); if (e.target.value === "auto") setDetected(null); }}>
              {(st?.caption_styles || [
                { id: "auto", label: "Automatic — sample the video and pick the mask" },
                { id: "yellow_text", label: "Yellow text (no box)" },
                { id: "white_text", label: "White text (no box)" },
                { id: "white_bg_black_text", label: "White background, black text" },
                { id: "black_bg_white_text", label: "Black background, white text" },
              ]).map((s) => <option key={s.id} value={s.id}>{s.label}</option>)}
            </select>
          </label>
          <p className="muted small-text">
            Automatic is the default. Start cleanup samples each source on this Mac and picks yellow text,
            white text, white card, or black/grey bar. Override only if a show is mixed and you already know the look.
            {detected ? <> Last check: <b>{detected.label}</b> (<code>{detected.style}</code>).</> : null}
          </p>
          <div className="row" style={{ gap: 8 }}>
            <button type="button" className="ghost" disabled={!!busy} onClick={() => detectRef.current?.click()}>
              {busy === "detect" ? "Checking…" : "Check a clip (auto-detect)"}
            </button>
            <input ref={detectRef} type="file" accept="video/*" hidden
              onChange={async (e) => {
                const f = e.target.files?.[0]; e.target.value = "";
                if (!f) return;
                setBusy("detect"); setErr(null);
                try {
                  const r = await uploadFile<{ style: string; label: string }>("/api/cleanup/detect-style", f);
                  setDetected(r); setCaptionStyle("auto");
                  setNote(`Auto-detect: ${r.label} (${r.style}). Start cleanup will sample each episode the same way.`);
                } catch (ex: any) { setErr(ex.message); } finally { setBusy(""); }
              }} />
          </div>
          <label>Clip length in seconds (0 = whole file; 10 is the live default)
            <input value={clipS} onChange={(e) => setClipS(e.target.value)} />
          </label>
          <label className="check">
            <input type="checkbox" checked={allowFile} onChange={(e) => setAllowFile(e.target.checked)} />
            Allow file:// paths (this Mac only, copy to the GPU — inpaint still runs on the pod)
          </label>
          <div className="row" style={{ gap: 8 }}>
            <button className="primary" onClick={() => fileRef.current?.click()} disabled={!!busy}>
              {busy === "preview" ? "Reading…" : "Choose .csv / .xlsx"}
            </button>
            <input ref={fileRef} type="file" accept=".csv,.xlsx,.xls" hidden
              onChange={(e) => { const f = e.target.files?.[0]; e.target.value = ""; if (f) previewSheet(f); }} />
          </div>
        </div>
        {preview && (
          <div style={{ marginTop: 14 }}>
            {preview.tabs?.length > 1 && (
              <label>Sheet tab
                <select value={tab} onChange={(e) => setTab(e.target.value)}>
                  {preview.tabs.map((t: string) => <option key={t}>{t}</option>)}
                </select>
              </label>
            )}
            <table className="table" style={{ marginTop: 10 }}>
              <thead><tr>{(preview.headers || []).map((h: string) => <th key={h}>{h}</th>)}</tr></thead>
              <tbody>
                {(preview.preview || []).slice(1, 8).map((row: string[], i: number) => (
                  <tr key={i}>{row.map((c, j) => <td key={j}>{c}</td>)}</tr>
                ))}
              </tbody>
            </table>
            <button className="primary" style={{ marginTop: 10 }} disabled={!!busy} onClick={apply}>
              {busy === "apply" ? "Importing…" : "Create cleanup batch"}
            </button>
          </div>
        )}
      </div>

      {open && (
        <div className="card" style={{ marginBottom: 22 }}>
          <h3 style={{ marginTop: 0 }}>Batch {open.id} · {open.show_code || "—"} · {open.state}</h3>
          <p className="muted small-text">
            Mask style: <code>{open.policy?.caption_style || "auto"}</code>
            {open.policy?.caption_style === "auto" || !open.policy?.caption_style ? " (automatic per episode)" : ""}
            {open.policy?.max_seconds ? ` · clip ${open.policy.max_seconds}s` : ""}
          </p>
          <div className="row" style={{ gap: 8, marginBottom: 12, flexWrap: "wrap" }}>
            <button className="primary" disabled={!!busy || open.state === "running"} onClick={() => start(open.id)}>
              {busy === "start" ? "Starting…" : "Start cleanup"}
            </button>
            <a className="button" href={`/api/cleanup/batches/${open.id}/results.xlsx`}>Download results sheet</a>
            <button className="ghost" onClick={() => setOpen(null)}>Close</button>
          </div>
          <table className="table">
            <thead><tr><th>EP</th><th>State</th><th>Mask</th><th>Message</th><th>Flags</th><th></th></tr></thead>
            <tbody>
              {(open.episodes || []).map((e) => (
                <tr key={e.id}>
                  <td>{e.number}</td>
                  <td><span className={`chip ${chipFor(e.state)}`}>{e.state}</span></td>
                  <td className="small-text">{e.caption_style || open.policy?.caption_style || "auto"}</td>
                  <td className="small-text">{e.message || e.reason || ""}</td>
                  <td>{e.flags || 0}</td>
                  <td className="right">
                    <Link className="button small" to={`/cleanup/episodes/${e.id}`}>Preview</Link>
                    {e.geometry_url && <a className="button small ghost" href={e.geometry_url}>geometry.json</a>}
                    {e.cleaned_url && <a className="button small ghost" href={e.cleaned_url}>cleaned</a>}
                    {e.state === "FAILED" && <button className="small" disabled={!!busy} onClick={() => retry(e.id)}>Retry</button>}
                    {["QUEUED", "ASSIGNED", "RUNNING", "NEEDS_REVIEW", "REVIEW"].includes(e.state) && (
                      <button className="small ghost" disabled={!!busy} onClick={() => cancelEp(e.id)}>Cancel</button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {!!reviews.length && (
        <div className="card" style={{ marginBottom: 22 }}>
          <h3 style={{ marginTop: 0 }}>Reviews</h3>
          <p className="muted small-text">
            Mask ranges stop an episode before cleaning: mark each one Caption (clean it) or Blank (leave it).
            Leftover ranges are cleaned frames the leftover-subtitle check flagged: Approve, or Re-clean the episode.
            Open the episode to see the frames.
          </p>
          <table className="table">
            <thead><tr><th>EP</th><th>Frames</th><th>Reason</th><th></th></tr></thead>
            <tbody>
              {reviews.map((r) => (
                <tr key={r.id}>
                  <td><Link to={`/cleanup/episodes/${r.episode_id}`}>{r.show_code} {r.number}</Link></td>
                  <td>{r.cue_or_frame}</td>
                  <td className="small-text">{r.reason}</td>
                  <td className="right">
                    {(r.reason || "").startsWith("mask:") ? (
                      <>
                        <button className="small" onClick={() => decide(r.id, "caption")}>Caption</button>
                        <button className="small ghost" onClick={() => decide(r.id, "blank")}>Blank</button>
                      </>
                    ) : (
                      <>
                        <button className="small" onClick={() => decide(r.id, "approve")}>Approve</button>
                        <button className="small ghost" onClick={() => decide(r.id, "reclean")}>Re-clean</button>
                      </>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      <div className="card">
        <h3 style={{ marginTop: 0 }}>Recent batches</h3>
        {!batches.length && <div className="muted">No cleanup batches yet.</div>}
        <table className="table">
          <thead><tr><th>ID</th><th>Show</th><th>State</th><th>Counts</th><th></th></tr></thead>
          <tbody>
            {batches.map((b) => (
              <tr key={b.id}>
                <td>{b.id}</td>
                <td>{b.show_code || "—"}</td>
                <td><span className={`chip ${chipFor(b.state)}`}>{b.state}</span></td>
                <td className="small-text">{Object.entries(b.counts || {}).map(([k, v]) => `${k} ${v}`).join(" · ")}</td>
                <td className="right"><button className="small" onClick={() => api.get<Batch>(`/api/cleanup/batches/${b.id}`).then(setOpen)}>Open</button></td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}
