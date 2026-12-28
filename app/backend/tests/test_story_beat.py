import json
from pathlib import Path

from dubstudio.pipeline import decisions as dec
from dubstudio.pipeline import story_beat as sb
from dubstudio.pipeline.steps import plan
from dubstudio import presets


def _sents(work, side, rows):
    (Path(work) / f"sentences_{side}.json").write_text(json.dumps({
        "sentences": [
            {"idx": i, "text": t, "start_ms": i * 1000, "end_ms": i * 1000 + 900}
            for i, t in enumerate(rows)
        ]
    }))


def test_plan_checks_story_beats_before_matching():
    show = {"code": "TAB", "profile": presets.preset("NEW")}
    ep = {"number": 1, "work_dir": "/w", "output_dir": "/o"}
    _, st = plan(show, ep, {"src_video": "/v.mp4", "dub_audio": "/a.mp3"})
    names = [s["step"] for s in st]
    assert names.index("story_beat") < names.index("analyze")
    assert next(s for s in st if s["step"] == "analyze")["needs"] == ["story_beat"]


def test_same_story_start_middle_end_is_ok(tmp_path):
    work = tmp_path / "ok"
    work.mkdir()
    lines = [f"Natalia nodded at the door then walked into the hall {i}" for i in range(24)]
    _sents(work, "dub", lines)
    _sents(work, "src", lines)
    data = sb.check(work)
    assert data["ok"] is True
    assert data["start"] == "same"
    assert data["matching_pct"] >= 70


def test_claude_empty_json_does_not_block_de_en_full_overlap(tmp_path):
    """Live GODSEED/IMTS: Claude returned no JSON; lexical DE vs EN cannot score start/end."""
    work = tmp_path / "deen"
    work.mkdir()
    dub = [f"Francis blickte auf das Foto und ging zum Reitclub {i}" for i in range(24)]
    src = [f"Frankie looked at the photo and walked to the riding club {i}" for i in range(24)]
    _sents(work, "dub", dub)
    _sents(work, "src", src)

    def boom(_prompt):
        raise ValueError("no JSON in model reply: ")

    data = sb.check(work, chat=boom)
    assert data["matching_pct"] >= 70
    assert data["ok"] is True
    assert data["via"] == "lexical"


def test_source_start_in_our_middle_is_not_ok(tmp_path):
    work = tmp_path / "off"
    work.mkdir()
    prologue = [f"Wizard castle prologue unique words {i} dragon vault" for i in range(12)]
    shared = [f"Natalia nodded sharply at Phoebe in the hall {i}" for i in range(12)]
    _sents(work, "dub", prologue + shared)
    _sents(work, "src", shared + [f"Later unused source tail {i}" for i in range(12)])
    data = sb.check(work)
    assert data["ok"] is False
    assert data["unmatching_pct"] >= 30
    assert data["start"] != "same"


def test_proceed_gaps_the_missing_half_and_skips_too_many_gaps(tmp_path):
    work = tmp_path / "part"
    work.mkdir()
    prologue = [f"Wizard castle prologue unique words {i} dragon vault" for i in range(12)]
    shared = [f"Natalia nodded sharply at Phoebe in the hall {i}" for i in range(12)]
    _sents(work, "dub", prologue + shared)
    _sents(work, "src", shared)
    sb.check(work)
    sb.proceed(work)
    dub = [{"text": t, "start_ms": i * 1000, "end_ms": i * 1000 + 900}
           for i, t in enumerate(prologue + shared)]
    auto = {i: {"src": max(0, i - 12), "kind": "DP match"} for i in range(24)}
    kept = sb.drop_unmatched_auto(work, auto, dub)
    assert all(int(k) >= 12 for k in kept)
    assert 0 not in {int(k) for k in kept}
    p = {"dub": dub, "src": [{"text": t} for t in shared], "auto": {str(k): v for k, v in kept.items()}}
    (work / "prep.json").write_text(json.dumps(p))
    D = {"groups": [], "assign": {}, "confirm": {}, "repeat": {}, "gap": {}, "unused_notes": {}}
    sb.stamp_story_gaps(work, D)
    (work / "decisions.json").write_text(json.dumps(D))
    assert sb.story_gap_n(work) >= 10
    assert dec.too_many_gaps(work) is False
    assert sb.unmatched_covers(work, 0.0, 5.0) is True
    assert sb.unmatched_covers(work, 15.0, 20.0) is False
    import sys
    from pathlib import Path as P
    sys.path.insert(0, str(P(__file__).resolve().parents[1] / "pipeline_tools"))
    import dubstitch as D
    assert D.keep_story_black(work, 0, 5000) is True
    assert D.keep_story_black(work, 15000, 20000) is False


def test_missing_end_is_edge_not_middle_even_without_proceed(tmp_path):
    """EP199b: start matches, source ends early. Last-half not-found is black+render, not an editor hole / B-roll."""
    work = tmp_path / "end"
    work.mkdir()
    _sents(work, "dub", [f"deal secret dragon {i}" for i in range(12)] + [f"later sect message {i}" for i in range(12)])
    _sents(work, "src", [f"deal secret dragon {i}" for i in range(12)])
    (work / "story_beat.json").write_text(json.dumps({
        "ok": False, "proceed": False, "start": "same", "middle": "none", "end": "none",
        "overlap_dub_start_ms": 0, "overlap_dub_end_ms": 11900, "matching_pct": 50,
    }))
    dub = [{"text": "x", "start_ms": i * 1000, "end_ms": i * 1000 + 900} for i in range(24)]
    assert 20 in sb.unmatched_indices(work, dub)
    assert 0 not in sb.unmatched_indices(work, dub)
    assert sb.unmatched_covers(work, 20.0, 21.0) is True
    assert sb.unmatched_covers(work, 2.0, 3.0) is False
    (work / "decisions.json").write_text(json.dumps({
        "groups": [], "assign": {}, "confirm": {}, "repeat": {},
        "gap": {str(i): "not found" for i in range(12, 24)}, "unused_notes": {},
    }))
    skip = sb.unmatched_row_set(work)
    assert 20 in skip and 12 in skip
    import sys
    from pathlib import Path as P
    sys.path.insert(0, str(P(__file__).resolve().parents[1] / "pipeline_tools"))
    import dubstitch as D
    assert D.keep_story_black(work, 20000, 21000) is True
    assert D.keep_story_black(work, 2000, 3000) is False


def test_start_and_end_found_middle_gap_waits_for_editor(tmp_path):
    work = tmp_path / "mid"
    work.mkdir()
    (work / "story_beat.json").write_text(json.dumps({
        "ok": True, "proceed": False, "start": "same", "middle": "same", "end": "same",
        "overlap_dub_start_ms": 0, "overlap_dub_end_ms": 9000, "matching_pct": 100,
    }))
    dub = [{"text": "x", "start_ms": i * 1000, "end_ms": i * 1000 + 900} for i in range(10)]
    assert sb.unmatched_indices(work, dub) == set()
    ov = sb.overlap_row_set(work, dub)
    assert ov == set(range(9))
    (work / "decisions.json").write_text(json.dumps({
        "gap": {"4": "no automatic match"}, "groups": [], "assign": {}, "confirm": {}, "repeat": {}, "unused_notes": {},
    }))
    assert 4 in sb.unmatched_row_set(work)


def test_ordinary_not_found_does_not_stop_matching_gate(tmp_path):
    """Middle not-found rows stay gaps for the editor; Check matching does not park the run."""
    w = tmp_path / "g"
    w.mkdir()
    dub = [{"text": f"D{i} word extra"} for i in range(10)]
    src = [{"text": f"S{i} word extra"} for i in range(10)]
    (w / "prep.json").write_text(json.dumps({"dub": dub, "src": src, "auto": {"0": {"src": 0, "kind": "DP match"}}}))
    (w / "decisions.json").write_text(json.dumps({
        "groups": [], "assign": {}, "confirm": {}, "repeat": {},
        "gap": {str(i): "x" for i in range(1, 9)}, "unused_notes": {},
    }))
    assert dec.too_many_gaps(w) is False


def test_match_visit_waits_for_story_beat(tmp_path, monkeypatch):
    from dubstudio.runner import Runner
    from dubstudio import cloud
    work = tmp_path / "work"
    work.mkdir()
    (work / "sentences_src.json").write_text("{}")
    (work / "sentences_dub.json").write_text("{}")
    log = tmp_path / "job.log"
    ctx = {"W": str(work)}
    def job(step, status="waiting"):
        return {"id": hash(step) % 10000, "episode_id": 1, "run": 1, "step": step, "status": status,
                "log_path": str(log), "params": {"cmd": ["{py}", "dubstitch.py", step], "ctx": ctx}}
    sent = {}
    monkeypatch.setattr(cloud, "run_chain", lambda *a, **k: sent.update(steps=[n for n, _ in a[3]]) or {"ok": True, "rc": 0})
    runner = Runner(None)
    runner._jobs_by_step = lambda j: {
        "mksrt_dub": job("mksrt_dub"),
        "sentences_src": job("sentences_src"),
        "sentences_dub": job("sentences_dub"),
        "story_beat": job("story_beat", "needs_input"),
        "analyze": job("analyze"),
        "merged": job("merged"),
    }
    runner.episode_context = lambda eid: ({"code": "X"}, {"id": 1, "number": 1, "work_dir": str(work)}, {})
    runner._set = lambda j, **vals: None
    runner._expand = lambda cmd: cmd
    runner._wait_for_work_files = lambda *a, **k: True
    runner._run_match(job("mksrt_dub"))
    assert "analyze" not in sent.get("steps", [])
    assert "merged" not in sent.get("steps", [])


def test_match_visit_does_not_run_when_story_beat_done_without_proceed(tmp_path, monkeypatch):
    """Live IMTSDEUSWSUBS 261: story_beat job was `done` but proceed was still false."""
    from dubstudio.runner import Runner
    from dubstudio import cloud
    work = tmp_path / "work"
    work.mkdir()
    (work / "sentences_src.json").write_text("{}")
    (work / "sentences_dub.json").write_text("{}")
    (work / "story_beat.json").write_text(json.dumps({
        "ok": False, "proceed": False, "matching_pct": 51, "unmatching_pct": 49,
        "overlap_dub_start_ms": 770, "overlap_dub_end_ms": 421000,
    }))
    log = tmp_path / "job.log"
    ctx = {"W": str(work)}
    def job(step, status="waiting"):
        return {"id": hash(step) % 10000, "episode_id": 1, "run": 1, "step": step, "status": status,
                "log_path": str(log), "params": {"cmd": ["{py}", "dubstitch.py", step], "ctx": ctx}}
    sent = {}
    monkeypatch.setattr(cloud, "run_chain", lambda *a, **k: sent.update(steps=[n for n, _ in a[3]]) or {"ok": True, "rc": 0})
    runner = Runner(None)
    runner._jobs_by_step = lambda j: {
        "mksrt_dub": job("mksrt_dub"),
        "sentences_src": job("sentences_src"),
        "sentences_dub": job("sentences_dub"),
        "story_beat": job("story_beat", "done"),
        "analyze": job("analyze"),
        "merged": job("merged"),
    }
    runner.episode_context = lambda eid: ({"code": "X"}, {"id": 1, "number": 1, "work_dir": str(work)}, {})
    runner._set = lambda j, **vals: None
    runner._expand = lambda cmd: cmd
    runner._wait_for_work_files = lambda *a, **k: True
    runner._run_match(job("mksrt_dub"))
    assert "analyze" not in sent.get("steps", [])


def _window(work, n, a, b, **kw):
    work.mkdir()
    (work / "story_beat.json").write_text(json.dumps({
        "ok": False, "proceed": False, "start": "none", "middle": "none", "end": "same",
        "overlap_dub_start_ms": a, "overlap_dub_end_ms": b, "matching_pct": 6, **kw}))
    return [{"text": "x", "start_ms": i * 1000, "end_ms": i * 1000 + 900} for i in range(n)]


def test_wrong_story_window_grows_over_lines_that_match(tmp_path):
    """WBTITALYUS 26: the check said 6%, so 109 of 123 lines were called not found while they were in the source."""
    work = tmp_path / "wrong"
    dub = _window(work, 100, 94000, 99900)
    auto = {i: {"src": i, "score": 0.7, "kind": "DP match"} for i in range(0, 100) if i % 3}
    assert sb.drop_unmatched_auto(work, auto, dub) == auto
    d = sb.load(work)
    assert d["ok"] and d["matching_pct"] == 100 and d["checked_pct"] == 6
    assert sb.unmatched_indices(work, dub) == set() and len(sb.overlap_row_set(work, dub)) == 100


def test_really_missing_half_stays_outside(tmp_path):
    work = tmp_path / "missing"
    dub = _window(work, 100, 50000, 99900)
    auto = {i: {"src": i, "score": 0.8, "kind": "DP match"} for i in range(50, 100)}
    auto.update({i: {"src": 60, "score": 0.55, "kind": "Case A reuse"} for i in range(0, 50)})
    auto.update({i: {"src": i, "score": 0.6, "kind": "DP match"} for i in range(0, 20)})      # 40%: chance matches
    kept = sb.drop_unmatched_auto(work, auto, dub)
    assert min(kept) == 50 and sb.load(work)["ok"] is False
