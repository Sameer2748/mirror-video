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


def test_god_seed_shape_is_two_fat_clusters_zero_calls(tmp_path, monkeypatch):
    work = tmp_path / "gs"
    matched = set(range(0, 50)) | set(range(100, 110))
    _prep(work, n=186, auto=matched)
    monkeypatch.setattr(am.ai, "chat", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no Claude")))
    r = am.propose(work, log=lambda *_: None)
    assert r["usage"]["calls"] == 0
    assert r["_ask_rows"] == []
    assert len(r["_skip_fat"]) >= 80
