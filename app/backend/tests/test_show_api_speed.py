"""Show list / episode list stay millisecond-class with a KOTU-sized table (200 done + a few live)."""
import json
import time

from dubstudio.main import db
from dubstudio.visits import display_status, live_for_jobs


def _make_show(c, folder):
    r = c.post("/api/shows", json={"name": "Fat", "code": "FATSHOW", "folder": str(folder), "preset": "WBM"})
    assert r.status_code == 200, r.text
    return r.json()


def _seed_fat_show(sid, n_done=200):
    """200 done episodes × 40 fat jobs, plus a few in-flight rows. Direct SQL so setup is not the test."""
    d = db()
    now = time.time()
    blob = json.dumps({"cmd": ["ffmpeg"] * 80, "ctx": {"note": "x" * 4000}})
    with d._session() as conn:
        for n in range(1, n_done + 1):
            conn.execute(
                "INSERT INTO episodes (show_id, number, status, created, updated) VALUES (?,?,?,?,?)",
                (sid, n, "done", now, now))
        conn.execute(
            "INSERT INTO episodes (show_id, number, status, created, updated) VALUES (?,?,?,?,?)",
            (sid, n_done + 1, "processing", now, now))
        conn.execute(
            "INSERT INTO episodes (show_id, number, status, created, updated) VALUES (?,?,?,?,?)",
            (sid, n_done + 2, "failed", now, now))
        conn.execute(
            "INSERT INTO episodes (show_id, number, status, queued, created, updated) VALUES (?,?,?,?,?,?)",
            (sid, n_done + 3, "queued", now - 10, now, now))
        conn.execute(
            "INSERT INTO episodes (show_id, number, status, created, updated) VALUES (?,?,?,?,?)",
            (sid, n_done + 4, "new", now, now))
        rows = list(conn.execute("SELECT id, number, status FROM episodes WHERE show_id=? ORDER BY number", (sid,)))
        jobs = []
        for row in rows:
            eid, num, st = row[0], row[1], row[2]
            if st == "new":
                continue
            for i in range(40):
                if st == "processing" and i == 20:
                    jobs.append((eid, 1, f"step{i}", i, "running", 0.4, "lip scan on cpu", blob, now))
                elif st == "failed" and i == 20:
                    jobs.append((eid, 1, f"step{i}", i, "failed", 0, "boom " + ("err " * 200), blob, now))
                elif st == "queued" and i >= 5:
                    jobs.append((eid, 1, f"step{i}", i, "waiting", 0, "", blob, now))
                elif st == "queued":
                    jobs.append((eid, 1, f"step{i}", i, "done", 1.0, "ok", blob, now))
                else:
                    jobs.append((eid, 1, f"step{i}", i, "done", 1.0, "ok", blob, now))
        conn.executemany(
            "INSERT INTO jobs (episode_id, run, step, ord, status, progress, message, params, created) "
            "VALUES (?,?,?,?,?,?,?,?,?)", jobs)
        conn.execute(
            "INSERT INTO assets (episode_id, kind, path, role, created) VALUES (?,?,?,?,?)",
            (rows[0][0], "src_video", "/tmp/v.mp4", "input", now))
        conn.execute(
            "INSERT INTO assets (episode_id, kind, path, role, created) VALUES (?,?,?,?,?)",
            (rows[0][0], "dub_audio", "/tmp/a.wav", "input", now))
        conn.commit()
    return n_done, n_live


def test_show_detail_apis_are_fast_and_correct(env):
    c = env["client"]
    s = _make_show(c, env["show"])
    n_done, _ = _seed_fat_show(s["id"])

    t0 = time.perf_counter()
    listed = c.get("/api/shows").json()
    shows_ms = (time.perf_counter() - t0) * 1000
    fat = next(x for x in listed if x["id"] == s["id"])
    assert fat["episode_counts"]["done"] == n_done
    assert fat["episode_counts"]["processing"] == 1
    assert fat["episode_counts"]["failed"] == 1
    assert fat["episode_counts"]["queued"] == 1
    assert fat["episode_counts"]["new"] == 1

    t0 = time.perf_counter()
    r = c.get(f"/api/shows/{s['id']}")
    show_ms = (time.perf_counter() - t0) * 1000
    assert r.status_code == 200 and r.json()["code"] == "FATSHOW"

    t0 = time.perf_counter()
    eps = c.get(f"/api/shows/{s['id']}/episodes").json()
    eps_ms = (time.perf_counter() - t0) * 1000
    assert len(eps) == n_done + 4

    done = next(e for e in eps if e["number"] == 1)
    assert done["status"] == "done" and done["display_status"] == "done"
    assert done["progress"] == 1
    assert done["step_label"] is None
    assert done["ready"] is True and "src_video" in done["have"]

    proc = next(e for e in eps if e["status"] == "processing")
    assert proc["display_status"] == "processing"
    assert proc["step"] == "step20"
    assert "lip scan" in (proc["step_message"] or "")
    assert 0 < proc["progress"] < 1
    assert proc["steps"] == 40 and proc["steps_done"] == 39

    failed = next(e for e in eps if e["status"] == "failed")
    assert failed["display_status"] == "failed"
    assert failed["step"] == "step20"
    assert (failed["step_message"] or "").startswith("boom")
    assert len(failed["step_message"]) <= 400

    queued = next(e for e in eps if e["status"] == "queued")
    assert queued["queue_position"] >= 1
    assert queued["display_status"] in ("queued", "waiting")

    fresh = next(e for e in eps if e["status"] == "new")
    assert fresh["display_status"] == "new" and fresh["progress"] is None

    t0 = time.perf_counter()
    batches = c.get(f"/api/shows/{s['id']}/batches").json()
    batches_ms = (time.perf_counter() - t0) * 1000
    assert batches == []

    t0 = time.perf_counter()
    imps = c.get(f"/api/shows/{s['id']}/link-imports").json()
    imps_ms = (time.perf_counter() - t0) * 1000
    assert imps == []

    t0 = time.perf_counter()
    q = c.get("/api/queue").json()
    queue_ms = (time.perf_counter() - t0) * 1000
    assert any(x["number"] == n_done + 1 for x in q["working"] + q["waiting"]) or q["working"] or q["waiting"]

    # Warm sqlite + 8k job rows: these must stay well under Render's 5s health window.
    assert shows_ms < 250, f"/api/shows {shows_ms:.1f}ms"
    assert show_ms < 100, f"GET show {show_ms:.1f}ms"
    assert eps_ms < 250, f"/episodes {eps_ms:.1f}ms"
    assert batches_ms < 100, f"/batches {batches_ms:.1f}ms"
    assert imps_ms < 100, f"/link-imports {imps_ms:.1f}ms"
    assert queue_ms < 250, f"/api/queue {queue_ms:.1f}ms"


def test_decorate_live_row_matches_visits(env):
    c = env["client"]
    s = _make_show(c, env["show"])
    d = db()
    now = time.time()
    eid = d.insert("episodes", show_id=s["id"], number=1, status="processing", created=now, updated=now)
    d.insert("jobs", episode_id=eid, run=1, step="lip_gpu", ord=1, status="done", progress=1, message="ok", created=now)
    d.insert("jobs", episode_id=eid, run=1, step="words_dub", ord=2, status="running", progress=0.2,
             message="chunk 1", created=now)
    d.insert("jobs", episode_id=eid, run=1, step="analyze", ord=3, status="waiting", progress=0, created=now)
    row = next(e for e in c.get(f"/api/shows/{s['id']}/episodes").json() if e["id"] == eid)
    js = [{"step": "lip_gpu", "status": "done"},
          {"step": "words_dub", "status": "running", "message": "chunk 1", "progress": 0.2},
          {"step": "analyze", "status": "waiting"}]
    assert row["display_status"] == display_status("processing", js)
    live = live_for_jobs(js)
    assert row["step"] == live["step"]
    assert row["step_label"] == live["label"]
    assert "chunk 1" in (row["step_message"] or "")


def test_batch_list_counts_without_episode_rows(env):
    from test_m1 import make_show
    c = env["client"]
    s = make_show(c, env["show"])
    b = c.post(f"/api/shows/{s['id']}/batches", json={"range": "1-3"}).json()
    listed = c.get(f"/api/shows/{s['id']}/batches").json()
    assert listed[0]["id"] == b["id"]
    assert listed[0]["status"] == "new"
    assert listed[0]["counts"] == {"new": 3}
    assert "episodes" not in listed[0]
    got = c.get(f"/api/batches/{b['id']}").json()
    assert [e["number"] for e in got["episodes"]] == [1, 2, 3]
