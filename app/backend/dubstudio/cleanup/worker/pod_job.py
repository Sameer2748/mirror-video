"""One subtitle-cleanup episode on this L40S, end to end. Standard library only (system python3).

The website copies this folder and a job.json to the pod over SSH and starts it in the background. Videos
never pass through the website: the source comes from R2 and every result goes back to R2 through the signed
links in job.json. Progress goes to status.json in R2 after every stage and about every 20 s.

  1 mask venv   numpy / opencv / rapidocr_onnxruntime in /workspace/maskenv (once per pod)
  2 source      GET from R2 (optionally trimmed to max_seconds for a test)
  3 masks       subtitle_mask.py: a record and mask for every frame. Frames that need a person stop the job
                here with state needs_review, unless job.json brings the reviewer's overrides.
  4 clean       minimax_clean.py: MiniMax inside the mask, chunks split at shot cuts, final mask saved
  5 residual    residual_screen.py: every cleaned frame checked for subtitle left behind
  6 geometry    geometry_export.py: geometry from the final mask MiniMax used
  7 upload      cleaned.mp4, final_mask.mkv, masks.json, residual.json, geometry.json, sheets

Final state: done, residual_review (cleaned, but some frames are flagged), needs_review, or failed.
"""
import json
import os
import shutil
import subprocess
import sys
import time
import traceback
import urllib.request

from source_clock import fix_clock

HERE = os.path.dirname(os.path.abspath(__file__))
MASKENV = "/workspace/maskenv"
MASK_PY = f"{MASKENV}/bin/python"
MINIMAX = "/workspace/stills_batch"
MASK_REQS = ["numpy<2", "opencv-python-headless==4.11.0.86", "rapidocr_onnxruntime==1.4.4", "onnxruntime==1.20.1"]
WEIGHT = {"setup": .02, "download": .05, "masks": .25, "clean": .55, "residual": .09, "geometry": .02, "upload": .02}

job = {}
status = {}
_last_put = 0.0


def _put(url, data=None, path=None, ctype="application/octet-stream"):
    body = data if path is None else open(path, "rb")
    try:
        size = len(data) if path is None else os.path.getsize(path)
        req = urllib.request.Request(url, data=body, method="PUT",
                                     headers={"Content-Type": ctype, "Content-Length": str(size)})
        urllib.request.urlopen(req, timeout=3600).read()
    finally:
        if path is not None:
            body.close()


def post(force=True, **kw):
    global _last_put
    status.update(kw, updated=time.time())
    if not force and time.time() - _last_put < 20:
        return
    _last_put = time.time()
    try:
        _put(job["puts"]["status.json"], json.dumps(status).encode(), ctype="application/json")
    except Exception as e:
        print(f"status upload failed: {e}", flush=True)


def stage(name, message):
    done = sum(v for k, v in WEIGHT.items() if k in status.get("stages_done", []))
    post(stage=name, message=message, progress=round(done, 3))
    print(f"=== {name}: {message}", flush=True)


def finish_stage(name):
    status.setdefault("stages_done", []).append(name)


def run(cmd, name, *, ok_codes=(0,), parse=None):
    """Run a step, stream its log, keep the last lines for the failure report."""
    tail = []
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", cwd=HERE)
    for line in p.stdout:
        sys.stdout.write(line)
        sys.stdout.flush()
        tail = (tail + [line.rstrip()])[-40:]
        if parse:
            frac = parse(line)
            if frac is not None:
                base = sum(v for k, v in WEIGHT.items() if k in status.get("stages_done", []))
                post(force=False, progress=round(base + WEIGHT.get(name, 0) * min(1.0, frac), 3))
    code = p.wait()
    if code not in ok_codes:
        raise RuntimeError(f"{name} exited {code}: " + " | ".join(tail[-6:]))
    return code, tail


def ensure_maskenv():
    if os.path.isfile(f"{MASKENV}/ready"):
        return
    stage("setup", "installing the mask tools on this pod (once)")
    if not os.path.isfile(MASK_PY):
        run(["python3", "-m", "venv", MASKENV], "setup")
    run([f"{MASKENV}/bin/pip", "install", "-q", "--upgrade", "pip"], "setup")
    run([f"{MASKENV}/bin/pip", "install", "-q", *MASK_REQS], "setup")
    run([MASK_PY, "-c", "import cv2, numpy, rapidocr_onnxruntime"], "setup")
    open(f"{MASKENV}/ready", "w").write(json.dumps(MASK_REQS))


def download(url, dest):
    with urllib.request.urlopen(url, timeout=3600) as r, open(dest, "wb") as f:
        shutil.copyfileobj(r, f, length=8 << 20)


def covering_crop(records, width, height, context=24):
    """Union of every mask rectangle plus context, down to the bottom of the frame (gpu_run.covering_crop)."""
    rects = [q for r in records for q in r.get("rects") or []]
    if not rects:
        return None
    x0 = max(0, min(q[0] for q in rects) - context)
    y0 = max(0, min(q[1] for q in rects) - context)
    x1 = min(width, max(q[2] for q in rects) + context)
    y1 = min(height, max(q[3] for q in rects) + context)
    if y0 >= height * .4:
        y1 = height
        if height >= 512:
            y0 = min(y0, height - 512)
    if x0 <= context and x1 >= width - context:
        x0, x1 = 0, width
    return [x0, y0, x1 - x0, y1 - y0]


def frac_of(prefix):
    def parse(line):
        if line.startswith(prefix):
            try:
                a, b = line.split(prefix, 1)[1].split("/")[:2]
                return int(a.strip()) / max(1, int(b.split()[0]))
            except (ValueError, IndexError):
                return None
        return None
    return parse


def upload(name, path, ctype="application/octet-stream"):
    url = job["puts"].get(name)
    if url and os.path.isfile(path):
        _put(url, path=path, ctype=ctype)
        status.setdefault("uploaded", []).append(name)


def main():
    global job
    job = json.load(open(os.path.join(HERE, "job.json")))
    status.update(job=job["job_id"], state="running", started=time.time(), pod=job.get("pod"),
                  stages_done=[], uploaded=[])
    workers = int(job.get("workers") or max(1, (os.cpu_count() or 4) - 2))
    try:
        ensure_maskenv()
        finish_stage("setup")
        stage("download", "getting the source video from R2")
        src = os.path.join(HERE, "source.mp4")
        download(job["source_get"], src)
        if job.get("max_seconds"):
            trimmed = os.path.join(HERE, "source_test.mp4")
            start = ["-ss", str(job["start_seconds"])] if job.get("start_seconds") else []
            run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", src, *start, "-t", str(job["max_seconds"]),
                 "-c:v", "libx264", "-preset", "fast", "-crf", "12", "-c:a", "copy", trimmed], "download")
            os.replace(trimmed, src)
        lead = fix_clock(src)
        if lead:
            print(f"source clock: took {lead} ticks of extra lead off (DaVinci Resolve export)", flush=True)
        finish_stage("download")

        masks_dir = os.path.join(HERE, "masks")
        if job.get("masks_get"):
            stage("masks", "rebuilding masks with the reviewer's decisions")
            os.makedirs(masks_dir, exist_ok=True)
            download(job["masks_get"], os.path.join(HERE, "masks_prev.json"))
            cmd = [MASK_PY, "subtitle_mask.py", src, masks_dir, "--rebuild-from", os.path.join(HERE, "masks_prev.json")]
            if job.get("overrides_get"):
                download(job["overrides_get"], os.path.join(HERE, "overrides.json"))
                cmd += ["--overrides", os.path.join(HERE, "overrides.json")]
        else:
            stage("masks", "finding the subtitle on every frame")
            cmd = [MASK_PY, "subtitle_mask.py", src, masks_dir, "--workers", str(workers)]
        code, _ = run(cmd + ["--sheet", os.path.join(HERE, "review.jpg")], "masks", ok_codes=(0, 2))
        doc = json.load(open(os.path.join(masks_dir, "masks.json")))
        status["masks"] = doc["summary"]
        upload("masks.json", os.path.join(masks_dir, "masks.json"), "application/json")
        upload("review.jpg", os.path.join(HERE, "review.jpg"), "image/jpeg")
        finish_stage("masks")
        if code == 2 and not job.get("allow_review"):
            ranges = review_ranges(doc["records"])
            post(state="needs_review", stage="masks", ranges=ranges,
                 message=f"{doc['summary']['needs_review']} frames need a person before cleaning")
            return 0

        pr = doc["probe"]
        crop = covering_crop(doc["records"], pr["width"], pr["height"])
        if not crop:
            post(state="failed", message="no subtitle was found on any frame; nothing to clean")
            return 1
        stage("clean", f"MiniMax on {doc['summary']['frames']} frames, crop {crop}")
        cleaned, final_mask = os.path.join(HERE, "cleaned.mp4"), os.path.join(HERE, "final_mask.mkv")
        env = {**os.environ, "PYTHONPATH": f"{MINIMAX}/model"}
        subprocess_env_run([f"{MINIMAX}/env/bin/python", "-u", "minimax_clean.py", "--source", src,
                            "--mask", os.path.join(masks_dir, "mask.mkv"), "--output", cleaned,
                            "--weights", f"{MINIMAX}/weights", "--crop", *map(str, crop),
                            "--chunk-frames", str(job.get("chunk_frames") or 49),
                            "--masks-json", os.path.join(masks_dir, "masks.json"),
                            "--final-mask-output", final_mask], env)
        finish_stage("clean")

        stage("residual", "checking every cleaned frame for subtitle left behind")
        run([MASK_PY, "residual_screen.py", "--cleaned", cleaned, "--masks-json", os.path.join(masks_dir, "masks.json"),
             "--out", os.path.join(HERE, "residual.json"), "--source", src, "--sheet", os.path.join(HERE, "residual.jpg"),
             "--workers", str(workers)], "residual")
        residual = json.load(open(os.path.join(HERE, "residual.json")))
        status["residual"] = {k: residual[k] for k in ("frames", "checked", "complete", "by_reason")}
        finish_stage("residual")

        stage("geometry", "indexing the final mask")
        run([MASK_PY, "geometry_export.py", "--source", src, "--cleaned", cleaned, "--final-mask", final_mask,
             "--masks-json", os.path.join(masks_dir, "masks.json"), "--out", os.path.join(HERE, "geometry.json"),
             "--source-id", job.get("source_id") or "source", "--cleaned-id", job.get("cleaned_id") or "cleaned"], "geometry")
        finish_stage("geometry")

        stage("upload", "uploading the cleaned video and its data")
        for name, ctype in (("cleaned.mp4", "video/mp4"), ("final_mask.mkv", "video/x-matroska"),
                            ("residual.json", "application/json"), ("residual.jpg", "image/jpeg"),
                            ("geometry.json", "application/json"), ("mask.mkv", "video/x-matroska")):
            path = os.path.join(masks_dir if name == "mask.mkv" else HERE, name)
            upload(name, path, ctype)
        finish_stage("upload")
        flags = len(residual.get("flags") or [])
        post(state="residual_review" if flags else "done", progress=1.0, stage="done",
             message=(f"cleaned; {flags} frames flagged by the leftover-subtitle check" if flags
                      else "cleaned; no frame flagged by the leftover-subtitle check"))
        for big in (src, cleaned):
            try:
                os.remove(big)
            except OSError:
                pass
        return 0
    except Exception as e:
        tb = traceback.format_exc()
        print(tb, flush=True)
        post(state="failed", message=str(e)[:500], error=tb[-3000:])
        return 1


def subprocess_env_run(cmd, env):
    tail = []
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                         cwd=HERE, env=env)
    parse = frac_of("frames ")
    for line in p.stdout:
        sys.stdout.write(line)
        sys.stdout.flush()
        tail = (tail + [line.rstrip()])[-40:]
        frac = parse(line)
        if frac is not None:
            base = sum(v for k, v in WEIGHT.items() if k in status.get("stages_done", []))
            post(force=False, progress=round(base + WEIGHT["clean"] * min(1.0, frac), 3),
                 message=f"MiniMax {line.strip()}")
    if p.wait():
        raise RuntimeError("MiniMax failed: " + " | ".join(tail[-6:]))


def review_ranges(records):
    """Contiguous frames needing a person, with what to check. Ranges, not single frames, for review."""
    out, cur = [], None
    for r in records:
        if r.get("status") == "review":
            if cur and r["frame"] == cur["end"] + 1 and r.get("why") == cur["why"]:
                cur["end"] = r["frame"]
            else:
                cur = {"start": r["frame"], "end": r["frame"], "why": r.get("why"), "t": r.get("t")}
                out.append(cur)
    return out


if __name__ == "__main__":
    sys.exit(main())
