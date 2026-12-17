"""Split max_active: render/GPU must not block the 40 other-CPU queue."""
import threading

from dubstudio.db import DB
from dubstudio.runner import Runner


def _show(db, tmp_path):
    return db.insert("shows", name="S", code="S", folder=str(tmp_path), profile={})


def _ep(db, sid, tmp_path, number, status="processing"):
    return db.insert("episodes", show_id=sid, number=number, status=status,
                     work_dir=str(tmp_path / f"w{number}"), output_dir=str(tmp_path / f"o{number}"))


def _job(db, eid, step, status, resource="cpu", message="", ord=1, needs=None):
    return db.insert("jobs", episode_id=eid, run=1, step=step, ord=ord, status=status,
                     needs=needs or [], resource=resource, message=message)


def _split(monkeypatch):
    from dubstudio import cloud
    settings = {"RUNPOD_API_KEY": "k", "RUNPOD_CPU_ENDPOINT": "cpu",
                "RUNPOD_CPU_RENDER_ENDPOINT": "rnd", "RUNPOD_GPU_ENDPOINT": "gpu", "CLOUD_STEPS": "all"}
    monkeypatch.setattr(cloud.envfile, "get", lambda k, d=None: settings.get(k, d))
    monkeypatch.setattr(cloud.envfile, "number", lambda k, d=0: {
        "CLOUD_PIECES": 8, "DUBSTUDIO_CPU_WORKERS": 40, "DUBSTUDIO_RENDER_MAX": 12,
        "MAX_ACTIVE_EPISODES": 4, "DUBSTUDIO_LIP_MAX_EPISODES": 3, "DUBSTUDIO_OTHER_RESERVE": 16,
    }.get(k, d) if k in {
        "CLOUD_PIECES", "DUBSTUDIO_CPU_WORKERS", "DUBSTUDIO_RENDER_MAX",
        "MAX_ACTIVE_EPISODES", "DUBSTUDIO_LIP_MAX_EPISODES", "DUBSTUDIO_OTHER_RESERVE",
    } else d)
    monkeypatch.setattr(cloud, "holds_cpu_machine",
                        lambda step: step in ("lip_gpu", "sheet", "mksrt_src", "mksrt_dub", "analyze", "render"))
    monkeypatch.setattr(cloud, "gpu_send_cap", lambda n=1: 8)
    monkeypatch.setattr("dubstudio.runner.envfile.number", lambda k, d=0: {
        "MAX_ACTIVE_EPISODES": 4, "DUBSTUDIO_CREATE_RUNS_PER_TICK": 8,
    }.get(k, d) if k in ("MAX_ACTIVE_EPISODES", "DUBSTUDIO_CREATE_RUNS_PER_TICK") else d)
    monkeypatch.setattr("dubstudio.runner.cfg", type("C", (), {"cpu_slots": 40, "gpu_slots": 4})())


def _runner(db, monkeypatch):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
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


def test_farm_lane_names(monkeypatch):
    _split(monkeypatch)
    from dubstudio import cloud
    assert cloud.farm_lane("sheet") == "other"
    assert cloud.farm_lane("lip_gpu") == "other"
    assert cloud.farm_lane("render") == "render"
    assert cloud.farm_lane("check") == "render"
    assert cloud.farm_lane("facemap") == "gpu"
    assert cloud.farm_lane("publish") is None
    assert cloud.farm_lane("cleanup") is None
    assert cloud.farm_lane("notes") is None


def test_empty_other_slots_fill_from_queued_sheet(tmp_path, monkeypatch):
    """14-of-20 with 4 queued sheet (resume) must start all 4 in one start_next."""
    _split(monkeypatch)
    monkeypatch.setattr("dubstudio.runner.envfile.number", lambda k, d=0: {
        "MAX_ACTIVE_EPISODES": 20, "DUBSTUDIO_CREATE_RUNS_PER_TICK": 1,
    }.get(k, d) if k in ("MAX_ACTIVE_EPISODES", "DUBSTUDIO_CREATE_RUNS_PER_TICK") else d)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    for n in range(14):
        eid = _ep(db, sid, tmp_path, n)
        _job(db, eid, "lip_gpu", "running", message="0 of 8 pieces: 8 on a machine")
    queued = []
    for n in range(14, 18):
        eid = _ep(db, sid, tmp_path, n, "queued")
        db.update("episodes", eid, queued=float(n), resume=1)
        _job(db, eid, "sheet", "waiting")
        queued.append(eid)
    r = _runner(db, monkeypatch)
    r._enforce_cap = lambda: None
    r.start_next()
    for eid in queued:
        assert db.one("SELECT status FROM episodes WHERE id=?", (eid,))["status"] == "processing"


def test_renders_do_not_block_queued_sheet_on_the_other_pool(tmp_path, monkeypatch):
    """8 encode tails on the 12-box pool + max_active 4 must still start sheet on the 40."""
    _split(monkeypatch)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    for n in range(8):
        eid = _ep(db, sid, tmp_path, n)
        _job(db, eid, "render", "running", message="this step: on a machine")
    for n in range(8, 11):
        eid = _ep(db, sid, tmp_path, n)
        _job(db, eid, "lip_gpu", "running", message="0 of 8 pieces: 8 on a machine")
    nxt = _ep(db, sid, tmp_path, 99, "queued")
    db.update("episodes", nxt, queued=1.0, resume=1)
    _job(db, nxt, "sheet", "waiting")
    r = _runner(db, monkeypatch)
    r._enforce_cap = lambda: None
    r.start_next()
    assert db.one("SELECT status FROM episodes WHERE id=?", (nxt,))["status"] == "processing"
    assert r._lane_count("render") == 8
    assert r._lane_count("other") == 4  # 3 lips + sheet


def test_gpu_face_maps_do_not_block_whisper(tmp_path, monkeypatch):
    _split(monkeypatch)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    for n in range(4):
        eid = _ep(db, sid, tmp_path, n)
        _job(db, eid, "facemap", "running", resource="gpu", message="this step: on a machine")
    nxt = _ep(db, sid, tmp_path, 50, "queued")
    db.update("episodes", nxt, queued=1.0, resume=1)
    _job(db, nxt, "mksrt_dub", "waiting")
    r = _runner(db, monkeypatch)
    r._enforce_cap = lambda: None
    r.start_next()
    assert db.one("SELECT status FROM episodes WHERE id=?", (nxt,))["status"] == "processing"


def test_queued_sheet_is_not_skipped_as_a_fourth_lip(tmp_path, monkeypatch):
    """lip_gpu waiting (ingest already done) must not park a live sheet behind LIP_MAX."""
    _split(monkeypatch)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    for n in range(3):
        eid = _ep(db, sid, tmp_path, n)
        _job(db, eid, "lip_gpu", "running", message="0 of 8 pieces: 8 on a machine")
    nxt = _ep(db, sid, tmp_path, 203, "queued")
    db.update("episodes", nxt, queued=1.0, resume=1)
    _job(db, nxt, "sheet", "waiting", ord=14)
    _job(db, nxt, "lip_gpu", "waiting", resource="none", ord=16)
    r = _runner(db, monkeypatch)
    r._enforce_cap = lambda: None
    assert r._lip_budget_full() is True
    assert r._lip_only_episode(nxt) is False
    r.start_next()
    assert db.one("SELECT status FROM episodes WHERE id=?", (nxt,))["status"] == "processing"


def test_queued_sheet_ignores_later_waiting_face_map(tmp_path, monkeypatch):
    """Odyssey 203: leftover facemap/render waiting rows must not take the GPU/render lane."""
    _split(monkeypatch)
    from dubstudio import cloud
    monkeypatch.setattr(cloud, "gpu_send_cap", lambda n=1: 4)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    for n in range(4):
        eid = _ep(db, sid, tmp_path, n)
        _job(db, eid, "facemap", "running", resource="gpu", message="this step: on a machine")
    nxt = _ep(db, sid, tmp_path, 203, "queued")
    db.update("episodes", nxt, queued=1.0, resume=1)
    _job(db, nxt, "facemap", "waiting", resource="gpu", ord=20)
    _job(db, nxt, "render", "waiting", ord=30)
    _job(db, nxt, "lip_gpu", "waiting", resource="none", ord=10)
    _job(db, nxt, "sheet", "waiting", ord=5)
    r = _runner(db, monkeypatch)
    r._enforce_cap = lambda: None
    assert r._episode_lane(nxt) == "other"
    r.start_next()
    assert db.one("SELECT status FROM episodes WHERE id=?", (nxt,))["status"] == "processing"


def test_other_cap_still_stops_a_21st_sheet(tmp_path, monkeypatch):
    _split(monkeypatch)
    monkeypatch.setattr("dubstudio.runner.envfile.number", lambda k, d=0: {
        "MAX_ACTIVE_EPISODES": 4, "DUBSTUDIO_CREATE_RUNS_PER_TICK": 8,
    }.get(k, d) if k in ("MAX_ACTIVE_EPISODES", "DUBSTUDIO_CREATE_RUNS_PER_TICK") else d)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    for n in range(4):
        eid = _ep(db, sid, tmp_path, n)
        _job(db, eid, "sheet", "running", message="this step: on a machine")
    nxt = _ep(db, sid, tmp_path, 50, "queued")
    db.update("episodes", nxt, queued=1.0, resume=1)
    _job(db, nxt, "sheet", "waiting")
    r = _runner(db, monkeypatch)
    r._enforce_cap = lambda: None
    r.start_next()
    assert db.one("SELECT status FROM episodes WHERE id=?", (nxt,))["status"] == "queued"


def test_enforce_cap_does_not_park_renders_to_make_room_for_other_cap(tmp_path, monkeypatch):
    _split(monkeypatch)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    renders = []
    for n in range(8):
        eid = _ep(db, sid, tmp_path, n)
        _job(db, eid, "render", "running", message="this step: on a machine")
        renders.append(eid)
    r = _runner(db, monkeypatch)
    r._enforce_cap()
    for eid in renders:
        assert db.one("SELECT status FROM episodes WHERE id=?", (eid,))["status"] == "processing"


def test_tick_does_not_fetch_work_for_queued_jobs(tmp_path, monkeypatch):
    """Queued sheet must not R2-fetch before start_next, or the line never moves."""
    _split(monkeypatch)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    eid = _ep(db, sid, tmp_path, 203, "queued")
    db.update("episodes", eid, queued=1.0, resume=1)
    _job(db, eid, "sheet", "waiting", ord=5)
    r = _runner(db, monkeypatch)
    r._enforce_cap = lambda: None
    called = []
    r._work_ready_to_start = lambda j: called.append(j["id"]) or True
    r._tick()
    assert called == []
    assert db.one("SELECT status FROM episodes WHERE id=?", (eid,))["status"] == "processing"


def test_tick_starts_sheet_while_renders_and_gpus_are_busy(tmp_path, monkeypatch):
    _split(monkeypatch)
    from dubstudio import cloud
    monkeypatch.setattr(cloud, "factory_queue_full", lambda kind="cpu": False)
    monkeypatch.setattr(cloud, "stretch", lambda name: False)
    monkeypatch.setattr(cloud, "chain_wanted", lambda: False)
    monkeypatch.setattr(cloud, "allow_cpu_send", lambda *a, **k: True)
    monkeypatch.setattr(cloud, "pack_kind", lambda step: {
        "render": "render", "facemap": "gpu", "sheet": "other", "lip_gpu": "other",
    }.get(step))
    monkeypatch.setattr(cloud, "pack_limit", lambda kind: 8)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    for n in range(3):
        eid = _ep(db, sid, tmp_path, n)
        _job(db, eid, "render", "running", message="this step: on a machine")
    gpu = _ep(db, sid, tmp_path, 10)
    _job(db, gpu, "facemap", "running", resource="gpu", message="this step: on a machine")
    sheet_ep = _ep(db, sid, tmp_path, 20)
    sheet = _job(db, sheet_ep, "sheet", "waiting")
    r = _runner(db, monkeypatch)
    r._enforce_cap = lambda: None
    r.start_next = lambda: None
    r._tick()
    assert db.one("SELECT status FROM jobs WHERE id=?", (sheet,))["status"] == "running"


def test_tick_starts_whisper_when_lip_queue_has_no_idle_but_pool_can_scale(tmp_path, monkeypatch):
    """TBK Whisper sat waiting while 3 lips had IN_QUEUE and idle=0, pool still under 40."""
    _split(monkeypatch)
    from dubstudio import cloud
    monkeypatch.setattr(cloud, "health_cached", lambda kind="cpu", ttl=5: {
        "workers": {"idle": 0, "running": 12}, "jobs": {"inQueue": 20}})
    monkeypatch.setattr(cloud, "stretch", lambda name: False)
    monkeypatch.setattr(cloud, "chain_wanted", lambda: False)
    monkeypatch.setattr(cloud, "allow_cpu_send", lambda *a, **k: True)
    monkeypatch.setattr(cloud, "pack_kind", lambda step: "other" if step in ("mksrt_dub", "lip_gpu") else None)
    monkeypatch.setattr(cloud, "pack_limit", lambda kind: 8)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    for n in range(3):
        eid = _ep(db, sid, tmp_path, n)
        _job(db, eid, "lip_gpu", "running",
             message="0 of 8 pieces: 2 on a machine, 6 waiting for a free machine")
    ep = _ep(db, sid, tmp_path, 211)
    _job(db, ep, "ingest", "done", ord=1, resource="none")
    whisper = _job(db, ep, "mksrt_dub", "waiting", ord=2)
    r = _runner(db, monkeypatch)
    r._enforce_cap = lambda: None
    r.start_next = lambda: None
    r._tick()
    assert db.one("SELECT status FROM jobs WHERE id=?", (whisper,))["status"] == "running"


def test_website_tail_does_not_rent_or_wait_for_a_cpu(monkeypatch):
    """CLOUD_STEPS=all used to send publish/cleanup as other-CPU jobs behind PACK_AT_ONCE."""
    from dubstudio import cloud
    settings = {"RUNPOD_API_KEY": "k", "RUNPOD_CPU_ENDPOINT": "cpu",
                "RUNPOD_CPU_RENDER_ENDPOINT": "rnd", "RUNPOD_GPU_ENDPOINT": "gpu", "CLOUD_STEPS": "all"}
    monkeypatch.setattr(cloud.envfile, "get", lambda k, d=None: settings.get(k, d))
    for step in ("notes", "publish", "cleanup", "fetch", "ingest", "review"):
        assert cloud.holds_cpu_machine(step) is False
        assert cloud.pack_kind(step) is None
        assert cloud.farm_lane(step) is None


def test_tick_starts_publish_while_sheet_packing_fills_the_other_farm(tmp_path, monkeypatch):
    """IMTS 95 / BTRDE 203: notes done, publish waiting 0/1, next episode parked until a CPU freed."""
    from dubstudio import cloud
    settings = {"RUNPOD_API_KEY": "k", "RUNPOD_CPU_ENDPOINT": "cpu",
                "RUNPOD_CPU_RENDER_ENDPOINT": "rnd", "RUNPOD_GPU_ENDPOINT": "gpu", "CLOUD_STEPS": "all"}
    monkeypatch.setattr(cloud.envfile, "get", lambda k, d=None: settings.get(k, d))
    monkeypatch.setattr(cloud.envfile, "number", lambda k, d=0: {
        "CLOUD_PIECES": 8, "DUBSTUDIO_CPU_WORKERS": 40, "DUBSTUDIO_RENDER_MAX": 12,
        "MAX_ACTIVE_EPISODES": 20, "DUBSTUDIO_PACK_AT_ONCE": 3,
    }.get(k, d) if k in {
        "CLOUD_PIECES", "DUBSTUDIO_CPU_WORKERS", "DUBSTUDIO_RENDER_MAX",
        "MAX_ACTIVE_EPISODES", "DUBSTUDIO_PACK_AT_ONCE",
    } else d)
    monkeypatch.setattr(cloud, "factory_queue_full", lambda kind="cpu": True)
    monkeypatch.setattr(cloud, "allow_cpu_send", lambda *a, **k: False)
    monkeypatch.setattr("dubstudio.runner.envfile.number", lambda k, d=0: {
        "MAX_ACTIVE_EPISODES": 20, "DUBSTUDIO_CREATE_RUNS_PER_TICK": 1,
    }.get(k, d) if k in ("MAX_ACTIVE_EPISODES", "DUBSTUDIO_CREATE_RUNS_PER_TICK") else d)
    monkeypatch.setattr("dubstudio.runner.cfg", type("C", (), {"cpu_slots": 3, "gpu_slots": 1})())
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    for n in range(3):
        eid = _ep(db, sid, tmp_path, n)
        _job(db, eid, "sheet", "running", message="packing files")
    ep = _ep(db, sid, tmp_path, 95)
    _job(db, ep, "check", "done", ord=1)
    _job(db, ep, "notes", "done", ord=2, resource="none")
    pub = _job(db, ep, "publish", "waiting", resource="cpu", ord=3)  # leftover resource=cpu
    _job(db, ep, "cleanup", "waiting", resource="cpu", ord=4)
    r = _runner(db, monkeypatch)
    r._enforce_cap = lambda: None
    r.start_next = lambda: None
    r._tick()
    assert db.one("SELECT status FROM jobs WHERE id=?", (pub,))["status"] == "running"


def test_publish_does_not_fill_the_other_episode_cap(tmp_path, monkeypatch):
    """After render+upload, the next sheet must start; publish is website work."""
    _split(monkeypatch)
    monkeypatch.setattr("dubstudio.runner.envfile.number", lambda k, d=0: {
        "MAX_ACTIVE_EPISODES": 4, "DUBSTUDIO_CREATE_RUNS_PER_TICK": 8,
    }.get(k, d) if k in ("MAX_ACTIVE_EPISODES", "DUBSTUDIO_CREATE_RUNS_PER_TICK") else d)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    for n in range(3):
        eid = _ep(db, sid, tmp_path, n)
        _job(db, eid, "sheet", "running", message="this step: on a machine")
    pub_ep = _ep(db, sid, tmp_path, 95)
    _job(db, pub_ep, "publish", "waiting", resource="none", ord=1)
    nxt = _ep(db, sid, tmp_path, 203, "queued")
    db.update("episodes", nxt, queued=1.0, resume=1)
    _job(db, nxt, "sheet", "waiting")
    r = _runner(db, monkeypatch)
    r._enforce_cap = lambda: None
    assert r._episode_lane(pub_ep) is None
    r.start_next()
    assert db.one("SELECT status FROM episodes WHERE id=?", (nxt,))["status"] == "processing"


def test_sheet_chip_blocked_on_lip_is_lip_only(tmp_path, monkeypatch):
    """Odyssey 203–219: UI says sheet, but sheet needs lip_merge, so the next CPU work is lip scan."""
    _split(monkeypatch)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    for n in range(3):
        eid = _ep(db, sid, tmp_path, n)
        _job(db, eid, "lip_gpu", "running", message="0 of 8 pieces: 8 on a machine")
    stuck = _ep(db, sid, tmp_path, 205)
    _job(db, stuck, "ingest", "done", ord=1, resource="none")
    _job(db, stuck, "sheet", "waiting", ord=14, needs=["decisions", "lip_merge"])
    _job(db, stuck, "lip_gpu", "waiting", resource="none", ord=16, needs=["ingest"])
    nxt = _ep(db, sid, tmp_path, 50, "queued")
    db.update("episodes", nxt, queued=1.0, resume=1)
    _job(db, nxt, "mksrt_dub", "waiting")
    r = _runner(db, monkeypatch)
    r._enforce_cap = lambda: None
    assert r._lip_only_episode(stuck) is True
    r._yield_lip_waiters()
    assert db.one("SELECT status FROM episodes WHERE id=?", (stuck,))["status"] == "queued"
    r.start_next()
    assert db.one("SELECT status FROM episodes WHERE id=?", (nxt,))["status"] == "processing"
