"""A row the website stops following must not leave its RunPod job running."""
import threading
from pathlib import Path


class _DB:
    def __init__(self, rows):
        self.rows = {r["id"]: dict(r) for r in rows}
        self.updates = []

    def one(self, sql, args=()):
        return dict(self.rows[args[0]]) if args and args[0] in self.rows else None

    def q(self, sql, args=()):
        return [dict(r) for r in self.rows.values()]

    def update(self, table, rid, **kw):
        self.updates.append((rid, kw))
        if rid in self.rows:
            self.rows[rid].update(kw)


def _runner(db):
    from dubstudio.runner import Runner
    r = Runner.__new__(Runner)
    r.db = db
    r.lock = threading.Lock()
    r._job_threads = {}
    r._one_cpu_packing = set()
    return r


def test_release_runpod_cancels_every_stored_id_and_drops_the_watch(monkeypatch):
    from dubstudio import runner as runner_mod
    sent = []
    monkeypatch.setattr(runner_mod.cloud, "cancel", lambda jid, kind="cpu": sent.append((jid, kind)))
    row = {"id": 1, "episode_id": 9, "run": 1, "step": "words_dub", "status": "cancelled",
           "params": {"cmd": ["x"], "cloud_watch": {"ids": ["a", "b"], "kind": "cpu"}}}
    db = _DB([row])
    r = _runner(db)
    assert r._release_runpod(db.rows[1], keep={"b"}) == 1
    assert sent == [("a", "cpu")]
    assert "cloud_watch" not in db.rows[1]["params"]
    assert db.rows[1]["params"]["cmd"] == ["x"]


def test_a_pack_error_fails_that_step_and_does_not_raise(monkeypatch):
    """One episode's missing file used to abort the whole tick, so every other episode sat Waiting."""
    row = {"id": 5, "episode_id": 1793, "run": 2, "step": "mksrt_dub", "status": "running",
           "message": "sending episode_cpu to one rented machine", "params": {}}
    db = _DB([row])
    r = _runner(db)
    sets = []

    def _set(j, **kw):
        sets.append(kw)
        db.rows[j["id"]].update(kw)
    r._set = _set

    def boom(*a, **k):
        raise RuntimeError("tar build failed: disk full")
    r._start_episode_cpu = boom
    r._pack_one_cpu(dict(row), [("mksrt_dub", ["x"])], ["mksrt_dub"], ["mksrt_dub"])
    r._job_threads[5].join(5)
    assert db.rows[5]["status"] == "failed"
    assert db.rows[5]["message"].startswith("could not send to a CPU: tar build failed")
    assert 1793 not in r._one_cpu_packing
    assert r._pack_failed(list(db.rows.values()))
    assert not r._pack_failed([{"status": "failed", "message": "FAIL qc"}])


def test_a_skipped_step_passes_on_what_it_was_waiting_for():
    """Bookends is skipped when the run is made. trans_plan must still wait for verify/render."""
    rows = [
        {"id": 1, "step": "render", "status": "waiting", "needs": ["review"]},
        {"id": 2, "step": "verify", "status": "waiting", "needs": ["render"]},
        {"id": 3, "step": "bookends", "status": "skipped", "needs": ["verify"]},
        {"id": 4, "step": "trans_plan", "status": "waiting", "needs": ["bookends"]},
    ]
    r = _runner(_DB(rows))
    deps = r._deps_through_skipped({"episode_id": 9, "run": 1, "needs": ["bookends"]})
    assert [d["step"] for d in deps] == ["verify"]
    assert r._deps_through_skipped({"episode_id": 9, "run": 1, "needs": []}) == []


def test_render_keeps_the_watch_of_the_cpu_waiting_in_review():
    """Render rewrote every row's params and the waiting CPU was forgotten, so a second CPU started."""
    from dubstudio.runner import Runner
    row = {"params": {"cmd": ["old"], "ctx": {"W": "/w"},
                      "cloud_watch": {"ids": ["f980"], "visit_name": "episode_cpu"}, "facemap_restarts": 1}}
    fresh = {"cmd": ["new"], "fn": None, "label": "x", "duration": 1, "ai": False, "ctx": {"W": "/w2"}}
    out = Runner._keep_runtime_params(row, fresh)
    assert out["cmd"] == ["new"] and out["ctx"] == {"W": "/w2"}
    assert out["cloud_watch"]["ids"] == ["f980"]
    assert out["facemap_restarts"] == 1
    assert Runner._keep_runtime_params({"params": None}, fresh) == fresh


def test_send_makes_the_log_folder_the_disk_cleanup_removed(tmp_path, monkeypatch):
    from dubstudio import runner as runner_mod
    log = tmp_path / "gone" / "logs" / "run1_14_sheet.log"
    row = {"id": 7, "episode_id": 5048, "run": 1, "step": "sheet", "status": "waiting", "log_path": str(log), "params": {}}
    db = _DB([row])
    r = _runner(db)
    r.episode_context = lambda eid: ({"code": "X"}, {"id": eid, "work_dir": str(tmp_path)}, {})
    r._set = lambda j, **k: None
    r._send_visit(dict(row), "episode_cpu", [], [], 0, "x")
    assert log.parent.is_dir()


def test_not_found_rows_are_the_decision_gaps(tmp_path):
    import json
    from dubstudio.pipeline import decisions as dec
    assert dec.not_found_rows(tmp_path) == []
    (tmp_path / "decisions.json").write_text(json.dumps({"gap": {"12": "no footage", "3": "no footage"}}))
    assert dec.not_found_rows(tmp_path) == [3, 12]


def test_one_cpu_payload_sends_out_file_uploads(monkeypatch):
    """English SRT and the review sheets live in /out; the worker must PUT them itself."""
    from dubstudio import cloud
    monkeypatch.setattr(cloud.storage, "presign", lambda key, *a, **k: "https://put/" + key)
    monkeypatch.setattr(cloud.storage, "work_key", lambda show, ep, rel: "w/" + rel)
    monkeypatch.setattr(cloud.storage, "out_key", lambda show, ep, rel: "o/" + rel)
    monkeypatch.setattr(cloud, "_work_srt_names", lambda show, ep: [])
    show = {"code": "BTRDEMOTION", "profile": {"file_prefix": "{SHOW}_EP{N}_{D}", "labels": "DE,US",
                                               "mapping_name": "{show}_ep{N}_{d}_{s}_mapping.xlsx"}}
    _, out = cloud._loose_output_puts(show, {"number": 57})
    for n in ("BTRDEMOTION_EP57_DE_english_google.srt", "btrdemotion_ep57_de_us_mapping.xlsx",
              "btrdemotion_ep57_dynamic_groups_review.xlsx", "btrdemotion_ep57_lipsync_review.xlsx"):
        assert n in out
    compile(cloud.CHAIN_DRIVER, "_cloud_chain.py", "exec")
    assert "OUT PUT" in cloud.CHAIN_DRIVER


def test_heal_names_the_subs_master_even_with_no_local_output_folder(tmp_path):
    import json
    from dubstudio import cloud
    W, O = tmp_path / "w", tmp_path / "gone_out"
    W.mkdir()
    (W / "config.json").write_text(json.dumps({"subs_outputs": {}}))
    show = {"code": "BTRDEMOTION", "profile": {"file_prefix": "{SHOW}_EP{N}_{D}", "labels": "DE,US",
                                               "mapping_name": "{show}_ep{N}_{d}_{s}_mapping.xlsx"}}
    cloud.heal_config_masters(show, {"number": 57}, W, O)
    c = json.loads((W / "config.json").read_text())
    assert c["clean_final"].endswith("BTRDEMOTION_EP57_DE_final_clean.mp4")
    assert any(p.endswith("BTRDEMOTION_EP57_DE_final_de_subs.mp4") for p in c["subs_outputs"])


def test_a_one_cpu_review_wait_is_ready_for_review_not_check_matching():
    from dubstudio.visits import display_status
    wait = [{"step": "mksrt_dub", "status": "needs_input",
             "message": "ready for review: open the editor, check the clips, then press Render"},
            {"step": "render", "status": "waiting", "message": ""}]
    assert display_status("needs_input", wait) == "review"
    matching = [{"step": "decisions", "status": "needs_input", "message": "3 rows to decide"}]
    assert display_status("needs_input", matching) == "needs_input"
    story = [{"step": "story_beat", "status": "needs_input", "message": "Story is not matching this source video"}]
    assert display_status("needs_input", story) == "needs_input"


def test_a_step_is_done_only_when_its_files_are_stored(tmp_path, monkeypatch):
    """BTR DE motion lost the English SRT: translate was marked done though R2 never had the file."""
    from dubstudio import runner as runner_mod
    W, O = tmp_path / "w", tmp_path / "o"
    W.mkdir(); O.mkdir()
    stored = set()
    monkeypatch.setattr(runner_mod.storage, "work_key", lambda show, ep, rel: "w/" + rel)
    monkeypatch.setattr(runner_mod.storage, "out_key", lambda show, ep, rel: "o/" + rel)
    monkeypatch.setattr(runner_mod.storage, "head", lambda key: {"size": 9} if key in stored else None)
    r = _runner(_DB([]))
    sets = []
    r._set = lambda j, **k: sets.append((j["step"], k.get("status"), k.get("message")))
    ep = {"work_dir": str(W), "output_dir": str(O)}
    translate = {"step": "translate", "params": {"cmd": ["x", "translate", "--out", str(O / "B_EP1_DE_english_google.srt")]}}
    groups = {"step": "groups", "params": {"cmd": ["x"]}}

    assert not r._done_if_stored(translate, {}, ep, check_out=True)
    assert sets[-1][1] == "running" and "B_EP1_DE_english_google.srt" in sets[-1][2]
    stored.add("o/B_EP1_DE_english_google.srt")
    assert r._done_if_stored(translate, {}, ep, check_out=True)
    assert sets[-1][1] == "done"

    assert not r._done_if_stored(groups, {}, ep, final=True)
    assert sets[-1][1] == "failed" and "manifest_groups.json" in sets[-1][2]
    (W / "manifest_groups.json").write_text("{}")
    assert r._done_if_stored(groups, {}, ep)
    # Visits from before the /out upload are not held on /out files.
    assert r._step_missing_files({"step": "translate", "params": {"cmd": ["--out", str(O / "x.srt")]}}, {}, ep) == []


def test_failure_summaries_are_the_real_reason():
    from dubstudio.runner import Runner
    s = Runner._error_summary
    assert s("FAIL check\nexit 1\nOK clean\nFINAL CHECK FAILED:\n  missing /out/B_EP57_DE_final_de_subs.mp4\n") \
        == "missing /out/B_EP57_DE_final_de_subs.mp4"
    assert s("FAIL sheet\nexit 1\nTraceback (most recent call last):\n  File x\nFileNotFoundError: [Errno 2] "
             "No such file or directory: '/work/prep.json'") .startswith("FileNotFoundError")
    assert "DUB#0" in s("FAIL sheet\nexit 1\ndecisions incomplete or inconsistent:\n  DUB#0 is unmatched\n")
    assert s("FAIL qc\nexit 1\nQC 3 Story sync: FAIL (12 findings)") == "QC 3 Story sync: FAIL (12 findings)"
    assert Runner._lost_input("No such file or directory: '/work/prep.json'") == "prep.json"
    assert Runner._lost_input("No such file or directory: '/work/input/dub.mp3'") is None
    assert Runner._lost_input("retry needs manifest.json from the previous step and it is not in R2. Do") == "manifest.json"


def test_only_the_step_that_broke_fails_and_the_cpu_is_freed(tmp_path, monkeypatch):
    from dubstudio import runner as runner_mod
    rows = [{"id": 1, "episode_id": 9, "run": 1, "step": "sheet", "status": "running", "started": 1.0,
             "log_path": str(tmp_path / "a.log"), "params": {"cloud_watch": {"ids": ["rp1"]}}},
            {"id": 2, "episode_id": 9, "run": 1, "step": "translate", "status": "running", "log_path": "", "params": {}},
            {"id": 3, "episode_id": 9, "run": 1, "step": "check", "status": "waiting",
             "log_path": str(tmp_path / "c.log"), "params": {}}]
    db = _DB(rows)
    r = _runner(db)
    r.episode_context = lambda eid: ({"code": "B"}, {"id": eid, "work_dir": str(tmp_path), "output_dir": str(tmp_path)}, {})
    r._jobs_by_step = lambda j: {x["step"]: dict(db.rows[x["id"]]) for x in rows}
    r._set = lambda j, **k: db.rows[j["id"]].update(k)
    r._visit = lambda *a, **k: None
    released = []
    r._release_runpod = lambda j, keep=(): released.append(j["id"])
    r._object_mtime = lambda key: 100.0
    files = {"one_cpu_status.txt": "FAIL check",
             "one_cpu_error.txt": "FAIL check\nexit 1\nFINAL CHECK FAILED:\n  missing /out/X_final_de_subs.mp4"}
    monkeypatch.setattr(runner_mod.storage, "work_key", lambda show, ep, rel: rel)
    monkeypatch.setattr(runner_mod.storage, "download", lambda key, dest: Path(dest).write_text(files[key]))
    watch = {"ids": ["rp1"], "order": ["sheet", "translate", "check"], "covered": ["sheet", "translate", "check"]}
    r._fail_one_cpu_step(dict(rows[0]), watch, "RuntimeError: episode_cpu failed")
    assert db.rows[3]["status"] == "failed" and "missing /out/X_final_de_subs.mp4" in db.rows[3]["message"]
    assert db.rows[1]["status"] == "done" and db.rows[2]["status"] == "done"
    assert released == [1]
    assert "FINAL CHECK FAILED" in (tmp_path / "c.log").read_text()


def test_a_step_the_machine_killed_is_tried_once_more(monkeypatch, tmp_path):
    """BTR FR 120 / 121: `exit -9` is the rented machine ending the process, not a fault of the episode."""
    from dubstudio import runner as runner_mod
    for error, attempt, again in (("exit -9", 0, True), ("exit -9", 2, False), ("exit 1", 0, False)):
        rows = [{"id": 1, "episode_id": 9, "run": 1, "step": "lip_gpu", "status": "running", "params": {}, "log_path": ""},
                {"id": 2, "episode_id": 9, "run": 1, "step": "lip_mesh", "status": "running", "params": {}, "log_path": "",
                 "attempt": attempt}]
        db = _DB(rows)
        r = _runner(db)
        r.episode_context = lambda eid: ({"code": "B"}, {"id": eid, "number": 1, "work_dir": str(tmp_path), "output_dir": str(tmp_path)}, {})
        r._jobs_by_step = lambda j: {x["step"]: dict(db.rows[x["id"]]) for x in rows}
        r._set = lambda j, **k: db.rows[j["id"]].update(k)
        r._visit = lambda *a, **k: None
        r._release_runpod = lambda j, keep=(): None
        r._object_mtime = lambda key: 100.0
        retried = []
        r.retry = retried.append
        files = {"one_cpu_status.txt": "FAIL lip_mesh", "one_cpu_error.txt": f"FAIL lip_mesh\n{error}\nmesh 180-195 done"}
        monkeypatch.setattr(runner_mod.storage, "work_key", lambda show, ep, rel: rel)
        monkeypatch.setattr(runner_mod.storage, "download", lambda key, dest: Path(dest).write_text(files[key]))
        r._fail_one_cpu_step(dict(rows[0]), {"order": ["lip_gpu", "lip_mesh"], "covered": ["lip_gpu", "lip_mesh"]}, "x")
        assert retried == ([2] if again else []), (error, attempt)


def test_the_chain_driver_still_compiles():
    from dubstudio import cloud
    compile(cloud.CHAIN_DRIVER, "_cloud_chain.py", "exec")
    assert "def fail_visit" in cloud.CHAIN_DRIVER and "error_put" in cloud.CHAIN_DRIVER


def test_a_lost_earlier_file_restarts_the_episode_once():
    row = {"id": 5, "episode_id": 1793, "run": 2, "step": "words_src", "status": "waiting", "params": {}}
    db = _DB([row])
    r = _runner(db)
    r._set = lambda j, **k: db.rows[j["id"]].update(k)
    r._release_runpod = lambda j, keep=(): 0
    notes = {}
    db.one = lambda sql, args=(): {"note": notes.get("note")} if "episodes" in sql else dict(db.rows.get(args[0], {}) or {})
    orig = db.update
    def upd(table, rid, **kw):
        if table == "episodes":
            notes.update(kw)
        return orig(table, rid, **kw)
    db.update = upd
    assert r._restart_from_scratch(1793, "prep.json was not in storage")
    assert notes["status"] == "queued" and notes["resume"] is None and notes["note"].startswith(r.SCRATCH_NOTE)
    assert db.rows[5]["status"] == "cancelled"
    assert not r._restart_from_scratch(1793, "prep.json was not in storage")


def test_a_restart_replaces_the_old_failure_message():
    rows = [{"id": 7, "episode_id": 5, "run": 1, "step": "sheet", "status": "failed",
             "message": "sheet: FileNotFoundError: /work/prep.json", "params": {}}]
    db = _DB(rows)
    r = _runner(db)
    r._set = lambda j, **k: db.rows[j["id"]].update(k)
    r._release_runpod = lambda j, keep=(): 0
    db.one = lambda sql, args=(): {"note": None}
    db.q = lambda sql, args=(): [dict(x) for x in db.rows.values() if ("'failed'" in sql) == (x["status"] == "failed")]
    r._restart_from_scratch(5, "prep.json was not in storage")
    assert db.rows[7]["status"] == "cancelled"
    assert db.rows[7]["message"] == "starting again from scratch: prep.json was not in storage"


def test_cpu_holders_count_review_waits_and_records(monkeypatch):
    """A CPU waiting at review sits on a needs_input row; it still holds one of the 52 CPUs."""
    from dubstudio import runner as runner_mod
    rows = [{"id": 1, "episode_id": 3, "status": "needs_input", "message": "ready for review",
             "params": {"cloud_watch": {"ids": ["rp3"]}}},
            {"id": 2, "episode_id": 4, "status": "running", "message": "sending episode_cpu", "params": {}}]
    r = _runner(_DB(rows))
    r._visit = lambda fn, *a, **k: {1, 2} if fn == "holding_cpu" else None
    monkeypatch.setattr(runner_mod.cloud, "job_on_a_machine", lambda j: bool(((j.get("params") or {}).get("cloud_watch") or {}).get("ids")))
    assert r._cpu_holders() == {1, 2, 3}


def test_decisions_cover_runs_beside_the_poll_once_per_episode():
    import time as _t
    r = _runner(_DB([]))
    started, release = [], threading.Event()
    def slow(j, show, ep):
        started.append(j["episode_id"]); release.wait(5)
    r._cover_cpu_decisions = slow
    t0 = _t.time()
    assert r._cover_cpu_decisions_soon({"episode_id": 1}, {}, {}) is True
    assert r._cover_cpu_decisions_soon({"episode_id": 1}, {}, {}) is False      # already covering
    assert r._cover_cpu_decisions_soon({"episode_id": 2}, {}, {}) is True
    assert _t.time() - t0 < 1                                                   # the poll did not wait
    release.set()
    for _ in range(50):
        if not r._covering:
            break
        _t.sleep(0.05)
    assert sorted(started) == [1, 2] and not r._covering
