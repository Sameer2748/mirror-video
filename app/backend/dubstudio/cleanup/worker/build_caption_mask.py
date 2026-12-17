"""Native-resolution binary mask video for Codex motion_worker.py.

The MiniMax worker does not detect captions. This script builds the mask from a
user-selected style. White = repair. Does not resize the frame. Does not run MiniMax.
"""
from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

import cv2 as cv
import numpy as np

from ..caption_style import AUTO, STYLE_IDS, normalize_style


def _filled(m, y_band, h, w, x0, y0, x1, y1):
    x0 = max(0, int(x0))
    y0 = max(y_band, int(y0))
    x1 = min(w, int(x1))
    y1 = min(h, int(y1))
    if x1 - x0 < w * 0.08 or y1 - y0 < 12:
        return m, None
    m[y0:y1, x0:x1] = 255
    return m, [x0, y0, x1, y1]


def _glyph_box(ink, y_band, h, w, pad):
    """Union of letter-sized blobs in the lower part of the band (KOTU / EP18 open captions)."""
    roi_h = h - y_band
    ink = cv.morphologyEx(ink, cv.MORPH_CLOSE, cv.getStructuringElement(cv.MORPH_RECT, (5, 3)))
    n, _, stats, _ = cv.connectedComponentsWithStats(ink, 8)
    xs, ys = [], []
    y_min_rel = int(0.35 * roi_h)
    for i in range(1, n):
        x, y, ww, hh_box, area = stats[i]
        if area < 40 or ww < 12 or hh_box < 16 or hh_box > 90 or ww > w * 0.85:
            continue
        if y < y_min_rel:
            continue
        xs.extend([x, x + ww])
        ys.extend([y, y + hh_box])
    if not xs:
        return None
    return (
        max(0, min(xs) - pad),
        max(y_band, y_band + min(ys) - pad),
        min(w, max(xs) + pad),
        min(h, y_band + max(ys) + pad),
    )


def _codex_white_text_box(gray, y_band: int, h: int, w: int, pad: int):
    """EP18 `ep18_detect_text.py` scaled to native size: white glyphs with a dark halo, then line groups.

    Hardcoded 960² sizes become fractions of the frame. Tight box around letters, not a fat HSV blob.
    """
    roi = gray[y_band:]
    rh, rw = roi.shape[:2]
    sx, sy = w / 960.0, h / 960.0
    white = (roi > 210).astype(np.uint8)
    n, _, stats, _ = cv.connectedComponentsWithStats(white, 8)
    pieces = []
    for i in range(1, n):
        x, y, ww, hh_box, area = stats[i]
        if not (2 * sx <= ww <= 65 * sx and 9 * sy <= hh_box <= 53 * sy and 12 * sx * sy <= area < 1100 * sx * sy):
            continue
        y0p, y1p = max(0, y - 4), min(rh, y + hh_box + 4)
        x0p, x1p = max(0, x - 4), min(rw, x + ww + 4)
        patch = roi[y0p:y1p, x0p:x1p]
        if patch.size and (patch < 65).mean() > 0.08:
            pieces.append((int(x), int(y), int(ww), int(hh_box)))
    lines = []
    for x, y, ww, hh_box in pieces:
        group = [v for v in pieces if abs((v[1] + v[3] / 2) - (y + hh_box / 2)) <= 13 * sy]
        if len(group) < 3:
            continue
        left = min(v[0] for v in group)
        right = max(v[0] + v[2] for v in group)
        if right - left < 70 * sx or left > 0.62 * w or right < 0.38 * w:
            continue
        lines.append(group)
    found = list({v for line in lines for v in line})
    if not found:
        return None
    extra = max(int(round(14 * sx)), pad)
    x0 = max(0, min(v[0] for v in found) - extra)
    x1 = min(w, max(v[0] + v[2] for v in found) + extra)
    y0 = max(y_band, y_band + min(v[1] for v in found) - extra)
    y1 = min(h, y_band + max(v[1] + v[3] for v in found) + extra)
    return (x0, y0, x1, y1)


def _card_box(mask_u8, y_band, h, w, pad, *, min_w_frac=0.20, max_h_frac=0.40):
    """Largest wide rectangle of a filled subtitle card in the lower band."""
    closed = cv.morphologyEx(mask_u8, cv.MORPH_CLOSE, cv.getStructuringElement(cv.MORPH_RECT, (21, 9)))
    n, _, stats, _ = cv.connectedComponentsWithStats(closed, 8)
    best, area0 = None, 0
    for i in range(1, n):
        x, y, ww, hh_box, area = stats[i]
        if ww < w * min_w_frac or hh_box < 18 or hh_box > h * max_h_frac:
            continue
        if ww * hh_box > 0 and area / (ww * hh_box) < 0.35:
            continue
        inner = mask_u8[y:y + hh_box, x:x + ww]
        if inner.size and (inner > 0).mean() < 0.35:
            continue
        if area > area0:
            area0, best = int(area), (int(x), int(y_band + y), int(ww), int(hh_box))
    if best is None:
        return None
    x, y, ww, hh_box = best
    return (
        max(0, x - pad),
        max(y_band, y - pad),
        min(w, x + ww + pad),
        min(h, y + hh_box + pad),
    )


def _caption_bar_box(gray_roi, y_band, h, w, pad):
    """Short wide grey/black subtitle plate (solid card or 50% bar), not busy scenery."""
    x0 = int(w * 0.10)
    x1 = max(x0 + 8, int(w * 0.90))
    strip = gray_roi[:, x0:x1]
    if strip.size == 0:
        return None
    med = np.median(strip, axis=1)
    fill = ((strip >= 32) & (strip <= 125)).mean(axis=1)
    ok = (med >= 32) & (med <= 120) & (fill >= 0.55)
    runs = []
    cur = cur_s = 0
    for i, hit in enumerate(ok.tolist() + [False]):
        if hit:
            if cur == 0:
                cur_s = i
            cur += 1
        elif cur:
            runs.append((cur, cur_s, cur_s + cur - 1))
            cur = 0
    roi_h = gray_roi.shape[0]
    max_h = max(int(h * 0.12), 44)
    near_bottom = roi_h - max(int(h * 0.12), 24)
    # Prefer a short plate on the bottom edge, not a taller grey wall higher up.
    candidates = [r for r in runs if 16 <= r[0] <= max_h and r[2] >= near_bottom]
    if not candidates:
        return None
    best, best_s, be = max(candidates, key=lambda r: r[0])
    band = gray_roi[best_s:be + 1]
    cols = ((band >= 32) & (band <= 125)).mean(axis=0) > 0.45
    xs = np.flatnonzero(cols)
    if xs.size < w * 0.35:
        return None
    return (
        max(0, int(xs[0]) - pad),
        max(y_band, y_band + best_s - pad),
        min(w, int(xs[-1]) + 1 + pad),
        min(h, y_band + be + 1 + pad),
    )


def _grey_plate_behind(bgr, box):
    """Grey/black 50% bar behind glyphs. Open white letters sit on darker textured scenery (median ~10–30)."""
    x0, y0, x1, y1 = [int(v) for v in box]
    if x1 - x0 < 8 or y1 - y0 < 8:
        return False
    g = cv.cvtColor(bgr[y0:y1, x0:x1], cv.COLOR_BGR2GRAY)
    bg = g[g <= 195]
    if bg.size < 40:
        return False
    return 38.0 <= float(np.median(bg)) <= 120.0


def mask_frame(bgr, y_band: int, pad: int, style: str = "yellow_text"):
    style = normalize_style(style)
    h, w = bgr.shape[:2]
    m = np.zeros((h, w), np.uint8)
    y_band = max(0, min(int(y_band), h - 1))
    hsv = cv.cvtColor(bgr[y_band:], cv.COLOR_BGR2HSV)
    hue, sat, val = cv.split(hsv)
    gray = cv.cvtColor(bgr[y_band:], cv.COLOR_BGR2GRAY)

    box = None
    if style == "yellow_text":
        ink = ((hue >= 18) & (hue <= 40) & (sat >= 130) & (val >= 160)).astype(np.uint8) * 255
        # Scenery (lamps, wood) can be yellowish; captions are a small fraction of the band.
        if 0.001 <= (ink > 0).mean() <= 0.22:
            box = _glyph_box(ink, y_band, h, w, pad)
        else:
            box = None
    elif style == "white_text":
        box = _codex_white_text_box(cv.cvtColor(bgr, cv.COLOR_BGR2GRAY), y_band, h, w, pad)
    elif style == "white_bg_black_text":
        card = ((gray > 185) & (sat < 80)).astype(np.uint8) * 255
        box = _card_box(card, y_band, h, w, pad)
        if box:
            x0, y0, x1, y1 = box
            shrink = min(pad, 16)
            ix0, iy0 = min(x0 + shrink, x1), min(y0 + shrink, y1)
            ix1, iy1 = max(x1 - shrink, ix0 + 1), max(y1 - shrink, iy0 + 1)
            inner = cv.cvtColor(bgr[iy0:iy1, ix0:ix1], cv.COLOR_BGR2GRAY)
            bright = (inner > 185).mean()
            dark_ink = (inner < 80).mean()
            if bright < 0.20 or dark_ink < 0.05:
                box = None
    elif style == "black_bg_white_text":
        # Solid black cards and translucent grey bars. Open white letters on scenery are white_text.
        ink = ((sat < 50) & (val > 200)).astype(np.uint8) * 255
        gbox = _glyph_box(ink, y_band, h, w, max(pad, 40))
        letters = _codex_white_text_box(cv.cvtColor(bgr, cv.COLOR_BGR2GRAY), y_band, h, w, max(pad, 24))
        bar = _caption_bar_box(gray, y_band, h, w, pad)
        plate = (gray < 80).astype(np.uint8) * 255
        pbox = _card_box(plate, y_band, h, w, pad, min_w_frac=0.18, max_h_frac=0.32)
        seed = letters or gbox
        box = None
        if seed and _grey_plate_behind(bgr, seed):
            box = seed
            if bar:
                box = (
                    min(bar[0], seed[0]), min(bar[1], seed[1]),
                    max(bar[2], seed[2]), max(bar[3], seed[3]),
                )
        elif bar:
            box = bar
            if seed:
                box = (
                    min(bar[0], seed[0]), min(bar[1], seed[1]),
                    max(bar[2], seed[2]), max(bar[3], seed[3]),
                )
                max_h = int(h * 0.22)
                if box[3] - box[1] > max_h:
                    cy = (seed[1] + seed[3]) // 2
                    half = max_h // 2
                    box = (box[0], max(box[1], cy - half), box[2], min(box[3], cy + half))
        elif pbox and seed:
            ph = pbox[3] - pbox[1]
            gh = seed[3] - seed[1]
            if ph <= h * 0.32 and ph <= max(gh * 4, 120):
                box = (
                    min(seed[0], pbox[0]), min(seed[1], pbox[1]),
                    max(seed[2], pbox[2]), max(seed[3], pbox[3]),
                )
        if box:
            x0, y0, x1, y1 = box
            white_in = (bgr[y0:y1, x0:x1].min(axis=2) > 180).mean() if y1 > y0 and x1 > x0 else 0
            if white_in < 0.008:
                box = None

    if not box:
        return m, None
    return _filled(m, y_band, h, w, *box)


# Prefer distinctive cards/ink over generic white letters when several recipes hit.
# Yellow before black-bar: KOTU has a dark lower band plus yellow letters.
_CLASSIFY_ORDER = (
    "white_bg_black_text",
    "yellow_text",
    "black_bg_white_text",
    "white_text",
)


def classify_frame(bgr, *, pad: int = 24):
    """One frame → one style, or None if no recipe hits."""
    h, w = bgr.shape[:2]
    y_band = max(0, int(h * 0.52))
    for style in _CLASSIFY_ORDER:
        _, box = mask_frame(bgr, y_band, pad, style)
        if box:
            return style
    return None


def classify_video(path, *, max_frames: int = 36, pad: int = 24):
    """Sample the source and pick the majority caption style. Local, no GPU."""
    cap = cv.VideoCapture(str(path))
    n = int(cap.get(cv.CAP_PROP_FRAME_COUNT) or 0)
    if n < 1:
        cap.release()
        raise RuntimeError("cannot classify caption style: empty video")
    step = max(1, n // max_frames)
    votes = {s: 0 for s in _CLASSIFY_ORDER}
    checked = 0
    hits = 0
    i = 0
    while True:
        ok, bgr = cap.read()
        if not ok:
            break
        if i % step == 0:
            checked += 1
            style = classify_frame(bgr, pad=pad)
            if style:
                votes[style] += 1
                hits += 1
        i += 1
    cap.release()
    winner = max(_CLASSIFY_ORDER, key=lambda s: (votes[s], -_CLASSIFY_ORDER.index(s)))
    # A 50% bar is often missed on some frames (scene shows through); those frames look like open white text.
    black, white = votes["black_bg_white_text"], votes["white_text"]
    if black and black + white and black >= white * 0.70 and black >= votes["yellow_text"] and black >= votes["white_bg_black_text"]:
        winner = "black_bg_white_text"
    if hits < 1 or votes[winner] < 1:
        raise RuntimeError("cannot auto-detect caption style: no burned-in captions in sampled frames")
    return winner, {"frames": i, "checked": checked, "hits": hits, "votes": votes, "style": winner}


def resolve_caption_style(path, requested="auto"):
    req = normalize_style(requested, allow_auto=True)
    if req != AUTO:
        return req, {"style": req, "source": "user"}
    style, report = classify_video(path)
    report["source"] = "auto"
    return style, report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--y-band", type=int, default=568, help="masks must stay at or below this y (crop top)")
    ap.add_argument("--pad", type=int, default=24)
    ap.add_argument("--style", default="auto", help="auto or one of " + ",".join(sorted(STYLE_IDS)))
    ap.add_argument("--boxes", help="optional json of per-frame boxes")
    args = ap.parse_args()
    style, _ = resolve_caption_style(args.source, args.style)
    cap = cv.VideoCapture(args.source)
    w = int(cap.get(cv.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv.CAP_PROP_FRAME_HEIGHT))
    fps = cap.get(cv.CAP_PROP_FPS) or 25
    n = int(cap.get(cv.CAP_PROP_FRAME_COUNT) or 0)
    cmd = [
        "ffmpeg", "-nostdin", "-v", "error", "-y",
        "-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{w}x{h}", "-r", str(fps),
        "-i", "pipe:0", "-an", "-c:v", "ffv1", "-level", "3", args.out,
    ]
    enc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    hits = 0
    boxes = []
    i = 0
    try:
        while True:
            ok, bgr = cap.read()
            if not ok:
                break
            m, box = mask_frame(bgr, args.y_band, args.pad, style)
            if box:
                hits += 1
            boxes.append({"frame": i, "box": box})
            enc.stdin.write(m.tobytes())
            i += 1
    finally:
        cap.release()
        enc.stdin.close()
    if enc.wait():
        raise RuntimeError("mask encoder failed")
    if args.boxes:
        Path(args.boxes).write_text(json.dumps({"frames": i, "hits": hits, "style": style, "boxes": boxes}))
    print(f"mask {i} frames hits={hits} style={style} -> {args.out}", flush=True)
    if n and i != n:
        raise RuntimeError(f"frame count {i} != probe {n}")


if __name__ == "__main__":
    main()
