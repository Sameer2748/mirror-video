"""Attach an existing subtitle-platform-* RunPod box. Never provision or target other pods."""
from __future__ import annotations

import os
import subprocess
import threading
from pathlib import Path

from .. import envfile

ALLOWED_PREFIX = "subtitle-platform-"
_tls = threading.local()


def bind(overlay: dict | None):
    """This thread talks to one L40S. Overlay host/port/name; key stays the cleanup SSH key."""
    _tls.overlay = dict(overlay or {})


def unbind():
    _tls.overlay = None


def _truthy(v):
    return str(v or "").strip().lower() in ("1", "true", "yes", "on")


def materialize_key():
    """Render has the PEM in CLEANUP_GPU_KEY_PEM; Mac has a file path in CLEANUP_GPU_KEY."""
    pem = (envfile.get("CLEANUP_GPU_KEY_PEM") or "").replace("\\n", "\n").strip()
    path = (envfile.get("CLEANUP_GPU_KEY") or "").strip()
    if pem:
        dest = Path(path) if path and not path.startswith("-----") else Path("/var/tmp/cleanup_gpu_ed25519")
        dest.parent.mkdir(parents=True, exist_ok=True)
        body = pem if pem.endswith("\n") else pem + "\n"
        if not dest.is_file() or dest.read_text() != body:
            dest.write_text(body)
            os.chmod(dest, 0o600)
        os.environ["CLEANUP_GPU_KEY"] = str(dest)
        return str(dest)
    return path


def config():
    name = (envfile.get("CLEANUP_GPU_NAME") or "").strip()
    c = {
        "enabled": _truthy(envfile.get("CLEANUP_GPU")),
        "name": name,
        "host": (envfile.get("CLEANUP_GPU_HOST") or "").strip(),
        "port": int(envfile.get("CLEANUP_GPU_PORT") or "22"),
        "user": (envfile.get("CLEANUP_GPU_USER") or "root").strip(),
        "key": materialize_key(),
        "workdir": (envfile.get("CLEANUP_GPU_WORKDIR") or "/workspace/stills_batch").strip(),
    }
    ov = getattr(_tls, "overlay", None) or {}
    for k, v in ov.items():
        if v is None or v == "":
            continue
        if k == "port":
            c[k] = int(v)
        elif k == "enabled":
            c[k] = bool(v) if not isinstance(v, str) else _truthy(v)
        else:
            c[k] = v
    if ov.get("name") or ov.get("host"):
        c["enabled"] = True
    return c


def attached():
    c = config()
    if not c["enabled"] or not c["host"] or not c["key"] or not c["name"]:
        return False
    return c["name"].startswith(ALLOWED_PREFIX) and Path(c["key"]).is_file()


def public():
    c = config()
    return {
        "attached": attached(),
        "name": c["name"] if attached() else "",
        "prefix_ok": c["name"].startswith(ALLOWED_PREFIX) if c["name"] else False,
    }


def assert_safe(c=None):
    c = c or config()
    if not c["name"].startswith(ALLOWED_PREFIX):
        raise RuntimeError(f"refusing GPU pod {c['name']!r}: only {ALLOWED_PREFIX}* is allowed")
    if not c["host"] or not c["key"]:
        raise RuntimeError("CLEANUP_GPU_HOST and CLEANUP_GPU_KEY are required")
    if not Path(c["key"]).is_file():
        raise RuntimeError("CLEANUP_GPU_KEY is not a file")


def ssh(cmd: str, timeout=3600):
    c = config()
    assert_safe(c)
    args = [
        "ssh", "-i", c["key"], "-p", str(c["port"]),
        "-o", "StrictHostKeyChecking=no", "-o", "BatchMode=yes",
        f"{c['user']}@{c['host']}", cmd,
    ]
    r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if r.returncode:
        raise RuntimeError((r.stderr or r.stdout or "ssh failed")[-800:])
    return r.stdout


def scp_to(local: Path, remote: str, timeout=1800):
    c = config()
    assert_safe(c)
    args = ["scp", "-i", c["key"], "-P", str(c["port"]), "-o", "StrictHostKeyChecking=no",
            str(local), f"{c['user']}@{c['host']}:{remote}"]
    r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if r.returncode:
        raise RuntimeError((r.stderr or r.stdout or "scp to pod failed")[-800:])


def scp_from(remote: str, local: Path, timeout=1800):
    c = config()
    assert_safe(c)
    local.mkdir(parents=True, exist_ok=True)
    args = ["scp", "-i", c["key"], "-P", str(c["port"]), "-o", "StrictHostKeyChecking=no", "-r",
            f"{c['user']}@{c['host']}:{remote}", str(local)]
    r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if r.returncode:
        raise RuntimeError((r.stderr or r.stdout or "scp from pod failed")[-800:])
