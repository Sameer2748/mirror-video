"""Per-frame subtitle masks for MiniMax, built on the cleanup pod.

Masking follows the minimax-matched-subtitle-render skill (Dec 18 studies): RapidOCR anchors in the
the lower three quarters, the whole card for card styles (bright-card runs or four strong edges), and one
padded rectangle per text line for open text. Nothing is masked above TOP_LIMIT of the frame height (a tall
three/four line caption used to be cut at the midpoint and its top line survived).

Each decoded frame gets a record and a status:
  auto_caption  confident centred subtitle text; mask = card or line rectangles
  auto_blank    no subtitle here and none on the neighbouring frames of the same shot
  held          blank or unreadable frame inside a short gap / fade of a caption run of the same shot;
                takes the neighbouring frames' mask, grown a little
  loosened      subtitle text read with low confidence; own mask joined with neighbours, grown a little
  review        a person must look: off-centre text (could be scene signage), text touching the top limit,
                or text-like regions with no readable caption nearby
A shot cut is never crossed when holding or loosening. OCR silence is not proof of a clean frame: the
all-frame residual screen after MiniMax is the independent check.

Writes, at native size and frame-exact:
  mask.mkv    FFV1 grey, white = repair
  masks.json  per-frame records, shot starts, summary
Exit 0 when no frame needs review, 2 when some do (masks are still written).
Standalone: numpy, opencv, rapidocr_onnxruntime (no dubstudio imports), so it runs in the pod venv.
"""
from __future__ import annotations

import bisect
import argparse
import json
import math
import os
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor

import cv2
import numpy as np

VERSION = "subtitle-mask-2.4"
TOP_LIMIT = 0.25          # nothing above this share of the frame height is read or masked (was 0.5, the midpoint)
WORK_WIDTH = 720          # OCR runs on the part of the frame below TOP_LIMIT, scaled to this width
DET_SIDE = 736            # RapidOCR detector size cap (long side); its default upscales and is 3x slower
REC_EVERY = 12            # re-read the text at least this often while the layout stays the same
CONFIDENT = 0.80          # recognition confidence for an auto-approved caption frame
HOLD_GAP = 12             # blank frames between two caption frames of a shot that are filled (fade / blur)
HOLD_EDGE = 4             # blank frames before / after a caption run that take its mask (fade in / out)
LOOSEN_FRAC = 0.005       # grow held / loosened masks by this share of the short side (~5 px at 1080)
CARRY_MATCH = 0.60        # same letters at the same place: 0.77-1.00 on one caption, about 0.30 once it changed (Odyssey EP13)
CARRY_COVERED = 0.60      # a line rectangle with at least this share already masked is not missing ...
CARRY_END = 0.40          # ... unless an end this wide (share of the line's height) with letters in it is open
LINE_ENDS = 0.50          # widen a text line at both ends by this share of its letters' height (last comma, quotes)
CUT_DIFF = 30.0           # mean abs grey difference of 64x64 thumbnails that marks a shot cut

_ocr = None


def top_row(h):
    """First frame row that may be read / masked."""
    return int(math.ceil(h * TOP_LIMIT))


def _engine():
    global _ocr
    if _ocr is None:
        from rapidocr_onnxruntime import RapidOCR
        _ocr = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1,
                        det_limit_side_len=DET_SIDE, det_limit_type="max", text_score=0.3)
    return _ocr


# ---------- skill masking (rapid_card_mask / general_subtitle_mask), polygons in native frame coords ----------

def _runs(boolrow):
    diff = np.diff(np.r_[0, boolrow.astype(np.int8), 0])
    return list(zip(np.flatnonzero(diff == 1), np.flatnonzero(diff == -1)))


def _white_card(gray, anchors, pad=0):
    """Bright card that holds the whole OCR text span (rapid_card_mask.produce)."""
    h, w = gray.shape
    ymin = top_row(h)
    coords = np.concatenate([np.asarray(a["polygon"], np.float32) for a in anchors])
    x0, x1 = float(coords[:, 0].min()), float(coords[:, 0].max())
    y0, y1 = float(coords[:, 1].min()), float(coords[:, 1].max())
    if y0 < ymin or x1 - x0 < .07 * w:
        return None
    rows, tol = [], .012 * w
    for y in range(max(ymin, int(y0 - .075 * h)), min(h, int(y1 + .075 * h))):
        white = (gray[y] > 210).astype(np.uint8).reshape(1, -1)
        white = cv2.morphologyEx(white, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (7, 1)))[0]
        for left, right in _runs(white > 0):
            if left <= x0 + tol and right >= x1 - tol and right - left >= .9 * (x1 - x0):
                rows.append((y, int(left), int(right)))
    if len(rows) < 3:
        return None
    bins = Counter((l // 6, r // 6) for _, l, r in rows if r - l < .97 * w)
    if not bins:
        return None
    (bl, br), _ = bins.most_common(1)[0]
    chosen = [(y, l, r) for y, l, r in rows if abs(l - bl * 6) <= 9 and abs(r - br * 6) <= 9]
    if len(chosen) < 3:
        return None
    left = int(np.median([l for _, l, _ in chosen]))
    right = int(np.median([r for _, _, r in chosen]))
    if left > x0 + tol or right < x1 - tol:
        return None
    prof = (gray[ymin:, left:right] > 200).mean(axis=1)
    active = (prof > .24).astype(np.uint8).reshape(-1, 1)
    k = max(3, round(h * .012) // 2 * 2 + 1)
    active = cv2.morphologyEx(active, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (1, k)))[:, 0] > 0
    cy = (y0 + y1) / 2 - ymin
    c = [(a, b) for a, b in _runs(active) if a <= cy < b]
    if not c:
        return None
    top, bottom = max(c, key=lambda q: q[1] - q[0])
    top, bottom = int(top) + ymin, int(bottom) + ymin
    if top > y0 + 3 or bottom < y1 - 3 or bottom - top > .28 * h:
        return None
    return [max(0, left - pad), max(ymin, top - pad), min(w, right + pad), min(h, bottom + pad)]


def _edge_card(gray, coords, mid):
    """Card proposed by four strong straight edges around the OCR text (general_subtitle_mask)."""
    h, w = gray.shape
    x0, y0, x1, y1 = map(int, coords)
    x0, x1, y0, y1 = max(0, x0), min(w, x1), max(mid, y0), min(h, y1)
    if x1 <= x0 or y1 <= y0:
        return None
    z = gray.astype(np.float32)
    dy = np.abs(z[1:, x0:x1] - z[:-1, x0:x1]).mean(axis=1)
    a = max(mid, y0 - int(.08 * h))
    b = max(a, y0 - 3)
    c, d = min(h - 1, y1 + 3), min(h - 1, y1 + int(.08 * h))
    if b <= a or d <= c:
        return None
    top, bottom = int(a + np.argmax(dy[a:b])), int(c + np.argmax(dy[c:d]))
    if dy[top] < 13 or dy[bottom] < 13 or bottom - top < .025 * h or bottom - top > .35 * h:
        return None
    dx = np.abs(z[top:bottom + 2, 1:] - z[top:bottom + 2, :-1]).mean(axis=0)
    a = max(0, x0 - int(.12 * w))
    b = max(a, x0 - 3)
    c, d = min(w - 1, x1 + 2), min(w - 1, x1 + int(.12 * w))
    if b <= a or d <= c:
        return None
    left, right = int(a + np.argmax(dx[a:b])), int(c + np.argmax(dx[c:d]))
    if min(dx[left], dx[right]) < 4 or max(dx[left], dx[right]) < 13 or right - left < .12 * w or right - left > .96 * w:
        return None
    return [left + 1, top + 1, right + 1, bottom + 1]


# A see-through dark box (white text on 25-60% black, our own subtitle style too) makes the picture behind it darker by ONE
# factor along its whole edge; a natural edge does not. In a dark scene that step is a few grey levels, far below what
# _edge_card needs, and only the letters were masked: the box stayed visible as a faint darker field (Tra 24 ep, 2026-12-23).
DIM_LOW, DIM_HIGH = 0.35, 0.90     # brightness inside / outside
DIM_LIGHT = 10.0                   # a column darker than this says nothing about the factor
DIM_EVERY = 6                      # measured on every 6th frame and whenever the text is read
DIM_AGREE = 0.60                   # share of the usable columns that must show the same factor (+-0.08)


def _dim_edge(strip, lo, hi, inner):
    """Strongest one-factor step between rows lo..hi of `strip`. inner: +1 the box is below the edge, -1 above.
    -> (row, factor, agreement) or None. The row is the first row inside the box (inner=1) / the first below it (-1)."""
    best = None
    for e in range(max(5, lo), min(strip.shape[0] - 5, hi) + 1):
        up, down = np.median(strip[e - 4:e - 1], axis=0), np.median(strip[e + 1:e + 4], axis=0)
        inn, out = (down, up) if inner > 0 else (up, down)
        ok = out > DIM_LIGHT
        if ok.sum() < max(24, .2 * ok.size):
            continue
        q = inn[ok] / out[ok]
        med = float(np.median(q))
        if not DIM_LOW < med < DIM_HIGH:
            continue
        agree = float((np.abs(q - med) < .08).mean())
        if agree >= DIM_AGREE and (best is None or agree - med > best[3]):
            best = (e, med, agree, agree - med)
    return best[:3] if best else None


def dim_box(gray, text_box, mid):
    """See-through box around the caption -> {"ratio", "sides": [l, t, r, b] (None = not measurable here)} or None."""
    h, w = gray.shape
    x0, y0, x1, y1 = (int(v) for v in text_box)
    if x1 - x0 < .06 * w or y1 - y0 < 8:
        return None
    g = gray.astype(np.float32)
    ry, rx = max(16, round(.045 * h)), max(24, round(.06 * w))
    span = g[:, max(0, x0):min(w, x1)]
    found = {1: _dim_edge(span, max(mid, y0 - ry), y0 - 2, 1), 3: _dim_edge(span, y1 + 1, min(h, y1 + ry), -1)}
    if not found[1] and not found[3]:
        return None
    rows = g[y0:min(h, y1)].T
    found[0], found[2] = _dim_edge(rows, x0 - rx, x0 - 2, 1), _dim_edge(rows, x1 + 1, x1 + rx, -1)
    q = [f[1] for f in found.values() if f]
    if len(q) < 2:
        return None
    med = float(np.median(q))
    sides = [found[k][0] if found[k] and abs(found[k][1] - med) <= .08 else None for k in range(4)]
    if sum(v is not None for v in sides) < 2:
        return None
    return {"ratio": round(med, 3), "sides": sides}


def _box(a):
    q = np.asarray(a["polygon"], np.float32)
    return float(q[:, 0].min()), float(q[:, 1].min()), float(q[:, 0].max()), float(q[:, 1].max())


def caption_block(anchors, width):
    """-> (caption lines, scene text). The caption is the lowest centred line and the lines stacked
    right on it; text further up or off to the side (a T-shirt print, a bank card) is scene text.

    Taking every line of the read area once stretched the mask over half the frame (HIH EP1
    6306-6430, 7315-7352, 16689-16792) and made the caption touch the limit. Only lines stacked right
    on the lowest centred line join the caption, so a tall caption can grow upward past the midpoint."""
    boxes = [(_box(a), a) for a in anchors]
    centred = [(b, a) for b, a in boxes if .22 * width <= (b[0] + b[2]) / 2 <= .78 * width]
    if not centred:
        return anchors, []
    centred.sort(key=lambda t: -t[0][3])
    block = [centred[0]]
    top = centred[0][0][1]
    line_h = centred[0][0][3] - centred[0][0][1]
    cx = (centred[0][0][0] + centred[0][0][2]) / 2
    for b, a in centred[1:]:
        if top - b[3] <= .8 * line_h and abs((b[0] + b[2]) / 2 - cx) <= .18 * width:
            block.append((b, a))
            top = min(top, b[1])
    keep = {id(a) for _, a in block}
    # Same row as the block but off-centre (a long line split by the detector) still belongs to it.
    y0, y1 = min(b[1] for b, _ in block), max(b[3] for b, _ in block)
    for b, a in boxes:
        if id(a) not in keep and b[1] >= y0 - .3 * line_h and b[3] <= y1 + .3 * line_h:
            keep.add(id(a))
    return [a for a in anchors if id(a) in keep], [a for a in anchors if id(a) not in keep]


def frame_mask(frame, recognized, raw_polygons, pad=None):
    """-> (rects [[x0,y0,x1,y1]...], meta). Same decisions as the skill's general-subtitle candidate."""
    h, w = frame.shape[:2]
    mid = top_row(h)
    pad = max(6, round(min(h, w) * .01)) if pad is None else int(pad)
    anchors = [{"polygon": np.asarray(p, np.float32).tolist(), "text": t, "confidence": float(c)}
               for p, t, c in recognized or [] if float(c) >= .5 and sum(ch.isalnum() for ch in t) >= 2]
    if not anchors:
        return [], {"reason": "no_reliable_text", "style": None, "conf": None, "text": ""}
    anchors, scene = caption_block(anchors, w)
    pts = np.concatenate([np.asarray(a["polygon"], np.float32) for a in anchors])
    x0, x1, y0, y1 = pts[:, 0].min(), pts[:, 0].max(), pts[:, 1].min(), pts[:, 1].max()
    meta = {"conf": round(min(a["confidence"] for a in anchors), 3),
            "text": " / ".join(a["text"] for a in anchors)[:160],
            "touches_mid": bool(y0 < mid + .02 * h),
            "text_box": [int(x0), int(y0), int(math.ceil(x1)), int(math.ceil(y1))],
            "scene_text": len(scene)}
    if (x0 + x1) / 2 < .22 * w or (x0 + x1) / 2 > .78 * w:
        return [], meta | {"reason": "off_center_text", "style": None}
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    wb = _white_card(gray, anchors)
    if wb and (wb[0] > x0 + 3 or wb[1] > y0 + 3 or wb[2] < x1 - 3 or wb[3] < y1 - 3):
        wb = None
    eb = _edge_card(gray, (x0, y0, x1, y1), mid)
    if wb or eb:
        boxes = [b for b in (wb, eb) if b]
        rect = [max(0, min(b[0] for b in boxes) - pad), max(mid, min(b[1] for b in boxes) - pad),
                min(w, max(b[2] for b in boxes) + pad), min(h, max(b[3] for b in boxes) + pad)]
        return [rect], meta | {"reason": "card", "style": "card"}
    polys = []
    for p in raw_polygons or []:
        q = np.asarray(p, np.float32)
        ax0, ay0 = q.min(axis=0)
        ax1, ay1 = q.max(axis=0)
        if ax1 >= x0 - 30 and ax0 <= x1 + 30 and ay1 >= y0 - 20 and ay0 <= y1 + 20:
            polys.append(q)
    if not polys:
        polys = [np.asarray(a["polygon"], np.float32) for a in anchors]
    rects = []
    for q in polys:
        l, r = max(0, int(math.floor(q[:, 0].min())) - pad), min(w, int(math.ceil(q[:, 0].max())) + pad + 1)
        t, b = max(mid, int(math.floor(q[:, 1].min())) - pad), min(h, int(math.ceil(q[:, 1].max())) + pad + 1)
        if l < r and t < b:
            rects.append([l, t, r, b])
    return rects, meta | {"reason": "text_lines", "style": "open_text"}


# ---------- one pass over a frame range (one process) ----------

def _layout(polys):
    return [tuple(int(v // 8) for v in (q[:, 0].min(), q[:, 1].min(), q[:, 0].max(), q[:, 1].max())) for q in polys]


def _same_layout(a, b):
    if len(a) != len(b):
        return False
    return all(max(abs(x - y) for x, y in zip(p, q)) <= 2 for p, q in zip(sorted(a), sorted(b)))


def analyse_range(job):
    video, start, end = job
    ocr = _engine()
    cap = cv2.VideoCapture(video)
    if start > 0:
        cap.set(cv2.CAP_PROP_POS_FRAMES, start - 1)
        ok, prev = cap.read()
        prev_thumb = cv2.resize(cv2.cvtColor(prev, cv2.COLOR_BGR2GRAY), (64, 64)).astype(np.float32) if ok else None
    else:
        prev_thumb = None
    out = []
    last_layout, last_rec, last_rec_at = None, [], -10 ** 9
    for i in range(start, end):
        ok, frame = cap.read()
        if not ok:
            out.append({"frame": i, "decode": "failed"})
            continue
        h, w = frame.shape[:2]
        mid = top_row(h)
        thumb = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (64, 64)).astype(np.float32)
        cut = None if prev_thumb is None else float(np.abs(thumb - prev_thumb).mean())
        prev_thumb = thumb
        half = frame[mid:]
        s = min(1.0, WORK_WIDTH / w)
        small = cv2.resize(half, (round(w * s), round(half.shape[0] * s)), interpolation=cv2.INTER_AREA) if s < 1 else half

        def native(p):
            q = np.asarray(p, np.float32) / s
            q[:, 1] += mid
            return q
        det, _ = ocr(small, use_cls=False, use_rec=False)
        polys = [native(p) for p in det or []]
        lay = _layout(polys)
        if polys and (last_layout is None or not _same_layout(lay, last_layout) or i - last_rec_at >= REC_EVERY):
            rec, _ = ocr(small, use_cls=False)
            last_rec = [(native(p), t, c) for p, t, c in rec or []]
            last_rec_at = i
        last_layout = lay
        rects, meta = frame_mask(frame, last_rec if polys else [], polys)
        if meta.get("text_box") and rects and (last_rec_at == i or i % DIM_EVERY == 0):
            meta["dim"] = dim_box(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), meta["text_box"], mid)      # None: looked, not seen
        out.append({"frame": i, "cut": cut, "det": len(polys), "rects": rects, **meta})
    cap.release()
    return out


# ---------- whole-video classification ----------

CARD_EPISODE = 0.6        # share of caption frames found as cards that makes the whole episode a card style


def card_fill(records, *, width, height):
    """In a card episode, give line-box frames the card around their text. -> frames changed

    The card check fails on single frames or whole shots (bright floor around a white card), leaving only
    line boxes. A narrower second line then leaves the card's corners outside the mask, and MiniMax
    continues the visible corners into a new card. Margins come from this episode's own card frames.
    """
    cards = [r for r in records if r.get("reason") == "card" and r.get("text_box") and r.get("rects")]
    lines = [r for r in records if r.get("reason") == "text_lines" and r.get("text_box")]
    if not cards or len(cards) < CARD_EPISODE * (len(cards) + len(lines)):
        return 0
    margins = np.array([[t[0] - c[0], t[1] - c[1], c[2] - t[2], c[3] - t[3]]
                        for t, c in ((r["text_box"], r["rects"][0]) for r in cards)])
    m = np.median(margins, axis=0)
    left, top, right, bottom = (max(0, int(round(v))) for v in m)
    mid = top_row(height)

    def from_margins(t):
        return [max(0, t[0] - left), max(mid, t[1] - top), min(width, t[2] + right), min(height, t[3] + bottom)]
    changed = 0
    # A card that grew into a bright scene (a white dress around a white card, HIH EP1 2696) goes back to
    # this episode's own card margins around its text.
    for r, mg in zip(cards, margins):
        if any(mg[k] > m[k] + max(20, m[k]) for k in range(4)):
            r["rects"], r["reason"] = [from_margins(r["text_box"])], "card_trimmed"
            changed += 1
    shot, shots = 0, {}
    for r in records:
        if r.get("cut") is not None and r["cut"] > CUT_DIFF:
            shot = r["frame"]
        shots[r["frame"]] = shot
    by_frame = {r["frame"]: r for r in records if r.get("reason") in ("card", "card_trimmed") and r.get("rects")}
    def same_caption(a, b):
        # The top must match too: a one-line caption and the two-line caption after it share left,
        # right and bottom, and borrowing the one-line card left the first line unmasked (HIH EP1 7831).
        return (abs(a[0] - b[0]) <= .03 * width and abs(a[2] - b[2]) <= .03 * width
                and abs(a[1] - b[1]) <= .02 * height and abs(a[3] - b[3]) <= .02 * height)
    for r in lines:
        f, t = r["frame"], r["text_box"]
        near = next((by_frame[j] for d in range(1, HOLD_GAP + 1) for j in (f - d, f + d)
                     if j in by_frame and shots.get(j) == shots.get(f) and same_caption(by_frame[j]["text_box"], t)),
                    None)
        if near:
            # A card of the same shot holds this caption; lines above it (a T-shirt print stacked right
            # on the caption, HIH EP1 6349-6352) are scene text.
            c = near["rects"][0]
            inside = [q for q in r["rects"] if q[1] >= c[1] - 10]
            r["rects"] = [_union([c, from_margins(t), *inside])]
        else:
            r["rects"] = [_union([from_margins(t), *r["rects"]])]
        r["reason"], r["style"] = "card_from_episode", "card"
        changed += 1
    return changed

STRIP_CARDS = 200         # a fixed strip needs this many measured cards ...
STRIP_SAME = 0.8          # ... of which this share has the same left and right edge, whatever the text
STRIP_GAP = 120           # frames: a label read below the strip hides the caption for at most this long


def strip_fill(records, *, width, height):
    """A video with one fixed subtitle strip: every caption on it gets the whole strip. -> frames changed

    The strip keeps its width when the line is short. Its ends are then too far from the text for the edge check,
    and a see-through strip (grey 206) is too dark for the white check, so only the words were masked. The ends
    stayed, and MiniMax copied them into the well masked frames of the same 49-frame chunk (TRA US stills 219-222,
    2026-12-29). A card that follows its text is never in the same place on most frames (0.32 at most in 69 cleaned
    episodes, 0.92 or more with a fixed strip), so those videos are left alone."""
    cards = [r for r in records if r.get("reason") == "card" and r.get("text_box") and r.get("rects")]
    if len(cards) < STRIP_CARDS:
        return 0
    c = np.array([r["rects"][0] for r in cards], float)
    t = np.array([r["text_box"] for r in cards], float)
    left, right = np.median(c[:, 0]), np.median(c[:, 2])
    tol = .012 * width
    same = (np.abs(c[:, 0] - left) <= tol) & (np.abs(c[:, 2] - right) <= tol)
    if same.mean() < STRIP_SAME:
        return 0
    up, down = np.median(t[same, 1] - c[same, 1]), np.median(c[same, 3] - t[same, 3])
    bottom = np.median(c[same, 3])
    left, right, bottom, mid = int(left), int(right), int(bottom), top_row(height)
    changed = 0
    tops, below = {}, []      # frame -> top of its strip; frames where only text under the strip was read
    for r in records:
        b = r.get("text_box")
        if r.get("reason") not in ("card", "text_lines") or not b or not r.get("rects"):
            continue
        if b[1] > bottom - .02 * height:
            below.append(r)
            continue
        # Text off the strip (a sign, a phone) is not this caption.
        if b[0] < left or b[2] > right or abs(b[3] + down - bottom) > .04 * height:
            continue
        strip = [left, max(mid, int(b[1] - up)), right, bottom]
        if r["reason"] == "card":
            strip = _union([strip, *r["rects"]])
        tops[r["frame"]] = strip[1]
        if r["rects"] == [strip]:
            continue
        rest = [q for q in r["rects"] if q[0] < strip[0] or q[1] < strip[1] or q[2] > strip[2] or q[3] > strip[3]]
        r["rects"], r["reason"], r["style"] = [strip, *rest], "fixed_strip", "card"
        changed += 1
    # A bottle label just under the strip was read instead of the caption (220, 72 frames): the strip is still there.
    at = sorted(tops)
    for r in below:
        i = bisect.bisect(at, r["frame"])
        if 0 < i < len(at) and at[i] - at[i - 1] <= STRIP_GAP:
            strip = [left, min(tops[at[i - 1]], tops[at[i]]), right, bottom]
            r["rects"], r["reason"], r["style"] = [strip, *r["rects"]], "fixed_strip", "card"
            changed += 1
    return changed


DIM_EPISODE = 0.5         # share of the captions with a measured see-through box that makes it the video's caption style
DIM_NEAR = 0.06           # ... with the same factor


def dim_fill(records, *, width, height):
    """When this video's captions stand in a see-through box, mask the whole box on every caption frame. -> frames changed

    The box is measured where the picture is light enough; its margins around the text are the same everywhere, so
    captions in dark scenes take them from the others."""
    groups, last = [], None
    for r in records:
        t = r.get("text_box") if r.get("rects") else None
        if not t:
            last = None
            continue
        same = (last and r["frame"] == last[-1]["frame"] + 1 and r.get("text") == last[-1].get("text")
                and max(abs(a - b) for a, b in zip(t, last[-1]["text_box"])) <= .02 * width)
        if same:
            last.append(r)
        else:
            last = [r]; groups.append(last)
    seen = []
    for g in groups:
        looked = [r["dim"] for r in g if "dim" in r]
        hits = [d for d in looked if d]
        if looked:
            seen.append((g, hits if len(hits) >= .5 * len(looked) else []))
    hit = [(g, d) for g, d in seen if d]
    if len(hit) < max(2, DIM_EPISODE * len(seen)):
        return 0
    factor = float(np.median([np.median([d["ratio"] for d in ds]) for _g, ds in hit]))
    good = [(g, ds) for g, ds in hit if abs(np.median([d["ratio"] for d in ds]) - factor) <= DIM_NEAR]
    if len(good) < .7 * len(hit):
        return 0

    def text_of(g):
        b = np.array([r["text_box"] for r in g], float)
        return [float(np.median(b[:, k])) for k in range(4)]
    margins = [[], [], [], []]
    for g, ds in good:
        t = text_of(g)
        for k in range(4):
            v = [d["sides"][k] for d in ds if d["sides"][k] is not None and abs(d["ratio"] - factor) <= DIM_NEAR]
            if v:
                margins[k].append(abs(float(np.median(v)) - t[k]))
    if min(len(margins[1]), len(margins[3])) < 2 or not (margins[0] or margins[2]):
        return 0
    m = [float(np.median(v)) if v else None for v in margins]
    m[0], m[2] = m[0] if m[0] is not None else m[2], m[2] if m[2] is not None else m[0]
    if any(np.median(np.abs(np.array(v) - np.median(v))) > .012 * height for v in margins if len(v) > 2):
        return 0                                             # not one box design: leave it to the other rules
    pad, mid, changed = max(6, round(min(height, width) * .01)), top_row(height), 0
    for g in groups:
        b = np.array([r["text_box"] for r in g], float)
        t = [b[:, 0].min(), b[:, 1].min(), b[:, 2].max(), b[:, 3].max()]
        box = [t[0] - m[0], t[1] - m[1], t[2] + m[2], t[3] + m[3]]
        for k in range(4):                                   # its own edge where it was measured
            v = [d["sides"][k] for d in (r.get("dim") for r in g) if d and d["sides"][k] is not None and abs(d["ratio"] - factor) <= DIM_NEAR]
            if v and abs(float(np.median(v)) - box[k]) <= .03 * width:
                box[k] = min(box[k], float(np.median(v))) if k < 2 else max(box[k], float(np.median(v)))
        rect = [max(0, int(box[0]) - pad), max(mid, int(box[1]) - pad), min(width, int(math.ceil(box[2])) + pad), min(height, int(math.ceil(box[3])) + pad)]
        for r in g:
            r["rects"] = [_union([rect, *(q for q in r["rects"] if q[1] >= rect[1] - 2 * pad)])]
            r["reason"], r["style"] = "dim_box", "card"
            changed += 1
    return changed


def _grow(rects, px, w, h, mid):
    return [[max(0, x0 - px), max(mid, y0 - px), min(w, x1 + px), min(h, y1 + px)] for x0, y0, x1, y1 in rects]


def caption_rows(records):
    """[top, bottom] rows the episode's confident captions use, one line height of slack each way."""
    boxes = np.array([r["text_box"] for r in records if r.get("rects") and r.get("text_box")
                      and (r.get("conf") or 0) >= CONFIDENT and r.get("reason") != "off_center_text"])
    if len(boxes) < 10:
        return None
    line = float(np.median(boxes[:, 3] - boxes[:, 1]))
    return [float(np.percentile(boxes[:, 1], 2)) - line, float(np.percentile(boxes[:, 3], 98)) + line]


def classify(records, *, width, height):
    """Statuses for every frame, shot-aware. Mutates and returns records."""
    mid = top_row(height)
    grow = max(2, round(min(width, height) * LOOSEN_FRAC))
    shot, shots = 0, []
    for r in records:
        if r.get("cut") is not None and r["cut"] > CUT_DIFF:
            shot = r["frame"]
        r["shot"] = shot
        shots.append(shot)
    rows = caption_rows(records)
    if rows:
        for r in records:
            t = r.get("text_box")
            # Centred text wholly above the caption rows: a bank card in a hand, a sign (HIH EP1 16740-16790).
            if r.get("rects") and t and t[3] < rows[0]:
                r["rects"], r["reason"], r["style"] = [], "scene_text_above_captions", None
    caption = [bool(r.get("rects")) for r in records]
    n = len(records)

    def nearest(i, step, limit):
        j = i + step
        while 0 <= j < n and abs(j - i) <= limit and records[j]["shot"] == records[i]["shot"]:
            if caption[j]:
                return j
            j += step
        return None
    for i, r in enumerate(records):
        if r.get("decode") == "failed":
            r["status"], r["why"] = "review", "frame did not decode"
            continue
        if r.get("touches_mid") and r.get("rects"):
            r["status"], r["why"] = "review", "subtitle touches the top limit; nothing above it is masked"
            continue
        if r.get("rects"):
            conf = r.get("conf") or 0
            if conf >= CONFIDENT:
                r["status"], r["why"] = "auto_caption", "confident subtitle"
            else:
                near = [j for j in (nearest(i, -1, 2), nearest(i, 1, 2)) if j is not None]
                rects = list(r["rects"]) + [q for j in near for q in records[j]["rects"]]
                r["rects"] = _grow(rects, grow, width, height, mid)
                r["status"], r["why"] = "loosened", f"low read confidence {conf:.2f}; joined with neighbours"
            continue
        left, right = nearest(i, -1, HOLD_GAP), nearest(i, 1, HOLD_GAP)
        inside = left is not None and right is not None
        edge = [j for j in (nearest(i, -1, HOLD_EDGE), nearest(i, 1, HOLD_EDGE)) if j is not None]
        if inside or edge:
            # Only a candidate: confirm_holds() looks for the caption in these pixels before masking.
            r["status"] = "hold_candidate"
            r["hold_from"] = [left, right] if inside else edge
            r["why"] = "between captions of the same shot" if inside else "fade in / out next to a caption"
            continue
        if r.get("reason") == "off_center_text":
            t = r.get("text_box")
            if rows and t and (t[3] < rows[0] or t[1] > rows[1]):
                r["status"], r["why"] = "auto_blank", "off-centre text outside this episode's caption rows (scene text)"
            else:
                r["status"], r["why"] = "review", "off-centre text: subtitle or scene sign?"
            continue
        if r.get("reason") == "scene_text_above_captions":
            r["status"], r["why"] = "auto_blank", "centred text above this episode's caption rows (scene text)"
            continue
        if r.get("det") and r.get("reason") == "no_reliable_text":
            r["status"], r["why"] = "auto_blank", "text-like marks but no readable caption, no caption nearby"
            continue
        r["status"], r["why"] = "auto_blank", "no text"
    return records


def _ink(bgr):
    """Shares of card-white and yellow-text pixels in a crop."""
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    hue, sat, val = cv2.split(hsv)
    white = ((val > 200) & (sat < 60)).mean()
    yellow = ((hue >= 18) & (hue <= 40) & (sat >= 130) & (val >= 160)).mean()
    return float(white), float(yellow)


def _union(rects):
    return [min(r[0] for r in rects), min(r[1] for r in rects), max(r[2] for r in rects), max(r[3] for r in rects)]


def _card_edges_kept(caption_frame, frame, rect):
    """How many of the caption card's four straight edges are still at the same place on this frame."""
    h, w = frame.shape[:2]
    x0, y0, x1, y1 = rect
    a = cv2.cvtColor(caption_frame, cv2.COLOR_BGR2GRAY).astype(np.float32)
    b = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY).astype(np.float32)

    def profiles(g):
        yy0, yy1 = max(1, y0 - 8), min(h - 1, y1 + 8)
        xx0, xx1 = max(1, x0 - 8), min(w - 1, x1 + 8)
        dy = np.abs(g[yy0:yy1 + 1, xx0:xx1] - g[yy0 - 1:yy1, xx0:xx1]).mean(axis=1)
        dx = np.abs(g[yy0:yy1, xx0:xx1 + 1] - g[yy0:yy1, xx0 - 1:xx1]).mean(axis=0)
        return dy, dx
    kept = 0
    for pa, pb in zip(profiles(a), profiles(b)):
        band = min(30, len(pa) // 2)
        for s0, s1 in ((0, band), (len(pa) - band, len(pa))):
            j = s0 + int(np.argmax(pa[s0:s1]))
            if pa[j] >= 15 and pb[max(0, j - 2):j + 3].max() >= .4 * pa[j]:
                kept += 1
    return kept


def caption_evidence(frame, caption_frame, rects, ocr):
    """Is the neighbouring caption still visible here (faded, blurred, mid-transition)? -> (bool, why)"""
    x0, y0, x1, y1 = _union(rects)
    crop, ref = frame[y0:y1, x0:x1], caption_frame[y0:y1, x0:x1]
    if crop.size == 0:
        return False, "empty region"
    s = min(1.0, WORK_WIDTH / crop.shape[1])
    small = cv2.resize(crop, (max(8, round(crop.shape[1] * s)), max(8, round(crop.shape[0] * s)))) if s < 1 else crop
    det, _ = ocr(small, use_cls=False, use_rec=False)
    # A caption line is wide; a badge or prop inside the area is not.
    lines = [q for q in (np.asarray(p, np.float32) / s for p in det or [])
             if q[:, 0].max() - q[:, 0].min() >= .25 * (x1 - x0)]
    if lines:
        return True, f"caption-wide text marks in the caption area ({len(lines)})"
    # Compare only the ink the caption is made of. A few white pixels prove nothing for open text:
    # scene highlights reach that share (KOTU yellow frames read 0.04-0.07 white with no caption).
    w_b, y_b = _ink(crop)
    w_c, y_c = _ink(ref)
    if w_c >= .25:
        # White share alone is not a card: a white T-shirt behind the caption area reads the same
        # (BTR EP90 frames between two captions). The card's own straight edges must still be there.
        edges = _card_edges_kept(caption_frame, frame, _union(rects))
        if edges >= 2:
            return True, f"card edges still there ({edges} of 4)"
    elif y_c >= .01:
        if y_b >= .5 * y_c:
            return True, f"yellow text {y_b:.3f} of caption frame's {y_c:.3f}"
    return False, "caption area no longer shows the caption"


def confirm_holds(video, records, *, width, height):
    """Decode only the candidate frames; mask them only when the caption is still in their pixels."""
    mid = top_row(height)
    grow = max(2, round(min(width, height) * LOOSEN_FRAC))
    cand = [r for r in records if r.get("status") == "hold_candidate"]
    if not cand:
        return 0
    ocr = _engine()
    cap = cv2.VideoCapture(video)
    cache = {}

    def frame_at(i):
        if i not in cache:
            cap.set(cv2.CAP_PROP_POS_FRAMES, i)
            ok, fr = cap.read()
            cache[i] = fr if ok else None
            if len(cache) > 64:
                cache.pop(next(iter(cache)))
        return cache[i]
    held = 0
    for r in cand:
        src = [j for j in r.pop("hold_from") if j is not None]
        fr = frame_at(r["frame"])
        rects = [q for j in src for q in records[j]["rects"]]
        ok, why = (False, "frame did not decode") if fr is None else caption_evidence(fr, frame_at(src[0]), rects, ocr)
        if ok:
            r["rects"] = _grow(rects, grow, width, height, mid)
            r["status"], r["why"] = "held", f"{r['why']}: {why}"
            held += 1
        else:
            r["rects"] = []
            r["status"], r["why"] = "auto_blank", f"gap between captions: {why}"
    cap.release()
    return held


def _letters(gray, rect):
    """The line's strokes without the scene's slow light changes, for comparing two frames. -> array or None"""
    x0, y0, x1, y1 = rect
    ins = max(0, min(10, (y1 - y0) // 4, (x1 - x0) // 4))      # the rectangle's own padding is scene, not letters
    c = gray[y0 + ins:y1 - ins, x0 + ins:x1 - ins].astype(np.float32)
    if c.shape[0] < 6 or c.shape[1] < 12:
        return None
    c = c - cv2.GaussianBlur(c, (0, 0), 12)
    c -= c.mean()
    n = float(np.sqrt((c * c).sum()))
    return None if n < 1e-3 else c / n


def _covered(rect, rects):
    """Share of rect that the frame's rectangles already mask."""
    x0, y0, x1, y1 = rect
    m = np.zeros((y1 - y0, x1 - x0), np.uint8)
    for a0, b0, a1, b1 in rects:
        m[max(0, b0 - y0):max(0, b1 - y0), max(0, a0 - x0):max(0, a1 - x0)] = 1
    return float(m.mean()) if m.size else 1.0


def _open_end(rect, rects):
    """The left or right end of a mostly masked line that no rectangle covers (a last short word). -> rect or None"""
    x0, y0, x1, y1 = rect
    cols = np.zeros(x1 - x0, bool)
    for a0, b0, a1, b1 in rects:
        if min(b1, y1) - max(b0, y0) >= .6 * (y1 - y0):
            cols[max(0, a0 - x0):max(0, a1 - x0)] = True
    if not cols.any() or cols.all():
        return None
    left, right = int(np.argmax(cols)), int(np.argmax(cols[::-1]))
    if max(left, right) < CARRY_END * (y1 - y0):
        return None
    # A little into the masked part: _letters() trims its rectangle's edges, and the cut can run along a letter.
    return [x0, y0, min(x1, x0 + left + 10), y1] if left >= right else [max(x0, x1 - right - 10), y0, x1, y1]


def _same_line(near, here, q, rects):
    """Does this frame still show the line's letters where it has no mask?"""
    def match(rect):
        a, b = _letters(near, rect), _letters(here, rect)
        return a is not None and b is not None and float((a * b).sum()) >= CARRY_MATCH
    if not match(q):
        return False
    if _covered(q, rects) < CARRY_COVERED:
        return True
    end = _open_end(q, rects)
    if end is None or not match(end):
        return False
    # Letters, not only the same scenery: strokes about as strong as in the rest of the line.
    x0, y0, x1, y1 = q
    ink = np.abs(near[y0:y1, x0:x1].astype(np.float32) - cv2.GaussianBlur(near[y0:y1, x0:x1].astype(np.float32), (0, 0), 12))
    part = ink[:, end[0] - x0:end[2] - x0]
    return float(np.percentile(part, 97)) >= .6 * float(np.percentile(ink, 97))


def _open(q, rects):
    return _covered(q, rects) < CARRY_COVERED or _open_end(q, rects) is not None


def carry_lines(video, records, *, width, height):
    """Mask a caption line on every frame that shows it, not only where OCR read it. -> frames changed

    OCR can lose one line of a three / four line caption for a few frames. MiniMax cleans 49 frames
    together, sees the unmasked letters there and paints them back over the masked frames: "Although Phoebe
    said she" stayed on 7588-7604 because 7584-7587, 7600 and 7609-7615 had no mask on it (Odyssey EP13).
    A centred line masked on a frame at most HOLD_GAP away in the same shot is added when the same letters
    are still in this frame's pixels. The same goes for a line whose box stops before its last word: the "I"
    of "how will I" stayed on 7616-7620. A changed caption does not match, so its old box is not carried."""
    def lines(r):
        return [q for q in r.get("rects") or [] if abs((q[0] + q[2]) / 2 - width / 2) <= .1 * width]
    n = len(records)
    usable = [bool(r.get("rects")) and r.get("reason") == "text_lines" and r.get("status") != "review" for r in records]
    want = {}
    for i, r in enumerate(records):
        if not usable[i]:
            continue
        for d in range(1, HOLD_GAP + 1):
            for j in (i - d, i + d):
                if 0 <= j < n and usable[j] and records[j].get("shot") == r.get("shot"):
                    want.setdefault(i, []).extend((j, q) for q in lines(records[j]) if _open(q, r["rects"]))
    if not want:
        return 0
    need = set(want) | {j for v in want.values() for j, _ in v}
    cap = cv2.VideoCapture(video)
    gray, changed, todo, last = {}, 0, sorted(want), max(need)
    try:
        for f in range(last + 1):
            if not cap.grab():
                break
            if f in need:
                ok, fr = cap.retrieve()
                if ok:
                    gray[f] = cv2.cvtColor(fr, cv2.COLOR_BGR2GRAY)
            while todo and (f >= todo[0] + HOLD_GAP or f == last):
                i = todo.pop(0)
                r, added = records[i], []
                for j, q in want[i]:                            # nearest frame first
                    if i not in gray or j not in gray or not _open(q, r["rects"] + added):
                        continue
                    if _same_line(gray[j], gray[i], q, r["rects"] + added):
                        added.append(list(q))
                if added:
                    r["rects"] = [list(q) for q in r["rects"]] + added
                    r["carried"] = len(added)
                    changed += 1
                for k in [k for k in gray if k < i - HOLD_GAP]:
                    del gray[k]
    finally:
        cap.release()
    return changed


def cover_line_ends(records, *, width, height):
    """Widen every open-text line at both ends, so its last comma or full stop is inside. -> frames changed

    The detector's box often ends at the last letter. Its mark then stayed in the video: the full stop of
    "at all." and the comma of "members," (Odyssey EP13 642, 14961-14970). Both ends, for opening quotes and so
    the area stays centred on the text. Cards already hold their whole text and are left alone."""
    pad = max(6, round(min(height, width) * .01))
    n, changed = len(records), 0

    def style(i):
        for d in range(HOLD_GAP + 1):                        # a held frame has no style; its mask is a neighbour's
            for j in (i - d, i + d):
                if 0 <= j < n and records[j].get("style") and records[j].get("shot") == records[i].get("shot"):
                    return records[j]["style"]
        return None
    for i, r in enumerate(records):
        if not r.get("rects") or style(i) != "open_text":
            continue
        out = []
        for x0, y0, x1, y1 in r["rects"]:
            e = int(round(LINE_ENDS * max(0, y1 - y0 - 2 * pad)))
            out.append([max(0, x0 - e), y0, min(width, x1 + e), y1])
        r["rects"], changed = out, changed + 1
    return changed


def write_mask_video(records, path, *, width, height, fps):
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "gray",
           "-s", f"{width}x{height}", "-r", str(fps), "-i", "pipe:0", "-an", "-c:v", "ffv1", "-level", "3", str(path)]
    enc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    try:
        for r in records:
            m = np.zeros((height, width), np.uint8)
            for x0, y0, x1, y1 in r.get("rects") or []:
                m[y0:y1, x0:x1] = 255
            enc.stdin.write(m.tobytes())
    finally:
        enc.stdin.close()
    if enc.wait():
        raise RuntimeError("mask encoder failed")


def probe(video):
    info = json.loads(subprocess.check_output(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height,r_frame_rate,avg_frame_rate,nb_frames", "-show_entries", "format=duration",
         "-of", "json", video], text=True))
    st = info["streams"][0]
    num, den = (int(x) for x in st["r_frame_rate"].split("/"))
    anum, aden = (int(x) for x in (st.get("avg_frame_rate") or st["r_frame_rate"]).split("/"))
    return {"width": int(st["width"]), "height": int(st["height"]), "fps_num": num, "fps_den": den or 1,
            "fps": num / (den or 1), "cfr": num * (aden or 1) == anum * (den or 1),
            "nb_frames": int(st.get("nb_frames") or 0), "duration": float(info["format"].get("duration") or 0)}


def jumps_exact(video, spots=(60, 200, 450)):
    """Does a jump land on the frame it asked for? Every worker starts with one: when it does not, all masks are wrong."""
    def thumb(fr):
        return cv2.resize(cv2.cvtColor(fr, cv2.COLOR_BGR2GRAY), (64, 64)).astype(np.float32)
    cap, want = cv2.VideoCapture(video), {}
    for i in range(max(spots) + 1):
        ok, fr = cap.read()
        if not ok:
            break
        if i in spots:
            want[i] = thumb(fr)
    cap.release()
    for i, t in want.items():
        cap = cv2.VideoCapture(video)
        cap.set(cv2.CAP_PROP_POS_FRAMES, i)
        ok, fr = cap.read()
        cap.release()
        if not ok or float(np.abs(thumb(fr) - t).mean()) > 1.0:
            return False
    return True


MAX_UNREAD = 0.01         # more unreadable frames than this is a broken read, not a question for a person


def build(video, out_dir, *, workers=None, frames=None, log=print):
    os.makedirs(out_dir, exist_ok=True)
    pr = probe(video)
    if not pr["cfr"]:
        raise SystemExit("variable frame rate source: exact frame timing is not known; convert to CFR first")
    n = frames or pr["nb_frames"]
    if n < 1:
        raise SystemExit("source has no frames")
    if not jumps_exact(video):
        raise SystemExit("the frame clock of this video is broken: jumping to a frame gives another one. Export it again")
    workers = max(1, int(workers or max(1, (os.cpu_count() or 2) // 2)))
    step = math.ceil(n / workers)
    jobs = [(video, a, min(n, a + step)) for a in range(0, n, step)]
    t0 = time.time()
    with ProcessPoolExecutor(max_workers=len(jobs)) as pool:
        parts = list(pool.map(analyse_range, jobs))
    records = [r for part in parts for r in part]
    unread = sum(r.get("decode") == "failed" for r in records)
    if unread > MAX_UNREAD * len(records):
        raise SystemExit(f"{unread} of {len(records)} frames of the source could not be read")
    for r in records:
        r["t"] = round(r["frame"] / pr["fps"], 4)
    strip = strip_fill(records, width=pr["width"], height=pr["height"])
    if not strip:
        card_fill(records, width=pr["width"], height=pr["height"])
    dim = dim_fill(records, width=pr["width"], height=pr["height"])
    classify(records, width=pr["width"], height=pr["height"])
    confirm_holds(video, records, width=pr["width"], height=pr["height"])
    carried = carry_lines(video, records, width=pr["width"], height=pr["height"])
    cover_line_ends(records, width=pr["width"], height=pr["height"])
    mask_path = os.path.join(out_dir, "mask.mkv")
    write_mask_video(records, mask_path, width=pr["width"], height=pr["height"], fps=f"{pr['fps_num']}/{pr['fps_den']}")
    counts = Counter(r["status"] for r in records)
    summary = {"frames": len(records), "statuses": dict(counts), "seconds": round(time.time() - t0, 1),
               "workers": len(jobs), "needs_review": counts.get("review", 0), "carried_frames": carried,
               "see_through_box_frames": dim, "fixed_strip_frames": strip}
    doc = {"version": VERSION, "source": os.path.basename(video), "probe": pr, "summary": summary,
           "settings": {"top_limit": TOP_LIMIT, "work_width": WORK_WIDTH, "det_side": DET_SIDE, "confident": CONFIDENT, "hold_gap": HOLD_GAP,
                        "hold_edge": HOLD_EDGE, "loosen_frac": LOOSEN_FRAC, "cut_diff": CUT_DIFF},
           "timestamps": "frame_index / fps, constant frame rate verified with ffprobe",
           "records": records}
    with open(os.path.join(out_dir, "masks.json"), "w") as f:
        json.dump(doc, f)
    log(f"MASKS frames={len(records)} {dict(counts)} in {summary['seconds']} s with {len(jobs)} workers")
    return doc


def review_sheet(video, doc, out, *, statuses=("review", "held", "loosened"), limit=40):
    """JPEG of frames a person should look at, mask drawn in red. -> frames drawn"""
    recs = [r for r in doc["records"] if r.get("status") in statuses]
    if not recs:
        return 0
    if len(recs) > limit:                                    # frames that wait for a person first, then the others
        ask = [r for r in recs if r["status"] == "review"]
        rest = [r for r in recs if r["status"] != "review"]
        few = lambda v, k: v if len(v) <= k else [v[int(j * len(v) / k)] for j in range(k)]
        ask = few(ask, limit)
        recs = sorted(ask + few(rest, limit - len(ask)), key=lambda r: r["frame"])
    cap = cv2.VideoCapture(video)
    tiles = []
    for r in recs:
        cap.set(cv2.CAP_PROP_POS_FRAMES, r["frame"])
        ok, fr = cap.read()
        if not ok:
            continue
        h, w = fr.shape[:2]
        t0 = top_row(h)
        half = fr[t0:].copy()
        over = half.copy()
        for x0, y0, x1, y1 in r.get("rects") or []:
            cv2.rectangle(over, (x0, y0 - t0), (x1, y1 - t0), (0, 0, 255), -1)
        half = cv2.addWeighted(half, .6, over, .4, 0)
        t = cv2.resize(half, (360, 240))
        t = cv2.copyMakeBorder(t, 20, 0, 0, 0, cv2.BORDER_CONSTANT, value=(25, 25, 25))
        cv2.putText(t, f"{r['frame']} {r['status']} {r.get('why', '')[:30]}", (3, 14), cv2.FONT_HERSHEY_SIMPLEX, .36, (255, 255, 255), 1)
        tiles.append(t)
    cap.release()
    if not tiles:
        return 0
    while len(tiles) % 4:
        tiles.append(np.zeros_like(tiles[0]))
    cv2.imwrite(out, np.vstack([np.hstack(tiles[k:k + 4]) for k in range(0, len(tiles), 4)]), [cv2.IMWRITE_JPEG_QUALITY, 85])
    return len(tiles)


def apply_overrides(doc, overrides):
    """A person's decisions on frame ranges: {"ranges": [{"start","end","decision": caption|blank}]}.

    caption keeps the frame's mask, or takes the nearest masked frame of the same shot if it has none.
    blank clears the mask. Every decided frame is marked reviewed_*; nothing else changes."""
    recs = doc["records"]
    n = len(recs)
    for rg in overrides.get("ranges") or []:
        a, b = max(0, int(rg["start"])), min(n - 1, int(rg["end"]))
        decision = rg.get("decision")
        if decision not in ("caption", "blank"):
            raise ValueError(f"unknown decision {decision!r}")
        for i in range(a, b + 1):
            r = recs[i]
            if decision == "blank":
                r["rects"] = []
            elif not r.get("rects"):
                near = next((recs[j] for d in range(1, 13) for j in (i - d, i + d)
                             if 0 <= j < n and recs[j]["shot"] == r["shot"] and recs[j].get("rects")), None)
                r["rects"] = list(near["rects"]) if near else []
            r["status"] = f"reviewed_{decision}"
            r["why"] = f"{rg.get('by') or 'reviewer'}: {decision}"
    counts = Counter(r["status"] for r in recs)
    doc["summary"]["statuses"] = dict(counts)
    doc["summary"]["needs_review"] = counts.get("review", 0)
    return doc


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("video")
    ap.add_argument("out_dir")
    ap.add_argument("--workers", type=int)
    ap.add_argument("--frames", type=int, help="only the first N frames (a test, not an episode)")
    ap.add_argument("--sheet", help="also write a JPEG of frames to look at")
    ap.add_argument("--rebuild-from", help="masks.json to rebuild from, without OCR")
    ap.add_argument("--overrides", help="reviewer decisions to apply with --rebuild-from")
    a = ap.parse_args()
    if a.rebuild_from:
        with open(a.rebuild_from) as f:
            doc = json.load(f)
        if a.overrides:
            with open(a.overrides) as f:
                apply_overrides(doc, json.load(f))
        pr = doc["probe"]
        os.makedirs(a.out_dir, exist_ok=True)
        write_mask_video(doc["records"], os.path.join(a.out_dir, "mask.mkv"), width=pr["width"], height=pr["height"],
                         fps=f"{pr['fps_num']}/{pr['fps_den']}")
        with open(os.path.join(a.out_dir, "masks.json"), "w") as f:
            json.dump(doc, f)
        print(f"MASKS rebuilt {doc['summary']['statuses']}")
    else:
        doc = build(a.video, a.out_dir, workers=a.workers, frames=a.frames)
    if a.sheet:
        review_sheet(a.video, doc, a.sheet)
    sys.exit(2 if doc["summary"]["needs_review"] else 0)


if __name__ == "__main__":
    main()
