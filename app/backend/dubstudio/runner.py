"""Job runner: runs each episode's step graph in background threads, with resource slots, live progress,
cancel / retry, and resume after a restart (the pipeline tools continue where they stopped)."""
import hashlib, json, os, re, shutil, signal, subprocess, sys, threading, time, traceback
import socket
from contextlib import contextmanager
from pathlib import Path
from .config import cfg
from .db import now
from .events import bus
from .pipeline import steps as pipeline_steps, decisions as dec
from .pipeline import story_beat as story_beat
from . import cloud, deliver, envfile, scan, smooth, storage, timeline, visit_log

DONE = {"done", "skipped"}
ACTIVE = {"running"}


def visit_head(chain, rows, done=None):
    """First step in a one-machine visit that is not finished. Leftover riders (fast_trim after
    scene_edit already done) must start this, not stay waiting for the head step."""
    done = DONE if done is None else done
    return next((s for s in chain if (rows.get(s) or {}).get("status") not in done | {None}), None)
# Website-disk misses after R2-only fetch. Retry ourselves — do not ask for Process or a Retry click.
WORK_RETRY_STEPS = {"translate", "merged", "sharpness", "decisions", "facemap", "analyze", "lip_mesh",
                    "mksrt_src", "mksrt_dub", "proxy", "lip_gpu", "words_src", "words_dub",
                    "sentences_src", "sentences_dub", "story_beat", "lipsync", "groups"}
WORK_RETRY_MARKERS = ("config.json", "prep.json", "rows.json", "manifest.json", "_unpack_tars/",
                      "matching files", "lips_nets", "ranges.json", "previous step", "No space left",
                      "claude_sentences.py", "_dynamic.srt")
PROG_PATTERNS = [
    re.compile(r"(\d+)/(\d+) (?:chunks|segments|pieces|rows|sentences)\b"),
    re.compile(r"rendered (\d+)/(\d+)"),
    re.compile(r"chunk (\d+) done.*?of (\d+)"),
]
TIME_PAT = re.compile(r"(\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)(?:s\b| in\b)")   # "12.0-27.5s", lipgpu "done 45-60 in 23 s"
NOISE = re.compile(r"Warning:|^\s+torch\.")   # library warnings: kept in the log, not shown as the last line
PIECE_PAT = re.compile(r"piece\s+(\d+)\s*/\s*(\d+)", re.I)
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

# Leftover editor/scene files from a previous run. Groups must snapshot a new
# grouping.json; scene edit / the editor / render must not keep the old cut.
STALE_EDIT_FILES = (
    "manifest_groups.grouping.json",
    "manifest_groups.auto.json",
    "manifest_groups.pipeline.json",
    "manifest_groups.before_fast_trim.json",
    "timeline_draft.json",
    "review_ok.json",
)


def drop_stale_edit_files(work):
    """Forget the previous run's grouping snapshot, automatic edit, editor draft, and render gate."""
    W = Path(work)
    dropped = []
    for name in STALE_EDIT_FILES:
        p = W / name
        if p.exists():
            p.unlink()
            dropped.append(name)
    ss = W / "scene_slowfix"
    if ss.is_dir():
        for p in ss.iterdir():
            if p.is_file():
                p.unlink()
                dropped.append(f"scene_slowfix/{p.name}")
    return dropped


KEEP_WORK_ON_SCRATCH = {"input"}
RENDER_CACHE_DIRS = ("segs", "segs_groups", "segs_groups.auto", "bookends")
RENDER_CACHE_FILES = (
    "video_groups_nosubs.mp4", "silent_groups.mp4", "concat_groups.txt",
    "silent_groups.auto.mp4", "concat_groups.auto.txt", "clean_noglow.mp4",
)


def reset_work_for_new_run(work):
    """Process again from the first step: drop every leftover of the previous run except input files."""
    W = Path(work)
    if not W.is_dir():
        return []
    dropped = []
    for p in list(W.iterdir()):
        if p.name in KEEP_WORK_ON_SCRATCH:
            continue
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
        else:
            p.unlink(missing_ok=True)
        dropped.append(p.name)
    return dropped


def clear_output_dir(output_dir):
    """Process again: finished files of the previous run must not sit next to the new ones."""
    O = Path(output_dir) if output_dir else None
    if not O or not O.is_dir():
        return []
    dropped = []
    for p in list(O.iterdir()):
        if p.name.startswith("."):
            continue
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
        else:
            p.unlink(missing_ok=True)
        dropped.append(p.name)
    return dropped


def drop_previous_render(work, output_dir=None):
    """Rebuild picture + transitions from the current edit list; do not concat leftover segment files."""
    W = Path(work)
    dropped = []
    for name in RENDER_CACHE_DIRS:
        p = W / name
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
            dropped.append(name)
    for name in RENDER_CACHE_FILES:
        p = W / name
        if p.exists():
            p.unlink()
            dropped.append(name)
    if output_dir:
        O = Path(output_dir)
        for p in O.glob("*_before.mp4"):
            p.unlink(missing_ok=True)
            dropped.append(p.name)
        for p in O.glob("*_timeline_v*.xml"):
            p.unlink(missing_ok=True)
            dropped.append(p.name)
    return dropped


def snapshot_latest_groups(work):
    """Point scene edit + the editor at this groups output (overwrite any leftover snapshot)."""
    if not work:
        return False
    W = Path(work)
    g = W / "manifest_groups.json"
    if not g.is_file():
        return False
    try:
        data = json.loads(g.read_text(encoding="utf-8"))
    except Exception:
        return False
    if data.get("dub_studio"):
        return False
    shutil.copy(g, W / "manifest_groups.grouping.json")
    return True


def is_key_limit_error(exc):
    """OpenRouter refused the key because its spend cap is used up.

    Not an empty Claude reply (those stay failed). The job can be asked once more after the cap is raised."""
    s = str(exc or "")
    return "Key limit exceeded" in s or "openrouter_key_limit" in s


class Runner:
    def __init__(self, db):
        self.db = db
        self.procs = {}             # job id -> Popen
        self.cancelled = set()
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.thread = None
        self.wake = threading.Event()
        self.awake = None           # caffeinate while steps run (the Mac must not sleep mid-render)
        self._cleanup_busy = False
        self._cleanup_thread = None
        self._cleanup_at = 0.0
        # Even when the disk is under 20 GB, do not walk every done episode every 0.5s tick
        # (that 502'd the site: parked-media + daily cleanup in a tight loop).
        self._file_wait_at = {}
        self._retried_producer = set()
        self._job_threads = {}  # job id -> Thread; watchdog only retries when this is dead
        self._link_import_threads = {}  # link import id -> download Thread
        self._cpu_farm_empty_since = None

    # ---------- lifecycle ----------
    # Postgres advisory lock: one scheduler at a time. A deploy runs the old and the new instance side
    # by side for a while; both scheduling made two runs for one episode (BTR DE stills 181-185).
    SCHEDULER_LOCK = 0x64756275
    LEAD_CHECK_S = 10

    def start(self):
        self._leading = False
        if not getattr(self.db, "url", None):
            self._on_lead()
            self._leading = True
        self.thread = threading.Thread(target=self._loop, name="dubstudio-runner", daemon=True)
        self.thread.start()
        threading.Thread(target=self._checker_loop, name="runpod-checker", daemon=True).start()

    def _is_leader(self):
        """True while this process holds the scheduler lock. SQLite (one process) always leads."""
        url = getattr(self.db, "url", None)
        if not url:
            return True
        conn = getattr(self, "_lead_conn", None)
        if conn is not None:
            if now() - getattr(self, "_lead_checked", 0) < self.LEAD_CHECK_S:
                return True
            try:
                self._lead_asked = now()
                conn.execute("SELECT 1")
                self._lead_checked = now()
                return True
            except Exception:
                print("scheduler lock lost (database connection dropped); waiting to take it again", flush=True)
                self._lead_conn = None
            finally:
                self._lead_asked = None
        import psycopg
        try:
            c = psycopg.connect(url, autocommit=True, connect_timeout=10, keepalives=1, keepalives_idle=15,
                                keepalives_interval=5, keepalives_count=3, tcp_user_timeout=30000)
            got = c.execute("SELECT pg_try_advisory_lock(%s)", (self.SCHEDULER_LOCK,)).fetchone()[0]
        except Exception:
            return False
        if not got:
            c.close()
            return False
        self._lead_conn, self._lead_checked = c, now()
        print("this instance runs the scheduler", flush=True)
        return True

    def _on_lead(self):
        """Boot work for the instance that just took the scheduler. The old instance has stopped by now,
        so its packing threads are really gone and their rows can be sent again."""
        for j in self.db.q("SELECT * FROM jobs WHERE status IN ('running','needs_input')"):
            self._stop_orphan(j["log_path"])
            if self._step_already_finished(j):
                self._close_finished_orphan(j)
                continue
            watch = ((j.get("params") or {}) or {}).get("cloud_watch") or {}
            if watch.get("ids"):
                # RunPod still has the ticket. Tick will reap it; do not pack again.
                continue
            self.db.update("jobs", j["id"], status="waiting", message="resumed after a restart")
        from . import spend_gate
        spend_gate.restore(self.db)
        self._resume_link_imports()
        self._enforce_cap()
        if spend_gate.held():
            self._hold_openrouter_hour()

    # ---------- RunPod checker ----------
    CHECK_EVERY_S = 30
    SUSPECT_FOR_S = 60
    PACK_STUCK_S = 900

    def _checker_loop(self):
        while not self.stop.is_set():
            if not getattr(self, "_leading", False):
                self.stop.wait(5)
                continue
            for check in (self.check_runpod, self.release_person_waits):
                try:
                    for line in check():
                        print(f"runpod checker: {line}", flush=True)
                except Exception:
                    traceback.print_exc()
            self.stop.wait(self.CHECK_EVERY_S)

    def _runpod_state(self, rid):
        try:
            return (cloud.status(rid, kind="cpu") or {}).get("status") or "GONE"
        except Exception:
            return "GONE"

    def _suspect(self, key, for_s=None):
        """True once a problem has been seen for SUSPECT_FOR_S. Collecting a finished visit drops the
        row's RunPod link a moment before the record closes; that gap is not a lost visit."""
        seen = self.__dict__.setdefault("_suspects", {})
        first = seen.setdefault(key, now())
        return now() - first >= (self.SUSPECT_FOR_S if for_s is None else for_s)

    # A CPU waiting here for a person is released once the gate row has held it this long.
    PERSON_GATES = (("wait_review", "review"), ("wait_story_beat", "story_beat"), ("wait_decisions", "decisions"))
    RELEASE_AFTER_S = 120

    @staticmethod
    def _person_gate_open(rows):
        """A review, story-beat or decisions row is waiting for a person."""
        return any(r.get("step") in ("review", "story_beat", "decisions") and r.get("status") == "needs_input"
                   for r in rows or [])

    def release_person_waits(self):
        """Free the CPU of an episode held for a person. Steps before the wait stay; Render (or the
        story-beat / decisions answer) starts a new visit from the first waiting step. -> lines."""
        from . import episode_cpu
        out, seen_now = [], set()
        for a in self.db.q("SELECT * FROM jobs WHERE status IN ('running','needs_input') AND params LIKE ?",
                           ('%"visit_name": "episode_cpu"%',)):
            watch = ((a.get("params") or {}) or {}).get("cloud_watch") or {}
            ids = watch.get("ids") or []
            if not ids:
                continue
            eid = a["episode_id"]
            rows = {r["step"]: r for r in self.db.q("SELECT * FROM jobs WHERE episode_id=? AND run=?", (eid, a["run"]))}
            gate = next(((w, rows[s]) for w, s in self.PERSON_GATES
                         if rows.get(s) and rows[s]["status"] == "needs_input"), None)
            if not gate:
                continue
            show, ep, _ = self.episode_context(eid)
            try:
                dest = Path("/tmp") / f"one_cpu_{eid}.txt"
                storage.download(storage.work_key(show, ep, "one_cpu_status.txt"), dest)
                text = dest.read_text(encoding="utf-8").strip()
            except Exception:
                continue
            if text != "STEP " + gate[0]:
                continue
            key = ("release", eid, ids[0])
            seen_now.add(key)
            if not self._suspect(key, self.RELEASE_AFTER_S):
                continue
            self._release_cpu_for_person(a, watch, rows, text, show, ep)
            out.append(f"episode {eid}: CPU released while {gate[1]['step']} waits for a person")
        sus = self.__dict__.get("_suspects", {})
        for key in [k for k in sus if isinstance(k, tuple) and k[:1] == ("release",)]:
            if key not in seen_now:
                sus.pop(key, None)
        return out

    def _release_cpu_for_person(self, anchor, watch, rows, text, show, ep):
        from . import episode_cpu
        ids = list(watch.get("ids") or [])
        finished = episode_cpu.finished_names(watch.get("order") or [], watch.get("covered") or [], text)
        try:
            self._pull_work_sync(show, ep)
        except Exception:
            pass
        for jid in ids:
            try:
                cloud.cancel(jid, kind=watch.get("kind") or "cpu")
            except Exception:
                pass
        prm = dict(anchor.get("params") or {})
        prm.pop("cloud_watch", None)
        self.db.update("jobs", anchor["id"], params=prm)
        for name in watch.get("covered") or []:
            sj = rows.get(name)
            if not sj or sj["status"] in DONE or sj["status"] == "failed":
                continue
            fresh = dict(sj, params=prm) if sj["id"] == anchor["id"] else sj
            if name in finished and self._done_if_stored(fresh, show, ep, check_out=True):
                continue
            if fresh["status"] in ("running", "needs_input"):
                self._set(fresh, status="waiting", progress=0, finished=None,
                          message="waiting for a person; a CPU is sent again after that")
        if anchor["step"] not in (watch.get("covered") or []) and anchor["status"] in ("running", "needs_input"):
            self._set(anchor, status="done", progress=1, finished=now(), message="done on this episode's CPU")
        self._visit("close", anchor["episode_id"], "released", error="released while a person reviews",
                    runpod_ids=ids)

    def check_runpod(self):
        """Make RunPod and the visit records agree. -> one line per thing fixed."""
        fixed = []
        owners = set()
        for j in self.db.q("SELECT * FROM jobs WHERE status IN ('running','needs_input')"):
            owners.update(((j.get("params") or {}) or {}).get("cloud_watch", {}).get("ids") or [])
        packing = getattr(self, "_one_cpu_packing", None) or set()
        seen_now = set()
        done_ids = self.__dict__.setdefault("_runpod_final", set())
        for eid, v in (self._visit("live_by_episode") or {}).items():
            rid = v.get("runpod_id")
            if v.get("state") == "packing":
                if eid in packing or now() - float(v.get("started") or now()) < self.PACK_STUCK_S:
                    continue
                self._visit("close", eid, "failed", error="the pack never reached RunPod")
                self._resend_cpu_steps(eid, v, "the pack never reached RunPod; sending again")
                fixed.append(f"episode {eid}: pack never posted; sending again")
                continue
            if not rid or rid in owners:
                continue
            seen_now.add(rid)
            if not self._suspect(rid):
                continue
            done_ids.add(rid)
            state = self._runpod_state(rid)
            if state in ("IN_PROGRESS", "IN_QUEUE"):
                try:
                    cloud.cancel(rid, kind="cpu")
                except Exception:
                    pass
                self._visit("close", eid, "cancelled", error="no row followed this RunPod job", runpod_ids=[rid])
                self._resend_cpu_steps(eid, v, "the CPU visit lost its link; sending again")
                fixed.append(f"episode {eid}: RunPod job {rid[:8]} had no row following it; cancelled and resent")
            else:
                self._visit("close", eid, "done" if state == "COMPLETED" else "failed",
                            error=None if state == "COMPLETED" else f"RunPod job {state} and no row followed it",
                            runpod_ids=[rid])
                self._resend_cpu_steps(eid, v, f"the CPU visit ended ({state}) without being collected; sending again",
                                       finished=state == "COMPLETED")
                fixed.append(f"episode {eid}: RunPod job {rid[:8]} {state} and nobody collected it")
        for v in self.db.q("SELECT * FROM cpu_visits WHERE state IN ('done','failed','cancelled','released') "
                           "AND runpod_id IS NOT NULL AND finished > ?", (now() - 12 * 3600,)):
            rid = v["runpod_id"]
            if rid in owners or rid in done_ids:
                continue
            seen_now.add(rid)
            if not self._suspect(rid):
                continue
            if self._runpod_state(rid) in ("IN_PROGRESS", "IN_QUEUE"):
                try:
                    cloud.cancel(rid, kind="cpu")
                    fixed.append(f"episode {v['episode_id']}: closed visit still had RunPod job {rid[:8]}; cancelled")
                except Exception:
                    continue
            done_ids.add(rid)
        sus = self.__dict__.get("_suspects", {})
        for key in list(sus):
            # Person-wait timers are kept by release_person_waits; only RunPod ids are this check's own.
            if not isinstance(key, tuple) and key not in seen_now:
                sus.pop(key, None)
        return fixed

    def _resend_cpu_steps(self, eid, visit, message, finished=False):
        """Steps of a visit nobody collected. Stored ones are done (the CPU finished them); the rest go back
        to waiting so the next visit starts from the first step that has no result."""
        run = visit.get("run") or self.latest_run(eid)
        rows = {r["step"]: r for r in self.db.q("SELECT * FROM jobs WHERE episode_id=? AND run=?", (eid, run))}
        try:
            show, ep, _ = self.episode_context(eid)
            self._pull_work_sync(show, ep)
        except Exception:
            show = ep = None
        names = list(visit.get("covered") or [])
        anchor = next((r for r in rows.values() if r["id"] == visit.get("anchor_job")), None)
        if anchor and anchor["step"] not in names:
            names.insert(0, anchor["step"])
        for name in names:
            sj = rows.get(name)
            if not sj or sj["status"] in DONE or sj["status"] == "failed":
                continue
            if finished and show and self._done_if_stored(sj, show, ep, check_out=True):
                continue
            prm = dict(sj.get("params") or {})
            prm.pop("cloud_watch", None)
            self.db.update("jobs", sj["id"], params=prm)
            self._set(sj, status="waiting", progress=0, finished=None, message=message)

    def shutdown(self):
        self.stop.set(); self.wake.set(); self._keep_awake(False)
        conn = getattr(self, "_lead_conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        with self.lock:
            for jid, p in list(self.procs.items()):
                self._kill(p)

    def _keep_awake(self, on):
        """macOS: `caffeinate -i` while a step runs, so a long render survives the Mac's idle sleep; stopped when
        nothing runs (an episode waiting for review does not keep the Mac awake)."""
        if on and self.awake is None and sys.platform == "darwin" and shutil.which("caffeinate"):
            try:
                self.awake = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
            except Exception:
                self.awake = None
        elif not on and self.awake is not None:
            try:
                self.awake.terminate()
            except Exception:
                pass
            self.awake = None

    @staticmethod
    def _stop_orphan(log_path):
        """After a crash the step's process may still run (it has its own process group): stop it before the step
        starts again, so two copies never write the same files. Only a pipeline command is ever touched."""
        pidf = Path(str(log_path) + ".pid")
        try:
            pid = int(pidf.read_text().strip())
        except Exception:
            return
        try:
            cmd = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True).stdout
            if cmd.strip() and str(cfg.scripts) in cmd:
                os.killpg(pid, signal.SIGTERM)
                for _ in range(50):
                    time.sleep(0.1)
                    if not subprocess.run(["ps", "-p", str(pid)], capture_output=True).stdout.count(b"\n") > 1:
                        break
                else:
                    os.killpg(pid, signal.SIGKILL)
        except Exception:
            pass
        pidf.unlink(missing_ok=True)

    # ---------- planning ----------
    def episode_context(self, ep_id):
        ep = self.db.one("SELECT * FROM episodes WHERE id=?", (ep_id,))
        show = self.db.one("SELECT * FROM shows WHERE id=?", (ep["show_id"],))
        assets = {a["kind"]: a["path"] for a in self.db.q("SELECT * FROM assets WHERE episode_id=? AND role='input'", (ep_id,))}
        for a in self.db.q("SELECT kind, probe FROM assets WHERE episode_id=? AND role='input'", (ep_id,)):
            if not isinstance(a["probe"], dict):
                continue
            if a["kind"] == "src_video":
                dur = scan.picture_duration(a["probe"])
            else:
                dur = a["probe"].get("duration")
            if dur:
                assets[f"_dur_{a['kind']}"] = dur
        return show, ep, assets

    def create_run(self, ep_id):
        show, ep, assets = self.episode_context(ep_id)
        missing = [k for k in ("src_video", "dub_audio") if not assets.get(k)]
        if missing:
            raise ValueError(f"missing input files: {', '.join(missing)}")
        Path(ep["work_dir"]).mkdir(parents=True, exist_ok=True)
        Path(ep["output_dir"]).mkdir(parents=True, exist_ok=True)
        reset_work_for_new_run(ep["work_dir"])
        clear_output_dir(ep["output_dir"])
        try:
            self.db.ex("DELETE FROM timeline_drafts WHERE episode_id=?", (ep_id,))
        except Exception:
            pass
        try:
            storage.drop_cloud_work(show, ep)
        except Exception:
            pass
        for old in self.db.q("SELECT * FROM jobs WHERE episode_id=?", (ep_id,)):
            self._release_runpod(old)
        ctx, plan = pipeline_steps.plan(show, ep, assets)
        with self.lock:
            run = (self.db.one("SELECT MAX(run) AS r FROM jobs WHERE episode_id=?", (ep_id,))["r"] or 0) + 1
            rt = Path(ep["work_dir"]) / "run_times.tsv"         # a new run starts its own time + cost table
            if rt.exists():
                rt.rename(rt.with_name(f"run_times.before_run{run}.tsv"))
            for k, s in enumerate(plan):
                self.db.insert("jobs", episode_id=ep_id, run=run, step=s["step"], ord=k, status="waiting",
                               needs=s["needs"], resource=s["resource"],
                               params={"cmd": s["cmd"], "fn": s["fn"], "label": s["label"], "duration": s["duration"],
                                       "ai": s.get("ai", False), "ctx": ctx},
                               log_path=str(Path(ep["work_dir"]) / "logs" / f"run{run}_{k:02d}_{s['step']}.log"),
                               created=now())
            self.db.update("episodes", ep_id, status="processing", queued=None, resume=None, updated=now())
        if envfile.skip_en_subs():
            row = self.db.one("SELECT * FROM jobs WHERE episode_id=? AND run=? AND step='subs_en'",
                              (ep_id, run))
            if row:
                self._set(row, status="skipped", progress=1, finished=now(),
                          message="English subtitle video skipped")
        bus.publish("run_created", ep_id, run=run, steps=len(plan))
        self.wake.set()
        return run

    def queue_in_order(self, ids, from_scratch=()):
        """Put these episodes in the line in this order. `from_scratch` drops the old run and starts
        Process again when the slot opens (WBT 101-200 failed/processing/cancelled)."""
        scratch = set(from_scratch or ())
        base = now()
        lined = set()
        for i, eid in enumerate(ids):
            ep = self.db.one("SELECT * FROM episodes WHERE id=?", (eid,))
            if not ep:
                continue
            lined.add(eid)
            if eid in scratch:
                if ep["status"] in ("processing", "queued", "failed", "cancelled"):
                    self.cancel_run(eid)
                self.db.update("episodes", eid, status="queued", queued=base + i * 0.01,
                               resume=None, updated=now())
                bus.publish("episode_status", eid, status="queued")
                continue
            if ep["status"] == "processing":
                continue
            resume = 1 if self.latest_run(eid) else None
            self.db.update("episodes", eid, status="queued", queued=base + i * 0.01,
                           resume=resume, updated=now())
            bus.publish("episode_status", eid, status="queued")
        extra = base + len(ids) + 1
        for row in self.db.q("SELECT id FROM episodes WHERE status='processing'"):
            if row["id"] in lined:
                continue
            self._park(row["id"], queued_at=extra)
            extra += 0.01
        for row in self.db.q("SELECT id, resume FROM episodes WHERE status='queued'"):
            if row["id"] in lined:
                continue
            self.db.update("episodes", row["id"], queued=extra, updated=now())
            extra += 0.01
        self.start_next()
        return {"lined": len(ids), "from_scratch": len(scratch)}

    FRONT = 1e9          # `queued` below this is a place at the front, not a time

    def move_to_front(self, ids):
        """These episodes go first, in this order: next out of the line, and next to get a free machine. Nothing
        else changes: running episodes keep running and the rest of the line keeps its order. Each one continues
        from the step it is on."""
        row = self.db.one("SELECT MIN(queued) AS q FROM episodes WHERE queued IS NOT NULL AND queued < ? "
                          "AND status IN ('queued','processing')", (self.FRONT,))
        first = float((row or {}).get("q") or 1e6) - len(ids)
        moved = []
        for i, eid in enumerate(ids):
            ep = self.db.one("SELECT status FROM episodes WHERE id=?", (eid,))
            if ep and ep["status"] in ("queued", "processing"):
                self.db.update("episodes", eid, queued=first + i, updated=now())
                moved.append(eid)
        self.wake.set()                      # the next tick lets them in; start_next here made the request time out
        return {"moved": moved}

    FRONT_PASS = 4       # how many front episodes may be past a full pool at the same time

    def _passes_full_pool(self, ep_id):
        """A person put this episode first: send it even when every machine is taken.

        HIH 3/57 (29 Dec 2026) were first in line for 40 minutes. A retry that starts at `sheet` is only sent by
        `_kick_one_cpu`, which waits for a free machine, while new episodes were sent past it into RunPod's queue."""
        front = {r["id"] for r in self.db.q(
            "SELECT id FROM episodes WHERE queued IS NOT NULL AND queued < ? AND status='processing'", (self.FRONT,))}
        row = self.db.one("SELECT queued FROM episodes WHERE id=?", (ep_id,)) or {}
        return row.get("queued") is not None and row["queued"] < self.FRONT and len(front - {ep_id}) < self.FRONT_PASS

    # ---------- the queue: episodes take their turn (docs/09 §4) ----------
    @staticmethod
    def max_active():
        """How many episodes are worked on at the same time. 1 = one by one (the default).

        When DUBSTUDIO_FILL_CPUS is on, the cap is at least cpu_slots so queued episodes
        start instead of 20 boxes sitting idle (P8). Tests leave the flag off."""
        n = max(1, envfile.number("MAX_ACTIVE_EPISODES", 1))
        if envfile.flag("DUBSTUDIO_ONE_CPU", False):
            # An explicit cap is the number of episodes to run. Unset stays at the 52 workers.
            raw = (envfile.get("MAX_ACTIVE_EPISODES") or "").strip()
            if raw.isdigit():
                return max(1, int(raw))
            return max(n, 52)
        if not envfile.flag("DUBSTUDIO_FILL_CPUS", False):
            return n
        slots = int(getattr(cfg, "cpu_slots", 0) or 0)
        return max(n, slots) if slots else n

    def active_episodes(self):
        """Farm visits in Working. Website-only (publish, decisions, review) do not fill max_active."""
        from . import cloud
        ids = []
        for r in self.db.q("SELECT id FROM episodes WHERE status='processing'"):
            jobs = self._jobs_for_run(r["id"])
            if self._person_gate_kind(jobs):
                continue
            if self._farm_in_flight(jobs):
                ids.append(r["id"])
                continue
            nxt = self._next_startable(jobs)
            if nxt and cloud.farm_lane(nxt.get("step"), nxt.get("resource")):
                ids.append(r["id"])
        return ids

    JOB_COLS = "step, status, message, resource, ord, needs"

    @contextmanager
    def _jobs_once(self):
        """Inside this block the jobs of the working episodes are read once, in one query.

        Deciding whether the next episode fits asked for each of the 50 working episodes several times: about 500
        queries for one episode in the line, and the database could not keep up (28 Dec 2026)."""
        memo = self.__dict__.setdefault("_jobs_memo", threading.local())
        if getattr(memo, "jobs", None) is not None:
            yield memo.jobs
            return
        jobs = {r["id"]: [] for r in self.db.q("SELECT id FROM episodes WHERE status='processing'")}
        cols = ", ".join("j." + c.strip() for c in self.JOB_COLS.split(","))
        for r in self.db.q(
                f"SELECT j.episode_id, {cols} FROM jobs j JOIN (SELECT episode_id, MAX(run) AS r FROM jobs WHERE "
                f"episode_id IN (SELECT id FROM episodes WHERE status='processing') GROUP BY episode_id) m "
                f"ON j.episode_id=m.episode_id AND j.run=m.r ORDER BY j.episode_id, j.ord, j.id"):
            jobs.setdefault(r.pop("episode_id"), []).append(r)
        memo.jobs = jobs
        try:
            yield jobs
        finally:
            memo.jobs = None

    def _jobs_for_run(self, ep_id):
        memo = getattr(self.__dict__.get("_jobs_memo"), "jobs", None)
        if memo is not None and ep_id in memo:
            return memo[ep_id]
        run = self.latest_run(ep_id)
        rows = self.db.q(f"SELECT {self.JOB_COLS} FROM jobs WHERE episode_id=? AND run=? ORDER BY ord, id",
                         (ep_id, run)) if run else []
        if memo is not None:
            memo[ep_id] = rows
        return rows

    def _using_a_machine(self, jobs):
        """True when this episode still owns a website thread packing or a box that is not already RunPod's."""
        from . import cloud
        for j in jobs or []:
            if j.get("status") != "running":
                continue
            msg = j.get("message") or ""
            if cloud.waiting_on_rented_cpu(msg) or self._review_hold(j):
                continue
            if (cloud.holds_cpu_machine(j.get("step")) or j.get("step") == "facemap"
                    or j.get("resource") == "gpu"):
                return True
            if msg in ("starting", "packing files") or "sending the files" in msg:
                return True
        return False

    def _person_gate_kind(self, jobs):
        """'review' / 'needs_input' when only an editor gate is open and no machine is ours.

        Black-gap Ready for review used to stay status=processing (review job needs_input,
        everything else waiting) and fill max_active while CPUs sat idle.
        """
        jobs = list(jobs or [])
        if self._using_a_machine(jobs):
            return None
        if any(j.get("status") == "running" and not self._review_hold(j) for j in jobs):
            return None
        gates = [j.get("step") for j in jobs
                 if j.get("status") == "needs_input" and not self._review_hold(j)]
        if not gates:
            return None
        parked = DONE | {"waiting", "blocked", "cancelled", "needs_input", "skipped"}
        extra = {j.get("step") for j in jobs
                 if j.get("status") not in parked and not self._review_hold(j)}
        if extra:
            return None
        if set(gates) <= {"review"}:
            return "review"
        if set(gates) <= {"review", "decisions", "story_beat"}:
            return "needs_input"
        return None

    @staticmethod
    def _review_hold(j):
        """The one-CPU job is parked until a person presses Render. The sheet row still owns that job.

        The review step itself is the gate, not the hold. Its own "ready for review" message must stay visible.
        """
        if (j.get("step") or "") == "review":
            return False
        msg = (j.get("message") or "").strip()
        return msg == "STEP wait_review" or msg.startswith("ready for review")

    def _release_person_gates(self):
        with self._jobs_once():
            return self._release_person_gates_now()

    def _release_person_gates_now(self):
        """Move black-gap review / Check matching off Processing and pull the next queued episode."""
        released = 0
        for row in self.db.q("SELECT id FROM episodes WHERE status='processing'"):
            kind = self._person_gate_kind(self._jobs_for_run(row["id"]))
            if not kind:
                continue
            self.db.update("episodes", row["id"], status=kind, queued=None, resume=None, updated=now())
            bus.publish("episode_status", row["id"], status=kind)
            released += 1
        if released:
            self.start_next()
        return released

    def submit(self, ep_id):
        """Press Start processing: begin now if the machine is free, otherwise wait in the line."""
        from . import spend_gate
        show, ep, assets = self.episode_context(ep_id)
        missing = [k for k in ("src_video", "dub_audio") if not assets.get(k)]
        if missing:
            raise ValueError(f"missing input files: {', '.join(missing)}")
        if spend_gate.held() or not self._room_for(ep_id):
            # Cap full: if this episode already has a run in flight, wait and continue it.
            # resume=None here used to mean "Process again when a slot opens" and wiped
            # verify/render work (IMTS IT-DE 23/35). First Process (no open run) still
            # starts a new run when the slot opens.
            resume = 1 if self._run_still_open(ep_id) else None
            self.db.update("episodes", ep_id, status="queued", queued=now(), resume=resume, updated=now())
            bus.publish("episode_status", ep_id, status="queued")
            pos = self.queue_position(ep_id)
            return {"queued": True, "position": pos, "message": f"in the line: {pos} ahead of this one"
                    if pos else "next in the line"}
        run = self.create_run(ep_id)
        return {"queued": False, "run": run, "position": 0}

    def queue_position(self, ep_id):
        row = self.db.one("SELECT queued FROM episodes WHERE id=?", (ep_id,))
        if not row or not row.get("queued"):
            return 0
        n = self.db.one("SELECT COUNT(*) AS n FROM episodes WHERE status='queued' AND queued < ?", (row["queued"],))
        return (n or {}).get("n", 0) + 1

    def _episode_lane(self, ep_id):
        """other / render / gpu from the in-flight farm visit, else the next startable. None = website."""
        jobs = self._jobs_for_run(ep_id)
        if self._person_gate_kind(jobs):
            return None
        from . import cloud
        for j in jobs or []:
            if j.get("status") != "running":
                continue
            lane = cloud.farm_lane(j.get("step"), j.get("resource"))
            if lane:
                return lane
        nxt = self._next_startable(jobs)
        if nxt:
            return cloud.farm_lane(nxt.get("step"), nxt.get("resource"))
        from .visits import live_for_jobs
        live = live_for_jobs(jobs)
        step = live.get("step")
        if not step:
            return None
        resource = next((j.get("resource") for j in jobs if j.get("step") == step), None)
        return cloud.farm_lane(step, resource)

    def _farm_in_flight(self, jobs):
        """True when a farm visit is packing, on a box, or actually queued on RunPod."""
        from . import cloud
        for j in jobs or []:
            if j.get("status") != "running":
                continue
            if not cloud.farm_lane(j.get("step"), j.get("resource")):
                continue
            msg = j.get("message") or ""
            if cloud.ghost_wait_for_machine(msg, cloud.kind_for(j.get("step"))):
                continue
            return True
        return False

    def _visit_in_flight(self, jobs):
        """True when a visit is packing, on a box, or already has a RunPod ticket."""
        from . import cloud
        if self._farm_in_flight(jobs):
            return True
        for j in jobs or []:
            if j.get("status") == "running" and j.get("step") in cloud.WEBSITE_ONLY:
                return True
        return False

    def _packing_now(self):
        from . import cloud
        rows = self.db.q("SELECT step, status, message FROM jobs WHERE status='running'")
        return cloud.packing_now(rows)

    def _visit_admit_ok(self, ep_id, packing):
        """Admit only a visit we can pack this tick. Unsent processing must not fill the farm."""
        from . import cloud
        jobs = self._jobs_for_run(ep_id)
        nxt = self._next_startable(jobs)
        if not nxt:
            return True
        step = nxt.get("step")
        if step in cloud.WEBSITE_ONLY:
            return True
        from . import episode_cpu
        if step == "lip_gpu" and self._lip_budget_full() and not episode_cpu.one_cpu_on():
            return False
        lane = cloud.farm_lane(step, nxt.get("resource"))
        if lane and not self._lane_has_room(lane):
            return False
        pk = cloud.pack_kind(step)
        if pk and packing.get(pk, 0) >= cloud.pack_limit(pk):
            return False
        kind = cloud.kind_for(step)
        if cloud.holds_cpu_machine(step) and cloud.open_idle_count(kind) == 0 and cloud.factory_queue_full(kind):
            return False
        return True

    def _farm_job_running(self, jobs):
        """True when a farm visit row is still running, including a ghost RunPod ticket.

        Ghosts are excluded from occupancy so they do not fill max_active, but they must
        not be parked to queued — rearm only looks at processing episodes."""
        from . import cloud
        for j in jobs or []:
            if j.get("status") != "running":
                continue
            if cloud.farm_lane(j.get("step"), j.get("resource")):
                return True
        return False

    # Done by the website in seconds, no machine needed. A finished episode used to go to the back of the line
    # before each of these and waited 2 to 3.5 hours to be marked done (28 Dec 2026, 450 in the line).
    LAST_STEPS = frozenset(("notes", "publish", "cleanup"))

    def _should_park_unsent(self, jobs):
        """Empty farm chips must not sit in Working. Website-only visits may keep processing."""
        from . import cloud
        from . import episode_cpu
        if episode_cpu.one_cpu_on():
            # Working means a CPU has the episode, or a tar was just started.
            # Anything else goes back to the queue so the board is not full of ghosts.
            if self._person_gate_kind(jobs):
                return False
            if any((j.get("status") == "failed") for j in jobs or []):
                return False
            left = {j.get("step") for j in jobs or [] if j.get("status") not in DONE}
            # Nothing left either: `_episode_status` closes it next. Parking it first kept HIH 17/23 (all 41 steps done)
            # going between the line and Processing for an hour, never marked done (29 Dec 2026).
            if jobs and left <= self.LAST_STEPS:
                return False
            for j in jobs or []:
                if cloud.job_on_a_machine(j):
                    return False
                if j.get("status") == "running" and self._is_one_cpu_pack_row(j):
                    started = j.get("started") or 0
                    live = j.get("episode_id") in (getattr(self, "_one_cpu_packing", None) or ())
                    if live or (started and now() - started < 180):
                        return False
            return True
        if self._person_gate_kind(jobs) or self._farm_in_flight(jobs) or self._farm_job_running(jobs):
            return False
        nxt = self._next_startable(jobs)
        if nxt and nxt.get("step") in cloud.WEBSITE_ONLY:
            return False
        if nxt and cloud.farm_lane(nxt.get("step"), nxt.get("resource")):
            return True
        for j in jobs or []:
            if j.get("status") != "waiting":
                continue
            if cloud.farm_lane(j.get("step"), j.get("resource")):
                return True
        return not jobs

    def _rearm_ghost_waits(self):
        """RunPod idle + 0 IN_QUEUE: the chip is lying. Drop the dead ticket and send again.

        Must include queued episodes. Yield used to park ghosts to queued while the job
        stayed running, so a processing-only scan never saw them and idle boxes sat empty."""
        from . import cloud
        for j in self.db.q("SELECT * FROM jobs WHERE status='running'"):
            kind = cloud.kind_for(j.get("step"))
            if not cloud.ghost_wait_for_machine(j.get("message"), kind):
                continue
            watch = ((j.get("params") or {}) or {}).get("cloud_watch") or {}
            kind = watch.get("kind") or kind
            live = False
            for jid in watch.get("ids") or []:
                try:
                    st = cloud.status(jid, kind=kind)
                except Exception:
                    st = None
                if (st or {}).get("status") in ("IN_PROGRESS", "COMPLETED"):
                    live = True
                    break
            if live:
                # Health said the pool was idle, but this ticket is actually on a box.
                continue
            for jid in watch.get("ids") or []:
                try:
                    cloud.cancel(jid, kind=kind)
                except Exception:
                    pass
            prm = dict(j.get("params") or {})
            prm.pop("cloud_watch", None)
            self.db.update("jobs", j["id"], params=prm)
            self._set(j, status="waiting", progress=0, message="idle boxes are free; sending again")

    def _yield_unsent_visits(self):
        with self._jobs_once():
            return self._yield_unsent_visits_now()

    def _yield_unsent_visits_now(self):
        """Park processing episodes with no in-flight farm visit so they do not fill max_active empty."""
        extra = []
        for row in self.db.q("SELECT id, number FROM episodes WHERE status='processing' ORDER BY number, id"):
            if self._should_park_unsent(self._jobs_for_run(row["id"])):
                extra.append(row)
        if not extra:
            return
        for i, r in enumerate(extra):
            self._park(r["id"], queued_at=self._behind_the_line() + i * 0.001)

    def _lane_cap(self, lane):
        from . import cloud
        if lane == "render" and cloud.cpu_pools_split():
            return int(cloud.cpu_farm()["render_max"])
        if lane == "gpu":
            return int(cloud.gpu_send_cap(getattr(cfg, "gpu_slots", 1)))
        return self.max_active()

    def _lane_count(self, lane):
        """In-flight farm visits only. Unsent chips and website-only must not fill the cap."""
        n = 0
        for r in self.db.q("SELECT id FROM episodes WHERE status='processing'"):
            jobs = self._jobs_for_run(r["id"])
            if not self._farm_in_flight(jobs):
                continue
            if self._episode_lane(r["id"]) == lane:
                n += 1
        return n

    def _lane_has_room(self, lane):
        lane = lane or "other"
        return self._lane_count(lane) < self._lane_cap(lane)

    def _room_for(self, ep_id):
        """True when this episode may start. Render/GPU have their own caps when pools are split."""
        from . import spend_gate
        if spend_gate.held():
            return False
        from . import cloud
        lane = self._episode_lane(ep_id)
        if not lane:
            jobs = self._jobs_for_run(ep_id)
            nxt = self._next_startable(jobs)
            if nxt and nxt.get("step") in cloud.WEBSITE_ONLY:
                return True
            if jobs:
                return True
            lane = "other"
        if ep_id in {r["id"] for r in self.db.q("SELECT id FROM episodes WHERE status='processing'")} \
                and self._episode_lane(ep_id) == lane:
            return True
        return self._lane_has_room(lane)

    def _behind_the_line(self):
        """A queued time after the current line, so a parked episode does not become the next pick."""
        row = self.db.one("SELECT MAX(queued) AS q FROM episodes WHERE status='queued' AND queued IS NOT NULL")
        if row and row.get("q") is not None and row["q"] >= self.FRONT:
            return float(row["q"]) + 0.001
        return now()

    def _park(self, ep_id, queued_at=None):
        """The cap is full. Leave this episode's jobs as they are and wait for a free slot.

        resume=1 tells start_next to continue this run. A new run would wipe the episode."""
        row = self.db.one("SELECT queued FROM episodes WHERE id=?", (ep_id,))
        old = (row or {}).get("queued")
        # moved to the front: waiting for a machine must not send it to the back (WBTITALYUS, 28 Dec 2026)
        at = old if old is not None and old < self.FRONT else (queued_at if queued_at is not None else (old or now()))
        self.db.update("episodes", ep_id, status="queued", queued=at, resume=1, updated=now())
        bus.publish("episode_status", ep_id, status="queued")

    def _hold_openrouter_hour(self):
        """Hour cap or Manas processing-off: park Processing, do not start the next one, do not fail jobs."""
        from . import spend_gate
        spend_gate.refresh(self.db)
        if not spend_gate.held():
            return False
        msg = spend_gate.block_message() or spend_gate.HOLD_JOB_MSG
        for row in self.db.q("SELECT id FROM episodes WHERE status='processing'"):
            for j in self.db.q("SELECT * FROM jobs WHERE episode_id=? AND status='running'", (row["id"],)):
                self.cancel(j["id"])
                cur = self.db.one("SELECT * FROM jobs WHERE id=?", (j["id"],))
                if cur and cur["status"] in ("cancelled", "running"):
                    self._set(cur, status="waiting", message=msg, progress=0, finished=None)
            self._park(row["id"])
        return True

    def _enforce_cap(self):
        with self._jobs_once():
            return self._enforce_cap_now()

    def _enforce_cap_now(self):
        """Park overflow per farm. Split pools: renders do not consume the other-CPU episode cap.

        An episode already on a machine keeps its slot. The free slots go to the lowest episode
        numbers. A restart puts every job back to waiting first, so this also parks the overflow
        before any of them is sent out again."""
        from . import cloud
        running = {r["episode_id"] for r in self.db.q(
            "SELECT DISTINCT episode_id FROM jobs WHERE status='running'")}
        rows = self.db.q("SELECT id, number FROM episodes WHERE status='processing' "
                         "ORDER BY CASE WHEN queued IS NULL THEN 1 ELSE 0 END, queued, number, id")
        lanes = ("other", "render", "gpu") if cloud.cpu_pools_split() else ("other",)
        overflow = []
        for lane in lanes:
            cap = self._lane_cap(lane)
            group = [r for r in rows if self._episode_lane(r["id"]) == lane]
            if lane != "other" and not cloud.cpu_pools_split():
                continue
            if len(group) <= cap:
                continue
            keep_running = [r for r in group if r["id"] in running]
            rest = [r for r in group if r["id"] not in running]
            room = max(0, cap - len(keep_running))
            overflow.extend(rest[room:])
        if not overflow:
            return
        from . import episode_cpu
        keep = episode_cpu.episode_ids()
        overflow = [r for r in overflow if r["id"] not in keep]
        if not overflow:
            return
        # Keep the ordered head. Parking used to insert these in front, so the scheduler
        # picked the episodes that had just been bumped instead of the start of the line.
        for i, r in enumerate(overflow):
            self._park(r["id"], queued_at=self._behind_the_line() + i * 0.001)

    def _next_queued(self, skipped=None):
        skipped = skipped or set()
        for row in self.db.q("SELECT * FROM episodes WHERE status='queued' ORDER BY queued, id"):
            if row["id"] not in skipped:
                return row
        return None

    def _lip_budget_full(self):
        budget = cloud.lip_episode_budget(getattr(cfg, "cpu_slots", 8))
        running = int((self.db.one(
            "SELECT COUNT(*) AS n FROM jobs WHERE status='running' AND step='lip_gpu'") or {}).get("n") or 0)
        waiting = 0
        for row in self.db.q("SELECT id FROM episodes WHERE status='processing'"):
            if self._lip_only_episode(row["id"]):
                waiting += 1
        return running + waiting >= budget

    def _deps_ready(self, job, by_status):
        for step in job.get("needs") or []:
            st = by_status.get(step)
            if st not in DONE:
                return False
        return True

    def _next_startable(self, jobs):
        """First waiting job whose needs are done, in pipeline order.

        The UI live chip is the first waiting row (often sheet). Sheet needs lip_merge, so
        the real next CPU work is lip scan. Using the chip parked 14 Odyssey stills in
        Working and left the 40-CPU line idle.
        """
        by = {j.get("step"): j.get("status") for j in jobs or []}
        for j in jobs or []:
            if j.get("status") != "waiting":
                continue
            if not self._deps_ready(j, by):
                continue
            return j
        return None

    def _lip_only_episode(self, ep_id):
        """True when this episode has no running job and the next startable CPU visit is lip scan.

        Do not use leftover waiting lip_gpu when Whisper/sheet is actually next (ingest done
        but sheet/match still first in ord with deps ready). Do use lip when the chip says
        sheet but sheet is blocked on lip_merge.
        """
        jobs = self._jobs_for_run(ep_id)
        if any(j.get("status") == "running" for j in jobs):
            return False
        nxt = self._next_startable(jobs)
        return bool(nxt) and nxt.get("step") == "lip_gpu"

    def _yield_lip_waiters(self):
        """Park extra lip-only Working episodes so idle CPUs can take sheet/match from the line.

        One-CPU mode does not do this. Skipping the lip episodes let a later show
        (WOBMESP) take the slot while Odyssey stills was first in line.
        """
        from . import episode_cpu
        if episode_cpu.one_cpu_on():
            return
        budget = cloud.lip_episode_budget(getattr(cfg, "cpu_slots", 8))
        lip_running = int((self.db.one(
            "SELECT COUNT(*) AS n FROM jobs WHERE status='running' AND step='lip_gpu'") or {}).get("n") or 0)
        keep = max(0, budget - lip_running)
        waiters = []
        for row in self.db.q("SELECT id, number FROM episodes WHERE status='processing' ORDER BY number, id"):
            if self._lip_only_episode(row["id"]):
                waiters.append(row)
        extra = waiters[keep:]
        if not extra:
            return
        for i, r in enumerate(extra):
            self._park(r["id"], queued_at=self._behind_the_line() + i * 0.001)

    def _run_still_open(self, ep_id):
        """True when the latest run still has a step to do (waiting / running / needs a person).

        Those jobs must not be wiped by create_run just because the episode sat in the line."""
        run = self.latest_run(ep_id)
        if not run:
            return False
        return bool(self.db.one(
            "SELECT id FROM jobs WHERE episode_id=? AND run=? AND status IN ('waiting','running','needs_input')",
            (ep_id, run)))

    def start_next(self):
        with self._jobs_once():
            return self._start_next_now()

    def _start_next_now(self):
        """A slot came free: take the oldest episode out of the line (never more than max_active at once).

        An episode queued from Render or Retry already has its jobs (resume=1): set it to processing.
        Same if Process hit a full cap while that run was still open: continue, do not wipe.
        An episode with no open run (first Process, or from_scratch after cancel) starts a new run.

        At most one create_run per call (R2 wipe + ~40 job rows). Filling 30 from-scratch
        episodes in one tick blocked fetch on every Processing row (HIH 4-34, 0 running).
        Resume-into-processing is cheap and may fill several slots."""
        from . import spend_gate
        from . import cloud
        if spend_gate.held():
            return
        skipped = set()
        new_runs = 0
        max_new = max(1, envfile.number("DUBSTUDIO_CREATE_RUNS_PER_TICK", 1))
        packing = self._packing_now()
        while True:
            nxt = self._next_queued(skipped)
            if not nxt:
                return
            from . import episode_cpu
            hold_the_line = episode_cpu.one_cpu_on()
            if self._lip_budget_full() and self._lip_only_episode(nxt["id"]) and not hold_the_line:
                skipped.add(nxt["id"])
                continue
            first = hold_the_line and self._passes_full_pool(nxt["id"])
            if not first and not self._visit_admit_ok(nxt["id"], packing):
                if hold_the_line:
                    return
                skipped.add(nxt["id"])
                continue
            # moved to the front: it keeps that place until a machine takes it
            front = nxt["queued"] if (nxt.get("queued") or self.FRONT) < self.FRONT else None
            lane = self._episode_lane(nxt["id"])
            if not first and lane and not self._lane_has_room(lane):
                if hold_the_line:
                    return
                skipped.add(nxt["id"])
                continue
            # resume=1 with zero jobs used to mark Processing and never create a run (KOTU FR 1–8).
            if self.latest_run(nxt["id"]) and (nxt.get("resume") or self._run_still_open(nxt["id"])):
                self.db.update("episodes", nxt["id"], status="processing", queued=front, resume=None, updated=now())
                bus.publish("episode_status", nxt["id"], status="processing")
                sj = self._next_startable(self._jobs_for_run(nxt["id"]))
                pk = cloud.pack_kind((sj or {}).get("step"))
                if pk:
                    packing[pk] = packing.get(pk, 0) + 1
                self.wake.set()
                continue
            if new_runs >= max_new:
                return
            try:
                try:
                    storage.free_disk(Path(nxt["work_dir"]), log=lambda m: None, db=self.db,
                                      keep_episode_id=nxt["id"])
                except Exception:
                    pass
                self.create_run(nxt["id"])
                self._jobs_memo.jobs.pop(nxt["id"], None)      # new run, new jobs
                self.db.update("episodes", nxt["id"], queued=front, resume=None)
                sj = self._next_startable(self._jobs_for_run(nxt["id"]))
                pk = cloud.pack_kind((sj or {}).get("step"))
                if pk:
                    packing[pk] = packing.get(pk, 0) + 1
                new_runs += 1
            except Exception as ex:
                self.db.update("episodes", nxt["id"], status="failed", queued=None, resume=None, note=str(ex)[:200])
                bus.publish("episode_status", nxt["id"], status="failed")

    def queue_view(self, db=None):
        d = db or self.db
        rows = d.q("SELECT e.id, e.number, e.status, e.queued, s.code, s.name, s.owner_id FROM episodes e "
                   "JOIN shows s ON s.id=e.show_id WHERE e.status IN ('queued','processing') ORDER BY e.queued, e.id")
        jobs_by, agg_by = {}, {}
        if rows:
            ids = [r["id"] for r in rows]
            ph = ",".join("?" * len(ids))
            for r in d.q(
                    f"SELECT j.episode_id, COUNT(*) AS steps, "
                    f"SUM(CASE WHEN j.status IN ('done','skipped') THEN 1 ELSE 0 END) AS steps_done "
                    f"FROM jobs j JOIN (SELECT episode_id, MAX(run) AS r FROM jobs WHERE episode_id IN ({ph}) "
                    f"GROUP BY episode_id) m ON j.episode_id=m.episode_id AND j.run=m.r "
                    f"GROUP BY j.episode_id", ids):
                agg_by[r["episode_id"]] = r
            for j in d.q(
                    f"SELECT j.episode_id, j.step, j.status, j.progress, j.message, j.resource, j.needs, j.ord, j.id, "
                    f"CASE WHEN j.status IN ('waiting','blocked') THEN NULL ELSE j.params END AS params FROM jobs j "
                    f"JOIN (SELECT episode_id, MAX(run) AS r FROM jobs WHERE episode_id IN ({ph}) "
                    f"GROUP BY episode_id) m ON j.episode_id=m.episode_id AND j.run=m.r "
                    f"WHERE j.status IN ('running','needs_input','failed','waiting','blocked') "
                    f"ORDER BY j.episode_id, j.ord", ids):
                jobs_by.setdefault(j["episode_id"], []).append(j)
            # Parameters are the heavy part of a row. A waiting step only needs them for its label, so only the
            # first waiting one is read (300 episodes in line x 30 steps was most of the database's work).
            first = {}
            for js in jobs_by.values():
                j = next((x for x in js if x["status"] == "waiting"), None)
                if j:
                    first[j["id"]] = j
            if first:
                for r in d.q(f"SELECT id, params FROM jobs WHERE id IN ({','.join('?' * len(first))})", list(first)):
                    first[r["id"]]["params"] = r["params"]
        out = []
        from .visits import live_for_jobs, display_status
        from . import cloud as _cloud
        for r in rows:
            jobs = jobs_by.get(r["id"]) or []
            live = live_for_jobs(jobs)
            agg = agg_by.get(r["id"]) or {}
            steps = int(agg.get("steps") or 0)
            done = int(agg.get("steps_done") or 0)
            msg = live["message"] or ""
            # Working is only an episode a CPU is executing. Posted-but-queued stays in the line.
            on_cpu = any(_cloud.executing_on_cpu(j) for j in jobs)
            working = on_cpu
            out.append({**r, "working": working, "step": live["step"],
                        "step_label": live["label"], "step_message": msg[:400] if msg else live["message"],
                        "display_status": display_status(r["status"], jobs),
                        "steps_done": done, "steps": steps,
                        "progress": round(done / steps, 3) if steps else 0})
        for i, e in enumerate([x for x in out if x["status"] == "queued"], start=1):
            e["position"] = i
        from . import spend_gate
        st = spend_gate.status()
        return {"max_active": self.max_active(), "working": [e for e in out if e["working"]],
                "waiting": [e for e in out if not e["working"] and e["status"] in ("queued", "processing")],
                "paused": bool(st.get("paused")), "processing_off": bool(st.get("processing_off")),
                "pause_message": st.get("message") if st.get("paused") else None}

    def latest_run(self, ep_id):
        r = self.db.one("SELECT MAX(run) AS r FROM jobs WHERE episode_id=?", (ep_id,))
        return r["r"] if r else None

    def _masters_written_for_current_render(self, ep_id):
        """True when the three masters on R2 were uploaded at/after this Render press.

        Auto-render files still in the bucket must not close a later editor Render
        (IMTS-FR-Revised ep 95: leftover skip left final_fr_subs on the first cut)."""
        rend = self.db.one(
            "SELECT created FROM renders WHERE episode_id=? ORDER BY id DESC LIMIT 1", (ep_id,))
        if not rend or not rend.get("created"):
            return True
        from .storage import latest_uploads, uploads_of
        latest = {u["kind"]: u for u in latest_uploads(uploads_of(self.db, ep_id) or [])}
        times = []
        kinds = ("clean", "dub_subs") if envfile.skip_en_subs() else ("clean", "dub_subs", "en_subs")
        for kind in kinds:
            u = latest.get(kind)
            if not u:
                return False
            times.append(float(u.get("finished") or u.get("created") or 0))
        if not times or min(times) <= 0:
            return False
        return min(times) >= float(rend["created"]) - 2.0

    def clear_render_visit_log(self, ep_id):
        """Drop the previous CHAIN OK so a new editor Render cannot look already finished."""
        run = self.latest_run(ep_id)
        if not run:
            return
        j = self.db.one(
            "SELECT log_path FROM jobs WHERE episode_id=? AND run=? AND step='render'", (ep_id, run))
        path = (j or {}).get("log_path")
        if not path:
            return
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("")

    def _tail_already_finished(self, j):
        """True when check/publish already succeeded, so a leftover render row must not rent again."""
        if (j.get("step") or "") != "render":
            return False
        rows = self.db.q("SELECT step, status FROM jobs WHERE episode_id=? AND run=?",
                         (j["episode_id"], j["run"]))
        by = {x["step"]: x["status"] for x in rows}
        finished_this_run = by.get("check") in DONE or by.get("publish") in DONE
        if not finished_this_run:
            try:
                show, ep, _ = self.episode_context(j["episode_id"])
            except Exception:
                return False
            text = ""
            p = Path(j.get("log_path") or "")
            if p.is_file():
                try:
                    text = p.read_text(encoding="utf-8", errors="replace")[-12000:]
                except Exception:
                    text = ""
            if not cloud.visit_can_close(show, ep, text):
                return False
        return self._masters_written_for_current_render(j["episode_id"])

    def _log_says_step_finished(self, j):
        """True when the worker already logged success, then the website thread died before status=done."""
        step = j.get("step") or ""
        path = j.get("log_path")
        if not path or not Path(path).is_file():
            return False
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")[-12000:]
        except Exception:
            return False
        if step == "lip_gpu":
            return "range files in " in text
        if step == "lip_mesh":
            return "lip mesh on one rented machine" in text or "(lip_mesh, lip_merge)" in text
        if step == "publish":
            return "files queued for the cloud" in text or "files to the cloud" in text
        if step == "facemap":
            return "facemap: done in" in text
        return False

    def _check_already_passed(self, j):
        """True when check can close because the masters are already in R2.

        BOD ep3 sat at 36/41 'on this episode's CPU' after CHAIN OK. Skip-bookends
        check later printed 'no clean master' on an empty /out after the same PUT."""
        if (j.get("step") or "") != "check":
            return False
        jobs = self.db.q("SELECT * FROM jobs WHERE episode_id=? AND run=?",
                         (j["episode_id"], j["run"]))
        try:
            show, ep, _ = self.episode_context(j["episode_id"])
        except Exception:
            return False
        if not cloud.masters_already_up(show, ep, cloud.render_asked_at(self.db, ep)):
            return False
        res = self.final_check_result(jobs)
        if res.get("passed"):
            return True
        return cloud.empty_machine_check_fail("\n".join(res.get("lines") or []))

    def _skip_stale_one_cpu_fails(self, ep_id, run):
        """A later successful tail leaves FAIL on the mksrt_dub sheet row. That must not block done."""
        jobs = self.db.q("SELECT * FROM jobs WHERE episode_id=? AND run=?", (ep_id, run))
        by = {row["step"]: row for row in jobs}
        chk = by.get("check")
        check_done = bool(chk and chk.get("status") in DONE)
        for row in jobs:
            if row.get("status") != "failed":
                continue
            msg = (row.get("message") or "").strip()
            if check_done and self._second_start_fail(row, by):
                self._set(row, status="skipped", progress=1,
                          message="the machine started this episode twice; the finished video uses the first edit list")
                continue
            if not msg.startswith("FAIL "):
                continue
            rest = msg[5:].strip()
            skip = check_done
            named = rest[5:] if rest.startswith("wait_") else rest
            if not skip and named and named != (row.get("step") or ""):
                other = by.get(named)
                skip = bool(other and other.get("status") != "failed")
            if skip:
                self._set(row, status="skipped", progress=1, finished=now(),
                          message="leftover FAIL on the one-CPU sheet row; later steps finished")

    @staticmethod
    def _second_start_fail(row, by):
        """The mapping sheet failed only because the rented machine began the episode again: the same visit had made the
        edit list minutes before (WOBMESP 620, 624, KOTUBLACK 188), and everything after it finished. A sheet that fails
        against old decisions (WOBMESP 316: a day-old match) is a real problem and stays failed."""
        if row.get("step") != "sheet" or "decisions incomplete or inconsistent" not in (row.get("message") or ""):
            return False
        t = lambda n, k="finished": float((by.get(n) or {}).get(k) or 0)
        bad = float(row.get("finished") or 0)
        return bool(bad and (by.get("manifest") or {}).get("status") == "done" and bad - 3 * 3600 < t("decisions") <= t("manifest") < bad
                    and t("check") > t("render") > bad)

    def _step_already_finished(self, j):
        """True when restarting this running row would redo work the next step is waiting on."""
        if self._tail_already_finished(j):
            return True
        if self._check_already_passed(j):
            return True
        if self._log_says_step_finished(j):
            return True
        if (j.get("step") or "") == "lip_gpu":
            ep = self.db.one("SELECT work_dir FROM episodes WHERE id=?", (j["episode_id"],))
            if ep and self._work_has(ep.get("work_dir"), "lips_nets/ranges.json"):
                return True
        if (j.get("step") or "") == "facemap":
            ep = self.db.one("SELECT work_dir FROM episodes WHERE id=?", (j["episode_id"],))
            if ep and self._work_has(ep.get("work_dir"), "broll_library/face_map.json"):
                return True
        if (j.get("step") or "") in ("lip_mesh", "lip_merge"):
            ep = self.db.one("SELECT work_dir FROM episodes WHERE id=?", (j["episode_id"],))
            if ep and (self._work_has(ep.get("work_dir"), "lips_range")
                       or self._work_has(ep.get("work_dir"), "lips_range.json")):
                return True
        return False

    def _close_leftover_render(self, j, release=True):
        """Mark the leftover render done and drop the ghost RunPod ticket from a restart."""
        self._close_finished_orphan(j, release=release)

    def _close_finished_orphan(self, j, release=True):
        """Mark a finished step done so the next waiting step can start (thread died after success)."""
        step = j.get("step") or ""
        if release and step in ("render", "check", "lip_gpu", "facemap"):
            try:
                cloud.release_previous(j.get("log_path"))
            except Exception:
                pass
        if step == "render":
            msg = "render was already finished; leftover row after a restart"
        elif step == "check":
            msg = "final check already passed; leftover row after a restart"
        elif step == "lip_gpu":
            msg = "lip scan already finished; leftover row after a restart"
        elif step == "publish":
            msg = "publish already queued files to the cloud; leftover row after a restart"
        elif step == "facemap":
            msg = "face map already finished; leftover row after a restart"
        elif step == "lip_mesh":
            msg = "lip mesh already finished; leftover row after a restart"
        elif step == "lip_merge":
            msg = "lip merge already finished; leftover row after a restart"
        else:
            msg = "step already finished; leftover row after a restart"
        self._set(j, status="done", progress=1, finished=now(), message=msg)
        if step == "lip_mesh":
            merge = self.db.one(
                "SELECT * FROM jobs WHERE episode_id=? AND run=? AND step='lip_merge'",
                (j["episode_id"], j["run"]))
            if merge and merge.get("status") not in DONE:
                self._set(merge, status="done", progress=1, finished=now(),
                          message="lip merge already finished with the mesh visit")
        watch = ((j.get("params") or {}) or {}).get("cloud_watch") or {}
        for i in watch.get("to_mark") or []:
            if i == j["id"]:
                continue
            sj = self.db.one("SELECT * FROM jobs WHERE id=?", (i,))
            if sj and sj.get("status") not in DONE:
                self._set(sj, status="done", progress=1, finished=now(), message=msg)
        if watch.get("visit_name") == "episode_cpu":
            self._visit("close", j["episode_id"], "done", runpod_ids=watch.get("ids") or None)
        if watch:
            prm = dict(j.get("params") or {})
            prm.pop("cloud_watch", None)
            self.db.update("jobs", j["id"], params=prm)
        if step == "check":
            self._skip_stale_one_cpu_fails(j["episode_id"], j["run"])

    # ---------- control ----------
    def cancel(self, job_id):
        with self.lock:
            self.cancelled.add(job_id)
            p = self.procs.get(job_id)
            if p:
                self._kill(p)
        j = self.db.one("SELECT * FROM jobs WHERE id=?", (job_id,))
        if j and j["status"] in ("waiting", "needs_input", "running", "blocked"):
            self._set(j, status="cancelled", finished=now(), message="cancelled")
            self._release_runpod(j)

    def _visit(self, fn, *args, **kwargs):
        """Write the episode's visit record. A record error is logged; it never stops the pipeline."""
        try:
            return getattr(visit_log, fn)(self.db, *args, **kwargs)
        except Exception as ex:
            print(f"visit record {fn}: {type(ex).__name__}: {ex}"[:300], flush=True)
            return None

    def _release_runpod(self, j, keep=()):
        """Stop the RunPod jobs this row still holds. A cancelled or replaced row is never read again."""
        from . import cloud
        watch = ((j.get("params") or {}) or {}).get("cloud_watch") or {}
        ids = [i for i in (watch.get("ids") or []) if i not in keep]
        if not ids:
            return 0
        kind = watch.get("kind") or cloud.kind_for(j.get("step")) or "cpu"
        for jid in ids:
            try:
                cloud.cancel(jid, kind=kind)
            except Exception:
                pass
        self._visit("close", j["episode_id"], "cancelled", error="RunPod job cancelled by the website",
                        runpod_ids=ids)
        prm = dict(j.get("params") or {})
        prm.pop("cloud_watch", None)
        self.db.update("jobs", j["id"], params=prm)
        j["params"] = prm
        return len(ids)

    def _release_abandoned_runpod(self):
        """Cancelled, failed, and old-run rows keep their RunPod ids. Nobody polls them, so the CPU runs on."""
        last = getattr(self, "_abandoned_scan_at", 0)
        if now() - last < 60:
            return 0
        self._abandoned_scan_at = now()
        live = set()
        for j in self.db.q("SELECT * FROM jobs WHERE status IN ('running','needs_input')"):
            live.update(((j.get("params") or {}) or {}).get("cloud_watch", {}).get("ids") or [])
        since = now() - 6 * 3600
        n = 0
        for j in self.db.q(
                "SELECT * FROM jobs WHERE status IN ('cancelled','failed') "
                "AND COALESCE(finished, started, created) > ? AND params LIKE ?",
                (since, '%"cloud_watch"%')):
            n += self._release_runpod(j, keep=live)
        if n:
            print(f"runpod: cancelled {n} job(s) the website no longer follows", flush=True)
        return n

    def cancel_run(self, ep_id):
        run = self.latest_run(ep_id)
        for j in self.db.q("SELECT id FROM jobs WHERE episode_id=? AND run=? AND status NOT IN ('done','skipped')", (ep_id, run)):
            self.cancel(j["id"])

    def _refresh_params(self, job_ids, ep_id):
        """A retried step runs today's command (a config or plan fix since the run was made applies), same step name."""
        try:
            show, ep, assets = self.episode_context(ep_id)
            ctx, plan = pipeline_steps.plan(show, ep, assets)
        except Exception:
            return
        by_step = {s["step"]: s for s in plan}
        for jid in job_ids:
            j = self.db.one("SELECT * FROM jobs WHERE id=?", (jid,))
            s = by_step.get(j["step"]) if j else None
            if s:
                self.db.update("jobs", jid, needs=s["needs"],
                               params={"cmd": s["cmd"], "fn": s["fn"], "label": s["label"],
                                       "duration": s["duration"], "ai": s.get("ai", False), "ctx": ctx})

    @staticmethod
    def _keep_runtime_params(row, fresh):
        """Today's command, but keep what the runner stored while the step ran.

        Render rewrote every row's params and dropped cloud_watch from the row holding the CPU
        waiting in review, so the site forgot that machine and sent a second one (ROTB FR 8).
        Retry must not use this: a retried row starts without its old RunPod ids."""
        old = (row or {}).get("params") or {}
        if isinstance(old, str):
            try:
                old = json.loads(old)
            except ValueError:
                old = {}
        keep = {k: v for k, v in old.items() if k not in ("cmd", "fn", "label", "duration", "ai", "ctx")}
        return {**fresh, **keep}

    def retry(self, job_id):
        j = self.db.one("SELECT * FROM jobs WHERE id=?", (job_id,))
        if not j:
            return
        # "FAIL sharpness" painted on the visit head must retry sharpness, not Whisper from the top.
        named = re.match(r"^FAIL (\S+)", (j.get("message") or "").strip())
        if named and named.group(1) != j.get("step"):
            step_row = self.db.one(
                "SELECT * FROM jobs WHERE episode_id=? AND run=? AND step=?",
                (j["episode_id"], j["run"], named.group(1)))
            if step_row:
                j = step_row
                job_id = j["id"]
        if j["status"] in ACTIVE:
            # A render sitting IN_PROGRESS is still ACTIVE; retry() used to no-op (KOTU 13/16/127).
            self.cancel(job_id)
            j = self.db.one("SELECT * FROM jobs WHERE id=?", (job_id,))
            if not j:
                return
        if j["status"] in ACTIVE:
            return
        self.cancelled.discard(job_id)
        down = self.db.q("SELECT * FROM jobs WHERE episode_id=? AND run=? AND status IN ('cancelled','blocked')",
                         (j["episode_id"], j["run"]))
        self._refresh_params([job_id] + [d["id"] for d in down], j["episode_id"])
        self._set(j, status="waiting", attempt=(j["attempt"] or 0) + 1, message="retry", progress=0, finished=None)
        # downstream cancelled/failed jobs wait again too
        for d in down:                      # a new attempt: an old waiting loop of that step stops (_stale)
            self._set(d, status="waiting", attempt=(d["attempt"] or 0) + 1, message="")
        if self._room_for(j["episode_id"]):
            self.db.update("episodes", j["episode_id"], status="processing", queued=None, resume=None, updated=now())
            self.wake.set()
        else:
            self._park(j["episode_id"])

    def poke(self):
        self.wake.set()

    @staticmethod
    def missing_work_retry(step, message, attempt=0):
        """True when the step died because config.json / prep.json / an unpack tar was not on this box."""
        if step not in WORK_RETRY_STEPS:
            return False
        cap = 5 if step in ("decisions", "lipsync", "groups") else 2
        if (attempt or 0) >= cap:
            return False
        text = str(message or "")
        return any(m in text for m in WORK_RETRY_MARKERS)

    def _recover_missing_work(self):
        """Failed translate/merged/sharpness from a missing work file: fetch from R2 and run again."""
        from . import spend_gate
        if spend_gate.held():
            return
        rows = self.db.q(
            "SELECT * FROM jobs WHERE (status='failed' AND step IN "
            "('translate','merged','sharpness','mksrt_dub','sentences_src','analyze','lipsync','groups')) "
            "OR (status='needs_input' AND step='decisions')")
        for j in rows:
            if not self.missing_work_retry(j["step"], j.get("message"), j.get("attempt")):
                continue
            try:
                show, ep, _ = self.episode_context(j["episode_id"])
                storage.fetch_work_files(show, ep, force=True)
            except Exception:
                pass
            self.retry(j["id"])

    @staticmethod
    def _reached_late(jobs):
        """True when a run already got to review/render (the work a from-scratch Process again would throw away)."""
        late = {"review", "render", "verify", "bookends", "transitions", "subs_dub", "subs_en", "check"}
        return any(j["step"] in late and j["status"] in DONE | {"failed"} for j in jobs)

    def abandon_scratch_run(self, ep_id):
        """Drop a Process-again run that restarted from the top, and retry the failed step of the previous run.

        Latest run is latest by number; retrying a job on the old run while the new one exists marks it
        superseded. So the new jobs have to go."""
        latest = self.latest_run(ep_id)
        if not latest or latest < 2:
            raise ValueError("this episode has no previous run to go back to")
        latest_jobs = self.db.q("SELECT * FROM jobs WHERE episode_id=? AND run=? ORDER BY ord", (ep_id, latest))
        prev_jobs = self.db.q("SELECT * FROM jobs WHERE episode_id=? AND run=? ORDER BY ord", (ep_id, latest - 1))
        if not prev_jobs:
            raise ValueError("this episode has no previous run to go back to")
        if not self._reached_late(prev_jobs):
            raise ValueError("the previous run never reached review or render")
        if self._reached_late(latest_jobs):
            raise ValueError("the latest run already reached review or render; it is not a from-scratch restart")
        self.cancel_run(ep_id)
        self.db.ex("DELETE FROM jobs WHERE episode_id=? AND run=?", (ep_id, latest))
        failed = next((j for j in prev_jobs if j["status"] == "failed"), None)
        if failed:
            self.retry(failed["id"])
            return {"restored_run": latest - 1, "retried": failed["step"]}
        self._episode_status()
        self.wake.set()
        return {"restored_run": latest - 1, "retried": None}

    def retry_check_without_rerender(self, ep_id):
        """After translate has rewritten config.json, run check only. The videos from the failed tail stay."""
        run = self.latest_run(ep_id)
        if not run:
            raise ValueError("this episode has not been processed")
        jobs = {j["step"]: j for j in self.db.q(
            "SELECT * FROM jobs WHERE episode_id=? AND run=? ORDER BY ord", (ep_id, run))}
        tr, chk = jobs.get("translate"), jobs.get("check")
        if not tr or not chk:
            raise ValueError("this episode has no translate or check step")
        if tr["status"] != "done":
            raise ValueError("translate has not finished yet")
        if any((jobs.get(s) or {}).get("status") == "running" for s in cloud.CHAIN):
            raise ValueError("a render tail is still running")
        for step in ("render", "verify", "bookends", "transitions", "subs_dub", "subs_en", "scene_sheet", "qc"):
            sj = jobs.get(step)
            if sj and sj["status"] not in DONE:
                self._set(sj, status="done", progress=1, finished=now(),
                          message="kept the videos already made; only the translated SRT is checked again")
        self.retry(chk["id"])
        return {"retried": "check"}

    # ---------- link sheet: a few downloads at a time, never a pipeline CPU ----------
    def _resume_link_imports(self):
        """A restart kills the download thread and leaves its row running, which then blocks every later row."""
        try:
            stuck = self.db.q("SELECT id FROM link_imports WHERE status='running'")
        except Exception:
            return
        for row in stuck:
            self.db.update("link_imports", row["id"], status="waiting", started=None, message="resumed after a restart")

    LINK_SLOTS = 3
    _link_lock = threading.Lock()               # the loop and a download that just ended both fill the free slots

    def _tick_link_imports(self):
        """Bring sheet links down on private slots.

        The pipeline's cpu_slots are not touched. LINK_SLOTS downloads run at a time, the shows take turns, the others
        wait, and only then does the episode join the normal processing line. A newer sheet row for the same episode
        replaces an older one that has not started."""
        with self._link_lock:
            try:
                self._free_stuck_link_import()
                for _ in range(self.LINK_SLOTS):
                    row = self._next_link_import()
                    if not row:
                        return
                    self.db.update("link_imports", row["id"], status="running", started=now(), message="bringing the files down")
                    th = threading.Thread(target=self._run_link_import, args=(row["id"],), daemon=True)
                    self._link_import_threads[row["id"]] = th
                    th.start()
            except Exception:
                traceback.print_exc()

    def _next_link_import(self):
        """The row that goes next, or None: no free slot, or nothing to do now.

        One line for everybody left 12 episodes of TRA FR waiting for 5 hours behind 90 of another show (24 Dec 2026):
        the show with the fewest downloads running goes first, then the one whose last download is the longest ago."""
        running = self.db.q("SELECT id, show_id, episode_id FROM link_imports WHERE status='running'")
        if len(running) >= self.LINK_SLOTS:
            return None
        waiting = self.db.q("SELECT * FROM link_imports WHERE status='waiting' ORDER BY id")
        if not waiting:
            return None
        newest = {}
        for row in waiting:
            newest[row["episode_id"]] = row["id"]
        for row in waiting:
            if row["id"] != newest.get(row["episode_id"]):
                self.db.update("link_imports", row["id"], status="failed", finished=now(),
                               message="replaced by a newer sheet row")
        busy = {r["episode_id"] for r in running}               # an episode added again while its files come down
        # `started` of a waiting row is "not before": a file at Google's download limit, tried again later.
        mine = [r for r in waiting if r["id"] == newest.get(r["episode_id"]) and r["episode_id"] not in busy]
        last = {r["show_id"]: r["t"] or 0 for r in self.db.q(
            "SELECT show_id, MAX(started) AS t FROM link_imports WHERE status IN ('running','done','failed') GROUP BY show_id")}
        now_of = {}
        for r in running:
            now_of[r["show_id"]] = now_of.get(r["show_id"], 0) + 1
        fresh = min((r for r in mine if not r.get("started")), default=None,
                    key=lambda r: (now_of.get(r["show_id"], 0), last.get(r["show_id"], 0), r["id"]))
        held = min((r for r in mine if r.get("started") and r["started"] <= now()), key=lambda r: r["started"], default=None)
        # 80 blocked files (BTR DE motion), each due again every hour, used up every turn, and the shows behind them got
        # one download an hour. While new rows wait, one blocked file per DRIVE_QUOTA_TURN_S.
        if held and (not fresh or now() - self.__dict__.get("_quota_turn", 0) >= self.DRIVE_QUOTA_TURN_S):
            self._quota_turn = now()
            return held
        return fresh

    LINK_IMPORT_MAX_S = 45 * 60
    DRIVE_QUOTA_WAIT_S = 60 * 60
    DRIVE_QUOTA_TURN_S = 10 * 60
    DRIVE_QUOTA_GIVE_UP_S = 48 * 3600

    def _free_stuck_link_import(self):
        """A download that died or ran too long must not hold a download slot."""
        for row in self.db.q("SELECT * FROM link_imports WHERE status='running' ORDER BY id"):
            th = self._link_import_threads.get(row["id"])
            started = row.get("started") or 0
            age = now() - started if started else 0
            alive = th is not None and th.is_alive()
            if alive and age < self.LINK_IMPORT_MAX_S:
                continue
            self._link_import_threads.pop(row["id"], None)
            if age >= self.LINK_IMPORT_MAX_S:
                self.db.update("link_imports", row["id"], status="failed", finished=now(),
                               message="download slot timed out")
            else:
                self.db.update("link_imports", row["id"], status="waiting", started=None,
                               message="download stopped; waiting for the download slot")

    def _run_link_import(self, iid):
        from . import linksheet
        from .cleanup import attach
        row = self.db.one("SELECT * FROM link_imports WHERE id=?", (iid,))
        if not row:
            return
        try:
            ep = self.db.one("SELECT * FROM episodes WHERE id=?", (row["episode_id"],))
            show = self.db.one("SELECT * FROM shows WHERE id=?", (row["show_id"],))
            geo = clean_why = src_name = None
            if row.get("clean_url"):
                self.db.update("link_imports", iid, message="downloading the cleaned data")
                try:
                    geo = attach.read(linksheet.fetch(row["clean_url"], Path(ep["work_dir"]) / "input" / "clean_dl", "clean_data"))
                except linksheet.DriveQuota:
                    raise
                except Exception as ex:                      # the episode still runs, with the normal render
                    clean_why = str(ex)
            for kind, url in (("src_video", row["src_url"]), ("dub_audio", row["audio_url"]),
                              ("dub_script", row["script_url"])):
                self.db.update("link_imports", iid, message=f"downloading the {kind.replace('_', ' ')}")
                path = linksheet.fetch(url, Path(ep["work_dir"]) / "input" / kind, kind)
                time.sleep(1.5)
                info, problems = scan.check_asset(kind, str(path))
                if problems:
                    raise RuntimeError("; ".join(problems))
                if kind == "src_video":
                    src_name = path.name
                    bad = attach.problems(geo, (info or {}).get("probe"), path) if geo else []
                    if bad:
                        geo, clean_why = None, bad[0]
                key = None
                if storage.configured():
                    key = storage.input_key(show, ep, kind, path.name)
                    storage.put_big_file(path, key)
                self.db.ex("DELETE FROM assets WHERE episode_id=? AND kind=? AND role='input'", (ep["id"], kind))
                self.db.insert("assets", episode_id=ep["id"], kind=kind, path=str(path), role="input",
                               size=path.stat().st_size, r2_key=key, origin="r2" if key else "local",
                               uploaded=now(), fingerprint=(info or {}).get("fingerprint"),
                               mtime=(info or {}).get("mtime"), probe=(info or {}).get("probe"), created=now())
                # Copier done: video/audio live in R2. Drop the local master so the website disk stays empty.
                if key and kind in storage.MEDIA_KINDS:
                    path.unlink(missing_ok=True)
            done = "files are in; the episode joined the processing line"
            if geo:
                attach.save(show, ep, geo, src_name)
                done += "; cleaned data saved, the cleaned-video render will be used"
            else:
                attach.drop(show, ep)                        # data of an earlier video of this episode
                if clean_why:
                    done += f"; normal render, the cleaned data was not used: {clean_why}"
            self.submit(ep["id"])
            self.db.update("link_imports", iid, status="done", finished=now(), message=done[:300])
        except linksheet.DriveQuota as ex:
            # The next rows go on; this one comes back by itself. Failing it made the sheet look wrong.
            if now() - (row.get("created") or now()) > self.DRIVE_QUOTA_GIVE_UP_S:
                self.db.update("link_imports", iid, status="failed", finished=now(),
                               message=f"{ex}. Still blocked after 2 days: make a copy of the file in Drive and use its link")
            else:
                self.db.update("link_imports", iid, status="waiting", started=now() + self.DRIVE_QUOTA_WAIT_S,
                               message=f"{ex}. The link is fine; trying again every hour")
        except Exception as ex:
            self.db.update("link_imports", iid, status="failed", finished=now(), message=str(ex)[:300])
        finally:
            self._link_import_threads.pop(iid, None)
        # A tick takes 30-90 s on a busy site and a download 20 s: the next one starts now, not at the next tick.
        if getattr(self, "_leading", False) and not self.stop.is_set():
            self._tick_link_imports()
        self.wake.set()

    # ---------- loop ----------
    STALL_LOG_S = 120

    LEAD_STUCK_S = 45

    def _free_stuck_lead(self):
        """The lock question to the database has no time limit of its own. When no answer comes, cut that connection:
        the loop then takes the lock again. (29 Dec 2026: the scheduler stood still for 57 minutes between two
        passes, and the log said nothing.) -> True when it was cut."""
        at, conn = getattr(self, "_lead_asked", None), getattr(self, "_lead_conn", None)
        if not at or conn is None or now() - at < self.LEAD_STUCK_S:
            return False
        print(f"scheduler: the lock check has no answer for {now() - at:.0f} s; connecting again", flush=True)
        s = socket.socket(fileno=os.dup(conn.fileno()))
        try:
            s.shutdown(socket.SHUT_RDWR)
        finally:
            s.close()
        return True

    def _stall_loop(self):
        """When one tick takes over 2 minutes, write to the log where it waits and what the database is doing.
        (28 Dec 2026: nothing was sent for 40 minutes and the log said nothing.)"""
        told = 0
        while not self.stop.wait(15):
            try:
                self._free_stuck_lead()
            except Exception as ex:
                print(f"scheduler: could not cut the lock connection: {ex}", flush=True)
            at, th = getattr(self, "_tick_at", None), getattr(self, "_loop_thread", None)
            if not at or not th or now() - at < self.STALL_LOG_S or now() - told < self.STALL_LOG_S:
                continue
            told = now()
            try:
                frame = sys._current_frames().get(th.ident)
                where = [f"{Path(f.filename).name}:{f.lineno} {f.name}" for f in traceback.extract_stack(frame)
                         if "dubstudio" in f.filename][-6:] if frame else ["?"]
                print(f"scheduler: this pass runs since {now() - at:.0f} s, now at " + " > ".join(where), flush=True)
                if getattr(self.db, "url", None):
                    for r in self.db.q("SELECT EXTRACT(EPOCH FROM now()-query_start) AS s, wait_event_type AS w, query "
                                       "FROM pg_stat_activity WHERE state='active' AND pid<>pg_backend_pid() "
                                       "AND datname=current_database() ORDER BY query_start LIMIT 5"):
                        print(f"scheduler: database {float(r['s'] or 0):.1f} s {r['w'] or 'cpu'}: "
                              + " ".join(str(r["query"]).split())[:220], flush=True)
            except Exception as ex:
                print(f"scheduler: stall log failed: {ex}", flush=True)

    def _loop(self):
        self._loop_thread = threading.current_thread()
        threading.Thread(target=self._stall_loop, daemon=True, name="stall-log").start()
        while not self.stop.is_set():
            self._tick_at = None
            if not self._is_leader():
                self._leading = False
                self.stop.wait(3)
                continue
            self._tick_at = now()
            if not self._leading:
                try:
                    self._on_lead()
                except Exception:
                    traceback.print_exc()
                self._leading = True
            try:
                self._tick()
            except Exception:
                traceback.print_exc()
            self._tick_at = None
            self.wake.wait(0.5); self.wake.clear()

    def _maybe_daily_cleanup(self):
        """Once a day, in a side thread so packing a job is not blocked: leftover tars, segs, and
        local copies of finished episodes that are already in R2. If the disk is already tight,
        do it now so the next queued episode can fetch."""
        if self._cleanup_busy:
            return
        tight = False
        free = 0
        try:
            free = shutil.disk_usage(cfg.library).free
            tight = free < storage.TIGHT_FREE
        except OSError:
            pass
        # Under 5 GB: 1 minute between walks. Otherwise 15 minutes even if still tight.
        cooldown = 60 if free and free < 5 * 10**9 else 15 * 60
        if time.time() - self._cleanup_at < cooldown:
            return
        if not tight and not storage.cleanup_due(cfg.library):
            return
        self._cleanup_busy = True
        self._cleanup_at = time.time()

        def run():
            try:
                busy = [r["episode_id"] for r in self.db.q(
                    "SELECT DISTINCT episode_id FROM jobs WHERE status='running'")]
                # Under 5 GB, only folders of jobs that are actually running. Keeping every
                # processing/queued folder is how Render hit ENOSPC and the next steps lost their files.
                try:
                    room = shutil.disk_usage(cfg.library).free
                except OSError:
                    room = 0
                if room >= 5 * 10**9:
                    busy += [r["id"] for r in self.db.q("SELECT id FROM episodes WHERE status='processing'")]
                out = storage.maybe_daily_cleanup(self.db, cfg.library, keep_episode_ids=busy, force=tight)
                parked = storage.free_parked_media(self.db, keep_episode_ids=busy)
                freed = (out or {}).get("freed") or 0
                n = (out or {}).get("episodes") or 0
                if parked:
                    freed += parked.get("freed") or 0
                    n += parked.get("episodes") or 0
                if freed or n:
                    print(f"disk cleanup: {freed / 1e9:.2f} GB, {n} parked episodes")
            except Exception:
                traceback.print_exc()
            finally:
                self._cleanup_busy = False

        self._cleanup_thread = threading.Thread(target=run, daemon=True, name="disk-cleanup")
        self._cleanup_thread.start()

    def _is_one_cpu_pack_row(self, j):
        msg = (j.get("message") or "").lower()
        return "sending episode_cpu" in msg or "packing this episode" in msg

    def _reap_dead_one_cpu_packs(self):
        """A deploy leaves 'sending episode_cpu' running with no thread and no RunPod id.

        Kick used to start more packs on top of those ghosts, so 35 tars sat on the website
        while 51 CPUs were idle and the queue never moved."""
        n = 0
        for j in self.db.q("SELECT * FROM jobs WHERE status='running'"):
            if not self._is_one_cpu_pack_row(j):
                continue
            if not self._worker_thread_dead(j):
                continue
            self._set(j, status="waiting", progress=0,
                      message="pack thread gone; sending again")
            n += 1
        return n

    def _reap_excess_one_cpu_packs(self):
        """Keep only pack_limit tars on this disk. 50+ at once never POST to RunPod."""
        limit = max(1, cloud.pack_limit("cpu"))
        rows = []
        for j in self.db.q("SELECT * FROM jobs WHERE status='running'"):
            if not self._is_one_cpu_pack_row(j):
                continue
            if ((j.get("params") or {}) or {}).get("cloud_watch", {}).get("ids"):
                continue
            rows.append(j)
        by_ep = {}
        for j in sorted(rows, key=lambda r: (r.get("started") or 0, r.get("id") or 0)):
            by_ep.setdefault(j["episode_id"], j)
        extra = list(by_ep.values())
        if len(extra) <= limit:
            return 0
        packing = getattr(self, "_one_cpu_packing", None)
        n = 0
        for j in extra[limit:]:
            self._set(j, status="waiting", progress=0,
                      message="too many packs on this disk; sending again")
            if packing:
                packing.discard(j["episode_id"])
            n += 1
        return n

    def _cpu_holders(self):
        """Episodes that hold one of the CPUs: a live visit record (packing, on a CPU, waiting for the
        face map or a person), plus visits from before the record existed, found from their rows."""
        held = set(self._visit("holding_cpu") or ())
        rows = self.db.q("SELECT * FROM jobs WHERE status IN ('running','needs_input')")
        held |= {j.get("episode_id") for j in rows if cloud.job_on_a_machine(j)}
        return held

    def _one_cpu_packs_in_flight(self):
        """Tars still being built. A send with no RunPod id after 3 minutes is stuck, not a slot."""
        packing = getattr(self, "_one_cpu_packing", None) or set()
        ids = set(packing)
        for j in self.db.q("SELECT * FROM jobs WHERE status='running'"):
            if j.get("episode_id") in ids:
                continue
            if not self._is_one_cpu_pack_row(j):
                continue
            if cloud._watch_ids(j):
                continue
            started = j.get("started") or 0
            if started and now() - started > 180:
                continue
            ids.add(j["episode_id"])
        return ids

    def _requeue_sentences_pack_fails(self):
        """Face map died because config names a sentences SRT that is not a face-map input."""
        for j in self.db.q("SELECT * FROM jobs WHERE status='failed' AND step='facemap'"):
            msg = j.get("message") or ""
            if "the file is gone" not in msg or ".srt" not in msg:
                continue
            if (j.get("attempt") or 0) >= 3:
                continue
            self._set(j, status="waiting", progress=0, finished=None,
                      message="sentences file is not a face-map input; sending again")

    def _kick_one_cpu(self):
        """Send an opted-in episode to one CPU before the rest of the tick, so a full queue cannot leave it waiting."""
        from . import episode_cpu
        self._requeue_sentences_pack_fails()
        self._reap_dead_one_cpu_packs()
        self._reap_excess_one_cpu_packs()
        if episode_cpu.one_cpu_on():
            ids = [r["id"] for r in self.db.q(
                "SELECT id FROM episodes WHERE status='processing' "
                "ORDER BY CASE WHEN queued IS NULL THEN 1 ELSE 0 END, queued, number, id")]
        else:
            ids = list(episode_cpu.episode_ids())
        packing = getattr(self, "_one_cpu_packing", None)
        if packing is None:
            self._one_cpu_packing = packing = set()
        building = self._one_cpu_packs_in_flight()
        room = cloud.assign_room(
            len(self._cpu_holders() | building),
            len(building),
            cloud.machine_target("cpu"),
            cloud.packs_at_once("cpu"))
        sent = 0
        for eid in ids:
            if sent >= room and not self._passes_full_pool(eid):
                break                        # front episodes sort first, so nobody behind this one passes either
            if not episode_cpu.wants(eid):
                continue
            if eid in packing:
                continue
            if self._one_cpu_watch(eid)[1]:
                continue
            ep = self.db.one("SELECT status FROM episodes WHERE id=?", (eid,))
            if not ep or ep["status"] != "processing":
                continue
            run = self.latest_run(eid)
            jobs = self.db.q(
                "SELECT * FROM jobs WHERE episode_id=? AND run=? ORDER BY ord, id", (eid, run)) if run else []
            by = {row["step"]: row for row in jobs}
            self._skip_en_subs_job(by)
            self._skip_bookends_job(by)
            jobs = self.db.q(
                "SELECT * FROM jobs WHERE episode_id=? AND run=? ORDER BY ord, id", (eid, run)) if run else []
            if any(row["status"] == "running" for row in jobs):
                continue
            if self._pack_failed(jobs):
                continue
            # A released CPU is not sent again while a person still has to act; it would only wait again.
            if self._person_gate_open(jobs):
                continue
            if any(((row.get("params") or {}) or {}).get("cloud_watch", {}).get("ids")
                   for row in jobs if row["status"] in ("running", "needs_input")):
                continue
            by = {row["step"]: row for row in jobs}
            ingest = by.get("ingest")
            if ingest and ingest["status"] not in DONE:
                continue
            head = next((row for row in jobs if row["status"] == "waiting"
                         and row["step"] not in ("fetch", "ingest", "notes", "publish", "cleanup",
                                                 "story_beat", "decisions", "review", "facemap")), None)
            if not head:
                continue
            try:
                named, covered, order = episode_cpu.commands(self, head)
            except Exception as ex:
                self._set(head, message=f"one CPU not started: {ex}"[:200])
                print(f"one CPU: episode {eid} not started: {ex}", flush=True)
                continue
            # before_render / clean_master are in covered[0] when packing from render
            # with an auto sheet or a clean master already in R2. Those are not job
            # rows. Start from the waiting render row even if it is not in covered.
            if not named:
                continue
            if head["step"] not in covered and head["step"] != "render":
                continue
            self._pack_one_cpu(head, named, covered, order)
            sent += 1

    def _deps_through_skipped(self, j):
        """A skipped step still waits for what it needed. Bookends is skipped at run creation,
        and trans_plan (needs bookends) used to start before render had written anything."""
        if not j.get("needs"):
            return []
        rows = {r["step"]: r for r in self.db.q(
            "SELECT step, status, needs FROM jobs WHERE episode_id=? AND run=?", (j["episode_id"], j["run"]))}
        out, seen, todo = [], set(), list(j["needs"])
        while todo:
            name = todo.pop(0)
            if name in seen or name not in rows:
                continue
            seen.add(name)
            row = rows[name]
            if row["status"] == "skipped" and row.get("needs"):
                todo.extend(row["needs"])
                continue
            out.append(row)
        return out

    @staticmethod
    def _pack_failed(jobs):
        """This run's tar could not be built. Packing the next step would hit the same error; wait for Retry."""
        return any(row.get("status") == "failed"
                   and (row.get("message") or "").startswith("could not send to a CPU")
                   for row in jobs or [])

    def _pack_one_cpu(self, head, named, covered, order):
        """Build and post this episode's tar on its own thread. A pack error fails this episode only."""
        eid = head["episode_id"]
        print(f"one CPU: sending episode {eid} ({len(named)} steps)", flush=True)
        if getattr(self, "_one_cpu_packing", None) is None:
            self._one_cpu_packing = set()
        self._one_cpu_packing.add(eid)
        self._visit("open_visit", eid, head.get("run"), head["id"], covered)

        def go():
            try:
                self._start_episode_cpu(head, named, covered, order)
            except Exception as ex:
                print(f"one CPU: episode {eid} could not be sent: {ex}", flush=True)
                self._visit("close", eid, "failed", error=f"could not send to a CPU: {ex}")
                fresh = self.db.one("SELECT * FROM jobs WHERE id=?", (head["id"],))
                if fresh and fresh["status"] in ("running", "waiting"):
                    self._set(fresh, status="failed", finished=now(),
                              message=f"could not send to a CPU: {ex}"[:400])
                lost = self._lost_input(str(ex))
                if lost:
                    self._restart_from_scratch(eid, f"{lost} was not in storage")
            finally:
                self._one_cpu_packing.discard(eid)
        th = threading.Thread(target=go, daemon=True, name=f"one-cpu-{eid}")
        # The tick's watchdog only knows threads stored here. This pack sits on
        # "sending" for minutes with no RunPod id yet; an untracked thread was
        # reset every 30s and the episode packed again from the top.
        with self.lock:
            self._job_threads[head["id"]] = th
        th.start()

    def _claim_cpu_episodes(self):
        """A CPU visit stored as queued never gets closed, so a finished job stays running.

        Put it back to processing. The watcher can then mark the episode done."""
        from . import cloud
        jobs = self.db.q("SELECT j.* FROM jobs j JOIN episodes e ON e.id=j.episode_id "
                         "WHERE j.status='running' AND e.status='queued'")
        for eid in sorted({j["episode_id"] for j in jobs if cloud.job_on_a_machine(j)}):
            self.db.update("episodes", eid, status="processing", queued=None, resume=1, updated=now())

    def _tick(self):
        # Finished episodes must drop to done and free a slot before we pack or admit anyone else.
        # Waiting until the farm loop ended left BOD ep3 at 100% jobs / still Working, so the next
        # episode never got a CPU. A visit parked as queued is claimed first, or this scan never sees it.
        self._claim_cpu_episodes()
        self._episode_status()
        self._kick_one_cpu()
        self._maybe_daily_cleanup()
        self._tick_link_imports()
        self._hold_openrouter_hour()
        self._recover_missing_work()
        self._release_person_gates()
        self._relabel_cpu_failures()
        self._close_renders_already_in_cloud()
        self._release_abandoned_runpod()
        self._enforce_cap()
        # Lip waiters past LIP_MAX hold Working with no box. Park the extra ones so
        # the line can use idle CPUs for sheet/match. They resume when a lip slot frees.
        self._yield_lip_waiters()
        self._rearm_ghost_waits()
        # Admit from the website line BEFORE send so idle RunPod boxes get /run this tick.
        # Send-then-admit left Whisper queued while health showed 15 idle and 0 IN_QUEUE.
        self.start_next()
        # Admit first, then pack. Kick used to run before start_next, so a full
        # idle pool never saw the episodes that had just left the queue.
        self._kick_one_cpu()
        queued = {r["id"] for r in self.db.q("SELECT id FROM episodes WHERE status='queued'")}
        # Skip Review leftovers. Failed/needs_input still have real work this tick.
        processing = [r["id"] for r in self.db.q(
            "SELECT id FROM episodes WHERE status IN ('processing','failed','needs_input')")]
        if processing:
            ph = ",".join("?" * len(processing))
            jobs = self.db.q(
                f"SELECT * FROM jobs WHERE status IN ('waiting','running','needs_input','blocked') "
                f"AND episode_id IN ({ph}) ORDER BY episode_id, run, ord", processing)
        else:
            jobs = []
        reaped = self._reap_empty_farm_ghosts(jobs) if jobs else set()
        if processing:
            jobs = self.db.q(
                f"SELECT * FROM jobs WHERE status IN ('waiting','running','needs_input','blocked') "
                f"AND episode_id IN ({ph}) ORDER BY episode_id, run, ord", processing)
        else:
            jobs = []
        if jobs:
            self._reap_cloud_jobs(jobs)
        self._reap_queued_cpu_watches()
        if processing:
            jobs = self.db.q(
                f"SELECT * FROM jobs WHERE status IN ('waiting','running','needs_input','blocked') "
                f"AND episode_id IN ({ph}) ORDER BY episode_id, run, ord", processing)
        else:
            jobs = []
        self._keep_awake(any(j["status"] == "running" for j in jobs))     # not for steps parked behind the review
        if not jobs:
            self._yield_unsent_visits()
            self._episode_status()
            return
        busy = {"cpu": 0, "gpu": 0}
        packing = cloud.packing_now(jobs)
        for j in jobs:
            if j["status"] != "running":
                continue
            msg = j.get("message") or ""
            # P8: a job already on RunPod must not fill cpu_slots. Those slots are for new sends
            # when the queue is waiting and boxes are idle. Same for GPU (face map waiting
            # with idle CUDA workers used to consume the only gpu_slot).
            if cloud.waiting_on_rented_cpu(msg):
                continue
            busy[j["resource"]] = busy.get(j["resource"], 0) + 1
        slots = {"cpu": cfg.cpu_slots, "gpu": cloud.gpu_send_cap(cfg.gpu_slots)}
        chain_busy = {o["episode_id"] for o in jobs if o["status"] == "running" and o["step"] in cloud.CHAIN}
        cloud_busy = {o["episode_id"] for o in jobs if o["status"] == "running" and cloud.holds_cpu_machine(o["step"])}
        cloud_load = sum(cloud.cpu_send_weight(o["step"], o.get("message")) for o in jobs
                         if o["status"] == "running" and cloud.holds_cpu_machine(o["step"])
                         and cloud.counts_against_cpu_slots(o["step"]))
        lip_running = sum(1 for o in jobs if o["status"] == "running" and o["step"] == "lip_gpu")
        render_n, other_n = cloud.cpu_boxes_in_use(jobs)
        render_hungry = cloud.render_occupying(jobs)
        # Face map is per episode: work tar + video + broll_library live under that episode's folder.
        # The GPU worker wipes /work /out /files before each job, so a reused machine cannot see the last ep.
        # gpu_slots (not show) is the cap — several IMTS face maps may run at once.
        for j in jobs:
            try:
                if j["status"] == "running" and self._worker_thread_dead(j):
                    # Only retry when the thread is actually gone. Packing a match visit can sit on
                    # "starting" for minutes; treating that as death started 12 new tars on top of the old ones.
                    if self._step_already_finished(j):
                        self._close_finished_orphan(j)
                        continue
                    self._set(j, status="waiting", progress=0, message="the worker thread died; trying again")
                    continue
                if j["status"] in ("running", "needs_input"):
                    continue
                latest = self.latest_run(j["episode_id"])
                if j["run"] != latest:
                    self._set(j, status="cancelled", message="superseded by a newer run")
                    self._release_runpod(j)
                    continue
                deps = self._deps_through_skipped(j)
                if any(d["status"] in ("failed", "cancelled", "blocked") for d in deps):
                    if j["status"] != "blocked":
                        self._set(j, status="blocked", message="waiting for a failed step")
                    continue
                if j["status"] == "blocked":
                    # The step it was waiting on has finished. Start it; nobody has to press Retry.
                    self._set(j, status="waiting", message="")
                if any(d["status"] not in DONE for d in deps):
                    continue
                # Queued episodes already have their jobs armed. Starting one here would ignore the cap.
                # Check this before R2 fetch: 344 queued sheet rows used to pull work files every tick
                # and never reach start_next, so the 40-CPU line stayed parked.
                if j["episode_id"] in queued:
                    continue
                # Previous job "done" is not enough: the files it wrote must be on this box (or in R2).
                if not self._work_ready_to_start(j):
                    continue
                from . import spend_gate as _sg
                if _sg.held():
                    continue
                if j["id"] in reaped:
                    continue
                if self._one_cpu_hold(j):
                    continue
                # Captions only need the source video, so they would start during matching. On the cut visit
                # they ride with the sheet instead, one machine, after the decisions.
                if j["step"] == "captions" and cloud.stretch("cut"):
                    continue
                if cloud.stretch("match") and j["step"] in cloud.SCRIPT_CHAIN:
                    rows = self._jobs_by_step(j)
                    first = visit_head(cloud.SCRIPT_CHAIN, rows)
                    if first and j["step"] != first:
                        continue
                    if first == "translate" and self._translate_needs_dynsrt(rows.get("translate") or j):
                        # Dynamic SRT is made on the render tail. Do not start a match visit for it.
                        if (rows.get("render") or {}).get("status") not in DONE:
                            continue
                    has_work, beat_ok = self._match_visit_has_work(j)
                    if not has_work:
                        if self._match_already_finished(j):
                            self._set(j, status="done", progress=1, finished=now(),
                                      message="matching already finished; leftover retry had no steps")
                        elif not beat_ok:
                            # Person gate. Starting this visit bounces in <1s and ate PACK_AT_ONCE,
                            # so scene/render/Whisper never left the website while CPUs sat idle.
                            self._park_story_beat_gate(j)
                        continue
                if cloud.stretch("scene") and j["step"] in cloud.SCENE_CHAIN:
                    rows = self._jobs_by_step(j)
                    first = visit_head(cloud.SCENE_CHAIN, rows)
                    if first and j["step"] != first:
                        continue
                if cloud.chain_wanted() and j["step"] in ("dynsrt", "scene_sheet", "qc", "check"):
                    # First pass rides in render_tail. A Retry of QC/check after render is already
                    # done must still rent a box — otherwise the episode sits "waiting" with idle CPUs.
                    by = self._jobs_by_step(j)
                    if (by.get("render") or {}).get("status") not in DONE:
                        continue
                # The render, the transitions and the subtitle burns are one visit. Starting a second
                # one while the first is still packing its files deletes the upload out from under it.
                if cloud.chain_wanted() and j["step"] in cloud.CHAIN:
                    if j["episode_id"] in chain_busy:
                        continue
                    chain_busy.add(j["episode_id"])
                # One rented CPU send per episode. Fill up to cpu_slots of real boxes (lip = 8 each).
                if cloud.holds_cpu_machine(j["step"]):
                    if j["episode_id"] in cloud_busy:
                        continue
                    # 8-piece lip is fast per ep, but N lips × 8 jobs starve render on the same CPU pool.
                    if j["step"] == "lip_gpu" and lip_running >= cloud.lip_episode_budget(slots.get("cpu")):
                        continue
                    box_w = cloud.cpu_job_weight(j["step"])
                    if not cloud.allow_cpu_send(j["step"], render_n, other_n, render_hungry, box_w):
                        continue
                    weight = cloud.cpu_send_weight(j["step"], j.get("message"))
                    if cloud.counts_against_cpu_slots(j["step"]) and cloud_load + weight > (slots.get("cpu") or 0):
                        continue
                    pk = cloud.pack_kind(j["step"])
                    if pk and packing.get(pk, 0) >= cloud.pack_limit(pk):
                        continue
                    # 181 IN_QUEUE + idle boxes: more sends will not get a worker. wait() resubmits stuck tickets.
                    if cloud.factory_queue_full(cloud.kind_for(j["step"])):
                        continue
                else:
                    pk = cloud.pack_kind(j["step"])
                    if pk and packing.get(pk, 0) >= cloud.pack_limit(pk):
                        continue
                website = j["step"] in cloud.WEBSITE_ONLY
                res = j["resource"]
                # Old runs stored publish/cleanup as resource=cpu. They must not wait for a rented slot.
                if not website and res in slots and busy.get(res, 0) >= slots[res]:
                    continue
                if not website and res in slots:
                    busy[res] = busy.get(res, 0) + 1
                if cloud.holds_cpu_machine(j["step"]):
                    cloud_busy.add(j["episode_id"])
                    cloud_load += cloud.cpu_send_weight(j["step"], j.get("message"))
                    if cloud.kind_for(j["step"]) == "cpu_render" or j["step"] == "render":
                        render_n += box_w
                        render_hungry = True
                    else:
                        other_n += box_w
                    if j["step"] == "lip_gpu":
                        lip_running += 1
                pk = cloud.pack_kind(j["step"])
                if pk:
                    packing[pk] = packing.get(pk, 0) + 1
                self.cancelled.discard(j["id"])
                self._set(j, status="running", started=now(), progress=0, message="starting")
                th = threading.Thread(target=self._run_job, args=(j["id"],), daemon=True, name=f"job-{j['id']}")
                with self.lock:
                    self._job_threads[j["id"]] = th
                th.start()
            except Exception:
                # One episode's error must not stop the scheduler for every other episode.
                print(f"tick: job {j.get('id')} of episode {j.get('episode_id')} failed: {traceback.format_exc()[-600:]}", flush=True)
                continue
        # Park empty farm chips. Already admitted at the start of this tick.
        self._yield_unsent_visits()
        self._episode_status()

    @staticmethod
    def _status_from(js):
        """The episode's status from its jobs ({step, status}); None without jobs."""
        st = [x["status"] for x in js]
        if not st:
            return None
        if all(s in DONE for s in st):
            return "done"
        if "running" in st:
            # A retried render is on a machine even if an old transitions row is still failed.
            return "processing"
        if "needs_input" in st:
            waiting = [x["step"] for x in js if x["status"] == "needs_input"]
            return "review" if waiting == ["review"] else "needs_input"
        if "waiting" in st:
            # Retry armed the step; a later failed row must not keep the episode Failed.
            return "processing"
        if "failed" in st:
            return "failed"
        if all(s in DONE | {"cancelled", "blocked"} for s in st):
            return "cancelled"
        return "processing"

    def _episode_status(self):
        """Runs several times per tick. It used to load every job of every review / failed / cancelled episode, one
        episode at a time; with 0.1 CPU on the database that kept it at 100% and nothing was sent for 40 minutes
        (28 Dec 2026). Now one light query says which episodes may have changed, and only those are read."""
        open_ = "('processing','needs_input','review','failed','cancelled')"
        by_ep, freed = {}, None
        for r in self.db.q(
                f"SELECT j.episode_id, j.status, COUNT(*) AS n, MIN(j.step) AS step FROM jobs j "
                f"JOIN (SELECT episode_id, MAX(run) AS r FROM jobs WHERE episode_id IN "
                f"(SELECT id FROM episodes WHERE status IN {open_}) GROUP BY episode_id) m "
                f"ON j.episode_id=m.episode_id AND j.run=m.r GROUP BY j.episode_id, j.status"):
            step = r["step"] if r["n"] == 1 else None
            by_ep.setdefault(r["episode_id"], []).append({"step": step, "status": r["status"]})
        for e in self.db.q(f"SELECT id, status FROM episodes WHERE status IN {open_}"):
            rows = by_ep.get(e["id"]) or []
            failed = any(x["status"] == "failed" for x in rows)
            if not failed and self._status_from(rows) in (None, e["status"]):
                continue
            run = self.latest_run(e["id"])
            if failed:
                self._skip_stale_one_cpu_fails(e["id"], run)
            js = self.db.q("SELECT step, status FROM jobs WHERE episode_id=? AND run=?", (e["id"], run))
            new = self._status_from(js)
            if new is None:
                continue
            if new != e["status"]:
                self.db.update("episodes", e["id"], status=new, updated=now())
                bus.publish("episode_status", e["id"], status=new)
                if new == "done":
                    self._cloud_upload(e["id"])
                if new in ("done", "review", "needs_input"):
                    try:
                        ep = self.db.one("SELECT * FROM episodes WHERE id=?", (e["id"],))
                        storage.clean_scratch(self.db, ep, keep_work=True, log=lambda m: None)
                    except Exception:
                        pass
                if new in ("done", "failed", "cancelled", "review", "needs_input"):
                    freed = e["id"]
        # Once per pass, not once per episode: a fresh start clears old files first, and after a stall 20 of them in a
        # row held the scheduler for many minutes before any job was sent.
        if freed:
            try:
                self.start_next()          # these episodes have let the machine go: the next in the line starts
            except Exception as ex:
                print(f"start_next after episode {freed}: {ex}", flush=True)

    def _cloud_upload(self, eid):
        """A finished episode's deliverables go up to R2 by themselves (switch off with R2_AUTO_UPLOAD=false)."""
        try:
            if not (storage.configured() and storage.settings()["auto_upload"]):
                return
            ep = self.db.one("SELECT * FROM episodes WHERE id=?", (eid,))
            show = self.db.one("SELECT * FROM shows WHERE id=?", (ep["show_id"],))
            files = deliver.deliverables(show, ep, None)
            storage.queue_uploads(self.db, show, ep, files, user_id=show.get("owner_id"))
        except Exception as ex:
            print("R2 upload:", str(ex)[:200])

    # ---------- one job ----------
    def _src_video_silent(self, ep_id):
        a = self.db.one("SELECT probe FROM assets WHERE episode_id=? AND kind='src_video' AND role='input'",
                        (ep_id,))
        pr = (a or {}).get("probe") if isinstance((a or {}).get("probe"), dict) else {}
        return bool(pr.get("video") and not pr.get("audio"))

    def _user_fail_message(self, j, raw):
        if self._src_video_silent(j.get("episode_id")) or any(
                p in (raw or "") for p in ("sents[-1]", "0 sentences", "no audio stream", "cannot make an SRT")):
            from .scan import SRC_NO_AUDIO
            return SRC_NO_AUDIO
        return raw

    def _set(self, j, **vals):
        self.db.update("jobs", j["id"], **vals)
        if "status" in vals:
            from .busy import invalidate
            invalidate()
        bus.publish("job", j["episode_id"], j["id"], store=False, step=j["step"],
                    **{k: v for k, v in vals.items() if k in ("status", "progress", "message", "item", "eta")})

    # the steps that wait for a person are not timed (their time is the editor's, not the machine's)
    UNTIMED = {"review_gate"}
    # run_report.py's names for the app's steps (the owner's time + cost table, same as run_episode.sh)
    REPORT_NAME = {"mksrt_dub": "srt_dub", "mksrt_src": "srt_src", "lip_gpu": "lip_nets", "lip_mesh": "lip_mesh",
                   "lip_merge": "lip_merge", "decisions": "ai_match"}

    @staticmethod
    def _spend():
        """What Claude has cost so far ($), from whichever provider is in use, or 'NA' (not set up / not reachable).
        The difference before and after a step is that step's cost in the run-times table."""
        from . import ai
        if not ai.available():
            return "NA"
        try:
            spend = ai.key_info().get("spend")
            return str(spend) if spend is not None else "NA"
        except Exception:
            return "NA"

    @staticmethod
    def ai_gate():
        """Before a step that needs the AI (library, face map, scene edit): the gateway must answer and budget must be
        left. Never skip the step: it stops here with a message for the owner (docs/06)."""
        from . import ai
        if not ai.available():
            raise RuntimeError("Claude is not set up (Settings → AI): this step needs it")
        where = "OpenRouter" if ai.provider() == "openrouter" else "the AI gateway"
        try:
            i = ai.key_info()
        except Exception as ex:
            extra = " — turn the VPN on, then Retry this step" if ai.provider() != "openrouter" else " — check the internet, then Retry"
            raise RuntimeError(f"{where} is not reachable ({str(ex)[:80]}){extra}")
        left = i.get("credits_left")
        if left is not None:
            if float(left) <= 0:
                used, tot = i.get("credits_used"), i.get("credits_total")
                raise RuntimeError(f"AI credits used up on {where}: ${float(used or 0):.2f} of ${float(tot or 0):.2f} — "
                                   f"top up, then Retry")
        from . import spend_gate
        hour = spend_gate.status()
        if spend_gate.held():
            raise RuntimeError(spend_gate.block_message() or spend_gate.HOLD_JOB_MSG)
        if left is not None:
            return
        spend, cap = i.get("spend"), i.get("max_budget")
        if spend is not None and cap is not None and float(cap) > 0 and float(spend) >= float(cap):
            raise RuntimeError(f"AI budget used up on {where}: ${float(spend):.2f} of ${float(cap):.2f} — "
                               f"raise it (or top up), then Retry")

    def _log_time(self, j, secs, s0, s1, rc):
        """W/run_times.tsv, the run_episode.sh format: name, seconds, spend before, spend after, exit code, clock time."""
        try:
            W = Path(j["params"]["ctx"]["W"]); W.mkdir(parents=True, exist_ok=True)
            with open(W / "run_times.tsv", "a", encoding="utf-8") as f:
                f.write(f"{self.REPORT_NAME.get(j['step'], j['step'])}\t{int(secs)}\t{s0}\t{s1}\t{rc}\t{time.strftime('%H:%M:%S')}\n")
        except Exception:
            pass

    def _reap_empty_farm_ghosts(self, jobs):
        """Website 'on a machine' rows when RunPod inProgress is 0. wait() only failed those
        after it had seen IN_PROGRESS; 404 tickets sat until the 2 h cap. The tick drops
        them so idle CPUs can take waiting visits."""
        try:
            snap = cloud.health_cached("cpu")
        except Exception:
            snap = None
        if not cloud.farm_has_no_workers(snap):
            self._cpu_farm_empty_since = None
            return set()
        now_t = now()
        if self._cpu_farm_empty_since is None:
            self._cpu_farm_empty_since = now_t
        wait_s = max(0, envfile.number("DUBSTUDIO_EMPTY_FARM_SECONDS", 90))
        if now_t - self._cpu_farm_empty_since < wait_s:
            return set()
        reaped = set()
        for j in jobs or []:
            if j.get("status") != "running":
                continue
            msg = j.get("message") or ""
            if msg in ("starting", "packing files") or "sending the files" in msg or "sending the render" in msg:
                continue
            if not cloud.waiting_on_rented_cpu(msg):
                continue
            self._set(j, status="waiting", progress=0,
                      message="the rented worker is gone (farm empty); trying again")
            reaped.add(j["id"])
        return reaped

    def _painted_by_live_cpu_visit(self, j):
        """The one-CPU visit paints the current step as running. That row has no thread of its own.

        The RunPod id lives on the visit head. Treating lip_gpu / check as a dead
        website thread put "the worker thread died" on BTR 68 and 76–79 while
        those CPUs were still IN_PROGRESS on that step."""
        eid = j.get("episode_id")
        step = j.get("step")
        if not eid or not step or not getattr(self, "db", None):
            return False
        try:
            rows = self.db.q(
                "SELECT id, message, params FROM jobs WHERE episode_id=? "
                "AND status IN ('running','needs_input')", (eid,))
        except Exception:
            return False
        for row in rows or []:
            if row.get("id") == j.get("id"):
                continue
            watch = ((row.get("params") or {}) or {}).get("cloud_watch") or {}
            if watch.get("visit_name") != "episode_cpu" or not watch.get("ids"):
                continue
            text = (row.get("message") or "").strip()
            if text == f"STEP {step}" or text == f"FAIL {step}":
                return True
        return False

    def _worker_thread_dead(self, j):
        """True when a running job has no live thread and has had time to start one."""
        started = j.get("started")
        if not started or now() - started < 30:
            return False
        watch = ((j.get("params") or {}) or {}).get("cloud_watch") or {}
        if watch.get("ids"):
            return False
        if self._painted_by_live_cpu_visit(j):
            return False
        if j.get("episode_id") in (getattr(self, "_one_cpu_packing", None) or ()):
            return False
        with self.lock:
            th = self._job_threads.get(j["id"])
        if th is not None and th.is_alive():
            return False
        # No thread and not in the packing set: a deploy left "sending" with no
        # RunPod id (BOD 14/15). That row was holding a pack slot for 10 minutes
        # while the CPUs stayed idle. A live pack keeps its thread in _job_threads.
        return True

    def _save_cloud_watch(self, j, watch):
        prm = dict(j.get("params") or {})
        prm["cloud_watch"] = watch
        self.db.update("jobs", j["id"], params=prm)
        j["params"] = prm

    def _reap_queued_cpu_watches(self):
        """Queued episodes are outside the processing tick, so a CPU already in the visit never updated.

        BTR 42–75 sat IN_PROGRESS on RunPod (ready for review, still inside wait_review)
        while the board left them in the waiting line. Poll those watches too."""
        rows = self.db.q(
            "SELECT j.* FROM jobs j JOIN episodes e ON e.id = j.episode_id "
            "WHERE e.status = 'queued' AND j.status IN ('running', 'needs_input')")
        watched = []
        for j in rows or []:
            watch = ((j.get("params") or {}) or {}).get("cloud_watch") or {}
            if watch.get("ids"):
                watched.append(j)
        if watched:
            self._reap_cloud_jobs(watched)

    def _reap_cloud_jobs(self, jobs):
        """Poll stored RunPod ids. Close the row when the machine finished (or R2 already has the files)."""
        for j in jobs:
            watch = ((j.get("params") or {}) or {}).get("cloud_watch") or {}
            if j.get("status") == "running":
                pass
            elif j.get("status") == "needs_input" and watch.get("visit_name") == "episode_cpu":
                pass
            else:
                continue
            if not watch.get("ids"):
                continue
            try:
                self._reap_one_cloud(j, watch)
            except Exception as ex:
                with open(j.get("log_path") or os.devnull, "a") as f:
                    f.write(f"cloud watch: {ex}\n")
                try:
                    show, ep, _ = self.episode_context(j["episode_id"])
                    if cloud.step_outputs_ready(show, ep, watch.get("name") or j["step"]):
                        prm = dict(j.get("params") or {})
                        prm.pop("cloud_watch", None)
                        self.db.update("jobs", j["id"], params=prm)
                        self._finish_cloud_watch(j, watch)
                        continue
                except Exception:
                    pass
                if (watch or {}).get("visit_name") == "episode_cpu":
                    self._fail_one_cpu_step(j, watch, str(ex))
                else:
                    self._set(j, status="failed", finished=now(), message=f"{type(ex).__name__}: {ex}")

    def _one_cpu_watch(self, episode_id):
        for row in self.db.q(
            "SELECT * FROM jobs WHERE episode_id=? AND status IN ('running','needs_input')", (episode_id,)):
            watch = ((row.get("params") or {}) or {}).get("cloud_watch") or {}
            if watch.get("visit_name") == "episode_cpu" and watch.get("ids"):
                return row, watch
        return None, None

    def _one_cpu_hold(self, j):
        """This episode is pinned to one CPU. Do not also send its steps as their own jobs."""
        from . import episode_cpu
        if not episode_cpu.wants(j["episode_id"]):
            return False
        # The kick at the start of this tick already started the pack. Starting
        # again here sent a second copy in the same pass (two "making room" lines).
        if j.get("episode_id") in (getattr(self, "_one_cpu_packing", None) or ()):
            return True
        with self.lock:
            th = self._job_threads.get(j["id"])
        if th is not None and th.is_alive():
            return True
        anchor, watch = self._one_cpu_watch(j["episode_id"])
        if watch:
            # Face map is the GPU visit. The CPU only waits for its file (wait_facemap).
            if j["step"] == "facemap":
                return False
            return j["step"] in (watch.get("covered") or [])
        if self._pack_failed(self.db.q(
                "SELECT status, message FROM jobs WHERE episode_id=? AND run=?", (j["episode_id"], j["run"]))):
            return True
        by = self._jobs_by_step(j)
        self._skip_en_subs_job(by)
        self._skip_bookends_job(by)
        ingest = by.get("ingest")
        if ingest and ingest["status"] not in DONE:
            return False
        if j["step"] in ("fetch", "ingest", "notes", "publish", "cleanup",
                         "story_beat", "decisions", "review", "facemap"):
            return False
        try:
            named, covered, order = episode_cpu.commands(self, j)
        except Exception as ex:
            self._set(j, message=f"one CPU not started: {ex}"[:200])
            return True
        if not named or j["step"] not in covered:
            return False
        waiting_named = [n for n in covered if (by.get(n) or {}).get("status") == "waiting"]
        start_step = waiting_named[0] if waiting_named else covered[0]
        if j["step"] != start_step:
            return True
        self._pack_one_cpu(j, named, covered, order)
        return True

    def _start_episode_cpu(self, j, named, covered, order):
        jobs = self.db.q("SELECT * FROM jobs WHERE episode_id=? AND run=?", (j["episode_id"], j["run"]))
        by = {row["step"]: row for row in jobs}
        self._skip_en_subs_job(by)
        self._skip_bookends_job(by)
        self._set(j, status="running", started=now(), message="packing this episode onto one CPU")
        self._send_visit(j, "episode_cpu", named, [j], time.time(),
                         "this episode on one CPU", timeout=4 * 3600)
        fresh = self.db.one("SELECT * FROM jobs WHERE id=?", (j["id"],))
        watch = ((fresh.get("params") or {}) or {}).get("cloud_watch") or {}
        if not watch:
            self._visit("close", j["episode_id"], "cancelled", error="pack stopped before it was posted")
            return
        watch["stall_s"] = 4 * 3600
        watch["visit_name"] = "episode_cpu"
        watch["covered"] = covered
        watch["order"] = order
        watch["anchor_step"] = j["step"]
        self._save_cloud_watch(fresh, watch)
        self._visit("posted", j["episode_id"], (watch.get("ids") or [None])[0])
        self._set(fresh, message="one CPU: " + ", ".join(covered[:6]))

    def _note_episode_cpu(self, j, watch):
        """Mark steps the single CPU has finished, and copy a render request up for it to see."""
        from . import episode_cpu
        show, ep, _ = self.episode_context(j["episode_id"])
        review = Path(ep["work_dir"]) / "review_ok.json"
        if review.is_file():
            try:
                storage.put_file(review, storage.work_key(show, ep, "review_ok.json"))
            except Exception:
                pass
        try:
            dest = Path("/tmp") / f"one_cpu_{ep['id']}.txt"
            status_key = storage.work_key(show, ep, "one_cpu_status.txt")
            storage.download(status_key, dest)
            text = dest.read_text(encoding="utf-8")
        except Exception:
            return
        started = float(j.get("started") or 0)
        status_at = self._object_mtime(status_key)
        if started and status_at and status_at + 15 < started:
            return
        self._set(j, message=text.strip()[:180])
        self._visit("note_status", j["episode_id"], text)
        self._pull_work_sync(show, ep)
        by = self._jobs_by_step(j)
        self._paint_one_cpu_step(j, text, by)
        check_out = self._visit("live", j["episode_id"]) is not None
        for name in episode_cpu.finished_names(watch.get("order") or [], watch.get("covered") or [], text):
            sj = by.get(name)
            if not sj or sj["id"] == j["id"] or sj["status"] in DONE:
                continue
            self._done_if_stored(sj, show, ep, check_out)
        if text.strip() == "STEP wait_review":
            self._pull_edit_list(show, ep)
            self._smooth_soon(j)
            # The sheet step already finished. Leave the RunPod watch on this row, but do not
            # keep it "running" — that held the slot and the visit bar while a person reviews.
            self._set(j, status="needs_input",
                      message="ready for review: open the editor, check the clips, then press Render")
            return None
        if "wait_decisions" in text:
            self._cover_cpu_decisions_soon(j, show, ep)
        if j.get("status") == "needs_input":
            self._set(j, status="running")
            self.db.update("episodes", j["episode_id"], status="processing", queued=None, resume=None, updated=now())
        if "wait_facemap" in text:
            return self._facemap_from_cpu(j, watch, show, ep, by, status_at)

    COVER_AT_ONCE = 6

    def _cover_cpu_decisions_soon(self, j, show, ep):
        """Claude matching takes minutes. Run it beside the poll, once per episode at a time and at most
        COVER_AT_ONCE together; inline, 32 episodes at wait_decisions held every other visit's poll."""
        eid = j["episode_id"]
        with self.lock:
            busy = self.__dict__.setdefault("_covering", set())
            if eid in busy:
                return False
            busy.add(eid)
            gate = self.__dict__.get("_cover_gate")
            if gate is None:
                gate = self._cover_gate = threading.BoundedSemaphore(self.COVER_AT_ONCE)

        def go():
            try:
                with gate:
                    self._cover_cpu_decisions(j, show, ep)
            except Exception:
                traceback.print_exc()
            finally:
                with self.lock:
                    busy.discard(eid)
        threading.Thread(target=go, daemon=True, name=f"cover-{eid}").start()
        return True

    def _cover_cpu_decisions(self, j, show, ep):
        """The CPU is waiting for spec.py. Same as local AUTO_GATES: Claude matching first, then leftover cover."""
        from .pipeline import decisions as dec
        work = Path(ep["work_dir"])
        try:
            storage.fetch_work_files(show, ep, force=True)
        except Exception:
            pass
        if not (work / "prep.json").is_file():
            return
        try:
            miss = dec.missing(work)
            if miss:
                self._auto_ai(j, work)
            miss = dec.missing(work)
            if miss:
                dec.cover_flagged(work)
            self._write_spec(work)
            try:
                dec.repair_shared(work)
            except Exception:                # still upload: the machine waits for these files, and repairs again itself
                traceback.print_exc()
            # spec.py goes last: the machine starts as soon as it sees it, and decisions.json must be there by then.
            for rel in ("decisions.json", "prep.json", "ai_auto.json",
                        "spec_ai.py", "ai_proposals.json", "spec_ai_failed.py", "spec.py"):
                p = work / rel
                if p.is_file():
                    storage.put_file(p, storage.work_key(show, ep, rel))
        except Exception:
            pass

    def _paint_one_cpu_step(self, j, text, by):
        """The sheet row owns the CPU job. The step named in its status line is the one in progress or the one that failed."""
        cur = (text or "").strip()
        if cur.startswith("FAIL "):
            kind = "FAIL"
        elif cur.startswith("STEP "):
            kind = "STEP"
        else:
            return
        name = cur.split(" ", 1)[1].strip()
        if not name or name == j.get("step"):
            return
        sj = (by or {}).get(name)
        if not sj or sj["id"] == j["id"]:
            return
        if kind == "FAIL":
            if sj["status"] != "failed":
                self._set(sj, status="failed", finished=now(), message=self._step_fail_line(j, name))
        elif sj["status"] not in DONE | {"failed"}:
            if sj["status"] != "running" or not sj.get("started"):
                self._set(sj, status="running", started=sj.get("started") or now(),
                          message="on this episode's CPU")

    def _step_fail_line(self, j, name):
        path = j.get("log_path")
        lines = []
        if path and Path(path).is_file():
            try:
                lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()[-80:]
            except Exception:
                lines = []
        qc = [ln.strip() for ln in lines if ln.startswith("QC ") and "FAIL" in ln]
        if qc:
            return "; ".join(qc)[:180]
        return f"{name or 'this step'} failed"

    def _close_renders_already_in_cloud(self):
        """A finished render can sit on 'on a machine' after QC exits. The three videos are already up."""
        import re
        from . import cloud
        rows = self.db.q(
            "SELECT * FROM jobs WHERE step IN ('render','check') "
            "AND status IN ('running','failed') LIMIT 80")
        uuid_re = re.compile(r"job ([0-9a-f]{8}-[0-9a-f-]{20,})")
        for j in rows:
            if j.get("step") == "check" and self._check_already_passed(j):
                self._close_finished_orphan(j, release=True)
                continue
            if j.get("status") != "running":
                continue
            msg = j.get("message") or ""
            if "on a machine" not in msg and "waiting for a free" not in msg:
                continue
            try:
                show, ep, _ = self.episode_context(j["episode_id"])
            except Exception:
                continue
            prm = dict(j.get("params") or {})
            since = (prm.get("cloud_watch") or {}).get("since") or cloud.render_asked_at(self.db, ep)
            if not cloud.masters_already_up(show, ep, since):
                continue
            text = ""
            path = j.get("log_path")
            if path and Path(path).is_file():
                try:
                    text = Path(path).read_text(encoding="utf-8", errors="replace")[-4000:]
                except Exception:
                    text = ""
            ids = uuid_re.findall(text)
            if not ids:
                continue
            try:
                st = cloud.status(ids[-1], kind="cpu") or {}
            except Exception:
                continue
            if st.get("status") != "COMPLETED":
                continue
            prm.pop("cloud_watch", None)
            self.db.update("jobs", j["id"], params=prm)
            self._set(j, status="done", progress=1, finished=now(),
                      message="the three videos are already in the cloud")
            qc_note = self._qc_fail_line(path)
            sheet = self.db.one(
                "SELECT log_path FROM jobs WHERE episode_id=? AND run=? AND step='sheet'",
                (j["episode_id"], j["run"]))
            if not qc_note and sheet:
                qc_note = self._qc_fail_line(sheet.get("log_path"))
            qc = self.db.one(
                "SELECT * FROM jobs WHERE episode_id=? AND run=? AND step='qc'",
                (j["episode_id"], j["run"]))
            if qc and qc.get("status") in ("waiting", "running") and qc_note:
                self._set(qc, status="failed", finished=now(), message=qc_note)

    def _relabel_cpu_failures(self):
        """A finished CPU job used to leave the failure on the sheet row. Put it on the step that exited."""
        rows = self.db.q(
            "SELECT * FROM jobs WHERE status='failed' AND message LIKE ? LIMIT 20",
            ("RuntimeError: episode_cpu%",))
        for j in rows:
            try:
                self._fail_one_cpu_step(j, {"order": [], "covered": []}, j.get("message") or "")
            except Exception:
                pass

    def _fail_one_cpu_step(self, j, watch, reason):
        """The CPU job exited. Mark the step it was on as failed, and say that on the anchor row."""
        from . import episode_cpu
        show, ep, _ = self.episode_context(j["episode_id"])
        text = ""
        try:
            dest = Path("/tmp") / f"one_cpu_{ep['id']}.txt"
            storage.download(storage.work_key(show, ep, "one_cpu_status.txt"), dest)
            text = dest.read_text(encoding="utf-8").strip()
        except Exception:
            text = ""
        if not text.startswith(("STEP ", "FAIL ")):
            text = ""
        name = text.split(" ", 1)[1].strip() if text else ""
        report = self._cpu_error_report(show, ep, j)
        if report.startswith("FAIL ") and not name:
            name = report.splitlines()[0][5:].strip()
        detail = self._error_summary(report) or (self._step_fail_line(j, name) if name else str(reason)[:300])
        by = self._jobs_by_step(j)
        failed_row = by.get(name) if name else None
        if name:
            finished = episode_cpu.finished_names(watch.get("order") or [], watch.get("covered") or [], "FAIL " + name)
            for done_name in finished:
                sj = by.get(done_name)
                if sj and sj["id"] != j["id"] and sj["status"] not in DONE:
                    self._set(sj, status="done", progress=1, finished=now(), message="done on this episode's CPU")
            if failed_row and failed_row["id"] != j["id"]:
                self._set(failed_row, status="failed", finished=now(), message=f"{name}: {detail}"[:300])
                self._log_report(failed_row, report)
                # The row that started the visit is not the step that broke.
                if j.get("step") in finished or j.get("step") in (watch.get("covered") or [])[:1]:
                    self._set(j, status="done", progress=1, finished=now(), message="done on this episode's CPU")
                else:
                    self._set(j, status="failed", finished=now(), message=f"FAIL {name}: {detail}"[:300])
            else:
                self._set(j, status="failed", finished=now(), message=f"{name}: {detail}"[:300])
        else:
            self._set(j, status="failed", finished=now(), message=detail[:300])
        self._log_report(j, report)
        self._visit("close", j["episode_id"], "failed", error=report or reason or text, step=name or None,
                    runpod_ids=(watch or {}).get("ids") or None)
        fresh = self.db.one("SELECT * FROM jobs WHERE id=?", (j["id"],))
        if fresh:
            self._release_runpod(fresh)
        lost = self._lost_input(report)
        if lost:
            self._restart_from_scratch(j["episode_id"], f"{lost} was not in storage")
        elif self._machine_killed(report) and failed_row and (failed_row.get("attempt") or 0) < self.KILLED_TRIES:
            # Nothing is wrong with the episode: the rented machine ended the process (BTR FR 120, 121). One more try.
            print(f"{show['code']} ep{ep['number']} {name}: killed by the machine, trying again on another", flush=True)
            if failed_row["id"] != j["id"] and (self.db.one("SELECT * FROM jobs WHERE id=?", (j["id"],)) or {}).get("status") == "failed":
                self._set(j, status="waiting", progress=0, finished=None, message="")
            self.retry(failed_row["id"])

    KILLED_TRIES = 2

    @staticmethod
    def _machine_killed(report):
        """The step's process was ended from outside (exit -9 / 137: out of memory), not by an error of its own."""
        return bool(re.search(r"^exit (-9|137)\s*$", report or "", re.M))

    SCRATCH_NOTE = "restarted from scratch: "

    def _cpu_error_report(self, show, ep, j):
        """The failing step's last output lines, uploaded by the CPU. Empty if older than this visit."""
        key = storage.work_key(show, ep, "one_cpu_error.txt")
        try:
            at = self._object_mtime(key)
            if not at or (j.get("started") and at + 15 < float(j["started"])):
                return ""
            dest = Path("/tmp") / f"one_cpu_error_{ep['id']}.txt"
            storage.download(key, dest)
            return dest.read_text(encoding="utf-8", errors="replace").strip()
        except Exception:
            return ""

    @staticmethod
    def _error_summary(report):
        """One line a person can act on: the final-check problem, the QC fail, or the traceback's last line."""
        lines = [ln.rstrip() for ln in (report or "").splitlines()[1:] if ln.strip()]
        if not lines:
            return ""
        picks = []
        if any("FINAL CHECK FAILED" in ln for ln in lines):
            i = max(k for k, ln in enumerate(lines) if "FINAL CHECK FAILED" in ln)
            picks = [ln.strip() for ln in lines[i + 1:i + 4] if ln.startswith(" ")]
        if not picks:
            picks = [ln.strip() for ln in lines if ln.startswith("QC ") and "FAIL" in ln][:3]
        if not picks:
            errs = [ln.strip() for ln in lines if re.match(r"^\s*[A-Za-z_.]*(Error|Exception)\b", ln)]
            picks = errs[-1:]
        if not picks and any("decisions incomplete" in ln for ln in lines):
            i = next(k for k, ln in enumerate(lines) if "decisions incomplete" in ln)
            picks = [lines[i].strip()] + [ln.strip() for ln in lines[i + 1:i + 3]]
        if not picks:
            picks = [lines[-1].strip()]
        return "; ".join(picks)[:300]

    @staticmethod
    def _lost_input(report):
        """A file an earlier step made that the failing step could not find: the run needs a fresh start."""
        m = re.search(r"No such file or directory: '/work/([^']+\.(?:json|srt|py))'", report or "")
        if m and not m.group(1).startswith(("_", "input/")):
            return m.group(1)
        m = re.search(r"retry needs (\S+) from the previous step and it is not in R2", report or "")
        return m.group(1) if m else None

    def _log_report(self, row, report):
        path = (row or {}).get("log_path")
        if not (path and report):
            return
        try:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write("\n--- the CPU's own output for the failed step ---\n" + report + "\n")
        except OSError:
            pass

    def _restart_from_scratch(self, eid, why):
        """A required earlier file is gone from storage: start the episode again, once."""
        ep = self.db.one("SELECT note FROM episodes WHERE id=?", (eid,)) or {}
        if (ep.get("note") or "").startswith(self.SCRATCH_NOTE):
            return False
        for row in self.db.q(
                "SELECT * FROM jobs WHERE episode_id=? AND status IN ('waiting','running','needs_input','blocked')", (eid,)):
            self._set(row, status="cancelled", finished=now(), message="cancelled for a new run")
            self._release_runpod(row)
        # The old run's failure is not the episode's state any more; say what happens instead.
        for row in self.db.q("SELECT * FROM jobs WHERE episode_id=? AND status='failed'", (eid,)):
            self._set(row, status="cancelled", message=f"starting again from scratch: {why}"[:300])
        self.db.update("episodes", eid, status="queued", queued=now(), resume=None,
                       note=(self.SCRATCH_NOTE + why)[:200], updated=now())
        bus.publish("episode_status", eid, status="queued")
        print(f"episode {eid}: {self.SCRATCH_NOTE}{why}", flush=True)
        return True

    def _object_mtime(self, key):
        try:
            meta = storage.head(key)
        except Exception:
            return None
        if not meta or not meta.get("modified"):
            return None
        from email.utils import parsedate_to_datetime
        try:
            return parsedate_to_datetime(meta["modified"]).timestamp()
        except Exception:
            return None

    def _pull_facemap_handoff(self, show, ep):
        """Unpack the lip and library files the CPU uploaded so the GPU face map can start."""
        from . import episode_cpu
        key = storage.work_key(show, ep, episode_cpu.HANDOFF_NAME)
        try:
            if not storage.head(key):
                return False
        except Exception:
            return False
        dest = Path("/tmp") / f"handoff_{ep['id']}.tar.gz"
        try:
            storage.download(key, dest)
        except Exception:
            return False
        work = Path(ep["work_dir"])
        work.mkdir(parents=True, exist_ok=True)
        import tarfile
        try:
            tar = tarfile.open(dest)
        except Exception:
            return False
        with tar:
            for member in tar.getmembers():
                if not member.isfile() or member.size > 80 * 1024 * 1024:
                    continue
                name = member.name.replace("\\", "/").lstrip("./")
                parts = Path(name).parts
                if not name or name.startswith("/") or ".." in parts:
                    continue
                allowed = name == "sentences_src.json" or name == "broll_library/broll_library.json" or name.startswith("lips_nets/")
                if not allowed or not name.endswith(".json"):
                    continue
                target = work / name
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tar.extractfile(member)
                if not src:
                    continue
                target.write_bytes(src.read())
                try:
                    storage.put_file(target, storage.work_key(show, ep, name))
                except Exception:
                    pass
        return (work / "lips_nets" / "ranges.json").is_file() and (work / "broll_library" / "broll_library.json").is_file()

    def _pull_work_sync(self, show, ep):
        """Unpack the small work files the CPU uploaded at the end of the last step."""
        key = storage.work_key(show, ep, "work_sync.tar.gz")
        try:
            meta = storage.head(key)
        except Exception:
            return False
        if not meta:
            return False
        work = Path(ep["work_dir"])
        work.mkdir(parents=True, exist_ok=True)
        stamp = work / ".work_sync_at"
        mark = meta.get("modified") or ""
        if stamp.is_file() and stamp.read_text(encoding="utf-8") == mark:
            return True
        if (work / "manifest_groups.json").is_file() and cloud.sync_older_than_render(self.db, show, ep):
            return True                       # from before this Render press: the edit list here is newer
        dest = Path("/tmp") / f"work_sync_{ep['id']}.tar.gz"
        try:
            storage.download(key, dest)
        except Exception:
            return False
        import tarfile
        try:
            tar = tarfile.open(dest)
        except Exception:
            return False
        with tar:
            for member in tar.getmembers():
                if not member.isfile() or member.size > 20 * 1024 * 1024:
                    continue
                name = member.name.replace("\\", "/").lstrip("./")
                parts = Path(name).parts
                if not name or name.startswith("/") or ".." in parts or name.startswith("input/"):
                    continue
                if not (name.endswith(".json") or name.endswith("spec.py")):
                    continue
                target = work / name
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tar.extractfile(member)
                if not src:
                    continue
                target.write_bytes(src.read())
        stamp.write_text(mark, encoding="utf-8")
        return (work / "manifest_groups.json").is_file() or (work / "rows.json").is_file()

    def _pull_edit_list(self, show, ep):
        """Copy the edit list off the CPU so the editor can open it while review waits."""
        from . import episode_cpu
        key = storage.work_key(show, ep, episode_cpu.EDIT_LIST_NAME)
        try:
            if not storage.head(key):
                return False
        except Exception:
            return False
        dest = Path("/tmp") / f"editlist_{ep['id']}.tar.gz"
        try:
            storage.download(key, dest)
        except Exception:
            return False
        work = Path(ep["work_dir"])
        work.mkdir(parents=True, exist_ok=True)
        import tarfile
        allow = set(episode_cpu.EDIT_LIST_FILES)
        try:
            tar = tarfile.open(dest)
        except Exception:
            return False
        got = False
        with tar:
            for member in tar.getmembers():
                if not member.isfile() or member.size > 80 * 1024 * 1024:
                    continue
                name = member.name.replace("\\", "/").lstrip("./")
                if name not in allow or ".." in Path(name).parts:
                    continue
                target = work / name
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tar.extractfile(member)
                if not src:
                    continue
                target.write_bytes(src.read())
                got = True
        return got and (work / "manifest_groups.json").is_file()

    def _facemap_from_cpu(self, j, watch, show, ep, by, status_at):
        """Start the GPU face map once the CPU's lip files are in R2.

        A job packed before this upload never sends the files. After two minutes
        on that wait, run the episode's CPU again so the new job uploads them.
        """
        work = Path(ep["work_dir"])
        need = ("lips_nets/ranges.json", "broll_library/broll_library.json")
        if not all((work / n).is_file() for n in need):
            self._pull_facemap_handoff(show, ep)
        fm = by.get("facemap")
        if all((work / n).is_file() for n in need):
            if fm and fm["status"] == "waiting":
                self._start_waiting_facemap(fm)
            return None
        waited = time.time() - status_at if status_at else 0
        restarts = int((j.get("params") or {}).get("facemap_restarts") or 0)
        if waited >= 120 and restarts < 1:
            self._redo_cpu_for_facemap(j, watch)
            return "restarted"
        if fm and fm["status"] == "waiting":
            self._set(fm, message="face map is waiting for the lip files from this CPU")
        return None

    def _start_waiting_facemap(self, fm):
        """The CPU is blocked on wait_facemap. Actually send the GPU job; rewriting the
        message used to leave 8 idle GPUs while BOD 91 sat on STEP wait_facemap."""
        packing = cloud.packing_now(self.db.q(
            "SELECT episode_id, status, step, message FROM jobs WHERE status='running'"))
        if packing.get("gpu", 0) >= cloud.pack_limit("gpu"):
            self._set(fm, message="face map files are here; waiting for a GPU pack slot")
            return
        cap = cloud.gpu_send_cap(getattr(cfg, "gpu_slots", 1))
        gpu_busy = self.db.one(
            "SELECT COUNT(*) AS n FROM jobs WHERE status='running' AND resource='gpu'")
        if int((gpu_busy or {}).get("n") or 0) >= cap:
            self._set(fm, message="face map files are here; waiting for a free GPU")
            return
        self._set(fm, status="running", started=now(), progress=0,
                  message="sending the face map to a GPU")
        th = threading.Thread(target=self._run_job, args=(fm["id"],), daemon=True,
                              name=f"job-{fm['id']}")
        with self.lock:
            self._job_threads[fm["id"]] = th
        th.start()

    def _redo_cpu_for_facemap(self, j, watch):
        """The CPU is waiting for a face map it never handed the files for. Cancel it and run again."""
        from . import cloud
        kind = watch.get("kind") or "cpu"
        ids = list(watch.get("ids") or [])
        live = cloud.latest_running_job(j.get("log_path"), kind=kind)
        if live and live not in ids:
            ids.append(live)
        for jid in ids:
            try:
                cloud.cancel(jid, kind=kind)
            except Exception:
                pass
        rows = self.db.q("SELECT * FROM jobs WHERE episode_id=? AND run=?", (j["episode_id"], j["run"]))
        for sj in rows:
            if sj["id"] == j["id"]:
                continue
            if sj["status"] == "done" and "done on this episode's CPU" in (sj.get("message") or ""):
                self._set(sj, status="waiting", progress=0, finished=None,
                          message="running again so the face map can see the lip files")
        restarts = int((j.get("params") or {}).get("facemap_restarts") or 0) + 1
        self.retry(j["id"])
        fresh = self.db.one("SELECT * FROM jobs WHERE id=?", (j["id"],))
        if fresh:
            prm = dict(fresh.get("params") or {})
            prm["facemap_restarts"] = restarts
            self.db.update("jobs", j["id"], params=prm)
            self._set(fresh, message="lip files never reached the face map; running this episode's CPU again")

    def _reap_one_cloud(self, j, watch):
        show, ep, _ = self.episode_context(j["episode_id"])
        if watch.get("visit_name") == "episode_cpu":
            try:
                if self._note_episode_cpu(j, watch) == "restarted":
                    return
            except Exception:
                pass
        mode = watch.get("mode") or "command"
        kind = watch.get("kind") or cloud.kind_for(j["step"])
        if mode == "lip_scan":
            def _lip_log(m):
                with open(j.get("log_path") or os.devnull, "a") as f:
                    f.write(m + "\n")
            out = cloud.lip_scan_tick(show, ep, watch, log=_lip_log)
            if out.get("pending"):
                self._save_cloud_watch(j, out["watch"])
                info = out.get("info") or {}
                done, total = info.get("done") or 0, info.get("total") or 1
                self._set(j, progress=round(done / max(total, 1), 3),
                          message=cloud.step_wait_message(f"{done} of {total} pieces", info))
                return
            prm = dict(j.get("params") or {})
            prm.pop("cloud_watch", None)
            self.db.update("jobs", j["id"], params=prm)
            self._set(j, status="done", progress=1, finished=now(),
                      message=f"{out.get('files')} pieces scanned on {out.get('pieces')} machines in {out.get('seconds'):.0f} s")
            return
        snap = cloud.snapshot_jobs(watch.get("ids") or [], kind=kind)
        if snap.get("pending"):
            if cloud.step_outputs_ready(show, ep, watch.get("name") or j["step"]):
                prm = dict(j.get("params") or {})
                prm.pop("cloud_watch", None)
                self.db.update("jobs", j["id"], params=prm)
                self._close_finished_orphan(j, release=True)
                return
            stalled = (cloud.stall_watch_if_queued(watch, snap, j.get("started"), kind=kind)
                       or cloud.stall_watch_if_silent(watch, snap, j.get("started")))
            if snap.get("on_machine"):
                watch["runpod_state"] = "IN_PROGRESS"
            elif snap.get("waiting"):
                watch["runpod_state"] = "IN_QUEUE"
            self._save_cloud_watch(j, watch)
            if not stalled:
                # The one-CPU job posts its own step (STEP lip_gpu, STEP wait_facemap).
                # The generic "on a machine" line used to hide that.
                if watch.get("visit_name") != "episode_cpu":
                    self._set(j, message=cloud.step_wait_message("this step", snap))
                return
            for jid in list(watch.get("ids") or []):
                try:
                    cloud.cancel(jid, kind=kind)
                except Exception:
                    pass
            snap = {"done": {}, "failed": {(watch.get("ids") or ["stalled"])[0]: stalled},
                    "pending": [], "on_machine": 0, "waiting": 0}
        if snap.get("failed") and not snap.get("done"):
            if cloud.step_outputs_ready(show, ep, watch.get("name") or j["step"]):
                prm = dict(j.get("params") or {})
                prm.pop("cloud_watch", None)
                self.db.update("jobs", j["id"], params=prm)
                self._close_finished_orphan(j, release=True)
                return
            tries = int(watch.get("tries") or 0)
            reason = list(snap["failed"].values())[0]
            idle_ignored = "idle workers ignored the queue" in str(reason).lower()
            # One-CPU used to raise here, so packing Whisper failed the episode
            # instead of sending another ticket. Idle-ignore stays retryable with
            # no try cap — keep sending until a box takes it, like run_command.
            if idle_ignored or (
                    tries < 8 and (cloud._transient_cloud_error(reason) or "gone" in str(reason).lower())):
                watch = cloud.resubmit_command(watch)
                self._save_cloud_watch(j, watch)
                self._set(j, message="this step: waiting for a free machine")
                return
            raise RuntimeError(reason)
        done = snap.get("done") or {}
        if not done:
            self._set(j, message=cloud.step_wait_message("this step", snap))
            return
        st = list(done.values())[0]
        with open(j.get("log_path") or os.devnull, "a", encoding="utf-8") as f:
            def log(m):
                f.write(str(m).rstrip() + "\n"); f.flush()
            cloud.apply_command_result(self.db, show, ep, watch, st, log)
        prm = dict(j.get("params") or {})
        prm.pop("cloud_watch", None)
        self.db.update("jobs", j["id"], params=prm)
        if j["step"] == "groups":
            snapshot_latest_groups(ep["work_dir"])
        self._finish_cloud_watch(j, watch)

    def _qc_fail_line(self, log_path):
        if not log_path or not Path(log_path).is_file():
            return ""
        try:
            lines = Path(log_path).read_text(encoding="utf-8", errors="replace").splitlines()[-120:]
        except Exception:
            return ""
        qc = [ln.strip() for ln in lines if ln.startswith("QC ") and "FAIL" in ln]
        return "; ".join(qc)[:180]

    # Small work files each step leaves for later steps. They come back in work_sync.tar.gz after
    # every step. prep.json is not listed: a big one is not in the tar.
    STEP_WORK_JSON = {
        "sentences_src": ("sentences_src.json",), "sentences_dub": ("sentences_dub.json",),
        "analyze": ("config.json",), "sheet": ("rows.json",), "manifest": ("manifest.json",),
        "lipsync": ("lipsync.json",), "groups": ("manifest_groups.json",),
        "lip_gpu": ("lips_nets/ranges.json",), "library": ("broll_library/broll_library.json",),
    }

    def _step_missing_files(self, sj, show, ep, check_out=False):
        """Files this finished step should have left in storage and that are not there yet."""
        W, O = Path(ep["work_dir"]), Path(ep["output_dir"])
        need = [("json", rel) for rel in self.STEP_WORK_JSON.get(sj.get("step"), ())]
        cmd = [str(c) for c in (((sj.get("params") or {}) or {}).get("cmd") or [])]
        if "--out" in cmd[:-1]:
            p = Path(cmd[cmd.index("--out") + 1])
            if p.suffix.lower() == ".srt":
                if str(p).startswith(str(W) + "/"):
                    need.append(("work", p.relative_to(W).as_posix()))
                elif check_out and str(p).startswith(str(O) + "/"):
                    need.append(("out", p.name))

        def stored(kind, rel):
            if kind == "json" and (W / rel).is_file():
                return True
            try:
                key = storage.out_key(show, ep, rel) if kind == "out" else storage.work_key(show, ep, rel)
                return bool(storage.head(key))
            except Exception:
                return False
        return [rel for kind, rel in need if not stored(kind, rel)]

    def _done_if_stored(self, sj, show, ep, check_out=False, final=False):
        """Done only when the step's files are in storage. At the end of the visit a missing file fails it."""
        missing = self._step_missing_files(sj, show, ep, check_out)
        if not missing:
            self._set(sj, status="done", progress=1, finished=now(), message="done on this episode's CPU")
            return True
        if final:
            self._set(sj, status="failed", finished=now(),
                      message=f"finished on the CPU but not in storage: {', '.join(missing)}"[:300])
        else:
            msg = f"finished on the CPU; waiting for {', '.join(missing)} in storage"[:300]
            if (sj.get("message") or "") != msg:
                self._set(sj, status="running", started=sj.get("started") or now(), message=msg)
        return False

    def _close_cpu_visit(self, j, watch):
        """A finished CPU visit: every step it ran is done if its files are stored, failed if not."""
        show, ep, _ = self.episode_context(j["episode_id"])
        check_out = self._visit("live", j["episode_id"]) is not None
        try:
            self._pull_work_sync(show, ep)
        except Exception:
            pass
        by = self._jobs_by_step(j)
        for name in watch.get("covered") or []:
            sj = by.get(name)
            if not sj or sj["id"] == j["id"] or sj["status"] in DONE or sj["status"] == "failed":
                continue
            self._done_if_stored(sj, show, ep, check_out, final=True)

    def _finish_cloud_watch(self, j, watch):
        if watch.get("visit_name") == "episode_cpu":
            try:
                self._close_cpu_visit(j, watch)
            except Exception as ex:
                print(f"closing CPU visit of episode {j['episode_id']}: {ex}", flush=True)
            self._visit("close", j["episode_id"], "done", runpod_ids=watch.get("ids") or None)
        ids = watch.get("to_mark") or []
        if ids:
            rows = [self.db.one("SELECT * FROM jobs WHERE id=?", (i,)) for i in ids]
            rows = [r for r in rows if r]
            qc_note = self._qc_fail_line(j.get("log_path"))
            if qc_note:
                failed_qc = [r for r in rows if r.get("step") == "qc"]
                for r in failed_qc:
                    self._set(r, status="failed", finished=now(), message=qc_note)
                rows = [r for r in rows if r.get("step") != "qc"]
            msg = "done on a rented machine"
            self._mark_visit(rows, msg)
            self._copy_chain_logs(j.get("log_path"), rows)
            return
        self._set(j, status="done", progress=1, finished=now(), message="done on a rented machine")

    def _run_job(self, job_id):
        j = self.db.one("SELECT * FROM jobs WHERE id=?", (job_id,))
        if not j:
            return
        prm = j["params"] or {}
        log_path = j.get("log_path") or ""
        if log_path:
            Path(log_path).parent.mkdir(parents=True, exist_ok=True)
            try:
                with open(log_path, "a", encoding="utf-8") as f:
                    f.write("worker started\n")
                    f.flush()
            except Exception:
                pass
        self._set(j, message="packing files")
        timed = prm.get("fn") not in self.UNTIMED
        t_start = time.time(); s_start = self._spend() if timed else "NA"
        try:
            if prm.get("ai"):
                self.ai_gate()
            if prm.get("fn"):
                getattr(self, "_fn_" + prm["fn"])(j)
            else:
                self._run_cmd(j)
        except Exception as e:
            with open(j["log_path"], "a") as f:
                traceback.print_exc(file=f)
            # a step killed from outside (memory pressure, sleep, a crash: exit by signal) is retried once by itself
            m = re.search(r"exit code (-?\d+)", str(e)); rc = int(m.group(1)) if m else None
            cur = self.db.one("SELECT attempt FROM jobs WHERE id=?", (job_id,))
            once = job_id not in self.cancelled and (cur["attempt"] or 0) < 1
            if rc is not None and (rc < 0 or rc in (137, 143)) and once:
                with open(j["log_path"], "a") as f:
                    f.write(f"\n(stopped by signal, exit {rc}: trying again once)\n")
                self._set(j, status="waiting", attempt=(cur["attempt"] or 0) + 1, progress=0,
                          message=f"stopped unexpectedly (exit {rc}); trying again")
            elif once and (getattr(e, "errno", None) == 28 or "No space left" in str(e)):
                try:
                    show, ep, _ = self.episode_context(j["episode_id"])
                    storage.free_disk(ep["work_dir"], db=self.db, keep_episode_id=j["episode_id"])
                except Exception:
                    pass
                with open(j["log_path"], "a") as f:
                    f.write("\n(disk full: made room, trying again once)\n")
                self._set(j, status="waiting", attempt=(cur["attempt"] or 0) + 1, progress=0,
                          message="disk full; made room, trying again")
            elif once and is_key_limit_error(e):
                # OpenRouter 403 spend cap — not a Claude empty-reply. One job retry, one call, after the cap can move.
                with open(j["log_path"], "a") as f:
                    f.write("\n(OpenRouter key limit: trying again once)\n")
                self._set(j, status="waiting", attempt=(cur["attempt"] or 0) + 1, progress=0,
                          message="OpenRouter key limit; trying again once")
            elif (("idle workers ignored the queue" in str(e).lower()
                   or "the rented worker is gone" in str(e).lower()
                   or "the machine job is gone" in str(e).lower())
                  and (cur["attempt"] or 0) < 12):
                with open(j["log_path"], "a") as f:
                    f.write(f"\n({e}: sending a new machine ticket, not failing the episode)\n")
                self._set(j, status="waiting", attempt=(cur["attempt"] or 0) + 1, progress=0,
                          message="rented machine ticket is gone; sending a new one")
            elif once and self.missing_work_retry(j["step"], e, cur["attempt"]):
                try:
                    show, ep, _ = self.episode_context(j["episode_id"])
                    storage.fetch_work_files(show, ep, force=True)
                except Exception:
                    pass
                with open(j["log_path"], "a") as f:
                    f.write("\n(work file missing on this box: fetched from the cloud, trying again once)\n")
                self._set(j, status="waiting", attempt=(cur["attempt"] or 0) + 1, progress=0,
                          message="work file missing on this box; fetched, trying again")
            else:
                curj = self.db.one("SELECT * FROM jobs WHERE id=?", (job_id,))
                if curj and self._step_already_finished(curj):
                    self._close_finished_orphan(curj, release=False)
                else:
                    self._set(j, status="failed", finished=now(),
                              message=self._user_fail_message(j, f"{type(e).__name__}: {e}"))
        finally:
            with self.lock:
                self.procs.pop(job_id, None)
                self._job_threads.pop(job_id, None)
            if timed:
                st = (self.db.one("SELECT status FROM jobs WHERE id=?", (job_id,)) or {}).get("status")
                if st in ("done", "failed"):
                    self._log_time(j, time.time() - t_start, s_start, self._spend(), 0 if st == "done" else 1)
            self.wake.set()

    @staticmethod
    def _local_cwd():
        """Where a local command starts. The tools' scripts folder on the Mac; the website does not have that
        folder, and Popen refuses to start if the folder is missing."""
        return str(cfg.scripts) if cfg.scripts.is_dir() else None

    @staticmethod
    def _expand(cmd):
        """{py} = the pipeline python, {fpy} = the face map's python, {scripts} = the tools' scripts folder.
        Whisper wants `it` / `fr`, so `--lang IT` stored from an old plan is rewritten here."""
        from . import presets
        out = [str(cfg.pipeline_python) if c == "{py}" else str(cfg.face_python) if c == "{fpy}"
               else c.replace("{scripts}", str(cfg.scripts)) for c in cmd]
        for i, a in enumerate(out[:-1]):
            if a in ("--lang", "--sl", "--tl"):
                out[i + 1] = presets.asr_lang(out[i + 1])
        return out

    @staticmethod
    def _app_pipeline_script(name):
        """A pipeline script that ships in the API image, not the Mac Desktop folder."""
        here = Path(__file__).resolve()
        for p in (here.parent / "pipeline" / name, here.parents[1] / "pipeline_tools" / name,
                  here.parents[3] / "pipeline_tools" / name if len(here.parents) > 3 else None):
            if p is not None and p.is_file():
                return p
        s = cfg.scripts / name
        return s if s.is_file() else None

    @staticmethod
    def _use_app_script(cmd, name, script):
        out = []
        for c in cmd or []:
            if str(c).endswith(name) or str(c).endswith("{scripts}/" + name):
                out.append(str(script))
            else:
                out.append(c)
        return out

    @staticmethod
    def _lipmerge_local_cmd(cmd):
        """Point lip_merge at this image's lipmerge.py and this process's Python (stdlib only)."""
        script = str(Path(__file__).resolve().parent / "pipeline" / "lipmerge.py")
        out = []
        for c in cmd or []:
            if c in ("{py}", "{PY}"):
                out.append(sys.executable)
            elif str(c).endswith("lipmerge.py"):
                out.append(script)
            else:
                out.append(c)
        return out

    def _run_cmd(self, j, cmd=None, force_local=False):
        prm = j["params"]
        if (not force_local and cloud.stretch("cut") and j["step"] in cloud.CUT_CHAIN
                and not (j["step"] == "library" and not cloud.ai_key_allowed())):
            return self._run_cut(j)
        if j["step"] in ("groups", "lipsync"):
            # Clash trim + last-piece lip coverage live in our dubstitch.py. Never the Mac Desktop path on Render.
            # Tests point DUBSTUDIO_TOOLS at a fake dubstitch.py — keep that, do not swap in the real script.
            script = self._app_pipeline_script("dubstitch.py")
            tools_script = cfg.scripts / "dubstitch.py" if cfg.scripts else None
            tools_s = str(tools_script or "")
            desktop = "france-team" in tools_s or "/Desktop/" in tools_s
            if script and (desktop or not (tools_script and tools_script.is_file())):
                force_local = True
                cmd = self._use_app_script(cmd or prm["cmd"], "dubstitch.py", script)
        if j["step"] == "lip_merge" and not cloud.enabled_for("lip_merge"):
            # No rented machine: run this box's lipmerge. The rented image still drops a 1-frame gap.
            force_local = True
            cmd = self._lipmerge_local_cmd(cmd or prm["cmd"])
        if not force_local and j["step"] == "lip_mesh" and cloud.enabled_for("lip_mesh"):
            return self._run_lips(j)
        # library is not force_local: W/_app carries this box's ai.py (truncated-JSON closer) with the cloud job.
        if not force_local and j["step"] in cloud.SCRIPT_CHAIN and cloud.stretch("match"):
            if j["step"] == "translate" and self._translate_needs_dynsrt(j):
                by = self._jobs_by_step(j)
                if (by.get("render") or {}).get("status") not in DONE:
                    return
                return self._run_cloud_tail(j)
            return self._run_match(j)
        if (not force_local and j["step"] in ("use_scene", "fast_trim")
                and cloud.stretch("scene") and cloud.ai_key_allowed()):
            ctx = (j["params"] or {}).get("ctx") or {}
            return self._run_scene_visit(j, Path(ctx["W"]), ctx.get("library_dir"))
        if not force_local and cloud.chain_wanted() and j["step"] in cloud.CHAIN:
            return self._run_cloud_tail(j)
        # A step that already rode in a visit is not sent again on its own. A retry of one of those steps
        # (the visit is already done) still has to run on a rented machine: this server has no pipeline.
        if (not force_local and cloud.claimed_by_stretch(j["step"]) and j["step"] not in cloud.CHAIN
                and (j["step"] != "qc" or cloud.ai_key_allowed())):
            return self._run_cmd_cloud(j, cmd or prm["cmd"])
        if not force_local and cloud.enabled_for(j["step"]):  # CLOUD_STEPS: run it on a rented machine instead
            return self._run_cmd_cloud(j, cmd or prm["cmd"])
        cmd = self._expand(cmd or prm["cmd"]) + self._smooth_args(j)
        if cfg.step_max_seconds and any(x in cmd for x in ("render", "transitions", "subs", "words")) or \
                cfg.step_max_seconds and any(x.endswith(("mksrt.py", "lipgpu.py", "lipmesh.py")) for x in cmd):
            cmd += ["--max-seconds", str(cfg.step_max_seconds)]
        dur = prm.get("duration") or 0
        t0 = time.time(); rounds = 0
        env = dict(os.environ, PYTHONUNBUFFERED="1")
        with open(j["log_path"], "a", encoding="utf-8") as log:
            log.write(f"\n$ {' '.join(cmd)}\n")
            while True:
                rounds += 1
                p = subprocess.Popen(cmd, cwd=self._local_cwd(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     text=True, bufsize=1, env=env, start_new_session=True)
                with self.lock:
                    self.procs[j["id"]] = p
                Path(j["log_path"] + ".pid").write_text(str(p.pid))
                last_push = 0
                for line in p.stdout:
                    line = ANSI.sub("", line.rstrip())
                    log.write(line + "\n"); log.flush()
                    if not line.strip():
                        continue
                    prog = self._parse_progress(line, dur)
                    if NOISE.search(line):
                        continue
                    if time.time() - last_push > 0.4 or prog is not None:
                        vals = {"message": line[-300:]}
                        if prog is not None:
                            vals["progress"] = round(min(max(prog, 0), 0.999), 4)
                            el = time.time() - t0
                            if prog > 0.02:
                                vals["eta"] = round(el / prog - el, 1)
                        self._set(j, **vals); last_push = time.time()
                rc = p.wait()
                Path(j["log_path"] + ".pid").unlink(missing_ok=True)
                if j["id"] in self.cancelled:
                    self._set(j, status="cancelled", finished=now(), message="cancelled"); return
                if rc == 3 and rounds < 500:          # "not finished -- run again (it resumes)"
                    log.write("(resuming: the tool asked to be run again)\n"); continue
                if rc != 0:
                    tail = self.log_tail(j["log_path"], 6)
                    raise RuntimeError(f"exit code {rc}: {tail[-1] if tail else ''}")
                break
        if j["step"] == "groups":
            snapshot_latest_groups((j.get("params") or {}).get("ctx", {}).get("W") or "")
        if j["step"] in ("groups", "lipsync", "scene_edit", "use_scene"):
            try:
                show, ep, _ = self.episode_context(j["episode_id"])
                storage.publish_outputs(self.db, show, ep, [], work_dir=ep["work_dir"], log=lambda m: None)
            except Exception:
                pass
        self._set(j, status="done", progress=1, finished=now(), eta=0,
                  message=f"done in {time.time() - t0:.0f} s" + (f" ({rounds} rounds)" if rounds > 1 else ""))

    def _worker_cmd(self, j, cmd, defer_wait=True):
        """Run this command on a rented machine when the step is in CLOUD_STEPS. The caller marks the job done.
        -> True when it ran there. -> 'watch' when the RunPod id is stored and the tick will finish it."""
        if not (cloud.enabled_for(j["step"]) or cloud.claimed_by_stretch(j["step"])):
            return False
        show, ep, _ = self.episode_context(j["episode_id"])
        with open(j["log_path"], "a", encoding="utf-8") as f:
            def log(msg):
                f.write(str(msg).rstrip() + "\n"); f.flush()
            self._set(j, message="sending the files to a rented machine")
            def prog(done, total, info):
                self._set(j, message=cloud.step_wait_message("this step", info))
            res = cloud.run_command(self.db, show, ep, j["step"], cmd, cfg, log=log, on_progress=prog,
                                    timeout=cfg.step_max_seconds or 7200, kind=cloud.kind_for(j["step"]),
                                    release_log=j["log_path"], defer_wait=defer_wait)
            if isinstance(res, dict) and res.get("pending"):
                self._save_cloud_watch(j, res["watch"])
                self._set(j, message="this step: waiting for a free machine")
                return "watch"
        return True

    def _run_cmd_cloud(self, j, cmd):
        """The same step, on a rented machine (dubstudio/cloud.py). The command is the one this machine would have
        run; only the paths differ. Its log is written to the job's log file, so the screens look the same."""
        t0 = time.time()
        show, ep, _ = self.episode_context(j["episode_id"])
        need = cloud.required_work_files(j["step"])
        if need and not self._wait_for_work_files(j, need):
            return
        with open(j["log_path"], "a", encoding="utf-8") as f:
            def log(msg):
                f.write(str(msg).rstrip() + "\n"); f.flush()

            def prog(done, total, info):
                self._set(j, message=cloud.step_wait_message("this step", info))

            self._set(j, message="sending the files to a rented machine")
            res = cloud.run_command(self.db, show, ep, j["step"], self._expand(cmd) + self._smooth_args(j), cfg,
                                    log=log, on_progress=prog,
                                    timeout=cfg.step_max_seconds or 7200, kind=cloud.kind_for(j["step"]),
                                    release_log=j["log_path"], defer_wait=True)
        if isinstance(res, dict) and res.get("pending"):
            self._save_cloud_watch(j, res["watch"])
            self._set(j, message="this step: waiting for a free machine")
            return
        if res.get("rc") == 3:                             # "not finished -- run again (it resumes)"
            return self._run_cmd_cloud(j, cmd)
        if j["step"] == "groups":
            snapshot_latest_groups(ep["work_dir"])
        self._set(j, status="done", progress=1, finished=now(), eta=0,
                  message=f"done on a rented machine in {time.time() - t0:.0f} s")

    def _jobs_by_step(self, j):
        """One row per step. A leftover waiting duplicate must not hide a finished copy (WBT 101 run 8)."""
        rows = self.db.q("SELECT * FROM jobs WHERE episode_id=? AND run=? ORDER BY ord",
                         (j["episode_id"], j["run"]))
        out = {}
        for x in rows:
            prev = out.get(x["step"])
            if prev is None:
                out[x["step"]] = x
            elif prev["status"] in DONE:
                continue
            elif x["status"] in DONE:
                out[x["step"]] = x
        return out

    @staticmethod
    def _work_has(work, rel):
        p = Path(work) / rel
        if p.is_file():
            return True
        if p.is_dir():
            try:
                next(p.iterdir())
                return True
            except StopIteration:
                return False
        return False

    def _missing_work(self, work, rels):
        return [n for n in (rels or []) if not self._work_has(work, n)]

    def _work_dir_for(self, j):
        w = (j.get("params") or {}).get("ctx", {}).get("W")
        if w:
            return Path(w)
        ep = self.db.one("SELECT work_dir FROM episodes WHERE id=?", (j["episode_id"],))
        return Path((ep or {}).get("work_dir") or "")

    def _work_ready_to_start(self, j):
        """True when this step may start. If a previous step in this run is supposed to have written
        files we need, wait until those files are here (fetch from R2) instead of failing on the worker."""
        need = list(cloud.required_work_files(j["step"]))
        if j["step"] == "analyze":
            need = list(dict.fromkeys([*need, *cloud.required_work_files("match")]))
        by = {row["step"]: row["status"] for row in self.db.q(
            "SELECT step, status FROM jobs WHERE episode_id=? AND run=?", (j["episode_id"], j["run"]))}
        # Only wait for a file when the step that writes it exists in this run and is already done.
        need = [n for n in need if cloud.FILE_PRODUCER.get(n) in by and by[cloud.FILE_PRODUCER[n]] in DONE]
        if not need:
            return True
        work = self._work_dir_for(j)
        missing = self._missing_work(work, need)
        if not missing:
            return True
        now_ts = time.time()
        first = j["id"] not in self._file_wait_at
        if now_ts - self._file_wait_at.get(j["id"], 0) >= 5:
            self._file_wait_at[j["id"]] = now_ts
            try:
                show, ep, _ = self.episode_context(j["episode_id"])
                storage.fetch_work_files(show, ep, force=True)
            except Exception:
                pass
            missing = self._missing_work(work, need)
            if not missing:
                return True
            if not first:
                self._retry_missing_producers(j, missing, by)
        self._set(j, message="waiting for " + ", ".join(missing) + " from the previous step")
        return False

    def _retry_missing_producers(self, j, missing, by):
        """Previous step said done but its file is gone: run that step again. Do not start the later step empty."""
        for rel in missing:
            prod = cloud.FILE_PRODUCER.get(rel)
            if not prod or by.get(prod) not in DONE:
                continue
            row = self.db.one(
                "SELECT id, attempt FROM jobs WHERE episode_id=? AND run=? AND step=?",
                (j["episode_id"], j["run"], prod))
            if not row or (row.get("attempt") or 0) >= 3:
                continue
            stamp = (row["id"], row.get("attempt") or 0)
            if stamp in self._retried_producer:
                continue
            self._retried_producer.add(stamp)
            self.retry(row["id"])
            self._set(j, message=f"waiting for {rel}: running {prod} again")

    def _wait_for_work_files(self, j, rels, timeout=1800):
        """Hold this running job until these work files exist. -> False if cancelled."""
        work = self._work_dir_for(j)
        show, ep, _ = self.episode_context(j["episode_id"])
        t0 = time.time()
        while not self.stop.is_set():
            if j["id"] in self.cancelled:
                self._set(j, status="cancelled", finished=now(), message="cancelled")
                return False
            missing = self._missing_work(work, rels)
            if not missing:
                return True
            try:
                storage.fetch_work_files(show, ep, force=True)
            except Exception:
                pass
            missing = self._missing_work(work, rels)
            if not missing:
                return True
            if time.time() - t0 > timeout:
                raise RuntimeError("waiting for " + ", ".join(missing)
                                   + " from the previous step (not on this box or in R2 yet)")
            self._set(j, message="waiting for " + ", ".join(missing) + " from the previous step")
            time.sleep(2.0)
        return False

    def _wait_for_step(self, j, step):
        """True when `step` is already finished. Do not sleep here: a wait-loop holds Running for hours
        (IMTS FR-DE 320: manifest waited for lip_merge while merge stayed waiting). The tick starts this
        job again when the dependency is done."""
        if j["id"] in self.cancelled:
            self._set(j, status="cancelled", finished=now(), message="cancelled")
            return False
        other = self.db.one("SELECT status FROM jobs WHERE episode_id=? AND run=? AND step=?",
                            (j["episode_id"], j["run"], step))
        if not other or other["status"] in DONE:
            return True
        if other["status"] in ("failed", "cancelled", "blocked"):
            raise RuntimeError(f"{step} did not finish ({other['status']})")
        self._set(j, status="waiting", progress=0,
                  message=f"waiting for {step} before renting a machine")
        return False

    def _mark_visit(self, jobs, message):
        """Mark the visit's jobs done, leaves first, so a dependent cannot start in the gap."""
        for sj in reversed(jobs):
            self._set(sj, status="done", progress=1, finished=now(), eta=0, message=message)

    def _run_lips(self, j):
        """Lip opening and the merge, on the one CPU that already has the scan. The merge is a JSON join."""
        if not self._wait_for_work_files(j, cloud.required_work_files("lips")):
            return
        t0 = time.time()
        by = self._jobs_by_step(j)
        named = [("lip_mesh", self._expand((j["params"] or {})["cmd"]))]
        to_mark = [j]
        merge = by.get("lip_merge")
        if merge and merge["status"] not in DONE:
            cmd = (merge["params"] or {}).get("cmd")
            if cmd:
                named.append(("lip_merge", self._expand(cmd)))
                to_mark.append(merge)
        self._send_visit(j, "lips", named, to_mark, t0, "lip mesh on one rented machine")

    def _proxy_visit_cmds(self, j, assets):
        """Same ffmpeg the website used to send alone, so preview rides the matching CPU after Whisper."""
        work = Path(((j.get("params") or {}).get("ctx") or {}).get("W") or "")
        src = assets.get("src_video") or ""
        dub = assets.get("dub_audio")
        cmds = [("proxy", ["ffmpeg", "-v", "error", "-y", "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?",
                           "-vf", "scale=-2:'min(540,ih)'", "-c:v", "libx264", "-preset", "veryfast", "-crf", "27",
                           "-pix_fmt", "yuv420p", "-force_key_frames", "expr:gte(t,n_forced*0.5)",
                           "-c:a", "aac", "-b:a", "96k", "-ac", "2", "-movflags", "+faststart",
                           str(work / timeline.PROXY)])]
        if dub:
            cmds.append(("proxy", ["ffmpeg", "-v", "error", "-y", "-i", str(dub), "-map", "0:a:0", "-c:a", "aac",
                                   "-b:a", "192k", "-ar", "48000", "-movflags", "+faststart",
                                   str(work / timeline.DUB_PREVIEW)]))
        return cmds

    def _sharpness_visit_cmd(self, j):
        work = Path(((j.get("params") or {}).get("ctx") or {}).get("W") or "")
        tool = cloud.stage_sharpness_tool(work)
        py = getattr(cfg, "pipeline_python", None) or "{py}"
        return ("sharpness", [py, str(tool), "--video", str(work / timeline.PROXY),
                              "--out", str(work / timeline.SHARPNESS)])

    def _translate_visit_cmd(self, j, cmd):
        """Google first, Claude for leftover sentences. 429 must not fail the matching visit."""
        work = Path(((j.get("params") or {}).get("ctx") or {}).get("W") or "")
        wrapper = cloud.stage_translate_fallback(work)
        py = getattr(cfg, "pipeline_python", None) or "{py}"
        return ("translate", [py, str(wrapper)] + list(cmd))

    @staticmethod
    def _dynamic_srt_args(cmd):
        return [str(c) for c in (cmd or []) if str(c).endswith("_dynamic.srt")]

    @classmethod
    def _translate_needs_dynsrt(cls, j):
        """HIH / dynamic-strip shows: English cards are translated from *_dynamic.srt, which
        exists only after review. Packing that on the match visit FileNotFound IMTSITDE 36–43."""
        if not j:
            return False
        if "dynsrt" in (j.get("needs") or []):
            return True
        cmd = (j.get("params") or {}).get("cmd") or []
        return bool(cls._dynamic_srt_args(cmd))

    def _match_already_finished(self, j):
        """True when a leftover match retry would have nothing to send (render/check already passed)."""
        rows = {x["step"]: x["status"] for x in self.db.q(
            "SELECT step, status FROM jobs WHERE episode_id=? AND run=?",
            (j["episode_id"], j["run"]))}
        return rows.get("check") in DONE or rows.get("publish") in DONE or rows.get("render") in DONE

    def _match_visit_has_work(self, j):
        """False when a match visit would bounce immediately (Whisper done, story-beat still blocking)."""
        by = self._jobs_by_step(j)
        beat_ok = self._story_beat_allows(j)
        for step in cloud.SCRIPT_CHAIN:
            sj = by.get(step)
            if not sj or sj["status"] in DONE:
                continue
            if step in ("analyze", "merged", "translate") and not beat_ok:
                continue
            if step in ("merged", "proxy", "sharpness"):
                return True, beat_ok
            cmd = (sj["params"] or {}).get("cmd")
            if not cmd:
                continue
            if self._dynamic_srt_args(self._expand(cmd)):
                continue
            return True, beat_ok
        return False, beat_ok

    def _park_story_beat_gate(self, j):
        """Story-beat is a person gate (same as Check matching): needs_input, not a processing slot."""
        sj = self._jobs_by_step(j).get("story_beat")
        if not sj or sj.get("status") in ("skipped", "needs_input", "running"):
            return
        work = ((j.get("params") or {}).get("ctx") or {}).get("W")
        if not work:
            work = ((sj.get("params") or {}).get("ctx") or {}).get("W")
        data = story_beat.load(work) if work else None
        msg = story_beat.warning_message(data) if data else "waiting for story-beat before analyze"
        item = None
        if data and data.get("matching_pct") is not None:
            item = f"{data.get('matching_pct')}/{data.get('unmatching_pct')}"
        vals = {"status": "needs_input", "message": msg}
        if item:
            vals["item"] = item
        self._set(sj, **vals)

    def _story_beat_allows(self, j):
        """Analyze only after the story-beat gate is done (ok, or the user said make the matching part).

        Job status `done` is not enough: IMTS 261 had story_beat marked done with
        proceed=False, matching ran the whole dub, then Check matching stopped on the missing half.
        """
        by = self._jobs_by_step(j)
        sj = by.get("story_beat")
        if not sj:
            return True
        if sj.get("status") not in DONE | {"needs_input"}:
            return False
        # Rematch-from-analyze skips story_beat ("matching already ran"). That is not a veto.
        if sj.get("status") == "skipped":
            return True
        # Retry / rerun-from analyze already incremented attempt. The editor asked for matching
        # again; do not empty the visit because an old story-beat file still says proceed=False.
        if (j.get("attempt") or 0) >= 1:
            return True
        work = ((j.get("params") or {}).get("ctx") or {}).get("W")
        return bool(work and story_beat.allows_analyze(work))

    def _run_match(self, j):
        """Whisper through matching, then preview, sharpness, translation, on one CPU.
        The decision pause stays on the website."""
        t0 = time.time()
        show, ep, assets = self.episode_context(j["episode_id"])
        by = self._jobs_by_step(j)
        named, to_mark = [], []
        beat_ok = self._story_beat_allows(j)
        for step in cloud.SCRIPT_CHAIN:
            sj = by.get(step)
            if not sj or sj["status"] in DONE:
                continue
            if step in ("analyze", "merged", "translate") and not beat_ok:
                continue
            if step == "merged":
                named.append(("merged", list(cloud.MERGED_CMD)))
                to_mark.append(sj)
                continue
            if step == "proxy":
                named.extend(self._proxy_visit_cmds(sj, assets))
                to_mark.append(sj)
                continue
            if step == "sharpness":
                named.append(self._sharpness_visit_cmd(sj))
                to_mark.append(sj)
                continue
            cmd = (sj["params"] or {}).get("cmd")
            if not cmd:
                continue
            expanded = self._expand(cmd)
            # Any Whisper/match command that still points at the post-review
            # dynamic SRT must wait. Translate is the usual case; keep it
            # off this visit even if a leftover file is sitting in work/.
            if self._dynamic_srt_args(expanded):
                continue
            if step == "translate":
                named.append(self._translate_visit_cmd(sj, expanded))
            else:
                named.append((step, expanded))
            to_mark.append(sj)
        if not named:
            rows = {x["step"]: x["status"] for x in self.db.q(
                "SELECT step, status FROM jobs WHERE episode_id=? AND run=?",
                (j["episode_id"], j["run"]))}
            if rows.get("check") in DONE or rows.get("publish") in DONE or rows.get("render") in DONE:
                self._set(j, status="done", progress=1, finished=now(),
                          message="matching already finished; leftover retry had no steps")
                return
            if not beat_ok:
                self._park_story_beat_gate(j)
                self._set(j, status="waiting", progress=0,
                          message="waiting for story-beat before analyze")
                return
            raise RuntimeError("the match visit has no steps to run (story-beat may be blocking analyze)")
        first = named[0][0]
        need = [] if first in ("mksrt_dub", "mksrt_src") else cloud.required_work_files(first)
        if need and not self._wait_for_work_files(j, need):
            return
        self._send_visit(j, "match", named, to_mark, t0, "script through matching on one rented machine")

    def _run_cut(self, j):
        """The mapping sheet through the shot library, on one CPU, after the decisions and the lip scan.

        mkdec is first: it checks the decisions and does not need a video. Captions, when this episode has
        them, ride along because they only read the source video. The face map is not here."""
        if not self._wait_for_step(j, "lip_merge"):
            return
        if not self._wait_for_work_files(j, cloud.required_work_files("cut")):
            return
        t0 = time.time()
        by = self._jobs_by_step(j)
        work = Path(j["params"]["ctx"]["W"])
        spec = self._write_spec(work)
        named = [("mkdec", [str(cfg.pipeline_python), str(cfg.scripts / "mkdec.py"), str(work), str(spec)])]
        to_mark = []
        if j["step"] in ("lipsync", "groups"):
            try:
                show, ep, _ = self.episode_context(j["episode_id"])
                storage.fetch_work_files(show, ep, force=True, need_files=("rows.json", "manifest.json"))
            except Exception:
                pass
        have_rows = (work / "rows.json").is_file()
        have_manifest = (work / "manifest.json").is_file()
        for step in cloud.CUT_CHAIN:
            sj = by.get(step)
            if not sj:
                continue
            cmd = (sj["params"] or {}).get("cmd")
            if not cmd:
                continue
            done = sj["status"] in DONE
            if done and sj["id"] != j["id"]:
                if step == "sheet" and not have_rows:
                    pass
                elif step == "manifest" and not have_manifest:
                    pass
                else:
                    continue
            named.append((step, self._expand(cmd)))
            to_mark.append(sj)
        cap = by.get("captions")
        if cap and cap["status"] not in DONE | ACTIVE:
            cmd = (cap["params"] or {}).get("cmd")
            if cmd:
                named.append(("captions", self._expand(cmd)))
                to_mark.append(cap)
        if not any(sj["id"] == j["id"] for sj in to_mark):
            raise RuntimeError("the cut has no steps to run")
        self._send_visit(j, "cut", named, to_mark, t0, "the cut on one rented machine")

    def _send_visit(self, j, name, named, to_mark, t0, progress, timeout=None):
        show, ep, _ = self.episode_context(j["episode_id"])
        # Disk cleanup removes old work folders, logs included (BTR DE motion 1-31 at sheet).
        Path(j["log_path"]).parent.mkdir(parents=True, exist_ok=True)
        with open(j["log_path"], "a", encoding="utf-8") as f:
            def log(msg):
                f.write(str(msg).rstrip() + "\n"); f.flush()

            def prog(done, total, info):
                self._set(j, message=cloud.step_wait_message(progress, info))

            fresh = self.db.one("SELECT status FROM jobs WHERE id=?", (j["id"],))
            if not fresh or fresh.get("status") != "running":
                log("pack aborted before send")
                return
            self._set(j, message=f"sending {name} to one rented machine")
            res = cloud.run_chain(self.db, show, ep, named, cfg, log=log, on_progress=prog,
                                  timeout=timeout or cfg.step_max_seconds or 7200, name=name,
                                  release_log=j["log_path"], defer_wait=True)
        if isinstance(res, dict) and res.get("pending"):
            # Keeping an IN_PROGRESS ticket must not drop back_work from the first send
            # (BOD ep2: reap then KeyError 'back_work' and the row sat running).
            watch = dict(((j.get("params") or {}).get("cloud_watch") or {}))
            watch.update(res["watch"])
            watch["to_mark"] = [sj["id"] for sj in to_mark]
            watch["visit_name"] = name
            self._save_cloud_watch(j, watch)
            self._set(j, message=f"{name}: waiting for a free machine")
            return
        if res.get("rc") == 3:
            if name == "match":
                return self._run_match(j)
            if name == "lips":
                return self._run_lips(j)
            if name == "scene":
                ctx = (j["params"] or {}).get("ctx") or {}
                return self._run_scene_visit(j, Path(ctx["W"]), ctx["library_dir"])
            if name in ("tail", "render_tail"):
                return self._run_cloud_tail(j)
            return self._run_cut(j)
        want = cloud.produced_work_files(name)
        if name == "match":
            ran = {n for n, _ in named}
            want = []
            if ran & {"sentences_src", "words_src", "mksrt_src"}:
                want.append("sentences_src.json")
            if ran & {"sentences_dub", "words_dub", "mksrt_dub"}:
                want.append("sentences_dub.json")
            if "analyze" in ran:
                want.extend(["prep.json", cloud.CONFIG])
        missing = self._missing_work(ep["work_dir"], want)
        if missing:
            try:
                storage.fetch_work_files(show, ep, force=True)
            except Exception:
                pass
            missing = self._missing_work(ep["work_dir"], want)
        if missing:
            raise RuntimeError(f"{name} finished without " + ", ".join(missing)
                               + " — not marking later steps done")
        msg = f"done on one rented machine in {time.time() - t0:.0f} s ({', '.join(n for n, _ in named)})"
        self._mark_visit(to_mark, msg)

    def _scene_sheet_argv(self, j, show, ep):
        """The scene-edit sheet command. Slowfix already wrote the xlsx; the old EDL sheet is only for sceneedit.py."""
        ctx = j["params"]["ctx"]
        out = ctx["name_scene_sheet"]
        W = Path(ctx.get("W") or ep.get("work_dir") or "")
        slow_xlsx = W / "scene_slowfix" / "scene_edit.xlsx"
        if slow_xlsx.is_file():
            cmd = ["{py}", "-c",
                   "import os, shutil, sys\n"
                   "src, dest = sys.argv[1], sys.argv[2]\n"
                   "os.makedirs(os.path.dirname(dest) or '.', exist_ok=True)\n"
                   "shutil.copy(src, dest)\n"
                   "print('scene-edit sheet', dest)\n",
                   str(slow_xlsx), out]
            return cmd, out
        edl = Path(ctx.get("scene_dir") or (W / "scene")) / "scene_manifest.edl.json"
        if edl.is_file():
            en = ctx.get("en_srt_burn") or ctx["name_en_srt"]
            cmd = ["{py}", str(cfg.scene_dir / "sceneedit_sheet.py"),
                   str(edl),
                   str(Path(ctx["library_dir"]) / "broll_library.json"),
                   en, out, f"{show['code'].upper()} ep{ep['number']}: scene edit"]
            return cmd, out
        # New flow never writes the EDL. Packing sceneedit_sheet.py FileNotFound the
        # whole render tail (KOTU 34) after the videos were already cut.
        cmd = ["{py}", "-c", "print('scene-edit sheet skipped: no slowfix xlsx and no EDL')\n"]
        return cmd, out

    @staticmethod
    def _groups_review_argv(out):
        """Point config.json at the sheet `check` looks for. Paths are filled in on the worker."""
        return ["{py}", "-c",
                "import json,sys\n"
                "p,g=sys.argv[1],sys.argv[2]\n"
                "c=json.load(open(p,encoding='utf-8'))\n"
                "c['groups_review']=g\n"
                "json.dump(c,open(p,'w'),indent=1)\n",
                "{WORK}/config.json", out]

    def _tail_closing(self, show, ep, by):
        """After the subtitle burns, on the same machine: the scene-edit sheet, then the final check.

        The check reads the videos and the sheet. `qc` asks Claude, so it stays off this visit unless
        CLOUD_AI is on. -> (commands, jobs to mark done)"""
        named, mark = [], []
        sj = by.get("scene_sheet")
        if sj and sj["status"] not in DONE:
            cmd, out = self._scene_sheet_argv(sj, show, ep)
            named.append(("scene_sheet", self._expand(cmd)))
            named.append(("groups_review", self._expand(self._groups_review_argv(out))))
            mark.append(sj)
        qj = by.get("qc")
        if cloud.ai_key_allowed() and qj and qj["status"] not in DONE and (qj["params"] or {}).get("cmd"):
            named.append(("qc", self._cmd_without_en_subs("qc", self._expand(qj["params"]["cmd"]))))
            mark.append(qj)
        cj = by.get("check")
        if cj and cj["status"] not in DONE and (cj["params"] or {}).get("cmd"):
            if not cloud.ai_key_allowed() or not qj or qj["status"] in DONE or qj in mark:
                named.append(("point_translation", self._expand(self._point_translation_cmd())))
                named.append(("check", self._cmd_without_en_subs("check", self._expand(cj["params"]["cmd"]))))
                mark.append(cj)
        return named, mark

    @staticmethod
    def _point_translation_cmd():
        """Put `translation.out` back on config.json if a later unpack wiped it (TAB EP31)."""
        return ["{py}", "-c",
                "import glob, json, os, shutil\n"
                "p = '/work/config.json'\n"
                "c = json.load(open(p, encoding='utf-8'))\n"
                "cands = []\n"
                "cur = (c.get('translation') or {}).get('out')\n"
                "if cur: cands.append(cur)\n"
                "for d in ('/out', '/work'):\n"
                "    cands += glob.glob(os.path.join(d, '*english*.srt'))\n"
                "    cands.append(os.path.join(d, 'english_translation_original.srt'))\n"
                "for key in ('sheet_out', 'clean_final'):\n"
                "    q = c.get(key)\n"
                "    if q: cands += glob.glob(os.path.join(os.path.dirname(q), '*english*.srt'))\n"
                "src = next((x for x in cands if x and os.path.isfile(x)), '')\n"
                "if src:\n"
                "    want = (c.get('translation') or {}).get('out') or src\n"
                "    dest = os.path.abspath(want)\n"
                "    if os.path.abspath(src) != dest:\n"
                "        os.makedirs(os.path.dirname(dest) or '.', exist_ok=True)\n"
                "        shutil.copy(src, dest)\n"
                "    c.setdefault('translation', {})['out'] = dest\n"
                "    print('translated SRT', c['translation']['out'])\n"
                "else:\n"
                "    print('translated SRT not next to the videos')\n"
                "maps = []\n"
                "q = c.get('sheet_out')\n"
                "if q: maps.append(q)\n"
                "for d in ('/out', '/work'):\n"
                "    maps += glob.glob(os.path.join(d, '*_mapping.xlsx'))\n"
                "mp = next((x for x in maps if x and os.path.isfile(x)), '')\n"
                "if mp:\n"
                "    c['sheet_out'] = os.path.abspath(mp)\n"
                "    print('mapping sheet', c['sheet_out'])\n"
                "else:\n"
                "    print('mapping sheet not next to the videos')\n"
                "json.dump(c, open(p, 'w'), indent=1)\n"]

    @staticmethod
    def _clean_master_cmd():
        """Point the config at the clean video bookends just wrote.

        When the episode has no opening and no ending, bookends copies the render and records it as
        clean_final, and leaves clean_nofx alone. Transitions trusts clean_nofx first, even when that
        file is not on the machine."""
        return ["{py}", "-c",
                "import json, os, sys\n"
                "p, w = sys.argv[1], sys.argv[2]\n"
                "c = json.load(open(p, encoding='utf-8'))\n"
                "src_v = os.path.abspath(c.get('src_video') or '')\n"
                "def ok(x):\n"
                "    if not x or not os.path.isfile(x): return False\n"
                "    a = os.path.abspath(x)\n"
                "    if a.startswith('/files/'): return False\n"
                "    if src_v and a == src_v: return False\n"
                "    return True\n"
                "cands = [os.path.join(w, 'clean_noglow.mp4'), c.get('clean_final') or '',\n"
                "         c.get('video_out') or '', c.get('clean_nofx') or '']\n"
                "src = next((x for x in cands if ok(x)), '')\n"
                "if not src:\n"
                "    raise SystemExit('no clean master after bookends')\n"
                "want = os.path.abspath(os.path.join(w, 'clean_noglow.mp4'))\n"
                "if os.path.abspath(src) != want:\n"
                "    import shutil\n"
                "    shutil.copyfile(src, want)\n"
                "    src = want\n"
                "c['clean_nofx'] = src\n"
                "c['clean_final'] = src\n"
                + (
                    "c['opening_s'] = 0\n"
                    "c['ending_s'] = 0\n"
                    "c['ending_src_s'] = None\n"
                    if envfile.skip_bookends() else ""
                )
                + "json.dump(c, open(p, 'w'), indent=1)\n"
                "print('clean master', c['clean_nofx'])\n",
                "{WORK}/config.json", "{WORK}"]

    @staticmethod
    def _cmd_without_en_subs(step, cmd):
        """Drop the English-subtitle master from an already-planned qc/check command."""
        if not envfile.skip_en_subs() or not cmd:
            return list(cmd)
        out = [c for c in cmd if not (isinstance(c, str) and c.endswith("_final_en_subs.mp4"))]
        if step == "check":
            if "--expect-subs" in out:
                i = out.index("--expect-subs")
                if i + 1 < len(out):
                    out[i + 1] = "1"
            else:
                out += ["--expect-subs", "1"]
        return out

    def _skip_en_subs_job(self, by):
        if not envfile.skip_en_subs():
            return
        sj = by.get("subs_en")
        if sj and sj["status"] not in DONE:
            self._set(sj, status="skipped", progress=1, finished=now(),
                      message="English subtitle video skipped")
            fresh = self.db.one("SELECT * FROM jobs WHERE id=?", (sj["id"],))
            if fresh:
                by["subs_en"] = fresh

    def _skip_bookends_job(self, by):
        if not envfile.skip_bookends():
            self._restore_bookends_job(by)
            return
        sj = by.get("bookends")
        if sj and sj["status"] not in DONE:
            self._set(sj, status="skipped", progress=1, finished=now(),
                      message="opening/ending skipped")
            fresh = self.db.one("SELECT * FROM jobs WHERE id=?", (sj["id"],))
            if fresh:
                by["bookends"] = fresh

    def _restore_bookends_job(self, by):
        """Put Opening back when the skip flag is off and this run has not rendered yet.

        The skip marked bookends done-as-skipped as soon as the episode started, even
        before render. Those rows must wait again or the next render would keep the
        skip. A run that already rendered stays as it is."""
        sj = by.get("bookends")
        if not sj or sj.get("status") != "skipped":
            return
        if (sj.get("message") or "") != "opening/ending skipped":
            return
        render = by.get("render") or {}
        # Only a render that has not started. A failed or parked render must stay
        # where it is, or Opening would start a tail with no finished cut.
        if render.get("status") != "waiting":
            return
        pack = ((by.get("mksrt_dub") or {}).get("params") or {}).get("cloud_watch") or {}
        covered = pack.get("covered") or []
        if covered and "bookends" not in covered:
            return
        self._set(sj, status="waiting", progress=0, started=None, finished=None, message="")
        fresh = self.db.one("SELECT * FROM jobs WHERE id=?", (sj["id"],))
        if fresh:
            by["bookends"] = fresh

    @staticmethod
    def _file_from_before(path, show=None, ep=None):
        """True when a previous-step file is on this box or already in R2 (worker can GET it)."""
        p = Path(path)
        try:
            if p.is_file():
                return True
        except OSError:
            pass
        if not (show and ep and storage.configured()):
            return False
        name = p.name
        rel = name
        work = ep.get("work_dir")
        if work:
            try:
                rel = p.resolve().relative_to(Path(work).resolve()).as_posix()
            except (ValueError, OSError):
                rel = name
        for key in (storage.work_key(show, ep, rel), storage.out_key(show, ep, name)):
            try:
                if storage.head(key):
                    return True
            except Exception:
                continue
        return False

    def _tail_from(self, step, work, show=None, ep=None):
        """Where a render-tail retry has to start.

        A failed visit does not send the videos back, so retrying Transitions alone arrives on an empty
        machine and bookends has not run there. Rebuild from the render, or from bookends if the render
        is already on disk or in the cloud."""
        work = Path(work)
        has_groups = self._file_from_before(work / "video_groups_nosubs.mp4", show, ep)
        has_clean = self._file_from_before(work / "clean_noglow.mp4", show, ep)
        if step in ("check", "qc", "scene_sheet", "dynsrt"):
            return "render"
        if step in ("verify", "bookends", "trans_plan", "transitions", "subs_dub", "subs_en") and not has_groups:
            return "render"
        if step in ("trans_plan", "transitions", "subs_dub", "subs_en") and not has_clean:
            return "render" if envfile.skip_bookends() else "bookends"
        return step

    def _tail_commands(self, j, by, work):
        """The commands for this visit, starting early enough that the clean master exists on that machine."""
        show = ep = None
        if j.get("episode_id") and hasattr(self, "episode_context"):
            try:
                show, ep, _ = self.episode_context(j["episode_id"])
            except Exception:
                pass
        start = self._tail_from(j["step"], work, show, ep)
        named, to_mark, started = [], [], False
        for step in cloud.CHAIN:
            sj = by.get(step)
            if not sj:
                continue
            if step == start or sj["id"] == j["id"]:
                started = True
            if not started:
                continue
            cmd = (sj["params"] or {}).get("cmd")
            if not cmd:
                continue
            if step == "bookends" and envfile.skip_bookends():
                continue
            if step == "transitions":
                named.append(("clean_master", self._clean_master_cmd()))
            # English burn needs the Google SRT on /out. Translate often wrote it; a retry after a
            # failed unpack does not, so find and copy it before subs_en opens the path.
            if step == "subs_en":
                if envfile.skip_en_subs():
                    continue
                named.append(("point_translation", self._expand(self._point_translation_cmd())))
            packed = self._expand(cmd)
            if envfile.skip_en_subs():
                packed = self._cmd_without_en_subs(step, packed)
            if step == "render" and smooth.on(show):
                # before the review stop is passed the edit list on this disk can be an older one: only the link goes along
                packed = packed + smooth.render_args(self.db, show, ep, final=(by.get("review") or {}).get("status") in DONE)
            named.append((step, packed))
            to_mark.append(sj)
        # The automatic cut (no B-roll, fast lines still fast) is rendered first, then the scene edit
        # overwrites video_out so verify still checks the finished picture.
        if any(n == "render" for n, _ in named) and (Path(work) / "manifest_groups.auto.json").is_file():
            extra = self._before_picture_cmds(by, show, ep)
            if extra:
                at = next(i for i, (n, _) in enumerate(named) if n == "render")
                named[at:at] = extra
        return named, to_mark

    def _before_picture_cmds(self, by, show=None, ep=None):
        """Render manifest_groups.auto.json beside the finished video, then drop its segment cache.

        That list is the cut after matching and groups, before the scene edit adds B-roll and trims
        fast lines. The segment pieces are only needed to build this one file."""
        render = ((by.get("render") or {}).get("params") or {}).get("cmd") or []
        trans = ((by.get("transitions") or {}).get("params") or {}).get("cmd") or []
        if "render" not in render or "--out" not in trans:
            return []
        clean = trans[trans.index("--out") + 1]
        out = clean.replace("_final_clean.mp4", "_before.mp4")
        if self._file_from_before(out, show, ep):
            return []
        py = render[0]
        picture = self._expand(list(render) + ["--manifest", "manifest_groups.auto.json", "--out", out])
        drop = self._expand([py, "-c",
                             "import json, os, shutil\n"
                             "shutil.rmtree('/work/segs_groups.auto', True)\n"
                             "for n in ('silent_groups.auto.mp4', 'concat_groups.auto.txt'):\n"
                             "    p = '/work/' + n\n"
                             "    if os.path.isfile(p):\n"
                             "        os.remove(p)\n"
                             "cfgp = '/work/config.json'\n"
                             "if os.path.isfile(cfgp):\n"
                             "    c = json.load(open(cfgp, encoding='utf-8'))\n"
                             "    c['manifest'] = 'manifest_groups.json'\n"
                             "    c.pop('video_out', None)\n"
                             "    c.pop('video_manifest', None)\n"
                             "    json.dump(c, open(cfgp, 'w'), indent=1)\n"])
        return [("before_render", picture), ("before_cleanup", drop)]

    def _run_cloud_tail(self, j):
        """render → verify → bookends → transitions → both subtitle burns, on ONE rented machine.

        Each of those reads the previous step's multi-GB video, so one step per machine cannot work
        (docs/09 §8). Dynamic cards, the transition plan, the scene-edit sheet, QC and the final check
        stay on that machine too so Render never looks for the three videos on its own disk."""
        if self._tail_already_finished(j):
            self._close_leftover_render(j)
            return
        t0 = time.time()
        show, ep, _ = self.episode_context(j["episode_id"])
        jobs = self.db.q("SELECT * FROM jobs WHERE episode_id=? AND run=? ORDER BY ord",
                         (j["episode_id"], j["run"]))
        by = {x["step"]: x for x in jobs}
        self._skip_en_subs_job(by)
        self._skip_bookends_job(by)

        work = (j["params"] or {}).get("ctx", {}).get("W") or ep["work_dir"]
        if not Path(work, "config.json").exists() or not Path(work, "manifest_groups.json").exists():
            Path(j["log_path"]).parent.mkdir(parents=True, exist_ok=True)
            with open(j["log_path"], "a", encoding="utf-8") as f:
                storage.fetch_work_files(show, ep, log=lambda m: (f.write(str(m).rstrip() + "\n"), f.flush()),
                                         force=True)
        ctx = (j["params"] or {}).get("ctx") or {}
        for key in ("en_srt_burn", "name_en_srt"):
            path = ctx.get(key)
            if not path:
                continue
            got = storage.ensure_out_local(show, ep, Path(path).name, dest=path) if storage.configured() else None
            if got and Path(got).is_file():
                break
            if Path(path).is_file():
                break
            for cand in Path(work).glob("*english*.srt"):
                Path(path).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(cand, path)
                break
        named, to_mark = self._tail_commands(j, by, work)
        dyn = by.get("dynsrt")
        if dyn and dyn["status"] not in DONE and (dyn["params"] or {}).get("cmd"):
            named.insert(0, ("dynsrt", self._expand(dyn["params"]["cmd"])))
            to_mark.insert(0, dyn)
        tr = by.get("translate")
        if tr and tr["status"] not in DONE and self._translate_needs_dynsrt(tr) and (tr["params"] or {}).get("cmd"):
            item = self._translate_visit_cmd(tr, self._expand(tr["params"]["cmd"]))
            at = next((i + 1 for i, (n, _) in enumerate(named) if n == "dynsrt"), 0)
            named.insert(at, item)
            to_mark.insert(min(at, len(to_mark)), tr)
        if any(n in ("subs_en", "render", "dynsrt") for n, _ in named):
            extra, extra_jobs = self._tail_closing(show, ep, by)
            named.extend(extra)
            to_mark.extend(extra_jobs)
        if not named:
            raise RuntimeError("the render tail has no commands to send")

        with open(j["log_path"], "a", encoding="utf-8") as f:
            def log(msg):
                f.write(str(msg).rstrip() + "\n"); f.flush()

            def prog(done, total, info):
                self._set(j, message=cloud.step_wait_message("render tail", info))

            self._set(j, message="sending the render tail to one rented machine")
            res = cloud.run_chain(self.db, show, ep, named, cfg, log=log, on_progress=prog,
                                  timeout=cfg.step_max_seconds or 7200, release_log=j["log_path"],
                                  defer_wait=True)
        if isinstance(res, dict) and res.get("pending"):
            watch = dict(res["watch"])
            watch["to_mark"] = [sj["id"] for sj in to_mark]
            watch["visit_name"] = "render_tail"
            self._save_cloud_watch(j, watch)
            self._set(j, message="render tail: waiting for a free machine")
            return
        if res.get("rc") == 3:
            return self._run_cloud_tail(j)
        msg = f"done on one rented machine in {time.time() - t0:.0f} s ({', '.join(n for n, _ in named)})"
        self._mark_visit(to_mark, msg)
        self._copy_chain_logs(j["log_path"], to_mark)

    def _copy_chain_logs(self, chain_log, jobs):
        """The visit writes one log. Copy each `=== step ===` section into that job's log so check/qc
        Deliverables can read FINAL CHECK PASSED from the check job after a rented-machine tail."""
        try:
            text = Path(chain_log).read_text(encoding="utf-8", errors="replace")
        except Exception:
            return
        by_name, cur, buf = {}, "_head", []
        for ln in text.splitlines():
            m = re.match(r"^=== ([a-z_]+) ===\s*$", ln)
            if m:
                by_name[cur] = "\n".join(buf)
                cur, buf = m.group(1), [ln]
            else:
                buf.append(ln)
        by_name[cur] = "\n".join(buf)
        for sj in jobs or []:
            chunk = by_name.get(sj["step"])
            if not chunk:
                continue
            p = Path(sj["log_path"])
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                with open(p, "a", encoding="utf-8") as f:
                    f.write(chunk.rstrip() + "\n")
            except Exception:
                continue

    @staticmethod
    def _parse_progress(line, dur):
        for pat in PROG_PATTERNS:
            m = pat.search(line)
            if m and int(m.group(2)):
                return int(m.group(1)) / int(m.group(2))
        m = PIECE_PAT.search(line)
        if m and int(m.group(2)):
            return int(m.group(1)) / int(m.group(2))
        if dur:
            m = TIME_PAT.search(line)
            if m:
                return float(m.group(2)) / float(dur)
        return None

    @staticmethod
    def log_tail(path, n=40):
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                return f.read().splitlines()[-n:]
        except FileNotFoundError:
            return []

    @staticmethod
    def final_check_result(jobs):
        """Whether the package check passed, and the OK/BAD/FINAL lines.

        The render tail writes those lines into the *render* job log (`=== check ===`), not the check
        job's own file. Looking only at check.log then shows a red empty banner on a finished episode."""
        by = {j["step"]: j for j in jobs or []}
        tails = []
        for step, n in (("check", 80), ("render", 150)):
            j = by.get(step)
            if not j or not j.get("log_path"):
                continue
            tails.extend(Runner.log_tail(j["log_path"], n))
        lines = [ln for ln in tails if ln.startswith(("OK ", "BAD", "FINAL"))]
        if any("FINAL CHECK PASSED" in ln for ln in tails):
            return {"passed": True, "lines": lines[-20:]}
        if any("FINAL CHECK FAILED" in ln for ln in tails):
            return {"passed": False, "lines": lines[-20:]}
        return {"passed": None, "lines": lines[-20:]}

    # ---------- internal steps ----------
    # ---------- the three storage steps (docs/09 §3): get the files, put the results back, clean up ----------
    def _fn_fetch_inputs(self, j):
        """Small inputs can land here. Masters stay in R2 when a CPU factory is on (workers GET them).

        The website used to download every episode's video before lip/Whisper — that filled the disk."""
        show, ep, _ = self.episode_context(j["episode_id"])
        todo = storage.inputs_to_fetch(self.db, ep) if storage.configured() else []
        factory = cloud.available("cpu")
        skipped = []
        if factory:
            keep, skipped = [], []
            for a in todo:
                if a.get("kind") in storage.MEDIA_KINDS and a.get("r2_key"):
                    skipped.append(a)
                else:
                    keep.append(a)
            todo = keep
            missing = []
            for a in skipped:
                if not storage.head(a["r2_key"]):
                    missing.append(a.get("name") or Path(a.get("path") or "?").name)
            if missing:
                raise RuntimeError("not in the cloud: " + ", ".join(missing) + " — Retry this step, not Process again")
        if not todo:
            msg = "masters stay in R2; workers will get them" if skipped else "the files are here already"
            self._set(j, status="done", progress=1, finished=now(), message=msg)
            return
        total = sum(a["size"] or 0 for a in todo) or 1
        done_bytes = [0]; last = [0.0]

        def prog(kind, got, size):
            if time.time() - last[0] > 0.5:
                last[0] = time.time()
                self._set(j, progress=round(min((done_bytes[0] + got) / total, 1), 4),
                          message=f"getting {kind} ({(done_bytes[0] + got) / 1e6:.0f} of {total / 1e6:.0f} MB)")
        with open(j["log_path"], "a") as f:
            def log(m):
                f.write(m + "\n"); f.flush()
            for a in todo:
                storage.fetch_inputs(self.db, show, ep, kinds=[a["kind"]], log=log, on_progress=prog)
                done_bytes[0] += a["size"] or 0
        extra = f"; {len(skipped)} master(s) left in R2" if skipped else ""
        self._set(j, status="done", progress=1, finished=now(),
                  message=f"{len(todo)} file(s) brought down ({total / 1e6:.0f} MB){extra}")

    def _fn_publish(self, j):
        """The delivered files (and the small work files) go up to R2."""
        show, ep, _ = self.episode_context(j["episode_id"])
        if not storage.configured():
            self._set(j, status="skipped", progress=1, finished=now(), message="cloud storage is off")
            return
        with open(j["log_path"], "a") as f:
            out = storage.publish_outputs(self.db, show, ep, deliver.deliverables(show, ep, None),
                                          user_id=show.get("owner_id"), log=lambda m: f.write(m + "\n"))
        self._set(j, status="done", progress=1, finished=now(),
                  message=f"{out['uploads']} files to the cloud, {out['work_files']} work files kept")

    def _fn_cleanup(self, j):
        """Free the machine for the next episode: the files that came from R2 are deleted again."""
        show, ep, _ = self.episode_context(j["episode_id"])
        if not storage.configured():
            self._set(j, status="skipped", progress=1, finished=now(), message="cloud storage is off")
            return
        blocked = storage.blocking_failed_uploads(self.db, ep["id"])
        if blocked:
            for row in blocked:
                storage.retry_upload(self.db, row["id"])
            storage.start_worker(self.db)
            self._set(j, message=f"retrying {len(blocked)} latest failed upload(s) once")
        waiting = self.db.one("SELECT COUNT(*) AS n FROM uploads WHERE episode_id=? AND status IN ('waiting','sending')",
                              (ep["id"],))
        for _ in range(600):                      # the files must be up there before the local ones go
            if not (waiting or {}).get("n"):
                break
            time.sleep(1)
            waiting = self.db.one("SELECT COUNT(*) AS n FROM uploads WHERE episode_id=? AND status IN ('waiting','sending')",
                                  (ep["id"],))
            self._set(j, message=f"waiting for {waiting['n']} file(s) to finish going up")
        blocked = storage.blocking_failed_uploads(self.db, ep["id"])
        if blocked:
            names = ", ".join(sorted({(r.get("kind") or r.get("name") or "?") for r in blocked}))
            raise RuntimeError(
                f"{len(blocked)} latest upload(s) still failed ({names}): nothing was deleted. "
                "Retry those uploads, then Retry cleanup — do not Process again")
        missing = storage.masters_missing_from_cloud(show, ep)
        if missing:
            storage.queue_uploads(self.db, show, ep, deliver.deliverables(show, ep, None),
                                  user_id=show.get("owner_id"))
            raise RuntimeError(
                f"{len(missing)} master video(s) not in the cloud yet ({', '.join(missing)}): "
                "nothing was deleted. The upload is queued — Retry cleanup when it finishes")
        with open(j["log_path"], "a") as f:
            out = storage.clean_scratch(self.db, ep, keep_work=not envfile.flag("CLEAN_WORK", False),
                                        log=lambda m: f.write(m + "\n"))
        self._set(j, status="done", progress=1, finished=now(), message=f"{out['freed'] / 1e9:.2f} GB freed")

    def _fn_lip_scan_cloud(self, j):
        """The lip scan on rented machines: the episode is split into pieces that scan side by side and come back
        as the same `lips_nets` files the local step writes (proved identical to this Mac: docs/03, 2026-11-01)."""
        from . import cloud
        existing = ((j.get("params") or {}) or {}).get("cloud_watch") or {}
        if existing.get("mode") == "lip_scan" and existing.get("ids"):
            n = int(existing.get("n_pieces") or len(existing.get("ids")) or 8)
            done = len(existing.get("collected") or [])
            self._set(j, message=cloud.step_wait_message(
                f"{done} of {n} pieces",
                {"waiting": len(existing["ids"]), "done": done, "total": n}))
            return
        show, ep, assets = self.episode_context(j["episode_id"])
        dur = assets.get("_dur_src_video")
        if not dur:
            raise RuntimeError("the source video's length is not known yet (the ingest step measures it)")
        with open(j["log_path"], "a") as f:
            def log(m):
                f.write(m + "\n"); f.flush()

            def progress(done, total, info):
                self._set(j, progress=round(done / max(total, 1), 3),
                          message=cloud.step_wait_message(f"{done} of {total} pieces", info))
            out = cloud.lip_scan(self.db, show, ep, float(dur), log=log, on_progress=progress,
                                 release_log=j["log_path"], defer_wait=True)
        if isinstance(out, dict) and out.get("pending"):
            self._save_cloud_watch(j, out["watch"])
            n = int((out.get("watch") or {}).get("n_pieces") or 8)
            self._set(j, message=cloud.step_wait_message(
                f"0 of {n} pieces", {"waiting": n, "done": 0, "total": n}))
            return
        if not self._work_has(ep["work_dir"], "lips_nets/ranges.json"):
            try:
                storage.fetch_work_files(show, ep, force=True)
            except Exception:
                pass
        if not self._work_has(ep["work_dir"], "lips_nets/ranges.json"):
            raise RuntimeError("lip scan finished without lips_nets/ranges.json; not starting lip mesh or face map")
        self._set(j, status="done", progress=1, finished=now(),
                  message=f"{out['files']} pieces scanned on {out['pieces']} machines in {out['seconds']:.0f} s")

    def _fn_ingest(self, j):
        ep_id = j["episode_id"]; problems = []
        rows = self.db.q("SELECT * FROM assets WHERE episode_id=? AND role='input'", (ep_id,))
        for k, a in enumerate(rows):
            self._set(j, progress=k / max(len(rows), 1), message=f"checking {Path(a['path']).name}")
            info, probs = scan.check_asset(a["kind"], a["path"])
            # R2 fallback is for "file not on this box". Do not wipe a real probe
            # problem (KOTU Black 18: local/R2 video has duration but no audio).
            if probs and not Path(a["path"]).exists() and a.get("r2_key") and storage.configured():
                head = storage.head(a["r2_key"])
                old = a.get("probe") if isinstance(a.get("probe"), dict) else {}
                if head and old.get("duration"):
                    info, probs = {"size": head.get("size") or a.get("size"), "probe": old,
                                   "fingerprint": a.get("fingerprint"), "mtime": a.get("mtime")}, []
                elif head:
                    url = storage.presign(a["r2_key"], 600)
                    info, probs = scan.check_asset(a["kind"], a["path"], url=url)
                    if info and not info.get("size"):
                        info["size"] = head.get("size")
                else:
                    probs = [f"{a['kind']}: not on this box and not in the cloud"]
            problems += probs
            if info:
                self.db.update("assets", a["id"], size=info.get("size") or a.get("size"),
                               fingerprint=info.get("fingerprint") or a.get("fingerprint"),
                               mtime=info.get("mtime") or a.get("mtime"), probe=info.get("probe") or a.get("probe"))
        with open(j["log_path"], "a") as f:
            f.write("\n".join(problems or ["all input files readable"]) + "\n")
        if problems:
            raise RuntimeError("; ".join(problems))
        self._set(j, status="done", progress=1, finished=now(), message=f"{len(rows)} files checked")

    def _fn_proxy(self, j):
        a = self.db.one("SELECT path, probe FROM assets WHERE episode_id=? AND kind='src_video' AND role='input'",
                        (j["episode_id"],))
        dur = ((a or {}).get("probe") or {}).get("duration") if isinstance((a or {}).get("probe"), dict) else None
        work = j["params"]["ctx"]["W"]; last = [0.0]
        out = Path(work) / timeline.PROXY
        d = self.db.one("SELECT path FROM assets WHERE episode_id=? AND kind='dub_audio' AND role='input'", (j["episode_id"],))
        # enabled_for("proxy") is False when proxy rides the match visit, so the old
        # gate fell through to ffmpeg on Render. Masters are not on this disk (P1) →
        # "No such file" on /app/output/library/work/…/src_video/….mp4 (WBT 103).
        if cloud.enabled_for("proxy") or cloud.claimed_by_stretch("proxy"):
            # The website server has no ffmpeg. Same flags as timeline.make_proxy / dub_preview.
            if not out.exists():
                self._worker_cmd(j, ["ffmpeg", "-v", "error", "-y", "-i", a["path"], "-map", "0:v:0", "-map", "0:a:0?",
                                     "-vf", "scale=-2:'min(540,ih)'", "-c:v", "libx264", "-preset", "veryfast", "-crf", "27",
                                     "-pix_fmt", "yuv420p", "-force_key_frames", "expr:gte(t,n_forced*0.5)",
                                     "-c:a", "aac", "-b:a", "96k", "-ac", "2", "-movflags", "+faststart", str(out)],
                                 defer_wait=False)
            dub_out = Path(work) / timeline.DUB_PREVIEW
            if d and not dub_out.exists():
                self._worker_cmd(j, ["ffmpeg", "-v", "error", "-y", "-i", d["path"], "-map", "0:a:0", "-c:a", "aac",
                                     "-b:a", "192k", "-ar", "48000", "-movflags", "+faststart", str(dub_out)],
                                 defer_wait=False)
            if d:
                # Masters stay in R2. Do not stat the local path — that is what failed WBT 101–104
                # after ffmpeg already ran on the rented machine.
                pth = Path(d["path"])
                if pth.is_file():
                    st = pth.stat()
                    timeline.record_dub_preview(work, d["path"], st.st_size, st.st_mtime)
                else:
                    row = self.db.one(
                        "SELECT size, mtime FROM assets WHERE episode_id=? AND kind='dub_audio' AND role='input'",
                        (j["episode_id"],)) or {}
                    timeline.record_dub_preview(work, d["path"], row.get("size"), row.get("mtime"))
            show, ep, _ = self.episode_context(j["episode_id"])
            def _in_cloud(rel):
                try:
                    return bool(storage.head(storage.work_key(show, ep, rel)))
                except Exception:
                    return False
            if not out.exists() and not _in_cloud(timeline.PROXY):
                raise RuntimeError("the preview copy did not come back from the rented machine")
            if d and not dub_out.exists() and not _in_cloud(timeline.DUB_PREVIEW):
                raise RuntimeError("the dub preview copy did not come back from the rented machine")
            p = out if out.exists() else Path(work) / timeline.PROXY
        else:
            def prog(x):
                if time.time() - last[0] > 0.5:
                    last[0] = time.time(); self._set(j, progress=round(x, 4), message=f"making the preview copy {x:.0%}")
            with open(j["log_path"], "a") as f:
                p = timeline.make_proxy(work, a["path"], dur, prog, log=lambda m: f.write(m + "\n"))
                if d:                                      # the editor's exact copy of the dub audio
                    timeline.dub_preview(work, d["path"], log=lambda m: f.write(m + "\n"))
        if storage.configured():                           # so an editor on another machine can play this episode
            show, ep, _ = self.episode_context(j["episode_id"])
            storage.mirror(show, ep, timeline.PROXY, background=False)
            storage.mirror(show, ep, timeline.DUB_PREVIEW, background=False)
        self._set(j, status="done", progress=1, finished=now(), message=f"{p.name} ready")

    def _fn_sharpness(self, j):
        work = j["params"]["ctx"]["W"]
        a = self.db.one("SELECT path FROM assets WHERE episode_id=? AND kind='src_video' AND role='input'", (j["episode_id"],))
        video = timeline.proxy_path(work) or a["path"]
        out = Path(work) / timeline.SHARPNESS
        tool = Path(timeline.__file__).with_name("sharpness_tool.py")
        cmd = [str(cfg.pipeline_python), str(tool), "--video", str(video), "--out", str(out)]
        ran = self._worker_cmd(j, cmd)
        if ran == "watch":
            return
        if not ran:
            with open(j["log_path"], "a") as f:
                timeline.make_sharpness(work, video, cfg.pipeline_python, log=lambda m: f.write(m + "\n"))
        self._set(j, status="done", progress=1, finished=now(), message="sharpness measured")

    def ensure_steps(self, ep_id):
        """The latest run gets the steps today's plan has and it lacks (e.g. transitions put on cuts in the editor), and
        a step today's plan no longer has is skipped; needs and order follow the plan."""
        run = self.latest_run(ep_id)
        if not run:
            return
        show, ep, assets = self.episode_context(ep_id)
        ctx, plan = pipeline_steps.plan(show, ep, assets)
        jobs = {j["step"]: j for j in self.db.q("SELECT * FROM jobs WHERE episode_id=? AND run=?", (ep_id, run))}
        ADDABLE = {"transitions", "notes"}   # an old run only gains transitions + run notes here (never e.g. a lip scan)
        plan = [st for st in plan if st["step"] in jobs or st["step"] in ADDABLE]
        names = [st["step"] for st in plan]
        for k, st in enumerate(plan):
            prm = {"cmd": st["cmd"], "fn": st["fn"], "label": st["label"], "duration": st["duration"], "ai": st.get("ai", False),
                   "ctx": ctx}
            needs = st["needs"]
            if st["step"] in jobs and not all(n in names for n in needs):
                needs = jobs[st["step"]]["needs"] or []          # e.g. groups of an old run without a lip scan
            if st["step"] in jobs:
                prm = self._keep_runtime_params(jobs[st["step"]], prm)
                self.db.update("jobs", jobs[st["step"]]["id"], ord=k, needs=needs, params=prm)
            else:
                self.db.insert("jobs", episode_id=ep_id, run=run, step=st["step"], ord=k, status="waiting", needs=needs,
                               resource=st["resource"], params=prm, created=now(),
                               log_path=str(Path(ep["work_dir"]) / "logs" / f"run{run}_{k:02d}_{st['step']}.log"))
        for step, j in jobs.items():
            if step != "transitions":
                continue                     # only transitions come and go with the editor's choices
            if step not in names and j["status"] not in ("done", "skipped"):
                self.db.update("jobs", j["id"], status="skipped", message="not needed any more", needs=[])
            elif step not in names:
                self.db.update("jobs", j["id"], needs=[])

    def refresh_pending(self, ep_id):
        """Today's commands for every step of the latest run that has not run yet (e.g. edited subtitles)."""
        run = self.latest_run(ep_id)
        ids = [j["id"] for j in self.db.q("SELECT id FROM jobs WHERE episode_id=? AND run=? AND status IN "
                                          "('waiting','blocked','cancelled')", (ep_id, run))]
        self._refresh_params(ids, ep_id)

    def _fn_translate(self, j):
        """The pipeline's translate (Google). If it fails and the AI gateway is set up, Claude translates the
        sentences Google left (translate --export-todo -> translate_ai -> translate --engine file --import)."""
        show, ep, _ = self.episode_context(j["episode_id"])
        W = Path((j.get("params") or {}).get("ctx", {}).get("W") or ep["work_dir"])
        if not self._wait_for_work_files(j, ["config.json"]):
            return
        if not (W / "config.json").is_file():
            with open(j["log_path"], "a", encoding="utf-8") as log:
                storage.fetch_work_files(show, ep, log=lambda m: (log.write(str(m).rstrip() + "\n"), log.flush()),
                                         force=True)
        try:
            self._run_cmd(j); return
        except RuntimeError as ex:
            if j["id"] in self.cancelled:
                raise
            from . import ai
            if not ai.available():
                raise RuntimeError(f"{ex} -- Google translation failed and no AI key is set; import an English SRT "
                                   "on the S2 track in the editor, or retry later") from None
            first = str(ex)
        from .pipeline import translate_ai
        cmd = self._expand(j["params"]["cmd"])
        arg = lambda k: cmd[cmd.index(k) + 1] if k in cmd else None
        W = Path(arg("--work")); todo, filled = W / "translate_todo.tsv", W / "translate_ai.tsv"
        with open(j["log_path"], "a", encoding="utf-8") as log:
            say = lambda m: (log.write(m + "\n"), log.flush(), self._set(j, message=m[-300:]))
            say(f"Google translation failed ({first[-160:]}); translating with the AI instead")
            def run(extra):
                full = cmd + extra
                log.write("\n$ " + " ".join(full) + "\n"); log.flush()
                if not (W / "config.json").is_file():
                    storage.fetch_work_files(show, ep, log=say, force=True)
                # This image has dubstitch.py, so the old path ran Google's fallback on Render without
                # config.json (WBT 101–109). Keep the fallback on a rented machine when the file is gone.
                if (not (W / "config.json").is_file()) or not (cfg.scripts / "dubstitch.py").is_file():
                    ran = self._worker_cmd(j, full)
                    if ran == "watch":
                        return
                    if not ran:
                        raise RuntimeError("translate needs config.json and the pipeline scripts; Retry after they are in R2")
                    return
                p = subprocess.run(full, cwd=self._local_cwd(), capture_output=True, text=True)
                log.write(p.stdout + p.stderr); log.flush()
                if p.returncode != 0:
                    raise RuntimeError(f"translate {' '.join(extra)}: exit {p.returncode}: {(p.stdout + p.stderr).strip()[-200:]}")
            run(["--export-todo", str(todo)])
            n = translate_ai.fill_todo(todo, filled, arg("--sl") or "it", arg("--tl") or "en", log=say)
            run(["--engine", "file", "--import", str(filled)])
            say(f"translated {n} sentences with the AI (Google was not available)")
        self._set(j, status="done", progress=1, finished=now(), eta=0, message=f"done with the AI ({n} sentences; Google failed)")

    def _auto_ai(self, j, work):
        """Rows to decide and the AI is set up: Claude decides them now (once per matching result), so the episode
        goes on to the editor by itself. Any failure leaves the rows for the Check matching screen."""
        from . import ai
        from .pipeline import ai_match
        w = Path(work); miss = dec.missing(work)
        if not miss or not ai.available() or not (w / "prep.json").exists():
            return
        try:
            prev = json.loads((w / ai_match.AUTO).read_text())
            # A failed try writes the same file with an error. Only a finished one is skipped, so a deploy
            # that can now run the check does not leave the rows waiting.
            if (prev.get("prep_mtime") == (w / "prep.json").stat().st_mtime and not prev.get("error")
                    and prev.get("rows") is not None):
                return
        except Exception:
            pass
        ep = self.db.one("SELECT show_id FROM episodes WHERE id=?", (j["episode_id"],))
        labels = (self.db.one("SELECT profile FROM shows WHERE id=?", (ep["show_id"],))["profile"] or {}).get("labels") or "IT,US"
        self._set(j, status="running", message=f"Claude is matching {len(miss)} rows by meaning…")
        with open(j["log_path"], "a", encoding="utf-8") as log:
            say = lambda m: (log.write(m + "\n"), log.flush(), self._set(j, message=m[-300:]))
            try:
                from . import main as _main                      # the show's localisation sheet (one per show)
                r = ai_match.auto_match(w, lambda spec: dec.check_spec(w, spec, cfg.pipeline_python, cfg.scripts, labels), log=say,
                                        names_csv=_main.names_sheet_for(j["episode_id"]))
                say(f"AI matching done: {r['rows']} rows, {len(r['not_found'])} not found (red in the editor), "
                    f"{len(r['low'])} unsure (yellow)")
            except Exception as ex:
                (w / ai_match.AUTO).write_text(json.dumps({"at": time.time(), "prep_mtime": (w / "prep.json").stat().st_mtime,
                                                           "error": str(ex)[:500]}))
                say(f"AI matching did not work ({str(ex)[:200]}): the rows wait on Check matching")

    def _stale(self, j):
        """A waiting loop (decisions, review) belongs to one attempt of its step: after a cancel + retry, or once the
        step is finished, the old loop stops, so two loops never fight over one step."""
        cur = self.db.one("SELECT status, attempt FROM jobs WHERE id=?", (j["id"],))
        return not cur or (cur["attempt"] or 0) != (j["attempt"] or 0) or cur["status"] in ("done", "cancelled", "failed", "skipped")

    def _fn_story_beat(self, j):
        """After both sentence lists: pause if start/middle/end of the dub is not in this source video."""
        work = j["params"]["ctx"]["W"]
        if not self._wait_for_work_files(j, ["sentences_src.json", "sentences_dub.json"]):
            return
        existing = story_beat.load(work)
        if existing and (existing.get("ok") or existing.get("proceed")):
            self._set(j, status="done", progress=1, finished=now(),
                      message=story_beat.warning_message(existing))
            return
        chat = None
        try:
            from . import ai
            if ai.available():
                chat = lambda prompt: ai.chat(prompt, model="claude-sonnet-5-5", max_tokens=1200)
        except Exception:
            chat = None
        data = story_beat.check(work, chat=chat)
        try:
            show, ep, _ = self.episode_context(j["episode_id"])
            storage.put_file(story_beat.path(work), storage.work_key(show, ep, story_beat.FILE))
        except Exception:
            pass
        msg = story_beat.warning_message(data)
        with open(j["log_path"], "a", encoding="utf-8") as f:
            f.write(msg + "\n")
        if data.get("ok"):
            self._set(j, status="done", progress=1, finished=now(), message=msg)
            return
        self._set(j, status="needs_input", message=msg,
                  item=f"{data.get('matching_pct')}/{data.get('unmatching_pct')}")

    def _fn_decisions_gate(self, j):
        work = j["params"]["ctx"]["W"]
        show, ep, _ = self.episode_context(j["episode_id"])
        while not self.stop.is_set():
            if j["id"] in self.cancelled:
                self._set(j, status="cancelled", finished=now(), message="cancelled"); return
            if self._stale(j):
                return
            miss = dec.missing(work)
            if miss is None:
                # Not a person. prep.json / decisions.json are not on this box (R2-only factory).
                self._set(j, status="running",
                          message="fetching matching files from the cloud (not waiting for a person)")
                try:
                    storage.fetch_work_files(show, ep, force=True)
                except Exception:
                    pass
                time.sleep(1.0)
                continue
            if envfile.flag("DUBSTUDIO_AUTO_GATES", False):
                self._auto_ai(j, work)
                try:
                    dec.cover_flagged(work)
                except Exception:
                    pass
                miss = dec.missing(work)
            if miss == []:
                self._write_spec(work)
                try:
                    dec.resolve_overlaps(work)
                except Exception:
                    pass
                try:
                    for rel in ("decisions.json", "spec.py", "ai_auto.json", "prep.json",
                                "spec_ai.py", "ai_proposals.json", "spec_ai_failed.py"):
                        p = Path(work) / rel
                        if p.is_file():
                            storage.put_file(p, storage.work_key(show, ep, rel))
                except Exception:
                    pass
                if cloud.stretch("cut"):
                    # mkdec checks the decisions. It runs as the first command of the cut visit, on the
                    # rented machine: this server does not have the pipeline scripts.
                    self._set(j, status="done", progress=1, finished=now(),
                              message="every flagged row has a decision; the cut continues on one machine")
                    return
                n = self._mkdec(j, work)
                if ((j.get("params") or {}).get("cloud_watch") or {}).get("ids"):
                    return
                self._set(j, status="done", progress=1, finished=now(),
                          message=f"every flagged row has a decision (mkdec.py: {n})")
                return
            msg = f"{len(miss)} rows need a decision: import decisions or accept the automatic matches"
            cur = self.db.one("SELECT status, message FROM jobs WHERE id=?", (j["id"],))
            if cur["status"] != "needs_input" or cur["message"] != msg:
                self._set(j, status="needs_input", message=msg, item=str(len(miss or [])))
            time.sleep(1.0)

    def _write_spec(self, work):
        """Always rebuild spec.py from current sentences. An old spec after JP resplit fails mkdec."""
        w = Path(work)
        if (w / "prep.json").is_file() and (w / "decisions.json").is_file():
            dec.refresh_spec(w)
        spec = w / "spec.py"
        if not spec.exists():
            p = json.loads((w / "prep.json").read_text()); D = json.loads((w / "decisions.json").read_text())
            spec.write_text(dec.to_spec(p, D, "# Step 2 decisions (Dub Studio: imported or accepted)"))
        return spec

    def _mkdec(self, j, work):
        """Step 2 ends as the skill says: W/spec.py -> `mkdec.py W W/spec.py` -> decisions.json (every index checked
        against its text by the skill's own tool)."""
        w = Path(work); spec = self._write_spec(work)
        mkdec = cfg.scripts / "mkdec.py"
        ran = self._worker_cmd(j, [str(cfg.pipeline_python), str(mkdec), str(w), str(spec)])
        if ran == "watch":
            return "mkdec watching a rented machine"
        if ran:
            return "mkdec on a rented machine"
        if not mkdec.is_file():
            raise RuntimeError("mkdec.py is not on this machine")
        r = subprocess.run([str(cfg.pipeline_python), str(mkdec), str(w), str(spec)],
                           capture_output=True, text=True, cwd=self._local_cwd(), timeout=300)
        with open(j["log_path"], "a", encoding="utf-8") as log:
            log.write(f"$ mkdec.py {w} {spec}\n{r.stdout}{r.stderr}")
        if r.returncode:
            raise RuntimeError("mkdec.py refused the decisions: " + ((r.stderr or r.stdout).strip().splitlines() or ["?"])[-1][:300])
        return (r.stdout.strip().splitlines() or [""])[-1]

    def _fn_merged(self, j):
        """`merged.py W 95 > W/merged.txt`: the reading view. Always on this Mac — it is one script over
        prep.json. It only rides to the cloud as part of the match visit (`_run_match`). Sending it alone
        used to hang (TGS ep31: status stayed 'starting' while the work folder was packed for a rented machine)."""
        w = Path(j["params"]["ctx"]["W"])
        if not self._wait_for_work_files(j, ["prep.json"]):
            return
        if not (w / "prep.json").is_file():
            raise RuntimeError("cannot build the reading view: prep.json is not on this box or in the cloud. "
                               "Retry matching after that file is in R2 — do not Process again")
        merged = self._app_pipeline_script("merged.py")
        if not merged:
            raise RuntimeError("merged.py is not on this machine")
        r = subprocess.run([sys.executable, str(merged), str(w), "95"],
                           capture_output=True, text=True, cwd=self._local_cwd(), timeout=300)
        Path(j["log_path"]).parent.mkdir(parents=True, exist_ok=True)
        with open(j["log_path"], "a", encoding="utf-8") as log:
            log.write(f"$ merged.py {w} 95 > {w / 'merged.txt'}\n{r.stderr}")
        if r.returncode:
            raise RuntimeError("merged.py failed: " + ((r.stderr or "").strip().splitlines() or ["?"])[-1][:300])
        (w / "merged.txt").write_text(r.stdout, encoding="utf-8")
        self._set(j, status="done", progress=1, finished=now(), message=f"merged.txt: {r.stdout.count(chr(10))} lines")

    def _fn_run_notes(self, j):
        """The skill's `run_notes.md` in the output folder: inputs, decisions, lip scan, groups, final check, run times."""
        ep_id = j["episode_id"]; ctx = j["params"]["ctx"]; w = Path(ctx["W"]); out = Path(ctx["OUT"])
        ep = self.db.one("SELECT * FROM episodes WHERE id=?", (ep_id,))
        show = self.db.one("SELECT * FROM shows WHERE id=?", (ep["show_id"],))
        jobs = self.db.q("SELECT * FROM jobs WHERE episode_id=? AND run=? ORDER BY ord", (ep_id, j["run"]))
        L = [f"# {show['code']} ep{ep['number']} — run notes (Dub Studio, run {j['run']})", "",
             f"Written {time.strftime('%Y-%m-%d %H:%M')}.", "", "## Inputs"]
        for a in self.db.q("SELECT kind, path FROM assets WHERE episode_id=? AND role='input' ORDER BY kind", (ep_id,)):
            L.append(f"- {a['kind']}: `{a['path']}`")
        if (w / "names.csv").exists():
            L.append(f"- names for Whisper (from the localisation sheet): `{w / 'names.csv'}`")
        L += ["", "## Step 2 decisions"]
        try:
            D = json.loads((w / "decisions.json").read_text())
            L.append("- " + ", ".join(f"{k} {len(v)}" for k, v in D.items()))
        except Exception:
            L.append("- decisions.json not found")
        try:
            A = json.loads((w / "ai_auto.json").read_text())
            if A.get("rows") is not None:
                L.append(f"- Claude decided {A.get('rows')} rows; not found: {A.get('not_found') or []}; unsure: {A.get('low') or []}")
        except Exception:
            pass
        L += ["", "## Lip scan and groups"]
        for step in ("lip_gpu", "lip_mesh", "lip_merge", "lipsync", "groups"):
            jb = next((x for x in jobs if x["step"] == step), None)
            if jb:
                tail = [ln for ln in self.log_tail(jb["log_path"], 6) if ln.strip()][-2:]
                L.append(f"- {step}: {jb['status']}" + (f" — {' / '.join(t.strip()[:160] for t in tail)}" if tail else ""))
        L += ["", "## Final check"]
        chk = next((x for x in jobs if x["step"] == "check"), None)
        lines = self.log_tail(chk["log_path"], 60) if chk else []
        L += [f"- {ln}" for ln in lines if ln.startswith(("OK ", "BAD", "FINAL"))] or ["- (no check output)"]
        L += ["", "## Run times", "| step | status | time |", "|---|---|---|"]
        for x in jobs:
            t = f"{x['finished'] - x['started']:.0f} s" if x["started"] and x["finished"] else ""
            L.append(f"| {x['step']} | {x['status']} | {t} |")
        out.mkdir(parents=True, exist_ok=True)
        report = cfg.scripts / "run_report.py"
        if (w / "run_times.tsv").exists() and report.is_file():
            rt = out / f"{show['code'].lower()}_ep{ep['number']}_run_times.md"
            r = subprocess.run([str(cfg.pipeline_python), str(report), str(w), str(rt)],
                               capture_output=True, text=True, cwd=self._local_cwd(), timeout=120)
            if r.returncode == 0 and rt.exists():
                L += ["", "## Time and Claude cost of every step", "", rt.read_text(encoding="utf-8").strip()]
        (out / "run_notes.md").write_text("\n".join(L) + "\n", encoding="utf-8")
        self._set(j, status="done", progress=1, finished=now(), message=f"{out / 'run_notes.md'}")

    # ---------- the scene edit (docs/06; the same as run_episode.sh) ----------
    def _fn_scene_edit(self, j):
        """EP69-71 local scene edit: keep the grouping cut, Opus only fixes slow leftover units with ranked B-roll."""
        ctx = j["params"]["ctx"]; W = Path(ctx["W"]); LIB = ctx["library_dir"]
        g = W / "manifest_groups.json"
        keep = W / "manifest_groups.grouping.json"
        if g.exists() and not keep.exists():
            shutil.copy(g, keep)
        auto = W / "manifest_groups.auto.json"
        src_auto = keep if keep.exists() else g
        if src_auto.exists() and not auto.exists():
            shutil.copy(src_auto, auto)
        from . import config as config_mod
        PL = config_mod.cfg.scene_dir
        cmd = ["{py}", str(PL / "slowfix_edit.py"), str(W), str(LIB)]
        until = ctx.get("scene_until_s")
        env_extra = {}
        if until:
            env_extra["SLOWFIX_UNTIL"] = str(until)
        from . import cloud
        if not until and cloud.stretch("scene") and cloud.ai_key_allowed():
            return self._run_scene_visit(j, W, LIB)
        if env_extra:
            old = os.environ.get("SLOWFIX_UNTIL")
            os.environ["SLOWFIX_UNTIL"] = env_extra["SLOWFIX_UNTIL"]
            try:
                self._run_cmd(j, cmd, force_local=True)
            finally:
                if old is None:
                    os.environ.pop("SLOWFIX_UNTIL", None)
                else:
                    os.environ["SLOWFIX_UNTIL"] = old
        else:
            self._run_cmd(j, cmd, force_local=True)

    def _run_scene_visit(self, j, work, library):
        """Scene edit, apply the cut, fast trim — one CPU after the face map. Scripts travel with the job."""
        from . import cloud
        by = self._jobs_by_step(j)
        se = by.get("scene_edit")
        # Leftover fast_trim does not need lip nets on this box (IMTS DE 84/89–95).
        if se and se["status"] not in DONE:
            need = list(cloud.required_work_files("facemap"))
        else:
            need = ["manifest_groups.json"]
        if not self._wait_for_work_files(j, need):
            return
        t0 = time.time()
        script = cloud.stage_scene(work)
        named, to_mark = [], []
        if se and se["status"] not in DONE:
            named.append(("scene_edit", [str(cfg.pipeline_python), str(script), str(work), str(library)]))
            to_mark.append(se)
        use = by.get("use_scene")
        if use and use["status"] not in DONE:
            app_root = Path(work) / "_app"
            named.append(("use_scene", [
                str(cfg.pipeline_python), "-c",
                "import sys; sys.path.insert(0, sys.argv[1]); "
                "from dubstudio.pipeline.apply_scene import apply; "
                "n = apply(sys.argv[2]); "
                "print(f'the scene edit is the edit list: {n} pieces')",
                str(app_root), str(work)]))
            to_mark.append(use)
        ft = by.get("fast_trim")
        if ft and ft["status"] not in DONE and (ft["params"] or {}).get("cmd"):
            named.append(("fast_trim", self._expand(ft["params"]["cmd"])))
            to_mark.append(ft)
        if not named:
            raise RuntimeError("the scene visit has no leftover command")
        self._send_visit(j, "scene", named, to_mark, t0, "scene edit through fast trim on one rented machine")

    @staticmethod
    def use_scene(W):
        """Keep the automatic edit as manifest_groups.auto.json (once) and write the scene edit as manifest_groups.json,
        its last piece stretched to the end of the dub. Prefers scene_slowfix (EP69-71) over sceneedit.py."""
        W = str(W)
        grouping = f"{W}/manifest_groups.grouping.json"
        auto = f"{W}/manifest_groups.auto.json"
        if not os.path.exists(auto):
            src = grouping if os.path.exists(grouping) else f"{W}/manifest_groups.json"
            shutil.copy(src, auto)
        slow = f"{W}/scene_slowfix/manifest_slowfix.json"
        scene = f"{W}/scene/scene_manifest.json"
        src_scene = slow if os.path.exists(slow) else scene
        a = json.load(open(f"{W}/manifest_groups.auto.json")); s = json.load(open(src_scene))
        # Claude may leave a hole or a placeholder with no footage. If matching already had a clip there, use it
        # (TAB EP11/12: 26–32 s black after a "placeholder" piece). Matching-not-found stays a hole.
        from . import timeline as tlm
        s["segments"] = tlm.fill_scene_from_matching(s.get("segments") or [], a.get("segments") or [],
                                                     a["total_ms"])
        s["total_ms"] = a["total_ms"]
        if not s["segments"]:
            s["segments"] = list(a.get("segments") or [])
        L = s["segments"][-1]
        span = L["it_end_ms"] - L["it_start_ms"]
        # Claude writes seconds to 2 decimals (prompt is {T1:.2f}), so the last piece is often 1–10 ms
        # short or long of the dub. Stretch a short tail; trim a long one. Same speed either way.
        if span > 0 and abs(L["it_end_ms"] - a["total_ms"]) > 1:
            k = (a["total_ms"] - L["it_start_ms"]) / span
            L["us_end_ms"] = L["us_start_ms"] + (L["us_end_ms"] - L["us_start_ms"]) * k
            L["it_end_ms"] = a["total_ms"]
        json.dump(s, open(f"{W}/manifest_groups.json", "w"), indent=1, ensure_ascii=False)
        return len(s["segments"])

    def _fn_use_scene(self, j):
        ctx = j["params"]["ctx"]
        if cloud.stretch("scene") and cloud.ai_key_allowed():
            return self._run_scene_visit(j, Path(ctx["W"]), ctx.get("library_dir"))
        n = self.use_scene(ctx["W"])
        with open(j["log_path"], "a", encoding="utf-8") as f:
            f.write(f"{n} pieces\n")
        self._set(j, status="done", progress=1, finished=now(), message=f"the scene edit is the edit list: {n} pieces")

    def _fn_trans_plan(self, j):
        """scene_transitions.py (a transition at every clip switch except the cut INTO a B-roll), then the editor's own
        picks on cuts on top (none picked = exactly the pipeline's plan)."""
        self._run_cmd(j, j["params"]["cmd"])
        n = timeline.apply_editor_transitions(j["params"]["ctx"]["W"])
        if n:
            with open(j["log_path"], "a", encoding="utf-8") as f:
                f.write(f"the editor's own transitions on {n} cuts kept on top of the plan\n")
            self._set(j, message=f"plan made; the editor's own transitions on {n} cuts kept")

    def _fn_scene_sheet(self, j):
        """The scene-edit sheet in the output folder (and the review sheet `check` looks for)."""
        ctx = j["params"]["ctx"]; W = Path(ctx["W"])
        ep = self.db.one("SELECT * FROM episodes WHERE id=?", (j["episode_id"],))
        show = self.db.one("SELECT * FROM shows WHERE id=?", (ep["show_id"],))
        cmd, out = self._scene_sheet_argv(j, show, ep)
        slow_xlsx = W / "scene_slowfix" / "scene_edit.xlsx"
        if slow_xlsx.is_file():
            Path(out).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(slow_xlsx, out)
            Path(j["log_path"]).parent.mkdir(parents=True, exist_ok=True)
            with open(j["log_path"], "a", encoding="utf-8") as f:
                f.write(f"copied {slow_xlsx} -> {out}\n")
            self._set(j, status="done", progress=1, finished=now(), message=f"scene-edit sheet {out}")
        else:
            self._run_cmd(j, cmd)
        cp = W / "config.json"; c = json.load(open(cp)) if cp.exists() else {}
        c["groups_review"] = out                          # `check` looks for the review sheet here
        json.dump(c, open(cp, "w"), indent=1)

    def _smooth_args(self, j):
        """A render that runs on its own (not in a visit) gets the smoothed clips too. [] for every other step and show."""
        if j.get("step") != "render":
            return []
        try:
            show, ep, _ = self.episode_context(j["episode_id"])
            return smooth.render_args(self.db, show, ep)
        except Exception as ex:
            print("smooth:", ex)
            return []

    def _smooth_soon(self, j):
        """The edit list is ready: have its slow clips smoothed while the editor is opened. Called on every poll of the
        review stop; it only does something when the list on this disk is one it has not seen yet."""
        p = Path(((j.get("params") or {}).get("ctx") or {}).get("W") or "/none") / "manifest_groups.json"
        try:
            sig = hashlib.md5(p.read_bytes()).hexdigest()
        except OSError:
            sig = None
        seen = self.__dict__.setdefault("_smoothed_lists", {})
        if seen.get(j["episode_id"], "") == sig:
            return
        seen[j["episode_id"]] = sig

        def go():
            try:
                show, ep, _ = self.episode_context(j["episode_id"])
                if smooth.on(show):
                    if not (Path(ep["work_dir"]) / "manifest_groups.json").is_file():
                        storage.fetch_work_files(show, ep, force=True)
                    smooth.start(self.db, show, ep)              # the list on disk: the pipeline's, or the editor's last one
            except Exception as ex:
                print("smooth:", ex)
        threading.Thread(target=go, daemon=True).start()

    def _fn_review_gate(self, j):
        """Waits until Render is pressed, or auto-renders a first draft when there is no black gap."""
        work = j["params"]["ctx"]["W"]
        msg = "ready for review: open the editor, check the clips, then press Render"
        auto_tried = False
        self._smooth_soon(j)
        while not self.stop.is_set():
            if j["id"] in self.cancelled:
                self._set(j, status="cancelled", finished=now(), message="cancelled"); return
            if self._stale(j):
                return
            if timeline.take_render_request(work):
                self._set(j, status="done", progress=1, finished=now(), message="the editor pressed Render")
                return
            if not auto_tried:
                auto_tried = True
                if envfile.flag("DUBSTUDIO_AUTO_GATES", False):
                    try:
                        show, ep, _ = self.episode_context(j["episode_id"])
                        if not (Path(work) / "manifest_groups.json").is_file():
                            storage.fetch_work_files(show, ep, force=True)
                        if not (Path(work) / "decisions.json").is_file():
                            storage.fetch_work_files(show, ep, force=True)
                        v1 = timeline.build_v1(work)
                        fill = bool(v1 and timeline.needs_editor_fill(v1))
                        missing = dec.not_found_rows(work)
                        if v1 and not fill and not missing:
                            timeline.request_render(work, v1.get("version") or 1)
                            self._set(j, message="no gap and every row matched: first draft render started")
                            continue
                        if fill or missing:
                            why = (f"{len(missing)} rows have no matching footage" if missing and not fill
                                   else "black gap in the cut")
                            self._set(j, status="needs_input",
                                      message=f"{why}: fill it in the editor, then press Render")
                            self.db.update("episodes", j["episode_id"], status="review",
                                           queued=None, resume=None, updated=now())
                            bus.publish("episode_status", j["episode_id"], status="review")
                            self.start_next()
                    except Exception:
                        pass
            cur = self.db.one("SELECT status, message FROM jobs WHERE id=?", (j["id"],))
            held = cur.get("message") or ""
            if held.startswith("black gap") or "no matching footage" in held:
                time.sleep(1.0)
                continue
            if cur["status"] != "needs_input" or cur["message"] != msg:
                self._set(j, status="needs_input", message=msg)
            time.sleep(1.0)

    def _insert_missing_plan_jobs(self, ep_id, run):
        """A newer plan (e.g. sentences_dub) can be added to this run without Process from scratch."""
        show, ep, assets = self.episode_context(ep_id)
        ctx, plan = pipeline_steps.plan(show, ep, assets)
        have = {j["step"] for j in self.db.q("SELECT step FROM jobs WHERE episode_id=? AND run=?", (ep_id, run))}
        added = []
        for k, s in enumerate(plan):
            if s["step"] in have:
                continue
            self.db.insert("jobs", episode_id=ep_id, run=run, step=s["step"], ord=k, status="waiting",
                           needs=s["needs"], resource=s["resource"],
                           params={"cmd": s["cmd"], "fn": s["fn"], "label": s["label"], "duration": s["duration"],
                                   "ai": s.get("ai", False), "ctx": ctx},
                           log_path=str(Path(ep["work_dir"]) / "logs" / f"run{run}_{k:02d}_{s['step']}.log"),
                           created=now())
            added.append(s["step"])
        if "story_beat" in added:
            aj = self.db.one("SELECT * FROM jobs WHERE episode_id=? AND run=? AND step='analyze'",
                             (ep_id, run))
            sb = self.db.one("SELECT * FROM jobs WHERE episode_id=? AND run=? AND step='story_beat'",
                             (ep_id, run))
            if aj and aj["status"] in DONE | {"running"}:
                if sb and sb["status"] == "waiting":
                    self._set(sb, status="skipped", message="matching already ran on this run")
            elif aj and aj["status"] in ("waiting", "blocked"):
                needs = list(aj.get("needs") or [])
                if "story_beat" not in needs:
                    self.db.update("jobs", aj["id"], needs=needs + ["story_beat"])
        return added

    def rerun_from(self, ep_id, step):
        """Run `step` and every step after it again (in the latest run), e.g. render after an edit."""
        run = self.latest_run(ep_id)
        self._insert_missing_plan_jobs(ep_id, run)
        jobs = self.db.q("SELECT * FROM jobs WHERE episode_id=? AND run=?", (ep_id, run))
        by = {j["step"]: j for j in jobs}
        if step not in by:
            raise ValueError(f"this run has no step {step}")
        self._refresh_params([j["id"] for j in jobs], ep_id)
        jobs = self.db.q("SELECT * FROM jobs WHERE episode_id=? AND run=?", (ep_id, run))
        by = {j["step"]: j for j in jobs}
        todo = {step}; grew = True
        while grew:
            grew = False
            for j in jobs:
                if j["step"] not in todo and any(n in todo for n in (j["needs"] or [])):
                    todo.add(j["step"]); grew = True
        if any(by[s]["status"] in ACTIVE for s in todo):
            raise ValueError("these steps are running now")
        if todo & {"lipsync", "groups"}:
            _, ep, _ = self.episode_context(ep_id)
            drop_stale_edit_files(ep["work_dir"])
        ids = [by[s]["id"] for s in todo]
        self._refresh_params(ids, ep_id)
        for s in todo:
            j = by[s]; self.cancelled.discard(j["id"])
            self._set(j, status="waiting", attempt=(j["attempt"] or 0) + 1, progress=0, finished=None, message="")
        if self._room_for(ep_id):
            self.db.update("episodes", ep_id, status="processing", queued=None, resume=None, updated=now())
            bus.publish("episode_status", ep_id, status="processing")
            self.wake.set()
        else:
            self._park(ep_id)
        return sorted(todo, key=lambda s: by[s]["ord"])

    @staticmethod
    def _kill(p):
        try:
            os.killpg(os.getpgid(p.pid), signal.SIGTERM)
        except Exception:
            try:
                p.terminate()
            except Exception:
                pass
