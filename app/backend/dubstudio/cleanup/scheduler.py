"""Run the cleanup queue across as many subtitle-platform L40S boxes as the cap allows.

Every fact the queue needs lives in the database or on the pod, never only in this process:
  cleanup_episodes.job   {pod_id, pod_name, job_id, base, remote, attempt, started, ...} as JSON
  R2 {base}/status.json  the pod's own progress, written by pod_job.py
  the pod                pgrep pod_job.py: is a job running there right now
So a deploy, a restart or a second website instance never loses or doubles a running job. Only the
instance holding the cleanup advisory lock schedules (a deploy runs two instances for a while).

States: QUEUED -> ASSIGNED (sending the job) -> RUNNING (on the pod) -> DONE | REVIEW (cleaned, some
frames flagged) | NEEDS_REVIEW (masks need a person; nothing cleaned yet) | FAILED. A failed attempt
goes back to QUEUED once.
"""
from __future__ import annotations

import json
import threading
import time

from ..db import now
from . import elastic, gpu_pod, orchestrate, podjob

LOCK = 0x636c6e70          # "clnp": not the Dub Studio scheduler's lock
LEAD_CHECK_S = 10
STALE_S = 20 * 60          # no status from a running job this long: ask the pod whether it still runs
ASSIGN_STALE_S = 10 * 60   # ASSIGNED this long with no job started: the sender died, queue it again
MAX_ATTEMPTS = 2
ACTIVE_STATES = ("ASSIGNED", "RUNNING")
KEEP_ON_RETRY = ("attempt", "masks_key", "overrides_key", "run")   # a retry keeps the reviewer's mask decisions

_lock = threading.Lock()
_idle_since = {}           # pod_id -> unix time it last had no job (only for the stop grace)
_bootstrapping = set()
_bad_pods = {}             # pod id -> (when, why): not used and not switched on again for BAD_POD_S
_no_address_since = {}     # pod id -> when it was first seen running without an address
BAD_POD_S = 6 * 3600
STUCK_START_S = 10 * 60
_launching = set()         # episode ids whose job is being sent right now (this process)
_scaling = threading.Event()
_thread = None
_stop = threading.Event()
_lead = {"conn": None, "checked": 0.0}


def _setting(db, key, default=""):
    row = db.one("SELECT value FROM cleanup_settings WHERE key=?", (key,))
    return (row or {}).get("value") if row else default


def _job(ep):
    raw = ep.get("job")
    if isinstance(raw, dict):
        return dict(raw)
    try:
        return json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}


def _save(db, ep_id, *, job=None, **cols):
    if job is not None:
        cols["job"] = json.dumps(job)
    db.update("cleanup_episodes", ep_id, updated=now(), **cols)


def is_leader(db):
    """True while this process holds the cleanup lock. SQLite (one process) always leads."""
    url = getattr(db, "url", None)
    if not url:
        return True
    conn = _lead["conn"]
    if conn is not None:
        if time.time() - _lead["checked"] < LEAD_CHECK_S:
            return True
        try:
            conn.execute("SELECT 1")
            _lead["checked"] = time.time()
            return True
        except Exception:
            _lead["conn"] = None
    try:
        import psycopg
        c = psycopg.connect(url, autocommit=True, connect_timeout=10)
        got = c.execute("SELECT pg_try_advisory_lock(%s)", (LOCK,)).fetchone()[0]
    except Exception:
        return False
    if not got:
        c.close()
        return False
    _lead.update(conn=c, checked=time.time())
    print("this instance runs the cleanup queue", flush=True)
    return True


def recover_assigned(db, *, now_ts=None):
    """ASSIGNED with nobody sending it (the sender's process is gone): back on the queue.

    RUNNING is never reset here: its job runs on the pod and is read back from R2."""
    t = now_ts or time.time()
    n = 0
    for e in db.q("SELECT * FROM cleanup_episodes WHERE state='ASSIGNED'"):
        if e["id"] in _launching:
            continue
        if t - float(_job(e).get("assigned") or e.get("updated") or 0) < ASSIGN_STALE_S:
            continue
        _save(db, e["id"], state="QUEUED", message="the job was never started on the pod; queued again")
        n += 1
    return n


def _counts(db):
    q = int((db.one("SELECT COUNT(*) AS n FROM cleanup_episodes WHERE state='QUEUED'") or {}).get("n") or 0)
    return q, _busy_pods(db)


def _busy_pods(db):
    rows = db.q("SELECT job FROM cleanup_episodes WHERE state IN ('ASSIGNED','RUNNING')")
    return {_job(r).get("pod_id") for r in rows} - {None, ""}


def _max_slots(db):
    try:
        return max(0, int(_setting(db, "max_gpu_slots") or elastic.DEFAULT_MAX_SLOTS))
    except (TypeError, ValueError):
        return elastic.DEFAULT_MAX_SLOTS


def _grace(db):
    try:
        return max(0, int(_setting(db, "idle_grace_s") or elastic.DEFAULT_IDLE_GRACE_S))
    except (TypeError, ValueError):
        return elastic.DEFAULT_IDLE_GRACE_S


def _target(pod):
    ports = pod.get("ports") or []
    if not ports:
        return None
    c = gpu_pod.config()
    return {
        "enabled": True, "name": pod["name"],
        "host": ports[0].get("ip") or ports[0].get("host"), "port": int(ports[0].get("port") or 22),
        "user": "root", "key": c["key"], "workdir": c["workdir"],
    }


def snapshot(db=None):
    q, busy = 0, set()
    slots, grace = elastic.DEFAULT_MAX_SLOTS, elastic.DEFAULT_IDLE_GRACE_S
    if db is not None:
        q, busy = _counts(db)
        slots, grace = _max_slots(db), _grace(db)
    return {
        "queued": q, "in_flight": len(busy), "want": elastic.want_pods(q, len(busy), slots),
        "max_gpu_slots": slots, "idle_grace_s": grace, "busy": sorted(busy), "keep": elastic.KEEP,
    }


# ---------- reading jobs back ----------

def _flag_ranges(flags):
    out = []
    for f in sorted(flags or [], key=lambda f: f["frame"]):
        if out and f["frame"] <= out[-1]["end"] + 2 and f["reason"] == out[-1]["reason"]:
            out[-1]["end"] = f["frame"]
        else:
            out.append({"start": f["frame"], "end": f["frame"], "reason": f["reason"]})
    return out


def _read_json(key):
    from .. import storage
    import urllib.request
    try:
        with urllib.request.urlopen(storage.presign(key, 300), timeout=60) as r:
            return json.loads(r.read())
    except Exception:
        return None


def fail_attempt(db, ep, job, why):
    """One failed try. Retry once from scratch, then FAILED with the reason."""
    if int(job.get("attempt") or 1) < MAX_ATTEMPTS:
        _save(db, ep["id"], state="QUEUED", job={k: v for k, v in job.items() if k in KEEP_ON_RETRY},
              message=f"retrying after: {why}"[:300], reason=why[:500])
        return "QUEUED"
    _save(db, ep["id"], state="FAILED", job=job, message=why[:300], reason=why[:500])
    return "FAILED"


def finish(db, ep, job, status, *, read_json=None):
    """A job reached a final state on the pod: record it. -> new state"""
    read_json = read_json or _read_json
    base, st = job["base"], status.get("state")
    attempt = int(job.get("attempt") or 1)
    if st == "failed":
        return fail_attempt(db, ep, job, status.get("message") or "the pod job failed")
    if st == "needs_review":
        ranges = status.get("ranges") or []
        for rg in ranges:
            db.insert("cleanup_reviews", episode_id=ep["id"], cue_or_frame=f"{rg['start']}-{rg['end']}",
                      reason=f"mask: {rg.get('why') or 'needs a person'}", preview_uri=f"{base}/review.jpg",
                      mask_version=attempt, created=now())
        job["masks_key"] = f"{base}/masks.json"
        _save(db, ep["id"], state="NEEDS_REVIEW", job=job, progress=status.get("progress") or 0.3,
              mask_key=f"{base}/masks.json", message=status.get("message") or "masks need a person",
              reason=f"{len(ranges)} frame ranges need a person before cleaning")
        return "NEEDS_REVIEW"
    residual = status.get("residual") or {}
    flags = []
    if st == "residual_review":
        doc = read_json(f"{base}/residual.json") or {}
        flags = doc.get("flags") or []
        for rg in _flag_ranges(flags):
            db.insert("cleanup_reviews", episode_id=ep["id"], cue_or_frame=f"{rg['start']}-{rg['end']}",
                      reason=f"leftover: {rg['reason']}", preview_uri=f"{base}/residual.jpg",
                      mask_version=attempt, created=now())
    state = "REVIEW" if flags else "DONE"
    masks = status.get("masks") or {}
    statuses = masks.get("statuses") or {}
    _save(db, ep["id"], state=state, job=job, progress=1.0,
          cleaned_key=f"{base}/cleaned.mp4", geometry_key=f"{base}/geometry.json",
          qc_key=f"{base}/residual.json", mask_key=f"{base}/final_mask.mkv",
          frames_checked=residual.get("checked"), flags=len(flags),
          hits=sum(v for k, v in statuses.items() if not k.endswith("blank")),
          cue_count=masks.get("frames"),
          message=status.get("message") or "cleaned",
          reason=(f"{len(flags)} frames flagged by the leftover check" if flags else None))
    return state


def poll(db, pods, *, read_status=podjob.read_status, alive=None, now_ts=None):
    """Bring every RUNNING episode up to date from its status.json; finish, retry or keep waiting."""
    t = now_ts or time.time()
    by_id = {p.get("id"): p for p in pods or []}
    out = {}
    for ep in db.q("SELECT * FROM cleanup_episodes WHERE state='RUNNING'"):
        job = _job(ep)
        if not job.get("base"):
            out[ep["id"]] = fail_attempt(db, ep, job, "running with no job record")
            continue
        s = read_status(job["base"]) or {}
        if s.get("state") in ("done", "residual_review", "needs_review", "failed"):
            out[ep["id"]] = finish(db, ep, job, s)
            continue
        last = float(s.get("updated") or job.get("started") or 0)
        if s.get("updated") and s.get("updated") != job.get("seen"):
            job["seen"] = s["updated"]
            _save(db, ep["id"], job=job, progress=s.get("progress") or ep.get("progress"),
                  message=(s.get("message") or s.get("stage") or "")[:300])
        if t - last < STALE_S:
            continue
        pod = by_id.get(job.get("pod_id"))
        if not pod or (pod.get("status") or "").upper() != "RUNNING":
            out[ep["id"]] = fail_attempt(db, ep, job, f"{job.get('pod_name')} stopped while cleaning")
            continue
        check = alive or _alive_on
        if not check(pod, job["remote"]):
            out[ep["id"]] = fail_attempt(db, ep, job, f"the job stopped on {job.get('pod_name')} without a result")
    return out


def _alive_on(pod, remote):
    tgt = _target(pod)
    if not tgt:
        return False
    gpu_pod.bind(tgt)
    try:
        return podjob.pod_alive(remote)
    except Exception:
        return True          # cannot ask now: wait for the next look, never drop a job on an SSH hiccup
    finally:
        gpu_pod.unbind()


def stop_job(pod, remote, *, stopper=None):
    """Stop one job on its pod. -> True when the pod reports no cleanup job left."""
    tgt = _target(pod)
    if not tgt:
        return False
    gpu_pod.bind(tgt)
    try:
        return bool((stopper or podjob.stop)(remote))
    except Exception as ex:
        print(f"cleanup cancel: could not stop {remote} on {pod.get('name')}: {str(ex)[:200]}", flush=True)
        return False
    finally:
        gpu_pod.unbind()


def cancel(db, ep, pods, *, stopper=None):
    """A person cancels one episode. A running job is stopped on its pod first. -> new state

    The pod is not stopped here: the next queue tick sees it idle and, once nothing is queued, stops it
    after the idle grace (keep-1 stays). A pod that still runs another job stays up."""
    state = ep["state"]
    if state not in ("QUEUED", "RETRY_WAIT", "ASSIGNED", "RUNNING", "NEEDS_REVIEW", "REVIEW"):
        return state
    job = _job(ep)
    freed = None
    if state == "RUNNING" and job.get("remote"):
        pod = next((p for p in pods or [] if p.get("id") == job.get("pod_id")), None)
        freed = stop_job(pod, job["remote"], stopper=stopper) if pod else False
    if state in ("NEEDS_REVIEW", "REVIEW"):
        db.ex("UPDATE cleanup_reviews SET decision='cancelled', decided=? WHERE episode_id=? AND decision IS NULL",
              (now(), ep["id"]))
    msg = "cancelled"
    if freed is False:
        msg = f"cancelled; {job.get('pod_name')} did not confirm the stop, the next check looks again"
        job["stop_pending"] = True
    _save(db, ep["id"], state="CANCELLED", job=job, reason=None, message=msg)
    return "CANCELLED"


def finish_pending_stops(db, pods, *, stopper=None):
    """Cancelled episodes whose pod did not confirm the stop: try again until the pod is free."""
    by_id = {p.get("id"): p for p in pods or []}
    for ep in db.q("SELECT * FROM cleanup_episodes WHERE state='CANCELLED'"):
        job = _job(ep)
        if not job.get("stop_pending"):
            continue
        pod = by_id.get(job.get("pod_id"))
        if pod and (pod.get("status") or "").upper() == "RUNNING" and not stop_job(pod, job["remote"], stopper=stopper):
            continue
        job.pop("stop_pending", None)
        _save(db, ep["id"], job=job, message="cancelled; the pod job is stopped")


def set_aside(pod, why):
    """Take a pod that cannot clean out of the pool for a while and switch it off (never keep-1)."""
    with _lock:
        _bad_pods[pod.get("id")] = (time.time(), why)
    if not pod.get("keep"):
        try:
            orchestrate.stop_pod(pod["id"], pod["name"])
        except orchestrate.OrchestrateError:
            pass


def usable_pods(pods, t):
    """The pods the plan may count, resume or use. One that got no address in STUCK_START_S is set aside."""
    stuck = []
    with _lock:
        for pid in [k for k, (at, _) in _bad_pods.items() if t - at > BAD_POD_S]:
            _bad_pods.pop(pid)
        for p in pods:
            if (p.get("status") or "").upper() != "RUNNING" or p.get("ports"):
                _no_address_since.pop(p.get("id"), None)
            elif t - _no_address_since.setdefault(p.get("id"), t) > STUCK_START_S:
                stuck.append(p)
    for p in stuck:
        _no_address_since.pop(p.get("id"), None)
        set_aside(p, "it never finished starting")
    return [p for p in pods if p.get("id") not in _bad_pods]


def _gpu_broken(pod):
    tgt = _target(pod)
    gpu_pod.bind(tgt)
    try:
        return podjob.gpu_broken()
    except Exception:
        return ""          # cannot ask now: the send itself will say
    finally:
        gpu_pod.unbind()


def _pod_free(pod):
    """The pod itself says no cleanup job is running there (the truth after a restart)."""
    tgt = _target(pod)
    if not tgt:
        return False
    gpu_pod.bind(tgt)
    try:
        return not podjob.job_running()
    except Exception:
        return False
    finally:
        gpu_pod.unbind()


# ---------- sending jobs ----------

def _source_key(db, ep):
    """R2 key of the source. Sheet links and uploads are copied to R2 once; the pod reads R2 only."""
    from .. import storage
    from urllib.parse import urlparse
    url = (ep.get("video_url") or "").strip()
    if url and not urlparse(url).scheme:
        return url
    import tempfile
    from pathlib import Path
    from . import api as capi
    with tempfile.TemporaryDirectory(prefix="cleanup-src-") as tmp:
        src = capi._fetch_source(url, Path(tmp))
        key = capi.object_key(ep.get("show_code") or "SHOW", ep["number"], f"src{src.suffix or '.mp4'}")
        storage.put_big_file(src, key)
    _save(db, ep["id"], video_url=key)
    return key


def new_run():
    """The job of an episode a person asked to clean again. Attempts count from 1 again, so it needs its own R2 folder:
    in the old one the finished status.json of the last cleaning would be read as this one's result."""
    return json.dumps({"run": int(time.time())})


def _folder(ep, attempt, job):
    return f"{ep['id']}-{attempt}" + (f"-r{job['run']}" if job.get("run") else "")


def launch(db, ep, pod, *, start=podjob.start, policy=None):
    """Send one episode to one pod (runs in its own thread). -> new state"""
    job = _job(ep)
    attempt = int(job.get("attempt") or 0) + 1
    pol = policy if policy is not None else _policy(db, ep)
    tgt = _target(pod)
    try:
        if not tgt:
            raise RuntimeError(f"{pod.get('name')} has no SSH address")
        if not _pod_free(pod):
            kept = {k: v for k, v in job.items() if k in KEEP_ON_RETRY}
            _save(db, ep["id"], state="QUEUED", job={**kept, "attempt": attempt - 1},
                  message=f"{pod.get('name')} is still busy; waiting for a free L40S")
            return "QUEUED"
        why = _gpu_broken(pod)
        if why:
            kept = {k: v for k, v in job.items() if k in KEEP_ON_RETRY}
            _save(db, ep["id"], state="QUEUED", job={**kept, "attempt": attempt - 1},
                  message=f"{pod.get('name')} is set aside: {why}; waiting for another L40S")
            set_aside(pod, why)
            return "QUEUED"
        gpu_pod.bind(tgt)
        key = _source_key(db, ep)
        j = start(show=ep.get("show_code") or "SHOW", ep=ep["number"], attempt=_folder(ep, attempt, job),
                  source_key=key, pod=pod["name"], max_seconds=pol.get("max_seconds") or None,
                  masks_key=job.get("masks_key") if job.get("overrides_key") else None,
                  overrides_key=job.get("overrides_key"))
        job = {**({"run": job["run"]} if job.get("run") else {}),
               "attempt": attempt, "pod_id": pod.get("id"), "pod_name": pod.get("name"),
               "started": time.time(), **j}
        cur = db.one("SELECT state FROM cleanup_episodes WHERE id=?", (ep["id"],)) or {}
        if cur.get("state") == "CANCELLED":
            # Cancelled while the job was being sent: stop it now, the pod must not keep cleaning it.
            stop_job(pod, j["remote"])
            _save(db, ep["id"], job={**_job(ep), **job}, message="cancelled; the pod job is stopped")
            return "CANCELLED"
        _save(db, ep["id"], state="RUNNING", job=job, progress=0.02, message=f"on {pod.get('name')}")
        return "RUNNING"
    except Exception as ex:
        return fail_attempt(db, ep, {**_job(ep), "attempt": attempt}, f"could not start on {pod.get('name')}: {ex}"[:400])
    finally:
        gpu_pod.unbind()
        with _lock:
            _launching.discard(ep["id"])


def _policy(db, ep):
    from . import api as capi
    return capi._policy(db, ep["batch_id"])


# ---------- the loop ----------

def _scale(db, planned):
    def run():
        try:
            for a in planned["start"]:
                try:
                    if a["action"] == "resume":
                        try:
                            orchestrate.resume(a["id"], a["name"])
                            _kick_bootstrap(orchestrate.wait_runtime(a["id"]))
                        except orchestrate.OrchestrateError:
                            # Same-host GPU is often gone; replace that slot with a new L40S.
                            created = orchestrate.create_l40s(f"subtitle-platform-auto-{time.strftime('%Y%m%d%H%M%S')}")
                            _kick_bootstrap(orchestrate.wait_runtime(created["id"]))
                    elif a["action"] == "create":
                        created = orchestrate.create_l40s(f"subtitle-platform-auto-{time.strftime('%Y%m%d%H%M%S')}")
                        _kick_bootstrap(orchestrate.wait_runtime(created["id"]))
                except orchestrate.OrchestrateError:
                    break
            for a in planned["stop"]:
                try:
                    orchestrate.stop_pod(a["id"], a["name"])
                except orchestrate.OrchestrateError:
                    pass
        finally:
            _scaling.clear()
    if _scaling.is_set() or not (planned["start"] or planned["stop"]):
        return False
    _scaling.set()
    threading.Thread(target=run, daemon=True, name="cleanup-scale").start()
    return True


def tick(db, *, execute=True, launch_one=None, read_status=podjob.read_status, alive=None):
    """Read jobs back, scale pods to the queue, send queued episodes to free pods.

    execute=False plans only (tests). launch_one(db, ep, pod) is injected in tests."""
    try:
        pods = orchestrate.list_cleanup_pods()
    except orchestrate.OrchestrateError:
        pods = []
    if execute:
        recover_assigned(db)
        finish_pending_stops(db, pods)
        poll(db, pods, read_status=read_status, alive=alive)
    q, busy = _counts(db)
    t = time.time()
    if execute:
        pods = usable_pods(pods, t)
    with _lock:
        for p in pods:
            pid = p.get("id")
            if pid in busy:
                _idle_since.pop(pid, None)
            elif pid not in _idle_since:
                _idle_since[pid] = t
        planned = elastic.plan(queued=q, busy_ids=list(busy), pods=pods, max_slots=_max_slots(db),
                               now_ts=t, idle_grace_s=_grace(db), idle_since=_idle_since)
    if not execute:
        return planned
    _scale(db, planned)
    worker = launch_one or launch
    for pod in planned["assign"]:
        if not _target(pod):
            continue
        if not _pod_minimax_ready(pod):
            _kick_bootstrap(pod)
            continue
        with _lock:
            ep = db.one("SELECT * FROM cleanup_episodes WHERE state='QUEUED' ORDER BY priority, number, id LIMIT 1")
            if not ep:
                break
            job = _job(ep)
            job.update(pod_id=pod.get("id"), pod_name=pod.get("name"), assigned=time.time())
            _save(db, ep["id"], state="ASSIGNED", job=job, message=f"sending to {pod.get('name')}")
            _launching.add(ep["id"])
            _idle_since.pop(pod.get("id"), None)
        ep = db.one("SELECT * FROM cleanup_episodes WHERE id=?", (ep["id"],))
        threading.Thread(target=worker, args=(db, ep, pod), daemon=True,
                         name=f"cleanup-send-{pod.get('name')}").start()
    return planned


def _pod_minimax_ready(pod):
    try:
        return bool(orchestrate.minimax_ready(pod))
    except (orchestrate.OrchestrateError, OSError, TypeError, ValueError):
        return False


def _kick_bootstrap(pod):
    """Install MiniMax in the background. Do not assign until minimax_ready."""
    pid = pod.get("id")
    if not pid:
        return
    with _lock:
        if pid in _bootstrapping:
            return
        _bootstrapping.add(pid)

    def run():
        try:
            orchestrate.bootstrap_minimax(pod)
        except orchestrate.OrchestrateError:
            pass
        finally:
            with _lock:
                _bootstrapping.discard(pid)

    threading.Thread(target=run, daemon=True, name=f"cleanup-bootstrap-{pod.get('name')}").start()


def _has_work(db):
    row = db.one("SELECT COUNT(*) AS n FROM cleanup_episodes WHERE state IN ('QUEUED','ASSIGNED','RUNNING')")
    return int((row or {}).get("n") or 0) > 0


def loop(db_fn, interval=20):
    idle_ticks, ready = 0, False
    while not _stop.wait(interval):
        try:
            d = db_fn()
            if not is_leader(d):
                continue
            if not ready:
                from . import schema
                schema.ensure(d)
                ready = True
            # With nothing queued, look at the pods only now and then (idle extras still stop).
            if _has_work(d) or idle_ticks >= 15:
                idle_ticks = 0
                tick(d)
            else:
                idle_ticks += 1
        except Exception as ex:
            print(f"cleanup queue: {str(ex)[:300]}", flush=True)


def ensure_loop(db_fn):
    global _thread
    with _lock:
        if _thread and _thread.is_alive():
            return
        _stop.clear()
        _thread = threading.Thread(target=loop, args=(db_fn,), daemon=True, name="cleanup-queue")
        _thread.start()
