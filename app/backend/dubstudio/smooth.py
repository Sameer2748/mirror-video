"""Smoothed slow clips: made once on the rented GPU, kept with the episode, used by the editor AND by every render.

On for every show (owner, 2026-12-23) unless its profile has `smooth_slow` false. A clip slower than 0.8x (pipeline_tools/smoothslow.py says which) gets
in-between frames at the same length and speed. Its file is named by exactly what it shows (source video, source window,
frame count), so an edited clip simply has no file and plays as before until the next render makes one, and an undo finds
the old file again. Files live under the episode's `input/smooth/`: Process again does not remove them.

Nothing here may stop an episode: every failure leaves the clip as it renders today.
"""
import hashlib, importlib.util, io, json, tarfile, threading, time
from pathlib import Path

from . import cloud, envfile, storage, timeline

KIND = "smooth"
RIFE = "rife-4.25.tar.gz"                 # model/ + train_log/ (MIT), uploaded once to <prefix>/shared/
JOB, INDEX = "job.json", "index.json"
JOB_MAX_S, TRIES = 30 * 60, 2
WAIT_S = 480                              # how long a render waits for clips the GPU is still making
_lock = threading.Lock()
_asked = {}                               # GPU job id -> (when, its state)
_listed = {}                              # episode id -> (when, {key})
_sizes = {}                               # R2 key of a source video -> (when, bytes)
_mod = None


def tool():
    global _mod
    if _mod is None:
        p = Path(__file__).resolve().parents[1] / "pipeline_tools" / "smoothslow.py"
        spec = importlib.util.spec_from_file_location("smoothslow", p)
        _mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(_mod)
    return _mod


def on(show):
    return bool(show) and (show.get("profile") or {}).get("smooth_slow", True) is not False and storage.configured()


def _json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _key(show, ep, name):
    return storage.input_key(show, ep, KIND, name)


def _get_json(key):
    try:
        return json.loads(storage.get_bytes(key)) if storage.head(key) else {}
    except Exception:
        return {}


def source(db, ep):
    """(R2 key, bytes) of the episode's source video, or (None, 0)."""
    a = db.one("SELECT * FROM assets WHERE episode_id=? AND kind='src_video' AND role='input'", (ep["id"],))
    if not a:
        return None, 0
    k = a.get("r2_key")
    if not k:
        return None, 0
    hit = _sizes.get(k)
    if not hit or time.time() - hit[0] > 300:
        hit = _sizes[k] = (time.time(), int((storage.head(k) or {}).get("size") or 0))
    return (k, hit[1]) if hit[1] else (None, 0)


def takes(manifest):
    """[[segment index, ...]]: the pieces that play on as ONE clip. The pipeline's list holds a clip in several pieces
    and the editor shows them joined (timeline.merge_render_takes), so the rules count the joined clip in both places.
    A list the editor wrote is already what its user sees."""
    segs = manifest["segments"]; out = []
    for i, s in enumerate(segs):
        c = dict(s, t0=s.get("it_start_ms") or 0, t1=s["it_end_ms"], s0=s["us_start_ms"], s1=s["us_end_ms"], media=s.get("video"))
        if out and not manifest.get("dub_studio") and timeline.same_picture_take(out[-1][1], c):
            out[-1][0].append(i); out[-1][1].update(t1=c["t1"], s1=c["s1"])
        else:
            out.append(([i], c))
    return [ix for ix, _ in out]


def plan(work, manifest, src_bytes):
    """-> [{i, t0, t1, s0, s1, speed, seconds, why, key, nf}] for every clip under 0.8x in this edit list (a clip in
    several pieces: one entry per piece, each with its own file)."""
    t = tool(); w = Path(work)
    fps = int(_json(w / "config.json", {}).get("out_fps") or 25)
    rows = _json(w / "rows.json", [])
    rows = rows if isinstance(rows, list) else rows.get("rows") or []
    segs, out = manifest["segments"], []
    for ix in takes(manifest):
        whole = dict(segs[ix[0]], it_end_ms=segs[ix[-1]]["it_end_ms"], us_end_ms=segs[ix[-1]]["us_end_ms"],
                     note=" ".join(str(segs[i].get("note") or "") for i in ix))
        for _i, speed, secs, why in t.choose([whole], rows, fps):
            for i in ix:
                s = segs[i]; nf = t.frames_of(s, fps)
                small = (s["us_end_ms"] - s["us_start_ms"]) / 1000 * fps < t.MIN_FRAMES
                out.append(dict(i=i, t0=s.get("it_start_ms") or 0, t1=s["it_end_ms"], s0=s["us_start_ms"], s1=s["us_end_ms"],
                                speed=speed, seconds=secs, why=why or ("too few source frames" if small else None), nf=nf,
                                fps=fps, key=t.key(s, nf, fps, src_bytes), old=t.key(s, nf, fps, src_bytes, "v1")))
    return out


def _pieces(p, others, file, tol=25.0):
    """The finished files that together show exactly this clip: the first render made it in pieces, the editor has it as
    one. [] when they do not cover it (it was edited, or a piece is missing)."""
    sp = (p["s1"] - p["s0"]) / max(p["t1"] - p["t0"], 1); got = []; at = p["t0"]
    for q in sorted(others, key=lambda q: q["t0"]):
        if q["t0"] < p["t0"] - 1 or q["t1"] > p["t1"] + 1 or q["why"] and q["why"] != "too few source frames":
            continue
        if abs(q["t0"] - at) > 1 or any(abs(p["s0"] + (q[a] - p["t0"]) * sp - q[b]) > tol for a, b in (("t0", "s0"), ("t1", "s1"))):
            return []
        if not q["why"]:
            if not file(q):
                return []
            got.append(q)
        at = q["t1"]
    return got if got and abs(at - p["t1"]) <= 1 else []


def made(show, ep, fresh=False):
    """Keys of the smoothed clips this episode has."""
    hit = _listed.get(ep["id"])
    if hit and not fresh and time.time() - hit[0] < 10:
        return hit[1]
    pre = _key(show, ep, "x")[:-1]; bucket_pre = storage.settings()["prefix"]
    got = storage.listing(pre[len(bucket_pre):].lstrip("/") if bucket_pre else pre, limit=1000)
    keys = {Path(o["key"]).stem for o in got.get("objects") or [] if o["key"].endswith(".mp4") and o["size"] > 1000}
    _listed[ep["id"]] = (time.time(), keys)
    return keys


def _running(state):
    """The GPU jobs of this episode that still run. RunPod is asked at most every 10 s."""
    out = []
    for job in state.get("jobs") or []:
        if time.time() - float(job.get("at") or 0) > JOB_MAX_S:
            continue
        hit = _asked.get(job["id"])
        if not hit or time.time() - hit[0] > 10:
            try:
                st = cloud.status(job["id"], kind="gpu").get("status")
            except Exception:
                st = "IN_PROGRESS"                           # cannot ask: do not pay twice
            hit = _asked[job["id"]] = (time.time(), st)
        if hit[1] in ("IN_QUEUE", "IN_PROGRESS"):
            out.append(job)
    return out


def _busy(state):
    return {k for job in _running(state) for k in job.get("keys") or []}


def spans(db, show, ep, manifest):
    """For the editor: what a render of this edit list would smooth. state: ready | making | at render | skipped."""
    if not on(show):
        return []
    try:
        _k, size = source(db, ep)
        if not size:
            return []
        todo = plan(ep["work_dir"], manifest, size)
        have = made(show, ep) if todo else set()
        def file(p):                                         # the first version's file until a render makes the better one
            return p["key"] if p["key"] in have else p["old"] if p["old"] in have else None
        busy = _busy(_get_json(_key(show, ep, JOB))) if any(not p["why"] and not file(p) for p in todo) else set()
        out = []
        first = None
        for p in todo:
            if not p["why"] and not file(p):
                if first is None:
                    first = plan(ep["work_dir"], timeline.pipeline_manifest(ep["work_dir"]) or dict(segments=[]), size)
                got = _pieces(p, first, file)
                for q in got:
                    out.append(dict(t0=q["t0"], t1=q["t1"], s0=q["s0"], s1=q["s1"], speed=q["speed"], state="ready", why=None,
                                    url=storage.presign(_key(show, ep, file(q) + ".mp4"), 6 * 3600)))
                if got:
                    continue
            st = "skipped" if p["why"] else "ready" if file(p) else "making" if p["key"] in busy else "at render"
            out.append(dict(t0=p["t0"], t1=p["t1"], s0=p["s0"], s1=p["s1"], speed=p["speed"], state=st, why=p["why"],
                            url=storage.presign(_key(show, ep, file(p) + ".mp4"), 6 * 3600) if st == "ready" else None))
        return out
    except Exception as ex:
        print("smooth: the editor shows the clips without it:", ex)
        return []


def _shared(name, make):
    key = storage._key("shared", name)
    if not storage.head(key):
        data = make()
        if data is None:
            return None
        storage.put_bytes(key, data)
    return storage.presign(key, cloud.SIGN_S)


def start(db, show, ep, manifest=None, log=print):
    """Send the clips that have no file yet to the GPU, and write the index the render reads. Safe to call again and
    again: finished clips are never remade, and clips a running job is making are not sent twice. -> counts or None"""
    if not on(show):
        return None
    try:
        with _lock:
            return _start(db, show, ep, manifest, log)
    except Exception as ex:
        log(f"smooth: slow clips stay as they are ({str(ex)[:200]})")
        return None


def _start(db, show, ep, manifest, log):
    manifest = manifest or _json(Path(ep["work_dir"]) / "manifest_groups.json", None)
    src_key, size = source(db, ep)
    if not manifest or not size:
        return None
    want = {p["key"]: p for p in plan(ep["work_dir"], manifest, size) if not p["why"]}
    have = made(show, ep, fresh=True)
    state = _get_json(_key(show, ep, JOB)); tries = state.get("tries") or {}
    running = _running(state); busy = {k for job in running for k in job.get("keys") or []}
    todo = sorted((k for k in want if k not in have and k not in busy and int(tries.get(k) or 0) < TRIES),
                  key=lambda k: want[k]["nf"])                   # the long ones last: they need the most memory
    if todo and cloud.available("gpu"):
        rife = _shared(RIFE, lambda: None)
        code = (Path(__file__).resolve().parents[1] / "pipeline_tools" / "smoothslow.py").read_bytes()
        if rife:
            script = _shared(f"smoothslow-{hashlib.md5(code).hexdigest()[:10]}.py", lambda: code)
            clips = [dict(key=k, t0=want[k]["s0"] / 1000, t1=want[k]["s1"] / 1000, nf=want[k]["nf"], fps=want[k]["fps"],
                          put=storage.presign(_key(show, ep, k + ".mp4"), cloud.SIGN_S, method="PUT")) for k in todo]
            jk = _key(show, ep, f"todo-{hashlib.md5(''.join(todo).encode()).hexdigest()[:10]}.json")   # its own: a queued job reads its list late
            storage.put_bytes(jk, json.dumps(dict(clips=clips)).encode(), "application/json")
            jid = cloud.submit({"step": "command", "name": "smooth", "outputs": {},
                                "cmd": ["{FPY}", "{F1}", "--job", "{F2}", "--rife", "{F3}", "--video", "{F0}"],
                                "files": {"{F0}": storage.presign(src_key, cloud.SIGN_S), "{F1}": script,
                                          "{F2}": storage.presign(jk, cloud.SIGN_S), "{F3}": rife},
                                "names": {"{F0}": "source" + Path(src_key).suffix, "{F1}": "smoothslow.py",
                                          "{F2}": "todo.json", "{F3}": RIFE}}, kind="gpu")
            for k in todo:
                tries[k] = int(tries.get(k) or 0) + 1
            state = dict(jobs=running + [dict(id=jid, at=time.time(), keys=todo)], tries=tries)
            storage.put_bytes(_key(show, ep, JOB), json.dumps(state).encode(), "application/json")
            busy |= set(todo)
            log(f"smooth: {len(todo)} slow clips sent to the GPU (job {jid})")
        else:
            log("smooth: the RIFE model is not in the cloud yet; slow clips stay as they are")
    coming = [k for k in want if k in have or k in busy]
    index = dict(at=time.time(), known=sorted(want), clips={k: storage.presign(_key(show, ep, k + ".mp4"), cloud.SIGN_S) for k in coming})
    storage.put_bytes(_key(show, ep, INDEX), json.dumps(index).encode(), "application/json")
    return dict(wanted=len(want), ready=len(set(want) & have), sent=len([k for k in todo if k in busy]))


def render_args(db, show, ep, final=True, log=print):
    """What the render command gets extra: where to read which clips are smoothed. Empty when it is off.
    final: the edit list on this disk is the one this render plays (the review stop is passed)."""
    if not on(show):
        return []
    if final:
        start(db, show, ep, log=log)
    return ["--smooth-index", storage.presign(_key(show, ep, INDEX), cloud.SIGN_S), "--smooth-wait", str(WAIT_S)]


def pack_model(folder):
    """model/ and train_log/ of a RIFE 4.25 folder as the tar the GPU job unpacks (done once, by hand)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", dereference=True) as t:
        for sub in ("model", "train_log"):
            for p in sorted((Path(folder) / sub).rglob("*")):
                if p.is_file() and p.suffix in (".py", ".pkl"):
                    t.add(p, arcname=str(p.relative_to(folder)))
    return buf.getvalue()
