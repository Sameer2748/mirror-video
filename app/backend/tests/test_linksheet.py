"""Link-sheet download: parse the four columns, fetch the files, one download at a time.

Runs against a throwaway database and a local file server. It never starts the pipeline loop, so a
download cannot take a CPU slot.
"""
import os
os.environ["DATABASE_URL"] = "sqlite"

import copy
import shutil
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from dubstudio import linksheet, presets, storage
from dubstudio.db import DB, now
from dubstudio.runner import Runner

storage.configured = lambda: False

ROOT = Path(tempfile.mkdtemp(prefix="linksheet-"))
MEDIA = ROOT / "media"
MEDIA.mkdir()


def test_header_titles_are_read_by_their_words(tmp_path):
    """A sheet whose audio or script title is worded differently still has its header read (not row 1 as data)."""
    url = "https://example.com/f"
    for titles in (
        "Episode Number,Source Video Link,Audio Link,Script Link",
        "Episode Number,Source Video,Audio File,Script File",
        "Episode Number,Source Video,Dubbed Audio,Script",
        "Episode Number,Source Video,Audio (mp3),Script (docx)",
        "Episode Number,Source Video URL,Target Audio URL,Target Script URL",
        "Episode Number,Video Link,Dub Audio Link,Dub Script Link",
    ):
        p = tmp_path / "s.csv"
        p.write_text(f"{titles}\n3,{url}/v,{url}/a,{url}/s\n", encoding="utf-8")
        rows = linksheet.parse_sheet(p)
        assert [r["number"] for r in rows] == [3], titles
        assert rows[0]["video"].endswith("/v") and rows[0]["audio"].endswith("/a") and rows[0]["script"].endswith("/s"), titles


def test_sheet_accepts_excel_float_episode_181_dot_0(tmp_path):
    url = "https://example.com/f"
    p = tmp_path / "s.csv"
    p.write_text(
        f"Episode Number,Source Video,Audio,Script\n"
        f"181.0,{url}/v,{url}/a,{url}/s\n",
        encoding="utf-8")
    rows = linksheet.parse_sheet(p)
    assert [r["number"] for r in rows] == [181]


def test_xlsx_google_sheets_number_cells_181_182(tmp_path):
    """Sheets shows 181; the xlsx number cell is a float 181.0."""
    import openpyxl
    url = "https://external-cdn.morphic.com/x"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Episode Number", "Source Video", "Audio", "Script"])
    ws.append([181.0, url + "/v181", url + "/a181", url + "/s181"])
    ws.append([182.0, url + "/v182", url + "/a182", url + "/s182"])
    p = tmp_path / "godseed.xlsx"
    wb.save(p)
    rows = linksheet.parse_sheet(p)
    assert [r["number"] for r in rows] == [181, 182]


def test_sheet_allows_179a_and_179b_as_separate_episodes(tmp_path):
    url = "https://example.com/f"
    p = tmp_path / "s.csv"
    p.write_text(
        f"Episode Number,Source Video,Audio,Script\n"
        f"179a,{url}/v1,{url}/a,{url}/s\n"
        f"179b,{url}/v2,{url}/a,{url}/s\n"
        f"179,{url}/v0,{url}/a,{url}/s\n",
        encoding="utf-8")
    rows = linksheet.parse_sheet(p)
    assert [r["number"] for r in rows] == [179001, 179002, 179]
    assert rows[0]["video"].endswith("/v1") and rows[1]["video"].endswith("/v2")


def test_a_sheet_with_unknown_titles_says_which_titles_it_found(tmp_path):
    p = tmp_path / "s.csv"
    p.write_text(f"Episode Number,Source Video,Name,Notes\n3,{'https://x.y/v'},a,b\n", encoding="utf-8")
    try:
        linksheet.parse_sheet(p)
        raise SystemExit("unknown titles should be refused")
    except ValueError as ex:
        msg = str(ex)
        assert "'Episode Number'" in msg and "'Source Video'" in msg and "'Notes'" in msg, msg
        assert "not a whole number" not in msg


def test_localisation_sheet_is_not_taken_for_a_link_sheet(tmp_path):
    p = tmp_path / "names.csv"
    p.write_text("source name,target name\naiden,Alessandro\n", encoding="utf-8")
    try:
        linksheet.parse_sheet(p)
        raise SystemExit("a names sheet should be refused")
    except ValueError as ex:
        assert "first row" in str(ex)


def _make_media():
    import subprocess
    subprocess.check_call([
        "ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=10", "-t", "1",
        "-pix_fmt", "yuv420p", str(MEDIA / "ep.mp4"),
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.check_call([
        "ffmpeg", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
        str(MEDIA / "ep.mp3"),
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    (MEDIA / "ep.txt").write_text("Francis looked at Lewis.\n", encoding="utf-8")
    (MEDIA / "page.html").write_text("<html><body>not a file</body></html>", encoding="utf-8")


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        name = self.path.split("?")[0].lstrip("/")
        path = MEDIA / name
        if not path.is_file():
            self.send_error(404)
            return
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        return


def _wait(db, iid, timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        row = db.one("SELECT status, message FROM link_imports WHERE id=?", (iid,))
        if row["status"] in ("done", "failed"):
            return row
        time.sleep(0.05)
    raise AssertionError(f"import {iid} still running")


def test_xlsx_uses_the_url_under_a_filename_hyperlink(tmp_path):
    """Paste from Drive: the cell shows TGS EPISODE 05.mp4, the Drive URL is the hyperlink."""
    import openpyxl
    drive = "https://drive.google.com/open?id=1uTM2OaZCK9dVideo05"
    audio = "https://drive.google.com/file/d/audio05id/view"
    script = "https://docs.google.com/document/d/script05id/edit"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Episode", "Source video", "Audio", "Script"])
    ws.append([5, "TGS EPISODE 05.mp4", "ep05.mp3", "ep05.docx"])
    ws.cell(2, 2).hyperlink = drive
    ws.cell(2, 3).hyperlink = audio
    ws.cell(2, 4).value = f'=HYPERLINK("{script}","ep05.docx")'
    p = tmp_path / "drive_names.xlsx"
    wb.save(p)
    rows = linksheet.parse_sheet(p)
    assert rows[0]["number"] == 5
    assert rows[0]["video"] == drive
    assert rows[0]["audio"] == audio
    assert rows[0]["script"] == script
    assert "export=download" in linksheet.direct_url(rows[0]["video"])
    assert "1uTM2OaZCK9dVideo05" in linksheet.direct_url(rows[0]["video"])


def test_sheets_google_url_wrapper_is_unwrapped(tmp_path):
    import openpyxl
    real = "https://drive.google.com/file/d/abc123xyz/view"
    wrapped = "https://www.google.com/url?q=" + real + "&sa=D&source=editors"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Episode", "Source video", "Audio", "Script"])
    ws.append([6, "clip.mp4", "https://example.com/a.mp3", "https://example.com/s.docx"])
    ws.cell(2, 2).hyperlink = wrapped
    p = tmp_path / "wrap.xlsx"
    wb.save(p)
    rows = linksheet.parse_sheet(p)
    assert rows[0]["video"] == real


def test_drive_download_urls_include_both_hosts():
    urls = linksheet.download_urls("https://drive.google.com/open?id=abc123xyz")
    assert "usercontent.google.com/download" in urls[0]
    assert "drive.google.com/uc?export=download" in urls[1]


def test_drive_view_url_is_not_used_as_the_filename():
    """IMTSITDE 11: Drive /file/d/…/view became the filename `view`."""
    try:
        linksheet._filename("https://drive.google.com/file/d/abc/view", {}, "src_video")
        raise SystemExit("a view page must not pass as a video")
    except ValueError as ex:
        assert "view" in str(ex) or "mp4" in str(ex)


def test_virus_scan_html_without_download_form_still_yields_a_confirm_url():
    html = ('<html><input name="id" value="abc123xyzfileid">'
            '<input name="confirm" value="t"><input name="uuid" value="u-1"></html>')
    url = linksheet._confirm_from_html(html)
    assert "id=abc123xyzfileid" in url and "confirm=t" in url and "uuid=u-1" in url


def test_fetch_follows_a_virus_scan_page_then_saves_the_file(tmp_path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    mp4 = b"\x00\x00\x00\x18ftypmp42" + b"x" * 200

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            if "confirm=t" in self.path and "id=abc123xyzfileid" in self.path:
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Disposition", 'attachment; filename="ep.mp4"')
                self.send_header("Content-Length", str(len(mp4)))
                self.end_headers()
                self.wfile.write(mp4)
                return
            host = f"http://127.0.0.1:{self.server.server_address[1]}"
            page = (f'<html><form id="download-form" action="{host}/dl">'
                    f'<input name="id" value="abc123xyzfileid">'
                    f'<input name="confirm" value="t"></form></html>').encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)

        def log_message(self, *_):
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    old_sleep = linksheet.time.sleep
    linksheet.time.sleep = lambda s: None
    try:
        p = linksheet.fetch(f"http://127.0.0.1:{srv.server_address[1]}/view", tmp_path / "got", "src_video")
        assert p.is_file() and p.stat().st_size == len(mp4)
    finally:
        linksheet.time.sleep = old_sleep
        srv.shutdown()


def test_csv_filename_without_a_url_is_still_refused(tmp_path):
    p = tmp_path / "names_only.csv"
    p.write_text("Episode,Source video,Audio,Script\n5,TGS EPISODE 05.mp4,https://x.y/a.mp3,https://x.y/s.docx\n",
                 encoding="utf-8")
    try:
        linksheet.parse_sheet(p)
        raise SystemExit("a filename with no URL should be refused")
    except ValueError as ex:
        assert "http" in str(ex) and "xlsx" in str(ex)


def main():
    _make_media()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"

    csv_path = ROOT / "links.csv"
    csv_path.write_text(
        "Episode number,Source video link,Audio link,Script link\n"
        f"7,{base}/ep.mp4,{base}/ep.mp3,{base}/ep.txt\n"
        f"8,{base}/ep.mp4,{base}/ep.mp3,{base}/ep.txt\n",
        encoding="utf-8",
    )
    rows = linksheet.parse_sheet(csv_path)
    assert [r["number"] for r in rows] == [7, 8], rows

    headed = ROOT / "headed.csv"
    headed.write_text(
        "episode,source video url,target audio,target script\n"
        f"151,{base}/ep.mp4,{base}/ep.mp3,{base}/ep.txt\n",
        encoding="utf-8",
    )
    one = linksheet.parse_sheet(headed)
    assert one[0]["number"] == 151 and one[0]["video"].endswith("/ep.mp4"), one

    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append([9, f"{base}/ep.mp4", f"{base}/ep.mp3", f"{base}/ep.txt"])
    xlsx = ROOT / "plain.xlsx"
    wb.save(xlsx)
    assert linksheet.parse_sheet(xlsx)[0]["number"] == 9

    dup = ROOT / "dup.csv"
    dup.write_text(f"1,{base}/a,{base}/b,{base}/c\n1,{base}/a,{base}/b,{base}/c\n", encoding="utf-8")
    try:
        linksheet.parse_sheet(dup)
        raise SystemExit("duplicate episode numbers should be refused")
    except ValueError as ex:
        assert "twice" in str(ex)

    assert "export=download" in linksheet.direct_url("https://drive.google.com/file/d/abc123/view")
    assert linksheet.direct_url("https://docs.google.com/document/d/DOCID/edit").endswith("/export?format=docx")
    assert linksheet.direct_url("https://www.dropbox.com/s/xyz/ep.mp4?dl=0").endswith("dl=1")
    drive_urls = linksheet.download_urls("https://drive.google.com/open?id=abc123xyz")
    assert "usercontent.google.com/download" in drive_urls[0]
    assert "drive.google.com/uc?export=download" in drive_urls[1]
    old_urls, old_sleep = linksheet.download_urls, linksheet.time.sleep
    linksheet.download_urls = lambda url: [f"{base}/missing.mp4", f"{base}/ep.mp4"]
    linksheet.time.sleep = lambda s: None
    try:
        p = linksheet.fetch("https://drive.google.com/open?id=x", ROOT / "retry404", "src_video")
        assert p.is_file() and p.stat().st_size > 100
    finally:
        linksheet.download_urls, linksheet.time.sleep = old_urls, old_sleep

    try:
        linksheet.fetch(f"{base}/page.html", ROOT / "bad", "src_video")
        raise SystemExit("a web page should be refused")
    except ValueError as ex:
        assert "web page" in str(ex) or "did not come back" in str(ex)

    db = DB(ROOT / "test.db")
    work = ROOT / "show"
    profile = copy.deepcopy(presets.BASE)
    profile.update(dub_lang="de", src_lang="en", labels="DE,US", dub_label="DE", sub_style="box")
    sid = db.insert("shows", name="Link test", code="LINKTEST", folder=str(work), profile=profile,
                    created=now(), updated=now())
    ids = {}
    for number in (7, 8):
        ep_dir = work / f"ep{number}"
        eid = db.insert("episodes", show_id=sid, number=number, status="new",
                        work_dir=str(ep_dir / "work"), output_dir=str(ep_dir / "out"),
                        created=now(), updated=now())
        ids[number] = eid
        src = next(r for r in rows if r["number"] == number)
        db.insert("link_imports", show_id=sid, episode_id=eid, number=number,
                  src_url=src["video"], audio_url=src["audio"], script_url=src["script"],
                  status="waiting", message="waiting", created=now())

    held = threading.Event()
    release = threading.Event()
    real_fetch = linksheet.fetch

    def slow_fetch(url, dest, kind):
        if kind == "src_video" and not held.is_set():
            held.set()
            assert release.wait(20)
        return real_fetch(url, dest, kind)

    linksheet.fetch = slow_fetch
    runner = Runner(db)
    runner.LINK_SLOTS = 1
    first = db.one("SELECT id FROM link_imports WHERE number=7")["id"]
    second = db.one("SELECT id FROM link_imports WHERE number=8")["id"]
    running_before = db.one("SELECT COUNT(*) AS n FROM jobs WHERE status='running'")["n"]
    runner._tick_link_imports()
    assert held.wait(10), "the first download never started"
    time.sleep(0.2)
    runner._tick_link_imports()
    assert db.one("SELECT status FROM link_imports WHERE id=?", (second,))["status"] == "waiting"
    assert db.one("SELECT status FROM link_imports WHERE id=?", (first,))["status"] == "running"
    assert db.one("SELECT COUNT(*) AS n FROM jobs WHERE status='running'")["n"] == running_before
    release.set()
    done = _wait(db, first)
    assert done["status"] == "done", done
    ep = db.one("SELECT status FROM episodes WHERE id=?", (ids[7],))
    assert ep["status"] == "processing", ep
    assets = db.q("SELECT kind, path FROM assets WHERE episode_id=? AND role='input'", (ids[7],))
    kinds = {a["kind"] for a in assets}
    assert kinds == {"src_video", "dub_audio", "dub_script"}, kinds
    for a in assets:
        assert Path(a["path"]).is_file() and Path(a["path"]).stat().st_size > 0
    waiting_jobs = db.q("SELECT status, resource FROM jobs WHERE episode_id=?", (ids[7],))
    assert waiting_jobs and all(j["status"] == "waiting" for j in waiting_jobs)
    assert not any(j["status"] == "running" for j in db.q("SELECT status FROM jobs"))

    runner._tick_link_imports()
    done2 = _wait(db, second)
    assert done2["status"] == "done", done2
    assert db.one("SELECT COUNT(*) AS n FROM link_imports WHERE status='running'")["n"] == 0
    print("link sheet ok:", len(waiting_jobs), "pipeline steps queued, none started by the download")
    server.shutdown()
    shutil.rmtree(ROOT, ignore_errors=True)


if __name__ == "__main__":
    main()


def test_a_link_with_spaces_is_downloaded(tmp_path):
    """The cleaned-files sheet of a show named with spaces: the file is there, the raw link was refused."""
    import http.server
    import threading
    from dubstudio import linksheet
    asked = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.end_headers()
            self.wfile.write(b"\x00\x00\x00\x18ftypmp42" + b"0" * 5000)

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        for link in ("/v2/tra de new canvas/ep11/cleaned.mp4", "/v2/tra%20de%20new%20canvas/ep11/cleaned.mp4"):
            assert linksheet.fetch(base + link, tmp_path, "src_video").name == "cleaned.mp4"
    finally:
        srv.shutdown()
    assert asked == ["/v2/tra%20de%20new%20canvas/ep11/cleaned.mp4"] * 2


def test_cleaned_files_links_have_no_spaces():
    from dubstudio.cleanup import api as capi
    url = capi._public_url("dub-studio-mac/cleanup/v2/tra de new canvas/ep11/a40-2/cleaned.mp4")
    assert url.endswith("/dub-studio-mac/cleanup/v2/tra%20de%20new%20canvas/ep11/a40-2/cleaned.mp4")
