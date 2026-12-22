"""A retry after the rented machine is gone, and a dub whose sound was cut off."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from dubstudio import cloud, episode_cpu, storage
from dubstudio.runner import Runner

TOOL = Path(__file__).resolve().parents[1] / "pipeline_tools" / "dubstitch.py"


def _visit(monkeypatch, tmp_path, waiting):
    monkeypatch.setattr(storage, "configured", lambda: False)
    monkeypatch.delenv("DUBSTUDIO_SKIP_BOOKENDS", raising=False)
    steps = list(cloud.CHAIN) + ["qc", "check"]
    rows = [{"id": i, "episode_id": 9, "run": 1, "step": s, "status": "waiting" if s in waiting else "done",
             "params": {"cmd": ["{py}", s]}} for i, s in enumerate(steps, 1)]
    r = Runner.__new__(Runner)
    r.db = type("DB", (), {"q": lambda self, sql, a=(): rows})()
    r.episode_context = lambda eid: ({"code": "BTRFRUS", "profile": {}},
                                     {"id": eid, "number": 120, "work_dir": str(tmp_path), "output_dir": str(tmp_path / "o")}, {})
    r._expand = lambda cmd: list(cmd)
    r._translate_needs_dynsrt = lambda j: False
    r._tail_closing = lambda show, ep, by: ([("qc", ["qc"]), ("check", ["check"])], [])
    head = next(x for x in rows if x["status"] == "waiting")
    named, covered, _ = episode_cpu.commands(r, head)
    assert head["step"] in covered                      # or the scheduler never sends it
    return [n for n, _ in named]


@pytest.mark.parametrize("first", ["verify", "bookends", "trans_plan", "transitions", "subs_dub"])
def test_a_later_step_renders_again_when_the_picture_is_gone(monkeypatch, tmp_path, first):
    chain = list(cloud.CHAIN)
    names = _visit(monkeypatch, tmp_path, set(chain[chain.index(first):]) | {"qc", "check"})
    assert names[0] == "render"
    assert names.index("render") < names.index("bookends") < names.index("transitions") < names.index("subs_dub")
    assert names[names.index("transitions") - 1] == "clean_master"
    assert names.count("qc") == names.count("check") == 1


def test_a_check_only_retry_does_not_render(monkeypatch, tmp_path):
    monkeypatch.setattr(episode_cpu, "_add_sheet_if_mapping_missing", lambda *a: None)
    assert _visit(monkeypatch, tmp_path, {"check"}) == ["check"]


def _video(p, seconds, sound):
    subprocess.check_call(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc=size=160x160:rate=25:duration={seconds}",
                           "-f", "lavfi", "-i", f"sine=duration={sound}", "-c:a", "aac", "-pix_fmt", "yuv420p", str(p)])


def _run(*args):
    return subprocess.run([sys.executable, str(TOOL), *map(str, args)], capture_output=True, text=True)


def _work(tmp_path, clean):
    (tmp_path / "manifest_groups.json").write_text(json.dumps({"segments": [
        {"it_start_ms": 0, "it_end_ms": 3000, "us_start_ms": 0, "us_end_ms": 3000},
        {"it_start_ms": 3000, "it_end_ms": 6000, "us_start_ms": 1000, "us_end_ms": 4000}]}))
    (tmp_path / "config.json").write_text(json.dumps({"manifest": "manifest_groups.json", "video_manifest": "manifest_groups.json", "src_video": str(clean), "clean_nofx": str(clean), "clean_final": str(clean)}))


def test_transitions_refuses_sound_that_was_cut_off(tmp_path):
    good, bad = tmp_path / "clean_noglow.mp4", tmp_path / "short.mp4"
    _video(good, 6, 6)
    _video(bad, 6, 0.4)
    _work(tmp_path, good)
    r = _run("transitions", "--work", tmp_path, "--out", tmp_path / "X_final_clean.mp4")
    assert r.returncode == 0, r.stdout + r.stderr
    _work(tmp_path, bad)
    r = _run("transitions", "--work", tmp_path, "--out", tmp_path / "Y_final_clean.mp4")
    assert r.returncode and "sound was cut off" in r.stderr


def test_transitions_refuses_the_finished_video_of_an_earlier_render(tmp_path):
    old = tmp_path / "files" / "X_final_clean.mp4"; old.parent.mkdir()
    _video(old, 6, 6)
    _work(tmp_path, old)
    r = _run("transitions", "--work", tmp_path, "--out", tmp_path / "out" / "X_final_clean.mp4")
    assert r.returncode and "run `render` first" in r.stderr


def test_the_final_check_fails_a_video_whose_sound_stops(tmp_path):
    v = tmp_path / "X_final_clean.mp4"; s = tmp_path / "X_final_fr_subs.mp4"
    _video(v, 6, 0.4); _video(s, 6, 6)
    srt = tmp_path / "d.srt"; srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nHallo\n")
    _work(tmp_path, v)
    c = json.loads((tmp_path / "config.json").read_text())
    c.update(dub_srt=str(srt), subs_outputs={str(s): {"srt": str(srt)}})
    (tmp_path / "config.json").write_text(json.dumps(c))
    r = _run("check", "--work", tmp_path, "--expect-subs", "1")
    assert r.returncode and "X_final_clean.mp4: sound 0.4 s of 6.0 s" in r.stdout
    assert "X_final_fr_subs.mp4: sound" not in r.stdout
