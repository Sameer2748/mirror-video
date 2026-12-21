"""Splitting a lip scan across rented machines (dubstudio/cloud.py).

No RunPod is touched: `submit` / `wait` are replaced by a fake endpoint that writes the files a real worker would
PUT, and R2 is a folder in tmp_path. What is checked is the part that was wrong twice on the real run: the pieces
must be **lipgpu's own pieces** with lipgpu's own names, and `ranges.json` -- which the two steps after the scan
read -- must hold the whole list, not one machine's share.
"""
import json, shutil, tarfile
from pathlib import Path

import pytest

from dubstudio import cloud, scan


def cloud_tar(bucket, name, part):
    """The tar this send wrote, or the path the return tar must be written to.

    Each attempt has its own cloud name, so a test cannot hard-code cloud/<step>_work_out.tar.gz."""
    folder = bucket / "cloud"
    folder.mkdir(parents=True, exist_ok=True)
    hits = sorted(folder.glob(f"{name}_{part}_*.tar.gz"))
    if hits:
        return hits[-1]
    send = cloud._send
    assert send, f"no send yet for {name}_{part}"
    return folder / f"{name}_{part}_{send}.tar.gz"


def test_picture_duration_uses_the_shorter_video_stream():
    """Container 615 s with pictures stopping at 390 s must not cut 16 empty lip-scan pieces."""
    assert scan.picture_duration({"duration": 615, "video": {"duration": 390}}) == 390
    assert scan.picture_duration({"duration": 615, "video": {}}) == 615
    assert scan.picture_duration({"duration": 615}) == 615


def test_the_pieces_are_lipgpus_pieces_including_the_last_one():
    """lipgpu steps `while s < L`, so the last piece runs past the end of the video. Clamping it to the duration
    writes `range_615_627.json` -- a name nothing downstream looks for."""
    assert cloud.make_ranges(627.0)[-1] == [615.0, 630.0]
    assert len(cloud.make_ranges(627.0)) == 42
    assert cloud.make_ranges(30.0) == [[0.0, 15.0], [15.0, 30.0]]
    assert cloud.make_ranges(1.0) == [[0.0, 15.0]]            # a very short clip is still one whole piece
    assert cloud.make_ranges(0) == []


class FakeCloud:
    """A fake endpoint. `fail_first` shares die on the first attempt, as a reclaimed machine does.
    `empty_first` pieces write frames:0 once, then a real file — TAB EP20 390-405."""

    def __init__(self, bucket, fail_first=0, empty_first=None, empty_always=None):
        self.bucket = Path(bucket)
        self.fail_first = fail_first
        self.empty_first = {tuple(c) for c in (empty_first or [])}
        self.empty_always = {tuple(c) for c in (empty_always or [])}
        self.emptied = set()
        self.jobs = {}                                        # job id -> (ranges, key)
        self.attempts = []

    def submit(self, job):
        jid = f"job{len(self.jobs)}"
        out = job.get("outputs") or {}
        url = out.get("work") or out.get("result")
        key = url.split("r2/", 1)[1]
        self.jobs[jid] = (job["args"]["ranges"], key)
        return jid

    def wait(self, ids, on_progress=None, **kw):
        self.attempts.append(list(ids))
        done, failed = {}, {}
        for i, jid in enumerate(ids):
            rngs, key = self.jobs[jid]
            if len(self.attempts) == 1 and i < self.fail_first:
                failed[jid] = "executionTimeout exceeded"
                continue
            nets = self.bucket / jid / "lips_nets"
            nets.mkdir(parents=True, exist_ok=True)
            for s, e in rngs:                                 # lipgpu names the file after the range it was given
                cut = (s, e)
                if cut in self.empty_always or (cut in self.empty_first and cut not in self.emptied):
                    payload = {"window": [s, e], "frames": 0, "scores": []}
                    self.emptied.add(cut)
                else:
                    payload = {"window": [s, e], "frames": 375, "scores": [1] * 8}
                (nets / f"range_{s:g}_{e:g}.json").write_text(json.dumps(payload))
            (nets / "ranges.json").write_text(json.dumps(rngs))     # the worker only knows its own share
            out = self.bucket / key
            out.parent.mkdir(parents=True, exist_ok=True)
            with tarfile.open(out, "w:gz") as t:
                t.add(nets, arcname="lips_nets")
            done[jid] = {"executionTime": 1000}
        return done, failed

    def download(self, key, path, **kw):
        Path(path).write_bytes((self.bucket / key).read_bytes())

    def install(self, monkeypatch):
        monkeypatch.setattr(cloud, "submit", self.submit)
        monkeypatch.setattr(cloud, "wait", self.wait)
        monkeypatch.setattr(cloud, "ensure_input_in_cloud", lambda *a, **k: "input/video.mp4")
        monkeypatch.setattr(cloud.storage, "presign", lambda key, *a, **k: f"https://r2/{key}")
        monkeypatch.setattr(cloud.storage, "work_key", lambda show, ep, rel: str(rel))
        monkeypatch.setattr(cloud.storage, "put_file", lambda p, key: (self.bucket / key).parent.mkdir(parents=True, exist_ok=True) or (self.bucket / key).write_bytes(Path(p).read_bytes()))
        monkeypatch.setattr(cloud.storage, "download", self.download)
        return self


@pytest.fixture()
def ep(tmp_path):
    work = tmp_path / "work"; work.mkdir()
    return {"code": "TGS"}, {"id": 1, "number": 34, "work_dir": str(work)}


def test_a_scan_writes_every_piece_and_the_ranges_file(tmp_path, monkeypatch, ep):
    show, episode = ep
    fake = FakeCloud(tmp_path / "bucket").install(monkeypatch)
    res = cloud.lip_scan({}, show, episode, duration_s=627.0, n_pieces=8, log=lambda m: None)

    nets = Path(episode["work_dir"]) / "lips_nets"
    want = cloud.make_ranges(627.0)
    assert res["files"] == 42 and res["retries"] == 0 and res["pieces"] == 8
    assert sorted(p.name for p in nets.glob("range_*.json")) == \
           sorted(f"range_{s:g}_{e:g}.json" for s, e in want)
    # the whole list, not the last machine's share -- `lipmesh --ranges` and `lipmerge` read this file
    assert json.loads((nets / "ranges.json").read_text()) == want
    asked = [r for rngs, _ in fake.jobs.values() for r in rngs]
    assert sorted(asked) == sorted(want) and len(fake.jobs) == 8   # every piece asked for exactly once


def test_a_failed_share_is_sent_again_and_the_finished_ones_are_kept(tmp_path, monkeypatch, ep):
    show, episode = ep
    fake = FakeCloud(tmp_path / "bucket", fail_first=1).install(monkeypatch)
    res = cloud.lip_scan({}, show, episode, duration_s=60.0, n_pieces=4, log=lambda m: None)

    nets = Path(episode["work_dir"]) / "lips_nets"
    assert res["retries"] == 1 and res["files"] == 4
    assert len(fake.attempts) == 2 and len(fake.attempts[0]) == 4 and len(fake.attempts[1]) == 1
    assert sorted(p.name for p in nets.glob("range_*.json")) == \
           ["range_0_15.json", "range_15_30.json", "range_30_45.json", "range_45_60.json"]


def test_an_empty_piece_is_scanned_again_without_redoing_the_rest(tmp_path, monkeypatch, ep):
    """TAB EP20: 47 files came back, but 390-405 had frames:0. Merge then died. Resend only that slice."""
    show, episode = ep
    fake = FakeCloud(tmp_path / "bucket", empty_first=[[15.0, 30.0]]).install(monkeypatch)
    res = cloud.lip_scan({}, show, episode, duration_s=60.0, n_pieces=4, log=lambda m: None)
    nets = Path(episode["work_dir"]) / "lips_nets"
    assert res["files"] == 4 and res["retries"] == 1
    assert json.loads((nets / "range_15_30.json").read_text())["frames"] == 375
    assert len(fake.attempts) == 2 and fake.attempts[1]  # second visit is the empty-piece retry


def test_only_the_last_overshoot_piece_is_filled_silent(tmp_path, monkeypatch, ep):
    """make_ranges runs the last window past EOF. That one empty file is silent scores, not a crash."""
    show, episode = ep
    FakeCloud(tmp_path / "bucket", empty_always=[[45.0, 60.0]]).install(monkeypatch)
    res = cloud.lip_scan({}, show, episode, duration_s=60.0, n_pieces=4, log=lambda m: None)
    nets = Path(episode["work_dir"]) / "lips_nets"
    d = json.loads((nets / "range_45_60.json").read_text())
    assert res["files"] == 4
    assert d["frames"] == 375 and d["scores"] == [-9.0] * 375
    assert d["method"]["filled"] == "empty-eof"


def test_a_hole_in_the_middle_is_not_scored_as_no_lips(tmp_path, monkeypatch, ep):
    """TAB EP26-30: 16 pieces from 390s onward were empty. Filling them as 'no lips' would skip 4 minutes."""
    show, episode = ep
    FakeCloud(tmp_path / "bucket", empty_always=[[15.0, 30.0]]).install(monkeypatch)
    with pytest.raises(RuntimeError, match="no pictures after 15"):
        cloud.lip_scan({}, show, episode, duration_s=60.0, n_pieces=4, log=lambda m: None)


def test_a_long_empty_tail_is_dropped_not_scored_as_no_lips(tmp_path, monkeypatch, ep):
    """TAB EP51: container 674 s, pictures stop at 585 s. Drop the empty tail; do not fill it as 'no lips'."""
    show, episode = ep
    notes = []
    FakeCloud(tmp_path / "bucket", empty_always=[[15.0, 30.0], [30.0, 45.0], [45.0, 60.0]]).install(monkeypatch)
    res = cloud.lip_scan({}, show, episode, duration_s=60.0, n_pieces=4, log=notes.append)
    nets = Path(episode["work_dir"]) / "lips_nets"
    assert res["files"] == 1
    assert json.loads((nets / "ranges.json").read_text()) == [[0.0, 15.0]]
    assert json.loads((nets / "range_0_15.json").read_text())["frames"] == 375
    assert not (nets / "range_15_30.json").exists()
    assert not (nets / "range_45_60.json").exists()
    assert any("dropping the empty tail" in m for m in notes)


def test_ep51_empty_tail_after_585s_is_dropped(tmp_path, monkeypatch, ep):
    """Same numbers as TAB EP51: 45 pieces across 674 s, pictures gone from 585 s."""
    show, episode = ep
    cuts = cloud.make_ranges(674.0)
    empty = [c for c in cuts if c[0] >= 585.0]
    assert empty[:3] == [[585.0, 600.0], [600.0, 615.0], [615.0, 630.0]] and len(empty) == 6
    FakeCloud(tmp_path / "bucket", empty_always=empty).install(monkeypatch)
    res = cloud.lip_scan({}, show, episode, duration_s=674.0, n_pieces=8, log=lambda m: None)
    kept = [c for c in cuts if c[0] < 585.0]
    nets = Path(episode["work_dir"]) / "lips_nets"
    assert res["files"] == len(kept)
    assert json.loads((nets / "ranges.json").read_text()) == kept
    assert not (nets / "range_585_600.json").exists()


def test_a_share_that_keeps_failing_is_reported_not_hidden(tmp_path, monkeypatch, ep):
    show, episode = ep
    monkeypatch.setattr(cloud, "submit", lambda job: "j")
    monkeypatch.setattr(cloud, "wait", lambda ids, **kw: ({}, {i: "gone" for i in ids}))
    monkeypatch.setattr(cloud, "ensure_input_in_cloud", lambda *a, **k: "key")
    monkeypatch.setattr(cloud.storage, "presign", lambda key, *a, **k: "https://r2/x")
    monkeypatch.setattr(cloud.storage, "work_key", lambda show, ep_, rel: str(rel))
    with pytest.raises(RuntimeError, match="still failing after"):
        cloud.lip_scan({}, show, episode, duration_s=30.0, n_pieces=2, log=lambda m: None)


def test_which_steps_go_to_the_cloud(monkeypatch):
    """`CLOUD_STEPS` decides. Read from app/.env on the real app, so the settings are faked here rather than
    depending on what the owner's file happens to say."""
    settings = {}
    monkeypatch.setattr(cloud.envfile, "get", lambda k, d=None: settings.get(k, d))

    settings.update(RUNPOD_API_KEY="k", RUNPOD_CPU_ENDPOINT="e", CLOUD_STEPS="lip_gpu")
    assert cloud.enabled_for("lip_gpu") and not cloud.enabled_for("groups")

    settings["CLOUD_STEPS"] = "lip_gpu, groups"               # a list, spaces allowed
    assert cloud.enabled_for("lip_gpu") and cloud.enabled_for("groups")

    settings["CLOUD_STEPS"] = "all"
    assert not cloud.enabled_for("words_src")             # Whisper rides in the matching visit
    assert not cloud.enabled_for("groups")                # groups rides in the cut visit

    settings["CLOUD_STEPS"] = ""                              # nothing set = everything runs here, as before
    assert not cloud.enabled_for("lip_gpu") and cloud.steps() == set()

    settings.update(CLOUD_STEPS="all", RUNPOD_API_KEY=None)
    assert not cloud.enabled_for("lip_gpu")                   # no key, no cloud


def test_one_episode_does_not_hold_many_cpu_boxes_at_once(monkeypatch):
    """WBT 101-110: Whisper + proxy + 8 lip pieces + translate all ran as website 'running' jobs."""
    settings = {"RUNPOD_API_KEY": "k", "RUNPOD_CPU_ENDPOINT": "e",
                "CLOUD_STEPS": "lip_gpu,mksrt_src,proxy,sharpness,words_src,translate"}
    monkeypatch.setattr(cloud.envfile, "get", lambda k, d=None: settings.get(k, d))
    monkeypatch.setattr(cloud.envfile, "number", lambda k, d=0: {"CLOUD_PIECES": 8, "DUBSTUDIO_CPU_SLOTS": 30}.get(k, d))
    assert cloud.holds_cpu_machine("lip_gpu")
    assert cloud.holds_cpu_machine("mksrt_src")
    assert cloud.holds_cpu_machine("proxy")
    assert not cloud.holds_cpu_machine("merged")
    assert not cloud.holds_cpu_machine("decisions")
    assert cloud.lip_episode_budget(30, 8) == 2
    assert cloud.lip_episode_budget(8, 8) == 2
    assert cloud.lip_episode_budget(55, 8) == 2
    assert cloud.cpu_job_weight("lip_gpu") == 8
    assert cloud.cpu_job_weight("mksrt_src") == 1
    assert cloud.claimed_by_stretch("proxy") is False
    settings["CLOUD_STEPS"] = "lip_gpu,mksrt_src,proxy,sharpness,words_src,translate,match"
    assert cloud.claimed_by_stretch("proxy")
    assert not cloud.enabled_for("proxy")
    assert cloud.waiting_on_rented_cpu("this step: waiting for a free machine")
    assert cloud.waiting_on_rented_cpu("render tail: on a machine")
    assert not cloud.waiting_on_rented_cpu("sending the files to a rented machine")
    assert cloud.cpu_send_weight("lip_gpu", "starting") == 8
    assert cloud.cpu_send_weight("lip_gpu", "0 of 8 pieces: waiting for a free machine") == 0
    assert cloud.cpu_send_weight("lip_gpu", "7 of 8 pieces: on a machine") == 0
    assert cloud.cpu_send_weight("lip_gpu", "0 of 8 pieces: 8 on a machine") == 0


def test_lip_max_is_not_clamped_by_slots(monkeypatch):
    monkeypatch.setattr(cloud.envfile, "number", lambda k, d=0: {
        "CLOUD_PIECES": 8, "DUBSTUDIO_CPU_SLOTS": 30, "DUBSTUDIO_LIP_MAX_EPISODES": 5,
    }.get(k, d))
    assert cloud.lip_episode_budget(30, 8) == 5


def test_split_pool_lip_budget_leaves_other_cpus_for_sheet(monkeypatch):
    """5 lips × 8 = 40 ate the other pool. Reserve 16 → at most 3 lips on a 40-box pool."""
    settings = {"RUNPOD_API_KEY": "k", "RUNPOD_CPU_ENDPOINT": "cpu", "RUNPOD_CPU_RENDER_ENDPOINT": "rnd"}
    monkeypatch.setattr(cloud.envfile, "get", lambda k, d=None: settings.get(k, d))
    monkeypatch.setattr(cloud.envfile, "number", lambda k, d=0: {
        "CLOUD_PIECES": 8, "DUBSTUDIO_CPU_WORKERS": 40, "DUBSTUDIO_RENDER_MAX": 12,
        "DUBSTUDIO_LIP_MAX_EPISODES": 5, "DUBSTUDIO_OTHER_RESERVE": 16,
    }.get(k, d))
    assert cloud.cpu_pools_split()
    assert cloud.lip_episode_budget(40, 8) == 3


def test_render_hungry_only_when_packing_or_on_a_machine(monkeypatch):
    monkeypatch.setattr(cloud.envfile, "number", lambda k, d=0: {
        "CLOUD_PIECES": 8, "DUBSTUDIO_CPU_WORKERS": 52, "DUBSTUDIO_RENDER_MAX": 25,
        "DUBSTUDIO_RENDER_RESERVE": 0, "DUBSTUDIO_RENDER_BORROW": 25,
    }.get(k, d))
    assert cloud.other_cpu_cap(False) == 52
    assert cloud.other_cpu_cap(True) == 27
    waiting = [
        {"status": "waiting", "step": "render", "episode_id": 3, "needs": ["review"]},
        {"status": "done", "step": "review", "episode_id": 3},
    ]
    assert cloud.render_waiting_ready(waiting) is True
    assert cloud.render_occupying(waiting) is False
    packing = [{"status": "running", "step": "render", "episode_id": 1, "message": "sending the files to a rented machine"}]
    assert cloud.render_occupying(packing) is True
    on_box = [{"status": "running", "step": "render", "episode_id": 1, "message": "render tail: on a machine"}]
    assert cloud.render_occupying(on_box) is True
    queued = [{"status": "running", "step": "render", "episode_id": 1, "message": "waiting for a free machine"}]
    assert cloud.render_occupying(queued) is False
    assert cloud.allow_cpu_send("lip_gpu", 0, 16, False, 8)
    assert cloud.allow_cpu_send("lip_gpu", 0, 16, True, 8)
    assert not cloud.allow_cpu_send("lip_gpu", 0, 24, True, 8)
    assert cloud.cpu_send_weight("render", "render tail: on a machine") == 0
    assert cloud.cpu_send_weight("render", "sending the files to a rented machine") == 1


def test_split_render_pool_does_not_block_other_work(monkeypatch):
    """A dedicated render endpoint leaves the 40 other CPUs free even when 12 renders run."""
    settings = {"RUNPOD_API_KEY": "k", "RUNPOD_CPU_ENDPOINT": "cpu", "RUNPOD_CPU_RENDER_ENDPOINT": "rnd"}
    monkeypatch.setattr(cloud.envfile, "get", lambda k, d=None: settings.get(k, d))
    monkeypatch.setattr(cloud.envfile, "number", lambda k, d=0: {
        "CLOUD_PIECES": 8, "DUBSTUDIO_CPU_WORKERS": 40, "DUBSTUDIO_RENDER_MAX": 12,
    }.get(k, d))
    assert cloud.cpu_pools_split()
    assert cloud.kind_for("render") == "cpu_render"
    assert cloud.kind_for("check") == "cpu_render"
    assert cloud.kind_for("mksrt_dub") == "cpu"
    assert cloud.kind_for("facemap") == "gpu"
    assert cloud.holds_cpu_machine("render")
    f = cloud.cpu_farm()
    assert f["split"] and f["other"] == 40 and f["render_max"] == 12
    assert cloud.allow_cpu_send("mksrt_src", 12, 20, True, 1)
    assert not cloud.allow_cpu_send("render", 12, 0, True, 1)
    assert cloud.allow_cpu_send("render", 11, 40, True, 1)
    assert not cloud.allow_cpu_send("lip_gpu", 0, 36, False, 8)
    assert cloud.counts_against_cpu_slots("mksrt_src")
    assert not cloud.counts_against_cpu_slots("render")


def test_lip_boxes_from_message_counts_running_pieces_not_always_eight():
    assert cloud.lip_boxes_from_message("0 of 8 pieces: 5 on a machine, 3 waiting for a free machine") == 5
    assert cloud.lip_boxes_from_message("0 of 8 pieces: waiting for a free machine") == 0
    assert cloud.lip_boxes_from_message("6 of 8 pieces: 2 on a machine") == 2
    assert cloud.lip_boxes_from_message("7 of 8 pieces: on a machine") == 1
    assert cloud.lip_boxes_from_message("starting") == 8


def test_cpu_boxes_in_use_does_not_treat_five_waiting_lips_as_forty(monkeypatch):
    settings = {"RUNPOD_API_KEY": "k", "RUNPOD_CPU_ENDPOINT": "cpu", "RUNPOD_CPU_RENDER_ENDPOINT": "rnd"}
    monkeypatch.setattr(cloud.envfile, "get", lambda k, d=None: settings.get(k, d))
    monkeypatch.setattr(cloud.envfile, "number", lambda k, d=0: {
        "CLOUD_PIECES": 8, "DUBSTUDIO_CPU_WORKERS": 40, "DUBSTUDIO_RENDER_MAX": 12,
    }.get(k, d))
    monkeypatch.setattr(cloud, "health_cached", lambda kind="cpu", ttl=5: {
        "workers": {"running": 10, "idle": 3}, "jobs": {"inProgress": 10}})
    jobs = [
        {"status": "running", "step": "lip_gpu",
         "message": "0 of 8 pieces: 5 on a machine, 3 waiting for a free machine"},
        {"status": "running", "step": "lip_gpu",
         "message": "0 of 8 pieces: waiting for a free machine"},
        {"status": "running", "step": "lip_gpu", "message": "0 of 8 pieces: 8 on a machine"},
        {"status": "running", "step": "sheet", "message": "cut: waiting for a free machine"},
        {"status": "running", "step": "render", "message": "render tail: waiting for a free machine"},
    ]
    render_n, other_n = cloud.cpu_boxes_in_use(jobs)
    assert other_n == 13
    assert render_n == 1
    assert not cloud.allow_cpu_send("lip_gpu", render_n, 36, False, 8)
    assert cloud.allow_cpu_send("mksrt_src", render_n, other_n, False, 1)
    assert cloud.allow_cpu_send("render", render_n, other_n, False, 1)


def test_pack_kind_splits_other_render_and_gpu(monkeypatch):
    settings = {"RUNPOD_API_KEY": "k", "RUNPOD_CPU_ENDPOINT": "cpu", "RUNPOD_CPU_RENDER_ENDPOINT": "rnd",
                "RUNPOD_GPU_ENDPOINT": "gpu", "CLOUD_STEPS": "all"}
    monkeypatch.setattr(cloud.envfile, "get", lambda k, d=None: settings.get(k, d))
    monkeypatch.setattr(cloud.envfile, "number", lambda k, d=0: {
        "CLOUD_PIECES": 8, "DUBSTUDIO_CPU_WORKERS": 40, "DUBSTUDIO_RENDER_MAX": 12,
        "DUBSTUDIO_PACK_AT_ONCE": 3, "DUBSTUDIO_RENDER_PACK_AT_ONCE": 4, "DUBSTUDIO_GPU_PACK_AT_ONCE": 4,
    }.get(k, d))
    assert cloud.pack_kind("lip_gpu") == "other"
    assert cloud.pack_kind("sheet") == "other"
    assert cloud.pack_kind("render") == "render"
    assert cloud.pack_kind("check") == "render"
    assert cloud.pack_kind("facemap") == "gpu"
    assert cloud.pack_limit("other") == 3
    assert cloud.pack_limit("render") == 4
    jobs = [
        {"status": "running", "step": "lip_gpu", "message": "starting"},
        {"status": "running", "step": "mksrt_src", "message": "packing files"},
        {"status": "running", "step": "render", "message": "sending the files to a rented machine"},
        {"status": "running", "step": "render", "message": "render tail: on a machine"},
        {"status": "running", "step": "facemap", "message": "starting"},
    ]
    got = cloud.packing_now(jobs)
    assert got == {"other": 2, "render": 1, "gpu": 1}
    assert got["render"] < cloud.pack_limit("render")
    three_steps = [
        {"status": "running", "step": "mksrt_dub", "episode_id": 32,
         "message": "sending episode_cpu to one rented machine"},
        {"status": "running", "step": "mksrt_src", "episode_id": 32,
         "message": "sending episode_cpu to one rented machine"},
        {"status": "running", "step": "proxy", "episode_id": 32,
         "message": "sending episode_cpu to one rented machine"},
    ]
    assert cloud.packing_now(three_steps)["other"] == 1


def test_gpu_send_cap_follows_idle_workers(monkeypatch):
    monkeypatch.setattr(cloud, "health_cached", lambda kind="cpu", ttl=5: {
        "workers": {"running": 1, "idle": 7}, "jobs": {"inProgress": 1}})
    assert cloud.gpu_send_cap(1) == 8
    monkeypatch.setattr(cloud, "health_cached", lambda kind="cpu", ttl=5: None)
    assert cloud.gpu_send_cap(1) == 1


def test_farm_has_no_workers():
    assert cloud.farm_has_no_workers(None) is False
    assert cloud.farm_has_no_workers({"workers": {"running": 0}, "jobs": {"inProgress": 0}}) is True
    assert cloud.farm_has_no_workers({"workers": {"running": 4}, "jobs": {"inProgress": 0}}) is False


# ---------------- any step on a rented machine ----------------
class FakeCfg:
    """The paths of a Mac, so tokenise has something real to swap out."""
    def __init__(self, root):
        self.tools_dir = root / "adaptation-tool"
        self.scripts = self.tools_dir / "scripts"
        self.scene_dir = root / "app/backend/dubstudio/pipeline"
        self.models_dir = self.tools_dir / "data/models"
        self.pipeline_python = str(root / "app/pipeline_env/bin/python")
        self.face_python = str(self.tools_dir / "mac_lipscan/venv_face/bin/python")


def test_a_command_is_rewritten_with_placeholders(tmp_path):
    """Every path on this Mac becomes a placeholder; a file somewhere else becomes a token with a signed link,
    so the worker needs to know nothing about this machine's layout."""
    cfg = FakeCfg(tmp_path)
    work, out = tmp_path / "library/work/TGS_ep34", tmp_path / "show/output/ep34"
    video = tmp_path / "TGS show/TGS EPISODE 34.mp4"
    video.parent.mkdir(parents=True); video.write_bytes(b"v" * 32)
    cmd = [cfg.pipeline_python, f"{cfg.scripts}/dubstitch.py", "words", "--work", str(work),
           "--srt", f"{work}/TGS_EP34_EN_sentences.srt", "--media", str(video),
           "--models", str(cfg.models_dir), "--out", f"{out}/mapping.xlsx"]
    got, files = cloud.tokenise(cmd, work, out, cfg)
    assert got == ["{PY}", "{SCRIPTS}/dubstitch.py", "words", "--work", "{WORK}",
                   "--srt", "{WORK}/TGS_EP34_EN_sentences.srt", "--media", "{F0}",
                   "--models", "{MODELS}", "--out", "{OUT}/mapping.xlsx"]
    assert files == {"{F0}": str(video)}
    # {SCRIPTS} lives inside {TOOLS}: the longer prefix has to win, or the script path breaks
    assert cloud.tokenise([f"{cfg.tools_dir}/data/x", f"{cfg.scripts}/y"], work, out, cfg)[0] == \
           ["{TOOLS}/data/x", "{SCRIPTS}/y"]
    # the runner's own placeholders are understood too
    assert cloud.tokenise(["{py}", "{fpy}"], work, out, cfg)[0] == ["{PY}", "{FPY}"]


def test_a_missing_input_file_still_becomes_a_signed_link(tmp_path):
    """After fetch skips the master, `{WORK}/input/…` is not on this box. It must still be {F0} so the worker GET."""
    cfg = FakeCfg(tmp_path)
    work, out = tmp_path / "library/work/WBT_ep101", tmp_path / "out/ep101"
    work.mkdir(parents=True); out.mkdir(parents=True)
    gone = work / "input" / "src_video" / "ep101.mp4"
    cmd = ["ffmpeg", "-i", "{WORK}/input/src_video/ep101.mp4", str(work / "proxy_540.mp4")]
    got, files = cloud._send_large_work_files(cmd, work, {})
    assert got[2] == "{F0}"
    assert files["{F0}"] == str(gone)
    assert not gone.exists()


def _episode(tmp_path):
    work = tmp_path / "work/TGS_ep34"; out = tmp_path / "out/ep34"
    work.mkdir(parents=True); out.mkdir(parents=True)
    return {"code": "TGS"}, {"id": 1, "number": 34, "work_dir": str(work), "output_dir": str(out)}


def test_two_episodes_do_not_share_a_scratch_tar(tmp_path, monkeypatch):
    """A bulk Render used to write every episode's work tar to the same `_render_tail_work_in.tar.gz` in the
    shared work parent. The PUT then sent the wrong number of bytes (Too much/little data for Content-Length)."""
    show = {"code": "TAB"}
    seen = []
    def fake_put(p, key):
        seen.append(Path(p).name)
        Path(p).write_bytes(b"x")  # keep the file so unlink in run_command is fine
    monkeypatch.setattr(cloud.storage, "put_file", fake_put)
    monkeypatch.setattr(cloud.storage, "work_key", lambda s, e, rel: f"{e['id']}/{rel}")
    monkeypatch.setattr(cloud.storage, "presign", lambda key, *a, **k: f"https://r2/{key}")
    monkeypatch.setattr(cloud, "submit", lambda job, **kw: "j")
    monkeypatch.setattr(cloud, "wait", lambda ids, **kw: ({"j": {"output": {"ok": True, "rc": 0, "seconds": 1, "sent": {}}}}, {}))
    monkeypatch.setattr(cloud, "_file_in_cloud", lambda db, s, e, path: "input/v.mp4")
    cfg = FakeCfg(tmp_path)
    paths = []
    for n, eid in ((16, 20), (17, 21)):
        work = tmp_path / f"work/TAB_ep{n}"; out = tmp_path / f"out/ep{n}"
        work.mkdir(parents=True); out.mkdir(parents=True)
        (work / "config.json").write_text("{}")
        (work / "manifest_groups.json").write_text("{}")
        ep = {"id": eid, "number": n, "work_dir": str(work), "output_dir": str(out)}
        cloud.run_command({}, show, ep, "render_tail", [cfg.pipeline_python, "x"], cfg, log=lambda m: None)
        paths.append(cloud._scratch_tar(work, ep, "render_tail", "work_in").name)
    assert paths[0] != paths[1]
    assert "20_render_tail_work_in.tar.gz" in paths[0]
    assert "21_render_tail_work_in.tar.gz" in paths[1]
    assert seen[0] != seen[1]


def test_only_the_small_work_files_go_up_and_only_the_changes_come_back(tmp_path, monkeypatch):
    show, ep = _episode(tmp_path)
    work, out = Path(ep["work_dir"]), Path(ep["output_dir"])
    (work / "manifest.json").write_text('{"a": 1}')                     # small: travels
    (work / "lips_nets").mkdir(); (work / "lips_nets" / "range_0_15.json").write_text("{}")
    (work / "clean.mp4").write_bytes(b"x" * (2 << 20))                  # big: stays here
    (work / "input" / "src_video").mkdir(parents=True)
    (work / "input" / "src_video" / "v.mp4").write_text("tiny but an input")   # never travels in the tar
    bucket = tmp_path / "bucket"

    sent_job = {}

    def fake_submit(job, **kw):
        sent_job.update(job)
        return "job0"

    def fake_wait(ids, **kw):
        # the "worker": unpack what it was sent, write a result, send back only what changed
        got = tarfile.open(cloud_tar(bucket, "words", "work_in"))
        names = sorted(got.getnames())
        box = tmp_path / "worker"; box.mkdir(exist_ok=True)
        got.extractall(box); got.close()
        (box / "rows.json").write_text('{"rows": []}')
        back = cloud_tar(bucket, "words", "work_out")
        back.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(back, "w:gz") as t:
            t.add(box / "rows.json", arcname="rows.json")
        return {"job0": {"output": {"ok": True, "rc": 0, "seconds": 12.3, "log": "all rows done",
                                    "sent": {"work": {"files": 1, "names": ["rows.json"]}},
                                    "_tar_names": names}}}, {}

    monkeypatch.setattr(cloud, "submit", fake_submit)
    monkeypatch.setattr(cloud, "wait", fake_wait)
    monkeypatch.setattr(cloud.storage, "work_key", lambda s, e, rel: str(rel))
    monkeypatch.setattr(cloud.storage, "presign", lambda key, *a, **k: f"https://r2/{key}")
    monkeypatch.setattr(cloud.storage, "put_file", lambda p, key: (bucket / key).parent.mkdir(parents=True, exist_ok=True)
                        or shutil.copy(p, bucket / key))
    monkeypatch.setattr(cloud.storage, "download", lambda key, path, **kw: shutil.copy(bucket / key, path))

    cfg = FakeCfg(tmp_path)
    cmd = [cfg.pipeline_python, f"{cfg.scripts}/dubstitch.py", "words", "--work", str(work)]
    res = cloud.run_command({}, show, ep, "words", cmd, cfg, log=lambda m: None)

    assert res["ok"] and res["seconds"] == 12.3
    names = res["_tar_names"]
    assert "manifest.json" in names and "lips_nets/range_0_15.json" in names
    assert "clean.mp4" not in names                                     # too big to post about
    assert not any(n.startswith("input/") for n in names)               # inputs travel as links, not in the tar
    assert (work / "rows.json").read_text() == '{"rows": []}'           # what the step wrote is back here
    assert sent_job["cmd"][0] == "{PY}" and sent_job["name"] == "words"
    assert "loose" in sent_job["outputs"] and "proxy_540.mp4" in sent_job["outputs"]["loose"]["work"]


def test_a_big_file_already_in_the_work_folder_is_sent_on_its_own(tmp_path, monkeypatch):
    """The preview copy is written into the work folder and is far over 1 MB, so the next step (sharpness)
    cannot find it in the work tar. It has to travel as its own link, and the tar must still leave it out."""
    show, ep = _episode(tmp_path)
    work = Path(ep["work_dir"])
    proxy = work / "proxy_540.mp4"
    proxy.write_bytes(b"x" * (2 << 20))
    (work / "manifest.json").write_text("{}")
    bucket = tmp_path / "bucket"
    sent_job = {}

    def fake_submit(job, **kw):
        sent_job.update(job)
        return "job0"

    def fake_wait(ids, **kw):
        got = tarfile.open(cloud_tar(bucket, "sharpness", "work_in"))
        names = sorted(got.getnames())
        got.close()
        back = cloud_tar(bucket, "sharpness", "work_out")
        back.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(back, "w:gz") as t:
            pass
        return {"job0": {"output": {"ok": True, "rc": 0, "seconds": 1, "sent": {}, "_tar_names": names}}}, {}

    monkeypatch.setattr(cloud, "submit", fake_submit)
    monkeypatch.setattr(cloud, "wait", fake_wait)
    monkeypatch.setattr(cloud, "_file_in_cloud", lambda db, s, e, path: f"input/{Path(path).name}")
    monkeypatch.setattr(cloud.storage, "work_key", lambda s, e, rel: str(rel))
    monkeypatch.setattr(cloud.storage, "presign", lambda key, *a, **k: f"https://r2/{key}")
    monkeypatch.setattr(cloud.storage, "put_file", lambda p, key: (bucket / key).parent.mkdir(parents=True, exist_ok=True)
                        or shutil.copy(p, bucket / key))
    monkeypatch.setattr(cloud.storage, "download", lambda key, path, **kw: shutil.copy(bucket / key, path))

    cfg = FakeCfg(tmp_path)
    cmd = [cfg.pipeline_python, str(tmp_path / "sharpness_tool.py"), "--video", str(proxy), "--out", str(work / "sharpness.json")]
    res = cloud.run_command({}, show, ep, "sharpness", cmd, cfg, log=lambda m: None)

    assert "{F0}" in sent_job["cmd"] and "{WORK}/proxy_540.mp4" not in sent_job["cmd"]
    assert sent_job["files"]["{F0}"].endswith("proxy_540.mp4") or "proxy_540" in sent_job["files"]["{F0}"]
    assert "proxy_540.mp4" not in res["_tar_names"]
    assert "manifest.json" in res["_tar_names"]


def test_cut_sends_prep_json_even_when_it_is_over_1mb(tmp_path, monkeypatch):
    """Spanish ~300×300 sim matrices make prep.json bigger than SMALL. mkdec opens /work/prep.json by
    directory, so leaving it out of the tar is FileNotFoundError on the rented box (TGSEEDESP EP1/EP2)."""
    show, ep = _episode(tmp_path)
    work = Path(ep["work_dir"])
    (work / "prep.json").write_bytes(b"{" + b"0" * (cloud.SMALL + 8) + b"}")
    (work / "decisions.json").write_text("{}")
    (work / "clean.mp4").write_bytes(b"x" * (cloud.SMALL + 8))
    bucket = tmp_path / "bucket"
    notes = []

    def fake_wait(ids, **kw):
        got = tarfile.open(cloud_tar(bucket, "cut", "work_in"))
        names = sorted(got.getnames())
        got.close()
        back = cloud_tar(bucket, "cut", "work_out")
        back.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(back, "w:gz") as t:
            pass
        return {"job0": {"output": {"ok": True, "rc": 0, "seconds": 1, "sent": {}, "_tar_names": names}}}, {}

    monkeypatch.setattr(cloud, "submit", lambda job, **kw: "job0")
    monkeypatch.setattr(cloud, "wait", fake_wait)
    monkeypatch.setattr(cloud.storage, "work_key", lambda s, e, rel: str(rel))
    monkeypatch.setattr(cloud.storage, "presign", lambda key, *a, **k: f"https://r2/{key}")
    monkeypatch.setattr(cloud.storage, "put_file", lambda p, key: (bucket / key).parent.mkdir(parents=True, exist_ok=True)
                        or shutil.copy(p, bucket / key))
    monkeypatch.setattr(cloud.storage, "download", lambda key, path, **kw: shutil.copy(bucket / key, path))

    cfg = FakeCfg(tmp_path)
    cmd = [cfg.pipeline_python, f"{cfg.scripts}/mkdec.py", str(work), str(work / "decisions.json")]
    res = cloud.run_command({}, show, ep, "cut", cmd, cfg, log=notes.append)

    assert "prep.json" in res["_tar_names"]
    assert "decisions.json" in res["_tar_names"]
    assert "clean.mp4" not in res["_tar_names"]
    assert any("prep.json" in m and "required for cut" in m for m in notes)


def test_a_script_in_the_input_folder_is_sent_even_though_it_is_small(tmp_path, monkeypatch):
    """Uploaded scripts live in work/input/, and that folder is left out of the work tar on purpose (the video
    is huge). The German SRT step then opens the .docx by the path it was given. A 40 KB script was neither in
    the tar nor sent as its own file, so the worker died with 'Package not found at /work/input/…docx'."""
    show, ep = _episode(tmp_path)
    work = Path(ep["work_dir"])
    script = work / "input" / "dub_script" / "Episode_34_Ehekrach_cleaned.docx"
    script.parent.mkdir(parents=True)
    script.write_bytes(b"PK" + b"x" * 40)
    (work / "note.txt").write_text("stays in the tar")
    bucket = tmp_path / "bucket"
    sent_job = {}

    def fake_submit(job, **kw):
        sent_job.update(job)
        return "job0"

    def fake_wait(ids, **kw):
        got = tarfile.open(cloud_tar(bucket, "mksrt_dub", "work_in"))
        names = sorted(got.getnames())
        got.close()
        return {"job0": {"output": {"ok": True, "rc": 0, "seconds": 1, "sent": {}, "_tar_names": names}}}, {}

    monkeypatch.setattr(cloud, "submit", fake_submit)
    monkeypatch.setattr(cloud, "wait", fake_wait)
    monkeypatch.setattr(cloud, "_file_in_cloud", lambda db, s, e, path: f"input/{Path(path).name}")
    monkeypatch.setattr(cloud.storage, "work_key", lambda s, e, rel: str(rel))
    monkeypatch.setattr(cloud.storage, "presign", lambda key, *a, **k: f"https://r2/{key}")
    monkeypatch.setattr(cloud.storage, "put_file", lambda p, key: (bucket / key).parent.mkdir(parents=True, exist_ok=True)
                        or shutil.copy(p, bucket / key))
    monkeypatch.setattr(cloud.storage, "download", lambda key, path, **kw: shutil.copy(bucket / key, path))

    cfg = FakeCfg(tmp_path)
    cmd = [cfg.pipeline_python, f"{cfg.scripts}/mksrt.py", "--work", str(work), "--script", str(script)]
    res = cloud.run_command({}, show, ep, "mksrt_dub", cmd, cfg, log=lambda m: None)

    assert "{F0}" in sent_job["cmd"] and "{WORK}/input/" not in " ".join(sent_job["cmd"])
    assert sent_job["names"]["{F0}"] == "Episode_34_Ehekrach_cleaned.docx"
    assert "note.txt" in res["_tar_names"]
    assert not any(n.startswith("input/") for n in res["_tar_names"])


def test_a_leftover_files_f1_script_is_fetched_from_the_asset(tmp_path):
    """WBT EP101 lip opening: cmd still said /files/F1/Episode_  101 - ….docx and python-docx found nothing."""
    ep = {"id": 846}
    local = str(tmp_path / "input" / "dub_script" / "Episode_ 101 - Wahre Verschmelzung.docx")

    class DB:
        def q(self, sql, args=()):
            return [{"path": local}]

    cmd = ["python", "mksrt.py", "--script", "/files/F1/Episode_  101 - Wahre Verschmelzung.docx"]
    out = cloud._localise_cmd_inputs(cmd, DB(), ep)
    assert out[-1] == local


def test_leftover_app_output_library_video_uses_the_asset(tmp_path):
    """WBT EP103 proxy: ffmpeg still had /app/output/library/work/…/src_video/….mp4 on the worker."""
    ep = {"id": 848}
    local = str(tmp_path / "input" / "src_video" / "Ep_103_with_new_Ignatius_v7.mp4")

    class DB:
        def q(self, sql, args=()):
            return [{"path": local, "kind": "src_video"}]

    cmd = ["ffmpeg", "-i", "/app/output/library/work/WBTDEUS_ep103/input/src_video/Ep_103_with_new_Ignatius_v7.mp4"]
    out = cloud._localise_cmd_inputs(cmd, DB(), ep)
    assert out[-1] == local


def test_leftover_out_is_not_rewritten_to_the_source_video(tmp_path):
    """IMTS IT-DE EP17 retry: bookends --out /files/F0/Episode_17_1.mp4 was bound to src_video."""
    work = tmp_path / "work"
    work.mkdir()
    src = str(tmp_path / "input" / "Episode_17_1.mp4")
    ep = {"id": 745, "work_dir": str(work)}

    class DB:
        def q(self, sql, args=()):
            return [{"path": src, "kind": "src_video"}]

    cmd = ["python", "dubstitch.py", "bookends", "--out", "/files/F0/Episode_17_1.mp4"]
    out = cloud._localise_cmd_inputs(cmd, DB(), ep)
    assert out[-1] == str(work / "clean_noglow.mp4")
    assert out[-1] != src


def test_ffmpeg_preview_output_is_not_rewritten_to_the_dub_audio(tmp_path):
    """TGS 16 / WBT 103: leftover /app/output/…/dub_preview.m4a became the mp3 (input = output)."""
    work = tmp_path / "work"
    work.mkdir()
    audio = str(tmp_path / "input" / "Copy of Episode 16 - I Nemici Della Tigre.mp3")
    preview = str(work / "dub_preview.m4a")
    ep = {"id": 16, "work_dir": str(work)}

    class DB:
        def q(self, sql, args=()):
            return [{"path": audio, "kind": "dub_audio"}]

    cmd = ["ffmpeg", "-v", "error", "-y", "-i", audio, "-map", "0:a:0", "-c:a", "aac",
           "-b:a", "192k", "-ar", "48000", "-movflags", "+faststart", preview]
    out = cloud._localise_cmd_inputs(cmd, DB(), ep)
    assert out[out.index("-i") + 1] == audio
    assert out[-1] == preview

    leftover = ["ffmpeg", "-y", "-i", "/files/F0/Copy of Episode 16 - I Nemici Della Tigre.mp3",
                "-map", "0:a:0", "-c:a", "aac", "-movflags", "+faststart",
                "/app/output/library/work/tgs/dub_preview.m4a"]
    out = cloud._localise_cmd_inputs(leftover, DB(), ep)
    assert out[out.index("-i") + 1] == audio
    assert out[-1].endswith("dub_preview.m4a")
    assert out[-1] != audio

    already = ["ffmpeg", "-y", "-i", "/files/F0/Copy of Episode 16 - I Nemici Della Tigre.mp3",
               "/files/F0/Copy of Episode 16 - I Nemici Della Tigre.mp3"]
    out = cloud._localise_cmd_inputs(already, DB(), ep)
    assert out[-1] == str(work / "dub_preview.m4a")
    assert out[out.index("-i") + 1] == audio


def test_leftover_files_f1_script_matches_when_umlaut_was_stripped(tmp_path):
    """WBT EP102 lips: leftover Fl__gel Der Macht.docx vs asset Flügel Der Macht.docx."""
    ep = {"id": 847}
    local = str(tmp_path / "input" / "dub_script" / "Episode_ 102 - Flügel Der Macht.docx")

    class DB:
        def q(self, sql, args=()):
            return [{"path": local, "kind": "dub_script"}]

    cmd = ["python", "mksrt.py", "--script", "/files/F1/Episode_  102 - Fl__gel Der Macht.docx"]
    out = cloud._localise_cmd_inputs(cmd, DB(), ep)
    assert out[-1] == local


def test_small_docx_asset_is_sent_as_its_own_get():
    class DB:
        def q(self, sql, args=()):
            return [{"path": "/work/input/dub_script/ep.docx", "r2_key": "shows/WBT/ep101/input/ep.docx",
                     "kind": "dub_script"}]

    extra = cloud._input_asset_files(DB(), {"id": 1}, {}, want_script=True)
    assert "/work/input/dub_script/ep.docx" in extra.values()
    lips = cloud._input_asset_files(DB(), {"id": 1}, {}, want_script=False)
    assert "/work/input/dub_script/ep.docx" not in lips.values()


def test_lip_and_render_do_not_fetch_or_bind_the_script(tmp_path):
    """The .docx is only for mksrt --script (Whisper vs script). Lip scan / render used to GET it
    anyway; a missing leftover /files/F1/…docx then failed the visit."""
    script = str(tmp_path / "input" / "dub_script" / "Episode.docx")
    video = str(tmp_path / "input" / "src_video" / "ep.mp4")

    class DB:
        def q(self, sql, args=()):
            return [{"path": script, "kind": "dub_script"}, {"path": video, "kind": "src_video"}]

    leftover = ["python", "lipmesh.py", "--video", "/files/F0/ep.mp4",
                "--out-dir", "/work/lips_mesh", "/files/F1/Episode.docx"]
    out = cloud._localise_cmd_inputs(leftover, DB(), {"id": 1})
    assert out[-1] == "/files/F1/Episode.docx"
    extra = cloud._input_asset_files(DB(), {"id": 1}, {})
    assert script not in extra.values()
    assert video in extra.values()

    mksrt = ["python", "mksrt.py", "--script", "/files/F1/Episode.docx"]
    out = cloud._localise_cmd_inputs(mksrt, DB(), {"id": 1})
    assert out[-1] == script


def test_config_script_path_is_not_sent_on_render(tmp_path):
    show, ep = _episode(tmp_path)
    work = Path(ep["work_dir"])
    script = work / "input" / "dub_script" / "ep.docx"
    video = work / "input" / "src_video" / "ep.mp4"
    script.parent.mkdir(parents=True)
    video.parent.mkdir(parents=True)
    script.write_bytes(b"PK")
    video.write_bytes(b"v" * (cloud.SMALL + 8))
    (work / "config.json").write_text(json.dumps({
        "src_video": str(video), "dub_script": str(script)}))
    got = cloud._files_named_in_config(work, Path(ep["output_dir"]), {})
    assert str(video) in got.values()
    assert str(script) not in got.values()
    got2 = cloud._files_named_in_config(work, Path(ep["output_dir"]), {}, want_script=True)
    assert str(script) in got2.values()


def test_a_step_that_fails_in_the_cloud_reads_like_a_local_failure(tmp_path, monkeypatch):
    show, ep = _episode(tmp_path)
    monkeypatch.setattr(cloud, "submit", lambda job, **kw: "j")
    monkeypatch.setattr(cloud, "wait", lambda ids, **kw: (
        {"j": {"output": {"ok": False, "rc": 1, "log": "Traceback …\nValueError: no rows in the manifest"}}}, {}))
    monkeypatch.setattr(cloud.storage, "work_key", lambda s, e, rel: str(rel))
    monkeypatch.setattr(cloud.storage, "presign", lambda key, *a, **k: "https://r2/x")
    with pytest.raises(RuntimeError, match="no rows in the manifest"):
        cloud.run_command({}, show, ep, "manifest", ["{py}", "x"], FakeCfg(tmp_path), log=lambda m: None)


def test_library_job_ships_this_boxes_ai_not_the_baked_image(tmp_path):
    """The rented /opt/app still dies on truncated locations JSON. The job takes THIS ai.py/library.py in W/_app
    so a Retry of library on a worker uses the closer without rebuilding the image."""
    import importlib.util
    work = tmp_path / "W"; work.mkdir()
    baked = tmp_path / "opt/scene/pipeline/library.py"
    baked.parent.mkdir(parents=True); baked.write_text("# old image\n")
    cmd = ["python", str(baked), str(work), str(work / "broll_library")]
    out = cloud.point_library_at_staged_app(cmd, work)
    staged = Path(out[1])
    assert staged == work / "_app" / "dubstudio" / "pipeline" / "library.py" and staged.is_file()
    lib = staged.read_text()
    assert "grab_png" in lib and "image_from_png" in lib
    assert out[2:] == [str(work), str(work / "broll_library")]
    spec = importlib.util.spec_from_file_location("shipped_ai", work / "_app" / "dubstudio" / "ai.py")
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    text = '{"locations": {\n"Albert\'s study": "study",\n"Night forest, then Albe'
    got = mod.extract_json(text, "locations")
    assert got["locations"]["Albert's study"] == "study"
    assert "Night forest" not in json.dumps(got)


def test_lip_mesh_job_ships_this_boxs_script_not_the_baked_image(tmp_path):
    """The rented lipmesh.py still does frames[0] on an empty ffmpeg slice. The job takes THIS copy."""
    work = tmp_path / "W"; work.mkdir()
    baked = tmp_path / "opt/dubstudio/scripts/lipmesh.py"
    baked.parent.mkdir(parents=True); baked.write_text("# old image\n")
    cmd = ["python", str(baked), "--video", "/files/F0/ep.mp4", "--out-dir", str(work / "lips_mesh")]
    out = cloud.point_lipmesh_at_staged(cmd, work)
    staged = Path(out[1])
    assert staged == work / "_pipe" / "lipmesh.py" and staged.is_file()
    text = staged.read_text()
    assert "accurate seek" in text and "closed-mouth" in text
    assert out[2:] == ["--video", "/files/F0/ep.mp4", "--out-dir", str(work / "lips_mesh")]


def _keep_named_groups():
    """Load keep_named_groups from facemap.py without running the InsightFace script."""
    src = Path(__file__).resolve().parents[1] / "pipeline_tools" / "facemap.py"
    if not src.is_file():
        src = Path(__file__).resolve().parents[3] / "pipeline_tools" / "facemap.py"
    text = src.read_text()
    start = text.index("def keep_named_groups")
    chunk = text[start:]
    end = chunk.index("\np = argparse")
    ns = {}
    exec(compile(chunk[:end], str(src), "exec"), ns)
    return ns["keep_named_groups"]


def test_facemap_drops_claude_group_ids_that_are_not_clusters():
    """TAB EP48: Claude named group 83, which was not a ≥4-face identity cluster. Building
    centroids from gname via big[g] KeyError'd and killed a finished 5-minute scan."""
    keep = _keep_named_groups()
    big = {1: [0, 1, 2, 3]}
    gname, how = keep({1: "Mira", 83: "hallucinated"}, {1: "vote 3", 83: "Claude (reference faces)"}, big)
    assert gname == {1: "Mira"} and how == {1: "vote 3"}
    cent = {g: big[g] for g in gname}          # the crash was KeyError 83 on this lookup
    assert list(cent) == [1]


def test_facemap_job_ships_this_boxs_script_not_the_baked_image(tmp_path):
    """The rented facemap.py still KeyErrors on a Claude-invented group id. The job takes THIS copy."""
    work = tmp_path / "W"; work.mkdir()
    baked = tmp_path / "opt/dubstudio/scripts/facemap.py"
    baked.parent.mkdir(parents=True); baked.write_text("# old image\n")
    cmd = ["python", str(baked), "--video", "/files/F0/ep.mp4", "--library", str(work / "broll_library.json")]
    out = cloud.point_facemap_at_staged(cmd, work)
    staged = Path(out[1])
    assert staged == work / "_pipe" / "facemap.py" and staged.is_file()
    assert (work / "_pipe" / "storynames.py").is_file()
    text = staged.read_text()
    assert "keep_named_groups" in text and "not a real identity group" in text
    assert "KeyError 83" in text
    assert out[2:] == ["--video", "/files/F0/ep.mp4", "--library", str(work / "broll_library.json")]


def test_mkdec_job_ships_this_boxs_script_not_the_baked_image(tmp_path):
    """The rented mkdec still asserts spaced kana inside unspaced Japanese. The cut takes THIS copy."""
    work = tmp_path / "W"; work.mkdir()
    baked = tmp_path / "opt/dubstudio/scripts/mkdec.py"
    baked.parent.mkdir(parents=True); baked.write_text("# old image\n")
    cmd = ["python", str(baked), str(work), str(work / "spec.py")]
    out = cloud.point_mkdec_at_staged(cmd, work)
    staged = Path(out[1])
    assert staged == work / "_pipe" / "mkdec.py" and staged.is_file()
    bundled = Path(__file__).resolve().parents[1] / "pipeline_tools" / "mkdec.py"
    assert bundled.is_file(), "API image copies app/backend/pipeline_tools (Render has no repo-root pipeline_tools)"
    text = staged.read_text()
    assert "_cjk" in text and "join(kw.split())" in text
    assert out[2:] == [str(work), str(work / "spec.py")]


def test_mksrt_job_ships_this_boxs_cleaner_not_the_baked_image(tmp_path):
    """The rented mksrt pastes a Word Count header onto the first line. The job takes THIS mksrt.py and srtclean.py."""
    work = tmp_path / "W"; work.mkdir()
    baked = tmp_path / "opt/dubstudio/scripts/mksrt.py"
    baked.parent.mkdir(parents=True); baked.write_text("# old image\n")
    cmd = ["python", str(baked), "--work", str(work), "--script", str(work / "input" / "ep.docx")]
    out = cloud.point_mksrt_at_staged(cmd, work)
    staged = Path(out[1])
    assert staged == work / "_pipe" / "mksrt.py" and staged.is_file()
    cleaner = work / "_pipe" / "srtclean.py"
    assert cleaner.is_file()
    assert "WORD_COUNT_RE" in cleaner.read_text()
    assert "unspoken_script_chunk" in staged.read_text()
    assert "_cwd" in staged.read_text()
    assert out[2:] == ["--work", str(work), "--script", str(work / "input" / "ep.docx")]


def test_sentences_job_ships_this_boxs_script_not_the_missing_image_path(tmp_path):
    """The rented image has no /opt/scene/pipeline/claude_sentences.py. The matching visit takes THIS copy."""
    work = tmp_path / "W"; work.mkdir()
    baked = tmp_path / "opt/scene/pipeline/claude_sentences.py"
    baked.parent.mkdir(parents=True); baked.write_text("# old image\n")
    cmd = ["python", str(baked), "--work", str(work), "--out-json", str(work / "sentences_src.json")]
    out = cloud.point_sentences_at_staged(cmd, work)
    staged = Path(out[1])
    assert staged == work / "_app" / "dubstudio" / "pipeline" / "claude_sentences.py" and staged.is_file()
    assert (work / "_app" / "dubstudio" / "pipeline" / "jp_sentences.py").is_file()
    assert (work / "_app" / "dubstudio" / "ai.py").is_file()
    assert "claude-sonnet" in staged.read_text()
    assert out[2:] == ["--work", str(work), "--out-json", str(work / "sentences_src.json")]
    # Library staging rebuilds _app. It must not delete the sentences script the earlier step just copied.
    cloud.stage_current_app(work)
    assert staged.is_file()
    assert (work / "_app" / "dubstudio" / "pipeline" / "decisions.py").is_file()
    assert (work / "_app" / "dubstudio" / "pipeline" / "apply_scene.py").is_file()
    assert (work / "_app" / "dubstudio" / "pipeline" / "story_beat.py").is_file()
    assert (work / "_app" / "dubstudio" / "pipeline" / "ai_match.py").is_file()
    assert (work / "_app" / "dubstudio" / "timeline.py").is_file()
    assert not cloud.missing_work_python(["{py}", str(staged)], work)
    # spec.py is the decisions wait, not a script. A new episode does not have it yet.
    assert not cloud.missing_work_python(["{py}", "-c", "x", "{WORK}/spec.py"], work)


def test_staged_dubstitch_keeps_work_folder_sentence_json_without_srt_path_match(tmp_path):
    """EP71 live: worker /work vs /app/output/.../work made analyze ignore Claude cards and regex-glue them."""
    work = tmp_path / "W"; work.mkdir()
    baked = tmp_path / "opt/dubstudio/scripts/dubstitch.py"
    baked.parent.mkdir(parents=True); baked.write_text("# old image\n")
    cmd = ["python", str(baked), "analyze", "--work", str(work)]
    out = cloud.point_dubstitch_at_staged(cmd, work)
    text = Path(out[1]).read_text()
    assert "Do not compare SRT abspaths" in text
    assert 'WT.get("sentences") and not WT.get("first")' in text
    assert "os.path.abspath(WT[\"srt\"]) == os.path.abspath(path)" not in text


def test_render_tail_job_ships_this_boxs_dubstitch_not_the_baked_image(tmp_path):
    """The rented dubstitch concatenates leftover .ok files when the mp4s never arrived. The job takes THIS copy."""
    work = tmp_path / "W"; work.mkdir()
    baked = tmp_path / "opt/dubstudio/scripts/dubstitch.py"
    baked.parent.mkdir(parents=True); baked.write_text("# old image\n")
    cmd = ["python", str(baked), "render", "--work", str(work)]
    out = cloud.point_dubstitch_at_staged(cmd, work)
    staged = Path(out[1])
    assert staged == work / "_pipe" / "dubstitch.py" and staged.is_file()
    text = staged.read_text()
    assert "segment_mp4_ready" in text and "write_black_segment" in text
    assert "ffmpeg_err_is_truncated" in text and "clean master is the render" in text
    assert (work / "_pipe" / "pngsubs.py").is_file()
    assert (work / "_pipe" / "dynsubs.py").is_file()
    assert (work / "_pipe" / "fonts" / "NotoSansJP-Bold.otf").is_file()
    assert out[2:] == ["render", "--work", str(work)]


def test_decode_piece_retries_accurate_seek_when_fast_seek_is_empty(monkeypatch):
    from dubstudio.pipeline import lipmesh
    calls = []

    class Proc:
        def __init__(self, stdout, returncode=0):
            self.stdout, self.stderr, self.returncode = stdout, b"", returncode

    def fake_run(cmd, capture_output=True):
        calls.append(cmd)
        ss_i, in_i = cmd.index("-ss"), cmd.index("-i")
        if ss_i < in_i:                       # fast seek: empty, as TAB EP26-30
            return Proc(b"")
        return Proc(bytes([1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]))   # one 2×2 rgb frame

    monkeypatch.setattr(lipmesh.subprocess, "run", fake_run)
    fr, rc, err = lipmesh.decode_piece("VID.mp4", 240, 255, size=2)
    assert len(fr) == 1 and rc == 0
    assert len(calls) == 2
    assert calls[0].index("-ss") < calls[0].index("-i")
    assert calls[1].index("-i") < calls[1].index("-ss")


def test_library_is_claimed_by_the_cut_visit_so_it_goes_as_its_own_cloud_job(monkeypatch):
    """force_local is off; CLOUD_STEPS includes cut, so library is not enabled_for (would be skipped as a visit
    rider) but claimed_by_stretch is True — the runner sends it via _run_cmd_cloud with the staged app."""
    settings = {"RUNPOD_API_KEY": "k", "RUNPOD_CPU_ENDPOINT": "e", "CLOUD_STEPS": "cut", "CLOUD_AI": "true"}
    monkeypatch.setattr(cloud.envfile, "get", lambda k, d=None: settings.get(k, d))
    monkeypatch.setattr(cloud.envfile, "flag", lambda k, d=False: str(settings.get(k, d)).lower() == "true")
    assert cloud.claimed_by_stretch("library") and not cloud.enabled_for("library")


def test_the_two_steps_that_need_an_ai_key_stay_here_unless_the_owner_says_so(monkeypatch):
    """facemap, qc and library ask the app's AI client. Without a key facemap and qc do not fail -- they give a
    *worse* answer -- so they must not go to a rented machine by accident."""
    settings = {"RUNPOD_API_KEY": "k", "RUNPOD_CPU_ENDPOINT": "e", "CLOUD_STEPS": "all"}
    monkeypatch.setattr(cloud.envfile, "get", lambda k, d=None: settings.get(k, d))
    monkeypatch.setattr(cloud.envfile, "flag", lambda k, d=False: str(settings.get(k, d)).lower() == "true")
    assert not cloud.enabled_for("groups")                # the cut visit, not its own job
    assert not cloud.enabled_for("facemap") and not cloud.enabled_for("qc") and not cloud.enabled_for("library")
    assert not cloud.enabled_for("scene_edit")            # Claude, and no key yet
    settings["CLOUD_AI"] = "true"
    # qc and the shot library ride in a visit. They are not sent alone, and not at all without the key above.
    assert not cloud.enabled_for("qc") and not cloud.enabled_for("library")
    assert not cloud.enabled_for("scene_edit") and cloud.stretch("scene")
    # the face map needs the CUDA image: no GPU endpoint, no cloud face map
    assert not cloud.enabled_for("facemap")
    settings["RUNPOD_GPU_ENDPOINT"] = "g"
    assert cloud.enabled_for("facemap") and cloud.kind_for("facemap") == "gpu" and cloud.kind_for("qc") == "cpu"


def test_the_work_folders_config_is_translated_both_ways(tmp_path, monkeypatch):
    """`config.json` holds absolute paths on this Mac, and pipeline stages read file paths out of it rather than
    from the command line. So it must arrive at the worker pointing at the worker's own files -- and what comes
    back must point at ours again, or the next local step looks for /work/… and fails."""
    show, ep = _episode(tmp_path)
    work, out = Path(ep["work_dir"]), Path(ep["output_dir"])
    video = tmp_path / "show/US/TGS EPISODE 34.mp4"
    video.parent.mkdir(parents=True); video.write_bytes(b"v" * 32)
    cfg = FakeCfg(tmp_path)
    (work / "config.json").write_text(json.dumps({
        "src_video": str(video), "models": str(cfg.models_dir),
        "dub_srt": f"{work}/TGS_EP34_DE.srt", "clean_final": f"{out}/final.mp4"}))
    (work / "manifest_groups.json").write_text('{"segments": []}')
    bucket = tmp_path / "bucket"
    seen = {}

    def fake_wait(ids, **kw):
        with tarfile.open(cloud_tar(bucket, "render", "work_in")) as t:
            seen["config"] = json.loads(t.extractfile("config.json").read())
        # the worker's render records where it put the video -- in the worker's own layout
        box = tmp_path / "w"; box.mkdir(exist_ok=True)
        (box / "config.json").write_text(json.dumps({**seen["config"], "video_out": "/work/video_groups.mp4"}))
        back = cloud_tar(bucket, "render", "work_out")
        back.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(back, "w:gz") as t:
            t.add(box / "config.json", arcname="config.json")
        return {"j": {"output": {"ok": True, "rc": 0, "seconds": 1,
                                 "sent": {"work": {"files": 1}}}}}, {}

    monkeypatch.setattr(cloud, "submit", lambda job, **kw: "j")
    monkeypatch.setattr(cloud, "wait", fake_wait)
    monkeypatch.setattr(cloud.storage, "work_key", lambda s, e, rel: str(rel))
    monkeypatch.setattr(cloud.storage, "presign", lambda key, *a, **k: f"https://r2/{key}")
    monkeypatch.setattr(cloud.storage, "put_file", lambda p, key: (bucket / key).parent.mkdir(parents=True, exist_ok=True)
                        or shutil.copy(p, bucket / key))
    monkeypatch.setattr(cloud.storage, "download", lambda key, path, **kw: shutil.copy(bucket / key, path))
    monkeypatch.setattr(cloud, "_file_in_cloud", lambda db, s, e, path: f"input/{Path(path).name}")

    cloud.run_command({}, show, ep, "render", [cfg.pipeline_python, f"{cfg.scripts}/dubstitch.py", "render",
                                               "--work", str(work), "--video", str(video)],
                      cfg, log=lambda m: None)

    # what the worker saw: its own paths, nothing of this Mac
    assert seen["config"]["src_video"] == "/files/F0/TGS EPISODE 34.mp4"
    assert seen["config"]["dub_srt"] == "/work/TGS_EP34_DE.srt"
    assert seen["config"]["clean_final"] == "/out/final.mp4"
    assert seen["config"]["models"] == "/opt/models"
    # what came back: ours again, including the path the step newly recorded
    now = json.loads((work / "config.json").read_text())
    assert now["src_video"] == str(video)
    assert now["dub_srt"] == f"{work}/TGS_EP34_DE.srt"
    assert now["video_out"] == f"{work}/video_groups.mp4"
    assert not [v for v in now.values() if isinstance(v, str)
                and (v.startswith("/work/") or v.startswith("/out/") or v.startswith("/files/"))]


def test_the_render_tail_is_refused_rather_than_broken(monkeypatch):
    """`render` onward each read the previous step's multi-GB video, and the work folder records where it is. One
    step per rented machine cannot work, so "all" must not mean "try it and fail at step 25"."""
    settings = {"RUNPOD_API_KEY": "k", "RUNPOD_CPU_ENDPOINT": "e", "CLOUD_STEPS": "all", "CLOUD_AI": "true"}
    monkeypatch.setattr(cloud.envfile, "get", lambda k, d=None: settings.get(k, d))
    monkeypatch.setattr(cloud.envfile, "flag", lambda k, d=False: str(settings.get(k, d)).lower() == "true")
    for step in ("render", "verify", "bookends", "trans_plan", "transitions", "subs_dub", "subs_en", "check",
                 "analyze", "merged", "sheet", "manifest", "lipsync", "groups", "library", "qc",
                 "mksrt_dub", "words_src", "sentences_src", "scene_edit", "use_scene", "fast_trim", "dynsrt"):
        assert not cloud.enabled_for(step), step
    for step in ("lip_mesh", "lip_merge"):
        assert cloud.enabled_for(step), step
    for step in ("translate", "proxy", "sharpness"):
        assert not cloud.enabled_for(step), step   # they ride Whisper → matching, one CPU
    assert cloud.stretch("match") and cloud.stretch("cut") and cloud.stretch("tail")
    assert "facemap" not in cloud.MATCH_CHAIN and "facemap" not in cloud.CUT_CHAIN
    assert "mksrt_dub" in cloud.SCRIPT_CHAIN and "scene_edit" in cloud.SCENE_CHAIN
    assert cloud.SCRIPT_CHAIN[-3:] == ("proxy", "sharpness", "translate")
    # naming one visit does not turn the others on, and does not send its steps one by one
    settings["CLOUD_STEPS"] = "match"
    assert cloud.stretch("match") and not cloud.stretch("cut") and not cloud.chain_wanted()
    assert not cloud.enabled_for("analyze") and not cloud.enabled_for("sheet")
    # asking for one by name does not send it alone -- it turns on the one-machine chain instead
    settings["CLOUD_STEPS"] = "render"
    assert not cloud.enabled_for("render")
    assert cloud.chain_wanted()
    settings["CLOUD_STEPS"] = "lip_gpu"
    assert not cloud.chain_wanted()
    settings["CLOUD_STEPS"] = "all"
    assert cloud.chain_wanted()
    settings["CLOUD_STEPS"] = "tail"
    assert cloud.chain_wanted()
    assert not cloud.enabled_for("dynsrt")
    settings["CLOUD_STEPS"] = "lip_gpu"
    assert not cloud.enabled_for("dynsrt")


def test_the_render_tail_is_one_job_with_every_command(tmp_path, monkeypatch):
    """The six video steps go to one machine as one command -- the existing worker image, a tiny driver, no
    pipeline change. Inner commands already have the worker's paths, and the same source video is one file."""
    show, ep = _episode(tmp_path)
    work, out = Path(ep["work_dir"]), Path(ep["output_dir"])
    video = tmp_path / "show/US/TGS EPISODE 34.mp4"
    video.parent.mkdir(parents=True); video.write_bytes(b"v" * 32)
    font = tmp_path / "Poppins-Bold.ttf"; font.write_bytes(b"f" * 16)
    cfg = FakeCfg(tmp_path)
    (work / "config.json").write_text(json.dumps({"src_video": str(video), "dub_srt": f"{work}/x.srt"}))
    (work / "manifest_groups.json").write_text('{"segments": []}')
    bucket = tmp_path / "bucket"
    sent = {}

    def fake_wait(ids, **kw):
        with tarfile.open(cloud_tar(bucket, "render_tail", "work_in")) as t:
            sent["driver"] = t.extractfile("_cloud_chain.py").read().decode()
            sent["jobs"] = json.loads(t.extractfile("_cloud_chain.json").read())
        back = cloud_tar(bucket, "render_tail", "work_out")
        back.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(back, "w:gz") as t:
            pass
        return {"j": {"output": {"ok": True, "rc": 0, "seconds": 9, "sent": {}}}}, {}

    def fake_submit(job, **kw):
        sent["job"] = job
        sent["kind"] = kw.get("kind", "cpu")
        return "j"
    monkeypatch.setattr(cloud, "submit", fake_submit)
    monkeypatch.setattr(cloud, "wait", fake_wait)
    monkeypatch.setattr(cloud.storage, "work_key", lambda s, e, rel: str(rel))
    monkeypatch.setattr(cloud.storage, "presign", lambda key, *a, **k: f"https://r2/{key}")
    monkeypatch.setattr(cloud.storage, "put_file", lambda p, key: (bucket / key).parent.mkdir(parents=True, exist_ok=True)
                        or shutil.copy(p, bucket / key))
    monkeypatch.setattr(cloud.storage, "download", lambda key, path, **kw: shutil.copy(bucket / key, path)
                        if (bucket / key).exists() else Path(path).write_bytes(b""))
    monkeypatch.setattr(cloud, "_file_in_cloud", lambda db, s, e, path: f"input/{Path(path).name}")

    cmds = [
        ("render", [cfg.pipeline_python, f"{cfg.scripts}/dubstitch.py", "render", "--work", str(work)]),
        ("verify", [cfg.pipeline_python, f"{cfg.scripts}/dubstitch.py", "verify", "--work", str(work)]),
        ("subs_dub", [cfg.pipeline_python, f"{cfg.scripts}/dubstitch.py", "subs", "--work", str(work),
                      "--font", str(font), "--out", f"{out}/dub.mp4"]),
    ]
    res = cloud.run_chain({}, show, ep, cmds, cfg, log=lambda m: None)
    assert res["ok"] and res["seconds"] == 9
    assert sent["job"]["name"] == "render_tail"
    assert sent["job"]["cmd"] == ["{PY}", "{WORK}/_cloud_chain.py"]
    assert "CHAIN OK" in sent["driver"]
    assert "prefer_staged" in sent["driver"]
    assert "/work/_app/dubstudio/pipeline/claude_sentences.py" in sent["driver"]
    names = [s["name"] for s in sent["jobs"]["steps"]]
    assert names == ["render", "verify", "subs_dub"]
    # worker paths, nothing of this Mac
    for item in sent["jobs"]["steps"]:
        joined = " ".join(item["cmd"])
        assert "/opt/pipeline_env/bin/python" in joined
        assert "/work/_pipe/dubstitch.py" in joined
        assert "/opt/dubstudio/scripts/dubstitch.py" not in joined
        assert str(tmp_path) not in joined
        assert "/work" in joined
    assert (work / "_pipe" / "pngsubs.py").is_file()
    assert (work / "_pipe" / "dynsubs.py").is_file()
    assert (work / "_pipe" / "fonts" / "NotoSansJP-Bold.otf").is_file()
    font_args = sent["jobs"]["steps"][2]["cmd"]
    assert any(a.startswith("/files/F") and a.endswith("Poppins-Bold.ttf") for a in font_args)
    assert any(a == "/out/dub.mp4" for a in font_args)
    # the two extra files (video via config, font via the command) both travelled
    assert len(sent["job"]["files"]) >= 2


def test_matching_is_one_visit_and_the_face_map_is_not_in_it(tmp_path, monkeypatch):
    """Automatic matching and the reading view share one machine. The face map is a different machine."""
    show, ep = _episode(tmp_path)
    work = Path(ep["work_dir"])
    cfg = FakeCfg(tmp_path)
    (work / "config.json").write_text("{}")
    (work / "sentences_src.json").write_text("[]")
    bucket = tmp_path / "bucket"
    sent = {}

    def fake_wait(ids, **kw):
        with tarfile.open(cloud_tar(bucket, "match", "work_in")) as t:
            sent["jobs"] = json.loads(t.extractfile("_cloud_chain.json").read())
        back = cloud_tar(bucket, "match", "work_out")
        back.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(back, "w:gz") as t:
            pass
        return {"j": {"output": {"ok": True, "rc": 0, "seconds": 4, "sent": {}}}}, {}

    def fake_submit(job, **kw):
        sent["job"] = job
        sent["kind"] = kw.get("kind", "cpu")
        return "j"

    monkeypatch.setattr(cloud, "submit", fake_submit)
    monkeypatch.setattr(cloud, "wait", fake_wait)
    monkeypatch.setattr(cloud.storage, "work_key", lambda s, e, rel: str(rel))
    monkeypatch.setattr(cloud.storage, "presign", lambda key, *a, **k: f"https://r2/{key}")
    monkeypatch.setattr(cloud.storage, "put_file", lambda p, key: (bucket / key).parent.mkdir(parents=True, exist_ok=True)
                        or shutil.copy(p, bucket / key))
    monkeypatch.setattr(cloud.storage, "download", lambda key, path, **kw: shutil.copy(bucket / key, path)
                        if (bucket / key).exists() else Path(path).write_bytes(b""))
    monkeypatch.setattr(cloud, "_file_in_cloud", lambda db, s, e, path: f"input/{Path(path).name}")

    cloud.run_chain({}, show, ep, [
        ("analyze", [cfg.pipeline_python, f"{cfg.scripts}/dubstitch.py", "analyze", "--work", str(work)]),
        ("merged", list(cloud.MERGED_CMD)),
    ], cfg, log=lambda m: None, name="match")
    assert sent["job"]["name"] == "match" and sent["kind"] == "cpu"
    names = [s["name"] for s in sent["jobs"]["steps"]]
    assert names == ["analyze", "merged"]
    assert "facemap" not in names
    shell = sent["jobs"]["steps"][1]["cmd"]
    assert shell[0] == "sh" and shell[1] == "-c"
    assert shell[2].startswith("/opt/pipeline_env/bin/python /opt/dubstudio/scripts/merged.py /work ")
    assert shell[2].endswith("> /work/merged.txt")
    assert str(tmp_path) not in shell[2]


def test_matching_visit_sends_claude_sentences_from_the_work_tar(tmp_path, monkeypatch):
    """WBT 101–109 died because the chain still pointed at /opt/scene/pipeline/claude_sentences.py."""
    show, ep = _episode(tmp_path)
    work = Path(ep["work_dir"])
    cfg = FakeCfg(tmp_path)
    (work / "config.json").write_text("{}")
    baked = tmp_path / "opt/scene/pipeline/claude_sentences.py"
    baked.parent.mkdir(parents=True)
    bucket = tmp_path / "bucket"
    sent = {}

    def fake_wait(ids, **kw):
        with tarfile.open(cloud_tar(bucket, "match", "work_in")) as t:
            sent["jobs"] = json.loads(t.extractfile("_cloud_chain.json").read())
            sent["tar"] = t.getnames()
        back = cloud_tar(bucket, "match", "work_out")
        back.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(back, "w:gz") as t:
            pass
        return {"j": {"output": {"ok": True, "rc": 0, "seconds": 1, "sent": {}}}}, {}

    monkeypatch.setattr(cloud, "submit", lambda job, **kw: sent.update(job=job) or "j")
    monkeypatch.setattr(cloud, "wait", fake_wait)
    monkeypatch.setattr(cloud.storage, "work_key", lambda s, e, rel: str(rel))
    monkeypatch.setattr(cloud.storage, "presign", lambda key, *a, **k: f"https://r2/{key}")
    monkeypatch.setattr(cloud.storage, "put_file", lambda p, key: (bucket / key).parent.mkdir(parents=True, exist_ok=True)
                        or shutil.copy(p, bucket / key))
    monkeypatch.setattr(cloud.storage, "download", lambda key, path, **kw: shutil.copy(bucket / key, path)
                        if (bucket / key).exists() else Path(path).write_bytes(b""))
    monkeypatch.setattr(cloud, "_file_in_cloud", lambda db, s, e, path: f"input/{Path(path).name}")

    cloud.run_chain({}, show, ep, [
        ("sentences_src", [cfg.pipeline_python, str(baked), "--work", str(work),
                           "--out-json", str(work / "sentences_src.json")]),
        ("analyze", [cfg.pipeline_python, f"{cfg.scripts}/dubstitch.py", "analyze", "--work", str(work)]),
    ], cfg, log=lambda m: None, name="match")
    sent_cmd = sent["jobs"]["steps"][0]["cmd"]
    joined = " ".join(sent_cmd)
    assert "/work/_app/dubstudio/pipeline/claude_sentences.py" in joined
    assert "/opt/scene/pipeline/claude_sentences.py" not in joined
    assert "_app/dubstudio/pipeline/claude_sentences.py" in sent["tar"]
    assert "_app/dubstudio/pipeline/jp_sentences.py" in sent["tar"]
    assert "_app/dubstudio/ai.py" in sent["tar"]


def test_matching_sends_the_dub_audio_that_lives_in_the_input_folder(tmp_path, monkeypatch):
    """Matching is one chain. The chain used to freeze /work/input/dub_audio/….mp3 into its command list
    before the input folder was lifted out of the tar, so analyze died with '--dub-audio missing'."""
    show, ep = _episode(tmp_path)
    work = Path(ep["work_dir"])
    audio = work / "input" / "dub_audio" / "Episode_34_Ehekrach.mp3"
    audio.parent.mkdir(parents=True)
    audio.write_bytes(b"a" * (cloud.SMALL + 8))
    (work / "config.json").write_text("{}")
    (work / "sentences_src.json").write_text("[]")
    cfg = FakeCfg(tmp_path)
    bucket = tmp_path / "bucket"
    sent = {}

    def fake_wait(ids, **kw):
        with tarfile.open(cloud_tar(bucket, "match", "work_in")) as t:
            sent["jobs"] = json.loads(t.extractfile("_cloud_chain.json").read())
            sent["tar"] = t.getnames()
        back = cloud_tar(bucket, "match", "work_out")
        back.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(back, "w:gz") as t:
            pass
        return {"j": {"output": {"ok": True, "rc": 0, "seconds": 1, "sent": {}}}}, {}

    monkeypatch.setattr(cloud, "submit", lambda job, **kw: sent.update(job) or "j")
    monkeypatch.setattr(cloud, "wait", fake_wait)
    monkeypatch.setattr(cloud.storage, "work_key", lambda s, e, rel: str(rel))
    monkeypatch.setattr(cloud.storage, "presign", lambda key, *a, **k: f"https://r2/{key}")
    monkeypatch.setattr(cloud.storage, "put_file", lambda p, key: (bucket / key).parent.mkdir(parents=True, exist_ok=True)
                        or shutil.copy(p, bucket / key))
    monkeypatch.setattr(cloud.storage, "download", lambda key, path, **kw: shutil.copy(bucket / key, path)
                        if (bucket / key).exists() else Path(path).write_bytes(b""))
    monkeypatch.setattr(cloud, "_file_in_cloud", lambda db, s, e, path: f"input/{Path(path).name}")

    cloud.run_chain({}, show, ep, [
        ("analyze", [cfg.pipeline_python, f"{cfg.scripts}/dubstitch.py", "analyze", "--work", str(work),
                     "--dub-audio", str(audio)]),
        ("merged", list(cloud.MERGED_CMD)),
    ], cfg, log=lambda m: None, name="match")
    analyze = sent["jobs"]["steps"][0]["cmd"]
    assert any(a == "/files/F0/Episode_34_Ehekrach.mp3" for a in analyze)
    assert not any("/work/input/" in a for a in analyze)
    assert sent["names"]["{F0}"] == "Episode_34_Ehekrach.mp3"
    assert not any(n.startswith("input/") for n in sent["tar"])


def test_verify_failing_one_picture_does_not_stop_the_visit(tmp_path):
    """One weak frame used to exit verify, and the chain then never made the clean master.
    Transitions reported 'no clean master' even though the render itself had succeeded."""
    import sys
    work = tmp_path / "work"
    work.mkdir()
    (work / "_cloud_chain.json").write_text(json.dumps({"steps": [
        {"name": "verify", "cmd": [sys.executable, "-c", "import sys; print('BAD FRAME'); sys.exit(1)"]},
        {"name": "bookends", "cmd": [sys.executable, "-c", "print('BOOKENDS_RAN')"]},
    ]}))
    (work / "_cloud_chain.py").write_text(cloud.CHAIN_DRIVER)
    import subprocess
    p = subprocess.run([sys.executable, str(work / "_cloud_chain.py")], cwd=str(work), capture_output=True, text=True)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "BAD FRAME" in p.stdout and "BOOKENDS_RAN" in p.stdout and "CHAIN OK" in p.stdout


def test_chain_driver_stops_after_two_resumes(tmp_path):
    """Render used to exit 3 forever when a segment mp4 never appeared (WBT 73 hours on one CPU)."""
    import subprocess, sys
    work = tmp_path / "work"
    work.mkdir()
    (work / "_cloud_chain.json").write_text(json.dumps({"steps": [
        {"name": "check", "cmd": [sys.executable, "-c", "import sys; sys.exit(3)"]},
    ]}))
    (work / "_cloud_chain.py").write_text(cloud.CHAIN_DRIVER)
    p = subprocess.run([sys.executable, str(work / "_cloud_chain.py")], cwd=str(work),
                       capture_output=True, text=True)
    assert p.returncode == 1, p.stdout + p.stderr
    assert "not finished after 3 resumes" in p.stdout


def test_chain_driver_gives_whisper_an_hour():
    """OOTS 49 mksrt_dub was killed at 900 s while still in the 0-300 s Whisper window."""
    assert 'if name in ("mksrt_dub", "mksrt_src", "words_dub", "words_src", "analyze"):' in cloud.CHAIN_DRIVER
    assert "return 3600" in cloud.CHAIN_DRIVER


def test_the_runner_sends_each_visit_as_one_chain(tmp_path, monkeypatch):
    """The cut is one CPU visit: mkdec, the sheet, the edit list, lip-sync, groups, the shot library, then captions.
    The face map is not in that list. The final check is on the render machine, after the sheet it reads."""
    from dubstudio.runner import Runner
    work = tmp_path / "work"
    work.mkdir()
    (work / "spec.py").write_text("# spec\n")
    (work / "prep.json").write_text("{}")
    (work / "decisions.json").write_text("{}")
    (work / "sentences_src.json").write_text("[]")
    log = tmp_path / "job.log"
    ctx = {"W": str(work), "scene_dir": str(work / "scene"), "library_dir": str(work / "lib"),
           "name_scene_sheet": str(tmp_path / "scene.xlsx"), "name_en_srt": str(tmp_path / "en.srt"),
           "en_srt_burn": str(tmp_path / "en.srt")}

    def job(step, jid, cmd):
        return {"id": jid, "episode_id": 1, "run": 1, "step": step, "status": "waiting",
                "log_path": str(log), "params": {"cmd": cmd, "ctx": ctx}}

    sheet = job("sheet", 1, ["{py}", "sheet"])
    by = {
        "sheet": sheet,
        "manifest": job("manifest", 2, ["{py}", "manifest"]),
        "lipsync": job("lipsync", 3, ["{py}", "lipsync"]),
        "groups": job("groups", 4, ["{py}", "groups"]),
        "library": job("library", 5, ["{py}", "library"]),
        "captions": job("captions", 6, ["{py}", "captions"]),
        "analyze": job("analyze", 7, ["{py}", "analyze"]),
        "merged": job("merged", 8, None),
    }
    sent = {}

    def fake_chain(db, show, ep, named, cfg, **kw):
        sent["name"] = kw.get("name")
        sent["steps"] = [n for n, _ in named]
        return {"ok": True, "rc": 0}

    monkeypatch.setattr(cloud, "run_chain", fake_chain)
    monkeypatch.setattr(cloud, "ai_key_allowed", lambda: True)
    runner = Runner(None)
    runner._jobs_by_step = lambda j: by
    runner._wait_for_step = lambda j, step: True
    runner._write_spec = lambda w: work / "spec.py"
    runner.episode_context = lambda eid: ({"code": "TGS", "id": 1}, {"id": 1, "number": 34, "work_dir": str(work)}, {})
    marked = []
    runner._set = lambda j, **vals: marked.append((j["step"], vals.get("status")))

    runner._run_cut(sheet)
    assert sent["name"] == "cut"
    assert sent["steps"] == ["mkdec", "sheet", "manifest", "lipsync", "groups", "library", "captions"]
    assert "facemap" not in sent["steps"]
    assert [s for s, st in marked if st == "done"] == [
        "captions", "library", "groups", "lipsync", "manifest", "sheet"]

    (work / "manifest_groups.json").write_text("{}")
    marked.clear(); sent.clear()
    runner._run_cut(sheet)
    assert sent["steps"] == ["mkdec", "sheet", "manifest", "lipsync", "groups", "library", "captions"]

    marked.clear()
    runner._run_match(by["analyze"])
    assert sent["name"] == "match" and sent["steps"] == ["analyze", "merged"]

    video = tmp_path / "src.mp4"; video.write_bytes(b"v")
    audio = tmp_path / "dub.mp3"; audio.write_bytes(b"a")
    by["proxy"] = job("proxy", 20, None)
    by["sharpness"] = job("sharpness", 21, None)
    by["translate"] = job("translate", 22, ["{py}", "translate.py"])
    runner.episode_context = lambda eid: (
        {"code": "TGS", "id": 1},
        {"id": 1, "number": 34, "work_dir": str(work)},
        {"src_video": str(video), "dub_audio": str(audio)})
    marked.clear(); sent.clear()
    runner._run_match(by["analyze"])
    assert sent["name"] == "match"
    assert sent["steps"][:2] == ["analyze", "merged"]
    assert sent["steps"].index("proxy") > sent["steps"].index("merged")
    assert "sharpness" in sent["steps"] and "translate" in sent["steps"]

    closing, jobs = runner._tail_closing(
        {"code": "TGS"}, {"number": 34},
        {"scene_sheet": job("scene_sheet", 9, None),
         "qc": job("qc", 10, ["{py}", "qc"]),
         "check": job("check", 11, ["{py}", "check"])})
    assert [n for n, _ in closing] == ["scene_sheet", "groups_review", "qc", "point_translation", "check"]
    assert [j["step"] for j in jobs] == ["scene_sheet", "qc", "check"]

    monkeypatch.setattr(cloud, "ai_key_allowed", lambda: False)
    closing, jobs = runner._tail_closing(
        {"code": "TGS"}, {"number": 34},
        {"scene_sheet": job("scene_sheet", 9, None),
         "qc": job("qc", 10, ["{py}", "qc"]),
         "check": job("check", 11, ["{py}", "check"])})
    assert [n for n, _ in closing] == ["scene_sheet", "groups_review", "point_translation", "check"]
    assert [j["step"] for j in jobs] == ["scene_sheet", "check"]


def test_lipsync_retry_sends_the_cut_visit_and_resends_sheet_if_rows_are_gone(tmp_path, monkeypatch):
    """Odyssey 129: Retry lipsync packed that step alone; the worker FileNotFoundError'd json.load."""
    from dubstudio.runner import Runner
    work = tmp_path / "work"
    work.mkdir()
    (work / "spec.py").write_text("# spec\n")
    (work / "prep.json").write_text("{}")
    (work / "decisions.json").write_text("{}")
    log = tmp_path / "job.log"
    ctx = {"W": str(work), "scene_dir": str(work / "scene"), "library_dir": str(work / "lib"),
           "name_scene_sheet": str(tmp_path / "scene.xlsx"), "name_en_srt": str(tmp_path / "en.srt"),
           "en_srt_burn": str(tmp_path / "en.srt")}

    def job(step, jid, cmd, status="waiting"):
        return {"id": jid, "episode_id": 1, "run": 1, "step": step, "status": status,
                "log_path": str(log), "params": {"cmd": cmd, "ctx": ctx}}

    lip = job("lipsync", 3, ["{py}", "lipsync"])
    by = {
        "sheet": job("sheet", 1, ["{py}", "sheet"], "done"),
        "manifest": job("manifest", 2, ["{py}", "manifest"], "done"),
        "lipsync": lip,
        "groups": job("groups", 4, ["{py}", "groups"], "waiting"),
        "library": job("library", 5, ["{py}", "library"], "waiting"),
        "captions": job("captions", 6, ["{py}", "captions"], "done"),
    }
    sent = {}

    def fake_chain(db, show, ep, named, cfg, **kw):
        sent["name"] = kw.get("name")
        sent["steps"] = [n for n, _ in named]
        return {"ok": True, "rc": 0}

    monkeypatch.setattr(cloud, "run_chain", fake_chain)
    monkeypatch.setattr(cloud, "stretch", lambda name: name == "cut")
    monkeypatch.setattr(cloud, "ai_key_allowed", lambda: True)
    monkeypatch.setattr("dubstudio.runner.storage.fetch_work_files", lambda *a, **k: 0)
    runner = Runner(None)
    runner._jobs_by_step = lambda j: by
    runner._wait_for_step = lambda j, step: True
    runner._wait_for_work_files = lambda j, rels: True
    runner._write_spec = lambda w: work / "spec.py"
    runner.episode_context = lambda eid: ({"code": "ODY", "id": 1},
                                          {"id": 1, "number": 129, "work_dir": str(work)}, {})
    runner._set = lambda j, **vals: None

    runner._run_cut(lip)
    assert sent["name"] == "cut"
    assert sent["steps"][:4] == ["mkdec", "sheet", "manifest", "lipsync"]

    (work / "rows.json").write_text("{}")
    (work / "manifest.json").write_text("{}")
    sent.clear()
    runner._run_cut(lip)
    assert sent["steps"][0] == "mkdec"
    assert "sheet" not in sent["steps"]
    assert "lipsync" in sent["steps"]

    called = {}
    runner._run_cut = lambda j: called.setdefault("id", j["id"])
    runner._run_cmd(lip)
    assert called["id"] == 3


def test_lip_merge_and_scene_edit_travel_with_the_cpu_job(tmp_path, monkeypatch):
    """Lip merge rides the lip-mesh CPU visit. Scene edit is one CPU job with this box's script, not the web process."""
    from dubstudio.runner import Runner
    work = tmp_path / "work"
    work.mkdir()
    (work / "lips_nets").mkdir()
    (work / "lips_nets" / "ranges.json").write_text("[]")
    log = tmp_path / "job.log"
    mesh = {"id": 1, "episode_id": 1, "run": 1, "step": "lip_mesh", "status": "waiting",
            "log_path": str(log), "params": {"cmd": ["{py}", "{scripts}/lipmesh.py", "--out-dir", str(work)],
                                            "ctx": {"W": str(work)}}}
    merge = {"id": 2, "episode_id": 1, "run": 1, "step": "lip_merge", "status": "waiting",
             "log_path": str(log), "params": {"cmd": ["{py}", "{scripts}/lipmerge.py", "--out", str(work)]}}
    sent = {}

    def fake_chain(db, show, ep, named, cfg, **kw):
        sent["name"] = kw.get("name")
        sent["steps"] = [n for n, _ in named]
        sent["cmds"] = [c for _, c in named]
        (work / "lips_range").write_text("{}")
        return {"ok": True, "rc": 0}

    monkeypatch.setattr(cloud, "run_chain", fake_chain)
    monkeypatch.setattr(cloud, "enabled_for", lambda step: step in ("lip_mesh", "lip_merge"))
    runner = Runner(None)
    runner._jobs_by_step = lambda j: {"lip_mesh": mesh, "lip_merge": merge}
    runner.episode_context = lambda eid: ({"code": "IMTS", "id": 1}, {"id": 1, "number": 151, "work_dir": str(work)}, {})
    runner._set = lambda j, **vals: None
    runner._run_cmd(mesh)
    assert sent["name"] == "lips" and sent["steps"] == ["lip_mesh", "lip_merge"]
    assert sent["cmds"][1][1].endswith("lipmerge.py")

    script = cloud.stage_scene(work)
    assert script.is_file() and script.name == "slowfix_edit.py"
    app = work / "_app"
    assert (app / "dubstudio" / "ai.py").is_file()
    assert (app / "dubstudio" / "timeline.py").is_file()
    assert (app / "dubstudio" / "pipeline" / "keep_grouping.py").is_file()
    assert (app / "dubstudio" / "pipeline" / "broll_policy.py").is_file()
    assert (app / "dubstudio" / "pipeline" / "who_rows.py").is_file()
    assert (app / "dubstudio" / "pipeline" / "decisions.py").is_file()
    assert (app / "dubstudio" / "pipeline" / "ai_match.py").is_file()
    assert (app / "dubstudio" / "pipeline" / "fast_trim.py").is_file()
    assert (app / "pipeline_tools" / "dubstitch.py").is_file()


def test_scene_sheet_is_a_noop_when_there_is_no_edl(tmp_path):
    """KOTU 34: render tail opened scene_manifest.edl.json after slowfix never wrote it."""
    from dubstudio.runner import Runner
    work = tmp_path / "work"
    (work / "scene").mkdir(parents=True)
    (work / "lib").mkdir()
    ctx = {"W": str(work), "scene_dir": str(work / "scene"), "library_dir": str(work / "lib"),
           "name_scene_sheet": str(tmp_path / "out.xlsx"), "name_en_srt": str(tmp_path / "en.srt")}
    cmd, dest = Runner(None)._scene_sheet_argv(
        {"params": {"ctx": ctx}}, {"code": "KOTU"}, {"number": 34, "work_dir": str(work)})
    assert dest.endswith("out.xlsx")
    assert "sceneedit_sheet.py" not in " ".join(cmd)
    assert "scene_manifest.edl.json" not in " ".join(cmd)
    assert "skipped" in " ".join(cmd)


def test_render_tail_copies_the_slowfix_sheet_instead_of_the_old_edl(tmp_path):
    """New flow never writes scene_manifest.edl.json. The rented tail used to open that path and fail
    the whole visit after the videos were already cut."""
    from dubstudio.runner import Runner
    work = tmp_path / "work"
    work.mkdir()
    xlsx = work / "scene_slowfix" / "scene_edit.xlsx"
    xlsx.parent.mkdir()
    xlsx.write_bytes(b"xlsx")
    out = tmp_path / "IMTS_ep69_scene_edit.xlsx"
    ctx = {"W": str(work), "scene_dir": str(work / "scene"), "library_dir": str(work / "lib"),
           "name_scene_sheet": str(out), "name_en_srt": str(tmp_path / "en.srt")}
    j = {"params": {"ctx": ctx}}
    cmd, dest = Runner(None)._scene_sheet_argv(j, {"code": "IMTS"}, {"number": 69, "work_dir": str(work)})
    assert dest == str(out)
    assert "sceneedit_sheet.py" not in " ".join(cmd)
    assert "scene_manifest.edl.json" not in " ".join(cmd)
    assert str(xlsx) in cmd
    runner = Runner(None)
    closing, _ = runner._tail_closing(
        {"code": "IMTS"}, {"number": 69, "work_dir": str(work)},
        {"scene_sheet": {"id": 9, "episode_id": 1, "run": 1, "step": "scene_sheet", "status": "waiting",
                         "log_path": str(tmp_path / "j.log"), "params": {"cmd": None, "ctx": ctx}},
         "qc": {"id": 10, "episode_id": 1, "run": 1, "step": "qc", "status": "waiting",
                "log_path": str(tmp_path / "j.log"), "params": {"cmd": None, "ctx": ctx}},
         "check": {"id": 11, "episode_id": 1, "run": 1, "step": "check", "status": "waiting",
                   "log_path": str(tmp_path / "j.log"), "params": {"cmd": None, "ctx": ctx}}})
    assert closing[0][0] == "scene_sheet"
    assert "scene_manifest.edl.json" not in " ".join(closing[0][1])


def test_a_file_named_only_in_config_still_travels(tmp_path):
    """`dubstitch.py manifest --work W` is the whole command -- and then `cmd_manifest` ffprobes
    `cfg["src_video"]`. The first real cloud run of it died on `could not convert string to float: ''`, which is
    ffprobe being handed a path that was never sent. Files named only in the config have to travel too."""
    show, ep = _episode(tmp_path)
    work, out = Path(ep["work_dir"]), Path(ep["output_dir"])
    video = tmp_path / "show/US/ep34.mp4"; video.parent.mkdir(parents=True); video.write_bytes(b"v" * 64)
    audio = tmp_path / "show/DE/ep34.mp3"; audio.parent.mkdir(parents=True); audio.write_bytes(b"a" * 32)
    (work / "config.json").write_text(json.dumps({
        "src_video": str(video), "dub_audio": str(audio),
        "dub_srt": f"{work}/x.srt",                  # inside the work folder: travels in the tar
        "clean_final": f"{out}/final.mp4",           # inside the output folder: same
        "models": str(tmp_path / "models"),          # a folder, not a file
        "labels": "DE,US"}))                         # not a path at all
    got = cloud._files_named_in_config(work, out, {})
    assert sorted(got.values()) == sorted([str(video), str(audio), f"{out}/final.mp4"])
    # one already on the command line is not sent twice
    got2 = cloud._files_named_in_config(work, out, {"{F0}": str(video)})
    assert sorted(got2.values()) == sorted([str(audio), f"{out}/final.mp4"])


def test_an_imported_clip_the_editor_used_is_sent_and_placed(tmp_path, monkeypatch):
    """A clip the editor dropped on the timeline is named only inside the edit list, and it is usually far
    over 1 MB, so the work tar leaves it behind. The render then looks for a path that exists only on the
    website. The clip has to travel, and the edit list the worker reads has to point at the worker's copy.
    A clip that was imported and never used stays here."""
    show, ep = _episode(tmp_path)
    work = Path(ep["work_dir"])
    used = work / "imports" / "impabc.mp4"
    small = work / "imports" / "impsmall.mp4"
    unused = work / "imports" / "impunused.mp4"
    used.parent.mkdir(parents=True)
    used.write_bytes(b"u" * (cloud.SMALL + 8))
    small.write_bytes(b"s" * 40)
    unused.write_bytes(b"n" * (cloud.SMALL + 8))
    (work / "config.json").write_text("{}")
    manifest = {
        "total_ms": 5000,
        "segments": [
            {"it_start_ms": 0, "it_end_ms": 2000, "us_start_ms": 0, "us_end_ms": 2000},
            {"it_start_ms": 2000, "it_end_ms": 3500, "us_start_ms": 100, "us_end_ms": 1600, "video": str(used)},
            {"it_start_ms": 3500, "it_end_ms": 5000, "us_start_ms": 0, "us_end_ms": 1500, "video": str(small)},
        ],
    }
    (work / "manifest_groups.json").write_text(json.dumps(manifest))
    bucket = tmp_path / "bucket"
    sent = {}

    def fake_submit(job, **kw):
        sent.update(job)
        return "j"

    def fake_wait(ids, **kw):
        with tarfile.open(cloud_tar(bucket, "render", "work_in")) as t:
            sent["manifest"] = json.loads(t.extractfile("manifest_groups.json").read())
            sent["tar_names"] = t.getnames()
        box = tmp_path / "w"; box.mkdir(exist_ok=True)
        back_m = dict(sent["manifest"])
        back_m["segments"] = [dict(s) for s in back_m["segments"]]
        (box / "manifest_groups.json").write_text(json.dumps(back_m))
        back = cloud_tar(bucket, "render", "work_out")
        back.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(back, "w:gz") as t:
            t.add(box / "manifest_groups.json", arcname="manifest_groups.json")
        return {"j": {"output": {"ok": True, "rc": 0, "seconds": 1, "sent": {"work": {"files": 1}}}}}, {}

    monkeypatch.setattr(cloud, "submit", fake_submit)
    monkeypatch.setattr(cloud, "wait", fake_wait)
    monkeypatch.setattr(cloud, "_file_in_cloud", lambda db, s, e, path: f"input/{Path(path).name}")
    monkeypatch.setattr(cloud.storage, "work_key", lambda s, e, rel: str(rel))
    monkeypatch.setattr(cloud.storage, "presign", lambda key, *a, **k: f"https://r2/{key}")
    monkeypatch.setattr(cloud.storage, "put_file", lambda p, key: (bucket / key).parent.mkdir(parents=True, exist_ok=True)
                        or shutil.copy(p, bucket / key))
    monkeypatch.setattr(cloud.storage, "download", lambda key, path, **kw: shutil.copy(bucket / key, path))

    cfg = FakeCfg(tmp_path)
    cloud.run_command({}, show, ep, "render", [cfg.pipeline_python, f"{cfg.scripts}/dubstitch.py", "render",
                                               "--work", str(work)], cfg, log=lambda m: None)

    assert list(sent["files"]) == ["{F0}"]
    assert sent["names"]["{F0}"] == "impabc.mp4"
    assert "impunused" not in json.dumps(sent["files"])
    segs = sent["manifest"]["segments"]
    assert "video" not in segs[0]
    assert segs[1]["video"] == "/files/F0/impabc.mp4"
    assert segs[2]["video"] == f"/work/imports/impsmall.mp4"
    assert "imports/impsmall.mp4" in sent["tar_names"]
    assert "imports/impabc.mp4" not in sent["tar_names"] and "imports/impunused.mp4" not in sent["tar_names"]
    # what comes back points at this machine again, so the next edit still finds the clip
    home = json.loads((work / "manifest_groups.json").read_text())
    assert home["segments"][1]["video"] == str(used)
    assert home["segments"][2]["video"] == str(small)


def test_the_video_named_in_config_is_sent_when_it_lives_in_the_input_folder(tmp_path, monkeypatch):
    """The edit list only says `--work`. It then ffprobes cfg['src_video'] and cfg['dub_audio'].
    For an uploaded episode those files live in work/input/, which is not in the tar, so the probe
    used to read nothing."""
    show, ep = _episode(tmp_path)
    work = Path(ep["work_dir"])
    video = work / "input" / "src_video" / "TGS_EPISODE_34.mp4"
    audio = work / "input" / "dub_audio" / "Episode_34_Ehekrach.mp3"
    video.parent.mkdir(parents=True)
    audio.parent.mkdir(parents=True)
    video.write_bytes(b"v" * 64)
    audio.write_bytes(b"a" * (cloud.SMALL + 8))
    (work / "config.json").write_text(json.dumps({"src_video": str(video), "dub_audio": str(audio), "labels": "DE,US"}))
    (work / "prep.json").write_text("{}")
    (work / "decisions.json").write_text("{}")
    (work / "note.txt").write_text("stays")
    bucket = tmp_path / "bucket"
    sent = {}

    def fake_wait(ids, **kw):
        with tarfile.open(cloud_tar(bucket, "cut", "work_in")) as t:
            sent["config"] = json.loads(t.extractfile("config.json").read())
            sent["tar"] = t.getnames()
        back = cloud_tar(bucket, "cut", "work_out")
        back.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(back, "w:gz") as t:
            pass
        return {"j": {"output": {"ok": True, "rc": 0, "seconds": 1, "sent": {}}}}, {}

    monkeypatch.setattr(cloud, "submit", lambda job, **kw: sent.update(job=job) or "j")
    monkeypatch.setattr(cloud, "wait", fake_wait)
    monkeypatch.setattr(cloud.storage, "work_key", lambda s, e, rel: str(rel))
    monkeypatch.setattr(cloud.storage, "presign", lambda key, *a, **k: f"https://r2/{key}")
    monkeypatch.setattr(cloud.storage, "put_file", lambda p, key: (bucket / key).parent.mkdir(parents=True, exist_ok=True)
                        or shutil.copy(p, bucket / key))
    monkeypatch.setattr(cloud.storage, "download", lambda key, path, **kw: shutil.copy(bucket / key, path)
                        if (bucket / key).exists() else Path(path).write_bytes(b""))
    monkeypatch.setattr(cloud, "_file_in_cloud", lambda db, s, e, path: f"input/{Path(path).name}")

    cfg = FakeCfg(tmp_path)
    cloud.run_chain({}, show, ep, [
        ("manifest", [cfg.pipeline_python, f"{cfg.scripts}/dubstitch.py", "manifest", "--work", str(work)]),
    ], cfg, log=lambda m: None, name="cut")
    assert sent["config"]["src_video"] == "/files/F0/TGS_EPISODE_34.mp4"
    assert sent["config"]["dub_audio"] == "/files/F1/Episode_34_Ehekrach.mp3"
    assert sent["job"]["names"]["{F0}"] == "TGS_EPISODE_34.mp4"
    assert sent["job"]["names"]["{F1}"] == "Episode_34_Ehekrach.mp3"
    assert "note.txt" in sent["tar"]
    assert not any(n.startswith("input/") for n in sent["tar"])


def test_a_path_that_merely_contains_work_or_out_is_not_mangled(tmp_path):
    """The reason this is not a text replace: `/work` is inside `/workspaces` and `/out` is inside `/output`.
    A plain replace turned the Mac's own paths into nonsense like
    `/Users/manish/conductor/<work dir>spaces/...` -- found by comparing a real cloud run's config.json."""
    pairs = [("/Users/me/conductor/workspaces/app/library/work/TGS_ep34", "/work"),
             ("/Users/me/Downloads/TGS US_DE/output/ep34", "/out")]
    conf = {
        "src_video": "/Users/me/Downloads/TGS US_DE/US/ep34.mp4",            # untouched
        "dub_srt": "/Users/me/conductor/workspaces/app/library/work/TGS_ep34/x.srt",
        "clean_final": "/Users/me/Downloads/TGS US_DE/output/ep34/final.mp4",
        "work_itself": "/Users/me/conductor/workspaces/app/library/work/TGS_ep34",
        "sibling": "/Users/me/conductor/workspaces/app/library/work/TGS_ep35/y.srt",   # a different episode
        "labels": "DE,US", "n": 7, "flag": True,
        "nested": {"list": ["/Users/me/conductor/workspaces/app/library/work/TGS_ep34/z.json", "not a path"]},
        "subs_outputs": {
            "/Users/me/Downloads/TGS US_DE/output/ep34/final_en_subs.mp4": {
                "srt": "/Users/me/Downloads/TGS US_DE/output/ep34/en.srt",
                "video": "/Users/me/Downloads/TGS US_DE/output/ep34/final.mp4",
            }
        },
    }
    there = json.loads(cloud._swap(json.dumps(conf), pairs))
    assert there["src_video"] == "/Users/me/Downloads/TGS US_DE/US/ep34.mp4"
    assert there["dub_srt"] == "/work/x.srt"
    assert there["clean_final"] == "/out/final.mp4"
    assert there["work_itself"] == "/work"
    assert there["sibling"] == "/Users/me/conductor/workspaces/app/library/work/TGS_ep35/y.srt"
    assert there["nested"]["list"] == ["/work/z.json", "not a path"]
    assert "/out/final_en_subs.mp4" in there["subs_outputs"]
    assert "/Users/me/Downloads/TGS US_DE/output/ep34/final_en_subs.mp4" not in there["subs_outputs"]
    assert there["subs_outputs"]["/out/final_en_subs.mp4"]["srt"] == "/out/en.srt"
    assert there["labels"] == "DE,US" and there["n"] == 7 and there["flag"] is True
    # and back again, exactly
    back = json.loads(cloud._swap(json.dumps(there), [(b, a) for a, b in pairs]))
    assert back == conf

    # the specific corruption: "workspaces" and "output" must survive a round trip untouched
    text = json.dumps({"a": "/Users/me/conductor/workspaces/elsewhere/f.mp4",
                       "b": "/Users/me/Downloads/TGS US_DE/output/other/f.mp4"})
    assert json.loads(cloud._swap(text, [(b, a) for a, b in pairs])) == json.loads(text)


def test_a_job_can_go_to_the_gpu_endpoint(monkeypatch):
    """Face map wants CUDA. The CPU endpoint's image has no CUDA libs, so submit/wait have to
    take a kind and hit RUNPOD_GPU_ENDPOINT, not silently reuse the CPU one."""
    seen = []

    def fake_call(path, body=None, timeout=60, kind="cpu"):
        seen.append((path, kind, (body or {}).get("input", {}).get("step")))
        if path == "/run":
            return {"id": "gpu-job"}
        if path.startswith("/status/"):
            return {"status": "COMPLETED", "output": {"ok": True, "seconds": 1}}
        if path == "/health":
            return {"workers": {}}
        return {}

    monkeypatch.setattr(cloud, "_call", fake_call)
    assert cloud.submit({"step": "command"}, kind="gpu") == "gpu-job"
    done, failed = cloud.wait(["gpu-job"], kind="gpu", poll=0)
    assert done and not failed
    assert seen[0] == ("/run", "gpu", "command")
    assert any(p.startswith("/status/") and k == "gpu" for p, k, _ in seen)


def test_skip_work_back_is_only_the_throwaway_caches():
    assert cloud.skip_work_back("segs_groups/000.mp4")
    assert cloud.skip_work_back("segs/a.mp4")
    assert cloud.skip_work_back("bookends/open.mp4")
    assert not cloud.skip_work_back("config.json")
    assert not cloud.skip_work_back("video_groups.mp4")
    assert not cloud.skip_work_back("manifest_groups.json")


def test_videos_do_not_stay_on_the_website(tmp_path):
    assert not cloud.keep_returned_on_website("video_groups.mp4", 8, kind="work")
    assert not cloud.keep_returned_on_website("final_clean.mp4", 8, kind="out")
    assert cloud.keep_returned_on_website("config.json", 20, kind="work")
    assert cloud.keep_returned_on_website("rows.json", 100, kind="work")


def test_unpack_skips_segment_caches_and_keeps_config(tmp_path):
    """TAB EP53: extractall of segs_groups after CHAIN OK filled Render. Videos stay off this disk."""
    src = tmp_path / "src"
    (src / "segs_groups" / "000.mp4").parent.mkdir(parents=True)
    (src / "segs_groups" / "000.mp4").write_bytes(b"seg")
    (src / "config.json").write_text("{}")
    (src / "video_groups.mp4").write_bytes(b"vid")
    tar = tmp_path / "back.tar.gz"
    with tarfile.open(tar, "w:gz") as t:
        t.add(src / "config.json", arcname="config.json")
        t.add(src / "video_groups.mp4", arcname="video_groups.mp4")
        t.add(src / "segs_groups", arcname="segs_groups")
    dest = tmp_path / "work"
    wrote, skipped = cloud.unpack_returned_tar(tar, dest, kind="work")
    assert (dest / "config.json").read_text() == "{}"
    assert not (dest / "video_groups.mp4").exists()
    assert not (dest / "segs_groups").exists()
    assert skipped >= 2 and wrote == 1


def test_unpack_out_does_not_land_videos(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "final_clean.mp4").write_bytes(b"final")
    tar = tmp_path / "out.tar.gz"
    with tarfile.open(tar, "w:gz") as t:
        t.add(src / "final_clean.mp4", arcname="final_clean.mp4")
    dest = tmp_path / "out"
    wrote, skipped = cloud.unpack_returned_tar(tar, dest, kind="out")
    assert wrote == 0 and skipped == 1
    assert not (dest / "final_clean.mp4").exists()


def test_unpack_keeps_the_video_when_the_r2_put_fails(tmp_path, monkeypatch):
    """IMTS DE 162: a failed park-to-R2 used to discard the only copy."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "final_de_subs.mp4").write_bytes(b"de-subs")
    tar = tmp_path / "out.tar.gz"
    with tarfile.open(tar, "w:gz") as t:
        t.add(src / "final_de_subs.mp4", arcname="final_de_subs.mp4")
    dest = tmp_path / "out"
    show = {"code": "IMTSDEUS"}
    ep = {"id": 945, "number": 162, "output_dir": str(dest), "work_dir": str(tmp_path / "work")}
    (tmp_path / "work").mkdir()
    monkeypatch.setattr(cloud.storage, "out_key", lambda s, e, n: f"out/{n}")
    monkeypatch.setattr(cloud.storage, "put_file", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("r2 down")))
    wrote, skipped = cloud.unpack_returned_tar(tar, dest, kind="out", show=show, ep=ep)
    assert skipped == 1
    assert (dest / "final_de_subs.mp4").read_bytes() == b"de-subs"


def test_the_chain_driver_drops_segment_caches_after_ok(tmp_path):
    """The driver travels with the job, so this runs on the rented machine without an image rebuild."""
    import subprocess, sys
    work = tmp_path / "work"
    work.mkdir()
    (work / "segs_groups" / "000.mp4").parent.mkdir()
    (work / "segs_groups" / "000.mp4").write_bytes(b"x")
    (work / "_cloud_chain.json").write_text(json.dumps({"steps": [
        {"name": "check", "cmd": [sys.executable, "-c", "print('CHECK_OK')"]},
    ]}))
    (work / "_cloud_chain.py").write_text(cloud.CHAIN_DRIVER)
    p = subprocess.run([sys.executable, str(work / "_cloud_chain.py")], cwd=str(work),
                       capture_output=True, text=True)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "CHAIN OK" in p.stdout and "scratch dropped" in p.stdout
    assert not (work / "segs_groups").exists()


def test_run_command_lands_outputs_before_work_and_skips_segs(tmp_path, monkeypatch):
    """After CHAIN OK the finals in /out must land even if the work tar is full of segs_groups."""
    show, ep = _episode(tmp_path)
    work, out = Path(ep["work_dir"]), Path(ep["output_dir"])
    video = tmp_path / "show/US/TGS EPISODE 34.mp4"
    video.parent.mkdir(parents=True); video.write_bytes(b"v" * 32)
    cfg = FakeCfg(tmp_path)
    (work / "config.json").write_text(json.dumps({
        "src_video": str(video), "dub_srt": f"{work}/x.srt", "clean_final": f"{out}/final.mp4"}))
    (work / "manifest_groups.json").write_text('{"segments": []}')
    bucket = tmp_path / "bucket"

    def fake_wait(ids, **kw):
        box = tmp_path / "wback"; box.mkdir()
        (box / "config.json").write_text(json.dumps({"video_out": "/work/video_groups.mp4"}))
        (box / "segs_groups" / "000.mp4").parent.mkdir(parents=True)
        (box / "segs_groups" / "000.mp4").write_bytes(b"seg" * 100)
        back = cloud_tar(bucket, "render", "work_out")
        back.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(back, "w:gz") as t:
            t.add(box / "config.json", arcname="config.json")
            t.add(box / "segs_groups", arcname="segs_groups")
        obox = tmp_path / "oback"; obox.mkdir()
        (obox / "final_clean.mp4").write_bytes(b"final")
        with tarfile.open(cloud_tar(bucket, "render", "out_out"), "w:gz") as t:
            t.add(obox / "final_clean.mp4", arcname="final_clean.mp4")
        return {"j": {"output": {"ok": True, "rc": 0, "seconds": 1,
                                 "sent": {"work": {"files": 2}, "out": {"files": 1}}}}}, {}

    monkeypatch.setattr(cloud, "submit", lambda job, **kw: "j")
    monkeypatch.setattr(cloud, "wait", fake_wait)
    monkeypatch.setattr(cloud.storage, "work_key", lambda s, e, rel: str(rel))
    monkeypatch.setattr(cloud.storage, "presign", lambda key, *a, **k: f"https://r2/{key}")
    monkeypatch.setattr(cloud.storage, "put_file", lambda p, key: (bucket / key).parent.mkdir(parents=True, exist_ok=True)
                        or shutil.copy(p, bucket / key))
    monkeypatch.setattr(cloud.storage, "download", lambda key, path, **kw: shutil.copy(bucket / key, path))
    monkeypatch.setattr(cloud, "_file_in_cloud", lambda db, s, e, path: f"input/{Path(path).name}")

    cloud.run_command({}, show, ep, "render",
                      [cfg.pipeline_python, f"{cfg.scripts}/dubstitch.py", "render", "--work", str(work)],
                      cfg, log=lambda m: None)

    assert not (out / "final_clean.mp4").exists()
    assert not (work / "segs_groups").exists()
    now = json.loads((work / "config.json").read_text())
    assert now["video_out"] == f"{work}/video_groups.mp4"


def test_unpacking_an_older_config_keeps_the_english_srt_pointer():
    """TAB EP31: scene/cut unpacked a config packed before the AI translation wrote translation.out."""
    old = json.dumps({"translation": {"out": "/out/en.srt"}, "src_video": "/work/a.mp4"})
    incoming = json.dumps({"src_video": "/work/a.mp4", "video_out": "/work/v.mp4"})
    got = json.loads(cloud._keep_local_config_keys(old, incoming))
    assert got["translation"]["out"] == "/out/en.srt"
    assert got["video_out"] == "/work/v.mp4"


def test_unpacking_keeps_the_local_source_video_path(tmp_path):
    """TAB EP15: a later visit left src_video as /files/F0/15.mp4. The next render ffprobed that
    empty path (expected 3, got 1). Keep the real file this box already has."""
    src = tmp_path / "15.mp4"
    src.write_bytes(b"v" * 32)
    old = json.dumps({"src_video": str(src), "dub_audio": "/missing.wav"})
    incoming = json.dumps({"src_video": "/files/F0/15.mp4", "video_out": "/work/v.mp4"})
    got = json.loads(cloud._keep_local_config_keys(old, incoming))
    assert got["src_video"] == str(src)
    assert got["video_out"] == "/work/v.mp4"


def test_a_second_render_finds_the_source_video_when_config_still_names_work_input(tmp_path):
    """TAB EP21/23: after the first render, config.json still said `/work/input/src_video/….mp4`.
    The tar skips input/, so the next visit probed a missing file. Match by name and send it."""
    show, ep = _episode(tmp_path)
    work = Path(ep["work_dir"])
    video = work / "input" / "src_video" / "NO_SUB_TAB_FR_EP_21.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"v" * (cloud.SMALL + 8))
    (work / "config.json").write_text(json.dumps({
        "src_video": "/work/input/src_video/NO_SUB_TAB_FR_EP_21.mp4"}))

    class DB:
        def one(self, sql, args=()):
            return {"path": str(video), "kind": "src_video", "id": 1, "r2_key": None}
        def q(self, sql, args=()):
            return [{"path": str(video), "kind": "src_video"}]

    cloud.heal_config_inputs(DB(), ep, work)
    assert json.loads((work / "config.json").read_text())["src_video"] == str(video)
    got = cloud._files_named_in_config(work, Path(ep["output_dir"]), {})
    assert str(video) in got.values()
    extra = cloud._input_asset_files(DB(), ep, {})
    assert str(video) in extra.values()
    swapped = json.loads(cloud._swap(
        json.dumps({"src_video": "/work/input/src_video/NO_SUB_TAB_FR_EP_21.mp4"}),
        [(str(work), "/work"), (str(video), "/files/F0/NO_SUB_TAB_FR_EP_21.mp4")]))
    assert swapped["src_video"] == "/files/F0/NO_SUB_TAB_FR_EP_21.mp4"
    place = cloud._media_place_list({"{F0}": str(video)}, work)
    dests = place[0]["dests"]
    assert "/files/F0/NO_SUB_TAB_FR_EP_21.mp4" in dests
    assert "/work/input/src_video/NO_SUB_TAB_FR_EP_21.mp4" in dests


def test_later_steps_require_previous_step_files():
    assert "prep.json" in cloud.required_work_files("cut")
    assert "rows.json" in cloud.required_work_files("lipsync")
    assert "manifest.json" in cloud.required_work_files("lipsync")
    assert "prep.json" in cloud.required_work_files("lipsync")
    assert "rows.json" not in cloud.required_work_files("cut")
    assert "prep.json" in cloud.required_work_files("sheet")
    assert "prep.json" in cloud.required_work_files("merged")
    assert "sentences_src.json" not in cloud.required_work_files("match")
    assert "sentences_src.json" in cloud.required_work_files("analyze")
    assert "sentences_dub.json" in cloud.required_work_files("analyze")
    assert "sentences_src.json" in cloud.produced_work_files("match")
    assert "sentences_dub.json" in cloud.produced_work_files("match")
    assert "sentences_dub.json" in cloud.required_work_files("qc")
    assert "config.json" in cloud.required_work_files("translate")
    assert "lips_nets/ranges.json" in cloud.required_work_files("facemap")
    assert "lips_nets/ranges.json" in cloud.required_work_files("lip_mesh")
    assert "prep.json" in cloud.produced_work_files("match")
    assert "lips_nets/ranges.json" in cloud.produced_work_files("lip_gpu")


def test_work_files_named_in_cmds_collects_the_dub_srt():
    work = "/work"
    cmds = [
        ("render", ["{py}", "dubstitch.py", "render", "--work", work]),
        ("subs_dub", ["{py}", "dubstitch.py", "subs", "--srt", "/work/BODDEUS_EP2_DE.srt",
                      "--out", "/out/BODDEUS_EP2_DE_final_de_subs.mp4"]),
    ]
    assert cloud.work_files_named_in_cmds(cmds, work) == ["BODDEUS_EP2_DE.srt"]


def test_ensure_work_refuses_to_send_without_the_dub_srt(tmp_path, monkeypatch):
    """Retry of the render tail used to pack without BODDEUS_EP2_DE.srt and die after the cut."""
    show, ep = _episode(tmp_path)
    monkeypatch.setattr(cloud.storage, "configured", lambda: False)
    work = Path(ep["work_dir"])
    (work / "config.json").write_text("{}")
    (work / "manifest_groups.json").write_text("{}")
    with pytest.raises(RuntimeError, match="BODDEUS_EP2_DE.srt"):
        cloud.ensure_work_for_cloud(show, ep, "episode_cpu", log=lambda m: None,
                                    extra=["BODDEUS_EP2_DE.srt"])
    monkeypatch.setattr(cloud.storage, "configured", lambda: True)
    monkeypatch.setattr(cloud, "work_or_out_in_cloud", lambda *a, **k: True)
    cloud.ensure_work_for_cloud(show, ep, "episode_cpu", log=lambda m: None,
                                extra=["BODDEUS_EP2_DE.srt"])
    assert not (work / "BODDEUS_EP2_DE.srt").exists()


def test_previous_step_srt_is_a_signed_get_not_a_tar_member(tmp_path):
    """Packing must not copy the dub SRT onto Render. The CPU GETs it from R2."""
    work = tmp_path / "work"
    work.mkdir()
    (work / "config.json").write_text("{}")
    (work / "BODDEUS_EP2_DE.srt").write_text("1\n")
    rels = [p.as_posix() for p in cloud._work_tar_relpaths(work, "episode_cpu")]
    assert "BODDEUS_EP2_DE.srt" not in rels
    assert "config.json" in rels
    cmd = ["{py}", "subs", "--srt", "{WORK}/BODDEUS_EP2_DE.srt", "--out", "{OUT}/x.mp4"]
    out, files = cloud._send_large_work_files(cmd, work, {})
    assert any(str(p).endswith("BODDEUS_EP2_DE.srt") for p in files.values())
    assert all(not a.endswith(".srt") for a in out)


def test_config_sentences_srt_is_a_signed_get_even_when_small_and_local(tmp_path):
    """Check opens cfg['dub_srt'] (*_sentences.srt). Fetch may copy it onto Render; the tar still
    skips .srt, so packing must attach a GET or the CPU FileNotFound (BOD ep2)."""
    show, ep = _episode(tmp_path)
    work, out = Path(ep["work_dir"]), Path(ep["output_dir"])
    sent = work / "BODDEUS_EP2_DE_sentences.srt"
    sent.write_text("1\n00:00:00,000 --> 00:00:01,000\nHi\n")
    burn = work / "BODDEUS_EP2_DE.srt"
    burn.write_text("1\n")
    (work / "config.json").write_text(json.dumps({
        "dub_srt": str(sent), "src_srt": str(work / "BODDEUS_EP2_EN_sentences.srt"),
        "src_video": str(work / "input" / "src_video" / "ep.mp4"),
    }))
    assert cloud.work_files_named_in_config(work) == [
        "BODDEUS_EP2_DE_sentences.srt", "BODDEUS_EP2_EN_sentences.srt"]
    extra = cloud._files_named_in_config(work, out, {})
    assert str(sent) in extra.values()
    rels = [p.as_posix() for p in cloud._work_tar_relpaths(work, "episode_cpu")]
    assert "BODDEUS_EP2_DE_sentences.srt" not in rels
    dests = cloud._media_place_list(extra, work, out)
    assert any("/work/BODDEUS_EP2_DE_sentences.srt" in (d.get("dests") or []) for d in dests)


def test_work_srt_names_from_profile_even_without_config(tmp_path):
    """mksrt writes {SHOW}_EP{N}_{DE,EN}.srt and *_sentences.srt. Those names must be known
    before config.json lists them, so the CPU can PUT them the moment that step finishes."""
    show = {"code": "BODDEUS", "profile": {
        "file_prefix": "{SHOW}_EP{N}_{D}", "labels": "DE,US", "dub_label": "DE", "src_lang": "en",
    }}
    ep = {"id": 5184, "number": 2, "work_dir": str(tmp_path / "w"), "output_dir": str(tmp_path / "o")}
    (tmp_path / "w").mkdir()
    names = cloud._work_srt_names(show, ep)
    for want in ("BODDEUS_EP2_DE.srt", "BODDEUS_EP2_DE_sentences.srt",
                 "BODDEUS_EP2_EN.srt", "BODDEUS_EP2_EN_sentences.srt"):
        assert want in names
    assert "BODDEUS_EP2_DE_english_google.srt" not in names


def test_chain_driver_puts_srts_after_each_step():
    """JSON used to ride in work_sync; SRTs stayed on the rented disk and vanished on a later fail."""
    assert 'n.endswith(".srt")' in cloud.CHAIN_DRIVER
    assert "srt_puts" in cloud.CHAIN_DRIVER
    assert "SRT PUT" in cloud.CHAIN_DRIVER
    assert "push_work()" in cloud.CHAIN_DRIVER


def test_episode_cpu_chain_carries_srt_put_urls(tmp_path, monkeypatch):
    """The chain JSON that travels with the job must include signed PUTs for the mksrt SRTs."""
    work = tmp_path / "work/BOD_ep2"
    out = tmp_path / "out/ep2"
    work.mkdir(parents=True)
    out.mkdir(parents=True)
    (work / "config.json").write_text("{}")
    (work / "manifest_groups.json").write_text("{}")
    show = {"code": "BODDEUS", "profile": {
        "file_prefix": "{SHOW}_EP{N}_{D}", "labels": "DE,US", "dub_label": "DE", "src_lang": "en",
    }}
    ep = {"id": 5184, "number": 2, "work_dir": str(work), "output_dir": str(out)}
    cfg = FakeCfg(tmp_path)
    bucket = tmp_path / "bucket"
    sent = {}

    def fake_wait(ids, **kw):
        with tarfile.open(cloud_tar(bucket, "episode_cpu", "work_in")) as t:
            sent["jobs"] = json.loads(t.extractfile("_cloud_chain.json").read())
        back = cloud_tar(bucket, "episode_cpu", "work_out")
        back.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(back, "w:gz") as t:
            pass
        return {"j": {"output": {"ok": True, "rc": 0, "seconds": 1, "sent": {}}}}, {}

    monkeypatch.setattr(cloud, "submit", lambda *a, **k: "j")
    monkeypatch.setattr(cloud, "wait", fake_wait)
    monkeypatch.setattr(cloud.storage, "work_key", lambda s, e, rel: str(rel))
    monkeypatch.setattr(cloud.storage, "presign", lambda key, *a, **k: f"https://r2/{key}")
    monkeypatch.setattr(cloud.storage, "put_file", lambda p, key: (bucket / key).parent.mkdir(parents=True, exist_ok=True)
                        or shutil.copy(p, bucket / key))
    monkeypatch.setattr(cloud, "_file_in_cloud", lambda db, s, e, path: f"input/{Path(path).name}")
    (cfg.scripts).mkdir(parents=True, exist_ok=True)
    (cfg.scripts / "dubstitch.py").write_text("# stub\n")
    cloud.run_chain({}, show, ep, [
        ("mksrt_dub", [cfg.pipeline_python, str(cfg.scripts / "dubstitch.py"), "mksrt", "--work", str(work)]),
    ], cfg, log=lambda m: None, name="episode_cpu")
    puts = sent["jobs"].get("srt_puts") or {}
    assert "BODDEUS_EP2_DE.srt" in puts
    assert "BODDEUS_EP2_DE_sentences.srt" in puts
    assert puts["BODDEUS_EP2_DE.srt"].startswith("https://r2/")
    assert sent["jobs"].get("work_sync_put")


def test_ensure_work_refuses_to_send_without_config(tmp_path, monkeypatch):
    """Wrong data: empty work dir and no R2 files. Fail this step; do not pack a tar and do not Process again."""
    show, ep = _episode(tmp_path)
    monkeypatch.setattr(cloud.storage, "configured", lambda: False)
    with pytest.raises(RuntimeError, match="cannot send render_tail"):
        cloud.ensure_work_for_cloud(show, ep, "render_tail", log=lambda m: None)
    (Path(ep["work_dir"]) / "config.json").write_text("{}")
    with pytest.raises(RuntimeError, match="manifest_groups"):
        cloud.ensure_work_for_cloud(show, ep, "render", log=lambda m: None)
    (Path(ep["work_dir"]) / "manifest_groups.json").write_text("{}")
    cloud.ensure_work_for_cloud(show, ep, "render", log=lambda m: None)


def test_config_video_is_sent_even_when_it_is_only_in_r2(tmp_path):
    """Render reads src_video from config. If fetch skipped the master, still attach a GET for the worker."""
    show, ep = _episode(tmp_path)
    work = Path(ep["work_dir"])
    gone = work / "input" / "src_video" / "ep34.mp4"
    (work / "config.json").write_text(json.dumps({"src_video": str(gone), "dub_audio": str(work / "input" / "dub_audio" / "ep.mp3")}))
    extra = cloud._files_named_in_config(work, Path(ep["output_dir"]), {})
    assert str(gone) in extra.values()
    assert any(str(p).endswith(".mp3") for p in extra.values())


def test_check_packs_out_masters_that_live_only_in_r2(tmp_path):
    """KOTU 34: retry-check ran on a rented box. Mapping/SRT were there; clean + subs were only in R2."""
    show, ep = _episode(tmp_path)
    work, out = Path(ep["work_dir"]), Path(ep["output_dir"])
    clean = out / "KOTUDEUS_EP34_IT_final_clean.mp4"
    de = out / "KOTUDEUS_EP34_IT_final_de_subs.mp4"
    en = out / "KOTUDEUS_EP34_IT_final_en_subs.mp4"
    srt = out / "KOTUDEUS_EP34_IT_english_google.srt"
    srt.write_text("1\n")
    (work / "config.json").write_text(json.dumps({
        "clean_final": str(clean),
        "subs_outputs": {str(de): {"srt": str(srt)}, str(en): {"srt": str(srt)}},
        "translation": {"out": str(srt)},
    }))
    extra = cloud._files_named_in_config(work, out, {})
    paths = set(extra.values())
    assert str(clean) in paths
    assert str(de) in paths
    assert str(en) in paths
    assert str(srt) not in paths


def test_check_gets_mapping_xlsx_from_r2_when_render_disk_is_empty(tmp_path):
    """IMTS DE-US 80: mapping lives in R2 /out; Render disk was cleaned so the xlsx was not GET."""
    show, ep = _episode(tmp_path)
    work, out = Path(ep["work_dir"]), Path(ep["output_dir"])
    sheet = out / "imtsdeus_ep80_de_us_mapping.xlsx"
    (work / "config.json").write_text(json.dumps({"sheet_out": str(sheet)}))
    extra = cloud._files_named_in_config(work, out, {})
    assert str(sheet) in extra.values()


def test_heal_config_masters_uses_preset_names_when_out_is_empty(tmp_path):
    """IMTS DE-US 80 after disk cleanup: no local SRT, still point check at the R2 mapping name."""
    show, ep = _episode(tmp_path)
    show["profile"] = {"labels": "DE,US", "dub_label": "DE", "file_prefix": "{SHOW}_EP{N}_{D}",
                       "mapping_name": "{show}_ep{N}_{d}_{s}_mapping.xlsx"}
    show["code"] = "IMTSDEUS"
    ep["number"] = 80
    work, out = Path(ep["work_dir"]), Path(ep["output_dir"])
    (work / "config.json").write_text("{}")
    cloud.heal_config_masters(show, ep, work, out)
    cfg = json.loads((work / "config.json").read_text())
    assert cfg["sheet_out"].endswith("imtsdeus_ep80_de_us_mapping.xlsx")
    assert cfg["groups_review"].endswith("imtsdeus_ep80_de_us_mapping.xlsx")
    extra = cloud._files_named_in_config(work, out, {})
    assert any(str(p).endswith("imtsdeus_ep80_de_us_mapping.xlsx") for p in extra.values())


def test_heal_config_masters_points_check_at_r2_out_names(tmp_path):
    """KOTU 34: SRT/mapping on disk, masters only in R2, config had no clean_final."""
    show, ep = _episode(tmp_path)
    work, out = Path(ep["work_dir"]), Path(ep["output_dir"])
    (out / "KOTUDEUS_EP34_IT_english_google.srt").write_text("1\n")
    (out / "kotudeus_ep34_de_us_mapping.xlsx").write_bytes(b"PK")
    (work / "config.json").write_text("{}")
    cloud.heal_config_masters(show, ep, work, out)
    cfg = json.loads((work / "config.json").read_text())
    assert cfg["clean_final"].endswith("KOTUDEUS_EP34_IT_final_clean.mp4")
    keys = list(cfg["subs_outputs"])
    assert any(k.endswith("KOTUDEUS_EP34_IT_final_de_subs.mp4") for k in keys)
    assert any(k.endswith("KOTUDEUS_EP34_IT_final_en_subs.mp4") for k in keys)
    extra = cloud._files_named_in_config(work, out, {})
    paths = set(extra.values())
    assert any(str(p).endswith("final_clean.mp4") for p in paths)
    assert any(str(p).endswith("final_de_subs.mp4") for p in paths)
    place = cloud._media_place_list(
        {"{F0}": str(out / "KOTUDEUS_EP34_IT_final_clean.mp4")}, work, out)
    assert "/out/KOTUDEUS_EP34_IT_final_clean.mp4" in place[0]["dests"]


def test_input_assets_presign_r2_when_the_master_is_gone_from_this_box(tmp_path):
    """IMTS IT-DE 23/35: dynsrt on Render ffprobed a missing master. Cloud jobs send the R2 object."""
    show, ep = _episode(tmp_path)
    gone = Path(ep["work_dir"]) / "input" / "src_video" / "NO SUB IMTS PGC DE EP 23 R1.mp4"

    class DB:
        def q(self, sql, args=()):
            return [{"path": str(gone), "r2_key": "shows/IMTSITDE/ep23/input/src_video.mp4"}]

    extra = cloud._input_asset_files(DB(), ep, {})
    assert str(gone) in extra.values()

    class DB2:
        def q(self, sql, args=()):
            return [{"path": str(gone), "r2_key": None}]

    extra2 = cloud._input_asset_files(DB2(), ep, {})
    assert str(gone) in extra2.values()


def test_heal_config_inputs_rewrites_a_worker_source_path(tmp_path):
    src = tmp_path / "input.mp4"
    src.write_bytes(b"v" * 32)
    work = tmp_path / "work"
    work.mkdir()
    (work / "config.json").write_text(json.dumps({"src_video": "/files/F0/15.mp4"}))

    class DB:
        def one(self, sql, args=()):
            return {"path": str(src)} if args[1] == "src_video" else None

    cloud.heal_config_inputs(DB(), {"id": 19}, work)
    assert json.loads((work / "config.json").read_text())["src_video"] == str(src)


def test_heal_config_points_at_the_asset_even_when_the_master_is_not_on_this_box(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "config.json").write_text(json.dumps({"src_video": "/files/F0/15.mp4",
                                                  "dub_audio": "/files/F1/gone.mp3"}))
    gone = tmp_path / "shows" / "Episode 103 - Die Hoellenscene.mp3"

    class DB:
        def one(self, sql, args=()):
            if args[1] == "src_video":
                return {"path": str(tmp_path / "missing.mp4")}
            return {"path": str(gone)}

    cloud.heal_config_inputs(DB(), {"id": 103}, work)
    now = json.loads((work / "config.json").read_text())
    assert now["src_video"].endswith("missing.mp4")
    assert now["dub_audio"] == str(gone)


def test_run_command_lands_outputs_even_when_check_failed(tmp_path, monkeypatch):
    """A failed check used to raise before downloading /out, so EP31's videos never landed."""
    show, ep = _episode(tmp_path)
    work, out = Path(ep["work_dir"]), Path(ep["output_dir"])
    video = tmp_path / "show/US/TGS EPISODE 34.mp4"
    video.parent.mkdir(parents=True); video.write_bytes(b"v" * 32)
    cfg = FakeCfg(tmp_path)
    (work / "config.json").write_text(json.dumps({
        "src_video": str(video), "translation": {"out": f"{out}/en.srt"}}))
    (work / "manifest_groups.json").write_text('{"segments": []}')
    bucket = tmp_path / "bucket"

    def fake_wait(ids, **kw):
        back = cloud_tar(bucket, "render", "out_out")
        back.parent.mkdir(parents=True, exist_ok=True)
        obox = tmp_path / "oback"; obox.mkdir()
        (obox / "final_clean.mp4").write_bytes(b"final")
        with tarfile.open(back, "w:gz") as t:
            t.add(obox / "final_clean.mp4", arcname="final_clean.mp4")
        return {"j": {"output": {"ok": False, "rc": 1, "log": "FINAL CHECK FAILED: translated SRT missing",
                                 "sent": {"out": {"files": 1}}}}}, {}

    monkeypatch.setattr(cloud, "submit", lambda job, **kw: "j")
    monkeypatch.setattr(cloud, "wait", fake_wait)
    monkeypatch.setattr(cloud.storage, "work_key", lambda s, e, rel: str(rel))
    monkeypatch.setattr(cloud.storage, "presign", lambda key, *a, **k: f"https://r2/{key}")
    monkeypatch.setattr(cloud.storage, "put_file", lambda p, key: (bucket / key).parent.mkdir(parents=True, exist_ok=True)
                        or shutil.copy(p, bucket / key))
    monkeypatch.setattr(cloud.storage, "download", lambda key, path, **kw: shutil.copy(bucket / key, path))
    monkeypatch.setattr(cloud, "_file_in_cloud", lambda db, s, e, path: f"input/{Path(path).name}")

    with pytest.raises(RuntimeError, match="translated SRT missing"):
        cloud.run_command({}, show, ep, "render",
                          [cfg.pipeline_python, f"{cfg.scripts}/dubstitch.py", "render", "--work", str(work)],
                          cfg, log=lambda m: None)
    assert not (out / "final_clean.mp4").exists()


def test_run_command_retries_once_after_a_worker_500(tmp_path, monkeypatch):
    """Scene edit often dies in 1 min on urllib HTTP 500 while the worker GETs the work tar. Lip scan
    already retries; this visit used to fail the episode immediately."""
    show, ep = _episode(tmp_path)
    work = Path(ep["work_dir"])
    (work / "note.txt").write_text("hi")
    bucket = tmp_path / "bucket"
    waits = []

    def fake_wait(ids, **kw):
        waits.append(ids[0])
        if len(waits) == 1:
            return {}, {ids[0]: '{"error_type": "<class \'urllib.error.HTTPError\'>", '
                                 '"error_message": "HTTP Error 500: Internal Server Error"}'}
        back = cloud_tar(bucket, "scene_edit", "work_out")
        back.parent.mkdir(parents=True, exist_ok=True)
        box = tmp_path / "wback"; box.mkdir()
        (box / "scene.json").write_text("{}")
        with tarfile.open(back, "w:gz") as t:
            t.add(box / "scene.json", arcname="scene.json")
        return {ids[0]: {"output": {"ok": True, "rc": 0, "seconds": 2,
                                    "sent": {"work": {"files": 1}}}}}, {}

    monkeypatch.setattr(cloud, "submit", lambda job, **kw: f"j{len(waits)}")
    monkeypatch.setattr(cloud, "wait", fake_wait)
    monkeypatch.setattr(cloud.storage, "work_key", lambda s, e, rel: str(rel))
    monkeypatch.setattr(cloud.storage, "presign", lambda key, *a, **k: f"https://r2/{key}")
    monkeypatch.setattr(cloud.storage, "put_file", lambda p, key: (bucket / key).parent.mkdir(parents=True, exist_ok=True)
                        or shutil.copy(p, bucket / key))
    monkeypatch.setattr(cloud.storage, "download", lambda key, path, **kw: shutil.copy(bucket / key, path))

    cfg = FakeCfg(tmp_path)
    res = cloud.run_command({}, show, ep, "scene_edit", [cfg.pipeline_python, "slowfix_edit.py"],
                            cfg, log=lambda m: None, retry_wait=0)
    assert len(waits) == 2
    assert res["ok"] and (work / "scene.json").read_text() == "{}"


def test_run_command_keeps_sending_when_idle_workers_ignore_the_queue(tmp_path, monkeypatch):
    """RunPod can ignore IN_QUEUE while boxes sit idle. Cancelling that ticket is fine; failing the
    episode after one retry is not — keep sending until a worker takes it."""
    show, ep = _episode(tmp_path)
    work = Path(ep["work_dir"])
    (work / "note.txt").write_text("hi")
    bucket = tmp_path / "bucket"
    waits = []

    def fake_wait(ids, **kw):
        waits.append(ids[0])
        if len(waits) < 3:
            return {}, {ids[0]: "idle workers ignored the queue"}
        back = cloud_tar(bucket, "match", "work_out")
        back.parent.mkdir(parents=True, exist_ok=True)
        box = tmp_path / "wback"; box.mkdir()
        (box / "prep.json").write_text("{}")
        with tarfile.open(back, "w:gz") as t:
            t.add(box / "prep.json", arcname="prep.json")
        return {ids[0]: {"output": {"ok": True, "rc": 0, "seconds": 2,
                                    "sent": {"work": {"files": 1}}}}}, {}

    monkeypatch.setattr(cloud, "submit", lambda job, **kw: f"j{len(waits)}")
    monkeypatch.setattr(cloud, "wait", fake_wait)
    monkeypatch.setattr(cloud.storage, "work_key", lambda s, e, rel: str(rel))
    monkeypatch.setattr(cloud.storage, "presign", lambda key, *a, **k: f"https://r2/{key}")
    monkeypatch.setattr(cloud.storage, "put_file", lambda p, key: (bucket / key).parent.mkdir(parents=True, exist_ok=True)
                        or shutil.copy(p, bucket / key))
    monkeypatch.setattr(cloud.storage, "download", lambda key, path, **kw: shutil.copy(bucket / key, path))

    cfg = FakeCfg(tmp_path)
    res = cloud.run_command({}, show, ep, "match", [cfg.pipeline_python, "mksrt.py"],
                            cfg, log=lambda m: None, retry_wait=0)
    assert len(waits) == 3
    assert res["ok"] and (work / "prep.json").read_text() == "{}"


def test_check_finds_the_english_srt_next_to_the_sheet(tmp_path):
    """The pointer can be missing; the file from AI translate is still next to the mapping sheet."""
    import importlib.util
    script = Path(__file__).resolve().parents[1] / "pipeline_tools" / "dubstitch.py"
    spec = importlib.util.spec_from_file_location("dubstitch_ep31", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    out = tmp_path / "out"
    out.mkdir()
    srt = out / "TABPGCIT_EP31_IT_english_google.srt"
    srt.write_text("1\n")
    work = tmp_path / "work"; work.mkdir()
    found = mod._find_translated_srt(str(work), {"sheet_out": str(out / "mapping.xlsx")})
    assert found == str(srt)


def test_check_finds_the_mapping_sheet_next_to_the_videos(tmp_path):
    """TAB EP29: config still named /out/..._mapping.xlsx after unpack; the file is next to the masters."""
    import importlib.util
    script = Path(__file__).resolve().parents[1] / "pipeline_tools" / "dubstitch.py"
    spec = importlib.util.spec_from_file_location("dubstitch_map", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    out = tmp_path / "out"
    out.mkdir()
    sheet = out / "tabpgcit_ep29_it_fr_mapping.xlsx"
    sheet.write_bytes(b"x")
    found = mod._find_sidecar_xlsx(str(tmp_path / "work"), {"clean_final": str(out / "clean.mp4")},
                                   "*_mapping.xlsx")
    assert found == str(sheet)


def test_check_uses_qc_sheet_when_scene_edit_workbook_was_never_written(tmp_path):
    """WBT 75-82: videos+mapping+qc in /out; no scene_edit.xlsx. Check still needs a review workbook."""
    import importlib.util
    script = Path(__file__).resolve().parents[1] / "pipeline_tools" / "dubstitch.py"
    spec = importlib.util.spec_from_file_location("dubstitch_wbt_qc", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    out = tmp_path / "out"
    out.mkdir()
    qc = out / "wbtdeus_ep75_qc.xlsx"
    qc.write_bytes(b"PK")
    found = mod._find_sidecar_xlsx(str(tmp_path / "work"), {"clean_final": str(out / "clean.mp4")},
                                   "*scene_edit*.xlsx", "*dynamic_groups_review*.xlsx",
                                   "*_qc.xlsx", "*_mapping.xlsx")
    assert found == str(qc)


def test_check_finds_subtitle_videos_when_subs_outputs_keys_still_say_out(tmp_path):
    """IMTS EP69/70: the videos landed next to the clean master, but config keys stayed `/out/...`."""
    import importlib.util
    script = Path(__file__).resolve().parents[1] / "pipeline_tools" / "dubstitch.py"
    spec = importlib.util.spec_from_file_location("dubstitch_imts", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    out = tmp_path / "out"
    out.mkdir()
    clean = out / "IMTSDEUS_EP69_IT_final_clean.mp4"; clean.write_bytes(b"c")
    de = out / "IMTSDEUS_EP69_IT_final_de_subs.mp4"; de.write_bytes(b"d")
    en = out / "IMTSDEUS_EP69_IT_final_en_subs.mp4"; en.write_bytes(b"e")
    cfg = {
        "clean_final": str(clean),
        "sheet_out": str(out / "mapping.xlsx"),
        "subs_outputs": {
            "/out/IMTSDEUS_EP69_IT_final_de_subs.mp4": {"srt": "/out/de.srt"},
            "/out/IMTSDEUS_EP69_IT_final_en_subs.mp4": {"srt": "/out/en.srt"},
        },
    }
    assert mod._heal_subs_outputs(cfg)
    assert cfg["subs_outputs"][str(de)]["srt"] == "/out/de.srt"
    assert cfg["subs_outputs"][str(en)]["srt"] == "/out/en.srt"
    assert "/out/IMTSDEUS_EP69_IT_final_en_subs.mp4" not in cfg["subs_outputs"]


def test_work_file_already_in_r2_is_a_link_not_a_download(monkeypatch):
    """The CPU GETs prep.json. This website must not download the work folder to pack."""
    from dubstudio import cloud
    show = {"code": "BODDEUS", "id": 1}
    ep = {"id": 9, "number": 14, "work_dir": "/tmp/does-not-exist-bod14"}
    monkeypatch.setattr(cloud.storage, "configured", lambda: True)
    monkeypatch.setattr(cloud.storage, "head", lambda key: {"size": 10} if key.endswith(("prep.json", "config.json")) else None)
    monkeypatch.setattr(cloud.storage, "presign", lambda key, seconds=3600, method="GET": f"https://r2/{key}")
    got = []
    monkeypatch.setattr(cloud.storage, "download", lambda key, dest: got.append(key))
    monkeypatch.setattr(cloud.storage, "fetch_work_files", lambda *a, **k: (_ for _ in ()).throw(AssertionError("fetched")))
    monkeypatch.setattr(cloud, "required_work_files", lambda name: ["config.json", "prep.json"])
    logs = []
    cloud.ensure_work_for_cloud(show, ep, "episode_cpu", log=logs.append, extra=())
    places = cloud.r2_work_places(show, ep)
    assert any(p["dests"] == ["/work/prep.json"] and p["url"].startswith("https://r2/") for p in places)
    assert got == [] or all(str(k).endswith("config.json") for k in got)


def test_episode_cpu_posts_without_unpacking_old_tars(monkeypatch):
    from dubstudio import cloud
    show = {"code": "BODDEUS", "id": 1}
    ep = {"id": 14, "number": 14, "work_dir": "/tmp/does-not-exist-bod14b"}
    monkeypatch.setattr(cloud.storage, "configured", lambda: True)
    monkeypatch.setattr(cloud.storage, "head", lambda key: None)
    monkeypatch.setattr(cloud.storage, "presign", lambda key, seconds=3600, method="GET": "https://r2/x")
    monkeypatch.setattr(cloud, "required_work_files", lambda name: ["manifest_groups.json"])
    monkeypatch.setattr(cloud.storage, "fetch_work_files", lambda *a, **k: (_ for _ in ()).throw(AssertionError("unpacked")))
    cloud.ensure_work_for_cloud(show, ep, "episode_cpu", log=lambda m: None)


def test_retry_translate_downloads_the_real_srt(monkeypatch):
    """A retry is a new machine. Translate must GET the dub SRT the last visit uploaded."""
    from dubstudio import cloud
    monkey_heads = {"k/BODDEUS_EP73_DE.srt": {"size": 1400}}

    def head(key):
        return monkey_heads.get(key)

    monkeypatch.setattr(cloud.storage, "work_key", lambda show, ep, rel: f"k/{rel}")
    monkeypatch.setattr(cloud.storage, "head", head)
    action, key = cloud.resolve_chain_media(
        {"code": "BODDEUS"}, {"number": 73}, "BODDEUS_EP73_DE.srt", ["translate", "render"])
    assert action == "get"
    assert key == "k/BODDEUS_EP73_DE.srt"


def test_retry_does_not_sign_a_file_the_previous_step_never_uploaded(monkeypatch):
    from dubstudio import cloud
    monkeypatch.setattr(cloud.storage, "work_key", lambda show, ep, rel: f"k/{rel}")
    monkeypatch.setattr(cloud.storage, "head", lambda key: None)
    action, key = cloud.resolve_chain_media(
        {"code": "BODDEUS"}, {"number": 73}, "BODDEUS_EP73_DE.srt", ["translate"])
    assert action == "missing"
    assert key is None


def test_empty_upload_is_not_a_download_link(monkeypatch):
    """HEAD of a 0-byte object used to become a presigned link that GET 404'd."""
    from dubstudio import cloud
    def head(key):
        if key.endswith("work_sync.tar.gz"):
            return {"size": 800}
        return {"size": 0}
    monkeypatch.setattr(cloud.storage, "work_key", lambda show, ep, rel: f"k/{rel}")
    monkeypatch.setattr(cloud.storage, "head", head)
    action, key = cloud.resolve_chain_media(
        {"code": "BODDEUS"}, {"number": 73}, "BODDEUS_EP73_DE.srt", ["translate"])
    assert action == "sync"
    assert key == "k/work_sync.tar.gz"


def test_same_visit_writes_the_srt_on_the_work_disk(monkeypatch):
    from dubstudio import cloud
    monkeypatch.setattr(cloud.storage, "work_key", lambda show, ep, rel: f"k/{rel}")
    monkeypatch.setattr(cloud.storage, "head", lambda key: None)
    action, key = cloud.resolve_chain_media(
        {"code": "BODDEUS"}, {"number": 73}, "BODDEUS_EP73_DE.srt", ["mksrt_dub"])
    assert action == "work"
    assert key is None


def test_each_step_opens_a_previous_file_only_when_it_is_really_there(monkeypatch):
    """Translate, sharpness, subs, and the render tail all retry onto an empty disk.

    A file is /work only when an earlier step of this same job writes it.
    A download is only a real R2 object. Anything else is missing, for every step.
    """
    from dubstudio import cloud
    store = {}

    def head(key):
        return store.get(key)

    monkeypatch.setattr(cloud.storage, "work_key", lambda show, ep, rel: f"k/{rel}")
    monkeypatch.setattr(cloud.storage, "head", head)
    show, ep = {"code": "BODDEUS"}, {"number": 73}

    def decide(rel, earlier):
        return cloud.resolve_chain_media(show, ep, rel, earlier)[0]

    # Same job writes the file before the reader. Nothing is in R2 yet.
    assert decide("BODDEUS_EP73_DE.srt", ["mksrt_dub"]) == "work"
    assert decide("BODDEUS_EP73_EN.srt", ["mksrt_src"]) == "work"
    assert decide("BODDEUS_EP73_DE_sentences.srt", ["sentences_dub"]) == "work"
    assert decide("BODDEUS_EP73_EN_sentences.srt", ["sentences_src"]) == "work"
    assert decide("proxy_540.mp4", ["proxy"]) == "work"
    assert decide("clean_noglow.mp4", ["bookends"]) == "work"
    assert decide("video_groups.mp4", ["render"]) == "work"
    # An old R2 copy must not hide the file this job is about to write.
    store["k/BODDEUS_EP73_DE.srt"] = {"size": 900}
    assert decide("BODDEUS_EP73_DE.srt", ["mksrt_dub", "translate"]) == "work"
    store.clear()
    # Retry from the reader only. The previous step uploaded the real object.
    for rel in ("BODDEUS_EP73_DE.srt", "BODDEUS_EP73_EN.srt", "proxy_540.mp4",
                "clean_noglow.mp4", "video_groups.mp4"):
        store[f"k/{rel}"] = {"size": 2000}
        assert decide(rel, ["translate", "sharpness", "subs_dub", "transitions"]) == "get"
    store.clear()
    # Retry, loose file missing, last visit's tar is there.
    store["k/work_sync.tar.gz"] = {"size": 4000}
    assert decide("BODDEUS_EP73_DE.srt", ["translate"]) == "sync"
    # The tar does not contain the proxy. Sharpness must not be told it does.
    assert decide("proxy_540.mp4", ["sharpness"]) == "missing"
    assert decide("clean_noglow.mp4", ["subs_dub"]) == "missing"
    store["k/proxy_540.mp4"] = {"size": 5_000_000}
    assert decide("proxy_540.mp4", ["sharpness"]) == "get"
    store.clear()
    # Retry and nothing was uploaded. Do not invent a link.
    assert decide("BODDEUS_EP73_DE.srt", ["translate"]) == "missing"
    assert decide("proxy_540.mp4", ["sharpness", "transitions", "subs_dub"]) == "missing"
    assert decide("clean_noglow.mp4", ["subs_dub"]) == "missing"
    # Words and sentences are their own writers, same as Whisper.
    assert decide("BODDEUS_EP73_DE.srt", ["words_dub"]) == "work"
    assert decide("BODDEUS_EP73_EN.srt", ["words_src"]) == "work"


def test_chain_driver_unpacks_the_previous_work_tar():
    from dubstudio import cloud
    assert "def pull_saved_work():" in cloud.CHAIN_DRIVER
    assert 'jobs.get("work_sync_get")' in cloud.CHAIN_DRIVER
    assert "pull_saved_work()" in cloud.CHAIN_DRIVER
    assert "LOOSE PUT" in cloud.CHAIN_DRIVER
    assert 'jobs.get("loose_puts")' in cloud.CHAIN_DRIVER


def test_a_missing_srt_stays_on_the_work_path():
    """Translate opened /files/F0/DE.srt. The dub SRT is written on the CPU at /work."""
    from dubstudio import cloud
    work = "/app/output/library/work/BODDEUS_ep74"
    path = work + "/BODDEUS_EP74_DE.srt"
    assert cloud._work_path_this_visit_writes(path, work) == "/work/BODDEUS_EP74_DE.srt"
    assert cloud._work_path_this_visit_writes(work + "/proxy_540.mp4", work) == "/work/proxy_540.mp4"


def test_facemap_pack_skips_a_missing_dub_srt():
    """BOD 91: GPU pack died on sentences.srt which the face map does not open."""
    from pathlib import Path
    from dubstudio import cloud
    srt = Path("/app/output/library/work/BODDEUS_ep91/BODDEUS_EP91_DE_sentences.srt")
    assert cloud._missing_get_is_fatal("facemap", srt) is False
    assert cloud._missing_get_is_fatal("episode_cpu", srt) is False
    assert cloud._missing_get_is_fatal("check", srt) is True
    assert cloud._missing_get_is_fatal("mksrt_dub", srt) is True
    video = Path("/app/output/library/work/BODDEUS_ep91/input/src_video/ep.mp4")
    assert cloud._missing_get_is_fatal("facemap", video) is True


def test_heal_finds_masters_when_config_never_got_bookends_paths(tmp_path):
    """BOD skip-bookends: check looked for bookends `clean_final` and 0 subs_outputs."""
    import importlib.util
    script = Path(__file__).resolve().parents[1] / "pipeline_tools" / "dubstitch.py"
    spec = importlib.util.spec_from_file_location("dubstitch_bod_check", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    work = tmp_path / "work"
    work.mkdir()
    clean = work / "BODDEUS_EP47_DE_final_clean.mp4"
    de = work / "BODDEUS_EP47_DE_final_de_subs.mp4"
    clean.write_bytes(b"c")
    de.write_bytes(b"d")
    cfg = {"clean_final": "", "subs_outputs": {}}
    assert mod._heal_subs_outputs(cfg, str(work))
    assert cfg["clean_final"] == str(clean)
    assert str(de) in cfg["subs_outputs"]


def test_a_missing_work_video_is_not_signed_for_get(tmp_path, monkeypatch):
    """clipstry EP4: config still named video_out after a failed render. Do not sign a key R2 does not have."""
    show, ep = _episode(tmp_path)
    gone = Path(ep["work_dir"]) / "video_groups.mp4"
    monkeypatch.setattr(cloud.storage, "head", lambda k: None)
    with pytest.raises(FileNotFoundError, match="gone"):
        cloud._file_in_cloud(None, show, ep, gone)


def test_a_work_video_in_r2_is_used_when_this_box_has_no_copy(tmp_path, monkeypatch):
    show, ep = _episode(tmp_path)
    gone = Path(ep["work_dir"]) / "video_groups.mp4"
    monkeypatch.setattr(cloud.storage, "head",
                        lambda k: {"size": 9} if str(k).endswith("video_groups.mp4") else None)
    assert cloud._file_in_cloud(None, show, ep, gone).endswith("video_groups.mp4")


def test_a_missing_python_file_fails_before_the_rented_machine(tmp_path, monkeypatch):
    """Do not send a visit whose command names a .py that is not in the work tar (WBT 101 sharpness)."""
    show, ep = _episode(tmp_path)
    work = Path(ep["work_dir"])
    (work / "note.txt").write_text("x")
    cfg = FakeCfg(tmp_path)
    monkeypatch.setattr(cloud, "submit", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not send")))
    monkeypatch.setattr(cloud.storage, "work_key", lambda s, e, rel: str(rel))
    monkeypatch.setattr(cloud.storage, "presign", lambda key, *a, **k: f"https://r2/{key}")
    monkeypatch.setattr(cloud.storage, "put_file", lambda p, key: None)
    monkeypatch.setattr(cloud, "_file_in_cloud", lambda db, s, e, path: f"input/{Path(path).name}")
    with pytest.raises(RuntimeError, match="not packed"):
        cloud.run_chain({}, show, ep, [
            ("sharpness", [cfg.pipeline_python, str(work / "_app" / "dubstudio" / "sharpness_tool.py"),
                           "--out", str(work / "sharpness.json")]),
        ], cfg, log=lambda m: None, name="match")


def test_matching_chain_packs_sharpness_tool(tmp_path, monkeypatch):
    show, ep = _episode(tmp_path)
    work = Path(ep["work_dir"])
    cloud.stage_sharpness_tool(work)
    cloud.stage_translate_fallback(work)
    cfg = FakeCfg(tmp_path)
    bucket = tmp_path / "bucket"
    sent = {}

    def fake_wait(ids, **kw):
        with tarfile.open(cloud_tar(bucket, "match", "work_in")) as t:
            sent["names"] = t.getnames()
            sent["jobs"] = json.loads(t.extractfile("_cloud_chain.json").read())
        back = cloud_tar(bucket, "match", "work_out")
        back.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(back, "w:gz") as t:
            pass
        return {"j": {"output": {"ok": True, "rc": 0, "seconds": 1, "sent": {}}}}, {}

    monkeypatch.setattr(cloud, "submit", lambda *a, **k: "j")
    monkeypatch.setattr(cloud, "wait", fake_wait)
    monkeypatch.setattr(cloud.storage, "work_key", lambda s, e, rel: str(rel))
    monkeypatch.setattr(cloud.storage, "presign", lambda key, *a, **k: f"https://r2/{key}")
    monkeypatch.setattr(cloud.storage, "put_file", lambda p, key: (bucket / key).parent.mkdir(parents=True, exist_ok=True)
                        or shutil.copy(p, bucket / key))
    monkeypatch.setattr(cloud, "_file_in_cloud", lambda db, s, e, path: f"input/{Path(path).name}")
    tool = work / "_app" / "dubstudio" / "sharpness_tool.py"
    cloud.run_chain({}, show, ep, [
        ("sharpness", [cfg.pipeline_python, str(tool), "--out", str(work / "sharpness.json")]),
        ("translate", [cfg.pipeline_python, str(work / "_app" / "dubstudio" / "pipeline" / "translate_visit.py")]),
    ], cfg, log=lambda m: None, name="match")
    assert any(n.endswith("sharpness_tool.py") for n in sent["names"])
    sharp_cmd = " ".join(sent["jobs"]["steps"][0]["cmd"])
    assert "/work/_app/dubstudio/sharpness_tool.py" in sharp_cmd
    assert str(tmp_path) not in sharp_cmd
    assert "sharpness_tool.py" in sent["jobs"]["steps"][0]["cmd"][1] or "/work/_app" in sharp_cmd


def test_render_tail_packs_qc_final(tmp_path, monkeypatch):
    """WBT 101 QC used /opt/scene/pipeline/qc_final.py, which still shadows overlap() with a float."""
    show, ep = _episode(tmp_path)
    work = Path(ep["work_dir"])
    cfg = FakeCfg(tmp_path)
    bucket = tmp_path / "bucket"
    sent = {}

    def fake_wait(ids, **kw):
        with tarfile.open(cloud_tar(bucket, "render_tail", "work_in")) as t:
            sent["names"] = t.getnames()
            sent["jobs"] = json.loads(t.extractfile("_cloud_chain.json").read())
        back = cloud_tar(bucket, "render_tail", "work_out")
        back.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(back, "w:gz") as t:
            pass
        return {"j": {"output": {"ok": True, "rc": 0, "seconds": 1, "sent": {}}}}, {}

    monkeypatch.setattr(cloud, "submit", lambda *a, **k: "j")
    monkeypatch.setattr(cloud, "wait", fake_wait)
    monkeypatch.setattr(cloud.storage, "work_key", lambda s, e, rel: str(rel))
    monkeypatch.setattr(cloud.storage, "presign", lambda key, *a, **k: f"https://r2/{key}")
    monkeypatch.setattr(cloud.storage, "put_file", lambda p, key: (bucket / key).parent.mkdir(parents=True, exist_ok=True)
                        or shutil.copy(p, bucket / key))
    monkeypatch.setattr(cloud, "_file_in_cloud", lambda db, s, e, path: f"input/{Path(path).name}")
    (work / "note.txt").write_text("x")
    (work / "config.json").write_text("{}")
    (work / "manifest_groups.json").write_text('{"segments": []}')
    (work / "sentences_dub.json").write_text('{"sentences": []}')
    cloud.run_chain({}, show, ep, [
        ("qc", [cfg.pipeline_python, str(cfg.scene_dir / "qc_final.py"), "--work", str(work)]),
    ], cfg, log=lambda m: None, name="render_tail")
    assert any(n.endswith("qc_final.py") for n in sent["names"])
    cmd = " ".join(sent["jobs"]["steps"][0]["cmd"])
    assert "/work/_app/dubstudio/pipeline/qc_final.py" in cmd
    assert "/opt/scene/pipeline/qc_final.py" not in cmd


def test_visit_can_close_needs_chain_ok_and_r2_masters(monkeypatch):
    show, ep = {"code": "ODYSSEYUSDEWOSUBS"}, {"id": 2952, "number": 53}
    monkeypatch.setattr(cloud.storage, "masters_missing_from_cloud", lambda s, e: ["clean"])
    assert cloud.visit_can_close(show, ep, "CHAIN OK\n") is False
    monkeypatch.setattr(cloud.storage, "masters_missing_from_cloud", lambda s, e: [])
    assert cloud.visit_can_close(show, ep, "still rendering") is False
    assert cloud.visit_can_close(show, ep, "FINAL CHECK PASSED\nCHAIN OK\n") is True
    assert cloud.visit_can_close(
        show, ep, "FINAL CHECK FAILED: no clean master / only 0 subtitled videos, expected 1") is True
    assert cloud.empty_machine_check_fail(
        "FINAL CHECK FAILED: streams ['video'], 1000 ms vs clean 2000 ms") is False


def test_truncated_work_tar_after_chain_ok_does_not_rent_again(tmp_path, monkeypatch):
    """Odyssey DE 93: worker PUT masters, then work tar ended early. Must close, not send another CPU."""
    show, ep = _episode(tmp_path)
    work, out = Path(ep["work_dir"]), Path(ep["output_dir"])
    video = tmp_path / "show/US/ep.mp4"
    video.parent.mkdir(parents=True); video.write_bytes(b"v" * 32)
    cfg = FakeCfg(tmp_path)
    (work / "config.json").write_text(json.dumps({
        "src_video": str(video), "dub_srt": f"{work}/x.srt", "clean_final": f"{out}/final.mp4"}))
    (work / "manifest_groups.json").write_text('{"segments": []}')
    bucket = tmp_path / "bucket"
    notes = []

    def fake_wait(ids, **kw):
        bad = cloud_tar(bucket, "render_tail", "work_out")
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_bytes(b"not-a-tar")
        obox = tmp_path / "oback"; obox.mkdir()
        (obox / "final_clean.mp4").write_bytes(b"final")
        with tarfile.open(cloud_tar(bucket, "render_tail", "out_out"), "w:gz") as t:
            t.add(obox / "final_clean.mp4", arcname="final_clean.mp4")
        return {"j": {"output": {"ok": True, "rc": 0, "seconds": 1, "log": "FINAL CHECK PASSED\nCHAIN OK\n",
                                 "sent": {"work": {"files": 2, "bytes": 12}, "out": {"files": 1}}}}}, {}

    monkeypatch.setattr(cloud, "submit", lambda job, **kw: "j")
    monkeypatch.setattr(cloud, "wait", fake_wait)
    monkeypatch.setattr(cloud.storage, "work_key", lambda s, e, rel: str(rel))
    monkeypatch.setattr(cloud.storage, "presign", lambda key, *a, **k: f"https://r2/{key}")
    monkeypatch.setattr(cloud.storage, "put_file", lambda p, key: (bucket / key).parent.mkdir(parents=True, exist_ok=True)
                        or shutil.copy(p, bucket / key))
    monkeypatch.setattr(cloud.storage, "download", lambda key, path, **kw: shutil.copy(bucket / key, path))
    monkeypatch.setattr(cloud, "_file_in_cloud", lambda db, s, e, path: f"input/{Path(path).name}")
    monkeypatch.setattr(cloud.storage, "masters_missing_from_cloud", lambda s, e: [])
    monkeypatch.setattr(cloud.storage, "drop_render_scratch", lambda *a, **k: None)
    monkeypatch.setattr(cloud.storage, "publish_outputs", lambda *a, **k: None)
    monkeypatch.setattr(cloud, "_maybe_free_disk", lambda *a, **k: None)
    monkeypatch.setattr(cloud.storage, "free_disk", lambda *a, **k: {"freed": 0})

    res = cloud.run_command({}, show, ep, "render_tail",
                            [cfg.pipeline_python, f"{cfg.scripts}/dubstitch.py", "render", "--work", str(work)],
                            cfg, log=notes.append)
    assert res.get("ok") is True
    joined = "\n".join(str(m) for m in notes)
    assert "not renting again" in joined
    assert "CHAIN OK" in joined


def test_account_usage_reads_runpod_balance(monkeypatch):
    """The sidebar badge is prepaid balance + boxes running, not a daily cap."""
    import json, io
    cloud._account_memo = (0.0, None)
    monkeypatch.setenv("RUNPOD_API_KEY", "k")
    monkeypatch.setattr(cloud, "health_cached", lambda kind="cpu", ttl=5: {
        "workers": {"running": 3 if kind == "cpu" else 1, "idle": 2, "throttled": 0}})

    payload = json.dumps({
        "data": {"myself": {"clientBalance": 41.2, "currentSpendPerHr": 1.05, "clientLifetimeSpend": 880.0}}
    }).encode()
    monkeypatch.setattr(cloud.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(payload))
    got = cloud.account_usage(ttl=0)
    assert got["balance"] == 41.2 and got["spend_per_hr"] == 1.05
    assert got["cpu"]["running"] == 3 and got["gpu"]["running"] == 1


def test_lip_scan_defer_wait_returns_job_ids(tmp_path, monkeypatch, ep):
    show, episode = ep
    FakeCloud(tmp_path / "bucket").install(monkeypatch)
    res = cloud.lip_scan({}, show, episode, duration_s=30.0, n_pieces=2, log=lambda m: None, defer_wait=True)
    assert res["pending"] is True
    assert res["watch"]["mode"] == "lip_scan"
    assert len(res["watch"]["ids"]) == 2
    assert not (Path(episode["work_dir"]) / "lips_nets" / "ranges.json").exists()


def test_lip_scan_tick_closes_when_ranges_are_already_on_disk(tmp_path, ep):
    show, episode = ep
    nets = Path(episode["work_dir"]) / "lips_nets"
    nets.mkdir()
    (nets / "ranges.json").write_text("[[0.0, 15.0]]")
    (nets / "range_0_15.json").write_text("{}")
    out = cloud.lip_scan_tick(show, episode, {"n_pieces": 1, "ids": ["old"]})
    assert out.get("ok") and out["files"] == 1


def test_step_wait_message_counts_lip_machines():
    assert cloud.step_wait_message("0 of 8 pieces", {"on_machine": 8, "waiting": 0, "done": 0, "total": 8}) == \
        "0 of 8 pieces: 8 on a machine"
    assert cloud.step_wait_message("0 of 8 pieces", {"on_machine": 0, "waiting": 8}) == \
        "0 of 8 pieces: waiting for a free machine"


def test_lip_scan_tick_resends_queued_piece_when_cpus_idle(tmp_path, ep, monkeypatch):
    show, episode = ep
    monkeypatch.setattr(cloud, "open_idle_count", lambda kind="cpu": 5)
    monkeypatch.setattr(cloud, "snapshot_jobs", lambda ids, kind="cpu": {
        "done": {}, "failed": {}, "pending": ["q"], "on_machine": 0, "waiting": 1,
        "on_machine_ids": [], "waiting_ids": ["q"]})
    sent = []
    monkeypatch.setattr(cloud, "submit", lambda *a, **k: sent.append("new") or "new")
    monkeypatch.setattr(cloud.storage, "presign", lambda *a, **k: "u")
    monkeypatch.setattr(cloud.storage, "work_key", lambda *a, **k: "k")
    watch = {"n_pieces": 8, "ids": ["q"], "send": "s", "video_key": "v",
             "pieces": {"q": {"i": 7, "ranges": [[105, 120]], "ok": "k"}},
             "collected": ["a", "b", "c", "d", "e", "f", "g"]}
    out = cloud.lip_scan_tick(show, episode, watch, log=lambda m: None)
    assert out.get("pending") and sent == ["new"]
    assert "q" not in (out["watch"]["ids"] or [])


def test_lip_scan_tick_resends_silent_last_piece(tmp_path, ep, monkeypatch):
    """Odyssey 202: 7 of 8 done, last piece IN_PROGRESS for hours with no finish."""
    import time
    show, episode = ep
    monkeypatch.setattr(cloud, "open_idle_count", lambda kind="cpu": 0)
    monkeypatch.setattr(cloud, "snapshot_jobs", lambda ids, kind="cpu": {
        "done": {}, "failed": {}, "pending": ["last"], "on_machine": 1, "waiting": 0,
        "on_machine_ids": ["last"], "waiting_ids": []})
    sent = []
    monkeypatch.setattr(cloud, "submit", lambda *a, **k: sent.append("new") or "new")
    monkeypatch.setattr(cloud.storage, "presign", lambda *a, **k: "u")
    monkeypatch.setattr(cloud.storage, "work_key", lambda *a, **k: "k")
    old = time.time() - 5000
    watch = {"n_pieces": 8, "ids": ["last"], "send": "s", "video_key": "v", "t0": old,
             "in_progress_since": old,
             "pieces": {"last": {"i": 7, "ranges": [[105, 120]], "ok": "k"}},
             "collected": ["a", "b", "c", "d", "e", "f", "g"]}
    out = cloud.lip_scan_tick(show, episode, watch, log=lambda m: None)
    assert out.get("pending") and sent == ["new"]


def test_lip_scan_tick_stops_after_piece_try_cap(tmp_path, ep, monkeypatch):
    """BTR FR 122/127: s3fd crash was resent forever; 0 of 8 for hours."""
    show, episode = ep
    reason = ' det), "s3fd", 2, 1, 540, None, timing=T)'
    ids = [f"j{i}" for i in range(8)]
    monkeypatch.setattr(cloud, "open_idle_count", lambda kind="cpu": 0)
    monkeypatch.setattr(cloud, "snapshot_jobs", lambda ids, kind="cpu": {
        "done": {}, "failed": {i: reason for i in ids}, "pending": [], "on_machine": 0, "waiting": 0,
        "on_machine_ids": [], "waiting_ids": []})
    sent = []
    monkeypatch.setattr(cloud, "submit", lambda *a, **k: sent.append(1) or "new")
    watch = {"n_pieces": 8, "ids": ids, "piece_tries": {str(i): 3 for i in range(8)},
             "pieces": {f"j{i}": {"i": i, "ranges": [[i * 15, i * 15 + 15]], "ok": "k"} for i in range(8)}}
    with pytest.raises(RuntimeError, match="kept failing"):
        cloud.lip_scan_tick(show, episode, watch, log=lambda m: None)
    assert not sent


def test_ghost_on_machine_when_that_farm_has_no_in_progress(monkeypatch):
    monkeypatch.setattr(cloud, "health_cached", lambda kind="cpu", ttl=5: {
        "workers": {"idle": 6, "running": 1}, "jobs": {"inQueue": 0, "inProgress": 0}})
    assert cloud.ghost_wait_for_machine("this step: on a machine", "cpu") is True
    monkeypatch.setattr(cloud, "health_cached", lambda kind="cpu", ttl=5: {
        "workers": {"idle": 5, "running": 31}, "jobs": {"inQueue": 0, "inProgress": 17}})
    assert cloud.ghost_wait_for_machine(
        "0 of 8 pieces: 1 on a machine, 7 waiting for a free machine", "cpu") is False


def test_lip_scan_tick_does_not_resubmit_empty_audio_crash(tmp_path, ep, monkeypatch):
    """BTR FR 122/127: empty mfcc used to crash; retry the piece after the scan can pad that slice."""
    show, episode = ep
    reason = 'IndexError: index 0 is out of bounds for axis 0 with size 0'
    monkeypatch.setattr(cloud, "open_idle_count", lambda kind="cpu": 0)
    monkeypatch.setattr(cloud, "snapshot_jobs", lambda ids, kind="cpu": {
        "done": {}, "failed": {i: reason for i in ids}, "pending": [], "on_machine": 0, "waiting": 0})
    sent = []
    monkeypatch.setattr(cloud, "submit", lambda *a, **k: sent.append(1) or "new")
    monkeypatch.setattr(cloud.storage, "presign", lambda *a, **k: "https://r2/x")
    monkeypatch.setattr(cloud.storage, "work_key", lambda show, ep, rel: str(rel))
    monkeypatch.setattr(cloud.storage, "put_file", lambda *a, **k: None)
    monkeypatch.setattr(cloud, "lip_script_inputs", lambda *a, **k: {})
    watch = {"n_pieces": 8, "ids": [f"j{i}" for i in range(8)], "video_key": "input/video.mp4", "send": "s",
             "pieces": {f"j{i}": {"i": i, "ranges": [[i * 15, i * 15 + 15]], "ok": "k"} for i in range(8)}}
    out = cloud.lip_scan_tick(show, episode, watch, log=lambda m: None)
    assert sent
    assert out.get("pending") is True


def test_whisper_writes_the_sentences_srt_that_words_reads_first(monkeypatch):
    """ROTB FR 8: words_src reads EN_sentences.srt before sentences_src runs.

    mksrt.py writes <base>_sentences.srt, so a fresh visit must open it on /work,
    not raise because R2 has no copy yet."""
    from dubstudio import cloud
    monkeypatch.setattr(cloud.storage, "work_key", lambda show, ep, rel: f"k/{rel}")
    monkeypatch.setattr(cloud.storage, "head", lambda key: None)
    for rel, earlier in (("ROTBFRUS_EP8_EN_sentences.srt", ["mksrt_dub", "mksrt_src", "proxy"]),
                         ("BODDEUS_EP73_DE_sentences.srt", ["mksrt_dub"])):
        assert cloud.resolve_chain_media({"code": "X"}, {"number": 8}, rel, earlier)[0] == "work"
    # A retry of words alone still needs the earlier upload.
    assert cloud.resolve_chain_media(
        {"code": "X"}, {"number": 8}, "ROTBFRUS_EP8_EN_sentences.srt", ["words_src"])[0] == "missing"


def test_proxy_writes_the_editor_dub_preview_on_the_work_disk(monkeypatch):
    """The second proxy ffmpeg writes dub_preview.m4a. Its output must map to /work, or ffmpeg fails."""
    from dubstudio import cloud
    monkeypatch.setattr(cloud.storage, "work_key", lambda show, ep, rel: f"k/{rel}")
    monkeypatch.setattr(cloud.storage, "head", lambda key: None)
    assert cloud.resolve_chain_media(
        {"code": "BODDEUS"}, {"number": 80}, "dub_preview.m4a", ["mksrt_dub", "mksrt_src", "proxy"])[0] == "work"
