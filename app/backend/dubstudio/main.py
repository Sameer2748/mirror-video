"""FastAPI app: REST API under /api, live events on /api/ws, the built UI at /."""
import asyncio, csv, io, json, os, re, shutil, tempfile, threading, time, zipfile
from pathlib import Path
from fastapi import FastAPI, HTTPException, UploadFile, File, Form, WebSocket, WebSocketDisconnect, Body, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from starlette.background import BackgroundTask
from fastapi.staticfiles import StaticFiles
from .config import cfg, ROOT
from .db import DB, now
from .events import bus
from .runner import Runner, drop_previous_render
from . import auth, busy as busy_mod, envfile, epslot, gen, imports, linksheet, presets, scan, deliver, names as nm, settings as stg, smooth, storage, subzoom, timeline as tlm
from .pipeline import steps as pipeline_steps
from .pipeline import decisions as dec
from .cleanup import api as cleanup_api

app = FastAPI(title="Mirror Video", version="0.1.0")
app.include_router(cleanup_api.router)
state = {}


def db() -> DB:
    return state["db"]


def runner() -> Runner:
    return state["runner"]


@app.on_event("startup")
def _startup():
    cfg.library.mkdir(parents=True, exist_ok=True)
    state["db"] = DB(cfg.db_path)
    cleanup_api.attach(lambda: state["db"])
    bus.db = state["db"]
    bus.connect_redis(envfile.get("REDIS_URL"))      # one machine: not needed; several: every replica hears it all
    state["runner"] = Runner(state["db"])
    state["runner"].start()
    gen_interrupted(state["db"])
    accounts_ready(state["db"])
    try:
        cleanup_api.start_queue()
    except Exception as ex:
        print("cleanup queue:", str(ex)[:200])
    try:
        stg.daily_backup(state["db"].conn, cfg.library)
        if storage.configured() and storage.settings()["db_sync"]:
            threading.Thread(target=_push_db_quietly, daemon=True).start()
        storage.start_worker(state["db"])          # finishes any upload that was running when the app stopped
    except Exception as ex:
        print("backup:", ex)


def accounts_ready(d):
    """The first account (app/.env ADMIN_USERNAME / ADMIN_PASSWORD) and, on an older library, every show without an
    owner goes to that account -- so nothing the owner made before accounts existed disappears."""
    with d.setup_lock():                             # two processes must not both make the first account
        auth.seed(d)
        admin = d.one("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1")
        if admin and d.one("SELECT id FROM shows WHERE owner_id IS NULL LIMIT 1"):
            d.ex("UPDATE shows SET owner_id=? WHERE owner_id IS NULL", (admin["id"],))


def _push_db_quietly():
    try:
        storage.push_db(state["db"].conn, cfg.library)
    except Exception as ex:
        print("R2 database copy:", str(ex)[:200])


def gen_interrupted(d):
    """AI chats / videos that were being made when the app stopped cannot finish: say so (the panel offers Try again)."""
    d.ex("UPDATE gen_threads SET status='error', error='interrupted: the app restarted while preparing this chat. "
         "Press Try again.' WHERE status IN ('frames','analysing','writing')")
    d.ex("UPDATE gen_jobs SET status='failed', error='interrupted: the app restarted while the video was being made. "
         "Generate again.' WHERE status IN ('starting','queued','running')")


@app.on_event("shutdown")
def _shutdown():
    storage.stop_worker()
    if "runner" in state:
        state["runner"].shutdown()


def _get(table, id_):
    row = db().one(f"SELECT * FROM {table} WHERE id=?", (id_,))
    if not row:
        name = {"batches": "batch"}.get(table, table[:-1])
        raise HTTPException(404, f"{name} {id_} not found")
    return row


# ---------------- accounts: who is signed in, and what they may open ----------------
# Everyone sees their own shows and episodes; the admin (the owner) sees them all. The check is done once here,
# for every /api path that carries an id, so no endpoint can forget it.
PUBLIC_API = {"/api/info", "/api/auth/login", "/api/auth/logout", "/api/auth/me"}


def _api_is_public(path):
    if path in PUBLIC_API:
        return True
    return path.startswith("/api/export-media/")
ADMIN_API = (re.compile(r"^/api/users"), re.compile(r"^/api/settings/"), re.compile(r"^/api/restart$"),
             re.compile(r"^/api/storage/db"))
OWNED_API = re.compile(r"^/api/(shows|episodes|jobs|markers|uploads|batches)/(\d+)")
OWNER_SQL = {
    "shows": "SELECT owner_id FROM shows WHERE id=?",
    "episodes": "SELECT s.owner_id AS owner_id FROM episodes e JOIN shows s ON s.id=e.show_id WHERE e.id=?",
    "jobs": "SELECT s.owner_id AS owner_id FROM jobs j JOIN episodes e ON e.id=j.episode_id "
            "JOIN shows s ON s.id=e.show_id WHERE j.id=?",
    "markers": "SELECT s.owner_id AS owner_id FROM markers m JOIN episodes e ON e.id=m.episode_id "
               "JOIN shows s ON s.id=e.show_id WHERE m.id=?",
    "uploads": "SELECT s.owner_id AS owner_id FROM uploads u JOIN episodes e ON e.id=u.episode_id "
               "JOIN shows s ON s.id=e.show_id WHERE u.id=?",
    "batches": "SELECT s.owner_id AS owner_id FROM batches b JOIN shows s ON s.id=b.show_id WHERE b.id=?",
}


# Cleaning shows follow the same rule. One made before 2026-12-29 has no owner: only an admin opens it.
CLEANUP_ADMIN = re.compile(r"^/api/cleanup/(settings|gpu/)|^/api/cleanup/batches/\d+/run-local")
CLEANUP_OWNED = re.compile(r"^/api/cleanup(?:-targets|/(batches|episodes|reviews))/(\d+)")
CLEANUP_OWNER_SQL = {
    "batches": "SELECT owner_id FROM cleanup_batches WHERE id=?",
    "episodes": "SELECT b.owner_id AS owner_id FROM cleanup_episodes e JOIN cleanup_batches b ON b.id=e.batch_id WHERE e.id=?",
    "reviews": "SELECT b.owner_id AS owner_id FROM cleanup_reviews r JOIN cleanup_episodes e ON e.id=r.episode_id "
               "JOIN cleanup_batches b ON b.id=e.batch_id WHERE r.id=?",
}


def local_user():
    """Who we are when sign-in is switched off (AUTH_REQUIRED=false): the owner's own account."""
    row = db().one("SELECT * FROM users WHERE role='admin' ORDER BY id LIMIT 1")
    return auth.public(row) if row else {"id": None, "username": "local", "name": "This Mac", "role": "admin", "active": 1}


def user_of(request):
    if not auth.required():
        return local_user()
    return auth.public(auth.user_of_token(db(), request.cookies.get(auth.COOKIE)))


def me(request) -> dict:
    """The signed-in account of this request (the guard put it there)."""
    u = getattr(request.state, "user", None)
    return u or user_of(request) or {}


def _not_allowed(user, path, method):
    """None = allowed, else the message for a 403."""
    # Cleaning is open to every account. Its queue page (all shows, all machines) is for Manas only.
    if path.startswith("/api/cleanup/queue"):
        from . import spend_gate
        if not spend_gate.can_toggle(user):
            return "the cleaning queue is only for Manas"
    if not auth.is_admin(user):
        if CLEANUP_ADMIN.match(path) and method != "GET":
            return "only the owner's account can change this"
        m = CLEANUP_OWNED.match(path)
        if m:
            row = cleanup_api.db().one(CLEANUP_OWNER_SQL[m.group(1) or "episodes"], (int(m.group(2)),))
            if row is not None and row.get("owner_id") != user.get("id"):
                return "this belongs to another account"
        for rx in ADMIN_API:
            if rx.match(path):
                return "only the owner's account can change this"
        m = OWNED_API.match(path)
        if m:
            kind, id_ = m.group(1), int(m.group(2))
            row = db().one(OWNER_SQL[kind], (id_,))
            if row is None:
                return None                                   # it does not exist: the endpoint answers 404
            if row.get("owner_id") != user.get("id"):
                return "this belongs to another account"
    return None


@app.middleware("http")
async def accounts_guard(request: Request, call_next):
    path = request.url.path
    if not path.startswith("/api/") or _api_is_public(path) or "db" not in state:
        return await call_next(request)
    user = user_of(request)
    if not user:
        return JSONResponse({"detail": "sign in to use Mirror Video"}, status_code=401)
    request.state.user = user
    msg = _not_allowed(user, path, request.method)
    if msg:
        return JSONResponse({"detail": msg}, status_code=403)
    return await call_next(request)


@app.post("/api/auth/login")
def login(request: Request, body: dict = Body(...)):
    """{username, password} -> the account, and the session cookie."""
    try:
        user, token = auth.sign_in(db(), body.get("username"), body.get("password"),
                                   agent=request.headers.get("user-agent"), ip=request.client.host if request.client else None)
    except ValueError as ex:
        raise HTTPException(401, str(ex))
    out = JSONResponse({"user": auth.public(user), "required": auth.required()})
    out.set_cookie(value=token, **auth.cookie_kwargs())
    return out


@app.post("/api/auth/logout")
def logout(request: Request):
    auth.sign_out(db(), request.cookies.get(auth.COOKIE))
    out = JSONResponse({"ok": True})
    out.delete_cookie(auth.COOKIE, path="/")
    return out


@app.get("/api/auth/me")
def auth_me(request: Request):
    """Who is signed in (user = null when nobody is). The UI shows the sign-in screen on null."""
    return {"user": user_of(request), "required": auth.required(), "ttl_seconds": auth.ttl()}


@app.post("/api/auth/password")
def change_password(request: Request, body: dict = Body(...)):
    """Change your own password: {current, password}."""
    user = me(request)
    row = db().one("SELECT * FROM users WHERE id=?", (user.get("id"),)) if user.get("id") else None
    if not row:
        raise HTTPException(404, "no account to change")
    if not auth.verify_password(body.get("current") or "", row["pw"]):
        raise HTTPException(403, "the current password is wrong")
    try:
        auth.set_password(db(), row["id"], body.get("password"))
    except ValueError as ex:
        raise HTTPException(400, str(ex))
    user2, token = auth.sign_in(db(), row["username"], body.get("password"))
    out = JSONResponse({"user": auth.public(user2)})
    out.set_cookie(value=token, **auth.cookie_kwargs())        # stay signed in on this device
    return out


# ---------------- accounts: the owner manages them ----------------
@app.get("/api/users")
def list_users():
    rows = db().q("SELECT * FROM users ORDER BY id")
    out = []
    for r in rows:
        u = auth.public(r)
        u["shows"] = (db().one("SELECT COUNT(*) AS n FROM shows WHERE owner_id=?", (r["id"],)) or {}).get("n", 0)
        out.append(u)
    return out


@app.post("/api/users")
def add_user(body: dict = Body(...)):
    """{username, password, name, role: admin|editor}."""
    try:
        u = auth.create_user(db(), body.get("username"), body.get("password"), name=body.get("name"),
                             role=body.get("role") or "editor", email=body.get("email"))
    except ValueError as ex:
        raise HTTPException(400, str(ex))
    return auth.public(u)


@app.patch("/api/users/{uid}")
def patch_user(request: Request, uid: int, body: dict = Body(...)):
    """{name, email, role, active, password} -- the owner may switch an account off or give it a new password."""
    row = _get("users", uid)
    vals = {k: body[k] for k in ("name", "email") if k in body}
    if "role" in body:
        if body["role"] not in auth.ROLES:
            raise HTTPException(400, f"the role must be one of {', '.join(auth.ROLES)}")
        if row["role"] == "admin" and body["role"] != "admin" and _admins() <= 1:
            raise HTTPException(409, "there must be one owner account left")
        vals["role"] = body["role"]
    if "active" in body:
        if not body["active"] and row["role"] == "admin" and _admins() <= 1:
            raise HTTPException(409, "there must be one owner account left")
        if not body["active"]:
            db().ex("DELETE FROM sessions WHERE user_id=?", (uid,))
        vals["active"] = 1 if body["active"] else 0
    if vals:
        db().update("users", uid, updated=now(), **vals)
    if body.get("password"):
        try:
            auth.set_password(db(), uid, body["password"])
        except ValueError as ex:
            raise HTTPException(400, str(ex))
    return auth.public(_get("users", uid))


@app.delete("/api/users/{uid}")
def delete_user(request: Request, uid: int):
    """Remove an account. Its shows move to the account that does this, so no episode is lost."""
    row = _get("users", uid)
    if row["role"] == "admin" and _admins() <= 1:
        raise HTTPException(409, "there must be one owner account left")
    if uid == me(request).get("id"):
        raise HTTPException(409, "you cannot remove the account you are signed in with")
    db().ex("UPDATE shows SET owner_id=? WHERE owner_id=?", (me(request).get("id"), uid))
    db().ex("DELETE FROM users WHERE id=?", (uid,))
    return {"deleted": uid}


def _admins():
    return (db().one("SELECT COUNT(*) AS n FROM users WHERE role='admin' AND active=1") or {}).get("n", 0)


# ---------------- app info ----------------
@app.get("/api/info")
async def info():
    """Render health. Must not wait on the DB lock or a packed thread-pool slot (P5, 5s timeout)."""
    return {"version": "0.1.0", "ok": True, "config": cfg.as_dict(), "tools_found": True}


@app.get("/api/presets")
def get_presets():
    return {k: v for k, v in presets.PRESETS.items()}


# ---------------- shows ----------------
def _own_filter(request, column="owner_id"):
    user = me(request)
    if auth.is_admin(user):
        return "", []
    return f" AND {column}=?", [user.get("id")]


@app.get("/api/shows")
def list_shows(request: Request):
    where, args = _own_filter(request)
    shows = db().q(f"SELECT * FROM shows WHERE 1=1{where} ORDER BY name", args)
    if not shows:
        return shows
    ids = [s["id"] for s in shows]
    ph = ",".join("?" * len(ids))
    by_show = {sid: {} for sid in ids}
    for r in db().q(
            f"SELECT show_id, status, COUNT(*) AS n FROM episodes WHERE show_id IN ({ph}) "
            f"GROUP BY show_id, status", ids):
        by_show[r["show_id"]][r["status"]] = r["n"]
    for s in shows:
        s["episode_counts"] = by_show.get(s["id"]) or {}
    return shows


@app.post("/api/shows")
def create_show(request: Request, body: dict = Body(...)):
    name = (body.get("name") or "").strip(); code = re.sub(r"[^A-Za-z0-9]", "", body.get("code") or "").upper()
    folder = (body.get("folder") or "").strip()
    if not name or not code:
        raise HTTPException(400, "name and code are required")
    # Two kinds of show: one whose files already sit in a folder on this Mac, and one where the editor uploads them
    # in the browser (then the "folder" is the show's own staging folder in the library -- docs/09 §3).
    uploads = not folder
    if uploads:
        folder = str(cfg.library / "shows" / code)
        Path(folder).mkdir(parents=True, exist_ok=True)
    elif not Path(folder).expanduser().is_dir():
        raise HTTPException(400, f"folder not found: {folder}")
    # one show code on this Mac: the code decides the output file names, so two accounts must not write the same files
    old = db().one("SELECT id, owner_id FROM shows WHERE code=?", (code,))
    if old:
        mine = old.get("owner_id") == me(request).get("id")
        raise HTTPException(409, f"a show with code {code} exists" if mine else
                            f"a show with code {code} belongs to another account")
    prof = presets.preset(body.get("preset") or "NEW")
    prof.update(body.get("profile") or {})
    presets.normalize_profile_langs(prof)
    prof["uploads"] = uploads                                # the screens ask for uploads instead of folders
    if not prof.get("names_sheet") and not uploads:          # the localisation sheet, found in the show folder
        found = nm.find(Path(folder).expanduser())
        if found:
            prof["names_sheet"] = found[0]
    sid = db().insert("shows", name=name, code=code, folder=str(Path(folder).expanduser()), preset=body.get("preset"),
                      profile=prof, owner_id=me(request).get("id"), created=now(), updated=now())
    return _get("shows", sid)


@app.get("/api/shows/{sid}")
def get_show(sid: int):
    return _get("shows", sid)


@app.patch("/api/shows/{sid}")
def patch_show(sid: int, body: dict = Body(...)):
    s = _get("shows", sid)
    vals = {}
    for k in ("name", "folder"):
        if k in body:
            vals[k] = body[k]
    if "profile" in body:
        prof = s["profile"]; new = body["profile"]
        if "flags" in new:
            new = {**new, "flags": _flag_limits({**(prof.get("flags") or {}), **(new["flags"] or {})})}
        if "sub_styles" in new:
            cur = prof.get("sub_styles") or {}
            new = {**new, "sub_styles": {lang: _sub_style({**(cur.get(lang) or {}), **(v or {})})
                                         for lang, v in {**cur, **(new["sub_styles"] or {})}.items() if lang in ("dub", "en")}}
        prof.update(new)
        presets.normalize_profile_langs(prof)
        vals["profile"] = prof
    db().update("shows", sid, updated=now(), **vals)
    return _get("shows", sid)


FLAG_KEYS = ("slow", "slow_red", "fast", "fast_red", "drift_ms", "short_ms", "blur")


def _flag_limits(f):
    """The review flag limits of a show (design: "Review flags"), checked so the colours still make sense."""
    try:
        f = {k: float(f[k]) for k in FLAG_KEYS if k in f}
    except (TypeError, ValueError):
        raise HTTPException(400, "flag limits must be numbers")
    if any(v <= 0 for v in f.values()):
        raise HTTPException(400, "flag limits must be above 0")
    if f.get("slow_red", 0) >= f.get("slow", 1) or f.get("slow", 0.67) >= 1:
        raise HTTPException(400, "slow motion: red must be below yellow, and yellow below ×1")
    if f.get("fast", 1.5) <= 1 or f.get("fast_red", 9) <= f.get("fast", 1.5):
        raise HTTPException(400, "fast: yellow must be above ×1, and red above yellow")
    if f.get("blur", 0.25) >= 1:
        raise HTTPException(400, "blur: the share of the usual sharpness must be below 1 (e.g. 0.25)")
    return f


def _sub_style(st):
    """A subtitle style (one language): style box|strip, size 16-90 px (on a 1080 frame), bottom 0-500 px, alpha 0-1."""
    out = {}
    if st.get("style") not in (None, "box", "strip"):
        raise HTTPException(400, "subtitle style must be box or strip")
    if st.get("style"):
        out["style"] = st["style"]
    for k, lo, hi, cast in (("size", 16, 90, int), ("bottom", 0, 500, int), ("alpha", 0, 1, float)):
        v = st.get(k)
        if v in (None, ""):
            continue
        try:
            v = cast(float(v))
        except (TypeError, ValueError):
            raise HTTPException(400, f"subtitle {k} must be a number")
        if not lo <= v <= hi:
            raise HTTPException(400, f"subtitle {k} must be between {lo} and {hi}")
        out[k] = v
    return out


def show_names_sheet(show):
    """The show's localisation sheet: the one chosen on the show page, else the best one found in its folder."""
    return nm.for_show(show)


def names_sheet_for(eid):
    e = _get("episodes", eid); pth = show_names_sheet(_get("shows", e["show_id"]))
    if pth:
        return pth
    a = db().one("SELECT path FROM assets WHERE episode_id=? AND kind='names_csv' AND role='input'", (eid,))
    return a["path"] if a else None


@app.get("/api/shows/{sid}/names")
def get_names(sid: int):
    s = _get("shows", sid); pth = show_names_sheet(s)
    r = nm.read(pth) if pth else {"format": None, "names": [], "error": None}
    return {"path": pth, "chosen": bool((s.get("profile") or {}).get("names_sheet")), "format": r["format"],
            "count": len(r["names"]), "names": r["names"][:500], "error": r["error"],
            "candidates": nm.find(s["folder"]) if Path(s["folder"]).is_dir() else []}


@app.put("/api/shows/{sid}/names")
def put_names(sid: int, body: dict = Body(...)):
    """{"path": file} to use that sheet for the show, {"path": null} to let the app find it."""
    s = _get("shows", sid); prof = s["profile"]; pth = (body.get("path") or "").strip()
    if pth:
        p = Path(pth).expanduser()
        if not p.is_file() or p.suffix.lower() not in nm.SHEET_EXT:
            raise HTTPException(400, "choose a .csv or .xlsx file")
        r = nm.read(p)
        if not r["names"]:
            raise HTTPException(400, f"no names read from that sheet ({r['error'] or r['format']}): it needs the columns 'source name' and 'target name'")
        prof["names_sheet"] = str(p)
    else:
        prof.pop("names_sheet", None)
    db().update("shows", sid, profile=prof, updated=now())
    return get_names(sid)


@app.get("/api/shows/{sid}/names.csv")
def names_csv(sid: int):
    """The show's names in the house format (source name, target name), to download and keep in the show folder."""
    s = _get("shows", sid); pth = show_names_sheet(s)
    if not pth:
        raise HTTPException(404, "no localisation sheet found for this show")
    from fastapi.responses import Response
    return Response(nm.to_csv(nm.read(pth)["names"]), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{s["code"]}_localisation_names.csv"'})


@app.delete("/api/shows/{sid}")
def delete_show(sid: int):
    _get("shows", sid)
    db().ex("DELETE FROM shows WHERE id=?", (sid,))
    return {"deleted": sid}


# ---------------- episodes ----------------
def _episode_full(eid):
    e = _get("episodes", eid)
    e["assets"] = db().q("SELECT * FROM assets WHERE episode_id=? ORDER BY kind", (eid,))
    run = runner().latest_run(eid)
    e["run"] = run
    e["jobs"] = db().q("SELECT * FROM jobs WHERE episode_id=? AND run=? ORDER BY ord", (eid, run)) if run else []
    e["status"] = _status_if_in_flight(e["status"], e["jobs"])
    from .visits import display_status
    from . import visit_log
    try:
        e["cpu_visit"] = visit_log.live(db(), eid)
    except Exception:
        e["cpu_visit"] = None
    e["display_status"] = visit_log.chip(e["cpu_visit"]) or display_status(e["status"], e["jobs"])
    for j in e["jobs"]:
        j["label"] = (j.get("params") or {}).get("label", j["step"]); j.pop("params", None)
        if j["step"] == "check" and j["status"] in ("done", "failed"):
            res = runner().final_check_result(e["jobs"])
            j["check_passed"] = res["passed"]
            j["check_lines"] = res["lines"] or runner().log_tail(j["log_path"], 15)
    e["show"] = _get("shows", e["show_id"])
    from . import epslot
    e["stored_number"] = int(e["number"])
    e["number"] = epslot.public(e["stored_number"])
    out = Path(e["output_dir"] or "")
    e["output_existing"] = sorted(c.name for c in out.iterdir() if not c.name.startswith(".")) if e["output_dir"] and out.is_dir() else []
    if e["status"] == "queued":
        e["queue_position"] = runner().queue_position(eid)
    try:
        from .pipeline import story_beat as _sb
        e["story_beat"] = _sb.load(e["work_dir"])
    except Exception:
        e["story_beat"] = None
    return e


KIND_EXTS = {
    "src_video": (".mp4", ".mov", ".mkv", ".m4v", ".webm", ".avi", ".mxf"),
    "dub_audio": (".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus"),
    "dub_script": (".docx", ".doc", ".txt"),
    "src_script": (".docx", ".doc", ".txt"),
    "dub_srt": (".srt",),
    "src_srt": (".srt",),
    "names_csv": (".csv", ".xlsx", ".xls"),
}
NUMBERED_EXTS = {k: KIND_EXTS[k] for k in ("src_video", "dub_audio", "dub_script")}
KIND_LABEL = {
    "src_video": "source video", "dub_audio": "dub audio", "dub_script": "dub script",
    "src_script": "source script", "dub_srt": "dub SRT", "src_srt": "source SRT",
    "names_csv": "names sheet",
}
BATCH_MAX = 100


def kind_ext_ok(kind, name):
    exts = KIND_EXTS.get(kind)
    return not exts or Path(str(name)).suffix.lower() in exts


def _need_kind_ext(kind, name):
    """Reject an mp4 in the audio slot, a wav in the video slot, a video in the script slot."""
    if kind_ext_ok(kind, name):
        return
    exts = KIND_EXTS[kind]
    got = Path(str(name)).suffix.lower() or "no extension"
    raise HTTPException(400, f"{KIND_LABEL.get(kind, kind)} must be {' / '.join(exts)}, not {got}")


def _episode_range(body):
    """Accept either {start, end} or {range: '1-20'}."""
    raw = str(body.get("range") or "").strip()
    if raw:
        m = re.fullmatch(r"(\d+)\s*[-–—:to]+\s*(\d+)", raw, re.I)
        if not m:
            raise HTTPException(400, "range must look like 1-20")
        start, end = int(m.group(1)), int(m.group(2))
    else:
        try:
            start, end = int(body.get("start")), int(body.get("end"))
        except Exception:
            raise HTTPException(400, "start and end episode numbers are required (or a range like 1-20)")
    if start < 1 or end < start:
        raise HTTPException(400, "the range must go from a first episode to a later one (e.g. 1-20)")
    if end - start + 1 > BATCH_MAX:
        raise HTTPException(400, f"a bulk run can cover at most {BATCH_MAX} episodes")
    return start, end


# Resolutions / years that look like episode numbers inside a long file name.
_NOT_EPISODE = {360, 480, 720, 1080, 1440, 2160, 1920, 1280, 3840, 4096}
_SEASON_EP = re.compile(r"(?i)s\d{1,2}e0*([1-9]\d{0,2})(?!\d)")
_MARKED_EP = re.compile(r"(?i)(?:^|[^a-z0-9])(?:ep(?:isode)?|épisode|puntata|folge|eo|e|#)[\s._-]*0*([1-9]\d{0,2})(?!\d)")
_BARE_EP = re.compile(r"(?:^|\D)0*([1-9]\d{0,2})(?!\d)")


def _name_stem(name):
    """`TAB FR eo 14 .mp4` -> `tab fr eo 14` (spaces, underscores and dots collapse)."""
    base = Path(str(name)).name.strip()
    if "." in base:
        base = base.rsplit(".", 1)[0]
    return re.sub(r"[\s._\-]+", " ", base).strip().lower()


def episode_from_name(name, allowed=None):
    """Episode number in a file name. `11.mp4` still works; so does `TAB FR eo 14 .mp4` or `S01E11`.
    `allowed` is the range the user typed — only those numbers count, so `S01E11` is 11, not 1."""
    stem = _name_stem(name)
    hits = []
    for m in _SEASON_EP.finditer(stem):
        hits.append((int(m.group(1)), "season_ep"))
    for m in _MARKED_EP.finditer(stem):
        hits.append((int(m.group(1)), "marked"))
    # S01E11: do not also treat the "01" as episode 1
    bare_src = _SEASON_EP.sub(" ", stem)
    for m in _BARE_EP.finditer(bare_src):
        n = int(m.group(1))
        if n in _NOT_EPISODE or 1900 <= n <= 2099:
            continue
        hits.append((n, "bare"))
    if allowed is not None:
        want = {int(x) for x in allowed}
        hits = [(n, k) for n, k in hits if n in want]
    if not hits:
        return None
    for kind in ("season_ep", "marked", "bare"):
        ns = {n for n, k in hits if k == kind}
        if len(ns) == 1:
            return ns.pop()
        if len(ns) > 1:
            return None
    ns = {n for n, _ in hits}
    return ns.pop() if len(ns) == 1 else None


def find_numbered(folder, n, exts):
    """A file for episode `n` in a folder. Exact `11.mp4` / `ep11.mp4` win; otherwise any name that
    clearly holds that number (`TAB_FR_S01E11.mp4`). First matching extension wins among ties."""
    if not folder:
        return None
    p = Path(str(folder)).expanduser()
    if not p.is_dir():
        return None
    n = int(n)
    ext_rank = {e.lower() if e.startswith(".") else f".{e.lower()}": i for i, e in enumerate(exts)}
    hits = []
    for c in p.iterdir():
        if not c.is_file() or c.suffix.lower() not in ext_rank:
            continue
        if episode_from_name(c.name, {n}) == n:
            stem = c.stem.lower()
            exact = stem in {str(n), f"{n:02d}", f"{n:03d}", f"ep{n}", f"ep{n:02d}"}
            hits.append((0 if exact else 1, ext_rank[c.suffix.lower()], c.name.lower(), str(c)))
    return min(hits)[-1] if hits else None


def unused_in_folder(folder, start, end, exts):
    """Media in the folder that is not for start..end. Extra 31.mp4 / trailer.mp4 stay on disk."""
    if not folder:
        return []
    p = Path(str(folder)).expanduser()
    if not p.is_dir():
        return []
    used = set()
    for n in range(start, end + 1):
        hit = find_numbered(folder, n, exts)
        if hit:
            used.add(Path(hit).name.lower())
    extra = [c.name for c in p.iterdir()
             if c.is_file() and c.suffix.lower() in exts and c.name.lower() not in used]
    return sorted(extra, key=str.lower)


def _new_episode(request, show, n, batch_id=None, output_dir=None):
    """Create one episode row and pick up any files already in the show folder. Same path as a single New episode."""
    sid = show["id"]
    from . import epslot
    if db().one("SELECT id FROM episodes WHERE show_id=? AND number=?", (sid, n)):
        raise HTTPException(409, f"episode {epslot.label(n)} exists")
    out = Path(show["folder"]) / show["profile"].get("output_dir", "output/ep{N}").format(N=epslot.label(n))
    if (output_dir or "").strip():
        out = Path(output_dir.strip()).expanduser()
        if not out.is_absolute():
            out = Path(show["folder"]) / out
    work = cfg.work_dir(show["code"], n)
    if work.exists() and any(work.iterdir()):
        # a work folder left by a deleted episode: moved aside (never deleted), so every step runs again for real
        # instead of finding the old results (e.g. a lip scan "done" in 0 s)
        work.rename(work.with_name(f"{work.name}_old_{time.strftime('%Y%m%d_%H%M%S')}"))
    vals = dict(show_id=sid, number=n, status="new", work_dir=str(work), output_dir=str(out),
                created_by=me(request).get("id"), created=now(), updated=now())
    if batch_id:
        vals["batch_id"] = batch_id
    eid = db().insert("episodes", **vals)
    found = scan.scan_episode(show["folder"], n, show["profile"])
    for kind, paths in found.items():
        if paths:
            db().insert("assets", episode_id=eid, kind=kind, path=paths[0], role="input", created=now())
    return eid, found


def _set_input(eid, kind, path):
    db().ex("DELETE FROM assets WHERE episode_id=? AND kind=? AND role='input'", (eid, kind))
    if path:
        db().insert("assets", episode_id=eid, kind=kind, path=path, role="input", created=now())


def _status_if_in_flight(status, jobs):
    """Keep Failed when a visit died and later steps are only waiting on it.

    A job that is actually running (including a retry) is Processing."""
    st = {j["status"] for j in jobs or []}
    if "running" in st:
        return "processing"
    if "failed" in st:
        return "failed"
    return status


_IDLE_EP_STATUS = frozenset(("done", "new", "cancelled"))


def _queue_positions():
    """One pass over the global queue: same rank as Runner.queue_position (queued < this row)."""
    rows = db().q("SELECT id, queued FROM episodes WHERE status='queued'")
    out = {}
    for r in rows:
        q = r["queued"] or 0
        out[r["id"]] = 1 + sum(1 for o in rows if (o["queued"] or 0) < q)
    return out


def _decorate_episodes(eps):
    """Show-table fields for many episodes without loading every job of every done episode.

    Done / new / cancelled skip the jobs table (progress 1 when done). In-flight rows load the
    latest run only: aggregates for the bar, live jobs (not params) for the chip and 'Now' line.
    """
    if not eps:
        return eps
    from .visits import display_status, live_for_jobs
    ids = [e["id"] for e in eps]
    ph = ",".join("?" * len(ids))
    live_ids = [e["id"] for e in eps if e.get("status") not in _IDLE_EP_STATUS]
    runs, agg_by, jobs_by_ep = {}, {}, {}
    if live_ids:
        lph = ",".join("?" * len(live_ids))
        runs = {r["episode_id"]: r["r"] for r in db().q(
            f"SELECT episode_id, MAX(run) AS r FROM jobs WHERE episode_id IN ({lph}) GROUP BY episode_id", live_ids)}
        if runs:
            for r in db().q(
                    f"SELECT j.episode_id, COUNT(*) AS steps, "
                    f"SUM(CASE WHEN j.status IN ('done','skipped') THEN 1 ELSE 0 END) AS steps_done, "
                    f"SUM(CASE WHEN j.status IN ('done','skipped') THEN 1.0 ELSE COALESCE(j.progress, 0) END) AS prog, "
                    f"SUM(CASE WHEN j.status='waiting' THEN 1 ELSE 0 END) AS n_waiting "
                    f"FROM jobs j JOIN (SELECT episode_id, MAX(run) AS r FROM jobs WHERE episode_id IN ({lph}) "
                    f"GROUP BY episode_id) m ON j.episode_id=m.episode_id AND j.run=m.r "
                    f"GROUP BY j.episode_id", live_ids):
                agg_by[r["episode_id"]] = r
            for j in db().q(
                    f"SELECT j.episode_id, j.step, j.status, j.progress, j.message, j.ord FROM jobs j "
                    f"JOIN (SELECT episode_id, MAX(run) AS r FROM jobs WHERE episode_id IN ({lph}) "
                    f"GROUP BY episode_id) m ON j.episode_id=m.episode_id AND j.run=m.r "
                    f"WHERE j.status IN ('running','needs_input','failed','waiting','blocked') "
                    f"ORDER BY j.episode_id, j.ord", live_ids):
                jobs_by_ep.setdefault(j["episode_id"], []).append(j)
    have_by_ep = {}
    for a in db().q(
            f"SELECT episode_id, kind FROM assets WHERE episode_id IN ({ph}) AND role='input'", ids):
        have_by_ep.setdefault(a["episode_id"], set()).add(a["kind"])
    qpos = _queue_positions() if any(e.get("status") == "queued" for e in eps) else {}
    from . import visit_log
    try:
        visits_by_ep = visit_log.live_by_episode(db(), live_ids)
    except Exception:
        visits_by_ep = {}
    for e in eps:
        eid = e["id"]
        st = e.get("status")
        e["run"] = runs.get(eid)
        e["progress"] = None
        e["step"] = None
        e["step_label"] = None
        e["step_message"] = None
        e["steps_done"] = 0
        e["steps"] = 0
        if st == "queued":
            e["queue_position"] = qpos.get(eid, 0)
        if st in _IDLE_EP_STATUS:
            e["display_status"] = st
            if st == "done":
                e["progress"] = 1
            have = have_by_ep.get(eid) or set()
            e["have"] = sorted(have)
            e["ready"] = "src_video" in have and "dub_audio" in have
            continue
        js = jobs_by_ep.get(eid) or []
        e["status"] = _status_if_in_flight(st, js)
        e["display_status"] = visit_log.chip(visits_by_ep.get(eid)) or display_status(e["status"], js)
        agg = agg_by.get(eid)
        if agg:
            steps = int(agg["steps"] or 0)
            e["steps"] = steps
            e["steps_done"] = int(agg["steps_done"] or 0)
            e["progress"] = round(float(agg["prog"] or 0) / max(steps, 1), 3) if steps else None
            e["run"] = e["run"] or runs.get(eid)
            live = live_for_jobs(js)
            e["step"] = live["step"]
            e["step_label"] = live["label"]
            msg = live["message"] or ""
            e["step_message"] = msg[:400] if msg else None
        have = have_by_ep.get(eid) or set()
        e["have"] = sorted(have)
        e["ready"] = "src_video" in have and "dub_audio" in have
    from . import epslot
    eps.sort(key=lambda e: epslot.sort_key(e.get("stored_number", e["number"])))
    for e in eps:
        if "stored_number" not in e:
            e["stored_number"] = int(e["number"])
        e["number"] = epslot.public(e["stored_number"])
    return eps


def _decorate_episode(e):
    """Progress, current step and which input files are already there — used by the show table and bulk status."""
    return _decorate_episodes([e])[0]


def _batch_status(eps):
    if not eps:
        return "new"
    sts = [e["status"] for e in eps]
    if all(s == "new" for s in sts):
        return "new"
    if any(s in ("processing", "queued") for s in sts):
        return "processing"
    if any(s == "needs_input" for s in sts):
        return "needs_input"
    if any(s == "review" for s in sts):
        return "review"
    if all(s == "done" for s in sts):
        return "done"
    if any(s == "failed" for s in sts):
        return "failed"
    if all(s in ("cancelled", "new") for s in sts):
        return "cancelled"
    return "processing"


def _batch_full(bid):
    b = _get("batches", bid)
    b["show"] = _get("shows", b["show_id"])
    eps = db().q("SELECT * FROM episodes WHERE batch_id=? ORDER BY number", (bid,))
    b["episodes"] = _decorate_episodes(eps)
    b["status"] = _batch_status(b["episodes"])
    b["counts"] = {}
    for e in b["episodes"]:
        b["counts"][e["status"]] = b["counts"].get(e["status"], 0) + 1
    return b


@app.get("/api/shows/{sid}/episodes")
def list_episodes(sid: int):
    eps = db().q("SELECT * FROM episodes WHERE show_id=? ORDER BY number", (sid,))
    return _decorate_episodes(eps)


@app.post("/api/shows/{sid}/episodes")
def create_episode(request: Request, sid: int, body: dict = Body(...)):
    s = _get("shows", sid)
    try:
        from . import epslot
        n = epslot.parse(body.get("number"))
    except ValueError as ex:
        raise HTTPException(400, str(ex))
    except Exception:
        raise HTTPException(400, "number is required")
    eid, found = _new_episode(request, s, n, output_dir=body.get("output_dir"))
    e = _episode_full(eid); e["candidates"] = found
    return e


# ---------------- bulk generation: many episodes in one go, same queue as a single episode ----------------
@app.post("/api/shows/{sid}/batches/preview")
def preview_batch(sid: int, body: dict = Body(...)):
    """Match numbered files in three folders against the range, without creating anything."""
    _get("shows", sid)
    start, end = _episode_range(body)
    dirs = {k: (body.get(k) or "").strip() or None for k in ("src_video_dir", "dub_audio_dir", "dub_script_dir")}
    existing = {r["number"] for r in db().q(
        "SELECT number FROM episodes WHERE show_id=? AND number BETWEEN ? AND ?", (sid, start, end))}
    rows = []
    for n in range(start, end + 1):
        files = {kind: find_numbered(dirs[f"{kind}_dir"], n, exts) for kind, exts in NUMBERED_EXTS.items()}
        missing = [k for k in ("src_video", "dub_audio") if not files[k]]
        rows.append({"number": n, **files, "missing": missing, "exists": n in existing})
    skipped = {kind: unused_in_folder(dirs[f"{kind}_dir"], start, end, exts)
               for kind, exts in NUMBERED_EXTS.items()}
    return {"start": start, "end": end, "episodes": rows,
            "ready": sum(1 for r in rows if not r["missing"] and not r["exists"]),
            "blocked": [r["number"] for r in rows if r["exists"]],
            "skipped": skipped}


@app.post("/api/shows/{sid}/batches")
def create_batch(request: Request, sid: int, body: dict = Body(...)):
    """Make every episode in the range. Optional folders (`1.mp4` / `1.mp3` / `1.docx`) are attached as inputs."""
    s = _get("shows", sid)
    start, end = _episode_range(body)
    existing = [r["number"] for r in db().q(
        "SELECT number FROM episodes WHERE show_id=? AND number BETWEEN ? AND ?", (sid, start, end))]
    if existing:
        raise HTTPException(409, f"episode{'s' if len(existing) > 1 else ''} already exist: "
                                 + ", ".join(str(n) for n in existing))
    dirs = {k: (body.get(f"{k}_dir") or "").strip() or None for k in NUMBERED_EXTS}
    bid = db().insert("batches", show_id=sid, start_num=start, end_num=end, status="new",
                      created_by=me(request).get("id"), created=now(), updated=now())
    for n in range(start, end + 1):
        eid, _ = _new_episode(request, s, n, batch_id=bid, output_dir=body.get("output_dir"))
        for kind, exts in NUMBERED_EXTS.items():
            path = find_numbered(dirs[kind], n, exts)
            if path:
                _set_input(eid, kind, path)
    return _batch_full(bid)


def _batch_status_from_counts(counts):
    """Same chip as _batch_status, from GROUP BY status counts (show-page list; no episode rows)."""
    if not counts:
        return "new"
    keys = set(counts)
    if keys <= {"new"}:
        return "new"
    if keys & {"processing", "queued"}:
        return "processing"
    if "needs_input" in keys:
        return "needs_input"
    if "review" in keys:
        return "review"
    if keys <= {"done"}:
        return "done"
    if "failed" in keys:
        return "failed"
    if keys <= {"cancelled", "new"}:
        return "cancelled"
    return "processing"


@app.get("/api/shows/{sid}/batches")
def list_batches(sid: int):
    _get("shows", sid)
    rows = db().q("SELECT * FROM batches WHERE show_id=? ORDER BY id DESC", (sid,))
    if not rows:
        return rows
    bids = [b["id"] for b in rows]
    ph = ",".join("?" * len(bids))
    by_b = {bid: {} for bid in bids}
    for r in db().q(
            f"SELECT batch_id, status, COUNT(*) AS n FROM episodes WHERE batch_id IN ({ph}) "
            f"GROUP BY batch_id, status", bids):
        by_b[r["batch_id"]][r["status"]] = r["n"]
    for b in rows:
        counts = by_b.get(b["id"]) or {}
        b["counts"] = counts
        b["status"] = _batch_status_from_counts(counts)
    return rows


@app.get("/api/batches/{bid}")
def get_batch(bid: int):
    return _batch_full(bid)


@app.post("/api/batches/{bid}/process")
def process_batch(bid: int):
    """Queue every episode in the batch that has its source video and dub audio. Same line as a single episode."""
    b = _batch_full(bid)
    results = []
    for e in b["episodes"]:
        if e["status"] in ("processing", "queued"):
            results.append({"id": e["id"], "number": e["number"], "ok": True, "skipped": "already in the queue"})
            continue
        if not e["ready"]:
            results.append({"id": e["id"], "number": e["number"], "ok": False,
                            "error": "missing " + ", ".join(k for k in ("src_video", "dub_audio") if k not in e["have"])})
            continue
        try:
            out = runner().submit(e["id"])
            results.append({"id": e["id"], "number": e["number"], "ok": True, **out})
        except ValueError as ex:
            results.append({"id": e["id"], "number": e["number"], "ok": False, "error": str(ex)})
    db().update("batches", bid, status="processing", updated=now())
    return {**_batch_full(bid), "results": results}


@app.post("/api/batches/{bid}/cancel")
def cancel_batch(bid: int):
    b = _batch_full(bid)
    for e in b["episodes"]:
        if e["status"] == "queued":
            if runner().latest_run(e["id"]):
                runner().cancel_run(e["id"])
            db().update("episodes", e["id"], status="cancelled" if runner().latest_run(e["id"]) else "new",
                        queued=None, resume=None, updated=now())
            bus.publish("episode_status", e["id"], status="left the queue")
        elif e["status"] == "processing":
            runner().cancel_run(e["id"])
            db().update("episodes", e["id"], status="cancelled", queued=None, resume=None, updated=now())
            bus.publish("episode_status", e["id"], status="cancelled")
    runner().start_next()
    db().update("batches", bid, status="cancelled", updated=now())
    return _batch_full(bid)


def _render_review_list(eps, note):
    """Start render for every episode waiting in review. Processing / queued / new are left alone.
    A black gap skips that episode. Flags do not: first upload can go out, an editor can fix later."""
    results = []
    for e in eps:
        if e["status"] != "review":
            continue
        try:
            out = _render_as_is(e["id"], note=note)
            results.append({"id": e["id"], "number": e["number"], "ok": True, "version": out["version"]})
        except HTTPException as ex:
            detail = ex.detail
            results.append({"id": e["id"], "number": e["number"], "ok": False,
                            "error": detail if isinstance(detail, str) else json.dumps(detail)})
        except Exception as ex:
            results.append({"id": e["id"], "number": e["number"], "ok": False, "error": str(ex)})
    return results


@app.post("/api/batches/{bid}/render")
def render_batch_review(bid: int):
    """Render every episode in this bulk that is waiting in review. Does not touch processing ones."""
    b = _batch_full(bid)
    results = _render_review_list(b["episodes"], "rendered from the bulk list")
    return {**_batch_full(bid), "results": results}


@app.post("/api/shows/{sid}/render-review")
def render_show_review(sid: int):
    """Same as the bulk Render-all: only episodes of this show whose status is review."""
    _get("shows", sid)
    eps = db().q("SELECT * FROM episodes WHERE show_id=? AND status='review' ORDER BY number", (sid,))
    return {"results": _render_review_list(eps, "rendered from the show list")}


@app.get("/api/episodes/{eid}")
def get_episode(eid: int):
    return _episode_full(eid)


@app.patch("/api/episodes/{eid}")
def patch_episode(eid: int, body: dict = Body(...)):
    e = _get("episodes", eid); vals = {}
    if "output_dir" in body:
        run = runner().latest_run(eid)
        if run and db().one("SELECT id FROM jobs WHERE episode_id=? AND run=? AND status IN ('waiting','running','needs_input')",
                            (eid, run)):
            raise HTTPException(409, "the episode is being processed with the current folder; cancel it first")
        out = Path((body["output_dir"] or "").strip()).expanduser()
        if not str(out) or str(out) == ".":
            raise HTTPException(400, "output_dir is empty")
        if not out.is_absolute():
            out = Path(_get("shows", e["show_id"])["folder"]) / out
        vals["output_dir"] = str(out)
    if "note" in body:
        vals["note"] = body["note"]
    if vals:
        db().update("episodes", eid, updated=now(), **vals)
    return _episode_full(eid)


def _pull_work_if_needed(eid, need_edit_list=False):
    """Bring matching / editor files down from R2 after cleanup (or on the website box that never processed).

    Check matching used to look only at this box's `prep.json`, so a finished episode opened as
    "the automatic matching has not run yet" even though the files were already in the cloud."""
    show, ep, assets = runner().episode_context(eid)
    W = Path(ep["work_dir"])
    miss_prep = not (W / "prep.json").is_file()
    miss_list = not (W / "manifest_groups.json").is_file() and not (W / "manifest.json").is_file()
    if miss_prep or (need_edit_list and miss_list):
        storage.fetch_work_files(show, ep, force=True, need_edit_list=need_edit_list or miss_list)
    return show, ep, assets


@app.get("/api/episodes/{eid}/rows")
def episode_rows(eid: int):
    """The timed sentences of both sides (prep.json), for the Check matching screen."""
    _pull_work_if_needed(eid)
    e = _get("episodes", eid); f = Path(e["work_dir"]) / "prep.json"
    if not f.exists():
        raise HTTPException(409, "the automatic matching has not run yet")
    p = json.loads(f.read_text())
    keep = lambda r: {k: r.get(k) for k in ("text", "start_ms", "end_ms")}
    return {"dub": [keep(r) for r in p["dub"]], "src": [keep(r) for r in p["src"]], "auto": p.get("auto", {}),
            "alts": dec.alternatives(p)}


@app.get("/api/episodes/{eid}/scan")
def rescan(eid: int):
    e = _get("episodes", eid); s = _get("shows", e["show_id"])
    return scan.scan_episode(s["folder"], e["number"], s["profile"])


@app.put("/api/episodes/{eid}/assets")
def set_assets(eid: int, body: dict = Body(...)):
    """{kind: path or null}"""
    _get("episodes", eid)
    for kind, path in body.items():
        db().ex("DELETE FROM assets WHERE episode_id=? AND kind=? AND role='input'", (eid, kind))
        if path:
            if not Path(path).exists():
                raise HTTPException(400, f"{kind}: file not found: {path}")
            _need_kind_ext(kind, path)
            db().insert("assets", episode_id=eid, kind=kind, path=path, role="input", created=now())
    return _episode_full(eid)


# ---------------- uploads: the browser sends the files, they live in R2 (docs/09) ----------------
UPLOAD_KINDS = ("src_video", "dub_audio", "dub_script", "src_script", "dub_srt", "src_srt", "names_csv")


def _save_upload(up: UploadFile, dest: Path, max_bytes=20 << 30):
    """Write the browser's file to disk a megabyte at a time (a source video is hundreds of MB)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    size = 0
    with dest.open("wb") as f:
        while True:
            chunk = up.file.read(1 << 20)
            if not chunk:
                break
            size += len(chunk)
            if size > max_bytes:
                f.close(); dest.unlink(missing_ok=True)
                raise HTTPException(413, "that file is too big")
            f.write(chunk)
    return size


@app.post("/api/shows/{sid}/sheet")
def upload_sheet(sid: int, file: UploadFile = File(...)):
    """The show's localisation sheet (source name | target name), uploaded when the show is made."""
    show = _get("shows", sid)
    name = storage.safe_name(file.filename)
    if not name.lower().endswith((".csv", ".xlsx", ".xls")):
        raise HTTPException(400, "the localisation sheet must be a .csv or .xlsx file")
    local = Path(show["folder"]) / "localisation" / name
    size = _save_upload(file, local)
    key = None
    if storage.configured():
        key = storage.sheet_key(show, name)
        storage.put_file(local, key)
    prof = show["profile"]; prof["names_sheet"] = str(local)
    db().update("shows", sid, sheet_key=key, profile=prof, updated=now())
    sheet = nm.read(str(local))
    return {"name": name, "size": size, "path": str(local), "key": key, "names": len(sheet["names"]),
            "format": sheet["format"], "problem": sheet.get("error")}


@app.post("/api/shows/{sid}/link-sheet")
def upload_link_sheet(request: Request, sid: int, file: UploadFile = File(...)):
    """Queue episodes from a sheet of links. The folder scan and the file upload stay as they are.

    Columns: episode number, source video link, audio link, script link. The downloads run one at a time
    on their own slot, then each episode joins the normal processing line."""
    show = _get("shows", sid)
    name = storage.safe_name(file.filename or "links.csv")
    if not name.lower().endswith((".csv", ".xlsx", ".xlsm")):
        raise HTTPException(400, "the link sheet must be a .csv or .xlsx file")
    local = Path(show["folder"]) / "link_sheets" / f"{time.strftime('%Y%m%d_%H%M%S')}_{name}"
    _save_upload(file, local, max_bytes=20 << 20)
    try:
        rows = linksheet.parse_sheet(local)
    except ValueError as ex:
        raise HTTPException(400, str(ex))
    queued, skipped = [], []
    busy_status = {"processing", "queued", "review", "done", "needs_input"}
    for row in rows:
        existing = db().one("SELECT * FROM episodes WHERE show_id=? AND number=?", (sid, row["number"]))
        if existing and existing["status"] in busy_status:
            skipped.append({"number": epslot.public(row["number"]), "reason": f"episode {epslot.label(row['number'])} is already {existing['status']}"})
            continue
        if existing:
            eid = existing["id"]
        else:
            eid, _found = _new_episode(request, show, row["number"])
        db().ex("DELETE FROM link_imports WHERE episode_id=? AND status IN ('waiting','failed')", (eid,))
        db().insert("link_imports", show_id=sid, episode_id=eid, number=row["number"],
                    src_url=row["video"], audio_url=row["audio"], script_url=row["script"], clean_url=row.get("clean"),
                    status="waiting", message="waiting for the download slot", created=now())
        queued.append({"number": epslot.public(row["number"]), "episode_id": eid})
    runner().wake.set()
    return {"queued": queued, "skipped": skipped}


@app.get("/api/shows/{sid}/link-imports")
def list_link_imports(sid: int):
    _get("shows", sid)
    return [epslot.expose(r) for r in db().q(
        "SELECT id, episode_id, number, status, message, created, started, finished "
        "FROM link_imports WHERE show_id=? AND (status<>'done' OR id IN "
        "(SELECT id FROM link_imports WHERE show_id=? ORDER BY id DESC LIMIT 100)) ORDER BY id DESC", (sid, sid))]


@app.post("/api/shows/{sid}/link-imports/retry")
def retry_link_imports(sid: int):
    """Put failed sheet downloads back in the one-at-a-time line. Each episode joins processing after the files land."""
    _get("shows", sid)
    rows = db().q("SELECT id FROM link_imports WHERE show_id=? AND status='failed' ORDER BY id", (sid,))
    for r in rows:
        db().update("link_imports", r["id"], status="waiting", message="waiting for the download slot",
                    started=None, finished=None)
    runner().wake.set()
    return {"queued": len(rows)}


SIGNED_LINK_MAX = 604800          # S3/R2 signed links last at most 7 days


def _csv_text(header, rows):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    return buf.getvalue()


def _subtitle_export_rows(show, eps, base):
    """Every done episode that has its target-language subtitle mp4 in the cloud (gaps allowed)."""
    rows = []
    for e in eps:
        if e["status"] != "done":
            continue
        up = db().one("SELECT key, name FROM uploads WHERE episode_id=? AND kind='dub_subs' AND status='done' "
                      "ORDER BY id DESC LIMIT 1", (e["id"],))
        uploaded = Path(up.get("name") or up.get("key") or "").name if up else ""
        if uploaded and not re.search(rf"(?:^|_)EP{int(e['number'])}(?:_|\.|$)", uploaded, re.I):
            uploaded = ""
        if uploaded and (not uploaded.lower().endswith("_subs.mp4") or "clean" in uploaded.lower()):
            uploaded = ""
        try:
            expected = presets.names(show["code"], e["number"], show.get("profile") or {}).get("dub_subs")
        except (KeyError, TypeError, ValueError):
            expected = None
        name = expected or uploaded
        if not name:
            continue
        if not up:
            # Worker PUT the video; uploads row was never written because Render did not
            # download the mp4 (IMTS IT-DE 17, IMTS DE 167).
            key = storage.out_key(show, e, name)
            if not storage.head(key):
                continue
        rows.append([e["number"], storage.public_mp4_url(show["code"], e["number"], name, base=base)])
    return rows


def _clean_export_rows(show, eps, base):
    """Every done episode that has a final-clean mp4 in the cloud (gaps allowed)."""
    rows = []
    for e in eps:
        if e["status"] != "done":
            continue
        try:
            expected = presets.names(show["code"], e["number"], show.get("profile") or {}).get("clean")
        except (KeyError, TypeError, ValueError):
            expected = None
        up = db().one("SELECT key, name FROM uploads WHERE episode_id=? AND kind='clean' AND status='done' "
                      "ORDER BY id DESC LIMIT 1", (e["id"],))
        uploaded = Path(up.get("name") or up.get("key") or "").name if up else ""
        if uploaded and ("final_clean" not in uploaded.lower() or not uploaded.lower().endswith(".mp4")):
            uploaded = ""
        if uploaded and not re.search(rf"(?:^|_)EP{int(e['number'])}(?:_|\.|$)", uploaded, re.I):
            uploaded = ""
        name = expected or uploaded
        if not name:
            continue
        if not up:
            key = storage.out_key(show, e, name)
            if not storage.head(key):
                continue
        rows.append([e["number"], storage.public_mp4_url(show["code"], e["number"], name, base=base)])
    return rows


_LEFT_OUT_WORDS = {"new": "not started", "needs_input": "check matching", "review": "ready for review"}


def _ep_list(numbers):
    """[3, 7, 8, 9, 179001] -> '3, 7-9, 179a'."""
    from . import epslot
    spans = []
    for n in numbers:
        if spans and n == spans[-1][1] + 1 and not epslot.is_part(n):
            spans[-1][1] = n
        else:
            spans.append([n, n])
    return ", ".join(epslot.label(a) if a == b else f"{epslot.label(a)}-{epslot.label(b)}" for a, b in spans)


def _export_left_out(eps, subs, cleans):
    """One line naming the episodes that are missing from the sheets and why, or "" when none is."""
    have_subs, have_clean = {r[0] for r in subs}, {r[0] for r in cleans}
    why = {}
    for e in eps:
        n = e["number"]
        if e["status"] != "done":
            why.setdefault(_LEFT_OUT_WORDS.get(e["status"], e["status"]), []).append(n)
            continue
        if n not in have_subs:
            why.setdefault("done, but no subtitle video in the cloud", []).append(n)
        if n not in have_clean:
            why.setdefault("done, but no clean video in the cloud", []).append(n)
    return "; ".join(f"EP {_ep_list(ns)} ({reason})" for reason, ns in why.items())


@app.get("/api/shows/{sid}/export-csv")
def export_show_csv(sid: int, request: Request, seconds: int = SIGNED_LINK_MAX):
    """Zip of two CSVs: subtitle videos (existing headers) and final-clean links.

    Subtitle CSV: every done episode whose subtitle video is in R2.
    Clean CSV: every done episode that already has final_clean.mp4 in R2.

    An episode that is not done (failed, queued, processing, being run again) gets no row and holds up no other
    episode. The X-Export-Left-Out header names the missing ones for the message on the show page."""
    show = _get("shows", sid)
    eps = db().q("SELECT id, number, status FROM episodes WHERE show_id=? ORDER BY number", (sid,))
    if not eps:
        raise HTTPException(409, "this show has no episodes yet")
    if not storage.configured():
        raise HTTPException(409, "R2 storage is not set up (Settings -> Cloud storage)")
    base = storage.site_base(request)
    if not storage.r2_public_origin() and not base:
        raise HTTPException(500, "cannot build export links: set R2_PUBLIC_BASE or PUBLIC_URL")
    if not any(e["status"] == "done" for e in eps):
        raise HTTPException(409, "no finished episode in this show yet, so there is nothing to export")
    subs = _subtitle_export_rows(show, eps, base)
    if not subs:
        raise HTTPException(409, "no finished episode has its subtitle video in the cloud yet")
    cleans = _clean_export_rows(show, eps, base)
    header = ["media_file_title", "media_url"]
    code = storage.safe_name(show["code"])
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{code}_subtitle_links.csv", _csv_text(header, subs))
        zf.writestr(f"{code}_final_clean_links.csv", _csv_text(header, cleans))
    return Response(zbuf.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{code}_export.zip"',
                             "X-Export-Left-Out": _export_left_out(eps, subs, cleans)})


@app.get("/api/export-media/{token}")
def export_media(token: str):
    """Unauthenticated GET for MediaConvert (and similar): no query params. 302 to R2."""
    try:
        key, exp = storage.read_export_token(token)
    except RuntimeError:
        raise HTTPException(409, "R2 storage is not set up")
    except ValueError as ex:
        raise HTTPException(403, str(ex))
    remain = max(60, min(int(exp - time.time()), SIGNED_LINK_MAX))
    return RedirectResponse(storage.presign(key, seconds=remain), status_code=302)


_PUBLIC_MP4 = re.compile(r"^[A-Za-z0-9._-]+\.mp4$", re.I)


@app.api_route("/media/{code}/ep{n}/{name}", methods=["GET", "HEAD"])
def public_mp4(code: str, n: str, name: str):
    """Never-expiring public URL for a finished episode video. Path ends in .mp4. 302 to R2.

    Only objects under shows/<code>/ep<n>/out/ are served. Work files, inputs, and the database stay private."""
    from . import epslot
    try:
        stored = epslot.parse(n)
    except ValueError:
        raise HTTPException(404, "not found")
    if stored < 1 or not _PUBLIC_MP4.fullmatch(name):
        raise HTTPException(404, "not found")
    if not storage.configured():
        raise HTTPException(409, "R2 storage is not set up")
    show = db().one("SELECT * FROM shows WHERE code=?", (code,))
    if not show:
        raise HTTPException(404, "not found")
    key = storage.out_key(show, {"number": stored}, name)
    if not storage.head(key):
        raise HTTPException(404, "not found")
    return RedirectResponse(storage.presign(key, seconds=3600), status_code=302)


@app.post("/api/episodes/{eid}/files/{kind}")
def upload_file(eid: int, kind: str, file: UploadFile = File(...)):
    """One of the episode's input files: it lands in the work folder and goes straight up to R2."""
    if kind not in UPLOAD_KINDS:
        raise HTTPException(400, f"unknown file kind {kind}")
    ep = _get("episodes", eid); show = _get("shows", ep["show_id"])
    if db().one("SELECT id FROM jobs WHERE episode_id=? AND status IN ('waiting','running')", (eid,)):
        raise HTTPException(409, "this episode is processing: cancel it before changing its files")
    name = storage.safe_name(file.filename)
    _need_kind_ext(kind, name)
    local = Path(storage.cache_path(ep, kind, name))
    size = _save_upload(file, local)
    key = None
    if storage.configured():
        key = storage.input_key(show, ep, kind, name)
        storage.put_big_file(local, key)                      # one PUT for small files, parts for big ones
    return _register_asset(eid, kind, name, local, key, size)


# ---- big files (GB): the browser sends them in parts, so a dropped line only costs one part ----
def _ep_show(eid):
    ep = _get("episodes", eid)
    return ep, _get("shows", ep["show_id"])


def _register_asset(eid, kind, name, local, key, size):
    info, problems = scan.check_asset(kind, str(local)) if Path(local).exists() else ({}, [])
    db().ex("DELETE FROM assets WHERE episode_id=? AND kind=? AND role='input'", (eid, kind))
    db().insert("assets", episode_id=eid, kind=kind, path=str(local), role="input", size=size, r2_key=key,
                origin="r2" if key else "local", uploaded=now(), fingerprint=(info or {}).get("fingerprint"),
                mtime=(info or {}).get("mtime"), probe=(info or {}).get("probe"), created=now())
    bus.publish("upload", eid, store=False, file_kind=kind, status="done", name=name)
    return {"kind": kind, "name": name, "size": size, "key": key, "in_cloud": bool(key),
            "info": (info or {}).get("probe"), "problems": problems}


@app.post("/api/episodes/{eid}/files/{kind}/start")
def upload_start(eid: int, kind: str, body: dict = Body(...)):
    """Begin a big upload: the browser then sends the file in parts (any size, a few GB is fine)."""
    if kind not in UPLOAD_KINDS:
        raise HTTPException(400, f"unknown file kind {kind}")
    ep, show = _ep_show(eid)
    if db().one("SELECT id FROM jobs WHERE episode_id=? AND status IN ('waiting','running')", (eid,)):
        raise HTTPException(409, "this episode is processing: cancel it before changing its files")
    name = storage.safe_name(body.get("filename") or kind)
    _need_kind_ext(kind, name)
    size = int(body.get("size") or 0)
    local = Path(storage.cache_path(ep, kind, name))
    local.parent.mkdir(parents=True, exist_ok=True)
    local.unlink(missing_ok=True)                                  # a new attempt starts from the beginning
    mode = storage.upload_mode() if storage.configured() else "local"
    if mode != "direct" and size and size < storage.MULTIPART_FROM:
        mode = "single"                                            # small file: one request through the API
    out = {"key": None, "upload_id": None, "name": name, "part_size": storage.PART_BIG,
           "parts": max(1, -(-size // storage.PART_BIG)), "mode": mode}
    if storage.configured() and mode != "single":
        out["key"] = storage.input_key(show, ep, kind, name)
        out["upload_id"] = storage.multipart_start(out["key"], storage.content_type(name))
    return out


@app.put("/api/episodes/{eid}/files/{kind}/part")
async def upload_part(request: Request, eid: int, kind: str, part: int, key: str = "", upload_id: str = "",
                      name: str = ""):
    """One part of a big upload: it is appended to the file on this machine and sent on to R2."""
    if kind not in UPLOAD_KINDS:
        raise HTTPException(400, f"unknown file kind {kind}")
    ep, _ = _ep_show(eid)
    data = await request.body()
    local = Path(storage.cache_path(ep, kind, storage.safe_name(name or key or kind)))
    local.parent.mkdir(parents=True, exist_ok=True)
    with local.open("ab" if part > 1 else "wb") as f:
        f.write(data)
    etag = None
    if key and upload_id:
        etag = storage.multipart_put(key, upload_id, part, data)
    bus.publish("upload", eid, store=False, file_kind=kind, status="sending", part=part, received=local.stat().st_size)
    return {"part": part, "etag": etag, "received": local.stat().st_size}


@app.post("/api/episodes/{eid}/files/{kind}/part-url")
def upload_part_url(eid: int, kind: str, body: dict = Body(...)):
    """Direct mode: a signed link for one part, so the browser sends the bytes to R2 itself (the API never carries
    a 3 GB video). The browser reads the part's ETag from the answer — the bucket's CORS rule exposes it."""
    if kind not in UPLOAD_KINDS:
        raise HTTPException(400, f"unknown file kind {kind}")
    _ep_show(eid)
    if not (body.get("key") and body.get("upload_id") and body.get("part")):
        raise HTTPException(400, "key, upload_id and part are needed")
    return {"url": storage.multipart_url(body["key"], body["upload_id"], int(body["part"]), seconds=3600)}


@app.post("/api/episodes/{eid}/files/{kind}/finish")
def upload_finish(eid: int, kind: str, body: dict = Body(...)):
    """All parts are in: close the upload in R2 and make the file this episode's input."""
    if kind not in UPLOAD_KINDS:
        raise HTTPException(400, f"unknown file kind {kind}")
    ep, _ = _ep_show(eid)
    name = storage.safe_name(body.get("name") or kind)
    local = Path(storage.cache_path(ep, kind, name))
    key, upload_id = body.get("key"), body.get("upload_id")
    if key and upload_id:
        etags = [(int(n), e) for n, e in (body.get("etags") or [])]
        if not etags:
            raise HTTPException(400, "no parts were sent")
        storage.multipart_finish(key, upload_id, etags)
        head = storage.head(key)
        if not head:
            raise HTTPException(502, "the file did not arrive in the cloud")
        size = head["size"]
    else:
        size = local.stat().st_size if local.exists() else 0
    return _register_asset(eid, kind, name, local, key, size)


@app.post("/api/episodes/{eid}/files/{kind}/abort")
def upload_abort(eid: int, kind: str, body: dict = Body(...)):
    if body.get("key") and body.get("upload_id") and storage.configured():
        storage.multipart_abort(body["key"], body["upload_id"])
    return {"aborted": True}


@app.post("/api/episodes/{eid}/upload-url")
def upload_url(eid: int, body: dict = Body(...)):
    """Deployed version: a signed link so the browser uploads straight to R2 (no bytes through the API).
    Needs a CORS rule on the bucket (docs/09 §3); `confirm` below registers the file afterwards."""
    if not storage.configured():
        raise HTTPException(409, "cloud storage is not set up")
    kind = body.get("kind")
    if kind not in UPLOAD_KINDS:
        raise HTTPException(400, f"unknown file kind {kind}")
    ep = _get("episodes", eid); show = _get("shows", ep["show_id"])
    name = storage.safe_name(body.get("filename") or kind)
    _need_kind_ext(kind, name)
    key = storage.input_key(show, ep, kind, name)
    return {"mode": storage.upload_mode(), "key": key, "name": name,
            "url": storage.presign(key, seconds=3600, method="PUT"),
            "headers": {"Content-Type": body.get("content_type") or storage.content_type(name)}}


@app.post("/api/episodes/{eid}/files/{kind}/confirm")
def upload_confirm(eid: int, kind: str, body: dict = Body(...)):
    """After a direct upload: check the object is really there, then make it the episode's file."""
    if kind not in UPLOAD_KINDS:
        raise HTTPException(400, f"unknown file kind {kind}")
    ep = _get("episodes", eid); _get("shows", ep["show_id"])
    key = body.get("key") or ""
    head = storage.head(key)
    if not head:
        raise HTTPException(409, "the file did not arrive in the cloud")
    name = Path(key).name
    _need_kind_ext(kind, name)
    db().ex("DELETE FROM assets WHERE episode_id=? AND kind=? AND role='input'", (eid, kind))
    db().insert("assets", episode_id=eid, kind=kind, path=storage.cache_path(ep, kind, name), role="input",
                size=head["size"], r2_key=key, origin="r2", uploaded=now(), created=now())
    return {"kind": kind, "name": name, "size": head["size"], "key": key, "in_cloud": True}


@app.delete("/api/episodes/{eid}/files/{kind}")
def delete_file(eid: int, kind: str):
    ep = _get("episodes", eid)
    for a in db().q("SELECT * FROM assets WHERE episode_id=? AND kind=? AND role='input'", (eid, kind)):
        if a.get("r2_key"):
            try:
                storage.delete(a["r2_key"])
            except Exception:
                pass
        if a.get("origin") == "r2" and Path(a["path"]).exists():
            Path(a["path"]).unlink(missing_ok=True)
        db().ex("DELETE FROM assets WHERE id=?", (a["id"],))
    return {"deleted": kind}


@app.post("/api/episodes/{eid}/check")
def check_files(eid: int):
    out = {}
    for a in db().q("SELECT * FROM assets WHERE episode_id=? AND role='input'", (eid,)):
        info, probs = scan.check_asset(a["kind"], a["path"])
        if info:
            db().update("assets", a["id"], size=info.get("size"), fingerprint=info.get("fingerprint"),
                        mtime=info.get("mtime"), probe=info.get("probe"))
        out[a["kind"]] = {"info": info.get("probe"), "problems": probs}
    return out


@app.delete("/api/episodes/{eid}")
def delete_episode(eid: int):
    runner().cancel_run(eid)
    db().ex("DELETE FROM episodes WHERE id=?", (eid,))
    return {"deleted": eid}


# ---------------- processing and the queue ----------------
@app.post("/api/episodes/{eid}/story-beat/proceed")
def story_beat_proceed(eid: int):
    """User accepted a partial source file: match only the overlapping story, leave the rest as gaps."""
    e = _get("episodes", eid)
    from .pipeline import story_beat as sb
    if not sb.load(e["work_dir"]):
        raise HTTPException(409, "the story beat check has not run yet")
    data = sb.proceed(e["work_dir"])
    try:
        from . import storage
        show = db().one("SELECT * FROM shows WHERE id=?", (e["show_id"],))
        if show and storage.configured():
            storage.put_file(sb.path(e["work_dir"]), storage.work_key(show, e, sb.FILE))
    except Exception as ex:
        import traceback
        traceback.print_exc()
        raise HTTPException(502, f"matching-part flag did not reach the cloud: {ex}")
    run = runner().latest_run(eid)
    j = db().one("SELECT * FROM jobs WHERE episode_id=? AND run=? AND step='story_beat'", (eid, run)) if run else None
    if j and j["status"] in ("needs_input", "done"):
        runner()._set(j, status="done", progress=1, finished=now(),
                      message=sb.warning_message(data) + " Making the matching part.")
        runner().wake.set()
    return {**_episode_full(eid), "story_beat": data}


@app.post("/api/episodes/{eid}/process")
def process(eid: int):
    """Put the episode in the line. It starts at once when the machine is free, else it waits its turn
    (one episode at a time by default -- MAX_ACTIVE_EPISODES)."""
    _get("episodes", eid)
    try:
        out = runner().submit(eid)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {**_episode_full(eid), **out}          # `queued` here means "waiting its turn", not the episode's column


_QUEUE_LOCK, _QUEUE_SEEN = threading.Lock(), {"at": 0.0, "view": None}


@app.get("/api/queue")
def queue():
    """The line of episodes: what is being worked on now, and who is next."""
    if not getattr(db(), "url", None):
        return runner().queue_view(db())
    # Every open page asks for this. One answer serves them all for 10 s.
    with _QUEUE_LOCK:
        if time.time() - _QUEUE_SEEN["at"] > 10:
            _QUEUE_SEEN.update(view=runner().queue_view(db()), at=time.time())
        return _QUEUE_SEEN["view"]


@app.post("/api/queue/pause")
def queue_pause(request: Request, body: dict = Body(...)):
    """Manas: turn processing off/on. Sheet uploads still queue; the factory does not spend OpenRouter."""
    from . import spend_gate
    user = me(request)
    if not spend_gate.can_toggle(user):
        raise HTTPException(403, "only Manas can turn processing on or off")
    on = bool(body.get("paused"))
    st = spend_gate.set_paused(on, by=user.get("username"), db=db())
    r = runner()
    if on:
        r._hold_openrouter_hour()
    else:
        r.start_next()
        r.wake.set()
    return {**st, "ok": True}


@app.post("/api/queue/order")
def queue_order(body: dict = Body(...)):
    """ids: episode ids in line order. from_scratch: Process again when the slot opens (no resume)."""
    ids = [int(x) for x in (body.get("ids") or [])]
    scratch = [int(x) for x in (body.get("from_scratch") or [])]
    if not ids:
        raise HTTPException(400, "ids is required")
    # P5: 135-row reorder on this thread 502s the 5s health check. Do the DB work in the background.
    def _run():
        try:
            runner().queue_in_order(ids, from_scratch=scratch)
        except Exception:
            import traceback
            traceback.print_exc()
    threading.Thread(target=_run, daemon=True, name="queue-order").start()
    return {"lined": len(ids), "from_scratch": len(scratch), "accepted": True}


@app.post("/api/queue/front")
def queue_front(body: dict = Body(...)):
    """ids: waiting episodes that should be next, in this order. The rest of the line stays as it is."""
    ids = [int(x) for x in (body.get("ids") or [])]
    if not ids:
        raise HTTPException(400, "ids is required")
    return runner().move_to_front(ids)


@app.post("/api/episodes/{eid}/retry-check")
def retry_check(eid: int):
    """Run final check again after translate, without sending the render tail. Videos already on disk stay."""
    _get("episodes", eid)
    try:
        out = runner().retry_check_without_rerender(eid)
    except ValueError as e:
        raise HTTPException(409, str(e))
    return {**_episode_full(eid), **out}


@app.post("/api/episodes/{eid}/restore-previous-run")
def restore_previous_run(eid: int):
    """Undo Process again when it restarted from the first step after a later run already did the work.
    Drops the new run and retries the failed step of the previous one."""
    _get("episodes", eid)
    try:
        out = runner().abandon_scratch_run(eid)
    except ValueError as e:
        raise HTTPException(409, str(e))
    return {**_episode_full(eid), **out}


@app.post("/api/episodes/{eid}/complete-from-cloud")
def complete_from_cloud(eid: int):
    """Mark this episode done when the masters are already in R2 (a Mac run uploaded them)."""
    ep = _get("episodes", eid)
    show = _get("shows", ep["show_id"])
    names = presets.names(show["code"], ep["number"], show.get("profile") or {})
    need = [("clean", names["clean"]), ("dub_subs", names["dub_subs"])]
    if not envfile.skip_en_subs():
        need.append(("en_subs", names["en_subs"]))
    missing = [name for _, name in need if not storage.head(storage.out_key(show, ep, name))]
    if missing:
        raise HTTPException(409, "not in the cloud: " + ", ".join(missing))
    files = deliver.deliverables(show, ep, None)
    storage.record_existing_cloud_files(db(), show, ep, files)
    run = runner().latest_run(eid)
    if run:
        for j in db().q(
                "SELECT * FROM jobs WHERE episode_id=? AND run=? AND status NOT IN ('done','skipped')",
                (eid, run)):
            runner()._set(j, status="skipped", progress=1, finished=now(),
                          message="closed: masters already in the cloud")
    db().update("episodes", eid, status="done", queued=None, resume=None, updated=now())
    bus.publish("episode_status", eid, status="done")
    runner().start_next()
    return _episode_full(eid)


@app.post("/api/episodes/{eid}/cancel")
def cancel_episode(eid: int):
    ep = _get("episodes", eid)
    if ep["status"] == "queued":                              # it had not started: it simply leaves the line
        if runner().latest_run(eid):
            runner().cancel_run(eid)                         # a render waiting in the line must not start after this
        db().update("episodes", eid, status="cancelled" if runner().latest_run(eid) else "new", queued=None,
                    resume=None, updated=now())
        bus.publish("episode_status", eid, status="left the queue")
    else:
        runner().cancel_run(eid)
        db().update("episodes", eid, status="cancelled", queued=None, resume=None, updated=now())
        bus.publish("episode_status", eid, status="cancelled")
    runner().start_next()
    return _episode_full(eid)


@app.post("/api/jobs/{jid}/cancel")
def cancel_job(jid: int):
    runner().cancel(jid); return {"ok": True}


@app.post("/api/jobs/{jid}/retry")
def retry_job(jid: int):
    runner().retry(jid); return {"ok": True}


@app.get("/api/jobs/{jid}/log")
def job_log(jid: int, tail: int = 200):
    j = _get("jobs", jid)
    return {"lines": runner().log_tail(j["log_path"], tail)}


# ---------------- matching decisions (milestone 1: import or accept automatic) ----------------
@app.get("/api/episodes/{eid}/decisions")
def decisions_state(eid: int):
    _pull_work_if_needed(eid)
    e = _get("episodes", eid); w = Path(e["work_dir"])
    if not (w / "prep.json").exists():
        return {"ready": False, "missing": None}
    p, unmatched, case_a = dec.flagged_rows(w)
    miss = dec.missing(w)
    rows = [{"idx": i, "text": p["dub"][i]["text"], "kind": "unmatched" if i in unmatched else "Case A",
             "suggested": (p["src"][p["auto"][str(i)]["src"]]["text"] if str(i) in p["auto"] else None),
             "suggested_src": p["auto"].get(str(i), {}).get("src"), "score": p["auto"].get(str(i), {}).get("score"),
             "start_ms": p["dub"][i].get("start_ms"), "end_ms": p["dub"][i].get("end_ms")}
            for i in sorted(unmatched + case_a)]
    ai_file = w / "ai_proposals.json"
    ai_last = json.loads(ai_file.read_text()) if ai_file.exists() else None
    if ai_last and (w / "spec_ai.py").exists():
        ai_last["spec"] = (w / "spec_ai.py").read_text()
    auto = tlm._load(w / "ai_auto.json")
    if auto:
        auto.pop("spec", None)
    return {"ready": True, "flagged": rows, "missing": miss, "decided": (w / "spec.py").exists() or miss == [],
            "ai_last": ai_last, "ai_auto": auto}


@app.post("/api/episodes/{eid}/decisions/auto")
def decisions_auto(eid: int):
    _pull_work_if_needed(eid)
    e = _get("episodes", eid)
    try:
        r = dec.accept_auto(e["work_dir"])
    except FileNotFoundError:
        raise HTTPException(409, "the automatic matching has not run yet")
    runner().poke(); return r


@app.get("/api/ai/status")
def ai_status():
    from . import ai
    s = ai.settings()
    out = {"configured": ai.available(), "model": s["AI_MODEL"], "model_fast": s["AI_MODEL_FAST"],
           "provider": s["AI_PROVIDER"]}
    if out["configured"]:
        try:
            out.update(ai.key_info())
        except Exception as ex:
            out["error"] = str(ex)[:200]
    try:
        from . import spend_gate
        out["hour_cap"] = spend_gate.status()
    except Exception:
        pass
    try:
        from . import cloud as _cloud
        rp = _cloud.account_usage()
        if rp:
            out["runpod"] = rp
    except Exception:
        pass
    return out


@app.post("/api/episodes/{eid}/decisions/ai")
def decisions_ai(eid: int, body: dict = Body(default={})):
    """Step 2 by Claude through the AI gateway. Returns proposals (row, action, src, reason, confidence) and writes
    W/spec_ai.py + W/ai_proposals.json. With {"apply": true} the proposals are imported straight away."""
    from . import ai
    from .pipeline import ai_match
    e = _get("episodes", eid); w = Path(e["work_dir"])
    if not ai.available():
        raise HTTPException(409, "AI gateway not configured (app/.env: AI_BASE, AI_KEY, AI_EMAIL)")
    if not (w / "prep.json").exists():
        raise HTTPException(409, "the automatic matching has not run yet")
    log = lambda m: bus.publish("ai_log", episode_id=eid, store=False, line=m)
    s = _get("shows", e["show_id"])
    try:
        r = ai_match.propose(w, body.get("model"), log=log, names_csv=names_sheet_for(eid))
    except Exception as ex:
        raise HTTPException(502, f"AI matching failed: {ex}")
    if r["proposals"]:
        log("checking the proposals with the pipeline (shared footage → groups)…")
        r = ai_match.apply_group_rule(w, r, lambda spec: dec.check_spec(w, spec, cfg.pipeline_python, cfg.scripts,
                                                                         s["profile"]["labels"]), log=log)
    if body.get("apply"):
        try:
            r["applied"] = dec.from_spec(w, r["spec"])
        except Exception as ex:
            raise HTTPException(400, f"AI proposals did not pass the check: {ex}")
        runner().poke()
    return r


@app.post("/api/episodes/{eid}/decisions/rematch")
def decisions_rematch(eid: int):
    """Match again with the AI: the decisions are cleared and the decisions step runs again (Claude decides by
    itself), then sheet -> edit list -> groups -> review. Editor versions of the old edit list stay in the history."""
    from . import ai
    e = _get("episodes", eid); w = Path(e["work_dir"])
    if not ai.available():
        raise HTTPException(409, "AI gateway not configured (Settings)")
    if not (w / "prep.json").exists():
        raise HTTPException(409, "the automatic matching has not run yet")
    for f in ("ai_auto.json", "spec.py"):
        (w / f).unlink(missing_ok=True)
    (w / "decisions.json").write_text(json.dumps({"groups": [], "assign": {}, "confirm": {}, "repeat": {}, "gap": {},
                                                  "unused_notes": {}}))
    try:
        steps = runner().rerun_from(eid, "decisions")
    except ValueError as ex:
        raise HTTPException(409, str(ex))
    return {"steps": steps}


@app.post("/api/episodes/{eid}/decisions/check")
def decisions_check(eid: int, body: dict = Body(...)):
    """Run the pipeline's integrity check on a spec without saving it: {"spec": text}."""
    e = _get("episodes", eid); w = Path(e["work_dir"]); s = _get("shows", e["show_id"])
    if not (w / "prep.json").exists():
        raise HTTPException(409, "the automatic matching has not run yet")
    return dec.check_spec(w, body.get("spec") or "", cfg.pipeline_python, cfg.scripts, s["profile"]["labels"])


@app.post("/api/episodes/{eid}/decisions/resolve")
def decisions_resolve(eid: int):
    """Join neighbouring shared-footage rows and mark far overlaps as dub repeats, then save spec.py."""
    e = _get("episodes", eid)
    w = Path(e["work_dir"])
    show = _get("shows", e["show_id"])
    if not (w / "prep.json").is_file():
        try:
            storage.fetch_work_files(show, e, force=True)
        except Exception:
            pass
    if not (w / "prep.json").is_file() or not (w / "decisions.json").is_file():
        raise HTTPException(409, "matching files are not on this box yet")
    spec, joined, repeats = dec.resolve_overlaps(w)
    runner().poke()
    return {"joined": joined, "repeats": repeats, "overlaps_left": dec.overlap_pairs(w)}


@app.post("/api/episodes/{eid}/decisions/join")
def decisions_join(eid: int, body: dict = Body(...)):
    """Neighbouring rows that share source footage become groups: {"spec": text} -> new spec + what was joined,
    checked again with the pipeline's integrity check."""
    e = _get("episodes", eid); w = Path(e["work_dir"]); s = _get("shows", e["show_id"])
    spec = body.get("spec") or ""
    r = dec.check_spec(w, spec, cfg.pipeline_python, cfg.scripts, s["profile"]["labels"])
    if not r["overlaps"]:
        return {"spec": spec, "joined": [], "left": [], "check": r}
    new, joined, left = dec.join_shared(w, spec, r["overlaps"])
    return {"spec": new, "joined": joined, "left": left,
            "check": dec.check_spec(w, new, cfg.pipeline_python, cfg.scripts, s["profile"]["labels"])}


@app.post("/api/episodes/{eid}/decisions/import")
async def decisions_import(eid: int, file: UploadFile = File(...)):
    e = _get("episodes", eid); text = (await file.read()).decode("utf-8")
    w = Path(e["work_dir"])
    try:
        if file.filename.endswith(".json"):
            json.loads(text); (w / "decisions.json").write_text(text); r = {"imported": "decisions.json"}
        else:
            r = dec.from_spec(w, text)
    except Exception as ex:
        raise HTTPException(400, f"could not import: {ex}")
    runner().poke(); return r


# ---------------- editor: the timeline before render ----------------
def _ep_ctx(eid):
    show, ep, assets = _pull_work_if_needed(eid, need_edit_list=True)
    # the editor is built out of the small work files (the edit list, rows, lip-sync, sentences, SRTs). On a machine
    # that never processed this episode -- a deployed box, or this Mac after `cleanup` -- they come down from R2
    # first, once. Without this the editor answers "the edit list is not made yet" for a finished episode.
    ctx, _ = pipeline_steps.plan(show, ep, assets)
    _ensure_editor_srts(show, ep, ctx)
    return show, ep, assets, ctx


def _src_duration_ms(eid):
    a = db().one("SELECT probe FROM assets WHERE episode_id=? AND kind='src_video' AND role='input'", (eid,))
    d = (a or {}).get("probe") or {}
    return round(d["duration"] * 1000) if isinstance(d, dict) and d.get("duration") else None


def _versions(eid):
    """The saved timeline versions, newest first (the `base` of each one comes out of its JSON: the same code works
    on SQLite and on Postgres)."""
    rows = db().q("SELECT version, made_by, note, created, body FROM timeline_versions WHERE episode_id=? "
                  "ORDER BY version DESC", (eid,))
    return [{**{k: v for k, v in r.items() if k != "body"}, "base": (r["body"] or {}).get("base")} for r in rows]


def _put_timeline_draft(eid, tl, work=None):
    """Autosave: one Postgres row per episode (survives a website restart). The file is only a local cache."""
    saved = time.time()
    tl = dict(tl)
    tl["saved"] = saved
    body = {k: tl.get(k) for k in ("base", "total_ms", "clips", "approved", "saved")}
    body["v2"] = tl.get("v2") or []
    body["tracks"] = tl.get("tracks") or {}
    body["opening"] = tl.get("opening")
    body["version"] = tl.get("version") or 0
    if db().one("SELECT episode_id FROM timeline_drafts WHERE episode_id=?", (eid,)):
        db().ex("UPDATE timeline_drafts SET body=?, saved=?, version=? WHERE episode_id=?",
                (body, saved, body["version"], eid))
    else:
        db().ex("INSERT INTO timeline_drafts (episode_id, body, saved, version) VALUES (?,?,?,?)",
                (eid, body, saved, body["version"]))
    if work:
        Path(work).mkdir(parents=True, exist_ok=True)
        (Path(work) / "timeline_draft.json").write_text(json.dumps(tl, ensure_ascii=False))
    return tl


def _get_timeline_draft(eid, work=None):
    row = db().one("SELECT body, saved, version FROM timeline_drafts WHERE episode_id=?", (eid,))
    draft = dict(row["body"]) if row and isinstance(row.get("body"), dict) else None
    if draft is not None:
        draft["saved"] = float(row["saved"] or draft.get("saved") or 0)
        draft.setdefault("version", row.get("version") or 0)
    file_draft = tlm._load(Path(work) / "timeline_draft.json") if work else None
    if file_draft and (not draft or float(file_draft.get("saved") or 0) > float(draft.get("saved") or 0)):
        # leftover disk draft from before Postgres: keep the newer one and write it into the table
        draft = _put_timeline_draft(eid, file_draft, work)
    return draft


def _clear_timeline_draft(eid, work=None):
    db().ex("DELETE FROM timeline_drafts WHERE episode_id=?", (eid,))
    if work:
        (Path(work) / "timeline_draft.json").unlink(missing_ok=True)


def _current_timeline(eid, work):
    v1 = tlm.build_v1(work)
    if v1 is None:
        raise HTTPException(409, "the edit list is not made yet: the editor opens after the Groups step")
    rows = db().q("SELECT * FROM timeline_versions WHERE episode_id=? ORDER BY version DESC", (eid,))
    row = next((r for r in rows if (r["body"] or {}).get("base") == v1["base"]), None)
    tl = row["body"] if row else v1
    tl["holes"] = v1.get("holes") or []
    if row:
        tl["version"] = row["version"]
    draft = _get_timeline_draft(eid, work)
    if draft and draft.get("base") == v1["base"] and draft.get("saved", 0) > (row["created"] if row else 0):
        draft["draft"] = True; draft.setdefault("version", tl.get("version", 0)); tl = draft
    return tl


def _review_state(eid):
    run = runner().latest_run(eid)
    jobs = {j["step"]: j for j in db().q("SELECT step, status, progress FROM jobs WHERE episode_id=? AND run=?", (eid, run))} if run else {}
    return {k: jobs[k]["status"] for k in ("groups", "review", "render", "check") if k in jobs}


def _markers(eid):
    return db().q("SELECT id, t_ms, text, source, resolved, created FROM markers WHERE episode_id=? ORDER BY t_ms, id", (eid,))


def _check(eid, body, work):
    tl = {"clips": body["clips"], "v2": body.get("v2") or [], "tracks": body.get("tracks") or {},
          "approved": body.get("approved") or [], "total_ms": body["total_ms"], "holes": tlm.holes(work),
          "opening": tlm.clean_opening(body.get("opening"), _src_duration_ms(eid))}
    show = _get("shows", _get("episodes", eid)["show_id"])
    media_ms = {x["id"]: x["duration_ms"] for x in imports.items(work)}
    tlm.fit_episode(tl, _src_duration_ms(eid), media_ms)
    fl = tlm.flags(tl, tlm.context(work), (show["profile"] or {}).get("flags"), _markers(eid))
    return tl, fl, tlm.open_counts(fl), tlm.validate(tl, _src_duration_ms(eid), media_ms)


@app.get("/api/episodes/{eid}/timeline")
def get_timeline(eid: int, pipeline: bool = False):
    """The timeline to edit: the latest saved version (or the autosaved draft); pipeline=1 gives the pipeline's own."""
    show, ep, assets, ctx = _ep_ctx(eid); work = ep["work_dir"]
    tl = tlm.build_v1(work) if pipeline else _current_timeline(eid, work)
    if tl is None:
        raise HTTPException(409, "the edit list is not made yet: the editor opens after the Groups step")
    _, fl, counts, probs = _check(eid, tl, work)
    c = tlm.context(work)
    return {
        "timeline": tl, "flags": fl, "counts": counts, "problems": probs,
        "versions": [v for v in _versions(eid) if v["base"] == tl["base"]],
        "src_sentences": c["src_sentences"], "dub_starts": c["dub_starts"], "lip_rows": sorted(c["lip_rows"]),
        **_subs(eid, ctx), "markers": _markers(eid), "proxy": _proxy_view(show, ep),
        "labels": presets.shown_labels(show["profile"], "DUB,SRC"),
        "sub_style": show["profile"].get("sub_style", "box"), "sub_styles": show["profile"].get("sub_styles") or {},
        "hide_source_subs": bool(show["profile"].get("hide_source_subs")), "smooth_slow": smooth.on(show),
        "opening": None if envfile.skip_bookends() else tlm.opening_info(work, tl),
        "episode_hide_source_subs": _episode_hides_source_subs(work),
        "source_sub_zoom": _cached_source_sub_zoom(show, ep, work),
        "transitions": _transitions_info(show), "cuts": tlm.cuts(tl),
        "src_duration_ms": _src_duration_ms(eid), "state": _review_state(eid),
        "show": {"id": show["id"], "code": show["code"]}, "episode": {"id": ep["id"], "number": ep["number"], "status": ep["status"]},
    }


def _transitions_info(show):
    """The styles for the editor's menu, the show's most used first, and what a cut gets when nothing is chosen."""
    eps = db().q("SELECT id, work_dir FROM episodes WHERE show_id=?", (show["id"],))
    bodies = [r["body"] for e in eps for r in db().q("SELECT body FROM timeline_versions WHERE episode_id=? "
                                                     "ORDER BY version DESC LIMIT 1", (e["id"],))]
    cfgs = [tlm._load(Path(e["work_dir"]) / "config.json") for e in eps if e["work_dir"]]
    use = tlm.transition_use(bodies, cfgs)
    order = sorted(tlm.TRANSITIONS, key=lambda k: (-use[k], list(tlm.TRANSITIONS).index(k)))
    return {"default": "auto" if show["profile"].get("transitions") else "none",
            "styles": [{"id": k, "label": tlm.TRANSITIONS[k][0], "half_s": tlm.TRANSITIONS[k][1], "uses": use[k]} for k in order]}


@app.post("/api/episodes/{eid}/timeline/check")
def check_timeline(eid: int, body: dict = Body(...)):
    work = _get("episodes", eid)["work_dir"]
    _, fl, counts, probs = _check(eid, body, work)
    return {"flags": fl, "counts": counts, "problems": probs}


@app.post("/api/episodes/{eid}/timeline/smooth")
def smooth_timeline(eid: int, body: dict = Body(...)):
    """Which clips of this timeline are smoothed: the finished ones with a link, so the editor plays what Render uses.
    Only reads. The clips are made after the edit list is ready and again when Render is pressed (smooth.py)."""
    ep = _get("episodes", eid); show = _get("shows", ep["show_id"]); work = ep["work_dir"]
    if not smooth.on(show):
        return {"clips": []}
    tl = {"clips": body["clips"], "v2": body.get("v2") or [], "tracks": body.get("tracks") or {}, "total_ms": body["total_ms"]}
    tlm.fit_episode(tl, _src_duration_ms(eid), {x["id"]: x["duration_ms"] for x in imports.items(work)})
    return {"clips": smooth.spans(db(), show, ep, tlm.to_manifest(tl, work, 0))}


@app.post("/api/episodes/{eid}/timeline/transitions")
def timeline_transitions(eid: int, body: dict = Body(...)):
    """The transition Render puts on every cut of this timeline, so the editor plays the same one. Only reads."""
    ep = _get("episodes", eid); show = _get("shows", ep["show_id"]); work = ep["work_dir"]
    tl = {"clips": body["clips"], "v2": body.get("v2") or [], "tracks": body.get("tracks") or {}, "total_ms": body["total_ms"]}
    tlm.fit_episode(tl, _src_duration_ms(eid), {x["id"]: x["duration_ms"] for x in imports.items(work)})
    return {"cuts": tlm.resolve_transitions(tl, work, "auto" if show["profile"].get("transitions") else "none")}


@app.put("/api/episodes/{eid}/timeline")
def save_timeline(eid: int, body: dict = Body(...)):
    """draft=true: autosave (one file, overwritten). Otherwise a new numbered version."""
    work = _get("episodes", eid)["work_dir"]
    v1 = tlm.build_v1(work)
    if v1 is None:
        raise HTTPException(409, "the edit list is not made yet")
    tl, fl, counts, probs = _check(eid, body, work)
    tl["base"] = v1["base"]
    if body.get("draft"):
        tl["version"] = body.get("version", 0)
        _put_timeline_draft(eid, tl, work)
        return {"draft": True, "counts": counts, "problems": probs}
    if probs:
        raise HTTPException(400, "; ".join(probs[:5]))
    return {"version": _new_version(eid, tl, body.get("made_by") or "editor", body.get("note")), "counts": counts}


def _new_version(eid, tl, made_by, note=None):
    last = db().one("SELECT MAX(version) AS v FROM timeline_versions WHERE episode_id=?", (eid,))["v"] or 0
    body = {k: tl.get(k) for k in ("base", "total_ms", "clips", "approved")}
    body["v2"] = tl.get("v2") or []; body["tracks"] = tl.get("tracks") or {}; body["opening"] = tl.get("opening")
    db().insert("timeline_versions", episode_id=eid, version=last + 1, parent=tl.get("version"), made_by=made_by,
                note=note, body=body, created=now())
    db().update("episodes", eid, current_version=last + 1, updated=now())
    return last + 1


@app.get("/api/episodes/{eid}/timeline/auto")
def timeline_auto(eid: int):
    """The automatic edit (before the scene edit), read-only: the editor's 'Automatic edit' row."""
    clips = tlm.auto_edit(_get("episodes", eid)["work_dir"])
    if clips is None:
        raise HTTPException(404, "no automatic edit kept (the scene edit has not run for this episode)")
    return {"clips": clips}


@app.post("/api/episodes/{eid}/rerun-from/{step}")
def rerun_from_step(eid: int, step: str):
    """Re-run this step and every step that depends on it (latest run). Used after a groups/lipsync code change."""
    _get("episodes", eid)
    allowed = {"lipsync", "groups", "library", "scene_edit", "review", "render",
               "words_dub", "sentences_dub", "sentences_src", "analyze", "decisions"}
    if step not in allowed:
        raise HTTPException(400, f"cannot rerun from {step}")
    try:
        steps = runner().rerun_from(eid, step)
    except ValueError as ex:
        raise HTTPException(409, str(ex))
    return {"steps": steps}


@app.post("/api/episodes/{eid}/scene/redo")
def scene_redo(eid: int):
    """Redo the scene edit with fresh Claude answers: the cached answers move to W/scene/_old/<time>/ (nothing is
    deleted), then scene_edit and every step after it run again. A plain Retry reuses the cached answers ($0)."""
    from .pipeline.broll_policy import SCENE_EDIT_CACHE_RELS, park_scene_edit_cache
    ep_row = _get("episodes", eid)
    park_scene_edit_cache(ep_row["work_dir"])
    try:
        show, ep, _ = runner().episode_context(eid)
        if storage.configured():
            for rel in SCENE_EDIT_CACHE_RELS:
                try:
                    storage.delete(storage.work_key(show, ep, rel))
                except Exception:
                    pass
    except Exception:
        pass
    try:
        steps = runner().rerun_from(eid, "scene_edit")
    except ValueError as ex:
        raise HTTPException(409, str(ex))
    return {"steps": steps}


@app.get("/api/episodes/{eid}/timeline/versions/{v}")
def get_version(eid: int, v: int):
    row = db().one("SELECT * FROM timeline_versions WHERE episode_id=? AND version=?", (eid, v))
    if not row:
        raise HTTPException(404, "no such version")
    tl = row["body"]; tl["version"] = v
    return tl


def _write_saved_subs(eid, work):
    """The subtitles saved in the editor as the files the render reads. The database has the newest ones; the file on
    this box can be gone after a clean-up, or be an older copy that came back from the cloud."""
    for lang in SUB_LANGS:
        row = db().one("SELECT cues FROM subtitle_tracks WHERE episode_id=? AND language=?", (eid, lang))
        if row and row.get("cues"):
            f = tlm.edited_srt(work, lang)
            f.parent.mkdir(parents=True, exist_ok=True); f.write_text(tlm.srt_text(row["cues"]), encoding="utf-8")


def _kick_render(eid, body, note=None, force=False):
    """Write this timeline as the edit list and run render → final check. Same path the editor's Render uses."""
    e = _get("episodes", eid); work = e["work_dir"]
    v1 = tlm.build_v1(work)
    if v1 is None:
        raise HTTPException(409, "the edit list is not made yet")
    tl, fl, counts, probs = _check(eid, body, work)
    if probs:
        raise HTTPException(400, "the timeline cannot be rendered: " + "; ".join(probs[:5]))
    if counts["red"] and not force:
        raise HTTPException(409, f"{counts['red']} red flags are open: fix or approve them first")
    st = _review_state(eid)
    if any(st.get(k) == "running" for k in ("render", "check")):
        raise HTTPException(409, "a render is running now")
    tl["base"] = v1["base"]
    v = _new_version(eid, tl, "render", note or "rendered")
    tlm.write_manifest(work, tl, v)
    _write_saved_subs(eid, work)
    drop_previous_render(work, e.get("output_dir"))
    _clear_timeline_draft(eid, work)
    _, _, _, ctx = _ep_ctx(eid)
    _deliver_en_srt(work, ctx)
    show_ = _get("shows", e["show_id"])
    tlm.write_transition_plan(work, tl, "auto" if show_["profile"].get("transitions") else "none")
    runner().ensure_steps(eid)
    rid = deliver.start_render(db(), eid, v, note)
    runner().clear_render_visit_log(eid)
    try:
        _write_premiere(eid, tl, v)
    except Exception as ex:                                   # the XML is a convenience: never block a render on it
        print("premiere xml:", ex)
    tlm.request_render(work, v)
    runner().refresh_pending(eid)
    try:
        if "review" in st and st["review"] in ("needs_input", "waiting", "running"):
            steps = ["review"]; runner().poke()
        elif "review" in st:
            steps = runner().rerun_from(eid, "review")
        else:                                           # a run made before the editor existed
            Path(work, tlm.REVIEW_OK).unlink(missing_ok=True)
            steps = runner().rerun_from(eid, "render")
    except ValueError as ex:
        raise HTTPException(409, str(ex))
    return {"version": v, "steps": steps, "render": rid}


def _render_as_is(eid, note=None, force=False):
    """Render the current timeline without opening the editor. Only an episode waiting in review.
    Flags never block this path (urgent first upload); only a gap / broken timeline does.
    An editor can still open the cut later, fix flags, and render again."""
    e = _get("episodes", eid)
    if e["status"] != "review":
        raise HTTPException(409, "only an episode waiting in review can be rendered from the list")
    _ep_ctx(eid)
    tl = _current_timeline(eid, e["work_dir"])
    return _kick_render(eid, tl, note or "rendered from the list", True)


@app.post("/api/episodes/{eid}/timeline/render")
def render_timeline(eid: int, body: dict = Body(None)):
    """Save the editor's timeline as a version, write it as manifest_groups.json, and run render → final check.
    No clips in the body: use the current timeline as it is (the list's Render button)."""
    body = body or {}
    if "clips" not in body:
        return _render_as_is(eid, body.get("note"), bool(body.get("force")))
    return _kick_render(eid, body, body.get("note") or "rendered", bool(body.get("force")))


# ---------------- milestone 6: render queue, deliverables, Premiere XML ----------------
def _render_row(r):
    extra = {}
    if r.get("code") is not None and r.get("number") is not None:
        extra = {k: r[k] for k in ("number", "ep_status", "code", "show_id") if k in r}
    else:
        extra = db().one(
            "SELECT e.number, e.status AS ep_status, s.code, s.id AS show_id FROM episodes e "
            "JOIN shows s ON s.id=e.show_id WHERE e.id=?", (r["episode_id"],)) or {}
    return {**deliver.render_state(db(), runner(), r), **extra}


@app.get("/api/busy")
def busy():
    """Steps running now (any episode): the editor shows "processing is running, preview may lag" while the GPU or
    the processors are busy (a lip scan, Whisper, a render). Cached ~1s; the editor does not poll this on a timer."""
    return busy_mod.running(db())


@app.get("/api/renders")
def list_renders(request: Request, limit: int = 60):
    where, args = _own_filter(request, "s.owner_id")
    rows = db().q(
        f"SELECT r.*, e.number, e.status AS ep_status, s.code, s.id AS show_id "
        f"FROM renders r JOIN episodes e ON e.id=r.episode_id JOIN shows s ON s.id=e.show_id "
        f"WHERE 1=1{where} ORDER BY r.id DESC LIMIT ?", args + [limit])
    return [_render_row(r) for r in rows]


def _rendered_version(work):
    m = tlm._load(Path(work) / "manifest_groups.json") or {}
    return (m.get("dub_studio") or {}).get("version")


@app.get("/api/episodes/{eid}/deliverables")
def deliverables(eid: int):
    show, ep, assets, ctx = _ep_ctx(eid); work = Path(ep["work_dir"])
    files = deliver.deliverables(show, ep, ctx)
    last = db().one("SELECT * FROM renders WHERE episode_id=? ORDER BY id DESC LIMIT 1", (eid,))
    latest_v = (db().one("SELECT MAX(version) AS v FROM timeline_versions WHERE episode_id=?", (eid,)) or {}).get("v")
    draft = tlm._load(work / "timeline_draft.json")
    rendered = _rendered_version(work)
    clean = next((f for f in files if f["kind"] == "clean" and f["exists"]), None)
    subs = db().one("SELECT MAX(updated) AS t FROM subtitle_tracks WHERE episode_id=? AND language='dub'", (eid,)) or {}
    return {"files": files, "subs_unrendered": deliver.subs_ahead_of_files(subs.get("t"), files), "output_dir": ep["output_dir"], "render": _render_row(last) if last else None,
            "rendered_version": rendered, "latest_version": latest_v,
            "unrendered": deliver.editor_ahead_of_files(latest_v, rendered, draft, clean),
            "final_check_image": (work / "final_check.jpg").exists(),
            "qc_open": (db().one("SELECT COUNT(*) AS n FROM markers WHERE episode_id=? AND resolved=0", (eid,)) or {}).get("n", 0)}


@app.get("/api/episodes/{eid}/deliverables.zip")
def deliverables_zip(eid: int):
    """The three videos and the English SRT, in one folder, as a zip. Sheets stay as individual cloud links."""
    ep = _get("episodes", eid)
    show = _get("shows", ep["show_id"])
    files = deliver.zip_members(deliver.deliverables(show, ep, None))
    from . import epslot
    folder = f"{show['code']}_ep{epslot.label(ep['number'])}"
    temps = []
    fd, name = tempfile.mkstemp(suffix=".zip")
    os.close(fd)
    try:
        by_kind = {}
        for u in db().q("SELECT kind, key FROM uploads WHERE episode_id=? AND status='done' ORDER BY id", (eid,)):
            by_kind[u["kind"]] = u["key"]
        for f in files:
            if f.get("exists") and f.get("path") and Path(f["path"]).is_file():
                continue
            key = by_kind.get(f["kind"])
            if not key and storage.configured() and f.get("name"):
                key = storage.out_key(show, ep, f["name"])
            if not key or not storage.configured():
                continue
            tmp = tempfile.NamedTemporaryFile(delete=False, suffix=Path(f["name"]).suffix)
            tmp.close()
            storage.download(key, tmp.name)
            f["path"] = tmp.name
            f["exists"] = True
            temps.append(tmp.name)
        n = deliver.write_zip(files, name, folder)
    except Exception:
        os.unlink(name)
        for t in temps:
            os.unlink(t)
        raise
    for t in temps:
        os.unlink(t)
    if not n:
        os.unlink(name)
        raise HTTPException(409, "nothing to download yet")
    return FileResponse(name, media_type="application/zip", filename=f"{folder}.zip",
                        background=BackgroundTask(os.unlink, name))


@app.get("/api/episodes/{eid}/final-check.jpg")
def final_check_image(eid: int):
    e = _get("episodes", eid)
    show = _get("shows", e["show_id"])
    p = Path(e["work_dir"]) / "final_check.jpg"
    if not p.exists():
        p = storage.ensure_local(show, e, "final_check.jpg")
    if not p:
        raise HTTPException(404, "no final check image yet")
    return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "no-cache"})


def _write_premiere(eid, tl, version):
    show, ep, assets, ctx = _ep_ctx(eid)
    src = db().one("SELECT path, probe FROM assets WHERE episode_id=? AND kind='src_video' AND role='input'", (eid,))
    dub = db().one("SELECT path, probe FROM assets WHERE episode_id=? AND kind='dub_audio' AND role='input'", (eid,))
    if not src or not dub:
        raise HTTPException(409, "the episode has no source video or dub audio")
    names = presets.names(show["code"], ep["number"], show["profile"])
    prefix = names["clean"].replace("_final_clean.mp4", "")
    xml = deliver.premiere_xml(tl, f"{prefix} v{version}" if version else prefix, src["path"], dub["path"], src["probe"],
                               (dub["probe"] or {}).get("duration") if isinstance(dub["probe"], dict) else None,
                               _markers(eid), (show["profile"].get("labels") or "IT,US").split(","),
                               {x["id"]: dict(x, path=imports.path_of(ep["work_dir"], x["id"])) for x in imports.items(ep["work_dir"])})
    out = Path(ep["output_dir"]) / f"{prefix}_timeline_v{version or 0}.xml"
    out.parent.mkdir(parents=True, exist_ok=True); out.write_text(xml, encoding="utf-8")
    return out


@app.get("/api/episodes/{eid}/export/premiere")
def export_premiere(eid: int, version: int = 0):
    """The timeline (a saved version, or the current one) as Premiere-readable XML; also saved in the output folder."""
    work = _get("episodes", eid)["work_dir"]
    if version:
        row = db().one("SELECT body FROM timeline_versions WHERE episode_id=? AND version=?", (eid, version))
        if not row:
            raise HTTPException(404, "no such version")
        tl = row["body"]
    else:
        tl = _current_timeline(eid, work); version = tl.get("version") or 0
    p = _write_premiere(eid, tl, version)
    return FileResponse(p, media_type="application/xml", filename=p.name)


# ---------------- editor: subtitles (S1 dub, S2 English) ----------------
SUB_LANGS = ("dub", "en")
# KOTU DE-US was processed as IT file names; the show label later became DE. Try the live label first, then the
# labels Whisper actually wrote (IT, DE, …). Never pick the source-side EN/US file as the dub track.
_DUB_LABEL_FALLBACKS = ("IT", "DE", "FR", "ES", "JA", "PT", "HI", "KO", "ZH", "AR", "NL", "PL", "TR", "RU")


def _dub_label_tries(prof):
    d = str(prof.get("dub_label") or (prof.get("labels") or "IT,US").split(",")[0] or "IT").upper()
    parts = [p.strip().upper() for p in str(prof.get("labels") or "").split(",") if p.strip()]
    src = parts[1] if len(parts) > 1 else ""
    out = []
    for lab in (d,) + _DUB_LABEL_FALLBACKS:
        if lab and (lab != src or lab == d) and lab not in out:
            out.append(lab)
    return out


def _existing_srt(path):
    p = Path(path) if path else None
    return p if p and p.is_file() and p.stat().st_size > 0 else None


def _srt_name_ok(show, ep, name):
    """Only this show + this episode. Never another show's SRT, even if the label matches."""
    code = (show.get("code") or "").upper()
    N = epslot.file_n(ep["number"])
    n = Path(name or "").name
    return bool(code) and n.startswith(f"{code}_EP{N}_") and n.lower().endswith(".srt")


def _bring_work_srt(show, ep, name):
    if not _srt_name_ok(show, ep, name):
        return None
    got = _existing_srt(Path(ep["work_dir"]) / Path(name).name)
    if got:
        return got
    if not storage.configured():
        return None
    return _existing_srt(storage.ensure_local(show, ep, Path(name).name))


def _bring_out_srt(show, ep, name):
    if not _srt_name_ok(show, ep, name):
        return None
    dest = Path(ep.get("output_dir") or "") / Path(name).name
    got = _existing_srt(dest)
    if got:
        return got
    if not storage.configured():
        return None
    return _existing_srt(storage.ensure_out_local(show, ep, Path(name).name, dest if dest.parent.as_posix() not in (".", "") else None))


def _ensure_editor_srts(show, ep, ctx):
    """Point the editor at SRTs that actually exist after cleanup / a dub_label change (KOTU EP16: DE vs IT).

    Files are only read from this episode's work/out (and that same R2 prefix). Other shows are never opened.
    """
    planned = Path(ctx.get("sub_srt_orig") or "")
    if not _existing_srt(planned):
        storage.fetch_work_files(show, ep, need_edit_list=False)
    code = (show.get("code") or "").upper()
    N = epslot.file_n(ep["number"])
    for lab in _dub_label_tries(show.get("profile") or {}):
        dub = _bring_work_srt(show, ep, f"{code}_EP{N}_{lab}.srt")
        if dub:
            ctx["sub_srt_orig"] = str(dub)
            edited = Path(ep["work_dir"]) / "subs_edited_dub.srt"
            ctx["sub_srt"] = str(edited) if edited.exists() else str(dub)
            break
    for lab in _dub_label_tries(show.get("profile") or {}):
        en = _bring_out_srt(show, ep, f"{code}_EP{N}_{lab}_english_google.srt")
        if not en:
            en = _bring_work_srt(show, ep, f"{code}_EP{N}_{lab}_english_google.srt")
        if en:
            ctx["name_en_srt"] = str(en)
            break
    return ctx


def _subs(eid, ctx):
    """Each track as the editor sees it: the edited cues if any, else the SRT the pipeline uses."""
    e = _get("episodes", eid); show = _get("shows", e["show_id"])
    _ensure_editor_srts(show, e, ctx)
    out, edited = {}, {}
    for lang in SUB_LANGS:
        row = db().one("SELECT cues FROM subtitle_tracks WHERE episode_id=? AND language=?", (eid, lang))
        edited[lang] = bool(row)
        if row:
            out[lang] = row["cues"]
            continue
        path = ctx.get("sub_srt_orig" if lang == "dub" else "name_en_srt") or ""
        if lang == "en" and path and not Path(path).exists():
            storage.ensure_out_local(show, e, Path(path).name, path)
        if lang == "dub" and path and not Path(path).exists():
            storage.ensure_local(show, e, Path(path).name)
        out[lang] = tlm.parse_srt(path)
    return {"subs": out, "subs_edited": edited}


@app.put("/api/episodes/{eid}/subs/{lang}")
def save_subs(eid: int, lang: str, body: dict = Body(...)):
    """{"cues": [{t0, t1, text}]} -> saved for the episode and written as W/subs_edited_<lang>.srt, which the
    subtitle steps burn at the next render (the show folder's SRT is never changed)."""
    if lang not in SUB_LANGS:
        raise HTTPException(404, "unknown subtitle track")
    e = _get("episodes", eid); v1 = tlm.build_v1(e["work_dir"])
    cues, probs = tlm.check_cues(body.get("cues"), v1["total_ms"] if v1 else None)
    if probs:
        raise HTTPException(400, "; ".join(probs[:5]))
    if not cues:
        raise HTTPException(400, "a subtitle track needs at least one cue")
    db().ex("INSERT INTO subtitle_tracks (episode_id, language, kind, cues, updated) VALUES (?,?,?,?,?) "
            "ON CONFLICT(episode_id, language) DO UPDATE SET cues=excluded.cues, updated=excluded.updated",
            (eid, lang, "dub" if lang == "dub" else "translation", cues, now()))
    f = tlm.edited_srt(e["work_dir"], lang); f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(tlm.srt_text(cues), encoding="utf-8")
    return {"saved": len(cues), "file": str(f)}


@app.delete("/api/episodes/{eid}/subs/{lang}")
def revert_subs(eid: int, lang: str):
    """Back to the pipeline's SRT for this track."""
    if lang not in SUB_LANGS:
        raise HTTPException(404, "unknown subtitle track")
    e = _get("episodes", eid)
    db().ex("DELETE FROM subtitle_tracks WHERE episode_id=? AND language=?", (eid, lang))
    f = tlm.edited_srt(e["work_dir"], lang); f.unlink(missing_ok=True)
    if storage.configured():                      # its cloud copy would come back with the other work files
        try:
            storage.delete(storage.work_key(_get("shows", e["show_id"]), e, f.name))
        except Exception as ex:
            print("edited subtitles not removed from the cloud:", ex)
    _, _, _, ctx = _ep_ctx(eid)
    if lang == "en":
        _deliver_en_srt(e["work_dir"], ctx)
    return _subs(eid, ctx)


def _deliver_en_srt(work, ctx):
    """The delivered English SRT (output folder) follows the edited S2 track; the translation is kept in W once."""
    out = Path(ctx["name_en_srt"]); keep = Path(work) / "english_translation_original.srt"
    ed = tlm.edited_srt(work, "en")
    if ed.exists():
        if out.exists() and not keep.exists():
            shutil.copyfile(out, keep)
        out.parent.mkdir(parents=True, exist_ok=True); shutil.copyfile(ed, out)
    elif keep.exists():
        shutil.copyfile(keep, out); keep.unlink()


@app.post("/api/episodes/{eid}/translate-line")
def translate_line(eid: int, body: dict = Body(...)):
    """Re-translate one subtitle line with the AI: {"text": dub line, "before": "", "after": ""} -> {"text": ...}."""
    from . import ai
    from .pipeline import translate_ai
    e = _get("episodes", eid); prof = _get("shows", e["show_id"])["profile"]
    if not ai.available():
        raise HTTPException(409, "AI gateway not configured (app/.env)")
    if not (body.get("text") or "").strip():
        raise HTTPException(400, "no text to translate")
    try:
        return {"text": translate_ai.one(body["text"], prof.get("dub_lang", "it"), prof.get("translate_to", "en"),
                                         before=body.get("before") or "", after=body.get("after") or "")}
    except Exception as ex:
        raise HTTPException(502, f"translation failed: {ex}")


# ---------------- editor: QC markers ----------------
@app.get("/api/episodes/{eid}/markers")
def list_markers(eid: int):
    _get("episodes", eid); return _markers(eid)


@app.post("/api/episodes/{eid}/markers")
def add_marker(eid: int, body: dict = Body(...)):
    """{"text": "06:04 Viola smiling"} (time read from the text) or {"text": ..., "t_ms": ...}."""
    _get("episodes", eid)
    t, text = tlm.parse_marker(body.get("text") or "")
    if t is None:
        t = body.get("t_ms")
    if t is None:
        raise HTTPException(400, "give a time: type it first (06:04 Viola smiling) or put the playhead there")
    if not text:
        raise HTTPException(400, "the note is empty")
    mid = db().insert("markers", episode_id=eid, t_ms=round(float(t)), text=text, source=body.get("source") or "QC",
                      resolved=0, created=now())
    return db().one("SELECT * FROM markers WHERE id=?", (mid,))


@app.patch("/api/markers/{mid}")
def patch_marker(mid: int, body: dict = Body(...)):
    _get("markers", mid); vals = {}
    if "text" in body:
        vals["text"] = (body["text"] or "").strip()
    if "t_ms" in body:
        vals["t_ms"] = round(float(body["t_ms"]))
    if "resolved" in body:
        vals["resolved"] = 1 if body["resolved"] else 0
    db().update("markers", mid, **vals)
    return db().one("SELECT * FROM markers WHERE id=?", (mid,))


@app.delete("/api/markers/{mid}")
def delete_marker(mid: int):
    _get("markers", mid); db().ex("DELETE FROM markers WHERE id=?", (mid,))
    return {"deleted": mid}


# ---------------- editor: the 540-px preview copy ----------------
def _src_video(eid):
    a = db().one("SELECT path, probe FROM assets WHERE episode_id=? AND kind='src_video' AND role='input'", (eid,))
    if not a:
        raise HTTPException(404, "no source video")
    return a["path"], (a["probe"] or {}).get("duration") if isinstance(a["probe"], dict) else None


def _src_duration_s(eid):
    a = db().one("SELECT probe FROM assets WHERE episode_id=? AND kind='src_video' AND role='input'", (eid,))
    if a and isinstance(a.get("probe"), dict) and a["probe"].get("duration"):
        try:
            return float(a["probe"]["duration"])
        except (TypeError, ValueError):
            return None
    return None


_proxy_warming = set()


def _warm_cloud_proxy(show, ep):
    """Pull the 540p copy from R2 in the background. Do not remake it from the original (that 502s the site)."""
    key = str(ep["work_dir"])
    if key in _proxy_warming:
        return
    _proxy_warming.add(key)

    def go():
        try:
            storage.ensure_local(show, ep, tlm.PROXY)
        except Exception:
            pass
        finally:
            _proxy_warming.discard(key)

    threading.Thread(target=go, daemon=True).start()


def _proxy_view(show, ep):
    """What the editor uses: local 540p if it covers the episode, else the copy already in R2.

    After cleanup the website box has no proxy file. The UI used to POST /proxy and remake from
    the original, so the filmstrip stayed blank (thumbs 404 / busy) even though R2 already had
    proxy_540.mp4. Treat the cloud copy as ready and download it for thumbnails."""
    work = ep["work_dir"]
    st = tlm.proxy_state(work, _src_duration_s(ep["id"]))
    if st.get("ready"):
        return st
    if not storage.configured():
        return st
    info = storage.head(storage.work_key(show, ep, tlm.PROXY))
    if not info:
        return st
    remote = int(info.get("size") or 0)
    local = tlm.proxy_path(work)
    local_n = local.stat().st_size if local else 0
    if not local or (remote and local_n != remote):
        _warm_cloud_proxy(show, ep)
    return dict(st, ready=True, progress=1.0, cloud=True, rev=remote or st.get("rev") or 1)


@app.get("/api/episodes/{eid}/proxy")
def proxy_status(eid: int):
    e = _get("episodes", eid)
    return _proxy_view(_get("shows", e["show_id"]), e)


@app.post("/api/episodes/{eid}/proxy")
def proxy_make(eid: int, force: bool = False):
    """Make the preview copy now (episodes processed before the proxy step existed); returns at once.

    Fetch + encode run in the background: the source can be 800 MB, and doing that on this request
    502'd the site. `force` remakes even if a short leftover file is still sitting there."""
    e = _get("episodes", eid); show = _get("shows", e["show_id"])
    Path(e["work_dir"]).mkdir(parents=True, exist_ok=True)
    dur = _src_duration_s(eid)
    work = e["work_dir"]
    if tlm.proxy_path(work) and not force and tlm.proxy_covers(work, dur):
        return tlm.proxy_state(work, dur)
    if (tlm._proxy_jobs.get(str(Path(work))) or {}).get("running"):
        return tlm.proxy_state(work, dur)

    with tlm._proxy_lock:
        st = tlm._proxy_jobs.setdefault(str(Path(work)), dict(running=False, progress=0.0, lock=threading.Lock(), error=None))
        if st.get("running"):
            return tlm.proxy_state(work, dur)
        st.update(running=True, progress=0.0, error=None)

    def go():
        from . import cloud
        try:
            cloud.ensure_episode_inputs(db(), show, e)
            path, d = _src_video(eid)
            if not path or not Path(path).exists():
                raise RuntimeError("source video is not on this box")
            tlm.make_proxy(work, path, d or dur)
            if storage.configured():
                storage.mirror(show, e, tlm.PROXY, background=False)
            tlm.clear_thumb_fails(work)
        except Exception as ex:
            st["error"] = str(ex)
        finally:
            st["running"] = False

    if force:
        p = tlm.proxy_path(work)
        if p:
            p.unlink()
        (Path(work) / "proxy_ok.json").unlink(missing_ok=True)
        tlm.clear_thumb_fails(work)
    threading.Thread(target=go, daemon=True).start()
    return tlm.proxy_state(work, dur)


def _hide_marker(work):
    return Path(work) / "hide_source_subs.json"


def _episode_hides_source_subs(work):
    """The editor turned auto zoom on for this one episode. The show tick is separate."""
    p = _hide_marker(work)
    if not p.is_file():
        return False
    try:
        return bool(json.loads(p.read_text(encoding="utf-8")).get("on"))
    except (OSError, ValueError):
        return False


def _source_video_here(eid):
    """The source file on this machine, original first, then the 540p preview. None when neither is here."""
    e = _get("episodes", eid)
    a = db().one("SELECT path FROM assets WHERE episode_id=? AND kind='src_video' AND role='input'", (eid,))
    if a and Path(a["path"]).exists():
        return a["path"]
    p = tlm.proxy_path(e["work_dir"])
    return str(p) if p else None


def _source_video_for_measure(eid):
    """A path or a signed link the subtitle measurement can read.

    Prefer the original source, including the copy in R2. The 540p editor proxy is a
    fallback only: measuring that is what left KOTU 199 at 1.16× (last yellow line)."""
    e = _get("episodes", eid)
    show = _get("shows", e["show_id"])
    a = db().one("SELECT path, r2_key FROM assets WHERE episode_id=? AND kind='src_video' AND role='input'", (eid,))
    if a and a.get("path") and Path(a["path"]).exists() and Path(a["path"]).name != tlm.PROXY:
        return a["path"]
    if storage.configured() and a:
        key = None
        if a.get("r2_key") and storage.head(a["r2_key"]):
            key = a["r2_key"]
        elif a.get("path"):
            cand = storage.input_key(show, e, "src_video", Path(a["path"]).name)
            if storage.head(cand):
                key = cand
        if key:
            return storage.presign(key, seconds=3600)
    path = _source_video_here(eid)
    if path:
        return path
    if storage.configured():
        return storage.media_link(show, e, tlm.PROXY, seconds=3600)
    return None


def _cached_source_sub_zoom(show, ep, work):
    """The stored zoom from `source_zoom.json` (worker or a previous preview measure), including the copy in R2."""
    work = Path(work)
    if not (work / subzoom.CACHE).is_file():
        try:
            storage.ensure_local(show, ep, subzoom.CACHE)
        except Exception:
            pass
    return subzoom.saved(work)


@app.get("/api/episodes/{eid}/source-sub-zoom")
def source_sub_zoom(eid: int, refresh: bool = False):
    """How far to zoom this episode's source so the burned-in subtitles fall off the bottom.

    Prefer the number already stored (`source_zoom.json`). Measure only when that file is
    missing (or `refresh=1`), then keep it in the work folder and in R2 so Review can zoom
    after cleanup with no source on this box — including before the first Render."""
    e = _get("episodes", eid)
    show = _get("shows", e["show_id"])
    work = Path(e["work_dir"])
    cached = None if refresh else _cached_source_sub_zoom(show, e, work)
    if cached:
        return cached
    src = _source_video_for_measure(eid)
    if not src:
        raise HTTPException(404, "the source video is not on this machine, so the subtitle height cannot be measured here")
    measured = subzoom.measure(src)
    subzoom.write(work, measured)
    # Do not PUT a miss to R2. Render used to reuse found:false and skip zoom (IMTSDEUSWSUBS 312).
    if measured.get("found") and float(measured.get("zoom") or 0) > 1.001:
        try:
            storage.put_file(work / subzoom.CACHE, storage.work_key(show, e, subzoom.CACHE))
        except Exception:
            pass
    return measured


@app.post("/api/episodes/{eid}/source-sub-zoom")
def set_source_sub_zoom(eid: int, body: dict = Body(...)):
    """Remember the editor's auto-zoom choice for this episode. Render reads it.

    A show that already hides source subtitles stays on: the editor cannot turn that off
    for one episode. The choice is a small file in the work folder, so the next Render
    (including one already planned) picks it up."""
    e = _get("episodes", eid)
    show = _get("shows", e["show_id"])
    show_on = bool((show.get("profile") or {}).get("hide_source_subs"))
    on = True if show_on else bool(body.get("on"))
    work = Path(e["work_dir"])
    work.mkdir(parents=True, exist_ok=True)
    marker = _hide_marker(work)
    if on and not show_on:
        marker.write_text(json.dumps({"on": True}), encoding="utf-8")
    elif not show_on:
        marker.unlink(missing_ok=True)
    return {"on": on or show_on, "show": show_on}


PLAY = {"Cache-Control": "private, max-age=3600"}


def _serve_media(show, ep, rel, local, media_type):
    """Hand the editor one media file. Prefer a signed R2 link so playback does not go through this box
    (a render packing here must not stall every editor's preview). This Mac with no cloud copy still
    serves from disk; a copy is mirrored in the background the first time."""
    local_ok = bool(local and Path(local).exists())
    if local_ok:
        storage.mirror(show, ep, rel)
    url = storage.media_link(show, ep, rel)
    if url:
        return RedirectResponse(url, status_code=307, headers=PLAY)
    if local_ok:
        return FileResponse(local, media_type=media_type, headers=PLAY)
    return None


# ---------------- a cleaned source: the subtitle-free copy from Cleaning, used by this episode's render ----------------
def _swap_source(show, ep, asset, new):
    """Point the episode at another copy of the same source picture (asset row and config.json)."""
    db().update("assets", asset["id"], path=new["path"], r2_key=new["r2_key"], size=new.get("size"), mtime=None)
    p = storage.ensure_local(show, ep, "config.json")
    if p and Path(p).is_file():
        c = json.loads(Path(p).read_text(encoding="utf-8"))
        c["src_video"] = new["path"]
        Path(p).write_text(json.dumps(c, indent=1), encoding="utf-8")
        storage.mirror(show, ep, "config.json", background=False)


def _cleaned_ready(eid):
    e = _get("episodes", eid); show = _get("shows", e["show_id"])
    if not storage.configured():
        raise HTTPException(409, "the cloud storage is not set up on this machine")
    if db().one("SELECT id FROM jobs WHERE episode_id=? AND status='running' LIMIT 1", (eid,)):
        raise HTTPException(409, "this episode is running now: wait until it stops, then switch the source")
    a = db().one("SELECT * FROM assets WHERE episode_id=? AND kind='src_video' AND role='input'", (eid,))
    if not a:
        raise HTTPException(409, "this episode has no source video")
    return e, show, a


@app.get("/api/cleanup-targets/{cid}")
def cleaned_source_targets(cid: int, request: Request):
    """The dub episodes that could use this cleaned video: the same episode number, the same show code first."""
    ce = cleanup_api.db().one("SELECT * FROM cleanup_episodes WHERE id=?", (cid,))
    if not ce:
        raise HTTPException(404, "cleaning episode not found")
    where, args = _own_filter(request, "s.owner_id")
    rows = db().q("SELECT e.id, e.number, e.status, s.code FROM episodes e JOIN shows s ON s.id=e.show_id "
                  f"WHERE e.number=?{where} ORDER BY s.code", [ce["number"]] + args)
    flat = lambda v: re.sub(r"[^A-Z0-9]", "", str(v or "").upper())
    for r in rows:
        r["same_show"] = flat(r["code"]) == flat(ce["show_code"])
    return {"state": ce["state"], "episodes": sorted(rows, key=lambda r: (not r["same_show"], r["code"]))}


@app.get("/api/episodes/{eid}/cleaned-source")
def cleaned_source_state(eid: int):
    from .cleanup import attach
    e = _get("episodes", eid); show = _get("shows", e["show_id"])
    n = attach.note(show, e)
    return {"on": bool(n), "cleanup_episode_id": n.get("cleanup_episode_id")}


@app.post("/api/episodes/{eid}/cleaned-source")
def use_cleaned_source(eid: int, body: dict = Body(...)):
    """Render this episode from the cleaned video. Matching, groups and scene edit stay as they are: the cleaned
    video has the same frames as the source. Nothing renders by itself -- press Render afterwards."""
    from .cleanup import attach, geometry as cgeo
    e, show, a = _cleaned_ready(eid)
    ce = cleanup_api.db().one("SELECT * FROM cleanup_episodes WHERE id=?", (int(body.get("cleanup_episode_id") or 0),))
    if not ce:
        raise HTTPException(404, "cleaning episode not found")
    if ce["state"] != "DONE":
        raise HTTPException(409, "this cleaning is not approved yet: finish its checks first")
    if ce["number"] != e["number"]:
        raise HTTPException(409, f"the cleaned video is episode {ce['number']}, not {e['number']}")
    if not ce.get("cleaned_key") or not ce.get("geometry_key"):
        raise HTTPException(409, "this cleaning has no video or no cleaning data")
    try:
        geo = cgeo.expand_geometry(json.loads(storage.get_bytes(ce["geometry_key"])))
    except ValueError as ex:
        raise HTTPException(409, f"the cleaning data cannot be used: {ex}")
    errs = attach.problems(geo, a.get("probe"))
    if errs:
        raise HTTPException(409, "this cleaned video is not from this episode's source: " + "; ".join(errs[:3]))
    old = attach.note(show, e)
    before = old.get("before") or {k: a.get(k) for k in ("path", "r2_key", "size")}
    stem = Path(before["path"]).stem
    path = str(Path(before["path"]).with_name(f"{stem}_cleaned_c{ce['id']}.mp4"))
    key = storage.input_key(show, e, "src_video", Path(path).name)
    info = storage.copy(ce["cleaned_key"], key)
    if not info:
        raise HTTPException(502, "the cleaned video could not be copied")
    storage.ensure_local(show, e, "config.json")         # so the data is added to the real config, not a new one
    attach.save(show, e, geo, path)
    attach.save_note(show, e, {"cleanup_episode_id": ce["id"], "before": before})
    _swap_source(show, e, a, {"path": path, "r2_key": key, "size": info["size"]})
    proxy_make(eid, force=True)                           # the editor should show the cleaned picture too
    return {"on": True, "cleanup_episode_id": ce["id"]}


@app.delete("/api/episodes/{eid}/cleaned-source")
def drop_cleaned_source(eid: int):
    """Back to the original source video and the normal subtitle style."""
    from .cleanup import attach
    e, show, a = _cleaned_ready(eid)
    n = attach.note(show, e)
    if not n:
        return {"on": False}
    attach.drop(show, e)
    _swap_source(show, e, a, n["before"])
    p = Path(e["work_dir"]) / "config.json"
    if p.is_file():
        c = json.loads(p.read_text(encoding="utf-8"))
        c.pop("source_cleaned", None); c.pop("cleanup_geometry", None)
        p.write_text(json.dumps(c, indent=1), encoding="utf-8")
        storage.mirror(show, e, "config.json", background=False)
    proxy_make(eid, force=True)
    return {"on": False}


_preview_healing = set()
_preview_heal_lock = threading.Lock()


def _heal_dub_preview(show, ep, key, src_path):
    """Make the missing editor copy of the dub from the original in R2, once, off the request."""
    def go():
        tmp = None
        try:
            with _preview_heal_lock:                        # one at a time: this box also serves every editor
                work = Path(ep["work_dir"]); work.mkdir(parents=True, exist_ok=True)
                tmp = work / f"dub_heal{Path(key).suffix or '.mp3'}"
                storage.download(key, tmp)
                tlm.dub_preview(work, tmp)
                tlm.record_dub_preview(work, src_path)
                storage.mirror(show, ep, tlm.DUB_PREVIEW, background=False)
            _preview_healing.discard(ep["id"])
        except Exception as ex:                             # stays in the set: no retry on every click
            print(f"dub preview for {show['code']} ep{ep['number']} not made: {ex}", flush=True)
        finally:
            if tmp:
                tmp.unlink(missing_ok=True)
    if ep["id"] in _preview_healing:
        return
    _preview_healing.add(ep["id"])
    threading.Thread(target=go, daemon=True, name=f"dub-preview-{ep['id']}").start()


@app.get("/api/episodes/{eid}/media/{kind}")
def media(eid: int, kind: str):
    e = _get("episodes", eid)
    show = _get("shows", e["show_id"])
    if kind == "src_proxy":
        r = _serve_media(show, e, tlm.PROXY, tlm.proxy_path(e["work_dir"]), "video/mp4")
        if not r:
            raise HTTPException(404, "the preview copy is not made yet")
        return r
    if kind == "dub_preview":                     # what the editor plays (exact AAC copy; see timeline.dub_preview)
        a = db().one("SELECT * FROM assets WHERE episode_id=? AND kind='dub_audio' AND role='input'", (eid,))
        p = None
        if a and Path(a["path"]).exists():
            try:
                p = tlm.dub_preview(e["work_dir"], a["path"])
            except RuntimeError as ex:
                raise HTTPException(500, str(ex))
        r = _serve_media(show, e, tlm.DUB_PREVIEW, p, "audio/mp4")
        if r:
            return r
        # The 540p picture was made but the audio copy never reached R2 (BODDEUS 64 and 41 more): the bin showed
        # the dub, Play said "no supported sources". Play the original now and make the copy for next time.
        key = _input_in_cloud(show, e, a, "dub_audio") if a else None
        if not key:
            raise HTTPException(404, "no dub_audio")
        _heal_dub_preview(show, e, key, a["path"])
        return RedirectResponse(storage.presign(key, 10800), status_code=307, headers={"Cache-Control": "no-store"})
    if kind not in ("src_video", "dub_audio"):
        raise HTTPException(404, "unknown media")
    a = db().one("SELECT * FROM assets WHERE episode_id=? AND kind=? AND role='input'", (eid, kind))
    if not a:
        raise HTTPException(404, f"no {kind}")
    key = _input_in_cloud(show, e, a, kind)
    if key:                                                 # R2 plays it; this box does not stream the original
        return RedirectResponse(storage.presign(key, 10800), status_code=307, headers=PLAY)
    if Path(a["path"]).exists():
        return FileResponse(a["path"], headers=PLAY)
    raise HTTPException(404, f"no {kind}")


def _input_in_cloud(show, ep, asset, kind):
    """The R2 key of an input file, or None.

    Three ways, in order of trust: the key on the asset row; the key its file name would have; and failing both, the
    one object sitting in that kind's folder. The last one matters because an episode whose files came from a show
    folder on the Mac has no `r2_key`, and the copy in R2 may have been put there under a different name."""
    if not storage.configured():
        return None
    if asset.get("r2_key") and storage.head(asset["r2_key"]):
        return asset["r2_key"]
    key = storage.input_key(show, ep, kind, Path(asset["path"]).name)
    if storage.head(key):
        return key
    try:
        found = storage.listing(f"shows/{storage.safe_name(show['code'])}/ep{epslot.label(ep['number'])}/input/{kind}",
                                limit=5)["objects"]
    except Exception:
        return None
    return found[0]["key"] if len(found) == 1 else None      # only when there is no doubt which file it is


# ---------------- the project bin: imported clips + the episode's files ----------------
@app.get("/api/episodes/{eid}/bin")
def bin_items(eid: int):
    """What the editor's project bin shows: clips imported for this episode, and the episode's own files
    (source video, the SRTs, the translated SRT)."""
    show, ep, assets, ctx = _ep_ctx(eid); work = ep["work_dir"]
    files = []

    def add(kind, label, path, cloud_key=None):
        """A file is listed when it is here, or when R2 has it (a deployed box, or after `cleanup`)."""
        if not path:
            return
        p = Path(path)
        if p.exists():
            files.append(dict(kind=kind, label=label, name=p.name, path=str(p), size=p.stat().st_size))
            return
        if cloud_key:
            head = storage.head(cloud_key) if storage.configured() else None
            if head:
                files.append(dict(kind=kind, label=label, name=p.name, path=str(p), size=head["size"],
                                  in_cloud=True))

    def work_key(path):
        return storage.work_key(show, ep, Path(path).name) if path and storage.configured() else None

    S = presets.shown_labels(show["profile"])
    for kind, label in (("src_video", f"Source video ({S[1]})"), ("dub_audio", f"Dub audio ({S[0]})")):
        path = assets.get(kind)
        a = db().one("SELECT * FROM assets WHERE episode_id=? AND kind=? AND role='input'", (eid, kind))
        add(kind, label, path, _input_in_cloud(show, ep, a, kind) if a else None)
    add("dub_srt", f"{S[0]} subtitles (SRT)", ctx.get("sub_srt"), work_key(ctx.get("sub_srt")))
    add("src_srt", f"{S[1]} subtitles (SRT)", ctx.get("src_srt"), work_key(ctx.get("src_srt")))
    en_local = ctx.get("en_srt_burn") if ctx.get("en_srt_burn") and Path(ctx["en_srt_burn"]).exists() else ctx.get("name_en_srt")
    en_name = Path(ctx.get("name_en_srt") or en_local or "").name
    en_cloud = storage.out_key(show, ep, en_name) if en_name and storage.configured() else None
    add("en_srt", "Translated subtitles (EN SRT)", en_local, en_cloud)
    return {"imports": imports.items(work), "files": files}


@app.get("/api/episodes/{eid}/bin/file/{kind}")
def bin_file(eid: int, kind: str):
    f = next((x for x in bin_items(eid)["files"] if x["kind"] == kind), None)
    if not f:
        raise HTTPException(404, "no such file")
    if Path(f["path"]).exists():
        return FileResponse(f["path"], filename=f["name"])
    show, ep, assets, ctx = _ep_ctx(eid)
    a = db().one("SELECT * FROM assets WHERE episode_id=? AND kind=? AND role='input'", (eid, kind))
    key = _input_in_cloud(show, ep, a, kind) if a else None
    if not key and kind == "en_srt":
        key = storage.out_key(show, ep, f["name"])
    elif not key:
        key = storage.work_key(show, ep, f["name"])
    if key and storage.head(key):
        return RedirectResponse(storage.presign(key, 3600, download_name=f["name"]), status_code=307)
    raise HTTPException(404, "no such file")


def _export_source(eid, ep, media):
    """The file (or a signed link to it) the marked In→Out is cut from.

    An imported clip is the file in this episode's bin. The source video is the local file when this
    box has it, otherwise the cloud copy, so a 3-second cut does not download the whole episode."""
    if media:
        src = imports.path_of(ep["work_dir"], media)
        it = imports.get(ep["work_dir"], media)
        if not src or not it or not Path(src).exists():
            raise HTTPException(404, "that imported clip is not on this box")
        return src, Path(it["name"]).stem
    a = db().one("SELECT * FROM assets WHERE episode_id=? AND kind='src_video' AND role='input'", (eid,))
    if not a:
        raise HTTPException(404, "no source video")
    if Path(a["path"]).exists():
        return a["path"], f"ep{ep['number']}"
    show = _get("shows", ep["show_id"])
    key = _input_in_cloud(show, ep, a, "src_video")
    if key:
        return storage.presign(key, 3600), f"ep{ep['number']}"
    raise HTTPException(404, "no source video")


@app.post("/api/episodes/{eid}/clip-export")
def export_marked_clip(eid: int, body: dict = Body(...)):
    """Cut the source monitor's In→Out into an mp4 the bin of another episode can import."""
    ep = _get("episodes", eid)
    src, label = _export_source(eid, ep, (body.get("media") or "").strip() or None)
    dest_dir = Path(tempfile.mkdtemp(prefix="clipexport-"))
    dest = dest_dir / "clip.mp4"
    try:
        imports.cut_range(src, dest, body.get("s0"), body.get("s1"))
    except ValueError as ex:
        shutil.rmtree(dest_dir, ignore_errors=True)
        raise HTTPException(400, str(ex))
    s0, s1 = int(body["s0"]), int(body["s1"])
    name = imports.safe_name(f"{label}_{s0 / 1000:.2f}-{s1 / 1000:.2f}.mp4")
    return FileResponse(dest, media_type="video/mp4", filename=name,
                        background=BackgroundTask(lambda: shutil.rmtree(dest_dir, ignore_errors=True)))


@app.post("/api/episodes/{eid}/imports")
async def import_clip(eid: int, file: UploadFile = File(...)):
    """Import a video clip into this episode's bin (a copy in the work folder; the original is not touched)."""
    work = _get("episodes", eid)["work_dir"]
    def write(dest):
        with open(dest, "wb") as out:
            shutil.copyfileobj(file.file, out, 8 << 20)
    try:
        return await asyncio.to_thread(imports.add, work, imports.safe_name(file.filename), write)
    except ValueError as ex:
        raise HTTPException(400, str(ex))


@app.post("/api/episodes/{eid}/imports/path")
def import_clip_path(eid: int, body: dict = Body(...)):
    """Import a clip by its path on this Mac (faster for big files: no upload)."""
    try:
        return imports.add_path(_get("episodes", eid)["work_dir"], (body.get("path") or "").strip())
    except ValueError as ex:
        raise HTTPException(400, str(ex))


@app.get("/api/episodes/{eid}/imports/{iid}/media")
def import_media(eid: int, iid: str):
    p = imports.preview_of(_get("episodes", eid)["work_dir"], iid)
    if not p or not Path(p).exists():
        raise HTTPException(404, "no such imported clip")
    return FileResponse(p, headers={"Cache-Control": "private, max-age=3600"})


@app.delete("/api/episodes/{eid}/imports/{iid}")
def delete_import(eid: int, iid: str):
    work = _get("episodes", eid)["work_dir"]
    try:
        tl = _current_timeline(eid, work)
    except HTTPException:
        tl = {}
    if imports.used_in(tl, iid):
        raise HTTPException(409, "this clip is on the timeline: take it off first")
    if not imports.remove(work, iid):
        raise HTTPException(404, "no such imported clip")
    return {"ok": True}


# ---------------- generate a clip with AI (gen.py) ----------------
@app.get("/api/gen/status")
def gen_status():
    return gen.status()


def _gen_thread(eid, tid):
    t = db().one("SELECT * FROM gen_threads WHERE id=? AND episode_id=?", (tid, eid))
    if not t:
        raise HTTPException(404, "no such chat")
    t["_dir"] = str(gen.folder(_get("episodes", eid)["work_dir"], tid))
    return t


def _gen_full(eid, tid):
    t = _gen_thread(eid, tid); t.pop("_dir", None)
    t["messages"] = db().q("SELECT * FROM gen_messages WHERE thread_id=? ORDER BY id", (tid,))
    t["jobs"] = db().q("SELECT * FROM gen_jobs WHERE thread_id=? ORDER BY id", (tid,))
    return t


def _clip_video(eid, work, clip):
    if clip.get("media"):
        p = imports.path_of(work, clip["media"])
        if p:
            return p
    a = db().one("SELECT path FROM assets WHERE episode_id=? AND kind='src_video' AND role='input'", (eid,))
    if not a:
        raise HTTPException(409, "the episode has no source video")
    return a["path"]


def _gen_prepare(eid, tid):
    """frames -> Gemini analysis -> Claude's first prompt (in the background; the panel follows the status)."""
    e = _get("episodes", eid); work = e["work_dir"]
    try:
        t = db().one("SELECT * FROM gen_threads WHERE id=?", (tid,)); c = t["clip"]
        video = _clip_video(eid, work, c)
        db().update("gen_threads", tid, status="frames", updated=now())
        frames = gen.make_frames(work, tid, video, c["s0"], c["s1"])
        db().update("gen_threads", tid, frames=frames, status="analysing", updated=now())
        analysis = gen.analyse(work, tid, video, c["s0"], c["s1"], frames)
        db().update("gen_threads", tid, analysis=analysis, status="writing", updated=now())
        ask = gen.FIRST_ASK.format(slot=(c["t1"] - c["t0"]) / 1000)
        db().ex("DELETE FROM gen_messages WHERE thread_id=?", (tid,))       # a retry starts the chat again
        db().insert("gen_messages", thread_id=tid, role="user", text=ask, images=[], created=now())
        t = _gen_thread(eid, tid)
        msgs = db().q("SELECT * FROM gen_messages WHERE thread_id=? ORDER BY id", (tid,))
        text, prompt = gen.chat_reply(t, msgs)
        db().insert("gen_messages", thread_id=tid, role="assistant", text=text, images=[], created=now())
        db().update("gen_threads", tid, prompt=prompt or text.strip(), status="ready", error=None, updated=now())
    except Exception as ex:
        db().update("gen_threads", tid, status="error", error=str(ex)[:500], updated=now())


@app.get("/api/episodes/{eid}/gen/threads")
def gen_threads(eid: int, slot: str = ""):
    """The chats of one clip (its slot "t0-t1" on the dub timeline), newest first; without slot: all of the episode."""
    rows = db().q("SELECT id, slot, clip, title, status, created, updated FROM gen_threads WHERE episode_id=? "
                  + ("AND slot=? " if slot else "") + "ORDER BY id DESC", (eid, slot) if slot else (eid,))
    for r in rows:
        r["videos"] = db().one("SELECT COUNT(*) AS n FROM gen_jobs WHERE thread_id=? AND status='done'", (r["id"],))["n"]
    return rows


@app.post("/api/episodes/{eid}/gen/threads")
def gen_new_thread(eid: int, body: dict = Body(...)):
    """{clip: {id, label, row, t0, t1, s0, s1, dub_text, src_text, media}} -> a new chat for that clip; its frames,
    analysis and first prompt are made in the background."""
    c = body.get("clip") or {}
    try:
        c = {k: c.get(k) for k in ("id", "label", "row", "dub_text", "src_text", "media", "prev_text", "next_text", "lip")} | \
            {"flags": [str(f)[:200] for f in (c.get("flags") or [])][:12]} | {k: float(c[k]) for k in ("t0", "t1", "s0", "s1")}
    except (KeyError, TypeError, ValueError):
        raise HTTPException(400, "clip needs t0, t1, s0, s1")
    e = _get("episodes", eid); sh = _get("shows", e["show_id"])                   # context for the AI
    c.update(show=sh["code"], episode=e["number"], labels=(sh["profile"] or {}).get("labels"))
    if c["s1"] - c["s0"] < 40 or c["t1"] - c["t0"] < 100:
        raise HTTPException(400, "the clip is too short")
    slot = f"{round(c['t0'])}-{round(c['t1'])}"
    n = db().one("SELECT COUNT(*) AS n FROM gen_threads WHERE episode_id=? AND slot=?", (eid, slot))["n"]
    tid = db().insert("gen_threads", episode_id=eid, slot=slot, clip=c, title=f"{c.get('label') or 'clip'} · chat {n + 1}",
                      status="frames", created=now(), updated=now())
    import threading
    threading.Thread(target=_gen_prepare, args=(eid, tid), daemon=True).start()
    return _gen_full(eid, tid)


@app.post("/api/episodes/{eid}/gen/threads/{tid}/retry")
def gen_retry(eid: int, tid: int):
    """Prepare a chat that failed (VPN off, interrupted) again: frames -> analysis -> first prompt."""
    t = _gen_thread(eid, tid)
    if t["status"] not in ("error", "ready"):
        raise HTTPException(409, "this chat is being prepared right now")
    if t["status"] == "ready" and db().one("SELECT COUNT(*) AS n FROM gen_messages WHERE thread_id=? AND role='user'", (tid,))["n"] > 1:
        raise HTTPException(409, "this chat already has your messages: start a new chat instead")
    db().update("gen_threads", tid, status="frames", error=None, updated=now())
    import threading
    threading.Thread(target=_gen_prepare, args=(eid, tid), daemon=True).start()
    return _gen_full(eid, tid)


@app.get("/api/episodes/{eid}/gen/threads/{tid}")
def gen_thread(eid: int, tid: int):
    return _gen_full(eid, tid)


@app.delete("/api/episodes/{eid}/gen/threads/{tid}")
def gen_delete_thread(eid: int, tid: int):
    t = _gen_thread(eid, tid)
    db().ex("DELETE FROM gen_threads WHERE id=?", (tid,))
    shutil.rmtree(t["_dir"], ignore_errors=True)       # its frames and uploads; generated clips stay in the bin
    return {"ok": True}


@app.put("/api/episodes/{eid}/gen/threads/{tid}/prompt")
def gen_set_prompt(eid: int, tid: int, body: dict = Body(...)):
    _gen_thread(eid, tid)
    db().update("gen_threads", tid, prompt=(body.get("prompt") or "").strip(), updated=now())
    return _gen_full(eid, tid)


@app.post("/api/episodes/{eid}/gen/threads/{tid}/messages")
async def gen_message(eid: int, tid: int, text: str = Form(""), files: list[UploadFile] = File(default=[])):
    """The editor's message (+ images) -> Claude's answer with the whole chat as context. A ```prompt block in the
    answer becomes the clip's prompt."""
    t = _gen_thread(eid, tid); d = Path(t["_dir"]) / "uploads"; d.mkdir(parents=True, exist_ok=True)
    imgs = []
    for f in files or []:
        ext = Path(f.filename or "").suffix.lower()
        if ext not in (".jpg", ".jpeg", ".png", ".webp"):
            raise HTTPException(400, f"{f.filename}: only jpg / png / webp images")
        name = f"u{int(time.time() * 1000)}_{len(imgs)}{ext}"
        (d / name).write_bytes(await f.read()); imgs.append(f"uploads/{name}")
    if not (text or "").strip() and not imgs:
        raise HTTPException(400, "write a message or attach an image")
    db().insert("gen_messages", thread_id=tid, role="user", text=(text or "").strip(), images=imgs, created=now())
    msgs = db().q("SELECT * FROM gen_messages WHERE thread_id=? ORDER BY id", (tid,))
    try:
        reply, prompt = await asyncio.to_thread(gen.chat_reply, t, msgs)
    except Exception as ex:
        db().insert("gen_messages", thread_id=tid, role="error", text=str(ex)[:400], images=[], created=now())
        return _gen_full(eid, tid)
    db().insert("gen_messages", thread_id=tid, role="assistant", text=reply, images=[], created=now())
    if prompt:
        db().update("gen_threads", tid, prompt=prompt, updated=now())
    return _gen_full(eid, tid)


@app.post("/api/episodes/{eid}/gen/threads/{tid}/generate")
def gen_generate(eid: int, tid: int, body: dict = Body(...)):
    """{model, prompt?, use_end, images: [uploaded image to start from]} -> a video job on fal.ai."""
    t = _gen_thread(eid, tid)
    ms = [m["id"] for m in gen.available_models()]
    if not ms:
        raise HTTPException(409, "no video model: the AI key has no Veo model (VPN on?) and no fal.ai key is saved")
    if not t.get("frames"):
        raise HTTPException(409, "the clip's frames are not ready yet")
    prompt = (body.get("prompt") or t.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(400, "the prompt is empty")
    model = (body.get("model") or ms[0]).strip()
    if model not in ms:
        raise HTTPException(400, f"{model} is not available (available: {', '.join(ms)})")
    mode = body.get("mode") or None
    if mode not in (None, "frames", "shots", "refs"):
        raise HTTPException(400, "mode is frames, shots or refs")
    refs = [r for r in (body.get("refs") or []) if isinstance(r, str) and ".." not in r and r.startswith(("frames/", "uploads/"))][:3]
    if (mode == "refs" or refs) and not gen.model_info(model).get("refs"):
        raise HTTPException(400, f"{model} cannot take reference images: choose Veo 3.1")
    jid = db().insert("gen_jobs", thread_id=tid, model=model, prompt=prompt, status="starting", created=now(),
                      params={"use_start": True, "use_end": bool(body.get("use_end", True)), "images": body.get("images") or [],
                              "mode": mode, "refs": refs})
    db().update("gen_threads", tid, prompt=prompt, updated=now())
    e = _get("episodes", eid)
    gen.start_job(db(), jid, e["work_dir"], video=_clip_video(eid, e["work_dir"], t["clip"]))
    return _gen_full(eid, tid)


@app.get("/api/episodes/{eid}/gen/threads/{tid}/file/{path:path}")
def gen_file(eid: int, tid: int, path: str):
    base = Path(_gen_thread(eid, tid)["_dir"]).resolve(); p = (base / path).resolve()
    if base not in p.parents or not p.is_file():
        raise HTTPException(404, "no such file")
    return FileResponse(p, headers={"Cache-Control": "private, max-age=3600"})


_proxy_local = threading.Lock()
_THUMB_MISS = {"Cache-Control": "no-store"}
_proxy_checked = {}
_proxy_forced = set()


def _frames_from(eid):
    """A local file to cut thumbnails from. Never a signed URL: ffmpeg on HTTP hung the website
    (TAB EP22 filmstrip). Pull the 540p copy from R2 once if it is not on this box. A truncated
    leftover that is smaller than the R2 object is replaced so later clips get frames again."""
    e = _get("episodes", eid)
    show = _get("shows", e["show_id"])
    work = e["work_dir"]
    now = time.time()
    cached = _proxy_checked.get(work)
    if cached and now - cached[0] < 60 and cached[1] and Path(cached[1]).exists():
        return e, cached[1]
    with _proxy_local:
        local = tlm.proxy_path(work)
        size0 = local.stat().st_size if local else 0
        p = storage.ensure_local(show, e, tlm.PROXY) if storage.configured() else local
        if p and Path(p).exists() and Path(p).stat().st_size != size0:
            tlm.clear_thumb_fails(work)
            Path(work, "proxy_ok.json").unlink(missing_ok=True)
        src = str(p) if p and Path(p).exists() else None
        if not src:
            a = db().one("SELECT * FROM assets WHERE episode_id=? AND kind='src_video' AND role='input'", (eid,))
            if a and Path(a["path"]).exists():
                src = a["path"]
        _proxy_checked[work] = (now, src)
        return e, src


@app.get("/api/episodes/{eid}/thumb")
def thumb(eid: int, ms: float, h: int = 120):
    e, src = _frames_from(eid)
    if not src:
        raise HTTPException(404, "no source video", headers=_THUMB_MISS)
    work = e["work_dir"]
    try:
        if shutil.disk_usage(work).free < 2 * 10**9:
            storage.drop_render_scratch(work)
            storage.drop_render_scratch_tree(Path(work).parent)
    except OSError:
        pass
    h = max(60, min(h, 360))
    try:
        p = tlm.thumb(work, str(src), ms, h, wait=False)
    except tlm.ThumbBusy:
        raise HTTPException(429, "busy", headers={**_THUMB_MISS, "Retry-After": "1"})
    except OSError as ex:
        if ex.errno != 28:
            raise
        # TAB EP52/53: segs_groups filled the 50 GB disk, so writing a jpg 500'd and the timeline went blank.
        storage.drop_render_scratch(work)
        storage.drop_render_scratch_tree(Path(work).parent)
        try:
            p = tlm.thumb(work, str(src), ms, h, wait=False)
        except tlm.ThumbBusy:
            raise HTTPException(429, "busy", headers={**_THUMB_MISS, "Retry-After": "1"})
    if not p and storage.configured():
        # TAB EP22: local 540p copy could not cut this frame; pull the R2 file once and try again.
        with _proxy_local:
            if work not in _proxy_forced:
                _proxy_forced.add(work)
                local = Path(work) / tlm.PROXY
                local.unlink(missing_ok=True)
                tlm.clear_thumb_fails(work)
                Path(work, "proxy_ok.json").unlink(missing_ok=True)
                show = _get("shows", e["show_id"])
                got = storage.ensure_local(show, e, tlm.PROXY)
                _proxy_checked[work] = (time.time(), str(got) if got else None)
                src = str(got) if got and Path(got).exists() else src
            elif _proxy_checked.get(work) and _proxy_checked[work][1]:
                src = _proxy_checked[work][1]
            try:
                p = tlm.thumb(work, str(src), ms, h, wait=False)
            except tlm.ThumbBusy:
                raise HTTPException(429, "busy", headers={**_THUMB_MISS, "Retry-After": "1"})
    if not p:
        raise HTTPException(404, "no frame", headers=_THUMB_MISS)
    return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/episodes/{eid}/waveform")
def wave(eid: int):
    e = _get("episodes", eid)
    show = _get("shows", e["show_id"])
    cache = f"waveform_{50}.json"
    a = db().one("SELECT path FROM assets WHERE episode_id=? AND kind='dub_audio' AND role='input'", (eid,))
    if a and Path(a["path"]).exists():
        res = tlm.waveform(e["work_dir"], a["path"])
        storage.mirror(show, e, cache)              # tiny; saves the deployed box re-reading the audio
        return res
    got = storage.ensure_local(show, e, cache)      # measured once, then it travels with the episode
    if got:
        return json.loads(got.read_text())
    p = storage.ensure_local(show, e, tlm.DUB_PREVIEW)
    if not p:
        raise HTTPException(404, "no dub audio")
    res = tlm.waveform(e["work_dir"], str(p))
    storage.mirror(show, e, cache)
    return res


# ---------------- settings (milestone 7) ----------------
@app.get("/api/settings")
def get_settings(request: Request):
    return {"ai": stg.ai_settings(), "app": stg.app_settings(cfg), "health": stg.health(cfg, cfg.db_path),
            "supervised": os.environ.get("DUBSTUDIO_SUPERVISED") == "1",
            "storage": storage.public_settings(),
            "accounts": {"required": auth.required(), "ttl_seconds": auth.ttl(), "me": me(request),
                         "users": (db().one("SELECT COUNT(*) AS n FROM users") or {}).get("n", 0)}}


@app.put("/api/settings/ai")
def put_ai(body: dict = Body(...)):
    """{base, email, key, model, model_fast, remove_key}: an empty key keeps the one saved. Saved in app/.env."""
    try:
        return stg.write_ai({"AI_BASE": body.get("base"), "AI_EMAIL": body.get("email"), "AI_KEY": body.get("key"),
                             "AI_MODEL": body.get("model"), "AI_MODEL_FAST": body.get("model_fast"),
                             "FAL_KEY": body.get("fal_key")},
                            remove_key="FAL_KEY" if body.get("remove_fal_key") else bool(body.get("remove_key")))
    except ValueError as ex:
        raise HTTPException(400, str(ex))


@app.post("/api/settings/ai/test")
def test_ai():
    return stg.test_ai()


@app.put("/api/settings/storage")
def put_storage(body: dict = Body(...)):
    """{account_id, bucket, endpoint, key_id, secret, prefix, auto_upload, db_sync}: saved in app/.env.
    Empty key fields keep the keys that are already saved; the keys are never sent back."""
    from . import envfile
    vals = {"R2_ACCOUNT_ID": body.get("account_id"), "R2_BUCKET": body.get("bucket"),
            "R2_ENDPOINT": body.get("endpoint"), "R2_PREFIX": body.get("prefix")}
    for field, key in (("key_id", "R2_ACCESS_KEY_ID"), ("secret", "R2_SECRET_ACCESS_KEY")):
        if (body.get(field) or "").strip():
            vals[key] = body[field].strip()
    for field, key in (("auto_upload", "R2_AUTO_UPLOAD"), ("db_sync", "R2_DB_SYNC")):
        if field in body:
            vals[key] = "true" if body[field] else "false"
    vals = {k: v for k, v in vals.items() if v is not None}
    if any(re.search(r"\s", str(v)) for v in vals.values()):
        raise HTTPException(400, "no spaces allowed in the storage settings")
    envfile.write(vals, keep_empty=True)
    return storage.status()


@app.put("/api/settings/app")
def put_app(body: dict = Body(...)):
    """Paths and performance, saved in app/config.json; used after a restart."""
    try:
        saved = stg.write_app(body)
    except ValueError as ex:
        raise HTTPException(400, str(ex))
    return {"saved": saved, "restart_needed": True}


@app.post("/api/restart")
def restart():
    """Restart the server (only when the launcher watches it: it starts it again at once). Refused while a step runs."""
    if os.environ.get("DUBSTUDIO_SUPERVISED") != "1":
        raise HTTPException(409, "Dub Studio was not started with its launcher; stop it and start it again")
    if db().one("SELECT id FROM jobs WHERE status='running'"):
        raise HTTPException(409, "a step is running: wait for it, or cancel it first")
    import threading
    threading.Timer(0.5, lambda: os._exit(3)).start()
    return {"restarting": True}


# ---------------- cloud storage (Cloudflare R2) ----------------
@app.get("/api/storage/status")
def storage_status():
    """Is R2 set up, does the bucket answer, and when was the database copied up."""
    out = storage.status()
    try:
        out["database"] = storage.db_status()
    except Exception as ex:
        out["database"] = {"configured": True, "error": str(ex)[:200]}
    out["disk"] = storage.disk_report(cfg.library)
    return out


@app.post("/api/storage/clean")
def storage_clean():
    """Drop leftover output, pack tars, and parked local copies on this box. Keep the episode that is running."""
    busy = [r["episode_id"] for r in db().q("SELECT DISTINCT episode_id FROM jobs WHERE status='running'")]
    notes = []
    daily = storage.maybe_daily_cleanup(db(), cfg.library, keep_episode_ids=busy, force=True,
                                        log=lambda m: notes.append(str(m)))
    parked = storage.free_parked_media(db(), keep_episode_ids=busy, log=lambda m: notes.append(str(m)))
    purged = storage.purge_idle_work(db(), cfg.library, keep_episode_ids=busy,
                                     log=lambda m: notes.append(str(m)))
    disk = storage.disk_report(cfg.library)
    return {
        "ok": True,
        "keep": sorted(set(busy)),
        "daily": daily or {},
        "parked": parked or {},
        "purged": purged or {},
        "disk": disk,
        "notes": notes[:20],
    }


@app.get("/api/episodes/{eid}/uploads")
def list_uploads(eid: int):
    """What of this episode is in the cloud, and what is on its way up."""
    ep = _get("episodes", eid); show = _get("shows", ep["show_id"])
    if storage.configured():
        files = deliver.deliverables(show, ep, None)
        storage.record_existing_cloud_files(db(), show, ep, files)
    made = {f["name"]: f for f in files if f.get("cloud_time")} if storage.configured() else {}
    return {"configured": storage.configured(), "auto": storage.settings()["auto_upload"],
            "prefix": storage.episode_prefix(show, ep) if storage.configured() else None,
            "uploads": [dict(u, **({"made": f["cloud_time"], "size": f.get("cloud_size") or u["size"]} if (f := made.get(u["name"])) else {}))
                        for u in storage.uploads_of(db(), eid)]}


@app.post("/api/episodes/{eid}/uploads")
def start_uploads(request: Request, eid: int, body: dict = Body(None)):
    """Send this episode's finished files to R2 (all of them, or {"kinds": ["clean", "qc"]})."""
    if not storage.configured():
        raise HTTPException(409, "R2 storage is not set up (Settings -> Cloud storage)")
    ep = _get("episodes", eid); show = _get("shows", ep["show_id"])
    files = deliver.deliverables(show, ep, None)             # what is on disk now (no pipeline context needed)
    kinds = (body or {}).get("kinds")
    if kinds:
        files = [f for f in files if f["kind"] in kinds]
    rows = storage.queue_uploads(db(), show, ep, files, user_id=me(request).get("id"))
    if not rows:
        raise HTTPException(409, "there is nothing to send up yet: render the episode first")
    return {"queued": rows}


@app.post("/api/uploads/{uid}/retry")
def retry_upload(uid: int):
    _get("uploads", uid)
    storage.retry_upload(db(), uid)
    storage.start_worker(db())
    return _get("uploads", uid)


@app.get("/api/uploads/{uid}/link")
def upload_link(uid: int, seconds: int = 3600):
    """A download link straight from R2 (it works for a while without any key)."""
    row = _get("uploads", uid)
    if row["status"] != "done":
        raise HTTPException(409, "this file is not in the cloud yet")
    return {"url": storage.presign(row["key"], seconds=seconds, download_name=row["name"]),
            "expires": now() + seconds, "name": row["name"]}


@app.delete("/api/uploads/{uid}")
def delete_upload(uid: int, remove_file: bool = False):
    """Forget an upload; `remove_file=true` also deletes the object in R2."""
    row = _get("uploads", uid)
    if remove_file and row["status"] == "done":
        try:
            storage.delete(row["key"])
        except Exception as ex:
            raise HTTPException(502, str(ex)[:200])
    db().ex("DELETE FROM uploads WHERE id=?", (uid,))
    return {"deleted": uid}


@app.get("/api/storage/objects")
def storage_objects(request: Request, prefix: str = "", limit: int = 200):
    if not auth.is_admin(me(request)):
        raise HTTPException(403, "only the owner's account can list the bucket")
    try:
        return storage.listing(prefix, limit)
    except Exception as ex:
        raise HTTPException(502, str(ex)[:200])


@app.post("/api/storage/db/push")
def storage_db_push():
    """Copy the database up to R2 now (it also happens at startup, after the daily backup)."""
    try:
        return storage.push_db(db().conn, cfg.library)
    except Exception as ex:
        raise HTTPException(502, str(ex)[:300])


@app.post("/api/storage/db/pull")
def storage_db_pull():
    """Bring the copy in R2 down to <library>/restored/ (never over the live database)."""
    try:
        return storage.pull_db(cfg.library)
    except Exception as ex:
        raise HTTPException(502, str(ex)[:300])


# ---------------- files (pick inputs) ----------------
@app.get("/api/fs")
def list_dir(path: str = "~"):
    p = Path(path).expanduser()
    if not p.is_dir():
        raise HTTPException(404, "not a folder")
    items = []
    for c in sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
        if c.name.startswith("."):
            continue
        items.append({"name": c.name, "path": str(c), "dir": c.is_dir(), "size": c.stat().st_size if c.is_file() else None})
    return {"path": str(p), "parent": str(p.parent), "items": items[:2000]}


@app.post("/api/reveal")
def reveal(body: dict = Body(...)):
    """Show a file or folder in Finder (Mac)."""
    p = Path(body.get("path") or "").expanduser()
    if not p.exists():
        raise HTTPException(404, "not found")
    import subprocess, sys
    if sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(p)] if p.is_file() else ["open", str(p)])
    return {"ok": True}


# ---------------- live events ----------------
def _episode_owner(eid):
    row = db().one("SELECT s.owner_id AS owner_id FROM episodes e JOIN shows s ON s.id=e.show_id WHERE e.id=?", (eid,))
    return row.get("owner_id") if row else None


@app.websocket("/api/ws")
async def ws(sock: WebSocket):
    """Live progress. Sign-in is needed here too, and an account only hears about its own episodes."""
    user = None
    if auth.required():
        user = auth.public(auth.user_of_token(db(), sock.cookies.get(auth.COOKIE)))
        if not user:
            await sock.close(code=1008)                       # policy violation: not signed in
            return
    else:
        user = local_user()
    await sock.accept()
    loop = asyncio.get_running_loop(); q = bus.subscribe(loop)
    admin = auth.is_admin(user)
    try:
        while True:
            ev = await q.get()
            eid = ev.get("episode_id")
            if not admin and eid and _episode_owner(eid) != user.get("id"):
                continue
            await sock.send_text(json.dumps(ev, default=str))
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        bus.unsubscribe(loop, q)


# ---------------- the UI ----------------
DIST = ROOT / "frontend" / "dist"
if DIST.exists():
    app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="assets")

    @app.api_route("/{full:path}", methods=["GET", "HEAD"])
    def spa(full: str):
        if full.startswith("api/"):
            raise HTTPException(404, "not found")
        f = DIST / full
        if full and f.is_file():
            return FileResponse(f)
        return FileResponse(DIST / "index.html", headers={"Cache-Control": "no-cache"})   # a rebuilt UI shows at once
