import { useRef, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api } from "../api";
import { ErrorBox, uploadFile } from "../ui";

export default function CleanupNew() {
  const nav = useNavigate();
  const fileRef = useRef<HTMLInputElement>(null);
  const [name, setName] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const [preview, setPreview] = useState<any>(null);
  const [tab, setTab] = useState("");
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState("");

  async function readSheet(f: File) {
    setBusy("preview"); setErr(null);
    try {
      const r = await uploadFile<any>("/api/cleanup/imports", f);
      setPreview(r); setFile(f); setTab(r.tab || r.tabs?.[0] || "");
    } catch (e: any) { setErr(e.message); } finally { setBusy(""); }
  }

  async function create() {
    if (!file || !preview || !name.trim()) return;
    setBusy("create"); setErr(null);
    try {
      const fd = new FormData();
      fd.append("file", file);
      if (tab) fd.append("tab", tab);
      fd.append("defaults", JSON.stringify({
        show_name: name.trim(), show_id: name.trim(), caption_style: "auto", max_seconds: 0,
      }));
      const r = await fetch(`/api/cleanup/imports/${preview.import_id}/apply`, { method: "POST", body: fd, credentials: "same-origin" });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.detail || `Could not create the show (${r.status})`);
      if (!j.ok) throw new Error(j.bad?.length ? j.bad.map((b: any) => `row ${b.row}: ${b.error}`).join("; ") : "The sheet had no episodes.");
      await api.post(`/api/cleanup/batches/${j.batch_id}/start`);
      nav(`/cleanup/shows/${j.batch_id}`);
    } catch (e: any) { setErr(e.message); } finally { setBusy(""); }
  }

  return (
    <div className="page narrow">
      <div className="crumbs"><Link to="/cleanup">Subtitle cleaning</Link> / New show</div>
      <h1>New cleaning show</h1>
      <p className="muted">Same idea as a Mirror Video show: name it, upload the sheet, then watch the episodes on the show page.</p>
      <h3>1. Show name</h3>
      <div className="form">
        <label>Name
          <input value={name} onChange={(e) => setName(e.target.value)} placeholder="BTR FR US" />
        </label>
      </div>
      <h3>2. Episode sheet</h3>
      <div className="form">
        <label>Sheet
          <div className="row">
            <button type="button" className="button" disabled={!!busy} onClick={() => fileRef.current?.click()}>
              {busy === "preview" ? "Reading…" : file ? file.name : "Choose .csv / .xlsx"}
            </button>
            <input ref={fileRef} type="file" accept=".csv,.xlsx,.xls" hidden
              onChange={(e) => { const f = e.target.files?.[0]; e.target.value = ""; if (f) readSheet(f); }} />
          </div>
          <span className="hint">Two columns: Episode number, and Source video (the https link to clean).</span>
        </label>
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
        </div>
      )}
      <ErrorBox error={err} />
      <div className="actions">
        <button className="primary" disabled={!!busy || !name.trim() || !preview} onClick={create}>
          {busy === "create" ? "Creating…" : "Create show"}
        </button>
      </div>
    </div>
  );
}
