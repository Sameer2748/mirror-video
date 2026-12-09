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
