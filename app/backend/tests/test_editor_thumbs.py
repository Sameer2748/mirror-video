"""Editor filmstrip: cached jpgs stay fast; ffmpeg misses 429 instead of occupying every API thread."""
import math
from pathlib import Path


def thumb_tile_count(width_px, lane_h, zoom):
    if width_px < 16:
        return 1
    if zoom < 12:
        return 1
    cap = 2 if zoom < 36 else 8
    step = max(lane_h * 1.2, 40)
    return max(1, min(cap, math.ceil(width_px / step)))


def test_fit_zoom_is_one_tile_per_clip():
    assert thumb_tile_count(400, 64, 8) == 1
    assert thumb_tile_count(10, 64, 80) == 1


def test_mid_zoom_caps_at_two_tiles():
    assert thumb_tile_count(400, 64, 20) == 2


def test_close_zoom_can_use_eight_tiles():
    assert thumb_tile_count(800, 64, 80) == 8


def test_frontend_keeps_the_same_thumb_caps():
    src = (Path(__file__).resolve().parents[2] / "frontend" / "src" / "thumbLoad.ts").read_text()
    assert "THUMB_IN_FLIGHT = 4" in src
    assert "zoom < 12" in src
    assert "zoom < 36" in src
    assert "429" in src and "502" in src


def _episode(c):
    import dubstudio.main as main
    import dubstudio.timeline as tlm
    s = c.post("/api/shows", json={"name": "Show", "code": "THMB", "folder": "", "preset": "WBM"}).json()
    ep = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 1}).json()
    e = main.db().one("SELECT * FROM episodes WHERE id=?", (ep["id"],))
    work = Path(e["work_dir"])
    work.mkdir(parents=True, exist_ok=True)
    (work / tlm.PROXY).write_bytes(b"not-a-real-mp4")
    main._proxy_checked.pop(str(work), None)
    main._proxy_checked.pop(work, None)
    return ep, work, main, tlm


def test_cached_thumb_is_served_when_ffmpeg_slots_are_full(env):
    c = env["client"]
    ep, work, main, tlm = _episode(c)
    jpg = work / "thumbs" / "00001000_80.jpg"
    jpg.parent.mkdir(parents=True, exist_ok=True)
    jpg.write_bytes(b"\xff\xd8\xff\xd9")
    held = 0
    try:
        for _ in range(tlm.THUMB_SLOTS):
            assert tlm._thumb_sem.acquire(blocking=False)
            held += 1
        r = c.get(f"/api/episodes/{ep['id']}/thumb?ms=1000&h=80")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("image/jpeg")
    finally:
        for _ in range(held):
            tlm._thumb_sem.release()


def test_uncached_thumb_returns_429_when_ffmpeg_slots_are_full(env):
    c = env["client"]
    ep, work, main, tlm = _episode(c)
    (work / "thumbs").mkdir(parents=True, exist_ok=True)
    held = 0
    try:
        for _ in range(tlm.THUMB_SLOTS):
            assert tlm._thumb_sem.acquire(blocking=False)
            held += 1
        r = c.get(f"/api/episodes/{ep['id']}/thumb?ms=1500&h=80")
        assert r.status_code == 429
        assert r.headers.get("Retry-After") == "1"
        assert "no-store" in (r.headers.get("cache-control") or "").lower()
    finally:
        for _ in range(held):
            tlm._thumb_sem.release()
