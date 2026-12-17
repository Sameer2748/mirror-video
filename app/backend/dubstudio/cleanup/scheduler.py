"""Run the cleanup queue across as many subtitle-platform L40S boxes as the cap allows."""
from __future__ import annotations

import threading
import time

from ..db import now
from . import elastic, gpu_pod, orchestrate

_lock = threading.Lock()
_busy = {}          # pod_id -> episode_id
_idle_since = {}    # pod_id -> unix time when it last had no job
_bootstrapping = set()
_thread = None
_stop = threading.Event()


def _setting(db, key, default=""):
    row = db.one("SELECT value FROM cleanup_settings WHERE key=?", (key,))
    return (row or {}).get("value") if row else default


def recover_running(db):
    """Website restart: RUNNING with no live worker goes back on the queue."""
    t = now()
    n = 0
    for e in db.q("SELECT id FROM cleanup_episodes WHERE state='RUNNING'"):
        if e["id"] in _busy.values():
            continue
        db.update("cleanup_episodes", e["id"], state="QUEUED",
                  message="website restarted; waiting for an L40S", updated=t)
        n += 1
    return n


def _counts(db):
    q = int((db.one(
        "SELECT COUNT(*) AS n FROM cleanup_episodes WHERE state IN ('QUEUED','RETRY_WAIT')"
    ) or {}).get("n") or 0)
    return q, len(_busy)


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
    key = gpu_pod.config()["key"]
    return {
        "enabled": True,
        "name": pod["name"],
        "host": ports[0].get("ip") or ports[0].get("host"),
        "port": int(ports[0].get("port") or 22),
        "user": "root",
        "key": key,
        "workdir": gpu_pod.config()["workdir"],
    }


def snapshot(db=None):
    q, inflight = (0, len(_busy))
    slots, grace = elastic.DEFAULT_MAX_SLOTS, elastic.DEFAULT_IDLE_GRACE_S
    if db is not None:
        q, inflight = _counts(db)
        slots, grace = _max_slots(db), _grace(db)
    return {
        "queued": q,
        "in_flight": inflight,
        "want": elastic.want_pods(q, inflight, slots),
        "max_gpu_slots": slots,
        "idle_grace_s": grace,
        "busy": dict(_busy),
        "keep": elastic.KEEP,
    }


def tick(db, *, execute=True, run_one=None):
    """Scale to want, then assign one queued episode to each idle running pod.

    execute=False is for tests (plan only). run_one(db, ep, pod) is injected in tests.
    """
    recover_running(db)
    q, inflight = _counts(db)
    try:
        pods = orchestrate.list_cleanup_pods()
    except orchestrate.OrchestrateError:
        pods = []
    t = time.time()
    with _lock:
        for p in pods:
            pid = p.get("id")
            if pid in _busy:
                _idle_since.pop(pid, None)
            elif pid not in _idle_since:
                _idle_since[pid] = t
        planned = elastic.plan(
            queued=q, busy_ids=list(_busy), pods=pods, max_slots=_max_slots(db),
            now_ts=t, idle_grace_s=_grace(db), idle_since=_idle_since,
        )
    if not execute:
        return planned
    for a in planned["start"]:
        try:
            if a["action"] == "resume":
                try:
                    orchestrate.resume(a["id"], a["name"])
                    p = orchestrate.wait_runtime(a["id"])
                    _kick_bootstrap(p)
                except orchestrate.OrchestrateError:
                    # Same-host GPU is often gone; replace that slot with a new L40S.
                    stamp = time.strftime("%Y%m%d%H%M%S")
                    created = orchestrate.create_l40s(f"subtitle-platform-auto-{stamp}")
                    p = orchestrate.wait_runtime(created["id"])
                    _kick_bootstrap(p)
            elif a["action"] == "create":
                stamp = time.strftime("%Y%m%d%H%M%S")
                created = orchestrate.create_l40s(f"subtitle-platform-auto-{stamp}")
                p = orchestrate.wait_runtime(created["id"])
                _kick_bootstrap(p)
        except orchestrate.OrchestrateError:
            break
    for a in planned["stop"]:
        try:
            orchestrate.stop_pod(a["id"], a["name"])
        except orchestrate.OrchestrateError:
            pass
    try:
        pods = orchestrate.list_cleanup_pods()
    except orchestrate.OrchestrateError:
        pods = []
    q, _ = _counts(db)
    planned2 = elastic.plan(
        queued=q, busy_ids=list(_busy), pods=pods, max_slots=_max_slots(db),
        now_ts=time.time(), idle_grace_s=_grace(db), idle_since=_idle_since,
    )
    if run_one is None:
        from . import api as capi
        run_one = capi._run_one_on_pod
    worker = run_one
    for pod in planned2["assign"]:
        tgt = _target(pod)
        if not tgt:
            continue
        if not _pod_minimax_ready(pod):
            _kick_bootstrap(pod)
            continue
        with _lock:
            ep = db.one(
                "SELECT * FROM cleanup_episodes WHERE state IN ('QUEUED','RETRY_WAIT') "
                "ORDER BY priority, number, id LIMIT 1"
            )
            if not ep:
                break
            if pod.get("id") in _busy:
                continue
            db.update("cleanup_episodes", ep["id"], state="ASSIGNED",
                      message=f"on {pod.get('name')}", updated=now())
            _busy[pod["id"]] = ep["id"]
            _idle_since.pop(pod["id"], None)
        th = threading.Thread(
            target=_wrap, args=(db, ep, pod, tgt, worker),
            daemon=True, name=f"cleanup-pod-{pod.get('name')}",
        )
        th.start()
    return planned2


def _pod_minimax_ready(pod):
    try:
        return bool(orchestrate.minimax_ready(pod))
    except (orchestrate.OrchestrateError, OSError, TypeError, ValueError):
        return False


def _kick_bootstrap(pod):
    """Copy MiniMax from keep-1 in the background. Do not assign until minimax_ready."""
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


def _wrap(db, ep, pod, tgt, worker):
    gpu_pod.bind(tgt)
    try:
        worker(db, ep, pod)
    finally:
        gpu_pod.unbind()
        with _lock:
            _busy.pop(pod.get("id"), None)
            _idle_since[pod.get("id")] = time.time()


def loop(db_fn, interval=20):
    while not _stop.wait(interval):
        try:
            tick(db_fn())
        except Exception:
            pass


def ensure_loop(db_fn):
    global _thread
    with _lock:
        if _thread and _thread.is_alive():
            return
        _stop.clear()
        _thread = threading.Thread(target=loop, args=(db_fn,), daemon=True, name="cleanup-elastic")
        _thread.start()
