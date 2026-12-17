from dubstudio.episode_cpu import finished_names


def test_one_cpu_chain_uses_live_steps_and_waits_for_decisions_and_facemap(monkeypatch, tmp_path):
    """Decisions and face map are the live steps, not scripts invented for the CPU.

    Decisions stays the website gate (decisions.py writes spec.py). Face map stays the GPU
    job. The CPU waits on those files and then continues in the same job. dubstitch/lipgpu
    commands are the episode's own plan, which run_chain ships as today's files.
    """
    from dubstudio import episode_cpu, storage

    monkeypatch.setattr(storage, "work_key", lambda show, ep, rel: f"k/{rel}")
    monkeypatch.setattr(storage, "presign", lambda *a, **k: "https://example/signed")
    monkeypatch.setattr(episode_cpu.cloud, "stage_scene", lambda work: work / "slowfix_edit.py")

    class DB:
        def q(self, sql, args):
            return rows

    class Runner:
        db = DB()

        def episode_context(self, eid):
            return ({"code": "X"}, {"id": eid, "number": 1, "work_dir": str(tmp_path), "output_dir": str(tmp_path)},
                    {"src_video": "/src.mp4", "dub_audio": "/dub.mp3"})

        def _expand(self, cmd):
            return list(cmd)

        def _proxy_visit_cmds(self, *a, **k):
            raise AssertionError("proxy not in this plan")

        def _sharpness_visit_cmd(self, *a, **k):
            raise AssertionError("sharpness not in this plan")

    rows = [
        {"id": 1, "episode_id": 9, "run": 1, "step": "ingest", "status": "done", "params": {}},
        {"id": 2, "episode_id": 9, "run": 1, "step": "mksrt_dub", "status": "waiting",
         "params": {"cmd": ["{py}", "{scripts}/mksrt.py", "--media", "/dub.mp3"]}},
        {"id": 3, "episode_id": 9, "run": 1, "step": "decisions", "status": "waiting", "params": {}},
        {"id": 4, "episode_id": 9, "run": 1, "step": "sheet", "status": "waiting",
         "params": {"cmd": ["{py}", "{scripts}/dubstitch.py", "sheet", "--work", "{WORK}"]}},
        {"id": 5, "episode_id": 9, "run": 1, "step": "lip_gpu", "status": "waiting", "params": {}},
        {"id": 6, "episode_id": 9, "run": 1, "step": "facemap", "status": "waiting", "params": {}},
        {"id": 7, "episode_id": 9, "run": 1, "step": "review", "status": "waiting", "params": {}},
    ]
    head = rows[1]
    named, covered, order = episode_cpu.commands(Runner(), head)
    assert [n for n, _ in named] == [
        "mksrt_dub", "wait_decisions", "sheet", "lip_gpu", "wait_facemap", "wait_review"]
    assert covered == ["mksrt_dub", "sheet", "lip_gpu"]
    assert "decisions" not in covered and "facemap" not in covered
    sheet = dict(named)["sheet"]
    assert any(str(c).endswith("dubstitch.py") for c in sheet)
    lip = dict(named)["lip_gpu"]
    assert any(str(c).endswith("lipgpu.py") for c in lip)
    wait_d = dict(named)["wait_decisions"]
    assert "WAITING spec.py" in wait_d[2]
    assert wait_d[-2] == "{WORK}/decisions.json"
    assert order.index("wait_facemap") > order.index("lip_gpu")
    handoff = dict(named)["wait_facemap"]
    assert "HANDOFF uploaded" in handoff[2]
    assert handoff[-1] == "{WORK}"
    review = dict(named)["wait_review"]
    assert "EDITLIST uploaded" in review[2]
    assert "manifest_groups.json" in review


def test_one_cpu_packs_box_translate_before_wait_review(monkeypatch, tmp_path):
    """BOD-style box subs: translate only needs analyze. One-CPU used to wait for review_ok
    first, then never packed translate, so AUTO_GATES never pressed Render."""
    from dubstudio import episode_cpu, storage

    monkeypatch.setattr(storage, "work_key", lambda show, ep, rel: f"k/{rel}")
    monkeypatch.setattr(storage, "presign", lambda *a, **k: "https://example/signed")
    monkeypatch.setattr(episode_cpu.cloud, "stage_scene", lambda work: work / "slowfix_edit.py")

    class DB:
        def q(self, sql, args):
            return rows

    class Runner:
        db = DB()

        def episode_context(self, eid):
            return ({"code": "BODDEUS"}, {"id": eid, "number": 1, "work_dir": str(tmp_path),
                                          "output_dir": str(tmp_path)},
                    {"src_video": "/src.mp4", "dub_audio": "/dub.mp3"})

        def _expand(self, cmd):
            return list(cmd)

        def _translate_needs_dynsrt(self, j):
            return "dynsrt" in (j.get("needs") or [])

        def _translate_visit_cmd(self, j, cmd):
            return ("translate", ["{py}", "translate_visit.py"] + list(cmd))

        def _tail_commands(self, *a, **k):
            return [], []

        def _tail_closing(self, *a, **k):
            return [], []

    rows = [
        {"id": 1, "episode_id": 9, "run": 1, "step": "analyze", "status": "done",
         "params": {}, "needs": []},
        {"id": 2, "episode_id": 9, "run": 1, "step": "fast_trim", "status": "done",
         "params": {}, "needs": []},
        {"id": 3, "episode_id": 9, "run": 1, "step": "review", "status": "waiting",
         "params": {}, "needs": ["fast_trim", "translate"]},
        {"id": 4, "episode_id": 9, "run": 1, "step": "translate", "status": "waiting",
         "params": {"cmd": ["{py}", "{scripts}/dubstitch.py", "translate", "--work", "{WORK}"],
                    "fn": "translate", "ctx": {"W": str(tmp_path)}},
         "needs": ["analyze"]},
        {"id": 5, "episode_id": 9, "run": 1, "step": "render", "status": "waiting",
         "params": {"cmd": ["{py}", "{scripts}/dubstitch.py", "render"]}, "needs": ["review"]},
    ]
    head = rows[2]
    named, covered, order = episode_cpu.commands(Runner(), head)
    names = [n for n, _ in named]
    assert names.index("translate") < names.index("wait_review")
    assert "translate" in covered
    assert names.count("translate") == 1
    tr = dict(named)["translate"]
    assert tr[1].endswith("translate_visit.py") or "translate_visit.py" in tr


def test_one_cpu_packs_render_before_qc_when_head_is_whisper(monkeypatch, tmp_path):
    """One-CPU used the Whisper job as the tail head, so CHAIN never started and QC
    ran with no masters (BOD 2/7/20/30/34: black/fps missing, exit 1)."""
    from dubstudio import episode_cpu, storage

    monkeypatch.setattr(storage, "work_key", lambda show, ep, rel: f"k/{rel}")
    monkeypatch.setattr(storage, "presign", lambda *a, **k: "https://example/signed")
    monkeypatch.setattr(episode_cpu.cloud, "stage_scene", lambda work: work / "slowfix_edit.py")
    seen = []

    class DB:
        def q(self, sql, args):
            return rows

    class Runner:
        db = DB()

        def episode_context(self, eid):
            return ({"code": "BODDEUS"}, {"id": eid, "number": 2, "work_dir": str(tmp_path),
                                          "output_dir": str(tmp_path)},
                    {"src_video": "/src.mp4", "dub_audio": "/dub.mp3"})

        def _expand(self, cmd):
            return list(cmd)

        def _translate_needs_dynsrt(self, j):
            return False

        def _tail_commands(self, j, by, work):
            seen.append(j["step"])
            if j["step"] != "render":
                return [], []
            return ([("render", ["render"]), ("subs_dub", ["subs"])], [])

        def _tail_closing(self, *a, **k):
            return ([("qc", ["qc"])], [])

    rows = [
        {"id": 1, "episode_id": 9, "run": 1, "step": "ingest", "status": "done", "params": {}},
        {"id": 2, "episode_id": 9, "run": 1, "step": "mksrt_dub", "status": "waiting",
         "params": {"cmd": ["{py}", "{scripts}/mksrt.py"]}},
        {"id": 3, "episode_id": 9, "run": 1, "step": "review", "status": "waiting", "params": {}},
        {"id": 4, "episode_id": 9, "run": 1, "step": "render", "status": "waiting",
         "params": {"cmd": ["{py}", "{scripts}/dubstitch.py", "render"]}},
        {"id": 5, "episode_id": 9, "run": 1, "step": "qc", "status": "waiting",
         "params": {"cmd": ["{py}", "qc_final.py"]}},
    ]
    named, covered, order = episode_cpu.commands(Runner(), rows[1])
    names = [n for n, _ in named]
    assert seen == ["render"]
    assert names.index("render") < names.index("qc")
    assert "render" in covered and "qc" in covered
    assert "wait_review" in names


def test_one_cpu_skips_failed_whisper_when_packing_from_render(monkeypatch, tmp_path):
    """QC-retry leaves mksrt_dub failed. Packing that failed Whisper job first made
    covered[0] != render, so the kick never sent the episode."""
    from dubstudio import episode_cpu, storage

    monkeypatch.setattr(storage, "work_key", lambda show, ep, rel: f"k/{rel}")
    monkeypatch.setattr(storage, "presign", lambda *a, **k: "https://example/signed")
    monkeypatch.setattr(episode_cpu.cloud, "stage_scene", lambda work: work / "slowfix_edit.py")

    class DB:
        def q(self, sql, args):
            return rows

    class Runner:
        db = DB()

        def episode_context(self, eid):
            return ({"code": "BODDEUS"}, {"id": eid, "number": 2, "work_dir": str(tmp_path),
                                          "output_dir": str(tmp_path)},
                    {"src_video": "/src.mp4", "dub_audio": "/dub.mp3"})

        def _expand(self, cmd):
            return list(cmd)

        def _translate_needs_dynsrt(self, j):
            return False

        def _tail_commands(self, j, by, work):
            assert j["step"] == "render"
            return ([("before_render", ["before"]), ("render", ["render"])], [])

        def _tail_closing(self, *a, **k):
            return ([("qc", ["qc"])], [])

    rows = [
        {"id": 1, "episode_id": 9, "run": 1, "step": "ingest", "status": "done", "params": {}},
        {"id": 2, "episode_id": 9, "run": 1, "step": "mksrt_dub", "status": "failed",
         "params": {"cmd": ["{py}", "{scripts}/mksrt.py"]}},
        {"id": 3, "episode_id": 9, "run": 1, "step": "render", "status": "waiting",
         "params": {"cmd": ["{py}", "{scripts}/dubstitch.py", "render"]}},
        {"id": 4, "episode_id": 9, "run": 1, "step": "qc", "status": "waiting",
         "params": {"cmd": ["{py}", "qc_final.py"]}},
    ]
    named, covered, order = episode_cpu.commands(Runner(), rows[2])
    names = [n for n, _ in named]
    assert "mksrt_dub" not in names
    assert names[0] == "before_render"
    assert "render" in covered and "qc" in covered
    assert covered[0] != "render"


def test_lipgpu_ships_this_repo_file(tmp_path):
    from dubstudio import cloud
    cmd = cloud.point_lipgpu_at_staged(["{py}", "/opt/dubstudio/scripts/lipgpu.py", "--video", "/v"], tmp_path)
    assert str(cmd[1]).endswith("/_pipe/lipgpu.py")
    assert (tmp_path / "_pipe" / "lipgpu.py").is_file()


def test_finished_names_are_the_steps_before_the_status_line():
    order = ["mksrt_dub", "mksrt_src", "wait_story_beat", "analyze", "wait_facemap", "scene_edit"]
    covered = ["mksrt_dub", "mksrt_src", "analyze", "scene_edit"]
    assert finished_names(order, covered, "STEP wait_story_beat") == ["mksrt_dub", "mksrt_src"]
    assert finished_names(order, covered, "STEP analyze") == ["mksrt_dub", "mksrt_src"]
    assert finished_names(order, covered, "STEP wait_facemap") == ["mksrt_dub", "mksrt_src", "analyze"]
    assert finished_names(order, covered, "FAIL analyze") == ["mksrt_dub", "mksrt_src"]
    assert finished_names(order, covered, "") == []


def test_cover_cpu_decisions_puts_spec_for_the_waiting_sheet(tmp_path, monkeypatch):
    """BOD DE-US 1: the CPU waited for spec.py, the website never wrote it, sheet failed on leftover Case A rows."""
    import json
    from pathlib import Path
    from dubstudio.runner import Runner
    from dubstudio.pipeline import decisions as dec
    w = tmp_path / "ep1"
    w.mkdir()
    dub = [{"text": f"D{i} word extra"} for i in range(3)]
    src = [{"text": f"S{i} word extra"} for i in range(3)]
    auto = {"0": {"src": 0, "kind": "DP match"}, "1": {"src": 1, "kind": "Case A reuse"}}
    (w / "prep.json").write_text(json.dumps({"dub": dub, "src": src, "auto": auto}))
    (w / "decisions.json").write_text(json.dumps(
        {"groups": [], "assign": {}, "confirm": {}, "repeat": {}, "gap": {}, "unused_notes": {}}))
    put = []
    monkeypatch.setattr("dubstudio.storage.fetch_work_files", lambda *a, **k: None)
    monkeypatch.setattr("dubstudio.storage.work_key", lambda show, ep, rel: f"k/{rel}")
    monkeypatch.setattr("dubstudio.storage.put_file", lambda path, key: put.append(key))
    r = Runner.__new__(Runner)
    r._write_spec = lambda work: dec.refresh_spec(work) or (Path(work) / "spec.py")
    r._auto_ai = lambda j, work: None
    job = {"id": 1, "episode_id": 5183, "log_path": str(w / "log.txt"), "attempt": 0}
    r._cover_cpu_decisions(job, {"code": "BODDEUS"}, {"id": 5183, "work_dir": str(w)})
    assert (w / "spec.py").is_file()
    assert dec.missing(w) == []
    assert "k/spec.py" in put
    assert "k/decisions.json" in put
    assert "k/prep.json" in put


def test_cover_cpu_decisions_runs_claude_before_gap_cover(tmp_path, monkeypatch):
    """One-CPU wait_decisions used to GAP leftovers without Claude. Local AUTO_GATES runs _auto_ai first."""
    import json
    from pathlib import Path
    from dubstudio.runner import Runner
    from dubstudio.pipeline import decisions as dec
    w = tmp_path / "ep1"
    w.mkdir()
    dub = [{"text": f"D{i} word extra"} for i in range(3)]
    src = [{"text": f"S{i} word extra"} for i in range(3)]
    auto = {"0": {"src": 0, "kind": "DP match"}, "1": {"src": 1, "kind": "Case A reuse"}}
    (w / "prep.json").write_text(json.dumps({"dub": dub, "src": src, "auto": auto}))
    (w / "decisions.json").write_text(json.dumps(
        {"groups": [], "assign": {}, "confirm": {}, "repeat": {}, "gap": {}, "unused_notes": {}}))
    called = []
    monkeypatch.setattr("dubstudio.storage.fetch_work_files", lambda *a, **k: None)
    monkeypatch.setattr("dubstudio.storage.work_key", lambda show, ep, rel: f"k/{rel}")
    monkeypatch.setattr("dubstudio.storage.put_file", lambda path, key: None)
    r = Runner.__new__(Runner)
    r._write_spec = lambda work: dec.refresh_spec(work) or (Path(work) / "spec.py")

    def fake_ai(j, work):
        called.append("auto_ai")
        dec.cover_flagged(work)

    r._auto_ai = fake_ai
    job = {"id": 1, "episode_id": 5183, "log_path": str(w / "log.txt"), "attempt": 0}
    r._cover_cpu_decisions(job, {"code": "BODDEUS"}, {"id": 5183, "work_dir": str(w)})
    assert called == ["auto_ai"]
    assert dec.missing(w) == []


def test_check_retry_rebuilds_mapping_when_it_is_not_in_r2(monkeypatch, tmp_path):
    """BOD ep4: masters in R2, check failed 'mapping sheet: None'. Do not Process again."""
    from dubstudio import episode_cpu, storage, envfile

    monkeypatch.setattr(envfile, "skip_en_subs", lambda: True)
    monkeypatch.setattr(storage, "head", lambda *a, **k: None)
    monkeypatch.setattr(storage, "out_key", lambda show, ep, name: f"out/{name}")

    class DB:
        def q(self, sql, args):
            return rows

    class Runner:
        db = DB()

        def episode_context(self, eid):
            return ({"code": "BODDEUS", "profile": {
                        "labels": "DE,US", "dub_label": "DE",
                        "file_prefix": "{SHOW}_EP{N}_{D}",
                        "mapping_name": "{show}_ep{N}_{d}_{s}_mapping.xlsx"}},
                    {"id": eid, "number": 4, "work_dir": str(tmp_path), "output_dir": str(tmp_path)},
                    {"src_video": "/src.mp4"})

        def _expand(self, cmd):
            return list(cmd)

        def _cmd_without_en_subs(self, step, cmd):
            return list(cmd) + ["--expect-subs", "1"]

    rows = [
        {"id": 1, "episode_id": 5186, "run": 1, "step": "sheet", "status": "done",
         "params": {"cmd": ["{py}", "{scripts}/dubstitch.py", "sheet", "--work", "{WORK}"]}},
        {"id": 2, "episode_id": 5186, "run": 1, "step": "translate", "status": "done",
         "params": {"cmd": ["{py}", "{scripts}/dubstitch.py", "translate"]}},
        {"id": 3, "episode_id": 5186, "run": 1, "step": "render", "status": "done", "params": {}},
        {"id": 4, "episode_id": 5186, "run": 1, "step": "check", "status": "waiting",
         "params": {"cmd": ["{py}", "{scripts}/dubstitch.py", "check", "--work", "{WORK}"]}},
    ]
    named, covered, order = episode_cpu.commands(Runner(), rows[3])
    assert [n for n, _ in named] == ["sheet", "check"]
    assert covered == ["sheet", "check"]


def test_check_retry_skips_sheet_when_mapping_is_already_in_r2(monkeypatch, tmp_path):
    from dubstudio import episode_cpu, storage, envfile

    monkeypatch.setattr(envfile, "skip_en_subs", lambda: False)
    monkeypatch.setattr(storage, "head", lambda *a, **k: {"size": 12})
    monkeypatch.setattr(storage, "out_key", lambda show, ep, name: f"out/{name}")

    class DB:
        def q(self, sql, args):
            return rows

    class Runner:
        db = DB()

        def episode_context(self, eid):
            return ({"code": "BODDEUS", "profile": {
                        "labels": "DE,US", "dub_label": "DE",
                        "file_prefix": "{SHOW}_EP{N}_{D}",
                        "mapping_name": "{show}_ep{N}_{d}_{s}_mapping.xlsx"}},
                    {"id": eid, "number": 3, "work_dir": str(tmp_path), "output_dir": str(tmp_path)},
                    {"src_video": "/src.mp4"})

        def _expand(self, cmd):
            return list(cmd)

        def _cmd_without_en_subs(self, step, cmd):
            raise AssertionError("en subs on")

    rows = [
        {"id": 1, "episode_id": 5185, "run": 1, "step": "sheet", "status": "done",
         "params": {"cmd": ["{py}", "{scripts}/dubstitch.py", "sheet"]}},
        {"id": 2, "episode_id": 5185, "run": 1, "step": "check", "status": "waiting",
         "params": {"cmd": ["{py}", "{scripts}/dubstitch.py", "check"]}},
    ]
    named, covered, order = episode_cpu.commands(Runner(), rows[1])
    assert [n for n, _ in named] == ["check"]


def test_stall_override_uses_the_watch_clock():
    from dubstudio import cloud
    watch = {"in_progress_since": 1, "stall_s": 10}
    assert cloud.stall_watch_if_silent(watch, {"on_machine": 1}, started=1) == "on a machine with no finish after 10 s"
    fresh = {"stall_s": 10}
    assert cloud.stall_watch_if_silent(fresh, {"on_machine": 1}, started=10**12) is None
