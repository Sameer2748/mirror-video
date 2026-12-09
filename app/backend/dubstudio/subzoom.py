"""How far to zoom a source video so its burned-in subtitles fall off the bottom.

The subtitle block is measured from the frames. A one-line caption and a three-line
caption do not sit at the same height, so the zoom is the amount that puts the top
of that block on the bottom edge of the frame. The picture stays anchored to the top.
"""
import json
import subprocess
from pathlib import Path

import numpy as np

from .config import cfg
from . import scan

CACHE = "source_zoom.json"
# v2 stores 1s caption-height runs so a two-line card does not zoom the whole episode.
PROFILE = 2
ZOOM_JOIN = 0.05


def zoom_for_band(top_frac: float) -> float:
    """Scale that pushes a band whose top is `top_frac` of the frame (0 at the top)
    just past the bottom edge, with a small margin so the glyphs are not cut in half."""
    if top_frac <= 0 or top_frac >= 0.98:
        return 1.0
    keep = min(0.97, max(top_frac - 0.02, 0.42))
    return round(min(2.4, max(1.0, 1.0 / keep)), 3)


def _caption_row_mask(im: np.ndarray) -> np.ndarray:
    """Rows that look like burned-in captions: a solid pale bar, or white/yellow words with no box."""
    if im.ndim == 2:
        frac = (im > 170).mean(axis=1)
        return (frac > 0.015) & (frac < 0.92)
    r = im[:, :, 0].astype(np.int16)
    g = im[:, :, 1].astype(np.int16)
    b = im[:, :, 2].astype(np.int16)
    mx = np.maximum(np.maximum(r, g), b)
    mn = np.minimum(np.minimum(r, g), b)
    white = (mn > 198) & ((mx - mn) < 42)
    yellow = (r > 190) & (g > 160) & (b < 150) & (((r + g) // 2 - b) > 60)
    bar = (mn > 170) & ((mx - mn) < 28)
    gf = (white | yellow).mean(axis=1)
    bf = bar.mean(axis=1)
    words = (gf > 0.008) & (gf < 0.50)
    bars = (bf > 0.11) & (bf < 0.92)
    return words | bars


def _band_top_fraction(im: np.ndarray):
    """Top of the burned-in caption in the lower part of this frame, as a fraction of height.

    Words-only cards (white or yellow glyphs, no bar) are stacked lines with dark gaps.
    Those gaps are closed so the top of the first line sets the zoom, not the last line.
    A run already on at the top of the band is the picture (floor, shirt), not a caption."""
    if im.ndim == 2:
        h, w = im.shape
    else:
        h, w = im.shape[:2]
    if h < 8 or w < 8:
        return None
    rows = _caption_row_mask(im)
    y0 = int(h * 0.50)
    band = rows[y0:]
    gap_max = max(12, int(h * 0.08))
    runs = []
    start = None
    gap = 0
    last = None
    for i, on in enumerate(band):
        if on:
            if start is None:
                start = i
            gap = 0
            last = i
        elif start is not None:
            gap += 1
            if gap > gap_max:
                runs.append((start, last))
                start = None
    if start is not None:
        runs.append((start, last))
    min_h = max(3, int(h * 0.012))
    max_h = max(min_h, int(h * 0.38))
    good = []
    for a, b in runs:
        run_h = b - a + 1
        # A run that starts at mid-frame and fills most of the lower half is picture, not a caption.
        if a <= 0 and run_h > int(h * 0.20):
            continue
        if not (min_h <= run_h <= max_h):
            continue
        if (y0 + b) < h * 0.70:
            continue
        good.append((a, b))
    if not good:
        return None
    a, _b = max(good, key=lambda r: r[1])
    return (y0 + a) / h


def _pick_caption_top(tops):
    """The highest real caption (smallest top_frac). A rare two-liner must win over many one-liners.

    IMTSDEUSWSUBS 312: 15th-percentile of mixed samples kept a one-line zoom and left two-line boxes.
    Hits above mid-lower-frame are shirts/floors, not cards."""
    ok = [t for t in tops if 0.58 <= t <= 0.96]
    if not ok:
        ok = list(tops)
    if not ok:
        return None
    return min(ok)


def collapse_zoom_runs(points, join=ZOOM_JOIN):
    """Merge per-second zoom samples into continuous runs (1-line vs 2-line vs none).

    A one-second hole of 1.0× between two caption zooms is filled so a missed frame
    does not flash the burned-in line. Isolated taller cards stay (they must hide)."""
    if not points:
        return []
    zs = []
    for p in points:
        try:
            z = float(p.get("zoom") or 1.0)
        except (TypeError, ValueError):
            z = 1.0
        zs.append(z if z > 1.001 else 1.0)
    n = len(zs)
    for i in range(n):
        if zs[i] > 1.001:
            continue
        prev = next((zs[j] for j in range(i - 1, -1, -1) if zs[j] > 1.001), None)
        nxt = next((zs[j] for j in range(i + 1, n) if zs[j] > 1.001), None)
        if prev and nxt:
            zs[i] = max(prev, nxt)
    runs = []
    t_last = float(points[-1]["t"])
    step = float(points[1]["t"] - points[0]["t"]) if n > 1 else 1.0
    i = 0
    while i < n:
        z = zs[i]
        t0 = float(points[i]["t"]) - step / 2.0
        j = i + 1
        while j < n and abs(zs[j] - z) <= join:
            z = max(z, zs[j])
            j += 1
        t1 = (float(points[j - 1]["t"]) + step / 2.0) if j < n else max(t_last + step / 2.0, t0 + step)
        t0 = max(0.0, t0)
        runs.append({"t0": round(t0, 3), "t1": round(t1, 3), "zoom": round(z, 3)})
        i = j
    return runs


def zoom_for_range(measured, t0, t1):
    """The zoom that hides the tallest caption in this source window. 1.0 when none."""
    try:
        t0, t1 = float(t0), float(t1)
    except (TypeError, ValueError):
        return 1.0
    if t1 < t0:
        t0, t1 = t1, t0
    runs = (measured or {}).get("runs") or []
    z = 1.0
    if runs:
        for r in runs:
            try:
                a, b, rz = float(r["t0"]), float(r["t1"]), float(r.get("zoom") or 1)
            except (TypeError, ValueError, KeyError):
                continue
            if b <= t0 or a >= t1:
                continue
            z = max(z, rz)
    else:
        try:
            z = float((measured or {}).get("zoom") or 1)
        except (TypeError, ValueError):
            z = 1.0
    return z if z > 1.001 else 1.0


def zoom_pieces(measured, t0, t1):
    """Split [t0, t1) into continuous zoom pieces (one-line stretch vs two-line stretch)."""
    try:
        t0, t1 = float(t0), float(t1)
    except (TypeError, ValueError):
        return [(0.0, 0.0, 1.0)]
    if t1 <= t0:
        t1 = t0 + 0.04
    runs = (measured or {}).get("runs") or []
    if not runs:
        z = zoom_for_range(measured, t0, t1)
        return [(t0, t1, z)]
    out = []
    for r in runs:
        try:
            a, b, rz = float(r["t0"]), float(r["t1"]), float(r.get("zoom") or 1)
        except (TypeError, ValueError, KeyError):
            continue
        aa, bb = max(t0, a), min(t1, b)
        if bb - aa < 1e-3:
            continue
        z = rz if rz > 1.001 else 1.0
        if out and abs(out[-1][2] - z) <= ZOOM_JOIN:
            out[-1] = (out[-1][0], bb, max(out[-1][2], z))
        else:
            out.append((aa, bb, z))
    if not out:
        return [(t0, t1, 1.0)]
    if out[0][0] > t0 + 1e-3:
        out.insert(0, (t0, out[0][0], 1.0))
    if out[-1][1] < t1 - 1e-3:
        out.append((out[-1][1], t1, 1.0))
    return out


def timeline_ok(measured):
    """True when this cache has per-second runs, not only one episode zoom."""
    runs = (measured or {}).get("runs")
    try:
        prof = int((measured or {}).get("profile") or 0)
    except (TypeError, ValueError):
        prof = 0
    return prof >= PROFILE and isinstance(runs, list) and len(runs) > 0


def _scale_wh(w, h, sw=480):
    sh = max(2, int(round(h * (sw / w)))) if w else 2
    if sh % 2:
        sh += 1
    return sw, sh


def _tops_from_fps1(video, sw, sh):
    """One decode pass at 1 fps. Faster than a seek per second on a 10-minute source."""
    raw = subprocess.run(
        [cfg.ffmpeg, "-v", "error", "-i", str(video),
         "-vf", f"fps=1,scale={sw}:{sh},format=rgb24", "-f", "rawvideo", "-"],
        capture_output=True).stdout
    need = sw * sh * 3
    if need <= 0 or len(raw) < need:
        return []
    n = len(raw) // need
    ims = np.frombuffer(raw[: n * need], np.uint8).reshape(n, sh, sw, 3)
    return [(i + 0.5, _band_top_fraction(ims[i])) for i in range(n)]


def _tops_by_seek(video, times, sw, sh):
    out = []
    need = sw * sh * 3
    for t in times:
        raw = subprocess.run(
            [cfg.ffmpeg, "-v", "error", "-ss", f"{t:.3f}", "-i", str(video), "-frames:v", "1",
             "-vf", f"scale={sw}:{sh},format=rgb24", "-f", "rawvideo", "-"],
            capture_output=True).stdout
        if len(raw) < need:
            continue
        im = np.frombuffer(raw[:need], np.uint8).reshape(sh, sw, 3)
        out.append((t, _band_top_fraction(im)))
    return out


def measure_timeline(video, samples: int = 48) -> dict:
    """Per-second caption height → continuous zoom runs. `zoom` is still the episode max (UI)."""
    pr = scan.probe(video)
    vid = pr.get("video") or {}
    w, h = int(vid.get("width") or 0), int(vid.get("height") or 0)
    dur = float(pr.get("duration") or 0)
    empty = {"found": False, "zoom": 1.0, "height": h, "band_top": None, "samples": 0,
             "profile": PROFILE, "runs": []}
    if w < 16 or h < 16 or dur <= 0:
        return empty
    sw, sh = _scale_wh(w, h)
    if dur >= 8:
        hits = _tops_from_fps1(video, sw, sh)
        step_s = 1.0
    else:
        n = samples if dur >= 2 else max(2, int(dur * 4))
        n = max(n, min(24, int(dur / 0.25) + 1))
        times = [dur * (i + 0.5) / n for i in range(n)]
        hits = _tops_by_seek(video, times, sw, sh)
        step_s = (times[1] - times[0]) if len(times) > 1 else dur
    points = []
    tops = []
    for t, top in hits:
        z = zoom_for_band(top) if top is not None else 1.0
        if z <= 1.01:
            z = 1.0
        points.append({"t": float(t), "top": top, "zoom": z})
        if top is not None:
            tops.append(top)
    runs = collapse_zoom_runs(points)
    top_frac = _pick_caption_top(tops)
    if top_frac is None:
        empty["samples"] = len(points)
        empty["runs"] = runs or [{"t0": 0.0, "t1": round(dur, 3), "zoom": 1.0}]
        return empty
    zoom = zoom_for_band(top_frac)
    return {
        "found": zoom > 1.01,
        "zoom": zoom,
        "height": h,
        "band_top": int(round(top_frac * h)),
        "samples": len(points),
        "profile": PROFILE,
        "step_s": round(step_s, 3),
        "runs": runs,
    }


def measure(video, samples: int = 48) -> dict:
    """Sample the video and return the zoom that hides its burned-in subtitles.

    `found` is false when no bottom caption block shows up often enough to trust.
    `runs` is the per-second timeline so a clip only uses the zoom its own cards need."""
    return measure_timeline(video, samples=samples)


def saved(work, cfg=None):
    """The stored zoom (worker `source_zoom.json`, or `source_sub_zoom` in config). None if nobody measured yet."""
    p = Path(work) / CACHE
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict) and data.get("zoom") is not None:
            try:
                z = float(data.get("zoom") or 0)
            except (TypeError, ValueError):
                z = 0.0
            if data.get("found") or z > 1.01:
                return {
                    "found": True,
                    "zoom": z,
                    "height": data.get("height"),
                    "band_top": data.get("band_top"),
                    "samples": data.get("samples") or 0,
                }
    if cfg is None:
        cp = Path(work) / "config.json"
        if cp.is_file():
            try:
                cfg = json.loads(cp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                cfg = None
    try:
        z = float((cfg or {}).get("source_sub_zoom") or 0)
    except (TypeError, ValueError):
        z = 0.0
    if z > 1.001:
        return {"found": True, "zoom": z, "height": None, "band_top": None, "samples": 0}
    return None


def write(work, data):
    """Keep the measurement next to the other small work files so Review can zoom with no source on this box."""
    Path(work).mkdir(parents=True, exist_ok=True)
    dest = Path(work) / CACHE
    dest.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    cp = Path(work) / "config.json"
    if cp.is_file():
        try:
            cfg = json.loads(cp.read_text(encoding="utf-8"))
            if not isinstance(cfg, dict):
                cfg = {}
            try:
                z = float((data or {}).get("zoom") or 0)
            except (TypeError, ValueError):
                z = 0.0
            cfg["source_sub_zoom"] = z if (data or {}).get("found") and z > 1.001 else None
            cp.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")
        except (OSError, ValueError, TypeError):
            pass
    return dest
