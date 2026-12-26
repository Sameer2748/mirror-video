"""Run a pipeline step on rented machines instead of this one (RunPod serverless, docs/09).

A job is one step -- or one piece of a long step -- of one episode:

    {"step": "lip_scan", "inputs": {"video": <signed GET>}, "args": {"range": [0, 15]},
     "outputs": {"result": <signed PUT>}}

Two images, and the app picks the endpoint rather than the image name:

  sameer27488/dubstudio-worker:pipeline   CPU. Lip scan, Whisper, match/cut on RUNPOD_CPU_ENDPOINT.
  sameer27488/dubstudio-worker:pipeline   CPU render tail on RUNPOD_CPU_RENDER_ENDPOINT (optional second pool).
  sameer27488/dubstudio-worker:face-gpu    CUDA 13. Face map only (InsightFace buffalo_l + yolo26l). On RUNPOD_GPU_ENDPOINT.

Nothing is downloaded while a job runs. **No key ever leaves this machine** unless CLOUD_AI is on, and then only the
OpenRouter key, for the steps that ask Claude to name a face. The worker otherwise gets signed links that expire.
The endpoint keeps no workers when the queue is empty and starts more when it grows, so a long step is split
into pieces that run side by side -- which is the only parallelism that helps (measured: several processes on ONE
machine are slower than one, because the lip scan is CPU-bound).

Settings (app/.env):
  RUNPOD_API_KEY        the account key
  RUNPOD_CPU_ENDPOINT   the CPU image endpoint (Whisper, lip, match, cut)
  RUNPOD_CPU_RENDER_ENDPOINT  optional second CPU pool used only for the render tail
  RUNPOD_GPU_ENDPOINT   the face-gpu image endpoint
  CLOUD_STEPS           which steps go to the cloud, e.g. "lip_gpu,mksrt_src,mksrt_dub,facemap"
                        "match", "cut", "scene" and "tail" are whole visits (one machine each); "all" is every visit
  CLOUD_PIECES          how many pieces a long step is split into (default 8)
"""
import json, re, shutil, tarfile, threading, time, uuid, urllib.error, urllib.request
from pathlib import Path

from . import envfile, storage

API = "https://api.runpod.ai/v2"
PIECE_SECONDS = 15.0        # lipgpu's own piece size: keep it, so the cloud writes the same files
UA = "dubstudio/1.0"


# ---------------- settings ----------------
def endpoint(kind="cpu"):
    return envfile.get(f"RUNPOD_{kind.upper()}_ENDPOINT")


def available(kind="cpu"):
    return bool(envfile.get("RUNPOD_API_KEY") and endpoint(kind))


def steps():
    """The steps the owner has moved to the cloud ("lip_gpu,render" or "all")."""
    raw = (envfile.get("CLOUD_STEPS", "") or "").strip()
    return {s.strip() for s in raw.split(",") if s.strip()}


# These ask Claude. On a rented machine that means sending it an OpenRouter key, which is the owner's call, not
# ours -- so unless CLOUD_AI is on they stay here. Running them in the cloud without a key does not fail: it
# quietly gives a *worse* answer (facemap: "groups without a clear vote stay 'unknown'"), and a quietly worse
# answer is the thing to avoid. The scene edit is the same kind of call.
NEEDS_AI_KEY = {"facemap", "qc", "library", "scene_edit"}

# The render tail chains **big videos**: `render` writes the cut, `verify` measures it, `bookends` makes the clean
# master from it, `transitions` reads that, `subs` burns captions onto it, `qc` and `check` look at all three. Each
# step reads the previous step's multi-GB file, and the work folder records where it is. One step per rented
# machine therefore does not work: the machine that runs `verify` is not the machine that ran `render`, and the
# file would have to travel up and down -- gigabytes each way, per step. That chain belongs on ONE machine.
# Videos stay out of the work tar. JSON is usually a few kB, but prep.json carries the full sim matrix
# (~300×300 Spanish rows is already over 1 MB) and must still travel — mkdec opens /work/prep.json by
# directory, not as a signed GET.
#
# Individual tail steps stay refused (`enabled_for` is False). They go together via `run_chain` when the owner
# asks for them (`CLOUD_STEPS` includes `all`, `tail`, `render` or `render_tail`). `trans_plan`, dynamic cards
# and the final check ride on that same CPU so Render never ffprobes masters. `qc` still needs CLOUD_AI.
ONE_MACHINE = {"render", "verify", "bookends", "trans_plan", "transitions", "subs_dub", "subs_en",
               "check", "dynsrt", "scene_sheet", "qc"}
CHAIN = ("render", "verify", "bookends", "trans_plan", "transitions", "subs_dub", "subs_en")
CHAIN_NAMES = {"all", "tail", "render", "render_tail"}
# Website-only: never rent a box. Render already uploaded masters; notes/publish/cleanup
# used to wait for PACK_AT_ONCE / cpu_slots and parked the next episode.
WEBSITE_ONLY = {"fetch", "ingest", "story_beat", "merged", "decisions", "review",
                "notes", "publish", "cleanup", "scene_sheet"}
# Visit A: Whisper → matching, then preview, sharpness, translation. Decision pause stays on the website.
# Lip scan stays parallel from ingest (8 CPUs). Stitch order is unchanged; these only share one rented box.
# Visit B: sheet → library (face map is GPU, parallel after library). Then scene → fast trim on one CPU.
# Visit C: render → check on one CPU (videos never hop back to Render).
SCRIPT_CHAIN = ("mksrt_dub", "mksrt_src", "words_dub", "sentences_dub", "words_src", "sentences_src", "analyze", "merged",
                "proxy", "sharpness", "translate")
MATCH_CHAIN = SCRIPT_CHAIN
CUT_CHAIN = ("sheet", "manifest", "lipsync", "groups", "library")
SCENE_CHAIN = ("scene_edit", "use_scene", "fast_trim")
# `sh`, not `/bin/sh`: an absolute path that exists on this machine is uploaded as a file, and the worker
# then tries to execute that file.
MERGED_CMD = ["sh", "-c", "{PY} {SCRIPTS}/merged.py {WORK} 95 > {WORK}/merged.txt"]


def ai_key_allowed():
    return envfile.flag("CLOUD_AI", False)


def capable(step):
    """Can this step run on its own, on a machine that has only the episode's files and the small work files?"""
    if step in ONE_MACHINE:
        return False
    return step not in NEEDS_AI_KEY or ai_key_allowed()


# The face map runs on its own CUDA image (`app/worker/Dockerfile.gpu`): the CPU pipeline image has no insightface
# or ultralytics, so without a GPU endpoint the face map stays here rather than failing on a worker.
GPU_STEPS = {"facemap"}
# Render tail + a later QC/check retry. Match/cut/lip stay on RUNPOD_CPU_ENDPOINT.
RENDER_KIND_STEPS = set(ONE_MACHINE) | set(CHAIN) | {"dynsrt"}


def cpu_pools_split():
    """True when render has its own RunPod CPU endpoint (12 boxes), not a slice of the other pool."""
    return available("cpu_render")


def kind_for(step):
    if step in GPU_STEPS:
        return "gpu"
    if cpu_pools_split() and step in RENDER_KIND_STEPS:
        return "cpu_render"
    return "cpu"


def farm_lane(step, resource=None):
    """Which farm an episode's live step belongs to. None = no rented box (publish, review).

    Without a split render pool, encode tails share the other-CPU episode cap.
    """
    if not step or step in WEBSITE_ONLY:
        return None
    if step in GPU_STEPS or resource == "gpu" or kind_for(step) == "gpu":
        return "gpu"
    if kind_for(step) == "cpu_render":
        return "render"
    return "other"


def is_cpu_kind(kind):
    return kind in ("cpu", "cpu_render")


def stretch(name):
    """One named visit is on: match, cut, scene, or the render tail. "all" means every visit."""
    if name == "tail":
        return chain_wanted()
    if not available("cpu"):
        return False
    want = steps()
    if name == "scene":
        return "scene" in want or "scene_edit" in want or "all" in want
    return name in want or "all" in want


def claimed_by_stretch(step):
    """This step rides inside a visit, so it is not also sent as its own job."""
    if step in MATCH_CHAIN and _visit_on("match"):
        return True
    if step in CUT_CHAIN and _visit_on("cut"):
        if step == "library" and not ai_key_allowed():
            return False
        return True
    if step == "captions" and _visit_on("cut"):
        return True
    if step in SCENE_CHAIN and stretch("scene") and ai_key_allowed():
        return True
    if step in ("dynsrt", "qc", "scene_sheet", "check") and chain_wanted():
        return True
    if step in CHAIN and chain_wanted():
        return True
    return False


def _visit_on(name):
    """Like `stretch`, but it does not ask `enabled_for` (that calls back into here)."""
    if not available("cpu"):
        return False
    want = steps()
    return name in want or "all" in want


def enabled_for(step, kind=None):
    """`CLOUD_STEPS` asks; `capable` decides. A step that belongs to a visit is not also sent on its own.
    "all" means every visit, not "try the render one step at a time and fail at the videos"."""
    if claimed_by_stretch(step):
        return False
    want = steps()
    named = ("all" in want or step in want or (step == "scene_edit" and "scene" in want)
             or (step == "dynsrt" and chain_wanted()))
    if not named or not capable(step):
        return False
    return available(kind or kind_for(step))


def chain_wanted(kind="cpu"):
    """The render tail as one job on one machine. Individual tail steps stay refused."""
    want = steps()
    return available(kind) and bool(want & CHAIN_NAMES)


def pieces():
    return max(1, envfile.number("CLOUD_PIECES", 8))


def holds_cpu_machine(step):
    """True when this website job is (or will be) a rented CPU box, including lip pieces.

    Lip is planned as resource `none` so it does not eat cpu_slots, but it still occupies RunPod.
    One episode must not also send Whisper/proxy/translate while that is happening."""
    if step in WEBSITE_ONLY:
        return False
    if step in ("lip_gpu", "lip_mesh", "lip_merge"):
        return True
    k = kind_for(step)
    if k == "cpu_render":
        return True
    if claimed_by_stretch(step) and is_cpu_kind(k):
        return True
    return bool(enabled_for(step) and is_cpu_kind(k))


def lip_episode_budget(cpu_slots=None, n_pieces=None):
    """How many episodes may run the 8-piece lip scan at once.

    DUBSTUDIO_LIP_MAX_EPISODES is the cap (live is 5). 0 uses cpu_slots/8 only.
    Do not clamp the env cap by slots/8 — that kept LIP_MAX=5 at 3 when slots were 30.

    Split pools: also leave DUBSTUDIO_OTHER_RESERVE boxes on the 40-CPU pool for
    sheet/match (default 16 → at most 3 lips). 5×8 ate the whole other pool and
    278 sheet episodes sat idle next to 3 free workers.
    """
    slots = int(cpu_slots if cpu_slots is not None else envfile.number("DUBSTUDIO_CPU_SLOTS", 8))
    n = int(n_pieces if n_pieces is not None else pieces())
    by_slots = max(1, slots // max(1, n))
    cap = int(envfile.number("DUBSTUDIO_LIP_MAX_EPISODES", 2))
    if cap <= 0:
        return by_slots
    cap = max(1, cap)
    if cpu_pools_split():
        other = max(1, int(envfile.number("DUBSTUDIO_CPU_WORKERS", 40)))
        reserve = max(0, int(envfile.number("DUBSTUDIO_OTHER_RESERVE", 16)))
        by_headroom = max(1, (other - reserve) // max(1, n))
        return min(cap, by_headroom)
    return cap


def cpu_job_weight(step):
    """How many rented CPUs this website job will occupy. Lip is 8 pieces; everything else is 1 box."""
    return pieces() if step == "lip_gpu" else 1


def waiting_on_rented_cpu(message):
    """Website 'running' but the box is already RunPod's. Must not consume cpu_slots (P8)."""
    m = (message or "").lower()
    return "waiting for a free machine" in m or "on a machine" in m or "on one rented" in m


def cpu_send_weight(step, message=""):
    """Slots this job still holds against NEW sends.

    Lip is 8 while we are packing it. Once it is waiting on RunPod or on a box, those
    slots must free (P8) — otherwise 2–3 lip episodes reserve 16–24 and renders never start,
    while the dashboard still shows ~8 workers actually running."""
    if waiting_on_rented_cpu(message):
        return 0
    return cpu_job_weight(step)


def cpu_farm():
    """How many boxes each CPU pool may take.

    Split (RUNPOD_CPU_RENDER_ENDPOINT set): 40 other + 12 render, no shared reserve.
    One pool: other vs render_max with optional borrow of the render slice.
    """
    if cpu_pools_split():
        other = max(1, int(envfile.number("DUBSTUDIO_CPU_WORKERS", 40)))
        render_max = max(1, int(envfile.number("DUBSTUDIO_RENDER_MAX", 12)))
        return {"workers": other + render_max, "render_max": render_max, "reserve": 0, "borrow": 0,
                "other": other, "split": True}
    workers = max(1, int(envfile.number("DUBSTUDIO_CPU_WORKERS", 55)))
    render_max = max(1, int(envfile.number("DUBSTUDIO_RENDER_MAX", 25)))
    reserve = max(0, int(envfile.number("DUBSTUDIO_RENDER_RESERVE", 10)))
    borrow = max(0, int(envfile.number("DUBSTUDIO_RENDER_BORROW", 15)))
    render_max = min(render_max, workers)
    reserve = min(reserve, render_max)
    borrow = min(borrow, max(0, render_max - reserve))
    return {"workers": workers, "render_max": render_max, "reserve": reserve, "borrow": borrow,
            "other": workers - render_max, "split": False}


def lip_boxes_from_message(message, n_pieces=None):
    """How many of this lip scan's 8 machines are actually executing.

    Counting every running lip_gpu as 8 (cpu_job_weight) made 5 lips look like 40
    busy boxes while only ~9 tickets were IN_PROGRESS, so sheet/render never sent.
    """
    n = int(n_pieces if n_pieces is not None else pieces())
    low = (message or "").lower()
    numbered = re.search(r"(\d+)\s+on a machine", low)
    if numbered:
        return max(0, min(n, int(numbered.group(1))))
    if "waiting for a free machine" in low and "on a machine" not in low:
        return 0
    frac = re.search(r"(\d+)\s+of\s+(\d+)\s+pieces", low)
    if frac and "on a machine" in low:
        done, total = int(frac.group(1)), int(frac.group(2))
        return max(0, min(n, total - done))
    if "on a machine" in low or "on one rented" in low:
        return n
    return n


def cpu_boxes_in_use(jobs):
    """Real boxes occupied now. A lip scan counts pieces on a machine, not always 8."""
    try:
        ghosts_cpu = farm_has_no_workers(health_cached("cpu"))
    except Exception:
        ghosts_cpu = False
    ghosts_render = ghosts_cpu
    if cpu_pools_split():
        try:
            ghosts_render = farm_has_no_workers(health_cached("cpu_render"))
        except Exception:
            ghosts_render = False
    render = other = 0
    for o in jobs or []:
        if o.get("status") != "running" or not holds_cpu_machine(o.get("step")):
            continue
        k = kind_for(o.get("step"))
        ghosts = ghosts_render if k == "cpu_render" else ghosts_cpu
        if ghosts and waiting_on_rented_cpu(o.get("message")):
            continue
        if o.get("step") == "lip_gpu":
            w = lip_boxes_from_message(o.get("message"))
        else:
            w = cpu_job_weight(o.get("step"))
        if k == "cpu_render" or o.get("step") == "render":
            render += w
        else:
            other += w
    return render, other


def render_waiting_ready(jobs, done=("done", "skipped")):
    """A render is waiting and its needs are done. Does not make the farm hungry by itself."""
    by = {}
    for o in jobs or []:
        by.setdefault(o.get("episode_id"), {})[o.get("step")] = o.get("status")
    for o in jobs or []:
        if o.get("step") != "render" or o.get("status") != "waiting":
            continue
        needs = o.get("needs") or []
        steps = by.get(o.get("episode_id")) or {}
        if all(n not in steps or steps[n] in done for n in needs):
            return True
    return False


def render_occupying(jobs):
    """True when a render is packing or already on a rented box.

    'waiting for a free machine' and a ready-but-unsent render are not hungry.
    """
    for o in jobs or []:
        if o.get("status") != "running" or o.get("step") != "render":
            continue
        msg = o.get("message") or ""
        low = msg.lower()
        if msg in ("starting", "packing files") or "sending the files" in low:
            return True
        if "on a machine" in low or "on one rented" in low:
            return True
    return False


def other_cpu_cap(render_hungry):
    """How many non-render CPU boxes may run. Split pools ignore render_hungry."""
    f = cpu_farm()
    if f.get("split"):
        return f["other"]
    cap = f["workers"] - f["render_max"]
    if not render_hungry:
        cap += f["borrow"]
    return cap


def allow_cpu_send(step, render_n, other_n, render_hungry, weight=None):
    """True if starting this step still fits its pool."""
    w = int(weight if weight is not None else cpu_job_weight(step))
    f = cpu_farm()
    render_step = kind_for(step) == "cpu_render" or step == "render"
    if f.get("split"):
        if render_step:
            return render_n + w <= f["render_max"]
        return other_n + w <= f["other"]
    if render_n + other_n + w > f["workers"]:
        return False
    if render_step:
        return render_n + w <= f["render_max"]
    return other_n + w <= other_cpu_cap(render_hungry)


def counts_against_cpu_slots(step):
    """Website cpu_slots track the other-process pool. Render has its own 12-box pool when split."""
    return kind_for(step) != "cpu_render"


def pack_kind(step):
    """Which farm a new send packs against. Other / render / GPU must not share one PACK_AT_ONCE."""
    if step in GPU_STEPS or kind_for(step) == "gpu":
        return "gpu"
    if kind_for(step) == "cpu_render" or step == "render":
        return "render"
    if holds_cpu_machine(step):
        return "other"
    return None


def pack_limit(kind):
    """How many new tars this website tick may pack onto that farm.

    One shared 3 used to let lip/sheet packing block the 12-box render pool and the GPUs.
    When RunPod shows idle boxes and 0 IN_QUEUE, pack onto those idles — website waiting
    is not a RunPod queue."""
    if kind == "render":
        base = max(1, int(envfile.number("DUBSTUDIO_RENDER_PACK_AT_ONCE", 4)))
        farm = "cpu_render"
    elif kind == "gpu":
        base = max(1, int(envfile.number("DUBSTUDIO_GPU_PACK_AT_ONCE", 4)))
        farm = "gpu"
    else:
        base = max(1, int(envfile.number("DUBSTUDIO_PACK_AT_ONCE", 3)))
        farm = "cpu"
    idle = open_idle_count(farm)
    # CPU: how many tars this website can finish. Building one tar per idle box
    # (52) never POSTs, so RunPod stays empty while the board says Working.
    # Render/GPU stay on their own small caps and still use idle boxes.
    if farm == "cpu":
        return base
    ceiling = {"cpu_render": 4, "gpu": 4}.get(farm, base)
    if idle:
        return max(base, min(idle, ceiling))
    return base


def machine_target(kind="cpu"):
    """How many RunPod jobs this farm should have in flight. Not how many tars to build."""
    if kind == "gpu":
        return max(1, int(envfile.number("DUBSTUDIO_GPU_SLOTS", 8)))
    if kind == "cpu_render":
        return max(1, int(envfile.number("DUBSTUDIO_RENDER_MAX", 12)))
    return max(1, int(envfile.number("DUBSTUDIO_CPU_WORKERS", 52)))


def packs_at_once(kind="cpu"):
    """Tars the website may build at the same time. RunPod assigns the posted jobs."""
    return pack_limit(kind)


def assign_room(on_machine, packs_building, workers, pack_at_once):
    """How many new tars to start.

    Fill `workers` by posting jobs, but never build more tars than `pack_at_once`.
    Three idle workers and one pack at a time reach 3 jobs; they do not start 3 tars
    before the first one has been posted. Fifty-two idle workers start `pack_at_once`,
    then the next ones, as each post frees a pack slot."""
    need = max(0, int(workers or 0) - max(0, int(on_machine or 0)))
    free = max(0, int(pack_at_once or 0) - max(0, int(packs_building or 0)))
    return min(need, free)


def _watch_ids(job):
    params = (job or {}).get("params") or {}
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except (TypeError, ValueError):
            params = {}
    return ((params or {}).get("cloud_watch") or {}).get("ids") or []


def job_on_a_machine(job):
    """True when RunPod has this job, or the CPU has reported the step it is on.

    'sending episode_cpu' is a tar on the website. It is not a worker."""
    if (job or {}).get("status") not in (None, "running", "needs_input"):
        return False
    msg = (job or {}).get("message") or ""
    # "one CPU:" is written after the visit is posted. "sending" is still the website tar.
    if msg.startswith("STEP ") or msg.startswith("one CPU:") or "on this episode's CPU" in msg:
        return True
    if "waiting for a free machine" in msg.lower():
        return False
    return bool(_watch_ids(job))


def _runpod_state(job):
    params = (job or {}).get("params") or {}
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except (TypeError, ValueError):
            params = {}
    return ((params or {}).get("cloud_watch") or {}).get("runpod_state") or ""


def executing_on_cpu(job):
    """True only when a RunPod worker is actually in this episode.

    IN_PROGRESS is the list, including a visit parked on review while the CPU
    is still inside wait_review, and a FAIL line whose worker has not exited.
    Posted (`one CPU:` with no state, or IN_QUEUE) stays in the waiting line."""
    state = _runpod_state(job)
    if state == "IN_PROGRESS":
        return True
    if state in ("IN_QUEUE", "COMPLETED", "FAILED", "CANCELLED", "TIMED_OUT"):
        return False
    if (job or {}).get("status") != "running":
        return False
    msg = (job or {}).get("message") or ""
    if msg.startswith("FAIL") or msg.startswith("sending") or "waiting for a free machine" in msg.lower():
        return False
    return msg.startswith("STEP ") or "on this episode's CPU" in msg


def episodes_on_a_machine(jobs):
    return len({j.get("episode_id") for j in jobs or [] if job_on_a_machine(j)})


def packing_now(jobs):
    """Jobs whose work tar is still on this website, by pack_kind."""
    out = {"other": 0, "render": 0, "gpu": 0}
    seen_one_cpu = set()
    for o in jobs or []:
        if o.get("status") != "running":
            continue
        msg = o.get("message") or ""
        ml = msg.lower()
        if msg not in ("starting", "packing files") and "sending" not in ml and "packing" not in ml:
            continue
        k = pack_kind(o.get("step"))
        if not k:
            continue
        # One episode_cpu visit can mark several step rows "sending". Counting each
        # filled pack_limit (8) with 3 episodes and hold_the_line parked the other 44.
        if "sending episode_cpu" in ml or "packing this episode" in ml:
            eid = o.get("episode_id")
            if eid is not None:
                if eid in seen_one_cpu:
                    continue
                seen_one_cpu.add(eid)
        out[k] = out.get(k, 0) + 1
    return out


def gpu_send_cap(cfg_slots=1):
    """Face maps may fill idle GPU workers, not only Settings gpu_slots (live default 1)."""
    want = max(1, int(cfg_slots or 1))
    try:
        h = health_cached("gpu")
    except Exception:
        h = None
    if not h:
        return want
    w = h.get("workers") or {}
    boxes = int(w.get("running") or 0) + int(w.get("idle") or 0)
    if boxes <= 0:
        return want
    return max(1, min(16, boxes, machine_target("gpu")))


def farm_has_no_workers(snap):
    """True when RunPod health is present and no box is executing a job.

    Missing health must not look empty: a failed /health poll would otherwise kill
    every in-flight visit. Odyssey DE 13–38 sat 'on a machine' with inProgress 0."""
    if not snap:
        return False
    w, js = snap.get("workers") or {}, snap.get("jobs") or {}
    return int(js.get("inProgress") or 0) == 0 and int(w.get("running") or 0) == 0


# ---------------- the queue ----------------
def _call(path, body=None, timeout=60, kind="cpu"):
    key = envfile.get("RUNPOD_API_KEY")
    ep = endpoint(kind)
    if not ep:
        raise RuntimeError(f"no RUNPOD_{kind.upper()}_ENDPOINT set")
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(f"{API}/{ep}{path}", data=data,
                               headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                                        "User-Agent": UA})
    return json.load(urllib.request.urlopen(r, timeout=timeout))


# Once a worker has the job, RunPod must not kill it at the old 2 h endpoint cap.
_RUN_EXEC_MS = 6 * 3600 * 1000
_RUN_TTL_MS = 8 * 3600 * 1000
# 3 h GET/PUT links expired while a render tail was still encoding (WBT 73/74 sat IN_PROGRESS).
SIGN_S = 12 * 3600


def submit(job_input, kind="cpu"):
    return _call("/run", {
        "input": job_input,
        "policy": {"executionTimeout": _RUN_EXEC_MS, "ttl": _RUN_TTL_MS},
    }, kind=kind)["id"]


def status(job_id, kind="cpu"):
    return _call(f"/status/{job_id}", timeout=30, kind=kind)


def health(kind="cpu"):
    return _call("/health", timeout=30, kind=kind)


_health_memo = {}
_account_memo = (0.0, None)


def account_usage(ttl=60):
    """Prepaid RunPod balance for the badge. GraphQL (REST v2 has no balance). Cached a minute."""
    global _account_memo
    now_t = time.time()
    if _account_memo[1] is not None and now_t - _account_memo[0] < ttl:
        return _account_memo[1]
    key = envfile.get("RUNPOD_API_KEY")
    if not key:
        return None
    body = json.dumps({"query": "query { myself { clientBalance currentSpendPerHr clientLifetimeSpend } }"}).encode()
    req = urllib.request.Request("https://api.runpod.io/graphql", data=body,
                                 headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                                          "User-Agent": UA})
    try:
        data = json.load(urllib.request.urlopen(req, timeout=20))
    except Exception:
        return _account_memo[1]
    if data.get("errors"):
        return _account_memo[1]
    me = ((data.get("data") or {}).get("myself")) or {}
    cpu, gpu = health_cached("cpu"), health_cached("gpu")
    def workers(h):
        w = (h or {}).get("workers") or {}
        return {"running": int(w.get("running") or 0), "idle": int(w.get("idle") or 0),
                "throttled": int(w.get("throttled") or 0)}
    out = {"balance": me.get("clientBalance"), "spend_per_hr": me.get("currentSpendPerHr"),
           "lifetime": me.get("clientLifetimeSpend"), "cpu": workers(cpu), "gpu": workers(gpu)}
    if cpu_pools_split():
        out["cpu_render"] = workers(health_cached("cpu_render"))
    _account_memo = (now_t, out)
    return out


def health_cached(kind="cpu", ttl=5):
    """RunPod /health, reused for a few seconds so a tick does not hammer the API."""
    now_t = time.time()
    hit = _health_memo.get(kind)
    if hit and now_t - hit[0] < ttl:
        return hit[1]
    try:
        h = health(kind)
    except Exception:
        h = None
    _health_memo[kind] = (now_t, h)
    return h


def idle_workers(kind="cpu", snap=None):
    """True when this farm has at least one idle box that could take a new /run."""
    h = snap if snap is not None else health_cached(kind)
    if not h:
        return False
    w = h.get("workers") or {}
    return int(w.get("idle") or 0) > 0


def open_idle_count(kind="cpu", snap=None):
    """Idle boxes when RunPod has nothing IN_QUEUE. Website waiting is not this queue."""
    h = snap if snap is not None else health_cached(kind)
    if not h:
        return 0
    w, j = h.get("workers") or {}, h.get("jobs") or {}
    if int(j.get("inQueue") or 0) > 0:
        return 0
    return max(0, int(w.get("idle") or 0))


def ghost_wait_for_machine(message, kind="cpu"):
    """True when the chip says waiting for a box but RunPod has idle workers and 0 IN_QUEUE.

    Those visits are not actually queued on the farm, so they must not block the website line.
    'on a machine' with this farm's inProgress=0 is the same lie (IMTS verify sat next to 6 idle render boxes).
    A mixed lip chip (some pieces on a box, some waiting) is not this case — lip_scan_tick resends pieces."""
    m = (message or "").lower()
    if open_idle_count(kind) <= 0:
        return False
    waiting = "waiting for a free machine" in m
    on_box = "on a machine" in m or "on one rented" in m
    if waiting and not on_box:
        return True
    if on_box and not waiting:
        h = health_cached(kind)
        ip = int(((h or {}).get("jobs") or {}).get("inProgress") or 0)
        return ip == 0
    return False


def idle_ignoring_queue(kind="cpu", snap=None):
    """True when idle boxes exist, so an old IN_QUEUE ticket should be resent.

    Serverless often picks a fresh /run and ignores an old id. Health inQueue can
    be 0 while GET /status still says IN_QUEUE (TBK match sat next to 14 idle CPUs).
    Lip shares waiting for *capacity* (idle=0) are not this case — wait() still
    uses a longer stuck_s for those."""
    return idle_workers(kind, snap=snap)


def _pool_worker_cap(kind):
    """How many boxes this farm may run. GPU is left to /health."""
    if kind == "gpu":
        return 0
    f = cpu_farm()
    if kind == "cpu_render":
        return int(f.get("render_max") or 0)
    if f.get("split"):
        return int(f.get("other") or 0)
    return int(f.get("workers") or 0)


def factory_queue_full(kind="cpu"):
    """True when more sends will only grow IN_QUEUE. Idle workers must take the backlog first.

    idle=0 with lip pieces still IN_QUEUE used to block Whisper even when the 40-CPU
    pool had not scaled yet (24 processing chips waiting, 3 actually on a box).
    """
    h = health_cached(kind)
    if not h:
        return False
    w, j = h.get("workers") or {}, h.get("jobs") or {}
    idle = int(w.get("idle") or 0)
    running = int(w.get("running") or 0)
    queued = int(j.get("inQueue") or 0)
    cap = _pool_worker_cap(kind)
    if idle == 0 and cap and running < cap:
        return False
    return queued > idle + max(pieces(), 8)


def cancel(job_id, kind="cpu"):
    """Ask RunPod to stop a job. Used when a try is abandoned so we stop paying for it."""
    return _call(f"/cancel/{job_id}", body={}, timeout=30, kind=kind)


_LOGGED_JOB = re.compile(r"job ([0-9a-f]{8}-[0-9a-f-]{20,})")


def latest_running_job(log_path, kind="cpu"):
    """Newest logged RunPod id that is still IN_PROGRESS. Restart must keep that box, not kill it."""
    path = Path(log_path) if log_path else None
    if path is None or not path.is_file():
        return None
    ids, seen = [], set()
    for match in _LOGGED_JOB.finditer(path.read_text(encoding="utf-8", errors="replace")):
        jid = match.group(1)
        if jid not in seen:
            seen.add(jid)
            ids.append(jid)
    for jid in reversed(ids):
        try:
            st = status(jid, kind=kind) or {}
        except Exception:
            continue
        if st.get("status") == "IN_PROGRESS":
            return jid
    return None


def release_previous(log_path, kind="cpu", log=None):
    """Drop queued leftovers for this step. A job already encoding must stay (WBT 73/74).

    A restart used to cancel IN_PROGRESS and send again from zero, so a 6 h render died
    every time the website thread packed again. Finished jobs are left alone.
    """
    path = Path(log_path) if log_path else None
    if path is None or not path.is_file():
        return []
    ids, seen = [], set()
    for match in _LOGGED_JOB.finditer(path.read_text(encoding="utf-8", errors="replace")):
        jid = match.group(1)
        if jid not in seen:
            seen.add(jid)
            ids.append(jid)
    released = []
    for jid in ids:
        try:
            state = (status(jid, kind=kind) or {}).get("status")
        except Exception:
            continue
        if state != "IN_QUEUE":
            continue
        try:
            cancel(jid, kind=kind)
        except Exception as ex:
            if log:
                log(f"could not release the previous machine ({state}): {ex}")
            continue
        released.append(jid)
    if released and log:
        log(f"released {len(released)} queued leftover job(s) for this step")
    return released


def new_send():
    """A new attempt of a step. Its cloud files use this id, so a late upload from the
    attempt we just cancelled cannot land in the file this attempt will read."""
    global _send
    _send = uuid.uuid4().hex[:8]
    return _send


_send = ""


def step_object(name, part, send=None):
    """Cloud tar for one attempt: cloud/<step>_<part>_<send>.tar.gz."""
    token = send or _send or "send"
    return f"cloud/{name}_{part}_{token}.tar.gz"


def step_wait_message(label, info):
    """What this step is doing. Counts only this step's own jobs, never the whole pool."""
    info = info or {}
    on_machine = int(info.get("on_machine") or 0)
    waiting = int(info.get("waiting") or 0)
    if on_machine and waiting:
        return f"{label}: {on_machine} on a machine, {waiting} waiting for a free machine"
    if on_machine == 1:
        return f"{label}: on a machine"
    if on_machine:
        return f"{label}: {on_machine} on a machine"
    return f"{label}: waiting for a free machine"


def masters_already_up(show, ep, since=None):
    """True when the three final videos are already in R2. `since`: and were made after this unix time.

    BOD DE US 21: the render failed, the videos of the render before it were still there, and the visit was
    closed as done. The editor's subtitles never reached a video and nobody saw an error."""
    try:
        if since:
            return not storage.masters_missing_from_cloud(show, ep, since=since)
        return not storage.masters_missing_from_cloud(show, ep)
    except Exception:
        return False


def render_asked_at(db, ep):
    """Unix time of the last Render press for this episode, or None (made automatically, or not known)."""
    one = getattr(db, "one", None)
    if not callable(one) or not isinstance(ep, dict) or ep.get("id") is None:
        return None
    try:
        row = one("SELECT created FROM renders WHERE episode_id=? ORDER BY id DESC LIMIT 1", (ep["id"],))
        return float((row or {}).get("created") or 0) or None
    except Exception:
        return None


def empty_machine_check_fail(text):
    """True when check only failed because this box had no videos (they are already in R2)."""
    t = str(text or "")
    return "no clean master" in t or "only 0 subtitled" in t


def visit_can_close(show, ep, log_text="", since=None):
    """True when the rented render tail already finished and the three masters are on R2.

    CHAIN OK or the final check is the normal close. QC can exit 1 after it has already
    saved the sheet and the worker has already PUT the three videos. Those masters are
    enough to close. Renting again held the box while check and publish stayed waiting.
    Skip-bookends check used to fail on an empty `/out` after the videos were already PUT."""
    text = str(log_text or "")
    if not masters_already_up(show, ep, since):
        return False
    if "CHAIN OK" in text or "FINAL CHECK PASSED" in text:
        return True
    if empty_machine_check_fail(text):
        return True
    # QC findings are a failed check, not a missing video. The line above already
    # required the three masters.
    return "QC " in text and "FAIL" in text


def _status_log(st):
    out = (st or {}).get("output")
    if isinstance(out, dict):
        return str(out.get("log") or "")
    return str(out or "")


def snapshot_jobs(job_ids, kind="cpu"):
    """One status pass, no sleep. -> done, failed, pending, on_machine, waiting.

    The website tick uses this so a wait-thread does not have to sit on Render until RunPod finishes."""
    done, failed, pending = {}, {}, []
    on_machine = waiting = 0
    on_machine_ids, waiting_ids = [], []
    for jid in job_ids:
        try:
            st = status(jid, kind=kind)
        except urllib.error.HTTPError as ex:
            if getattr(ex, "code", None) in (400, 404, 410, 422):
                failed[jid] = "the machine job is gone"
            else:
                pending.append(jid)
            continue
        except json.JSONDecodeError:
            pending.append(jid)
            continue
        except (urllib.error.URLError, TimeoutError):
            pending.append(jid)
            continue
        if not st:
            pending.append(jid)
            continue
        state = st.get("status")
        if state == "COMPLETED":
            done[jid] = st
        elif state in ("FAILED", "CANCELLED", "TIMED_OUT"):
            failed[jid] = str(st.get("error") or st.get("output") or state)[:300]
        elif state == "IN_PROGRESS":
            on_machine += 1
            on_machine_ids.append(jid)
            pending.append(jid)
        elif state == "IN_QUEUE":
            waiting += 1
            waiting_ids.append(jid)
            pending.append(jid)
        else:
            pending.append(jid)
    return {"done": done, "failed": failed, "pending": pending,
            "on_machine": on_machine, "waiting": waiting,
            "on_machine_ids": on_machine_ids, "waiting_ids": waiting_ids}


def command_stall_seconds():
    """How long a render visit may sit IN_PROGRESS with no finish. Typical done tails are 8-25 min."""
    return float(envfile.number("DUBSTUDIO_PROGRESS_STUCK_SECONDS", 2400) or 0)


def stall_watch_if_queued(watch, snap, started=None, kind="cpu"):
    """Deferred visits never call wait(), so IN_QUEUE next to idle boxes sat forever.

    Health inQueue is often 0 even while GET /status is IN_QUEUE. Clock from the
    first waiting snapshot — not job start. One-CPU packing (Whisper) sets
    started minutes before a ticket exists; using started cancelled those tickets
    the moment they hit IN_QUEUE."""
    if not (snap or {}).get("waiting") or (snap or {}).get("on_machine"):
        if watch is not None:
            watch.pop("queued_since", None)
        return None
    if not idle_ignoring_queue(kind):
        return None
    # Idle boxes are supposed to take this ticket. Health often still says
    # inQueue=0 for the first poll after /run (BOD 14/15: sent, then cancelled
    # while 40 CPUs were idle, then packed again and never stayed on a machine).
    # Only resend after the ticket has actually sat IN_QUEUE.
    stuck = max(0, int(envfile.number("DUBSTUDIO_QUEUE_STUCK_SECONDS", 45)))
    if watch.get("queued_since") is None:
        watch["queued_since"] = time.time()
    if time.time() - float(watch["queued_since"]) >= stuck:
        return "idle workers ignored the queue"
    return None


def stall_watch_if_silent(watch, snap, started=None):
    """Website tick path: snapshot_jobs never ran wait(), so a hung ffmpeg sat for hours.

    Stamp in_progress_since once (job start if we already had the ticket). Return a
    transient fail reason when that clock exceeds command_stall_seconds()."""
    if not (snap or {}).get("on_machine"):
        return None
    stall = command_stall_seconds()
    if stall <= 0:
        return None
    if not watch.get("in_progress_since"):
        watch["in_progress_since"] = float(started or time.time())
    try:
        stall = float(watch.get("stall_s") or stall)
    except (TypeError, ValueError):
        pass
    if time.time() - float(watch["in_progress_since"]) >= stall:
        return f"on a machine with no finish after {int(stall)} s"
    return None


def wait(job_ids, on_progress=None, timeout=7200, poll=10, kind="cpu", stuck_s=None, finished=None,
         progress_stuck_s=None):
    """Wait for every job. -> ({job id: status}, [failed job ids with their reason]).
    A rented machine can be slow or taken away mid-job, so a failure is reported, not raised: the caller decides
    what to send again. The pieces that finished are kept.

    `timeout` only applies while the job is still in the RunPod queue. Once a worker has
    picked it up (IN_PROGRESS), wait until it finishes unless `progress_stuck_s` is set
    (render tail ~40 min; lip pieces resend a hung share and keep the rest).

    If the whole farm reports zero running / in-progress workers while we still think a job
    is IN_PROGRESS, the worker is gone (throttled to empty). Fail those tickets so the step
    is sent again instead of sitting on "on a machine" forever.

    If RunPod leaves jobs IN_QUEUE while workers are idle, cancel those jobs so the caller
    sends a new id (idle boxes often pick a fresh /run, not the stuck ticket)."""
    done, failed, start = {}, {}, time.time()
    queued_since = {}
    progress_since = {}
    progress_exec = {}
    assigned = set()
    empty_since = None
    if stuck_s is None:
        stuck_s = max(0, envfile.number("DUBSTUDIO_QUEUE_STUCK_SECONDS", 45))
    empty_farm_s = max(0, envfile.number("DUBSTUDIO_EMPTY_FARM_SECONDS", 90))
    while len(done) + len(failed) < len(job_ids):
        on_machine = waiting = 0
        snap = health_cached(kind)
        ignore = idle_ignoring_queue(kind, snap=snap)
        now_t = time.time()
        for jid in job_ids:
            if jid in done or jid in failed:
                continue
            try:
                st = status(jid, kind=kind)
            except urllib.error.HTTPError as ex:
                # A missing job will never start. Polling it for two hours looks like "on a machine".
                if getattr(ex, "code", None) in (400, 404, 410, 422):
                    failed[jid] = "the machine job is gone"
                continue
            except json.JSONDecodeError:
                continue
            except (urllib.error.URLError, TimeoutError):
                continue
            if not st:
                continue
            state = st.get("status")
            if state == "COMPLETED":
                queued_since.pop(jid, None)
                progress_since.pop(jid, None)
                progress_exec.pop(jid, None)
                assigned.discard(jid)
                done[jid] = st
            elif state in ("FAILED", "CANCELLED", "TIMED_OUT"):
                queued_since.pop(jid, None)
                progress_since.pop(jid, None)
                progress_exec.pop(jid, None)
                assigned.discard(jid)
                failed[jid] = str(st.get("error") or st.get("output") or state)[:300]
            elif state == "IN_PROGRESS":
                queued_since.pop(jid, None)
                exec_ms = st.get("executionTime")
                try:
                    exec_ms = int(exec_ms) if exec_ms is not None else None
                except (TypeError, ValueError):
                    exec_ms = None
                prev_exec = progress_exec.get(jid)
                advanced = False
                if exec_ms is None:
                    # GET /status often omits executionTime while encoding (WBT 73).
                    # Start the stall clock once; do not reset it every poll or a hung
                    # ffmpeg never trips progress_stuck_s.
                    progress_since.setdefault(jid, now_t)
                elif prev_exec is None or exec_ms > prev_exec:
                    progress_exec[jid] = exec_ms
                    progress_since[jid] = now_t
                    advanced = True
                else:
                    progress_since.setdefault(jid, now_t)
                assigned.add(jid)
                if callable(finished) and finished(st):
                    try:
                        cancel(jid, kind=kind)
                    except Exception:
                        pass
                    done[jid] = st
                    assigned.discard(jid)
                    queued_since.pop(jid, None)
                    progress_since.pop(jid, None)
                    progress_exec.pop(jid, None)
                    continue
                if (not advanced and progress_stuck_s is not None
                        and now_t - progress_since[jid] >= progress_stuck_s):
                    try:
                        cancel(jid, kind=kind)
                    except Exception:
                        pass
                    failed[jid] = f"on a machine with no finish after {int(progress_stuck_s)} s"
                    progress_since.pop(jid, None)
                    progress_exec.pop(jid, None)
                    assigned.discard(jid)
                    continue
                on_machine += 1
            elif state == "IN_QUEUE":
                queued_since.setdefault(jid, now_t)
                if ignore and now_t - queued_since[jid] >= stuck_s:
                    try:
                        cancel(jid, kind=kind)
                    except Exception:
                        pass
                    failed[jid] = "idle workers ignored the queue"
                    queued_since.pop(jid, None)
                    continue
                waiting += 1
        farm_empty = farm_has_no_workers(snap)
        pending = [jid for jid in job_ids if jid not in done and jid not in failed]
        # Require IN_PROGRESS (`assigned`) used to miss 404/unknown tickets: Odyssey
        # render tails then sat until the 7200 s wait cap while inProgress stayed 0.
        if pending and farm_empty:
            empty_since = now_t if empty_since is None else empty_since
            if now_t - empty_since >= empty_farm_s:
                for jid in pending:
                    try:
                        cancel(jid, kind=kind)
                    except Exception:
                        pass
                    failed[jid] = "the rented worker is gone (farm empty)"
                    assigned.discard(jid)
        elif not farm_empty:
            empty_since = None
        if on_progress:
            # This step's own jobs. The pool size (how many machines are busy for other episodes) is not this step.
            on_progress(len(done), len(job_ids), {"on_machine": on_machine, "waiting": waiting})
        if len(done) + len(failed) >= len(job_ids):
            break
        if time.time() - start > timeout:
            for jid in job_ids:
                if jid not in done and jid not in failed and jid not in assigned:
                    failed[jid] = f"still running after {timeout} s"
            if len(done) + len(failed) >= len(job_ids):
                break
        time.sleep(poll)
    return done, failed


# ---------------- the lip scan, split into pieces ----------------
def make_ranges(duration_s, piece=PIECE_SECONDS):
    """The pieces the local step would cut, **exactly** -- this is `lipgpu.make_ranges` written out:

        s = 0; while s < L: [s, s + piece]; s += piece

    The last piece therefore runs PAST the end of the video (a 627 s episode ends with `[615, 630]`, not
    `[615, 627]`), and lipgpu names the file after the range it was asked for. Clamping it looks tidier and is
    wrong: the file comes back as `range_615_627.json`, which is not the name the rest of the pipeline looks for.
    """
    out, s = [], 0.0
    while s < duration_s:
        out.append([s, s + piece])
        s += piece
    return out


def ensure_input_in_cloud(db, show, ep, kind="src_video"):
    """The worker reads from R2: make sure this episode's file is there (a show whose files live on the Mac has
    not uploaded it yet). -> the key."""
    a = db.one("SELECT * FROM assets WHERE episode_id=? AND kind=? AND role='input'", (ep["id"], kind))
    if not a:
        raise RuntimeError(f"the episode has no {kind}")
    if a.get("r2_key"):
        return a["r2_key"]
    key = storage.input_key(show, ep, kind, Path(a["path"]).name)
    src = Path(a["path"])
    if src.is_file():
        storage.put_big_file(src, key)
        db.update("assets", a["id"], r2_key=key)
        return key
    return key


def _empty_lip_pieces(nets, cuts):
    """Pieces whose range file exists but has frames: 0. Files with no `frames` key are left alone
    (tests write a stub `{window}`; a real lipgpu file always records frames). -> [[s, e], ...]
    Empty files are deleted so the next scan overwrites them."""
    empty = []
    for s, e in cuts:
        p = Path(nets) / f"range_{s:g}_{e:g}.json"
        if not p.is_file():
            continue
        try:
            d = json.loads(p.read_text())
        except ValueError:
            empty.append([s, e])
            p.unlink(missing_ok=True)
            continue
        if "frames" in d and int(d.get("frames") or 0) < 1:
            empty.append([s, e])
            p.unlink(missing_ok=True)
    return empty


def _write_silent_lip_piece(nets, s, e):
    want = max(1, int(round((float(e) - float(s)) * 25)))
    (Path(nets) / f"range_{s:g}_{e:g}.json").write_text(json.dumps({
        "idx": -1, "cls": "range", "text": f"{s:g}-{e:g}s",
        "start_s": s, "end_s": e, "window": [s, e], "frames": want,
        "scores": [-9.0] * want, "visual": [-9.0] * want,
        "tracks": [], "intervals": [], "intervals_visual": [],
        "method": {"filled": "empty-eof"},
    }))
    return want


def _keep_or_fail_empty_lip_pieces(empty, cuts, nets, duration_s, log):
    """After retries, decide what empty range files mean.

    The last make_ranges window can run past EOF (one 15 s overshoot). Fill that.

    A contiguous empty tail (TAB EP28/EP51: container longer than the pictures) is
    dropped. Those minutes are not scored as 'no lips'.

    A hole in the middle (empty piece with pictures after it) still fails — that is
    a real scan miss, not a truncated file."""
    if not empty:
        return list(cuts)
    empty_keys = {(float(s), float(e)) for s, e in empty}
    first_empty_i = None
    hole = False
    for i, c in enumerate(cuts):
        if (float(c[0]), float(c[1])) in empty_keys:
            if first_empty_i is None:
                first_empty_i = i
        elif first_empty_i is not None:
            hole = True
    start = empty[0][0]
    if hole or first_empty_i is None or first_empty_i == 0:
        raise RuntimeError(
            f"{len(empty)} piece(s) have no pictures after {start:.0f}s "
            f"(file duration {float(duration_s):.0f}s, e.g. {empty[:3]}). "
            f"The source video's pictures stop there — not a leftover empty frame. "
            f"Re-upload the source video, or check it actually plays past {start:.0f}s.")
    if first_empty_i == len(cuts) - 1:
        s, e = cuts[-1]
        want = _write_silent_lip_piece(nets, s, e)
        log(f"{s:g}-{e:g}: past the pictures; wrote {want} silent frames")
        return list(cuts)
    kept = cuts[:first_empty_i]
    log(f"{len(empty)} piece(s) have no pictures after {start:.0f}s "
        f"(file duration {float(duration_s):.0f}s). Source pictures stop there — "
        f"keeping the scan through {start:.0f}s and dropping the empty tail.")
    return kept


def _lip_script_dir():
    here = Path(__file__).resolve()
    for folder in (here.parents[1] / "pipeline_tools", here.parents[3] / "pipeline_tools"):
        if (folder / "lipgpu.py").is_file() and (folder / "lipfast.py").is_file():
            return folder
    return None


def lip_script_inputs(show, ep):
    """Today's lipgpu/lipfast/lipdetect, so a cloud lip piece does not run the older image copy."""
    folder = _lip_script_dir()
    if folder is None or not show or not ep:
        return {}
    urls = {}
    try:
        for name in ("lipgpu.py", "lipfast.py", "lipdetect.py"):
            src = folder / name
            if not src.is_file():
                continue
            key = storage.work_key(show, ep, f"lips_cloud/scripts/{name}")
            storage.put_file(src, key)
            urls[name[:-3]] = storage.presign(key, SIGN_S)
    except Exception:
        return {}
    return urls


def submit_lip_piece(show, ep, video_url, ranges, result_key, send, tag):
    """Run today's lipgpu/lipfast on a rented CPU. The current image still has the old crash."""
    folder = _lip_script_dir()
    if folder is None:
        return submit({"step": "lip_scan", "inputs": {"video": video_url},
                       "args": {"ranges": ranges, "device": "cpu"},
                       "outputs": {"result": storage.presign(result_key, SIGN_S, method="PUT")}})
    import tempfile
    work = Path(tempfile.mkdtemp(prefix="lip_piece_"))
    try:
        pipe = work / "_pipe"
        pipe.mkdir()
        for name in ("lipgpu.py", "lipfast.py", "lipdetect.py"):
            src = folder / name
            if src.is_file():
                shutil.copy2(src, pipe / name)
        (pipe / "ranges.json").write_text(json.dumps(ranges))
        tar = work / "work_in.tar.gz"
        with tarfile.open(tar, "w:gz") as tf:
            for p in pipe.iterdir():
                tf.add(p, arcname=f"_pipe/{p.name}")
        in_key = storage.work_key(show, ep, f"lips_cloud/{send}_{tag}_in.tar.gz")
        storage.put_file(tar, in_key)
        out_key = storage.work_key(show, ep, f"lips_cloud/{send}_{tag}_out.tar.gz")
        return submit({
            "step": "command",
            "name": "lip_scan",
            "cmd": ["{PY}", "{WORK}/_pipe/lipgpu.py", "--video", "{F0}", "--out-dir", "{WORK}/lips_nets",
                    "--talknet", "/opt/dubstudio/third_party/TalkNet-ASD", "--device", "cpu",
                    "--ranges", "{WORK}/_pipe/ranges.json"],
            "work_in": storage.presign(in_key, SIGN_S),
            "files": {"{F0}": video_url},
            "names": {"{F0}": "video.mp4"},
            "args": {"ranges": ranges, "device": "cpu"},
            "outputs": {"work": storage.presign(out_key, SIGN_S, method="PUT"),
                        "result": storage.presign(result_key, SIGN_S, method="PUT")},
        }), out_key
    except Exception:
        return submit({"step": "lip_scan", "inputs": {"video": video_url},
                       "args": {"ranges": ranges, "device": "cpu"},
                       "outputs": {"result": storage.presign(result_key, SIGN_S, method="PUT")}})
    finally:
        shutil.rmtree(work, ignore_errors=True)


def collect_lip_piece(ok, dest_parent, nets):
    """Unpack a lip piece. Old workers PUT lips_nets.tar.gz; command jobs PUT the work tar."""
    tar = Path(dest_parent) / "_piece_dl.tar.gz"
    storage.download(ok, tar)
    extract = Path(dest_parent) / "_piece"
    if extract.exists():
        shutil.rmtree(extract, ignore_errors=True)
    extract.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tar) as tf:
        tf.extractall(extract)
    found = list((extract / "lips_nets").glob("range_*.json"))
    if not found:
        found = list(extract.glob("range_*.json"))
    for f in found:
        f.replace(Path(nets) / f.name)
    tar.unlink(missing_ok=True)
    return len(found)


def lip_scan(db, show, ep, duration_s, n_pieces=None, log=print, on_progress=None, tries=3, release_log=None,
             defer_wait=False):
    """Scan the whole source video on rented machines and write `<work>/lips_nets` exactly as the local step would.

    The episode is cut into the pipeline's own pieces and shared between machines. A share that fails (a slow or
    reclaimed worker) is simply sent again -- the shares that finished are kept, so one bad machine costs one
    share, not the episode. -> {pieces, files, seconds, worker_seconds, retries}."""
    if release_log:
        release_previous(release_log, kind="cpu", log=log)
    send = new_send()
    n = n_pieces or pieces()
    key = ensure_input_in_cloud(db, show, ep)
    cuts = make_ranges(duration_s)
    shares = [c for c in (cuts[i::n] for i in range(n)) if c]          # round-robin: a fair mix for every machine
    log(f"{len(cuts)} pieces of {PIECE_SECONDS:.0f} s across {len(shares)} machines ({duration_s:.0f} s of video)")

    t0, worker_s, retries = time.time(), 0.0, 0
    nets = Path(ep["work_dir"]) / "lips_nets"
    nets.mkdir(parents=True, exist_ok=True)
    todo = list(enumerate(shares))
    hard_tries = 0
    while todo and hard_tries < tries and time.time() - t0 < 7200:
        video = storage.presign(key, SIGN_S)                            # fresh links for each attempt
        scripts = lip_script_inputs(show, ep)
        jobs = {}
        for i, mine in todo:
            ok = storage.work_key(show, ep, f"lips_cloud/{send}_piece_{i:02d}.tar.gz")
            sent = submit_lip_piece(show, ep, video, mine, ok, send, f"piece_{i:02d}")
            jid, ok = sent if isinstance(sent, tuple) else (sent, ok)
            log(f"lip piece {i}: sent to a rented cpu machine (job {jid})")
            jobs[jid] = (i, mine, ok)
        if defer_wait:
            watch = {
                "mode": "lip_scan", "kind": "cpu", "name": "lip_gpu",
                "ids": list(jobs),
                "pieces": {jid: {"i": i, "ranges": mine, "ok": ok} for jid, (i, mine, ok) in jobs.items()},
                "send": send, "video_key": key, "duration_s": float(duration_s),
                "n_pieces": len(shares), "cuts": cuts, "tries": tries, "hard_tries": hard_tries,
                "t0": t0, "worker_s": worker_s, "retries": retries,
            }
            if on_progress:
                on_progress(0, len(shares), {"waiting": len(jobs), "on_machine": 0,
                                             "done": 0, "total": len(shares)})
            return {"pending": True, "watch": watch}
        # Lip pieces often sit IN_QUEUE longer than 45s while other CPU jobs run. Do not
        # cancel them as 'idle ignore' mid-scan — that is what failed KOTU 44–50.
        done, failed = wait(list(jobs), on_progress=on_progress, stuck_s=600,
                            progress_stuck_s=900)
        for jid, st in done.items():
            i, mine, ok = jobs[jid]
            worker_s += st.get("executionTime", 0) / 1000
            collect_lip_piece(ok, nets.parent, nets)
        idle, hard = [], []
        for jid, reason in failed.items():
            row = jobs[jid][:2]
            if _transient_cloud_error(reason):
                idle.append(row)
            else:
                hard.append(row)
        todo = idle + hard
        if todo:
            retries += len(todo)
            log(f"lip: {len(failed)} share(s) failed ({list(failed.values())[0][:80]}); sending them again")
        if hard:
            hard_tries += 1
    if todo:
        raise RuntimeError(f"{len(todo)} share(s) still failing after {tries} tries: pieces "
                           f"{[c for _, mine in todo for c in mine][:6]}…")
    # A share can succeed and still write frames:0 for one slice (TAB EP20 390-405). Merge then dies
    # on "empty lip scan". Drop those files and send just those pieces again.
    empty = _empty_lip_pieces(nets, cuts)
    extra_i = len(shares)
    for extra in range(tries):
        if not empty:
            break
        log(f"{len(empty)} piece(s) came back empty; scanning them again")
        video = storage.presign(key, SIGN_S)
        scripts = lip_script_inputs(show, ep)
        ok = storage.work_key(show, ep, f"lips_cloud/{send}_empty_{extra_i + extra:02d}.tar.gz")
        sent = submit_lip_piece(show, ep, video, empty, ok, send, f"empty_{extra_i + extra:02d}")
        jid, ok = sent if isinstance(sent, tuple) else (sent, ok)
        log(f"lip empty pieces: sent to a rented cpu machine (job {jid})")
        done, failed = wait([jid], on_progress=on_progress)
        if failed:
            retries += 1
            log(f"empty-piece retry {extra + 1} failed: {list(failed.values())[0][:80]}")
            continue
        st = list(done.values())[0] or {}
        worker_s += st.get("executionTime", 0) / 1000
        collect_lip_piece(ok, nets.parent, nets)
        retries += 1
        empty = _empty_lip_pieces(nets, cuts)
    if empty:
        cuts = _keep_or_fail_empty_lip_pieces(empty, cuts, nets, duration_s, log)
    # lipgpu writes this next to the pieces, and the two steps after the scan read it (`lipmesh --ranges`,
    # `lipmerge` defaults to NETS_DIR/ranges.json). Each worker only knows its own share, so the whole list is
    # written here -- without it the scan "succeeds" and the next step has nothing to work from.
    (nets / "ranges.json").write_text(json.dumps(cuts))
    files = len(list(nets.glob("range_*.json")))
    want = len(cuts)
    if files < want:
        raise RuntimeError(f"the cloud returned {files} of {want} range files")
    missing = [c for c in cuts if not (nets / f"range_{c[0]:g}_{c[1]:g}.json").exists()]
    if missing:                                            # the right count is not the right pieces
        raise RuntimeError(f"{len(missing)} pieces are missing, e.g. {missing[:3]}")
    log(f"{files} range files in {time.time() - t0:.0f} s (workers used {worker_s:.0f} s, {retries} retries)")
    return {"pieces": len(shares), "files": files, "seconds": round(time.time() - t0, 1),
            "worker_seconds": round(worker_s, 1), "retries": retries}


def _lip_empty_audio_crash(reason):
    """TalkNet mfcc IndexError when the 15s window has zero audio samples (BTR FR 122/127)."""
    r = str(reason or "")
    return "IndexError" in r and ("size 0" in r or "out of bounds" in r)


def lip_scan_tick(show, ep, watch, log=print):
    """One tick of a deferred lip scan: collect finished pieces, resubmit failures, close when ranges.json is whole."""
    nets = Path(ep["work_dir"]) / "lips_nets"
    nets.mkdir(parents=True, exist_ok=True)
    if (nets / "ranges.json").is_file():
        cuts = json.loads((nets / "ranges.json").read_text())
        files = len(list(nets.glob("range_*.json")))
        return {"ok": True, "files": files, "pieces": int(watch.get("n_pieces") or 0),
                "seconds": 0, "worker_seconds": float(watch.get("worker_s") or 0),
                "retries": int(watch.get("retries") or 0)}
    pieces = dict(watch.get("pieces") or {})
    ids = list(watch.get("ids") or pieces)
    snap = snapshot_jobs(ids, kind="cpu")
    collected = set(watch.get("collected") or [])
    worker_s = float(watch.get("worker_s") or 0)
    retries = int(watch.get("retries") or 0)
    send = watch.get("send")
    video_key = watch.get("video_key")
    failed = dict(snap.get("failed") or {})
    if open_idle_count("cpu") > 0:
        for jid in snap.get("waiting_ids") or []:
            failed[jid] = "idle workers ignored the queue"
    stalled = stall_watch_if_silent(watch, snap, watch.get("t0"))
    if stalled:
        for jid in snap.get("on_machine_ids") or []:
            failed.setdefault(jid, stalled)
    for jid, st in (snap.get("done") or {}).items():
        if jid in collected:
            continue
        meta = pieces.get(jid) or {}
        i, ok = meta.get("i"), meta.get("ok")
        if ok:
            collect_lip_piece(ok, nets.parent, nets)
        collected.add(jid)
        worker_s += (st.get("executionTime") or 0) / 1000
    new_ids = [jid for jid in (snap.get("pending") or []) if jid not in failed]
    new_pieces = {jid: pieces[jid] for jid in new_ids if jid in pieces}
    gave_up = []
    piece_tries = {str(k): int(v) for k, v in (watch.get("piece_tries") or {}).items()}
    max_tries = max(1, int(envfile.number("DUBSTUDIO_LIP_PIECE_TRIES", 3)))
    for jid, reason in failed.items():
        meta = pieces.get(jid) or {}
        i, mine, ok = meta.get("i"), meta.get("ranges"), meta.get("ok")
        if i is None or mine is None:
            continue
        tries = int(piece_tries.get(str(i), 0))
        if tries >= max_tries:
            log(f"lip piece {i}: giving up after {tries} tries ({str(reason)[:80]})")
            gave_up.append(reason)
            continue
        piece_tries[str(i)] = tries + 1
        video = storage.presign(video_key, SIGN_S)
        scripts = lip_script_inputs(show, ep)
        ok = storage.work_key(show, ep, f"lips_cloud/{send}_piece_{int(i):02d}.tar.gz")
        sent = submit_lip_piece(show, ep, video, mine, ok, send, f"piece_{int(i):02d}")
        nid, ok = sent if isinstance(sent, tuple) else (sent, ok)
        log(f"lip piece {i}: sent again ({str(reason)[:80]}) (job {nid})")
        new_pieces[nid] = {"i": i, "ranges": mine, "ok": ok}
        new_ids.append(nid)
        retries += 1
    if gave_up and not new_ids and not collected:
        raise RuntimeError(
            "lip scan pieces kept failing on the rented machines "
            f"(e.g. {str(gave_up[0])[:120]}). Retry after the worker image can scan this source.")
    watch = dict(watch)
    watch["ids"] = new_ids
    watch["pieces"] = new_pieces
    watch["collected"] = list(collected)
    watch["worker_s"] = worker_s
    watch["retries"] = retries
    watch["piece_tries"] = piece_tries
    n_pieces = int(watch.get("n_pieces") or max(len(collected) + len(new_ids), 1))
    if new_ids:
        extra = max(0, len(new_ids) - len(snap.get("pending") or []))
        return {"pending": True, "watch": watch,
                "info": {"on_machine": snap.get("on_machine") or 0,
                         "waiting": int(snap.get("waiting") or 0) + extra,
                         "done": len(collected), "total": n_pieces}}
    cuts = watch.get("cuts") or []
    empty = _empty_lip_pieces(nets, cuts)
    if empty and int(watch.get("empty_tries") or 0) < int(watch.get("tries") or 3):
        extra = int(watch.get("empty_tries") or 0)
        log(f"{len(empty)} piece(s) came back empty; scanning them again")
        video = storage.presign(video_key, SIGN_S)
        scripts = lip_script_inputs(show, ep)
        ok = storage.work_key(show, ep, f"lips_cloud/{send}_empty_{extra:02d}.tar.gz")
        sent = submit_lip_piece(show, ep, video, empty, ok, send, f"empty_{extra:02d}")
        nid, ok = sent if isinstance(sent, tuple) else (sent, ok)
        watch["ids"] = [nid]
        watch["pieces"] = {nid: {"i": 1000 + extra, "ranges": empty, "ok": ok}}
        watch["empty_tries"] = extra + 1
        watch["collected"] = []
        return {"pending": True, "watch": watch,
                "info": {"on_machine": 0, "waiting": 1, "done": 0, "total": 1}}
    if empty:
        duration_s = float(watch.get("duration_s") or 0)
        cuts = _keep_or_fail_empty_lip_pieces(empty, cuts, nets, duration_s, log)
    (nets / "ranges.json").write_text(json.dumps(cuts))
    files = len(list(nets.glob("range_*.json")))
    want = len(cuts)
    if files < want:
        raise RuntimeError(f"the cloud returned {files} of {want} range files")
    t0 = float(watch.get("t0") or time.time())
    log(f"{files} range files in {time.time() - t0:.0f} s (workers used {worker_s:.0f} s, {retries} retries)")
    return {"ok": True, "files": files, "pieces": n_pieces, "seconds": round(time.time() - t0, 1),
            "worker_seconds": round(worker_s, 1), "retries": retries}


# ---------------- any step, on a rented machine ----------------
# A deployed API box can run none of the 37 pipeline steps: it has no Whisper, no models and no pipeline scripts.
# So rather than an image per step, there is one image with the whole pipeline in it, and the app sends it the
# command it was going to run anyway -- with this machine's paths swapped for placeholders the worker fills in with
# its own. The pipeline scripts are never touched, which is the rule in CLAUDE.md.
#
#   {PY} {FPY}   the pipeline's python (the worker has one python for both)
#   {SCRIPTS}    adaptation-tool/scripts        {TOOLS}   adaptation-tool
#   {SCENE}      the scene-edit scripts         {MODELS}  the Whisper / sentence models
#   {WORK}       the episode's work folder      {OUT}     the show's output folder
#   {F0} {F1} …  one big input file each (the source video, the dub audio, the font): a signed link
SMALL = 1 << 20                  # a file this size or under travels in the work tar, not on its own
KEEP_LOCAL_MAX = 8 << 20         # JSON/xlsx may land here; videos never do
STREAM_TAR_MIN = 8 << 20         # bigger return tars are unpacked from the HTTP stream, not saved
WEBSITE_SKIP_EXT = {".mp4", ".mov", ".mkv", ".webm", ".m4a", ".wav", ".aac", ".mp3"}
SCRIPT_EXT = {".docx", ".doc", ".txt"}
GET_EXT = WEBSITE_SKIP_EXT | SCRIPT_EXT | {".xlsx", ".srt"}
LOOSE_WORK_FILES = (
    "proxy_540.mp4", "proxy.mp4", "dub_preview.m4a",
    "clean_noglow.mp4", "video_groups.mp4", "video_groups.auto.mp4",
)
# Segment caches the render visit writes under /work. Rebuildable, multi-GB, and the reason TAB EP53
# died with ENOSPC on this box after CHAIN OK: extractall unpacked segs_groups onto the 50 GB disk.
WORK_BACK_SKIP = ("segs/", "segs_groups/", "segs_groups.auto/", "bookends/", "pieces/", "thumbs/")
LOW_DISK = 8 * 10**9             # drop leftover caches across episodes when this much is not free
# Where the worker image puts things (it is our image, so this is known, not guessed).
WORKER = {"{WORK}": "/work", "{OUT}": "/out", "{FILES}": "/files"}
# The work folder's own `config.json` records **absolute paths on this Mac** -- the source video, the dub audio,
# the models, the sheets, the big intermediates -- and many pipeline stages read file paths out of it instead of
# from the command line (dubstitch.py: `cfg["src_video"]`, `cfg.get("video_out")`, ...). So it is translated on the
# way out and translated back on the way in. Only paths change; nothing else in the file is touched.
CONFIG = "config.json"
# The edit lists the render reads. A segment the editor filled with an imported clip names that file in `video`.
EDIT_LISTS = ("manifest_groups.json", "manifest.json")


def _swap_paths(value, pairs):
    """Rewrite whole path prefixes inside a loaded JSON value. -> a new value.

    Doing this as a text replace looks simpler and is badly wrong: `/work` is a substring of `/workspaces` and
    `/out` is a substring of `/output`, so a plain replace turned `/Users/…/conductor/workspaces/…` into
    `/Users/…/conductor/<the work dir>spaces/…` and `…/TGS US_DE/output/…` into `…/TGS US_DE/<the out dir>put/…`.
    It corrupted every path in the file that merely contained those letters -- found by comparing a real run's
    config.json with the Mac's. Matching whole path segments on the parsed JSON cannot do that."""
    if isinstance(value, str):
        for a, b in sorted(pairs, key=lambda kv: len(kv[0]), reverse=True):
            a = str(a).rstrip("/")
            if a and (value == a or value.startswith(a + "/")):
                return str(b).rstrip("/") + value[len(a):]
        return value
    if isinstance(value, list):
        return [_swap_paths(v, pairs) for v in value]
    if isinstance(value, dict):
        # `subs_outputs` is keyed by the video path. Values used to come back as local paths
        # while the keys stayed `/out/...`; local check then reported the files missing (IMTS EP69/70).
        out = {}
        for k, v in value.items():
            nk = _swap_paths(k, pairs) if isinstance(k, str) else k
            out[nk] = _swap_paths(v, pairs)
        return out
    return value


def _point_named_files(value, named):
    """A leftover `/work/input/…` or `/files/F0/…` path becomes the file we actually sent, matched by name.

    TAB EP21/23: after the first render, config.json still said `/work/input/src_video/….mp4`. The tar
    skips `input/`, so the worker probed a missing file even though the same name was in `/files/F0`."""
    if isinstance(value, str):
        name = Path(value).name
        if name in named and (value.startswith(("/work/", "/files/", "/out/")) or not Path(value).is_file()):
            return named[name]
        return value
    if isinstance(value, list):
        return [_point_named_files(v, named) for v in value]
    if isinstance(value, dict):
        return {(_point_named_files(k, named) if isinstance(k, str) else k): _point_named_files(v, named)
                for k, v in value.items()}
    return value


def _swap(text, pairs):
    """`config.json` with its paths pointing at the other machine's copies of the same files."""
    try:
        data = json.loads(text)
    except ValueError:
        return text
    data = _swap_paths(data, pairs)
    named = {}
    for a, b in pairs:
        b = str(b)
        if b == "/files" or b.startswith("/files/"):
            named[Path(a).name] = b
    if named:
        data = _point_named_files(data, named)
    return json.dumps(data, ensure_ascii=False)


KEEP_CONFIG_KEYS = ("translation",)
MEDIA_INPUT_KINDS = ("src_video", "dub_audio")
SCRIPT_INPUT_KINDS = ("dub_script", "src_script")
INPUT_CONFIG_KEYS = MEDIA_INPUT_KINDS + SCRIPT_INPUT_KINDS


def _keep_local_config_keys(previous, incoming_text):
    """A later visit can unpack an older config.json and wipe keys an earlier step wrote.

    TAB EP31: scene/cut packed config before the AI translation finished, then unpacked
    over `translation.out`. The English SRT file stayed; the pointer did not.

    TAB EP15: a later visit left `src_video` as `/files/F0/15.mp4`. ffprobe of that path
    on the next render is empty (`expected 3, got 1` / `float ''`)."""
    try:
        incoming = json.loads(incoming_text)
        old = json.loads(previous)
    except ValueError:
        return incoming_text
    if not isinstance(incoming, dict) or not isinstance(old, dict):
        return incoming_text
    changed = False
    for k in KEEP_CONFIG_KEYS:
        if k in old and not incoming.get(k):
            incoming[k] = old[k]
            changed = True
    for k in INPUT_CONFIG_KEYS:
        old_p = old.get(k)
        if isinstance(old_p, str) and Path(old_p).is_file() and incoming.get(k) != old_p:
            incoming[k] = old_p
            changed = True
    return json.dumps(incoming, ensure_ascii=False) if changed else incoming_text


def ensure_episode_inputs(db, show, ep, log=print):
    """Website-only: the 540px proxy still needs the source on this box. Cloud jobs must not call this
    (masters stay in R2; the worker GETs a signed link)."""
    if db is None or not isinstance(ep, dict) or ep.get("id") is None:
        return
    try:
        storage.fetch_inputs(db, show or {}, ep, kinds=list(MEDIA_INPUT_KINDS), log=log)
    except Exception as ex:
        log(f"could not fetch the source video/audio: {ex}")


def heal_config_inputs(db, ep, W):
    """If config.json still names a rented-machine path, point src_video / dub_audio at this episode's files."""
    one = getattr(db, "one", None)
    if not callable(one) or not isinstance(ep, dict) or ep.get("id") is None:
        return
    conf = Path(W) / CONFIG
    if not conf.is_file():
        return
    try:
        data = json.loads(conf.read_text(encoding="utf-8"))
    except ValueError:
        return
    if not isinstance(data, dict):
        return
    changed = False
    for kind in tuple(INPUT_CONFIG_KEYS) + ("src_srt", "dub_srt"):
        a = one("SELECT path FROM assets WHERE episode_id=? AND kind=? AND role='input'", (ep["id"], kind))
        local = (a or {}).get("path")
        if not local:
            continue
        cur = data.get(kind)
        workerish = isinstance(cur, str) and cur.startswith(("/work/", "/files/", "/out/", "/app/output/"))
        missing_named = isinstance(cur, str) and "src_timed_to_media.srt" in cur and not Path(cur).is_file()
        # Masters are not on Render. Still point config at the asset path so the worker GET
        # uses the same name as the R2 object (EP103 mksrt looked at a leftover /files/F1/…).
        # BTR FR 122 bookends opened /files/F5/src_timed_to_media.srt after that file was never uploaded.
        if workerish or missing_named or not (isinstance(cur, str) and Path(cur).is_file()):
            data[kind] = local
            changed = True
    # Generated SRTs are not upload assets. BTR FR 120/122 bookends kept the rented path
    # /files/F5/src_timed_to_media.srt after that file was never written.
    W = Path(W)
    for kind, pats in (("src_srt", ("*_SRC_sentences.srt", "*_EN_sentences.srt", "*_EN.srt")),
                       ("dub_srt", ("*_FR_sentences.srt", "*_DE_sentences.srt", "*_sentences.srt"))):
        cur = data.get(kind)
        if isinstance(cur, str) and Path(cur).is_file() and "src_timed_to_media.srt" not in cur:
            continue
        hit = None
        for pat in pats:
            found = sorted(p for p in W.glob(pat) if p.is_file() and "timed" not in p.name
                           and not (kind == "dub_srt" and "_SRC_" in p.name))
            if found:
                hit = found[0]
                break
        if hit is None and storage.configured():
            row = one("SELECT s.code, s.profile, e.number FROM episodes e JOIN shows s ON s.id=e.show_id WHERE e.id=?",
                      (ep["id"],))
            if row:
                show = {"code": row["code"]}
                episode = {"number": row["number"]}
                for pat in pats:
                    # R2 names match the work folder: BTRFRUS_EP120_EN_sentences.srt
                    guess = None
                    prefix = f"{row['code']}_EP{row['number']}"
                    if "SRC_sentences" in pat:
                        from . import presets
                        tag = presets.src_tag(row["profile"]) if isinstance(row.get("profile"), dict) else ""
                        guess = f"{prefix}_{tag}_sentences.srt" if tag.endswith("_SRC") else None
                    elif "EN_sentences" in pat:
                        guess = f"{prefix}_EN_sentences.srt"
                    elif pat == "*_EN.srt":
                        guess = f"{prefix}_EN.srt"
                    elif "FR_sentences" in pat:
                        guess = f"{prefix}_FR_sentences.srt"
                    elif "DE_sentences" in pat:
                        guess = f"{prefix}_DE_sentences.srt"
                    if guess and work_or_out_in_cloud(show, episode, guess):
                        hit = W / guess
                        break
        if hit is None:
            continue
        if cur != str(hit):
            data[kind] = str(hit)
            changed = True
    if changed:
        conf.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def heal_config_masters(show, ep, W, O):
    """Point config.json at the usual /out masters so check can GET them from R2.

    KOTU 34: videos were already PUT; retry-check packed src+audio only because clean_final /
    subs_outputs were gone, then reported no clean master on an empty /out."""
    conf = Path(W) / CONFIG
    O = Path(O)
    if not conf.is_file():
        return
    # Disk cleanup removes old output folders; the masters are still in R2.
    O.mkdir(parents=True, exist_ok=True)
    try:
        data = json.loads(conf.read_text(encoding="utf-8"))
    except ValueError:
        return
    if not isinstance(data, dict):
        return
    srt = next(iter(sorted(O.glob("*_english_google.srt"))), None)
    clean_hit = next(iter(sorted(O.glob("*_final_clean.mp4"))), None)
    sub_hits = sorted(O.glob("*_final_*_subs.mp4"))
    pre = None
    if srt:
        pre = srt.name[: -len("_english_google.srt")] if srt.name.endswith("_english_google.srt") else None
    if not pre and clean_hit:
        pre = clean_hit.name[: -len("_final_clean.mp4")]
    nm = {}
    from . import presets
    try:
        prof = (show or {}).get("profile") if isinstance(show, dict) else {}
        if isinstance(prof, str):
            prof = json.loads(prof)
        if isinstance(prof, dict) and prof.get("labels") and prof.get("file_prefix") \
                and (show or {}).get("code") is not None:
            nm = presets.names(show["code"], ep["number"], prof)
    except Exception:
        nm = {}
    if not pre:
        if nm.get("en_srt"):
            srt = O / nm["en_srt"]
            pre = srt.name[: -len("_english_google.srt")] if srt.name.endswith("_english_google.srt") else None
    if not pre:
        return
    mapping = next(iter(sorted(O.glob("*_mapping.xlsx"))), None)
    if mapping is None and nm.get("mapping"):
        mapping = O / nm["mapping"]
    if mapping:
        data["sheet_out"] = str(mapping)
    review = next(iter(sorted(O.glob("*scene_edit*.xlsx"))), None) or next(
        iter(sorted(O.glob("*dynamic_groups_review*.xlsx"))), None)
    if review is None:
        review = next(iter(sorted(O.glob("*_qc.xlsx"))), None) or mapping
    if review:
        data["groups_review"] = str(review)
    clean = O / f"{pre}_final_clean.mp4"
    if sub_hits:
        subs = sub_hits
    elif nm.get("dub_subs"):
        subs = [O / nm["dub_subs"]]
        if (O / nm["en_subs"]).is_file() or not envfile.skip_en_subs():
            subs.append(O / nm["en_subs"])
    else:
        dub_l = "de"
        mapping = next(iter(sorted(O.glob("*_mapping.xlsx"))), None)
        if mapping and mapping.stem.endswith("_mapping"):
            parts = mapping.stem.split("_")
            if len(parts) >= 3:
                dub_l = parts[-3]
        subs = [O / f"{pre}_final_{dub_l}_subs.mp4"]
        en = O / f"{pre}_final_en_subs.mp4"
        if en.is_file() or not envfile.skip_en_subs():
            subs.append(en)
    data["clean_final"] = str(clean)
    meta = {}
    for p, old in (data.get("subs_outputs") or {}).items():
        meta[Path(p).name] = old if isinstance(old, dict) else {}
    srt_path = str(srt) if srt else str(O / f"{pre}_english_google.srt")
    data["subs_outputs"] = {
        str(p): dict(meta.get(p.name) or {}, **({"srt": srt_path} if "srt" not in (meta.get(p.name) or {}) else {}))
        for p in subs
    }
    conf.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


# Which earlier step writes each small file (used so tests with a half graph still start).
FILE_PRODUCER = {
    "sentences_src.json": "sentences_src",
    "sentences_dub.json": "sentences_dub",
    "prep.json": "analyze",
    "config.json": "analyze",
    "lips_nets/ranges.json": "lip_gpu",
    "broll_library/broll_library.json": "library",
    "decisions.json": "decisions",
    "rows.json": "sheet",
    "manifest.json": "manifest",
    "lipsync.json": "lipsync",
    "manifest_groups.json": "groups",
}

# Files a later step reads. Do not send / start that step until these exist (on this box or in R2).
STEP_INPUT_FILES = {
    "match": (),
    "analyze": ("sentences_src.json", "sentences_dub.json"),
    "merged": ("prep.json",),
    "decisions": ("prep.json",),
    "translate": (CONFIG,),
    "lips": ("lips_nets/ranges.json",),
    "lip_mesh": ("lips_nets/ranges.json",),
    "lip_merge": ("lips_nets/ranges.json",),
    "facemap": ("lips_nets/ranges.json", "broll_library/broll_library.json"),
    "cut": ("prep.json", "decisions.json"),
    "sheet": ("prep.json", "decisions.json"),
    "lipsync": (CONFIG, "prep.json", "rows.json", "manifest.json"),
    "groups": (CONFIG, "prep.json", "rows.json", "manifest.json"),
}
# Files the visit must bring back before we mark it done (so dependents do not start empty).
STEP_OUTPUT_FILES = {
    "match": ("prep.json", "sentences_src.json", "sentences_dub.json", CONFIG),
    "sentences_src": ("sentences_src.json",),
    "sentences_dub": ("sentences_dub.json",),
    "words_dub": ("sentences_dub.json",),
    "analyze": ("prep.json", CONFIG),
    "merged": ("merged.txt",),
    "lip_gpu": ("lips_nets/ranges.json",),
    "lips": ("lips_range",),
    "library": ("broll_library/broll_library.json",),
    "groups": ("manifest_groups.json",),
    "scene": ("manifest_groups.json",),
}


def required_work_files(name):
    """Small files this visit cannot run without. Early steps (lip, words) may still start with no config.

    Render/dynsrt packed without config.json on IT-DE 17 after cleanup. That send must fail here, not on the worker."""
    extra = list(STEP_INPUT_FILES.get(name) or ())
    if name in CHAIN or name in CHAIN_NAMES or name in ("check", "dynsrt", "translate", "qc", "episode_cpu"):
        need = [CONFIG]
        if name in CHAIN or name in CHAIN_NAMES or name in ("check", "qc", "episode_cpu"):
            need.append("manifest_groups.json")
        if name == "qc" and "sentences_dub.json" not in need:
            need.append("sentences_dub.json")
        for n in extra:
            if n not in need:
                need.append(n)
        return need
    return extra


def _work_tar_relpaths(W, name):
    """Files packed into work_in. Under 1 MB, plus required JSON even when the sim matrix is bigger.

    mkdec.py is `open(W+'/prep.json')` with `{work}` as the directory. `_send_large_work_files` only
    tokenises paths that appear on the command line, so an oversized prep.json used to be neither in
    the tar nor a GET (TGSEEDESP EP1/EP2: FileNotFoundError /work/prep.json). Videos still stay out."""
    W = Path(W)
    seen, out = set(), []
    for p in W.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(W)
        s = rel.as_posix()
        if s == "input" or s.startswith("input/"):
            continue
        # Videos and previous-step SRTs travel as signed GETs. The CPU fetches them.
        # Packing them into the tar pulled gigabytes onto Render (BOD ep2 dub SRT).
        if Path(s).suffix.lower() in WEBSITE_SKIP_EXT or Path(s).suffix.lower() == ".srt":
            continue
        if p.stat().st_size <= SMALL:
            out.append(rel)
            seen.add(s)
    for s in required_work_files(name):
        if s in seen:
            continue
        p = W / s
        if not p.is_file():
            continue
        if Path(s).suffix.lower() in WEBSITE_SKIP_EXT or s == "input" or s.startswith("input/"):
            continue
        out.append(Path(s))
        seen.add(s)
    return out


def produced_work_files(name):
    """Small files this visit must leave in the work folder before dependents may start."""
    return list(STEP_OUTPUT_FILES.get(name) or ())


def chain_finished_without_videos(name, output):
    """True when a render-tail visit returned COMPLETED but put no videos.

    The website used to mark render done from the worker status. KOTU FR US SUBS
    13/16/127 sat IN_PROGRESS then COMPLETED/timeout with nothing in R2."""
    if name not in CHAIN_NAMES and name not in ("tail", "render_tail"):
        return None
    sent = (output or {}).get("sent")
    if not sent:
        return None
    if sent.get("out") or sent.get("work"):
        return None
    loose = sent.get("loose") if isinstance(sent.get("loose"), dict) else {}
    if loose.get("out") or loose.get("work"):
        return None
    return "completed with no output videos"


def work_files_named_in_cmds(named_cmds, work_dir=None):
    """Small previous-step files packed commands open (the dub SRT, etc.).

    Retry used to send the render tail without `BODDEUS_EP2_DE.srt` because it was not
    required, then die after the cut on FileNotFoundError."""
    W = Path(work_dir) if work_dir else None
    need, seen = [], set()
    flags = {"--srt", "--en-srt", "--dub-srt", "--src-srt"}
    for _n, cmd in named_cmds or []:
        args = [str(a) for a in (cmd or [])]
        for i, a in enumerate(args):
            path = None
            if a in flags and i + 1 < len(args):
                path = args[i + 1]
            elif a.endswith(".srt") and not a.startswith("-"):
                path = a
            if not path:
                continue
            rel = _cmd_work_relpath(path, W)
            if rel and rel not in seen:
                seen.add(rel)
                need.append(rel)
    return need


def work_files_named_in_config(work_dir):
    """SRTs config.json points at (check opens cfg['dub_srt'], often the *_sentences.srt).

    Those files are skipped from the work tar. If they are only named in config, packing
    used to leave them off the GET list; BOD ep2 check then FileNotFound on the CPU."""
    W = Path(work_dir) if work_dir else None
    need, seen = [], set()
    if not W:
        return need
    conf = W / CONFIG
    if not conf.is_file():
        return need
    try:
        data = json.loads(conf.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return need
    for value in _walk_strings(data):
        if not isinstance(value, str) or Path(value).suffix.lower() != ".srt":
            continue
        s = value.replace("\\", "/")
        if s.startswith("/out/") or "/output/" in s:
            continue
        rel = _cmd_work_relpath(value, W)
        if rel and rel not in seen:
            seen.add(rel)
            need.append(rel)
    return need


def _cmd_work_relpath(path, work_dir):
    s = str(path or "").replace("\\", "/")
    if s.startswith("{WORK}/"):
        return s[len("{WORK}/"):]
    if s.startswith("/work/"):
        return s[len("/work/"):]
    p = Path(s)
    if work_dir:
        try:
            return p.resolve().relative_to(Path(work_dir).resolve()).as_posix()
        except (ValueError, OSError):
            pass
        name = Path(s).name
        if name and (Path(work_dir) / name).suffix.lower() == ".srt":
            return name
    if p.suffix.lower() == ".srt" and "/" not in s.rstrip("/") and "{" not in s:
        return p.name
    return None


def work_or_out_in_cloud(show, ep, rel):
    """True when the CPU can GET this previous-step file from R2. Does not download onto Render."""
    if not storage.configured() or not rel:
        return False
    name = Path(rel).name
    keys = [storage.work_key(show, ep, rel), storage.out_key(show, ep, name)]
    if "/" not in str(rel).replace("\\", "/"):
        keys.append(storage.work_key(show, ep, name))
    for key in keys:
        try:
            if storage.head(key):
                return True
        except Exception:
            continue
    return False


def _note_r2_get(ep, rel):
    """Remember a work file the worker must GET. This website does not download it."""
    bag = ep.setdefault("_r2_gets", [])
    rel = str(rel).replace("\\", "/").lstrip("/")
    if rel and rel not in bag:
        bag.append(rel)


def work_get_url(show, ep, rel):
    """Signed GET for one work file already in R2. None when the object is not there."""
    rel = str(rel).replace("\\", "/").lstrip("/")
    name = Path(rel).name
    keys = [storage.work_key(show, ep, rel), storage.out_key(show, ep, name)]
    if "/" not in rel:
        keys.append(storage.work_key(show, ep, name))
    for key in keys:
        try:
            if storage.head(key):
                return storage.presign(key, SIGN_S)
        except Exception:
            continue
    return None


def r2_work_places(show, ep):
    """Place list so the CPU downloads work files from R2 straight into /work."""
    place = []
    for rel in ep.get("_r2_gets") or []:
        url = work_get_url(show, ep, rel)
        if not url:
            continue
        rel = str(rel).replace("\\", "/").lstrip("/")
        place.append({"name": Path(rel).name, "dests": [f"/work/{rel}"], "url": url})
    return place


def _read_config_for_links(show, ep, W, log):
    """One small GET of config.json so this box can sign the video links named inside it.

    The rest of the work folder stays in R2. The CPU downloads those by link."""
    dest = Path(W) / CONFIG
    if dest.is_file():
        return
    key = storage.work_key(show, ep, CONFIG)
    try:
        if not storage.head(key):
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        storage.download(key, dest)
        log("read config.json from storage so the video links can be signed")
    except Exception as ex:
        log(f"could not read config.json link: {ex}")


def ensure_work_for_cloud(show, ep, name, log=print, extra=()):
    """Do not download the episode onto this website. Files already in R2 go to the CPU as links.

    Refuse to send only when a required file is neither here nor in R2."""
    W = Path(ep["work_dir"])
    need = list(required_work_files(name))
    if "manifest_groups.json" in need:
        try:                                                 # a cleaned source: its data travels in the work tar
            from .cleanup import attach
            attach.restore(show, ep)
        except Exception as ex:
            log(f"could not look for the cleaning data: {ex}")
    for n in extra or ():
        if n and n not in need:
            need.append(n)
    _read_config_for_links(show, ep, W, log)
    if "manifest_groups.json" in need:
        storage.promote_edit_list(W)
    missing = []
    linked = []
    only_in_old_tar = []
    for n in need:
        if (W / n).is_file():
            continue
        if work_or_out_in_cloud(show, ep, n):
            _note_r2_get(ep, n)
            linked.append(n)
            continue
        only_in_old_tar.append(n)
    # One-CPU and face map must post. Unpacking an old 276-file tar here is what
    # kept the job on "sending" and off the RunPod queue (BOD 14).
    if only_in_old_tar and name not in ("episode_cpu", "facemap"):
        try:
            storage.fetch_work_files(
                show, ep, log=log, force=True, need_edit_list="manifest_groups.json" in only_in_old_tar,
                need_files=only_in_old_tar)
        except Exception as ex:
            log(f"could not fetch work files: {ex}")
        if "manifest_groups.json" in need:
            storage.promote_edit_list(W)
    elif only_in_old_tar:
        log("skipping old work tars; posting the CPU job with links")
        only_in_old_tar = []
    if linked:
        log(f"{len(linked)} work file link(s), not downloaded onto this website")
    for n in only_in_old_tar:
        if (W / n).is_file():
            continue
        if work_or_out_in_cloud(show, ep, n):
            _note_r2_get(ep, n)
            continue
        missing.append(n)
    if missing:
        raise RuntimeError(
            f"cannot send {name}: missing {', '.join(missing)} (not on this box and not in the cloud work files). "
            "Retry this step after those files are in R2 — do not Process again")
    if name == "cut":
        prepare_cut_decisions(W, log=log)


def _steps_that_write(rel):
    """Step names that create this work file on the worker disk."""
    name = Path(rel).name.lower()
    produced = {
        "proxy_540.mp4": {"proxy"},
        "proxy.mp4": {"proxy"},
        "dub_preview.m4a": {"proxy"},
        "clean_noglow.mp4": {"bookends", "before_render", "render"},
        "video_groups.mp4": {"render", "before_render"},
        "video_groups.auto.mp4": {"render", "before_render"},
        "video_groups_nosubs.mp4": {"render", "before_render"},
    }
    if name in produced:
        return produced[name]
    if not name.endswith(".srt"):
        return set()
    src = "_en" in name or "_src" in name or name.endswith("_us.srt")
    if "sentences" in name:
        # mksrt.py writes <base>_sentences.srt next to <base>.srt; words reads it before sentences_* runs.
        return {"mksrt_src", "sentences_src"} if src else {"mksrt_dub", "sentences_dub"}
    if src:
        return {"mksrt_src", "words_src"}
    return {"mksrt_dub", "words_dub"}


def _tar_can_hold(rel):
    """work_sync.tar.gz stores json, srt, and spec.py. It does not store proxy or masters."""
    name = Path(rel).name
    return name == "spec.py" or name.endswith(".json") or name.endswith(".srt")


def _real_object(key):
    """A HEAD that returns size 0 is not a file a retry can download."""
    found = storage.head(key)
    if not found:
        return None
    if int(found.get("size") or 0) <= 0:
        return None
    return key


def send_edited_subs(show, ep, path, rel):
    """The subtitles saved in the editor go to R2 just before a visit opens them. -> their key, or None.

    They are written on the website, by a person, so nothing else puts them there in time: the first edit was looked
    for in the last visit's work tar (made before the edit), and a later edit opened the copy of the one before."""
    p = Path(path)
    if not re.fullmatch(r"subs_edited_[a-z]+\.srt", p.name) or not p.is_file():
        return None
    key = storage.work_key(show, ep, rel)
    storage.put_file(str(p), key)
    return key


def sync_older_than_render(db, show, ep):
    """True when the last visit's work tar was written before the last Render press: what this website sends is newer."""
    asked = render_asked_at(db, ep)
    if not asked:
        return False
    try:
        made = storage.stamp((storage.head(storage.work_key(show, ep, "work_sync.tar.gz")) or {}).get("modified"))
    except Exception:
        return False
    return bool(made and made < asked)


def resolve_chain_media(show, ep, rel, earlier_steps):
    """Where a retry should open a work file.

    'get' is a real R2 object. 'work' is written by an earlier step of this same
    job, or restored from the last visit's work tar. 'missing' means the previous
    step never uploaded it, so signing a link would 404 on an empty machine.
    """
    rel = str(rel).replace("\\", "/").lstrip("/")
    # This job writes the file before anyone reads it. An old R2 copy must not
    # hide that, or translate would open the previous SRT instead of the new one.
    if _steps_that_write(rel) & set(earlier_steps or []):
        return "work", None
    key = storage.work_key(show, ep, rel)
    if _real_object(key):
        return "get", key
    if _tar_can_hold(rel):
        sync = storage.work_key(show, ep, "work_sync.tar.gz")
        if _real_object(sync):
            return "sync", sync
    return "missing", None


def _work_path_this_visit_writes(path, work_dir):
    """A file this visit creates is opened under /work, not /files/F0.

    Tokenising a missing dub SRT or proxy to /files made translate, sharpness,
    transitions and subs_dub die with FileNotFoundError (BOD 14, 46, 70)."""
    p = Path(path)
    root = Path(work_dir)
    try:
        rel = p.resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        name = p.name
        rel = name
    return "/work/" + rel


def prepare_cut_decisions(W, log=print):
    """After R2 fetch, rewrite spec.py so mkdec cannot restore overlapping automatic matches.

    GODSEEDDEUS 114/118: resolve ran on this box, then fetch_work_files put the old spec back,
    mkdec rebuilt decisions.json with groups 0, and sheet saw the same shared-footage pairs."""
    from .pipeline import decisions as dec
    W = Path(W)
    if not (W / "prep.json").is_file() or not (W / "decisions.json").is_file():
        return
    joined, extra, covered = [], [], []
    try:
        dec.refresh_spec(W)
        covered = dec.cover_flagged(W)
        spec, joined, extra = dec.resolve_overlaps(W)
    except Exception as ex:
        log(f"cut spec: left decisions as fetched ({ex})")
        spec = None
    if spec is None:
        return
    log(f"cut spec: joined {len(joined)} neighbour group(s), resolved {len(extra)} far overlap(s)"
        + (f", covered {len(covered)} leftover row(s)" if covered else ""))
    return spec, joined, extra


def tokenise(cmd, work_dir, out_dir, cfg, files=None):
    """One command line as the worker should see it. -> (cmd, {token: local path of a big file})

    Everything that is a path on this machine becomes a placeholder. What is left over and is a real file -- the
    source video, the dub audio, the subtitle font -- gets a token of its own and travels as a signed link.
    `files` is reused when several commands share one job, so the same video is always `{F0}`."""
    app_dir = str(Path(__file__).resolve().parent.parent)       # app/backend: facemap and qc import `dubstudio`
    prefixes = [("{SCRIPTS}", str(cfg.scripts)), ("{SCENE}", str(cfg.scene_dir)), ("{MODELS}", str(cfg.models_dir)),
                ("{TOOLS}", str(cfg.tools_dir)), ("{WORK}", str(work_dir)), ("{OUT}", str(out_dir)),
                ("{APP}", app_dir)]
    prefixes.sort(key=lambda kv: len(kv[1]), reverse=True)      # longest first: {SCRIPTS} is inside {TOOLS}
    exact = {str(cfg.pipeline_python): "{PY}", str(cfg.face_python): "{FPY}", "{py}": "{PY}", "{fpy}": "{FPY}"}
    out, files = [], (files if files is not None else {})
    for arg in cmd:
        if arg in exact:
            out.append(exact[arg]); continue
        arg = arg.replace("{scripts}", str(cfg.scripts))
        for token, real in prefixes:
            if real and arg.startswith(real):
                arg = token + arg[len(real):]
                break
        if arg.startswith("/") and (Path(arg).is_file() or Path(arg).suffix.lower() in GET_EXT):
            # Missing locally: previous visit PUT it to R2. Tokenise so the worker GETs it.
            token = next((t for t, p in files.items() if p == arg), None)
            if token is None:
                token = f"{{F{len(files)}}}"
                files[token] = arg
            arg = token
        out.append(arg)
    return out, files


def _send_large_work_files(cmd, work_dir, files):
    """Replace a `{WORK}/…` path with a file token when the work tar will not carry that file.

    The tar skips anything over 1 MB, and it skips the whole `input/` folder (the uploaded video, audio and
    script live there, and the big ones already travel as their own links). A script is small, so it used to
    be neither: the worker was told `/work/input/…/script.docx` and the file was not in the tar. The render
    tail does not come through here one step at a time, so a multi-GB master is not uploaded between those
    steps either. -> (cmd, files)"""
    out = []
    for arg in cmd:
        if isinstance(arg, str) and arg.startswith("{WORK}/"):
            rel = arg[len("{WORK}/"):]
            local = Path(work_dir) / rel
            left_out = rel == "input" or rel.startswith("input/")
            media = Path(rel).suffix.lower() in GET_EXT
            # input/ and previous-visit videos are not in the work tar. Tokenise even when this box has no copy.
            if left_out or media or (local.is_file() and local.stat().st_size > SMALL):
                token = next((t for t, p in files.items() if p == str(local)), None)
                if token is None:
                    token = f"{{F{len(files)}}}"
                    files[token] = str(local)
                arg = token
        out.append(arg)
    return out, files


def _resolve_media_path(W, O, value):
    """A path from config.json / the edit list, including leftover worker paths, as a file on this box."""
    if not isinstance(value, str) or not value.startswith("/"):
        return None
    p = Path(value)
    if p.is_file():
        return p
    if value == "/work" or value.startswith("/work/"):
        q = Path(W) / value[len("/work"):].lstrip("/")
        if q.is_file():
            return q
    if value == "/out" or value.startswith("/out/"):
        q = Path(O) / value[len("/out"):].lstrip("/")
        if q.is_file():
            return q
    if value.startswith("/files/"):
        name = Path(value).name
        for folder in (Path(W) / "input", Path(W)):
            if not folder.is_dir():
                continue
            hits = [h for h in folder.rglob(name) if h.is_file()]
            if hits:
                return hits[0]
    return None


def _walk_strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str):
                yield k
            yield from _walk_strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_strings(v)


def _cmd_wants_script(cmd):
    """mksrt --script is the only pipeline flag that opens the .docx/.txt script."""
    return any(str(c) == "--script" for c in (cmd or []))


def _files_named_in_config(W, O, already, want_script=False):
    """The big files a step needs may be named **only inside config.json**, never on the command line.
    `dubstitch.py manifest --work W` is the whole command, and `cmd_manifest` then does
    `probe_duration_ms(cfg["src_video"])`. Found the hard way: the first real cloud `manifest` died on
    `could not convert string to float: ''` -- ffprobe of a file that was never sent. -> {token: path}

    A path that is not on this box still goes as a token: the worker GETs it from R2 (previous visit)."""
    conf = W / CONFIG
    if not conf.exists():
        return {}
    try:
        data = json.loads(conf.read_text(encoding="utf-8"))
    except ValueError:
        return {}
    out, seen = {}, set(already.values())
    root_w, root_o = str(W), str(O)
    for value in _walk_strings(data):
        if not isinstance(value, str) or not value.startswith("/") or value in seen:
            continue
        p = _resolve_media_path(W, O, value)
        if p is None:
            if Path(value).suffix.lower() not in GET_EXT:
                continue
            if value.startswith("/work/"):
                p = Path(W) / value[len("/work/"):]
            elif value.startswith("/out/"):
                p = Path(O) / value[len("/out/"):]
            else:
                p = Path(value)
        value = str(p)
        if value in seen:
            continue
        if Path(value).suffix.lower() in SCRIPT_EXT and not want_script:
            continue
        try:
            size = p.stat().st_size if p.is_file() else SMALL + 1
        except OSError:
            size = SMALL + 1
        rel = value[len(root_w) + 1:] if value.startswith(root_w + "/") else None
        in_out = value.startswith(root_o + "/") or value.startswith("/out/")
        media = Path(value).suffix.lower() in GET_EXT
        if in_out:
            # Small /out sheets travel with the visit; masters live in R2 after render_tail PUT.
            # Skipping a missing local mp4 left check with 0 videos (KOTU 34).
            if p.is_file() and size <= SMALL:
                continue
            if not p.is_file() and not media:
                continue
        elif rel is not None and not (rel == "input" or rel.startswith("input/") or size > SMALL or media):
            continue
        elif not p.is_file() and not media:
            continue
        out[f"{{F{len(already) + len(out)}}}"] = value
        seen.add(value)
    return out


def _fold_name(name):
    return re.sub(r"\s+", " ", str(name or "")).strip().lower()


def _localise_cmd_inputs(cmd, db, ep):
    """A leftover `/files/F1/….docx` from a previous send becomes this episode's script/video path.

    Matching and lip opening both died on python-docx opening that worker path with no GET (WBT EP101).
    EP102 still missed when the leftover name had `Fl__gel` and the asset was `Flügel` — then pick
    the episode's dub_script (one script per episode), not the mangled basename."""
    one_q = getattr(db, "q", None) if db is not None else None
    if not callable(one_q) or not isinstance(ep, dict) or ep.get("id") is None:
        return list(cmd or [])
    try:
        rows = one_q("SELECT path, kind FROM assets WHERE episode_id=? AND role='input'", (ep["id"],))
    except Exception:
        return list(cmd or [])
    by_fold, by_kind = {}, {}
    for a in rows or []:
        p = a.get("path") or ""
        if not p:
            continue
        by_fold[_fold_name(Path(p).name)] = p
        if a.get("kind"):
            by_kind[a["kind"]] = p
    work = Path(ep["work_dir"]) if ep.get("work_dir") else None
    src_name = _fold_name(Path(by_kind.get("src_video") or "").name)
    dub_name = _fold_name(Path(by_kind.get("dub_audio") or "").name)
    argv0 = Path(str((cmd or [""])[0])).name.lower()
    wants_script = _cmd_wants_script(cmd)
    input_prev = ("--script", "--media", "--video", "--input", "-i")
    output_prev = ("--out", "-o", "--out-dir", "--out-json")
    output_names = {n.lower() for n in LOOSE_WORK_FILES}
    out, prev = [], ""
    for c in cmd or []:
        leftover = isinstance(c, str) and c.startswith(("/files/", "/work/", "/out/", "/app/output/"))
        if leftover and Path(c).suffix.lower() in GET_EXT:
            suf = Path(c).suffix.lower()
            name = Path(c).name
            writes = (prev in output_prev or name.lower() in output_names
                      or (argv0.startswith("ffmpeg") and prev not in input_prev))
            # A file this visit WRITES. Binding it to dub_audio made ffmpeg
            # "Output …mp3 same as Input #0" (TGS 16, WBT 103). Binding --out to
            # src_video made bookends save over Episode_17_1.mp4.
            if writes:
                if work is not None and (src_name and _fold_name(name) == src_name or
                                         (prev in output_prev and name.startswith("Episode_"))):
                    c = str(work / "clean_noglow.mp4")
                elif work is not None and dub_name and _fold_name(name) == dub_name:
                    c = str(work / "dub_preview.m4a")
                elif work is not None and (c.startswith("/files/") or name.lower() in output_names):
                    c = str(work / name)
                out.append(c)
                prev = c if isinstance(c, str) else ""
                continue
            hit = by_fold.get(_fold_name(name))
            if hit and suf in SCRIPT_EXT and not wants_script:
                hit = None
            if not hit and prev in input_prev:
                if suf in SCRIPT_EXT and wants_script:
                    hit = by_kind.get("dub_script") or by_kind.get("src_script")
                elif suf in {".m4a", ".wav", ".aac", ".mp3"}:
                    hit = by_kind.get("dub_audio")
                elif suf in {".mp4", ".mov", ".mkv", ".webm"}:
                    hit = by_kind.get("src_video")
            elif not hit and suf in SCRIPT_EXT and wants_script:
                # Only mksrt --script opens the Word file. Binding a leftover
                # .docx onto lip scan / render made those visits GET it and die.
                hit = by_kind.get("dub_script") or by_kind.get("src_script")
            out.append(hit or c)
        else:
            out.append(c)
        prev = c if isinstance(c, str) else ""
    return out


def _input_asset_files(db, ep, already, want_script=False):
    """Point the job at src_video / dub_audio. The .docx script rides only when this visit
    has mksrt --script. Local file if this box still has it; otherwise the asset path is
    enough for `_file_in_cloud` to presign the R2 object (worker pulls; Render does not)."""
    out, seen = {}, set(already.values())
    q = getattr(db, "q", None) if db is not None else None
    if not callable(q) or not isinstance(ep, dict) or ep.get("id") is None:
        return out
    kinds = MEDIA_INPUT_KINDS + (SCRIPT_INPUT_KINDS if want_script else ())
    placeholders = ",".join("?" * len(kinds))
    try:
        rows = q(f"SELECT path, r2_key, kind FROM assets WHERE episode_id=? AND kind IN "
                 f"({placeholders}) AND role='input'",
                 (ep["id"],) + kinds)
    except Exception:
        return out
    for a in rows or []:
        p = Path(a.get("path") or "")
        key = str(p) if str(p) not in ("", ".") else (a.get("r2_key") or "")
        if not key or key in seen:
            continue
        is_script = (a.get("kind") in SCRIPT_INPUT_KINDS) or Path(key).suffix.lower() in SCRIPT_EXT
        if is_script and not want_script:
            continue
        # input/ is never in the work tar. A 40 KB .docx used to be skipped as "small" and the worker
        # opened /files/F1/….docx with nothing there (WBT matching / mksrt).
        in_input = "input" in p.parts or is_script
        if p.is_file() and p.stat().st_size <= SMALL and not in_input:
            continue
        out[f"{{F{len(already) + len(out)}}}"] = key
        seen.add(key)
    return out


def _media_place_list(files, W, O=None):
    """Where the rented machine must put each big file, including `/work/input/…` if that is what config.json says."""
    place, W = [], Path(W)
    O = Path(O) if O else None
    for token, path in files.items():
        p = Path(path)
        dests = [f"{WORKER['{FILES}']}/{token.strip('{}')}/{p.name}"]
        try:
            dests.append("/work/" + p.resolve().relative_to(W.resolve()).as_posix())
        except ValueError:
            if "input" in p.parts:
                dests.append("/work/" + "/".join(p.parts[p.parts.index("input"):]))
        if p.suffix.lower() == ".srt":
            dests.append(f"/work/{p.name}")
        if p.suffix.lower() in WEBSITE_SKIP_EXT:
            dests.append(f"{WORKER['{OUT}']}/{p.name}")
            if O:
                try:
                    dests.append("/out/" + p.resolve().relative_to(O.resolve()).as_posix())
                except (ValueError, OSError):
                    pass
        place.append({"name": p.name, "dests": dests})
    return place


def _used_clip_files(W, already):
    """Imported clips the editor actually placed on the timeline.

    The edit list stores each one as a segment's `video` path. A file of 1 MB or under already rides in the
    work tar. A bigger one does not, so it goes as its own link, the same way the source video does. A clip
    that was imported and never used is left here. -> {token: path}"""
    out, seen = {}, set(already.values())
    root = str(W)
    for name in EDIT_LISTS:
        path = W / name
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        for seg in data.get("segments") or []:
            value = seg.get("video") if isinstance(seg, dict) else None
            if not isinstance(value, str) or not value.startswith("/") or value in seen:
                continue
            p = _resolve_media_path(W, W, value)
            if p is None:
                continue
            value = str(p)
            if value in seen:
                continue
            inside = value == root or value.startswith(root + "/")
            if inside and p.stat().st_size <= SMALL:
                continue
            out[f"{{F{len(already) + len(out)}}}"] = str(p)
            seen.add(value)
    return out


def _work_patches(W, there):
    """Rewrite this machine's paths inside the files the worker reads for its inputs.

    config.json names the source video. The edit list names an imported clip. Both have to say where the
    file is on the worker, or the render looks for a path that only exists here."""
    patch = {}
    for name in (CONFIG, *EDIT_LISTS):
        if (W / name).is_file():
            patch[name] = lambda s, pairs=there: _swap(s, pairs)
    return patch


def _tar(paths, root, dest, patch=None):
    """Tar a list of paths (relative to root), rewriting the text of any file named in `patch`.
    -> how many went in."""
    import io
    n = 0
    with tarfile.open(dest, "w:gz") as t:
        for p in paths:
            full = Path(root) / p
            if not full.is_file():
                continue
            fn = (patch or {}).get(str(p))
            if fn:
                data = fn(full.read_text(encoding="utf-8")).encode()
                info = tarfile.TarInfo(str(p)); info.size = len(data)
                t.addfile(info, io.BytesIO(data))
            else:
                t.add(full, arcname=str(p))
            n += 1
    return n


def stage_current_app(work):
    """Copy this process's `dubstudio` (ai.py + library.py) into W/_app.

    The baked worker image has an older `/opt/app`. library.py's `_app_dir` is parents[2] of the script, so
    `{WORK}/_app/dubstudio/pipeline/library.py` imports THIS closer / cache lock, not the image's. -> the script path."""
    pkg = Path(__file__).resolve().parent
    dest = Path(work) / "_app" / "dubstudio"
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    for name in ("__init__.py", "ai.py", "presets.py", "sharpness_tool.py", "timeline.py"):
        src = pkg / name
        if src.is_file():
            shutil.copy2(src, dest / name)
    pipe = dest / "pipeline"
    pipe.mkdir()
    src_pipe = pkg / "pipeline"
    # Copy every pipeline script. A name list dropped decisions.py (sheet wait) and
    # apply_scene.py (use_scene) — the CPU then died on a missing file even though
    # the step order was already correct. timeline.py is imported by apply_scene.
    for src in sorted(src_pipe.glob("*.py")):
        shutil.copy2(src, pipe / src.name)
    return pipe / "library.py"


def stage_translate_fallback(work):
    """Claude fallback for Google 429: translate_ai.py + wrapper travel with the matching visit."""
    stage_current_app(work)
    return Path(work) / "_app" / "dubstudio" / "pipeline" / "translate_visit.py"


def stage_sharpness_tool(work):
    """Preview sharpness rides the matching CPU. It must survive stage_current_app's rmtree."""
    stage_current_app(work)
    return Path(work) / "_app" / "dubstudio" / "sharpness_tool.py"


def missing_work_python(cmd, work):
    """`.py` paths under the work folder that the rented machine would be told to open, but this box does not have.

    WBT 101: sharpness pointed at `/work/_app/dubstudio/sharpness_tool.py` after translate staging deleted it."""
    miss, W = [], Path(work)
    root = W.resolve()
    for arg in cmd or []:
        if not isinstance(arg, str) or not arg.lower().endswith(".py"):
            continue
        if arg.startswith("{WORK}/"):
            p = W / arg[len("{WORK}/"):]
        elif arg.startswith("/work/"):
            p = W / arg[len("/work/"):]
        else:
            p = Path(arg)
            try:
                p.resolve().relative_to(root)
            except ValueError:
                continue
        if not p.is_file():
            shown = arg[len("{WORK}/"):] if arg.startswith("{WORK}/") else p.name
            # spec.py is the decisions file the CPU waits for. It is not a script,
            # and a from-scratch episode does not have it yet. Only staged code
            # under _app or _pipe has to be on this box before the machine is rented.
            if shown.startswith("_app/") or shown.startswith("_pipe/") or "/_app/" in shown or "/_pipe/" in shown:
                miss.append(shown)
    return miss


def assert_chain_python_is_packed(packed, work):
    """Fail on this box before the visit, not with exit 2 on a rented CPU."""
    missing = []
    for item in packed or []:
        missing.extend(missing_work_python(item.get("cmd") or [], work))
    if missing:
        raise RuntimeError("not packed for the rented machine: " + ", ".join(dict.fromkeys(missing)))


def stage_lipmesh(work):
    """Copy this image's lipmesh.py into W/_pipe. The rented image still crashes on an empty ffmpeg slice."""
    src = Path(__file__).resolve().parent / "pipeline" / "lipmesh.py"
    dest_dir = Path(work) / "_pipe"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / "lipmesh.py"
    shutil.copy2(src, dest)
    return dest


def stage_lipmerge(work):
    """Copy this image's lipmerge.py into W/_pipe. The rented image still drops a 1-frame gap."""
    src = Path(__file__).resolve().parent / "pipeline" / "lipmerge.py"
    dest_dir = Path(work) / "_pipe"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / "lipmerge.py"
    shutil.copy2(src, dest)
    return dest


def point_lipmerge_at_staged(cmd, work):
    """Rewrite a lip_merge command so the worker runs the copy we just staged under W/_pipe."""
    script = stage_lipmerge(work)
    out = []
    for c in cmd or []:
        if str(c).endswith("lipmerge.py"):
            out.append(str(script))
        else:
            out.append(c)
    return out


def stage_scene(work):
    """Copy the scene edit this box is running into W/_app, plus the grouping helper and dubstitch it imports.

    The rented image would otherwise run an older scene edit. The script looks for dubstudio next to itself
    and for dubstitch under pipeline_tools two folders up. -> the slowfix_edit.py path."""
    pkg = Path(__file__).resolve().parent
    app = Path(work) / "_app"
    dest = app / "dubstudio"
    # Full pipeline pack first. The named list below used to skip decisions.py / ai_match.py
    # / fast_trim.py when a later rerun never hit library.
    stage_current_app(work)
    pipe = dest / "pipeline"
    for name in ("slowfix_edit.py", "keep_grouping.py", "apply_scene.py", "broll_policy.py", "who_rows.py",
                 "library_cast.py", "story_beat.py"):
        src = pkg / "pipeline" / name
        if src.is_file():
            shutil.copy2(src, pipe / name)
    timeline = pkg / "timeline.py"
    if timeline.is_file():
        shutil.copy2(timeline, dest / "timeline.py")
    stage_dubstitch(work)
    tools = app / "pipeline_tools"
    tools.mkdir(parents=True, exist_ok=True)
    for name in ("dubstitch.py", "pngsubs.py", "dynsubs.py"):
        src = Path(work) / "_pipe" / name
        if src.is_file():
            shutil.copy2(src, tools / name)
    return pipe / "slowfix_edit.py"


def point_lipmesh_at_staged(cmd, work):
    """Rewrite a lip_mesh command so the worker runs the copy we just staged under W/_pipe."""
    script = stage_lipmesh(work)
    out = []
    for c in cmd or []:
        if str(c).endswith("lipmesh.py"):
            out.append(str(script))
        else:
            out.append(c)
    return out


def point_library_at_staged_app(cmd, work):
    """Rewrite a library command so the worker runs the copy we just staged under W/_app."""
    script = stage_current_app(work)
    out = []
    for c in cmd or []:
        if str(c).endswith("library.py"):
            out.append(str(script))
        else:
            out.append(c)
    return out


CLEAN_RENDER_FILES = ("__init__.py", "adaptive.py", "geometry.py", "mapping.py")


def stage_dubstitch(work):
    """Copy this image's dubstitch.py and the modules it imports from the same folder (pngsubs, dynsubs).

    The rented image concatenates leftover .ok files without the mp4. Staging only dubstitch.py made
    `import pngsubs` look in /work/_pipe and miss the worker's /opt/dubstudio/scripts copy (TAB EP20)."""
    src_dir = Path(__file__).resolve().parents[1] / "pipeline_tools"
    dest_dir = Path(work) / "_pipe"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / "dubstitch.py"
    shutil.copy2(src_dir / "dubstitch.py", dest)
    for name in ("pngsubs.py", "dynsubs.py"):
        src = src_dir / name
        if src.is_file():
            shutil.copy2(src, dest_dir / name)
    clean_src = Path(__file__).resolve().parent / "cleanup"        # subtitles on a cleaned source
    clean_dest = dest_dir / "cleanrender"
    clean_dest.mkdir(exist_ok=True)
    for name in CLEAN_RENDER_FILES:
        shutil.copy2(clean_src / name, clean_dest / name)
    fonts = src_dir / "fonts"
    if fonts.is_dir():
        dest_fonts = dest_dir / "fonts"
        dest_fonts.mkdir(exist_ok=True)
        for f in fonts.iterdir():
            if f.is_file() and f.suffix.lower() in (".otf", ".ttf", ".ttc"):
                shutil.copy2(f, dest_fonts / f.name)
    return dest


def point_lipgpu_at_staged(cmd, work):
    """The image's lipgpu.py is not today's file. Copy this repo's into the job."""
    src = None
    here = Path(__file__).resolve()
    for folder in (here.parents[1] / "pipeline_tools", here.parents[3] / "pipeline_tools"):
        if (folder / "lipgpu.py").is_file():
            src = folder / "lipgpu.py"
            break
    if src is None:
        raise RuntimeError("lipgpu.py is not on this box, so the rented machine would run the old crash")
    dest_dir = Path(work) / "_pipe"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / "lipgpu.py"
    shutil.copy2(src, dest)
    for name in ("lipfast.py", "lipdetect.py"):
        extra = src.parent / name
        if extra.is_file():
            shutil.copy2(extra, dest_dir / name)
    return [str(dest) if str(c).endswith("lipgpu.py") else c for c in (cmd or [])]


def point_dubstitch_at_staged(cmd, work):
    """Rewrite a command so the worker runs the copy we just staged under W/_pipe."""
    script = stage_dubstitch(work)
    out = []
    for c in cmd or []:
        if str(c).endswith("dubstitch.py"):
            out.append(str(script))
        else:
            out.append(c)
    return out


def stage_mksrt(work):
    """Copy this image's mksrt.py and srtclean.py into W/_pipe.

    The rented image still pastes a "Word Count: N" header, and a lowercase
    [ambience voice] note, onto the dub SRT. Both files travel with the job:
    mksrt imports srtclean from its own folder, and dubstitch from the scripts
    folder the worker starts in."""
    here = Path(__file__).resolve()
    src_dir = None
    candidates = [here.parents[1] / "pipeline_tools"]
    if len(here.parents) > 3:
        candidates.append(here.parents[3] / "pipeline_tools")
    for folder in candidates:
        if (folder / "mksrt.py").is_file() and (folder / "srtclean.py").is_file():
            src_dir = folder
            break
    if src_dir is None:
        raise FileNotFoundError("mksrt.py")
    dest_dir = Path(work) / "_pipe"
    dest_dir.mkdir(parents=True, exist_ok=True)
    for name in ("mksrt.py", "srtclean.py"):
        shutil.copy2(src_dir / name, dest_dir / name)
    return dest_dir / "mksrt.py"


def point_mksrt_at_staged(cmd, work):
    """Rewrite an mksrt command so the worker runs the copy we just staged under W/_pipe."""
    script = stage_mksrt(work)
    out = []
    for c in cmd or []:
        if str(c).endswith("mksrt.py"):
            out.append(str(script))
        else:
            out.append(c)
    return out


def stage_mkdec(work):
    """Copy this box's mkdec.py. The rented image still requires spaced Latin words inside CJK text."""
    here = Path(__file__).resolve()
    candidates = [here.parents[1] / "pipeline_tools"]
    if len(here.parents) > 3:
        candidates.append(here.parents[3] / "pipeline_tools")
    src = next((folder / "mkdec.py" for folder in candidates if (folder / "mkdec.py").is_file()), None)
    if src is None:
        raise FileNotFoundError("mkdec.py")
    dest_dir = Path(work) / "_pipe"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / "mkdec.py"
    shutil.copy2(src, dest)
    return dest


def point_mkdec_at_staged(cmd, work):
    script = stage_mkdec(work)
    out = []
    for c in cmd or []:
        if str(c).endswith("mkdec.py"):
            out.append(str(script))
        else:
            out.append(c)
    return out


def stage_sentences(work):
    """Copy claude_sentences.py and ai.py into W/_app so matching does not use /opt/scene/pipeline.

    The rented image has no claude_sentences.py there (WBT 101–109: exit 2, can't open file).
    parents[2] of the staged script is W/_app, which has dubstudio/ai.py."""
    pkg = Path(__file__).resolve().parent
    dest = Path(work) / "_app" / "dubstudio"
    dest.mkdir(parents=True, exist_ok=True)
    for name in ("__init__.py", "ai.py"):
        src = pkg / name
        if src.is_file():
            shutil.copy2(src, dest / name)
    pipe = dest / "pipeline"
    pipe.mkdir(parents=True, exist_ok=True)
    pinit = pkg / "pipeline" / "__init__.py"
    if pinit.is_file():
        shutil.copy2(pinit, pipe / "__init__.py")
    src = pkg / "pipeline" / "claude_sentences.py"
    if not src.is_file():
        raise FileNotFoundError("claude_sentences.py")
    shutil.copy2(src, pipe / "claude_sentences.py")
    jp = pkg / "pipeline" / "jp_sentences.py"
    if jp.is_file():
        shutil.copy2(jp, pipe / "jp_sentences.py")
    return pipe / "claude_sentences.py"


def stage_qc_final(work):
    """Copy this box's qc_final.py. The rented image still assigns a float to `ov` then calls it (WBT 101)."""
    pkg = Path(__file__).resolve().parent
    dest = Path(work) / "_app" / "dubstudio"
    dest.mkdir(parents=True, exist_ok=True)
    for name in ("__init__.py", "ai.py"):
        src = pkg / name
        if src.is_file():
            shutil.copy2(src, dest / name)
    pipe = dest / "pipeline"
    pipe.mkdir(parents=True, exist_ok=True)
    pinit = pkg / "pipeline" / "__init__.py"
    if pinit.is_file():
        shutil.copy2(pinit, pipe / "__init__.py")
    src = pkg / "pipeline" / "qc_final.py"
    if not src.is_file():
        raise FileNotFoundError("qc_final.py")
    shutil.copy2(src, pipe / "qc_final.py")
    return pipe / "qc_final.py"


def point_qc_at_staged(cmd, work):
    """Rewrite a qc command so the worker runs the copy under W/_app, not /opt/scene/pipeline."""
    script = stage_qc_final(work)
    out = []
    for c in cmd or []:
        if str(c).endswith("qc_final.py"):
            out.append(str(script))
        else:
            out.append(c)
    return out


def point_sentences_at_staged(cmd, work):
    """Rewrite a sentences_src command so the worker runs the copy under W/_app."""
    script = stage_sentences(work)
    out = []
    for c in cmd or []:
        if str(c).endswith("claude_sentences.py"):
            out.append(str(script))
        else:
            out.append(c)
    return out


def stage_facemap(work):
    """Copy this image's facemap.py into W/_pipe.

    The rented GPU image dies when Claude names a group that is not a ≥4-face cluster (TAB EP48 KeyError 83).
    Staging this copy means a Retry uses the skip, without rebuilding `:face-gpu`."""
    here = Path(__file__).resolve()
    src = None
    for p in (here.parents[1] / "pipeline_tools" / "facemap.py",
              here.parents[3] / "pipeline_tools" / "facemap.py" if len(here.parents) > 3 else None):
        if p is not None and p.is_file():
            src = p
            break
    if src is None:
        raise FileNotFoundError("facemap.py")
    dest_dir = Path(work) / "_pipe"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / "facemap.py"
    shutil.copy2(src, dest)
    story = Path(__file__).resolve().parent / "pipeline" / "storynames.py"
    if story.is_file():
        shutil.copy2(story, dest_dir / "storynames.py")
    return dest


def point_facemap_at_staged(cmd, work):
    """Rewrite a facemap command so the worker runs the copy we just staged under W/_pipe."""
    script = stage_facemap(work)
    out = []
    for c in cmd or []:
        if str(c).endswith("facemap.py"):
            out.append(str(script))
        else:
            out.append(c)
    return out


def _scratch_tar(work, ep, name, part):
    """Local tar used while talking to R2. W.parent is the shared library/work folder, so the name must include
    the episode: eleven render tails used to write `_render_tail_work_in.tar.gz` at once, and the PUT
    (Content-Length of one file, body of another) failed with Too much/little data."""
    return Path(work).parent / f"_{ep['id']}_{name}_{part}.tar.gz"


def skip_work_back(name):
    """True when this member of the work return tar is a throwaway render cache."""
    name = (name or "").replace("\\", "/").lstrip("./")
    return any(name == p.rstrip("/") or name.startswith(p) for p in WORK_BACK_SKIP)


def keep_returned_on_website(name, size=0, kind="work"):
    """Small JSON/SRT/xlsx stay on this box. Videos stay in R2 (worker PUT / stream)."""
    name = (name or "").replace("\\", "/").lstrip("./")
    if kind == "work" and skip_work_back(name):
        return False
    if Path(name).suffix.lower() in WEBSITE_SKIP_EXT:
        return False
    if size and size > KEEP_LOCAL_MAX:
        return False
    return True


def _put_returned_large(show, ep, kind, name, src, size, keep_dir=None):
    """Park a worker video in R2. If the PUT fails, keep the file here so it is not discarded
    (IMTS DE 162: DE-subs never reached R2 and a deploy then stuck the upload at 0 KB)."""
    if not show or not ep or not src:
        _discard(src)
        return None
    name = (name or "").replace("\\", "/").lstrip("./")
    if kind == "out":
        key = storage.out_key(show, ep, Path(name).name)
        dest_dir = Path(keep_dir or ep.get("output_dir") or ".")
        dest = dest_dir / Path(name).name
    else:
        key = storage.work_key(show, ep, name)
        dest_dir = Path(keep_dir or ep.get("work_dir") or ".")
        dest = dest_dir / name
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    with open(tmp, "wb") as f:
        shutil.copyfileobj(src, f)
    try:
        storage.put_file(tmp, key)
        tmp.unlink(missing_ok=True)
        return key
    except Exception:
        try:
            tmp.replace(dest)
        except Exception:
            tmp.unlink(missing_ok=True)
        raise


def _discard(src):
    if src is None:
        return
    try:
        while src.read(8 << 20):
            pass
    except Exception:
        pass


def unpack_returned_tar(tar_path, root, kind="work", show=None, ep=None, stream=None):
    """Write the rented machine's small files onto this box. -> (wrote, skipped).

    Videos are not written here: they are PUT to R2 (by the worker, or streamed from this tar).
    Work segment caches stay off this disk (TAB EP53: extractall of segs_groups after CHAIN OK)."""
    wrote = skipped = 0
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    base = root.resolve()

    def _one(m, src):
        nonlocal wrote, skipped
        name = (m.name or "").replace("\\", "/").lstrip("./")
        if not name or name.endswith("/") or not getattr(m, "isreg", lambda: False)():
            return
        size = int(getattr(m, "size", 0) or 0)
        if kind == "work" and skip_work_back(name):
            skipped += 1
            _discard(src)
            return
        if not keep_returned_on_website(name, size, kind=kind):
            skipped += 1
            if Path(name).suffix.lower() in WEBSITE_SKIP_EXT or (size and size > KEEP_LOCAL_MAX):
                try:
                    _put_returned_large(show, ep, kind, name, src, size, keep_dir=root)
                except Exception:
                    pass
            else:
                _discard(src)
            return
        dest = (root / name).resolve()
        try:
            dest.relative_to(base)
        except ValueError:
            _discard(src)
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        if src is None:
            return
        with open(dest, "wb") as f:
            shutil.copyfileobj(src, f)
        wrote += 1

    if stream is not None:
        with tarfile.open(fileobj=stream, mode="r|gz") as t:
            for m in t:
                if not m.isreg():
                    continue
                src = t.extractfile(m)
                _one(m, src)
        return wrote, skipped
    with tarfile.open(tar_path) as t:
        for m in t.getmembers():
            if not m.isreg():
                continue
            src = t.extractfile(m)
            if src is None:
                continue
            with src:
                _one(m, src)
    return wrote, skipped


def ingest_returned_tar(key, tar_path, root, kind, show=None, ep=None, log=print, size_hint=0):
    """Bring a worker return tar onto this box: stream when it is large so Render never stores the videos.

    Size comes from the worker's `sent.bytes`. Do not HEAD R2 here — a missing key waits 30s and
    hangs tests / the tick when the env has real credentials."""
    size = int(size_hint or 0)
    if size >= STREAM_TAR_MIN:
        client = ctx = resp = None
        try:
            client, ctx, resp = storage.object_stream(key)
            wrote, skipped = unpack_returned_tar(
                None, root, kind=kind, show=show, ep=ep, stream=storage._HttpFile(resp))
        finally:
            if ctx is not None:
                ctx.__exit__(None, None, None)
            if client is not None:
                client.close()
        return wrote, skipped
    storage.download(key, tar_path)
    try:
        return unpack_returned_tar(tar_path, root, kind=kind, show=show, ep=ep)
    finally:
        Path(tar_path).unlink(missing_ok=True)
        for leftover in Path(tar_path).parent.glob(Path(tar_path).name + "*.part"):
            leftover.unlink(missing_ok=True)


_disk_lock = threading.Lock()


def _maybe_free_disk(work, log=print, db=None, keep_episode_id=None):
    """When this box is tight, drop leftover caches, leftover tars, and published videos already in R2."""
    W = Path(work)
    parent = W.parent if W.parent.is_dir() else W
    try:
        free = shutil.disk_usage(parent).free
    except OSError:
        return
    if free >= LOW_DISK:
        return
    if not _disk_lock.acquire(blocking=False):
        return
    try:
        try:
            free = shutil.disk_usage(parent).free
        except OSError:
            return
        if free >= LOW_DISK:
            return
        log(f"disk has {free / 1e9:.1f} GB free; making room")
        storage.free_disk(W, log=log, db=db, keep_episode_id=keep_episode_id)
    finally:
        _disk_lock.release()


def _queue_returned_outputs(db, show, ep, log=print):
    """The /out files of this step go to R2 now, not at the publish step after the whole episode."""
    if not (db and show and show.get("profile") and storage.configured()
            and storage.settings().get("auto_upload")):
        return
    from . import deliver
    files = deliver.deliverables(show, ep, None)
    if not any(f.get("exists") for f in files):
        return
    rows = storage.queue_uploads(db, show, ep, files, user_id=show.get("owner_id"))
    log(f"{len(rows)} output file(s) queued for the cloud (this step, not waiting for publish)")


def _transient_cloud_error(msg):
    """A rented machine died on a 5xx while fetching or putting a signed file. Safe to send the same job once more."""
    s = str(msg).lower()
    return any(x in s for x in (
        "http error 500", "http error 502", "http error 503", "http error 504",
        "internal server error", "bad gateway", "gateway timeout", "service unavailable",
        "connection reset", "remote disconnected", "timed out", "timeout",
        "idle workers ignored the queue",
        "on a machine with no finish",
        "completed with no output videos",
        "the machine job is gone",
    ))


def _work_srt_names(show, ep):
    """Dub and source SRT names mksrt writes under /work (burn file + *_sentences.srt)."""
    names, seen = [], set()

    def add(name):
        name = Path(str(name or "")).name
        if name.lower().endswith(".srt") and name not in seen:
            seen.add(name)
            names.append(name)

    W = Path((ep or {}).get("work_dir") or "")
    conf = W / CONFIG if W else None
    if conf and conf.is_file():
        try:
            data = json.loads(conf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        for value in _walk_strings(data):
            s = str(value or "").replace("\\", "/")
            if "/out/" in s or "/output/" in s:
                continue
            add(value)
    try:
        from . import epslot, presets
        prof = (show or {}).get("profile") or {}
        labels = str(prof.get("labels") or "")
        if prof.get("file_prefix") and labels:
            d_label = prof.get("dub_label") or labels.split(",")[0]
            src = presets.src_tag(prof)
            n = epslot.file_n(ep["number"])
            for d in (d_label, src):
                pre = prof["file_prefix"].format(SHOW=str(show.get("code") or "").upper(), N=n, D=d)
                add(f"{pre}.srt")
                add(f"{pre}_sentences.srt")
    except Exception:
        pass
    return names


def _loose_output_puts(show, ep):
    """Signed PUTs so the worker uploads videos itself. Unknown names still ride in the tar."""
    work, out = {}, {}
    if not show or not ep:
        return work, out
    for rel in LOOSE_WORK_FILES:
        work[rel] = storage.presign(storage.work_key(show, ep, rel), SIGN_S, method="PUT")
    for name in _work_srt_names(show, ep):
        try:
            work[name] = storage.presign(storage.work_key(show, ep, name), SIGN_S, method="PUT")
        except Exception:
            continue
    try:
        from . import presets
        prof = (show or {}).get("profile") or {}
        if prof.get("file_prefix") and prof.get("labels"):
            names = [n for n in presets.names(show["code"], ep["number"], prof).values() if n]
            mapping = presets.names(show["code"], ep["number"], prof).get("mapping") or ""
            if re.search(r"_[a-z]{2}_[a-z]{2}_mapping[^/]*\.xlsx$", mapping):
                for kind in ("dynamic_groups_review", "lipsync_review"):
                    names.append(re.sub(r"_[a-z]{2}_[a-z]{2}_mapping[^/]*\.xlsx$", f"_{kind}.xlsx", mapping))
            for name in names:
                out[Path(name).name] = storage.presign(
                    storage.out_key(show, ep, Path(name).name), SIGN_S, method="PUT")
    except Exception:
        pass
    return work, out


def _missing_get_is_fatal(name, path):
    """True when packing must stop because this GET is an input the worker will open.

    Face map reads the source video, library JSON and lip nets. Config still names the
    dub SRT; that file lives on the CPU and is not in R2 as a GET (BOD 91)."""
    p = Path(path)
    if "input" in p.parts or p.suffix.lower() in SCRIPT_EXT:
        return True
    # Face map and the one-CPU visit do not open the dub sentences file.
    # Config still names it. Raising here failed BOD 14 before a GPU ever started.
    # A check or a render-only visit does open the SRT, and must still stop.
    if p.suffix.lower() == ".srt" and name not in ("facemap", "episode_cpu"):
        return True
    return False


def run_command(db, show, ep, name, cmd, cfg, log=print, on_progress=None, timeout=7200, preset_files=None, kind="cpu",
                release_log=None, retry_wait=60, defer_wait=False, since=None):
    """Run one pipeline step on a rented machine. -> the worker's answer.

    The episode's small work files go up as one tar, the big inputs as signed GET links. The worker GETs
    those and PUTs videos to signed keys; this box only unpacks JSON/SRT. Raises RuntimeError with the
    step's own log when it fails, so a failure reads like a local one.
    `preset_files` keeps `{F0}` etc. assigned by a caller that already tokenised several commands (the render tail).
    `since`: only videos made after this time count as this visit's result."""
    since = since or render_asked_at(db, ep)
    if release_log:
        held = latest_running_job(release_log, kind=kind)
        release_previous(release_log, kind=kind, log=log)
        if held and defer_wait:
            log(f"{name}: keeping rented {kind} machine (job {held})")
            return {"pending": True, "watch": {
                "mode": "command", "kind": kind, "name": name, "ids": [held], "kept": True,
            }}
    send = new_send()
    W, O = Path(ep["work_dir"]), Path(ep["output_dir"])
    _maybe_free_disk(W, log, db=db, keep_episode_id=ep.get("id"))
    # Small JSON only. Do not fetch src/audio onto Render (IMTS IT-DE 23/35 dynsrt, docs/17 C6).
    ensure_work_for_cloud(show, ep, name, log=log)
    heal_config_inputs(db, ep, W)
    if name in ("check", "qc") or name in CHAIN_NAMES:
        heal_config_masters(show, ep, W, O)
    cmd = _localise_cmd_inputs(cmd, db, ep)
    if name == "library":
        cmd = point_library_at_staged_app(cmd, W)
        log("library: this box's ai.py/library.py travel with the job (the rented image is older)")
    if name == "lip_mesh":
        cmd = point_lipmesh_at_staged(cmd, W)
        log("lip_mesh: this box's lipmesh.py travels with the job (the rented image still crashes on an empty slice)")
    if name == "facemap" or any(str(c).endswith("facemap.py") for c in (cmd or [])):
        cmd = point_facemap_at_staged(cmd, W)
        log("facemap: this box's facemap.py travels with the job (the rented image dies when Claude names a missing group)")
    if any(str(c).endswith("lipmerge.py") for c in (cmd or [])):
        cmd = point_lipmerge_at_staged(cmd, W)
        log("lip merge: this box's lipmerge.py travels with the job (the rented image drops a 1-frame gap)")
    if any(str(c).endswith("dubstitch.py") for c in (cmd or [])):
        cmd = point_dubstitch_at_staged(cmd, W)
        log("this box's dubstitch.py travels with the job (the rented image concatenates leftover .ok files without the mp4)")
    if any(str(c).endswith("mksrt.py") for c in (cmd or [])):
        cmd = point_mksrt_at_staged(cmd, W)
        log("mksrt: this box's mksrt.py and srtclean.py travel with the job "
            "(the rented image pastes Word Count and ambience notes onto the dub SRT)")
    if any(str(c).endswith("mkdec.py") for c in (cmd or [])):
        cmd = point_mkdec_at_staged(cmd, W)
        log("mkdec: this box's mkdec.py travels with the job "
            "(the rented image treats spaced kana as a missing keyword)")
    if any(str(c).endswith("claude_sentences.py") for c in (cmd or [])):
        cmd = point_sentences_at_staged(cmd, W)
        log("sentences: this box's claude_sentences.py travels with the job "
            "(the rented image has no /opt/scene/pipeline copy)")
    if any(str(c).endswith("qc_final.py") for c in (cmd or [])):
        cmd = point_qc_at_staged(cmd, W)
        log("qc: this box's qc_final.py travels with the job "
            "(the rented image overwrites overlap() with a float)")
    if any(str(c).endswith("slowfix_edit.py") for c in (cmd or [])):
        staged_scene = stage_scene(W)
        cmd = [str(staged_scene) if str(c).endswith("slowfix_edit.py") else c for c in cmd]
        log("scene: this box's slowfix_edit.py travels with the job "
            "(unused-edge shot=None used to KeyError on the sheet dump)")
    cmd_t, files = tokenise(cmd, W, O, cfg)
    if preset_files:
        files.update(preset_files)
    want_script = _cmd_wants_script(cmd) or any(
        Path(p).suffix.lower() in SCRIPT_EXT for p in files.values())
    files.update(_files_named_in_config(W, O, files, want_script=want_script))
    files.update(_input_asset_files(db, ep, files, want_script=want_script))
    # A later step can need a big file an earlier step wrote into the work folder (the 540 px preview).
    # The work tar only carries files of 1 MB or under, so that file goes as its own link, like the source video.
    cmd_t, files = _send_large_work_files(cmd_t, W, files)
    clips = _used_clip_files(W, files)
    if clips:
        files.update(clips)
        log(f"{len(clips)} imported clip(s) the editor used, sent with this job")

    job = {"step": "command", "name": name, "cmd": cmd_t, "outputs": {}}

    # how this Mac's paths read on the worker, for config.json (and back again afterwards)
    there = [(str(W), WORKER["{WORK}"]), (str(O), WORKER["{OUT}"]), (str(cfg.models_dir), "/opt/models"),
             (str(cfg.scripts), "/opt/dubstudio/scripts"), (str(cfg.tools_dir), "/opt/dubstudio")]
    for token, path in files.items():
        there.append((path, f"{WORKER['{FILES}']}/{token.strip('{}')}/{Path(path).name}"))

    work_in_key = out_in_key = None
    # Small files, plus required JSON over 1 MB (prep.json sim matrix). Videos stay out of this tar.
    small = _work_tar_relpaths(W, name)
    oversized = [p for p in small if (W / p).is_file() and (W / p).stat().st_size > SMALL]
    if oversized:
        log("work tar also includes " + ", ".join(
            f"{p.as_posix()} ({(W / p).stat().st_size} bytes)" for p in oversized)
            + f" — required for {name}")
    if small:
        tar = _scratch_tar(W, ep, name, "work_in")
        try:
            n = _tar(small, W, tar, patch=_work_patches(W, there) or None)
        except OSError as e:
            if e.errno != 28:
                raise
            log("disk full packing the work tar; making room")
            tar.unlink(missing_ok=True)
            _maybe_free_disk(W, log, db=db, keep_episode_id=ep.get("id"))
            n = _tar(small, W, tar, patch=_work_patches(W, there) or None)
        work_in_key = storage.work_key(show, ep, step_object(name, "work_in", send))
        storage.put_file(tar, work_in_key)
        tar.unlink(missing_ok=True)
        job["work_in"] = storage.presign(work_in_key, SIGN_S)
        log(f"{n} work files sent up")
    if O.is_dir():
        osmall = [p.relative_to(O) for p in O.rglob("*") if p.is_file() and p.stat().st_size <= SMALL]
        if osmall:
            tar = _scratch_tar(W, ep, name, "out_in")
            _tar(osmall, O, tar)
            out_in_key = storage.work_key(show, ep, step_object(name, "out_in", send))
            storage.put_file(tar, out_in_key)
            tar.unlink(missing_ok=True)
            job["out_in"] = storage.presign(out_in_key, SIGN_S)

    # the big inputs, each as a signed link (uploaded once; an episode's video is reused by every step)
    file_keys = {}
    if files:
        job["files"], job["names"] = {}, {}
        ready = {}
        for token, path in files.items():
            p = Path(path)
            try:
                r2k = _file_in_cloud(db, show, ep, p)
            except FileNotFoundError:
                # A previous failed render leaves video_out in config.json. Signing that
                # key when R2 has no object is clipstry EP4: worker GET 404 in ~17s.
                # Previous-step SRTs are inputs. Packing without a GET left BOD ep2 FileNotFound
                # on the CPU after the cut. Face map does not burn SRTs.
                if _missing_get_is_fatal(name, p):
                    raise
                log(f"{p.name} is not in the cloud yet; this visit writes it")
                continue
            file_keys[token] = r2k
            job["files"][token] = storage.presign(r2k, SIGN_S)
            job["names"][token] = p.name
            ready[token] = path
        if ready:
            job["place"] = _media_place_list(ready, W, O)
            for item, token in zip(job["place"], ready):
                item["url"] = job["files"][token]
            log(f"{len(ready)} big input file(s) ready in the cloud")

    work_links = r2_work_places(show, ep)
    if work_links:
        job.setdefault("place", [])
        job["place"].extend(work_links)
        log(f"{len(work_links)} work file(s) sent as links")

    back_work = storage.work_key(show, ep, step_object(name, "work_out", send))
    back_out = storage.work_key(show, ep, step_object(name, "out_out", send))
    loose_work, loose_out = _loose_output_puts(show, ep)
    job["outputs"] = {"work": storage.presign(back_work, SIGN_S, method="PUT"),
                      "out": storage.presign(back_out, SIGN_S, method="PUT"),
                      "loose": {"work": loose_work, "out": loose_out}}

    if ai_key_allowed():
        job["env"] = {k: v for k in ("OPENROUTER_API_KEY", "OPENROUTER_CLAUDE_MODEL", "OPENROUTER_FAST_MODEL",
                                     "OPENROUTER_BASE", "AI_PROVIDER", "AI_CACHE")
                      if (v := envfile.get(k))}

    def _resign():
        if work_in_key:
            job["work_in"] = storage.presign(work_in_key, SIGN_S)
        if out_in_key:
            job["out_in"] = storage.presign(out_in_key, SIGN_S)
        for token, r2k in file_keys.items():
            job["files"][token] = storage.presign(r2k, SIGN_S)
        loose_work, loose_out = _loose_output_puts(show, ep)
        job["outputs"] = {"work": storage.presign(back_work, SIGN_S, method="PUT"),
                          "out": storage.presign(back_out, SIGN_S, method="PUT"),
                          "loose": {"work": loose_work, "out": loose_out}}

    deadline = time.time() + timeout
    n, done, failed = 0, {}, {}

    def _tail_finished(st):
        if name not in CHAIN_NAMES and name not in ("check", "qc"):
            return False
        return visit_can_close(show, ep, _status_log(st), since)

    while True:
        left = deadline - time.time()
        if left < 20:
            break
        jid = submit(job, kind=kind)
        log(f"{name}: sent to a rented {kind} machine (job {jid})" + (f" (ticket {n + 1})" if n else ""))
        if defer_wait:
            payload = {k: v for k, v in job.items() if k != "env"}
            return {"pending": True, "watch": {
                "mode": "command", "kind": kind, "name": name, "ids": [jid], "send": send,
                "back_work": back_work, "back_out": back_out, "there": there,
                "deadline": deadline, "tries": n, "payload": payload,
                "work_in_key": work_in_key, "out_in_key": out_in_key, "file_keys": file_keys, "since": since,
            }}
        stall = command_stall_seconds()
        done, failed = wait([jid], on_progress=on_progress, timeout=left, kind=kind,
                            finished=_tail_finished,
                            progress_stuck_s=stall if stall > 0 else None)
        if not failed:
            res0 = (list(done.values())[0] or {}).get("output") or {}
            miss = chain_finished_without_videos(name, res0)
            if miss:
                failed = {jid: miss}
            else:
                break
        reason = list(failed.values())[0]
        if not _transient_cloud_error(reason):
            break
        n += 1
        pause = 15 if "idle workers ignored" in str(reason).lower() else retry_wait
        log(f"{name}: {reason}; episode stays running — new ticket in {pause:.0f} s (try {n})")
        time.sleep(min(pause, max(0, deadline - time.time() - 15)))
        _resign()
    if failed:
        raise RuntimeError(f"the cloud could not run {name}: {list(failed.values())[0]}")
    return apply_command_result(db, show, ep, {
        "name": name, "back_work": back_work, "back_out": back_out, "there": there, "since": since,
    }, list(done.values())[0], log)


def apply_command_result(db, show, ep, watch, st, log=print):
    """Ingest a COMPLETED command visit. Used by the wait path and by the tick watcher."""
    name = watch["name"]
    back_work, back_out = watch.get("back_work"), watch.get("back_out")
    there = watch.get("there") or []
    since = watch.get("since") or render_asked_at(db, ep)
    W, O = Path(ep["work_dir"]), Path(ep["output_dir"])
    res = (st or {}).get("output") or {}
    if isinstance(res, str):
        res = {"log": res}
    if res.get("log"):
        log(res["log"])
    if visit_can_close(show, ep, res.get("log") or "", since) or (
            (st or {}).get("status") == "COMPLETED" and masters_already_up(show, ep, since)):
        if not visit_can_close(show, ep, res.get("log") or "", since):
            log("the three videos are already in the cloud; closing this render")
        res["ok"] = True
        res.setdefault("rc", 0)

    sent = res.get("sent") or {}
    _maybe_free_disk(W, log, db=db, keep_episode_id=ep.get("id"))
    prev_cfg = (W / CONFIG).read_text(encoding="utf-8") if (W / CONFIG).is_file() else None
    # /out first. Do not download videos onto this box (P1). Small JSON/SRT only.
    # Still ingest when the visit failed: TAB EP31 check died after /out was already PUT.
    loose = sent.get("loose") or {}
    if isinstance(loose, dict) and (loose.get("out") or loose.get("work")):
        log("worker uploaded output videos to the cloud (not downloaded here)")
    for which, key, root in (("out", back_out, O), ("work", back_work, W)):
        if not key or not sent.get(which):
            continue
        tar = _scratch_tar(W, ep, name, f"{which}_back")
        hint = (sent.get(which) or {}).get("bytes") if isinstance(sent.get(which), dict) else 0
        try:
            wrote, skipped = ingest_returned_tar(
                key, tar, root, which, show=show, ep=ep, log=log, size_hint=hint)
        except FileNotFoundError:
            log("the download file vanished; fetching the results again")
            try:
                wrote, skipped = ingest_returned_tar(
                    key, tar, root, which, show=show, ep=ep, log=log, size_hint=hint)
            except (FileNotFoundError, tarfile.ReadError, tarfile.CompressionError, EOFError) as e:
                if visit_can_close(show, ep, res.get("log") or "", since):
                    log(f"{which} tar missing after CHAIN OK; masters already on R2, not renting again ({e})")
                    continue
                raise
        except tarfile.ReadError as e:
            if visit_can_close(show, ep, res.get("log") or "", since):
                log(f"{which} tar truncated after CHAIN OK; masters already on R2, not renting again ({e})")
                continue
            raise
        except tarfile.CompressionError as e:
            if visit_can_close(show, ep, res.get("log") or "", since):
                log(f"{which} tar unreadable after CHAIN OK; masters already on R2, not renting again ({e})")
                continue
            raise
        except OSError as e:
            if e.errno == 28:
                log("disk full while unpacking; making room and retrying")
                _maybe_free_disk(W, log, db=db, keep_episode_id=ep.get("id"))
                wrote, skipped = ingest_returned_tar(
                    key, tar, root, which, show=show, ep=ep, log=log, size_hint=hint)
            elif visit_can_close(show, ep, res.get("log") or "", since):
                log(f"{which} tar incomplete after CHAIN OK; masters already on R2, not renting again ({e})")
                continue
            else:
                raise
        if skipped:
            log(f"{which}: kept {wrote} small files, left {skipped} videos/caches in the cloud")
        if which == "out":
            try:
                _queue_returned_outputs(db, show, ep, log)
            except Exception as e:
                log(f"outputs not queued yet: {e}")
        else:
            storage.drop_render_scratch(root)
            back_pairs = [(b, a) for a, b in there]
            for listed in (CONFIG, *EDIT_LISTS):
                back = root / listed
                if back.is_file():
                    swapped = _swap(back.read_text(encoding="utf-8"), back_pairs)
                    if listed == CONFIG and prev_cfg:
                        swapped = _keep_local_config_keys(prev_cfg, swapped)
                    back.write_text(swapped, encoding="utf-8")
            try:
                storage.publish_outputs(db, show, ep, [], work_dir=str(root), log=log)
            except Exception as e:
                log(f"work files not copied to the cloud yet: {e}")
    if not res.get("ok"):
        if visit_can_close(show, ep, res.get("log") or "", since):
            log("worker did not return ok but masters are on R2 after CHAIN OK; closing the visit")
            res["ok"] = True
            res.setdefault("rc", 0)
        else:
            raise RuntimeError(f"{name} failed on the rented machine (exit {res.get('rc')}): "
                               f"{(res.get('log') or res.get('error') or '')[-300:]}")
    log(f"{name}: done in {res.get('seconds')} s; "
        f"{sum(v.get('files', 0) for v in sent.values() if isinstance(v, dict))} files came back")
    return res


def step_outputs_ready(show, ep, name):
    """True when this visit's result files are already in R2, so a leftover watch can close."""
    rels = list(STEP_OUTPUT_FILES.get(name) or ())
    if name == "facemap":
        rels = list(rels) + ["broll_library/face_map.json"]
    if name == "lip_gpu":
        rels = list(rels) + ["lips_nets/ranges.json"]
    if not rels:
        return False
    try:
        return all(storage.head(storage.work_key(show, ep, rel)) for rel in rels)
    except Exception:
        return False


def resubmit_command(watch, log=print):
    """New RunPod ticket for the same packed visit (expired signed URLs get refreshed)."""
    job = dict(watch.get("payload") or {})
    if ai_key_allowed():
        job["env"] = {k: v for k in ("OPENROUTER_API_KEY", "OPENROUTER_CLAUDE_MODEL", "OPENROUTER_FAST_MODEL",
                                     "OPENROUTER_BASE", "AI_PROVIDER", "AI_CACHE")
                      if (v := envfile.get(k))}
    kind = watch.get("kind") or "cpu"
    name = watch.get("name") or "step"
    work_in_key, out_in_key = watch.get("work_in_key"), watch.get("out_in_key")
    file_keys = watch.get("file_keys") or {}
    back_work, back_out = watch.get("back_work"), watch.get("back_out")
    if work_in_key:
        job["work_in"] = storage.presign(work_in_key, SIGN_S)
    if out_in_key:
        job["out_in"] = storage.presign(out_in_key, SIGN_S)
    if file_keys:
        job.setdefault("files", {})
        for token, r2k in file_keys.items():
            job["files"][token] = storage.presign(r2k, SIGN_S)
    if back_work and back_out:
        job["outputs"] = {"work": storage.presign(back_work, SIGN_S, method="PUT"),
                          "out": storage.presign(back_out, SIGN_S, method="PUT"),
                          "loose": job.get("outputs", {}).get("loose") or {}}
    jid = submit(job, kind=kind)
    log(f"{name}: sent to a rented {kind} machine (job {jid}) (ticket {int(watch.get('tries') or 0) + 1})")
    watch = dict(watch)
    watch["ids"] = [jid]
    watch["tries"] = int(watch.get("tries") or 0) + 1
    watch["payload"] = {k: v for k, v in job.items() if k != "env"}
    watch["in_progress_since"] = time.time()
    watch.pop("queued_since", None)
    return watch


# The existing worker only knows one command (`step: command`). The render tail is several commands that must
# share one /work and one /out, so we send a tiny driver as the command and the real steps as a JSON list next
# to it. No image rebuild, no pipeline change: the worker runs `{PY} {WORK}/_cloud_chain.py` the same way it
# runs any other command.
CHAIN_DRIVER = '''\
import json, os, shutil, subprocess, sys, urllib.request
here = os.path.dirname(os.path.abspath(__file__))
jobs = json.loads(open(os.path.join(here, "_cloud_chain.json"), encoding="utf-8").read())
by_name = {}

def remember_files():
    if os.path.isdir("/files"):
        for root, _, names in os.walk("/files"):
            for n in names:
                by_name[n] = os.path.join(root, n)
    if os.path.isdir("/work"):
        for root, _, names in os.walk("/work"):
            for n in names:
                by_name.setdefault(n, os.path.join(root, n))

def geturl(url, dest):
    import urllib.error
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    print("media: downloading %s -> %s" % (os.path.basename(dest), dest), flush=True)
    try:
        with urllib.request.urlopen(url, timeout=1800) as r, open(dest, "wb") as f:
            shutil.copyfileobj(r, f, 8 << 20)
    except urllib.error.HTTPError as e:
        if getattr(e, "code", None) != 404:
            raise
        print("not in cloud yet: %s" % os.path.basename(dest), flush=True)
        try:
            os.remove(dest)
        except OSError:
            pass
        return None
    by_name[os.path.basename(dest)] = dest
    return dest

def pull_place():
    remember_files()
    for item in jobs.get("place") or []:
        name = item.get("name")
        src = by_name.get(name)
        url = item.get("url")
        for dest in item.get("dests") or []:
            if os.path.isfile(dest) and os.path.getsize(dest) > 64:
                by_name[name] = dest
                continue
            os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
            if src and os.path.isfile(src):
                if not os.path.exists(dest):
                    try:
                        os.symlink(src, dest)
                    except OSError:
                        shutil.copy2(src, dest)
                print("media: %s -> %s" % (name, dest), flush=True)
            elif url:
                src = geturl(url, dest)

def pull_missing(cmd):
    """Any previous-step file this command names: GET from R2 if it is not already on disk."""
    pull_place()
    for a in cmd or []:
        if not isinstance(a, str) or not a.startswith("/") or os.path.isfile(a):
            continue
        name = os.path.basename(a)
        item = next((x for x in (jobs.get("place") or [])
                     if x.get("name") == name or a in (x.get("dests") or [])), None)
        src = by_name.get(name)
        if src and os.path.isfile(src):
            os.makedirs(os.path.dirname(a) or ".", exist_ok=True)
            if not os.path.exists(a):
                try:
                    os.symlink(src, a)
                except OSError:
                    shutil.copy2(src, a)
            print("needed: %s -> %s" % (name, a), flush=True)
        elif item and item.get("url"):
            geturl(item["url"], a)

def prefer_staged(cmd):
    staged = {
        "claude_sentences.py": "/work/_app/dubstudio/pipeline/claude_sentences.py",
        "lipmesh.py": "/work/_pipe/lipmesh.py",
        "translate_visit.py": "/work/_app/dubstudio/pipeline/translate_visit.py",
        "sharpness_tool.py": "/work/_app/dubstudio/sharpness_tool.py",
        "qc_final.py": "/work/_app/dubstudio/pipeline/qc_final.py",
        "scene_transitions.py": "/work/_app/dubstudio/pipeline/scene_transitions.py",
    }
    out = []
    for a in cmd or []:
        if isinstance(a, str):
            hit = staged.get(os.path.basename(a))
            if hit and os.path.isfile(hit):
                a = hit
        out.append(a)
    return out

def step_limit(name):
    # A normal render tail is 8-25 min. One hung ffmpeg used to sit until RunPod's hours-long cap.
    if name in ("before_render", "render", "transitions", "subs_dub", "subs_en", "bookends", "clean_master"):
        return 2400
    # Whisper/mksrt on a 15-20 min dub needs more than 15 min (OOTS 49 died at 900 s after 0-300 s).
    if name in ("mksrt_dub", "mksrt_src", "words_dub", "words_src", "analyze"):
        return 3600
    # One CPU runs the whole lip scan and the Claude steps. 15 min used to kill that visit.
    if name in ("lip_gpu", "lip_mesh", "library", "scene_edit", "groups", "wait_story_beat",
                "wait_decisions", "wait_review", "wait_facemap"):
        return 3 * 3600
    return 900

def post_status(text):
    url = jobs.get("status_put")
    if not url:
        return
    try:
        req = urllib.request.Request(url, data=str(text).encode(), method="PUT")
        urllib.request.urlopen(req, timeout=30).read()
    except Exception as e:
        print("status: %s" % e, flush=True)

OUT_SENT = {}

def push_work():
    """Each finished step copies its small work files to R2. The editor and the next
    machine read them from there, not from this CPU's disk. SRTs are also PUT as their
    own objects as soon as mksrt writes them, so a later fail does not drop them."""
    url = jobs.get("work_sync_put")
    if url:
        import tarfile
        buf = os.path.join(here, "_work_sync.tar.gz")
        skip = {"input", "segs", "segs_groups", "segs_groups.auto", "thumbs", "pieces", "bookends", "_pipe", "_app"}
        try:
            with tarfile.open(buf, "w:gz") as tar:
                for root, dirs, names in os.walk("/work"):
                    dirs[:] = [d for d in dirs if d not in skip and not d.startswith("_")]
                    for n in names:
                        if not (n.endswith(".json") or n.endswith(".srt") or n == "spec.py"):
                            continue
                        fp = os.path.join(root, n)
                        try:
                            if os.path.getsize(fp) > 20 * 1024 * 1024:
                                continue
                        except OSError:
                            continue
                        rel = os.path.relpath(fp, "/work")
                        if rel.startswith("input/") or rel.startswith("_"):
                            continue
                        tar.add(fp, arcname=rel)
            data = open(buf, "rb").read()
            if len(data) >= 32:
                req = urllib.request.Request(url, data=data, method="PUT")
                urllib.request.urlopen(req, timeout=180).read()
                print("SYNC %s bytes" % len(data), flush=True)
        except Exception as e:
            print("SYNC %s" % e, flush=True)
    for name, put in (jobs.get("srt_puts") or {}).items():
        fp = os.path.join("/work", name)
        if not (put and os.path.isfile(fp)):
            continue
        try:
            if os.path.getsize(fp) < 32:
                continue
            data = open(fp, "rb").read()
            req = urllib.request.Request(put, data=data, method="PUT")
            urllib.request.urlopen(req, timeout=60).read()
            print("SRT PUT %s %s bytes" % (name, len(data)), flush=True)
        except Exception as e:
            print("SRT PUT %s %s" % (name, e), flush=True)
    # Proxy and masters are not in the tar. A retry of sharpness or subs has an
    # empty disk, so the step that created the video has to PUT it on its own.
    for rel, put in (jobs.get("loose_puts") or {}).items():
        fp = os.path.join("/work", rel)
        if not (put and os.path.isfile(fp)):
            continue
        try:
            if os.path.getsize(fp) < 32:
                continue
            data = open(fp, "rb").read()
            req = urllib.request.Request(put, data=data, method="PUT")
            urllib.request.urlopen(req, timeout=600).read()
            print("LOOSE PUT %s %s bytes" % (rel, len(data)), flush=True)
        except Exception as e:
            print("LOOSE PUT %s %s" % (rel, e), flush=True)
    # Translate and the sheets write to /out. A check on a later machine needs them in R2,
    # and /out only comes back when the whole visit succeeds.
    for name, put in (jobs.get("out_puts") or {}).items():
        fp = next((p for p in (os.path.join("/out", name), os.path.join("/work", name)) if os.path.isfile(p)), None)
        if not (put and fp):
            continue
        try:
            stamp = (os.path.getsize(fp), os.path.getmtime(fp))
            if stamp[0] < 32 or OUT_SENT.get(name) == stamp:
                continue
            data = open(fp, "rb").read()
            req = urllib.request.Request(put, data=data, method="PUT")
            urllib.request.urlopen(req, timeout=180).read()
            OUT_SENT[name] = stamp
            print("OUT PUT %s %s bytes" % (name, len(data)), flush=True)
        except Exception as e:
            print("OUT PUT %s %s" % (name, e), flush=True)

def pull_saved_work():
    """A retry starts on an empty disk. The last visit uploaded its json and srt as one tar.

    A tar from before the last Render press only fills in files that are missing: the edit list and the settings sent
    with this visit are newer. Its config.json also names that visit's /files folders, so the inputs of this visit
    are always put back (BOD DE US 21: the source was in /files/F6, the old config said /files/F5)."""
    url = jobs.get("work_sync_get")
    if not url:
        return
    dest = "/work/_prev_work.tar.gz"
    if not geturl(url, dest):
        print("previous work tar not in storage", flush=True)
        return
    import tarfile
    conf = os.path.join(here, "config.json")
    try:
        sent = json.loads(open(conf, encoding="utf-8").read())
    except Exception:
        sent = {}
    try:
        with tarfile.open(dest, "r:gz") as tar:
            for m in tar.getmembers():
                if jobs.get("work_sync_old") and not m.isdir() and os.path.exists(os.path.join(here, m.name)):
                    continue
                tar.extract(m, here)
        print("unpacked previous work files", flush=True)
    except Exception as e:
        print("previous work tar: %s" % e, flush=True)
    try:
        now = json.loads(open(conf, encoding="utf-8").read())
        back = {k: v for k, v in sent.items() if isinstance(v, str) and v.startswith("/files/")
                and now.get(k) != v and not os.path.isfile(str(now.get(k) or ""))}
        if back:
            now.update(back)
            with open(conf, "w", encoding="utf-8") as f:
                f.write(json.dumps(now, ensure_ascii=False))
            print("config: inputs of this visit put back: %s" % ", ".join(sorted(back)), flush=True)
    except Exception as e:
        print("config check: %s" % e, flush=True)

remember_files()
pull_place()
pull_saved_work()
def run_step(cmd, limit):
    """Run one step, print its output as it comes, keep the last lines for the failure report."""
    import collections, threading
    tail = collections.deque(maxlen=80)
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")

    def pump():
        for line in p.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            tail.append(line.rstrip("\\n"))
    t = threading.Thread(target=pump, daemon=True)
    t.start()
    try:
        rc = p.wait(timeout=limit)
    except subprocess.TimeoutExpired:
        p.kill()
        t.join(5)
        return None, list(tail)
    t.join(5)
    return rc, list(tail)

def fail_visit(name, why, tail, rc=1):
    """The website shows this step, and these lines, as the failure. Only this step failed."""
    post_status("FAIL " + name)
    url = jobs.get("error_put")
    if url:
        try:
            body = "FAIL %s\\n%s\\n%s" % (name, why, "\\n".join(tail[-80:]))
            req = urllib.request.Request(url, data=body.encode("utf-8", "replace"), method="PUT")
            urllib.request.urlopen(req, timeout=30).read()
        except Exception as e:
            print("error report: %s" % e, flush=True)
    push_work()
    sys.exit(rc or 1)

for item in jobs["steps"]:
    name, cmd = item["name"], prefer_staged(item["cmd"])
    print(f"=== {name} ===", flush=True)
    post_status("STEP " + name)
    pull_missing(cmd)
    resumes = 0
    while True:
        rc, tail = run_step(cmd, step_limit(name))
        if rc is None:
            print(f"{name}: still running after {step_limit(name)} s — stopping this visit", flush=True)
            fail_visit(name, f"still running after {step_limit(name)} s", tail)
        if rc == 3:
            resumes += 1
            if resumes > 2:
                print(f"{name}: not finished after {resumes} resumes — stopping this visit", flush=True)
                fail_visit(name, f"not finished after {resumes} resumes", tail)
            print(f"(resuming {name} {resumes})", flush=True)
            continue
        if rc != 0:
            # verify exits 1 when one picture does not match. The videos are already on this machine;
            # stopping here throws the render away and the next step never sees the clean master.
            if name in ("verify", "scene_sheet"):
                print(f"({name} exit {rc}: noted, the visit continues)", flush=True)
                break
            fail_visit(name, f"exit {rc}", tail, rc)
        break
    push_work()
print("CHAIN OK", flush=True)
# Segment caches are rebuildable. Sending them back filled Render's 50 GB after a finished
# visit (TAB EP53 extractall ENOSPC). /out already has the deliverables.
for name in ("segs", "segs_groups", "segs_groups.auto", "bookends", "pieces", "thumbs"):
    shutil.rmtree(os.path.join(here, name), ignore_errors=True)
print("scratch dropped (not sent back)", flush=True)
'''

# Where the worker image puts things -- same map as handler.py PLACES. Used to write the inner commands with
# the worker's own paths so the driver does not have to expand tokens.
WORKER_PLACES = {"{PY}": "/opt/pipeline_env/bin/python", "{FPY}": "/opt/pipeline_env/bin/python",
                 "{TOOLS}": "/opt/dubstudio", "{SCRIPTS}": "/opt/dubstudio/scripts",
                 "{SCENE}": "/opt/scene/pipeline", "{MODELS}": "/opt/models",
                 "{WORK}": "/work", "{OUT}": "/out", "{APP}": "/opt/app"}


def _fill_tokens(arg, places):
    for token, real in places.items():
        if token in arg:
            arg = arg.replace(token, str(real))
    return arg


def run_chain(db, show, ep, named_cmds, cfg, log=print, on_progress=None, timeout=7200, kind=None,
              name="render_tail", release_log=None, defer_wait=False):
    """Run several pipeline steps on ONE rented machine, in order. -> the worker's answer.

    `named_cmds` is [(name, cmd), ...] with this machine's paths, exactly as the runner would have run them
    locally. They go up as one job; only what the last step changed comes back -- which for the render visit
    is the videos. The pipeline scripts themselves are not touched. `name` is the job name (`match`, `cut`,
    `render_tail`), so two visits do not share one upload."""
    if not kind:
        kind = kind_for("render") if name in CHAIN_NAMES or name == "render_tail" else "cpu"
    W, O = Path(ep["work_dir"]), Path(ep["output_dir"])
    _maybe_free_disk(W, log, db=db, keep_episode_id=ep.get("id"))
    extra = work_files_named_in_cmds(named_cmds, W)
    ensure_work_for_cloud(show, ep, name, log=log, extra=extra)
    heal_config_inputs(db, ep, W)
    for rel in work_files_named_in_config(W):
        if rel not in extra:
            extra.append(rel)
    if extra:
        ensure_work_for_cloud(show, ep, name, log=log, extra=extra)
    if name in CHAIN_NAMES or name in ("check", "qc") or any(n in ("check", "qc") for n, _ in named_cmds):
        heal_config_masters(show, ep, W, O)
    files, packed = {}, []
    staged = False
    want_script = False
    # Always pack the pipeline package. wait_decisions imports decisions.py from _app
    # even when library (the old trigger for stage_current_app) is already done.
    stage_current_app(W)
    for step_name, cmd in named_cmds:
        cmd = _localise_cmd_inputs(cmd, db, ep)
        want_script = want_script or _cmd_wants_script(cmd)
        if any(str(c).endswith("library.py") for c in (cmd or [])):
            cmd = point_library_at_staged_app(cmd, W)
            log("library: this box's ai.py/library.py travel with the job (the rented image is older)")
        if any(str(c).endswith("lipmesh.py") for c in (cmd or [])):
            cmd = point_lipmesh_at_staged(cmd, W)
        if any(str(c).endswith("lipmerge.py") for c in (cmd or [])):
            cmd = point_lipmerge_at_staged(cmd, W)
            log("lip merge: this box's lipmerge.py travels with the job (the rented image drops a 1-frame gap)")
        if any(str(c).endswith("lipgpu.py") for c in (cmd or [])):
            cmd = point_lipgpu_at_staged(cmd, W)
            log("lip scan: this box's lipgpu.py travels with the job (one CPU, not the image copy)")
        if any(str(c).endswith("dubstitch.py") for c in (cmd or [])):
            cmd = point_dubstitch_at_staged(cmd, W)
            staged = True
        if any(str(c).endswith("mksrt.py") for c in (cmd or [])):
            cmd = point_mksrt_at_staged(cmd, W)
        if any(str(c).endswith("mkdec.py") for c in (cmd or [])):
            cmd = point_mkdec_at_staged(cmd, W)
            log("mkdec: this box's mkdec.py travels with the job "
                "(the rented image treats spaced kana as a missing keyword)")
        if any(str(c).endswith("claude_sentences.py") for c in (cmd or [])):
            cmd = point_sentences_at_staged(cmd, W)
            log("sentences: this box's claude_sentences.py travels with the job "
                "(the rented image has no /opt/scene/pipeline copy)")
        if any(str(c).endswith("qc_final.py") for c in (cmd or [])):
            cmd = point_qc_at_staged(cmd, W)
            log("qc: this box's qc_final.py travels with the job "
                "(the rented image overwrites overlap() with a float)")
        if any(str(c).endswith("slowfix_edit.py") for c in (cmd or [])):
            staged_scene = stage_scene(W)
            cmd = [str(staged_scene) if str(c).endswith("slowfix_edit.py") else c for c in cmd]
            log("scene: this box's slowfix_edit.py travels with the job "
                "(unused-edge shot=None used to KeyError on the sheet dump)")
        cmd_t, files = tokenise(cmd, W, O, cfg, files=files)
        # Do this before {WORK} is frozen to /work. The dub audio lives in input/, which the work tar skips,
        # so a chain that only said /work/input/dub_audio/….mp3 arrived with no file (matching, 2 Nov 2026).
        cmd_t, files = _send_large_work_files(cmd_t, W, files)
        packed.append({"name": step_name, "cmd": cmd_t})
    assert_chain_python_is_packed(packed, W)
    files.update(_files_named_in_config(W, O, files, want_script=want_script))
    files.update(_input_asset_files(db, ep, files, want_script=want_script))
    place = []
    kept = {}
    exact = {}
    need_sync = False
    names = [item["name"] for item in packed]
    first_check = next((i for i, n in enumerate(names) if n in ("check", "qc")), None)
    checks_masters = first_check is not None and not any(
        n in ("render", "clean_master", "transitions", "subs_dub", "subs_en") for n in names[:first_check])
    for token, path in list(files.items()):
        p = Path(path)
        # Config lists the whole episode. A path is looked up when a command
        # opens it, or when this job has a step that reads the source video
        # from config (manifest, render, subs). Translate must not wait on it.
        on_command = any(token in (item.get("cmd") or []) for item in packed)
        reads_video = any(item["name"] in {
            "manifest", "render", "verify", "subs_dub", "subs_en", "check", "qc",
            "transitions", "bookends", "sheet", "lipsync", "captions",
        } for item in packed)
        input_media = "input" in p.parts and p.suffix.lower() in {".mp4", ".mov", ".mkv", ".mp3", ".wav", ".m4a"}
        # A check or QC with no render in this visit reads the masters render already PUT (BTR DE motion 57).
        master = (p.name.endswith("_final_clean.mp4") or re.search(r"_final_[a-z]{2}_subs\.mp4$", p.name)) \
            and checks_masters
        if not on_command and not (reads_video and input_media) and not master:
            log(f"{p.name} is not opened by this visit")
            continue
        rel = None
        try:
            rel = p.resolve().relative_to(Path(W).resolve()).as_posix()
        except (ValueError, OSError):
            rel = None
        work_file = bool(rel) and not rel.startswith("input/") and p.suffix.lower() in GET_EXT
        if work_file:
            readers = [i for i, item in enumerate(packed) if token in (item.get("cmd") or [])]
            first = min(readers) if readers else len(packed)
            earlier = [packed[i]["name"] for i in range(first)]
            # The step that creates the file also names it (--out). That is not a
            # read of a previous visit's copy. Count that step as the writer.
            if readers and packed[first]["name"] in _steps_that_write(rel):
                earlier.append(packed[first]["name"])
            sent = send_edited_subs(show, ep, p, rel) if readers else None
            if sent:
                log(f"{p.name}: the subtitles saved in the editor go with this visit")
            action, key = ("get", sent) if sent else resolve_chain_media(show, ep, rel, earlier)
            if action == "work":
                worker = "/work/" + rel
                for item in packed:
                    item["cmd"] = [worker if a == token else a for a in item["cmd"]]
                log(f"{p.name} is written earlier in this visit; opening {worker}")
                continue
            if action == "sync":
                worker = "/work/" + rel
                for item in packed:
                    item["cmd"] = [worker if a == token else a for a in item["cmd"]]
                need_sync = True
                log(f"{p.name} is in the last visit's work tar, not a loose file; opening {worker}")
                continue
            if action == "get":
                exact[token] = key
                kept[token] = path
                continue
            if Path(rel).name == "dub_preview.m4a" and not readers:
                log("dub preview is only for the editor; this visit does not download it")
                continue
            if readers or _missing_get_is_fatal(name, path):
                raise RuntimeError(
                    f"retry needs {rel} from the previous step and it is not in R2. "
                    "Do not send a download link for a file that was never uploaded")
            log(f"{p.name} is named in config and is not in storage; this visit does not open it")
            continue
        try:
            exact[token] = _file_in_cloud(db, show, ep, p)
        except FileNotFoundError:
            used = any(token in (item.get("cmd") or []) for item in packed)
            # Config and the asset list name every input. A translate retry does not
            # open the dub audio. A missing file blocks the pack only when a command
            # in this job actually reads it.
            if p.name == "dub_preview.m4a" and not used:
                log("dub preview is only for the editor; this visit does not download it")
                continue
            if used and _missing_get_is_fatal(name, path):
                raise RuntimeError(
                    f"retry needs {p.name} from the previous step and it is not in R2. "
                    "Do not send a download link for a file that was never uploaded")
            if not used:
                log(f"{p.name} is not in storage and this visit does not open it")
                continue
            worker = _work_path_this_visit_writes(path, W)
            for item in packed:
                item["cmd"] = [worker if a == token else a for a in item["cmd"]]
            log(f"{p.name} is not in storage; this visit writes {worker}")
            continue
        kept[token] = path
    files.clear()
    files.update(kept)
    place = _media_place_list(files, W, O)
    for item, path in zip(place, files.values()):
        token = next((t for t, pth in files.items() if pth == path), None)
        key = exact.get(token) if token else None
        try:
            if not key:
                key = _file_in_cloud(db, show, ep, Path(path))
            item["url"] = storage.presign(key, SIGN_S)
        except FileNotFoundError:
            pass
    places = dict(WORKER_PLACES)
    for token, path in files.items():
        places[token] = f"{WORKER['{FILES}']}/{token.strip('{}')}/{Path(path).name}"
    for item in packed:
        item["cmd"] = [_fill_tokens(a, places) for a in item["cmd"]]
    payload = {"steps": packed, "place": place}
    if need_sync:
        payload["work_sync_get"] = storage.presign(
            storage.work_key(show, ep, "work_sync.tar.gz"), SIGN_S)
        payload["work_sync_old"] = sync_older_than_render(db, show, ep)
    if name == "episode_cpu":
        try:
            payload["status_put"] = storage.presign(
                storage.work_key(show, ep, "one_cpu_status.txt"), SIGN_S, method="PUT")
            payload["error_put"] = storage.presign(
                storage.work_key(show, ep, "one_cpu_error.txt"), SIGN_S, method="PUT")
            payload["work_sync_put"] = storage.presign(
                storage.work_key(show, ep, "work_sync.tar.gz"), SIGN_S, method="PUT")
            loose_work, loose_out = _loose_output_puts(show, ep)
            if loose_work:
                payload["loose_puts"] = loose_work
            out_puts = {n: u for n, u in loose_out.items() if not n.lower().endswith(".mp4")}
            if out_puts:
                payload["out_puts"] = out_puts
            srt_puts = {}
            for srt_name in _work_srt_names(show, ep):
                srt_puts[srt_name] = storage.presign(
                    storage.work_key(show, ep, srt_name), SIGN_S, method="PUT")
            payload["srt_puts"] = srt_puts
        except Exception:
            pass
    (W / "_cloud_chain.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    (W / "_cloud_chain.py").write_text(CHAIN_DRIVER, encoding="utf-8")
    if staged:
        log("this box's dubstitch.py travels with the job (the rented image concatenates leftover .ok files without the mp4)")
    log(f"{len(packed)} steps on one rented machine: " + ", ".join(n for n, _ in named_cmds))
    # A visit that renders has to make the videos itself. One that only finishes a render may find them made before it.
    since = time.time() if any(n == "render" for n, _ in named_cmds) else None
    return run_command(db, show, ep, name,
                       [cfg.pipeline_python if hasattr(cfg, "pipeline_python") else "{py}",
                        str(W / "_cloud_chain.py")],
                       cfg, log=log, on_progress=on_progress, timeout=timeout, preset_files=files, kind=kind,
                       release_log=release_log, defer_wait=defer_wait, since=since)


def _file_in_cloud(db, show, ep, path):
    """A big input file in R2, uploading it once if it is not there yet. -> the key."""
    path = Path(path)
    a = None
    one = getattr(db, "one", None) if db is not None else None
    if callable(one) and isinstance(ep, dict) and ep.get("id") is not None:
        a = one("SELECT * FROM assets WHERE episode_id=? AND path=? AND role='input'", (ep["id"], str(path)))
        if not a:
            a = one("SELECT * FROM assets WHERE episode_id=? AND role='input' AND path LIKE ?",
                    (ep["id"], "%" + path.name))
    if a and a.get("r2_key") and storage.head(a["r2_key"]):
        return a["r2_key"]
    # Worker already PUT work/out videos. Do not fetch them onto Render to re-upload.
    for folder, key_fn in (
        (ep.get("work_dir"), lambda rel: storage.work_key(show, ep, rel)),
        (ep.get("output_dir"), lambda rel: storage.out_key(show, ep, Path(rel).name)),
    ):
        if not folder:
            continue
        try:
            rel = path.resolve().relative_to(Path(folder).resolve()).as_posix()
        except (ValueError, OSError):
            if path.name and folder:
                rel = path.name
            else:
                continue
        try:
            k = key_fn(rel)
            if storage.head(k):
                return k
        except Exception:
            continue
    kind = (a or {}).get("kind") or "file"
    fname = Path(a["path"]).name if a and a.get("path") else path.name
    key = storage.input_key(show, ep, kind, fname)
    if path.is_file():
        storage.put_big_file(path, key)
        if a and a.get("id") and callable(getattr(db, "update", None)):
            try:
                db.update("assets", a["id"], r2_key=key)
            except Exception:
                pass
        return key
    if storage.head(key):
        return key
    raise FileNotFoundError(f"the file is gone: {path}")
