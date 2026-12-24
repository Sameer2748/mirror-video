"""24 Dec 2026: three downloads at a time and the shows take turns."""
import threading, time

import pytest

from dubstudio import runner as runner_mod
from dubstudio.db import DB
from dubstudio.runner import Runner


@pytest.fixture
def line(tmp_path, monkeypatch):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db"); r = Runner(db)
    log, gate = [], threading.Semaphore(0)

    def add(show, n, first=1):
        s = db.one("SELECT id FROM shows WHERE code=?", (show,))
        sid = s["id"] if s else db.insert("shows", name=show, code=show, folder=str(tmp_path), profile={})
        for k in range(first, first + n):
            e = db.one("SELECT id FROM episodes WHERE show_id=? AND number=?", (sid, k))
            eid = e["id"] if e else db.insert("episodes", show_id=sid, number=k, status="new", work_dir=str(tmp_path / f"{show}{k}"), output_dir=str(tmp_path))
            db.insert("link_imports", show_id=sid, episode_id=eid, number=k, src_url="u", audio_url="u", script_url="u", status="waiting", message="", created=1)

    def fetch(url, dest, kind):                                  # stands for the download; the rest of the row's work is real
        if kind == "src_video":
            log.append(dest.parent.parent.name); assert gate.acquire(timeout=20)
        raise RuntimeError("test file")
    monkeypatch.setattr("dubstudio.linksheet.fetch", fetch)
    running = lambda: sorted(x["code"] + str(x["number"]) for x in db.q("SELECT s.code, l.number FROM link_imports l JOIN shows s ON s.id=l.show_id WHERE l.status='running'"))

    def until(f):
        end = time.time() + 10
        while not f() and time.time() < end:
            time.sleep(.02)
        assert f(), (log, running())
    yield db, r, add, log, gate, running, until
    r.stop.set()
    for _ in range(50):
        gate.release()


def test_three_at_a_time_from_different_shows_and_the_next_starts_at_once(line):
    db, r, add, log, gate, running, until = line
    add("HIH", 6); add("TRA", 2); add("WBT", 2); add("ROTB", 1)
    r._leading = True
    r._tick_link_imports(); r._tick_link_imports()
    until(lambda: len(log) == 3)
    assert running() == ["HIH1", "TRA1", "WBT1"]                  # not three of the show that was added first
    gate.release()                                               # one ends: the show that had no turn yet follows, no tick needed
    until(lambda: len(log) == 4)
    assert log[3] == "ROTB1" and len(running()) == 3
    for n in range(5, 12):
        gate.release(); until(lambda: len(log) == n)
        assert len(running()) <= 3
    assert sorted(log) == sorted(["HIH%d" % k for k in range(1, 7)] + ["TRA1", "TRA2", "WBT1", "WBT2", "ROTB1"])
    assert max(log.index("TRA2"), log.index("WBT2")) < 8         # the short shows are through long before the long one


def test_one_show_alone_uses_every_slot_and_an_episode_never_runs_twice(line):
    db, r, add, log, gate, running, until = line
    add("HIH", 2)
    r._tick_link_imports(); until(lambda: len(log) == 2)
    add("HIH", 1)                                                # episode 1 added again while its files come down
    r._tick_link_imports(); time.sleep(.2)
    assert running() == ["HIH1", "HIH2"] and len(log) == 2


def test_a_box_that_is_not_the_leader_starts_nothing_new(line):
    db, r, add, log, gate, running, until = line
    add("HIH", 5)
    r._tick_link_imports(); until(lambda: len(log) == 3)
    r._leading = False
    for _ in range(3):
        gate.release()
    until(lambda: not running())
    time.sleep(.2); assert len(log) == 3


def test_a_dead_download_frees_only_its_own_slot(line):
    db, r, add, log, gate, running, until = line
    add("HIH", 1); add("TRA", 1)
    r._tick_link_imports(); until(lambda: len(log) == 2)
    dead = db.one("SELECT id FROM link_imports ORDER BY id")["id"]
    r._link_import_threads.pop(dead); r._free_stuck_link_import()
    assert running() == ["TRA1"] and db.one("SELECT status FROM link_imports WHERE id=?", (dead,))["status"] == "waiting"
