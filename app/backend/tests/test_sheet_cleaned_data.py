"""A "cleaned data" column in the show sheet: the data is kept with the episode and the render uses it."""
import csv
import json
import shutil
import subprocess
import types
from pathlib import Path

import pytest

from dubstudio import cloud, linksheet, runner as runner_mod, storage
from dubstudio.cleanup import attach, geometry as G
from dubstudio.runner import Runner


def _geo(n=50, **k):
    return {**G.geometry_from_boxes([[20, 120, 140, 150]] * n, source_id="S", cleaned_id="C", width=160, height=160,
                                    fps_num=25, shots=[0] * n), **k}


def _sheet(tmp_path, header, *rows):
    p = tmp_path / "s.csv"
    with p.open("w", newline="") as f:
        csv.writer(f).writerows([header, *rows])
    return linksheet.parse_sheet(p)


def test_the_column_is_read_and_may_be_empty(tmp_path):
    a, b = _sheet(tmp_path, ["ep", "Video", "Audio", "Script", "Cleaned data"],
                  [1, "https://v/1", "https://a/1", "https://s/1", "https://d/1"], [2, "https://v/2", "https://a/2", "https://s/2", ""])
    assert a["clean"] == "https://d/1" and a["video"] == "https://v/1"
    assert "clean" not in b


def test_a_sheet_with_both_videos_uses_the_cleaned_one_only_with_its_data(tmp_path):
    a, b = _sheet(tmp_path, ["episode", "source video", "audio", "script", "cleaned_video", "cleanup_data"],
                  [1, "https://v/1", "https://a/1", "https://s/1", "https://c/1", "https://d/1"],
                  [2, "https://v/2", "https://a/2", "https://s/2", "https://c/2", ""])
    assert a["video"] == "https://c/1" and b["video"] == "https://v/2"


def test_old_titles_still_mean_the_same():
    assert [linksheet._header_name(x) for x in ("Source video", "Clean audio", "Script (docx)", "ep")] == ["video", "audio", "script", "number"]
    assert linksheet._header_map(["ep", "Cleaned video", "audio", "script"])["video"] == 1


@pytest.fixture
def imp(env, monkeypatch, tmp_path):
    import dubstudio.main as main
    c = env["client"]
    show = c.post("/api/shows", json={"name": "W", "code": "SHOW", "folder": str(env["show"]), "preset": "NEW",
                                      "profile": {"dub_lang": "es", "src_lang": "en"}}).json()
    ep = c.post(f"/api/shows/{show['id']}/episodes", json={"number": 616}).json()
    db = main.db()
    files = tmp_path / "files"; files.mkdir()
    subprocess.check_call(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x160:rate=25:duration=2", "-f", "lavfi",
                           "-i", "sine=duration=2", "-pix_fmt", "yuv420p", "-shortest", str(files / "Ep 616.mp4")])
    subprocess.check_call(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=duration=2", str(files / "dub.mp3")])
    (files / "s.txt").write_text("hola")
    names = {"src_video": "Ep 616.mp4", "dub_audio": "dub.mp3", "dub_script": "s.txt", "clean_data": "geometry.json"}

    def fetch(url, dest, kind):
        Path(dest).mkdir(parents=True, exist_ok=True)
        return Path(shutil.copy(files / names[kind], Path(dest) / names[kind]))
    monkeypatch.setattr(linksheet, "fetch", fetch)
    monkeypatch.setattr(runner_mod.time, "sleep", lambda s: None)
    r = Runner.__new__(Runner)
    r.db, r._link_import_threads, r.wake = db, {}, types.SimpleNamespace(set=lambda: None)
    sent = []
    r.submit = sent.append

    def run(text, url="https://d/1"):
        (files / "geometry.json").write_text(text)
        i = db.insert("link_imports", show_id=show["id"], episode_id=ep["id"], number=616, src_url="v", audio_url="a", script_url="s",
                      clean_url=url, status="running", message="", created=runner_mod.now())
        r._run_link_import(i)
        return db.one("SELECT * FROM link_imports WHERE id=?", (i,))
    show, ep = db.one("SELECT * FROM shows WHERE id=?", (show["id"],)), db.one("SELECT * FROM episodes WHERE id=?", (ep["id"],))
    return types.SimpleNamespace(run=run, show=show, ep=ep, W=Path(ep["work_dir"]), sent=sent, files=files)


def test_the_data_is_kept_and_comes_back_after_process_again(imp, monkeypatch):
    row = imp.run(json.dumps(_geo()))
    assert row["status"] == "done" and "cleaned-video render will be used" in row["message"], row["message"]
    data = json.loads((imp.W / "cleanup_geometry.json").read_text())
    assert data["for_video"] == "Ep 616.mp4" and "runs" in data
    runner_mod.reset_work_for_new_run(imp.W)
    assert not (imp.W / "cleanup_geometry.json").exists()
    monkeypatch.setattr(cloud, "_read_config_for_links", lambda *a, **k: None)
    monkeypatch.setattr(cloud, "work_or_out_in_cloud", lambda *a: True)
    monkeypatch.setattr(cloud, "_note_r2_get", lambda *a: None)
    cloud.ensure_work_for_cloud(imp.show, imp.ep, "render", log=lambda m: None)
    assert json.loads((imp.W / "cleanup_geometry.json").read_text()) == data


@pytest.mark.parametrize("text,why", [
    ('{"a": 1}', "not a cleaning-data file"), ("hello", "not a cleaning-data file"),
    (json.dumps(_geo(500)), "20.0 s and this source is 2.0 s")])
def test_unusable_data_means_the_normal_render_not_a_failed_episode(imp, text, why):
    row = imp.run(text)
    assert row["status"] == "done" and "normal render" in row["message"] and why in row["message"]
    assert imp.sent == [imp.ep["id"]] and not attach.restore(imp.show, imp.ep)


def test_the_original_video_with_the_data_is_noticed(imp):
    row = imp.run(json.dumps(_geo(source_sha256=G.sha256_file(imp.files / "Ep 616.mp4"))))
    assert "original with subtitles" in row["message"] and not attach.restore(imp.show, imp.ep)


def test_a_row_without_data_clears_the_old_data(imp):
    imp.run(json.dumps(_geo()))
    row = imp.run("", url=None)
    assert row["message"] == "files are in; the episode joined the processing line" and not attach.restore(imp.show, imp.ep)


def test_data_of_another_source_is_not_used_by_the_render(tmp_path):
    import sys
    sys.path.insert(0, str(Path(cloud.__file__).resolve().parents[1] / "pipeline_tools"))
    import dubstitch
    (tmp_path / "cleanup_geometry.json").write_text(json.dumps({"for_video": "Ep 616.mp4"}))
    for src, used in (("/files/F4/Ep 616.mp4", True), ("/files/F4/other.mp4", False)):
        (tmp_path / "config.json").write_text(json.dumps({"src_video": src}))
        assert dubstitch.source_is_cleaned(str(tmp_path)) is used
