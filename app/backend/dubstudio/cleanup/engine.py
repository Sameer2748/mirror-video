"""Run one cleanup episode: probe, mask, MiniMax or local inpaint, QC, geometry, R2."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from . import gpu_pod
from .geometry import geometry_from_boxes, sha256_file
from .residual import screen_frames, write_qc


def probe_video(path):
    info = json.loads(subprocess.check_output(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height,r_frame_rate,nb_frames,avg_frame_rate",
         "-show_entries", "format=duration", "-of", "json", str(path)],
        text=True,
    ))
    st = (info.get("streams") or [{}])[0]
    fmt = info.get("format") or {}
    rate = st.get("r_frame_rate") or st.get("avg_frame_rate") or "25/1"
    num, den = [int(x) for x in rate.split("/")[:2]] if "/" in rate else (int(float(rate)), 1)
    return {
        "width": int(st.get("width") or 0),
        "height": int(st.get("height") or 0),
        "fps_num": num,
        "fps_den": den or 1,
        "duration": float(fmt.get("duration") or 0),
        "nb_frames": int(st.get("nb_frames") or 0),
    }


def detect_masks(video, work: Path):
    """Starting-point card detector: bright lower-third rectangle. Review still required."""
    import cv2
    import numpy as np
    cap = cv2.VideoCapture(str(video))
    fps = cap.get(cv2.CAP_PROP_FPS) or 25
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    boxes, shots = [], []
    shot = 0
    prev = None
    i = 0
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        y0 = int(h * 0.62)
        band = gray[y0:, int(w * 0.08):int(w * 0.92)]
        mask = (band > 190).astype("uint8") * 255
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (11, 5)))
        cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        box = None
        if cnts:
            c = max(cnts, key=cv2.contourArea)
            x, y, bw, bh = cv2.boundingRect(c)
            if bw > w * 0.18 and bh > 12:
                box = [x + int(w * 0.08), y0 + y, x + int(w * 0.08) + bw, y0 + y + bh]
        if prev is not None:
            diff = cv2.absdiff(gray, prev).mean()
            if diff > 18:
                shot = i
        prev = gray
        boxes.append(box)
        shots.append(shot)
        i += 1
    cap.release()
    return boxes, shots, w, h, fps


def local_inpaint(video, boxes, out: Path):
    """OpenCV TELEA stand-in when no MiniMax GPU is attached. Not claimed as MiniMax."""
    import cv2
    import numpy as np
    cap = cv2.VideoCapture(str(video))
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    fps = cap.get(cv2.CAP_PROP_FPS) or 25
    tmp = out.with_suffix(".partial.mp4")
    four = cv2.VideoWriter_fourcc(*"mp4v")
    wr = cv2.VideoWriter(str(tmp), four, fps, (w, h))
    i = 0
    hits = 0
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        box = boxes[i] if i < len(boxes) else None
        if box:
            x1, y1, x2, y2 = box
            m = np.zeros(frame.shape[:2], np.uint8)
            m[y1:y2, x1:x2] = 255
            frame = cv2.inpaint(frame, m, 3, cv2.INPAINT_TELEA)
            hits += 1
        wr.write(frame)
        i += 1
    cap.release()
    wr.release()
    # remux with source audio, preserve timing
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", str(tmp), "-i", str(video),
         "-map", "0:v:0", "-map", "1:a:0?", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
         "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart", str(out)],
        check=True,
    )
    tmp.unlink(missing_ok=True)
    return hits, i


def write_binary_mask(boxes, w, h, fps, path: Path):
    import cv2
    import numpy as np
    path.parent.mkdir(parents=True, exist_ok=True)
    wr = cv2.VideoWriter(str(path.with_suffix(".mp4")), cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h), False)
    for box in boxes:
        m = np.zeros((h, w), np.uint8)
        if box:
            x1, y1, x2, y2 = box
            m[y1:y2, x1:x2] = 255
        wr.write(m)
    wr.release()
    return path.with_suffix(".mp4")


def run_episode(video: Path, work: Path, *, source_id, cleaned_id, srt_path=None,
                use_gpu=None, allow_local=False, max_seconds=0, job_id=None,
                caption_style="auto"):
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    video = Path(video)
    want_gpu = gpu_pod.attached() if use_gpu is None else bool(use_gpu)
    if not want_gpu and not allow_local:
        raise RuntimeError(
            "will not clean this video on the Mac. Start a subtitle-platform-* L40S "
            "(Cleanup → Ensure GPU) and press Start cleanup again"
        )
    probe = probe_video(video)
    if want_gpu:
        from . import gpu_run
        stats = gpu_run.motion_on_pod(
            video, work, job_id or f"{source_id}-job",
            srt_path=srt_path, max_seconds=max_seconds, caption_style=caption_style,
        )
        cleaned = Path(stats["cleaned"])
        boxes_path = Path(stats["boxes"]) if stats.get("boxes") else None
        if boxes_path and boxes_path.is_file():
            rows = json.loads(boxes_path.read_text(encoding="utf-8"))
            boxes = [r.get("box") for r in rows]
            shots = [int(r.get("shot") or 0) for r in rows]
            w, h, fps = probe["width"], probe["height"], probe["fps_num"] / max(probe["fps_den"], 1)
            n = len(boxes)
            hits = stats.get("hits") or sum(1 for b in boxes if b)
        else:
            boxes, shots, w, h, fps = detect_masks(cleaned, work)
            hits, n = stats.get("hits") or 0, len(boxes)
        engine_name = "minimax"
        extra = stats
    else:
        boxes, shots, w, h, fps = detect_masks(video, work)
        cleaned = work / "cleaned.mp4"
        hits, n = local_inpaint(video, boxes, cleaned)
        engine_name = "local"
        extra = {}
    qc = screen_frames(cleaned, max_frames=min(n, 80) if extra.get("engine") == "minimax" else None)
    write_qc(work / "qc.json", qc)
    geo = geometry_from_boxes(
        boxes, source_id=source_id, cleaned_id=cleaned_id, width=w, height=h,
        fps_num=round(fps) if abs(fps - round(fps)) < 0.01 else int(probe["fps_num"]),
        fps_den=1 if abs(fps - round(fps)) < 0.01 else int(probe["fps_den"]),
        shots=shots, source_sha256=sha256_file(video), cleaned_sha256=sha256_file(cleaned),
    )
    (work / "geometry.json").write_text(json.dumps(geo), encoding="utf-8")
    reviews = [{"frame": f["frame"], "t": f["t"], "reason": "possible residual source subtitle"} for f in qc["flags"]]
    return {
        "cleaned": str(cleaned),
        "geometry": str(work / "geometry.json"),
        "qc": str(work / "qc.json"),
        "engine": engine_name,
        "hits": hits,
        "frames": n,
        "frames_checked": qc["checked"],
        "flags": len(qc["flags"]),
        "reviews": reviews,
        "probe": probe,
        "complete": qc["complete"] and n > 0,
        "pod": extra.get("pod"),
        "windows": extra.get("windows"),
        "caption_style": extra.get("caption_style") or caption_style,
        "caption_style_requested": extra.get("caption_style_requested") or caption_style,
    }
