"""Export CSV: every finished episode of the show, in order.

An episode that is not done (failed, queued, processing) gets no row and does not hold up later ones.

Throwaway SQLite database, R2 faked: no real bucket is touched.
"""
import os
os.environ["DATABASE_URL"] = "sqlite"

import csv
import io
import tempfile
import time
import zipfile
from pathlib import Path

from fastapi import HTTPException

from dubstudio import storage
from dubstudio.db import DB, now

storage.configured = lambda: True
storage._export_secret = lambda: b"test-export-secret"
storage.presign = lambda key, seconds=3600, method="GET", download_name=None, params=None: (
    f"https://r2.test/{key}?expires={seconds}&name={download_name}")

from starlette.requests import Request

from dubstudio import main  # noqa: E402  (after the patches above)


def fake_request():
    return Request({
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "GET", "scheme": "https", "path": "/export", "raw_path": b"/export",
        "query_string": b"", "headers": [(b"host", b"mirror.test")],
        "client": ("127.0.0.1", 1), "server": ("mirror.test", 443),
    })

ROOT = Path(tempfile.mkdtemp(prefix="export-csv-"))
db = DB(ROOT / "test.db")
main.state["db"] = db          # the endpoint reads the database from here; no server is started


def make_show(code, numbers, statuses, uploads=None):
    sid = db.insert("shows", code=code, name=code, folder=str(ROOT / code), profile={}, created=now(), updated=now())
    eids = {}
    for n, st in zip(numbers, statuses):
        eid = db.insert("episodes", show_id=sid, number=n, status=st, work_dir=str(ROOT / code / f"w{n}"),
                        output_dir=str(ROOT / code / f"o{n}"), created=now(), updated=now())
        eids[n] = eid
        if uploads and n in uploads:
            db.insert("uploads", episode_id=eid, kind="dub_subs", name=f"{code}_EP{n}_final_it_subs.mp4",
                      path="x", bucket="b", key=f"shows/{code}/ep{n}/out/{code}_EP{n}_final_it_subs.mp4",
                      size=1, sent=1, status="done", created=time.time())
    return sid


def run(sid):
    main.state["db"] = db
    try:
        resp = main.export_show_csv(sid, request=fake_request())
        return resp.status_code, resp.body, resp.headers.get("content-type")
    except HTTPException as ex:
        return ex.status_code, ex.detail, None


def csvs_of(body):
    z = zipfile.ZipFile(io.BytesIO(body))
    names = sorted(z.namelist())
    out = {}
    for n in names:
        out[n] = list(csv.reader(io.StringIO(z.read(n).decode())))
    return names, out


def rows_of(text):
    return list(csv.reader(io.StringIO(text)))


def main_test():
    # 1. every episode done and each has its subtitle video -> zip of two CSVs
    sid = make_show("ALLDONE", [11, 12, 13], ["done", "done", "done"], uploads=[11, 12, 13])
    for n in (11, 12, 13):
        eid = db.one("SELECT id FROM episodes WHERE show_id=? AND number=?", (sid, n))["id"]
        db.insert("uploads", episode_id=eid, kind="clean", name=f"ALLDONE_EP{n}_final_clean.mp4",
                  path="x", bucket="b", key=f"shows/ALLDONE/ep{n}/out/ALLDONE_EP{n}_final_clean.mp4",
                  size=1, sent=1, status="done", created=time.time())
    code, body, ctype = run(sid)
    assert code == 200, (code, body)
    assert "zip" in (ctype or ""), ctype
    names, files = csvs_of(body)
    assert names == ["ALLDONE_final_clean_links.csv", "ALLDONE_subtitle_links.csv"], names
    rows = files["ALLDONE_subtitle_links.csv"]
    assert rows[0] == ["media_file_title", "media_url"], rows[0]
    assert [r[0] for r in rows[1:]] == ["11", "12", "13"], rows
    url = rows[1][1]
    assert url.startswith("https://pub-f3cfc243bd7b45dab6be4e8f05fe937d.r2.dev/"), url
    assert url.endswith("/shows/ALLDONE/ep11/out/ALLDONE_EP11_final_it_subs.mp4"), url
    assert "/ep12/out/ALLDONE_EP12_final_it_subs.mp4" in rows[2][1]
    assert "/ep13/out/ALLDONE_EP13_final_it_subs.mp4" in rows[3][1]
    assert "ep11" not in rows[2][1] and "ep12" not in rows[1][1]
    assert "?" not in url, url                              # MediaConvert strips query strings
    assert url.endswith(".mp4"), url
    clean = files["ALLDONE_final_clean_links.csv"]
    assert clean[0] == ["media_file_title", "media_url"], clean[0]
    assert [r[0] for r in clean[1:]] == ["11", "12", "13"], clean
    assert clean[1][1].endswith("/shows/ALLDONE/ep11/out/ALLDONE_EP11_final_clean.mp4"), clean[1][1]
    assert "subs" not in clean[1][1]
    print("ok: all done -> zip of subtitle + final-clean CSVs")

    # 2. episode 2 still processing, episode 4 already done -> 2 is left out of both lists, 4 is in
    sid = make_show("NOTDONE", [1, 2, 4], ["done", "processing", "done"], uploads=[1, 2, 4])
    eid4 = db.one("SELECT id FROM episodes WHERE show_id=? AND number=?", (sid, 4))["id"]
    db.insert("uploads", episode_id=eid4, kind="clean", name="NOTDONE_EP4_final_clean.mp4",
              path="x", bucket="b", key="shows/NOTDONE/ep4/out/NOTDONE_EP4_final_clean.mp4",
              size=1, sent=1, status="done", created=time.time())
    code, body, _ = run(sid)
    assert code == 200, (code, body)
    files = csvs_of(body)[1]
    assert [r[0] for r in files["NOTDONE_subtitle_links.csv"][1:]] == ["1", "4"]
    assert [r[0] for r in files["NOTDONE_final_clean_links.csv"][1:]] == ["4"]
    print("ok: an unfinished episode is left out and later dones are listed")

    # 3. a done episode with no subtitle video in the cloud gets no row (never a broken link); later ones do
    sid = make_show("NOUP", [5, 6, 7], ["done", "done", "done"], uploads=[5, 7])
    code, body, _ = run(sid)
    assert code == 200, (code, body)
    files = csvs_of(body)[1]
    assert [r[0] for r in files["NOUP_subtitle_links.csv"][1:]] == ["5", "7"]
    print("ok: missing cloud video skips only that episode")

    # 3b. nothing finished -> refused
    sid = make_show("NONE", [8, 9], ["processing", "review"], uploads=[8])
    code, detail, _ = run(sid)
    assert code == 409 and "no finished" in detail, (code, detail)
    print("ok: nothing finished refused:", detail)

    # 4. a show with no episodes -> refused
    sid = make_show("EMPTY", [], [])
    code, detail, _ = run(sid)
    assert code == 409, (code, detail)
    print("ok: empty show refused")

    # 5. R2 not configured -> refused
    storage.configured = lambda: False
    sid = make_show("NOR2", [7], ["done"], uploads=[7])
    code, detail, _ = run(sid)
    assert code == 409 and "R2" in detail, (code, detail)
    print("ok: R2 off refused")
    print("ALL PASS")


def add_clean(sid, code, numbers):
    for n in numbers:
        eid = db.one("SELECT id FROM episodes WHERE show_id=? AND number=?", (sid, n))["id"]
        db.insert("uploads", episode_id=eid, kind="clean", name=f"{code}_EP{n}_final_clean.mp4", path="x", bucket="b",
                  key=f"shows/{code}/ep{n}/out/{code}_EP{n}_final_clean.mp4", size=1, sent=1, status="done",
                  created=time.time())


def export(sid):
    """(subtitle rows, clean rows, left-out line) of a successful export."""
    main.state["db"] = db
    resp = main.export_show_csv(sid, request=fake_request())
    names, files = csvs_of(resp.body)
    clean, subs = (files[n] for n in names)
    assert subs[0] == clean[0] == ["media_file_title", "media_url"]
    return subs[1:], clean[1:], resp.headers["x-export-left-out"]


def check_rows(code, rows, numbers, ending):
    assert [r[0] for r in rows] == [str(n) for n in numbers], rows
    for n, (_, url) in zip(numbers, rows):
        assert url.endswith(f"/shows/{code}/ep{n}/out/{code}_EP{n}_final_{ending}.mp4"), url


def test_done_episodes_are_exported_whatever_happened_before_them(monkeypatch):
    """Unfinished at the start, in the middle and at the end. Every episode still has old videos in the cloud, as a
    re-run episode does, so only the status can keep it out."""
    monkeypatch.setattr(storage, "configured", lambda: True)
    monkeypatch.setattr(storage, "head", lambda key: None)
    st = {1: "failed", 2: "done", 3: "done", 4: "processing", 5: "queued", 6: "done", 7: "failed", 8: "needs_input",
          9: "review", 10: "cancelled", 11: "done", 12: "new"}
    sid = make_show("MIXED", list(st), list(st.values()), uploads=list(st))
    add_clean(sid, "MIXED", list(st))
    subs, clean, left = export(sid)
    check_rows("MIXED", subs, [2, 3, 6, 11], "it_subs")
    check_rows("MIXED", clean, [2, 3, 6, 11], "clean")
    assert left == ("EP 1, 7 (failed); EP 4 (processing); EP 5 (queued); EP 8 (check matching); "
                    "EP 9 (ready for review); EP 10 (cancelled); EP 12 (not started)"), left


def test_all_done_leaves_nothing_out(monkeypatch):
    monkeypatch.setattr(storage, "configured", lambda: True)
    sid = make_show("FULL", [1, 2, 3], ["done"] * 3, uploads=[1, 2, 3])
    add_clean(sid, "FULL", [1, 2, 3])
    subs, clean, left = export(sid)
    check_rows("FULL", subs, [1, 2, 3], "it_subs")
    check_rows("FULL", clean, [1, 2, 3], "clean")
    assert left == ""


def test_none_done_is_refused_with_a_message(monkeypatch):
    monkeypatch.setattr(storage, "configured", lambda: True)
    sid = make_show("NODONE", [1, 2, 3], ["failed", "queued", "processing"], uploads=[1, 2, 3])
    code, detail, _ = run(sid)
    assert code == 409 and "nothing to export" in detail, (code, detail)


def test_done_episode_with_a_missing_video_gets_no_broken_link(monkeypatch):
    monkeypatch.setattr(storage, "configured", lambda: True)
    monkeypatch.setattr(storage, "head", lambda key: None)
    sid = make_show("HOLES", [1, 2, 3], ["done"] * 3, uploads=[1, 3])
    add_clean(sid, "HOLES", [1, 2])
    subs, clean, left = export(sid)
    check_rows("HOLES", subs, [1, 3], "it_subs")
    check_rows("HOLES", clean, [1, 2], "clean")
    assert left == ("EP 2 (done, but no subtitle video in the cloud); "
                    "EP 3 (done, but no clean video in the cloud)"), left


def test_left_out_numbers_are_short_and_use_the_page_labels():
    assert main._ep_list([3, 7, 8, 9, 12, 179001, 179002]) == "3, 7-9, 12, 179a, 179b"


def test_public_mp4_redirects_only_out_files(monkeypatch):
    monkeypatch.setattr(storage, "configured", lambda: True)
    monkeypatch.setattr(storage, "head", lambda key: {"size": 1})
    monkeypatch.setattr(storage, "presign", lambda key, seconds=3600, **k: f"https://r2.test/{key}?sig=1")
    monkeypatch.setattr(storage, "out_key", lambda show, ep, name: f"shows/{show['code']}/ep{ep['number']}/out/{name}")

    class _DB:
        def one(self, *a, **k):
            return {"id": 1, "code": "IMTSITDE"}

    monkeypatch.setattr(main, "db", lambda: _DB())
    redir = main.public_mp4("IMTSITDE", 1, "IMTSITDE_EP1_IT_final_it_subs.mp4")
    assert redir.status_code == 302
    assert "IMTSITDE_EP1_IT_final_it_subs.mp4" in redir.headers["location"]
    from fastapi import HTTPException
    try:
        main.public_mp4("IMTSITDE", 1, "view")
        assert False
    except HTTPException as ex:
        assert ex.status_code == 404


def test_export_show_csv_rows():
    main_test()


if __name__ == "__main__":
    main_test()
