"""Which slowed clips are smoothed (owner, 2026-12-23), and that the render only takes a file made for that exact clip."""
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1] / "pipeline_tools"


def _load(name):
    spec = importlib.util.spec_from_file_location(name + "_smooth_test", TOOLS / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = m
    spec.loader.exec_module(m)
    return m


S, D = _load("smoothslow"), _load("dubstitch")


def clip(us, it, start=0, **k):
    return dict(kind="clip", us_start_ms=1000, us_end_ms=1000 + us, it_start_ms=start, it_end_ms=start + it, **k)


def why(seg, rows=()):
    r = S.choose([seg], list(rows), 25)
    return r[0][3] if r else "not slow"


def test_only_below_08():
    assert why(clip(3000, 5000)) is None
    assert why(clip(4000, 5000)) == "not slow"
    assert why(clip(5000, 5000)) == "not slow"


def test_the_long_ones_too():
    assert why(clip(6000, 12000)) is None and why(clip(2200, 11600)) is None                     # AWKDEUS 1: its first 11.6 s at 0.19x
    assert "longer than 40" in why(clip(30000, 45000))                                           # memory


def test_not_filler():
    assert why(clip(3000, 5000, black=True)) == "not slow"
    assert "imported" in why(clip(3000, 5000, video="/x.mp4"))
    assert "B-roll" in why(clip(3000, 5000, note="slowfix case 1: B-roll shot 7"))
    assert "no match" in why(clip(3000, 5000), [dict(dub_start=0, dub_end=5000, src=None)])
    assert why(clip(3000, 5000), [dict(dub_start=0, dub_end=5000, src=4)]) is None


def made(tmp_path, seg, nf=125, src=b"v" * 500):
    """cfg of a work folder in which the smoothed file of `seg` exists."""
    v = tmp_path / "src.mp4"; v.write_bytes(src)
    d = tmp_path / "pieces" / "smooth"; d.mkdir(parents=True, exist_ok=True)
    (d / (S.key(seg, nf, 25, len(src)) + ".mp4")).write_bytes(b"x" * 2000)
    return dict(src_video=str(v))


def test_the_render_takes_only_the_file_of_that_clip(tmp_path):
    s = clip(3000, 5000)
    assert D.smooth_file(dict(src_video="/none"), str(tmp_path), s, 125, 25) is None    # nothing smoothed: not even looked at
    cfg = made(tmp_path, s)
    f = lambda q, nf=125: D.smooth_file(cfg, str(tmp_path), q, nf, 25)
    assert f(s)
    assert f(dict(s, us_end_ms=4100)) is None and f(s, 130) is None                     # edited afterwards
    assert f(dict(s, video="/x.mp4")) is None and f(dict(s, black=True)) is None
    (tmp_path / "src.mp4").write_bytes(b"v" * 501)                                      # the cleaned copy of the video
    assert f(s) is None


def test_a_failed_clip_is_not_used(tmp_path):
    s = clip(3000, 5000); cfg = made(tmp_path, s)
    next((tmp_path / "pieces" / "smooth").iterdir()).write_bytes(b"failed")
    assert D.smooth_file(cfg, str(tmp_path), s, 125, 25) is None


def test_transitions_mix_from_the_smooth_clip(tmp_path):
    a, b = clip(3000, 5000), dict(clip(2000, 2000, start=5000), us_start_ms=9000, us_end_ms=11000)
    plain = D.clip_switches({}, [a, b], 100)
    assert plain == D.clip_switches({}, [a, b], 100, str(tmp_path), 25)                 # nothing smoothed: as before
    q = D.clip_switches(made(tmp_path, a), [a, b], 100, str(tmp_path), 25)[0]
    assert q["out"]["sp"] == 1.0 and q["out"]["u"] == q["out"]["u1"] == 5.0 and q["out"]["src_window"] == [1.0, 4.0]
    assert q["inn"] == plain[0]["inn"]


def test_the_render_waits_for_a_clip_and_gives_up_on_a_failed_one(tmp_path, monkeypatch):
    import io
    import json
    import urllib.request
    a, b, c = clip(3000, 5000), clip(3000, 5000, start=5000), clip(3000, 5000, start=10000)
    b.update(us_start_ms=20000, us_end_ms=23000); c.update(us_start_ms=30000, us_end_ms=33000)
    v = tmp_path / "src.mp4"; v.write_bytes(b"v" * 500); cfg = dict(src_video=str(v))
    ka, kb, kc = (D.smooth_key(cfg, s, 125, 25) for s in (a, b, c))
    assert ka == S.key(a, 125, 25, 500)                                                 # both files make the same name
    asked = []

    def get(url, path):
        asked.append(url)
        if url == kb and asked.count(kb) < 3:
            raise OSError("404")                                                        # still being made
        Path(path).write_bytes(b"failed" if url == kc else b"x" * 2000)
    monkeypatch.setattr(urllib.request, "urlretrieve", get)
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a_, **k: io.BytesIO(json.dumps(
        dict(known=[ka, kb, kc], clips={ka: ka, kb: kb, kc: kc, "of another version": "zz"})).encode()))
    monkeypatch.setattr(D.time, "sleep", lambda s: None)
    D.fetch_smooth(cfg, str(tmp_path), [a, b, c], 25, "index", 480)
    got = [bool(D.smooth_file(cfg, str(tmp_path), s, 125, 25)) for s in (a, b, c)]
    assert got == [True, True, False] and "zz" not in asked and asked.count(ka) == asked.count(kc) == 1


def test_no_list_no_long_wait(tmp_path, monkeypatch):
    import urllib.request
    v = tmp_path / "src.mp4"; v.write_bytes(b"v"); t = [0.0]

    def down(*a, **k):
        raise OSError("no such file")
    monkeypatch.setattr(urllib.request, "urlopen", down)
    monkeypatch.setattr(D.time, "time", lambda: t[0]); monkeypatch.setattr(D.time, "sleep", lambda s: t.__setitem__(0, t[0] + s))
    D.fetch_smooth(dict(src_video=str(v)), str(tmp_path), [clip(3000, 5000)], 25, "index", 480)
    assert t[0] < 120


def frames(moves):
    """Small pictures that move by the given steps, and their differences (0 = the same picture again)."""
    import numpy as np
    pos = np.cumsum([0] + list(moves)); return [np.full((4, 4), float(p)) for p in pos], [0.0] + [abs(float(m)) for m in moves]


def test_repeats_are_dropped_also_when_every_picture_is_held():
    assert S.unique_frames(*frames([5, 5, 0, 5, 5, 5, 0, 5, 5])) == [0, 1, 2, 4, 5, 6, 8, 9]
    assert S.unique_frames(*frames([1, 0, 0] * 8)) == [0] + list(range(1, 24, 3))                 # held for 3 frames (WOBMESP 620, 2:07)
    assert S.unique_frames(*frames([1, 0, 0] * 3 + [45] + [0, 0, 1] * 3)) == [0, 1, 4, 7, 10, 13, 16, 19]      # beside a cut
    assert S.unique_frames(*frames([.3, .01] * 9)) == [0] + list(range(1, 18, 2))                # hardly moving


def test_a_slow_movement_is_not_a_repeat():
    keep = S.unique_frames(*frames([4] * 8 + [.6] * 12 + [4] * 8))
    assert len([k for k in keep if 9 <= k <= 20]) >= 4                                           # it adds up: some stay
    assert S.unique_frames(*frames([0] * 10)) == list(range(11))                                 # a still picture: nothing to do


def test_no_freeze_before_a_cut_or_at_the_end():
    keep, jump = [0, 3, 6, 9, 12, 15, 18], [0, 1, 1, 50, 1, 1, 1]
    parts = S.shots(keep, jump); assert parts == [(0, 2), (3, 6)]
    T = S.even_times(keep, parts, 21, .5)
    assert T[2] == 8.5 and T[3] == 9 and T[-1] == 20.5 and all(b > a for a, b in zip(T, T[1:]))
    assert S.shots(list(range(8)), [0, 25, 24, 26, 25, 24, 26, 25]) == [(0, 7)]                  # a fast camera move is no cut


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
@pytest.mark.parametrize("smoothed,wrong,rc", [(True, False, 0), (False, False, 1), (True, True, 1)])
def test_the_sync_check_knows_smoothed_clips(tmp_path, smoothed, wrong, rc):
    """A fast movement: the new picture between two source frames is like neither. The right file passes, another picture does not."""
    def video(path, source):
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", source, "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono", "-t", "2", "-c:v", "libx264",
                        "-crf", "8", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path)], check=True)
    video(tmp_path / "src.mp4", "testsrc=s=128x128:r=25")
    video(tmp_path / "new.mp4", "mandelbrot=s=128x128:r=25")
    video(tmp_path / "other.mp4", "color=white:s=128x128:r=25,geq=lum='mod(X*7+Y*3\\,255)':cb=128:cr=128")
    s = clip(1000, 2000); size = (tmp_path / "src.mp4").stat().st_size
    if smoothed:
        d = tmp_path / "pieces" / "smooth"; d.mkdir(parents=True)
        shutil.copy(tmp_path / "new.mp4", d / (S.key(s, 50, 25, size) + ".mp4"))
    final = tmp_path / ("other.mp4" if wrong else "new.mp4")
    s.update(it_idx=0, stretch_factor=2.0, it_text="", us_text="")
    (tmp_path / "m.json").write_text(json.dumps(dict(total_ms=2000, segments=[s])))
    (tmp_path / "config.json").write_text(json.dumps(dict(src_video=str(tmp_path / "src.mp4"), dub_audio=str(final), video_out=str(final), manifest="m.json", video_manifest="m.json")))
    r = subprocess.run([sys.executable, str(TOOLS / "dubstitch.py"), "verify", "--work", str(tmp_path)], capture_output=True, text=True)
    assert r.returncode == rc, r.stdout + r.stderr
