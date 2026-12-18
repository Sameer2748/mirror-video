"""One episode keeps one machine, and the status line is about that episode.

A restart must not cancel a job already encoding. Only leftover IN_QUEUE tickets are
released. The status line counts this step's jobs, not how many machines the whole pool
is using.
"""
import urllib.error
from pathlib import Path

from dubstudio import cloud


OLD = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee-e1"
HELD = "bbbbbbbb-bbbb-cccc-dddd-eeeeeeeeeeee-e1"
QUEUED = "cccccccc-bbbb-cccc-dddd-eeeeeeeeeeee-e1"


def test_a_restart_releases_only_the_job_still_holding_the_machine(tmp_path, monkeypatch):
    log = tmp_path / "render.log"
    log.write_text(
        f"render_tail: sent to a rented cpu machine (job {OLD})\n"
        f"render_tail: sent to a rented cpu machine (job {HELD})\n"
        f"render_tail: sent to a rented cpu machine (job {QUEUED})\n"
    )
    states = {OLD: "COMPLETED", HELD: "IN_PROGRESS", QUEUED: "IN_QUEUE"}
    cancelled = []
    monkeypatch.setattr(cloud, "status", lambda jid, kind="cpu": {"status": states[jid]})
    monkeypatch.setattr(cloud, "cancel", lambda jid, kind="cpu": cancelled.append((jid, kind)))
    notes = []
    released = cloud.release_previous(log, kind="cpu", log=notes.append)
    assert released == [QUEUED]
    assert cancelled == [(QUEUED, "cpu")]
    assert notes == ["released 1 queued leftover job(s) for this step"]
    assert cloud.latest_running_job(log, kind="cpu") == HELD


def test_run_command_keeps_an_in_progress_machine(tmp_path, monkeypatch):
    """Website restart used to cancel the encoding box and pack from zero."""
    log = tmp_path / "render.log"
    log.write_text(f"sent (job {HELD})\n")
    monkeypatch.setattr(cloud, "latest_running_job", lambda *a, **k: HELD)
    monkeypatch.setattr(cloud, "release_previous", lambda *a, **k: [])
    packed = []
    monkeypatch.setattr(cloud, "_tar", lambda *a, **k: packed.append(1) or 0)
    out = cloud.run_command(
        None, {}, {"id": 1, "work_dir": str(tmp_path), "output_dir": str(tmp_path / "out")},
        "render_tail", ["echo"], object(), release_log=str(log), kind="cpu", defer_wait=True)
    assert out.get("pending") is True
    assert out["watch"]["ids"] == [HELD]
    assert packed == []


def test_a_finished_job_is_not_released(tmp_path, monkeypatch):
    log = tmp_path / "render.log"
    log.write_text(f"sent (job {OLD})\n")
    monkeypatch.setattr(cloud, "status", lambda jid, kind="cpu": {"status": "COMPLETED"})
    monkeypatch.setattr(cloud, "cancel", lambda jid, kind="cpu": (_ for _ in ()).throw(AssertionError("cancelled")))
    assert cloud.release_previous(log) == []
    assert cloud.release_previous(tmp_path / "missing.log") == []


def test_the_new_send_releases_the_old_machine_before_it_packs(tmp_path, monkeypatch):
    log = tmp_path / "render.log"
    log.write_text(f"sent (job {HELD})\n")
    seen = []

    def release(path, kind="cpu", log=None):
        seen.append((Path(path), kind))
        raise RuntimeError("stop after release")

    monkeypatch.setattr(cloud, "release_previous", release)
    try:
        cloud.run_command(None, {}, {"work_dir": str(tmp_path), "output_dir": str(tmp_path / "out")},
                          "render_tail", ["echo"], object(), release_log=log, kind="cpu")
        raise AssertionError("packing continued after the release")
    except RuntimeError as ex:
        assert "stop after release" in str(ex)
    assert seen == [(log, "cpu")]


def test_the_status_line_counts_this_step_not_the_pool(monkeypatch):
    calls = {"n": 0}

    def status(jid, kind="cpu"):
        calls["n"] += 1
        if jid == "piece-a" and calls["n"] < 3:
            return {"status": "IN_PROGRESS"}
        if jid == "piece-b" and calls["n"] < 3:
            return {"status": "IN_QUEUE"}
        return {"status": "COMPLETED", "output": {}}

    def health(kind="cpu"):
        return {"workers": {"idle": 0}, "jobs": {"inQueue": 0}}

    monkeypatch.setattr(cloud, "status", status)
    monkeypatch.setattr(cloud, "health", health)
    cloud._health_memo.clear()
    seen = []
    done, failed = cloud.wait(["piece-a", "piece-b"], on_progress=lambda d, t, info: seen.append(dict(info)), poll=0, timeout=5)
    assert not failed and set(done) == {"piece-a", "piece-b"}
    assert seen[0] == {"on_machine": 1, "waiting": 1}
    assert cloud.step_wait_message("render tail", seen[0]) == "render tail: 1 on a machine, 1 waiting for a free machine"
    assert cloud.step_wait_message("render tail", {"on_machine": 1, "waiting": 0}) == "render tail: on a machine"
    assert cloud.step_wait_message("render tail", {"on_machine": 0, "waiting": 1}) == "render tail: waiting for a free machine"
    assert "8 working" not in cloud.step_wait_message("render tail", {"on_machine": 0, "waiting": 1})


def test_each_attempt_gets_its_own_cloud_files():
    """A cancelled job can still upload. It must not be able to write the file the new attempt reads."""
    parts = ("work_in", "out_in", "work_out", "out_out")
    a = cloud.new_send()
    first = {cloud.step_object("render", part, a) for part in parts}
    b = cloud.new_send()
    second = {cloud.step_object("render", part, b) for part in parts}
    assert a != b and first.isdisjoint(second)
    assert all(name.startswith("cloud/render_") and name.endswith(".tar.gz") for name in first)


def test_a_missing_machine_job_fails_instead_of_waiting(monkeypatch):
    def status(jid, kind="cpu"):
        raise urllib.error.HTTPError("https://x", 404, "missing", {}, None)

    monkeypatch.setattr(cloud, "status", status)
    monkeypatch.setattr(cloud, "health", lambda kind="cpu": {"workers": {"idle": 0}, "jobs": {"inQueue": 0}})
    cloud._health_memo.clear()
    done, failed = cloud.wait(["gone"], poll=0, timeout=5)
    assert done == {}
    assert failed == {"gone": "the machine job is gone"}


def test_stuck_queue_is_cancelled_when_workers_are_idle(monkeypatch):
    cancelled = []
    monkeypatch.setattr(cloud, "status", lambda jid, kind="cpu": {"status": "IN_QUEUE"})
    monkeypatch.setattr(cloud, "cancel", lambda jid, kind="cpu": cancelled.append(jid))
    monkeypatch.setattr(cloud, "health", lambda kind="cpu": {
        "workers": {"idle": 18, "running": 0}, "jobs": {"inQueue": 181, "inProgress": 0}})
    cloud._health_memo.clear()
    done, failed = cloud.wait(["stuck-job"], poll=0, timeout=5, stuck_s=0)
    assert done == {}
    assert failed == {"stuck-job": "idle workers ignored the queue"}
    assert cancelled == ["stuck-job"]


def test_missing_execution_time_still_counts_as_a_stall(monkeypatch):
    """RunPod GET omits executionTime while encoding. Resetting the stall clock every poll
    is why WBT 73 sat IN_PROGRESS for hours with no mp4."""
    cancelled = []
    monkeypatch.setattr(cloud, "status", lambda jid, kind="cpu": {"status": "IN_PROGRESS"})
    monkeypatch.setattr(cloud, "cancel", lambda jid, kind="cpu": cancelled.append(jid))
    monkeypatch.setattr(cloud, "health", lambda kind="cpu": {"workers": {"idle": 0}, "jobs": {"inQueue": 0}})
    cloud._health_memo.clear()
    done, failed = cloud.wait(["tail-silent"], poll=0, timeout=5, stuck_s=45, progress_stuck_s=0)
    assert done == {}
    assert failed == {"tail-silent": "on a machine with no finish after 0 s"}
    assert cancelled == ["tail-silent"]


def test_a_hung_lip_piece_is_resent_after_progress_stuck(monkeypatch):
    """Odyssey 90 sat on 7/8 IN_PROGRESS forever. Lip wait must fail that share so it is sent again."""
    cancelled = []
    monkeypatch.setattr(cloud, "status", lambda jid, kind="cpu": {"status": "IN_PROGRESS", "executionTime": 1000})
    monkeypatch.setattr(cloud, "cancel", lambda jid, kind="cpu": cancelled.append(jid))
    monkeypatch.setattr(cloud, "health", lambda kind="cpu": {"workers": {"idle": 0}, "jobs": {"inQueue": 0}})
    cloud._health_memo.clear()
    done, failed = cloud.wait(["lip-hung"], poll=0, timeout=5, stuck_s=45, progress_stuck_s=0)
    assert done == {}
    assert failed == {"lip-hung": "on a machine with no finish after 0 s"}
    assert cancelled == ["lip-hung"]


def test_wait_closes_when_chain_ok_and_masters_are_on_r2(monkeypatch):
    """Worker PUT the three masters then sat IN_PROGRESS packing the work tar. Cancel and close."""
    cancelled = []
    st = {"status": "IN_PROGRESS", "output": {"log": "FINAL CHECK PASSED\nCHAIN OK\nscratch dropped\n"}}
    monkeypatch.setattr(cloud, "status", lambda jid, kind="cpu": st)
    monkeypatch.setattr(cloud, "cancel", lambda jid, kind="cpu": cancelled.append(jid))
    monkeypatch.setattr(cloud, "health", lambda kind="cpu": {
        "workers": {"idle": 0, "running": 4}, "jobs": {"inProgress": 4, "inQueue": 0}})
    cloud._health_memo.clear()
    done, failed = cloud.wait(["tail"], poll=0, timeout=5, finished=lambda s: "CHAIN OK" in cloud._status_log(s))
    assert failed == {}
    assert set(done) == {"tail"}
    assert cancelled == ["tail"]


def test_a_job_on_a_machine_is_not_killed_at_the_wait_cap(monkeypatch):
    """EP104 died at 7200 s while the CPU was still encoding. Once assigned, wait until it finishes."""
    calls = {"n": 0}

    def status(jid, kind="cpu"):
        calls["n"] += 1
        if calls["n"] < 4:
            return {"status": "IN_PROGRESS"}
        return {"status": "COMPLETED", "output": {}}

    monkeypatch.setattr(cloud, "status", status)
    monkeypatch.setattr(cloud, "health", lambda kind="cpu": {"workers": {"idle": 0}, "jobs": {"inQueue": 0}})
    cloud._health_memo.clear()
    done, failed = cloud.wait(["tail"], poll=0, timeout=0.01)
    assert failed == {}
    assert set(done) == {"tail"}
    assert calls["n"] >= 4


def test_a_404_ticket_is_gone(monkeypatch):
    def boom(jid, kind="cpu"):
        raise urllib.error.HTTPError("https://api.runpod.ai/v2/x/status/ghost", 404, "Not Found", None, None)

    monkeypatch.setattr(cloud, "status", boom)
    monkeypatch.setattr(cloud, "health", lambda kind="cpu": {
        "workers": {"idle": 8, "running": 1}, "jobs": {"inProgress": 1, "inQueue": 0}})
    cloud._health_memo.clear()
    done, failed = cloud.wait(["ghost"], poll=0, timeout=1, stuck_s=45)
    assert done == {}
    assert failed == {"ghost": "the machine job is gone"}


def test_in_progress_fails_when_the_farm_is_empty(monkeypatch):
    """Ghost 'on a machine': RunPod reports IN_PROGRESS but the farm has 0 workers."""
    cancelled = []
    monkeypatch.setattr(cloud, "status", lambda jid, kind="cpu": {"status": "IN_PROGRESS"})
    monkeypatch.setattr(cloud, "cancel", lambda jid, kind="cpu": cancelled.append(jid))
    monkeypatch.setattr(cloud, "health", lambda kind="cpu": {
        "workers": {"idle": 6, "running": 0, "throttled": 12}, "jobs": {"inProgress": 0, "inQueue": 0}})
    cloud._health_memo.clear()
    monkeypatch.setenv("DUBSTUDIO_EMPTY_FARM_SECONDS", "0")
    done, failed = cloud.wait(["ghost"], poll=0, timeout=5, stuck_s=45)
    assert done == {}
    assert failed == {"ghost": "the rented worker is gone (farm empty)"}
    assert cancelled == ["ghost"]


def test_unknown_tickets_fail_when_the_farm_is_empty(monkeypatch):
    """Odyssey DE 13 log: ticket 404, wait never saw IN_PROGRESS, sat until 7200 s."""
    cancelled = []
    monkeypatch.setattr(cloud, "status", lambda jid, kind="cpu": {"status": "IN_QUEUE"})
    monkeypatch.setattr(cloud, "cancel", lambda jid, kind="cpu": cancelled.append(jid))
    monkeypatch.setattr(cloud, "health", lambda kind="cpu": {
        "workers": {"idle": 10, "running": 0, "throttled": 8}, "jobs": {"inProgress": 0, "inQueue": 0}})
    cloud._health_memo.clear()
    monkeypatch.setenv("DUBSTUDIO_EMPTY_FARM_SECONDS", "0")
    done, failed = cloud.wait(["ghost"], poll=0, timeout=5, stuck_s=45)
    assert done == {}
    assert failed == {"ghost": "the rented worker is gone (farm empty)"}
    assert cancelled == ["ghost"]


def test_queued_tickets_wait_when_there_is_no_idle_capacity(monkeypatch):
    """Idle=0: tickets are waiting for a box, not ignored. Do not cancel."""
    cancelled = []
    monkeypatch.setattr(cloud, "status", lambda jid, kind="cpu": {"status": "IN_QUEUE"})
    monkeypatch.setattr(cloud, "cancel", lambda jid, kind="cpu": cancelled.append(jid))
    monkeypatch.setattr(cloud, "health", lambda kind="cpu": {
        "workers": {"idle": 0, "running": 7}, "jobs": {"inQueue": 38, "inProgress": 7}})
    cloud._health_memo.clear()
    done, failed = cloud.wait(["lip-piece"], poll=0, timeout=1, stuck_s=0)
    assert cancelled == []
    assert failed.get("lip-piece", "").startswith("still running after")
    assert done == {}


def test_queued_ticket_is_resent_when_idle_boxes_ignore_it(monkeypatch):
    """KOTU 16: IN_QUEUE while other jobs ran and idle boxes sat unused."""
    cancelled = []
    monkeypatch.setattr(cloud, "status", lambda jid, kind="cpu": {"status": "IN_QUEUE"})
    monkeypatch.setattr(cloud, "cancel", lambda jid, kind="cpu": cancelled.append(jid))
    monkeypatch.setattr(cloud, "health", lambda kind="cpu": {
        "workers": {"idle": 17, "running": 7}, "jobs": {"inQueue": 38, "inProgress": 7}})
    cloud._health_memo.clear()
    done, failed = cloud.wait(["render-tail"], poll=0, timeout=5, stuck_s=0)
    assert cancelled == ["render-tail"]
    assert failed == {"render-tail": "idle workers ignored the queue"}
    assert done == {}


def test_idle_ignoring_queue_needs_idle_and_backlog():
    assert cloud.idle_ignoring_queue(snap={"workers": {"idle": 18, "running": 0}, "jobs": {"inQueue": 181}})
    assert cloud.idle_ignoring_queue(snap={"workers": {"idle": 18, "running": 8}, "jobs": {"inQueue": 75}})
    assert not cloud.idle_ignoring_queue(snap={"workers": {"idle": 0}, "jobs": {"inQueue": 181}})
    assert cloud.idle_ignoring_queue(snap={"workers": {"idle": 18}, "jobs": {"inQueue": 0}})


def test_in_queue_ticket_is_resent_when_health_shows_no_backlog(monkeypatch):
    """TBK match: GET /status IN_QUEUE, /health idle=14 inQueue=0, idle boxes never picked it up."""
    cancelled = []
    monkeypatch.setattr(cloud, "status", lambda jid, kind="cpu": {"status": "IN_QUEUE"})
    monkeypatch.setattr(cloud, "cancel", lambda jid, kind="cpu": cancelled.append(jid))
    monkeypatch.setattr(cloud, "health", lambda kind="cpu": {
        "workers": {"idle": 14, "running": 24}, "jobs": {"inQueue": 0, "inProgress": 24}})
    cloud._health_memo.clear()
    done, failed = cloud.wait(["match-job"], poll=0, timeout=5, stuck_s=0)
    assert cancelled == ["match-job"]
    assert failed == {"match-job": "idle workers ignored the queue"}
    assert done == {}


def test_fresh_in_queue_ticket_stays_while_workers_are_idle(monkeypatch):
    """BOD 14/15: /health idle=40 inQueue=0 right after /run. Do not cancel that ticket."""
    import time
    watch = {"ids": ["cpu-1"]}
    snap = {"waiting": 1, "on_machine": 0, "pending": ["cpu-1"]}
    monkeypatch.setattr(cloud, "idle_ignoring_queue", lambda kind="cpu", snap=None: True)
    monkeypatch.setattr(cloud, "open_idle_count", lambda kind="cpu": 40)
    monkeypatch.setattr(cloud.envfile, "number", lambda k, d=0: 45 if k == "DUBSTUDIO_QUEUE_STUCK_SECONDS" else d)
    assert cloud.stall_watch_if_queued(watch, snap, started=time.time() - 600, kind="cpu") is None
    assert watch.get("queued_since")


def test_tick_watch_resends_a_queued_ticket_after_stuck_clock(monkeypatch):
    watch = {"ids": ["match-job"], "queued_since": 1.0}
    snap = {"waiting": 1, "on_machine": 0, "pending": ["match-job"]}
    monkeypatch.setattr(cloud, "idle_ignoring_queue", lambda kind="cpu", snap=None: True)
    monkeypatch.setattr(cloud.envfile, "number", lambda k, d=0: 45 if k == "DUBSTUDIO_QUEUE_STUCK_SECONDS" else d)
    assert cloud.stall_watch_if_queued(watch, snap, started=0, kind="cpu") == "idle workers ignored the queue"


def test_stall_watch_does_not_use_pack_start_as_queue_time(monkeypatch):
    """One-CPU packing sets job.started minutes before the RunPod ticket exists."""
    import time
    watch = {"ids": ["cpu-1"]}
    snap = {"waiting": 1, "on_machine": 0, "pending": ["cpu-1"]}
    monkeypatch.setattr(cloud, "idle_ignoring_queue", lambda kind="cpu", snap=None: True)
    monkeypatch.setattr(cloud, "open_idle_count", lambda kind="cpu": 0)
    monkeypatch.setattr(cloud.envfile, "number", lambda k, d=0: 45 if k == "DUBSTUDIO_QUEUE_STUCK_SECONDS" else d)
    assert cloud.stall_watch_if_queued(watch, snap, started=time.time() - 600, kind="cpu") is None
    assert watch.get("queued_since")
    watch["queued_since"] = time.time() - 60
    assert cloud.stall_watch_if_queued(watch, snap, started=time.time() - 600, kind="cpu") == (
        "idle workers ignored the queue")


def test_execution_time_growth_is_progress(monkeypatch):
    """A long render whose executionTime keeps rising is not stalled."""
    cancelled, n = [], {"i": 0}

    def status(jid, kind="cpu"):
        n["i"] += 1
        if n["i"] >= 5:
            return {"status": "COMPLETED", "output": {}}
        return {"status": "IN_PROGRESS", "executionTime": n["i"] * 1000}

    monkeypatch.setattr(cloud, "status", status)
    monkeypatch.setattr(cloud, "cancel", lambda jid, kind="cpu": cancelled.append(jid))
    monkeypatch.setattr(cloud, "health", lambda kind="cpu": {"workers": {"idle": 0}, "jobs": {"inQueue": 0}})
    cloud._health_memo.clear()
    done, failed = cloud.wait(["tail"], poll=0, timeout=5, progress_stuck_s=0)
    assert cancelled == []
    assert failed == {}
    assert set(done) == {"tail"}


def test_chain_finished_without_videos():
    assert cloud.chain_finished_without_videos("render_tail", {}) is None
    assert cloud.chain_finished_without_videos("render_tail", {"sent": {}}) is None
    assert cloud.chain_finished_without_videos("render_tail", {"sent": {"out": {"bytes": 12}}}) is None
    assert cloud.chain_finished_without_videos("render_tail", {"sent": {"loose": {"out": {"a.mp4": 1}}}}) is None
    assert cloud.chain_finished_without_videos("render_tail", {"sent": {"ignored": True}}) == "completed with no output videos"
    assert cloud.chain_finished_without_videos("facemap", {}) is None


def test_timeout_and_empty_output_are_transient():
    assert cloud._transient_cloud_error("cloud watch: executionTimeout exceeded")
    assert cloud._transient_cloud_error("completed with no output videos")
    assert cloud._transient_cloud_error("on a machine with no finish after 10800 s")
    assert cloud._transient_cloud_error("on a machine with no finish after 2400 s")


def test_factory_queue_full_when_backlog_beats_idle(monkeypatch):
    monkeypatch.setattr(cloud, "health", lambda kind="cpu": {
        "workers": {"idle": 18}, "jobs": {"inQueue": 181}})
    cloud._health_memo.clear()
    assert cloud.factory_queue_full()
    monkeypatch.setattr(cloud, "health", lambda kind="cpu": {
        "workers": {"idle": 10}, "jobs": {"inQueue": 4}})
    cloud._health_memo.clear()
    assert not cloud.factory_queue_full()


def test_factory_queue_full_allows_whisper_when_lip_queue_and_pool_can_scale(monkeypatch):
    settings = {"RUNPOD_API_KEY": "k", "RUNPOD_CPU_ENDPOINT": "cpu", "RUNPOD_CPU_RENDER_ENDPOINT": "rnd"}
    monkeypatch.setattr(cloud.envfile, "get", lambda k, d=None: settings.get(k, d))
    monkeypatch.setattr(cloud.envfile, "number", lambda k, d=0: {
        "CLOUD_PIECES": 8, "DUBSTUDIO_CPU_WORKERS": 40, "DUBSTUDIO_RENDER_MAX": 12,
    }.get(k, d))
    monkeypatch.setattr(cloud, "health", lambda kind="cpu": {
        "workers": {"idle": 0, "running": 12}, "jobs": {"inQueue": 20}})
    cloud._health_memo.clear()
    assert cloud.factory_queue_full("cpu") is False
    monkeypatch.setattr(cloud, "health", lambda kind="cpu": {
        "workers": {"idle": 0, "running": 40}, "jobs": {"inQueue": 20}})
    cloud._health_memo.clear()
    assert cloud.factory_queue_full("cpu") is True


def test_a_cancel_stops_the_step_and_clears_its_folders(tmp_path):
    """The rented machine cannot be picked by name. When the job is cancelled it must stop
    its own step, including children, and clear the folders before the machine is reused."""
    import importlib.util
    import os
    import signal
    import sys
    import threading
    import types

    runpod = sys.modules.get("runpod") or types.ModuleType("runpod")
    runpod.serverless = types.SimpleNamespace(start=lambda *a, **k: None)
    sys.modules["runpod"] = runpod
    path = Path(__file__).resolve().parents[2] / "worker" / "handler.py"
    spec = importlib.util.spec_from_file_location("worker_handler_under_test", path)
    handler = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(handler)
    work, out, files = tmp_path / "work", tmp_path / "out", tmp_path / "files"
    handler.WORK, handler.OUT, handler.FILES = str(work), str(out), str(files)
    for folder in (work, out, files):
        folder.mkdir()
        (folder / "left-by-the-old-job.mp4").write_bytes(b"old")

    def poke():
        import time
        time.sleep(0.4)
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=poke, daemon=True).start()
    try:
        handler.run_logged([sys.executable, "-c", "import time; time.sleep(30)"])
        raise AssertionError("the cancelled step kept running")
    except SystemExit as ex:
        assert ex.code == 128 + signal.SIGTERM
    for folder in (work, out, files):
        assert folder.is_dir()
        assert list(folder.iterdir()) == []
