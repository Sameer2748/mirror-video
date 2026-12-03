"""Who is using a rented CPU/GPU right now. The editor banner reads this; it must not scan the jobs table every 5s."""
import threading
import time

_lock = threading.Lock()
_memo = (0.0, None)          # (unix time, payload)
TTL = 1.0


def invalidate():
    global _memo
    with _lock:
        _memo = (0.0, None)


def running(db):
    """{running: [{step, episode, resource}]} cached briefly so many editor tabs share one query."""
    global _memo
    now = time.time()
    with _lock:
        ts, payload = _memo
        if payload is not None and now - ts < TTL:
            return payload
        rows = db.q(
            "SELECT j.step, j.resource, e.number, s.code FROM jobs j "
            "JOIN episodes e ON e.id=j.episode_id JOIN shows s ON s.id=e.show_id "
            "WHERE j.status='running' AND j.resource IN ('cpu','gpu')")
        payload = {
            "running": [{"step": r["step"], "episode": f"{r['code']} ep{r['number']}", "resource": r["resource"]}
                        for r in rows],
        }
        _memo = (now, payload)
        return payload
