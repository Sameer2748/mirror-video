"""The episode cap applies to Render as well as Process.

Past the cap, an episode waits with the jobs it already has. A free slot continues that run.
It does not start a new one.
"""
import os
os.environ["MAX_ACTIVE_EPISODES"] = "2"

import threading

from dubstudio.db import DB, now
from dubstudio.runner import Runner


def _show(db, tmp_path):
    return db.insert("shows", name="IMTS", code="IMTSDEUS", folder=str(tmp_path), profile={})


def _ep(db, sid, tmp_path, number, status):
    return db.insert("episodes", show_id=sid, number=number, status=status,
                     work_dir=str(tmp_path / f"w{number}"), output_dir=str(tmp_path / f"o{number}"))


def _job(db, eid, step, status, ord_, needs=None):
    return db.insert("jobs", episode_id=eid, run=1, step=step, ord=ord_, status=status,
                     needs=needs or [], resource="cpu")


def test_fill_cpus_raises_the_episode_cap_to_cpu_slots(monkeypatch):
    monkeypatch.setattr("dubstudio.runner.envfile.flag", lambda k, d=False: True if k == "DUBSTUDIO_FILL_CPUS" else d)
    monkeypatch.setattr("dubstudio.runner.envfile.number", lambda k, d=0: 10 if k == "MAX_ACTIVE_EPISODES" else d)
    monkeypatch.setattr("dubstudio.runner.cfg", type("C", (), {"cpu_slots": 30})())
    assert Runner.max_active() == 30


def test_overflow_waits_and_a_free_slot_continues_the_same_run(tmp_path, monkeypatch):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    ids = {}
    for n in (210, 211, 216):
        ids[n] = _ep(db, sid, tmp_path, n, "processing")
        _job(db, ids[n], "review", "done", 1)
        _job(db, ids[n], "render", "waiting", 2, ["review"])
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._enforce_cap()
    by_n = {row["number"]: row for row in db.q("SELECT id, number, status, resume FROM episodes ORDER BY number")}
    assert by_n[210]["status"] == "processing" and not by_n[210]["resume"]
    assert by_n[211]["status"] == "processing" and not by_n[211]["resume"]
    assert by_n[216]["status"] == "queued" and by_n[216]["resume"] == 1
    assert db.one("SELECT status FROM jobs WHERE episode_id=? AND step='render'", (ids[216],))["status"] == "waiting"

    db.update("episodes", ids[210], status="done")
    called = []
    monkeypatch.setattr(r, "create_run", lambda eid: called.append(eid))
    r.start_next()
    assert called == []
    assert db.one("SELECT status FROM episodes WHERE id=?", (ids[216],))["status"] == "processing"
    assert db.one("SELECT MAX(run) AS r FROM jobs WHERE episode_id=?", (ids[216],))["r"] == 1


def test_render_past_the_cap_is_queued(tmp_path, monkeypatch):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    for n in (1, 2):
        eid = _ep(db, sid, tmp_path, n, "processing")
        _job(db, eid, "render", "running", 1)
    third = _ep(db, sid, tmp_path, 3, "cancelled")
    _job(db, third, "review", "done", 1)
    render_id = _job(db, third, "render", "cancelled", 2, ["review"])
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._insert_missing_plan_jobs = lambda *a, **k: []
    steps = r.rerun_from(third, "render")
    assert steps[0] == "render"
    row = db.one("SELECT status, resume FROM episodes WHERE id=?", (third,))
    assert row["status"] == "queued" and row["resume"] == 1
    assert db.one("SELECT status FROM jobs WHERE id=?", (render_id,))["status"] == "waiting"


def test_a_queued_episode_is_not_started(tmp_path, monkeypatch):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    keep = _ep(db, sid, tmp_path, 1, "processing")
    keep_job = _job(db, keep, "render", "running", 1)
    db.update("jobs", keep_job, message="this step: on a machine")
    other = _ep(db, sid, tmp_path, 3, "processing")
    other_job = _job(db, other, "render", "running", 1)
    db.update("jobs", other_job, message="this step: on a machine")
    parked = _ep(db, sid, tmp_path, 2, "queued")
    db.update("episodes", parked, resume=1, queued=1)
    parked_job = _job(db, parked, "render", "waiting", 1)
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._maybe_daily_cleanup = lambda: None
    r._tick_link_imports = lambda: None
    started = []

    class FakeThread:
        def __init__(self, target, args, daemon=True, name=None):
            self.args = args
        def start(self):
            started.append(self.args[0])

    monkeypatch.setattr(threading, "Thread", FakeThread)
    r._tick()
    assert started == []
    assert db.one("SELECT status FROM episodes WHERE id=?", (parked,))["status"] == "queued"
    assert db.one("SELECT status FROM jobs WHERE id=?", (parked_job,))["status"] == "waiting"


def _assets(r, db):
    r.episode_context = lambda eid: (
        db.one("SELECT * FROM shows WHERE id=?", (db.one("SELECT show_id FROM episodes WHERE id=?", (eid,))["show_id"],)),
        db.one("SELECT * FROM episodes WHERE id=?", (eid,)),
        {"src_video": "v.mp4", "dub_audio": "a.wav"},
    )


def test_process_while_cap_full_does_not_wipe_an_open_run(tmp_path, monkeypatch):
    """Cap full + Process must wait and keep the same run. A bulk line must not re-pay lip/verify."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    for n in (1, 2):
        eid = _ep(db, sid, tmp_path, n, "processing")
        _job(db, eid, "render", "running", 1)
    third = _ep(db, sid, tmp_path, 23, "failed")
    _job(db, third, "review", "done", 1)
    _job(db, third, "verify", "waiting", 2, ["review"])
    r = Runner(db)
    r._keep_awake = lambda on: None
    _assets(r, db)
    wiped = []
    monkeypatch.setattr(r, "create_run", lambda eid: wiped.append(eid) or 2)
    out = r.submit(third)
    assert out["queued"] is True
    row = db.one("SELECT status, resume FROM episodes WHERE id=?", (third,))
    assert row["status"] == "queued" and row["resume"] == 1
    assert wiped == []
    db.update("episodes", db.one("SELECT id FROM episodes WHERE number=1")["id"], status="done")
    r.start_next()
    assert wiped == []
    assert db.one("SELECT status FROM episodes WHERE id=?", (third,))["status"] == "processing"
    assert db.one("SELECT MAX(run) AS r FROM jobs WHERE episode_id=?", (third,))["r"] == 1
    assert db.one("SELECT status FROM jobs WHERE episode_id=? AND step='verify'", (third,))["status"] == "waiting"


def test_start_next_does_not_wipe_a_queued_open_run_without_resume(tmp_path, monkeypatch):
    """Old Process-while-full rows used resume=None. A free slot must not create_run over waiting jobs."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    keep = _ep(db, sid, tmp_path, 1, "processing")
    _job(db, keep, "render", "running", 1)
    parked = _ep(db, sid, tmp_path, 35, "queued")
    db.update("episodes", parked, queued=1, resume=None)
    _job(db, parked, "verify", "waiting", 1)
    r = Runner(db)
    r._keep_awake = lambda on: None
    wiped = []
    monkeypatch.setattr(r, "create_run", lambda eid: wiped.append(eid) or 2)
    db.update("episodes", keep, status="done")
    r.start_next()
    assert wiped == []
    assert db.one("SELECT status FROM episodes WHERE id=?", (parked,))["status"] == "processing"
    assert db.one("SELECT MAX(run) AS r FROM jobs WHERE episode_id=?", (parked,))["r"] == 1


def test_start_next_creates_a_run_when_resume_is_set_but_there_are_no_jobs(tmp_path, monkeypatch):
    """KOTU FR 1–8: processing/queued with resume=1 and zero jobs must not occupy a slot forever."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    ghost = _ep(db, sid, tmp_path, 1, "queued")
    db.update("episodes", ghost, queued=1, resume=1)
    r = Runner(db)
    r._keep_awake = lambda on: None
    _assets(r, db)
    started = []

    def fake_create(eid):
        started.append(eid)
        db.update("episodes", eid, status="processing", queued=None, resume=None)
        return 1

    monkeypatch.setattr(r, "create_run", fake_create)
    r.start_next()
    assert started == [ghost]
    assert db.one("SELECT status, resume FROM episodes WHERE id=?", (ghost,))["status"] == "processing"


def test_first_process_while_cap_full_starts_a_run_when_a_slot_opens(tmp_path, monkeypatch):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    keep = _ep(db, sid, tmp_path, 1, "processing")
    _job(db, keep, "render", "running", 1)
    keep2 = _ep(db, sid, tmp_path, 2, "processing")
    _job(db, keep2, "render", "running", 1)
    fresh = _ep(db, sid, tmp_path, 3, "new")
    r = Runner(db)
    r._keep_awake = lambda on: None
    _assets(r, db)
    started = []

    def fake_create(eid):
        started.append(eid)
        db.update("episodes", eid, status="processing", queued=None, resume=None)
        return 1

    monkeypatch.setattr(r, "create_run", fake_create)
    out = r.submit(fresh)
    assert out["queued"] is True
    assert not db.one("SELECT resume FROM episodes WHERE id=?", (fresh,))["resume"]
    assert started == []
    db.update("episodes", keep, status="done")
    r.start_next()
    assert started == [fresh]


def test_queue_in_order_process_again_does_not_resume(tmp_path, monkeypatch):
    """WBT 101-200 failed/processing/cancelled start a new run when the slot opens."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    keep = _ep(db, sid, tmp_path, 153, "processing")
    _job(db, keep, "fetch", "running", 1)
    wbt = _ep(db, sid, tmp_path, 101, "failed")
    _job(db, wbt, "fetch", "failed", 1)
    other = _ep(db, sid, tmp_path, 1, "processing")
    _job(db, other, "fetch", "running", 1)
    kotu = _ep(db, sid, tmp_path, 50, "queued")
    db.update("episodes", kotu, queued=1.0, resume=None)
    r = Runner(db)
    r._keep_awake = lambda on: None
    r.start_next = lambda: None
    r.queue_in_order([keep, wbt], from_scratch=[wbt])
    assert db.one("SELECT status FROM episodes WHERE id=?", (keep,))["status"] == "processing"
    row = db.one("SELECT status, resume, queued FROM episodes WHERE id=?", (wbt,))
    assert row["status"] == "queued" and not row["resume"]
    parked = db.one("SELECT status, resume FROM episodes WHERE id=?", (other,))
    assert parked["status"] == "queued" and parked["resume"] == 1
    behind = db.one("SELECT queued, resume FROM episodes WHERE id=?", (kotu,))
    assert behind["queued"] > row["queued"] and not behind["resume"]


def test_overflow_parks_in_front_of_the_existing_line(tmp_path, monkeypatch):
    """P4: parked IMTS used to get queued=now and sit behind WBT."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    wbt = _ep(db, sid, tmp_path, 101, "queued")
    db.update("episodes", wbt, queued=100.0, resume=1)
    ids = {}
    for n in (210, 211, 216):
        ids[n] = _ep(db, sid, tmp_path, n, "processing")
        _job(db, ids[n], "render", "waiting", 1)
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._enforce_cap()
    parked = db.one("SELECT status, resume, queued FROM episodes WHERE id=?", (ids[216],))
    assert parked["status"] == "queued" and parked["resume"] == 1
    assert parked["queued"] < 100.0
    assert db.one("SELECT queued FROM episodes WHERE id=?", (wbt,))["queued"] == 100.0


def test_tick_starts_queued_episodes_when_slots_are_free(tmp_path, monkeypatch):
    """Queued from_scratch rows have no waiting jobs, so the job loop never ran start_next."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    _ep(db, sid, tmp_path, 101, "queued")
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._maybe_daily_cleanup = lambda: None
    r._tick_link_imports = lambda: None
    r._recover_missing_work = lambda: None
    r._enforce_cap = lambda: None
    r._episode_status = lambda: None
    called = []
    r.start_next = lambda: called.append(1)
    r._tick()
    assert called == [1]


def test_from_scratch_cancels_a_queued_leftover_run(tmp_path, monkeypatch):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    wbt = _ep(db, sid, tmp_path, 102, "queued")
    db.update("episodes", wbt, queued=1.0, resume=None)
    jid = _job(db, wbt, "analyze", "waiting", 1)
    r = Runner(db)
    r._keep_awake = lambda on: None
    r.start_next = lambda: None
    r.queue_in_order([wbt], from_scratch=[wbt])
    assert db.one("SELECT status FROM jobs WHERE id=?", (jid,))["status"] == "cancelled"


def test_lip_budget_leaves_cpus_for_render(tmp_path, monkeypatch):
    """Two 8-piece lips (16 workers) max; extra lips wait so a render can start."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    monkeypatch.setattr("dubstudio.cloud.holds_cpu_machine",
                        lambda step: step in ("lip_gpu", "render"))
    monkeypatch.setattr("dubstudio.cloud.factory_queue_full", lambda kind="cpu": False)
    monkeypatch.setattr("dubstudio.cloud.chain_wanted", lambda: False)
    monkeypatch.setattr("dubstudio.cloud.cpu_send_weight",
                        lambda step, message="": 0 if "on a machine" in (message or "") else (8 if step == "lip_gpu" else 1))
    monkeypatch.setattr("dubstudio.runner.envfile.number",
                        lambda k, d=0: 8 if k == "DUBSTUDIO_PACK_AT_ONCE" else d)
    monkeypatch.setattr("dubstudio.runner.cfg", type("C", (), {"cpu_slots": 24, "gpu_slots": 1})())
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    for n in range(3):
        eid = _ep(db, sid, tmp_path, 10 + n, "processing")
        db.insert("jobs", episode_id=eid, run=1, step="lip_gpu", ord=1, status="running",
                  needs=[], resource="cpu", message="7 of 8 pieces: on a machine")
    waiting_lip = _ep(db, sid, tmp_path, 20, "processing")
    db.insert("jobs", episode_id=waiting_lip, run=1, step="lip_gpu", ord=1, status="waiting",
              needs=[], resource="cpu")
    render_ep = _ep(db, sid, tmp_path, 30, "processing")
    render_job = db.insert("jobs", episode_id=render_ep, run=1, step="render", ord=1, status="waiting",
                           needs=[], resource="cpu")
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._maybe_daily_cleanup = lambda: None
    r._tick_link_imports = lambda: None
    r._hold_openrouter_hour = lambda: None
    r._recover_missing_work = lambda: None
    r._enforce_cap = lambda: None
    r.start_next = lambda: None
    r._work_ready_to_start = lambda j: True
    started = []

    class FakeThread:
        def __init__(self, target, args, daemon=True, name=None):
            self.args = args
        def start(self):
            started.append(self.args[0])

    monkeypatch.setattr(threading, "Thread", FakeThread)
    r._tick()
    assert render_job in started
    assert db.one("SELECT status FROM jobs WHERE episode_id=? AND step='lip_gpu'",
                  (waiting_lip,))["status"] == "waiting"


def _farm_tick(db, monkeypatch, cpu_slots=55):
    monkeypatch.setattr("dubstudio.cloud.health", lambda kind="cpu": {
        "workers": {"idle": 0, "running": 30}, "jobs": {"inProgress": 30, "inQueue": 0}})
    from dubstudio import cloud
    cloud._health_memo.clear()
    monkeypatch.setattr("dubstudio.cloud.holds_cpu_machine",
                        lambda step: step in ("lip_gpu", "mksrt_src", "render"))
    monkeypatch.setattr("dubstudio.cloud.stretch", lambda name: False)
    monkeypatch.setattr("dubstudio.cloud.factory_queue_full", lambda kind="cpu": False)
    monkeypatch.setattr("dubstudio.cloud.chain_wanted", lambda: False)
    monkeypatch.setattr("dubstudio.cloud.cpu_send_weight",
                        lambda step, message="": 0 if "on a machine" in (message or "") else (8 if step == "lip_gpu" else 1))
    monkeypatch.setattr("dubstudio.runner.envfile.number",
                        lambda k, d=0: 8 if k == "DUBSTUDIO_PACK_AT_ONCE" else d)
    monkeypatch.setattr("dubstudio.runner.cfg", type("C", (), {"cpu_slots": cpu_slots, "gpu_slots": 1})())
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._maybe_daily_cleanup = lambda: None
    r._tick_link_imports = lambda: None
    r._recover_missing_work = lambda: None
    r._enforce_cap = lambda: None
    r.start_next = lambda: None
    r._work_ready_to_start = lambda j: True
    started = []

    class FakeThread:
        def __init__(self, target, args, daemon=True, name=None):
            self.args = args
        def start(self):
            started.append(self.args[0])

    monkeypatch.setattr(threading, "Thread", FakeThread)
    r._tick()
    return started


def test_unused_render_slots_also_start_sheet_work(tmp_path, monkeypatch):
    """13–30 other visits must not freeze leftover boxes that renders are not using."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    for n in range(30):
        eid = _ep(db, sid, tmp_path, n, "processing")
        db.insert("jobs", episode_id=eid, run=1, step="mksrt_src", ord=1, status="running",
                  needs=[], resource="cpu", message="on a machine")
    extra = _ep(db, sid, tmp_path, 40, "processing")
    extra_job = db.insert("jobs", episode_id=extra, run=1, step="mksrt_src", ord=1, status="waiting",
                          needs=[], resource="cpu")
    render_ep = _ep(db, sid, tmp_path, 50, "processing")
    render_job = db.insert("jobs", episode_id=render_ep, run=1, step="render", ord=1, status="waiting",
                           needs=[], resource="cpu")
    started = _farm_tick(db, monkeypatch)
    assert render_job in started
    assert extra_job in started


def test_story_beat_wait_does_not_eat_pack_slots(tmp_path, monkeypatch):
    """God Seed analyze waiting on story-beat used to start+bounce and fill PACK_AT_ONCE."""
    import json
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    monkeypatch.setattr("dubstudio.cloud.stretch", lambda name: name == "match")
    monkeypatch.setattr("dubstudio.cloud.holds_cpu_machine",
                        lambda step: step in ("analyze", "scene_edit", "mksrt_dub"))
    monkeypatch.setattr("dubstudio.cloud.factory_queue_full", lambda kind="cpu": False)
    monkeypatch.setattr("dubstudio.cloud.cpu_send_weight", lambda step, message="": 1)
    monkeypatch.setattr("dubstudio.runner.envfile.number",
                        lambda k, d=0: 3 if k == "DUBSTUDIO_PACK_AT_ONCE" else d)
    monkeypatch.setattr("dubstudio.runner.cfg", type("C", (), {"cpu_slots": 30, "gpu_slots": 1})())
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    blocked = []
    for n in (1, 2, 3):
        w = tmp_path / f"w{n}"
        w.mkdir()
        (w / "story_beat.json").write_text(json.dumps({
            "ok": False, "proceed": False, "matching_pct": 40, "unmatching_pct": 60,
        }))
        eid = db.insert("episodes", show_id=sid, number=n, status="processing",
                        work_dir=str(w), output_dir=str(tmp_path / f"o{n}"))
        db.insert("jobs", episode_id=eid, run=1, step="story_beat", ord=1, status="done",
                  needs=[], resource="none")
        db.insert("jobs", episode_id=eid, run=1, step="analyze", ord=2, status="waiting",
                  needs=["story_beat"], resource="cpu",
                  params={"cmd": ["analyze"], "ctx": {"W": str(w)}})
        blocked.append(eid)
    ready = db.insert("episodes", show_id=sid, number=4, status="processing",
                      work_dir=str(tmp_path / "w4"), output_dir=str(tmp_path / "o4"))
    scene = db.insert("jobs", episode_id=ready, run=1, step="scene_edit", ord=1, status="waiting",
                      needs=[], resource="cpu")
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._maybe_daily_cleanup = lambda: None
    r._tick_link_imports = lambda: None
    r._recover_missing_work = lambda: None
    r._enforce_cap = lambda: None
    r.start_next = lambda: None
    r._work_ready_to_start = lambda j: True
    started = []

    class FakeThread:
        def __init__(self, target, args, daemon=True, name=None):
            self.args = args
        def start(self):
            started.append(self.args[0])

    monkeypatch.setattr(threading, "Thread", FakeThread)
    r._tick()
    assert started == [scene]
    for eid in blocked:
        assert db.one("SELECT status FROM jobs WHERE episode_id=? AND step='analyze'",
                      (eid,))["status"] == "waiting"
        assert db.one("SELECT status FROM jobs WHERE episode_id=? AND step='story_beat'",
                      (eid,))["status"] == "needs_input"


def test_story_beat_gate_frees_the_cap(tmp_path, monkeypatch):
    """An episode parked on story-beat must leave Processing so the next queued episode starts."""
    import json
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    monkeypatch.setattr("dubstudio.cloud.stretch", lambda name: name == "match")
    monkeypatch.setattr("dubstudio.cloud.holds_cpu_machine", lambda step: step == "analyze")
    monkeypatch.setattr("dubstudio.cloud.factory_queue_full", lambda kind="cpu": False)
    monkeypatch.setattr("dubstudio.runner.envfile.number",
                        lambda k, d=0: 1 if k == "MAX_ACTIVE_EPISODES" else d)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    w = tmp_path / "w1"
    w.mkdir()
    (w / "story_beat.json").write_text(json.dumps({
        "ok": False, "proceed": False, "matching_pct": 51, "unmatching_pct": 49,
    }))
    gate = db.insert("episodes", show_id=sid, number=1, status="processing",
                     work_dir=str(w), output_dir=str(tmp_path / "o1"))
    db.insert("jobs", episode_id=gate, run=1, step="story_beat", ord=1, status="done",
              needs=[], resource="none")
    db.insert("jobs", episode_id=gate, run=1, step="analyze", ord=2, status="waiting",
              needs=["story_beat"], resource="cpu",
              params={"cmd": ["analyze"], "ctx": {"W": str(w)}})
    nxt = db.insert("episodes", show_id=sid, number=2, status="queued",
                    work_dir=str(tmp_path / "w2"), output_dir=str(tmp_path / "o2"))
    db.update("episodes", nxt, queued=1.0, resume=1)
    db.insert("jobs", episode_id=nxt, run=1, step="render", ord=1, status="waiting",
              needs=[], resource="cpu")
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._maybe_daily_cleanup = lambda: None
    r._tick_link_imports = lambda: None
    r._recover_missing_work = lambda: None
    r._enforce_cap = lambda: None
    r._work_ready_to_start = lambda j: True
    monkeypatch.setattr(threading, "Thread",
                        lambda *a, **k: type("T", (), {"start": lambda self: None})())
    r._tick()
    assert db.one("SELECT status FROM episodes WHERE id=?", (gate,))["status"] == "needs_input"
    assert db.one("SELECT status FROM jobs WHERE episode_id=? AND step='story_beat'",
                  (gate,))["status"] == "needs_input"
    assert db.one("SELECT status FROM episodes WHERE id=?", (nxt,))["status"] == "processing"


def test_tick_reaps_on_a_machine_rows_when_the_farm_is_empty(tmp_path, monkeypatch):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    monkeypatch.setattr("dubstudio.cloud.health", lambda kind="cpu": {
        "workers": {"idle": 10, "running": 0}, "jobs": {"inProgress": 0, "inQueue": 0}})
    monkeypatch.setattr("dubstudio.runner.envfile.number",
                        lambda k, d=0: 0 if k == "DUBSTUDIO_EMPTY_FARM_SECONDS" else d)
    from dubstudio import cloud
    cloud._health_memo.clear()
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    eid = _ep(db, sid, tmp_path, 13, "processing")
    jid = db.insert("jobs", episode_id=eid, run=1, step="render", ord=1, status="running",
                    needs=[], resource="cpu", message="render tail: on a machine", started=now())
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._maybe_daily_cleanup = lambda: None
    r._tick_link_imports = lambda: None
    r._recover_missing_work = lambda: None
    r._enforce_cap = lambda: None
    r.start_next = lambda: None
    r._job_threads[jid] = type("T", (), {"is_alive": lambda self: True})()
    r._cpu_farm_empty_since = 0
    r._tick()
    row = db.one("SELECT status, message FROM jobs WHERE id=?", (jid,))
    assert row["status"] == "waiting"
    assert "farm empty" in row["message"]


def test_yield_parks_extra_lip_waiters(tmp_path, monkeypatch):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    monkeypatch.setattr("dubstudio.runner.envfile.number", lambda k, d=0: {
        "MAX_ACTIVE_EPISODES": 8, "DUBSTUDIO_LIP_MAX_EPISODES": 2, "CLOUD_PIECES": 8,
        "DUBSTUDIO_CPU_SLOTS": 30,
    }.get(k, d))
    from dubstudio import cloud
    monkeypatch.setattr(cloud.envfile, "number", lambda k, d=0: {
        "DUBSTUDIO_LIP_MAX_EPISODES": 2, "CLOUD_PIECES": 8, "DUBSTUDIO_CPU_SLOTS": 30,
    }.get(k, d))
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    running = _ep(db, sid, tmp_path, 1, "processing")
    db.insert("jobs", episode_id=running, run=1, step="ingest", ord=1, status="done", needs=[], resource="none")
    db.insert("jobs", episode_id=running, run=1, step="lip_gpu", ord=2, status="running",
              needs=["ingest"], resource="none", message="on a machine")
    waiters = []
    for n in range(2, 6):
        eid = _ep(db, sid, tmp_path, n, "processing")
        db.insert("jobs", episode_id=eid, run=1, step="ingest", ord=1, status="done", needs=[], resource="none")
        db.insert("jobs", episode_id=eid, run=1, step="lip_gpu", ord=2, status="waiting",
                  needs=["ingest"], resource="none")
        waiters.append(eid)
    match = _ep(db, sid, tmp_path, 90, "queued")
    db.insert("jobs", episode_id=match, run=1, step="mksrt_src", ord=1, status="waiting",
              needs=[], resource="cpu")
    db.update("episodes", match, queued=100, resume=1)
    monkeypatch.setattr(Runner, "max_active", staticmethod(lambda: 8))
    r = Runner(db)
    r._yield_lip_waiters()
    still = [row["id"] for row in db.q(
        "SELECT id FROM episodes WHERE status='processing' ORDER BY number")]
    assert running in still
    assert still.count(waiters[0]) == 1
    parked = [w for w in waiters if db.one("SELECT status FROM episodes WHERE id=?", (w,))["status"] == "queued"]
    assert len(parked) == 3
    r.start_next()
    assert db.one("SELECT status FROM episodes WHERE id=?", (match,))["status"] == "processing"


def test_tick_starts_fetch_on_processing_and_ignores_review_leftovers(tmp_path, monkeypatch):
    """HIH 4-34: Processing fetch never started because _tick scanned hundreds of review waiting jobs."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    monkeypatch.setattr("dubstudio.cloud.holds_cpu_machine", lambda step: False)
    monkeypatch.setattr("dubstudio.cloud.factory_queue_full", lambda kind="cpu": False)
    monkeypatch.setattr("dubstudio.cloud.chain_wanted", lambda: False)
    monkeypatch.setattr("dubstudio.cloud.stretch", lambda name: False)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    live = _ep(db, sid, tmp_path, 4, "processing")
    fetch_id = db.insert("jobs", episode_id=live, run=1, step="fetch", ord=0, status="waiting",
                         needs=[], resource="none")
    parked = _ep(db, sid, tmp_path, 90, "review")
    leftover = db.insert("jobs", episode_id=parked, run=1, step="render", ord=2, status="waiting",
                         needs=["review"], resource="cpu")
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._maybe_daily_cleanup = lambda: None
    r._tick_link_imports = lambda: None
    r._hold_openrouter_hour = lambda: None
    r._recover_missing_work = lambda: None
    r._enforce_cap = lambda: None
    r._yield_lip_waiters = lambda: None
    r.start_next = lambda: None
    r._work_ready_to_start = lambda j: True
    started = []

    class FakeThread:
        def __init__(self, target, args, daemon=True, name=None):
            self.args = args
        def start(self):
            started.append(self.args[0])

    monkeypatch.setattr(threading, "Thread", FakeThread)
    r._tick()
    assert fetch_id in started
    assert leftover not in started
    assert db.one("SELECT status FROM jobs WHERE id=?", (leftover,))["status"] == "waiting"


def test_start_next_creates_at_most_one_from_scratch_run_per_call(tmp_path, monkeypatch):
    """Filling 30 from-scratch HIH eps in one start_next blocked fetch on every Processing row."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    a = _ep(db, sid, tmp_path, 4, "queued")
    b = _ep(db, sid, tmp_path, 5, "queued")
    db.update("episodes", a, queued=1.0, resume=None)
    db.update("episodes", b, queued=2.0, resume=None)
    r = Runner(db)
    r._keep_awake = lambda on: None
    made = []

    def fake_create(eid):
        made.append(eid)
        db.update("episodes", eid, status="processing", queued=None, resume=None)

    r.create_run = fake_create
    r.start_next()
    assert made == [a]
    assert db.one("SELECT status FROM episodes WHERE id=?", (a,))["status"] == "processing"
    assert db.one("SELECT status FROM episodes WHERE id=?", (b,))["status"] == "queued"


def test_other_cpu_packing_does_not_block_the_render_pool(tmp_path, monkeypatch):
    """3 lip/sheet tars packing used to eat PACK_AT_ONCE so render sat waiting next to 12 idle encode boxes."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    from dubstudio import cloud
    monkeypatch.setattr(cloud, "holds_cpu_machine", lambda step: step in ("lip_gpu", "mksrt_src", "render"))
    monkeypatch.setattr(cloud, "factory_queue_full", lambda kind="cpu": False)
    monkeypatch.setattr(cloud, "chain_wanted", lambda: False)
    monkeypatch.setattr(cloud, "stretch", lambda name: False)
    monkeypatch.setattr(cloud, "cpu_pools_split", lambda: True)
    monkeypatch.setattr(cloud, "kind_for", lambda step: "cpu_render" if step == "render" else "cpu")
    monkeypatch.setattr(cloud, "pack_kind", lambda step: "render" if step == "render" else "other")
    monkeypatch.setattr(cloud, "pack_limit", lambda kind: 3 if kind == "other" else 4)
    monkeypatch.setattr(cloud, "allow_cpu_send", lambda *a, **k: True)
    monkeypatch.setattr(cloud, "counts_against_cpu_slots", lambda step: step != "render")
    monkeypatch.setattr(cloud, "cpu_send_weight", lambda step, message="": 0)
    monkeypatch.setattr(cloud, "gpu_send_cap", lambda n: n)
    monkeypatch.setattr("dubstudio.runner.cfg", type("C", (), {"cpu_slots": 40, "gpu_slots": 1})())
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    for n in range(3):
        eid = _ep(db, sid, tmp_path, n, "processing")
        db.insert("jobs", episode_id=eid, run=1, step="mksrt_src", ord=1, status="running",
                  needs=[], resource="cpu", message="starting")
    render_ep = _ep(db, sid, tmp_path, 50, "processing")
    render_job = db.insert("jobs", episode_id=render_ep, run=1, step="render", ord=1, status="waiting",
                           needs=[], resource="cpu")
    started = _farm_tick(db, monkeypatch, cpu_slots=40)
    assert render_job in started


def test_gpu_waiting_for_a_machine_does_not_block_other_face_maps(tmp_path, monkeypatch):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    from dubstudio import cloud
    monkeypatch.setattr(cloud, "holds_cpu_machine", lambda step: False)
    monkeypatch.setattr(cloud, "factory_queue_full", lambda kind="cpu": False)
    monkeypatch.setattr(cloud, "chain_wanted", lambda: False)
    monkeypatch.setattr(cloud, "stretch", lambda name: False)
    monkeypatch.setattr(cloud, "pack_kind", lambda step: "gpu" if step == "facemap" else None)
    monkeypatch.setattr(cloud, "pack_limit", lambda kind: 4)
    monkeypatch.setattr(cloud, "gpu_send_cap", lambda n: 8)
    monkeypatch.setattr(cloud, "waiting_on_rented_cpu",
                        lambda message: "waiting for a free machine" in (message or "").lower()
                        or "on a machine" in (message or "").lower())
    monkeypatch.setattr("dubstudio.runner.cfg", type("C", (), {"cpu_slots": 40, "gpu_slots": 1})())
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    a = _ep(db, sid, tmp_path, 1, "processing")
    db.insert("jobs", episode_id=a, run=1, step="facemap", ord=1, status="running",
              needs=[], resource="gpu", message="this step: waiting for a free machine")
    b = _ep(db, sid, tmp_path, 2, "processing")
    b_job = db.insert("jobs", episode_id=b, run=1, step="facemap", ord=1, status="waiting",
                      needs=[], resource="gpu")
    started = _farm_tick(db, monkeypatch, cpu_slots=40)
    assert b_job in started


def test_move_to_front_changes_only_the_named_episodes(tmp_path, monkeypatch):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    run = _ep(db, sid, tmp_path, 1, "processing")
    a, b, c, d = [_ep(db, sid, tmp_path, n, "queued") for n in (2, 3, 4, 5)]
    for t, e in enumerate((a, b, c, d)):
        db.update("episodes", e, queued=100.0 + t, resume=1 if e == d else None)
    r = Runner(db)
    r._keep_awake = lambda on: None
    r.start_next = lambda: None
    assert r.move_to_front([d, run, b])["moved"] == [d, run, b]
    assert [x["id"] for x in db.q("SELECT id FROM episodes WHERE status='queued' ORDER BY queued, id")] == [d, b, a, c]
    assert db.one("SELECT status FROM episodes WHERE id=?", (run,))["status"] == "processing"
    assert db.one("SELECT resume FROM episodes WHERE id=?", (d,))["resume"] == 1
    assert [db.one("SELECT queued FROM episodes WHERE id=?", (e,))["queued"] for e in (a, c)] == [100.0, 102.0]


def test_episode_status_is_the_same_with_one_light_query(tmp_path, monkeypatch):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    r = Runner(db)
    r._keep_awake = lambda on: None
    r.start_next = lambda: None
    r._cloud_upload = lambda eid: None
    monkeypatch.setattr("dubstudio.runner.storage.clean_scratch", lambda *a, **k: None)
    cases = [("processing", [("a", "done"), ("b", "skipped")], "done"), ("failed", [("a", "waiting"), ("b", "failed")], "processing"),
             ("processing", [("a", "done"), ("review", "needs_input")], "review"),
             ("review", [("lip", "needs_input"), ("review", "needs_input")], "needs_input"),
             ("processing", [("a", "failed"), ("b", "blocked")], "failed"), ("review", [("a", "running"), ("b", "failed")], "processing"),
             ("processing", [("a", "done"), ("b", "cancelled")], "cancelled"), ("review", [], "review")]
    ids = []
    for n, (st, jobs, _new) in enumerate(cases, 1):
        e = _ep(db, sid, tmp_path, n, st); ids.append(e)
        for k, (step, js) in enumerate(jobs):
            _job(db, e, step, js, k)
    r._episode_status()
    assert [db.one("SELECT status FROM episodes WHERE id=?", (e,))["status"] for e in ids] == [c[2] for c in cases]


def test_a_front_episode_keeps_its_place_when_it_is_parked(tmp_path, monkeypatch):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    first, other, line = (_ep(db, sid, tmp_path, n, s) for n, s in ((9, "processing"), (1, "processing"), (2, "queued")))
    db.update("episodes", line, queued=now())
    r = Runner(db)
    r.move_to_front([first])
    r._park(first, queued_at=r._behind_the_line())
    r._park(other, queued_at=r._behind_the_line())
    assert [e["id"] for e in db.q("SELECT id FROM episodes WHERE status='queued' ORDER BY queued, id")] == [first, line, other]
    # only front episodes in the line: a parked one still gets a time, not a front place
    db.update("episodes", line, status="done")
    db.update("episodes", other, status="done")
    assert r._behind_the_line() >= r.FRONT


def test_a_finished_episode_is_not_sent_back_to_the_line_before_publish(tmp_path, monkeypatch):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    monkeypatch.setattr("dubstudio.episode_cpu.one_cpu_on", lambda: True)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    ended, tidy, unsent = (_ep(db, sid, tmp_path, n, "processing") for n in (1, 2, 3))
    for eid, steps in ((ended, (("check", "done"), ("notes", "waiting"), ("publish", "waiting"), ("cleanup", "waiting"))),
                       (tidy, (("check", "done"), ("notes", "done"), ("publish", "running"), ("cleanup", "waiting"))),
                       (unsent, (("ingest", "done"), ("mksrt_dub", "waiting"), ("publish", "waiting")))):
        for i, (step, st) in enumerate(steps):
            _job(db, eid, step, st, i)
    Runner(db)._yield_unsent_visits()
    st = {e["id"]: e["status"] for e in db.q("SELECT id, status FROM episodes")}
    assert (st[ended], st[tidy], st[unsent]) == ("processing", "processing", "queued")


def test_a_lock_check_without_an_answer_is_cut_and_taken_again(tmp_path, monkeypatch):
    """The database never answers: the check must end by itself, not stand still."""
    import socket
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    r = Runner(DB(tmp_path / "t.db"))
    ours, theirs = socket.socketpair()

    class Conn:
        def fileno(self):
            return ours.fileno()

        def execute(self, sql):
            if not ours.recv(1):
                raise OSError("connection closed")

    r.db.url = "postgresql://nobody@127.0.0.1:1/none"
    r._lead_conn, r._lead_checked, r.LEAD_STUCK_S = Conn(), 0, 0.2
    got = []
    th = threading.Thread(target=lambda: got.append(r._is_leader()), daemon=True)
    th.start(); th.join(0.1)
    assert th.is_alive() and not r._free_stuck_lead()      # not stuck long enough yet
    th.join(0.3)
    assert r._free_stuck_lead()
    th.join(15)
    assert got == [False] and r._lead_conn is None and r._lead_asked is None
    theirs.close()
