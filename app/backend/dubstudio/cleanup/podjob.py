"""Start and watch one cleanup v2 job on a subtitle-platform-* L40S.

The website only sends small files over SSH (the worker scripts and job.json) and starts the job in the
background. The pod reads the source from R2 and writes every output and its status.json to R2 through
signed links, so a website restart or deploy never loses a running job: the status lives in R2 and the
process on the pod, not in this process.
"""
from __future__ import annotations

import json
import shlex
import tempfile
import time
import urllib.request
from pathlib import Path

from .. import storage
from . import gpu_pod

WORKER = Path(__file__).resolve().parent / "worker"
FILES = ("pod_job.py", "source_clock.py", "subtitle_mask.py", "minimax_clean.py", "residual_screen.py", "geometry_export.py")
OUTPUTS = ("status.json", "masks.json", "review.jpg", "mask.mkv", "cleaned.mp4", "final_mask.mkv",
           "residual.json", "residual.jpg", "geometry.json")
REMOTE_ROOT = "/workspace/cleanup_v2/jobs"
LINK_SECONDS = 24 * 3600


def base_key(show: str, ep: int, attempt: str) -> str:
    prefix = (storage.settings().get("prefix") or "").strip("/")
    return "/".join(p for p in (prefix, "cleanup/v2", show.lower(), f"ep{int(ep)}", f"a{attempt}") if p)


def remote_dir(job_id: str) -> str:
    return f"{REMOTE_ROOT}/{job_id}"


def start(*, show: str, ep: int, attempt: str, source_key: str, pod: str, workers: int | None = None,
          max_seconds: float | None = None, start_seconds: float | None = None, allow_review=False,
          masks_key: str | None = None, overrides_key: str | None = None) -> dict:
    """Copy the job to the bound pod and start it. -> {job_id, base, remote}"""
    base = base_key(show, ep, attempt)
    job_id = f"{show.lower()}-ep{int(ep)}-a{attempt}-{int(time.time())}"
    job = {
        "job_id": job_id, "pod": pod, "source_id": source_key, "cleaned_id": f"{base}/cleaned.mp4",
        "source_get": storage.presign(source_key, LINK_SECONDS),
        "puts": {n: storage.presign(f"{base}/{n}", LINK_SECONDS, method="PUT") for n in OUTPUTS},
        "allow_review": bool(allow_review), "workers": workers,
        "max_seconds": max_seconds, "start_seconds": start_seconds,
    }
    if masks_key:
        job["masks_get"] = storage.presign(masks_key, LINK_SECONDS)
    if overrides_key:
        job["overrides_get"] = storage.presign(overrides_key, LINK_SECONDS)
    remote = remote_dir(job_id)
    gpu_pod.ssh(f"mkdir -p {shlex.quote(remote)}", timeout=60)
    with tempfile.TemporaryDirectory() as tmp:
        jp = Path(tmp) / "job.json"
        jp.write_text(json.dumps(job))
        jp.chmod(0o600)
        for p in [jp, *(WORKER / f for f in FILES)]:
            gpu_pod.scp_to(p, f"{remote}/{p.name}", timeout=300)
    q = shlex.quote(remote)
    # setsid: the job leads its own process group, so a cancel can stop it and all its children at once.
    gpu_pod.ssh(f"cd {q} && chmod 600 job.json && (nohup setsid python3 -u pod_job.py > job.log 2>&1 & echo $! > job.pid)",
                timeout=60)
    return {"job_id": job_id, "base": base, "remote": remote}


def read_status(base: str) -> dict | None:
    """The pod's last status.json from R2, or None before the first upload."""
    try:
        with urllib.request.urlopen(storage.presign(f"{base}/status.json", 300), timeout=30) as r:
            return json.loads(r.read())
    except Exception:
        return None


def cmdline_is_job(cmd: bytes) -> bool:
    """True only for the cleanup job itself, not for the shell that is checking."""
    return (cmd or b"").startswith(b"python3\x00-u\x00pod_job.py")


def job_running() -> bool:
    """Ask the bound pod whether a cleanup job is running. The check must not match itself."""
    script = (
        "import os\n"
        "for name in os.listdir('/proc'):\n"
        "    if not name.isdigit():\n"
        "        continue\n"
        "    try:\n"
        "        cmd = open('/proc/' + name + '/cmdline', 'rb').read()\n"
        "    except OSError:\n"
        "        continue\n"
        "    if cmd.startswith(b'python3\\x00-u\\x00pod_job.py'):\n"
        "        print('busy')\n"
        "        raise SystemExit\n"
        "print('free')\n"
    )
    out = gpu_pod.ssh("python3 -c " + shlex.quote(script), timeout=60)
    return out.strip().endswith("busy")


GPU_CHECK = (
    "import ctypes\n"
    "c = ctypes.CDLL('libcuda.so.1')\n"
    "d, x = ctypes.c_int(), ctypes.c_void_p()\n"
    "r = c.cuInit(0) or c.cuDeviceGet(ctypes.byref(d), 0) or c.cuDevicePrimaryCtxRetain(ctypes.byref(x), d)\n"
    "print('GPU_OK' if r == 0 else 'GPU_BAD %d' % r)\n"
)


def gpu_broken() -> str:
    """Open the bound pod's GPU as MiniMax will. -> the reason when it cannot be used, else "".

    nvidia-smi and torch.cuda.is_available() both look fine on such a pod; only opening it fails (CUDA error 46,
    WBT DE 103, 2026-12-29), and that was after 10 minutes of finding the subtitles."""
    out = gpu_pod.ssh("python3 -c " + shlex.quote(GPU_CHECK) + " 2>&1 | tail -n 1", timeout=60).strip()
    return f"its GPU does not open ({out[-80:]})" if "GPU_BAD" in out else ""


def pod_alive(remote: str) -> bool:
    """Is the job's process still running on the bound pod?"""
    q = shlex.quote(remote)
    out = gpu_pod.ssh(f"kill -0 $(cat {q}/job.pid) 2>/dev/null && echo alive || echo gone", timeout=60)
    return out.strip().endswith("alive")


def log_tail(remote: str, lines: int = 40) -> str:
    return gpu_pod.ssh(f"tail -n {int(lines)} {shlex.quote(remote)}/job.log 2>/dev/null || true", timeout=60)


def stop(remote: str) -> bool:
    """Stop this job and every step it started (mask workers, MiniMax, the leftover check). -> pod is free

    The job runs in its own session, so its process group holds all of its children. Only this job's
    folder is touched: another episode's job on the same pod keeps running."""
    q = shlex.quote(remote)
    gpu_pod.ssh(
        f"P=$(cat {q}/job.pid 2>/dev/null); "
        f"if [ -n \"$P\" ]; then kill -TERM -- -$P 2>/dev/null || kill -TERM $P 2>/dev/null; sleep 3; "
        f"kill -KILL -- -$P 2>/dev/null || kill -KILL $P 2>/dev/null; fi; "
        f"pkill -KILL -f {q} 2>/dev/null; true", timeout=60)
    return not job_running()
