"""Cloud storage (Cloudflare R2): the signed S3 requests, the upload queue of an episode, and the database copy.

No real bucket is touched: a small S3-shaped HTTP server runs on localhost and keeps the objects in memory.
The live round trip against the owner's real bucket is `test_live_r2` (only with DUBSTUDIO_LIVE_R2=1).
"""
import json, os, re, threading, time
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

import httpx
import pytest

from conftest import wait_for

BUCKET = "test-bucket"


class FakeS3(BaseHTTPRequestHandler):
    objects = {}
    parts = {}                                   # (key, upload id) -> {part number: bytes}

    def log_message(self, *a):
        pass

    # ---- helpers ----
    def _key(self):
        path = unquote(urlparse(self.path).path).lstrip("/")
        assert path.startswith(BUCKET), path
        return path[len(BUCKET):].lstrip("/")

    def _signed(self):
        q = parse_qs(urlparse(self.path).query, keep_blank_values=True)
        head = self.headers.get("Authorization") or ""
        if head:
            return head.startswith("AWS4-HMAC-SHA256 Credential=") and "Signature=" in head \
                and bool(self.headers.get("x-amz-date")) and bool(self.headers.get("x-amz-content-sha256"))
        return bool(q.get("X-Amz-Signature") and q.get("X-Amz-Credential") and q.get("X-Amz-Date"))

    def _deny(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)                      # read the body first, or the client sees a broken pipe
        self.send_response(403); self.end_headers()
        self.wfile.write(b"<Error><Message>SignatureDoesNotMatch</Message></Error>")

    # ---- the verbs the app uses ----
    def do_PUT(self):
        if not self._signed():
            return self._deny()
        q = parse_qs(urlparse(self.path).query, keep_blank_values=True)
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n)
        if q.get("uploadId"):                            # one part of a big upload
            uid, part = q["uploadId"][0], int(q["partNumber"][0])
            FakeS3.parts.setdefault((self._key(), uid), {})[part] = body
            self.send_response(200); self.send_header("ETag", f'"etag-{part}"'); self.end_headers(); return
        FakeS3.objects[self._key()] = body
        self.send_response(200); self.send_header("ETag", '"fake"'); self.end_headers()

    def do_POST(self):
        if not self._signed():
            return self._deny()
        q = parse_qs(urlparse(self.path).query, keep_blank_values=True)
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n)
        key = self._key()
        if "uploads" in q:                               # start a big upload
            data = b"<InitiateMultipartUploadResult><UploadId>up-1</UploadId></InitiateMultipartUploadResult>"
        elif q.get("uploadId"):                          # finish it: the parts become one object, in order
            uid = q["uploadId"][0]
            got = FakeS3.parts.pop((key, uid), {})
            assert b"<CompleteMultipartUpload>" in body
            FakeS3.objects[key] = b"".join(got[k] for k in sorted(got))
            data = b"<CompleteMultipartUploadResult><ETag>\"done\"</ETag></CompleteMultipartUploadResult>"
        else:
            self.send_response(400); self.end_headers(); return
        self.send_response(200); self.send_header("Content-Length", str(len(data))); self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self._signed():
            return self._deny()
        q = parse_qs(urlparse(self.path).query, keep_blank_values=True)
        if q.get("list-type") == ["2"]:
            prefix = (q.get("prefix") or [""])[0]
            body = "<ListBucketResult>" + "".join(
                f"<Contents><Key>{k}</Key><Size>{len(v)}</Size><LastModified>2026-10-30T00:00:00Z</LastModified></Contents>"
                for k, v in sorted(FakeS3.objects.items()) if k.startswith(prefix)) + "</ListBucketResult>"
            data = body.encode()
        else:
            key = self._key()
            if key not in FakeS3.objects:
                self.send_response(404); self.end_headers(); self.wfile.write(b"<Error><Message>NoSuchKey</Message></Error>"); return
            data = FakeS3.objects[key]
            rng = self.headers.get("Range") or self.headers.get("range") or ""
            m = re.match(r"bytes=(\d+)-(\d+)$", rng.strip())
            if m:
                a, b = int(m.group(1)), int(m.group(2))
                chunk = data[a:b + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {a}-{a + len(chunk) - 1}/{len(data)}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)
                return
        self.send_response(200); self.send_header("Content-Length", str(len(data))); self.end_headers()
        self.wfile.write(data)

    def do_HEAD(self):
        if not self._signed():
            return self._deny()
        key = self._key()
        if key not in FakeS3.objects:
            self.send_response(404); self.end_headers(); return
        self.send_response(200); self.send_header("Content-Length", str(len(FakeS3.objects[key])))
        self.send_header("Last-Modified", "Thu, 30 Oct 2026 00:00:00 GMT"); self.end_headers()

    def do_DELETE(self):
        if not self._signed():
            return self._deny()
        q = parse_qs(urlparse(self.path).query, keep_blank_values=True)
        if q.get("uploadId"):                            # give up on a big upload
            FakeS3.parts.pop((self._key(), q["uploadId"][0]), None)
        else:
            FakeS3.objects.pop(self._key(), None)
        self.send_response(204); self.end_headers()


@pytest.fixture()
def r2(env, monkeypatch):
    """The app with R2 switched on, pointing at the fake bucket on localhost."""
    FakeS3.objects = {}; FakeS3.parts = {}
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeS3)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("R2_ENDPOINT", f"http://127.0.0.1:{srv.server_address[1]}")
    monkeypatch.setenv("R2_BUCKET", BUCKET)
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "fake-key-id")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "fake-secret")
    try:
        yield {**env, "objects": FakeS3.objects, "url": f"http://127.0.0.1:{srv.server_address[1]}"}
    finally:
        srv.shutdown()


# ---------------- the signing itself ----------------
def test_signing_key_matches_the_published_example():
    """AWS's own documented example of a derived signing key (so the signature maths is right)."""
    from dubstudio import storage
    key = storage._sign_key("wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY", "20150830", "us-east-1", "iam")
    assert key.hex() == "c4afb1cc5771d871763a393e44b703571b55cc28424d1a5e86da6ed3c154a4b9"


def test_off_until_the_keys_are_there(env):
    from dubstudio import storage
    assert storage.configured() is False
    st = env["client"].get("/api/storage/status").json()
    assert st["configured"] is False
    assert "free_gb" in (st.get("disk") or {})
    with pytest.raises(RuntimeError):
        storage.put_bytes("x", b"y")


def test_storage_clean_keeps_the_running_episode(env, tmp_path):
    """The 200 GB Render disk is this box. Cleanup must not wipe the episode that is packing."""
    import dubstudio.main as main
    c = env["client"]
    s = c.post("/api/shows", json={"name": "Disk", "code": "DISKCLN", "preset": "WBM"}).json()
    work = tmp_path / "lib" / "work"
    live = work / "DISKCLN_ep1"
    parked = work / "DISKCLN_ep2"
    live.mkdir(parents=True)
    parked.mkdir(parents=True)
    (live / "src.mp4").write_bytes(b"LIVE")
    parked_vid = parked / "old.mp4"
    parked_vid.write_bytes(b"OLD" * 40)
    (parked / "segs").mkdir()
    (parked / "segs" / "000.mp4").write_bytes(b"S" * 20)
    (parked / "proxy.mp4").write_bytes(b"P" * 30)
    e1 = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 1, "output_dir": str(tmp_path / "out1")}).json()
    e2 = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 2, "output_dir": str(tmp_path / "out2")}).json()
    main.db().update("episodes", e1["id"], status="processing", work_dir=str(live), output_dir=str(tmp_path / "out1"))
    main.db().update("episodes", e2["id"], status="review", work_dir=str(parked), output_dir=str(tmp_path / "out2"))
    main.db().insert("jobs", episode_id=e1["id"], step="mksrt_dub", status="running", run=1, ord=1,
                     needs=[], resource="cpu")
    main.db().insert("assets", episode_id=e2["id"], kind="src_video", path=str(parked_vid), role="input",
                     r2_key="shows/DISKCLN/ep2/old.mp4", size=parked_vid.stat().st_size)
    out = c.post("/api/storage/clean").json()
    assert out["ok"] is True
    assert e1["id"] in out["keep"]
    assert (live / "src.mp4").exists()
    assert not parked_vid.exists()
    assert "free_gb" in (out.get("disk") or {})


def test_put_get_head_list_and_delete(r2):
    from dubstudio import storage
    storage.put_bytes("folder/hello.txt", b"ciao", "text/plain")
    assert r2["objects"][f"folder/hello.txt"] == b"ciao"
    assert storage.get_bytes("folder/hello.txt") == b"ciao"
    assert storage.head("folder/hello.txt")["size"] == 4
    assert storage.head("folder/missing.txt") is None
    assert [o["key"] for o in storage.listing("folder")["objects"]] == ["folder/hello.txt"]
    storage.delete("folder/hello.txt")
    assert "folder/hello.txt" not in r2["objects"]
    st = storage.status()
    assert st["ok"] is True and st["bucket"] == BUCKET


def test_editor_dub_srt_is_pulled_from_r2_when_english_is_already_local(r2):
    """KOTU: S2 lives in out/ so it loaded; S1 is only work/<SHOW>_EPN_DE.srt in the bucket."""
    from dubstudio import storage
    from test_m1 import make_show
    from test_editor import write_manifest
    c = r2["client"]
    s = make_show(c, r2["show"])
    s = c.patch(f"/api/shows/{s['id']}", json={"profile": {"dub_lang": "de", "src_lang": "en", "labels": "DE,US"}}).json()
    e = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 17}).json()
    import dubstudio.main as main
    ep = main.db().one("SELECT * FROM episodes WHERE id=?", (e["id"],))
    w = Path(ep["work_dir"]); out = Path(ep["output_dir"]); out.mkdir(parents=True, exist_ok=True)
    write_manifest(w, [(0, 1000, 0, 1000), (1000, 2000, 5000, 6000)], 2000)
    (w / "SHOW_EP17_DE.srt").write_bytes(b"")
    storage.put_bytes(storage.work_key(s, ep, "SHOW_EP17_DE.srt"),
                      b"1\n00:00:00,000 --> 00:00:01,000\nDie Gasse\n", "text/plain")
    (out / "SHOW_EP17_DE_english_google.srt").write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nThe alley\n", encoding="utf-8")
    d = c.get(f"/api/episodes/{e['id']}/timeline").json()
    assert [x["text"] for x in d["subs"]["dub"]] == ["Die Gasse"]
    assert [x["text"] for x in d["subs"]["en"]] == ["The alley"]


def test_a_wrong_secret_is_refused(r2, monkeypatch):
    """The fake bucket only answers signed requests: an unsigned call must fail."""
    import httpx
    r = httpx.put(f"{r2['url']}/{BUCKET}/nope.txt", content=b"x")
    assert r.status_code == 403


def test_a_folder_inside_the_bucket(r2, monkeypatch):
    from dubstudio import storage
    monkeypatch.setenv("R2_PREFIX", "dubstudio")
    storage.put_bytes(storage._key("a", "b.txt"), b"1")
    assert "dubstudio/a/b.txt" in r2["objects"]


def test_a_big_file_goes_up_in_parts(r2, monkeypatch):
    """A source video is hundreds of MB or more: it is sent in parts, so a dropped line costs one part, not the file."""
    from dubstudio import storage
    monkeypatch.setattr(storage, "PART_BIG", 1024)
    monkeypatch.setattr(storage, "MULTIPART_FROM", 2048)
    big = Path(r2["tmp"]) / "big.bin"
    big.write_bytes(bytes(range(256)) * 40)                      # 10 240 bytes -> 10 parts
    seen = []
    out = storage.put_big_file(big, "shows/X/ep1/input/src_video/big.bin", on_progress=seen.append)
    assert out["parts"] == 10 and seen[-1] == 10240
    assert r2["objects"]["shows/X/ep1/input/src_video/big.bin"] == big.read_bytes()


def test_a_part_link_can_be_signed_for_the_browser(r2):
    from dubstudio import storage
    uid = storage.multipart_start("k/big.mp4")
    url = storage.multipart_url("k/big.mp4", uid, 3)
    assert "partNumber=3" in url and f"uploadId={uid}" in url and "X-Amz-Signature=" in url
    storage.multipart_abort("k/big.mp4", uid)


def test_download_link_works_without_keys(r2):
    from dubstudio import storage
    import httpx
    storage.put_bytes("shows/X/ep1/clean.mp4", b"video-bytes")
    url = storage.presign("shows/X/ep1/clean.mp4", seconds=300, download_name="clean.mp4")
    assert "X-Amz-Signature=" in url and "X-Amz-Expires=300" in url
    assert httpx.get(url).content == b"video-bytes"              # no Authorization header on this one


def test_public_mp4_url_is_forever_and_ends_in_mp4(monkeypatch):
    from dubstudio import storage
    monkeypatch.setenv("R2_PUBLIC_BASE", "https://pub-f3cfc243bd7b45dab6be4e8f05fe937d.r2.dev")
    monkeypatch.setenv("R2_PREFIX", "dub-studio-mac")
    url = storage.public_mp4_url("IMTSITDE", 51, "IMTSITDE_EP51_IT_final_it_subs.mp4",
                                 base="https://mirror-video.onrender.com")
    assert url == ("https://pub-f3cfc243bd7b45dab6be4e8f05fe937d.r2.dev/"
                   "dub-studio-mac/shows/IMTSITDE/ep51/out/IMTSITDE_EP51_IT_final_it_subs.mp4")
    assert "?" not in url
    other = storage.public_mp4_url("IMTSITDE", 1, "IMTSITDE_EP1_IT_final_it_subs.mp4")
    assert "/ep1/out/IMTSITDE_EP1_IT_final_it_subs.mp4" in other
    assert "/ep51/" not in other
    part = storage.public_mp4_url("GODSEEDDEUS", 179001, "GODSEEDDEUS_EP179A_IT_final_clean.mp4")
    assert "/ep179a/out/" in part
    assert "ep179001" not in part


def test_export_url_has_no_query_string(r2):
    from dubstudio import storage
    url = storage.export_url("shows/X/ep1/out/a.mp4", seconds=120, base="https://app.example")
    assert "?" not in url
    assert url.startswith("https://app.example/api/export-media/")
    key, exp = storage.read_export_token(url.rsplit("/", 1)[-1])
    assert key == "shows/X/ep1/out/a.mp4"
    assert exp > time.time()
    try:
        storage.read_export_token("1.not-a-token.deadbeef")
        assert False, "bad token must fail"
    except ValueError:
        pass


# ---------------- an episode's finished files ----------------
def episode_with_outputs(c, show_folder, names=("_final_clean.mp4", "_mapping.xlsx")):
    s = c.post("/api/shows", json={"name": "Show", "code": "SHOW", "folder": str(show_folder), "preset": "WBM"}).json()
    ep = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 17}).json()
    d = c.get(f"/api/episodes/{ep['id']}/deliverables").json()
    made = []
    from pathlib import Path
    for f in d["files"]:
        if any(f["name"].endswith(x) for x in names):
            p = Path(f["path"]); p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"x" * 2048)
            made.append(f["name"])
    assert made, [f["name"] for f in d["files"]]
    return s, ep, made


def test_episode_files_go_up_and_come_back_as_links(r2):
    c = r2["client"]
    s, ep, made = episode_with_outputs(c, r2["show"])
    r = c.post(f"/api/episodes/{ep['id']}/uploads")
    assert r.status_code == 200 and len(r.json()["queued"]) == len(made)
    rows = wait_for(lambda: [u for u in c.get(f"/api/episodes/{ep['id']}/uploads").json()["uploads"]
                             if u["status"] == "done"] or None, 20)
    assert len(rows) == len(made)
    assert all(u["key"].startswith("shows/SHOW/ep17/") for u in rows)
    assert all(r2["objects"][u["key"]] == b"x" * 2048 for u in rows)
    link = c.get(f"/api/uploads/{rows[0]['id']}/link").json()
    assert "X-Amz-Signature=" in link["url"] and link["name"] == rows[0]["name"]
    # the same file again is not sent twice
    again = c.post(f"/api/episodes/{ep['id']}/uploads").json()["queued"]
    assert [u["id"] for u in again] == sorted(u["id"] for u in rows)


def test_nothing_to_send_says_so(r2):
    c = r2["client"]
    s = c.post("/api/shows", json={"name": "Show", "code": "SHOW", "folder": str(r2["show"]), "preset": "WBM"}).json()
    ep = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 18}).json()
    r = c.post(f"/api/episodes/{ep['id']}/uploads")
    assert r.status_code == 409 and "render the episode first" in r.json()["detail"]


def test_a_failed_upload_can_be_tried_again(r2):
    c = r2["client"]
    s, ep, made = episode_with_outputs(c, r2["show"])
    from pathlib import Path
    import dubstudio.main as main
    rows = c.post(f"/api/episodes/{ep['id']}/uploads").json()["queued"]
    wait_for(lambda: all(u["status"] in ("done", "failed") for u in c.get(f"/api/episodes/{ep['id']}/uploads").json()["uploads"]), 20)
    one = c.get(f"/api/episodes/{ep['id']}/uploads").json()["uploads"][0]
    Path(one["path"]).unlink()                                   # the file is gone: the next try must fail clearly
    main.db().update("uploads", one["id"], status="waiting", sent=0)
    import dubstudio.storage as storage
    storage.start_worker(main.db())
    bad = wait_for(lambda: next((u for u in c.get(f"/api/episodes/{ep['id']}/uploads").json()["uploads"]
                                 if u["id"] == one["id"] and u["status"] == "failed"), None), 20)
    assert "the file is gone" in bad["error"]
    Path(one["path"]).write_bytes(b"x" * 10)
    assert c.post(f"/api/uploads/{one['id']}/retry").status_code == 200
    ok = wait_for(lambda: next((u for u in c.get(f"/api/episodes/{ep['id']}/uploads").json()["uploads"]
                                if u["id"] == one["id"] and u["status"] == "done"), None), 20)
    assert r2["objects"][ok["key"]] == b"x" * 10


def test_an_upload_belongs_to_its_episode(r2):
    """Another account may not list, link or retry an upload of someone else's episode."""
    from test_auth import second_client
    c = r2["client"]
    s, ep, made = episode_with_outputs(c, r2["show"])
    rows = wait_for(lambda: [u for u in c.post(f"/api/episodes/{ep['id']}/uploads").json()["queued"]] or None, 20)
    other, _ = second_client(r2)
    assert other.get(f"/api/episodes/{ep['id']}/uploads").status_code == 403
    assert other.get(f"/api/uploads/{rows[0]['id']}/link").status_code == 403
    assert other.post(f"/api/uploads/{rows[0]['id']}/retry").status_code == 403
    assert other.get("/api/storage/objects").status_code == 403
    assert other.post("/api/storage/db/push").status_code == 403


# ---------------- the database copy ----------------
def test_the_database_is_copied_up_and_can_come_back(r2):
    import dubstudio.main as main
    c = r2["client"]
    out = c.post("/api/storage/db/push")
    assert out.status_code == 200, out.text
    if main.db().kind == "postgres":          # Postgres keeps its own backups: there is no file to copy up
        assert "Postgres" in out.json()["skipped"]
        return
    assert "db/dubstudio.db" in r2["objects"] and len(r2["objects"]["db/dubstudio.db"]) > 1000
    assert any(k.startswith("db/history/dubstudio-") for k in r2["objects"])
    st = c.get("/api/storage/status").json()
    assert st["database"]["present"] is True and st["database"]["size"] > 1000
    back = c.post("/api/storage/db/pull").json()
    from pathlib import Path
    p = Path(back["path"])
    assert p.exists() and "restored" in p.parts and p.read_bytes()[:15] == b"SQLite format 3"
    import sqlite3
    assert sqlite3.connect(str(p)).execute("SELECT COUNT(*) FROM users").fetchone()[0] >= 1


def test_a_finished_episode_is_sent_up_by_itself(r2):
    """The runner queues the deliverables when an episode turns "done" (R2_AUTO_UPLOAD, on by default)."""
    c = r2["client"]
    s, ep, made = episode_with_outputs(c, r2["show"])
    import dubstudio.main as main
    main.runner()._cloud_upload(ep["id"])
    rows = wait_for(lambda: [u for u in c.get(f"/api/episodes/{ep['id']}/uploads").json()["uploads"]
                             if u["status"] == "done"] or None, 20)
    assert len(rows) == len(made)


def test_auto_upload_can_be_switched_off(r2, monkeypatch):
    c = r2["client"]
    s, ep, made = episode_with_outputs(c, r2["show"])
    monkeypatch.setenv("R2_AUTO_UPLOAD", "false")
    import dubstudio.main as main
    main.runner()._cloud_upload(ep["id"])
    time.sleep(0.5)
    assert c.get(f"/api/episodes/{ep['id']}/uploads").json()["uploads"] == []


# ---------------- the editor's media on a machine that has no files (docs/09 §4) ----------------
def test_the_preview_copy_is_mirrored_and_then_served_from_the_cloud(r2):
    """Once R2 has the 540p copy, the editor is sent there even if this box still has the file -- so a
    render packing here does not stall every editor's preview. This Mac with no cloud copy still serves
    from disk until the mirror lands."""
    c = r2["client"]
    s = c.post("/api/shows", json={"name": "Show", "code": "SHOW", "folder": str(r2["show"]), "preset": "WBM"}).json()
    ep = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 21}).json()
    import httpx
    import dubstudio.main as main, dubstudio.timeline as tlm
    from dubstudio import storage
    e = main.db().one("SELECT * FROM episodes WHERE id=?", (ep["id"],))
    proxy = Path(e["work_dir"]) / tlm.PROXY
    proxy.parent.mkdir(parents=True, exist_ok=True)
    proxy.write_bytes(b"proxy-bytes")

    r = c.get(f"/api/episodes/{ep['id']}/media/src_proxy", follow_redirects=False)
    assert r.status_code == 200 and r.content == b"proxy-bytes"          # not in R2 yet: this box serves it
    key = storage.work_key(s, e, tlm.PROXY)
    wait_for(lambda: r2["objects"].get(key), 10)                         # and mirrored in the background
    assert r2["objects"][key] == b"proxy-bytes"

    r = c.get(f"/api/episodes/{ep['id']}/media/src_proxy", follow_redirects=False)
    assert r.status_code == 307 and "X-Amz-Signature=" in r.headers["location"]  # disk copy still there
    assert httpx.get(r.headers["location"]).content == b"proxy-bytes"

    proxy.unlink()
    r = c.get(f"/api/episodes/{ep['id']}/media/src_proxy", follow_redirects=False)
    assert r.status_code == 307 and "X-Amz-Signature=" in r.headers["location"]
    assert httpx.get(r.headers["location"]).content == b"proxy-bytes"
    st = c.get(f"/api/episodes/{ep['id']}/proxy").json()
    assert st["ready"] is True and st.get("cloud") is True


def test_a_truncated_preview_copy_is_replaced_from_the_cloud_so_late_thumbs_work(r2):
    """TAB EP22: this box kept a 540p file that ended ~7:30; R2 had the full copy. Filmstrip tiles
    after that time 404'd and the timeline looked empty. Replace the short file, then a late frame works."""
    import subprocess
    import dubstudio.main as main, dubstudio.timeline as tlm
    from dubstudio import storage
    c = r2["client"]
    s = c.post("/api/shows", json={"name": "Show", "code": "SHOW", "folder": str(r2["show"]), "preset": "WBM"}).json()
    ep = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 24}).json()
    e = main.db().one("SELECT * FROM episodes WHERE id=?", (ep["id"],))
    work = Path(e["work_dir"]); work.mkdir(parents=True, exist_ok=True)
    short, full = work / "short.mp4", work / tlm.PROXY
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=160x160:rate=25:duration=1",
                    "-f", "lavfi", "-i", "sine=duration=1", "-shortest", str(short)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=160x160:rate=25:duration=3",
                    "-f", "lavfi", "-i", "sine=duration=3", "-shortest", str(full)], check=True)
    full_bytes = full.read_bytes()
    full.write_bytes(short.read_bytes())                                 # this box has the short copy
    storage.put_bytes(storage.work_key(s, e, tlm.PROXY), full_bytes, "video/mp4")
    (work / "thumbs").mkdir(exist_ok=True)
    (work / "thumbs" / "00002000_80.fail").write_text("no local video")

    r = c.get(f"/api/episodes/{ep['id']}/thumb?ms=2000&h=80")
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/jpeg")
    assert Path(e["work_dir"], tlm.PROXY).stat().st_size == len(full_bytes)


def test_a_missing_thumb_is_not_cached_by_the_browser(r2):
    c = r2["client"]
    s = c.post("/api/shows", json={"name": "Show", "code": "SHOW", "folder": str(r2["show"]), "preset": "WBM"}).json()
    ep = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 25}).json()
    r = c.get(f"/api/episodes/{ep['id']}/thumb?ms=1000&h=80")
    assert r.status_code == 404
    assert "no-store" in (r.headers.get("cache-control") or "").lower()


def test_a_media_file_that_is_nowhere_is_still_a_404(r2):
    c = r2["client"]
    s = c.post("/api/shows", json={"name": "Show", "code": "SHOW", "folder": str(r2["show"]), "preset": "WBM"}).json()
    ep = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 22}).json()
    assert c.get(f"/api/episodes/{ep['id']}/media/src_proxy").status_code == 404


def test_the_waveform_travels_with_the_episode(r2):
    """Measured once from the audio, kept in R2: a box without the audio file still draws the track."""
    c = r2["client"]
    s = c.post("/api/shows", json={"name": "Show", "code": "SHOW", "folder": str(r2["show"]), "preset": "WBM"}).json()
    ep = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 23}).json()
    import dubstudio.main as main
    from dubstudio import storage
    e = main.db().one("SELECT * FROM episodes WHERE id=?", (ep["id"],))
    cache = Path(e["work_dir"]) / "waveform_50.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text('{"per_s": 50, "peaks": [1, 2, 3]}')
    storage.put_file(cache, storage.work_key(s, e, cache.name))
    cache.unlink()
    assert c.get(f"/api/episodes/{ep['id']}/waveform").json()["peaks"] == [1, 2, 3]


def test_the_small_work_files_come_down_so_the_editor_can_open(r2):
    """The editor is built out of the small work files (the edit list, rows, lip-sync, SRTs). On a box that never
    processed the episode they have to come down from R2 -- but only those: not the big ones."""
    from dubstudio import storage
    c = r2["client"]
    s = c.post("/api/shows", json={"name": "Show", "code": "SHOW", "folder": str(r2["show"]), "preset": "WBM"}).json()
    ep = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 24}).json()
    import dubstudio.main as main
    e = main.db().one("SELECT * FROM episodes WHERE id=?", (ep["id"],))

    storage.put_bytes(storage.work_key(s, e, "manifest_groups.json"), b'{"segments": []}')
    storage.put_bytes(storage.work_key(s, e, "rows.json"), b'{"rows": []}')
    storage.put_bytes(storage.work_key(s, e, "SHOW_EP24.srt"), b"1\n")
    storage.put_bytes(storage.work_key(s, e, "scene/answer.json"), b"{}")
    storage.put_bytes(storage.work_key(s, e, "scene_slowfix/scene_edit.xlsx"), b"xlsx")
    storage.put_bytes(storage.work_key(s, e, "final_check.jpg"), b"\xff\xd8jpeg")
    storage.put_bytes(storage.work_key(s, e, "clean_noglow.mp4"), b"x" * 4096)      # big: stays in the cloud
    storage.put_bytes(storage.work_key(s, e, "thumbs/00001000_120.jpg"), b"thumb")  # thousands of these: not wanted

    got = storage.fetch_work_files(s, e)
    work = Path(e["work_dir"])
    assert got == 6
    assert (work / "manifest_groups.json").read_bytes() == b'{"segments": []}'
    assert (work / "scene" / "answer.json").exists() and (work / "final_check.jpg").exists()
    assert (work / "scene_slowfix" / "scene_edit.xlsx").read_bytes() == b"xlsx"
    assert not (work / "clean_noglow.mp4").exists()
    assert not (work / "thumbs" / "00001000_120.jpg").exists()
    assert storage.fetch_work_files(s, e) == 0                 # once per episode, not on every request


def test_fetch_does_not_clobber_newer_local_decisions(r2):
    """HIH-JP-US EP1: Claude rematch on this box, then cut force-fetch must keep the new decisions."""
    from dubstudio import storage
    c = r2["client"]
    s = c.post("/api/shows", json={"name": "Show", "code": "SHOW", "folder": str(r2["show"]), "preset": "WBM"}).json()
    ep = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 18}).json()
    import dubstudio.main as main
    e = main.db().one("SELECT * FROM episodes WHERE id=?", (ep["id"],))
    storage.put_bytes(storage.work_key(s, e, "decisions.json"), b'{"gap":"old"}')
    work = Path(e["work_dir"])
    work.mkdir(parents=True, exist_ok=True)
    time.sleep(1.1)
    (work / "decisions.json").write_bytes(b'{"gap":"new"}')
    storage.fetch_work_files(s, e, force=True)
    assert (work / "decisions.json").read_bytes() == b'{"gap":"new"}'


def test_fetch_does_not_clobber_proceeded_story_beat(r2):
    """IMTSDEUSWSUBS 261: Make the matching part wrote proceed locally; force-fetch restored proceed=false."""
    from dubstudio import storage
    c = r2["client"]
    s = c.post("/api/shows", json={"name": "Show", "code": "SHOW", "folder": str(r2["show"]), "preset": "WBM"}).json()
    ep = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 19}).json()
    import dubstudio.main as main
    e = main.db().one("SELECT * FROM episodes WHERE id=?", (ep["id"],))
    storage.put_bytes(storage.work_key(s, e, "story_beat.json"), b'{"proceed": false, "ok": false}')
    work = Path(e["work_dir"])
    work.mkdir(parents=True, exist_ok=True)
    (work / "story_beat.json").write_text('{"proceed": true, "ok": false}', encoding="utf-8")
    storage.fetch_work_files(s, e, force=True)
    assert json.loads((work / "story_beat.json").read_text())["proceed"] is True


def test_stale_failed_uploads_do_not_block_cleanup(r2):
    """EP7: older failed rows of the same kind must not stop disk cleanup after a later send succeeded."""
    from dubstudio import storage
    import dubstudio.main as main
    c = r2["client"]
    s = c.post("/api/shows", json={"name": "Show", "code": "SHOW", "folder": str(r2["show"]), "preset": "WBM"}).json()
    ep = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 7}).json()
    db = main.db()
    eid = ep["id"]
    db.insert("uploads", episode_id=eid, kind="en_srt", name="old.srt", path="/x",
              key="shows/SHOW/ep7/out/old.srt", status="failed", created=1, size=1)
    db.insert("uploads", episode_id=eid, kind="en_srt", name="new.srt", path="/y",
              key="shows/SHOW/ep7/out/new.srt", status="done", created=2, size=2)
    db.insert("uploads", episode_id=eid, kind="final", name="v.mp4", path="/z",
              key="shows/SHOW/ep7/out/v.mp4", status="done", created=3, size=3)
    assert storage.blocking_failed_uploads(db, eid) == []
    all_failed = db.one("SELECT COUNT(*) AS n FROM uploads WHERE episode_id=? AND status='failed'", (eid,))
    assert all_failed["n"] == 1


def test_latest_failed_upload_does_block_cleanup(r2):
    """Wrong data: the current send of a kind failed. Cleanup must name that kind, not Process again."""
    from dubstudio import storage
    import dubstudio.main as main
    c = r2["client"]
    s = c.post("/api/shows", json={"name": "Show", "code": "SHOW", "folder": str(r2["show"]), "preset": "WBM"}).json()
    ep = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 8}).json()
    db = main.db()
    eid = ep["id"]
    db.insert("uploads", episode_id=eid, kind="en_srt", name="a.srt", path="/x",
              key="shows/SHOW/ep8/out/a.srt", status="done", created=1, size=1)
    db.insert("uploads", episode_id=eid, kind="en_srt", name="b.srt", path="/y",
              key="shows/SHOW/ep8/out/b.srt", status="failed", created=2, size=2)
    blocked = storage.blocking_failed_uploads(db, eid)
    assert len(blocked) == 1 and blocked[0]["kind"] == "en_srt" and blocked[0]["status"] == "failed"


def test_work_tar_unpacks_when_loose_config_is_missing(r2):
    """IT-DE 17: work tar on R2, no loose config.json. Fetch must unpack it so a retry can send."""
    import io, tarfile
    from dubstudio import storage
    c = r2["client"]
    s = c.post("/api/shows", json={"name": "Show", "code": "SHOW", "folder": str(r2["show"]), "preset": "WBM"}).json()
    ep = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 17}).json()
    import dubstudio.main as main
    e = main.db().one("SELECT * FROM episodes WHERE id=?", (ep["id"],))
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, body in (("config.json", b'{"labels": "IT,DE"}'),
                           ("manifest_groups.json", b'{"segments": [1]}'),
                           ("_cloud_chain.json", b'{"steps": []}')):
            info = tarfile.TarInfo(name); info.size = len(body)
            tf.addfile(info, io.BytesIO(body))
    storage.put_bytes(storage.work_key(s, e, "cloud/render_tail_work_in_abcd1234.tar.gz"), buf.getvalue())
    work = Path(e["work_dir"])
    assert not (work / "config.json").exists()
    got = storage.fetch_work_files(s, e, force=True)
    assert got >= 2
    assert json.loads((work / "config.json").read_text())["labels"] == "IT,DE"
    assert json.loads((work / "manifest_groups.json").read_text())["segments"] == [1]
    loose = storage.work_key(s, e, "config.json")
    assert storage.get_bytes(loose) == b'{"labels": "IT,DE"}'


def test_old_work_tar_names_look_like_work():
    from dubstudio import storage
    assert storage._tar_looks_like_work("cloud/cut_work_out.tar.gz")
    assert storage._tar_looks_like_work("cloud/cut_work_out_abcd1234.tar.gz")
    assert storage._tar_looks_like_work("cloud/cut_work_in.tar.gz")
    assert not storage._tar_looks_like_work("cloud/proxy_work_out.tar.gz")
    assert not storage._tar_looks_like_work("cloud/cut_out_in.tar.gz")


def test_unsuffixed_cut_tar_unpacks_the_edit_list_for_the_editor(r2):
    """WBT 75–82: older visits wrote `cut_work_out.tar.gz` (no send id). Fetch required `_work_out_`
    and skipped them, so Review said the edit list was not made yet."""
    import io, tarfile
    from dubstudio import storage
    c = r2["client"]
    s = c.post("/api/shows", json={"name": "Show", "code": "SHOW", "folder": str(r2["show"]), "preset": "WBM"}).json()
    ep = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 75}).json()
    import dubstudio.main as main
    e = main.db().one("SELECT * FROM episodes WHERE id=?", (ep["id"],))
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, body in (("config.json", b'{"labels": "DE,US"}'),
                           ("manifest.json", b'{"total_ms": 1000, "segments": []}')):
            info = tarfile.TarInfo(name); info.size = len(body)
            tf.addfile(info, io.BytesIO(body))
    storage.put_bytes(storage.work_key(s, e, "cloud/cut_work_out.tar.gz"), buf.getvalue())
    work = Path(e["work_dir"])
    got = storage.fetch_work_files(s, e, force=True, need_edit_list=True)
    assert got >= 2
    assert (work / "manifest.json").is_file()
    assert json.loads((work / "config.json").read_text())["labels"] == "DE,US"


def test_work_tar_unpacks_rows_json_when_config_already_exists(r2):
    """Odyssey 129: config.json was loose in R2, rows.json only in the cut tar. Lipsync retry must unpack it."""
    import io, tarfile
    from dubstudio import storage
    c = r2["client"]
    s = c.post("/api/shows", json={"name": "Show", "code": "SHOW", "folder": str(r2["show"]), "preset": "WBM"}).json()
    ep = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 129}).json()
    import dubstudio.main as main
    e = main.db().one("SELECT * FROM episodes WHERE id=?", (ep["id"],))
    work = Path(e["work_dir"])
    work.mkdir(parents=True, exist_ok=True)
    (work / "config.json").write_text('{"labels": "DE,US"}')
    storage.put_bytes(storage.work_key(s, e, "config.json"), b'{"labels": "DE,US"}')
    buf = io.BytesIO()
    body = b'{"rows": [], "repeat": {}}'
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("rows.json"); info.size = len(body)
        tf.addfile(info, io.BytesIO(body))
    storage.put_bytes(storage.work_key(s, e, "cloud/cut_work_out.tar.gz"), buf.getvalue())
    storage.fetch_work_files(s, e, force=True, need_files=("rows.json",))
    assert json.loads((work / "rows.json").read_text())["rows"] == []


def test_render_send_promotes_manifest_json_from_the_cut_tar(r2):
    """WBT 75–82 Render: config was in R2, the edit list lived only as manifest.json in cut_work_out.tar.gz.
    Sending render_tail used to refuse missing manifest_groups.json and never unpacked that tar."""
    import io, tarfile
    from dubstudio import storage, cloud
    c = r2["client"]
    s = c.post("/api/shows", json={"name": "Show", "code": "SHOW", "folder": str(r2["show"]), "preset": "WBM"}).json()
    ep = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 76}).json()
    import dubstudio.main as main
    e = main.db().one("SELECT * FROM episodes WHERE id=?", (ep["id"],))
    work = Path(e["work_dir"])
    work.mkdir(parents=True, exist_ok=True)
    (work / "config.json").write_text('{"labels": "DE,US"}')
    storage.put_bytes(storage.work_key(s, e, "config.json"), b'{"labels": "DE,US"}')
    buf = io.BytesIO()
    body = b'{"total_ms": 1000, "segments": [{"it_start_ms": 0, "it_end_ms": 1000}]}'
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("manifest.json"); info.size = len(body)
        tf.addfile(info, io.BytesIO(body))
    storage.put_bytes(storage.work_key(s, e, "cloud/cut_work_out.tar.gz"), buf.getvalue())
    cloud.ensure_work_for_cloud(s, e, "render_tail", log=lambda m: None)
    groups = json.loads((work / "manifest_groups.json").read_text())
    assert groups["segments"][0]["it_end_ms"] == 1000
    assert json.loads(storage.get_bytes(storage.work_key(s, e, "manifest_groups.json")))["total_ms"] == 1000


def test_fetch_does_not_unpack_tars_when_config_is_already_here(r2):
    """WBT 101-104: every proxy/words send unpacked every old tar looking for a manifest that does not exist yet."""
    import io, tarfile
    from dubstudio import storage
    c = r2["client"]
    s = c.post("/api/shows", json={"name": "Show", "code": "SHOW", "folder": str(r2["show"]), "preset": "WBM"}).json()
    ep = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 19}).json()
    import dubstudio.main as main
    e = main.db().one("SELECT * FROM episodes WHERE id=?", (ep["id"],))
    work = Path(e["work_dir"])
    work.mkdir(parents=True, exist_ok=True)
    (work / "config.json").write_text('{"labels": "DE,US"}')
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        body = b'{"from": "tar"}'
        info = tarfile.TarInfo("extra.json"); info.size = len(body)
        tf.addfile(info, io.BytesIO(body))
    storage.put_bytes(storage.work_key(s, e, "cloud/words_work_in_ffff.tar.gz"), buf.getvalue())
    storage.fetch_work_files(s, e, force=True)
    assert not (work / "extra.json").exists()
    assert (work / "config.json").read_text() == '{"labels": "DE,US"}'


def test_empty_work_tar_does_not_invent_config(r2):
    """Wrong data: a tar with only _cloud_chain.json is not a config. Sending must still fail."""
    import io, tarfile
    from dubstudio import storage, cloud
    c = r2["client"]
    s = c.post("/api/shows", json={"name": "Show", "code": "SHOW", "folder": str(r2["show"]), "preset": "WBM"}).json()
    ep = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 18}).json()
    import dubstudio.main as main
    e = main.db().one("SELECT * FROM episodes WHERE id=?", (ep["id"],))
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        body = b'{"steps": [], "place": {}}'
        info = tarfile.TarInfo("_cloud_chain.json"); info.size = len(body)
        tf.addfile(info, io.BytesIO(body))
    storage.put_bytes(storage.work_key(s, e, "cloud/render_tail_work_in_deadbeef.tar.gz"), buf.getvalue())
    logs = []
    with pytest.raises(RuntimeError, match="cannot send render"):
        cloud.ensure_work_for_cloud(s, e, "render", log=logs.append)
    assert not (Path(e["work_dir"]) / "config.json").exists()


def test_english_srt_comes_from_r2_out_when_the_box_is_empty(r2):
    """Translate writes `{pre}_english_google.srt` under `…/epN/out/`. An empty API disk still lists it
    in the bin and fills S2 from that object — same local-or-cloud path as the other bin files."""
    from dubstudio import storage
    from test_uploads_queue import episode_with_files
    c = r2["client"]
    s = c.post("/api/shows", json={"name": "Show", "code": "SHOW", "folder": str(r2["show"]), "preset": "WBM"}).json()
    ep = episode_with_files(c, s, number=27)
    import dubstudio.main as main
    e = main.db().one("SELECT * FROM episodes WHERE id=?", (ep["id"],))
    show, ep_row, assets, ctx = main._ep_ctx(ep["id"])
    name = Path(ctx["name_en_srt"]).name
    assert not Path(ctx["name_en_srt"]).exists()
    body = b"1\n00:00:00,000 --> 00:00:01,500\nhello from out\n"
    storage.put_bytes(storage.out_key(s, e, name), body)

    files = c.get(f"/api/episodes/{ep['id']}/bin").json()["files"]
    row = next((f for f in files if f["kind"] == "en_srt"), None)
    assert row and row.get("in_cloud") is True and row["name"] == name
    r = c.get(f"/api/episodes/{ep['id']}/bin/file/en_srt", follow_redirects=False)
    assert r.status_code == 307 and "X-Amz-Signature=" in r.headers["location"]
    assert httpx.get(r.headers["location"]).content == body

    cues = main._subs(ep["id"], ctx)["subs"]["en"]
    assert any("hello from out" in (c.get("text") or "") for c in cues)
    assert Path(ctx["name_en_srt"]).read_bytes() == body


def test_the_bin_lists_a_file_that_is_only_in_the_cloud(r2):
    """After `cleanup` the SRTs are not on disk any more. The bin still offers them, and downloading one goes
    straight to R2."""
    from dubstudio import storage
    from test_uploads_queue import episode_with_files
    c = r2["client"]
    s = c.post("/api/shows", json={"name": "Show", "code": "SHOW", "folder": str(r2["show"]), "preset": "WBM"}).json()
    ep = episode_with_files(c, s, number=25)                   # the episode needs its files for the plan to build
    import dubstudio.main as main
    e = main.db().one("SELECT * FROM episodes WHERE id=?", (ep["id"],))
    show, ep_row, assets, ctx = main._ep_ctx(ep["id"])
    srt = ctx.get("sub_srt")
    assert srt and not Path(srt).exists()                      # nothing was processed here
    storage.put_bytes(storage.work_key(s, e, Path(srt).name), b"1\n00:00:01,000 --> 00:00:02,000\nciao\n")

    files = c.get(f"/api/episodes/{ep['id']}/bin").json()["files"]
    row = next((f for f in files if f["kind"] == "dub_srt"), None)
    assert row and row["in_cloud"] is True and row["size"] > 0
    r = c.get(f"/api/episodes/{ep['id']}/bin/file/dub_srt", follow_redirects=False)
    assert r.status_code == 307 and "X-Amz-Signature=" in r.headers["location"]
    assert httpx.get(r.headers["location"]).content.endswith(b"ciao\n")


def test_an_input_is_found_even_when_the_row_has_no_key(r2):
    """An episode made from a Mac folder has no `r2_key`, and the copy in R2 may be under another name (a cloud
    step put it there). The one file in that kind's folder is used -- but only if there is exactly one."""
    from dubstudio import storage
    c = r2["client"]
    s = c.post("/api/shows", json={"name": "Show", "code": "SHOW", "folder": str(r2["show"]), "preset": "WBM"}).json()
    ep = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 26}).json()
    import dubstudio.main as main
    e = main.db().one("SELECT * FROM episodes WHERE id=?", (ep["id"],))
    # an episode made from a Mac folder: a path on disk, no r2_key
    main.db().insert("assets", episode_id=e["id"], kind="dub_audio", role="input",
                     path=str(Path(e["work_dir"]) / "Episode 26 original name.mp3"), size=5)
    a = main.db().one("SELECT * FROM assets WHERE episode_id=? AND kind='dub_audio'", (e["id"],))
    assert main._input_in_cloud(s, e, a, "dub_audio") is None

    storage.put_bytes(f"{storage.episode_prefix(s, e)}/input/dub_audio/dub.mp3", b"audio")
    assert main._input_in_cloud(s, e, a, "dub_audio").endswith("/dub_audio/dub.mp3")
    r = c.get(f"/api/episodes/{ep['id']}/media/dub_audio", follow_redirects=False)
    assert r.status_code == 307

    storage.put_bytes(f"{storage.episode_prefix(s, e)}/input/dub_audio/another.mp3", b"audio")
    assert main._input_in_cloud(s, e, a, "dub_audio") is None   # two candidates: do not guess


def test_the_owner_can_save_the_keys_from_the_settings_page(r2, monkeypatch):
    """PUT /api/settings/storage writes app/.env; the keys are never sent back."""
    c = r2["client"]
    for k in ("R2_ENDPOINT", "R2_BUCKET", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"):
        monkeypatch.delenv(k, raising=False)                     # the env wins over the file: take it away first
    r = c.put("/api/settings/storage", json={"account_id": "acc123", "bucket": "mybucket", "endpoint": r2["url"],
                                             "key_id": "k1", "secret": "s1", "prefix": "studio"})
    assert r.status_code == 200
    body = r.json()
    assert body["bucket"] == "mybucket" and body["prefix"] == "studio" and body["keys_set"] is True
    assert "secret" not in str(body) and "s1" not in str(body)
    env_text = (r2["tmp"] / ".env").read_text()
    assert "R2_BUCKET=mybucket" in env_text and "R2_SECRET_ACCESS_KEY=s1" in env_text
    assert oct((r2["tmp"] / ".env").stat().st_mode)[-3:] == "600"
    # an empty key field keeps the saved key
    c.put("/api/settings/storage", json={"bucket": "mybucket", "endpoint": r2["url"], "key_id": "", "secret": ""})
    assert "R2_SECRET_ACCESS_KEY=s1" in (r2["tmp"] / ".env").read_text()


@pytest.mark.skipif(not os.environ.get("DUBSTUDIO_LIVE_R2"), reason="set DUBSTUDIO_LIVE_R2=1 for a real round trip")
def test_live_r2(env):
    """One real object in the owner's bucket: put, list, download link, delete (a few bytes, costs nothing)."""
    import dubstudio.envfile as envfile_mod, importlib
    from pathlib import Path
    monkey = Path(__file__).resolve().parents[2] / ".env"        # the real app/.env (not the test one)
    envfile_mod.ROOT = monkey.parent
    envfile_mod._cache["mtime"] = 0
    from dubstudio import storage
    assert storage.configured(), "no R2 keys in app/.env"
    key = storage._key("checks", f"live-{int(time.time())}.txt")
    storage.put_bytes(key, b"dub studio live check", "text/plain")
    try:
        assert storage.get_bytes(key) == b"dub studio live check"
        assert any(o["key"] == key for o in storage.listing("checks")["objects"])
        import httpx
        assert httpx.get(storage.presign(key, 120)).content == b"dub studio live check"
    finally:
        storage.delete(key)
    assert storage.head(key) is None


# ---------------- the queue / events services (local Docker: app/docker-compose.yml) ----------------
@pytest.mark.skipif(not os.environ.get("REDIS_URL"), reason="set REDIS_URL (docker-compose up) for the Redis check")
def test_live_events_go_through_redis():
    """With REDIS_URL set, every event goes through Redis, so a browser on any API replica sees a step running on
    any worker. Without it the events stay in this process (one machine)."""
    import asyncio, queue
    from dubstudio.events import Bus
    a, b = Bus(), Bus()                                   # two 'processes'
    assert a.connect_redis(os.environ["REDIS_URL"]) and b.connect_redis(os.environ["REDIS_URL"])
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    q = b.subscribe(loop)
    time.sleep(0.4)                                       # the subscriber is listening
    a.publish("job", 7, 3, store=False, step="render", status="running")
    got = asyncio.run_coroutine_threadsafe(asyncio.wait_for(q.get(), 5), loop).result()
    assert got["kind"] == "job" and got["episode_id"] == 7 and got["data"]["step"] == "render"
    loop.call_soon_threadsafe(loop.stop)


def test_clean_scratch_always_drops_segment_caches(tmp_path):
    """CLEAN_WORK defaults off so the editor's proxy stays, but segs_groups must still go or Render fills up
    (TAB EP53: 50 GB gone after CHAIN OK because cleanup never ran and segs were not in the delete list)."""
    from dubstudio import storage
    work = tmp_path / "work"
    (work / "segs_groups" / "000.mp4").parent.mkdir(parents=True)
    (work / "segs_groups" / "000.mp4").write_bytes(b"x" * 200)
    (work / "segs" / "a.mp4").parent.mkdir(parents=True)
    (work / "segs" / "a.mp4").write_bytes(b"y")
    (work / "proxy.mp4").write_bytes(b"proxy")
    (work / "config.json").write_text("{}")
    (work / "silent_groups.mp4").write_bytes(b"silent")
    (work / "thumbs" / "00000000_80.jpg").parent.mkdir()
    (work / "thumbs" / "00000000_80.jpg").write_bytes(b"jpg")

    class FakeDb:
        def q(self, *a, **k):
            return []

    out = storage.clean_scratch(FakeDb(), {"id": 1, "work_dir": str(work)}, keep_work=True, log=lambda m: None)
    assert "segs_groups" in out["removed"] and "segs" in out["removed"]
    assert "silent_groups.mp4" in out["removed"]
    assert not (work / "segs_groups").exists()
    assert not (work / "segs").exists()
    assert not (work / "silent_groups.mp4").exists()
    assert (work / "proxy.mp4").exists()
    assert (work / "config.json").exists()
    assert (work / "thumbs" / "00000000_80.jpg").exists()


def test_drop_render_scratch_tree_clears_neighbour_episodes(tmp_path):
    from dubstudio import storage
    lib = tmp_path / "work"
    for n in (52, 53):
        segs = lib / f"TAB_ep{n}" / "segs_groups"
        segs.mkdir(parents=True)
        (segs / "000.mp4").write_bytes(b"x" * 50)
    out = storage.drop_render_scratch_tree(lib, log=lambda m: None)
    assert out["folders"] == 2
    assert not (lib / "TAB_ep52" / "segs_groups").exists()
    assert not (lib / "TAB_ep53" / "segs_groups").exists()


def test_free_disk_drops_published_videos_when_scratch_is_already_gone(tmp_path, monkeypatch):
    """TAB EP31: 0.0 GB free, segs already absent, so the old scratch drop freed nothing and mksrt
    could not download a small SRT tar. Published mp4s and a neighbour's intermediates must go."""
    import shutil
    from dubstudio import storage
    lib = tmp_path / "library"
    work_root = lib / "work"
    cur = work_root / "TABPGCIT_ep31"
    other = work_root / "TABPGCIT_ep52"
    cur.mkdir(parents=True); other.mkdir(parents=True)
    (cur / "proxy_540.mp4").write_bytes(b"P" * 80)
    (other / "video_groups_nosubs.mp4").write_bytes(b"V" * 400)
    (other / "lips_nets" / "a.json").parent.mkdir()
    (other / "lips_nets" / "a.json").write_bytes(b"L" * 200)
    (other / "proxy_540.mp4").write_bytes(b"Q" * 120)
    published = tmp_path / "out" / "TABPGCIT_EP52_IT_final_clean.mp4"
    published.parent.mkdir()
    published.write_bytes(b"M" * 800)
    leftover = other / "silent_old.mp4"
    leftover.write_bytes(b"T" * 300)

    class DB:
        def q(self, *a, **k):
            return [{"path": str(published), "episode_id": 52}]

    monkeypatch.setattr(shutil, "disk_usage", lambda p: type("U", (), {"free": 0, "used": 50e9, "total": 50e9})())
    out = storage.free_disk(cur, log=lambda m: None, db=DB(), keep_episode_id=31)
    assert out["freed"] >= 800 + 400 + 300
    assert not published.exists()
    assert not leftover.exists()
    assert not (other / "video_groups_nosubs.mp4").exists()
    assert not (other / "lips_nets").exists()
    assert not (other / "proxy_540.mp4").exists()
    assert (cur / "proxy_540.mp4").exists()


def test_free_disk_does_not_delete_an_in_flight_download(tmp_path, monkeypatch):
    """WBT 105: `_850_proxy_work_in.tar.gz` vanished while another episode packed. Keep every episode's pack tar."""
    import shutil
    from dubstudio import storage
    work_root = tmp_path / "library" / "work"
    cur = work_root / "IMTSITDE_ep15"
    cur.mkdir(parents=True)
    part = work_root / "_743_render_tail_out_back.tar.gz.part"
    mine = work_root / "_743_render_tail_work_in.tar.gz"
    other = work_root / "_752_render_tail_work_in.tar.gz"
    part.write_bytes(b"P" * 100)
    mine.write_bytes(b"M" * 50)
    other.write_bytes(b"O" * 80)
    monkeypatch.setattr(shutil, "disk_usage", lambda p: type("U", (), {"free": 0, "used": 50e9, "total": 50e9})())
    storage.free_disk(cur, log=lambda m: None, db=None, keep_episode_id=743)
    assert part.exists()
    assert mine.exists()
    assert other.exists()


def test_dub_preview_json_does_not_need_the_local_master(tmp_path):
    from dubstudio import timeline as tlm
    work = tmp_path / "WBTDEUS_ep101"
    work.mkdir()
    gone = work / "input" / "dub_audio" / "ep.mp3"
    tlm.record_dub_preview(work, str(gone), size=1234, mtime=99)
    body = json.loads((work / "dub_preview.json").read_text())
    assert body["src"] == str(gone) and body["size"] == 1234
    assert not gone.exists()


def test_free_parked_media_drops_review_inputs_already_in_r2(tmp_path):
    from dubstudio import storage
    from dubstudio.db import DB
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="TGS", code="TGSITUS", folder=str(tmp_path), profile={})
    work = tmp_path / "TGSITUS_ep6"
    work.mkdir()
    vid = work / "input.mp4"
    vid.write_bytes(b"V" * 200)
    (work / "segs" / "000.mp4").parent.mkdir()
    (work / "segs" / "000.mp4").write_bytes(b"S" * 80)
    (work / "proxy.mp4").write_bytes(b"P" * 40)
    eid = db.insert("episodes", show_id=sid, number=6, status="review",
                    work_dir=str(work), output_dir=str(tmp_path / "out"))
    db.insert("assets", episode_id=eid, kind="src_video", path=str(vid), role="input",
              r2_key="shows/TGS/ep6/in.mp4", size=200)
    out = storage.free_parked_media(db, log=lambda m: None)
    assert out["episodes"] == 1
    assert not vid.exists()
    assert not (work / "segs").exists()
    assert not (work / "proxy.mp4").exists()


def test_daily_cleanup_drops_done_episode_leftovers_and_keeps_active(tmp_path, monkeypatch):
    """Finished TAB episodes leave source video, published masters, segs, and pack tars on the 200 GB
    disk. A once-a-day pass removes those (they are already in R2) and leaves a processing episode alone."""
    import shutil
    from dubstudio import storage
    lib = tmp_path / "library"
    work_root = lib / "work"
    done_w = work_root / "TABPGCIT_ep10"
    live_w = work_root / "TABPGCIT_ep99"
    out_dir = lib / "output" / "ep10"
    done_w.mkdir(parents=True)
    live_w.mkdir(parents=True)
    out_dir.mkdir(parents=True)
    src = done_w / "input" / "10.mp4"
    src.parent.mkdir()
    src.write_bytes(b"S" * 400)
    (done_w / "segs_groups" / "000.mp4").parent.mkdir()
    (done_w / "segs_groups" / "000.mp4").write_bytes(b"G" * 200)
    (done_w / "video_groups_nosubs.mp4").write_bytes(b"V" * 150)
    (done_w / "proxy.mp4").write_bytes(b"P" * 80)
    (done_w / "config.json").write_text("{}")
    (done_w / "thumbs" / "a.jpg").parent.mkdir()
    (done_w / "thumbs" / "a.jpg").write_bytes(b"jpg")
    published = out_dir / "TABPGCIT_EP10_IT_final_clean.mp4"
    published.write_bytes(b"M" * 800)
    old_tar = work_root / "_10_mksrt_dub_work_back.tar.gz"
    old_tar.write_bytes(b"T" * 300)
    os.utime(old_tar, (time.time() - 3 * 3600, time.time() - 3 * 3600))
    fresh_tar = work_root / "_99_render_work_in.tar.gz"
    fresh_tar.write_bytes(b"N" * 50)
    (live_w / "segs" / "000.mp4").parent.mkdir()
    (live_w / "segs" / "000.mp4").write_bytes(b"L" * 100)
    (live_w / "src.mp4").write_bytes(b"LIVE")

    class DB:
        def q(self, sql, args=()):
            if "FROM episodes" in sql:
                return [
                    {"id": 10, "status": "done", "work_dir": str(done_w), "output_dir": str(out_dir),
                     "updated": time.time() - 2 * 86400},
                    {"id": 99, "status": "processing", "work_dir": str(live_w), "output_dir": str(lib / "output" / "ep99"),
                     "updated": time.time()},
                ]
            if "FROM uploads" in sql:
                return [{"path": str(published), "episode_id": 10}]
            if "FROM assets" in sql:
                return [{"path": str(src), "kind": "src_video", "r2_key": "shows/TAB/ep10/10.mp4"}]
            return []

    monkeypatch.setattr(shutil, "disk_usage",
                        lambda p: type("U", (), {"free": 35e9, "used": 165e9, "total": 200e9})())
    out = storage.daily_cleanup(DB(), lib, log=lambda m: None, keep_episode_ids={99})
    assert out["freed"] >= 400 + 200 + 150 + 800 + 300
    assert not src.exists()
    assert not published.exists()
    assert not old_tar.exists()
    assert not (done_w / "segs_groups").exists()
    assert not (done_w / "video_groups_nosubs.mp4").exists()
    assert (done_w / "proxy.mp4").exists()
    assert (done_w / "config.json").exists()
    assert (done_w / "thumbs" / "a.jpg").exists()
    assert fresh_tar.exists()
    assert (live_w / "segs" / "000.mp4").exists()
    assert (live_w / "src.mp4").exists()


def test_disk_report_reads_this_box(tmp_path, monkeypatch):
    import shutil
    from dubstudio import storage
    lib = tmp_path / "library"
    lib.mkdir()
    monkeypatch.setattr(shutil, "disk_usage",
                        lambda p: type("U", (), {"free": 5.2e9, "used": 194.8e9, "total": 200e9})())
    out = storage.disk_report(lib)
    assert out["ok"] is True
    assert out["free_gb"] == 5.2
    assert out["used_gb"] == 194.8
    assert out["total_gb"] == 200.0


def test_purge_idle_work_drops_other_episode_folders(tmp_path):
    from dubstudio import storage
    from dubstudio.db import DB
    lib = tmp_path / "library"
    work = lib / "work"
    live = work / "BODDEUS_ep1"
    other = work / "TBK_ep203"
    out_other = tmp_path / "out203"
    live.mkdir(parents=True)
    other.mkdir(parents=True)
    out_other.mkdir()
    (live / "src.mp4").write_bytes(b"LIVE")
    (other / "proxy.mp4").write_bytes(b"P" * 80)
    (out_other / "old.mp4").write_bytes(b"O" * 40)
    (work / "_885_mksrt_dub_work_in.tar.gz").write_bytes(b"T" * 30)
    db = DB(tmp_path / "t.db")
    sid = db.insert("shows", name="BOD", code="BODDEUS", folder=str(tmp_path), profile={})
    live_id = db.insert("episodes", show_id=sid, number=1, status="processing",
                        work_dir=str(live), output_dir=str(tmp_path / "out1"))
    db.insert("episodes", show_id=sid, number=203, status="processing",
              work_dir=str(other), output_dir=str(out_other))
    live_tar = work / f"_{live_id}_episode_cpu_work_in.tar.gz"
    live_tar.write_bytes(b"N" * 20)
    out = storage.purge_idle_work(db, lib, keep_episode_ids={live_id}, log=lambda m: None)
    assert out["freed"] >= 80 + 40 + 30
    assert (live / "src.mp4").exists()
    assert live_tar.exists()
    assert not other.exists()
    assert not out_other.exists()
    assert not (work / "_885_mksrt_dub_work_in.tar.gz").exists()


def test_maybe_daily_cleanup_runs_once_per_day(tmp_path, monkeypatch):
    from dubstudio import storage
    lib = tmp_path / "library"
    lib.mkdir()
    work = lib / "work"
    work.mkdir()
    t0 = 1_700_000_000
    (work / "_old.tar.gz").write_bytes(b"T" * 40)
    os.utime(work / "_old.tar.gz", (t0 - 3 * 3600, t0 - 3 * 3600))

    class DB:
        def q(self, *a, **k):
            return []

    first = storage.maybe_daily_cleanup(DB(), lib, now_ts=t0, log=lambda m: None)
    assert first is not None and first["freed"] >= 40
    assert not (work / "_old.tar.gz").exists()
    (work / "_old.tar.gz").write_bytes(b"T" * 40)
    os.utime(work / "_old.tar.gz", (t0 - 3 * 3600, t0 - 3 * 3600))
    second = storage.maybe_daily_cleanup(DB(), lib, now_ts=t0 + 60, log=lambda m: None)
    assert second is None
    assert (work / "_old.tar.gz").exists()
    later = storage.maybe_daily_cleanup(DB(), lib, now_ts=t0 + storage.CLEANUP_INTERVAL + 1, log=lambda m: None)
    assert later is not None
    assert not (work / "_old.tar.gz").exists()


def test_daily_cleanup_leaves_young_done_episodes_when_disk_is_not_tight(tmp_path, monkeypatch):
    import shutil
    from dubstudio import storage
    lib = tmp_path / "library"
    work = lib / "work" / "TAB_ep1"
    work.mkdir(parents=True)
    src = work / "1.mp4"
    src.write_bytes(b"S" * 100)

    class DB:
        def q(self, sql, args=()):
            if "FROM episodes" in sql:
                return [{"id": 1, "status": "done", "work_dir": str(work), "output_dir": str(work),
                         "updated": time.time()}]
            return []

    monkeypatch.setattr(shutil, "disk_usage",
                        lambda p: type("U", (), {"free": 80e9, "used": 120e9, "total": 200e9})())
    storage.daily_cleanup(DB(), lib, log=lambda m: None)
    assert src.exists()


@pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="set DATABASE_URL (docker-compose up) for the Postgres check")
def test_the_app_runs_on_postgres(env):
    """The same suite runs end to end on Postgres; this one states it plainly."""
    import dubstudio.main as main
    assert main.db().kind == "postgres"
    c = env["client"]
    s = c.post("/api/shows", json={"name": "PG", "code": "PGS", "preset": "WBM"}).json()
    assert s["id"] and c.get(f"/api/shows/{s['id']}").json()["code"] == "PGS"
    assert c.get("/api/auth/me").json()["user"]["role"] == "admin"


@pytest.mark.skipif(not os.environ.get("DUBSTUDIO_PG"), reason="needs a Postgres (DUBSTUDIO_PG=postgresql://…)")
def test_two_processes_can_start_against_the_same_postgres_at_once(monkeypatch):
    """Render runs WEB_CONCURRENCY uvicorn processes, so two of them build the schema at the same moment.
    `CREATE TABLE IF NOT EXISTS` is not atomic against another session doing the same: both look, both see nothing,
    both create, and the loser died with "duplicate key value violates pg_type_typname_nsp_index". It happened on
    the very first real deploy."""
    import threading as th
    import psycopg
    from dubstudio.db import DB
    base = os.environ["DUBSTUDIO_PG"]
    name = "ds_race_test"
    with psycopg.connect(base, autocommit=True) as c:
        c.execute(f"DROP DATABASE IF EXISTS {name}")
        c.execute(f"CREATE DATABASE {name}")
    url = base.rsplit("/", 1)[0] + "/" + name
    monkeypatch.setenv("DATABASE_URL", url)

    errors, dbs, ready = [], [], th.Barrier(4)

    def start():
        try:
            ready.wait(timeout=20)                 # all four at the same instant, which is the whole point
            dbs.append(DB(None))
        except Exception as ex:
            errors.append(repr(ex))

    ts = [th.Thread(target=start) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(60)
    assert not errors, errors
    assert len(dbs) == 4
    assert dbs[0].one("SELECT COUNT(*) AS n FROM users")["n"] == 0
    for d in dbs:
        d.close()


def test_lips_nets_json_is_fetched_as_a_work_file():
    from dubstudio.storage import _work_wanted
    assert _work_wanted("lips_nets/ranges.json")
    assert _work_wanted("prep.json")
    assert not _work_wanted("lips_nets/thumbs/x.jpg")
    assert not _work_wanted("_cloud_chain.json")
    assert not _work_wanted("_cloud_chain.py")
    assert not _work_wanted("lips_nets/range_105_120.json")
    assert not _work_wanted("lips_mesh/range_285_300.json")
    assert _work_wanted("source_fade.json")


def test_publish_does_not_put_lip_piece_json_or_fail_the_episode(tmp_path, monkeypatch):
    """WBT 117 / TGS 16 / IMTSITDE 43: publish PUT every lips_nets/range_*.json, R2 500, episode Failed."""
    from dubstudio import storage
    work = tmp_path / "W"
    (work / "lips_nets").mkdir(parents=True)
    (work / "lips_nets" / "ranges.json").write_text("[]")
    (work / "lips_nets" / "range_105_120.json").write_text("{}")
    (work / "source_fade.json").write_text("{}")
    show = {"code": "WBTDEUS", "id": 1}
    ep = {"id": 1, "number": 117, "work_dir": str(work)}
    put = []

    def fake_put(path, key, **kw):
        name = Path(path).name
        put.append(name)
        if name == "source_fade.json":
            raise RuntimeError("R2 PUT x: HTTP 500 We encountered an internal error. Please try again.")
        return {"key": key, "size": 1}

    monkeypatch.setattr(storage, "configured", lambda: True)
    monkeypatch.setattr(storage, "queue_uploads", lambda *a, **k: [])
    monkeypatch.setattr(storage, "put_file", fake_put)
    monkeypatch.setattr(storage, "work_key", lambda s, e, rel: str(rel))
    logs = []
    out = storage.publish_outputs(None, show, ep, [], work_dir=str(work), log=logs.append)
    assert "ranges.json" in put
    assert "range_105_120.json" not in put
    assert out["work_files"] >= 1
    assert out["work_skipped"] >= 1
    assert any("source_fade.json" in m for m in logs)
