"""Run Codex MiniMax (native crop) on an attached subtitle-platform pod. The Mac only copies files."""
from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

from . import gpu_pod

WORKER = Path(__file__).resolve().parent / "worker" / "motion_worker.py"
MASKER = Path(__file__).resolve().parent / "worker" / "build_caption_mask.py"
# leftover 720² worker — do not send this to the pod for native cleanup
INFER = WORKER


def job_slug(job_id: str) -> str:
    """Remote folder name: no spaces, so mkdir/scp never see flags like -ep127."""
    s = re.sub(r"[^a-zA-Z0-9._-]+", "-", str(job_id or "job")).strip("-._").lower()
    return s or "job"


def covering_crop(boxes, width, height, *, context=24):
    """Union of native mask boxes plus modest context. Crop stays inside the frame."""
    xs, ys = [], []
    for b in boxes:
        if not b or len(b) < 4:
            continue
        x0, y0, x1, y1 = [int(v) for v in b[:4]]
        xs.extend([x0, x1])
        ys.extend([y0, y1])
    if not xs:
        raise RuntimeError("mask has no caption boxes")
    x0 = max(0, min(xs) - context)
    y0 = max(0, min(ys) - context)
    x1 = min(int(width), max(xs) + context)
    y1 = min(int(height), max(ys) + context)
    # Caption cards in the lower band: keep unmasked context through the bottom of the
    # frame (Codex native crop on 1080² was 0 568 1080 512, not a tight box).
    if y0 >= int(height) * 0.4:
        y1 = int(height)
        if int(height) >= 512:
            y0 = min(y0, int(height) - 512)
    if x0 <= context and x1 >= int(width) - context:
        x0, x1 = 0, int(width)
    w, h = x1 - x0, y1 - y0
    if w < 1 or h < 1:
        raise RuntimeError("empty crop")
    return [x0, y0, w, h]


def _clip(src: Path, dest: Path, max_seconds: float):
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not max_seconds:
        return src
    subprocess.check_call([
        "ffmpeg", "-y", "-v", "error", "-i", str(src),
        "-t", str(float(max_seconds)), "-c:v", "libx264", "-preset", "fast", "-crf", "15",
        "-c:a", "copy", "-movflags", "+faststart", str(dest),
    ])
    return dest


def _build_mask(src: Path, work: Path, *, height: int, caption_style: str = "auto"):
    from .worker.build_caption_mask import resolve_caption_style
    style, report = resolve_caption_style(src, caption_style)
    (work / "caption_style.json").write_text(json.dumps(report), encoding="utf-8")
    mask = work / "mask.mkv"
    meta = work / "mask_meta.json"
    y_band = max(0, int(height * 0.52))
    subprocess.check_call([
        sys.executable, "-u", "-m", "dubstudio.cleanup.worker.build_caption_mask",
        "--source", str(src), "--out", str(mask),
        "--y-band", str(y_band), "--pad", "32", "--style", style, "--boxes", str(meta),
    ])
    data = json.loads(meta.read_text(encoding="utf-8"))
    rows = [{"box": r.get("box"), "shot": 0} for r in data.get("boxes") or []]
    boxes_path = work / "boxes.json"
    boxes_path.write_text(json.dumps(rows), encoding="utf-8")
    return mask, boxes_path, rows, int(data.get("hits") or 0)


def motion_on_pod(video: Path, work: Path, job_id: str, *, srt_path=None, max_seconds=0, caption_style="auto"):
    if not WORKER.is_file():
        raise RuntimeError(f"missing Codex worker {WORKER}")
    if not gpu_pod.attached():
        raise RuntimeError("no subtitle-platform GPU attached")
    gpu_pod.assert_safe()
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    src = Path(video)
    if max_seconds:
        src = _clip(src, work / "clip.mp4", float(max_seconds))
    probe = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height,nb_frames,r_frame_rate,avg_frame_rate",
        "-of", "json", str(src),
    ], text=True))["streams"][0]
    width, height = int(probe["width"]), int(probe["height"])
    mask, boxes_path, rows, hits = _build_mask(src, work, height=height, caption_style=caption_style)
    crop = covering_crop([r.get("box") for r in rows], width, height)
    c = gpu_pod.config()
    remote = f"{c['workdir'].rstrip('/')}/jobs/{job_slug(job_id)}"
    gpu_pod.ssh(f"mkdir -p {shlex.quote(remote)}")
    gpu_pod.scp_to(WORKER, f"{c['workdir'].rstrip('/')}/motion_worker.py")
    gpu_pod.scp_to(src, f"{remote}/source.mp4", timeout=3600)
    gpu_pod.scp_to(mask, f"{remote}/mask.mkv", timeout=3600)
    wd = c["workdir"].rstrip("/")
    py = shlex.quote(f"{wd}/env/bin/python")
    log = gpu_pod.ssh(
        "PYTHONPATH={pp} {py} -u {worker} --source {src} --mask {mask} --output {out} "
        "--weights {weights} --crop {crop} --chunk-frames 49 --final-mask-output {fm}".format(
            pp=shlex.quote(f"{wd}/model"),
            py=py,
            worker=shlex.quote(f"{wd}/motion_worker.py"),
            src=shlex.quote(f"{remote}/source.mp4"),
            mask=shlex.quote(f"{remote}/mask.mkv"),
            out=shlex.quote(f"{remote}/cleaned.mp4"),
            weights=shlex.quote(f"{wd}/weights"),
            crop=" ".join(str(v) for v in crop),
            fm=shlex.quote(f"{remote}/final_mask.mkv"),
        ),
        timeout=12 * 3600,
    )
    gpu_pod.scp_from(f"{remote}/cleaned.mp4", work, timeout=3600)
    try:
        gpu_pod.scp_from(f"{remote}/final_mask.mkv", work)
    except Exception:
        pass
    cleaned = work / "cleaned.mp4"
    if not cleaned.is_file():
        raise RuntimeError("pod did not return cleaned.mp4")
    n = sum(1 for _ in rows)
    style_report = json.loads((work / "caption_style.json").read_text(encoding="utf-8"))
    resolved = style_report.get("style") or caption_style
    (work / "done.json").write_text(json.dumps({
        "hits": hits, "frames": n, "crop": crop, "engine": "minimax-codex",
        "caption_style": resolved,
        "caption_style_requested": caption_style,
    }), encoding="utf-8")
    return {
        "cleaned": str(cleaned),
        "boxes": str(boxes_path),
        "hits": hits,
        "frames": n,
        "windows": 0,
        "engine": "minimax",
        "caption_style": resolved,
        "caption_style_requested": caption_style,
        "crop": crop,
        "pod": c["name"],
        "ssh_tail": (log or "")[-400:],
        "max_seconds": max_seconds,
    }
