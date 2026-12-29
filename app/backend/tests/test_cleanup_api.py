"""Cleanup product API: sheet import, local engine, results xlsx. Does not start matching."""
import json
from pathlib import Path

import pytest


def test_detect_style_on_yellow_clip(env, tmp_path):
    pytest.importorskip("cv2")
    import subprocess
    import numpy as np
    h = w = 240
    n = 16
    raw = tmp_path / "yellow.raw"
    fr = np.zeros((h, w, 3), np.uint8)
    fr[:] = (20, 20, 20)
    fr[180:210, 40:200] = (0, 220, 255)
    raw.write_bytes(np.repeat(fr[None], n, axis=0).tobytes())
    path = tmp_path / "yellow.mp4"
    subprocess.check_call([
        "ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "bgr24",
        "-s", f"{w}x{h}", "-r", "25", "-i", str(raw), "-frames:v", str(n),
        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path),
    ])
    r = env["client"].post("/api/cleanup/detect-style", files={"file": ("yellow.mp4", path.read_bytes(), "video/mp4")})
    assert r.status_code == 200, r.text
    assert r.json()["style"] == "yellow_text"


def test_cleanup_status(env):
    r = env["client"].get("/api/cleanup/status")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["engine"] in ("local", "minimax", "gpu-required")
    assert "counts" in body
    ids = {s["id"] for s in body["caption_styles"]}
    assert ids == {"auto", "yellow_text", "white_text", "white_bg_black_text", "black_bg_white_text"}


def test_import_sheet_and_results(env, tmp_path, monkeypatch):
    pytest.importorskip("cv2")
    c = env["client"]
    vid = tmp_path / "ep18.mp4"
    import subprocess
    subprocess.check_call([
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x160:rate=25:duration=1",
        "-f", "lavfi", "-i", "sine=duration=1", "-pix_fmt", "yuv420p", str(vid),
    ])
    sheet = tmp_path / "clean.csv"
    sheet.write_text(
        "Episode number,Source video\n18,file://" + str(vid) + "\n", encoding="utf-8")
    monkeypatch.setenv("CLEANUP_WORK", str(tmp_path / "work"))
    data = sheet.read_bytes()
    preview = c.post("/api/cleanup/imports", files={"file": ("clean.csv", data, "text/csv")})
    assert preview.status_code == 200, preview.text
    token = preview.json()["import_id"]
    applied = c.post(
        f"/api/cleanup/imports/{token}/apply",
        files={"file": ("clean.csv", data, "text/csv")},
        data={"defaults": json.dumps({"show_id": "CLN", "allow_file": True, "caption_style": "yellow"})},
    )
    assert applied.status_code == 200, applied.text
    bid = applied.json()["batch_id"]
    assert applied.json()["ok"] == 1
    imported = c.get(f"/api/cleanup/batches/{bid}").json()
    assert imported["policy"]["caption_style"] == "yellow_text"
    started = c.post(f"/api/cleanup/batches/{bid}/run-local")
    assert started.status_code == 200, started.text
    batch = c.get(f"/api/cleanup/batches/{bid}").json()
    ep = batch["episodes"][0]
    assert ep["state"] in ("DONE", "REVIEW")
    geo = c.get(f"/api/cleanup/episodes/{ep['id']}/file/geometry.json")
    assert geo.status_code == 200, geo.text
    g = geo.json()
    assert g["width"] == 160 and g["height"] == 160
    assert g["frames"] and "box_xyxy_px" in g["frames"][0]
    xlsx = c.get(f"/api/cleanup/batches/{bid}/results.xlsx")
    assert xlsx.status_code == 200
    assert xlsx.content[:2] == b"PK"
    detail = c.get(f"/api/cleanup/episodes/{ep['id']}")
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["cleaned_url"].endswith("/file/cleaned.mp4")
    assert body["preview_url"]
    assert c.get(body["cleaned_url"]).status_code == 200


def test_cleanup_queue_lists_waiting_and_working(env, tmp_path):
    c = env["client"]
    sheet = tmp_path / "clean.csv"
    sheet.write_text(
        "Episode number,Source video\n"
        "18,https://example.com/ep18.mp4\n"
        "19,https://example.com/ep19.mp4\n",
        encoding="utf-8",
    )
    data = sheet.read_bytes()
    preview = c.post("/api/cleanup/imports", files={"file": ("clean.csv", data, "text/csv")})
    assert preview.status_code == 200, preview.text
    applied = c.post(
        f"/api/cleanup/imports/{preview.json()['import_id']}/apply",
        files={"file": ("clean.csv", data, "text/csv")},
        data={"defaults": json.dumps({"show_name": "BTR FR US", "caption_style": "auto"})},
    )
    assert applied.status_code == 200, applied.text
    bid = applied.json()["batch_id"]
    batch = c.get(f"/api/cleanup/batches/{bid}").json()
    assert batch["show_name"] == "BTR FR US"
    eps = batch["episodes"]
    from dubstudio.cleanup import api as capi
    d = capi.db()
    d.update("cleanup_episodes", eps[0]["id"], state="QUEUED", message="waiting for an L40S")
    d.update("cleanup_episodes", eps[1]["id"], state="RUNNING", message="cleaning",
             job=json.dumps({"pod_name": "subtitle-platform-keep-1"}))
    q = c.get("/api/cleanup/queue")
    assert q.status_code == 200, q.text
    body = q.json()
    assert [r["number"] for r in body["queued"]] == [18]
    assert body["working"][0]["number"] == 19
    assert body["working"][0]["pod_name"] == "subtitle-platform-keep-1"
    assert body["working"][0]["show_name"] == "BTR FR US"


def test_sheet_upload_adds_episodes_to_an_existing_show(env, tmp_path):
    c = env["client"]
    first = tmp_path / "first.csv"
    first.write_text("Episode number,Source video\n90,https://example.com/ep90.mp4\n", encoding="utf-8")
    data = first.read_bytes()
    preview = c.post("/api/cleanup/imports", files={"file": ("first.csv", data, "text/csv")})
    applied = c.post(
        f"/api/cleanup/imports/{preview.json()['import_id']}/apply",
        files={"file": ("first.csv", data, "text/csv")},
        data={"defaults": json.dumps({"show_name": "BTR FR US", "caption_style": "auto"})},
    )
    bid = applied.json()["batch_id"]
    more = tmp_path / "more.csv"
    more.write_text(
        "Episode number,Source video\n"
        "90,https://example.com/ep90.mp4\n"
        "91,https://example.com/ep91.mp4\n",
        encoding="utf-8",
    )
    added = c.post(f"/api/cleanup/batches/{bid}/sheet", files={"file": ("more.csv", more.read_bytes(), "text/csv")})
    assert added.status_code == 200, added.text
    body = added.json()
    assert [x["number"] for x in body["added"]] == [91]
    assert body["skipped"][0]["number"] == 90
    batch = c.get(f"/api/cleanup/batches/{bid}").json()
    by_num = {e["number"]: e for e in batch["episodes"]}
    assert set(by_num) == {90, 91}
    assert by_num[91]["state"] == "QUEUED"
    assert by_num[90]["state"] == "IMPORTED"


def test_remove_cleanup_show_drops_the_list_row(env, tmp_path):
    c = env["client"]
    sheet = tmp_path / "clean.csv"
    sheet.write_text("Episode number,Source video\n90,https://example.com/ep90.mp4\n", encoding="utf-8")
    data = sheet.read_bytes()
    preview = c.post("/api/cleanup/imports", files={"file": ("clean.csv", data, "text/csv")})
    applied = c.post(
        f"/api/cleanup/imports/{preview.json()['import_id']}/apply",
        files={"file": ("clean.csv", data, "text/csv")},
        data={"defaults": json.dumps({"show_name": "BTR FR US", "caption_style": "auto"})},
    )
    bid = applied.json()["batch_id"]
    gone = c.delete(f"/api/cleanup/batches/{bid}")
    assert gone.status_code == 200, gone.text
    assert gone.json()["ok"] is True
    assert c.get(f"/api/cleanup/batches/{bid}").status_code == 404
    assert all(b["id"] != bid for b in c.get("/api/cleanup/batches").json())


def test_remove_one_failed_episode_and_add_it_again(env):
    """FLBM 70 and 80 had dead links while 61 was cleaning: only they go, and a new sheet can add them again."""
    from dubstudio.cleanup import api as capi
    c = env["client"]
    data = b"Episode number,Source video\n61,https://example.com/61.mp4\n70,https://example.com/dead.mp4\n"
    preview = c.post("/api/cleanup/imports", files={"file": ("a.csv", data, "text/csv")})
    bid = c.post(f"/api/cleanup/imports/{preview.json()['import_id']}/apply", files={"file": ("a.csv", data, "text/csv")},
                 data={"defaults": json.dumps({"show_name": "FLBM US", "caption_style": "auto"})}).json()["batch_id"]
    ids = {e["number"]: e["id"] for e in c.get(f"/api/cleanup/batches/{bid}").json()["episodes"]}
    d = capi.db()
    d.update("cleanup_episodes", ids[61], state="RUNNING")
    d.update("cleanup_episodes", ids[70], state="FAILED")
    assert c.delete(f"/api/cleanup/episodes/{ids[61]}").status_code == 409
    assert c.delete(f"/api/cleanup/episodes/{ids[70]}").json()["number"] == 70
    assert c.get(f"/api/cleanup/episodes/{ids[70]}").status_code == 404
    new = b"Episode number,Source video\n61,https://example.com/61.mp4\n70,https://example.com/good.mp4\n"
    r = c.post(f"/api/cleanup/batches/{bid}/sheet", files={"file": ("b.csv", new, "text/csv")}).json()
    assert [x["number"] for x in r["added"]] == [70] and [x["number"] for x in r["skipped"]] == [61]
    e = {x["number"]: x for x in c.get(f"/api/cleanup/batches/{bid}").json()["episodes"]}
    assert e[61]["state"] == "RUNNING" and e[70]["state"] == "QUEUED"


def test_cleanup_object_key_has_no_spaces(monkeypatch):
    monkeypatch.setenv("R2_PREFIX", "dub-studio-mac")
    from dubstudio.cleanup import api as capi
    k = capi.object_key("kotu us ", 127, "cleaned.mp4")
    assert " " not in k
    assert "kotu-us" in k and k.endswith("/ep127/cleaned.mp4")
    url = capi._public_url(k)
    assert url.startswith("https://") and k in url


def test_cleanup_schema_adds_message_to_old_table(tmp_path):
    import sqlite3
    from dubstudio.cleanup import schema
    from dubstudio.db import DB

    p = tmp_path / "old.db"
    c = sqlite3.connect(p)
    c.execute(
        """CREATE TABLE cleanup_episodes (
      id INTEGER PRIMARY KEY, batch_id INTEGER NOT NULL, show_code TEXT NOT NULL,
      number INTEGER NOT NULL, workflow TEXT NOT NULL DEFAULT 'motion',
      state TEXT NOT NULL DEFAULT 'IMPORTED', reason TEXT)"""
    )
    c.commit()
    c.close()
    d = DB(p)
    schema.ensure(d)
    eid = d.insert(
        "cleanup_episodes", batch_id=1, show_code="X", number=1, workflow="motion", state="IMPORTED"
    )
    d.update("cleanup_episodes", eid, state="RUNNING", message="probing source", progress=0.05)
    row = d.one("SELECT state, message, progress FROM cleanup_episodes WHERE id=?", (eid,))
    assert row["state"] == "RUNNING" and row["message"] == "probing source"


def test_upload_clips_auto_style_and_ten_seconds(env, tmp_path, monkeypatch):
    pytest.importorskip("cv2")
    import subprocess
    vid = tmp_path / "a.mp4"
    subprocess.check_call([
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x160:rate=25:duration=1",
        "-pix_fmt", "yuv420p", str(vid),
    ])
    monkeypatch.setenv("CLEANUP_WORK", str(tmp_path / "work"))
    c = env["client"]
    r = c.post(
        "/api/cleanup/clips",
        files=[("files", ("yellow.mp4", vid.read_bytes(), "video/mp4")),
               ("files", ("card.mp4", vid.read_bytes(), "video/mp4"))],
        data={"caption_style": "auto", "max_seconds": "10", "show_code": "STYLES", "start": "0"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] == 2 and body["caption_style"] == "auto" and body["max_seconds"] == 10
    batch = c.get(f"/api/cleanup/batches/{body['batch_id']}").json()
    assert batch["policy"]["caption_style"] == "auto"
    assert len(batch["episodes"]) == 2
    assert all(e["state"] == "IMPORTED" for e in batch["episodes"])


def test_cleanup_is_open_to_an_editor(env):
    c = env["client"]
    made = c.post("/api/users", json={"username": "edity", "password": "edity-pass", "role": "editor"})
    assert made.status_code == 200, made.text
    c.post("/api/auth/logout")
    login = c.post("/api/auth/login", json={"username": "edity", "password": "edity-pass"})
    assert login.status_code == 200, login.text
    assert c.get("/api/cleanup/status").status_code == 200
    assert c.get("/api/cleanup/queue").status_code == 403           # the queue page stays with Manas
    c.post("/api/auth/logout")
    c.post("/api/auth/login", json={"username": env["admin"][0], "password": env["admin"][1]})


def test_bad_sheet_is_rejected(env):
    c = env["client"]
    data = b"Name,Notes\na,b\n"
    preview = c.post("/api/cleanup/imports", files={"file": ("bad.csv", data, "text/csv")})
    token = preview.json()["import_id"]
    applied = c.post(
        f"/api/cleanup/imports/{token}/apply",
        files={"file": ("bad.csv", data, "text/csv")},
        data={"defaults": "{}"},
    )
    assert applied.status_code == 200
    assert applied.json()["ok"] == 0
    assert applied.json()["bad"]
