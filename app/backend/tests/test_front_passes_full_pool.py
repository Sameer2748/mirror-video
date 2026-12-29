"""Move to front means the next one sent, also when every machine is taken (HIH 3/57, 29 Dec 2026)."""
from dubstudio import cloud
from dubstudio.db import DB
from dubstudio.runner import Runner


def _site(tmp_path, monkeypatch, n):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    monkeypatch.setattr("dubstudio.episode_cpu.one_cpu_on", lambda: True)
    monkeypatch.setattr("dubstudio.episode_cpu.wants", lambda eid: True)
    monkeypatch.setattr("dubstudio.episode_cpu.commands",
                        lambda r, j: ([("sheet", ["x"])], ["sheet"], ["sheet"]))
    monkeypatch.setattr("dubstudio.spend_gate.held", lambda: False)
    monkeypatch.setattr(cloud, "assign_room", lambda *a: 0)               # every machine is taken
    monkeypatch.setattr(cloud, "pack_limit", lambda kind: 52)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="HIH", code="HIH", folder=str(tmp_path), profile={})
    eps = []
    for i in range(n):
        e = db.insert("episodes", show_id=sid, number=i + 1, status="queued", queued=1.8e9 + i, resume=1,
                      work_dir=str(tmp_path / f"w{i}"), output_dir=str(tmp_path / f"o{i}"))
        db.insert("jobs", episode_id=e, run=1, step="ingest", ord=1, status="done", needs=[], resource="cpu", params={})
        db.insert("jobs", episode_id=e, run=1, step="sheet", ord=2, status="waiting", needs=["ingest"],
                  resource="cpu", params={"cmd": ["x"]})
        eps.append(e)
    r = Runner(db)
    r._visit_admit_ok = lambda *a: False
    sent = []
    r._pack_one_cpu = lambda head, *a: sent.append(head["episode_id"])
    return db, r, eps, sent


def test_front_episode_is_sent_when_the_pool_is_full(tmp_path, monkeypatch):
    db, r, eps, sent = _site(tmp_path, monkeypatch, 3)
    r.start_next(); r._kick_one_cpu()
    assert sent == []                                                     # nobody passes without being moved
    r.move_to_front([eps[2]])
    r.start_next(); r._kick_one_cpu()
    assert sent == [eps[2]]
    assert [db.one("SELECT status FROM episodes WHERE id=?", (e,))["status"] for e in eps[:2]] == ["queued"] * 2


def test_only_a_few_front_episodes_pass_at_once(tmp_path, monkeypatch):
    db, r, eps, sent = _site(tmp_path, monkeypatch, 8)
    r.move_to_front(eps)
    r.start_next(); r._kick_one_cpu()
    assert sent == eps[:Runner.FRONT_PASS]


def test_a_finished_episode_in_the_line_is_closed_not_parked_again(tmp_path, monkeypatch):
    db, r, eps, _ = _site(tmp_path, monkeypatch, 1)
    db.x("UPDATE jobs SET status='done'") if hasattr(db, "x") else [
        db.update("jobs", j["id"], status="done") for j in db.q("SELECT id FROM jobs")]
    r._cloud_upload = lambda eid: None
    monkeypatch.setattr("dubstudio.storage.clean_scratch", lambda *a, **k: None)
    db.update("episodes", eps[0], status="processing")
    r._yield_unsent_visits(); r._episode_status()
    assert db.one("SELECT status FROM episodes WHERE id=?", (eps[0],))["status"] == "done"
    assert r._should_park_unsent([]) is True
