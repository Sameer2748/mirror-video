"""Cleanup queue v2: jobs live in the database and on the pod, never only in the website process."""
import json
import time

import pytest

from dubstudio.cleanup import api as capi, orchestrate, scheduler
from dubstudio.cleanup.schema import ensure
from dubstudio.db import DB

KEEP = {"id": "k", "name": "subtitle-platform-keep-1", "status": "RUNNING", "keep": True,
        "ports": [{"ip": "1.1.1.1", "port": 22}]}


def test_busy_check_matches_the_job_and_not_the_checker():
    from dubstudio.cleanup.podjob import cmdline_is_job
    assert cmdline_is_job(b"python3\x00-u\x00pod_job.py\x00")
    assert not cmdline_is_job(b"bash\x00-c\x00pgrep -f python3 -u pod_job.py >/dev/null && echo busy || echo free")
    assert not cmdline_is_job(b"python3\x00-c\x00looking for python3 -u pod_job.py")


@pytest.fixture()
def db(tmp_path, monkeypatch):
    d = DB(tmp_path / "c.db")
    ensure(d)
    monkeypatch.setattr("dubstudio.cleanup.gpu_pod.config", lambda: {
        "enabled": True, "name": "subtitle-platform-keep-1", "host": "1.1.1.1", "port": 22,
        "user": "root", "key": str(tmp_path / "k"), "workdir": "/w"})
    (tmp_path / "k").write_text("x")
    monkeypatch.setattr(orchestrate, "minimax_ready", lambda pod: True)
    monkeypatch.setattr(orchestrate, "list_cleanup_pods", lambda: [dict(KEEP)])
    scheduler._idle_since.clear()
    scheduler._launching.clear()
    scheduler._bad_pods.clear()
    scheduler._no_address_since.clear()
    monkeypatch.setattr(scheduler, "_gpu_broken", lambda pod: "")
    yield d
    # Pod start / stop runs in a thread: let it end while the fakes are still in place.
    _wait(lambda: not scheduler._scaling.is_set(), 30)


def _ep(d, state="QUEUED", job=None, number=7, video="dub-studio-mac/shows/X/ep7/input/src_video/a.mp4"):
    bid = d.insert("cleanup_batches", show_code="X", state="running", created=1, policy={})
    return d.insert("cleanup_episodes", batch_id=bid, show_code="X", number=number, workflow="motion",
                    video_url=video, state=state, priority=100, created=1, updated=1,
                    job=json.dumps(job) if job else None)


def _row(d, eid):
    r = d.one("SELECT * FROM cleanup_episodes WHERE id=?", (eid,))
    r["job"] = scheduler._job(r)
    return r


def _wait(fn, t=15):
    end = time.time() + t
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.02)
    return False


def test_tick_sends_a_queued_episode_to_the_free_pod(db):
    eid = _ep(db)
    got = []
    scheduler.tick(db, launch_one=lambda d, ep, pod: got.append((ep["id"], pod["id"])),
                   read_status=lambda base: None)
    assert _wait(lambda: got)
    assert got == [(eid, "k")]
    r = _row(db, eid)
    assert r["state"] == "ASSIGNED" and r["job"]["pod_id"] == "k"


def test_a_pod_with_a_job_in_the_database_gets_no_second_episode(db):
    _ep(db, state="RUNNING", job={"pod_id": "k", "base": "b", "remote": "/r", "started": time.time()})
    eid = _ep(db, number=8)
    got = []
    scheduler.tick(db, launch_one=lambda d, ep, pod: got.append(ep["id"]),
                   read_status=lambda base: {"state": "running", "updated": time.time()})
    time.sleep(0.1)
    assert got == []
    assert _row(db, eid)["state"] == "QUEUED"


def test_launch_starts_the_job_and_records_it(db, monkeypatch):
    eid = _ep(db)
    monkeypatch.setattr(scheduler, "_pod_free", lambda pod: True)
    seen = {}

    def start(**kw):
        seen.update(kw)
        return {"job_id": "j1", "base": "pre/cleanup/v2/x/ep7/a1", "remote": "/workspace/cleanup_v2/jobs/j1"}
    state = scheduler.launch(db, _row(db, eid), KEEP, start=start, policy={"max_seconds": 0})
    assert state == "RUNNING"
    r = _row(db, eid)
    assert r["job"]["attempt"] == 1 and r["job"]["base"].endswith("/a1") and r["job"]["pod_id"] == "k"
    assert seen["attempt"] == f"{eid}-1" and seen["source_key"].endswith("a.mp4")
    assert seen["masks_key"] is None and seen["overrides_key"] is None


def test_launch_waits_when_the_pod_says_it_is_busy(db, monkeypatch):
    eid = _ep(db)
    monkeypatch.setattr(scheduler, "_pod_free", lambda pod: False)
    state = scheduler.launch(db, _row(db, eid), KEEP, start=lambda **kw: pytest.fail("must not start"),
                             policy={})
    assert state == "QUEUED"
    assert _row(db, eid)["job"]["attempt"] == 0


def test_launch_failure_retries_once_then_fails(db, monkeypatch):
    eid = _ep(db)
    monkeypatch.setattr(scheduler, "_pod_free", lambda pod: True)

    def boom(**kw):
        raise RuntimeError("scp refused")
    assert scheduler.launch(db, _row(db, eid), KEEP, start=boom, policy={}) == "QUEUED"
    assert scheduler.launch(db, _row(db, eid), KEEP, start=boom, policy={}) == "FAILED"
    assert "scp refused" in _row(db, eid)["reason"]


def test_poll_reads_progress_then_finishes_done(db):
    job = {"pod_id": "k", "pod_name": "subtitle-platform-keep-1", "base": "b", "remote": "/r",
           "attempt": 1, "started": time.time()}
    eid = _ep(db, state="RUNNING", job=job)
    scheduler.poll(db, [KEEP], read_status=lambda base: {"state": "running", "progress": .5,
                                                        "message": "MiniMax frames 10 / 20", "updated": 5})
    r = _row(db, eid)
    assert r["state"] == "RUNNING" and r["progress"] == .5 and "MiniMax" in r["message"]
    done = {"state": "done", "progress": 1, "message": "cleaned", "updated": 6,
            "masks": {"frames": 20, "statuses": {"auto_caption": 15, "auto_blank": 5}},
            "residual": {"checked": 20}}
    scheduler.poll(db, [KEEP], read_status=lambda base: done)
    r = _row(db, eid)
    assert r["state"] == "DONE"
    assert r["cleaned_key"] == "b/cleaned.mp4" and r["geometry_key"] == "b/geometry.json"
    assert r["mask_key"] == "b/final_mask.mkv" and r["hits"] == 15 and r["frames_checked"] == 20


def test_residual_flags_become_review_ranges(db, monkeypatch):
    job = {"pod_id": "k", "base": "b", "remote": "/r", "attempt": 1, "started": time.time()}
    eid = _ep(db, state="RUNNING", job=job)
    flags = [{"frame": f, "reason": "card_left"} for f in (10, 11, 12, 40)]
    monkeypatch.setattr(scheduler, "_read_json", lambda key: {"flags": flags})
    scheduler.poll(db, [KEEP], read_status=lambda base: {"state": "residual_review", "updated": 1})
    assert _row(db, eid)["state"] == "REVIEW"
    rows = db.q("SELECT * FROM cleanup_reviews WHERE episode_id=? ORDER BY id", (eid,))
    assert [r["cue_or_frame"] for r in rows] == ["10-12", "40-40"]
    assert all(r["preview_uri"] == "b/residual.jpg" for r in rows)


def test_mask_review_ranges_stop_before_cleaning(db):
    job = {"pod_id": "k", "base": "b", "remote": "/r", "attempt": 1, "started": time.time()}
    eid = _ep(db, state="RUNNING", job=job)
    st = {"state": "needs_review", "updated": 1, "ranges": [{"start": 5, "end": 9, "why": "off-centre text"}]}
    scheduler.poll(db, [KEEP], read_status=lambda base: st)
    r = _row(db, eid)
    assert r["state"] == "NEEDS_REVIEW" and r["job"]["masks_key"] == "b/masks.json"
    rv = db.one("SELECT * FROM cleanup_reviews WHERE episode_id=?", (eid,))
    assert rv["cue_or_frame"] == "5-9" and rv["reason"].startswith("mask:")


def test_failed_job_retries_once_keeping_mask_decisions(db):
    job = {"pod_id": "k", "base": "b", "remote": "/r", "attempt": 1, "started": time.time(),
           "masks_key": "b/masks.json", "overrides_key": "b/overrides.json"}
    eid = _ep(db, state="RUNNING", job=job)
    scheduler.poll(db, [KEEP], read_status=lambda base: {"state": "failed", "message": "CUDA OOM", "updated": 1})
    r = _row(db, eid)
    assert r["state"] == "QUEUED" and "CUDA OOM" in r["message"]
    assert r["job"] == {"attempt": 1, "masks_key": "b/masks.json", "overrides_key": "b/overrides.json"}


def test_silent_job_is_failed_only_when_the_pod_says_it_is_gone(db):
    job = {"pod_id": "k", "pod_name": "subtitle-platform-keep-1", "base": "b", "remote": "/r",
           "attempt": 2, "started": 1.0}
    eid = _ep(db, state="RUNNING", job=job)
    scheduler.poll(db, [KEEP], read_status=lambda base: None, alive=lambda pod, remote: True)
    assert _row(db, eid)["state"] == "RUNNING"
    scheduler.poll(db, [KEEP], read_status=lambda base: None, alive=lambda pod, remote: False)
    assert _row(db, eid)["state"] == "FAILED"


def test_stopped_pod_fails_the_attempt(db):
    job = {"pod_id": "k", "pod_name": "subtitle-platform-keep-1", "base": "b", "remote": "/r",
           "attempt": 1, "started": 1.0}
    eid = _ep(db, state="RUNNING", job=job)
    scheduler.poll(db, [dict(KEEP, status="EXITED")], read_status=lambda base: None)
    r = _row(db, eid)
    assert r["state"] == "QUEUED" and "stopped" in r["message"]


def test_restart_keeps_running_jobs_and_requeues_only_stale_assignments(db):
    run = _ep(db, state="RUNNING", job={"pod_id": "k", "base": "b", "remote": "/r", "started": 1.0})
    stale = _ep(db, state="ASSIGNED", job={"pod_id": "k", "assigned": 1.0}, number=8)
    fresh = _ep(db, state="ASSIGNED", job={"pod_id": "k", "assigned": time.time()}, number=9)
    assert scheduler.recover_assigned(db) == 1
    assert _row(db, run)["state"] == "RUNNING"
    assert _row(db, stale)["state"] == "QUEUED"
    assert _row(db, fresh)["state"] == "ASSIGNED"


def test_tick_creates_a_pod_when_resume_fails(db, monkeypatch):
    for n in (1, 2):
        _ep(db, number=n)
    db.ex("INSERT INTO cleanup_settings (key, value) VALUES ('max_gpu_slots', '10')")
    dead = {"id": "dead", "name": "subtitle-platform-auto-old", "status": "EXITED", "keep": False, "ports": []}
    fresh = {"id": "new", "name": "subtitle-platform-auto-new", "status": "RUNNING", "keep": False,
             "ports": [{"ip": "1.1.1.2", "port": 22}]}
    state = {"pods": [dict(KEEP), dead], "created": 0}
    monkeypatch.setattr(orchestrate, "list_cleanup_pods", lambda: list(state["pods"]))

    def boom_resume(pid, name):
        raise orchestrate.OrchestrateError("There are not enough free GPUs on the host machine")

    def create(name):
        state["created"] += 1
        state["pods"] = [dict(KEEP), dead, fresh]
        return {"id": "new", "name": name}
    monkeypatch.setattr(orchestrate, "resume", boom_resume)
    monkeypatch.setattr(orchestrate, "create_l40s", create)
    monkeypatch.setattr(orchestrate, "wait_runtime", lambda pid: fresh)
    monkeypatch.setattr(orchestrate, "bootstrap_minimax", lambda pod: {"ok": True})
    got = []
    scheduler.tick(db, launch_one=lambda d, ep, pod: got.append(pod["id"]), read_status=lambda b: None)
    assert _wait(lambda: state["created"] == 1)
    assert _wait(lambda: not scheduler._scaling.is_set())
    scheduler.tick(db, launch_one=lambda d, ep, pod: got.append(pod["id"]), read_status=lambda b: None)
    assert _wait(lambda: set(got) == {"k", "new"})


def test_no_assign_until_minimax_is_ready(db, monkeypatch):
    eid = _ep(db)
    monkeypatch.setattr(orchestrate, "minimax_ready", lambda pod: False)
    kicked = []
    monkeypatch.setattr(orchestrate, "bootstrap_minimax", lambda pod: kicked.append(pod["id"]) or {"ok": True})
    scheduler._bootstrapping.clear()
    got = []
    scheduler.tick(db, launch_one=lambda d, ep, pod: got.append(1), read_status=lambda b: None)
    assert _wait(lambda: kicked)
    assert got == [] and _row(db, eid)["state"] == "QUEUED"


def test_cancel_queued_episode_never_reaches_a_pod(db):
    eid = _ep(db)
    assert scheduler.cancel(db, _row(db, eid), [KEEP]) == "CANCELLED"
    got = []
    scheduler.tick(db, launch_one=lambda d, ep, pod: got.append(ep["id"]), read_status=lambda b: None)
    time.sleep(0.1)
    assert got == [] and _row(db, eid)["state"] == "CANCELLED"


def test_cancel_running_episode_stops_its_pod_job(db):
    job = {"pod_id": "k", "pod_name": "subtitle-platform-keep-1", "base": "b", "remote": "/workspace/j1",
           "attempt": 1, "started": time.time()}
    eid = _ep(db, state="RUNNING", job=job)
    stopped = []
    scheduler.cancel(db, _row(db, eid), [KEEP], stopper=lambda remote: stopped.append(remote) or True)
    r = _row(db, eid)
    assert stopped == ["/workspace/j1"]
    assert r["state"] == "CANCELLED" and not r["job"].get("stop_pending")
    # The pod is free again: the next tick may give it the next episode.
    nxt = _ep(db, number=8)
    got = []
    scheduler.tick(db, launch_one=lambda d, ep, pod: got.append(ep["id"]), read_status=lambda b: None)
    assert _wait(lambda: got == [nxt])


def test_cancel_retries_the_stop_when_the_pod_did_not_answer(db):
    job = {"pod_id": "k", "base": "b", "remote": "/workspace/j1", "attempt": 1, "started": time.time()}
    eid = _ep(db, state="RUNNING", job=job)
    scheduler.cancel(db, _row(db, eid), [KEEP], stopper=lambda remote: False)
    assert _row(db, eid)["job"]["stop_pending"] is True
    tries = []
    scheduler.finish_pending_stops(db, [KEEP], stopper=lambda remote: tries.append(remote) or True)
    r = _row(db, eid)
    assert tries == ["/workspace/j1"] and not r["job"].get("stop_pending")


def test_job_started_after_a_cancel_is_stopped_at_once(db, monkeypatch):
    eid = _ep(db)
    monkeypatch.setattr(scheduler, "_pod_free", lambda pod: True)
    stopped = []
    monkeypatch.setattr(scheduler, "stop_job", lambda pod, remote, **kw: stopped.append(remote) or True)

    def start(**kw):
        db.update("cleanup_episodes", eid, state="CANCELLED")
        return {"job_id": "j", "base": "b", "remote": "/workspace/j2"}
    assert scheduler.launch(db, _row(db, eid), KEEP, start=start, policy={}) == "CANCELLED"
    assert stopped == ["/workspace/j2"]


def test_cancel_endpoint_closes_open_reviews(env, monkeypatch):
    d = capi.db()
    monkeypatch.setattr(capi.orchestrate, "list_cleanup_pods", lambda: [])
    monkeypatch.setattr(capi.scheduler, "ensure_loop", lambda fn: None)
    eid = _ep(d, state="REVIEW", job={"base": "b", "attempt": 1})
    d.insert("cleanup_reviews", episode_id=eid, cue_or_frame="1-3", reason="leftover: text_left", created=1)
    assert capi.cancel_ep(eid)["state"] == "CANCELLED"
    assert d.one("SELECT COUNT(*) AS n FROM cleanup_reviews WHERE episode_id=? AND decision IS NULL", (eid,))["n"] == 0


def test_mask_decisions_write_overrides_and_requeue(env, monkeypatch):
    d = capi.db()
    job = {"pod_id": "k", "base": "b", "remote": "/r", "attempt": 1, "masks_key": "b/masks.json"}
    eid = _ep(d, state="NEEDS_REVIEW", job=job)
    for rg in ("5-9", "20-22"):
        d.insert("cleanup_reviews", episode_id=eid, cue_or_frame=rg, reason="mask: off-centre text",
                 mask_version=1, created=1)
    put = {}
    monkeypatch.setattr(capi.storage, "put_file", lambda p, key: put.update({key: json.loads(open(p).read())}))
    monkeypatch.setattr(capi.scheduler, "ensure_loop", lambda fn: None)
    ids = [r["id"] for r in d.q("SELECT id FROM cleanup_reviews WHERE episode_id=? ORDER BY id", (eid,))]
    assert capi.decide(ids[0], {"decision": "blank"})["state"] is None
    with pytest.raises(Exception):
        capi.decide(ids[1], {"decision": "approve"})
    out = capi.decide(ids[1], {"decision": "caption"})
    assert out["state"] == "QUEUED"
    assert put["b/overrides.json"]["ranges"] == [
        {"start": 5, "end": 9, "decision": "blank", "by": ""},
        {"start": 20, "end": 22, "decision": "caption", "by": ""}]
    assert _row(d, eid)["job"]["overrides_key"] == "b/overrides.json"


def test_leftover_approve_finishes_and_reclean_requeues(env, monkeypatch):
    d = capi.db()
    monkeypatch.setattr(capi.scheduler, "ensure_loop", lambda fn: None)
    eid = _ep(d, state="REVIEW", job={"base": "b", "attempt": 1})
    a = d.insert("cleanup_reviews", episode_id=eid, cue_or_frame="1-3", reason="leftover: card_left", created=1)
    assert capi.decide(a, {"decision": "approve"})["state"] == "DONE"
    eid2 = _ep(d, state="REVIEW", job={"base": "c", "attempt": 1}, number=8)
    ids = [d.insert("cleanup_reviews", episode_id=eid2, cue_or_frame=f"{n}-{n}", reason="leftover: text_left",
                    created=1) for n in (1, 2)]
    assert capi.decide(ids[0], {"decision": "reclean"})["state"] == "QUEUED"
    r = _row(d, eid2)
    assert r["state"] == "QUEUED" and set(r["job"]) == {"run"}      # a new folder, attempts from 1
    assert d.one("SELECT COUNT(*) AS n FROM cleanup_reviews WHERE episode_id=? AND decision IS NULL", (eid2,))["n"] == 0


def test_cleaning_again_never_uses_the_old_folder(db, monkeypatch):
    """The old folder still holds the finished status.json of the last cleaning."""
    eid = _ep(db, job=json.loads(scheduler.new_run()))
    run = _row(db, eid)["job"]["run"]
    monkeypatch.setattr(scheduler, "_pod_free", lambda pod: False)
    assert scheduler.launch(db, _row(db, eid), KEEP, start=lambda **k: {}, policy={}) == "QUEUED"
    monkeypatch.setattr(scheduler, "_pod_free", lambda pod: True)
    used = []

    def start(**k):
        used.append(k["attempt"])
        return {"job_id": "j", "base": "b/" + k["attempt"], "remote": "/w/j"}
    assert scheduler.launch(db, _row(db, eid), KEEP, start=start, policy={}) == "RUNNING"
    r = _row(db, eid)
    assert r["job"]["run"] == run and scheduler.fail_attempt(db, r, r["job"], "x") == "QUEUED"
    scheduler.launch(db, _row(db, eid), KEEP, start=start, policy={})
    assert used == [f"{eid}-1-r{run}", f"{eid}-2-r{run}"]


EXTRA = {"id": "x", "name": "subtitle-platform-auto-1", "status": "RUNNING", "keep": False,
         "ports": [{"ip": "2.2.2.2", "port": 22}]}


def test_a_broken_gpu_gets_no_episode_and_is_not_used_again(db, monkeypatch):
    stopped = []
    monkeypatch.setattr(orchestrate, "stop_pod", lambda pid, name: stopped.append(pid))
    monkeypatch.setattr(scheduler, "_pod_free", lambda pod: True)
    monkeypatch.setattr(scheduler, "_gpu_broken", lambda pod: "its GPU does not open (GPU_BAD 46)")
    eid = _ep(db, job=json.loads(scheduler.new_run()))
    assert scheduler.launch(db, _row(db, eid), EXTRA, start=lambda **k: pytest.fail("must not start"), policy={}) == "QUEUED"
    r = _row(db, eid)
    assert r["job"]["attempt"] == 0 and r["job"]["run"] and "GPU" in r["message"]      # no attempt is used up
    assert stopped == ["x"]
    off = {**EXTRA, "status": "EXITED", "ports": []}
    t = time.time()
    assert scheduler.usable_pods([KEEP, off], t) == [KEEP]
    assert scheduler.usable_pods([KEEP, off], t + scheduler.BAD_POD_S + 60) == [KEEP, off]


def test_keep_1_is_never_switched_off(db, monkeypatch):
    monkeypatch.setattr(orchestrate, "stop_pod", lambda pid, name: pytest.fail("keep-1 must stay on"))
    scheduler.set_aside(KEEP, "x")
    assert scheduler.usable_pods([KEEP], time.time()) == []


def test_a_pod_that_never_gets_an_address_is_replaced(db, monkeypatch):
    stopped = []
    monkeypatch.setattr(orchestrate, "stop_pod", lambda pid, name: stopped.append(pid))
    p, t = {**EXTRA, "ports": []}, 1000.0
    assert scheduler.usable_pods([p], t) == [p]
    assert scheduler.usable_pods([p], t + 300) == [p] and not stopped
    assert scheduler.usable_pods([p], t + scheduler.STUCK_START_S + 1) == [] and stopped == ["x"]
