"""Geometry from the final mask MiniMax actually composited (skill export_geometry.py).

Checks that source, cleaned video and final mask agree on size, frame rate and frame count, then
indexes one box per frame with its shot start. A blank final mask is recorded as such; it is not
proof that the frame had no subtitle. Shot starts come from subtitle_mask.py's masks.json.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
from fractions import Fraction

import cv2
import numpy as np


def _probe(path):
    st = json.loads(subprocess.check_output(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets", "-show_entries",
         "stream=width,height,r_frame_rate,avg_frame_rate,nb_read_packets", "-of", "json", path], text=True))["streams"][0]
    if st["r_frame_rate"] != st["avg_frame_rate"]:
        raise ValueError(f"{os.path.basename(path)}: variable frame rate")
    return {"width": int(st["width"]), "height": int(st["height"]), "rate": st["r_frame_rate"],
            "frames": int(st.get("nb_read_packets") or 0)}


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(4 << 20), b""):
            h.update(b)
    return h.hexdigest()


def export(source, cleaned, final_mask, masks_json, out, *, source_id, cleaned_id):
    src, cln, msk = _probe(source), _probe(cleaned), _probe(final_mask)
    for name, x in (("cleaned", cln), ("final mask", msk)):
        for k in ("width", "height", "rate", "frames"):
            if x[k] != src[k]:
                raise ValueError(f"{name} {k} {x[k]} does not match the source {src[k]}")
    n = src["frames"]
    recs = json.load(open(masks_json))["records"]
    if len(recs) != n:
        raise ValueError(f"masks.json has {len(recs)} frames, the source has {n}")
    rate = Fraction(src["rate"])
    cap = cv2.VideoCapture(final_mask)
    rows = []
    for i in range(n):
        ok, img = cap.read()
        if not ok:
            raise ValueError(f"final mask did not decode at frame {i}")
        g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
        ys, xs = np.nonzero(g > 127)
        box = [int(xs.min()), int(ys.min()), int(xs.max() + 1), int(ys.max() + 1)] if len(xs) else None
        rows.append({"frame": i, "source_time_s": float(i / rate), "shot_start_frame": int(recs[i].get("shot") or 0),
                     "box_xyxy_px": box, "status": "final_mask_index" if box else "verified_blank_mask",
                     "mask_status": recs[i].get("status")})
    cap.release()
    doc = {"schema_version": "1.0", "source_video_id": source_id, "cleaned_video_id": cleaned_id,
           "width": src["width"], "height": src["height"], "fps_num": rate.numerator, "fps_den": rate.denominator,
           "frame_count": n, "box_format": "xyxy, top-left origin, x1/y1 exclusive",
           "provenance": "final composited support written by minimax_clean.py; a mask does not prove the clean is correct",
           "margin_px": max(6, round(min(src["width"], src["height"]) * .01)),      # subtitle_mask.py's pad around the subtitle
           "source_sha256": sha256(source), "cleaned_sha256": sha256(cleaned), "mask_sha256": sha256(final_mask),
           "frames": rows}
    tmp = out + ".partial"
    with open(tmp, "w") as f:
        json.dump(doc, f, separators=(",", ":"))
    os.replace(tmp, out)
    print(f"GEOMETRY indexed {n} frames, {sum(1 for r in rows if r['box_xyxy_px'])} with a cleaned area")
    return doc


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    for k in ("--source", "--cleaned", "--final-mask", "--masks-json", "--out", "--source-id", "--cleaned-id"):
        ap.add_argument(k, required=True)
    a = ap.parse_args()
    export(a.source, a.cleaned, a.final_mask, a.masks_json, a.out, source_id=a.source_id, cleaned_id=a.cleaned_id)


if __name__ == "__main__":
    main()
