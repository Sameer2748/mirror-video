"""$150 / 40-ep OpenRouter hour cap holds the factory and does not keep calling Claude."""
import os
os.environ.setdefault("MAX_ACTIVE_EPISODES", "2")

from dubstudio.db import DB
from dubstudio.runner import Runner
from dubstudio import spend_gate as sg


def _show(db, tmp_path):
    return db.insert("shows", name="KOTU", code="KOTUDEUS", folder=str(tmp_path), profile={})


def _ep(db, sid, tmp_path, number, status, updated=None):
    eid = db.insert("episodes", show_id=sid, number=number, status=status,
                    work_dir=str(tmp_path / f"w{number}"), output_dir=str(tmp_path / f"o{number}"))
    if updated is not None:
        db.update("episodes", eid, updated=updated)
    return eid


def test_hour_spend_over_150_trips_hold(tmp_path, monkeypatch):
    monkeypatch.setenv("DUBSTUDIO_HOUR_GATE_PATH", str(tmp_path / "gate.json"))
    t0 = 1_700_000_000
    sg.refresh(db=None, now=t0, spend=1000)
    st = sg.refresh(db=None, now=t0 + 600, spend=1000 + 151)
    assert st["hold"] is True
    assert st["hour_usd"] >= 151
    assert "Sameer" in st["message"]
    assert sg.held() is True


def test_under_cap_does_not_hold(tmp_path, monkeypatch):
    monkeypatch.setenv("DUBSTUDIO_HOUR_GATE_PATH", str(tmp_path / "gate.json"))
    t0 = 1_700_000_000
    sg.refresh(db=None, now=t0, spend=1000)
    st = sg.refresh(db=None, now=t0 + 600, spend=1120)
    assert st["hold"] is False
    assert st["hour_usd"] == 120


def test_hold_clears_when_the_hour_rolls_off(tmp_path, monkeypatch):
    monkeypatch.setenv("DUBSTUDIO_HOUR_GATE_PATH", str(tmp_path / "gate.json"))
    t0 = 1_700_000_000
    sg.refresh(db=None, now=t0, spend=1000)
    sg.refresh(db=None, now=t0 + 60, spend=1200)
    assert sg.held() is True
    st = sg.refresh(db=None, now=t0 + 3600 + 120, spend=1200)
    assert st["hold"] is False
    assert st["hour_usd"] == 0


def test_forty_one_done_episodes_in_an_hour_trips(tmp_path, monkeypatch):
    monkeypatch.setenv("DUBSTUDIO_HOUR_GATE_PATH", str(tmp_path / "gate.json"))
    monkeypatch.setenv("DUBSTUDIO_EPS_PER_HOUR", "40")
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    now = 1_700_000_000
    for n in range(41):
        _ep(db, sid, tmp_path, n + 1, "done", updated=now - 100)
    st = sg.refresh(db, now=now, spend=10)
    assert st["hold"] is True
    assert st["hour_eps"] == 41


def test_runner_parks_processing_and_will_not_start_next(tmp_path, monkeypatch):
    monkeypatch.setenv("DUBSTUDIO_HOUR_GATE_PATH", str(tmp_path / "gate.json"))
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    a = _ep(db, sid, tmp_path, 1, "processing")
    b = _ep(db, sid, tmp_path, 2, "queued")
    db.insert("jobs", episode_id=a, run=1, step="analyze", ord=1, status="running", needs=[], resource="cpu")
    db.insert("jobs", episode_id=b, run=1, step="analyze", ord=1, status="waiting", needs=[], resource="cpu")
    db.update("episodes", b, resume=1, queued=1)
    r = Runner(db)
    r._keep_awake = lambda on: None
    r.cancel = lambda jid: db.update("jobs", jid, status="cancelled")
    monkeypatch.setattr(sg, "refresh", lambda db=None, **k: {
        "hold": True, "hour_usd": 200, "hour_eps": 0, "usd_cap": 150, "eps_cap": 40,
        "reason": "$200 in an hour", "message": "Sameer — hold",
    })
    monkeypatch.setattr(sg, "held", lambda: True)
    r._hold_openrouter_hour()
    assert db.one("SELECT status, resume FROM episodes WHERE id=?", (a,))["status"] == "queued"
    assert db.one("SELECT status FROM jobs WHERE episode_id=?", (a,))["status"] == "waiting"
    r.start_next()
    assert db.one("SELECT status FROM episodes WHERE id=?", (a,))["status"] == "queued"
    assert db.one("SELECT status FROM episodes WHERE id=?", (b,))["status"] == "queued"


def test_exactly_150_dollars_does_not_hold_but_a_cent_over_does(tmp_path, monkeypatch):
    monkeypatch.setenv("DUBSTUDIO_HOUR_GATE_PATH", str(tmp_path / "gate.json"))
    t0 = 1_700_000_000
    sg.refresh(db=None, now=t0, spend=1000)
    st = sg.refresh(db=None, now=t0 + 100, spend=1150)
    assert st["hold"] is False and st["hour_usd"] == 150
    st = sg.refresh(db=None, now=t0 + 200, spend=1150.01)
    assert st["hold"] is True


def test_seventy_done_episodes_is_under_the_live_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("DUBSTUDIO_HOUR_GATE_PATH", str(tmp_path / "gate.json"))
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    now = 1_700_000_000
    for n in range(70):
        _ep(db, sid, tmp_path, n + 1, "done", updated=now - 100)
    st = sg.refresh(db, now=now, spend=10)
    assert st["hold"] is False
    assert st["hour_eps"] == 70
    assert st["eps_cap"] == 70


def test_forty_done_episodes_is_under_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("DUBSTUDIO_HOUR_GATE_PATH", str(tmp_path / "gate.json"))
    monkeypatch.setenv("DUBSTUDIO_EPS_PER_HOUR", "40")
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    now = 1_700_000_000
    for n in range(40):
        _ep(db, sid, tmp_path, n + 1, "done", updated=now - 100)
    _ep(db, sid, tmp_path, 99, "done", updated=now - 4000)  # older than an hour
    st = sg.refresh(db, now=now, spend=10)
    assert st["hold"] is False
    assert st["hour_eps"] == 40


def test_first_spend_sample_does_not_trip(tmp_path, monkeypatch):
    monkeypatch.setenv("DUBSTUDIO_HOUR_GATE_PATH", str(tmp_path / "gate.json"))
    st = sg.refresh(db=None, now=1_700_000_000, spend=8000)
    assert st["hold"] is False
    assert st["hour_usd"] == 0


def test_env_usd_cap_override(tmp_path, monkeypatch):
    monkeypatch.setenv("DUBSTUDIO_HOUR_GATE_PATH", str(tmp_path / "gate.json"))
    monkeypatch.setenv("DUBSTUDIO_OPENROUTER_USD_PER_HOUR", "10")
    t0 = 1_700_000_000
    sg.refresh(db=None, now=t0, spend=0)
    st = sg.refresh(db=None, now=t0 + 10, spend=11)
    assert st["hold"] is True
    assert st["usd_cap"] == 10


def test_chat_is_blocked_when_the_hour_cap_holds(tmp_path, monkeypatch):
    import pytest
    from dubstudio import ai
    monkeypatch.setenv("DUBSTUDIO_HOUR_GATE_PATH", str(tmp_path / "gate.json"))
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.delenv("AI_PROVIDER", raising=False)
    t0 = 1_700_000_000
    sg.refresh(db=None, now=t0, spend=0)
    sg.refresh(db=None, now=t0 + 10, spend=200)
    monkeypatch.setattr(ai, "_req", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no OpenRouter call")))
    with pytest.raises(RuntimeError, match="Factory is on hold"):
        ai.chat("hello")


def test_chat_is_blocked_when_manas_pauses_processing(tmp_path, monkeypatch):
    import pytest
    from dubstudio import ai
    monkeypatch.setenv("DUBSTUDIO_HOUR_GATE_PATH", str(tmp_path / "gate.json"))
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.delenv("AI_PROVIDER", raising=False)
    sg.set_paused(True, by="manas")
    monkeypatch.setattr(ai, "_req", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no OpenRouter call")))
    with pytest.raises(RuntimeError, match="until Sameer turns processing on"):
        ai.chat("hello")


def test_chat_runs_when_under_cap(tmp_path, monkeypatch):
    from dubstudio import ai
    monkeypatch.setenv("DUBSTUDIO_HOUR_GATE_PATH", str(tmp_path / "gate.json"))
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.delenv("AI_PROVIDER", raising=False)
    sg.refresh(db=None, now=1_700_000_000, spend=10)
    monkeypatch.setattr(ai, "_req", lambda *a, **k: {
        "choices": [{"message": {"content": "ok"}}], "usage": {"cost": 0.001},
    })
    text, _ = ai.chat("hello")
    assert text == "ok"


def test_banner_message_clears_after_three_minutes_but_hold_stays(tmp_path, monkeypatch):
    monkeypatch.setenv("DUBSTUDIO_HOUR_GATE_PATH", str(tmp_path / "gate.json"))
    t0 = 1_700_000_000
    sg.refresh(db=None, now=t0, spend=0)
    st = sg.refresh(db=None, now=t0 + 10, spend=200)
    assert st["hold"] is True
    assert "Sameer" in (st["message"] or "")
    later = sg.status(now=t0 + 10 + 181)
    assert later["hold"] is True
    assert later["message"] is None


def test_existing_hold_without_hold_since_does_not_keep_the_banner(tmp_path, monkeypatch):
    monkeypatch.setenv("DUBSTUDIO_HOUR_GATE_PATH", str(tmp_path / "gate.json"))
    t0 = 1_700_000_000
    sg.refresh(db=None, now=t0, spend=0)
    sg.refresh(db=None, now=t0 + 10, spend=200)
    d = sg._load()
    d["hold_since"] = None
    sg._save(d)
    st = sg.refresh(db=None, now=t0 + 20, spend=200)
    assert st["hold"] is True
    assert st["message"] is None


def test_ai_gate_stops_when_hour_cap_is_held(tmp_path, monkeypatch):
    monkeypatch.setenv("DUBSTUDIO_HOUR_GATE_PATH", str(tmp_path / "gate.json"))
    import pytest
    from dubstudio import ai
    from dubstudio.runner import Runner
    monkeypatch.setenv("DUBSTUDIO_HOUR_GATE_PATH", str(tmp_path / "gate.json"))
    monkeypatch.setenv("AI_PROVIDER", "openrouter")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.setattr(ai, "available", lambda: True)
    monkeypatch.setattr(ai, "provider", lambda: "openrouter")
    monkeypatch.setattr(ai, "key_info", lambda ttl=60: {
        "spend": 10, "max_budget": 10000, "credits_left": 50, "credits_used": 1, "credits_total": 51,
    })
    t0 = 1_700_000_000
    sg.refresh(db=None, now=t0, spend=0)
    sg.refresh(db=None, now=t0 + 10, spend=200)
    with pytest.raises(RuntimeError, match="Sameer"):
        Runner.ai_gate()


def test_manual_pause_survives_hour_refresh_under_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("DUBSTUDIO_HOUR_GATE_PATH", str(tmp_path / "gate.json"))
    sg.set_paused(True, by="manas")
    assert sg.paused() is True
    assert sg.held() is True
    t0 = 1_700_000_000
    st = sg.refresh(db=None, now=t0, spend=10)
    assert st["paused"] is True
    assert st["hold"] is False
    assert st["processing_off"] is True
    assert "Sameer" in (st["message"] or "")
    sg.set_paused(False)
    assert sg.held() is False
    assert sg.refresh(db=None, now=t0 + 10, spend=10)["paused"] is False


def test_manual_pause_parks_processing_and_sheet_still_queues(tmp_path, monkeypatch):
    monkeypatch.setenv("DUBSTUDIO_HOUR_GATE_PATH", str(tmp_path / "gate.json"))
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = _show(db, tmp_path)
    a = _ep(db, sid, tmp_path, 1, "processing")
    db.insert("jobs", episode_id=a, run=1, step="analyze", ord=1, status="running", needs=[], resource="cpu")
    fresh = _ep(db, sid, tmp_path, 2, "new")
    r = Runner(db)
    r._keep_awake = lambda on: None
    r.cancel = lambda jid: db.update("jobs", jid, status="cancelled")
    r.episode_context = lambda eid: ({}, db.one("SELECT * FROM episodes WHERE id=?", (eid,)),
                                     {"src_video": "v", "dub_audio": "a"})
    created = []
    monkeypatch.setattr(r, "create_run", lambda eid: created.append(eid) or 1)
    sg.set_paused(True, by="manas")
    r._hold_openrouter_hour()
    assert db.one("SELECT status FROM episodes WHERE id=?", (a,))["status"] == "queued"
    assert db.one("SELECT status, message FROM jobs WHERE episode_id=?", (a,))["status"] == "waiting"
    out = r.submit(fresh)
    assert out["queued"] is True
    assert created == []
    assert db.one("SELECT status FROM episodes WHERE id=?", (fresh,))["status"] == "queued"
    r.start_next()
    assert db.one("SELECT status FROM episodes WHERE id=?", (fresh,))["status"] == "queued"
    sg.set_paused(False)
    r.start_next()
    assert created == [fresh]


def test_pause_is_restored_from_the_database_after_the_file_is_gone(tmp_path, monkeypatch):
    monkeypatch.setenv("DUBSTUDIO_HOUR_GATE_PATH", str(tmp_path / "gate.json"))
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sg.set_paused(True, by="manas", db=db)
    (tmp_path / "gate.json").unlink()
    st = sg.restore(db)
    assert st["paused"] is True
    assert "Sameer" in (st["message"] or "")


def test_editor_cannot_toggle_processing_pause(tmp_path, monkeypatch):
    monkeypatch.setenv("DUBSTUDIO_HOUR_GATE_PATH", str(tmp_path / "gate.json"))
    monkeypatch.setenv("ADMIN_USERNAME", "owner")
    assert sg.can_toggle({"username": "manas"}) is True
    assert sg.can_toggle({"username": "owner"}) is True
    assert sg.can_toggle({"username": "luca"}) is False
    assert sg.can_toggle({"username": "Manas"}) is True
