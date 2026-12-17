"""Cleanup GPU orchestration: subtitle-platform-* only; never stop keep-1; no Mac inpaint on Start."""
from dubstudio.cleanup import gpu_pod, orchestrate


def test_create_refuses_other_names():
    try:
        orchestrate.create_l40s("dubstudio-face-gpu")
        raise SystemExit("must refuse non cleanup names")
    except orchestrate.OrchestrateError as e:
        assert "refusing" in str(e)


def test_keep_1_is_never_in_stop_list():
    assert orchestrate.KEEP in orchestrate.NEVER_STOP
    assert orchestrate.KEEP.startswith(gpu_pod.ALLOWED_PREFIX)


def test_list_filters_to_cleanup_prefix(monkeypatch):
    monkeypatch.setattr(orchestrate, "graphql", lambda *a, **k: {"myself": {"pods": [
        {"id": "1", "name": "dubstudio-face-gpu", "desiredStatus": "RUNNING", "runtime": {"ports": []}},
        {"id": "2", "name": "subtitle-platform-keep-1", "desiredStatus": "RUNNING",
         "machine": {"gpuDisplayName": "L40S"},
         "runtime": {"ports": [{"ip": "1.2.3.4", "isIpPublic": True, "privatePort": 22, "publicPort": 22}]}},
    ]}})
    rows = orchestrate.list_cleanup_pods()
    assert [r["name"] for r in rows] == ["subtitle-platform-keep-1"]
    assert rows[0]["keep"] is True


def test_ensure_reuses_running_keep_1(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrate, "list_cleanup_pods", lambda: [{
        "id": "abc", "name": "subtitle-platform-keep-1", "status": "RUNNING", "keep": True,
        "gpu": "L40S", "ports": [{"ip": "10.0.0.1", "port": 2222}],
    }])
    monkeypatch.setattr(orchestrate, "_ssh_ready", lambda *a, **k: True)
    monkeypatch.setattr("dubstudio.envfile.write", lambda *a, **k: None)
    monkeypatch.setenv("CLEANUP_GPU_KEY", str(tmp_path / "k"))
    (tmp_path / "k").write_text("x")
    monkeypatch.setattr(gpu_pod, "assert_safe", lambda *a, **k: None)
    out = orchestrate.ensure(create=True, max_new=1)
    assert out["created"] is False
    assert out["action"] == "reused"


def test_ensure_does_not_create_when_max_new_zero(monkeypatch):
    monkeypatch.setattr(orchestrate, "list_cleanup_pods", lambda: [])
    try:
        orchestrate.ensure(create=True, max_new=0)
        raise SystemExit("must not create")
    except orchestrate.OrchestrateError as e:
        assert "no subtitle-platform" in str(e)


def test_job_slug_drops_spaces_so_mkdir_does_not_see_flags():
    from dubstudio.cleanup.gpu_run import job_slug
    s = job_slug("kotu us -ep127-c7")
    assert " " not in s
    assert not s.startswith("-")
    assert "ep127" in s


def test_gpu_run_uses_codex_native_worker_not_720():
    from dubstudio.cleanup import gpu_run
    assert gpu_run.WORKER.name == "motion_worker.py"
    assert gpu_run.INFER == gpu_run.WORKER
    assert gpu_run.WORKER.read_text().count("720") == 0
    crop = gpu_run.covering_crop([[0, 594, 1080, 991]], 1080, 1080, context=26)
    assert crop == [0, 568, 1080, 512]
    assert crop[2] % 1 == 0 and crop[0] == 0


def test_minimax_ready_needs_python_and_ready_file(monkeypatch):
    monkeypatch.setattr("dubstudio.cleanup.gpu_pod.materialize_key", lambda: "/tmp/k")
    monkeypatch.setattr(orchestrate.subprocess, "run", lambda *a, **k: type("R", (), {"returncode": 0, "stdout": "NEED\n"})())
    assert orchestrate.minimax_ready({
        "name": "subtitle-platform-auto-1", "ports": [{"ip": "1.2.3.4", "port": 22}],
    }) is False
    monkeypatch.setattr(orchestrate.subprocess, "run", lambda *a, **k: type("R", (), {"returncode": 0, "stdout": "READY\n"})())
    assert orchestrate.minimax_ready({
        "name": "subtitle-platform-auto-1", "ports": [{"ip": "1.2.3.4", "port": 22}],
    }) is True


def test_create_uses_baked_minimax_image(monkeypatch):
    seen = {}

    def fake_gql(query, variables=None, **k):
        seen.update(variables["in"])
        return {"podFindAndDeployOnDemand": {"id": "p1", "name": variables["in"]["name"], "desiredStatus": "RUNNING"}}

    monkeypatch.delenv("CLEANUP_GPU_IMAGE", raising=False)
    monkeypatch.setattr(orchestrate, "graphql", fake_gql)
    orchestrate.create_l40s("subtitle-platform-auto-x")
    assert seen["imageName"] == "sameer27488/dubstudio-worker:cleanup-minimax"
    assert orchestrate.SETUP.is_file()


def test_bootstrap_skips_when_ready(monkeypatch):
    monkeypatch.setattr(orchestrate, "list_cleanup_pods", lambda: [])
    monkeypatch.setattr("dubstudio.cleanup.gpu_pod.materialize_key", lambda: "/tmp/k")
    monkeypatch.setattr(orchestrate.subprocess, "run", lambda *a, **k: type("R", (), {"returncode": 0, "stdout": "READY\n"})())
    out = orchestrate.bootstrap_minimax({
        "name": "subtitle-platform-auto-1", "id": "x",
        "ports": [{"ip": "1.2.3.4", "port": 22}],
    })
    assert out["action"] == "already"


def test_start_cleanup_refuses_when_gpu_cannot_attach(env, monkeypatch):
    from dubstudio.cleanup.engine import run_episode
    try:
        run_episode("/no.mp4", env["tmp"], source_id="a", cleaned_id="b", use_gpu=False, allow_local=False)
        raise SystemExit("mac inpaint must be refused")
    except RuntimeError as e:
        assert "will not clean this video on the Mac" in str(e)
