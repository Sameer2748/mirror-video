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
# Face map runs on a GPU, which can only see files in R2. The lip scan and the library
# just wrote those files on this CPU. Upload them before waiting, or the GPU never starts.
_HANDOFF_WAIT = (
    "import os, sys, time, tarfile, urllib.request\n"
    "path, url, secs, put, work = sys.argv[1], sys.argv[2], float(sys.argv[3]), sys.argv[4], sys.argv[5]\n"
    "buf = os.path.join(work, '_facemap_handoff.tar.gz')\n"
    "try:\n"
    "    with tarfile.open(buf, 'w:gz') as tar:\n"
    "        for rel in ('lips_nets', 'broll_library/broll_library.json', 'sentences_src.json'):\n"
    "            src = os.path.join(work, rel)\n"
    "            if os.path.isdir(src):\n"
    "                for root, dirs, names in os.walk(src):\n"
    "                    for name in names:\n"
    "                        if name.endswith('.json'):\n"
    "                            fp = os.path.join(root, name)\n"
    "                            tar.add(fp, arcname=os.path.relpath(fp, work))\n"
    "            elif os.path.isfile(src):\n"
    "                tar.add(src, arcname=rel)\n"
    "    data = open(buf, 'rb').read()\n"
    "    req = urllib.request.Request(put, data=data, method='PUT')\n"
    "    urllib.request.urlopen(req, timeout=180).read()\n"
    "    print('HANDOFF uploaded %s bytes' % len(data), flush=True)\n"
    "except Exception as exc:\n"
    "    print('HANDOFF ' + str(exc), flush=True)\n"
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
HANDOFF_NAME = "facemap_handoff.tar.gz"
EDIT_LIST_NAME = "edit_list_handoff.tar.gz"
# The editor opens from these. They are written on the CPU and are not in the face-map upload.
EDIT_LIST_FILES = (
    "manifest_groups.json",
    "manifest_groups.auto.json",
    "manifest_groups.grouping.json",
    "rows.json",
    "manifest.json",
    "config.json",
    "prep.json",
)


# These read the picture `render` / `bookends` wrote on the same machine.
REBUILD_STEPS = ("verify", "bookends", "trans_plan", "transitions", "subs_dub", "subs_en")


def one_cpu_on():
    """True when every episode uses one CPU. DUBSTUDIO_ONE_CPU=1."""
    return envfile.flag("DUBSTUDIO_ONE_CPU", False)


def episode_ids():
    """Explicit episode ids. Cached for a few seconds. Ignored when one_cpu_on()."""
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
    _CACHE = (now, frozenset(ids))
    return _CACHE[1]


def wants(episode_id):
    """This episode runs its CPU steps as one job, using the same scripts the live steps ship."""
    if one_cpu_on():
        return True
    return int(episode_id) in episode_ids()


def _wait(rel, url):
    return ["{py}", "-c", _WAIT, "{WORK}/" + rel, url, "10800"]


# Matching can leave a stub spec.py on the CPU. Do not treat that as the covering file:
# always GET spec.py and decisions.json from R2, then cover leftover Case A / unmatched rows
# before the sheet. BOD DE-US 1 failed here with an incomplete local spec.
_DECISIONS_WAIT = (
    "import os, sys, time, urllib.request\n"
    "spec, spec_url, secs, dec_path, dec_url = sys.argv[1], sys.argv[2], float(sys.argv[3]), sys.argv[4], sys.argv[5]\n"
    "end = time.time() + secs\n"
    "print('WAITING spec.py', flush=True)\n"
    "got = False\n"
    "while time.time() < end:\n"
    "    for path, url in ((spec, spec_url), (dec_path, dec_url)):\n"
    "        try:\n"
    "            urllib.request.urlretrieve(url, path + '.part')\n"
    "            os.replace(path + '.part', path)\n"
    "        except Exception as exc:\n"
    "            print('poll ' + os.path.basename(path) + ' ' + str(exc), flush=True)\n"
    "    if os.path.isfile(spec) and os.path.getsize(spec) > 2:\n"
    "        got = True\n"
    "        break\n"
    "    time.sleep(20)\n"
    "if not got:\n"
    "    raise SystemExit(1)\n"
    "app = os.path.join(os.path.dirname(spec), '_app')\n"
    "if os.path.isdir(app):\n"
    "    sys.path.insert(0, app)\n"
    "    try:\n"
    "        from dubstudio.pipeline import decisions as dec\n"
    "        work = os.path.dirname(spec)\n"
    "        n = dec.cover_flagged(work) or []\n"
    "        print('covered %s leftover row(s)' % len(n), flush=True)\n"
    "        dec.refresh_spec(work)\n"
    "        print('repaired %s shared-footage pair(s)' % dec.repair_shared(work), flush=True)\n"
    "        miss = dec.missing(work) or []\n"
    "        if miss:\n"
    "            print('decisions still missing %s' % (miss[:20],), flush=True)\n"
    "            raise SystemExit(1)\n"
    "    except SystemExit:\n"
    "        raise\n"
    "    except Exception as exc:\n"
    "        print('cover ' + str(exc), flush=True)\n"
    "raise SystemExit(0)\n"
)


# A retry starts at `sheet`, after the wait above. The copy it carries can be the one `sheet` refused last time.
_REPAIR_DECISIONS = (
    "import os, sys\n"
    "work = sys.argv[1]\n"
    "sys.path.insert(0, os.path.join(work, '_app'))\n"
    "try:\n"
    "    from dubstudio.pipeline import decisions as dec\n"
    "    print('repaired %s shared-footage pair(s)' % dec.repair_shared(work), flush=True)\n"
    "except Exception as exc:\n"
    "    print('repair ' + str(exc), flush=True)\n"
)


def _wait_decisions(spec_url, dec_url):
    return ["{py}", "-c", _DECISIONS_WAIT, "{WORK}/spec.py", spec_url, "10800",
            "{WORK}/decisions.json", dec_url]


def _wait_facemap(get_url, put_url):
    return ["{py}", "-c", _HANDOFF_WAIT, "{WORK}/broll_library/face_map.json",
            get_url, "10800", put_url, "{WORK}"]


_EDIT_WAIT = (
    "import os, sys, time, tarfile, urllib.request\n"
    "path, url, secs, put, work = sys.argv[1], sys.argv[2], float(sys.argv[3]), sys.argv[4], sys.argv[5]\n"
    "rels = sys.argv[6:]\n"
    "buf = os.path.join(work, '_edit_list_handoff.tar.gz')\n"
    "try:\n"
    "    with tarfile.open(buf, 'w:gz') as tar:\n"
    "        n = 0\n"
    "        for rel in rels:\n"
    "            src = os.path.join(work, rel)\n"
    "            if os.path.isfile(src):\n"
    "                tar.add(src, arcname=rel)\n"
    "                n += 1\n"
    "    data = open(buf, 'rb').read()\n"
    "    req = urllib.request.Request(put, data=data, method='PUT')\n"
    "    urllib.request.urlopen(req, timeout=180).read()\n"
    "    print('EDITLIST uploaded %s files %s bytes' % (n, len(data)), flush=True)\n"
    "except Exception as exc:\n"
    "    print('EDITLIST ' + str(exc), flush=True)\n"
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


def _wait_review(get_url, put_url):
    return ["{py}", "-c", _EDIT_WAIT, "{WORK}/review_ok.json", get_url, "10800", put_url, "{WORK}",
            *EDIT_LIST_FILES]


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
        if sj["status"] in ("done", "skipped", "failed", "cancelled"):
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
                            "--out-dir", "{WORK}/lips_nets",
                            "--talknet", "/opt/dubstudio/third_party/TalkNet-ASD"])
            continue
        if step == "story_beat":
            url = storage.presign(storage.work_key(show, ep, "story_beat.json"), cloud.SIGN_S)
            add("wait_story_beat", _wait("story_beat.json", url))
            continue
        if step == "decisions":
            spec_url = storage.presign(storage.work_key(show, ep, "spec.py"), cloud.SIGN_S)
            dec_url = storage.presign(storage.work_key(show, ep, "decisions.json"), cloud.SIGN_S)
            add("wait_decisions", _wait_decisions(spec_url, dec_url))
            continue
        if step == "review":
            # Translate is its own step after fast trim. Do not run it inside this wait.
            url = storage.presign(storage.work_key(show, ep, "review_ok.json"), cloud.SIGN_S)
            put = storage.presign(storage.work_key(show, ep, EDIT_LIST_NAME), cloud.SIGN_S, method="PUT")
            add("wait_review", _wait_review(url, put))
            continue
        if step == "facemap":
            url = storage.presign(storage.work_key(show, ep, "broll_library/face_map.json"), cloud.SIGN_S)
            put = storage.presign(storage.work_key(show, ep, HANDOFF_NAME), cloud.SIGN_S, method="PUT")
            add("wait_facemap", _wait_facemap(url, put))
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
        if step in REBUILD_STEPS and (by.get("render") or {}).get("status") in ("done", "skipped"):
            # Render is ticked, but its picture was only on the machine that is gone now. Packing this step alone
            # found nothing (BTR FR 120: "no rendered video") or, worse, took the finished video from the last render
            # as its input (TBK stills 201: effects twice, subtitles early, 0.4 s of sound).
            tail, _mark = _tail(runner, sj, by, work, show, ep)       # starts at render when the picture is gone
            for name, cmd in tail:
                add(name, cmd)
            tail_done = True
            continue
        if step == "render":
            # `j` is the one-CPU head (mksrt_dub). The tail must start from the
            # render row or _tail_commands never enters CHAIN and QC runs with
            # no videos (BOD ep2/7/20/30/34).
            tail, _mark = _tail(runner, sj, by, work, show, ep)
            for name, cmd in tail:
                add(name, cmd)
            tail_done = True
            continue
        cmd = (sj.get("params") or {}).get("cmd")
        if not cmd:
            continue
        if step == "sheet" and "wait_decisions" not in order:
            named.append(("repair_decisions", ["{py}", "-c", _REPAIR_DECISIONS, "{WORK}"]))
            order.append("repair_decisions")
        if step == "check":
            # Check failed on BOD with masters already in R2 because sheet_out was None and
            # the mapping xlsx was never PUT. Rebuild the sheet on this same visit, then check.
            _add_sheet_if_mapping_missing(runner, add, by, show, ep)
            packed = runner._expand(cmd)
            if envfile.skip_en_subs():
                packed = runner._cmd_without_en_subs("check", packed)
            add(step, packed)
            continue
        if step == "translate":
            if runner._translate_needs_dynsrt(sj):
                # Dynamic cards are built on the render tail. This translate rides with them.
                continue
            add(*runner._translate_visit_cmd(sj, runner._expand(cmd)))
            continue
        if step == "bookends" and envfile.skip_bookends():
            continue
        if step == "subs_en" and envfile.skip_en_subs():
            continue
        packed = runner._expand(cmd)
        if envfile.skip_en_subs() and step in ("qc", "check"):
            packed = runner._cmd_without_en_subs(step, packed)
        add(step, packed)
    return named, covered, order


def _add_sheet_if_mapping_missing(runner, add, by, show, ep):
    """A check-only retry has no mapping in R2; run sheet on this visit so check can see it."""
    sh = by.get("sheet") or {}
    cmd = (sh.get("params") or {}).get("cmd")
    if not cmd:
        return
    try:
        from . import presets
        nm = presets.names(show["code"], ep["number"], show.get("profile") or {})
        name = nm.get("mapping")
        if name and storage.head(storage.out_key(show, ep, name)):
            return
    except Exception:
        pass
    add("sheet", runner._expand(cmd))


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
    if cur.startswith("STEP ") or cur.startswith("FAIL "):
        cur = cur.split(" ", 1)[1].strip()
    if cur not in order:
        return []
    before = order[:order.index(cur)]
    return [n for n in before if n in covered]
