"""AI matching: story-beat overlap only, skip fat unmatched blobs, one cluster retry."""
import json
from pathlib import Path

from dubstudio.pipeline import ai_match as am
from dubstudio.pipeline import story_beat as sb


def _prep(work, n=20, auto=None):
    dub = [{"text": f"d{i}", "start_ms": i * 1000, "end_ms": i * 1000 + 900} for i in range(n)]
    src = [{"text": f"s{i}", "start_ms": i * 1000, "end_ms": i * 1000 + 900} for i in range(n)]
    auto = {} if auto is None else {str(k): {"src": k, "kind": "DP match"} for k in auto}
    p = {"dub": dub, "src": src, "auto": auto, "sim": [[0.1] * n for _ in range(n)]}
    Path(work).mkdir(parents=True, exist_ok=True)
    (Path(work) / "prep.json").write_text(json.dumps(p))
    return p


def test_fat_unmatched_blob_is_not_sent_to_claude(tmp_path, monkeypatch):
    work = tmp_path / "fat"
    _prep(work, n=132, auto=())
    calls = []
    monkeypatch.setattr(am.ai, "chat", lambda *a, **k: calls.append(1) or ("{}", {}))
    r = am.propose(work, log=lambda *_: None)
    assert calls == []
    assert r["usage"]["calls"] == 0
    assert len(r["_skip_fat"]) == 132
    assert r["_ask_rows"] == []


def test_story_beat_overlap_skips_rows_outside_range(tmp_path, monkeypatch):
    work = tmp_path / "ov"
    p = _prep(work, n=20, auto=range(4, 20))  # flagged 0-3
    (work / "story_beat.json").write_text(json.dumps({
        "ok": False, "proceed": True, "start": "none", "end": "same",
        "overlap_dub_start_ms": 10000, "overlap_dub_end_ms": 19900, "matching_pct": 50,
    }))
    calls = []
    monkeypatch.setattr(am.ai, "chat", lambda *a, **k: calls.append(1) or ("{}", {}))
    r = am.propose(work, log=lambda *_: None)
    assert calls == []
    assert r["_skip_story"] == [0, 1, 2, 3]
    assert r["_ask_rows"] == []
    assert 0 not in (sb.overlap_row_set(work, p["dub"]) or set())
    assert 15 in sb.overlap_row_set(work, p["dub"])


def test_small_holes_in_overlap_get_one_call_and_one_retry(tmp_path, monkeypatch):
    work = tmp_path / "holes"
    _prep(work, n=20, auto=[i for i in range(20) if i not in (2, 3, 4)])
    (work / "story_beat.json").write_text(json.dumps({
        "ok": True, "proceed": False, "start": "same", "end": "same",
        "overlap_dub_start_ms": 0, "overlap_dub_end_ms": 19900, "matching_pct": 90,
    }))
    n = {"i": 0}

    def chat(*a, **k):
        n["i"] += 1
        if n["i"] == 1:
            return json.dumps({"decisions": [
                {"row": 2, "action": "gap", "src": None, "reason": "x", "confidence": 0.5},
            ]}), {"prompt_tokens": 1, "completion_tokens": 1}
        return json.dumps({"decisions": [
            {"row": 3, "action": "gap", "src": None, "reason": "x", "confidence": 0.5},
            {"row": 4, "action": "gap", "src": None, "reason": "x", "confidence": 0.5},
        ]}), {"prompt_tokens": 1, "completion_tokens": 1}

    monkeypatch.setattr(am.ai, "chat", chat)
    r = am.propose(work, log=lambda *_: None)
    assert r["_ask_rows"] == [2, 3, 4]
    assert n["i"] == 2
    assert r["usage"]["calls"] == 2
    assert {2, 3, 4}.issubset({x["row"] for x in r["proposals"] if x.get("action") == "gap"})


def test_eight_row_hole_is_asked_nine_is_skipped(tmp_path):
    p = {"dub": [{"text": "x"}] * 20}
    eight, _, fat8 = am._scope_flagged("/no-story", p, list(range(8)))
    nine, _, fat9 = am._scope_flagged("/no-story", p, list(range(9)))
    assert eight == [list(range(8))] and fat8 == []
    assert nine == [] and fat9 == list(range(9))


def test_small_hole_in_overlap_is_asked_fat_outside_is_not(tmp_path, monkeypatch):
    work = tmp_path / "mix"
    _prep(work, n=40, auto=list(range(3, 12)))  # flagged 0-2 and 12-39
    (work / "story_beat.json").write_text(json.dumps({
        "ok": False, "proceed": True, "start": "same", "end": "none",
        "overlap_dub_start_ms": 0, "overlap_dub_end_ms": 11900, "matching_pct": 40,
    }))
    calls = []
    monkeypatch.setattr(am.ai, "chat", lambda *a, **k: calls.append(1) or (
        json.dumps({"decisions": [{"row": i, "action": "gap", "src": None, "reason": "x", "confidence": 0.4}
                                  for i in (0, 1, 2)]}),
        {"prompt_tokens": 1, "completion_tokens": 1}))
    r = am.propose(work, log=lambda *_: None)
    assert r["_ask_rows"] == [0, 1, 2]
    assert calls == [1]  # answered first pass, no retry
    assert set(r["_skip_story"]) >= set(range(12, 40))


def test_no_story_beat_still_skips_a_fat_blob(tmp_path, monkeypatch):
    work = tmp_path / "nostory"
    _prep(work, n=20, auto=())
    monkeypatch.setattr(am.ai, "chat", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no Claude")))
    r = am.propose(work, log=lambda *_: None)
    assert r["usage"]["calls"] == 0
    assert r["_skip_fat"] == list(range(20))


def test_unanswered_cluster_retries_once_not_per_row(tmp_path, monkeypatch):
    work = tmp_path / "retry"
    _prep(work, n=10, auto=range(3, 10))
    n = {"i": 0}

    def chat(*a, **k):
        n["i"] += 1
        if n["i"] == 1:
            return "{}", {}
        return json.dumps({"decisions": [
            {"row": i, "action": "gap", "src": None, "reason": "x", "confidence": 0.4} for i in (0, 1, 2)
        ]}), {"prompt_tokens": 1, "completion_tokens": 1}

    monkeypatch.setattr(am.ai, "chat", chat)
    r = am.propose(work, log=lambda *_: None)
    assert n["i"] == 2
    assert r["usage"]["calls"] == 2


def test_third_pass_does_not_run(tmp_path, monkeypatch):
    """One retry only: if both replies skip rows, stop."""
    work = tmp_path / "once"
    _prep(work, n=10, auto=range(3, 10))
    n = {"i": 0}

    def chat(*a, **k):
        n["i"] += 1
        return "{}", {}

    monkeypatch.setattr(am.ai, "chat", chat)
    r = am.propose(work, log=lambda *_: None)
    assert n["i"] == 2
    assert all(x.get("action") == "none" for x in r["proposals"] if x["row"] in (0, 1, 2))


def test_review_rows_does_not_call_claude_when_only_rows_empty(tmp_path, monkeypatch):
    work = tmp_path / "rev"
    p = _prep(work, n=24, auto=range(24))
    spec = "# x\n"
    for i in range(24):
        spec += f'C({i},"ok")\n'
    monkeypatch.setattr(am, "_ask", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no review")))
    out, report = am.review_rows(work, p, spec, [], None, {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0},
                                 log=lambda *_: None, only_rows=set())
    assert report.get("skipped") is True
    assert out == spec


def test_god_seed_shape_is_two_fat_clusters_zero_calls(tmp_path, monkeypatch):
    work = tmp_path / "gs"
    matched = set(range(0, 50)) | set(range(100, 110))
    _prep(work, n=186, auto=matched)
    monkeypatch.setattr(am.ai, "chat", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no Claude")))
    r = am.propose(work, log=lambda *_: None)
    assert r["usage"]["calls"] == 0
    assert r["_ask_rows"] == []
    assert len(r["_skip_fat"]) >= 80
