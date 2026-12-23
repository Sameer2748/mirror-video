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


def test_repeated_frames_are_dropped():
    keep, t = S.unique_times([0, 5, 5, .1, 5, 5, 5, .1, 5, 5, 5, 5])
    assert 3 not in keep and 7 not in keep and keep[0] == 0 and keep[-1] == 11
    assert all(y >= x for x, y in zip(t, t[1:]))
