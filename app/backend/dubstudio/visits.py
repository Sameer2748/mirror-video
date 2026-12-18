"""How the website groups pipeline jobs for live status. Stitch order is unchanged.

Each visit is one rented machine (or a gate). Inner step names match `pipeline/steps.py`."""

# id, label, steps that ride together, how they run
VISITS = (
    ("fetch", "Get the files", ("fetch",)),
    ("ingest", "Check files", ("ingest",)),
    ("lip", "Lip scan · 8 CPUs", ("lip_gpu", "lip_mesh", "lip_merge")),
    ("match", "Whisper → matching · one CPU",
     ("mksrt_dub", "mksrt_src", "words_dub", "sentences_dub", "words_src", "sentences_src", "story_beat",
      "analyze", "merged", "proxy", "sharpness", "translate")),
    ("decisions", "Check matching", ("decisions",)),
    ("cut", "Sheet → library · one CPU",
     ("sheet", "manifest", "lipsync", "groups", "library", "captions")),
    ("facemap", "Face map · GPU", ("facemap",)),
    ("scene", "Scene edit → fast trim · one CPU", ("scene_edit", "use_scene", "fast_trim")),
    ("review", "Ready for review", ("review",)),
    ("tail", "Render → check · one CPU",
     ("dynsrt", "render", "verify", "bookends", "trans_plan", "transitions",
      "subs_dub", "subs_en", "scene_sheet", "qc", "check")),
    ("publish", "Publish", ("publish",)),
    ("cleanup", "Cleanup", ("cleanup",)),
    ("notes", "Run notes", ("notes",)),
)

BY_STEP = {step: (vid, label) for vid, label, steps in VISITS for step in steps}

RANK = {"running": 0, "needs_input": 1, "failed": 2, "waiting": 3, "blocked": 4,
        "cancelled": 5, "done": 6, "skipped": 7}


def human_job_message(msg):
    """IndexError on empty EN SRT is the same as a silent source video — say that, not a traceback."""
    t = msg or ""
    if any(p in t for p in ("no audio stream", "0 sentences", "sents[-1]", "cannot make an SRT",
                             "English soundtrack", "heard 0 words")):
        from .scan import SRC_NO_AUDIO
        return SRC_NO_AUDIO
    return t


def visit_of(step):
    return BY_STEP.get(step)


def label_for_step(step, inner_label=None):
    hit = BY_STEP.get(step)
    if not hit:
        return inner_label or step
    _, visit_label = hit
    if inner_label and inner_label not in visit_label:
        return f"{visit_label} · {inner_label}"
    return visit_label


def job_on_cpu(job):
    """True when this job is actually using a rented box (not queued behind RunPod)."""
    if (job or {}).get("status") != "running":
        return False
    m = ((job.get("message") or "") + " " + (job.get("params") or {}).get("message", "")).lower()
    if "waiting for a free machine" in m:
        return False
    return True


REVIEW_WAITS = ("ready for review", "STEP wait_review", "black gap", "rows have no matching footage")


def _review_wait(j):
    """A one-CPU review wait sits on the CPU's row, not on `review`. It is not a matching question."""
    msg = (j.get("message") or "").strip()
    return j.get("step") == "review" or any(w in msg for w in REVIEW_WAITS)


def display_status(ep_status, jobs):
    """Outer list chip: Processing only on a CPU; Waiting if queued for a box; Failed if a visit died."""
    jobs = list(jobs or [])
    if any(job_on_cpu(j) for j in jobs):
        return "processing"
    if any(j.get("status") == "running" for j in jobs):
        return "waiting"
    if ep_status == "queued":
        return "queued"
    if any(j.get("status") == "failed" for j in jobs):
        return "failed"
    if any(j.get("status") == "needs_input" for j in jobs):
        held = [j for j in jobs if j.get("status") == "needs_input"]
        return "review" if all(_review_wait(j) for j in held) else "needs_input"
    if ep_status == "processing" and any(j.get("status") == "waiting" for j in jobs):
        return "waiting"
    return ep_status


def _cpu_marked_step(jobs):
    """('STEP'|'FAIL', step name) from the one-CPU status line, if a row is carrying it."""
    import re
    for j in jobs or []:
        m = re.match(r"^(STEP|FAIL) (\S+)", (j.get("message") or "").strip())
        if m:
            return m.group(1), m.group(2)
    return None


def live_for_jobs(jobs):
    """Current visit + inner step for a run. jobs: rows with step, status, optional params/label/message."""
    if not jobs:
        return {"step": None, "label": None, "message": None, "visit": None}
    pick = None
    for want in ("running", "needs_input", "failed", "waiting"):
        pick = next((j for j in jobs if j.get("status") == want), None)
        if pick:
            break
    if not pick:
        return {"step": None, "label": None, "message": None, "visit": None}
    marked = _cpu_marked_step(jobs)
    if marked:
        named = next((j for j in jobs if j.get("step") == marked[1]), None)
        if named:
            pick = named
            if marked[0] == "FAIL" and pick.get("status") != "failed":
                pick = dict(pick, status="failed", message=pick.get("message") or "this step failed")
            elif marked[0] == "STEP" and pick.get("status") not in ("done", "skipped", "failed"):
                msg = pick.get("message") or ""
                # The visit head is on this step. A painted row has no website
                # thread; "worker thread died" is that false reset, not the step.
                if "worker thread died" in msg:
                    msg = "on this episode's CPU"
                pick = dict(pick, status="running", message=msg or "on this episode's CPU")
    inner = (pick.get("params") or {}).get("label") or pick.get("label") or pick.get("step")
    msg = human_job_message(pick.get("message") or "")
    return {
        "step": pick.get("step"),
        "label": label_for_step(pick.get("step"), inner),
        "message": msg,
        "visit": (visit_of(pick.get("step")) or (None, None))[0],
    }
