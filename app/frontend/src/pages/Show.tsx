import { useCallback, useEffect, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { api, Batch, Episode, Show, SUB_STYLE_LABEL, useLive } from "../api";
import { Chip, ErrorBox, fmtWhen, Picker, uploadFile } from "../ui";
import { humanFail } from "../visits";

export default function ShowPage() {
  const { sid } = useParams(); const nav = useNavigate();
  const [show, setShow] = useState<Show | null>(null);
  const [eps, setEps] = useState<Episode[] | null>(null);
  const [batches, setBatches] = useState<Batch[]>([]);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState("");
  const [renderNote, setRenderNote] = useState<string | null>(null);
  const [sheetNote, setSheetNote] = useState<string | null>(null);
  const [exportNote, setExportNote] = useState<string | null>(null);
  const [imports, setImports] = useState<Record<string, LinkImport>>({});
  const sheetRef = useRef<HTMLInputElement>(null);

  const loadShow = useCallback(() => {
    api.get<Show>(`/api/shows/${sid}`).then(setShow).catch((e) => setErr(e.message));
  }, [sid]);
  const loadEps = useCallback(() => {
    api.get<Episode[]>(`/api/shows/${sid}/episodes`).then(setEps).catch((e) => setErr(e.message));
  }, [sid]);
  const loadBatches = useCallback(() => {
    api.get<Batch[]>(`/api/shows/${sid}/batches`).then((rows) => setBatches(Array.isArray(rows) ? rows : [])).catch(() => setBatches([]));
  }, [sid]);
  const loadImports = useCallback(() => {
    api.get<LinkImport[]>(`/api/shows/${sid}/link-imports`).then((rows) => {
      const byNumber: Record<string, LinkImport> = {};
      for (const row of [...rows].reverse()) byNumber[String(row.number)] = row;
      setImports(byNumber);
    }).catch(() => setImports({}));
  }, [sid]);
  const load = useCallback(() => {
    loadShow(); loadEps(); loadBatches(); loadImports();
  }, [loadShow, loadEps, loadBatches, loadImports]);
  useEffect(load, [load]);
  // progress changes arrive as events; reload the episode table at most every 2 s (not show/batches/imports).
  // A sheet download does not emit those events, so imports also refresh while one is in progress.
  const [tick, setTick] = useState(0);
  useLive((e) => { if (e.kind === "episode_status" || e.kind === "run_created") setTick((t) => t + 1); });
  useEffect(() => { if (!tick) return; const t = setTimeout(loadEps, 2000); return () => clearTimeout(t); }, [tick, loadEps]);
  const bringing = Object.values(imports).some((r) => r.status === "waiting" || r.status === "running");
  useEffect(() => {
    if (!bringing) return;
    const t = setInterval(loadImports, 2000);
    return () => clearInterval(t);
  }, [bringing, loadImports]);

  // One click: zip of the subtitle-video CSV and the final-clean CSV, one row per finished episode.
  // Unfinished episodes get no row; the note names them so a gap is not taken for a lost episode.
  async function exportCsv() {
    setBusy("export"); setErr(null); setExportNote(null);
    try {
      const r = await fetch(`/api/shows/${sid}/export-csv`, { credentials: "same-origin" });
      if (!r.ok) {
        const j = await r.json().catch(() => null);
        throw new Error(j?.detail || `Export failed (${r.status})`);
      }
      const leftOut = r.headers.get("X-Export-Left-Out");
      const url = URL.createObjectURL(await r.blob());
      const a = document.createElement("a");
      a.href = url; a.download = `${show?.code || "show"}_export.zip`; a.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      setExportNote(leftOut ? `Exported. Left out: ${leftOut}.` : "Exported every episode of this show.");
    } catch (e: any) { setErr(e.message); } finally { setBusy(""); }
  }

  async function remove() {
    if (!show || !confirm(`Remove the show ${show.code} from Mirror Video? Files on disk are not touched.`)) return;
    await api.del(`/api/shows/${sid}`); nav("/");
  }

  if (!show) return (
    <div className="page">
      {err ? (
        <div className="empty">
          <p>{err}</p>
          <div className="row" style={{ justifyContent: "center", marginTop: 12 }}>
            <Link to="/" className="button">Back to shows</Link>
          </div>
        </div>
      ) : <div className="muted">Loading…</div>}
    </div>
  );
  const p = show.profile || {};
  const inReview = (eps || []).filter((e) => e.status === "review").length;

  async function renderReview(eid?: number, number?: number | string) {
    const one = eid != null;
    if (one && !confirm(`Render EP ${number} from its current timeline (no editor)?`)) return;
    if (!one && !confirm(`Render ${inReview} episode${inReview === 1 ? "" : "s"} waiting in review?\n\nEpisodes still processing are left alone. Only a black gap is skipped. Flags stay on the timeline so an editor can fix them later and render again.`)) return;
    setBusy(one ? `render-${eid}` : "render"); setErr(null); setRenderNote(null);
    try {
      if (one) {
        await api.post(`/api/episodes/${eid}/timeline/render`);
        setRenderNote(`Rendering EP ${number}.`);
      } else {
        const r = await api.post<{ results: { number: number; ok: boolean; error?: string }[] }>(`/api/shows/${sid}/render-review`);
        const rows = r.results || [];
        const ok = rows.filter((x) => x.ok);
        const bad = rows.filter((x) => !x.ok);
        if (!rows.length) setRenderNote("Nothing in review to render — processing episodes were left alone.");
        else setRenderNote([
          ok.length ? `Rendering EP ${ok.map((x) => x.number).join(", ")}` : "",
          bad.length ? `Skipped EP ${bad.map((x) => `${x.number} (${x.error})`).join("; EP ")}` : "",
        ].filter(Boolean).join(". ") + ".");
      }
      load();
    } catch (e: any) { setErr(e.message); } finally { setBusy(""); }
  }

  return (
    <div className="page">
      <div className="crumbs"><Link to="/">Shows</Link> / {show.code}</div>
      <div className="page-head">
        <div>
          <h1>{show.name}{show.name !== show.code && <span className="card-code" style={{ margin: 0 }}>{show.code}</span>}</h1>
          <div className="muted small-text"><code>{show.folder}</code></div>
          <div className="muted small-text">
            {p.dub_lang} dub vs {p.src_lang} source · Whisper SRTs + script · whole sentences · lip scan · groups 7 · max drift 0.5 s
            {p.transitions ? " · automatic transitions" : " · manual transitions"} · {SUB_STYLE_LABEL[p.sub_style] || p.sub_style} (7 words / 4 s) · ending stops before a fade
            {p.episode_offset ? ` · source episode = dub + ${p.episode_offset}` : ""}
          </div>
        </div>
        <div className="row">
          {inReview > 0 && (
            <button className="primary" disabled={!!busy} onClick={() => renderReview()}>
              {busy === "render" ? "Starting…" : `Render ${inReview} in review`}
            </button>
          )}
          <Link to={`/shows/${sid}/new-episode`} className="button primary">+ New episode</Link>
          <Link to={`/shows/${sid}/bulk`} className="button">Bulk generation</Link>
          <button className="button" disabled={!!busy} onClick={() => sheetRef.current?.click()}
            title="Episode number, source video, audio, script. .xlsx keeps Drive hyperlinks under the filename; .csv needs the URL as the cell text.">
            {busy === "sheet" ? "Reading the sheet…" : "Sheet upload"}
          </button>
          <button className="button" disabled={busy === "export"} onClick={exportCsv}
            title="Download two CSVs: subtitle video links and final-clean links for every finished episode. Unfinished episodes are left out.">
            {busy === "export" ? "Exporting…" : "Export CSV"}
          </button>
          <input ref={sheetRef} type="file" accept=".csv,.xlsx,.xlsm" hidden onChange={async (ev) => {
            const f = ev.target.files?.[0]; ev.target.value = "";
            if (!f) return;
            setBusy("sheet"); setErr(null); setSheetNote(null);
            try {
              const r = await uploadFile<{ queued: { number: number }[]; skipped: { number: number; reason: string }[] }>(
                `/api/shows/${sid}/link-sheet`, f);
              const q = (r.queued || []).map((x) => x.number);
              const s = (r.skipped || []).map((x) => x.reason);
              setSheetNote([
                q.length ? `Queued EP ${q.join(", ")}. The files download one episode at a time, then each one joins the normal line.` : "Nothing new was queued.",
                s.length ? `Skipped: ${s.join("; ")}` : "",
              ].filter(Boolean).join(" "));
              load();
            } catch (e: any) { setErr(e.message); } finally { setBusy(""); }
          }} />
        </div>
      </div>
      {renderNote && <div className="ok-box">{renderNote}</div>}
      {sheetNote && <div className="ok-box">{sheetNote}</div>}
      {exportNote && <div className="ok-box">{exportNote}</div>}
      <ErrorBox error={err} />
      {eps && !eps.length && (
        <div className="empty">
          <p>No episodes yet.</p>
          <div className="row" style={{ justifyContent: "center", marginTop: 12 }}>
            <Link to={`/shows/${sid}/new-episode`} className="button primary">Add one episode</Link>
            <Link to={`/shows/${sid}/bulk`} className="button">Bulk generation</Link>
          </div>
        </div>
      )}
      {!!batches.length && (
        <div className="panel" style={{ marginBottom: 16 }}>
          <div className="panel-row"><b>Bulk runs</b><span className="muted small-text">Click a run to watch every episode's steps.</span></div>
          <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
            {batches.map((b) => (
              <Link key={b.id} to={`/shows/${sid}/bulk/${b.id}`} className="button small">
                EP {b.start_num}–{b.end_num} · {b.status}
              </Link>
            ))}
          </div>
        </div>
      )}
      {eps && !!eps.length && (
        <table className="table">
          <thead><tr><th>Episode</th><th>Status</th><th>Now</th><th>Progress</th><th>Last change</th><th></th></tr></thead>
          <tbody>
            {eps.map((e) => {
              const imp = imports[String(e.number)];
              const downloading = imp && (imp.status === "waiting" || imp.status === "running" || (imp.status === "failed" && e.status === "new"));
              return (
              <tr key={e.id} className="clickable" onClick={() => nav(`/episodes/${e.id}`)}>
                <td><b>EP {e.number}</b></td>
                <td>{downloading
                  ? <Chip status={imp.status} map={DOWNLOAD_STATUS} />
                  : <Chip status={e.display_status || e.status} extra={(e.display_status || e.status) === "processing" && e.progress != null ? `${Math.round(e.progress * 100)}%` : undefined} />}</td>
                <td className="muted small-text" style={{ maxWidth: 340 }}>
                  {downloading ? (imp.message || "downloading")
                    : (e.step_label || "") + (humanFail(e.step_message) ? ` — ${humanFail(e.step_message)}` : "")}
                </td>
                <td style={{ width: 160 }}>{downloading
                  ? null
                  : e.progress != null && <div className="bar"><div className="bar-fill" style={{ width: `${Math.round(e.progress * 100)}%` }} /></div>}</td>
                <td className="muted">{fmtWhen(e.updated)}</td>
                <td className="right" onClick={(ev) => ev.stopPropagation()}>
                  {e.status === "review" && (
                    <button className="small primary" disabled={!!busy}
                      onClick={() => renderReview(e.id, e.number)}>
                      {busy === `render-${e.id}` ? "Starting…" : "Render"}
                    </button>
                  )}
                  {["review", "done"].includes(e.status) && <Link to={`/episodes/${e.id}/editor`} className="button small">Open editor</Link>}
                  <button className="small ghost danger" disabled={!!busy}
                    onClick={() => {
                      if (!confirm(`Delete EP ${e.number} from this list?\n\nYou can then add this episode again in a new bulk. If it is processing, it will stop.`)) return;
                      setBusy(`del-${e.id}`); setErr(null);
                      api.del(`/api/episodes/${e.id}`).then(load).catch((err: any) => setErr(err.message)).finally(() => setBusy(""));
                    }}>
                    {busy === `del-${e.id}` ? "Deleting…" : "Delete"}
                  </button>
                </td>
              </tr>
              );
            })}
          </tbody>
        </table>
      )}
      <TransitionMode show={show} onSaved={setShow} />
      <SourceSubsMode show={show} onSaved={setShow} />
      <SmoothMode show={show} onSaved={setShow} />
      <NamesSheet show={show} />
      <FlagLimits show={show} onSaved={setShow} />
      <div className="footer-actions"><button className="ghost danger" onClick={remove}>Remove show</button></div>
    </div>
  );
}

// The limits behind the editor's yellow and red clips, per show (design: "Review flags").
const LIMITS: { key: string; label: string; hint: string; unit?: string }[] = [
  { key: "slow", label: "Slow motion: yellow below ×", hint: "default 0.67" },
  { key: "slow_red", label: "Slow motion: red below ×", hint: "default 0.5" },
  { key: "fast", label: "Fast: yellow above ×", hint: "default 1.5" },
  { key: "fast_red", label: "Fast: red above ×", hint: "default 2" },
  { key: "short_ms", label: "Flash: yellow under (ms)", hint: "default 500" },
  { key: "drift_ms", label: "Drift: yellow over (ms)", hint: "default 500 (shown from 1 s)" },
  { key: "blur", label: "Soft picture: yellow under (share of usual)", hint: "default 0.25" },
];

type LinkImport = { id: number; episode_id?: number; number: number | string; status: string; message?: string | null };

const DOWNLOAD_STATUS: Record<string, [string, string]> = {
  waiting: ["Waiting", "grey"],
  running: ["Downloading", "blue"],
  failed: ["Download failed", "red"],
};

function FlagLimits({ show, onSaved }: { show: Show; onSaved: (s: Show) => void }) {
  const cur = ((show.profile || {}).flags || {}) as Record<string, number>;
  const [v, setV] = useState<Record<string, string>>({});
  const [msg, setMsg] = useState<{ text: string; err?: boolean } | null>(null);
  useEffect(() => { setV(Object.fromEntries(LIMITS.map((l) => [l.key, cur[l.key] != null ? String(cur[l.key]) : ""]))); }, [show.id]); // eslint-disable-line
  const changed = LIMITS.some((l) => v[l.key] !== (cur[l.key] != null ? String(cur[l.key]) : ""));
  async function save() {
    try {
      const flags = Object.fromEntries(LIMITS.filter((l) => v[l.key] !== "").map((l) => [l.key, Number(v[l.key])]));
      const s = await api.patch<Show>(`/api/shows/${show.id}`, { profile: { flags } });
      onSaved(s); setMsg({ text: "Saved. The editor uses these limits the next time a timeline is opened." });
    } catch (e: any) { setMsg({ text: e.message, err: true }); }
  }
  return (
    <div className="card" style={{ marginTop: 22 }}>
      <h3 style={{ marginTop: 0 }}>Review flag limits</h3>
      <div className="muted small-text" style={{ marginBottom: 12 }}>When a clip turns yellow or red in the editor. Red clips must be fixed or approved before Render.</div>
      <div className="form-grid" style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(200px, 1fr))", gap: 12 }}>
        {LIMITS.map((l) => (
          <label key={l.key} className="field">
            <span className="small-text">{l.label}</span>
            <input value={v[l.key] ?? ""} placeholder={l.hint} inputMode="decimal" onChange={(e) => setV({ ...v, [l.key]: e.target.value })} />
          </label>
        ))}
      </div>
      <div className="row" style={{ marginTop: 12, gap: 10, alignItems: "center" }}>
        <button className="primary" disabled={!changed} onClick={save}>Save limits</button>
        {msg && <span className={msg.err ? "bad" : "good"} style={{ fontSize: 13 }}>{msg.text}</span>}
      </div>
    </div>
  );
}

// The show's localisation sheet: character names source video -> dub, sent to Claude with every matching request.
type Names = { path: string | null; chosen: boolean; format: string | null; count: number; names: [string, string][]; error: string | null; candidates: string[] };

function NamesSheet({ show }: { show: Show }) {
  const [n, setN] = useState<Names | null>(null);
  const [picking, setPicking] = useState(false);
  const [open, setOpen] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const load = () => api.get<Names>(`/api/shows/${show.id}/names`).then(setN).catch((e) => setErr(e.message));
  useEffect(() => { load(); }, [show.id]); // eslint-disable-line
  const choose = (path: string | null) => api.put<Names>(`/api/shows/${show.id}/names`, { path }).then((x) => { setN(x); setErr(null); }).catch((e) => setErr(e.message));
  const [src, tgt] = ((show.profile || {}).labels || "SRC,DUB").split(",").reverse();
  return (
    <div className="card" style={{ marginTop: 22 }}>
      <h3 style={{ marginTop: 0 }}>Localisation sheet</h3>
      <div className="muted small-text" style={{ marginBottom: 10 }}>
        Character names in the source video ({src}) and in the dub ({tgt}), two columns: <code>source name</code> | <code>target name</code> (.csv or .xlsx).
        Claude gets the whole list with every matching request. The app finds it in the show folder by itself.
      </div>
      <ErrorBox error={err} />
      {n && !n.path && <div className="warn">No localisation sheet found in the show folder. Put one there (a file with "localisation" or "names" in its name), or choose it below.</div>}
      {n && n.path && <div className="panel-row" style={{ flexWrap: "wrap", gap: 8 }}>
        <span><b>{n.count} names</b> · <span className="muted">{n.format === "two-column" ? "two-column format" : `old format (${n.format}) — read fine; download it as two columns to switch`}</span></span>
        <code className="small-text" style={{ wordBreak: "break-all" }}>{n.path}{n.chosen ? "" : " (found automatically)"}</code>
      </div>}
      <div className="row" style={{ gap: 8, marginTop: 10, flexWrap: "wrap" }}>
        <button className="small" onClick={() => setPicking(true)}>Choose a sheet…</button>
        {n?.chosen && <button className="small ghost" onClick={() => choose(null)}>Find it automatically</button>}
        {n?.path && <a className="button small ghost" href={`/api/shows/${show.id}/names.csv`}>Download as 2-column sheet</a>}
        {n?.count ? <button className="small ghost" onClick={() => setOpen((x) => !x)}>{open ? "Hide the names" : "Show the names"}</button> : null}
      </div>
      {open && n && <table className="table" style={{ marginTop: 10 }}>
        <thead><tr><th>source name ({src})</th><th>target name ({tgt})</th></tr></thead>
        <tbody>{n.names.map(([a, b], k) => <tr key={k}><td>{a}</td><td>{b}</td></tr>)}</tbody>
      </table>}
      {picking && <Picker start={show.folder} mode="file" onPick={(p) => { setPicking(false); choose(p); }} onClose={() => setPicking(false)} />}
    </div>
  );
}

// Burned-in captions on the source picture: Render zooms every episode of this show until they fall off the bottom.
export function SourceSubsMode({ show, onSaved }: { show: Show; onSaved: (s: Show) => void }) {
  const [err, setErr] = useState<string | null>(null);
  const on = !!(show.profile || {}).hide_source_subs;
  const set = (v: boolean) => api.patch<Show>(`/api/shows/${show.id}`, { profile: { hide_source_subs: v } }).then(onSaved).catch((e) => setErr(e.message));
  return (
    <div className="card" style={{ marginTop: 22 }}>
      <h3 style={{ marginTop: 0 }}>Source subtitles</h3>
      <ErrorBox error={err} />
      <label className="radio-row"><input type="radio" checked={on} onChange={() => set(true)} />
        <span><b>Source videos have burned-in subtitles</b><br /><span className="muted small-text">Every episode of this show, including a bulk sheet, is measured at Render. The picture zooms from the top just enough that those captions fall off the bottom. A taller caption on one episode zooms more than a short one on another. The framing does not jump inside an episode.</span></span></label>
      <label className="radio-row"><input type="radio" checked={!on} onChange={() => set(false)} />
        <span><b>Leave the source picture as it is</b><br /><span className="muted small-text">Render does not zoom. An editor can still turn Source subs: auto zoom on for one episode.</span></span></label>
    </div>
  );
}

// Slowed clips: new in-between frames (made once per clip, shown in the editor, used by every render).
export function SmoothMode({ show, onSaved }: { show: Show; onSaved: (s: Show) => void }) {
  const [err, setErr] = useState<string | null>(null);
  const on = (show.profile || {}).smooth_slow !== false;      // on unless a show turned it off
  const set = (v: boolean) => api.patch<Show>(`/api/shows/${show.id}`, { profile: { smooth_slow: v } }).then(onSaved).catch((e) => setErr(e.message));
  return (
    <div className="card" style={{ marginTop: 22 }}>
      <h3 style={{ marginTop: 0 }}>Slowed clips</h3>
      <ErrorBox error={err} />
      <label className="radio-row"><input type="radio" checked={on} onChange={() => set(true)} />
        <span><b>Smooth them</b><br /><span className="muted small-text">Matched clips slower than ×0.80 get new in-between frames, so they do not stutter. Speed and length stay the same. The editor shows the smoothed clips and every render uses them; a clip you change is smoothed again at Render.</span></span></label>
      <label className="radio-row"><input type="radio" checked={!on} onChange={() => set(false)} />
        <span><b>Leave them as they are</b><br /><span className="muted small-text">A slowed clip repeats frames to fill its time.</span></span></label>
    </div>
  );
}

// How cuts get transitions in this show: automatically at Render, or only where the editor adds one.
export function TransitionMode({ show, onSaved }: { show: Show; onSaved: (s: Show) => void }) {
  const [err, setErr] = useState<string | null>(null);
  const auto = !!(show.profile || {}).transitions;
  const set = (v: boolean) => api.patch<Show>(`/api/shows/${show.id}`, { profile: { transitions: v } }).then(onSaved).catch((e) => setErr(e.message));
  return (
    <div className="card" style={{ marginTop: 22 }}>
      <h3 style={{ marginTop: 0 }}>Transitions</h3>
      <ErrorBox error={err} />
      <label className="radio-row"><input type="radio" checked={auto} onChange={() => set(true)} />
        <span><b>Automatic at render</b><br /><span className="muted small-text">Edit as you like; when you press Render every cut gets a transition (light leak, blur dissolve, zoom blur in turn). A cut where you picked one yourself keeps your pick.</span></span></label>
      <label className="radio-row"><input type="radio" checked={!auto} onChange={() => set(false)} />
        <span><b>Manual — the editor adds them</b><br /><span className="muted small-text">Only the cuts you give a transition in the editor (click the cut, choose from the list) get one; all other cuts are hard cuts.</span></span></label>
    </div>
  );
}
