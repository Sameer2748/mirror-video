"""Editor busy banner: one indexed lookup, 1s cache, no 5s HTTP poll from the editor."""
import time
from pathlib import Path

from dubstudio import busy as busy_mod
from dubstudio.main import db


def _show_ep(c, env):
    s = c.post("/api/shows", json={"name": "Busy", "code": "BUSYSHOW", "folder": str(env["show"]), "preset": "WBM"}).json()
    ep = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 1}).json()
    return s, ep


def test_busy_lists_running_cpu_gpu_only(env):
    busy_mod.invalidate()
    c = env["client"]
    s, ep = _show_ep(c, env)
    d = db()
    now = time.time()
    d.insert("jobs", episode_id=ep["id"], run=1, step="lip_gpu", ord=1, status="running",
             resource="gpu", progress=0.2, created=now)
    d.insert("jobs", episode_id=ep["id"], run=1, step="render", ord=2, status="waiting",
             resource="cpu", progress=0, created=now)
    d.insert("jobs", episode_id=ep["id"], run=1, step="notes", ord=3, status="running",
             resource="none", progress=0, created=now)
    busy_mod.invalidate()
    r = c.get("/api/busy")
    assert r.status_code == 200
    steps = {x["step"] for x in r.json()["running"]}
    assert steps == {"lip_gpu"}
    assert r.json()["running"][0]["episode"] == "BUSYSHOW ep1"
    assert r.json()["running"][0]["resource"] == "gpu"


def test_busy_result_is_cached_until_invalidate(env):
    busy_mod.invalidate()
    d = db()
    hits = {"n": 0}
    orig = d.q

    def q(sql, args=()):
        if "status='running'" in sql.replace(" ", "") or "status='running'" in sql:
            hits["n"] += 1
        return orig(sql, args)

    d.q = q
    try:
        a = busy_mod.running(d)
        b = busy_mod.running(d)
        assert a == b
        assert hits["n"] == 1
        busy_mod.invalidate()
        busy_mod.running(d)
        assert hits["n"] == 2
    finally:
        d.q = orig
        busy_mod.invalidate()


def test_job_status_change_drops_busy_cache(env):
    busy_mod.invalidate()
    c = env["client"]
    _, ep = _show_ep(c, env)
    d = db()
    now = time.time()
    jid = d.insert("jobs", episode_id=ep["id"], run=1, step="render", ord=1, status="running",
                   resource="cpu", progress=0.1, created=now)
    busy_mod.invalidate()
    assert c.get("/api/busy").json()["running"][0]["step"] == "render"
    from dubstudio.main import runner
    j = d.one("SELECT * FROM jobs WHERE id=?", (jid,))
    runner()._set(j, status="done", progress=1)
    got = c.get("/api/busy").json()["running"]
    assert got == []


def test_jobs_status_index_exists(env):
    d = db()
    if d.kind != "sqlite":
        return
    names = {r["name"] for r in d.q("PRAGMA index_list(jobs)")}
    assert "ix_jobs_status" in names


def test_editor_does_not_poll_busy_on_a_timer():
    src = (Path(__file__).resolve().parents[2] / "frontend" / "src" / "pages" / "Editor.tsx").read_text()
    assert 'setInterval(get, 5000)' not in src
    assert 'useLive' in src
    assert '"/api/busy"' in src
    assert "No 5s poll" in src
