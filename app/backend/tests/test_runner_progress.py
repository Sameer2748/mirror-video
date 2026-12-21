import threading
from pathlib import Path

from dubstudio.db import DB
from dubstudio.runner import Runner, NOISE, is_key_limit_error, visit_head


def test_scene_visit_head_is_leftover_fast_trim():
    chain = ("scene_edit", "use_scene", "fast_trim")
    rows = {"scene_edit": {"status": "done"}, "use_scene": {"status": "done"},
            "fast_trim": {"status": "waiting"}}
    assert visit_head(chain, rows) == "fast_trim"
    waiting = {s: {"status": "waiting"} for s in chain}
    assert visit_head(chain, waiting) == "scene_edit"


def test_progress_from_tool_lines():
    p = Runner._parse_progress
    assert abs(p("22:58:50 done 45-60 in 23 s (so far 71 s); free RAM 3.2 GB", 741) - 60 / 741) < 1e-9   # lipgpu
    assert abs(p("chunk 12.0-27.5s", 100) - 0.275) < 1e-9
    assert p("rendered 3/12", None) == 0.25
    assert p("nothing here", 100) is None


def test_the_decision_check_uses_a_worker_when_the_scripts_are_not_here(tmp_path, monkeypatch):
    """The website has no dubstitch.py. Claude's decisions still have to pass that check, on a rented machine."""
    import json
    from dubstudio.pipeline import decisions as dec
    prep = {"dub": [{"text": "Hallo", "start_ms": 0, "end_ms": 1000}],
            "src": [{"text": "Hello", "start_ms": 0, "end_ms": 1000}],
            "sim": [], "auto": {"0": {"src": 0, "kind": "DP match"}}}
    (tmp_path / "prep.json").write_text(json.dumps(prep))
    seen = {}

    def fake(work, spec, labels, counts_and_scratch=None, database=None, show=None, episode=None):
        seen["work"] = work
        seen["scratch"] = counts_and_scratch[0]
        return {"ok": True, "problems": [], "overlaps": [], "counts": counts_and_scratch[1], "log": ["0ms rows: []"]}

    monkeypatch.setattr(dec, "_check_on_worker", fake)
    got = dec.check_spec(tmp_path, 'C(0,"ok")\n', "python", tmp_path / "missing-scripts", "DE,US")
    assert got["ok"] and seen["work"] == tmp_path
    assert (seen["scratch"] / "prep.json").is_file()
    assert (seen["scratch"] / "decisions.json").is_file()


def test_retry_check_without_rerender_waits_for_translate_and_does_not_start_render(tmp_path, monkeypatch):
    """A tail that died on a missing English SRT must not render again. Translate first, then check."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="TAB", code="TAB", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=17, status="failed",
                    work_dir=str(tmp_path), output_dir=str(tmp_path))
    db.insert("jobs", episode_id=eid, run=1, step="translate", ord=1, status="waiting", needs=[], resource="cpu")
    db.insert("jobs", episode_id=eid, run=1, step="render", ord=2, status="failed", needs=[], resource="cpu")
    db.insert("jobs", episode_id=eid, run=1, step="qc", ord=3, status="blocked", needs=["render"], resource="cpu")
    db.insert("jobs", episode_id=eid, run=1, step="check", ord=4, status="blocked", needs=["qc"], resource="cpu")
    r = Runner(db)
    r._keep_awake = lambda on: None
    try:
        r.retry_check_without_rerender(eid)
        assert False, "should refuse until translate is done"
    except ValueError as ex:
        assert "translate" in str(ex)
    db.update("jobs", db.one("SELECT id FROM jobs WHERE step='translate'")["id"], status="done")
    out = r.retry_check_without_rerender(eid)
    assert out == {"retried": "check"}
    by = {j["step"]: j for j in db.q("SELECT * FROM jobs WHERE episode_id=?", (eid,))}
    assert by["render"]["status"] == "done"
    assert by["qc"]["status"] == "done"
    assert by["check"]["status"] == "waiting"
    assert db.one("SELECT status FROM episodes WHERE id=?", (eid,))["status"] == "processing"


def test_retry_of_a_running_render_cancels_then_requeues(tmp_path, monkeypatch):
    """Retry used to no-op while status=running, so zombie render tails could not be kicked."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="KOTU", code="KOTUFRUSSUBS", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=13, status="processing",
                    work_dir=str(tmp_path), output_dir=str(tmp_path))
    rid = db.insert("jobs", episode_id=eid, run=1, step="render", ord=1, status="running",
                    needs=[], resource="cpu", attempt=2, message="on a machine")
    db.insert("jobs", episode_id=eid, run=1, step="verify", ord=2, status="waiting",
              needs=["render"], resource="cpu")
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._room_for = lambda eid: False
    r.retry(rid)
    j = db.one("SELECT * FROM jobs WHERE id=?", (rid,))
    assert j["status"] == "waiting"
    assert (j["attempt"] or 0) >= 3


def test_abandon_scratch_run_retries_the_failed_step_of_the_previous_run(tmp_path, monkeypatch):
    """Process again after a failed render used to start lip-scan from zero. Drop that new run and
    retry the old render instead."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="TAB", code="TAB", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=17, status="processing",
                    work_dir=str(tmp_path), output_dir=str(tmp_path))
    db.insert("jobs", episode_id=eid, run=1, step="review", ord=1, status="done", needs=[], resource="none")
    rid = db.insert("jobs", episode_id=eid, run=1, step="render", ord=2, status="failed",
                    needs=["review"], resource="cpu", message="translated SRT missing")
    db.insert("jobs", episode_id=eid, run=1, step="transitions", ord=3, status="failed",
              needs=["render"], resource="cpu")
    db.insert("jobs", episode_id=eid, run=2, step="fetch", ord=0, status="done", needs=[], resource="cpu")
    db.insert("jobs", episode_id=eid, run=2, step="lip_gpu", ord=1, status="running",
              needs=["fetch"], resource="gpu")
    db.insert("jobs", episode_id=eid, run=2, step="render", ord=2, status="cancelled",
              needs=["lip_gpu"], resource="cpu")
    r = Runner(db)
    r._keep_awake = lambda on: None
    out = r.abandon_scratch_run(eid)
    assert out == {"restored_run": 1, "retried": "render"}
    assert r.latest_run(eid) == 1
    assert db.one("SELECT COUNT(*) AS n FROM jobs WHERE episode_id=? AND run=2", (eid,))["n"] == 0
    assert db.one("SELECT status FROM jobs WHERE id=?", (rid,))["status"] == "waiting"
    assert db.one("SELECT status FROM episodes WHERE id=?", (eid,))["status"] == "processing"


def test_leftover_check_row_closes_when_final_check_already_passed(tmp_path, monkeypatch):
    """BOD ep3: CHAIN OK and masters in R2, check still 'on this episode's CPU' at 36/41."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="BOD", code="BODDEUS", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=3, status="processing",
                    work_dir=str(tmp_path), output_dir=str(tmp_path))
    render_log = tmp_path / "render.log"
    render_log.write_text("OK  clean.mp4\nFINAL CHECK PASSED\nCHAIN OK\n")
    t0 = 1_000.0
    for kind, name in (("clean", "c.mp4"), ("dub_subs", "de.mp4")):
        db.insert("uploads", episode_id=eid, kind=kind, name=name, status="done",
                  created=t0, finished=t0, size=1, sent=1)
    db.insert("jobs", episode_id=eid, run=1, step="mksrt_dub", ord=1, status="failed",
              needs=[], resource="cpu", message="FAIL qc", log_path=str(tmp_path / "mksrt.log"))
    db.insert("jobs", episode_id=eid, run=1, step="render", ord=2, status="done",
              needs=[], resource="cpu", log_path=str(render_log))
    cid = db.insert("jobs", episode_id=eid, run=1, step="check", ord=3, status="running",
                    needs=[], resource="cpu", started=t0,
                    message="on this episode's CPU", log_path=str(tmp_path / "check.log"))
    db.insert("jobs", episode_id=eid, run=1, step="notes", ord=4, status="waiting",
              needs=["check"], resource="cpu")
    db.insert("jobs", episode_id=eid, run=1, step="publish", ord=5, status="waiting",
              needs=["notes"], resource="cpu")
    db.insert("jobs", episode_id=eid, run=1, step="cleanup", ord=6, status="waiting",
              needs=["publish"], resource="cpu")
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._cloud_upload = lambda eid: None
    r.start_next = lambda: None
    monkeypatch.setattr("dubstudio.cloud.masters_already_up", lambda show, ep: True)
    monkeypatch.setattr("dubstudio.cloud.release_previous", lambda path, **k: [])
    monkeypatch.setattr("dubstudio.storage.clean_scratch", lambda *a, **k: None)
    j = db.one("SELECT * FROM jobs WHERE id=?", (cid,))
    assert r._check_already_passed(j) is True
    assert r._step_already_finished(j) is True
    r._close_finished_orphan(j, release=True)
    assert db.one("SELECT status FROM jobs WHERE id=?", (cid,))["status"] == "done"
    assert db.one("SELECT status FROM jobs WHERE step='mksrt_dub' AND episode_id=?",
                  (eid,))["status"] == "skipped"
    r._episode_status()
    # notes/publish/cleanup still waiting, so the episode stays processing — CPU is free.
    assert db.one("SELECT status FROM episodes WHERE id=?", (eid,))["status"] == "processing"
    for step in ("notes", "publish", "cleanup"):
        db.update("jobs", db.one("SELECT id FROM jobs WHERE step=?", (step,))["id"], status="done")
    r._episode_status()
    assert db.one("SELECT status FROM episodes WHERE id=?", (eid,))["status"] == "done"


def test_dead_download_thread_frees_the_download_slot(tmp_path, monkeypatch):
    """A running download whose thread is gone must not block the next episode."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="KOTU", code="KOTU", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=18, status="new",
                    work_dir=str(tmp_path), output_dir=str(tmp_path))
    from dubstudio.db import now
    iid = db.insert("link_imports", show_id=sid, episode_id=eid, number=18,
                    src_url="https://example.test/v", audio_url="https://example.test/a",
                    script_url="", status="running", message="downloading the src video",
                    created=now(), started=now())
    r = Runner(db)
    r._keep_awake = lambda on: None
    r.start_next = lambda: None
    r._free_stuck_link_import()
    row = db.one("SELECT status, message FROM link_imports WHERE id=?", (iid,))
    assert row["status"] == "waiting"
    assert "download slot" in row["message"]


def test_download_slot_times_out_a_download_that_never_finishes(tmp_path, monkeypatch):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="KOTU", code="KOTU", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=18, status="new",
                    work_dir=str(tmp_path), output_dir=str(tmp_path))
    iid = db.insert("link_imports", show_id=sid, episode_id=eid, number=18,
                    src_url="https://example.test/v", audio_url="https://example.test/a",
                    script_url="", status="running", message="downloading the src video",
                    created=1, started=1)
    r = Runner(db)
    r._keep_awake = lambda on: None
    r.start_next = lambda: None
    hold = threading.Event()
    th = threading.Thread(target=hold.wait, daemon=True)
    th.start()
    r._link_import_threads[iid] = th
    r._free_stuck_link_import()
    hold.set()
    row = db.one("SELECT status, message FROM link_imports WHERE id=?", (iid,))
    assert row["status"] == "failed"
    assert row["message"] == "download slot timed out"


def test_empty_machine_check_fail_closes_when_masters_are_in_r2(tmp_path, monkeypatch):
    """BOD skip-bookends: check printed no clean master on empty /out after the videos were PUT."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="BOD", code="BODDEUS", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=47, status="processing",
                    work_dir=str(tmp_path), output_dir=str(tmp_path))
    check_log = tmp_path / "check.log"
    check_log.write_text(
        "FINAL CHECK FAILED: no clean master (run `bookends --out ...`) / "
        "only 0 subtitled videos, expected 1\n")
    t0 = 1_000.0
    cid = db.insert("jobs", episode_id=eid, run=1, step="check", ord=3, status="failed",
                    needs=[], resource="cpu", started=t0, finished=t0,
                    message="FINAL CHECK FAILED", log_path=str(check_log))
    db.insert("jobs", episode_id=eid, run=1, step="notes", ord=4, status="waiting",
              needs=["check"], resource="cpu")
    r = Runner(db)
    r._keep_awake = lambda on: None
    r.start_next = lambda: None
    monkeypatch.setattr("dubstudio.cloud.masters_already_up", lambda show, ep: True)
    monkeypatch.setattr("dubstudio.cloud.release_previous", lambda path, **k: [])
    j = db.one("SELECT * FROM jobs WHERE id=?", (cid,))
    assert r._check_already_passed(j) is True
    r._close_renders_already_in_cloud()
    assert db.one("SELECT status FROM jobs WHERE id=?", (cid,))["status"] == "done"


def test_excess_sending_packs_are_put_back_so_runpod_gets_real_jobs(tmp_path, monkeypatch):
    """50 tars on this disk never POST. Keep pack_limit sending, put the rest back to waiting."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    monkeypatch.setattr("dubstudio.cloud.pack_limit", lambda kind: 2)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="BOD", code="BODDEUS", folder=str(tmp_path), profile={})
    r = Runner(db)
    r._keep_awake = lambda on: None
    r.start_next = lambda: None
    ids = []
    for n in range(5):
        eid = db.insert("episodes", show_id=sid, number=n + 1, status="processing",
                        work_dir=str(tmp_path / f"w{n}"), output_dir=str(tmp_path / f"o{n}"))
        jid = db.insert("jobs", episode_id=eid, run=1, step="mksrt_dub", ord=1, status="running",
                        needs=[], resource="cpu", started=1000.0 + n,
                        message="sending episode_cpu to one rented machine")
        ids.append(jid)
    assert r._reap_excess_one_cpu_packs() == 3
    left = [db.one("SELECT status FROM jobs WHERE id=?", (jid,))["status"] for jid in ids]
    assert left == ["running", "running", "waiting", "waiting", "waiting"]


def test_cpu_wait_facemap_starts_the_gpu_job(tmp_path, monkeypatch):
    """BOD 91: files were here, but the tick only rewrote the message and 8 GPUs stayed idle."""
    import time
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    monkeypatch.setattr("dubstudio.cloud.pack_limit", lambda kind: 4)
    monkeypatch.setattr("dubstudio.cloud.gpu_send_cap", lambda n=1: 8)
    db = DB(tmp_path / "t.db")
    work = tmp_path / "w"
    (work / "lips_nets").mkdir(parents=True)
    (work / "lips_nets" / "ranges.json").write_text("[]")
    (work / "broll_library").mkdir()
    (work / "broll_library" / "broll_library.json").write_text("{}")
    sid = db.insert("shows", name="BOD", code="BODDEUS", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=91, status="processing",
                    work_dir=str(work), output_dir=str(tmp_path / "o"))
    cpu = {"id": 1, "episode_id": eid, "run": 1, "step": "mksrt_dub", "status": "running",
           "params": {}}
    fm_id = db.insert("jobs", episode_id=eid, run=1, step="facemap", ord=20, status="waiting",
                      needs=["library", "lip_gpu"], resource="gpu",
                      message="face map files are here; sending them to a GPU")
    r = Runner(db)
    r._keep_awake = lambda on: None
    started = []

    class T:
        def __init__(self, target=None, args=(), daemon=None, name=None):
            self.args = args
        def start(self):
            started.append(self.args)

    monkeypatch.setattr("dubstudio.runner.threading.Thread", T)
    r._facemap_from_cpu(cpu, {}, {"code": "BODDEUS"},
                        {"id": eid, "number": 91, "work_dir": str(work)},
                        {"facemap": db.one("SELECT * FROM jobs WHERE id=?", (fm_id,))},
                        time.time())
    row = db.one("SELECT status, message FROM jobs WHERE id=?", (fm_id,))
    assert row["status"] == "running"
    assert "sending the face map to a GPU" in (row.get("message") or "")
    assert started == [(fm_id,)]


def test_leftover_fail_wait_facemap_is_skipped_when_facemap_already_finished(tmp_path, monkeypatch):
    """BOD 76–83: the one-CPU row stayed FAIL wait_facemap after face map finished, so the table said Failed."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="BOD", code="BODDEUS", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=76, status="processing",
                    work_dir=str(tmp_path), output_dir=str(tmp_path))
    db.insert("jobs", episode_id=eid, run=1, step="mksrt_dub", ord=1, status="failed",
              needs=[], resource="cpu", message="FAIL wait_facemap")
    db.insert("jobs", episode_id=eid, run=1, step="facemap", ord=2, status="done",
              needs=[], resource="gpu")
    db.insert("jobs", episode_id=eid, run=1, step="scene_edit", ord=3, status="waiting",
              needs=["facemap"], resource="cpu")
    db.insert("jobs", episode_id=eid, run=1, step="check", ord=4, status="waiting",
              needs=["scene_edit"], resource="cpu")
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._skip_stale_one_cpu_fails(eid, 1)
    assert db.one("SELECT status FROM jobs WHERE step='mksrt_dub'")["status"] == "skipped"
    r._episode_status()
    assert db.one("SELECT status FROM episodes WHERE id=?", (eid,))["status"] == "processing"


def test_a_running_retry_is_processing_even_if_a_later_step_is_still_failed(tmp_path, monkeypatch):
    """Retrying render used to keep the table on Failed because the old transitions row was still
    failed, even while the new tail was on a rented machine."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="TAB", code="TAB", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=20, status="failed",
                    work_dir=str(tmp_path), output_dir=str(tmp_path))
    db.insert("jobs", episode_id=eid, run=1, step="render", ord=1, status="running",
              needs=[], resource="cpu", message="render tail on a rented machine")
    db.insert("jobs", episode_id=eid, run=1, step="verify", ord=2, status="waiting",
              needs=["render"], resource="cpu")
    db.insert("jobs", episode_id=eid, run=1, step="transitions", ord=3, status="failed",
              needs=["verify"], resource="cpu", message="old upload race")
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._episode_status()
    assert db.one("SELECT status FROM episodes WHERE id=?", (eid,))["status"] == "processing"

    db.update("jobs", db.one("SELECT id FROM jobs WHERE step='render'")["id"], status="waiting")
    db.update("episodes", eid, status="failed")
    r._episode_status()
    assert db.one("SELECT status FROM episodes WHERE id=?", (eid,))["status"] == "processing"

    db.update("jobs", db.one("SELECT id FROM jobs WHERE step='render'")["id"], status="failed")
    db.update("jobs", db.one("SELECT id FROM jobs WHERE step='verify'")["id"], status="blocked")
    db.update("episodes", eid, status="processing")
    r._episode_status()
    assert db.one("SELECT status FROM episodes WHERE id=?", (eid,))["status"] == "failed"


def test_a_blocked_step_starts_when_the_failed_one_has_finished(tmp_path, monkeypatch):
    """A failed German SRT blocks matching. Retrying the SRT used to leave matching blocked even after the
    SRT and the sentence times had finished. The next tick should start matching on its own."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="TGS", code="TGS", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=34, status="failed", work_dir=str(tmp_path), output_dir=str(tmp_path))
    db.insert("jobs", episode_id=eid, run=1, step="mksrt_dub", ord=1, status="done", needs=[], resource="cpu")
    db.insert("jobs", episode_id=eid, run=1, step="words_dub", ord=2, status="done", needs=["mksrt_dub"], resource="cpu")
    aid = db.insert("jobs", episode_id=eid, run=1, step="analyze", ord=3, status="blocked",
                    needs=["words_dub"], resource="cpu", message="waiting for a failed step")
    mid = db.insert("jobs", episode_id=eid, run=1, step="merged", ord=4, status="blocked",
                    needs=["analyze"], resource="none", message="waiting for a failed step")
    db.insert("jobs", episode_id=eid, run=1, step="bad", ord=5, status="failed", needs=[], resource="cpu")
    still = db.insert("jobs", episode_id=eid, run=1, step="sheet", ord=6, status="blocked",
                      needs=["bad"], resource="cpu", message="waiting for a failed step")
    started = []

    class T:
        def __init__(self, target, args, daemon, name=None):
            self.args = args
        def start(self):
            started.append(self.args[0])

    monkeypatch.setattr("dubstudio.runner.threading.Thread", T)
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._tick()
    by = {j["step"]: j for j in db.q("SELECT * FROM jobs WHERE episode_id=?", (eid,))}
    assert by["analyze"]["status"] == "running" and aid in started
    assert by["merged"]["status"] == "waiting"          # matching is running, so the reading view waits
    assert by["sheet"]["status"] == "blocked"           # its own dependency is still missing
    assert mid not in started and still not in started


def test_a_local_command_does_not_require_the_mac_scripts_folder(tmp_path, monkeypatch):
    """The transition plan runs on the website before the rented machine renders. The website has no
    adaptation-tool scripts folder, and starting a command there raises FileNotFoundError."""
    from dubstudio.config import cfg
    monkeypatch.setattr(type(cfg), "scripts", property(lambda self: tmp_path / "no-such-scripts"))
    assert Runner._local_cwd() is None
    here = tmp_path / "scripts"
    here.mkdir()
    monkeypatch.setattr(type(cfg), "scripts", property(lambda self: here))
    assert Runner._local_cwd() == str(here)


def test_openrouter_key_limit_retries_the_job_once_not_the_claude_call(tmp_path, monkeypatch):
    """TAB EP79: translate died on the $500 OpenRouter cap. Other episodes started after the cap
    was raised. Retry the job once; do not ask Claude three times for the same 403."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    monkeypatch.setattr(Runner, "_spend", staticmethod(lambda: "NA"))
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="TAB", code="TAB", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=79, status="processing",
                    work_dir=str(tmp_path), output_dir=str(tmp_path))
    log = tmp_path / "translate.log"; log.write_text("")
    jid = db.insert("jobs", episode_id=eid, run=1, step="translate", ord=1, status="running",
                    needs=[], resource="cpu", attempt=0, log_path=str(log),
                    params={"fn": "translate"})
    r = Runner(db)
    r._keep_awake = lambda on: None
    hits = {"n": 0}

    def boom(j):
        hits["n"] += 1
        raise RuntimeError(
            'AI gateway HTTP 403: b\'{"error":{"message":"Key limit exceeded (total limit). '
            '$500.62 of $500.00 used","code":403,"metadata":{"limit_source":"openrouter_key_limit"}}}\'')

    r._fn_translate = boom
    r._run_job(jid)
    j = db.one("SELECT * FROM jobs WHERE id=?", (jid,))
    assert hits["n"] == 1
    assert j["status"] == "waiting" and j["attempt"] == 1
    assert "key limit" in (j["message"] or "").lower()
    assert "trying again once" in log.read_text()

    db.update("jobs", jid, status="running")
    r._run_job(jid)
    j = db.one("SELECT * FROM jobs WHERE id=?", (jid,))
    assert hits["n"] == 2
    assert j["status"] == "failed" and j["attempt"] == 1
    assert "HTTP 403" in (j["message"] or "")


def test_key_limit_error_is_not_an_empty_claude_reply():
    assert is_key_limit_error('AI gateway HTTP 403: b\'{"error":{"message":"Key limit exceeded (total limit)."')
    assert is_key_limit_error('openrouter_key_limit')
    assert not is_key_limit_error("the AI did not translate a batch of 1 sentences")
    assert not is_key_limit_error("AI gateway HTTP 500: overloaded")


def test_retrying_subs_uses_cloud_videos_instead_of_rerendering(tmp_path):
    """BOD ep2: render already PUT the cut. Retry of dub-subs must not start from before_render."""
    r = Runner.__new__(Runner)
    r._file_from_before = lambda path, show=None, ep=None: bool(show) and Path(str(path)).name in (
        "video_groups_nosubs.mp4", "clean_noglow.mp4")
    show, ep = {"code": "BODDEUS"}, {"id": 5184, "number": 2, "work_dir": str(tmp_path),
                                     "output_dir": str(tmp_path / "out")}
    assert r._tail_from("subs_dub", tmp_path, show, ep) == "subs_dub"
    assert r._tail_from("transitions", tmp_path) == "render"


def test_retrying_transitions_rebuilds_the_video_first(tmp_path):
    """A failed render does not send the videos back. Retrying Transitions alone used to start on an
    empty machine and stop with 'no clean master'."""
    from dubstudio import cloud
    r = Runner.__new__(Runner)
    by = {s: {"id": i, "step": s, "params": {"cmd": ["{py}", s]}} for i, s in enumerate(cloud.CHAIN)}
    named, _ = r._tail_commands({"id": 99, "step": "transitions"}, by, tmp_path)
    names = [n for n, _ in named]
    assert names[0] == "render"
    assert names[names.index("transitions") - 1] == "clean_master"
    (tmp_path / "video_groups_nosubs.mp4").write_bytes(b"v")
    named, _ = r._tail_commands({"id": 99, "step": "transitions"}, by, tmp_path)
    names = [n for n, _ in named]
    assert names[0] == "bookends"
    # The automatic cut is rendered only when this run kept it, and it does not replace the finished video.
    by["transitions"]["params"]["cmd"] = ["{py}", "transitions", "--out", str(tmp_path / "TGS_EP34_DE_final_clean.mp4")]
    by["render"]["params"]["cmd"] = ["{py}", "dubstitch.py", "render", "--work", str(tmp_path), "--subs", "keep"]
    (tmp_path / "manifest_groups.auto.json").write_text("{}", encoding="utf-8")
    named, _ = r._tail_commands({"id": 1, "step": "render"}, by, tmp_path)
    names = [n for n, _ in named]
    assert names[:3] == ["before_render", "before_cleanup", "render"]
    assert named[0][1][-4:] == ["--manifest", "manifest_groups.auto.json", "--out",
                                 str(tmp_path / "TGS_EP34_DE_before.mp4")]
    assert "manifest_groups.json" in named[1][1][2]
    (tmp_path / "TGS_EP34_DE_before.mp4").write_bytes(b"before" * 20)
    named, _ = r._tail_commands({"id": 1, "step": "render"}, by, tmp_path)
    names = [n for n, _ in named]
    assert names[0] == "render"
    assert names[names.index("subs_en") - 1] == "point_translation"


def test_skip_bookends_omits_opening_from_the_render_tail(tmp_path, monkeypatch):
    """The skip flag still omits Opening when it is explicitly on."""
    monkeypatch.setenv("DUBSTUDIO_SKIP_BOOKENDS", "1")
    from dubstudio import cloud
    from dubstudio.runner import Runner
    r = Runner.__new__(Runner)
    by = {s: {"id": i, "step": s, "status": "waiting", "params": {"cmd": ["{py}", s]}}
          for i, s in enumerate(cloud.CHAIN)}
    named, marked = r._tail_commands({"id": 1, "step": "render"}, by, tmp_path)
    names = [n for n, _ in named]
    assert "render" in names
    assert "verify" in names
    assert "bookends" not in names
    assert "transitions" in names
    assert names[names.index("transitions") - 1] == "clean_master"
    clean_cmd = dict(named)["clean_master"]
    assert "c['opening_s'] = 0" in clean_cmd[2]
    (tmp_path / "video_groups_nosubs.mp4").write_bytes(b"v")
    assert r._tail_from("transitions", tmp_path) == "render"


def test_opening_stays_on_the_render_tail_and_the_ending_stays_off(tmp_path, monkeypatch):
    """Live keeps the unused source opening. Bookends writes opening_s; clean_master must not wipe it."""
    monkeypatch.delenv("DUBSTUDIO_SKIP_BOOKENDS", raising=False)
    from dubstudio import cloud
    from dubstudio.runner import Runner
    r = Runner.__new__(Runner)
    by = {s: {"id": i, "step": s, "status": "waiting",
              "params": {"cmd": ["{py}", "dubstitch.py", s, "--no-ending"] if s == "bookends"
                         else ["{py}", s]}}
          for i, s in enumerate(cloud.CHAIN)}
    named, _ = r._tail_commands({"id": 1, "step": "render"}, by, tmp_path)
    names = [n for n, _ in named]
    assert "bookends" in names
    assert names[names.index("bookends") + 1] == "trans_plan"
    assert names[names.index("transitions") - 1] == "clean_master"
    assert "--no-ending" in dict(named)["bookends"]
    clean_cmd = dict(named)["clean_master"]
    assert "c['opening_s'] = 0" not in clean_cmd[2]
    (tmp_path / "video_groups_nosubs.mp4").write_bytes(b"v")
    assert r._tail_from("transitions", tmp_path) == "bookends"


def test_skipped_opening_comes_back_if_this_run_has_not_rendered(tmp_path, monkeypatch):
    """Skip marked Opening skipped at the start of the episode. Turning the skip off
    must put that row back to waiting, or the page would still say opening skipped."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    monkeypatch.delenv("DUBSTUDIO_SKIP_BOOKENDS", raising=False)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="WOBM", code="WOBMESP", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=588, status="processing",
                    work_dir=str(tmp_path), output_dir=str(tmp_path))
    db.insert("jobs", episode_id=eid, run=1, step="render", ord=1, status="waiting",
              needs=[], resource="cpu")
    bid = db.insert("jobs", episode_id=eid, run=1, step="bookends", ord=2, status="skipped",
                    needs=["render"], resource="cpu", message="opening/ending skipped")
    r = Runner(db)
    r._keep_awake = lambda on: None
    r.start_next = lambda: None
    by = {row["step"]: row for row in db.q("SELECT * FROM jobs WHERE episode_id=?", (eid,))}
    r._skip_bookends_job(by)
    assert db.one("SELECT status, message FROM jobs WHERE id=?", (bid,)) == {
        "status": "waiting", "message": ""}


def test_skipped_opening_stays_skipped_when_this_run_render_failed(tmp_path, monkeypatch):
    """A failed render must not reopen Opening. That started a tail with no finished cut."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    monkeypatch.delenv("DUBSTUDIO_SKIP_BOOKENDS", raising=False)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="TBK", code="TBK", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=235, status="processing",
                    work_dir=str(tmp_path), output_dir=str(tmp_path))
    db.insert("jobs", episode_id=eid, run=1, step="render", ord=1, status="failed",
              needs=[], resource="cpu", message="wait_review: wait_review failed")
    bid = db.insert("jobs", episode_id=eid, run=1, step="bookends", ord=2, status="skipped",
                    needs=["render"], resource="cpu", message="opening/ending skipped")
    r = Runner(db)
    r._keep_awake = lambda on: None
    r.start_next = lambda: None
    by = {row["step"]: row for row in db.q("SELECT * FROM jobs WHERE episode_id=?", (eid,))}
    r._skip_bookends_job(by)
    row = db.one("SELECT status, message FROM jobs WHERE id=?", (bid,))
    assert row["status"] == "skipped"
    assert row["message"] == "opening/ending skipped"


def test_skipped_opening_stays_skipped_when_the_live_pack_already_left_it_out(tmp_path, monkeypatch):
    """An in-flight pack built while Opening was skipped must finish that way."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    monkeypatch.delenv("DUBSTUDIO_SKIP_BOOKENDS", raising=False)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="WOBM", code="WOBMESP", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=590, status="processing",
                    work_dir=str(tmp_path), output_dir=str(tmp_path))
    db.insert("jobs", episode_id=eid, run=1, step="mksrt_dub", ord=1, status="running",
              needs=[], resource="cpu",
              params={"cloud_watch": {"covered": ["render", "verify", "transitions"]}})
    db.insert("jobs", episode_id=eid, run=1, step="render", ord=2, status="waiting",
              needs=[], resource="cpu")
    bid = db.insert("jobs", episode_id=eid, run=1, step="bookends", ord=3, status="skipped",
                    needs=["render"], resource="cpu", message="opening/ending skipped")
    r = Runner(db)
    r._keep_awake = lambda on: None
    r.start_next = lambda: None
    by = {row["step"]: row for row in db.q("SELECT * FROM jobs WHERE episode_id=?", (eid,))}
    r._skip_bookends_job(by)
    row = db.one("SELECT status, message FROM jobs WHERE id=?", (bid,))
    assert row["status"] == "skipped"
    assert row["message"] == "opening/ending skipped"


def test_skipped_opening_stays_skipped_after_this_run_already_rendered(tmp_path, monkeypatch):
    """A finished skip-era render is left alone. The next Render press plans Opening again."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    monkeypatch.delenv("DUBSTUDIO_SKIP_BOOKENDS", raising=False)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="IMTS", code="IMTSDEUS", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=358, status="processing",
                    work_dir=str(tmp_path), output_dir=str(tmp_path))
    db.insert("jobs", episode_id=eid, run=1, step="render", ord=1, status="done",
              needs=[], resource="cpu")
    bid = db.insert("jobs", episode_id=eid, run=1, step="bookends", ord=2, status="skipped",
                    needs=["render"], resource="cpu", message="opening/ending skipped")
    r = Runner(db)
    r._keep_awake = lambda on: None
    r.start_next = lambda: None
    by = {row["step"]: row for row in db.q("SELECT * FROM jobs WHERE episode_id=?", (eid,))}
    r._skip_bookends_job(by)
    row = db.one("SELECT status, message FROM jobs WHERE id=?", (bid,))
    assert row["status"] == "skipped"
    assert row["message"] == "opening/ending skipped"


def test_skip_en_subs_omits_the_english_burn_from_the_render_tail(tmp_path, monkeypatch):
    monkeypatch.setenv("DUBSTUDIO_SKIP_EN_SUBS", "1")
    from dubstudio import cloud
    from dubstudio.runner import Runner
    r = Runner.__new__(Runner)
    by = {s: {"id": i, "step": s, "status": "waiting",
              "params": {"cmd": ["{py}", s, "--out", str(tmp_path / f"{s}_final_en_subs.mp4")]}}
          for i, s in enumerate(cloud.CHAIN)}
    by["qc"] = {"id": 90, "step": "qc", "status": "waiting",
                "params": {"cmd": ["{py}", "qc", "--videos",
                                   str(tmp_path / "clean.mp4"),
                                   str(tmp_path / "TGS_EP34_DE_final_de_subs.mp4"),
                                   str(tmp_path / "TGS_EP34_DE_final_en_subs.mp4")]}}
    by["check"] = {"id": 91, "step": "check", "status": "waiting",
                   "params": {"cmd": ["{py}", "check", "--work", str(tmp_path)]}}
    named, _ = r._tail_commands({"id": 1, "step": "render"}, by, tmp_path)
    names = [n for n, _ in named]
    assert "subs_dub" in names
    assert "subs_en" not in names
    assert "point_translation" not in names
    qc = dict(named).get("qc")
    # qc rides the closing pack, not CHAIN
    extra, _ = r._tail_closing({"code": "TGS"}, {"number": 34, "output_dir": str(tmp_path)}, by)
    extra_names = [n for n, _ in extra]
    assert "check" in extra_names
    chk = dict(extra)["check"]
    assert chk[chk.index("--expect-subs") + 1] == "1"
    if "qc" in extra_names:
        q = dict(extra)["qc"]
        assert not any(str(c).endswith("_final_en_subs.mp4") for c in q)


def test_run_notes_are_written_without_the_mac_scripts_folder(tmp_path, monkeypatch):
    """The notes are plain text. Only the optional cost table needs run_report.py, which lives in the
    Mac scripts folder. Missing that folder must not fail the step."""
    import shutil
    from dubstudio.config import cfg
    from dubstudio.db import DB
    mac = Path("/Users/manish/conductor/workspaces/dub-studioo/hamburg/app/library/work/TGS_ep34")
    work = tmp_path / "work"
    out = tmp_path / "out"
    work.mkdir(); out.mkdir(); (work / "logs").mkdir()
    if (mac / "decisions.json").is_file():
        shutil.copy(mac / "decisions.json", work / "decisions.json")
    if (mac / "run_times.tsv").is_file():
        shutil.copy(mac / "run_times.tsv", work / "run_times.tsv")
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    monkeypatch.setattr(type(cfg), "scripts", property(lambda self: tmp_path / "no-such-scripts"))
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="TGS", code="TGS", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=34, status="processing", work_dir=str(work), output_dir=str(out))
    jid = db.insert("jobs", episode_id=eid, run=1, step="notes", ord=1, status="running", needs=[], resource="none",
                    params={"fn": "run_notes", "ctx": {"W": str(work), "OUT": str(out)}},
                    log_path=str(work / "logs" / "notes.log"))
    r = Runner(db)
    r._fn_run_notes(db.one("SELECT * FROM jobs WHERE id=?", (jid,)))
    text = (out / "run_notes.md").read_text(encoding="utf-8")
    assert "TGS ep34" in text
    assert "france-team" not in text
    row = db.one("SELECT status FROM jobs WHERE id=?", (jid,))
    assert row["status"] == "done"


def test_runner_starts_daily_disk_cleanup_once(tmp_path, monkeypatch):
    import threading
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    seen = []
    gate = threading.Event()

    def fake(db_, library, **k):
        gate.wait(2)
        seen.append(library)
        return {"freed": 1, "removed": ["x"], "episodes": 1}

    monkeypatch.setattr("dubstudio.storage.cleanup_due", lambda *a, **k: True)
    monkeypatch.setattr("dubstudio.storage.maybe_daily_cleanup", fake)
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._maybe_daily_cleanup()
    r._maybe_daily_cleanup()
    gate.set()
    r._cleanup_thread.join(2)
    assert len(seen) == 1
    r._maybe_daily_cleanup()
    assert len(seen) == 1   # 15 min cooldown: no second walk after the first finishes


def test_library_warnings_are_not_the_last_line():
    assert NOISE.search("box_utils.py:103: UserWarning: An output with one or more elements was resized")
    assert NOISE.search("  torch.index_select(x1, 0, idx, out=xx1)")
    assert not NOISE.search("22:58:50 done 45-60 in 23 s")


def test_four_gpu_slots_run_same_show_face_maps_without_mixing_jobs(tmp_path, monkeypatch):
    """Each face map is that episode's own work folder. Four slots start four jobs, including two IMTS."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    monkeypatch.setenv("MAX_ACTIVE_EPISODES", "10")
    from dubstudio.config import cfg
    monkeypatch.setattr(cfg, "gpu_slots", 4)
    db = DB(tmp_path / "t.db")
    imts = db.insert("shows", name="IMTS", code="IMTS", folder=str(tmp_path), profile={})
    tab = db.insert("shows", name="TAB", code="TAB", folder=str(tmp_path), profile={})

    def ep(show, number):
        return db.insert("episodes", show_id=show, number=number, status="processing",
                         work_dir=str(tmp_path / f"w{show}_{number}"),
                         output_dir=str(tmp_path / f"o{show}_{number}"))

    a = ep(imts, 91)
    b = ep(imts, 92)
    c = ep(imts, 93)
    d = ep(tab, 52)
    extra = ep(imts, 94)
    for eid in (a, b, c, d, extra):
        db.insert("jobs", episode_id=eid, run=1, step="facemap", ord=1, status="waiting",
                  needs=[], resource="gpu")
    started = []

    class T:
        def __init__(self, target, args, daemon, name=None):
            self.args = args
        def start(self):
            started.append(self.args[0])

    monkeypatch.setattr("dubstudio.runner.threading.Thread", T)
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._tick()
    st = {j["episode_id"]: j["status"] for j in db.q("SELECT episode_id, status FROM jobs")}
    assert st[a] == st[b] == st[c] == st[d] == "running"
    assert st[extra] == "waiting"
    assert len(started) == 4


def test_missing_config_or_prep_retries_without_a_click():
    from dubstudio.runner import Runner
    msg = 'FileNotFoundError: .../WBTDEUS_ep101/config.json'
    assert Runner.missing_work_retry("translate", msg, 0)
    assert Runner.missing_work_retry("lipsync",
        'FileNotFoundError: [Errno 2] No such file or directory: \'/work/rows.json\'', 3)
    assert Runner.missing_work_retry("merged", "prep.json is not on this box", 1)
    assert not Runner.missing_work_retry("translate", msg, 2)
    assert not Runner.missing_work_retry("lip_merge", msg, 0)
    assert not Runner.missing_work_retry("translate", "Google quota", 0)
    assert Runner.missing_work_retry("decisions", "waiting for the matching files", 0)
    assert Runner.missing_work_retry("proxy", "OSError: [Errno 28] No space left on device", 0)
    assert Runner.missing_work_retry(
        "mksrt_dub",
        "RuntimeError: match failed: can't open file '/opt/scene/pipeline/claude_sentences.py'",
        0,
    )
    assert not Runner.missing_work_retry("mksrt_dub", "Google quota", 0)
    assert Runner.missing_work_retry(
        "mksrt_dub",
        "FileNotFoundError: [Errno 2] No such file or directory: '/work/IMTSITDE_EP39_IT_dynamic.srt'",
        0,
    )
    assert Runner.missing_work_retry("decisions", "waiting for the matching files", 2)
    assert not Runner.missing_work_retry("decisions", "waiting for the matching files", 5)


def test_tick_requeues_failed_translate_when_config_was_missing(tmp_path, monkeypatch):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="WBT", code="WBTDEUS", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=101, status="failed",
                    work_dir=str(tmp_path / "w"), output_dir=str(tmp_path / "o"))
    jid = db.insert("jobs", episode_id=eid, run=1, step="translate", ord=1, status="failed",
                    needs=[], resource="cpu", attempt=0,
                    message="FileNotFoundError: config.json", params={"fn": "translate", "ctx": {}})
    monkeypatch.setattr("dubstudio.runner.storage.fetch_work_files", lambda *a, **k: 0)
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._recover_missing_work()
    j = db.one("SELECT status, attempt FROM jobs WHERE id=?", (jid,))
    assert j["status"] == "waiting" and j["attempt"] == 1
    ep = db.one("SELECT status FROM episodes WHERE id=?", (eid,))
    assert ep["status"] == "processing"


def test_tick_requeues_failed_match_when_claude_sentences_was_missing(tmp_path, monkeypatch):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="WBT", code="WBTDEUS", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=101, status="failed",
                    work_dir=str(tmp_path / "w"), output_dir=str(tmp_path / "o"))
    jid = db.insert("jobs", episode_id=eid, run=1, step="mksrt_dub", ord=1, status="failed",
                    needs=[], resource="cpu", attempt=0,
                    message="can't open file '/opt/scene/pipeline/claude_sentences.py'",
                    params={"cmd": ["python", "mksrt.py"], "ctx": {}})
    monkeypatch.setattr("dubstudio.runner.storage.fetch_work_files", lambda *a, **k: 0)
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._recover_missing_work()
    j = db.one("SELECT status, attempt FROM jobs WHERE id=?", (jid,))
    assert j["status"] == "waiting" and j["attempt"] == 1


def test_tick_does_not_start_facemap_until_lip_scan_files_exist(tmp_path, monkeypatch):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    monkeypatch.setattr("dubstudio.runner.storage.fetch_work_files", lambda *a, **k: 0)
    from dubstudio.config import cfg
    monkeypatch.setattr(cfg, "gpu_slots", 4)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="WBT", code="WBTDEUS", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=112, status="processing",
                    work_dir=str(tmp_path / "w"), output_dir=str(tmp_path / "o"))
    db.insert("jobs", episode_id=eid, run=1, step="lip_gpu", ord=1, status="done", needs=[], resource="gpu")
    db.insert("jobs", episode_id=eid, run=1, step="library", ord=2, status="done", needs=[], resource="cpu")
    db.insert("jobs", episode_id=eid, run=1, step="facemap", ord=3, status="waiting",
              needs=["library", "lip_gpu"], resource="gpu")
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._tick()
    j = db.one("SELECT status, message FROM jobs WHERE step='facemap'")
    assert j["status"] == "waiting"
    assert "lips_nets" in (j.get("message") or "")

    (tmp_path / "w" / "lips_nets").mkdir(parents=True)
    (tmp_path / "w" / "lips_nets" / "ranges.json").write_text("[]")
    (tmp_path / "w" / "broll_library").mkdir(parents=True)
    (tmp_path / "w" / "broll_library" / "broll_library.json").write_text("{}")
    started = []

    class T:
        def __init__(self, target, args, daemon, name=None):
            pass
        def start(self):
            started.append(True)

    monkeypatch.setattr("dubstudio.runner.threading.Thread", T)
    r._file_wait_at.clear()
    r._tick()
    j = db.one("SELECT status FROM jobs WHERE step='facemap'")
    assert j["status"] == "running" and started


def test_tick_reruns_analyze_when_prep_never_landed(tmp_path, monkeypatch):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    monkeypatch.setattr("dubstudio.runner.storage.fetch_work_files", lambda *a, **k: 0)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="WBT", code="WBTDEUS", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=102, status="processing",
                    work_dir=str(tmp_path / "w"), output_dir=str(tmp_path / "o"))
    aid = db.insert("jobs", episode_id=eid, run=1, step="analyze", ord=1, status="done",
                    needs=[], resource="cpu", attempt=0)
    db.insert("jobs", episode_id=eid, run=1, step="merged", ord=2, status="waiting",
              needs=["analyze"], resource="none")
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._tick()
    mid = db.one("SELECT id FROM jobs WHERE step='merged'")["id"]
    r._file_wait_at[mid] = 0
    r._tick()
    a = db.one("SELECT status, attempt FROM jobs WHERE id=?", (aid,))
    assert a["status"] == "waiting" and a["attempt"] == 1


def test_tick_requeues_matching_wait_that_is_not_a_person(tmp_path, monkeypatch):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="WBT", code="WBTDEUS", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=101, status="needs_input",
                    work_dir=str(tmp_path / "w"), output_dir=str(tmp_path / "o"))
    jid = db.insert("jobs", episode_id=eid, run=1, step="decisions", ord=1, status="needs_input",
                    needs=[], resource="none", attempt=0,
                    message="waiting for the matching files", params={"fn": "decisions_gate", "ctx": {}})
    monkeypatch.setattr("dubstudio.runner.storage.fetch_work_files", lambda *a, **k: 0)
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._recover_missing_work()
    j = db.one("SELECT status, attempt FROM jobs WHERE id=?", (jid,))
    assert j["status"] == "waiting" and j["attempt"] == 1


def test_a_queued_cpu_visit_is_claimed_and_can_be_marked_done(tmp_path, monkeypatch):
    """On a CPU but stored as queued: the finish scan never saw it, so it stayed queued."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="BOD", code="BODDEUS", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=44, status="queued", queued=1,
                    work_dir=str(tmp_path / "w"), output_dir=str(tmp_path / "o"))
    db.insert("jobs", episode_id=eid, run=1, step="mksrt_dub", ord=1, status="running",
              needs=[], resource="cpu", message="one CPU: mksrt_dub, mksrt_src")
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._claim_cpu_episodes()
    assert db.one("SELECT status FROM episodes WHERE id=?", (eid,))["status"] == "processing"
    db.update("jobs", db.one("SELECT id FROM jobs WHERE episode_id=?", (eid,))["id"],
              status="done", progress=1)
    r._episode_status()
    assert db.one("SELECT status FROM episodes WHERE id=?", (eid,))["status"] == "done"


def test_queue_shows_a_cpu_visit_even_when_the_episode_row_is_queued(tmp_path, monkeypatch):
    """51 episodes were on a CPU and stored as queued, so the board said waiting."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="BOD", code="BODDEUS", folder=str(tmp_path), profile={})
    on = db.insert("episodes", show_id=sid, number=44, status="queued", queued=1,
                   work_dir=str(tmp_path / "a"), output_dir=str(tmp_path / "oa"))
    db.insert("jobs", episode_id=on, run=1, step="scene_edit", ord=1, status="running",
              needs=[], resource="cpu",
              message="STEP scene_edit",
              params={"cloud_watch": {"ids": ["cpu-44"], "visit_name": "episode_cpu", "runpod_state": "IN_PROGRESS"}})
    posted = db.insert("episodes", show_id=sid, number=55, status="processing", queued=1.5,
                       work_dir=str(tmp_path / "c"), output_dir=str(tmp_path / "oc"))
    db.insert("jobs", episode_id=posted, run=1, step="translate", ord=1, status="running",
              needs=[], resource="cpu", message="one CPU: translate, render",
              params={"cloud_watch": {"ids": ["cpu-55"], "runpod_state": "IN_QUEUE"}})
    idle = db.insert("episodes", show_id=sid, number=71, status="queued", queued=2,
                     work_dir=str(tmp_path / "b"), output_dir=str(tmp_path / "ob"))
    db.insert("jobs", episode_id=idle, run=1, step="mksrt_dub", ord=1, status="waiting",
              needs=[], resource="cpu", message="")
    r = Runner(db)
    r._keep_awake = lambda on: None
    view = r.queue_view(db)
    assert [e["number"] for e in view["working"]] == [44]
    assert view["working"][0]["step_message"].startswith("STEP ")
    assert [e["number"] for e in view["waiting"]] == [55, 71]


def test_retry_of_fail_line_starts_at_that_step_not_the_visit_head(tmp_path, monkeypatch):
    """Retry on 'FAIL sharpness' must not set Whisper back to waiting."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="BOD", code="BODDEUS", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=46, status="failed",
                    work_dir=str(tmp_path / "w"), output_dir=str(tmp_path / "o"))
    head = db.insert("jobs", episode_id=eid, run=1, step="mksrt_dub", ord=1, status="failed",
                     needs=[], resource="cpu", message="FAIL sharpness")
    sharp = db.insert("jobs", episode_id=eid, run=1, step="sharpness", ord=5, status="failed",
                      needs=[], resource="cpu", message="sharpness failed")
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._room_for = lambda ep_id: False
    r.retry(head)
    assert db.one("SELECT status FROM jobs WHERE id=?", (head,))["status"] == "failed"
    assert db.one("SELECT status, message FROM jobs WHERE id=?", (sharp,))["status"] == "waiting"


def test_queue_view_loads_every_episode_jobs_in_two_queries(tmp_path, monkeypatch):
    """GET /api/queue used one jobs query per row and held the process lock that long (P5)."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="IMTS", code="IMTSDEUS", folder=str(tmp_path), profile={})
    ids = []
    for n in range(3):
        eid = db.insert("episodes", show_id=sid, number=n + 1, status="processing",
                        work_dir=str(tmp_path / f"w{n}"), output_dir=str(tmp_path / f"o{n}"))
        db.insert("jobs", episode_id=eid, run=1, step="render", ord=1, status="running",
                  needs=[], resource="cpu", progress=0.5, params={"label": "Render"})
        ids.append(eid)
    r = Runner(db)
    r._keep_awake = lambda on: None
    job_sql = []
    orig_q, orig_one = db.q, db.one

    def q(sql, args=()):
        if " FROM jobs " in f" {sql} ":
            job_sql.append(sql)
        return orig_q(sql, args)

    def one(sql, args=()):
        if " FROM jobs " in f" {sql} ":
            job_sql.append(sql)
        return orig_one(sql, args)

    db.q, db.one = q, one
    view = r.queue_view(db)
    assert {e["id"] for e in view["working"]} == set()
    assert {e["id"] for e in view["waiting"]} == set(ids)
    assert len(job_sql) == 2


def test_tick_does_not_requeue_a_live_starting_thread(tmp_path, monkeypatch):
    """Packing can sit on starting for >2 min. A live thread must not be treated as dead."""
    import time
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="GS", code="TGSEED", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=65, status="processing",
                    work_dir=str(tmp_path / "w"), output_dir=str(tmp_path / "o"))
    jid = db.insert("jobs", episode_id=eid, run=1, step="analyze", ord=1, status="running",
                    needs=[], resource="cpu", message="starting", started=time.time() - 200)
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._maybe_daily_cleanup = lambda: None
    r._tick_link_imports = lambda: None
    r._recover_missing_work = lambda: None
    r.start_next = lambda: None
    r._episode_status = lambda: None

    class Live:
        def is_alive(self):
            return True

    r._job_threads[jid] = Live()
    r._tick()
    assert db.one("SELECT status, message FROM jobs WHERE id=?", (jid,))["status"] == "running"
    assert db.one("SELECT message FROM jobs WHERE id=?", (jid,))["message"] == "starting"

    class Dead:
        def is_alive(self):
            return False

    r._job_threads[jid] = Dead()
    r._tick()
    row = db.one("SELECT status, message FROM jobs WHERE id=?", (jid,))
    assert row["status"] == "waiting"
    assert "worker thread died" in (row["message"] or "")


def test_dead_sending_pack_is_reaped_before_kick_counts_it(tmp_path, monkeypatch):
    """51 idle CPUs with 35 'sending episode_cpu' and no RunPod id: kick must not treat those as live packs."""
    import time
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    monkeypatch.setattr("dubstudio.episode_cpu.one_cpu_on", lambda: True)
    monkeypatch.setattr("dubstudio.episode_cpu.wants", lambda episode_id: True)
    monkeypatch.setattr("dubstudio.cloud.pack_limit", lambda kind: 2)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="BOD", code="BODDEUS", folder=str(tmp_path), profile={})
    ghost = db.insert("episodes", show_id=sid, number=97, status="processing",
                      work_dir=str(tmp_path / "g"), output_dir=str(tmp_path / "o"))
    db.insert("jobs", episode_id=ghost, run=1, step="ingest", ord=1, status="done",
              needs=[], resource="cpu")
    gid = db.insert("jobs", episode_id=ghost, run=1, step="analyze", ord=2, status="running",
                    needs=[], resource="cpu", started=time.time() - 700,
                    message="sending episode_cpu to one rented machine")
    live = db.insert("episodes", show_id=sid, number=24, status="processing",
                     work_dir=str(tmp_path / "l"), output_dir=str(tmp_path / "o"))
    db.insert("jobs", episode_id=live, run=1, step="ingest", ord=1, status="done",
              needs=[], resource="cpu")
    hid = db.insert("jobs", episode_id=live, run=1, step="render", ord=2, status="waiting",
                    needs=[], resource="cpu")
    monkeypatch.setattr("dubstudio.episode_cpu.commands",
                        lambda runner, j: ([("render", ["y"])], ["render"], ["render"]))
    r = Runner(db)
    started = []
    r._start_episode_cpu = lambda *a, **k: started.append(a[0]["episode_id"])
    r._kick_one_cpu()
    th = r._job_threads.get(hid)
    if th is not None:
        th.join(2)
    assert db.one("SELECT status FROM jobs WHERE id=?", (gid,))["status"] == "waiting"
    assert started == [live]


def test_one_cpu_pack_is_not_a_dead_worker(tmp_path, monkeypatch):
    """Sending one episode to a CPU takes minutes and has no RunPod id yet.

    That pack is not the per-step worker thread. Treating it as dead restarted
    the pack every 30 seconds (BOD DE-US 1, eleven sends, no machine)."""
    import time
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="GS", code="TGSEED", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=1, status="processing",
                    work_dir=str(tmp_path / "w"), output_dir=str(tmp_path / "o"))
    jid = db.insert("jobs", episode_id=eid, run=1, step="mksrt_dub", ord=2, status="running",
                    needs=[], resource="cpu", message="sending episode_cpu to one rented machine",
                    started=time.time() - 200)
    r = Runner(db)
    r._one_cpu_packing = {eid}
    row = db.one("SELECT * FROM jobs WHERE id=?", (jid,))
    assert r._worker_thread_dead(row) is False


def test_sending_pack_without_a_thread_does_not_hold_a_slot(tmp_path, monkeypatch):
    """A deploy leaves 'sending' with no thread and no RunPod id. That row must not
    hold a pack slot (BOD 14/15 sat there while 48 CPUs were idle)."""
    import time
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="BOD", code="BODDEUS", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=24, status="processing",
                    work_dir=str(tmp_path / "w"), output_dir=str(tmp_path / "o"))
    jid = db.insert("jobs", episode_id=eid, run=1, step="render", ord=2, status="running",
                    needs=[], resource="cpu",
                    message="sending episode_cpu to one rented machine",
                    started=time.time() - 90)
    r = Runner(db)
    row = db.one("SELECT * FROM jobs WHERE id=?", (jid,))
    assert r._worker_thread_dead(row) is True

    class Live:
        def is_alive(self):
            return True

    r._job_threads[jid] = Live()
    assert r._worker_thread_dead(row) is False


def test_one_cpu_parks_a_processing_episode_that_has_no_machine(tmp_path, monkeypatch):
    """The board must not say Working for an episode RunPod has never seen."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    monkeypatch.setattr("dubstudio.episode_cpu.one_cpu_on", lambda: True)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="BOD", code="BODDEUS", folder=str(tmp_path), profile={})
    ghost = db.insert("episodes", show_id=sid, number=14, status="processing",
                      work_dir=str(tmp_path / "g"), output_dir=str(tmp_path / "o"))
    db.insert("jobs", episode_id=ghost, run=1, step="mksrt_dub", ord=2, status="waiting",
              needs=[], resource="cpu", message="")
    live = db.insert("episodes", show_id=sid, number=17, status="processing",
                     work_dir=str(tmp_path / "l"), output_dir=str(tmp_path / "o"))
    db.insert("jobs", episode_id=live, run=1, step="render", ord=2, status="running",
              needs=[], resource="cpu", message="STEP check",
              params={"cloud_watch": {"ids": ["cpu-1"]}})
    r = Runner(db)
    assert r._should_park_unsent(r._jobs_for_run(ghost)) is True
    assert r._should_park_unsent(r._jobs_for_run(live)) is False


def test_facemap_sentences_miss_is_sent_again(tmp_path, monkeypatch):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="BOD", code="BODDEUS", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=14, status="processing",
                    work_dir=str(tmp_path / "w"), output_dir=str(tmp_path / "o"))
    jid = db.insert("jobs", episode_id=eid, run=1, step="facemap", ord=8, status="failed",
                    needs=[], resource="gpu", attempt=1,
                    message="FileNotFoundError: the file is gone: /work/BODDEUS_EP14_DE_sentences.srt")
    r = Runner(db)
    r._requeue_sentences_pack_fails()
    row = db.one("SELECT status, message FROM jobs WHERE id=?", (jid,))
    assert row["status"] == "waiting"
    assert "face-map" in (row["message"] or "")


def test_hold_does_not_start_a_second_pack(tmp_path, monkeypatch):
    """The tick kicks the pack, then the job loop must not send it again."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    monkeypatch.setattr("dubstudio.episode_cpu.wants", lambda episode_id: True)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="GS", code="TGSEED", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=1, status="processing",
                    work_dir=str(tmp_path / "w"), output_dir=str(tmp_path / "o"))
    jid = db.insert("jobs", episode_id=eid, run=1, step="mksrt_dub", ord=2, status="waiting",
                    needs=[], resource="cpu", params={})
    r = Runner(db)
    r._one_cpu_packing = {eid}
    started = []
    r._start_episode_cpu = lambda *a, **k: started.append(1)
    row = db.one("SELECT * FROM jobs WHERE id=?", (jid,))
    assert r._one_cpu_hold(row) is True
    assert started == []


def test_hold_starts_render_when_covered_leads_with_before_render(tmp_path, monkeypatch):
    """Packing from render inserts before_render first. That is not a job row; start render."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    monkeypatch.setattr("dubstudio.episode_cpu.wants", lambda episode_id: True)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="GS", code="BODDEUS", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=2, status="processing",
                    work_dir=str(tmp_path / "w"), output_dir=str(tmp_path / "o"))
    db.insert("jobs", episode_id=eid, run=1, step="ingest", ord=1, status="done",
              needs=[], resource="cpu", params={})
    db.insert("jobs", episode_id=eid, run=1, step="mksrt_dub", ord=2, status="failed",
              needs=[], resource="cpu", params={})
    jid = db.insert("jobs", episode_id=eid, run=1, step="render", ord=20, status="waiting",
                    needs=[], resource="cpu", params={})
    monkeypatch.setattr("dubstudio.episode_cpu.commands",
                        lambda runner, j: ([("before_render", ["x"]), ("render", ["y"])],
                                           ["before_render", "render"],
                                           ["before_render", "render"]))
    r = Runner(db)
    started = []
    r._start_episode_cpu = lambda *a, **k: started.append(a[0]["step"])
    row = db.one("SELECT * FROM jobs WHERE id=?", (jid,))
    assert r._one_cpu_hold(row) is True
    assert started == ["render"]


def test_kick_sends_render_even_if_failed_whisper_has_watch_ids(tmp_path, monkeypatch):
    """Leftover cloud_watch on failed mksrt_dub used to skip the whole episode."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    monkeypatch.setattr("dubstudio.episode_cpu.one_cpu_on", lambda: True)
    monkeypatch.setattr("dubstudio.episode_cpu.wants", lambda episode_id: True)
    monkeypatch.setattr("dubstudio.cloud.pack_limit", lambda kind: 8)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="GS", code="BODDEUS", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=2, status="processing",
                    work_dir=str(tmp_path / "w"), output_dir=str(tmp_path / "o"))
    db.insert("jobs", episode_id=eid, run=1, step="ingest", ord=1, status="done",
              needs=[], resource="cpu", params={})
    db.insert("jobs", episode_id=eid, run=1, step="mksrt_dub", ord=2, status="failed",
              needs=[], resource="cpu",
              params={"cloud_watch": {"visit_name": "episode_cpu", "ids": ["old"]}})
    jid = db.insert("jobs", episode_id=eid, run=1, step="render", ord=20, status="waiting",
                    needs=[], resource="cpu", params={})
    db.insert("jobs", episode_id=eid, run=1, step="qc", ord=21, status="waiting",
              needs=[], resource="cpu", params={})
    monkeypatch.setattr("dubstudio.episode_cpu.commands",
                        lambda runner, j: ([("before_render", ["x"]), ("render", ["y"]), ("qc", ["z"])],
                                           ["before_render", "render", "qc"],
                                           ["before_render", "render", "qc"]))
    r = Runner(db)
    started = []
    r._start_episode_cpu = lambda *a, **k: started.append(a[0]["step"])
    r._kick_one_cpu()
    th = r._job_threads.get(jid)
    if th is not None:
        th.join(2)
    assert started == ["render"]


def test_kick_sends_render_when_tail_starts_at_clean_master(tmp_path, monkeypatch):
    """Retry from render when the clean master is already in R2. The pack is
    clean_master → transitions, so covered has no 'render' and used to skip the episode."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    monkeypatch.setattr("dubstudio.episode_cpu.one_cpu_on", lambda: True)
    monkeypatch.setattr("dubstudio.episode_cpu.wants", lambda episode_id: True)
    monkeypatch.setattr("dubstudio.cloud.pack_limit", lambda kind: 8)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="GS", code="BODDEUS", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=3, status="processing",
                    work_dir=str(tmp_path / "w"), output_dir=str(tmp_path / "o"))
    db.insert("jobs", episode_id=eid, run=1, step="ingest", ord=1, status="done",
              needs=[], resource="cpu", params={})
    db.insert("jobs", episode_id=eid, run=1, step="mksrt_dub", ord=2, status="failed",
              needs=[], resource="cpu", params={})
    jid = db.insert("jobs", episode_id=eid, run=1, step="render", ord=20, status="waiting",
                    needs=[], resource="cpu", params={})
    db.insert("jobs", episode_id=eid, run=1, step="transitions", ord=21, status="waiting",
              needs=[], resource="cpu", params={})
    monkeypatch.setattr("dubstudio.episode_cpu.commands",
                        lambda runner, j: ([("clean_master", ["x"]), ("transitions", ["y"])],
                                           ["clean_master", "transitions"],
                                           ["clean_master", "transitions"]))
    r = Runner(db)
    started = []
    r._start_episode_cpu = lambda *a, **k: started.append(a[0]["step"])
    r._kick_one_cpu()
    th = r._job_threads.get(jid)
    if th is not None:
        th.join(2)
    assert started == ["render"]


def test_skipped_story_beat_still_allows_analyze_rematch(tmp_path, monkeypatch):
    """Rerun-from analyze marks story_beat skipped. That must not empty the match visit."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="GS", code="TGSEED", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=65, status="processing",
                    work_dir=str(tmp_path / "w"), output_dir=str(tmp_path / "o"))
    db.insert("jobs", episode_id=eid, run=1, step="story_beat", ord=1, status="skipped",
              needs=[], resource="cpu", message="matching already ran on this run")
    jid = db.insert("jobs", episode_id=eid, run=1, step="analyze", ord=2, status="waiting",
                    needs=[], resource="cpu", params={"ctx": {"W": str(tmp_path / "w")}})
    r = Runner(db)
    j = db.one("SELECT * FROM jobs WHERE id=?", (jid,))
    assert r._story_beat_allows(j) is True


def test_analyze_retry_allows_even_if_story_beat_said_no(tmp_path, monkeypatch):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    monkeypatch.setattr("dubstudio.runner.story_beat.allows_analyze", lambda work: False)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="GS", code="TGSEED", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=181, status="processing",
                    work_dir=str(tmp_path / "w"), output_dir=str(tmp_path / "o"))
    db.insert("jobs", episode_id=eid, run=1, step="story_beat", ord=1, status="done",
              needs=[], resource="cpu")
    jid = db.insert("jobs", episode_id=eid, run=1, step="analyze", ord=2, status="waiting",
                    needs=[], resource="cpu", attempt=2, params={"ctx": {"W": str(tmp_path / "w")}})
    r = Runner(db)
    j = db.one("SELECT * FROM jobs WHERE id=?", (jid,))
    assert r._story_beat_allows(j) is True
    db.update("jobs", jid, attempt=0)
    j = db.one("SELECT * FROM jobs WHERE id=?", (jid,))
    assert r._story_beat_allows(j) is False


def test_leftover_render_is_closed_when_r2_has_masters_after_chain_ok(tmp_path, monkeypatch):
    """Odyssey DE 53: CHAIN OK and three masters on R2, check still waiting. Do not rent again."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="ODY", code="ODYSSEYUSDEWOSUBS", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=53, status="processing",
                    work_dir=str(tmp_path), output_dir=str(tmp_path))
    log = tmp_path / "render.log"
    log.write_text("FINAL CHECK PASSED\nCHAIN OK\nworker uploaded output videos to the cloud\n")
    t0 = 1_000.0
    db.insert("renders", episode_id=eid, version=1, status="running", created=t0)
    for kind, name in (("clean", "c.mp4"), ("dub_subs", "fr.mp4"), ("en_subs", "en.mp4")):
        db.insert("uploads", episode_id=eid, kind=kind, name=name, status="done",
                  created=t0 + 10, finished=t0 + 10, size=1, sent=1)
    rid = db.insert("jobs", episode_id=eid, run=1, step="render", ord=1, status="running",
                    needs=[], resource="cpu", log_path=str(log))
    db.insert("jobs", episode_id=eid, run=1, step="check", ord=2, status="waiting",
              needs=["render"], resource="cpu")
    r = Runner(db)
    r._keep_awake = lambda on: None
    j = db.one("SELECT * FROM jobs WHERE id=?", (rid,))
    monkeypatch.setattr("dubstudio.storage.masters_missing_from_cloud", lambda show, ep: [])
    assert r._tail_already_finished(j) is True
    sent = []
    monkeypatch.setattr("dubstudio.cloud.run_chain", lambda *a, **k: sent.append(True) or {"rc": 0})
    monkeypatch.setattr("dubstudio.cloud.release_previous", lambda path, **k: [])
    r._run_cloud_tail(j)
    assert sent == []
    assert db.one("SELECT status FROM jobs WHERE id=?", (rid,))["status"] == "done"


def test_editor_rerender_does_not_skip_when_r2_masters_are_from_auto_render(tmp_path, monkeypatch):
    """IMTS-FR-Revised ep 95: first auto-render files on R2 + old CHAIN OK must not skip the editor Render."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="IMTS", code="IMTSFRREVISED", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=95, status="processing",
                    work_dir=str(tmp_path), output_dir=str(tmp_path))
    log = tmp_path / "render.log"
    log.write_text("FINAL CHECK PASSED\nCHAIN OK\nworker uploaded output videos to the cloud\n")
    auto = 1_000.0
    for kind, name in (("clean", "c.mp4"), ("dub_subs", "fr.mp4"), ("en_subs", "en.mp4")):
        db.insert("uploads", episode_id=eid, kind=kind, name=name, status="done",
                  created=auto, finished=auto, size=1, sent=1)
    db.insert("renders", episode_id=eid, version=4, status="waiting", created=auto + 500)
    rid = db.insert("jobs", episode_id=eid, run=1, step="render", ord=1, status="running",
                    needs=[], resource="cpu", log_path=str(log))
    db.insert("jobs", episode_id=eid, run=1, step="check", ord=2, status="waiting",
              needs=["render"], resource="cpu")
    r = Runner(db)
    r._keep_awake = lambda on: None
    j = db.one("SELECT * FROM jobs WHERE id=?", (rid,))
    monkeypatch.setattr("dubstudio.storage.masters_missing_from_cloud", lambda show, ep: [])
    assert r._tail_already_finished(j) is False
    sent = []
    monkeypatch.setattr("dubstudio.cloud.run_chain", lambda *a, **k: sent.append(True) or {"rc": 0, "pending": True,
                                                                                          "watch": {}})
    monkeypatch.setattr("dubstudio.cloud.release_previous", lambda path, **k: [])
    # _run_cloud_tail needs episode_context files; we only assert leftover skip did not fire.
    assert r._masters_written_for_current_render(eid) is False


def test_clear_render_visit_log_drops_previous_chain_ok(tmp_path, monkeypatch):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="IMTS", code="IMTSFRREVISED", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=95, status="done",
                    work_dir=str(tmp_path), output_dir=str(tmp_path))
    log = tmp_path / "logs" / "run1_render.log"
    log.parent.mkdir(parents=True)
    log.write_text("CHAIN OK\nFINAL CHECK PASSED\n")
    db.insert("jobs", episode_id=eid, run=1, step="render", ord=1, status="done",
              needs=[], resource="cpu", log_path=str(log))
    r = Runner(db)
    r.clear_render_visit_log(eid)
    assert log.read_text() == ""


def test_leftover_render_is_closed_when_check_already_passed(tmp_path, monkeypatch):
    """A website restart used to set a finished render back to waiting and rent a second tail."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="TRA", code="TRACCIDENTESP", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=89, status="processing",
                    work_dir=str(tmp_path), output_dir=str(tmp_path))
    log = tmp_path / "render.log"
    log.write_text("")
    rid = db.insert("jobs", episode_id=eid, run=1, step="render", ord=1, status="running",
                    needs=[], resource="cpu", log_path=str(log))
    db.insert("jobs", episode_id=eid, run=1, step="check", ord=2, status="done",
              needs=["render"], resource="cpu")
    db.insert("jobs", episode_id=eid, run=1, step="publish", ord=3, status="done",
              needs=["check"], resource="cpu")
    r = Runner(db)
    r._keep_awake = lambda on: None
    j = db.one("SELECT * FROM jobs WHERE id=?", (rid,))
    assert r._tail_already_finished(j) is True
    released = []
    monkeypatch.setattr("dubstudio.cloud.release_previous", lambda path, **k: released.append(path) or [])
    r._close_leftover_render(j)
    assert db.one("SELECT status FROM jobs WHERE id=?", (rid,))["status"] == "done"
    assert released == [str(log)]

    sent = []
    monkeypatch.setattr("dubstudio.cloud.run_chain", lambda *a, **k: sent.append(True) or {"rc": 0})
    r._run_cloud_tail(j)
    assert sent == []
    assert db.one("SELECT status FROM jobs WHERE id=?", (rid,))["status"] == "done"


def test_resume_marks_leftover_render_done_instead_of_waiting(tmp_path, monkeypatch):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="TRA", code="TRACCIDENTESP", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=92, status="processing",
                    work_dir=str(tmp_path), output_dir=str(tmp_path))
    log = tmp_path / "render.log"
    log.write_text("")
    rid = db.insert("jobs", episode_id=eid, run=1, step="render", ord=1, status="running",
                    needs=[], resource="cpu", log_path=str(log))
    db.insert("jobs", episode_id=eid, run=1, step="check", ord=2, status="done",
              needs=["render"], resource="cpu")
    oid = db.insert("jobs", episode_id=eid, run=1, step="match", ord=0, status="running",
                    needs=[], resource="cpu", log_path=str(tmp_path / "match.log"))
    r = Runner(db)
    monkeypatch.setattr(r, "_stop_orphan", lambda p: None)
    monkeypatch.setattr("dubstudio.cloud.release_previous", lambda path, **k: [])
    r._resume_link_imports = lambda: None
    r._enforce_cap = lambda: None
    monkeypatch.setattr("dubstudio.runner.threading.Thread", lambda *a, **k: type("T", (), {"start": lambda self: None})())
    r.start()
    assert db.one("SELECT status FROM jobs WHERE id=?", (rid,))["status"] == "done"
    assert db.one("SELECT status, message FROM jobs WHERE id=?", (oid,))["status"] == "waiting"


def test_empty_match_visit_closes_when_check_already_passed(tmp_path, monkeypatch):
    """God Seed 34a: a leftover analyze retry failed the episode after render/publish were done."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="GS", code="GODSEEDUSDEMERGED", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=34001, status="failed",
                    work_dir=str(tmp_path), output_dir=str(tmp_path))
    db.insert("jobs", episode_id=eid, run=1, step="story_beat", ord=0, status="done",
              needs=[], resource="cpu")
    aid = db.insert("jobs", episode_id=eid, run=1, step="analyze", ord=1, status="running",
                    needs=[], resource="cpu",
                    params={"fn": "x", "cmd": ["true"], "ctx": {"W": str(tmp_path)}},
                    log_path=str(tmp_path / "analyze.log"))
    db.insert("jobs", episode_id=eid, run=1, step="merged", ord=2, status="done", needs=[], resource="cpu")
    db.insert("jobs", episode_id=eid, run=1, step="check", ord=3, status="done", needs=[], resource="cpu")
    monkeypatch.setattr("dubstudio.runner.story_beat.allows_analyze", lambda work: False)
    r = Runner(db)
    r._keep_awake = lambda on: None
    j = db.one("SELECT * FROM jobs WHERE id=?", (aid,))
    r._run_match(j)
    assert db.one("SELECT status FROM jobs WHERE id=?", (aid,))["status"] == "done"


def test_wait_for_step_parks_when_lip_merge_is_not_done(tmp_path, monkeypatch):
    """Cut/manifest must not sit Running in a sleep loop until merge finishes (IMTS FR 320)."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="IMTS", code="IMTSFRDE", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=320, status="processing",
                    work_dir=str(tmp_path / "w"), output_dir=str(tmp_path / "o"))
    mid = db.insert("jobs", episode_id=eid, run=1, step="manifest", ord=1, status="running",
                    needs=["sheet"], resource="cpu")
    db.insert("jobs", episode_id=eid, run=1, step="lip_merge", ord=2, status="waiting",
              needs=["lip_mesh"], resource="cpu")
    r = Runner(db)
    r._keep_awake = lambda on: None
    j = db.one("SELECT * FROM jobs WHERE id=?", (mid,))
    assert r._wait_for_step(j, "lip_merge") is False
    row = db.one("SELECT * FROM jobs WHERE id=?", (mid,))
    assert row["status"] == "waiting"
    assert "lip_merge" in (row.get("message") or "")


def test_closing_finished_mesh_also_closes_waiting_merge(tmp_path, monkeypatch):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    work = tmp_path / "w"
    work.mkdir()
    sid = db.insert("shows", name="IMTS", code="IMTSFRDE", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=320, status="processing",
                    work_dir=str(work), output_dir=str(tmp_path / "o"))
    mesh = db.insert("jobs", episode_id=eid, run=1, step="lip_mesh", ord=1, status="running",
                     needs=[], resource="cpu", log_path=str(tmp_path / "m.log"))
    merge = db.insert("jobs", episode_id=eid, run=1, step="lip_merge", ord=2, status="waiting",
                      needs=["lip_mesh"], resource="cpu")
    r = Runner(db)
    r._keep_awake = lambda on: None
    monkeypatch.setattr("dubstudio.cloud.release_previous", lambda path, **k: [])
    j = db.one("SELECT * FROM jobs WHERE id=?", (mesh,))
    r._close_finished_orphan(j)
    assert db.one("SELECT status FROM jobs WHERE id=?", (mesh,))["status"] == "done"
    assert db.one("SELECT status FROM jobs WHERE id=?", (merge,))["status"] == "done"


def test_dead_thread_marks_finished_lip_done_so_mesh_can_start(tmp_path, monkeypatch):
    """Website thread died after '97 range files in …'. Retrying lip blocked lip_mesh for hours."""
    import time
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    work = tmp_path / "w"
    work.mkdir()
    sid = db.insert("shows", name="ODY", code="ODYSSEYUSDEWOSUBS", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=90, status="processing",
                    work_dir=str(work), output_dir=str(tmp_path / "o"))
    log = tmp_path / "lip.log"
    log.write_text("97 range files in 548 s (workers used 3687 s, 0 retries)\n")
    lid = db.insert("jobs", episode_id=eid, run=1, step="lip_gpu", ord=1, status="running",
                    needs=[], resource="cpu", message="7 of 8 pieces: on a machine",
                    started=time.time() - 200, log_path=str(log))
    mid = db.insert("jobs", episode_id=eid, run=1, step="lip_mesh", ord=2, status="waiting",
                    needs=["lip_gpu"], resource="cpu")
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._maybe_daily_cleanup = lambda: None
    r._tick_link_imports = lambda: None
    r._hold_openrouter_hour = lambda: None
    r._recover_missing_work = lambda: None
    r._yield_lip_waiters = lambda: None
    r.start_next = lambda: None
    r._episode_status = lambda: None
    r._work_ready_to_start = lambda j: True
    monkeypatch.setattr("dubstudio.cloud.release_previous", lambda path, **k: [])
    monkeypatch.setattr("dubstudio.cloud.enabled_for", lambda step: False)

    class Dead:
        def is_alive(self):
            return False

    r._job_threads[lid] = Dead()
    r._tick()
    assert db.one("SELECT status FROM jobs WHERE id=?", (lid,))["status"] == "done"
    assert "already finished" in (db.one("SELECT message FROM jobs WHERE id=?", (lid,))["message"] or "")
    assert db.one("SELECT status FROM jobs WHERE id=?", (mid,))["status"] == "waiting"


def test_dead_thread_marks_finished_publish_done(tmp_path, monkeypatch):
    import time
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="IMTS", code="IMTSFRDE", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=287, status="processing",
                    work_dir=str(tmp_path / "w"), output_dir=str(tmp_path / "o"))
    log = tmp_path / "pub.log"
    log.write_text("11 files queued for the cloud, 85 work files kept\n")
    pid = db.insert("jobs", episode_id=eid, run=1, step="publish", ord=1, status="running",
                    needs=[], resource="cpu", message="packing files",
                    started=time.time() - 200, log_path=str(log))
    cid = db.insert("jobs", episode_id=eid, run=1, step="cleanup", ord=2, status="waiting",
                    needs=["publish"], resource="cpu")
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._maybe_daily_cleanup = lambda: None
    r._tick_link_imports = lambda: None
    r._hold_openrouter_hour = lambda: None
    r._recover_missing_work = lambda: None
    r._yield_lip_waiters = lambda: None
    r.start_next = lambda: None
    r._episode_status = lambda: None
    r._work_ready_to_start = lambda j: True
    monkeypatch.setattr("dubstudio.cloud.enabled_for", lambda step: False)

    class Dead:
        def is_alive(self):
            return False

    r._job_threads[pid] = Dead()
    r._tick()
    assert db.one("SELECT status FROM jobs WHERE id=?", (pid,))["status"] == "done"
    assert db.one("SELECT status FROM jobs WHERE id=?", (cid,))["status"] in ("waiting", "running")


def _stub_tick(r, monkeypatch):
    r._keep_awake = lambda on: None
    r._maybe_daily_cleanup = lambda: None
    r._tick_link_imports = lambda: None
    r._hold_openrouter_hour = lambda: None
    r._recover_missing_work = lambda: None
    r._yield_lip_waiters = lambda: None
    r.start_next = lambda: None
    r._episode_status = lambda: None
    r._work_ready_to_start = lambda j: True
    monkeypatch.setattr("dubstudio.cloud.enabled_for", lambda step: False)


def test_restart_keeps_watching_stored_runpod_ids(tmp_path, monkeypatch):
    """A deploy must not pack the same visit again while RunPod still has the ticket."""
    import time
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="HIH", code="HIHJPUS", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=5, status="processing",
                    work_dir=str(tmp_path / "w"), output_dir=str(tmp_path / "o"))
    jid = db.insert("jobs", episode_id=eid, run=1, step="facemap", ord=1, status="running",
                    needs=[], resource="gpu", message="on a machine",
                    started=time.time() - 200, log_path=str(tmp_path / "f.log"),
                    params={"cloud_watch": {"mode": "command", "kind": "gpu", "name": "facemap",
                                            "ids": ["rp-keep"]}})
    r = Runner(db)
    r._keep_awake = lambda on: None
    r._resume_link_imports = lambda: None
    r._enforce_cap = lambda: None
    r.thread = type("T", (), {"start": lambda self: None})()
    # start() walks running rows then starts the loop thread; skip the loop.
    import threading
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)
    r.start()
    row = db.one("SELECT * FROM jobs WHERE id=?", (jid,))
    assert row["status"] == "running"
    assert "resumed after a restart" not in (row.get("message") or "")
    assert (row.get("params") or {}).get("cloud_watch", {}).get("ids") == ["rp-keep"]


def test_tick_marks_done_when_runpod_job_completed(tmp_path, monkeypatch):
    import time
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    work = tmp_path / "w"
    work.mkdir()
    sid = db.insert("shows", name="HIH", code="HIHJPUS", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=5, status="processing",
                    work_dir=str(work), output_dir=str(tmp_path / "o"))
    log = tmp_path / "f.log"
    log.write_text("")
    jid = db.insert("jobs", episode_id=eid, run=1, step="facemap", ord=1, status="running",
                    needs=[], resource="gpu", message="on a machine",
                    started=time.time() - 200, log_path=str(log),
                    params={"cloud_watch": {"mode": "command", "kind": "gpu", "name": "facemap",
                                            "ids": ["rp1"], "back_work": "bw", "back_out": "bo", "there": []}})
    r = Runner(db)
    _stub_tick(r, monkeypatch)
    monkeypatch.setattr("dubstudio.cloud.snapshot_jobs", lambda ids, kind="cpu": {
        "done": {"rp1": {"status": "COMPLETED", "output": {"ok": True, "rc": 0, "seconds": 1, "sent": {}}}},
        "failed": {}, "pending": [], "on_machine": 0, "waiting": 0})
    monkeypatch.setattr("dubstudio.cloud.apply_command_result", lambda *a, **k: {"ok": True})
    r._tick()
    row = db.one("SELECT * FROM jobs WHERE id=?", (jid,))
    assert row["status"] == "done"
    assert not (row.get("params") or {}).get("cloud_watch")


def test_tick_closes_watch_when_r2_already_has_outputs(tmp_path, monkeypatch):
    import time
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    work = tmp_path / "w"
    work.mkdir()
    (work / "broll_library").mkdir()
    (work / "broll_library" / "face_map.json").write_text("{}")
    sid = db.insert("shows", name="HIH", code="HIHJPUS", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=5, status="processing",
                    work_dir=str(work), output_dir=str(tmp_path / "o"))
    log = tmp_path / "f.log"
    log.write_text("facemap: done in 10 s; 2 files came back\n")
    jid = db.insert("jobs", episode_id=eid, run=1, step="facemap", ord=1, status="running",
                    needs=[], resource="gpu", message="on a machine",
                    started=time.time() - 200, log_path=str(log),
                    params={"cloud_watch": {"mode": "command", "kind": "gpu", "name": "facemap",
                                            "ids": ["rp-pending"]}})
    r = Runner(db)
    _stub_tick(r, monkeypatch)
    monkeypatch.setattr("dubstudio.cloud.snapshot_jobs", lambda ids, kind="cpu": {
        "done": {}, "failed": {}, "pending": ["rp-pending"], "on_machine": 1, "waiting": 0})
    monkeypatch.setattr("dubstudio.cloud.step_outputs_ready", lambda *a, **k: True)
    monkeypatch.setattr("dubstudio.cloud.release_previous", lambda path, **k: [])
    r._tick()
    row = db.one("SELECT * FROM jobs WHERE id=?", (jid,))
    assert row["status"] == "done"
    assert "already finished" in (row.get("message") or "")


def test_tick_marks_visit_siblings_when_chain_completes(tmp_path, monkeypatch):
    import time
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    work = tmp_path / "w"
    work.mkdir()
    sid = db.insert("shows", name="HIH", code="HIHJPUS", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=5, status="processing",
                    work_dir=str(work), output_dir=str(tmp_path / "o"))
    log = tmp_path / "lips.log"
    log.write_text("")
    mesh = db.insert("jobs", episode_id=eid, run=1, step="lip_mesh", ord=1, status="running",
                     needs=[], resource="cpu", message="lips: waiting for a free machine",
                     started=time.time() - 200, log_path=str(log))
    merge = db.insert("jobs", episode_id=eid, run=1, step="lip_merge", ord=2, status="waiting",
                      needs=["lip_mesh"], resource="cpu")
    db.update("jobs", mesh, params={"cloud_watch": {
        "mode": "command", "kind": "cpu", "name": "lips", "ids": ["rp-lips"],
        "back_work": "bw", "back_out": "bo", "there": [], "to_mark": [mesh, merge]}})
    r = Runner(db)
    _stub_tick(r, monkeypatch)
    monkeypatch.setattr("dubstudio.cloud.snapshot_jobs", lambda ids, kind="cpu": {
        "done": {"rp-lips": {"status": "COMPLETED", "output": {"ok": True, "rc": 0, "seconds": 2, "sent": {}}}},
        "failed": {}, "pending": [], "on_machine": 0, "waiting": 0})
    monkeypatch.setattr("dubstudio.cloud.apply_command_result", lambda *a, **k: {"ok": True})
    r._tick()
    assert db.one("SELECT status FROM jobs WHERE id=?", (mesh,))["status"] == "done"
    assert db.one("SELECT status FROM jobs WHERE id=?", (merge,))["status"] == "done"


def test_worker_thread_dead_is_false_while_cloud_watch_ids_exist(tmp_path, monkeypatch):
    import time
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="HIH", code="HIHJPUS", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=5, status="processing",
                    work_dir=str(tmp_path / "w"), output_dir=str(tmp_path / "o"))
    j = {"id": 1, "status": "running", "started": time.time() - 200,
         "params": {"cloud_watch": {"ids": ["rp1"]}}}
    r = Runner(db)
    assert r._worker_thread_dead(j) is False


def test_painted_cpu_step_is_not_a_dead_worker_thread(tmp_path, monkeypatch):
    """BTR 76–79: lip_gpu is running because the one-CPU visit said STEP lip_gpu.

    That row has no website thread and no RunPod id. The id is on the visit head,
    which is still IN_PROGRESS. Resetting lip_gpu to 'worker thread died' was wrong."""
    import time
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="BTR", code="BTRDEMOTION", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=76, status="processing",
                    work_dir=str(tmp_path / "w"), output_dir=str(tmp_path / "o"))
    db.insert("jobs", episode_id=eid, run=1, step="mksrt_dub", ord=1, status="running",
              needs=[], resource="cpu", message="STEP lip_gpu", started=time.time() - 400,
              params={"cloud_watch": {"ids": ["cpu-76"], "visit_name": "episode_cpu",
                                      "runpod_state": "IN_PROGRESS"}})
    lip = db.insert("jobs", episode_id=eid, run=1, step="lip_gpu", ord=8, status="running",
                    needs=[], resource="cpu", message="on this episode's CPU",
                    started=time.time() - 200)
    r = Runner(db)
    row = db.one("SELECT * FROM jobs WHERE id=?", (lip,))
    assert r._worker_thread_dead(row) is False


def test_queue_working_matches_runpod_in_progress(tmp_path, monkeypatch):
    """Working is who RunPod has IN_PROGRESS, including a review wait that still holds the CPU.

    A posted ticket (one CPU: + IN_QUEUE) stays in the line. A COMPLETED visit does not."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="BTR", code="BTRDEMOTION", folder=str(tmp_path), profile={})

    def ep(number, status, step, job_status, message, state):
        eid = db.insert("episodes", show_id=sid, number=number, status=status, queued=number,
                        work_dir=str(tmp_path / str(number)), output_dir=str(tmp_path / "o"))
        db.insert("jobs", episode_id=eid, run=1, step=step, ord=1, status=job_status,
                  needs=[], resource="cpu", message=message,
                  params={"cloud_watch": {"ids": [f"cpu-{number}"], "visit_name": "episode_cpu",
                                          "runpod_state": state}})
        return eid

    ep(76, "processing", "mksrt_dub", "running", "STEP lip_gpu", "IN_PROGRESS")
    ep(35, "queued", "mksrt_dub", "needs_input",
       "ready for review: open the editor, check the clips, then press Render", "IN_PROGRESS")
    ep(55, "processing", "translate", "running", "one CPU: translate, render", "IN_QUEUE")
    ep(52, "processing", "check", "running", "one CPU: check", "COMPLETED")
    r = Runner(db)
    r._keep_awake = lambda on: None
    view = r.queue_view(db)
    assert [e["number"] for e in view["working"]] == [35, 76]
    assert [e["number"] for e in view["waiting"]] == [52, 55]


def test_tick_marks_a_finished_episode_done_before_it_packs_anyone(tmp_path, monkeypatch):
    """BOD ep3 had every job done and still sat Working while other eps held the tick."""
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="BOD", code="BODDEUS", folder=str(tmp_path), profile={})
    done_id = db.insert("episodes", show_id=sid, number=3, status="processing",
                        work_dir=str(tmp_path), output_dir=str(tmp_path))
    wait_id = db.insert("episodes", show_id=sid, number=4, status="processing",
                        work_dir=str(tmp_path), output_dir=str(tmp_path))
    db.insert("jobs", episode_id=done_id, run=1, step="check", ord=1, status="done",
              needs=[], resource="cpu")
    db.insert("jobs", episode_id=done_id, run=1, step="notes", ord=2, status="done",
              needs=[], resource="cpu")
    db.insert("jobs", episode_id=done_id, run=1, step="publish", ord=3, status="done",
              needs=[], resource="cpu")
    db.insert("jobs", episode_id=done_id, run=1, step="cleanup", ord=4, status="done",
              needs=[], resource="cpu")
    db.insert("jobs", episode_id=wait_id, run=1, step="mksrt_dub", ord=1, status="waiting",
              needs=[], resource="cpu")
    r = Runner(db)
    order = []
    real_status = r._episode_status
    r._episode_status = lambda: (order.append("status"), real_status())[1]
    r._kick_one_cpu = lambda: order.append("kick")
    _stub_tick(r, monkeypatch)
    r._episode_status = lambda: (order.append("status"), real_status())[1]
    r._cloud_upload = lambda eid: None
    r.start_next = lambda: None
    r._tick()
    assert order[0] == "status"
    assert db.one("SELECT status FROM episodes WHERE id=?", (done_id,))["status"] == "done"


def test_tick_resends_a_render_that_sat_on_a_machine_with_no_finish(tmp_path, monkeypatch):
    """Live watch uses snapshot_jobs, not wait(). A silent IN_PROGRESS never stalled (WBT 73)."""
    import time
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    work = tmp_path / "w"
    work.mkdir()
    sid = db.insert("shows", name="WBT", code="WBTFRDE", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=73, status="processing",
                    work_dir=str(work), output_dir=str(tmp_path / "o"))
    log = tmp_path / "r.log"
    log.write_text("")
    jid = db.insert("jobs", episode_id=eid, run=1, step="render", ord=1, status="running",
                    needs=[], resource="cpu", message="this step: on a machine",
                    started=time.time() - 4000, log_path=str(log),
                    params={"cloud_watch": {"mode": "command", "kind": "cpu", "name": "render_tail",
                                            "ids": ["old-ticket"], "payload": {}}})
    r = Runner(db)
    _stub_tick(r, monkeypatch)
    cancelled = []
    monkeypatch.setattr("dubstudio.cloud.snapshot_jobs", lambda ids, kind="cpu": {
        "done": {}, "failed": {}, "pending": ["old-ticket"], "on_machine": 1, "waiting": 0})
    monkeypatch.setattr("dubstudio.cloud.step_outputs_ready", lambda *a, **k: False)
    monkeypatch.setattr("dubstudio.cloud.cancel", lambda jid, kind="cpu": cancelled.append(jid))
    monkeypatch.setattr("dubstudio.cloud.resubmit_command", lambda watch, log=print: dict(
        watch, ids=["new-ticket"], tries=int(watch.get("tries") or 0) + 1,
        in_progress_since=time.time()))
    r._tick()
    row = db.one("SELECT * FROM jobs WHERE id=?", (jid,))
    assert cancelled == ["old-ticket"]
    assert (row.get("params") or {}).get("cloud_watch", {}).get("ids") == ["new-ticket"]
    assert row["status"] == "running"


def test_one_cpu_idle_queue_gets_a_new_ticket_instead_of_failing(tmp_path, monkeypatch):
    """BOD packing Whisper: one-CPU reap used to fail the episode on idle-ignore."""
    import time
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    work = tmp_path / "w"
    work.mkdir()
    sid = db.insert("shows", name="BOD", code="BODDEUS", folder=str(tmp_path), profile={})
    eid = db.insert("episodes", show_id=sid, number=14, status="processing",
                    work_dir=str(work), output_dir=str(tmp_path / "o"))
    log = tmp_path / "m.log"
    log.write_text("")
    jid = db.insert(
        "jobs", episode_id=eid, run=1, step="mksrt_dub", ord=1, status="running",
        needs=[], resource="cpu", message="packing this episode onto one CPU",
        started=time.time() - 600, log_path=str(log), attempt=0,
        params={"cloud_watch": {
            "mode": "command", "kind": "cpu", "name": "episode_cpu",
            "visit_name": "episode_cpu", "ids": ["old-ticket"], "payload": {},
            "tries": 12, "order": [], "covered": ["mksrt_dub"]}})
    r = Runner(db)
    cancelled = []
    monkeypatch.setattr("dubstudio.cloud.snapshot_jobs", lambda ids, kind="cpu": {
        "done": {}, "failed": {}, "pending": ["old-ticket"], "on_machine": 0, "waiting": 1})
    monkeypatch.setattr("dubstudio.cloud.step_outputs_ready", lambda *a, **k: False)
    monkeypatch.setattr(
        "dubstudio.cloud.stall_watch_if_queued",
        lambda *a, **k: "idle workers ignored the queue")
    monkeypatch.setattr("dubstudio.cloud.stall_watch_if_silent", lambda *a, **k: None)
    monkeypatch.setattr("dubstudio.cloud.cancel", lambda jid, kind="cpu": cancelled.append(jid))
    monkeypatch.setattr("dubstudio.cloud.resubmit_command", lambda watch, log=print: dict(
        watch, ids=["new-ticket"], tries=int(watch.get("tries") or 0) + 1))
    j = db.one("SELECT * FROM jobs WHERE id=?", (jid,))
    r._reap_one_cloud(j, (j.get("params") or {})["cloud_watch"])
    row = db.one("SELECT * FROM jobs WHERE id=?", (jid,))
    assert cancelled == ["old-ticket"]
    assert row["status"] == "running"
    assert (row.get("params") or {}).get("cloud_watch", {}).get("ids") == ["new-ticket"]
    assert "waiting for a free machine" in (row.get("message") or "")
