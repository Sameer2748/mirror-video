"""Which slowed clips are smoothed (owner, 2026-12-23), and that the render only takes a file made for that exact clip."""
import importlib.util
import sys
from pathlib import Path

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


def test_not_the_long_ones():
    assert why(clip(5000, 10000)) is None
    assert "longer than 10" in why(clip(6000, 12000))


def test_not_filler():
    assert why(clip(3000, 5000, black=True)) == "not slow"
    assert "imported" in why(clip(3000, 5000, video="/x.mp4"))
    assert "B-roll" in why(clip(3000, 5000, note="slowfix case 1: B-roll shot 7"))
    assert "no match" in why(clip(3000, 5000), [dict(dub_start=0, dub_end=5000, src=None)])
    assert why(clip(3000, 5000), [dict(dub_start=0, dub_end=5000, src=4)]) is None


def test_the_render_takes_only_the_file_of_that_clip(tmp_path):
    s = clip(3000, 5000)
    assert D.smooth_file(str(tmp_path), s, 125, 25) is None
    (tmp_path / "smooth").mkdir()
    (tmp_path / "smooth" / (S.key(s, 125, 25) + ".mp4")).write_bytes(b"x" * 2000)
    assert D.smooth_file(str(tmp_path), s, 125, 25)
    assert D.smooth_file(str(tmp_path), dict(s, us_end_ms=4100), 125, 25) is None      # edited afterwards
    assert D.smooth_file(str(tmp_path), s, 130, 25) is None


def test_transitions_mix_from_the_smooth_clip(tmp_path):
    a, b = clip(3000, 5000), dict(clip(2000, 2000, start=5000), us_start_ms=9000, us_end_ms=11000)
    plain = D.clip_switches({}, [a, b], 100)
    assert plain == D.clip_switches({}, [a, b], 100, str(tmp_path), 25)                 # nothing smoothed: as before
    (tmp_path / "smooth").mkdir()
    (tmp_path / "smooth" / (S.key(a, 125, 25) + ".mp4")).write_bytes(b"x" * 2000)
    q = D.clip_switches({}, [a, b], 100, str(tmp_path), 25)[0]
    assert q["out"]["sp"] == 1.0 and q["out"]["u"] == q["out"]["u1"] == 5.0 and q["out"]["src_window"] == [1.0, 4.0]
    assert q["inn"] == plain[0]["inn"]


def test_repeated_frames_are_dropped():
    keep, t = S.unique_times([0, 5, 5, .1, 5, 5, 5, .1, 5, 5, 5, 5])
    assert 3 not in keep and 7 not in keep and keep[0] == 0 and keep[-1] == 11
    assert all(y >= x for x, y in zip(t, t[1:]))
