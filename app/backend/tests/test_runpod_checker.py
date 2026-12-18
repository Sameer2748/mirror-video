"""The RunPod checker makes RunPod and the visit records agree, and frees CPUs nobody follows."""
import threading
from dubstudio import visit_log as vl
from dubstudio.db import DB


def _setup(tmp_path, monkeypatch, runpod):
    from dubstudio import runner as runner_mod
    from dubstudio.runner import Runner
    d = DB(tmp_path / "c.db")
    show = d.insert("shows", name="S", code="S", folder=str(tmp_path), profile={})
    ep = d.insert("episodes", show_id=show, number=1, status="processing", work_dir=str(tmp_path), output_dir=str(tmp_path))
    ids = {}
    for k, step in enumerate(("sheet", "groups", "check")):
        ids[step] = d.insert("jobs", episode_id=ep, run=1, step=step, ord=k, status="running", needs=[],
                             params={"cmd": ["x"]}, message="on this episode's CPU", log_path=str(tmp_path / f"{step}.log"))
    r = Runner.__new__(Runner)
    r.db, r.lock, r._job_threads, r._one_cpu_packing, r.cancelled = d, threading.Lock(), {}, set(), set()
    r.stop = threading.Event()
    cancelled = []
    monkeypatch.setattr(runner_mod.cloud, "status", lambda rid, kind="cpu": {"status": runpod[rid]})
    monkeypatch.setattr(runner_mod.cloud, "cancel", lambda rid, kind="cpu": cancelled.append(rid))
    r._pull_work_sync = lambda show, ep: False
    r.episode_context = lambda eid: ({"code": "S"}, {"id": eid, "work_dir": str(tmp_path), "output_dir": str(tmp_path)}, {})
    return d, r, ep, ids, cancelled


def _age_suspects(r):
    for k in r._suspects:
        r._suspects[k] -= 3600


def test_a_running_job_nobody_follows_is_cancelled_and_resent(tmp_path, monkeypatch):
    d, r, ep, ids, cancelled = _setup(tmp_path, monkeypatch, {"rp1": "IN_PROGRESS"})
    vl.open_visit(d, ep, 1, ids["sheet"], ["sheet", "groups", "check"])
    vl.posted(d, ep, "rp1")
    assert r.check_runpod() == []          # seen once: may be a reaper closing it right now
    _age_suspects(r)
    out = r.check_runpod()
    assert cancelled == ["rp1"] and out and "cancelled and resent" in out[0]
    assert vl.live(d, ep) is None
    assert {row["status"] for row in d.q("SELECT status FROM jobs WHERE episode_id=?", (ep,))} == {"waiting"}


def test_an_uncollected_finished_visit_keeps_what_is_stored(tmp_path, monkeypatch):
    d, r, ep, ids, cancelled = _setup(tmp_path, monkeypatch, {"rp1": "COMPLETED"})
    (tmp_path / "rows.json").write_text("{}")
    vl.open_visit(d, ep, 1, ids["sheet"], ["sheet", "groups", "check"])
    vl.posted(d, ep, "rp1")
    r.check_runpod(); _age_suspects(r); r.check_runpod()
    st = {row["step"]: row["status"] for row in d.q("SELECT step, status FROM jobs WHERE episode_id=?", (ep,))}
    assert st == {"sheet": "done", "groups": "waiting", "check": "done"}
    assert cancelled == []


def test_a_closed_visit_with_a_live_runpod_job_is_cancelled(tmp_path, monkeypatch):
    d, r, ep, ids, cancelled = _setup(tmp_path, monkeypatch, {"old": "IN_PROGRESS"})
    vl.open_visit(d, ep, 1, ids["sheet"], [])
    vl.posted(d, ep, "old")
    vl.close(d, ep, "failed", error="FAIL sheet")
    r.check_runpod(); _age_suspects(r); r.check_runpod()
    assert cancelled == ["old"]
    r.check_runpod()
    assert cancelled == ["old"]           # checked once, not cancelled again every pass


def test_a_cpu_held_for_review_is_released_and_not_sent_again(tmp_path, monkeypatch):
    from dubstudio import runner as runner_mod
    d, r, ep, ids, cancelled = _setup(tmp_path, monkeypatch, {"rp1": "IN_PROGRESS"})
    for step in ("rows.json", "manifest_groups.json"):
        (tmp_path / step).write_text("{}")
    review = d.insert("jobs", episode_id=ep, run=1, step="review", ord=9, status="needs_input", needs=[],
                      params={}, message="17 rows have no matching footage: fill it in the editor, then press Render")
    render = d.insert("jobs", episode_id=ep, run=1, step="render", ord=10, status="waiting", needs=["review"], params={})
    watch = {"ids": ["rp1"], "visit_name": "episode_cpu", "kind": "cpu",
             "order": ["sheet", "groups", "wait_review", "render"], "covered": ["sheet", "groups", "render"]}
    d.update("jobs", ids["sheet"], status="needs_input", params={"cmd": ["x"], "cloud_watch": watch})
    vl.open_visit(d, ep, 1, ids["sheet"], watch["covered"])
    vl.posted(d, ep, "rp1")
    monkeypatch.setattr(runner_mod.storage, "work_key", lambda show, ep, rel: rel)
    monkeypatch.setattr(runner_mod.storage, "download", lambda key, dest: __import__("pathlib").Path(dest).write_text("STEP wait_review"))
    assert r.release_person_waits() == []            # held only a moment: the gate may still auto-render
    for k in r._suspects:
        r._suspects[k] -= 3600
    out = r.release_person_waits()
    assert out and "released" in out[0] and cancelled == ["rp1"]
    st = {row["step"]: row["status"] for row in d.q("SELECT step, status FROM jobs WHERE episode_id=?", (ep,))}
    assert st["sheet"] == "done" and st["groups"] == "done" and st["review"] == "needs_input" and st["render"] == "waiting"
    assert d.one("SELECT state FROM cpu_visits WHERE episode_id=?", (ep,))["state"] == "released"
    assert r._person_gate_open(d.q("SELECT * FROM jobs WHERE episode_id=?", (ep,)))


def test_the_runpod_check_does_not_reset_the_person_wait_timer(tmp_path, monkeypatch):
    d, r, ep, ids, cancelled = _setup(tmp_path, monkeypatch, {})
    r._suspects = {("release", ep, "rp1"): 0.0}
    r.check_runpod()
    assert ("release", ep, "rp1") in r._suspects
