"""HIH 3/57, 29 Dec 2026: the machine got rough matches where two lines shared footage, `sheet` refused them, and
every retry carried the same copy. Every path to `sheet` now repairs that first."""
import json
import os
import subprocess
import sys
from pathlib import Path

from dubstudio import episode_cpu, storage
from dubstudio.pipeline import decisions as dec

BACKEND = Path(__file__).resolve().parent.parent
EMPTY = {"groups": [], "assign": {}, "confirm": {}, "repeat": {}, "gap": {}, "unused_notes": {}}


def _work(tmp_path, clash=True):
    w = tmp_path / "ep"; w.mkdir()
    dub = [{"text": f"D{i} word extra", "start_ms": i * 2000, "end_ms": i * 2000 + 800} for i in range(4)]
    src = [{"text": f"S{i} word extra", "start_ms": i * 2000, "end_ms": i * 2000 + 900} for i in range(4)]
    auto = {str(i): {"src": i, "kind": "DP match"} for i in range(4)}
    if clash:
        auto["2"] = {"src": 1, "kind": "DP match"}
    (w / "prep.json").write_text(json.dumps({"dub": dub, "src": src, "auto": auto}))
    (w / "decisions.json").write_text(json.dumps(EMPTY))
    return w


def test_repair_shared_joins_a_clash_and_leaves_good_decisions_alone(tmp_path):
    w = _work(tmp_path)
    assert dec.repair_shared(w) == 1
    assert dec.overlap_pairs(w) == []
    assert json.loads((w / "decisions.json").read_text())["groups"][0]["members"] == [1, 2]
    before = (w / "decisions.json").read_bytes()
    assert dec.repair_shared(w) == 0
    assert (w / "decisions.json").read_bytes() == before


def test_background_cover_uploads_the_repaired_copy_and_spec_last(tmp_path, monkeypatch):
    from dubstudio.runner import Runner
    w = _work(tmp_path)
    put = {}
    monkeypatch.setattr(storage, "fetch_work_files", lambda *a, **k: None)
    monkeypatch.setattr(storage, "work_key", lambda show, ep, rel: rel)
    monkeypatch.setattr(storage, "put_file", lambda p, key: put.__setitem__(key, Path(p).read_text()))
    r = Runner.__new__(Runner)
    r._auto_ai = lambda j, work: None
    r._cover_cpu_decisions({"id": 1, "episode_id": 9}, {"code": "HIH"}, {"id": 9, "work_dir": str(w)})
    assert json.loads(put["decisions.json"])["groups"][0]["members"] == [1, 2]
    assert "G([" in put["spec.py"]
    assert list(put)[-1] == "spec.py"


def _run(script, w, *args):
    (w / "_app").mkdir(exist_ok=True)
    link = w / "_app" / "dubstudio"
    if not link.exists():
        os.symlink(BACKEND / "dubstudio", link)
    return subprocess.run([sys.executable, "-c", script, *args], capture_output=True, text=True, timeout=60)


def test_machine_repairs_an_unrepaired_copy_after_the_wait(tmp_path):
    w = _work(tmp_path)
    up = tmp_path / "r2"; up.mkdir()
    (up / "spec.py").write_text("# unrepaired\n")
    (up / "decisions.json").write_text(json.dumps(EMPTY))
    r = _run(episode_cpu._DECISIONS_WAIT, w, str(w / "spec.py"), (up / "spec.py").as_uri(), "30",
             str(w / "decisions.json"), (up / "decisions.json").as_uri())
    assert r.returncode == 0, r.stderr
    assert "repaired 1 shared-footage pair(s)" in r.stdout
    assert dec.overlap_pairs(w) == []


def test_retry_from_sheet_repairs_first(tmp_path, monkeypatch):
    w = _work(tmp_path)
    monkeypatch.setattr(storage, "work_key", lambda show, ep, rel: rel)
    monkeypatch.setattr(storage, "presign", lambda *a, **k: "https://example/signed")
    rows = [{"id": 1, "episode_id": 9, "run": 1, "step": "decisions", "status": "done", "params": {}},
            {"id": 2, "episode_id": 9, "run": 1, "step": "sheet", "status": "waiting",
             "params": {"cmd": ["{py}", "{scripts}/dubstitch.py", "sheet"]}},
            {"id": 3, "episode_id": 9, "run": 1, "step": "manifest", "status": "waiting",
             "params": {"cmd": ["{py}", "{scripts}/dubstitch.py", "manifest"]}}]

    class R:
        class db:
            q = staticmethod(lambda sql, args: rows)
        episode_context = staticmethod(lambda eid: ({"code": "HIH"}, {"id": 9, "number": 3, "work_dir": str(w)}, {}))
        _expand = staticmethod(list)

    named, covered, order = episode_cpu.commands(R(), rows[1])
    assert [n for n, _ in named] == ["repair_decisions", "sheet", "manifest"] == order
    assert covered == ["sheet", "manifest"]
    r = _run(dict(named)["repair_decisions"][2], w, str(w))
    assert "repaired 1 shared-footage pair(s)" in r.stdout, r.stderr
    assert dec.overlap_pairs(w) == []
