"""One record per CPU visit of an episode: what RunPod job it is, which step it is on, and how it ended.

The scheduler, the chips and the RunPod checker read this instead of parsing job-row messages.

  packing         the website is building the tar
  posted          RunPod has the job, no step reported yet
  running         the CPU reported STEP <step>
  waiting_gpu     the CPU waits for the face map
  waiting_person  the CPU waits for review, decisions or the story beat
  done / failed / cancelled / released   closed; released = ended so a person can act, CPU freed
"""
import time

LIVE = ("packing", "posted", "running", "waiting_gpu", "waiting_person")
CLOSED = ("done", "failed", "cancelled", "released")
PERSON_WAITS = {"wait_review": "review", "wait_decisions": "decisions", "wait_story_beat": "story_beat"}


def _now():
    return time.time()


def state_from_status(text):
    """The CPU's one_cpu_status.txt line -> (state, step). None when the line says nothing new."""
    line = (text or "").strip().splitlines()[0].strip() if (text or "").strip() else ""
    if line.startswith("FAIL "):
        return "failed", line[5:].strip()
    if not line.startswith("STEP "):
        return None
    step = line[5:].strip()
    if step == "wait_facemap":
        return "waiting_gpu", step
    if step in PERSON_WAITS:
        return "waiting_person", step
    return "running", step


def live(db, episode_id):
    return db.one(f"SELECT * FROM cpu_visits WHERE episode_id=? AND state IN ({','.join('?' * len(LIVE))}) "
                  "ORDER BY id DESC LIMIT 1", (episode_id, *LIVE))


def live_by_episode(db, episode_ids=None):
    sql = f"SELECT * FROM cpu_visits WHERE state IN ({','.join('?' * len(LIVE))})"
    args = list(LIVE)
    if episode_ids is not None:
        ids = list(episode_ids)
        if not ids:
            return {}
        sql += f" AND episode_id IN ({','.join('?' * len(ids))})"
        args += ids
    out = {}
    for row in db.q(sql + " ORDER BY id", args):
        out[row["episode_id"]] = row
    return out


def holding_cpu(db):
    """Episodes whose visit has (or is about to have) a CPU. A released visit does not count."""
    return set(live_by_episode(db))


def open_visit(db, episode_id, run, anchor_job, covered):
    """A new pack. Any older live visit of this episode is closed as cancelled: one episode, one CPU."""
    for old in db.q(f"SELECT id FROM cpu_visits WHERE episode_id=? AND state IN ({','.join('?' * len(LIVE))})",
                    (episode_id, *LIVE)):
        db.update("cpu_visits", old["id"], state="cancelled", finished=_now(), updated=_now(),
                  error="replaced by a new visit")
    t = _now()
    return db.insert("cpu_visits", episode_id=episode_id, run=run, anchor_job=anchor_job, state="packing",
                     covered=list(covered or []), started=t, updated=t)


def posted(db, episode_id, runpod_id):
    v = live(db, episode_id)
    if v:
        db.update("cpu_visits", v["id"], runpod_id=runpod_id, state="posted", updated=_now())


def note_status(db, episode_id, text):
    v = live(db, episode_id)
    got = state_from_status(text)
    if not v or not got:
        return v
    state, step = got
    if state == "failed":
        return v
    if v.get("state") != state or v.get("step") != step:
        db.update("cpu_visits", v["id"], state=state, step=step, updated=_now())
    return v


def close(db, episode_id, state, error=None, step=None, runpod_ids=None):
    """Close this episode's live visit. With runpod_ids, only the visit that owns one of those jobs:
    the sweep of an old failed row must not close the newer visit of the same episode."""
    if state not in CLOSED:
        raise ValueError(state)
    v = live(db, episode_id)
    if not v:
        return None
    if runpod_ids is not None and v.get("runpod_id") not in set(runpod_ids):
        return None
    vals = {"state": state, "finished": _now(), "updated": _now()}
    if error:
        vals["error"] = str(error)[:2000]
    if step:
        vals["step"] = step
    db.update("cpu_visits", v["id"], **vals)
    return v["id"]


def chip(visit):
    """Episode chip for a live visit, or None to fall back to the job rows."""
    if not visit:
        return None
    if visit.get("state") == "waiting_person":
        # Decisions and story beat are usually covered by Claude in seconds; their rows say if a person is needed.
        return "review" if visit.get("step") == "wait_review" else None
    if visit.get("state") in ("running", "waiting_gpu"):
        return "processing"
    if visit.get("state") in ("packing", "posted"):
        return "waiting"
    return None
