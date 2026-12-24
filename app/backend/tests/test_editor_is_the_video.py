"""24 Dec 2026, BOD DE US 14 and 15: what the editor shows is what the video gets: the zoom of a clip (its place, and in the
transitions next to it) and the transition of every cut."""
import importlib.util, json, subprocess, sys
from pathlib import Path

import numpy as np
import pytest

from dubstudio import cloud, deliver, timeline as tlm
from dubstudio.db import DB
from test_editor import write_manifest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("dubstitch_tr", ROOT / "pipeline_tools" / "dubstitch.py")
D = importlib.util.module_from_spec(spec); spec.loader.exec_module(D)
SEG = lambda a, b, u, v, **k: dict(it_start_ms=a, it_end_ms=b, us_start_ms=u, us_end_ms=v, it_idx=0, stretch_factor=1.0, **k)


def test_both_sides_pick_the_same_styles():
    steps = (ROOT / "dubstudio" / "pipeline" / "steps.py").read_text()
    assert f'"--styles", "{",".join(tlm.AUTO_STYLES)}", "--seed", "{tlm.AUTO_SEED}"' in steps
    assert {k: v[1] for k, v in tlm.TRANSITIONS.items()} == D.TRANSITION_HALF
    ch = ["auto", "none", "glow", "auto", "auto", "zoom_blur"] * 30
    got = tlm.pick_transitions(ch)
    assert got == D.pick_transitions(ch, list(tlm.AUTO_STYLES), tlm.AUTO_SEED)
    assert got[1] is None and got[2] == "glow" and all(a != b for a, b in zip(got[2::6], got[3::6]))


def test_the_zoom_is_where_the_editor_put_it():
    own = D.clip_frame({"zoom": 1.9, "pan_x": 0, "pan_y": 0}, 1.0, 1080, 1080)
    assert own.startswith("crop=iw/1.9000:ih/1.9000:(iw-iw/1.9000)*0.5000:(ih-ih/1.9000)*0.5000")      # the centre
    assert D.clip_frame({"zoom": 1.08}, 1.0, 1080, 1080) == D.hide_frame({"zoom": 1.08}, 1.0, 1080, 1080)      # B-roll: as before
    hide = {"zoom": 1.9, "pan_x": 0, "pan_y": 1}
    assert D.clip_frame(hide, 1.24, 1080, 1080) == D.hide_frame(hide, 1.24, 1080, 1080)        # captions hidden: the top, as before
    assert D.clip_frame({}, 1.0, 1080, 1080) is None and D.clip_frame({"pan_x": 0, "pan_y": 0}, None, 1080, 1080) is None


def test_a_transition_on_footage_that_continues_is_kept_only_when_asked():
    segs = [SEG(0, 1000, 0, 1000), SEG(1000, 2000, 1000, 2000), SEG(2000, 3000, 9000, 10000, zoom=1.6, pan_x=0, pan_y=0)]
    assert [q["t"] for q in D.clip_switches({}, segs, 50)] == [2.0]
    assert [q["t"] for q in D.clip_switches({}, segs, 50, wanted=lambda ms: abs(ms - 1000) < 60)] == [1.0, 2.0]
    q = D.clip_switches({}, segs, 50)[0]
    assert q["inn"]["frame"] == {"zoom": 1.6, "pan_x": 0, "pan_y": 0} and "frame" not in q["out"]


def _work(tmp_path, scene=True):
    w = tmp_path / "w"
    write_manifest(w, [(0, 1000, 0, 1000), (1000, 2000, 5000, 6000), (2000, 3000, 6000, 7000), (3000, 4000, 20000, 21000), (4000, 5000, 30000, 31000)], 5000)
    if scene:
        (w / "manifest_groups.auto.json").write_text((w / "manifest_groups.json").read_text())
    tl = tlm.build_v1(w)
    c = tl["clips"][1]; assert (c["t0"], c["t1"]) == (1000, 3000)                    # the editor joins footage that goes on; cut it again
    tl["clips"][1:2] = [dict(c, t1=2000, s1=6000), dict(c, id="cut", t0=2000, s0=6000)]
    return w, tl


def test_what_the_editor_shows_is_written_for_the_rented_machine(tmp_path):
    w, tl = _work(tmp_path)
    tl["clips"][3]["tin"] = "glow"; tl["clips"][2]["tin"] = "fade_white"; tl["clips"][4]["tin"] = "none"
    shown = tlm.resolve_transitions(tl, w, "auto")
    assert [(q["t"], q["picked"]) for q in shown] == [(1000, False), (2000, True), (3000, True), (4000, True)]
    assert [q["style"] for q in shown[1:]] == ["fade_white", "glow", None] and shown[0]["style"] in tlm.AUTO_STYLES
    assert shown[2]["hb"] == 250 and shown[1]["ha"] == 400
    tlm.write_manifest(w, tl, 7); tlm.write_transition_plan(w, tl, "auto")
    (w / "lib.json").write_text(json.dumps({"shots": []}))
    script = ROOT / "dubstudio" / "pipeline" / "scene_transitions.py"           # what runs on the machine, alone
    run = lambda: subprocess.run([sys.executable, str(script), str(w), str(w / "lib.json")], check=True, capture_output=True)
    run(); want = {str(q["t"]): q["style"] or "none" for q in shown}
    assert json.loads((w / tlm.TPLAN).read_text())["cuts"] == want
    assert tlm.apply_editor_transitions(w) == 3 and json.loads((w / tlm.TPLAN).read_text())["cuts"] == want
    m = json.loads((w / "manifest_groups.json").read_text()); m["dub_studio"]["version"] = 8          # another edit list
    (w / "manifest_groups.json").write_text(json.dumps(m)); run()
    assert json.loads((w / tlm.TPLAN).read_text())["cuts"] == {"1000": "auto", "3000": "auto", "4000": "auto"}
    assert tlm.apply_editor_transitions(w) == 0
    assert '"scene_transitions.py": "/work/_app/dubstudio/pipeline/scene_transitions.py"' in cloud.CHAIN_DRIVER


def test_mine_only_leaves_the_other_cuts_hard(tmp_path):
    w, tl = _work(tmp_path)
    tl["clips"][3]["tin"] = "glow"
    assert [q["style"] for q in tlm.resolve_transitions(tl, w, "none")] == [None, "glow", None]


def _ff(*a):
    subprocess.run(["ffmpeg", "-y", "-v", "error", *a], check=True)


@pytest.mark.parametrize("pan_y,row", [(0, 150), (1, 240)])
def test_the_clip_and_its_transition_have_the_same_picture(tmp_path, pan_y, row):
    """A real render: a dark clip, then a zoomed one with a white caption bar at the bottom of the source."""
    src = tmp_path / "s.mp4"; dub = tmp_path / "d.wav"; w = tmp_path / "w"; w.mkdir()
    _ff("-f", "lavfi", "-i", "color=0x202020:s=320x320:r=25:d=8", "-vf", "drawbox=0:270:320:40:white:fill,drawbox=0:140:320:20:red:fill,drawbox=40:20:60:50:white:fill", "-pix_fmt", "yuv420p", str(src))
    _ff("-f", "lavfi", "-i", "sine=300:d=4", str(dub))
    segs = [SEG(0, 2000, 0, 2000), SEG(2000, 4000, 5000, 7000, zoom=1.6, pan_x=0, pan_y=pan_y)]
    segs[0].update(zoom=1.6, pan_x=0, pan_y=pan_y)
    (w / "manifest_groups.json").write_text(json.dumps({"total_ms": 4000, "segments": segs}))
    (w / "config.json").write_text(json.dumps({"src_video": str(src), "dub_audio": str(dub), "manifest": "manifest_groups.json"}))
    py = [sys.executable, str(ROOT / "pipeline_tools" / "dubstitch.py")]
    r = subprocess.run([*py, "render", "--work", str(w), "--subs", "keep"], capture_output=True, text=True); assert r.returncode == 0, r.stdout + r.stderr
    r = subprocess.run([*py, "verify", "--work", str(w)], capture_output=True, text=True); assert r.returncode == 0, r.stdout + r.stderr   # the sync check too
    (w / "p.json").write_text(json.dumps({"default": "none", "cuts": {"2000": "blur_dissolve"}}))
    c = json.loads((w / "config.json").read_text()); c["clean_nofx"] = c["video_out"]; (w / "config.json").write_text(json.dumps(c))
    out = tmp_path / "out.mp4"
    r = subprocess.run([*py, "transitions", "--work", str(w), "--out", str(out), "--plan", str(w / "p.json"), "--styles", "blur_dissolve", "--seed", "24"], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True).stdout
    F = np.frombuffer(raw, np.uint8).reshape(-1, 320, 320).astype(int)
    white = [(F[k][160:] > 200).sum() for k in (25, 44, 46, 48, 52, 54, 56, 75)]
    if pan_y == 0:
        assert max(white) == 0                                   # the centre: the caption is out of the picture, also in the mix
    else:
        assert min(white[0], white[1], white[6], white[7]) > 5000            # the bottom: it is in, in the mix as well
    assert abs(F[25] - F[43]).mean() < 6 and abs(F[75] - F[57]).mean() < 6


def test_a_render_just_asked_for_is_not_the_one_before(tmp_path, monkeypatch):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="B", code="B", folder="x", profile={}); eid = db.insert("episodes", show_id=sid, number=15, status="processing", work_dir="w", output_dir="o")
    for k, st in enumerate(("render", "check")):
        db.insert("jobs", episode_id=eid, run=1, step=st, ord=k, status="done", started=100, finished=200, needs=[])
    r = type("R", (), dict(latest_run=lambda s, e: 1, final_check_result=lambda s, j: dict(passed=True, lines=[])))()
    row = lambda: db.one("SELECT * FROM renders WHERE episode_id=?", (eid,))
    db.insert("renders", episode_id=eid, version=2, status="waiting", created=1000)
    assert deliver.render_state(db, r, row())["status"] == "waiting" and row()["finished"] is None
    db.update("renders", row()["id"], status="done", finished=200)                 # a row closed that way before the fix
    assert deliver.render_state(db, r, row())["status"] == "waiting"
    db.ex("UPDATE jobs SET started=1001, finished=1500")
    assert deliver.render_state(db, r, row())["finished"] == 1500 and row()["finished"] == 1500
