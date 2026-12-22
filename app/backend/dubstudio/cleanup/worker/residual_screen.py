"""Screen every cleaned frame for subtitle left behind, before the cleaned video is used.

For each decoded frame of the cleaned video:
  text_left       a text line still detected inside that frame's cleaned area
  missed_caption  a caption-shaped line (centred, wide) in the episode's caption band on a frame
                  that had no mask
  card_left       a large bright card inside the cleaned area (skill residual_qc card check)
Flags are candidates for a person to compare with the source; no detector proves a frame clean.
This uses RapidOCR detection with a full-frame-width view of the frame below TOP_LIMIT, a different view from
the mask pass, but the same OCR family: it is not an independent model.

Writes residual.json and, with --sheet, a JPEG of flagged frames (source | cleaned).
Standalone (numpy, opencv, rapidocr_onnxruntime), runs in the pod's mask venv.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import time
from concurrent.futures import ProcessPoolExecutor

import cv2
import numpy as np

TOP_LIMIT = 0.25          # same limit as subtitle_mask.py: nothing above this share of the frame height is read
WORK_WIDTH = 960
TEXT_MAX_H = 0.08         # a subtitle line is at most this share of the frame height (~86 px at 1080)
TEXT_MIN_ASPECT = 1.5     # and at least this many times wider than tall
TEXT_MIN_SHARE = 0.12     # leftover text spans at least this share of the cleaned area's width (a word);
                          # badges, car grilles and box details inside a card area are smaller
BORDER_BAND = 30          # card borders are searched this many px in from each side of the mask area
CARD_BORDERS = 3          # borders kept that mark a card painted back; a scene edge (a belt) can line up
                          # with one or two borders of a translucent card
INK_KEPT = 0.6            # share of the source's caption-ink pixels unchanged in the box that marks text left;
                          # cleaned captions keep 0-0.41 (bright cloth behind white text), uncleaned keep ~1
BORDER_MIN = 15.0         # mean grey step along a row / column that counts as a card border in the source
BORDER_KEPT = 0.25        # share of that step still in the cleaned frame that counts as the border kept
_ocr = None


def _engine():
    global _ocr
    if _ocr is None:
        from rapidocr_onnxruntime import RapidOCR
        _ocr = RapidOCR(intra_op_num_threads=1, inter_op_num_threads=1,
                        det_limit_side_len=960, det_limit_type="max")
    return _ocr


def _overlap(a, b):
    return min(a[2], b[2]) > max(a[0], b[0]) and min(a[3], b[3]) > max(a[1], b[1])


def _text_shaped(box, height):
    """A subtitle line: no taller than a caption line, wider than tall. Legs, edges and props are not."""
    bw, bh = box[2] - box[0], box[3] - box[1]
    return bh <= TEXT_MAX_H * height and bw >= TEXT_MIN_ASPECT * bh


def ink_kept(src, cleaned, box):
    """Share of the source's caption-ink pixels (white or yellow) in the box that the cleaned frame kept.

    None when the source has no caption ink there: the mark is scene detail (teeth, jewellery), not a
    caption that survived."""
    x0, y0, x1, y1 = (max(0, v) for v in box)
    a, b = src[y0:y1, x0:x1], cleaned[y0:y1, x0:x1]
    if a.size == 0:
        return None
    hue, sat, val = cv2.split(cv2.cvtColor(a, cv2.COLOR_BGR2HSV))
    ink = ((val > 200) & (sat < 60)) | ((hue >= 18) & (hue <= 40) & (sat >= 130) & (val >= 160))
    if ink.sum() < 20:
        return None
    same = cv2.absdiff(a, b).max(axis=2) < 30
    return round(float((same & ink).sum() / ink.sum()), 2)


def _border_profiles(gray, rect, width, height):
    x0, y0, x1, y1 = rect
    x0, y0 = max(1, x0 - 8), max(1, y0 - 8)
    x1, y1 = min(width - 1, x1 + 8), min(height - 1, y1 + 8)
    if x1 - x0 < 8 or y1 - y0 < 8:
        return None
    dy = np.abs(gray[y0:y1 + 1, x0:x1] - gray[y0 - 1:y1, x0:x1]).mean(axis=1)
    dx = np.abs(gray[y0:y1, x0:x1 + 1] - gray[y0:y1, x0 - 1:x1]).mean(axis=0)
    return dy, dx


def card_borders_kept(src_gray, cln_gray, rects, width, height):
    """How many of the source card's four borders still stand in the cleaned frame.

    A card painted back (MiniMax continuing card corners left outside the mask) keeps the card's
    straight borders; a cleaned frame does not. Each border is the strongest edge row / column in
    band along that side of the mask area of the source (the card sits one pad inside the mask, and
    a search over the whole half finds letter strokes instead). -> (count kept, [ratio or None per border])
    """
    rect = [min(r[0] for r in rects), min(r[1] for r in rects), max(r[2] for r in rects), max(r[3] for r in rects)]
    s = _border_profiles(src_gray, rect, width, height)
    c = _border_profiles(cln_gray, rect, width, height)
    if s is None or c is None:
        return 0, []
    ratios = []
    for sp, cp in ((s[0], c[0]), (s[1], c[1])):
        edge = min(BORDER_BAND, len(sp) // 2)
        for a, b in ((0, edge), (len(sp) - edge, len(sp))):
            j = a + int(np.argmax(sp[a:b]))
            if sp[j] < BORDER_MIN:
                ratios.append(None)
                continue
            ratios.append(round(float(cp[max(0, j - 2):j + 3].max() / sp[j]), 2))
    kept = [r for r in ratios if r is not None]
    return sum(r >= BORDER_KEPT for r in kept), ratios


def screen_range(job):
    cleaned, source, start, end, rects_by_frame, text_by_frame, band, width, height = job
    ocr = _engine()
    mid = int(math.ceil(height * TOP_LIMIT))
    cap = cv2.VideoCapture(cleaned)
    cap.set(cv2.CAP_PROP_POS_FRAMES, start)
    scap = None
    if source:
        scap = cv2.VideoCapture(source)
        scap.set(cv2.CAP_PROP_POS_FRAMES, start)
    flags = []
    checked = 0
    for i in range(start, end):
        ok, frame = cap.read()
        src = scap.read()[1] if scap is not None else None
        if not ok:
            flags.append({"frame": i, "reason": "decode_failed"})
            continue
        checked += 1
        rects = rects_by_frame[i]
        area = [[x0 - 10, y0 - 10, x1 + 10, y1 + 10] for x0, y0, x1, y1 in rects]
        half = frame[mid:]
        s = min(1.0, WORK_WIDTH / width)
        small = cv2.resize(half, (round(width * s), round(half.shape[0] * s)), interpolation=cv2.INTER_AREA) if s < 1 else half
        det, _ = ocr(small, use_cls=False, use_rec=False)
        hits = []
        for p in det or []:
            q = np.asarray(p, np.float32) / s
            q[:, 1] += mid
            box = [int(q[:, 0].min()), int(q[:, 1].min()), int(q[:, 0].max()), int(q[:, 1].max())]
            bw = box[2] - box[0]
            if not _text_shaped(box, height):
                continue
            inside = [a for a in area if _overlap(box, a)]
            # Leftover subtitle lies on the caption's own text box. Handwriting on a paper just above
            # the card touches the 10 px halo but not the text (HIH EP1 3113-3202). A caption line the
            # mask missed still counts: the text box is the mask's, the line is where the text was.
            tb = text_by_frame[i]
            if tb and not _overlap(box, tb):
                inside = []
            if inside and bw >= TEXT_MIN_SHARE * max(a[2] - a[0] for a in inside):
                kept = None if src is None else ink_kept(src, frame, box)
                if src is None or (kept is not None and kept >= INK_KEPT):
                    hits.append({"reason": "text_left", "box": box, "ink_kept": kept})
            elif inside:
                continue
            elif not rects and band and _overlap(box, band) and bw >= .12 * width \
                    and .22 * width <= (box[0] + box[2]) / 2 <= .78 * width:
                hits.append({"reason": "missed_caption", "box": box})
        if rects and src is not None:
            kept, ratios = card_borders_kept(cv2.cvtColor(src, cv2.COLOR_BGR2GRAY).astype(np.float32),
                                             cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY).astype(np.float32),
                                             rects, width, height)
            if kept >= CARD_BORDERS:
                hits.append({"reason": "card_left", "box": [min(r[0] for r in rects), min(r[1] for r in rects),
                                                           max(r[2] for r in rects), max(r[3] for r in rects)],
                             "borders": ratios})
        if hits:
            flags.append({"frame": i, "reason": hits[0]["reason"], "hits": hits})
    cap.release()
    if scap is not None:
        scap.release()
    return checked, flags


def caption_band(records, height):
    ys = [(y0, y1) for r in records for (_, y0, _, y1) in r.get("rects") or []]
    if not ys:
        return None
    y0 = min(a for a, _ in ys) - int(.05 * height)
    y1 = max(b for _, b in ys) + int(.05 * height)
    return [0, max(int(math.ceil(height * TOP_LIMIT)), y0), 10 ** 6, min(height, y1)]


def contact_sheet(source, cleaned, flags, out, limit=40):
    if not flags:
        return 0
    pick = flags if len(flags) <= limit else [flags[int(k * len(flags) / limit)] for k in range(limit)]
    cs, cc = cv2.VideoCapture(source), cv2.VideoCapture(cleaned)
    tiles = []
    for f in pick:
        row = []
        for cap in (cs, cc):
            cap.set(cv2.CAP_PROP_POS_FRAMES, f["frame"])
            ok, fr = cap.read()
            if not ok:
                fr = np.zeros((360, 360, 3), np.uint8)
            h = fr.shape[0]
            t0 = int(math.ceil(h * TOP_LIMIT))
            half = fr[t0:].copy()
            for hit in f.get("hits") or []:
                x0, y0, x1, y1 = hit["box"]
                cv2.rectangle(half, (x0, y0 - t0), (x1, y1 - t0), (0, 0, 255), max(2, fr.shape[1] // 400))
            row.append(cv2.resize(half, (300, 150)))
        t = np.hstack(row)
        t = cv2.copyMakeBorder(t, 20, 0, 0, 0, cv2.BORDER_CONSTANT, value=(25, 25, 25))
        cv2.putText(t, f"{f['frame']} {f['reason']}  source | cleaned", (3, 14), cv2.FONT_HERSHEY_SIMPLEX, .4, (255, 255, 255), 1)
        tiles.append(t)
    cs.release()
    cc.release()
    while len(tiles) % 3:
        tiles.append(np.zeros_like(tiles[0]))
    cv2.imwrite(out, np.vstack([np.hstack(tiles[k:k + 3]) for k in range(0, len(tiles), 3)]), [cv2.IMWRITE_JPEG_QUALITY, 85])
    return len(pick)


def screen(cleaned, masks_json, out, *, workers=None, source=None, sheet=None, log=print):
    doc = json.load(open(masks_json))
    pr = doc["probe"]
    width, height = pr["width"], pr["height"]
    records = doc["records"]
    n = len(records)
    cap = cv2.VideoCapture(cleaned)
    got = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    cap.release()
    if got != n:
        raise SystemExit(f"cleaned video has {got} frames, masks have {n}")
    rects = [r.get("rects") or [] for r in records]
    band = caption_band(records, height)
    workers = max(1, int(workers or max(1, (os.cpu_count() or 2) - 1)))
    step = math.ceil(n / workers)
    t0 = time.time()
    texts = [r.get("text_box") for r in records]
    jobs = [(cleaned, source, a, min(n, a + step), rects, texts, band, width, height) for a in range(0, n, step)]
    with ProcessPoolExecutor(max_workers=len(jobs)) as pool:
        parts = list(pool.map(screen_range, jobs))
    checked = sum(c for c, _ in parts)
    flags = sorted((f for _, fl in parts for f in fl), key=lambda f: f["frame"])
    reasons = {}
    for f in flags:
        reasons[f["reason"]] = reasons.get(f["reason"], 0) + 1
    report = {"status": "screened", "frames": n, "checked": checked, "complete": checked == n,
              "flags": flags, "by_reason": reasons, "seconds": round(time.time() - t0, 1),
              "caption_band": band,
              "limitation": "RapidOCR detection and a bright-card check; candidates need comparison with the "
                            "source. It cannot prove a frame is clean."}
    if sheet and source:
        report["sheet_frames"] = contact_sheet(source, cleaned, flags, sheet)
    with open(out, "w") as f:
        json.dump(report, f)
    log(f"RESIDUAL checked={checked}/{n} flags={len(flags)} {reasons} in {report['seconds']} s")
    return report


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--cleaned", required=True)
    ap.add_argument("--masks-json", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--source")
    ap.add_argument("--sheet")
    ap.add_argument("--workers", type=int)
    a = ap.parse_args()
    screen(a.cleaned, a.masks_json, a.out, workers=a.workers, source=a.source, sheet=a.sheet)


if __name__ == "__main__":
    main()
