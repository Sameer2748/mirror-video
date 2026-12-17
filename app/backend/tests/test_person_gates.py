"""Person gates (black-gap review, Check matching) must free max_active for CPU/GPU/render work."""
import threading

from dubstudio.db import DB
from dubstudio.runner import Runner


def _show(db, tmp_path):
    return db.insert("shows", name="S", code="S", folder=str(tmp_path), profile={})


def _ep(db, sid, tmp_path, number, status="processing"):
    return db.insert("episodes", show_id=sid, number=number, status=status,
                     work_dir=str(tmp_path / f"w{number}"), output_dir=str(tmp_path / f"o{number}"))


def _job(db, eid, step, status, resource="cpu", message="", needs=None):
    return db.insert("jobs", episode_id=eid, run=1, step=step, ord=1, status=status,
                     needs=needs or [], resource=resource, message=message)


def _runner(db, monkeypatch, max_active=2):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    monkeypatch.setattr("dubstudio.runner.envfile.number",
                        lambda k, d=0: max_active if k == "MAX_ACTIVE_EPISODES" else d)
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._maybe_daily_cleanup = lambda: None
    r._tick_link_imports = lambda: None
    r._hold_openrouter_hour = lambda: None
    r._recover_missing_work = lambda: None
    r._work_ready_to_start = lambda j: True
    monkeypatch.setattr(threading, "Thread",
                        lambda *a, **k: type("T", (), {"start": lambda self: None})())
    return r


def test_person_gate_kind_covers_cpu_gpu_render_combinations(tmp_path, monkeypatch):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    from dubstudio import cloud
    monkeypatch.setattr(cloud, "holds_cpu_machine",
                        lambda step: step in ("lip_gpu", "sheet", "render", "mksrt_src"))
    db = DB(tmp_path / "t.db")
    r = Runner(db)
    cases = [
        ("black-gap review, render waiting",
         [{"step": "review", "status": "needs_input", "message": "black gap in the cut: fill it", "resource": "none"},
          {"step": "render", "status": "waiting", "message": "", "resource": "cpu"}],
         "review"),
        ("ready-for-review no gap message",
         [{"step": "review", "status": "needs_input", "message": "ready for review", "resource": "none"},
          {"step": "check", "status": "waiting", "message": "", "resource": "cpu"}],
         "review"),
        ("check matching only",
         [{"step": "decisions", "status": "needs_input", "message": "check matching", "resource": "none"},
          {"step": "sheet", "status": "waiting", "message": "", "resource": "cpu"}],
         "needs_input"),
        ("story-beat gate, analyze waiting",
         [{"step": "story_beat", "status": "needs_input", "message": "story beat", "resource": "none"},
          {"step": "analyze", "status": "waiting", "message": "", "resource": "cpu"}],
         "needs_input"),
        ("lip still packing — keep the slot",
         [{"step": "review", "status": "needs_input", "message": "black gap", "resource": "none"},
          {"step": "lip_gpu", "status": "running", "message": "starting", "resource": "cpu"}],
         None),
        ("lip on a machine — keep the slot",
         [{"step": "review", "status": "needs_input", "message": "black gap", "resource": "none"},
          {"step": "lip_gpu", "status": "running", "message": "0 of 8 pieces: 8 on a machine", "resource": "cpu"}],
         None),
        ("render packing — keep the slot",
         [{"step": "review", "status": "needs_input", "message": "black gap", "resource": "none"},
          {"step": "render", "status": "running", "message": "sending the files to a rented machine", "resource": "cpu"}],
         None),
        ("render already on the 12-box pool — keep ticking that watch",
         [{"step": "review", "status": "needs_input", "message": "black gap", "resource": "none"},
          {"step": "render", "status": "running", "message": "render tail: on a machine", "resource": "cpu"}],
         None),
        ("GPU face map packing — keep the slot",
         [{"step": "review", "status": "needs_input", "message": "black gap", "resource": "none"},
          {"step": "facemap", "status": "running", "message": "starting", "resource": "gpu"}],
         None),
        ("GPU waiting for a machine — still our tick",
         [{"step": "review", "status": "needs_input", "message": "black gap", "resource": "none"},
          {"step": "facemap", "status": "running", "message": "this step: waiting for a free machine", "resource": "gpu"}],
         None),
        ("sheet waiting, no gate — not a person gate",
         [{"step": "sheet", "status": "waiting", "message": "", "resource": "cpu"}],
         None),
        ("review + GPU waiting job status waiting (not running) — free the slot",
         [{"step": "review", "status": "needs_input", "message": "black gap", "resource": "none"},
          {"step": "facemap", "status": "waiting", "message": "", "resource": "gpu"},
          {"step": "render", "status": "waiting", "message": "", "resource": "cpu"}],
         "review"),
        ("one CPU waiting for review — free the slot",
         [{"step": "sheet", "status": "running", "message": "STEP wait_review", "resource": "cpu"},
          {"step": "review", "status": "needs_input", "message": "ready for review: open the editor", "resource": "none"},
          {"step": "render", "status": "waiting", "message": "", "resource": "cpu"}],
         "review"),
        ("sheet parked after the review hold is saved",
         [{"step": "sheet", "status": "needs_input", "message": "ready for review: open the editor", "resource": "cpu"},
          {"step": "review", "status": "needs_input", "message": "ready for review: open the editor", "resource": "none"},
          {"step": "render", "status": "waiting", "message": "", "resource": "cpu"}],
         "review"),
        ("failed visit is not a person gate",
         [{"step": "review", "status": "needs_input", "message": "black gap", "resource": "none"},
          {"step": "sheet", "status": "failed", "message": "boom", "resource": "cpu"}],
         None),
    ]
    for name, jobs, want in cases:
        got = r._person_gate_kind(jobs)
        assert got == want, name


def test_black_gap_review_leaves_processing_and_starts_queued_cpu_work(tmp_path, monkeypatch):
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    gate = _ep(db, sid, tmp_path, 1)
    _job(db, gate, "lip_gpu", "done")
    _job(db, gate, "review", "needs_input", resource="none",
         message="black gap in the cut: fill it in the editor, then press Render")
    _job(db, gate, "render", "waiting")
    nxt = _ep(db, sid, tmp_path, 2, "queued")
    db.update("episodes", nxt, queued=1.0, resume=1)
    sheet = _job(db, nxt, "sheet", "waiting")
    r = _runner(db, monkeypatch, max_active=1)
    r._tick()
    assert db.one("SELECT status FROM episodes WHERE id=?", (gate,))["status"] == "review"
    assert db.one("SELECT status FROM episodes WHERE id=?", (nxt,))["status"] == "processing"
    assert gate not in r.active_episodes()
    assert nxt in r.active_episodes()
    assert db.one("SELECT status FROM jobs WHERE id=?", (sheet,))["status"] == "running"


def test_black_gap_does_not_stop_a_live_gpu_or_render(tmp_path, monkeypatch):
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    gpu_ep = _ep(db, sid, tmp_path, 1)
    _job(db, gpu_ep, "review", "needs_input", resource="none", message="black gap")
    _job(db, gpu_ep, "facemap", "running", resource="gpu", message="starting")
    rend_ep = _ep(db, sid, tmp_path, 2)
    _job(db, rend_ep, "review", "needs_input", resource="none", message="black gap")
    _job(db, rend_ep, "render", "running", message="this step: on a machine")
    r = _runner(db, monkeypatch, max_active=2)
    r.start_next = lambda: None
    r._enforce_cap = lambda: None
    r._release_person_gates()
    assert db.one("SELECT status FROM episodes WHERE id=?", (gpu_ep,))["status"] == "processing"
    assert db.one("SELECT status FROM episodes WHERE id=?", (rend_ep,))["status"] == "processing"
    assert set(r.active_episodes()) == {gpu_ep, rend_ep}


def test_twenty_black_gap_reviews_free_all_slots_for_the_line(tmp_path, monkeypatch):
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    gates = []
    for n in range(20):
        eid = _ep(db, sid, tmp_path, n)
        _job(db, eid, "review", "needs_input", resource="none", message="black gap in the cut")
        _job(db, eid, "render", "waiting")
        gates.append(eid)
    queued = []
    for n in range(20, 24):
        eid = _ep(db, sid, tmp_path, n, "queued")
        db.update("episodes", eid, queued=float(n), resume=1)
        _job(db, eid, "mksrt_src", "waiting")
        queued.append(eid)
    r = _runner(db, monkeypatch, max_active=20)
    r._tick()
    for eid in gates:
        assert db.one("SELECT status FROM episodes WHERE id=?", (eid,))["status"] == "review"
        assert eid not in r.active_episodes()
    started = [db.one("SELECT status FROM episodes WHERE id=?", (eid,))["status"] for eid in queued]
    assert started == ["processing"] * 4
    assert set(queued) <= set(r.active_episodes())


def test_mixed_farm_keeps_real_work_and_drops_only_gates(tmp_path, monkeypatch):
    """Lip + render + GPU stay; black-gap review yields; queued sheet is pulled in."""
    from dubstudio import cloud
    monkeypatch.setattr(cloud, "holds_cpu_machine",
                        lambda step: step in ("lip_gpu", "sheet", "render", "mksrt_src"))
    monkeypatch.setattr(cloud, "factory_queue_full", lambda kind="cpu": False)
    monkeypatch.setattr(cloud, "stretch", lambda name: False)
    monkeypatch.setattr(cloud, "chain_wanted", lambda: False)
    monkeypatch.setattr(cloud, "allow_cpu_send", lambda *a, **k: True)
    monkeypatch.setattr(cloud, "pack_kind",
                        lambda step: {"render": "render", "facemap": "gpu", "lip_gpu": "other", "sheet": "other"}.get(step))
    monkeypatch.setattr(cloud, "pack_limit", lambda kind: 4)
    monkeypatch.setattr(cloud, "gpu_send_cap", lambda n: 8)
    monkeypatch.setattr("dubstudio.runner.cfg", type("C", (), {"cpu_slots": 40, "gpu_slots": 4})())
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    lip = _ep(db, sid, tmp_path, 1)
    _job(db, lip, "lip_gpu", "running", message="0 of 8 pieces: 8 on a machine")
    rend = _ep(db, sid, tmp_path, 2)
    _job(db, rend, "render", "running", message="this step: on a machine")
    gpu = _ep(db, sid, tmp_path, 3)
    _job(db, gpu, "facemap", "running", resource="gpu", message="this step: on a machine")
    gap = _ep(db, sid, tmp_path, 4)
    _job(db, gap, "review", "needs_input", resource="none", message="black gap in the cut")
    _job(db, gap, "render", "waiting")
    nxt = _ep(db, sid, tmp_path, 5, "queued")
    db.update("episodes", nxt, queued=1.0, resume=1)
    sheet = _job(db, nxt, "sheet", "waiting")
    r = _runner(db, monkeypatch, max_active=4)
    r._tick()
    assert db.one("SELECT status FROM episodes WHERE id=?", (gap,))["status"] == "review"
    assert db.one("SELECT status FROM episodes WHERE id=?", (nxt,))["status"] == "processing"
    assert db.one("SELECT status FROM jobs WHERE id=?", (sheet,))["status"] == "running"
    assert set(r.active_episodes()) == {lip, rend, gpu, nxt}
