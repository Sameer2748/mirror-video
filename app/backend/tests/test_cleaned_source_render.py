"""A cleaned source from the Cleaning tab to the burned subtitles."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from dubstudio import cloud, main, storage
from dubstudio.cleanup import adaptive, geometry as G, mapping as M
from test_m1 import make_show

ROOT = Path(__file__).resolve().parents[1]
FONT = ROOT / "assets" / "fonts" / "Poppins-Bold.ttf"
if not FONT.is_file():
    FONT = ROOT.parents[0] / "assets" / "fonts" / "Poppins-Bold.ttf"


def geo(n=50, box=(20, 120, 140, 150), size=160):
    return G.geometry_from_boxes([list(box)] * n, source_id="S", cleaned_id="C", width=size, height=size, fps_num=25,
                                 shots=[0] * n)


def test_compact_data_is_the_same_data_and_small(tmp_path):
    full = geo(20000)
    small = G.compact_geometry(full)
    assert len(json.dumps(small)) < 5000
    p = tmp_path / "g.json"; p.write_text(json.dumps(small))
    assert G.load_geometry(p)["frames"] == full["frames"]


def test_reused_source_broll_keeps_the_data_and_an_imported_clip_does_not_stop_the_render():
    seg = lambda a, b, **k: {"it_start_ms": a, "it_end_ms": b, "us_start_ms": 0, "us_end_ms": b - a, **k}
    clips = M.clips_from_manifest({"segments": [seg(0, 400, broll=True), seg(400, 800, video="/x/clip.mp4"),
                                                seg(800, 1200, zoom=2.0)]}, source_id="S", cleaned_id="C")
    runs = M.build_runs(clips, geo(), 25)["runs"]
    by = {r["clip_id"]: r["box"] for r in runs}
    assert by["seg0"] == [20, 120, 140, 150]
    assert by["seg1"] is None
    assert by["seg2"] == [0, 80, 160, 140]                 # 2x, anchored at the bottom centre


def test_japanese_text_is_wrapped():
    font = next((str(p) for p in ROOT.rglob("NotoSansJP-Bold.otf")), None)
    if not font:
        pytest.skip("no Japanese font")
    L = M.measure_text_height("彼女は何も言わずに部屋を出て行ってしまったので、私は一人でそこに立っていた。", frame_w=1080, font_path=font)
    assert len(L["lines"]) == 2 and L["font_size"] >= 28 and L["text_w"] <= 1080 * 840 / 960
    assert L["lines"][1][0] not in "、。"
    spaced = M.measure_text_height("ー を 脇 へ 引 っ 張 ろ う と す る。", frame_w=1080, font_path=font)
    assert spaced["lines"] == ["ーを脇へ引っ張ろうとする。"]


def _mp4(p, seconds=2):
    subprocess.check_call(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc=size=160x160:rate=25:duration={seconds}",
                           "-f", "lavfi", "-i", f"sine=duration={seconds}", "-pix_fmt", "yuv420p", str(p)])


def test_the_copy_sent_to_the_rented_machine_burns_on_a_cleaned_source(tmp_path):
    """The staged files only: no dubstudio package there."""
    W = tmp_path / "work"; W.mkdir()
    script = cloud.stage_dubstitch(W)
    video = W / "clean.mp4"; _mp4(video)
    srt = W / "dub.srt"; srt.write_text("1\n00:00:00,400 --> 00:00:01,500\nHello there\n", encoding="utf-8")
    (W / "config.json").write_text(json.dumps({"clean_final": str(video), "src_video": str(video), "dub_srt": str(srt), "opening_s": 0}))
    (W / "manifest_groups.json").write_text(json.dumps({"segments": [
        {"it_start_ms": 0, "it_end_ms": 1960, "us_start_ms": 0, "us_end_ms": 1960}]}))
    (tmp_path / "g.json").write_text(json.dumps(geo()))
    adaptive.attach_cleanup_geometry(W, tmp_path / "g.json")
    for style in ("box", "dynamic"):
        out = W / f"{style}.mp4"
        r = subprocess.run([sys.executable, str(script), "subs", "--work", str(W), "--style", style, "--srt", str(srt),
                            "--out", str(out), "--max-lead", "0", "--font", str(FONT)],
                           capture_output=True, text=True, cwd=tmp_path, env={"PATH": __import__("os").environ["PATH"]})
        assert r.returncode == 0, r.stdout + r.stderr
        assert "cleaned source: 50 frames" in r.stdout      # all of it: the clip list is one frame shorter
        n = subprocess.check_output(["ffprobe", "-v", "error", "-count_packets", "-select_streams", "v:0", "-show_entries",
                                     "stream=nb_read_packets", "-of", "csv=p=0", str(out)], text=True)
        assert int(n.strip().strip(",")) == 50
        assert json.loads((W / "config.json").read_text())["subs_outputs"][str(out)]["style"] == "cleaned"


@pytest.fixture
def cleaned(env, monkeypatch):
    c = env["client"]
    s = make_show(c, env["show"])
    e = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 17}).json()
    a = main.db().one("SELECT * FROM assets WHERE episode_id=? AND kind='src_video'", (e["id"],))
    main.db().update("assets", a["id"], probe={"duration": 2.0, "video": {"width": 160, "height": 160, "fps": 25, "duration": 2.0}})
    objects = {"c/cleaned.mp4": b"v" * 9, "c/geometry.json": json.dumps(geo()).encode()}
    monkeypatch.setattr(storage, "configured", lambda: True)
    monkeypatch.setattr(storage, "head", lambda k: {"size": len(objects[k])} if k in objects else None)
    monkeypatch.setattr(storage, "get_bytes", lambda k: objects[k])
    monkeypatch.setattr(storage, "copy", lambda a, b: (objects.update({b: objects[a]}), {"size": len(objects[a])})[1])
    monkeypatch.setattr(storage, "delete", lambda k: objects.pop(k, None))
    monkeypatch.setattr(storage, "put_bytes", lambda k, data, ctype="": objects.update({k: data}))
    monkeypatch.setattr(storage, "ensure_local", lambda show, ep, rel: (lambda p: p if p.exists() else None)(Path(ep["work_dir"]) / rel))
    monkeypatch.setattr(storage, "mirror", lambda show, ep, rel, background=True: None)
    monkeypatch.setattr(main, "proxy_make", lambda eid, force=False: {})
    d = main.cleanup_api.db()
    cid = d.insert("cleanup_episodes", batch_id=1, show_code=s["code"], number=17, state="DONE",
                   cleaned_key="c/cleaned.mp4", geometry_key="c/geometry.json")
    return c, e, a, cid, objects, d


def test_switch_on_and_back(cleaned):
    c, e, a, cid, objects, d = cleaned
    W = Path(e["work_dir"]); W.mkdir(parents=True, exist_ok=True)
    (W / "config.json").write_text(json.dumps({"src_video": a["path"], "opening_s": 1.5}))
    t = c.get(f"/api/cleanup-targets/{cid}").json()["episodes"]
    assert t[0]["id"] == e["id"] and t[0]["same_show"]
    assert c.post(f"/api/episodes/{e['id']}/cleaned-source", json={"cleanup_episode_id": cid}).status_code == 200
    now = main.db().one("SELECT * FROM assets WHERE id=?", (a["id"],))
    assert now["path"].endswith(f"_cleaned_c{cid}.mp4") and now["r2_key"] in objects
    cfg = json.loads((W / "config.json").read_text())
    assert cfg["src_video"] == now["path"] and cfg["opening_s"] == 1.5
    assert (W / "cleanup_geometry.json").is_file()
    assert c.delete(f"/api/episodes/{e['id']}/cleaned-source").json() == {"on": False}
    back = main.db().one("SELECT * FROM assets WHERE id=?", (a["id"],))
    assert back["path"] == a["path"] and not (W / "cleanup_geometry.json").exists()
    assert json.loads((W / "config.json").read_text()) == {"src_video": a["path"], "opening_s": 1.5}


def test_refuses_the_wrong_video(cleaned):
    c, e, a, cid, objects, d = cleaned
    url = f"/api/episodes/{e['id']}/cleaned-source"
    d.update("cleanup_episodes", cid, state="REVIEW")
    assert c.post(url, json={"cleanup_episode_id": cid}).status_code == 409
    d.update("cleanup_episodes", cid, state="DONE", number=18)
    assert c.post(url, json={"cleanup_episode_id": cid}).status_code == 409
    d.update("cleanup_episodes", cid, number=17)
    objects["c/geometry.json"] = json.dumps(geo(500)).encode()     # another cut of the episode
    assert "not from this episode" in c.post(url, json={"cleanup_episode_id": cid}).json()["detail"]
    assert main.db().one("SELECT path FROM assets WHERE id=?", (a["id"],))["path"] == a["path"]


def _card(boxes, z=1.18, text="Une phrase courte."):
    import os
    from dubstudio.cleanup import adaptive, mapping
    font = os.path.join(os.path.dirname(__file__), "..", "frontend_dist", "fonts", "Poppins-Bold.ttf")
    x, y, a, _rgb = adaptive.overlay_card(mapping.measure_text_height(text, frame_w=1080, font_path=font), boxes, z, 1080, 1080, True)
    return x, y, x + a.shape[1], y + a.shape[0], a[..., 0]


def test_the_box_is_exactly_what_the_zoom_left_of_the_repair():
    """BTR FR 61: repaired from side to side and 298 px high. After the 1.18 zoom it starts at row 923 and goes to the
    bottom edge; the box stood at 883-1057, too high above it and open below."""
    x0, y0, x1, y1, a = _card([[0, 782, 1080, 1080]])
    assert (x0, x1, y1) == (0, 1080, 1080) and 915 <= y0 <= 923
    assert a.min() > .4                                                    # no open corner at the picture's edge
    x0, y0, x1, y1, _a = _card([[0, 782, 1080, 1080]], z=1.0)
    assert 774 <= y0 <= 782 and y1 == 1080                                 # it follows the zoom


def test_a_small_repair_keeps_the_normal_card():
    x0, y0, x1, y1, a = _card([[172, 958, 903, 1050]], z=1.05)
    assert x0 >= 20 and x1 <= 1060 and y1 <= 1057 and y1 - y0 < 110 and a[0, 0] == 0
