"""Queue-driven L40S count for subtitle cleanup.

want = min(queued + in-flight, max_slots). Resume/create subtitle-platform-* up to want.
Stop extras after idle grace. Never stop keep-1. Never touch Dub CPU/GPU names.
"""
from __future__ import annotations

KEEP = "subtitle-platform-keep-1"
ALLOWED_PREFIX = "subtitle-platform-"
DUB_PREFIXES = ("dubstudio-", "cpu-v3", "cpu-render")
DEFAULT_IDLE_GRACE_S = 12 * 60
DEFAULT_MAX_SLOTS = 10


def want_pods(queued, in_flight, max_slots):
    q = max(0, int(queued or 0))
    n = max(0, int(in_flight or 0))
    cap = max(0, int(max_slots or 0))
    return min(q + n, cap)


def _ok_name(name):
    name = (name or "").strip()
    if not name.startswith(ALLOWED_PREFIX):
        return False
    low = name.lower()
    return not any(low.startswith(p) or p in low for p in ("dubstudio", "face-gpu"))


def plan(*, queued, busy_ids, pods, max_slots, now_ts, idle_grace_s, idle_since=None):
    """Pure: what to resume/create/stop and which running pods may take an episode.

    busy_ids: pod ids with a live cleanup job.
    idle_since: {pod_id: unix time} when the pod last became idle. Missing = just became idle now
    (do not stop on the same tick).
    """
    idle_since = idle_since or {}
    busy = set(busy_ids or [])
    grace = max(0, int(idle_grace_s if idle_grace_s is not None else DEFAULT_IDLE_GRACE_S))
    pods = [p for p in (pods or []) if _ok_name(p.get("name"))]
    want = want_pods(queued, len(busy), max_slots)
    running = [p for p in pods if (p.get("status") or "").upper() == "RUNNING"]
    stopped = [p for p in pods if (p.get("status") or "").upper() in ("EXITED", "STOPPED")]
    running.sort(key=lambda p: (not p.get("keep") and p.get("name") != KEEP, p.get("name") or ""))
    stopped.sort(key=lambda p: (p.get("name") != KEEP and not p.get("keep"), p.get("name") or ""))

    start, stop = [], []
    n_run = len(running)
    if n_run < want:
        need = want - n_run
        for p in stopped:
            if need <= 0:
                break
            start.append({"action": "resume", "id": p.get("id"), "name": p.get("name")})
            need -= 1
        for _ in range(need):
            start.append({"action": "create"})
    need_stop = max(0, n_run - want)
    if need_stop:
        extras = [p for p in running if p.get("id") not in busy
                  and p.get("name") != KEEP and not p.get("keep")]
        for p in extras:
            if len(stop) >= need_stop:
                break
            since = idle_since.get(p.get("id"))
            if since is None:
                continue
            if now_ts - float(since) < grace:
                continue
            stop.append({"action": "stop", "id": p.get("id"), "name": p.get("name")})

    idle_running = [p for p in running if p.get("id") not in busy and p.get("ports")]
    assign_n = min(len(idle_running), max(0, int(queued or 0)))
    assign = idle_running[:assign_n]
    return {
        "want": want,
        "start": start,
        "stop": stop,
        "assign": assign,
    }


def refuse_stop(name):
    """True when this box must not be powered off."""
    n = (name or "").strip()
    return n == KEEP or n.endswith("keep-1")
