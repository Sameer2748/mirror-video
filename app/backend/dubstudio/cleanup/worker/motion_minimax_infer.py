"""MiniMax motion clean on a subtitle-platform L40S. Native size/FPS; 5-frame windows.

MAX_SECONDS: optional clip limit so a smoke test does not run a full episode.
Writes done.json + boxes.json (per-frame xyxy) for geometry on the API box.
"""
from __future__ import annotations

import json, os, sys
from pathlib import Path

import cv2 as cv
import numpy as np
import torch
from diffusers.models import AutoencoderKLWan
from diffusers.schedulers import UniPCMultistepScheduler
from pipeline_minimax_remover import Minimax_Remover_Pipeline
from transformer_minimax_remover import Transformer3DModel

ROOT = Path(os.environ.get("STILLS_WORKDIR", "/workspace/stills_batch"))
WORK = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / "job")
WEIGHTS = ROOT / "weights"
WIN = 5
MAX_SECONDS = float(os.environ.get("MAX_SECONDS") or 0)


def parse_srt(path: Path):
    txt = path.read_text(encoding="utf-8-sig").replace("\r", "")
    cues = []
    import re
    for b in re.split(r"\n\s*\n", txt.strip()):
        L = [l for l in b.split("\n") if l.strip()]
        k = next((i for i, l in enumerate(L) if "-->" in l), None)
        if k is None:
            continue
        a, e = [x.strip() for x in L[k].split("-->")]

        def ts(t):
            h, m, s = t.replace(",", ".").split(":")
            return int(h) * 3600 + int(m) * 60 + float(s)

        cues.append((ts(a), ts(e)))
    return cues


def box_from_mask(m):
    ys, xs = np.where(m > 0)
    if not len(xs):
        return None
    return [int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1]


def mask_1080(bgr):
    gray = cv.cvtColor(bgr, cv.COLOR_BGR2GRAY)
    h, w = gray.shape
    m = np.zeros((h, w), np.uint8)
    y0 = int(h * 0.70)
    band = (gray[y0:, int(w * 0.10): int(w * 0.90)] > 180).mean(axis=1)
    if not np.any(band > 0.12):
        return m
    white = (gray[y0:] > 170).astype(np.uint8)
    white = cv.morphologyEx(white, cv.MORPH_CLOSE, cv.getStructuringElement(cv.MORPH_RECT, (21, 9)))
    n, _, stats, _ = cv.connectedComponentsWithStats(white, 8)
    best, area0 = None, 0
    for i in range(1, n):
        x, y, ww, hh, area = stats[i]
        if area < w * h * 0.004 or ww < w * 0.18 or hh > h * 0.40:
            continue
        if area > area0:
            area0, best = int(area), (int(x), int(y), int(ww), int(hh))
    pad = 24
    if best is None:
        ix = np.where(band > 0.35)[0]
        if not len(ix):
            return m
        top = y0 + int(ix[0]) - pad
        m[max(0, top):h, int(w * 0.04): int(w * 0.96)] = 255
        return m
    x, y, ww, hh = best
    m[max(0, y0 + y - pad): min(h, y0 + y + hh + pad), max(0, x - pad): min(w, x + ww + pad)] = 255
    return m


def load_pipe():
    return Minimax_Remover_Pipeline(
        transformer=Transformer3DModel.from_pretrained(str(WEIGHTS / "transformer"), torch_dtype=torch.float16),
        vae=AutoencoderKLWan.from_pretrained(str(WEIGHTS / "vae"), torch_dtype=torch.float16),
        scheduler=UniPCMultistepScheduler.from_pretrained(str(WEIGHTS / "scheduler")),
    ).to("cuda")


def infer_window(pipe, bgrs, masks):
    ims, inners = [], []
    for bgr, mask in zip(bgrs, masks):
        im = cv.cvtColor(cv.resize(bgr, (720, 720)), cv.COLOR_BGR2RGB)
        mk = cv.resize(mask, (720, 720), interpolation=cv.INTER_NEAREST)
        inner = cv.erode((mk > 127).astype(np.uint8), cv.getStructuringElement(cv.MORPH_CROSS, (3, 3)), iterations=6)
        ims.append(im)
        inners.append(inner)
    rgb = np.stack([cv.copyMakeBorder(im, 8, 8, 8, 8, cv.BORDER_REFLECT_101) for im in ims])
    maskb = np.stack([cv.copyMakeBorder(inner, 8, 8, 8, 8, cv.BORDER_CONSTANT, value=0) for inner in inners])
    imgs = torch.from_numpy(rgb).float().div_(127.5).sub_(1)
    masks_t = torch.from_numpy(maskb).unsqueeze(-1).float()
    with torch.inference_mode():
        gen = pipe(
            images=imgs, masks=masks_t, height=736, width=736, num_frames=5,
            num_inference_steps=6, iterations=6,
            generator=torch.Generator(device="cuda").manual_seed(42),
        ).frames[0]
    out = []
    for i, bgr in enumerate(bgrs):
        if not masks[i].any():
            out.append(bgr)
            continue
        g = np.rint(np.clip(gen[i, 8:728, 8:728], 0, 1) * 255).astype("uint8")
        dist = cv.distanceTransform(inners[i], cv.DIST_L2, cv.DIST_MASK_PRECISE)
        a = np.clip((dist - 1) / 5, 0, 1)[:, :, None]
        result = np.rint(ims[i] * (1 - a) + g * a).astype("uint8")
        out.append(cv.cvtColor(cv.resize(result, (bgr.shape[1], bgr.shape[0])), cv.COLOR_RGB2BGR))
    return out


def cue_times(cues, pad=0.08):
    return [(max(0.0, s - pad), e + pad) for s, e in cues]


def in_cue(t, spans):
    return any(s <= t <= e for s, e in spans)


def main():
    video = WORK / "source.mp4"
    srt = WORK / "subtitle.srt"
    dest = WORK / "cleaned.mp4"
    tmp = WORK / "cleaned_noaudio.mp4"
    done_path = WORK / "done.json"
    boxes_path = WORK / "boxes.json"
    cues = parse_srt(srt) if srt.is_file() else [(0.0, 1e9)]
    spans = cue_times(cues)
    cap = cv.VideoCapture(str(video))
    fps = cap.get(cv.CAP_PROP_FPS) or 24
    w = int(cap.get(cv.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv.CAP_PROP_FRAME_HEIGHT))
    n = int(cap.get(cv.CAP_PROP_FRAME_COUNT) or 0)
    fourcc = cv.VideoWriter_fourcc(*"mp4v")
    wr = cv.VideoWriter(str(tmp), fourcc, fps, (w, h))
    pipe = load_pipe()
    buf, mbuf = [], []
    boxes, shots = [], []
    hits = windows = 0
    i = 0
    shot = 0
    prev = None
    while True:
        ok, bgr = cap.read()
        if not ok:
            break
        t = i / fps
        if MAX_SECONDS and t >= MAX_SECONDS:
            break
        need = in_cue(t, spans)
        m = mask_1080(bgr) if need else np.zeros((h, w), np.uint8)
        if m.any():
            hits += 1
        gray = cv.cvtColor(bgr, cv.COLOR_BGR2GRAY)
        if prev is not None and cv.absdiff(gray, prev).mean() > 18:
            shot = i
        prev = gray
        boxes.append({"frame": i, "box": box_from_mask(m), "shot": shot})
        buf.append(bgr)
        mbuf.append(m)
        if len(buf) == WIN:
            if any(x.any() for x in mbuf):
                windows += 1
                gone = infer_window(pipe, buf, mbuf)
                for g in gone:
                    wr.write(g)
            else:
                for g in buf:
                    wr.write(g)
            buf, mbuf = [], []
            if i % 200 == WIN - 1:
                print(f"frame {i+1}/{n} hits={hits} windows={windows}", flush=True)
                done_path.write_text(json.dumps({"frame": i + 1, "hits": hits, "windows": windows}))
        i += 1
    if buf:
        keep = len(buf)
        while len(buf) < WIN:
            buf.append(buf[-1])
            mbuf.append(mbuf[-1])
        if any(x.any() for x in mbuf):
            windows += 1
            gone = infer_window(pipe, buf, mbuf)
        else:
            gone = buf
        for g in gone[:keep]:
            wr.write(g)
    cap.release()
    wr.release()
    import subprocess
    r = subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(tmp), "-i", str(video),
        "-map", "0:v:0", "-map", "1:a:0?", "-c:v", "libx264", "-crf", "18", "-c:a", "copy",
        "-shortest", str(dest),
    ], capture_output=True, text=True)
    if r.returncode:
        subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(tmp),
            "-c:v", "libx264", "-crf", "18", str(dest),
        ], check=True)
    summary = {"frames": i, "hits": hits, "windows": windows, "cues": len(cues),
               "width": w, "height": h, "fps": fps, "engine": "minimax", "max_seconds": MAX_SECONDS}
    done_path.write_text(json.dumps(summary))
    boxes_path.write_text(json.dumps(boxes))
    print("done", hits, "hits", windows, "windows", i, "frames", flush=True)


if __name__ == "__main__":
    main()
