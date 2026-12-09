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


def measure(video, samples: int = 48) -> dict:
    """Sample the video and return the zoom that hides its burned-in subtitles.

    `found` is false when no bottom caption block shows up often enough to trust."""
    pr = scan.probe(video)
    vid = pr.get("video") or {}
    w, h = int(vid.get("width") or 0), int(vid.get("height") or 0)
    dur = float(pr.get("duration") or 0)
    if w < 16 or h < 16 or dur <= 0:
        return {"found": False, "zoom": 1.0, "height": h, "band_top": None, "samples": 0}
    n = samples if dur >= 2 else max(2, int(dur * 4))
    if dur >= 8:
        n = max(n, min(48, int(dur / 5) + 1))
    times = [dur * (i + 0.5) / n for i in range(n)]
    sw = 480
    sh = max(2, int(round(h * (sw / w))))
    if sh % 2:
        sh += 1
    tops = []
    for t in times:
        raw = subprocess.run(
            [cfg.ffmpeg, "-v", "error", "-ss", f"{t:.3f}", "-i", str(video), "-frames:v", "1",
             "-vf", f"scale={sw}:{sh},format=rgb24", "-f", "rawvideo", "-"],
            capture_output=True).stdout
        need = sw * sh * 3
        if len(raw) < need:
            continue
        im = np.frombuffer(raw[:need], np.uint8).reshape(sh, sw, 3)
        top = _band_top_fraction(im)
        if top is not None:
            tops.append(top)
    top_frac = _pick_caption_top(tops)
    if top_frac is None:
        return {"found": False, "zoom": 1.0, "height": h, "band_top": None, "samples": len(tops)}
    zoom = zoom_for_band(top_frac)
    return {
        "found": zoom > 1.01,
        "zoom": zoom,
        "height": h,
        "band_top": int(round(top_frac * h)),
        "samples": len(tops),
    }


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
