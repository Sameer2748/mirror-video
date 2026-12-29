"""HTTP API for subtitle cleanup. Mounted at /api/cleanup. Does not start Dub matching jobs."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import threading
from pathlib import Path
from urllib.parse import quote, urlparse

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, Response

from ..db import now
from .. import auth, envfile, storage
from . import elastic, engine, gpu_pod, gpu_run, orchestrate, results, scheduler, schema, sheet
from .caption_style import normalize_style, style_choices

router = APIRouter(prefix="/api/cleanup", tags=["cleanup"])
_db = None
_lock = threading.Lock()


def attach(db_fn):
    global _db
    _db = db_fn


def db():
    d = _db()
    # Once per process: its ALTER TABLE takes the table lock, and on every request it made the page wait on any long read.
    if not getattr(d, "_cleanup_schema", False):
        schema.ensure(d)
        d._cleanup_schema = True
    return d


def _user(request):
    """The signed-in account (main.accounts_guard put it on the request)."""
    return getattr(request.state, "user", None) or {}


def _own(request):
    """SQL filter: an admin sees every cleaning show, anyone else only their own."""
    u = _user(request)
    return ("", []) if auth.is_admin(u) else (" AND b.owner_id=?", [u.get("id")])


def _setting(d, key, default=""):
    row = d.one("SELECT value FROM cleanup_settings WHERE key=?", (key,))
    return (row or {}).get("value") if row else default


def _set(d, key, value):
    cur = d.one("SELECT key FROM cleanup_settings WHERE key=?", (key,))
    if cur:
        d.ex("UPDATE cleanup_settings SET value=? WHERE key=?", (value, key))
    else:
        d.ex("INSERT INTO cleanup_settings (key, value) VALUES (?, ?)", (key, value))


def _event(d, **kw):
    d.insert("cleanup_events", ts=now(), **kw)


def object_key(show, number, filename):
    """R2 object under the bucket prefix. Show codes with spaces become a slug so the file is not lost."""
    return storage._key("cleanup", "shows", gpu_run.job_slug(show or "show"), f"ep{int(number)}", filename)


def _public_url(key):
    if not key or str(key).startswith("/"):
        return ""
    pub = storage.r2_public_origin()
    if not pub:
        return ""
    return f"{pub.rstrip('/')}/{quote(str(key).lstrip('/'))}"


V2_FILES = ("cleaned.mp4", "geometry.json", "residual.json", "residual.jpg", "review.jpg", "masks.json",
            "final_mask.mkv", "status.json")


def _decorate(e):
    job = scheduler._job(e)
    e["job"] = {k: job.get(k) for k in ("attempt", "pod_name", "job_id", "started")} if job else {}
    if job.get("base"):
        e["sheets"] = {n: f"/api/cleanup/episodes/{e['id']}/file/{n}" for n in ("review.jpg", "residual.jpg")}
    local = e.get("cleaned_key") or ""
    e["cleaned_url"] = f"/api/cleanup/episodes/{e['id']}/file/cleaned.mp4" if local else ""
    e["geometry_url"] = f"/api/cleanup/episodes/{e['id']}/file/geometry.json" if e.get("geometry_key") else ""
    e["qc_url"] = f"/api/cleanup/episodes/{e['id']}/file/qc.json" if e.get("qc_key") else ""
    pub = _public_url(e.get("cleaned_key")) if storage.configured() else ""
    e["public_cleaned"] = pub or e["cleaned_url"]
    e["public_geometry"] = _public_url(e.get("geometry_key")) if storage.configured() else e["geometry_url"]
    e["public_qc"] = _public_url(e.get("qc_key")) if storage.configured() else e["qc_url"]
    e["preview_url"] = e["cleaned_url"] or e["public_cleaned"]
    return e


@router.get("/status")
def status():
    d = db()
    counts = {}
    for r in d.q("SELECT state, COUNT(*) AS n FROM cleanup_episodes GROUP BY state"):
        counts[r["state"]] = r["n"]
    return {
        "r2": {"configured": storage.configured(), "bucket": (storage.settings() or {}).get("bucket") if storage.configured() else ""},
        "gpu": gpu_pod.public() | orchestrate.public_pods(),
        "counts": counts,
        "batches": (d.one("SELECT COUNT(*) AS n FROM cleanup_batches") or {}).get("n") or 0,
        "engine": "minimax",
        "elastic": scheduler.snapshot(d),
        "caption_styles": style_choices(),
        "note": "Queue fills subtitle-platform L40S boxes up to max GPU slots. Idle extras stop after grace. keep-1 is never stopped. Dub CPU/GPU are not used.",
    }


@router.get("/settings")
def get_settings():
    d = db()
    keys = ("drive_folder_id", "max_gpu_slots", "idle_grace_s")
    return {k: _setting(d, k) for k in keys} | {"gpu": gpu_pod.public(), "r2": {"configured": storage.configured()}}


@router.put("/settings")
def put_settings(body: dict):
    d = db()
    allowed = {"drive_folder_id", "max_gpu_slots", "idle_grace_s"}
    for k, v in (body or {}).items():
        if k in allowed:
            _set(d, k, str(v) if v is not None else "")
    return get_settings()


def _show_name(batch):
    pol = _policy_dict((batch or {}).get("policy"))
    return (pol.get("show_name") or (batch or {}).get("show_code") or "").strip()


def _with_show(batch):
    if not batch:
        return batch
    batch["policy"] = _policy_dict(batch.get("policy"))
    batch["show_name"] = _show_name(batch)
    return batch


@router.get("/batches")
def list_batches(request: Request):
    d = db()
    where, args = _own(request)
    rows = d.q(f"SELECT b.* FROM cleanup_batches b WHERE 1=1{where} ORDER BY b.id DESC LIMIT 80", args)
    for r in rows:
        _with_show(r)
        r["counts"] = {x["state"]: x["n"] for x in d.q(
            "SELECT state, COUNT(*) AS n FROM cleanup_episodes WHERE batch_id=? GROUP BY state", (r["id"],))}
        r["episodes"] = (d.one("SELECT COUNT(*) AS n FROM cleanup_episodes WHERE batch_id=?", (r["id"],)) or {}).get("n") or 0
    return rows


@router.get("/batches/{bid}")
def get_batch(bid: int):
    d = db()
    b = d.one("SELECT * FROM cleanup_batches WHERE id=?", (bid,))
    if not b:
        raise HTTPException(404, "batch not found")
    _with_show(b)
    eps = d.q("SELECT * FROM cleanup_episodes WHERE batch_id=? ORDER BY number, id", (bid,))
    b["episodes"] = [_decorate(e) for e in eps]
    b["counts"] = {}
    for e in eps:
        b["counts"][e["state"]] = b["counts"].get(e["state"], 0) + 1
    return b


@router.delete("/batches/{bid}")
def remove_batch(bid: int):
    """Remove this cleaning show from the list. Cleaned files on R2 are left in place."""
    d = db()
    b = d.one("SELECT * FROM cleanup_batches WHERE id=?", (bid,))
    if not b:
        raise HTTPException(404, "batch not found")
    try:
        pods = orchestrate.list_cleanup_pods()
    except orchestrate.OrchestrateError:
        pods = []
    eps = d.q("SELECT * FROM cleanup_episodes WHERE batch_id=?", (bid,))
    for e in eps:
        if e["state"] in ("QUEUED", "RETRY_WAIT", "ASSIGNED", "RUNNING", "NEEDS_REVIEW", "REVIEW"):
            scheduler.cancel(d, e, pods)
    ids = [e["id"] for e in eps]
    for eid in ids:
        d.ex("DELETE FROM cleanup_reviews WHERE episode_id=?", (eid,))
    d.ex("DELETE FROM cleanup_events WHERE batch_id=?", (bid,))
    d.ex("DELETE FROM cleanup_episodes WHERE batch_id=?", (bid,))
    d.ex("DELETE FROM cleanup_batches WHERE id=?", (bid,))
    _event(d, type="batch.removed", payload={"batch_id": bid, "show": b.get("show_code") or "", "episodes": len(ids)})
    return {"ok": True, "batch_id": bid, "episodes": len(ids)}


@router.delete("/episodes/{eid}")
def remove_episode(eid: int):
    """Take one failed or cancelled episode out of its show, so a new sheet can add that number again."""
    d = db()
    e = d.one("SELECT * FROM cleanup_episodes WHERE id=?", (eid,))
    if not e:
        raise HTTPException(404, "episode not found")
    if e["state"] not in ("FAILED", "CANCELLED", "IMPORTED"):
        raise HTTPException(409, "only a failed or cancelled episode can be removed; cancel it first")
    if scheduler._job(e).get("stop_pending"):
        raise HTTPException(409, "its machine is still stopping; try again in a minute")
    d.ex("DELETE FROM cleanup_reviews WHERE episode_id=?", (eid,))
    d.ex("DELETE FROM cleanup_events WHERE episode_id=?", (eid,))
    d.ex("DELETE FROM cleanup_episodes WHERE id=?", (eid,))
    _event(d, batch_id=e["batch_id"], type="episode.removed", payload={"number": e["number"], "was": e["state"]})
    return {"ok": True, "id": eid, "number": e["number"]}


@router.get("/queue")
def cleanup_queue():
    """Which episodes have a cleaning machine, and which are still waiting."""
    d = db()
    rows = d.q(
        "SELECT e.*, b.policy AS batch_policy FROM cleanup_episodes e "
        "JOIN cleanup_batches b ON b.id=e.batch_id "
        "WHERE e.state IN ('QUEUED','ASSIGNED','RUNNING') ORDER BY e.id")
    working, queued = [], []
    by_pod = {}
    for e in rows:
        job = scheduler._job(e)
        item = {
            "id": e["id"], "batch_id": e["batch_id"], "show_code": e.get("show_code") or "",
            "show_name": _show_name({"show_code": e.get("show_code"), "policy": e.get("batch_policy")}),
            "number": e["number"], "state": e["state"], "progress": e.get("progress") or 0,
            "message": e.get("message") or "", "pod_name": job.get("pod_name") or "",
        }
        if e["state"] == "QUEUED":
            queued.append(item)
        else:
            working.append(item)
            if item["pod_name"]:
                by_pod[item["pod_name"]] = item
    pods = []
    gpu_error = ""
    try:
        listed = orchestrate.public_pods()
        pods = listed.get("pods") or []
        gpu_error = listed.get("error") or ""
    except Exception as ex:
        gpu_error = str(ex)[:200]
    machines = []
    seen = set()
    for p in pods:
        name = p.get("name") or ""
        seen.add(name)
        machines.append({
            "name": name, "status": p.get("status") or "", "gpu": p.get("gpu") or "",
            "keep": bool(p.get("keep")), "episode": by_pod.get(name),
        })
    for name, item in by_pod.items():
        if name not in seen:
            machines.append({"name": name, "status": "RUNNING", "gpu": "", "keep": False, "episode": item})
    return {
        "machines": machines, "working": working, "queued": queued,
        "elastic": scheduler.snapshot(d), "gpu_error": gpu_error,
    }


@router.get("/batches/{bid}/results.xlsx")
def batch_results(bid: int):
    b = get_batch(bid)
    body = results.workbook(b["episodes"])
    return Response(body, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="cleanup_batch_{bid}.xlsx"'})


@router.post("/imports")
async def create_import(file: UploadFile = File(...)):
    data = await file.read()
    if len(data) > 20 * 1024 * 1024:
        raise HTTPException(400, "sheet is over 20 MB")
    preview = sheet.tabs_and_preview(data, file.filename or "sheet.csv")
    token = hashlib.sha256(data).hexdigest()
    d = db()
    _set(d, f"import:{token}:name", file.filename or "sheet")
    return {"import_id": token, "filename": file.filename, "size": len(data), **preview}


@router.post("/imports/{import_id}/apply")
async def apply_import(import_id: str, request: Request, file: UploadFile = File(...),
                       tab: str = Form(None), defaults: str = Form("{}")):
    data = await file.read()
    if hashlib.sha256(data).hexdigest() != import_id:
        raise HTTPException(400, "file does not match this import")
    try:
        defaults_d = json.loads(defaults or "{}")
    except json.JSONDecodeError:
        raise HTTPException(400, "defaults must be JSON")
    allow_file = envfile.get("CLEANUP_LOCAL", "").strip().lower() in ("1", "true", "yes") or bool(
        defaults_d.get("allow_file") and auth.is_admin(_user(request)))      # file:// reads this server's own disk
    try:
        defaults_d["caption_style"] = normalize_style(defaults_d.get("caption_style") or "auto", allow_auto=True)
    except ValueError as e:
        raise HTTPException(400, str(e))
    show_name = str(defaults_d.get("show_name") or defaults_d.get("show_id") or "").strip()
    if show_name:
        defaults_d["show_name"] = show_name
        defaults_d["show_id"] = defaults_d.get("show_id") or show_name
    parsed = sheet.parse_rows(data, file.filename or "", tab, defaults_d, allow_file=allow_file)
    d = db()
    t = now()
    bid = d.insert("cleanup_batches", show_code=(defaults_d.get("show_id") or show_name or ""),
                   import_hash=import_id, policy=defaults_d, state="imported", created=t,
                   owner_id=_user(request).get("id"))
    n = 0
    for rec in parsed["ok"]:
        fp = hashlib.sha256(f"{rec['video']}|{rec['number']}".encode()).hexdigest()
        d.insert(
            "cleanup_episodes", batch_id=bid, show_code=rec.get("show") or defaults_d.get("show_id") or "",
            number=rec["number"], workflow=rec["workflow"], video_url=rec["video"], srt_url=rec.get("srt") or "",
            fingerprint=fp, state="IMPORTED", created=t, updated=t,
        )
        n += 1
    _event(d, batch_id=bid, type="batch.imported", payload={"ok": n, "bad": parsed["bad"]})
    return {"batch_id": bid, "ok": n, "bad": parsed["bad"]}


@router.post("/batches/{bid}/sheet")
async def add_sheet(bid: int, file: UploadFile = File(...), tab: str = Form(None)):
    """Add more episodes to a show that already exists. Episode numbers already in the show are skipped."""
    d = db()
    b = d.one("SELECT * FROM cleanup_batches WHERE id=?", (bid,))
    if not b:
        raise HTTPException(404, "batch not found")
    data = await file.read()
    if len(data) > 20 * 1024 * 1024:
        raise HTTPException(400, "sheet is over 20 MB")
    _with_show(b)
    show = b.get("show_name") or b.get("show_code") or ""
    allow_file = envfile.get("CLEANUP_LOCAL", "").strip().lower() in ("1", "true", "yes")
    parsed = sheet.parse_rows(data, file.filename or "", tab, {"show_id": show, "show_name": show}, allow_file=allow_file)
    have = {int(r["number"]) for r in d.q("SELECT number FROM cleanup_episodes WHERE batch_id=?", (bid,))}
    t = now()
    added, skipped = [], []
    for rec in parsed["ok"]:
        number = int(rec["number"])
        if number in have:
            skipped.append({"number": number, "reason": f"EP {number} is already in this show"})
            continue
        fp = hashlib.sha256(f"{rec['video']}|{number}".encode()).hexdigest()
        eid = d.insert(
            "cleanup_episodes", batch_id=bid, show_code=show, number=number, workflow=rec["workflow"],
            video_url=rec["video"], srt_url=rec.get("srt") or "", fingerprint=fp,
            state="QUEUED", message="waiting for an L40S", created=t, updated=t,
        )
        have.add(number)
        added.append({"id": eid, "number": number})
    if added:
        d.update("cleanup_batches", bid, state="running", started=b.get("started") or t)
        scheduler.ensure_loop(db)
        scheduler.tick(d, execute=False)
    _event(d, batch_id=bid, type="batch.sheet", payload={"added": [a["number"] for a in added], "skipped": skipped, "bad": parsed["bad"]})
    return {"batch_id": bid, "added": added, "skipped": skipped, "bad": parsed["bad"]}


def _fetch_source(url: str, dest: Path):
    dest.mkdir(parents=True, exist_ok=True)
    p = urlparse(url)
    if p.scheme == "file":
        src = Path(p.path)
        if not src.is_file():
            raise RuntimeError("source file not found")
        out = dest / src.name
        shutil.copy2(src, out)
        return out
    if p.scheme in ("http", "https"):
        from .. import linksheet
        return Path(linksheet.fetch(url, dest, "src_video"))
    if storage.configured():
        out = dest / (Path(p.path).name or "source.mp4")
        storage.download(url, out)
        return out
    raise RuntimeError("source file not found")


def _store(path: Path, key: str):
    """Keep the local file and also PUT to R2 so the cleaned master is not lost on this Mac."""
    p = Path(path)
    if not p.is_file():
        raise RuntimeError(f"missing file to store: {p}")
    if not storage.configured():
        return str(p)
    if p.stat().st_size > 32 * (1 << 20):
        storage.put_big_file(p, key)
    else:
        storage.put_file(p, key)
    return key


def _run_one(d, ep, *, allow_local=False, max_seconds=0, caption_style="auto"):
    t = now()
    d.update("cleanup_episodes", ep["id"], state="RUNNING", message="probing source", progress=0.05, updated=t)
    work = Path(os.environ.get("CLEANUP_WORK") or "/tmp/cleanup-platform-work") / (ep.get("show_code") or "SHOW") / f"ep{ep['number']}" / f"c{ep['id']}"
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    src = _fetch_source(ep["video_url"], work / "in")
    d.update("cleanup_episodes", ep["id"], message="detecting masks", progress=0.2, updated=now())
    source_id = f"{ep.get('show_code') or 'SHOW'}-EP{ep['number']}-src"
    cleaned_id = f"{ep.get('show_code') or 'SHOW'}-EP{ep['number']}-clean"
    bound = bool(gpu_pod.config().get("host") and gpu_pod.config().get("name", "").startswith(gpu_pod.ALLOWED_PREFIX))
    out = engine.run_episode(
        src, work, source_id=source_id, cleaned_id=cleaned_id,
        srt_path=None, use_gpu=(gpu_pod.attached() or bound) and not allow_local,
        allow_local=allow_local, max_seconds=max_seconds, caption_style=caption_style,
        job_id=f"{ep.get('show_code') or 'SHOW'}-ep{ep['number']}-c{ep['id']}".lower().replace(" ", "-"),
    )
    d.update("cleanup_episodes", ep["id"], message="uploading to R2", progress=0.85, updated=now())
    show, num = ep.get("show_code") or "SHOW", ep["number"]
    cleaned_key = _store(Path(out["cleaned"]), object_key(show, num, "cleaned.mp4"))
    geo_key = _store(Path(out["geometry"]), object_key(show, num, "geometry.json"))
    qc_key = _store(Path(out["qc"]), object_key(show, num, "qc.json"))
    dest_geo = work / "geometry.json"
    if Path(out["geometry"]).resolve() != dest_geo.resolve():
        shutil.copy2(out["geometry"], dest_geo)
    state = "REVIEW" if out["flags"] else "DONE"
    reason = None if not out["flags"] else f"{out['flags']} frames flagged for residual source subtitles"
    d.update(
        "cleanup_episodes", ep["id"],
        state=state, reason=reason, message="ok" if state == "DONE" else reason,
        progress=1, updated=now(),
        cleaned_key=cleaned_key, geometry_key=geo_key, qc_key=qc_key,
        hits=out["hits"], cue_count=out["frames"], frames_checked=out["frames_checked"], flags=out["flags"],
        caption_style=out.get("caption_style") or caption_style,
    )
    for rv in out.get("reviews") or []:
        d.insert("cleanup_reviews", episode_id=ep["id"], cue_or_frame=str(rv.get("frame")),
                 reason=rv.get("reason"), created=now())
    _event(d, batch_id=ep["batch_id"], episode_id=ep["id"], type="job.done",
           payload={"engine": out["engine"], "hits": out["hits"], "flags": out["flags"], "state": state})
    return {"id": ep["id"], "state": state, **{k: out[k] for k in ("hits", "flags", "engine") if k in out}}


def _policy_clip(d, bid):
    return _policy(d, bid)["max_seconds"]


def _policy_dict(raw):
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return data if isinstance(data, dict) else {}
    return {}


def _policy(d, bid):
    b = d.one("SELECT policy FROM cleanup_batches WHERE id=?", (bid,)) or {}
    pol = _policy_dict(b.get("policy"))
    try:
        clip = float(pol.get("max_seconds") or 0)
    except (TypeError, ValueError):
        clip = 0.0
    try:
        style = normalize_style(pol.get("caption_style") or "auto", allow_auto=True)
    except ValueError:
        style = "auto"
    return {"max_seconds": clip, "caption_style": style}


def _run_one_on_pod(d, ep, pod):
    """Called from the elastic scheduler with gpu_pod already bound to this L40S."""
    pol = _policy(d, ep["batch_id"])
    try:
        return _run_one(d, ep, allow_local=False, max_seconds=pol["max_seconds"],
                        caption_style=pol["caption_style"])
    except Exception as ex:
        d.update("cleanup_episodes", ep["id"], state="FAILED", reason=str(ex)[:500],
                 message=str(ex)[:200], updated=now())
        return {"id": ep["id"], "state": "FAILED", "error": str(ex)[:200]}
    finally:
        left = d.one(
            "SELECT COUNT(*) AS n FROM cleanup_episodes WHERE batch_id=? AND "
            "state NOT IN ('DONE','REVIEW','FAILED')", (ep["batch_id"],))
        if left and int(left.get("n") or 0) == 0:
            d.update("cleanup_batches", ep["batch_id"], state="done", ended=now())


def _run_batch(bid: int, *, allow_local=False):
    d = db()
    ran = []
    pol = _policy(d, bid)
    with _lock:
        for e in d.q("SELECT * FROM cleanup_episodes WHERE batch_id=? AND state IN ('IMPORTED','FAILED') ORDER BY number", (bid,)):
            try:
                ran.append(_run_one(d, e, allow_local=allow_local, max_seconds=pol["max_seconds"],
                                    caption_style=pol["caption_style"]))
            except Exception as ex:
                d.update("cleanup_episodes", e["id"], state="FAILED", reason=str(ex)[:500],
                         message=str(ex)[:200], updated=now())
                ran.append({"id": e["id"], "state": "FAILED", "error": str(ex)[:200]})
    d.update("cleanup_batches", bid, state="done", ended=now())
    return ran


@router.post("/gpu/ensure")
def gpu_ensure(body: dict = None):
    """Reuse/resume subtitle-platform-* ; create one L40S if none are up and stock exists. Never stops keep-1."""
    body = body or {}
    create = body.get("create", True)
    try:
        max_new = int(body.get("max_new") if body.get("max_new") is not None else (_setting(db(), "max_gpu_slots") or elastic.DEFAULT_MAX_SLOTS) or 0)
    except (TypeError, ValueError):
        max_new = elastic.DEFAULT_MAX_SLOTS
    try:
        out = orchestrate.ensure(create=bool(create), max_new=max_new)
    except orchestrate.OrchestrateError as e:
        raise HTTPException(400, str(e)[:400])
    return out


@router.get("/gpu/pods")
def gpu_pods():
    return orchestrate.public_pods() | {"attached": gpu_pod.public()}


@router.post("/batches/{bid}/start")
def start_batch(bid: int, sync: bool = Query(False)):
    """Queue this batch and let the elastic L40S scheduler assign episodes to pods."""
    d = db()
    b = d.one("SELECT * FROM cleanup_batches WHERE id=?", (bid,))
    if not b:
        raise HTTPException(404, "batch not found")
    t = now()
    n = 0
    for e in d.q("SELECT id FROM cleanup_episodes WHERE batch_id=? AND state IN ('IMPORTED','FAILED')", (bid,)):
        d.update("cleanup_episodes", e["id"], state="QUEUED", message="waiting for an L40S", job=None, updated=t)
        n += 1
    d.update("cleanup_batches", bid, state="running", started=t)
    # The leader's loop sends the jobs (one instance only, even during a deploy); this request only queues.
    scheduler.ensure_loop(db)
    planned = scheduler.tick(d, execute=False)
    return {"batch_id": bid, "queued": n, "engine": "minimax", "elastic": scheduler.snapshot(d),
            "plan": planned}


def start_queue():
    """App startup: the cleanup loop runs on every instance; only the lock holder schedules."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    scheduler.ensure_loop(db)


@router.post("/batches/{bid}/run-local")
def run_local(bid: int):
    """OpenCV on this Mac — tests only. Production Start cleanup never uses this."""
    d = db()
    b = d.one("SELECT * FROM cleanup_batches WHERE id=?", (bid,))
    if not b:
        raise HTTPException(404, "batch not found")
    d.update("cleanup_batches", bid, state="running", started=now())
    ran = _run_batch(bid, allow_local=True)
    return {"batch_id": bid, "ran": ran, "engine": "local"}


@router.post("/clips")
async def upload_clips(
    request: Request,
    files: list[UploadFile] = File(...),
    caption_style: str = Form("auto"),
    max_seconds: float = Form(10),
    show_code: str = Form("LIVE"),
    start: str = Form("0"),
):
    """Queue uploaded source clips. Default caption style is auto-detect; default clip is 10s."""
    try:
        style = normalize_style(caption_style or "auto", allow_auto=True)
    except ValueError as e:
        raise HTTPException(400, str(e))
    try:
        clip = float(max_seconds or 0)
    except (TypeError, ValueError):
        clip = 10.0
    if not files:
        raise HTTPException(400, "attach at least one video")
    d = db()
    t = now()
    lib = envfile.get("DUBSTUDIO_LIBRARY") or os.environ.get("CLEANUP_WORK") or "/tmp/cleanup-platform-work"
    root = Path(lib) / "cleanup_uploads" / str(int(t))
    root.mkdir(parents=True, exist_ok=True)
    bid = d.insert(
        "cleanup_batches", show_code=show_code or "LIVE",
        policy={"caption_style": style, "max_seconds": clip},
        state="imported", created=t, owner_id=_user(request).get("id"),
    )
    n = 0
    for i, f in enumerate(files, start=1):
        raw = await f.read()
        if not raw:
            continue
        suffix = Path(f.filename or "clip.mp4").suffix or ".mp4"
        dest = root / f"ep{i}{suffix}"
        dest.write_bytes(raw)
        video_url = dest.resolve().as_uri()
        if storage.configured():
            key = object_key(show_code or "LIVE", i, f"src{suffix}")
            _store(dest, key)
            video_url = key
        d.insert(
            "cleanup_episodes", batch_id=bid, show_code=show_code or "LIVE", number=i,
            workflow="motion", video_url=video_url, state="IMPORTED",
            created=t, updated=t, message=f.filename or dest.name,
        )
        n += 1
    if n < 1:
        raise HTTPException(400, "no video bytes")
    _event(d, batch_id=bid, type="clips.uploaded", payload={"ok": n, "caption_style": style, "max_seconds": clip})
    if str(start).strip().lower() in ("1", "true", "yes", "on"):
        start_batch(bid)
    return {"batch_id": bid, "ok": n, "caption_style": style, "max_seconds": clip}


@router.post("/detect-style")
async def detect_style(file: UploadFile = File(...)):
    """Sample a clip on this Mac and name the burned-in look. No GPU."""
    suffix = Path(file.filename or "clip.mp4").suffix or ".mp4"
    tmp = Path(tempfile.mkdtemp(prefix="caption-style-"))
    dest = tmp / f"clip{suffix}"
    try:
        dest.write_bytes(await file.read())
        from .worker.build_caption_mask import resolve_caption_style
        style, report = resolve_caption_style(dest, "auto")
        return {"style": style, "label": next((s["label"] for s in style_choices() if s["id"] == style), style),
                "report": report}
    except Exception as ex:
        raise HTTPException(400, str(ex)[:400])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@router.post("/episodes/{eid}/cancel")
def cancel_ep(eid: int):
    """Stop this episode's cleaning. A running job is stopped on its pod; idle extra pods stop after the grace."""
    d = db()
    e = d.one("SELECT * FROM cleanup_episodes WHERE id=?", (eid,))
    if not e:
        raise HTTPException(404, "episode not found")
    try:
        pods = orchestrate.list_cleanup_pods()
    except orchestrate.OrchestrateError:
        pods = []
    state = scheduler.cancel(d, e, pods)
    _event(d, batch_id=e["batch_id"], episode_id=eid, type="job.cancelled", payload={"was": e["state"]})
    scheduler.ensure_loop(db)
    return {"id": eid, "state": state}


@router.post("/batches/{bid}/cancel")
def cancel_batch(bid: int):
    """Cancel every episode of this batch that is queued, cleaning or waiting for review."""
    d = db()
    if not d.one("SELECT id FROM cleanup_batches WHERE id=?", (bid,)):
        raise HTTPException(404, "batch not found")
    try:
        pods = orchestrate.list_cleanup_pods()
    except orchestrate.OrchestrateError:
        pods = []
    out = {}
    for e in d.q("SELECT * FROM cleanup_episodes WHERE batch_id=? AND state IN "
                 "('QUEUED','RETRY_WAIT','ASSIGNED','RUNNING','NEEDS_REVIEW','REVIEW')", (bid,)):
        out[e["id"]] = scheduler.cancel(d, e, pods)
    d.update("cleanup_batches", bid, state="cancelled", ended=now())
    scheduler.ensure_loop(db)
    return {"batch_id": bid, "cancelled": len(out)}


@router.post("/episodes/{eid}/retry")
def retry_ep(eid: int):
    d = db()
    e = d.one("SELECT * FROM cleanup_episodes WHERE id=?", (eid,))
    if not e:
        raise HTTPException(404, "episode not found")
    if e["state"] in scheduler.ACTIVE_STATES or e["state"] == "QUEUED":
        raise HTTPException(409, "this episode is queued or cleaning right now")
    _close_reviews(d, eid, "superseded")
    d.update("cleanup_episodes", eid, state="QUEUED", reason=None, message="retry: waiting for an L40S",
             job=scheduler.new_run(), updated=now())
    scheduler.ensure_loop(db)
    return {"id": eid, "state": "QUEUED"}


def _close_reviews(d, eid, decision):
    d.ex("UPDATE cleanup_reviews SET decision=?, decided=? WHERE episode_id=? AND decision IS NULL",
         (decision, now(), eid))


@router.get("/reviews")
def list_reviews(request: Request):
    d = db()
    where, args = _own(request)
    return d.q(
        "SELECT r.*, e.show_code, e.number FROM cleanup_reviews r "
        "JOIN cleanup_episodes e ON e.id=r.episode_id JOIN cleanup_batches b ON b.id=e.batch_id "
        f"WHERE r.decision IS NULL{where} ORDER BY r.id DESC LIMIT 200", args)


MASK_DECISIONS = ("caption", "blank")
LEFTOVER_DECISIONS = ("approve", "reclean")


@router.post("/reviews/{rid}/decision")
def decide(rid: int, body: dict):
    """One review row.

    Mask rows (NEEDS_REVIEW): caption = clean these frames, blank = leave them. When none is open the
    masks are rebuilt on the pod with these decisions (no OCR again) and the episode is cleaned.
    Leftover rows (REVIEW): approve = the cleaned frames are fine; reclean = clean the episode again.
    When none is open and all were approved the episode is DONE."""
    d = db()
    r = d.one("SELECT * FROM cleanup_reviews WHERE id=?", (rid,))
    if not r:
        raise HTTPException(404, "review not found")
    decision = (body or {}).get("decision") or "approve"
    is_mask = str(r.get("reason") or "").startswith("mask:")
    if decision not in (MASK_DECISIONS if is_mask else LEFTOVER_DECISIONS):
        raise HTTPException(400, f"{decision!r} is not a decision for this review")
    d.update("cleanup_reviews", rid, decision=decision, decided=now(), operator=(body or {}).get("operator") or "")
    eid = r["episode_id"]
    if decision == "reclean":
        _close_reviews(d, eid, "superseded")
        d.update("cleanup_episodes", eid, state="QUEUED", job=scheduler.new_run(), reason=None,
                 message="re-clean asked by the reviewer", updated=now())
        scheduler.ensure_loop(db)
        return {"ok": True, "open": 0, "state": "QUEUED"}
    open_n = d.one("SELECT COUNT(*) AS n FROM cleanup_reviews WHERE episode_id=? AND decision IS NULL",
                   (eid,))["n"]
    state = None
    if open_n == 0 and is_mask:
        state = _requeue_with_overrides(d, eid)
    elif open_n == 0:
        state = "DONE"
        d.update("cleanup_episodes", eid, state="DONE", reason=None, message="leftover flags approved", updated=now())
    return {"ok": True, "open": open_n, "state": state}


def _requeue_with_overrides(d, eid):
    """Every mask range is decided: write the decisions to R2 and queue a rebuild + clean."""
    e = d.one("SELECT * FROM cleanup_episodes WHERE id=?", (eid,))
    job = scheduler._job(e)
    if not job.get("masks_key") or not job.get("base"):
        raise HTTPException(409, "this episode has no masks to rebuild")
    ranges = []
    for r in d.q("SELECT * FROM cleanup_reviews WHERE episode_id=? AND reason LIKE ? "
                 "AND decision IN ('caption','blank') AND mask_version=?", (eid, "mask:%", job.get("attempt"))):
        a, _, b = str(r["cue_or_frame"]).partition("-")
        ranges.append({"start": int(a), "end": int(b or a), "decision": r["decision"], "by": r.get("operator") or ""})
    key = f"{job['base']}/overrides.json"
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "overrides.json"
        p.write_text(json.dumps({"ranges": ranges}))
        storage.put_file(p, key)
    job["overrides_key"] = key
    d.update("cleanup_episodes", eid, state="QUEUED", job=json.dumps(job), reason=None,
             message=f"{len(ranges)} mask ranges decided; rebuilding masks and cleaning", updated=now())
    scheduler.ensure_loop(db)
    return "QUEUED"


@router.get("/episodes/{eid}")
def get_episode(eid: int):
    d = db()
    e = d.one("SELECT * FROM cleanup_episodes WHERE id=?", (eid,))
    if not e:
        raise HTTPException(404, "episode not found")
    e = _decorate(e)
    e["reviews"] = d.q("SELECT * FROM cleanup_reviews WHERE episode_id=? ORDER BY id", (eid,))
    e["r2"] = {"configured": storage.configured(), "cleaned_key": e.get("cleaned_key") or ""}
    return e


@router.get("/episodes/{eid}/file/{name}")
def episode_file(eid: int, name: str):
    d = db()
    e = d.one("SELECT * FROM cleanup_episodes WHERE id=?", (eid,))
    if not e:
        raise HTTPException(404, "episode not found")
    base = scheduler._job(e).get("base")
    if base and name in V2_FILES and storage.configured():
        from fastapi.responses import RedirectResponse
        return RedirectResponse(storage.presign(f"{base}/{name}", 3600))
    allowed = {
        "cleaned.mp4": e.get("cleaned_key"),
        "geometry.json": e.get("geometry_key"),
        "qc.json": e.get("qc_key"),
    }
    key = allowed.get(name)
    if not key:
        raise HTTPException(404, "file not found")
    media = "video/mp4" if name.endswith(".mp4") else "application/json"
    p = Path(key)
    if p.is_file():
        return FileResponse(p, media_type=media, filename=name)
    work = Path(os.environ.get("CLEANUP_WORK") or "/tmp/cleanup-platform-work") / (e.get("show_code") or "SHOW") / f"ep{e['number']}" / f"c{e['id']}"
    local = work / name
    if local.is_file():
        return FileResponse(local, media_type=media, filename=name)
    if storage.configured() and not str(key).startswith("/"):
        url = _public_url(key)
        if url:
            from fastapi.responses import RedirectResponse
            return RedirectResponse(url)
    raise HTTPException(404, "file is not on this machine or R2")


def validate_episode_geometry(work_dir, geo_path, *, source_id=None, cleaned_id=None, width=None, height=None, fps=None):
    from .geometry import load_geometry, validate_geometry
    geo = load_geometry(geo_path)
    return geo, validate_geometry(geo, source_id=source_id, cleaned_id=cleaned_id,
                                  width=width, height=height, fps=fps)
