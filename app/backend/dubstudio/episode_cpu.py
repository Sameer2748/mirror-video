"""One episode on one CPU, steps in order. Face map is the only step that leaves for a GPU.

The live queue keeps the split visits. An episode listed in DUBSTUDIO_ONE_CPU_EP, or in
R2 ops/one_cpu_episodes.txt (one id per line), takes this path instead.
"""
from __future__ import annotations

import time
from pathlib import Path

from . import cloud, envfile, storage

_CACHE = (0.0, frozenset())
_WAIT = (
    "import os, sys, time, urllib.request\n"
    "path, url, secs = sys.argv[1], sys.argv[2], float(sys.argv[3])\n"
    "end = time.time() + secs\n"
    "print('WAITING ' + os.path.basename(path), flush=True)\n"
    "while time.time() < end:\n"
    "    if os.path.isfile(path) and os.path.getsize(path) > 2:\n"
    "        raise SystemExit(0)\n"
    "    try:\n"
    "        urllib.request.urlretrieve(url, path)\n"
    "    except Exception as exc:\n"
    "        print('poll ' + str(exc), flush=True)\n"
    "    if os.path.isfile(path) and os.path.getsize(path) > 2:\n"
    "        raise SystemExit(0)\n"
    "    time.sleep(20)\n"
    "raise SystemExit(1)\n"
)


def episode_ids():
    """Episode ids that run every CPU step on one box. Cached for a few seconds."""
    global _CACHE
    now = time.time()
    if now - _CACHE[0] < 15:
        return _CACHE[1]
    ids = set()
    raw = envfile.get("DUBSTUDIO_ONE_CPU_EP") or ""
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if part.isdigit():
            ids.add(int(part))
    if storage.configured():
        try:
            dest = Path("/tmp/one_cpu_episodes.txt")
            storage.download("ops/one_cpu_episodes.txt", dest)
            for line in dest.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line.isdigit():
                    ids.add(int(line))
        except Exception:
            pass
    _CACHE = (now, frozenset(ids))
    return _CACHE[1]


def _wait(rel, url):
    return ["{py}", "-c", _WAIT, "{WORK}/" + rel, url, "10800"]


def commands(runner, j):
    """[(name, cmd), ...] for one rented CPU, in plan order, with waits where a person or the GPU acts.

    `covered` are the steps this CPU runs itself, so the scheduler must not also send them.
    """
    show, ep, assets = runner.episode_context(j["episode_id"])
    ctx = (j.get("params") or {}).get("ctx") or {}
    work = Path(ctx.get("W") or ep["work_dir"])
    rows = runner.db.q(
        "SELECT * FROM jobs WHERE episode_id=? AND run=? ORDER BY ord",
        (j["episode_id"], j["run"]))
    by = {r["step"]: r for r in rows}
    named, covered, order = [], [], []
    tail_done = False

    def add(name, cmd):
        named.append((name, cmd))
        order.append(name)
        if not str(name).startswith("wait_"):
            covered.append(name)

    for sj in rows:
        step = sj["step"]
        if sj["status"] in ("done", "skipped"):
            continue
        if step in ("fetch", "ingest", "notes", "publish", "cleanup"):
            continue
        if tail_done and step in (
            "render", "verify", "bookends", "trans_plan", "transitions", "subs_dub", "subs_en",
            "dynsrt", "scene_sheet", "qc", "check", "translate",
        ):
            continue
        if step == "proxy":
            for item in runner._proxy_visit_cmds(sj, assets):
                add(item[0], item[1])
            continue
        if step == "sharpness":
            add(*runner._sharpness_visit_cmd(sj))
            continue
        if step == "merged":
            add("merged", runner._expand(cloud.MERGED_CMD))
            continue
        if step == "lip_gpu" and not (sj.get("params") or {}).get("cmd"):
            add("lip_gpu", ["{py}", "{scripts}/lipgpu.py", "--video", assets.get("src_video") or "",
                            "--out-dir", "{WORK}/lips_nets"])
            continue
        if step == "story_beat":
            url = storage.presign(storage.work_key(show, ep, "story_beat.json"), cloud.SIGN_S)
            add("wait_story_beat", _wait("story_beat.json", url))
            continue
        if step == "decisions":
            url = storage.presign(storage.work_key(show, ep, "spec.py"), cloud.SIGN_S)
            add("wait_decisions", _wait("spec.py", url))
            continue
        if step == "review":
            url = storage.presign(storage.work_key(show, ep, "review_ok.json"), cloud.SIGN_S)
            add("wait_review", _wait("review_ok.json", url))
            continue
        if step == "facemap":
            url = storage.presign(storage.work_key(show, ep, "broll_library/face_map.json"), cloud.SIGN_S)
            add("wait_facemap", _wait("broll_library/face_map.json", url))
            continue
        if step == "scene_edit":
            script = cloud.stage_scene(work)
            library = ctx.get("library_dir") or str(work / "broll_library")
            add("scene_edit", [str(runner_py()), str(script), str(work), str(library)])
            continue
        if step == "use_scene":
            app_root = work / "_app"
            add("use_scene", [
                "{py}", "-c",
                "import sys; sys.path.insert(0, sys.argv[1]); "
                "from dubstudio.pipeline.apply_scene import apply; "
                "n = apply(sys.argv[2]); "
                "print('the scene edit is the edit list: %s pieces' % n)",
                str(app_root), str(work)])
            continue
        if step == "render":
            tail, _mark = _tail(runner, j, by, work, show, ep)
            for name, cmd in tail:
                add(name, cmd)
            tail_done = True
            continue
        cmd = (sj.get("params") or {}).get("cmd")
        if not cmd:
            continue
        if step == "translate" and runner._translate_needs_dynsrt(sj):
            continue
        add(step, runner._expand(cmd))
    return named, covered, order


def runner_py():
    from .config import cfg
    return getattr(cfg, "pipeline_python", None) or "{py}"


def _tail(runner, j, by, work, show, ep):
    named, _mark = runner._tail_commands(j, by, work)
    named = list(named)
    tr = by.get("translate")
    if tr and tr["status"] not in ("done", "skipped") and runner._translate_needs_dynsrt(tr) and (tr["params"] or {}).get("cmd"):
        item = runner._translate_visit_cmd(tr, runner._expand(tr["params"]["cmd"]))
        named.append(item)
    extra, _jobs = runner._tail_closing(show, ep, by)
    named.extend(extra)
    return named, []


def finished_names(order, covered, status_text):
    """Steps the CPU has already passed, from the status line it uploads."""
    cur = (status_text or "").strip()
    if cur.startswith("STEP "):
        cur = cur[5:].strip()
    if cur not in order:
        return []
    before = order[:order.index(cur)]
    return [n for n in before if n in covered]
