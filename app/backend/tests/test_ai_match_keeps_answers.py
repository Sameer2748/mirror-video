"""TRAITALYUS 1 (28 Dec 2026): the source had every line, 20 of 203 came out without footage. One clash refused all of
the AI's answers, and rows scattered between matched rows were never asked."""
import json

from dubstudio.pipeline import ai_match as am
from dubstudio.pipeline import decisions as dec


def _prep(work, n, auto):
    rows = lambda c: [{"text": f"{c}{i} word{i}", "start_ms": i * 1000, "end_ms": i * 1000 + 900} for i in range(n)]
    p = {"dub": rows("d"), "src": rows("s"), "auto": {str(k): {"src": v, "kind": "DP match", "score": 0.6} for k, v in auto.items()},
         "sim": [[0.1] * n for _ in range(n)]}
    work.mkdir(parents=True, exist_ok=True)
    (work / "prep.json").write_text(json.dumps(p))
    return p


def _check(work):
    def check(spec):
        scratch, _ = dec._scratch_for_check(work, spec)
        ov = dec.overlap_pairs(scratch)
        return {"ok": not ov, "problems": ["shared footage"] if ov else [], "overlaps": ov}
    return check


def test_scattered_rows_are_asked_in_small_groups(tmp_path):
    flagged = [132, 133, 138, 143, 145, 147, 151, 152, 154]
    p = {"dub": [{"text": "x"}] * 203, "auto": {str(i): {"src": i} for i in range(203) if i not in flagged}}
    ask, _, hole = am._scope_flagged(tmp_path, p, flagged)
    assert hole == [] and sorted(sum(ask, [])) == flagged
    assert all(2 <= len(c) <= am.MAX_AI_CLUSTER for c in ask)


def test_an_unbroken_hole_is_skipped_and_the_rows_near_it_are_asked(tmp_path):
    flagged = [2, 4] + list(range(6, 30)) + [32]
    p = {"dub": [{"text": "x"}] * 60, "auto": {str(i): {"src": i} for i in range(60) if i not in flagged}}
    ask, _, hole = am._scope_flagged(tmp_path, p, flagged)
    assert hole == list(range(6, 30)) and sorted(sum(ask, [])) == [2, 4, 32]


def test_one_clash_does_not_cost_the_other_answers(tmp_path, monkeypatch):
    """Rows 2 and 20 clash far apart and the second look does not solve it: row 10's answer must survive."""
    w = tmp_path / "w"
    _prep(w, 30, {i: i for i in range(30) if i not in (10, 20)})
    said = {10: 10, 20: 2}

    def chat(prompt, **k):
        return json.dumps({"decisions": [{"row": r, "action": "assign", "src": s, "reason": "x", "confidence": 0.9}
                                         for r, s in said.items()]}), {}

    monkeypatch.setattr(am.ai, "chat", chat)
    monkeypatch.setattr(am.ai, "settings", lambda: {"AI_MODEL": "test"})
    am.auto_match(w, _check(w), log=lambda m: None, review_unused_lines=False, review_all_rows=False)
    D = json.loads((w / "decisions.json").read_text())
    assert D["assign"]["10"]["src"] == 10
    assert dec.overlap_pairs(w) == [] and not (w / "spec_ai_failed.py").exists()


def test_a_real_hole_stays_not_found(tmp_path, monkeypatch):
    """Rows 5-24 are not in this source: no neighbour's footage is spread over them. Row 28 is a missed clause."""
    w = tmp_path / "w"
    hole = list(range(5, 25))
    _prep(w, 40, {i: i for i in range(40) if i not in hole + [28]})
    monkeypatch.setattr(am.ai, "chat", lambda *a, **k: (json.dumps({"decisions": [
        {"row": 28, "action": "gap", "src": None, "reason": "added thought", "confidence": 0.9}]}), {}))
    monkeypatch.setattr(am.ai, "settings", lambda: {"AI_MODEL": "test"})
    am.auto_match(w, _check(w), log=lambda m: None, review_unused_lines=False, review_all_rows=False)
    assert sorted(int(k) for k in json.loads((w / "decisions.json").read_text())["gap"]) == hole
