#!/usr/bin/env python3
"""Create (or reuse) a CPU serverless endpoint used only for the render tail.

Same cpu5c 8 vCPU / 16 GB image as RUNPOD_CPU_ENDPOINT, workersMax=12.
Whisper/lip/match stay on the original pool (default workersMax=40).
Uses REST v2. Prints ids only, never a key.

    python app/scripts/setup_cpu_render_endpoint.py
    python app/scripts/setup_cpu_render_endpoint.py --workers-max 12 --other-max 40 --write-env
"""
import argparse, json, os, sys, urllib.error, urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from dubstudio import envfile  # noqa: E402

API = "https://api.runpod.io"
NAME = "dubstudio-cpu-render"
IMAGE = "sameer27488/dubstudio-worker:pipeline"


def call(method, path, body=None):
    key = envfile.get("RUNPOD_API_KEY")
    if not key:
        sys.exit("RUNPOD_API_KEY is not set")
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        API + path, data=data, method=method,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                 "User-Agent": "dubstudio/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{method} {path} -> {e.code}: {e.read().decode()[:500]}") from e


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers-max", type=int, default=12)
    ap.add_argument("--other-max", type=int, default=40)
    ap.add_argument("--write-env", action="store_true")
    args = ap.parse_args()
    cpu_id = envfile.get("RUNPOD_CPU_ENDPOINT")
    if not cpu_id:
        sys.exit("RUNPOD_CPU_ENDPOINT is not set")
    src = call("GET", f"/v2/serverless/{cpu_id}")
    cpu = src.get("cpu") or [{"id": "cpu5c", "vcpuCount": 8}]
    print(f"other pool {src['id']} {src.get('name')} workers {src.get('workers')}")
    listed = call("GET", "/v2/serverless")
    eps = listed.get("endpoints") or listed.get("data") or []
    if isinstance(listed, list):
        eps = listed
    render = next((e for e in eps if e.get("name") == NAME), None)
    if not render and envfile.get("RUNPOD_CPU_RENDER_ENDPOINT"):
        try:
            render = call("GET", f"/v2/serverless/{envfile.get('RUNPOD_CPU_RENDER_ENDPOINT')}")
        except Exception:
            render = None
    if render:
        print(f"render pool already there {render['id']}")
        w = render.get("workers") or {}
        if int(w.get("max") or 0) != args.workers_max:
            out = call("PATCH", f"/v2/serverless/{render['id']}",
                       {"workers": {"min": 0, "max": args.workers_max, "idleTimeout": w.get("idleTimeout") or 600}})
            print(f"render workers max {out.get('workers')}")
    else:
        out = call("POST", "/v2/serverless", {
            "name": NAME,
            "type": "QUEUE",
            "image": src.get("image") or IMAGE,
            "disk": int(src.get("disk") or 40),
            "cpu": [{"id": c["id"], "vcpuCount": c["vcpuCount"]} for c in cpu],
            "workers": {"min": 0, "max": args.workers_max, "idleTimeout": 600},
            "scaling": src.get("scaling") or {"type": "QUEUE_DELAY", "queueDelay": 4},
            "timeout": int(src.get("timeout") or 21600000),
            "flashboot": src.get("flashboot") or "OFF",
        })
        print(f"render pool created {out['id']} workers {out.get('workers')}")
        render = out
    ow = (src.get("workers") or {})
    if int(ow.get("max") or 0) != args.other_max:
        out = call("PATCH", f"/v2/serverless/{src['id']}",
                   {"workers": {"min": 0, "max": args.other_max, "idleTimeout": ow.get("idleTimeout") or 600}})
        print(f"other pool workers {out.get('workers')}")
    if args.write_env:
        envfile.write({"RUNPOD_CPU_RENDER_ENDPOINT": render["id"]})
        print("app/.env RUNPOD_CPU_RENDER_ENDPOINT updated")
    else:
        print(f"set RUNPOD_CPU_RENDER_ENDPOINT={render['id']}")


if __name__ == "__main__":
    if os.environ.get("RUNPOD_SKIP_IF_UNSET") and not envfile.get("RUNPOD_API_KEY"):
        print("no RUNPOD_API_KEY; skip")
        sys.exit(0)
    main()
