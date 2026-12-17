"""Elastic L40S planner: queue fills cleanup pods; idle extras stop; keep-1 never dies; Dub names ignored."""
import time

from dubstudio.cleanup import elastic, orchestrate, scheduler
from dubstudio.cleanup.schema import ensure
from dubstudio.db import DB


def _pod(name, status="RUNNING", pid=None, keep=None, ports=True):
    return {
        "id": pid or name,
        "name": name,
        "status": status,
        "keep": keep if keep is not None else name.endswith("keep-1"),
        "ports": [{"ip": "10.0.0.1", "port": 22}] if ports else [],
    }


def test_default_cap_is_ten():
    assert elastic.DEFAULT_MAX_SLOTS == 10


def test_want_is_min_queue_and_cap():
    assert elastic.want_pods(queued=10, in_flight=0, max_slots=3) == 3
    assert elastic.want_pods(queued=1, in_flight=1, max_slots=8) == 2
    assert elastic.want_pods(queued=0, in_flight=0, max_slots=10) == 0
    assert elastic.want_pods(queued=5, in_flight=0, max_slots=0) == 0


def test_empty_queue_does_not_create():
    p = elastic.plan(queued=0, busy_ids=[], pods=[], max_slots=10, now_ts=1000, idle_grace_s=60)
    assert p["want"] == 0
    assert p["start"] == []
    assert p["assign"] == []


def test_resume_keep_1_then_create_up_to_slots():
    pods = [_pod("subtitle-platform-keep-1", "STOPPED")]
    p = elastic.plan(queued=5, busy_ids=[], pods=pods, max_slots=2, now_ts=1, idle_grace_s=60)
    assert p["want"] == 2
    assert p["start"][0]["action"] == "resume"
    assert p["start"][0]["name"] == "subtitle-platform-keep-1"
    assert p["start"][1]["action"] == "create"
    assert len(p["start"]) == 2


def test_assigns_one_idle_running_pod_per_queued_episode():
    pods = [
        _pod("subtitle-platform-keep-1", pid="k"),
        _pod("subtitle-platform-auto-1", pid="a", keep=False),
    ]
    p = elastic.plan(queued=2, busy_ids=[], pods=pods, max_slots=4, now_ts=1, idle_grace_s=60)
    assert {x["id"] for x in p["assign"]} == {"k", "a"}
    p2 = elastic.plan(queued=1, busy_ids=["k"], pods=pods, max_slots=4, now_ts=1, idle_grace_s=60)
    assert [x["id"] for x in p2["assign"]] == ["a"]


def test_busy_pod_is_not_assigned_a_second_episode():
    pods = [_pod("subtitle-platform-keep-1", pid="k")]
    p = elastic.plan(queued=9, busy_ids=["k"], pods=pods, max_slots=1, now_ts=1, idle_grace_s=60)
    assert p["assign"] == []
    assert p["want"] == 1
    assert p["start"] == []


def test_stops_idle_auto_pod_after_grace_never_keep_1():
    pods = [
        _pod("subtitle-platform-keep-1", pid="k"),
        _pod("subtitle-platform-auto-9", pid="a", keep=False),
    ]
    now = 10_000
    p = elastic.plan(
        queued=0, busy_ids=[], pods=pods, max_slots=8, now_ts=now, idle_grace_s=600,
        idle_since={"k": now - 9999, "a": now - 601},
    )
    assert p["want"] == 0
    assert p["stop"] == [{"action": "stop", "id": "a", "name": "subtitle-platform-auto-9"}]
    assert all(s["name"] != elastic.KEEP for s in p["stop"])


def test_does_not_stop_on_the_tick_it_became_idle():
    pods = [_pod("subtitle-platform-auto-9", pid="a", keep=False)]
    p = elastic.plan(
        queued=0, busy_ids=[], pods=pods, max_slots=2, now_ts=100, idle_grace_s=600,
        idle_since={},
    )
    assert p["stop"] == []


def test_ignores_dub_farm_pods():
    pods = [
        _pod("dubstudio-face-gpu", pid="g"),
        {"id": "c", "name": "dubstudio-cpu-v3", "status": "RUNNING", "keep": False, "ports": []},
        _pod("subtitle-platform-keep-1", pid="k"),
    ]
    p = elastic.plan(queued=1, busy_ids=[], pods=pods, max_slots=4, now_ts=1, idle_grace_s=60)
    assert [x["id"] for x in p["assign"]] == ["k"]
    assert p["want"] == 1


def test_stop_pod_refuses_keep_1_and_dub_names(monkeypatch):
    called = []
    monkeypatch.setattr(orchestrate, "graphql", lambda *a, **k: called.append(1) or {})
    try:
        orchestrate.stop_pod("x", "subtitle-platform-keep-1")
        raise SystemExit("must refuse keep-1")
    except orchestrate.OrchestrateError as e:
        assert "keep-1" in str(e)
    try:
        orchestrate.stop_pod("y", "dubstudio-face-gpu")
        raise SystemExit("must refuse dub")
    except orchestrate.OrchestrateError as e:
        assert "cleanup pod" in str(e)
    assert called == []


def test_refuse_stop_helper():
    assert elastic.refuse_stop("subtitle-platform-keep-1")
    assert not elastic.refuse_stop("subtitle-platform-auto-1")


def test_tick_assigns_queued_episode_to_idle_keep_1(tmp_path, monkeypatch):
    scheduler._busy.clear()
    scheduler._idle_since.clear()
    db = DB(tmp_path / "c.db")
    ensure(db)
    bid = db.insert("cleanup_batches", show_code="X", state="running", created=1)
    eid = db.insert(
        "cleanup_episodes", batch_id=bid, show_code="X", number=7, workflow="motion",
        video_url="file:///x.mp4", state="QUEUED", priority=100, created=1, updated=1,
    )
    db.ex("INSERT INTO cleanup_settings (key, value) VALUES ('max_gpu_slots', '2')")
    monkeypatch.setattr(orchestrate, "list_cleanup_pods", lambda: [{
        "id": "k", "name": "subtitle-platform-keep-1", "status": "RUNNING", "keep": True,
        "ports": [{"ip": "1.1.1.1", "port": 22}],
    }])
    monkeypatch.setattr("dubstudio.cleanup.gpu_pod.config", lambda: {
        "enabled": True, "name": "subtitle-platform-keep-1", "host": "1.1.1.1", "port": 22,
        "user": "root", "key": str(tmp_path / "k"), "workdir": "/w",
    })
    monkeypatch.setattr(orchestrate, "minimax_ready", lambda pod: True)
    (tmp_path / "k").write_text("x")
    got = []

    def fake_run(d, ep, pod):
        got.append((ep["id"], pod["id"]))
        d.update("cleanup_episodes", ep["id"], state="DONE")

    scheduler.tick(db, execute=True, run_one=fake_run)
    for _ in range(20):
        if got:
            break
        time.sleep(0.05)
    assert got == [(eid, "k")]
    assert db.one("SELECT state FROM cleanup_episodes WHERE id=?", (eid,))["state"] == "DONE"


def test_tick_creates_when_resume_fails(tmp_path, monkeypatch):
    scheduler._busy.clear()
    scheduler._idle_since.clear()
    db = DB(tmp_path / "c.db")
    ensure(db)
    bid = db.insert("cleanup_batches", show_code="X", state="running", created=1)
    for n in (1, 2):
        db.insert(
            "cleanup_episodes", batch_id=bid, show_code="X", number=n, workflow="motion",
            video_url="file:///x.mp4", state="QUEUED", priority=100, created=1, updated=1,
        )
    db.ex("INSERT INTO cleanup_settings (key, value) VALUES ('max_gpu_slots', '10')")
    keep = {
        "id": "k", "name": "subtitle-platform-keep-1", "status": "RUNNING", "keep": True,
        "ports": [{"ip": "1.1.1.1", "port": 22}],
    }
    dead = {
        "id": "dead", "name": "subtitle-platform-auto-old", "status": "EXITED", "keep": False,
        "ports": [],
    }
    fresh = {
        "id": "new", "name": "subtitle-platform-auto-new", "status": "RUNNING", "keep": False,
        "ports": [{"ip": "1.1.1.2", "port": 22}],
    }
    state = {"pods": [keep, dead], "created": 0}

    def fake_list():
        return list(state["pods"])

    def boom_resume(pid, name):
        raise orchestrate.OrchestrateError("There are not enough free GPUs on the host machine to start this pod.")

    def fake_create(name):
        state["created"] += 1
        state["pods"] = [keep, dead, fresh]
        return {"id": "new", "name": name}

    monkeypatch.setattr(orchestrate, "list_cleanup_pods", fake_list)
    monkeypatch.setattr(orchestrate, "resume", boom_resume)
    monkeypatch.setattr(orchestrate, "create_l40s", fake_create)
    monkeypatch.setattr(orchestrate, "wait_runtime", lambda pid: fresh)
    monkeypatch.setattr(orchestrate, "bootstrap_minimax", lambda pod: {"ok": True, "action": "already"})
    monkeypatch.setattr(orchestrate, "minimax_ready", lambda pod: True)
    monkeypatch.setattr("dubstudio.cleanup.gpu_pod.config", lambda: {
        "enabled": True, "name": "subtitle-platform-keep-1", "host": "1.1.1.1", "port": 22,
        "user": "root", "key": str(tmp_path / "k"), "workdir": "/w",
    })
    (tmp_path / "k").write_text("x")
    got = []

    def fake_run(d, ep, pod):
        got.append(pod["id"])
        d.update("cleanup_episodes", ep["id"], state="DONE")

    scheduler.tick(db, execute=True, run_one=fake_run)
    for _ in range(40):
        if len(got) >= 2:
            break
        time.sleep(0.05)
    assert state["created"] == 1
    assert set(got) == {"k", "new"}


def test_tick_skips_assign_until_minimax_ready(tmp_path, monkeypatch):
    scheduler._busy.clear()
    scheduler._idle_since.clear()
    scheduler._bootstrapping.clear()
    db = DB(tmp_path / "c.db")
    ensure(db)
    bid = db.insert("cleanup_batches", show_code="X", state="running", created=1)
    eid = db.insert(
        "cleanup_episodes", batch_id=bid, show_code="X", number=1, workflow="motion",
        video_url="file:///x.mp4", state="QUEUED", priority=100, created=1, updated=1,
    )
    monkeypatch.setattr(orchestrate, "list_cleanup_pods", lambda: [{
        "id": "a", "name": "subtitle-platform-auto-1", "status": "RUNNING", "keep": False,
        "ports": [{"ip": "1.1.1.2", "port": 22}],
    }])
    monkeypatch.setattr(orchestrate, "minimax_ready", lambda pod: False)
    kicked = []
    monkeypatch.setattr(orchestrate, "bootstrap_minimax", lambda pod: kicked.append(pod["id"]) or {"ok": True})
    monkeypatch.setattr("dubstudio.cleanup.gpu_pod.config", lambda: {
        "enabled": True, "name": "subtitle-platform-auto-1", "host": "1.1.1.2", "port": 22,
        "user": "root", "key": str(tmp_path / "k"), "workdir": "/w",
    })
    (tmp_path / "k").write_text("x")
    got = []
    scheduler.tick(db, execute=True, run_one=lambda d, ep, pod: got.append(1))
    for _ in range(40):
        if kicked:
            break
        time.sleep(0.05)
    assert got == []
    assert db.one("SELECT state FROM cleanup_episodes WHERE id=?", (eid,))["state"] == "QUEUED"
    assert kicked == ["a"]


def test_recover_running_without_worker_goes_back_to_queue(tmp_path):
    scheduler._busy.clear()
    db = DB(tmp_path / "c.db")
    ensure(db)
    bid = db.insert("cleanup_batches", show_code="X", state="running", created=1)
    eid = db.insert(
        "cleanup_episodes", batch_id=bid, show_code="X", number=1, workflow="motion",
        video_url="file:///x.mp4", state="RUNNING", priority=100, created=1, updated=1,
    )
    n = scheduler.recover_running(db)
    assert n == 1
    assert db.one("SELECT state FROM cleanup_episodes WHERE id=?", (eid,))["state"] == "QUEUED"
