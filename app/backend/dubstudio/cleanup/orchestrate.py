"""RunPod dedicated-pod orchestration for subtitle cleanup only.

Reuse or resume existing `subtitle-platform-*` boxes (never stop keep-1).
Create a new L40S only if none are running and stock exists.
Never target face-map or stitch CPU/GPU pools.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

from .. import envfile
from . import gpu_pod

GQL = "https://api.runpod.io/graphql"
KEEP = "subtitle-platform-keep-1"
# runpod/pytorch:1.0.3-cu1281-torch291-ubuntu2404 plus /workspace/stills_batch (env, model, weights) baked in.
IMAGE = "sameer27488/dubstudio-worker:cleanup-minimax"
SETUP = Path(__file__).resolve().parent / "worker" / "minimax_setup.sh"


def image():
    return (os.environ.get("CLEANUP_GPU_IMAGE") or "").strip() or IMAGE
GPU_TYPES = ("NVIDIA L40S", "NVIDIA L40S 48GB", "NVIDIA L40", "NVIDIA A40")
NEVER_STOP = (KEEP,)


class OrchestrateError(RuntimeError):
    pass


def _key():
    """Cleanup L40S boxes live on the new RunPod account; stitch farm is a different key."""
    return (
        (envfile.get("CLEANUP_RUNPOD_API_KEY") or "").strip()
        or (envfile.get("RUNPOD_API_KEY_NEW") or "").strip()
        or (envfile.get("RUNPOD_API_KEY") or "").strip()
    )


def graphql(query, variables=None, timeout=60):
    # A test thread that outlived its monkeypatch once created four real L40S pods.
    if __import__("os").environ.get("PYTEST_CURRENT_TEST"):
        raise OrchestrateError("RunPod is not called from tests")
    key = _key()
    if not key:
        raise OrchestrateError("RUNPOD_API_KEY is not set")
    body = json.dumps({"query": query, "variables": variables or {}}).encode()
    req = urllib.request.Request(
        GQL, data=body,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                 "User-Agent": "mirror-video-cleanup"},
    )
    try:
        raw = urllib.request.urlopen(req, timeout=timeout).read()
    except urllib.error.HTTPError as e:
        raise OrchestrateError(f"RunPod HTTP {e.code}") from e
    data = json.loads(raw.decode())
    if data.get("errors"):
        msg = "; ".join(str(x.get("message") or x) for x in data["errors"])
        raise OrchestrateError(msg)
    return data.get("data") or {}


def _ports(pod):
    runtime = pod.get("runtime") or {}
    out = []
    for p in runtime.get("ports") or []:
        if int(p.get("privatePort") or 0) != 22:
            continue
        ip = p.get("ip") or ""
        if p.get("isIpPublic") or ip:
            out.append({"ip": ip, "port": int(p.get("publicPort") or 0)})
    return out


def list_cleanup_pods():
    data = graphql(
        "query { myself { pods { id name desiredStatus imageName "
        "machine { gpuDisplayName } "
        "runtime { uptimeInSeconds ports { ip isIpPublic privatePort publicPort type } } } } }"
    )
    pods = ((data.get("myself") or {}).get("pods")) or []
    rows = []
    for p in pods:
        name = (p.get("name") or "").strip()
        if not name.startswith(gpu_pod.ALLOWED_PREFIX):
            continue
        rows.append({
            "id": p.get("id"),
            "name": name,
            "status": (p.get("desiredStatus") or "").upper(),
            "gpu": ((p.get("machine") or {}).get("gpuDisplayName") or ""),
            "ports": _ports(p),
            "keep": name == KEEP,
        })
    rows.sort(key=lambda r: (not r["keep"], r["name"]))
    return rows


def public_pods():
    """Safe for the UI: names and status only."""
    try:
        rows = list_cleanup_pods()
    except OrchestrateError as e:
        return {"ok": False, "error": str(e)[:200], "pods": []}
    return {
        "ok": True,
        "pods": [{"name": r["name"], "status": r["status"], "gpu": r["gpu"], "keep": r["keep"]} for r in rows],
        "keep_1": KEEP,
    }


def _ssh_ready(host, port, tries=18, wait=5):
    import socket
    for _ in range(tries):
        s = socket.socket()
        s.settimeout(4)
        try:
            s.connect((host, int(port)))
            s.close()
            return True
        except OSError:
            time.sleep(wait)
        finally:
            try:
                s.close()
            except OSError:
                pass
    return False


def attach(pod):
    ports = pod.get("ports") or []
    if not ports or not ports[0].get("ip") or not ports[0].get("port"):
        raise OrchestrateError(f"{pod.get('name')} is running but SSH is not published yet")
    host, port = ports[0]["ip"], ports[0]["port"]
    if not _ssh_ready(host, port):
        raise OrchestrateError(f"{pod.get('name')} SSH did not open")
    key = envfile.get("CLEANUP_GPU_KEY") or str(
        __import__("pathlib").Path.home() / ".ssh" / "runpod_subtitle_ed25519"
    )
    envfile.write({
        "CLEANUP_GPU": "1",
        "CLEANUP_GPU_NAME": pod["name"],
        "CLEANUP_GPU_HOST": host,
        "CLEANUP_GPU_PORT": str(port),
        "CLEANUP_GPU_USER": envfile.get("CLEANUP_GPU_USER") or "root",
        "CLEANUP_GPU_KEY": key,
        "CLEANUP_GPU_WORKDIR": envfile.get("CLEANUP_GPU_WORKDIR") or "/workspace/stills_batch",
    })
    os_environ_set(host, port, pod["name"], key)
    gpu_pod.assert_safe()
    return gpu_pod.public() | {"action": "attached", "id": pod.get("id")}


def os_environ_set(host, port, name, key):
    import os
    os.environ["CLEANUP_GPU"] = "1"
    os.environ["CLEANUP_GPU_NAME"] = name
    os.environ["CLEANUP_GPU_HOST"] = host
    os.environ["CLEANUP_GPU_PORT"] = str(port)
    os.environ["CLEANUP_GPU_KEY"] = key
    os.environ.setdefault("CLEANUP_GPU_USER", "root")
    os.environ.setdefault("CLEANUP_GPU_WORKDIR", "/workspace/stills_batch")


def stop_pod(pod_id, name):
    """Power off a cleanup box. keep-1 and any non subtitle-platform name are refused."""
    name = (name or "").strip()
    if name in NEVER_STOP or name == KEEP:
        raise OrchestrateError("refusing to stop keep-1")
    if not name.startswith(gpu_pod.ALLOWED_PREFIX):
        raise OrchestrateError(f"refusing to stop {name!r}: not a cleanup pod")
    data = graphql(
        "mutation ($id: String!) { podStop(input: {podId: $id}) { id desiredStatus } }",
        {"id": pod_id},
    )
    return data.get("podStop") or {}


def resume(pod_id, name):
    if name in NEVER_STOP:
        pass  # resume is allowed; stop is not
    data = graphql(
        "mutation ($id: String!) { podResume(input: {podId: $id}) { id desiredStatus } }",
        {"id": pod_id},
    )
    return data.get("podResume") or {}


def create_l40s(name):
    if not name.startswith(gpu_pod.ALLOWED_PREFIX):
        raise OrchestrateError(f"refusing to create {name!r}")
    last = None
    for gpu in GPU_TYPES:
        try:
            data = graphql(
                """mutation ($in: PodFindAndDeployOnDemandInput) {
                     podFindAndDeployOnDemand(input: $in) {
                       id name desiredStatus
                       runtime { ports { ip isIpPublic privatePort publicPort } }
                     }
                   }""",
                {"in": {
                    "name": name,
                    "imageName": image(),
                    "gpuCount": 1,
                    "gpuTypeId": gpu,
                    "containerDiskInGb": 50,
                    "volumeInGb": 0,
                    "ports": "22/tcp",
                    "startSsh": True,
                    "cloudType": "ALL",
                }},
                timeout=120,
            )
            pod = data.get("podFindAndDeployOnDemand") or {}
            if pod.get("id"):
                pod["name"] = pod.get("name") or name
                pod["ports"] = _ports(pod)
                pod["status"] = (pod.get("desiredStatus") or "RUNNING").upper()
                return pod | {"gpu_type": gpu}
        except OrchestrateError as e:
            last = e
            continue
    raise OrchestrateError(f"no L40S/A40 stock: {last}")


def wait_runtime(pod_id, timeout=240):
    t0 = time.time()
    while time.time() - t0 < timeout:
        for p in list_cleanup_pods():
            if p.get("id") == pod_id and p.get("ports"):
                return p
        time.sleep(6)
    raise OrchestrateError("pod started but SSH ports never appeared")


def ensure(*, create=True, max_new=1):
    """Attach a running subtitle-platform pod, resume keep-1 if stopped, else create one L40S."""
    pods = list_cleanup_pods()
    running = [p for p in pods if p["status"] == "RUNNING" and p.get("ports")]
    if running:
        prefer = next((p for p in running if p["keep"]), running[0])
        return attach(prefer) | {"action": "reused", "created": False}
    running_no_port = [p for p in pods if p["status"] == "RUNNING"]
    if running_no_port:
        p = wait_runtime(running_no_port[0]["id"])
        return attach(p) | {"action": "waited", "created": False}
    stopped = [p for p in pods if p["status"] in ("EXITED", "STOPPED")]
    keep = next((p for p in stopped if p["keep"]), None)
    if keep:
        resume(keep["id"], keep["name"])
        p = wait_runtime(keep["id"])
        return attach(p) | {"action": "resumed", "created": False, "name": keep["name"]}
    if stopped:
        p0 = stopped[0]
        resume(p0["id"], p0["name"])
        p = wait_runtime(p0["id"])
        return attach(p) | {"action": "resumed", "created": False, "name": p0["name"]}
    if not create or int(max_new or 0) < 1:
        raise OrchestrateError(
            "no subtitle-platform-* pod is running; resume keep-1 or raise max new pods"
        )
    stamp = time.strftime("%Y%m%d%H%M")
    name = f"subtitle-platform-auto-{stamp}"
    created = create_l40s(name)
    p = wait_runtime(created["id"])
    bootstrap_minimax(p)
    return attach(p) | {"action": "created", "created": True, "gpu_type": created.get("gpu_type")}


def _ssh_base(host, port, key):
    return [
        "ssh", "-i", key, "-p", str(port),
        "-o", "StrictHostKeyChecking=no", "-o", "BatchMode=yes",
        f"root@{host}",
    ]


def minimax_ready(pod):
    """True when this L40S has the MiniMax venv (python + ready file). Empty autos must not take jobs."""
    name = (pod.get("name") or "").strip()
    if not name.startswith(gpu_pod.ALLOWED_PREFIX):
        return False
    ports = pod.get("ports") or []
    if not ports:
        return False
    key = gpu_pod.materialize_key()
    if not key:
        return False
    dst_host, dst_port = ports[0]["ip"], ports[0]["port"]
    probe = subprocess.run(
        _ssh_base(dst_host, dst_port, key) + [
            "test -x /workspace/stills_batch/env/bin/python && test -f /workspace/stills_batch/ready "
            "&& echo READY || echo NEED"
        ],
        capture_output=True, text=True, timeout=60,
    )
    return probe.returncode == 0 and "READY" in (probe.stdout or "")


def bootstrap_minimax(pod):
    """Install MiniMax on a pod that is not on the baked image (old autos, keep-1 rebuilds).

    Runs minimax_setup.sh on the pod itself so it pulls from GitHub/PyPI/HuggingFace at datacenter speed;
    relaying 3 GB of weights through the website took ~30 min. Never touches Dub pods.
    """
    name = (pod.get("name") or "").strip()
    if not name.startswith(gpu_pod.ALLOWED_PREFIX):
        raise OrchestrateError(f"refusing bootstrap {name!r}")
    ports = pod.get("ports") or []
    if not ports:
        raise OrchestrateError(f"{name} has no SSH yet")
    key = gpu_pod.materialize_key()
    if not key:
        raise OrchestrateError("CLEANUP_GPU_KEY is not set")
    dst_host, dst_port = ports[0]["ip"], ports[0]["port"]
    if minimax_ready(pod):
        return {"ok": True, "action": "already"}
    r = subprocess.run(
        _ssh_base(dst_host, dst_port, key) + [
            "mkdir -p /workspace/stills_batch && cd /workspace/stills_batch "
            "&& rm -rf env model weights ready && cat > setup.sh && bash setup.sh > setup.log 2>&1"
        ],
        input=SETUP.read_bytes(), capture_output=True, timeout=3600,
    )
    if r.returncode:
        tail = subprocess.run(
            _ssh_base(dst_host, dst_port, key) + ["tail -c 400 /workspace/stills_batch/setup.log"],
            capture_output=True, text=True, timeout=60,
        )
        raise OrchestrateError((tail.stdout or r.stderr.decode() or "bootstrap failed")[-400:])
    return {"ok": True, "action": "installed", "to": name}
