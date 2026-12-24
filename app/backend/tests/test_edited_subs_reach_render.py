"""BOD DE US 21 (24 Dec 2026): two subtitles written in the editor never came into the video, and the failed render
said done because the videos of the render before it were still in the cloud."""
import io, json, os, subprocess, sys, tarfile, time
from pathlib import Path

import pytest

from dubstudio import cloud, deliver, storage
from dubstudio.db import DB

NOW = 1_800_000_000.0
HTTP = lambda t: time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(t))
SHOW = {"id": 1, "code": "BODDEUS", "profile": {"labels": "DE,US", "file_prefix": "{SHOW}_EP{N}_{D}", "dub_label": "DE", "mapping_name": "{show}_ep{N}_{d}_{s}_mapping.xlsx"}}


@pytest.fixture
def ep(tmp_path, monkeypatch):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="BOD", code="BODDEUS", folder=str(tmp_path), profile=SHOW["profile"])
    (tmp_path / "w").mkdir(); (tmp_path / "o").mkdir()
    eid = db.insert("episodes", show_id=sid, number=21, status="processing", work_dir=str(tmp_path / "w"), output_dir=str(tmp_path / "o"))
    return db, dict(db.one("SELECT * FROM episodes WHERE id=?", (eid,)))


def _bucket(monkeypatch, videos_at, store=None):
    store = store if store is not None else {}
    monkeypatch.setattr(storage, "configured", lambda: True)
    monkeypatch.setattr(storage, "work_key", lambda s, e, rel: f"work/{rel}")
    monkeypatch.setattr(storage, "out_key", lambda s, e, name: f"out/{name}")

    def head(key):
        if key in store:
            return store[key]
        return {"size": 9, "modified": HTTP(videos_at)} if key.endswith(".mp4") else None
    monkeypatch.setattr(storage, "head", head)
    return store


FAILED = {"status": "COMPLETED", "output": {"ok": False, "rc": 1, "seconds": 70, "log": "=== render ===\nRuntimeError: ffprobe could not read this video"}}


def test_a_failed_render_is_not_done_because_of_the_old_videos(ep, monkeypatch):
    db, e = ep
    _bucket(monkeypatch, NOW - 6 * 86400)
    monkeypatch.setattr(cloud, "_maybe_free_disk", lambda *a, **k: None)
    with pytest.raises(RuntimeError, match="ffprobe could not read"):
        cloud.apply_command_result(db, SHOW, e, {"name": "episode_cpu", "since": NOW}, FAILED, lambda m: None)
    db.insert("renders", episode_id=e["id"], version=1, status="waiting", created=NOW)      # a visit sent before this change
    with pytest.raises(RuntimeError):
        cloud.apply_command_result(db, SHOW, e, {"name": "episode_cpu"}, FAILED, lambda m: None)
    assert not cloud.visit_can_close(SHOW, e, "no clean master -- run `bookends` first", NOW)
    assert not cloud.visit_can_close(SHOW, e, "QC sheet\nFAIL", NOW)


def test_videos_this_render_made_still_close_the_visit(ep, monkeypatch):
    db, e = ep
    _bucket(monkeypatch, NOW + 600)
    monkeypatch.setattr(cloud, "_maybe_free_disk", lambda *a, **k: None)
    assert cloud.apply_command_result(db, SHOW, e, {"name": "episode_cpu", "since": NOW}, FAILED, lambda m: None)["ok"]
    assert cloud.visit_can_close(SHOW, e, "CHAIN OK", NOW)
    _bucket(monkeypatch, NOW - 86400)                       # no Render press and no start known: as before
    assert cloud.masters_already_up(SHOW, e) and not cloud.masters_already_up(SHOW, e, NOW)


def test_the_newest_edit_is_sent_every_time(ep, tmp_path, monkeypatch):
    _, e = ep
    store = _bucket(monkeypatch, NOW)
    monkeypatch.setattr(storage, "put_file", lambda p, key, **k: store.__setitem__(key, {"size": 9, "text": Path(p).read_text()}))
    f = tmp_path / "w" / "subs_edited_dub.srt"
    for text in ("first edit", "second edit"):
        f.write_text(text)
        assert cloud.send_edited_subs(SHOW, e, f, f.name) == "work/subs_edited_dub.srt"
        assert store["work/subs_edited_dub.srt"]["text"] == text
    assert cloud.send_edited_subs(SHOW, e, tmp_path / "w" / "BODDEUS_EP21_DE.srt", "BODDEUS_EP21_DE.srt") is None
    f.unlink()
    assert cloud.send_edited_subs(SHOW, e, f, f.name) is None


def _unpack(tmp_path, old, **chain):
    """Run the machine script's own pull_saved_work in a folder that stands for /work."""
    w = tmp_path / "machine"; w.mkdir()
    (w / "config.json").write_text(json.dumps({"src_video": "/files/F6/ep.mp4", "dub_audio": "/files/F4/d.mp3", "style": "new"}))
    (w / "manifest_groups.json").write_text('"new edit"')
    with tarfile.open(tmp_path / "old.tar.gz", "w:gz") as t:
        for name, body in old.items():
            b = body.encode(); i = tarfile.TarInfo(name); i.size = len(b); t.addfile(i, io.BytesIO(b))
    src = cloud.CHAIN_DRIVER; a = src.index("def pull_saved_work():"); b = src.index("remember_files()\npull_place()")
    code = src[a:b].replace('"/work/_prev_work.tar.gz"', repr(str(w / "_prev_work.tar.gz")))
    (w / "run.py").write_text("import json, os, shutil\nhere = %r\njobs = %r\ndef geturl(u, d):\n    shutil.copy(u, d); return d\n%s\npull_saved_work()\n"
                              % (str(w), dict(work_sync_get=str(tmp_path / "old.tar.gz"), **chain), code))
    r = subprocess.run([sys.executable, str(w / "run.py")], capture_output=True, text=True)
    assert r.returncode == 0 and "previous work tar:" not in r.stdout and "config check:" not in r.stdout, r.stdout + r.stderr
    return w, json.loads((w / "config.json").read_text())


OLD = {"config.json": json.dumps({"src_video": "/files/F5/ep.mp4", "dub_audio": "/files/F3/d.mp3", "style": "old", "extra": 1}),
       "manifest_groups.json": '"old edit"', "rows.json": '"only in the tar"'}


def test_a_tar_from_before_the_render_only_fills_gaps(tmp_path):
    w, c = _unpack(tmp_path, OLD, work_sync_old=True)
    assert c == {"src_video": "/files/F6/ep.mp4", "dub_audio": "/files/F4/d.mp3", "style": "new"}
    assert (w / "manifest_groups.json").read_text() == '"new edit"' and (w / "rows.json").read_text() == '"only in the tar"'


def test_a_retry_keeps_the_tar_but_never_its_file_folders(tmp_path):
    w, c = _unpack(tmp_path, OLD, work_sync_old=False)
    assert c == {"src_video": "/files/F6/ep.mp4", "dub_audio": "/files/F4/d.mp3", "style": "old", "extra": 1}
    assert (w / "manifest_groups.json").read_text() == '"old edit"'


def test_which_tar_is_old(ep, monkeypatch):
    db, e = ep
    store = _bucket(monkeypatch, NOW)
    assert not cloud.sync_older_than_render(db, SHOW, e)                       # never rendered from the editor
    db.insert("renders", episode_id=e["id"], version=1, status="waiting", created=NOW)
    assert not cloud.sync_older_than_render(db, SHOW, e)                       # no tar
    store["work/work_sync.tar.gz"] = {"size": 9, "modified": HTTP(NOW - 60)}
    assert cloud.sync_older_than_render(db, SHOW, e)
    store["work/work_sync.tar.gz"] = {"size": 9, "modified": HTTP(NOW + 60)}
    assert not cloud.sync_older_than_render(db, SHOW, e)


def test_the_page_knows_when_a_video_was_made(ep, monkeypatch):
    _, e = ep
    _bucket(monkeypatch, NOW)
    files = deliver.deliverables(SHOW, e, None)
    v = next(f for f in files if f["kind"] == "dub_subs")
    assert v["mtime"] == v["cloud_time"] == NOW
    assert deliver.subs_ahead_of_files(NOW + 5, files) and not deliver.subs_ahead_of_files(NOW - 5, files)
    assert not deliver.subs_ahead_of_files(None, files)
