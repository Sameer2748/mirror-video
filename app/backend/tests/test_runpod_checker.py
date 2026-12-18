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
