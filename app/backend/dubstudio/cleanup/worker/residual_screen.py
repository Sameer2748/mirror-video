"""Screen every cleaned frame for subtitle left behind, before the cleaned video is used.

For each decoded frame of the cleaned video:
  text_left       a text line still detected inside that frame's cleaned area
  missed_caption  a caption-shaped line (centred, wide) in the episode's caption band on a frame
                  that had no mask
  card_left       a large bright card inside the cleaned area (skill residual_qc card check)
Flags are candidates for a person to compare with the source; no detector proves a frame clean.
This uses RapidOCR detection with a full-frame-width view of the bottom half, a different view from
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

WORK_WIDTH = 960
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


def screen_range(job):
    cleaned, start, end, rects_by_frame, band, width, height = job
    ocr = _engine()
    mid = (height + 1) // 2
    cap = cv2.VideoCapture(cleaned)
    cap.set(cv2.CAP_PROP_POS_FRAMES, start)
    flags = []
    checked = 0
    for i in range(start, end):
        ok, frame = cap.read()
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
            if any(_overlap(box, a) for a in area):
                hits.append({"reason": "text_left", "box": box})
            elif not rects and band and _overlap(box, band) and bw >= .12 * width \
                    and .22 * width <= (box[0] + box[2]) / 2 <= .78 * width:
                hits.append({"reason": "missed_caption", "box": box})
        if area:
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            bright = (gray[mid:] > 242).astype(np.uint8) * 255
            cnts, _ = cv2.findContours(bright, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            for c in cnts:
                x, y, cw, ch = cv2.boundingRect(c)
                box = [x, y + mid, x + cw, y + mid + ch]
                if cw >= width * .20 and ch >= height * .025 and cv2.contourArea(c) >= width * height * .002 \
                        and any(_overlap(box, a) for a in area):
                    hits.append({"reason": "card_left", "box": box})
        if hits:
            flags.append({"frame": i, "reason": hits[0]["reason"], "hits": hits})
    cap.release()
    return checked, flags


def caption_band(records, height):
    ys = [(y0, y1) for r in records for (_, y0, _, y1) in r.get("rects") or []]
    if not ys:
        return None
    y0 = min(a for a, _ in ys) - int(.05 * height)
    y1 = max(b for _, b in ys) + int(.05 * height)
    return [0, max((height + 1) // 2, y0), 10 ** 6, min(height, y1)]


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
            half = fr[h // 2:].copy()
            for hit in f.get("hits") or []:
                x0, y0, x1, y1 = hit["box"]
                cv2.rectangle(half, (x0, y0 - h // 2), (x1, y1 - h // 2), (0, 0, 255), max(2, fr.shape[1] // 400))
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
    jobs = [(cleaned, a, min(n, a + step), rects, band, width, height) for a in range(0, n, step)]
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
